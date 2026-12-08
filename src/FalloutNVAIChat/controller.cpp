#include "controller.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <map>
#include <random>
#include <set>
#include <sstream>
#include <vector>

#include "common.h"
#include "engine_types.h"
#include "game_state.h"
#include "ipc_client.h"
#include "json_lite.h"
#include "npc_voice.h"
#include "presentation.h"
#include "world_events.h"

namespace fnvai {

namespace {

enum class Pending { None, Dialogue, Mic, Listen, Radiant, Bark, Describe, PlayerSpeak };

struct Item {
    std::string id;
    int count = 1;
};

ConsoleRunner g_console = nullptr;
std::map<char, int> g_keys;                        // action letter -> virtual key
std::map<int, bool> g_keyDown;
bool g_micKeyWasDown = false;
std::map<std::string, std::string> g_customActorNames;  // lowercase key -> custom display name
std::uint64_t g_lastActorNamesPollMs = 0;
std::uint64_t g_actorNamesMtime = 0;
std::mt19937 g_rng{static_cast<unsigned>(std::time(nullptr))};

std::string g_worldId = "default";
int g_saveSeq = 0;
bool g_privacyShown = false;

// conversation
std::uint32_t g_targetRef = 0;
std::string g_targetName;
std::uint32_t g_targetVoice = 0;
Pending g_pending = Pending::None;
std::uint32_t g_requestId = 0;
std::uint64_t g_micDeadlineMs = 0;
bool g_streamedSentences = false;
bool g_micMode = false;
bool g_listenAfterReply = false;
std::vector<Item> g_offered, g_requested;
// Background talk (barks, radiant scenes, gathering) waits while the player talks: the AI's 45 s quiet window,
// or as long as a refusal's retry_after says. Without it the game walked NPCs together and held them for
// scenes the AI then refused (Fallout 3 and Vegas, 2026-12-07).
constexpr std::uint64_t kPlayerQuietMs = 45000;
std::uint64_t g_worldQuietUntil = 0;
// The AI indicator (top-right corner icon + label). Progress frames say which step of the player's request
// runs now; ai_health.json (written by the AI every 3 s) says whether the model, voices and mic are up.
std::string g_progressStage;
std::string g_progressDetail;
std::uint32_t g_progressRequest = 0;
struct AiHealth {
    bool fresh = false;  // the file was written in the last 15 s (the AI is running)
    std::string model, voice, mic;
};
AiHealth g_health;
std::uint64_t g_nextHealthPollMs = 0;
double g_seenEventId = -1.0;

// overheard scenes, radiant conversations and barks
bool g_listenMode = true;
bool g_listenWanted = true;
int g_sceneRound = 0;
int g_radiantRounds = 0;
constexpr float kEarshotUnits = 150.0f;
// Overheard scenes (Fallout 3 Megaton 2026-12-07: the AI cast Jericho, Cromwell and two settlers from a group
// spread across town up to 2200 units away). Every member of a scene the player can overhear stands within
// kOverhearUnits of the player; a line whose speaker has since moved past kOutOfHearingUnits is not heard.
constexpr float kOverhearUnits = 1000.0f;
constexpr float kOutOfHearingUnits = 2000.0f;
constexpr float kTogetherUnits = 550.0f;  // people this close stand in one conversation
constexpr int kMaxRadiantRounds = 6;
std::vector<ActorInfo> g_sceneGroup;
std::uint32_t g_dialogueHold = 0;
std::uint32_t g_gazeSpeaker = 0;
std::uint32_t g_gazeTarget = 0;
// Conversation members who keep looking at whoever they last spoke to after their line. With no head-track target
// the engine hands the head back to the idle animation (Actor::HandleHeadTracking 0x008A3100), and the standing
// idles glance around: heads turned sideways as each line ended (the user, 2026-12-07). Let go on release.
std::set<std::uint32_t> g_keptLook;
std::uint64_t g_gazeCheckAt = 0;
std::vector<std::uint32_t> g_sceneHeard;  // who has spoken in the scene request in flight (AdoptSceneSpeaker)
std::uint64_t g_nextContinueAt = 0;
std::uint64_t g_nextRadiantAt = 0, g_nextBarkAt = 0;
std::map<std::uint32_t, std::uint64_t> g_barkCooldown;
std::uint32_t g_barkRef = 0;
std::map<std::uint32_t, std::uint64_t> g_spottedUntil;  // refId -> NowMs until which "recent cell" privacy holds
const void* g_spotCell = nullptr;
std::uint32_t g_nameplateRef = 0;

// Gameplay switches from Data\NVSE\Plugins\Sentient\config\gameplay.json (Web Control Panel / .env).
struct GameplayConfig {
    bool micTargetLook = false;      // MIC_TARGET_MODE=look: the crosshair actor becomes the partner
    bool micReadyIcon = true;        // MIC_READY_ICON
    bool showActiveNpcName = true;   // SHOW_ACTIVE_NPC_NAME
    bool generatedNames = true;      // GENERATED_NAMES_ENABLED
    std::string creatureSpeech = "all";  // CREATURE_SPEECH: all (default, every creature), sentient, or none
};
GameplayConfig g_cfg;

// NPCs gather to talk (Sentient Oblivion parity): an anchor within earshot holds still while 1-2 others walk
// over with StartConversation <anchor> SentMeet (Sentient.esp DIAL 0x803; Cmd_StartConversation_Execute
// falloutnv-1.4.0.525 0x005C8740 takes any loaded actor pair). The AI talk starts once everyone arrived,
// or after 25 s with whoever is within 500 units of the anchor.
struct GatherState {
    std::uint32_t anchor = 0;
    std::vector<std::uint32_t> walkers;
    std::set<std::uint32_t> arrived;
    std::uint64_t startedAt = 0;
    std::uint64_t deadline = 0;
    std::map<std::uint32_t, float> walkerDist;
};
GatherState g_gather;
std::map<std::uint64_t, std::uint64_t> g_gatherCooldown;

std::uint64_t GatherPairKey(std::uint32_t a, std::uint32_t b) {
    const std::uint32_t lo = a < b ? a : b;
    const std::uint32_t hi = a < b ? b : a;
    return (static_cast<std::uint64_t>(lo) << 32) | hi;
}

bool GatherPairCooling(std::uint32_t a, std::uint32_t b) {
    const auto it = g_gatherCooldown.find(GatherPairKey(a, b));
    return it != g_gatherCooldown.end() && NowMs() < it->second;
}

void NoteGatherFailed(std::uint32_t a, std::uint32_t b) {
    g_gatherCooldown[GatherPairKey(a, b)] = NowMs() + 180000;
}
std::vector<std::uint32_t> g_heldActors;  // SetRestrained 1 by the gather; released on a timer or reset
std::uint64_t g_heldReleaseAt = 0;
std::set<std::uint32_t> g_aiFollowers;  // actors the AI itself made followers; vanilla companions are never touched
std::uint64_t g_gameplayMtime = 0;

bool JsonFlag(const JsonValue& v, bool fallback);

int Rand(int lo, int hi) { return std::uniform_int_distribution<int>(lo, hi)(g_rng); }
std::uint64_t Secs(int lo, int hi) { return static_cast<std::uint64_t>(Rand(lo, hi)) * 1000; }

std::string Lower(std::string s) {
    for (char& c : s) c = static_cast<char>(tolower(static_cast<unsigned char>(c)));
    return s;
}

std::string Timestamp() {
    std::time_t t = std::time(nullptr);
    std::tm tmv{};
    localtime_s(&tmv, &t);
    char buf[32];
    std::strftime(buf, sizeof(buf), "%Y_%m_%d_%H_%M_%S", &tmv);
    return buf;
}

std::string SafeId(const std::string& s) {
    std::string out;
    for (char c : s) out += (isalnum(static_cast<unsigned char>(c)) ? c : '_');
    return out.empty() ? "Wanderer" : out;
}

void NoteSpotting() {
    const void* cell = PlayerCellPtr();
    if (cell != g_spotCell) {
        g_spottedUntil.clear();
        g_spotCell = cell;
    }
    TESObjectREFR* player = Player();
    if (!player) return;
    std::uint64_t until = NowMs() + 180000;
    for (const ActorInfo& a : NearbyActors(450.0f, 64)) {
        if (Detects(a.ref, player)) g_spottedUntil[a.refId] = until;
    }
}

bool PrivacyDetected(const ActorInfo& a, TESObjectREFR* player) {
    NoteSpotting();
    if (Detects(a.ref, player)) return true;
    auto it = g_spottedUntil.find(a.refId);
    return it != g_spottedUntil.end() && NowMs() < it->second;
}

const char* PrivacyTier(const ActorInfo& a, TESObjectREFR* player) {
    if (Detects(a.ref, player)) return "sees";
    auto it = g_spottedUntil.find(a.refId);
    if (it != g_spottedUntil.end() && NowMs() < it->second) return "recent_cell";
    return "none";
}

void RefreshActorNames(bool force = false) {
    std::uint64_t now = NowMs();
    if (!force && now - g_lastActorNamesPollMs < 1000) return;
    g_lastActorNamesPollMs = now;
    std::string path = GameRoot() + "Data\\NVSE\\Plugins\\Sentient\\actor_names.json";
    WIN32_FILE_ATTRIBUTE_DATA fad{};
    if (!GetFileAttributesExA(path.c_str(), GetFileExInfoStandard, &fad)) return;
    std::uint64_t mtime = (static_cast<std::uint64_t>(fad.ftLastWriteTime.dwHighDateTime) << 32) |
                          static_cast<std::uint64_t>(fad.ftLastWriteTime.dwLowDateTime);
    if (!force && mtime == g_actorNamesMtime) return;
    g_actorNamesMtime = mtime;
    std::ifstream in(path);
    if (!in) return;
    std::stringstream ss;
    ss << in.rdbuf();
    JsonValue v;
    if (!ParseJson(ss.str(), v)) return;
    const JsonValue& names = v["names"];
    if (names.type != JsonValue::Type::Object) return;
    std::map<std::string, std::string> updated;
    for (const auto& kv : names.fields) {
        std::string disp = kv.second.Str();
        if (!kv.first.empty() && !disp.empty()) updated[Lower(kv.first)] = disp;
    }
    g_customActorNames = std::move(updated);
}

std::string DisplayActorName(const ActorInfo& a) {
    if (!g_cfg.generatedNames) return a.name;
    RefreshActorNames();
    std::string refLow = Lower(FormIdHex(a.refId));
    std::string composite = Lower(FormIdHex(a.baseId)) + "#" + refLow;
    if (auto it = g_customActorNames.find(composite); it != g_customActorNames.end() && !it->second.empty())
        return it->second;
    if (auto it = g_customActorNames.find(refLow); it != g_customActorNames.end() && !it->second.empty())
        return it->second;
    return a.name;
}

int ParseVirtualKey(const std::string& raw) {
    std::string s;
    for (unsigned char c : raw) {
        if (c == ' ' || c == '_' || c == '-') continue;
        s += static_cast<char>(toupper(c));
    }
    if (s.rfind("VK", 0) == 0) s = s.substr(2);
    if (s.size() == 1) {
        unsigned char c = static_cast<unsigned char>(s[0]);
        if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) return c;
    }
    if (s == "GRAVE" || s == "TILDE" || s == "OEM3" || s == "`" || s == "~") return 0xC0;
    if (s.rfind("NUMPAD", 0) == 0 && s.size() == 7 && s[6] >= '0' && s[6] <= '9') return 0x60 + (s[6] - '0');
    if (s.size() >= 2 && s[0] == 'F') {
        int n = std::atoi(s.c_str() + 1);
        if (n >= 1 && n <= 24) return 0x70 + n - 1;
    }
    return 0;
}

std::uint64_t FileWriteTime(const std::string& path) {
    WIN32_FILE_ATTRIBUTE_DATA fa{};
    if (!GetFileAttributesExA(path.c_str(), GetFileExInfoStandard, &fa)) return 0;
    return (static_cast<std::uint64_t>(fa.ftLastWriteTime.dwHighDateTime) << 32) | fa.ftLastWriteTime.dwLowDateTime;
}

void ReloadGameplayConfig(bool force) {
    std::string path = GameRoot() + "Data\\NVSE\\Plugins\\Sentient\\config\\gameplay.json";
    std::uint64_t mtime = FileWriteTime(path);
    if (!force && mtime == g_gameplayMtime) return;
    g_gameplayMtime = mtime;
    GameplayConfig cfg;
    std::ifstream in(path);
    if (in) {
        std::stringstream ss;
        ss << in.rdbuf();
        JsonValue v;
        if (ParseJson(ss.str(), v)) {
            cfg.micTargetLook = Lower(v["mic_target_mode"].Str("open")) == "look";
            cfg.micReadyIcon = JsonFlag(v["mic_ready_icon"], true);
            cfg.showActiveNpcName = JsonFlag(v["show_active_npc_name"], true);
            cfg.generatedNames = JsonFlag(v["generated_names_enabled"], true);
            cfg.creatureSpeech = Lower(v["creature_speech"].Str("all"));
            if (cfg.creatureSpeech != "all" && cfg.creatureSpeech != "sentient" && cfg.creatureSpeech != "none")
                cfg.creatureSpeech = "all";
        }
    }
    g_cfg = cfg;
    Log("Gameplay switches: mic_target=%s mic_ready_notice=%d show_names=%d generated_names=%d creature_speech=%s",
        cfg.micTargetLook ? "look" : "open", cfg.micReadyIcon ? 1 : 0, cfg.showActiveNpcName ? 1 : 0,
        cfg.generatedNames ? 1 : 0, cfg.creatureSpeech.c_str());
}

bool CreatureMaySpeak(const ActorInfo& actor) {
    if (!actor.creature || g_cfg.creatureSpeech == "all") return true;
    if (g_cfg.creatureSpeech == "none") return false;
    std::string blob = Lower(actor.name + " " + actor.race);
    auto has = [](const std::string& hay, std::initializer_list<const char*> needles) {
        for (const char* n : needles) if (hay.find(n) != std::string::npos) return true;
        return false;
    };
    if (has(blob, {"handy", "gutsy", "protectron", "securitron", "robobrain", "sentry", "eyebot",
                   "liberty", "robot", "fawkes", "supermutant", "super mutant", "mutant", "nightkin"}))
        return true;
    if (has(blob, {"dog", "mongrel", "brahmin", "bighorner", "radroach", "molerat", "bloatfly",
                   "radscorp", "scorpion", "yaoguai", "yao guai", "mirelurk", "gecko", "cazador",
                   "nightstalker", "stingwing", "deathclaw", "coyote", "wolf", "lakelurk",
                   "giantant", "fireant", "radant", "centaur", "feral"}))
        return false;
    return true;
}

void LoadConfig() {
    GameStateInit();
    // New Vegas-safe set: function keys avoid the game's ordinary movement,
    // VATS, combat, and interaction bindings. V must never be microphone input.
    g_keys = {{'K', ParseVirtualKey("F6")}, {'V', ParseVirtualKey("F7")}, {'L', ParseVirtualKey("F8")},
              {'O', ParseVirtualKey("F10")}, {'Y', 'Y'}, {'N', 'N'}};
    std::ifstream hk(GameRoot() + "Data\\NVSE\\Plugins\\Sentient\\config\\hotkeys.json");
    if (hk) {
        std::stringstream ss;
        ss << hk.rdbuf();
        JsonValue v;
        if (ParseJson(ss.str(), v)) {
            const std::pair<const char*, char> names[] = {{"HOTKEY_TALK", 'K'}, {"MICROPHONE_HOTKEY", 'V'}, {"HOTKEY_LISTEN", 'L'},
                                                          {"HOTKEY_DESCRIBE", 'O'}, {"HOTKEY_NARRATE", 'D'}, {"HOTKEY_ACCEPT", 'Y'}, {"HOTKEY_DECLINE", 'N'}};
            for (const auto& n : names) {
                std::string letter = v[n.first].Str();
                if (letter.empty()) letter = v[std::string(1, n.second)].Str();
                int vk = ParseVirtualKey(letter);
                if (vk == 'V') {
                    Log("Ignoring unsafe microphone/gameplay hotkey V; keeping the safe default");
                    continue;
                }
                if (vk) g_keys[n.second] = vk;
            }
        }
    }
    ReloadGameplayConfig(true);
    RefreshActorNames(true);
    Log("Config: %u custom actor names, hotkeys talk=%d mic=%d listen=%d scene=%d Y=%d N=%d",
        static_cast<unsigned>(g_customActorNames.size()), g_keys['K'], g_keys['V'], g_keys['L'], g_keys['O'], g_keys['Y'],
        g_keys['N']);
}

void KeylogLine(const char* line) {
    std::string path = GameRoot() + "Data\\NVSE\\Plugins\\Sentient\\hotkey.txt";
    FILE* f = nullptr;
    if (fopen_s(&f, path.c_str(), "a") != 0 || !f) return;
    fputs(line, f);
    fclose(f);
}

void KeylogNote(const char* fmt, ...) {
    SYSTEMTIME st;
    GetLocalTime(&st);
    char body[192];
    va_list args;
    va_start(args, fmt);
    vsnprintf(body, sizeof(body), fmt, args);
    va_end(args);
    char line[256];
    snprintf(line, sizeof(line), "%02d:%02d:%02d.%03d %s\n", st.wHour, st.wMinute, st.wSecond, st.wMilliseconds, body);
    KeylogLine(line);
}

bool DirectInputDown(int vk, UINT* scanOut, bool* globOkOut) {
    if (scanOut) *scanOut = 0;
    if (globOkOut) *globOkOut = false;
    if (!vk) return false;
    UINT scan = MapVirtualKeyA(static_cast<UINT>(vk), MAPVK_VK_TO_VSC);
    if (scanOut) *scanOut = scan;
    if (!scan || scan > 255) return (GetAsyncKeyState(vk) & 0x8000) != 0;
    try {
        auto* glob = *reinterpret_cast<const std::uint8_t**>(addr::kOSInputGlobals);
        if (!glob) return (GetAsyncKeyState(vk) & 0x8000) != 0;
        if (globOkOut) *globOkOut = true;
        return (glob[addr::kCurrKeyStates + scan] & 0x80) != 0;
    } catch (...) {
        return (GetAsyncKeyState(vk) & 0x8000) != 0;
    }
}

bool Pressed(char action) {
    int vk = g_keys[action];
    UINT scan = 0;
    bool globOk = false;
    bool down = DirectInputDown(vk, &scan, &globOk);
    static int s_globLogged = -1;
    if (static_cast<int>(globOk) != s_globLogged) {
        s_globLogged = globOk ? 1 : 0;
        KeylogNote("dinput %s", globOk ? "found" : "missing");
    }
    bool was = g_keyDown[vk];
    g_keyDown[vk] = down;
    bool edge = down && !was;
    if (edge) KeylogNote("down vk=%d scan=%u action=%c", vk, scan, action);
    return edge;
}

bool MicRisingEdge() {
    const int vk = g_keys['V'];
    const bool down = vk && (GetAsyncKeyState(vk) & 0x8000) != 0;
    const bool edge = down && !g_micKeyWasDown;
    g_micKeyWasDown = down;
    return edge;
}

bool GameHasFocus() {
    DWORD pid = 0;
    GetWindowThreadProcessId(GetForegroundWindow(), &pid);
    return pid == GetCurrentProcessId();
}

bool Run(const std::string& line) {
    if (!g_console) {
        Log("Script runner unavailable; skipped: %s", line.c_str());
        return false;
    }
    Log("Run: %s", line.c_str());
    try {
        const bool accepted = g_console(line.c_str());
        if (!accepted) Log("Script ERROR: engine rejected line: %s", line.c_str());
        return accepted;
    } catch (...) {
        Log("Script line faulted: %s", line.c_str());
        return false;
    }
}

std::string RefExpression(std::uint32_t refId) {
    // NVSE's dot syntax requires a typed reference expression. A bare numeric
    // form ID, such as 00104F0A.SayTo, is parsed as an unknown command name.
    const std::uint32_t modIndex = (refId >> 24) & 0xFFU;
    const std::uint32_t localId = refId & 0x00FFFFFFU;
    return "(BuildRef " + std::to_string(modIndex) + " " + std::to_string(localId) + ")";
}

std::string Ref(std::uint32_t refId) { return "eval " + RefExpression(refId) + "."; }

bool FindActor(std::uint32_t refId, ActorInfo& out) {
    for (const ActorInfo& a : NearbyActors(6000.0f, 96))
        if (a.refId == refId) {
            out = a;
            return true;
        }
    return false;
}

bool CurrentTarget(ActorInfo& out) { return g_targetRef && FindActor(g_targetRef, out) && !out.dead; }

std::string BasePayload(const char* command) {
    static std::uint32_t s_payloadSeq = 0;
    static const unsigned long s_processId = static_cast<unsigned long>(GetCurrentProcessId());
    return std::string("{\"command\":") + JsonStr(command) + ",\"request_id\":\"nvse_" +
           std::to_string(s_processId) + "_" + std::to_string(++s_payloadSeq) +
           "\",\"engine\":\"nvse\",\"progress_frames\":true,\"world_id\":" + JsonStr(g_worldId) + ",\"player_name\":" + JsonStr(PlayerName()) +
           ",\"active_cell\":" + JsonStr(CellName()) + ",\"weather\":" + JsonStr(WeatherText()) + ",\"game_time\":" + JsonStr(GameTimeText()) +
           ",\"line_acks\":true";  // this plugin reports which scene lines it played (scene_lines)
}

std::string g_requestKey;  // the AI's request_id ("nvse_<pid>_N") for the request in flight
std::vector<std::string> g_playedLineKeys, g_droppedLineKeys, g_unheardLineKeys;

std::string RequestKeyOf(const std::string& payload) {
    const std::string tag = "\"request_id\":\"";
    const size_t at = payload.find(tag);
    if (at == std::string::npos) return {};
    const size_t from = at + tag.size();
    const size_t to = payload.find('"', from);
    return to == std::string::npos ? std::string() : payload.substr(from, to - from);
}

// Heard: the player heard the line. Out of earshot: its NPC said it where the player could not hear it (the people in
// the scene remember it, the player does not). Dropped: never said.
void ReportLine(const std::string& lineKey, LineFate fate) {
    if (lineKey.empty()) return;
    (fate == LineFate::Heard ? g_playedLineKeys : fate == LineFate::OutOfEarshot ? g_unheardLineKeys : g_droppedLineKeys)
        .push_back(lineKey);
}

std::string KeyList(const std::vector<std::string>& keys) {
    std::string out = "[";
    for (size_t i = 0; i < keys.size(); ++i) out += (i ? "," : "") + JsonStr(keys[i]);
    return out + "]";
}

// The AI records a scene (feed, memories) only with the lines reported played here.
void FlushLineReports() {
    if (g_playedLineKeys.empty() && g_droppedLineKeys.empty() && g_unheardLineKeys.empty()) return;
    IpcSend("{\"command\":\"scene_lines\",\"engine\":\"nvse\",\"world_id\":" + JsonStr(g_worldId) +
            ",\"played\":" + KeyList(g_playedLineKeys) + ",\"unheard\":" + KeyList(g_unheardLineKeys) +
            ",\"dropped\":" + KeyList(g_droppedLineKeys) + "}");
    g_playedLineKeys.clear();
    g_unheardLineKeys.clear();
    g_droppedLineKeys.clear();
}

// A frame the game will not play: its scene lines count as dropped.
void DropFrameLines(const std::string& json) {
    if (json.find("line_key") == std::string::npos) return;
    JsonValue v;
    if (!ParseJson(json, v)) return;
    ReportLine(v["line_key"].Str(), LineFate::Dropped);
    ReportLine(v["sentence"]["line_key"].Str(), LineFate::Dropped);
    for (const JsonValue& s : v["sentences"].items) ReportLine(s["line_key"].Str(), LineFate::Dropped);
    for (const JsonValue& s : v["lines"].items) ReportLine(s["line_key"].Str(), LineFate::Dropped);
}

void SendSceneCancelled(const std::string& requestKey) {
    FlushLineReports();
    if (requestKey.empty()) return;
    IpcSend("{\"command\":\"scene_cancelled\",\"engine\":\"nvse\",\"world_id\":" + JsonStr(g_worldId) +
            ",\"cancel_request_id\":" + JsonStr(requestKey) + "}");
}

// Drop the request in flight. When it was world talk, the AI is told, so it stops writing it and never records it as
// heard (Fallout 3 2026-12-07: a scene dropped at a door was still saved to six memories).
void CancelActive() {
    if (g_pending == Pending::Listen || g_pending == Pending::Radiant || g_pending == Pending::Bark)
        SendSceneCancelled(g_requestKey);
    else
        FlushLineReports();
    IpcCancel();
}

void Begin(Pending kind, const std::string& payload) {
    CancelActive();
    g_pending = kind;
    g_streamedSentences = false;
    g_requestKey = RequestKeyOf(payload);
    g_requestId = IpcRequest(payload);
}

bool IsPlayerTurn(Pending kind) {
    return kind == Pending::Dialogue || kind == Pending::PlayerSpeak || kind == Pending::Describe;
}

bool IsSceneKind(Pending kind) { return kind == Pending::Listen || kind == Pending::Radiant || kind == Pending::Bark; }

void QuietWorldTalk(std::uint64_t ms) {
    const std::uint64_t until = NowMs() + ms;
    if (until > g_worldQuietUntil) g_worldQuietUntil = until;
}

// --- Facing the people one talks with -----------------------------------------------------------------------------
// "Their heads keep going sideways when talking" (the user, 2026-12-07, Fallout 3 and New Vegas). A standing NPC a
// conversation held was frozen facing wherever they happened to face, and the engine's head tracking then twisted the
// neck up to 120-180 degrees toward the one they talked with, the player or a passer-by. A standing NPC this plugin
// holds now turns their body toward the people they talk with, a step at a time (ConversationHeadsTick), and nobody
// in a conversation turns their head more than 35 degrees off their body (ClampActorHeadTrack).
constexpr float kFaceTurnCos = 0.9063f;    // turn the body when the others are more than 25 degrees off
constexpr float kTurnStepDegrees = 15.0f;  // one step every kTurnStepMs: a quick, natural turn
constexpr std::uint64_t kTurnStepMs = 40;
struct Turn {
    float heading = 0.0f;  // degrees, the heading the body ends on
    int stepsLeft = 0;     // a turn the engine does not take (SetAngle refused) gives up
};
std::map<std::uint32_t, Turn> g_turnTo;

void TurnToward(std::uint32_t refId, TESObjectREFR* ref, float x, float y) {
    float heading = 0.0f;
    if (ref && FacePointAngleDegrees(ref, x, y, kFaceTurnCos, heading))
        g_turnTo[refId] = Turn{heading, static_cast<int>(180.0f / kTurnStepDegrees) + 3};
    else
        g_turnTo.erase(refId);
}

void LetGoOfLook(std::uint32_t refId) {
    if (!g_keptLook.erase(refId)) return;
    ActorInfo actor;
    if (!FindActor(refId, actor) || !actor.ref || !actor.ref->renderState) return;
    Run(Ref(refId) + "StopLook");
    ClampActorHeadTrack(actor.ref, true);
}

void Stage(std::uint32_t refId, bool on) {
    if (!refId) return;
    if (on) {
        ActorInfo actor;
        if (!FindActor(refId, actor) || UsingFurniture(actor.ref)) return;
        CutVanillaDialogue(refId);
        if (Run(Ref(refId) + "SetRestrained 1")) {
            g_dialogueHold = refId;
            if (TESObjectREFR* player = Player()) TurnToward(refId, actor.ref, player->position.x, player->position.y);
        }
    } else if (g_dialogueHold == refId) {
        LetGoOfLook(refId);
        Run(Ref(refId) + "SetRestrained 0");
        g_dialogueHold = 0;
        g_turnTo.erase(refId);
    }
}

void ShowPrivacyOnce() {
    if (g_privacyShown) return;
    g_privacyShown = true;
    HudMessage("Sentient sends nearby game details to the AI set in .env (local model by default).", 5.0f);
}


bool CanParleyWith(const ActorInfo& actor) {
    auto* player = Player();
    if (!player || !actor.ref || actor.dead || actor.creature || actor.distance > 500.0f ||
        !InCombat(player) || !InCombat(actor.ref) || WeaponOut(player)) return false;
    const auto role = Lower(actor.name + " " + actor.className + " " + actor.primaryFaction);
    if (role.find("guard") != std::string::npos || role.find("officer") != std::string::npos) return false;
    bool isOutlaw = false;
    for (const char* keyword : {"bandit", "raider", "fiend", "marauder", "powder ganger", "jackal", "viper"}) {
        if (role.find(keyword) != std::string::npos) isOutlaw = true;
    }
    if (!isOutlaw) return false;
    for (const auto& other : NearbyActors(1000.0f, 48)) {
        if (other.refId != actor.refId && other.ref && !other.dead && InCombat(other.ref)) return false;
    }
    return true;
}

int MoneyInHand() {
    for (const auto& item : ActorItems(Player())) {
        if (item.formId == 0x0000000F) return item.count;
    }
    return 0;
}

void SendDialogue(const ActorInfo& target, const std::string& prompt) {
    if (!CreatureMaySpeak(target)) {
        Log("Dialogue: %s skipped; creature speech is off", target.name.c_str());
        return;
    }
    QuietWorldTalk(kPlayerQuietMs);
    if (LinesPlaying()) StopAllLines();
    if (g_targetRef != target.refId) {
        Stage(g_targetRef, false);
        Stage(target.refId, true);
    }
    std::string dispName = DisplayActorName(target);
    g_targetRef = target.refId;
    g_targetName = dispName;
    g_targetVoice = target.voiceTypeId;
    g_listenMode = false;
    g_sceneGroup.clear();
    std::string p = BasePayload("dialogue") + ",\"prompt\":" + JsonStr(prompt) + ",\"npc\":" + JsonStr(target.name) +
                    ",\"npc_id\":" + JsonStr(FormIdHex(target.baseId)) +
                    ",\"instance_id\":" + JsonStr(FormIdHex(target.refId)) +
                    ",\"entity_type\":" + JsonStr(target.creature ? "Creature" : "NPC") +
                    ",\"intelligence\":\"50\",\"system_prompt\":\"\",\"player_data\":" + PlayerDataJson() +
                    ",\"nearby_entities\":" + NearbyJson(1500.0f) + ",\"target_data\":" + TargetDataJson(target) +
                    ",\"in_combat\":" + (InCombat(Player()) ? "true" : "false") +
                    ",\"can_parley\":" + (CanParleyWith(target) ? "true" : "false") + "}";
    Begin(Pending::Dialogue, p);
    HudMessage(g_cfg.showActiveNpcName ? dispName + " is thinking..." : std::string("Thinking..."), 2.0f);
}

void EndConversation(bool quiet, bool touchWorld = true) {
    if (touchWorld) Stage(g_targetRef, false);  // never run script lines while a save is loading
    else g_dialogueHold = 0;
    if (g_pending == Pending::Mic) IpcSend(BasePayload("cancel_microphone_listen") + "}");
    CancelActive();
    StopAllLines(touchWorld);
    g_pending = Pending::None;
    g_micDeadlineMs = 0;
    g_targetRef = 0;
    if (g_micMode) g_listenAfterReply = true;
    else g_listenAfterReply = false;
    g_listenMode = g_listenWanted;
    g_sceneGroup.clear();
    g_sceneRound = 0;
    g_radiantRounds = 0;
    g_offered.clear();
    g_requested.clear();
    if (!quiet) HudMessage("Conversation ended.", 1.5f);
}

void StartMicListen() {
    Begin(Pending::Mic, BasePayload("listen_for_speech") + ",\"timeout\":12}");
    // The daemon advertises a twelve-second capture window. Keep a small
    // transport grace period, then fail visibly instead of leaving Mic pending.
    g_micDeadlineMs = NowMs() + 15000;
    Log("Mic: sent listen_for_speech request_id=%u timeout=12", g_requestId);
    if (g_cfg.micReadyIcon) HudMessage("Listening... speak now", 2.5f);
}

bool JsonFlag(const JsonValue& v, bool fallback) {
    std::string t = Lower(v.Str(""));
    if (t == "true" || t == "1" || t == "yes" || t == "on") return true;
    if (t == "false" || t == "0" || t == "no" || t == "off") return false;
    return v.Num(fallback ? 1.0 : 0.0) != 0.0;
}

bool ContainsWord(const std::string& hay, const std::string& word) {
    if (word.size() < 3) return false;
    for (std::size_t pos = hay.find(word); pos != std::string::npos; pos = hay.find(word, pos + 1)) {
        bool startOk = pos == 0 || !std::isalnum(static_cast<unsigned char>(hay[pos - 1]));
        std::size_t end = pos + word.size();
        bool endOk = end >= hay.size() || !std::isalnum(static_cast<unsigned char>(hay[end]));
        if (startOk && endOk) return true;
    }
    return false;
}

// Who hears a microphone line (Sentient Morrowind 4.2 parity): a nearby actor the player names aloud;
// otherwise the crosshair actor (always in "look" mode, or when there is no partner); otherwise the
// current partner; otherwise the nearest living actor in front of the player.
bool PickMicTarget(const std::string& said, ActorInfo& out) {
    static const char* kNotNames[] = {"the", "mr.", "mrs.", "mister", "miss", "old", "young", "big", "little", "ncr", "doc"};
    std::string low = Lower(said);
    for (const ActorInfo& a : NearbyActors(1500.0f, 32)) {
        if (a.dead) continue;
        std::string disp = Lower(DisplayActorName(a));
        if (auto paren = disp.find(" ("); paren != std::string::npos) disp = disp.substr(0, paren);
        std::stringstream words(disp);
        std::string w;
        while (words >> w) {
            bool skip = false;
            for (const char* bad : kNotNames) skip = skip || w == bad;
            if (!skip && ContainsWord(low, w)) {
                out = a;
                Log("Mic: addressed by name '%s' -> %s (%08X) dist=%.0f", w.c_str(), a.name.c_str(), a.refId, a.distance);
                return true;
            }
        }
    }
    TESObjectREFR* look = CrosshairRef();
    ActorInfo lookInfo;
    bool haveLook = look && IsLivingActor(look) && Describe(look, lookInfo) && !lookInfo.dead;
    if (haveLook && (g_cfg.micTargetLook || !g_targetRef)) {
        out = lookInfo;
        Log("Mic: crosshair -> %s (%08X)", lookInfo.name.c_str(), lookInfo.refId);
        return true;
    }
    if (CurrentTarget(out)) return true;
    if (haveLook) {
        out = lookInfo;
        return true;
    }
    // Joining an overheard scene: answer whoever spoke last (F7 no longer picks them while they talk).
    if (LastSpeakerRefId() && FindActor(LastSpeakerRefId(), out) && !out.dead && out.distance <= 900.0f) {
        Log("Mic: last speaker -> %s (%08X) dist=%.0f", out.name.c_str(), out.refId, out.distance);
        return true;
    }
    TESObjectREFR* nearest = NearestActor(650.0f);
    if (nearest && Describe(nearest, out) && !out.dead) {
        Log("Mic: acquired %s (%08X) dist=%.0f for dialogue", out.name.c_str(), out.refId, out.distance);
        return true;
    }
    return false;
}

std::string ParticipantsJson(const std::vector<ActorInfo>& group) {
    TESObjectREFR* player = Player();
    std::string parts = "[";
    for (size_t i = 0; i < group.size(); ++i) {
        const ActorInfo& a = group[i];
        if (i) parts += ",";
        parts += "{\"id\":" + JsonStr(FormIdHex(a.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(a.refId)) +
                 ",\"instance_id\":" + JsonStr(FormIdHex(a.refId)) + ",\"name\":" + JsonStr(a.name) +
                 ",\"race\":" + JsonStr(a.race) + ",\"gender\":" + JsonStr(a.female ? "female" : "male") +
                 ",\"class\":" + JsonStr(a.className) +
                 ",\"voice_type\":" + JsonStr(a.voiceTypeId ? FormIdHex(a.voiceTypeId) : "") +
                 ",\"faction\":" + JsonStr(a.primaryFaction) + ",\"level\":" + std::to_string(a.level) +
                 ",\"type\":" + JsonStr(a.creature ? "Creature" : "NPC") +
                 ",\"distance_to_player\":" + std::to_string(static_cast<int>(a.distance)) +
                 ",\"los_to_player\":" + (Detects(a.ref, player) ? "true" : "false") +
                 ",\"detected_player\":" + (PrivacyDetected(a, player) ? "true" : "false") +
                 ",\"privacy_tier\":" + JsonStr(PrivacyTier(a, player)) + "}";
    }
    return parts + "]";
}

// --- Conversation circles (2026-12-07, the user: "they are talking from so far away ... look at this as a whole").
// An overheard conversation is between people who are really together: settled (seated, or standing still for a
// moment rather than walking past each other), within talking distance of everyone else in it, on the same floor,
// and it starts only where the player hears it. The scene then belongs to that circle and only its people end it: when
// one walks off, leaves the others, fights or sleeps, the AI stops writing it and its waiting lines are not said.
// The player walking away does not end it ("if I walk away a conversation shouldn't stop ... it should work like
// normal: if I get too far away it slowly goes quiet and if I come back I can hear them again"): each line is said by
// its NPC in the world, the game's own 3D sound fades it with distance, and its words show only while the player hears.
constexpr float kCircleUnits = 300.0f;         // everyone in one conversation is within this of everyone else
constexpr float kCircleFloorUnits = 120.0f;    // ... and on the same floor
constexpr float kSettledUnits = 48.0f;         // moved less than this ...
constexpr std::uint64_t kSettledMs = 2500;     // ... for this long: settled, not walking past
constexpr float kWalkedOffUnits = 220.0f;      // a member this far from where the scene began has walked off

bool LineHeard(std::uint32_t speakerRef, Hearing& why);
void HoldActor(std::uint32_t id);
void ReleaseHeldActors();
void FaceCircle();

struct Track {
    float x = 0.0f, y = 0.0f, z = 0.0f;
    std::uint64_t still = 0;  // since when the actor has stayed within kSettledUnits of (x, y, z)
    std::uint64_t seen = 0;
};
std::map<std::uint32_t, Track> g_tracks;
std::uint64_t g_nextTrackAt = 0;

void TrackActors(std::uint64_t now) {
    if (now < g_nextTrackAt) return;
    g_nextTrackAt = now + 400;
    for (const ActorInfo& a : NearbyActors(kOutOfHearingUnits, 64)) {
        if (!a.ref) continue;
        const float x = a.ref->position.x, y = a.ref->position.y, z = a.ref->position.z;
        Track& t = g_tracks[a.refId];
        const float dx = x - t.x, dy = y - t.y, dz = z - t.z;
        if (!t.seen || dx * dx + dy * dy + dz * dz > kSettledUnits * kSettledUnits) {
            t.x = x;
            t.y = y;
            t.z = z;
            t.still = now;
        }
        t.seen = now;
    }
    for (auto it = g_tracks.begin(); it != g_tracks.end();) {
        if (now - it->second.seen > 10000) it = g_tracks.erase(it);
        else ++it;
    }
}

// Seated, or standing still for a moment: someone holding a conversation, not someone walking past.
bool Settled(const ActorInfo& a, std::uint64_t now) {
    if (!a.ref) return false;
    if (UsingFurniture(a.ref)) return true;
    const auto it = g_tracks.find(a.refId);
    return it != g_tracks.end() && now - it->second.seen <= 1500 && now - it->second.still >= kSettledMs;
}

// Within talking distance of each other and on the same floor.
bool Together(const ActorInfo& a, const ActorInfo& b, float slack = 0.0f) {
    if (!a.ref || !b.ref) return false;
    try {
        const float dz = a.ref->position.z - b.ref->position.z;
        return (dz < 0.0f ? -dz : dz) <= kCircleFloorUnits && ActorDistance(a.ref, b.ref) <= kCircleUnits + slack;
    } catch (...) {
        return false;
    }
}

struct CirclePos {
    float x = 0.0f, y = 0.0f;
};
struct SceneCircle {
    std::uint32_t request = 0;                          // the scene request the circle belongs to
    std::vector<std::uint32_t> cast;                    // who is in the conversation
    std::map<std::uint32_t, CirclePos> start;           // where each of them stood when it began
    std::vector<std::vector<std::uint32_t>> offered;    // every circle offered to the AI's director with the request
    const void* place = nullptr;                        // the player's place when it began (a door leaves it behind)
    std::uint32_t anchor = 0;                           // a forced conversation: whom the others walk over to
    std::set<std::uint32_t> coming;                     // ... who is still on the way
    std::uint64_t comeBy = 0;                           // ... and by when (someone not there by then is left out)
    std::uint64_t nextCheck = 0;
    bool ended = false;
};
SceneCircle g_circle;

// Set by ForceConversation just before its scene is sent; the circle takes it over when it is bound.
struct ForcedCast {
    std::uint32_t anchor = 0;
    std::set<std::uint32_t> coming;
};
ForcedCast g_forcedCast;
constexpr std::uint64_t kComeByMs = 25000;

// After a conversation its people get on with their own business for a while before listen-in gathers them again:
// one scene, then their own packages (chained scenes kept the same people on the same topic and their own routines,
// a preacher's sermon or a dealer's table, never came back).
std::map<std::uint32_t, std::uint64_t> g_restUntil;

bool Resting(std::uint32_t refId, std::uint64_t now) {
    const auto it = g_restUntil.find(refId);
    return it != g_restUntil.end() && now < it->second;
}

void RestCast() {
    const std::uint64_t now = NowMs(), until = now + Secs(40, 60);
    for (auto it = g_restUntil.begin(); it != g_restUntil.end();) {
        if (now >= it->second) it = g_restUntil.erase(it);
        else ++it;
    }
    for (std::uint32_t id : g_circle.cast) g_restUntil[id] = until;
}

void BindCircleMember(const ActorInfo& a) {
    if (!a.ref || std::find(g_circle.cast.begin(), g_circle.cast.end(), a.refId) != g_circle.cast.end()) return;
    g_circle.cast.push_back(a.refId);
    g_circle.start[a.refId] = CirclePos{a.ref->position.x, a.ref->position.y};
}

// Everyone standing in a conversation stays put until it is over (SetRestrained 1; released when it ends: the user,
// 2026-12-07, "force the NPCs to do what we want"). A seated NPC keeps their seat and is never touched; the player's
// companions, and anyone the game itself already holds, are left alone.
void HoldMember(const ActorInfo& a) {
    if (!a.ref || a.dead || g_circle.coming.count(a.refId) || UsingFurniture(a.ref) || IsPlayerTeammate(a.ref) ||
        g_aiFollowers.count(a.refId) || Restrained(a.ref))
        return;
    HoldActor(a.refId);
}

void HoldCircle() {
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo a;
        if (FindActor(id, a)) HoldMember(a);
    }
    FaceCircle();
}

void BindSceneCircle(std::uint32_t request, const std::vector<ActorInfo>& cast,
                     const std::vector<std::vector<ActorInfo>>& offered = {}) {
    ForcedCast forced = std::move(g_forcedCast);
    g_forcedCast = ForcedCast{};
    ReleaseHeldActors();  // whoever the last conversation held goes back to what they were doing
    g_circle = SceneCircle{};
    if (!request || cast.size() < 2) return;
    g_circle.request = request;
    g_circle.place = PlayerPlacePtr();
    g_circle.anchor = forced.anchor;
    g_circle.coming = std::move(forced.coming);
    if (!g_circle.coming.empty()) g_circle.comeBy = NowMs() + kComeByMs;
    for (const ActorInfo& a : cast) BindCircleMember(a);
    for (const auto& g : offered) {
        std::vector<std::uint32_t> ids;
        for (const ActorInfo& a : g) ids.push_back(a.refId);
        g_circle.offered.push_back(std::move(ids));
    }
    HoldCircle();
    Log("Scene bound req=%u: %u people standing together, %u walking over, %u held", request,
        static_cast<unsigned>(g_circle.cast.size()), static_cast<unsigned>(g_circle.coming.size()),
        static_cast<unsigned>(g_heldActors.size()));
}

// The AI gave a line to someone outside the circle: they join if they stand with it, and when they belong to another
// circle offered with the request (the director switched groups), the scene moves to that circle.
bool AdmitToCircle(std::uint32_t refId) {
    ActorInfo who;
    if (!FindActor(refId, who) || !who.ref || who.dead) return false;
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo m;
        if (FindActor(id, m) && Together(who, m, 80.0f)) {
            BindCircleMember(who);
            HoldMember(who);
            FaceCircle();
            return true;
        }
    }
    for (const auto& ids : g_circle.offered) {
        if (std::find(ids.begin(), ids.end(), refId) == ids.end()) continue;
        ReleaseHeldActors();
        g_circle.cast.clear();
        g_circle.start.clear();
        g_circle.coming.clear();
        g_circle.anchor = 0;
        for (std::uint32_t id : ids) {
            ActorInfo m;
            if (FindActor(id, m)) BindCircleMember(m);
        }
        HoldCircle();
        Log("Scene req=%u moved to the group of %s", g_circle.request, DisplayActorName(who).c_str());
        return true;
    }
    return false;
}

// What becomes of a line of world talk. A remark, or a line of no scene under way, is said only if the player hears it
// when it comes up (the hearing rule). A line of a scene under way is said by its circle wherever the player is: heard,
// or out of earshot (said in the world all the same, and the game's 3D sound makes it quiet). Someone away from the
// circle does not join the conversation from across the room. A line of someone still walking over waits for them.
LineFate SceneLineFate(std::uint32_t speakerRef, std::uint32_t sceneRequest, Hearing& why) {
    const bool heard = LineHeard(speakerRef, why);
    if (!sceneRequest || sceneRequest != g_circle.request) return heard ? LineFate::Heard : LineFate::Dropped;
    if (g_circle.ended) return LineFate::Dropped;
    if (std::find(g_circle.cast.begin(), g_circle.cast.end(), speakerRef) == g_circle.cast.end() && !AdmitToCircle(speakerRef)) {
        why = Hearing::TooFar;
        return LineFate::Dropped;
    }
    if (g_circle.coming.count(speakerRef)) return LineFate::Waiting;
    return heard ? LineFate::Heard : LineFate::OutOfEarshot;
}

bool SceneStillRunning(std::uint32_t request) {
    return request && (g_pending == Pending::Listen || g_pending == Pending::Radiant) && g_requestId == request;
}

// The conversation is over where it stands: the AI stops writing it (and records only the lines that played), and
// its lines still waiting are not played. The line already playing finishes.
void EndSceneCircle(const std::string& why) {
    g_circle.ended = true;
    Log("Scene ended req=%u: %s", g_circle.request, why.c_str());
    if (SceneStillRunning(g_circle.request)) {
        CancelActive();
        g_pending = Pending::None;
    }
    DropSceneLines(g_circle.request);
    RestCast();
    ReleaseHeldActors();
    g_sceneGroup.clear();
    g_sceneRound = 0;
    g_radiantRounds = 0;
    const std::uint64_t next = NowMs() + Secs(3, 6);
    if (g_nextRadiantAt < next) g_nextRadiantAt = next;
}

// Someone walking over to a forced conversation: held once they are there (beside the anchor, or settled within
// talking distance of them); left out of it if they do not get there in time. False: the conversation is over.
bool CheckComing(std::uint64_t now) {
    if (g_circle.coming.empty()) return true;
    ActorInfo anchor;
    const bool anchorHere = FindActor(g_circle.anchor, anchor) && anchor.ref;
    for (auto it = g_circle.coming.begin(); it != g_circle.coming.end();) {
        const std::uint32_t id = *it;
        ActorInfo w;
        const bool found = FindActor(id, w) && w.ref && !w.dead;
        float apart = 1.0e9f;
        if (found && anchorHere) {
            try {
                apart = ActorDistance(w.ref, anchor.ref);
            } catch (...) {
            }
        }
        if (found && anchorHere && (apart <= kEarshotUnits || (Together(w, anchor) && Settled(w, now)))) {
            it = g_circle.coming.erase(it);
            g_circle.start[id] = CirclePos{w.ref->position.x, w.ref->position.y};
            HoldMember(w);
            FaceCircle();
            Log("Scene req=%u: %s joined the others (%.0f from %s)", g_circle.request, DisplayActorName(w).c_str(), apart,
                DisplayActorName(anchor).c_str());
            continue;
        }
        if (now >= g_circle.comeBy) {
            Log("Scene req=%u: %s did not get there; left out", g_circle.request,
                found ? DisplayActorName(w).c_str() : "someone");
            NoteGatherFailed(g_circle.anchor, id);
            g_circle.cast.erase(std::remove(g_circle.cast.begin(), g_circle.cast.end(), id), g_circle.cast.end());
            g_circle.start.erase(id);
            it = g_circle.coming.erase(it);
            continue;
        }
        ++it;
    }
    if (g_circle.cast.size() >= 2) return true;
    EndSceneCircle("nobody came over");
    return false;
}

void CheckSceneCircle(std::uint64_t now) {
    if (!g_circle.request || g_circle.ended || now < g_circle.nextCheck) return;
    g_circle.nextCheck = now + 400;
    if (!SceneStillRunning(g_circle.request) && !LinesPlaying()) {
        RestCast();
        ReleaseHeldActors();
        g_circle = SceneCircle{};  // the scene is over: whoever it held gets on with their business
        return;
    }
    // Only its people end a conversation; the player walking away does not. Through a door, or into another
    // worldspace, the player leaves them behind, as in the game itself.
    const void* place = PlayerPlacePtr();
    if (place && g_circle.place && place != g_circle.place) return EndSceneCircle("the player left");
    if (!CheckComing(now)) return;
    std::vector<ActorInfo> here;
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo cur;
        if (!FindActor(id, cur) || !cur.ref) continue;  // too far from the player to look at: still talking
        const std::string name = DisplayActorName(cur);
        if (cur.dead) return EndSceneCircle(name + " is dead");
        if (Sleeping(cur.ref) || InCombat(cur.ref)) return EndSceneCircle(name + " has other things to do");
        if (g_circle.coming.count(id)) continue;  // on the way over: neither walking off nor with the others yet
        const CirclePos& s = g_circle.start[id];
        const float dx = cur.ref->position.x - s.x, dy = cur.ref->position.y - s.y;
        if (dx * dx + dy * dy > kWalkedOffUnits * kWalkedOffUnits) return EndSceneCircle(name + " walked off");
        here.push_back(cur);
    }
    if (here.size() < 2) return;
    for (const ActorInfo& m : here) {
        bool withSomeone = false;
        for (const ActorInfo& o : here)
            if (o.refId != m.refId && Together(m, o, 150.0f)) {
                withSomeone = true;
                break;
            }
        if (!withSomeone) return EndSceneCircle(DisplayActorName(m) + " is no longer with the others");
    }
}

void SceneCircleTick() {
    const std::uint64_t now = NowMs();
    TrackActors(now);
    CheckSceneCircle(now);
}

std::vector<std::vector<ActorInfo>> CollectCandidateGroups(float maxRadius) {
    const std::uint64_t now = NowMs();
    std::vector<ActorInfo> candidates;
    for (const ActorInfo& a : NearbyActors(maxRadius, 64)) {
        if (!a.dead && a.ref && CreatureMaySpeak(a) && !Sleeping(a.ref) && !InCombat(a.ref) && Settled(a, now) &&
            !(g_listenMode && Resting(a.refId, now)))
            candidates.push_back(a);
    }
    std::vector<std::vector<ActorInfo>> groups;
    if (candidates.size() < 2) return groups;

    std::set<std::uint32_t> used;
    if (g_listenMode && g_sceneGroup.size() >= 2) {
        std::vector<ActorInfo> activeValid;
        for (const ActorInfo& prev : g_sceneGroup) {
            if (activeValid.size() >= 5) break;
            for (const ActorInfo& cur : candidates) {
                if (cur.refId == prev.refId && cur.distance <= maxRadius && used.insert(cur.refId).second) {
                    activeValid.push_back(cur);
                    break;
                }
            }
        }
        // The last cast is offered again only while it is still a circle (it used to be kept while each of them was
        // within 1400 units of the player, so two people who had walked to opposite ends of a room kept "talking").
        bool stillACircle = activeValid.size() >= 2;
        for (size_t i = 0; i < activeValid.size() && stillACircle; ++i)
            for (size_t k = i + 1; k < activeValid.size() && stillACircle; ++k)
                stillACircle = Together(activeValid[i], activeValid[k], 60.0f);
        if (stillACircle) groups.push_back(std::move(activeValid));
        else used.clear();
    }

    struct ClusterItem {
        std::vector<ActorInfo> actors;
        float minPlayerDist = 0.0f;
    };
    std::vector<ClusterItem> clusters;
    const float kPairDist = kCircleUnits;

    for (const ActorInfo& anchor : candidates) {
        if (used.count(anchor.refId)) continue;
        struct Neighbor {
            const ActorInfo* actor = nullptr;
            float pairDist = 0.0f;
        };
        std::vector<Neighbor> neighbors;
        for (const ActorInfo& other : candidates) {
            if (other.refId == anchor.refId || used.count(other.refId)) continue;
            float d = ActorDistance(anchor.ref, other.ref);
            // No line-of-sight raycasts from the plugin: a raycast from the main-loop hook is the suspected cause of
            // the first live-test crash (terrain read at 0x004CAE0F, 2026-11-24). Pair by distance instead.
            if (d <= kPairDist && Together(anchor, other)) {
                neighbors.push_back({&other, d});
            }
        }
        if (neighbors.empty()) continue;
        std::sort(neighbors.begin(), neighbors.end(), [](const Neighbor& x, const Neighbor& y) { return x.pairDist < y.pairDist; });
        ClusterItem cl;
        cl.actors.push_back(anchor);
        cl.minPlayerDist = anchor.distance;
        used.insert(anchor.refId);
        for (const Neighbor& nb : neighbors) {
            if (cl.actors.size() >= 5) break;
            // Everyone in a group is within talking distance of everyone else, not only of the anchor (two people
            // 550 units on either side of the anchor are 1100 apart and not in one conversation).
            bool together = true;
            for (size_t k = 1; k < cl.actors.size() && together; ++k) {
                float apart = kPairDist + 1.0f;
                try {
                    apart = ActorDistance(cl.actors[k].ref, nb.actor->ref);
                } catch (...) {
                }
                together = apart <= kPairDist && Together(cl.actors[k], *nb.actor);
            }
            if (!together) continue;
            used.insert(nb.actor->refId);
            cl.minPlayerDist = (std::min)(cl.minPlayerDist, nb.actor->distance);
            cl.actors.push_back(*nb.actor);
        }
        clusters.push_back(std::move(cl));
    }

    std::sort(clusters.begin(), clusters.end(),
              [](const ClusterItem& a, const ClusterItem& b) { return a.minPlayerDist < b.minPlayerDist; });
    for (ClusterItem& cl : clusters) {
        if (groups.size() >= 4) break;
        groups.push_back(std::move(cl.actors));
    }
    return groups;
}

std::vector<ActorInfo> CollectGroup(float radius, size_t minCount) {
    auto groups = CollectCandidateGroups(radius);
    if (!groups.empty() && groups[0].size() >= minCount) return groups[0];
    std::vector<ActorInfo> group;
    if (minCount <= 1) {
        for (const ActorInfo& a : NearbyActors(radius, 48)) {
            if (!a.dead) {
                group.push_back(a);
                break;
            }
        }
    }
    if (group.size() < minCount) group.clear();
    return group;
}

std::string CandidateGroupsJson(const std::vector<std::vector<ActorInfo>>& groups) {
    std::string out = "[";
    bool first = true;
    for (const auto& g : groups) {
        if (g.size() < 2) continue;
        if (!first) out += ",";
        first = false;
        out += ParticipantsJson(g);
    }
    return out + "]";
}

void ReleaseHeldActors() {
    if (!g_heldActors.empty()) Log("Released %u NPC(s) a conversation held", static_cast<unsigned>(g_heldActors.size()));
    for (std::uint32_t id : g_heldActors) {
        if (id != g_dialogueHold) LetGoOfLook(id);
        Run(Ref(id) + "SetRestrained 0");
        Run(Ref(id) + "evp");  // back to their own package at once
        if (id != g_dialogueHold) g_turnTo.erase(id);
    }
    g_heldActors.clear();
    g_heldReleaseAt = 0;
}

// NPCs a conversation held when the loaded save was made: the save keeps them restrained, so they are let go as soon
// as they are near the player again.
std::vector<std::uint32_t> g_releaseAfterLoad;
std::uint64_t g_nextReleaseCheck = 0;

void ReleaseAfterLoadTick(std::uint64_t now) {
    if (g_releaseAfterLoad.empty() || now < g_nextReleaseCheck) return;
    g_nextReleaseCheck = now + 1000;
    for (auto it = g_releaseAfterLoad.begin(); it != g_releaseAfterLoad.end();) {
        ActorInfo a;
        if (!FindActor(*it, a) || !a.ref) {
            ++it;
            continue;
        }
        if (Restrained(a.ref) && std::find(g_heldActors.begin(), g_heldActors.end(), *it) == g_heldActors.end()) {
            Run(Ref(*it) + "SetRestrained 0");
            Run(Ref(*it) + "evp");
            Log("Released %s: a conversation held them when the save was made", DisplayActorName(a).c_str());
        }
        it = g_releaseAfterLoad.erase(it);
    }
}

void HoldActor(std::uint32_t id) {
    if (std::find(g_heldActors.begin(), g_heldActors.end(), id) != g_heldActors.end()) return;
    Run(Ref(id) + "SetRestrained 1");
    g_heldActors.push_back(id);
}

bool HeldByUs(std::uint32_t id) {
    return id && (id == g_dialogueHold || std::find(g_heldActors.begin(), g_heldActors.end(), id) != g_heldActors.end());
}

// Everyone a conversation holds standing faces the middle of the others there: two people face each other, three
// or more stand in a ring. Someone still walking over is not faced until they get there.
void FaceCircle() {
    std::vector<std::pair<std::uint32_t, TESObjectREFR*>> here;
    for (std::uint32_t id : g_circle.cast) {
        if (g_circle.coming.count(id)) continue;
        if (TESObjectREFR* ref = LoadedActorRef(id)) here.emplace_back(id, ref);
    }
    for (const auto& m : here) {
        if (!HeldByUs(m.first) || UsingFurniture(m.second)) continue;
        float sx = 0.0f, sy = 0.0f;
        int n = 0;
        for (const auto& o : here) {
            if (o.first == m.first || !SamePlace(m.second, o.second)) continue;
            sx += o.second->position.x;
            sy += o.second->position.y;
            ++n;
        }
        if (n) TurnToward(m.first, m.second, sx / static_cast<float>(n), sy / static_cast<float>(n));
    }
}

// Each frame of a conversation: a held NPC still turning takes the next step, and the head of everyone in it
// (talking or listening, standing or seated, or talking with the player) stays within 35 degrees of their body.
std::uint64_t g_nextTurnStep = 0, g_nextHeadClamp = 0;
std::map<std::uint32_t, std::uint64_t> g_clampLogAt;  // at most one log line per NPC every 3 s

void ConversationHeadsTick(std::uint64_t now) {
    if (!g_turnTo.empty() && now >= g_nextTurnStep) {
        g_nextTurnStep = now + kTurnStepMs;
        for (auto it = g_turnTo.begin(); it != g_turnTo.end();) {
            TESObjectREFR* ref = HeldByUs(it->first) ? LoadedActorRef(it->first) : nullptr;
            if (!ref || UsingFurniture(ref) || --it->second.stepsLeft < 0) {
                it = g_turnTo.erase(it);
                continue;
            }
            const float current = ref->rotZ * 57.2957795f;
            const float delta = std::remainder(it->second.heading - current, 360.0f);
            const bool last = std::fabs(delta) <= kTurnStepDegrees;
            float next = last ? it->second.heading : current + (delta > 0.0f ? kTurnStepDegrees : -kTurnStepDegrees);
            if (next < 0.0f) next += 360.0f;
            if (next >= 360.0f) next -= 360.0f;
            char angle[32];
            std::snprintf(angle, sizeof(angle), "%.1f", next);
            // NVSE's expression parser (eval) takes an axis as a string; quoted, it parses without a warning.
            const bool ran = Run(Ref(it->first) + "SetAngle \"Z\" " + angle);
            if (last || !ran) it = g_turnTo.erase(it);
            else ++it;
        }
    }
    if (now < g_nextHeadClamp) return;
    g_nextHeadClamp = now + 50;
    std::set<std::uint32_t> ids(g_heldActors.begin(), g_heldActors.end());
    if (g_circle.request && !g_circle.ended) ids.insert(g_circle.cast.begin(), g_circle.cast.end());
    for (std::uint32_t id : {g_dialogueHold, g_targetRef, g_gazeSpeaker, g_gazeTarget})
        if (id && id != 0x14) ids.insert(id);
    for (std::uint32_t id : ids) {
        TESObjectREFR* ref = LoadedActorRef(id);
        if (ref && ClampActorHeadTrack(ref) && now >= g_clampLogAt[id]) {
            g_clampLogAt[id] = now + 3000;
            Log("Head clamp: %08X turned its head past 35 degrees; let go", id);
        }
    }
}

void GatherReset(bool release) {
    if (release) ReleaseHeldActors();
    g_gather = GatherState{};
}

void SendSceneGroup(Pending kind, const char* command, const std::vector<ActorInfo>& group);

// Pick an anchor within earshot and recruit 1-2 free NPCs from up to 1500 units away.
bool TryGather(std::uint64_t now) {
    std::vector<ActorInfo> nearby = NearbyActors(2600.0f, 64);
    const ActorInfo* anchor = nullptr;
    for (const ActorInfo& a : nearby) {
        if (a.dead || !a.ref || Sleeping(a.ref) || !CreatureMaySpeak(a) || a.distance > 1000.0f || a.refId == g_targetRef) continue;
        if (!anchor || a.distance < anchor->distance) anchor = &a;
    }
    if (!anchor) return false;
    std::vector<std::pair<float, const ActorInfo*>> pool;
    for (const ActorInfo& a : nearby) {
        if (&a == anchor || a.dead || !CreatureMaySpeak(a) || a.refId == g_targetRef) continue;
        float d = ActorDistance(a.ref, anchor->ref);
        if (d > 0.0f && d <= 1500.0f) pool.push_back({d, &a});
    }
    if (pool.empty()) return false;
    std::sort(pool.begin(), pool.end(), [](const auto& x, const auto& y) { return x.first < y.first; });
    int want = Rand(1, (std::min)(2, static_cast<int>(pool.size())));
    if (!anchor->ref || Sleeping(anchor->ref)) return false;
    g_gather = GatherState{};
    g_gather.anchor = anchor->refId;
    g_gather.startedAt = now;
    g_gather.deadline = now + 25000;
    bool any = false;
    for (int i = 0; i < want; ++i) {
        const ActorInfo* w = pool[i].second;
        if (!w || !w->ref || w->dead || Sleeping(w->ref)) continue;
        const bool fighting = InCombat(anchor->ref) || InCombat(w->ref);
        if (pool[i].first <= kEarshotUnits) {
            g_gather.walkers.push_back(w->refId);
            g_gather.arrived.insert(w->refId);
            any = true;
            Log("Gather: %s stays beside %s (%.0f)", w->name.c_str(), anchor->name.c_str(), pool[i].first);
        } else if (!fighting && !UsingFurniture(w->ref) && pool[i].first <= 1500.0f && SameInteriorCell(anchor->ref, w->ref)) {
            if (GatherPairCooling(anchor->refId, w->refId)) {
                Log("Gather: pair %s/%s cooling off after a failed walk", w->name.c_str(), anchor->name.c_str());
                continue;
            }
            g_gather.walkers.push_back(w->refId);
            g_gather.walkerDist[w->refId] = pool[i].first;
            Run(Ref(w->refId) + "StartConversation " + FormIdHex(anchor->refId) + " SentMeet");
            any = true;
            Log("Gather: %s walks to %s, who stays put (%.0f, interior)", w->name.c_str(), anchor->name.c_str(), pool[i].first);
        }
    }
    if (!any) {
        g_gather = GatherState{};
        return false;
    }
    Log("Gather: anchor %s (%08X) dist=%.0f, %d walker(s), nearest %.0fu away", anchor->name.c_str(), anchor->refId,
        anchor->distance, want, pool[0].first);
    return true;
}

void GatherTick(std::uint64_t now) {
    ActorInfo anchor;
    if (!FindActor(g_gather.anchor, anchor) || anchor.dead || anchor.distance > 1600.0f) {
        Log("Gather: anchor gone or out of earshot; scene dropped");
        GatherReset(true);
        return;
    }
    bool everyone = true;
    bool stillMoving = false;
    std::vector<ActorInfo> cast{anchor};
    for (std::uint32_t id : g_gather.walkers) {
        ActorInfo a;
        if (!FindActor(id, a) || a.dead || !a.ref || !anchor.ref) continue;
        float d = ActorDistance(a.ref, anchor.ref);
        if (Sleeping(a.ref)) continue;
        if (d <= kEarshotUnits || g_gather.arrived.count(id)) {
            if (g_gather.arrived.insert(id).second)
                Log("Gather: %s arrived (%.0fu from anchor) without moving the anchor", a.name.c_str(), d);
            cast.push_back(a);
        } else {
            everyone = false;
            const auto prev = g_gather.walkerDist.find(id);
            const float last = prev == g_gather.walkerDist.end() ? d : prev->second;
            const float delta = d > last ? d - last : last - d;
            if (delta >= 30.0f) {
                stillMoving = true;
                g_gather.walkerDist[id] = d;
            }
        }
    }
    if (!everyone && now >= g_gather.deadline && stillMoving && g_gather.startedAt != 0 && now - g_gather.startedAt < 90000) {
        g_gather.deadline = now + 15000;
        Log("Gather: walker still moving; wait extended");
        return;
    }
    if (!everyone && now < g_gather.deadline) return;
    if (cast.size() < 2) {
        Log("Gather: nobody arrived within 25 s; scene dropped");
        for (std::uint32_t id : g_gather.walkers) NoteGatherFailed(anchor.refId, id);
        GatherReset(true);
        return;
    }
    Log("Gather: %u actors met; starting the conversation", static_cast<unsigned>(cast.size()));
    GatherReset(false);
    g_sceneRound = 0;
    g_radiantRounds = 1;
    SendSceneGroup(Pending::Radiant, "radiant_conversation", cast);
}

bool GroupHeard(const std::vector<ActorInfo>& group);

// --- Forced conversations (2026-12-07, the user: "FORCE THE NPCS TO DO WHAT WE WANT", "2-5 NPCs", and the time to
// start one "as low as possible"). With listen-in on and no circle already talking where the player hears it, the mod
// makes one: the nearest NPC the player hears stays where they are and one to four others join, those already beside
// them or seated within talking distance from where they are, anyone else standing by walking over (StartConversation
// <anchor> SentMeet). The scene is asked for at once, so the AI writes while they walk; a line of someone still on the
// way waits for them. Seated NPCs keep their seats, the player's companions are left alone, and everyone standing is
// held until the conversation ends (HoldCircle).
constexpr float kForceAnchorUnits = 1000.0f;  // the anchor: the nearest NPC the player hears, within this
constexpr float kForceWalkUnits = 1200.0f;    // others walk over from up to this far from the anchor

bool FreeToTalk(const ActorInfo& a, std::uint64_t now) {
    return a.ref && !a.dead && !a.creature && CreatureMaySpeak(a) && !Sleeping(a.ref) && !InCombat(a.ref) &&
           a.refId != g_targetRef && !IsPlayerTeammate(a.ref) && !g_aiFollowers.count(a.refId) && !Resting(a.refId, now);
}

bool ForceConversation(std::uint64_t now) {
    const std::vector<ActorInfo> nearby = NearbyActors(kForceAnchorUnits + kForceWalkUnits, 64);
    const ActorInfo* anchor = nullptr;
    for (const ActorInfo& a : nearby)
        if (a.distance <= kForceAnchorUnits && (!anchor || a.distance < anchor->distance) && FreeToTalk(a, now) &&
            PlayerHears(a.ref, kOverhearUnits) == Hearing::Heard)
            anchor = &a;
    if (!anchor) return false;
    struct Pick {
        const ActorInfo* who;
        float apart;
        bool walks;
    };
    std::vector<Pick> pool;
    for (const ActorInfo& a : nearby) {
        if (&a == anchor || !FreeToTalk(a, now)) continue;
        float apart = 0.0f;
        try {
            apart = ActorDistance(a.ref, anchor->ref);
        } catch (...) {
            continue;
        }
        if (apart <= kEarshotUnits && Together(a, *anchor)) {
            pool.push_back({&a, apart, false});  // already beside them
        } else if (UsingFurniture(a.ref)) {
            if (Together(a, *anchor)) pool.push_back({&a, apart, false});  // joins from their seat
        } else if (apart <= kForceWalkUnits && !Restrained(a.ref) && SamePlace(a.ref, anchor->ref) &&
                   !GatherPairCooling(anchor->refId, a.refId)) {
            pool.push_back({&a, apart, true});
        }
    }
    if (pool.empty()) return false;
    std::sort(pool.begin(), pool.end(), [](const Pick& x, const Pick& y) {
        return x.walks != y.walks ? !x.walks : x.apart < y.apart;  // those already there first, then the nearest
    });
    const int others = Rand(1, (std::min)(4, static_cast<int>(pool.size())));
    std::vector<ActorInfo> cast{*anchor};
    ForcedCast forced;
    forced.anchor = anchor->refId;
    for (int i = 0; i < others; ++i) {
        cast.push_back(*pool[i].who);
        if (pool[i].walks) forced.coming.insert(pool[i].who->refId);
    }
    for (std::uint32_t id : forced.coming) Run(Ref(id) + "StartConversation " + FormIdHex(anchor->refId) + " SentMeet");
    Log("Forced conversation: %s (%.0f from the player) and %d other(s), %u walking over", anchor->name.c_str(),
        anchor->distance, others, static_cast<unsigned>(forced.coming.size()));
    g_forcedCast = std::move(forced);
    g_sceneRound = 0;
    SendSceneGroup(Pending::Listen, "listen_to_conversation", cast);
    return true;
}

void SendScene(Pending kind, const char* command, bool isContinue, bool fromKey = false) {
    std::string prev = "[";
    for (size_t i = 0; i < g_sceneGroup.size(); ++i) prev += (i ? "," : "") + JsonStr(FormIdHex(g_sceneGroup[i].baseId));
    prev += "]";
    auto candidateGroups = CollectCandidateGroups(kOverhearUnits);
    candidateGroups.erase(std::remove_if(candidateGroups.begin(), candidateGroups.end(),
                                         [](const std::vector<ActorInfo>& g) { return !GroupHeard(g); }),
                          candidateGroups.end());
    std::vector<ActorInfo> group;
    if (!candidateGroups.empty()) group = candidateGroups[0];
    else if (kind == Pending::Listen && ForceConversation(NowMs())) return;  // gathered a conversation and sent it
    else group = CollectGroup(kOverhearUnits, 1);
    if (!group.empty() && !GroupHeard(group)) group.clear();
    if (group.empty()) {
        // Nobody the player can hear. Listen-in is the player's switch and stays on; the tick looks again shortly.
        if (kind == Pending::Listen && fromKey) HudMessage("Nobody in earshot yet.", 2.0f);
        const std::uint64_t later = NowMs() + Secs(3, 5);
        if (g_nextRadiantAt < later) g_nextRadiantAt = later;
        return;
    }
    g_sceneGroup = group;
    g_sceneHeard.clear();
    Begin(kind, BasePayload(command) + ",\"participants\":" + ParticipantsJson(group) +
                    ",\"candidate_groups\":" + CandidateGroupsJson(candidateGroups) +
                    ",\"scene_round\":" + std::to_string(g_sceneRound) +
                    ",\"is_continue\":" + (isContinue ? "true" : "false") + ",\"previous_participants\":" + prev +
                    ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + HeardNearbyJson(kOverhearUnits) +
                    (isContinue ? "" : ",\"quick_start\":true") + "}");
    BindSceneCircle(g_requestId, group, candidateGroups);
    ++g_sceneRound;
}

void SendSceneGroup(Pending kind, const char* command, const std::vector<ActorInfo>& group) {
    g_sceneGroup = group;
    g_sceneHeard.clear();
    std::vector<std::vector<ActorInfo>> groups{group};
    // quick_start: the daemon skips its director's extra AI call; forced_cast: these people were gathered for it.
    const bool forced = g_forcedCast.anchor != 0;
    Begin(kind, BasePayload(command) + ",\"participants\":" + ParticipantsJson(group) +
                    ",\"candidate_groups\":" + CandidateGroupsJson(groups) + ",\"scene_round\":0,\"is_continue\":false" +
                    ",\"previous_participants\":[],\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" +
                    NearbyJson(1500.0f) + ",\"quick_start\":true" + (forced ? ",\"forced_cast\":true" : "") + "}");
    BindSceneCircle(g_requestId, group);
    ++g_sceneRound;
}

void OnTalk() {
    ShowPrivacyOnce();
    TESObjectREFR* cross = CrosshairRef();
    ActorInfo target;
    bool hasTarget = cross && IsLivingActor(cross) && Describe(cross, target) && target.distance <= 450.0f;
    if (!hasTarget) {
        TESObjectREFR* nearest = NearestActor(650.0f);
        hasTarget = nearest && Describe(nearest, target) && !target.dead;
    }
    if (hasTarget && (target.dead || !target.ref || Sleeping(target.ref))) hasTarget = false;
    const bool joining = g_gather.anchor != 0 || g_radiantRounds > 0 ||
                         (g_sceneGroup.size() >= 2 && (g_pending == Pending::Radiant || g_pending == Pending::Listen));
    const char* greet = joining ? "You were in a conversation. The player just stepped in. Pause and answer them."
                                : "Greet the player.";
    if (g_targetRef) {
        if (hasTarget && target.refId != g_targetRef) {
            EndConversation(true);
            g_radiantRounds = 0;
            SendDialogue(target, greet);
        } else {
            EndConversation(false);
        }
    } else if (hasTarget) {
        if (joining) g_radiantRounds = 0;
        SendDialogue(target, greet);
    } else if (g_listenMode || LinesPlaying() || g_pending != Pending::None) {
        EndConversation(false);
    }
}

void OnMic() {
    ShowPrivacyOnce();
    if (g_micMode) {
        const bool cancelListen = (g_pending == Pending::Mic);
        g_micMode = false;
        if (cancelListen) {
            IpcSend(BasePayload("cancel_microphone_listen") + "}");
            IpcCancel();
            g_pending = Pending::None;
            g_micDeadlineMs = 0;
        }
        Log("Mic: off (cancelled in-flight listen=%d)", cancelListen ? 1 : 0);
        HudMessage("Mic off.", 1.5f);
        return;
    }
    // Turning the mic on never cuts anyone off. Fallout 3, 2026-12-07: F7 while Buck was talking threw his
    // second line away; Vegas did the same (StopAllLines below). A scene being written or voiced finishes and
    // the mic opens right after it; who hears the player is settled when they speak (PickMicTarget).
    if (!g_targetRef && (IsSceneKind(g_pending) || LinesPlaying())) {
        g_micMode = true;
        g_listenAfterReply = true;
        Log("Mic: on; opens after the scene (pending=%d linesPlaying=%d)", static_cast<int>(g_pending), LinesPlaying() ? 1 : 0);
        HudMessage("Mic on: listening when they finish.", 2.0f);
        return;
    }
    if (!g_targetRef) {
        // Joining an overheard scene: talk to whoever spoke last, else the nearest person.
        ActorInfo a;
        bool found = (LastSpeakerRefId() && FindActor(LastSpeakerRefId(), a) && !a.dead && a.distance <= 900.0f);
        if (!found) {
            TESObjectREFR* nearest = NearestActor(650.0f);
            found = nearest && Describe(nearest, a) && !a.dead;
        }
        if (found) {
            g_listenMode = false;
            g_sceneGroup.clear();
            StopAllLines();
            Stage(a.refId, true);
            g_targetRef = a.refId;
            g_targetName = DisplayActorName(a);
            g_targetVoice = a.voiceTypeId;
        }
    }
    g_micMode = true;
    HudMessage("Mic on (hands-free).", 1.5f);
    if (g_pending == Pending::None && !LinesPlaying()) StartMicListen();
    else {
        g_listenAfterReply = true;
        Log("Mic: listen deferred pending=%d linesPlaying=%d", g_pending != Pending::None ? 1 : 0,
            LinesPlaying() ? 1 : 0);
    }
}

void OnListen() {
    ShowPrivacyOnce();
    if (g_listenMode) {
        g_listenWanted = false;
        g_listenMode = false;
        HudMessage("Listen-in off.", 1.5f);
        return;
    }
    if (g_targetRef) EndConversation(true);
    g_listenWanted = true;
    g_listenMode = true;
    g_sceneRound = 0;
    g_sceneGroup.clear();
    HudMessage("Listen-in on: you will overhear nearby talk.", 2.0f);
    SendScene(Pending::Listen, "listen_to_conversation", false, true);
}

// O: speak to NPCs (Morrowind parity). The player's character says one line written from their race,
// class, memories and what just happened; a nearby NPC who heard it may answer and becomes the partner.
// With nobody around it is a line said aloud. The daemon's player_speak handler writes both lines.
void OnPlayerSpeak() {
    ShowPrivacyOnce();
    if (g_pending == Pending::Dialogue || g_pending == Pending::PlayerSpeak || g_pending == Pending::Describe) return;
    if (g_pending == Pending::Mic) {
        IpcSend(BasePayload("cancel_microphone_listen") + "}");
        g_micDeadlineMs = 0;
        if (g_micMode) g_listenAfterReply = true;
    }
    QuietWorldTalk(kPlayerQuietMs);
    // The line is said TO one exact person: the one in the crosshair (450 units), else the partner. Sent by
    // ref, because a base id is shared by same-named NPCs; the AI makes that person the one who answers.
    ActorInfo partner;
    TESObjectREFR* cross = CrosshairRef();
    const bool aimed = (cross && IsLivingActor(cross) && Describe(cross, partner) && !partner.dead && partner.distance <= 450.0f) ||
                       CurrentTarget(partner);
    const std::string partnerId = aimed ? FormIdHex(partner.baseId) : std::string();
    const std::string targetRef = aimed ? FormIdHex(partner.refId) : std::string();
    Begin(Pending::PlayerSpeak, BasePayload("player_speak") + ",\"mode\":\"player_speak\",\"prompt\":\"__AUTO_SPEAK__\",\"npc\":" +
                                    JsonStr(PlayerName()) + ",\"npc_id\":\"player\",\"entity_type\":\"Player\",\"partner_id\":" +
                                    JsonStr(partnerId) + ",\"target_ref_id\":" + JsonStr(targetRef) +
                                    ",\"player_data\":" + PlayerDataJson() +
                                    ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    HudMessage(PlayerName() + " is thinking...", 1.5f);
}

void OnDescribe() {
    Begin(Pending::Describe, BasePayload("dialogue") + ",\"prompt\":\"Describe what you observe in the immediate vicinity.\",\"npc\":\"Narrator\"," +
                                 "\"npc_id\":\"Narrator\",\"entity_type\":\"NPC\",\"intelligence\":\"50\",\"system_prompt\":\"\",\"player_data\":" +
                                 PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    HudMessage("Observing scene... (logged to Sentient journal)", 1.5f);
    try {
        std::ofstream journal(GameRoot() + "Data\\NVSE\\Plugins\\Sentient\\journal.jsonl", std::ios::app);
        if (journal) {
            journal << "{\"cell\":" << JsonStr(CellName()) << ",\"time\":" << JsonStr(GameTimeText())
                    << ",\"weather\":" << JsonStr(WeatherText()) << "}\n";
        }
    } catch (...) {
    }
}

std::string ItemNames(const std::vector<Item>& items) {
    std::string out;
    for (const Item& it : items) out += (out.empty() ? "" : ", ") + std::to_string(it.count) + " " + it.id;
    return out;
}

void OnAcceptOrDecline(bool accept) {
    ActorInfo target;
    bool haveTarget = CurrentTarget(target);
    std::vector<Item>& list = !g_requested.empty() ? g_requested : g_offered;
    if (list.empty()) return;
    bool requested = !g_requested.empty();
    std::string names = ItemNames(list);
    if (accept) {
        for (const Item& it : list) {
            std::string fid = LookupItemFormId(it.id);
            if (fid.empty()) {
                HudMessage("Unknown item: " + it.id, 2.5f);
                continue;
            }
            std::string n = std::to_string(it.count);
            if (requested) {
                Run("player.RemoveItem " + fid + " " + n);
                if (haveTarget) Run(Ref(target.refId) + "AddItem " + fid + " " + n);
            } else {
                Run("player.AddItem " + fid + " " + n);
                if (haveTarget) Run(Ref(target.refId) + "RemoveItem " + fid + " " + n);
            }
        }
    }
    HudMessage(std::string(accept ? (requested ? "Handed over " : "Accepted ") : (requested ? "Refused to give " : "Declined ")) + names, 2.5f);
    g_requested.clear();
    g_offered.clear();
    if (!haveTarget) return;
    std::string prompt = accept ? (requested ? "The player handed over " + names + " to you." : "The player accepted " + names + " from you.")
                                : (requested ? "The player refused to give you " + names + "." : "The player declined " + names + " offered by you.");
    SendDialogue(target, prompt);
}

// As in Sentient Morrowind: the player joins the speaker's faction at rank 0, or gains one rank in it.
// The AI names the faction by its hex ID or its name, as sent in the snapshot's faction lists.
void JoinOrPromote(bool promote, const std::string& key, std::uint32_t actorRef) {
    if (key.empty()) return;
    std::string name;
    int npcRank = -1;
    std::uint32_t facId = 0;
    for (const ActorInfo& a : NearbyActors(2200.0f, 48)) {
        if (a.refId == actorRef) {
            facId = FindFaction(a.ref, key, name, npcRank);
            break;
        }
    }
    std::string playerFacName;
    int playerRank = -1;
    std::uint32_t playerFac = FindFaction(Player(), facId ? FormIdHex(facId) : key, playerFacName, playerRank);
    if (!facId) {
        facId = playerFac;
        name = playerFacName;
    }
    if (!facId) {
        Log("Faction action ignored: '%s' is not a faction of the speaker or the player", key.c_str());
        return;
    }
    std::string fid = FormIdHex(facId);
    if (!promote) {
        if (playerRank < 0) Run("player.AddToFaction " + fid + " 0");
        HudMessage("Joined faction: " + name, 3.0f);
    } else {
        if (playerRank < 0) Run("player.AddToFaction " + fid + " 1");
        else Run("player.ModFactionRank " + fid + " 1");
        HudMessage("Promoted in " + name + "!", 3.0f);
    }
}

void ApplyActions(const JsonValue& actions, std::uint32_t actorRef) {
    if (!actorRef) return;
    std::string r = Ref(actorRef);
    for (const JsonValue& a : actions.items) {
        std::string kind = a["action"].Str();
        int value = static_cast<int>(a["value"].Num());
        if (kind == "negotiated_truce") {
            ActorInfo who;
            if (value < 0 || value > 999 || Lower(a["ref"].Str()) != Lower(FormIdHex(actorRef)) ||
                !FindActor(actorRef, who) || !CanParleyWith(who)) continue;
            const int funds = MoneyInHand();
            if (value > funds) {
                HudMessage("You do not have the offered money.", 3.0f);
                continue;
            }
            Stage(actorRef, false);
            Run(r + "StopCombat");
            if (InCombat(who.ref)) continue;
            if (value > 0) {
                Run("player.RemoveItem 0000000F " + std::to_string(value));
                if (funds - MoneyInHand() == value) Run(r + "AddItem 0000000F " + std::to_string(value));
            }
            HudMessage("Your opponent stopped fighting.", 3.0f);
            continue;
        }
        if (kind == "disposition") Run(r + "ModDisposition 00000014 " + std::to_string(value));
        else if (kind == "crime") Run("RewardKarma " + std::to_string(-std::abs(value)));
        else if (kind == "ai_combat") { Stage(actorRef, false); Run(r + "StartCombat 00000014"); }
        else if (kind == "ai_flee") { Stage(actorRef, false); Run(r + "SetAV Confidence 0"); Run(r + "StartCombat 00000014"); }
        else if (kind == "ai_follow") {
            ActorInfo who;
            if (FindActor(actorRef, who) && IsPlayerTeammate(who.ref)) {
                Log("Follow ignored: %08X already travels with the player (vanilla companion scripts own it)", actorRef);
            } else {
                Run(r + "SetPlayerTeammate 1");
                g_aiFollowers.insert(actorRef);
            }
        } else if (kind == "ai_stop_follow") {
            if (g_aiFollowers.erase(actorRef)) {
                Run(r + "SetPlayerTeammate 0");
                Run(r + "EvaluatePackage");
            } else {
                Log("Stop-follow ignored: %08X was not made a follower by Sentient", actorRef);
            }
        }
        // [FAME]/[INFAMY]: one point of New Vegas reputation (Cmd_AddReputation_Execute 0x005DDD10, high, reviewed).
        else if (kind == "reputation") {
            static const std::set<std::string> kAllowed = {"000F43DE", "000F43DD", "0011E662", "0011989B", "000FFAE8",
                                                           "00124AD1", "001558E6", "00118F61", "00116F16", "00129A7A",
                                                           "00104C22", "00129A79", "000F2406"};
            std::string rep = a["rep_id"].Str();
            for (char& ch : rep) ch = static_cast<char>(std::toupper(static_cast<unsigned char>(ch)));
            int index = a["index"].Num() != 0.0 ? 1 : 0;
            if (kAllowed.count(rep)) {
                Run("player.AddReputation " + rep + " " + std::to_string(index) + " 1");
                HudMessage((index ? "Your fame grows with " : "Your infamy grows with ") + a["rep_name"].Str(rep), 2.5f);
            } else {
                Log("Reputation action ignored: '%s' is not a New Vegas reputation", rep.c_str());
            }
        }
        // [HEAL] service (Morrowind parity). Evidence: Cmd_RestoreActorValue_Execute, falloutnv-1.4.0.525 0x005BE080 (high, reviewed).
        else if (kind == "heal") { Run("player.RestoreActorValue Health 10000"); HudMessage("Your wounds are tended.", 2.0f); }
        // [TRAIN]: ModPCSkill (ModPCS) [Actor Value, Amount], no ref, in this exe's command table (2026-11-30).
        else if (kind == "train_skill") {
            std::string av;
            for (char ch : a["skill_av"].Str()) if (std::isalpha(static_cast<unsigned char>(ch))) av += ch;
            if (!av.empty()) { Run("ModPCS " + av + " 1"); HudMessage("Lesson learned: " + av + " +1", 2.5f); }
        }
        else if (kind == "create_note") HudMessage("Note: " + a["title"].Str(), 3.0f);
        else if (kind == "faction_join" || kind == "faction_promote") JoinOrPromote(kind == "faction_promote", a["faction_id"].Str(), actorRef);
        else if (kind == "organic_quest") HudMessage("Your Pip-Boy has been updated: " + a["title"].Str(), 3.0f);
        else if (kind == "complete_quest") HudMessage("Quest completed: " + a["title"].Str(), 3.0f);
    }
}

void ReadItems(const JsonValue& list, std::vector<Item>& out) {
    for (const JsonValue& it : list.items) {
        Item item{it["id"].Str(), static_cast<int>(it["count"].Num(1))};
        if (!item.id.empty()) out.push_back(item);
    }
}

// Finds which actor speaks a line: match composite base#ref, exact ref, base form, then custom/raw name.
// The ref id in a speaker id ("base#ref" or a bare ref), 0 if there is none.
std::uint32_t SpeakerRefOf(const std::string& sid) {
    const std::string hex = sid.substr(sid.find('#') == std::string::npos ? 0 : sid.find('#') + 1);
    if (hex.empty() || hex.size() > 8 || hex.find_first_not_of("0123456789abcdefABCDEF") != std::string::npos) return 0;
    return static_cast<std::uint32_t>(std::strtoul(hex.c_str(), nullptr, 16));
}

// `outside` (optional): when the speaker id names an actor who is loaded but not in `pool` (the AI cast someone
// the player has walked away from), that actor is looked up by ref and returned in it. Fallout 3 Megaton,
// 2026-12-07: Jenny Stahl's last line found nobody in the 2200-unit pool and played through the desktop.
const ActorInfo* SpeakerFor(const std::string& name, const std::string& speakerId, const std::vector<ActorInfo>& pool,
                            ActorInfo* outside = nullptr) {
    std::string sid = Lower(speakerId);
    if (!sid.empty()) {
        for (const ActorInfo& a : pool) {
            std::string bHex = Lower(FormIdHex(a.baseId));
            std::string rHex = Lower(FormIdHex(a.refId));
            if (sid == bHex + "#" + rHex || sid == rHex) return &a;
            if (auto pos = sid.find('#'); pos != std::string::npos && sid.substr(pos + 1) == rHex) return &a;
        }
        for (const ActorInfo& a : pool) {
            if (sid == Lower(FormIdHex(a.baseId))) return &a;
        }
        if (outside) {
            const std::uint32_t ref = SpeakerRefOf(sid);
            if (ref && FindActor(ref, *outside) && !outside->dead) return outside;
        }
    }
    std::string nameLow = Lower(name);
    if (!nameLow.empty()) {
        for (const ActorInfo& a : pool) {
            std::string disp = Lower(DisplayActorName(a));
            std::string raw = Lower(a.name);
            if (nameLow == disp || nameLow == raw) return &a;
            // With a speaker id the name is only a fallback: never let one person's generic name ("Goodsprings
            // Settler" inside "Ken Tucker (Goodsprings Settler)") hand the line to a different settler.
            if (!sid.empty() && disp == raw) continue;
            if ((!disp.empty() && (nameLow.find(disp) != std::string::npos || disp.find(nameLow) != std::string::npos)) ||
                (sid.empty() && !raw.empty() && (nameLow.find(raw) != std::string::npos || raw.find(nameLow) != std::string::npos)))
                return &a;
        }
    }
    return nullptr;
}

// Is this world-talk line heard? A conversation is heard where it happens: when the speaker has their back to the
// player (no line of sight their way) but someone standing with them is heard, the speaker is heard too.
bool LineHeard(std::uint32_t speakerRef, Hearing& why) {
    ActorInfo now;
    if (!FindActor(speakerRef, now) || !now.ref || now.dead || Sleeping(now.ref)) {
        why = Hearing::OtherPlace;
        return false;
    }
    why = PlayerHears(now.ref, kOutOfHearingUnits);
    if (why == Hearing::Heard) return true;
    if (why != Hearing::Blocked) return false;
    for (const ActorInfo& m : g_sceneGroup) {
        if (m.refId == speakerRef) continue;
        ActorInfo cur;
        if (!FindActor(m.refId, cur) || !cur.ref) continue;
        float apart = kTogetherUnits + 1.0f;
        try {
            apart = ActorDistance(now.ref, cur.ref);
        } catch (...) {
        }
        if (apart <= kTogetherUnits && PlayerHears(cur.ref, kOutOfHearingUnits) == Hearing::Heard) return true;
    }
    return false;
}

// Only conversations the player can hear: someone in the group with no wall or floor between them and the player.
bool GroupHeard(const std::vector<ActorInfo>& group) {
    for (const ActorInfo& a : group)
        if (a.ref && PlayerHears(a.ref, kOverhearUnits) == Hearing::Heard) return true;
    return false;
}

// Returns the ref id of the actor who will say the line (0: nobody found, or the line was dropped).
// worldTalk (barks, scenes): a line whose speaker is not loaded near the player is dropped. It used to play as a
// flat desktop WAV, so people in another cell were heard as if standing next to the player.
std::uint32_t QueueSentence(const JsonValue& s, const std::string& fallbackSpeaker, const std::vector<ActorInfo>& pool, bool toPlayer,
                            bool worldTalk = false, bool groupScene = false) {
    if (std::string notice = s["notice"].Str(); !notice.empty()) {
        Log("Voice notice: %s", notice.c_str());
        HudMessage(notice, 3.0f);
    }
    LineSpec line;
    line.speaker = s["speaker"].Str(fallbackSpeaker);
    if (line.speaker == "Narrator" || line.speaker == "Scene") line.speaker.clear();
    line.text = s["text"].Str();
    line.audioFile = s["audio_file"].Str();
    line.seconds = s["audio_duration"].Num();
    line.toPlayer = toPlayer;
    line.worldTalk = worldTalk;
    line.lineKey = s["line_key"].Str();
    if (groupScene) line.sceneRequest = g_requestId;
    if (!line.speaker.empty()) {
        ActorInfo outside;
        const ActorInfo* who = SpeakerFor(line.speaker, s["speaker_id"].Str(), pool, &outside);
        ActorInfo current;
        if (s["invited_companion"].Truthy()) {
            const std::string expected = Lower(s["speaker_id"].Str());
            if (!who || Lower(FormIdHex(who->refId)) != expected || who->dead || InCombat(who->ref)) {
                ReportLine(line.lineKey, LineFate::Dropped);
                return 0;
            }
        }
        if (!who && toPlayer && CurrentTarget(current)) who = &current;
        if (who) {
            if (!CreatureMaySpeak(*who)) {
                Log("Voice: %s skipped; creature speech is off", who->name.c_str());
                ReportLine(line.lineKey, LineFate::Dropped);
                return 0;
            }
            line.speakerRefId = who->refId;
            line.voiceTypeId = who->voiceTypeId;
            if (s["speaker"].Str().empty()) line.speaker = DisplayActorName(*who);
        }
    }
    if (worldTalk && line.speakerRefId) {
        Hearing why = Hearing::Heard;
        // A line of a scene under way is queued wherever the player is: its NPC says it, heard or not.
        if (SceneLineFate(line.speakerRefId, line.sceneRequest, why) == LineFate::Dropped) {
            Log("World talk line dropped: %s is not heard (%s)", line.speaker.c_str(), HearingText(why));
            ReportLine(line.lineKey, LineFate::Dropped);
            return 0;
        }
    }
    if (worldTalk && !line.speaker.empty() && !line.speakerRefId) {
        Log("World talk line dropped: %s is not here (speaker_id=%s)", line.speaker.c_str(), s["speaker_id"].Str().c_str());
        ReportLine(line.lineKey, LineFate::Dropped);
        return 0;
    }
    if (!line.speaker.empty() && !line.speakerRefId && !line.audioFile.empty())
        Log("Response diagnostic: speaker unresolved name=%s; solution=verify speaker_id/name against nearby actors before NPC voice routing", line.speaker.c_str());
    QueueLine(line);
    return line.speakerRefId;
}

// The director can switch casts. Keep the speakers we've resolved so later lines can still find them.
void AdoptSceneSpeaker(Pending kind, std::uint32_t refId) {
    if (!refId || (kind != Pending::Listen && kind != Pending::Radiant)) return;
    if (std::find(g_sceneHeard.begin(), g_sceneHeard.end(), refId) == g_sceneHeard.end()) g_sceneHeard.push_back(refId);
    for (const ActorInfo& a : g_sceneGroup)
        if (a.refId == refId) return;
    ActorInfo who;
    if (!FindActor(refId, who)) return;
    std::vector<ActorInfo> cast;
    for (const ActorInfo& a : g_sceneGroup) {
        if (std::find(g_sceneHeard.begin(), g_sceneHeard.end(), a.refId) != g_sceneHeard.end()) {
            cast.push_back(a);
        }
    }
    cast.push_back(who);
    Log("Scene cast by the AI: %s joins (group %u -> %u)", DisplayActorName(who).c_str(),
        static_cast<unsigned>(g_sceneGroup.size()), static_cast<unsigned>(cast.size()));
    g_sceneGroup = std::move(cast);
}

std::vector<ActorInfo> SpeakerPool(Pending kind) {
    std::vector<ActorInfo> pool = g_sceneGroup;
    std::set<std::uint32_t> seen;
    for (const ActorInfo& a : pool) seen.insert(a.refId);
    ActorInfo t;
    if (CurrentTarget(t) && seen.insert(t.refId).second) pool.push_back(t);
    if (g_barkRef && FindActor(g_barkRef, t) && seen.insert(t.refId).second) pool.push_back(t);
    if (kind == Pending::Listen || kind == Pending::Radiant || kind == Pending::Dialogue) {
        for (const ActorInfo& a : NearbyActors(kind == Pending::Dialogue ? 650.0f : 2200.0f, 48)) {
            if (!a.dead && seen.insert(a.refId).second) pool.push_back(a);
        }
    }
    return pool;
}

void ApplyListenDirectorResult(const JsonValue& v, const std::vector<ActorInfo>& pool) {
    if (v["bark"].Truthy()) {
        g_sceneGroup.clear();
        g_sceneRound = 0;
        return;
    }
    if (v["scene_action"].Str() == "switch_group" && v["active_speaker_ids"].Size() >= 2) {
        std::vector<ActorInfo> switched;
        std::set<std::uint32_t> seen;
        for (const JsonValue& sidVal : v["active_speaker_ids"].items) {
            const ActorInfo* who = SpeakerFor("", sidVal.Str(), pool);
            if (who && !who->dead && seen.insert(who->refId).second) switched.push_back(*who);
        }
        if (switched.size() >= 2) g_sceneGroup = std::move(switched);
    }
    if (!v["scene_round"].IsNull()) g_sceneRound = static_cast<int>(v["scene_round"].Num(g_sceneRound));
}

// A refusal ends the scene and leaves world talk quiet for the requested retry interval.
void WorldTalkRefused(Pending kind, const JsonValue& v) {
    double retry = v["retry_after"].Num(0.0);
    if (retry <= 0.0) retry = 20.0;
    if (retry > 120.0) retry = 120.0;
    QuietWorldTalk(static_cast<std::uint64_t>(retry * 1000.0));
    if (kind == Pending::Radiant || kind == Pending::Listen) {
        g_sceneGroup.clear();
        g_radiantRounds = 0;
        g_sceneRound = 0;
        g_nextContinueAt = 0;
    }
    Log("World talk skipped kind=%d reason=%s retry=%.0fs", static_cast<int>(kind), v["reason"].Str().c_str(), retry);
}

void HandleFrame(const IpcFrame& f) {
    if (f.requestId != g_requestId) {
        Log("IPC diagnostic: stale frame request=%u active=%u; solution=discard stale response and wait for the active request",
            f.requestId, g_requestId);
        DropFrameLines(f.json);
        return;
    }
    Pending kind = g_pending;
    if (kind == Pending::Mic && f.last) g_micDeadlineMs = 0;
    Log("IPC frame received kind=%d request=%u last=%d bytes=%u", static_cast<int>(kind), f.requestId,
        f.last ? 1 : 0, static_cast<unsigned>(f.json.size()));
    // The AI's quiet window starts when a player turn ends; match it so no NPCs are gathered for a refusal.
    if (f.last && IsPlayerTurn(kind)) QuietWorldTalk(kPlayerQuietMs);
    if (!f.error.empty()) {
        Log("IPC error kind=%d req=%u: %s; solution=keep the game open and retry after the daemon reports ready",
            static_cast<int>(kind), f.requestId, f.error.c_str());
        if (IsSceneKind(kind)) WorldTalkRefused(kind, JsonValue{});
        HudMessage("AI: " + f.error, 4.0f);
        g_pending = Pending::None;
        g_listenMode = false;
        return;
    }
    if (f.json.empty()) {
        if (kind == Pending::Mic) {
            Log("Mic ERROR: daemon returned an empty final frame req=%u; solution=check the Whisper listener and retry",
                f.requestId);
            g_pending = Pending::None;
            HudMessage("Sentient mic error: empty transcription response.", 4.0f);
        }
        return;
    }
    JsonValue v;
    if (!ParseJson(f.json, v)) {
        Log("IPC diagnostic: invalid JSON frame request=%u; solution=inspect daemon framing before changing game logic",
            f.requestId);
        if (kind == Pending::Mic && f.last) {
            g_pending = Pending::None;
            HudMessage("Sentient mic error: invalid transcription response.", 4.0f);
        }
        return;
    }
    if (!v["progress"].IsNull()) {
        // "hearing", "transcribing", "player_line", "voicing", ...: shown in the corner, nothing else to do.
        g_progressStage = v["progress"]["stage"].Str();
        g_progressDetail = v["progress"]["detail"].Str();
        g_progressRequest = f.requestId;
        if (IsSceneKind(kind)) Log("NPC scene progress request=%u stage=%s", f.requestId, g_progressStage.c_str());
        if (kind == Pending::Mic) {
            // The fixed 15 s from the start of listening timed out a player still talking (up to 12 s of
            // waiting for speech plus up to 22 s of speech). Once speech is heard, allow the rest of it.
            if (g_progressStage == "hearing") g_micDeadlineMs = NowMs() + 30000;
            else if (g_progressStage == "transcribing") g_micDeadlineMs = NowMs() + 25000;
        }
        if (!f.last) return;
    }
    if (IsSceneKind(kind) && v["status"].Str() == "error") {
        WorldTalkRefused(kind, v);
        const std::string detail = v["error"].Str();
        HudMessage(detail.empty() ? "Nearby dialogue failed." : "Nearby dialogue: " + detail, 4.0f);
        g_pending = Pending::None;
        return;
    }
    if (kind == Pending::Mic) {
        g_micDeadlineMs = 0;
        std::string said = v["transcript"].Str();
        std::string status = v["status"].Str();
        std::string err = v["error"].Str();
        std::string sub = v["subtitle"]["text"].Str();
        if (sub.empty()) sub = v["subtitle"].Str();
        std::string audio = v["audio_file"].Str();
        int bytes = static_cast<int>(v["audio_bytes"].Num(-1));
        Log("Mic result status=%s transcript_len=%u audio=%s audio_bytes=%d whisper_err=%s subtitle=%.160s raw=%.240s",
            status.c_str(), static_cast<unsigned>(said.size()), audio.empty() ? "-" : audio.c_str(), bytes,
            err.empty() ? "-" : err.c_str(), sub.c_str(), f.json.c_str());
        g_pending = Pending::None;
        ActorInfo target;
        if (said.empty()) {
            const std::string reason = v["reason"].Str();
            Log("Mic: capture completed without a transcript status=%s reason=%s", status.c_str(), reason.c_str());
            // Silence just listens again (the corner keeps saying "Listening"); speech with no words is told.
            if (reason == "unclear") HudMessage("Didn't catch that - say it again.", 2.5f);
            else if (status == "error") HudMessage("Speech recognition is not answering.", 4.0f);
            else if (reason != "silence") HudMessage("Sentient mic error: no speech was transcribed.", 4.0f);
            if (g_micMode) g_listenAfterReply = true;
            return;
        }
        // A player transcript is the current interaction, not another NPC
        // response. Stop stale NPC presentation, but do not render the
        // player's own microphone speech as an NPC-style subtitle.
        if (LinesPlaying()) {
            Log("Presentation: interrupting queued NPC lines for player transcript; player subtitle suppressed");
            StopAllLines();
        }
        Log("Presentation: player transcript captured; player subtitle suppressed");
        if (!PickMicTarget(said, target)) {
            Log("Mic diagnostic: transcript captured but no living actor in 650u; solution=face or move within range of the intended actor");
            HudMessage("Nobody is listening.", 2.0f);
            return;
        }
        const bool joining = g_gather.anchor != 0 || g_radiantRounds > 0;
        if (joining) g_radiantRounds = 0;
        SendDialogue(target, joining ? "The player just spoke during your conversation: " + said : said);
        return;
    }
    if (v["status"].Str() == "skipped") {
        g_pending = Pending::None;
        if (IsSceneKind(kind)) WorldTalkRefused(kind, v);
        return;
    }
    if (kind == Pending::PlayerSpeak) {
        if (!f.last) return;
        g_pending = Pending::None;
        const std::string pName = PlayerName();
        const bool selfLine = v["display_name"].Str() == pName;
        std::string playerText = v["player_text"].Str();
        if (playerText.empty() && selfLine) playerText = v["reply"].Str();
        if (!playerText.empty()) {
            LineSpec me;
            me.speaker = pName;
            me.text = playerText;
            me.audioFile = v["player_audio_file"].Str(selfLine ? v["audio_file"].Str() : std::string());
            me.seconds = v["player_audio_duration"].Num(selfLine ? v["audio_duration"].Num() : 0.0);
            me.toPlayer = false;
            QueueLine(me);
        }
        const std::string answerer = v["display_name"].Str();
        if (!selfLine && !answerer.empty() && !v["reply"].Str().empty()) {
            std::vector<ActorInfo> pool = NearbyActors(2200.0f, 48);
            const ActorInfo* match = SpeakerFor(answerer, v["speaker_id"].Str(), pool);
            if (match) {
                const ActorInfo who = *match;
                if (g_targetRef != who.refId) {
                    Stage(g_targetRef, false);
                    Stage(who.refId, true);
                }
                g_targetRef = who.refId;
                g_targetName = DisplayActorName(who);
                g_targetVoice = who.voiceTypeId;
                g_listenMode = false;
                g_sceneGroup.clear();
            }
            JsonValue one;
            one.type = JsonValue::Type::Object;
            one.fields["speaker"] = v["display_name"];
            one.fields["speaker_id"] = v["speaker_id"];
            one.fields["text"] = v["reply"];
            one.fields["audio_file"] = v["audio_file"];
            one.fields["audio_duration"] = v["audio_duration"];
            QueueSentence(one, answerer, pool, true);
        }
        if (g_micMode) g_listenAfterReply = true;
        return;
    }
    bool conversation = (kind == Pending::Dialogue);
    const bool groupScene = (kind == Pending::Listen || kind == Pending::Radiant) && !v["bark"].Truthy();
    std::string speaker = v["display_name"].Str(conversation ? g_targetName : "");
    std::vector<ActorInfo> pool = SpeakerPool(kind);
    if (kind == Pending::Listen && f.last) ApplyListenDirectorResult(v, pool);
    if (!v["sentence"].IsNull()) {
        AdoptSceneSpeaker(kind, QueueSentence(v["sentence"], speaker, pool, conversation, IsSceneKind(kind), groupScene));
        g_streamedSentences = true;
    }
    if (!f.last) return;
    if (!g_streamedSentences) {
        const JsonValue& lineList = v["sentences"].Size() > 0 ? v["sentences"] : v["lines"];
        for (const JsonValue& s : lineList.items)
            AdoptSceneSpeaker(kind, QueueSentence(s, speaker, pool, conversation, IsSceneKind(kind), groupScene));
        if (lineList.Size() == 0 && !v["reply"].Str().empty()) {
            JsonValue one;
            one.type = JsonValue::Type::Object;
            one.fields["speaker"] = !v["speaker"].IsNull() ? v["speaker"] : v["display_name"];
            one.fields["speaker_id"] = v["speaker_id"];
            one.fields["text"] = v["reply"];
            one.fields["audio_file"] = v["audio_file"];
            one.fields["audio_duration"] = v["audio_duration"];
            one.fields["line_key"] = v["line_key"];
            QueueSentence(one, speaker, pool, conversation, IsSceneKind(kind));
        }
    }
    g_pending = Pending::None;
    if (conversation) {
        g_offered.clear();
        g_requested.clear();
        ReadItems(v["offered_items"], g_offered);
        ReadItems(v["requested_items"], g_requested);
        if (!g_offered.empty() || !g_requested.empty())
            HudMessage(std::string(g_requested.empty() ? "Offered: " : "Requested: ") + ItemNames(g_requested.empty() ? g_offered : g_requested) +
                           "  [Y] accept  [N] decline", 6.0f);
        ApplyActions(v["actions"], g_targetRef);
        if (g_micMode) g_listenAfterReply = true;
    } else if (kind == Pending::Radiant && v["scene_complete"].Truthy()) {
        // The daemon delivered the full scene. Let its queued lines finish before releasing the hold.
        g_radiantRounds = kMaxRadiantRounds;
    } else if (kind == Pending::Bark) {
        ApplyActions(v["actions"], g_barkRef);
    }
}

bool TryAmbientBark(bool ignoreCooldown) {
    TESObjectREFR* player = Player();
    std::uint64_t now = NowMs();
    const ActorInfo* chosen = nullptr;
    bool sees = false;
    std::vector<ActorInfo> nearby = NearbyActors(650.0f, 32);
    for (const ActorInfo& a : nearby) {
        if (a.dead || !CreatureMaySpeak(a) || (!ignoreCooldown && now < g_barkCooldown[a.refId])) continue;
        bool seesPlayer = a.distance <= 450.0f && Detects(a.ref, player);  // cached detection, no raycast
        if (!chosen || (seesPlayer && !sees) || (seesPlayer == sees && a.distance < chosen->distance)) {
            chosen = &a;
            sees = seesPlayer;
        }
    }
    if (!chosen) return false;
    g_barkCooldown[chosen->refId] = now + 120000;
    g_barkRef = chosen->refId;
    std::string mode = (sees && Rand(1, 100) <= 65) ? "pass_by" : "self";
    Begin(Pending::Bark, BasePayload("ambient_bark") + ",\"npc\":" + JsonStr(chosen->name) + ",\"npc_id\":" + JsonStr(FormIdHex(chosen->baseId)) +
                             ",\"instance_id\":" + JsonStr(FormIdHex(chosen->refId)) +
                             ",\"entity_type\":" + JsonStr(chosen->creature ? "Creature" : "NPC") + ",\"bark_mode\":" + JsonStr(mode) +
                             ",\"distance_to_player\":" + std::to_string(static_cast<int>(chosen->distance)) +
                             ",\"los_to_player\":" + (Detects(chosen->ref, player) ? "true" : "false") +
                             ",\"detected_player\":" + (PrivacyDetected(*chosen, player) ? "true" : "false") +
                             ",\"privacy_tier\":" + JsonStr(PrivacyTier(*chosen, player)) +
                             ",\"target_data\":" + TargetDataJson(*chosen) + ",\"player_data\":" + PlayerDataJson() +
                             ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    return true;
}

// The MWSE client's 0.5 s radiant timer: overheard-scene continuation, ambient barks and radiant conversations.
void SceneTick() {
    std::uint64_t now = NowMs();
    if (g_heldReleaseAt && now >= g_heldReleaseAt) ReleaseHeldActors();
    if (g_radiantRounds >= kMaxRadiantRounds && g_pending != Pending::Radiant && !LinesPlaying()) {
        g_radiantRounds = 0;
        g_nextRadiantAt = (std::max)(g_nextRadiantAt, now + Secs(22, 35));
        return;
    }
    if (g_gather.anchor && (g_targetRef || g_micMode || WeaponOut(Player()) || now < g_worldQuietUntil)) {
        Log("Gather: player busy; scene dropped");
        GatherReset(true);
    }
    if (g_targetRef || g_pending != Pending::None || g_micMode) return;
    if (WeaponOut(Player())) return;
    if (g_gather.anchor) {
        GatherTick(now);
        return;
    }
    if (g_radiantRounds > 0 && !g_targetRef && !g_micMode && !LinesPlaying() && g_pending == Pending::None) {
        if (g_sceneGroup.size() < 2) {
            g_radiantRounds = 0;
        } else {
            std::vector<ActorInfo> still;
            for (const ActorInfo& member : g_sceneGroup) {
                ActorInfo cur;
                if (FindActor(member.refId, cur) && cur.ref && !cur.dead && !Sleeping(cur.ref)) still.push_back(cur);
            }
            if (still.size() >= 2) {
                SendScene(Pending::Radiant, "radiant_conversation", true);
                ++g_radiantRounds;
            } else {
                g_radiantRounds = 0;
            }
        }
        return;
    }
    if (g_listenMode) {
        if (LinesPlaying()) return;
        if (g_sceneRound > 0) {
            // A conversation just ended. Its people get on with their business for a while (RestCast) and the next
            // one starts in a few seconds with others; after a lone remark the next waits longer.
            const std::uint64_t next = now + (g_sceneGroup.size() < 2 ? Secs(25, 40) : Secs(3, 6));
            g_sceneGroup.clear();
            g_sceneRound = 0;
            g_nextContinueAt = 0;
            if (g_nextRadiantAt < next) g_nextRadiantAt = next;
            return;
        }
        if (now < g_nextRadiantAt) return;
        g_nextContinueAt = 0;
        SendScene(Pending::Listen, "listen_to_conversation", false);
        return;
    }
    if (LinesPlaying()) return;
    if (now < g_worldQuietUntil) return;  // the player is talking: no bark, no gathering, no new scene
    if (now >= g_nextBarkAt) {
        g_nextBarkAt = now + Secs(16, 28);
        if (TryAmbientBark(false)) return;
    }
    if (now < g_nextRadiantAt) return;
    g_nextRadiantAt = now + Secs(20, 32);
    std::vector<ActorInfo> group = CollectGroup(1600.0f, 2);
    if (group.size() < 2) {
        // Nobody is standing together: invite a nearby NPC over instead (Oblivion parity).
        if (TryGather(now)) g_nextBarkAt = (std::max)(g_nextBarkAt, now + Secs(30, 40));
        return;
    }
    g_nextBarkAt = (std::max)(g_nextBarkAt, now + Secs(14, 22));
    std::vector<ActorInfo> ready;
    bool walk = false;
    if (!group[0].ref || group[0].dead || Sleeping(group[0].ref)) return;
    ready.push_back(group[0]);
    for (size_t i = 1; i < group.size(); ++i) {
        if (!group[i].ref || group[i].dead || Sleeping(group[i].ref)) continue;
        float d = ActorDistance(group[0].ref, group[i].ref);
        if (d <= kEarshotUnits) ready.push_back(group[i]);
        else if (!UsingFurniture(group[i].ref) && !InCombat(group[0].ref) && !InCombat(group[i].ref) &&
                 SameInteriorCell(group[0].ref, group[i].ref))
            walk = true;
    }
    if (walk) {
        if (TryGather(now)) g_nextBarkAt = (std::max)(g_nextBarkAt, now + Secs(30, 40));
        return;
    }
    if (ready.size() < 2) return;
    g_sceneRound = 0;
    g_sceneGroup.clear();
    g_radiantRounds = 1;
    SendSceneGroup(Pending::Radiant, "radiant_conversation", ready);
}

void ConversationWatch() {
    if (!g_targetRef) return;
    ActorInfo t;
    if (!FindActor(g_targetRef, t) || t.dead || t.distance > 1400.0f) EndConversation(true);
}

void SyncEnvironment() {
    IpcSend(BasePayload("sync_environment") + ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
}

void OnCellChanged() {
    GatherReset(true);
    // A bark or scene asked for before the door is about people the player has left (Fallout 3 Megaton
    // 2026-12-07: Jenny Stahl's bark, asked for outside, played in The Brass Lantern through the desktop).
    const bool worldTalkPending = IsSceneKind(g_pending);
    if (worldTalkPending) Log("World talk req=%u dropped: the player left", g_requestId);
    if (g_targetRef || g_listenMode || !g_sceneGroup.empty() || worldTalkPending) EndConversation(true);
    g_sceneRound = 0;
    // Listen-in is the player's own switch: leaving a cell mid-conversation must not turn it off (it did, and
    // with it off the next cell change no longer cancelled world talk in flight).
    g_listenMode = g_listenWanted;
    std::uint64_t now = NowMs();
    g_nextRadiantAt = now + Secs(2, 4);
    g_nextBarkAt = now + Secs(6, 12);
}

}  // namespace

LineFate WorldLineFate(std::uint32_t speaker, std::uint32_t sceneRequest) {
    if (!speaker) return LineFate::Dropped;
    Hearing why = Hearing::Heard;
    return SceneLineFate(speaker, sceneRequest, why);
}

void BeginSpeakerGaze(std::uint32_t speaker, std::uint32_t sceneRequest, bool toPlayer) {
    if (!IsGameMode() || (!toPlayer && (!sceneRequest || sceneRequest != g_requestId))) return;
    ActorInfo actor;
    if (!FindActor(speaker, actor) || actor.dead || actor.creature || Sleeping(actor.ref) || InCombat(actor.ref)) return;

    std::uint32_t target = 0;
    if (toPlayer) {
        if (speaker == g_targetRef && CanHeadTrack(actor.ref, Player())) target = 0x14;
    } else {
        const std::uint32_t previousSpeaker = LastSpeakerRefId();
        float nearest = 551.0f;
        for (const ActorInfo& member : g_sceneGroup) {
            if (member.refId == speaker || member.creature) continue;
            ActorInfo partner;
            if (!FindActor(member.refId, partner) || partner.dead || Sleeping(partner.ref) ||
                InCombat(partner.ref) || !CanHeadTrack(actor.ref, partner.ref)) continue;
            const float apart = ActorDistance(actor.ref, partner.ref);
            if (partner.refId != previousSpeaker && !(apart < nearest)) continue;
            target = partner.refId;
            nearest = apart;
            if (target == previousSpeaker) break;
        }
    }

    // The omitted rotateBody flag leaves furniture and body orientation under the engine's control.
    if (target && Run(Ref(speaker) + "Look " + RefExpression(target))) {
        g_gazeSpeaker = speaker;
        g_gazeTarget = target;
        g_gazeCheckAt = NowMs() + 250;
    }
}

void EndSpeakerGaze(bool touchWorld) {
    const std::uint32_t speaker = g_gazeSpeaker;
    g_gazeSpeaker = g_gazeTarget = 0;
    ActorInfo actor;
    if (touchWorld && speaker && HeldByUs(speaker)) {
        g_keptLook.insert(speaker);  // keeps looking at whoever it spoke to until the conversation lets go
        return;
    }
    if (touchWorld && speaker && FindActor(speaker, actor) && actor.ref && actor.ref->renderState) {
        Run(Ref(speaker) + "StopLook");
        // StopLook copies the Look target into the engine's default head-track slot (Cmd_StopLook -> HighProcess
        // vf192), where it stayed: heads turned sideways as each line ended (the user, 2026-12-07). Let go of it.
        ClampActorHeadTrack(actor.ref, true);
    }
}

void ControllerInit(ConsoleRunner runner) {
    g_console = runner;
    LoadConfig();
    NpcVoiceInit(runner);
    WorldEventSink sink;
    sink.record = [](const std::string& text) {
        IpcSend("{\"command\":\"record_event\",\"world_id\":" + JsonStr(g_worldId) + ",\"event\":" + JsonStr(text) + "}");
    };
    sink.recordDialogue = [](const DialogMenuLine& d) {
        IpcSend(BasePayload("record_dialogue") + ",\"npc\":" + JsonStr(d.speakerName) +
                ",\"npc_id\":" + JsonStr(FormIdHex(d.speakerBaseId)) +
                ",\"instance_id\":" + JsonStr(FormIdHex(d.speakerRefId)) +
                ",\"prompt\":" + JsonStr(d.prompt) + ",\"reply\":" + JsonStr(d.response) + "}");
    };
    sink.syncEnvironment = SyncEnvironment;
    sink.syncPose = [](const std::string& actorsJson) {
        IpcSendLatest("player_pose", BasePayload("player_pose") + ",\"pose\":" + PlayerPoseJson() + ",\"actors\":" + actorsJson + "}");
    };
    sink.onCellChanged = OnCellChanged;
    WorldEventsInit(sink);
    SetLineReporter(ReportLine);
    std::uint64_t now = NowMs();
    g_nextRadiantAt = now + 8000;
    g_nextBarkAt = now + 11000;
}

// Loading gate. FOSE's load callback fires at the start of a load, before the world exists, and the main loop keeps
// ticking through the main menu and loading screens. Touch nothing in the world (no reads, no script lines) until
// the player has been in a cell, out of menus, for 1.5 s; then send any pending load snapshot.
bool g_worldReady = false;
bool g_loadSnapshotPending = false;
std::string g_pendingCheckpoint;
std::uint64_t g_readySince = 0;
std::uint64_t g_nextHeartbeat = 0;

bool WorldSettled() {
    // Do not use IsMenuMode() here: FNV MenuMode 0 is true whenever currentMode != GameMode,
    // and a bad/stale 0x00702360 read kept us paused forever (no Heartbeat, no keylog).
    // GameMode is InterfaceManager+0x0C == 1. Loading/start menus still block.
    if (!Player() || !PlayerCellPtr() || !IsGameMode() || IsMenuOpen(kMenuType_Loading) ||
        IsMenuOpen(kMenuType_Start)) {
        g_readySince = 0;
        return false;
    }
    std::uint64_t now = NowMs();
    if (!g_readySince) g_readySince = now;
    return now - g_readySince >= 1500;
}

void SendLoadSnapshot() {
    std::string ts = Timestamp();
    std::string base = g_pendingCheckpoint.empty() ? "world_" + SafeId(PlayerName()) + "_" + ts : g_pendingCheckpoint;
    g_worldId = base + "_session_" + ts + "_" + std::to_string(++g_saveSeq);
    IpcSend("{\"command\":\"load_game\",\"world_id\":" + JsonStr(g_worldId) + ",\"parent_world_id\":" + JsonStr(base) + ",\"save_id\":" +
            JsonStr(base) + ",\"active_cell\":" + JsonStr(CellName()) + ",\"weather\":" + JsonStr(WeatherText()) + ",\"game_time\":" + JsonStr(GameTimeText()) +
            ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    Log("Loaded checkpoint %s -> session %s", base.c_str(), g_worldId.c_str());
}

// "icon:<name>|<label>" for the corner indicator (see presentation.cpp for the icons).
std::string Indicator(const char* icon, const std::string& label) { return std::string("icon:") + icon + "|" + label; }

// Reads ai_health.json every 2 s. Changes are told once in the message corner; the persistent corner
// indicator shows what is still wrong.
void PollAiHealth() {
    const std::uint64_t now = NowMs();
    if (now < g_nextHealthPollMs) return;
    g_nextHealthPollMs = now + 2000;
    std::string raw;
    {
        std::ifstream in(GameRoot() + "Data\\NVSE\\Plugins\\Sentient\\ai_health.json");
        if (!in) {
            g_health.fresh = false;
            return;
        }
        std::stringstream ss;
        ss << in.rdbuf();
        raw = ss.str();
    }
    JsonValue v;
    if (!ParseJson(raw, v)) return;  // caught mid-write; the next poll reads it
    const double age = static_cast<double>(std::time(nullptr)) - v["updated"].Num();
    AiHealth h;
    h.fresh = age >= -5.0 && age <= 15.0;
    h.model = v["model"].Str();
    h.voice = v["voice"].Str();
    h.mic = v["mic"].Str();
    if (h.fresh && g_health.fresh) {
        if (h.model != g_health.model) {
            if (h.model == "ready") HudMessage("AI model ready.", 2.5f);
            else if (h.model == "down") HudMessage("AI model stopped answering - NPC replies are paused.", 4.0f);
        }
        if (h.voice != g_health.voice) {
            if (h.voice == "ready") HudMessage("NPC voices ready.", 2.5f);
            else if (h.voice == "down") HudMessage("NPC voices offline - lines show as subtitles.", 4.0f);
        }
        if (h.mic != g_health.mic && g_micMode) {
            if (h.mic == "ready") HudMessage("Speech recognition ready.", 2.5f);
            else if (h.mic == "down") HudMessage("Speech recognition offline - the mic cannot hear you.", 4.0f);
        }
    }
    if (h.fresh != g_health.fresh || h.model != g_health.model || h.voice != g_health.voice || h.mic != g_health.mic)
        Log("AI health: fresh=%d model=%s voice=%s mic=%s", h.fresh ? 1 : 0, h.model.c_str(), h.voice.c_str(), h.mic.c_str());
    g_health = h;
    // Background AI work (the player character's personality growing, ...) is told once, while still fresh.
    const double eventId = v["event_id"].Num();
    if (eventId > 0.0 && eventId != g_seenEventId) {
        const double eventAge = static_cast<double>(std::time(nullptr)) - v["event_time"].Num();
        if ((g_seenEventId >= 0.0 || eventAge <= 30.0) && eventAge <= 60.0 && !v["event"].Str().empty())
            HudMessage(v["event"].Str(), 3.0f);
        g_seenEventId = eventId;
    } else if (g_seenEventId < 0.0) {
        g_seenEventId = 0.0;
    }
}

// The label for the step the AI reported last for the request in flight ("" before the first report).
std::string ProgressIndicator() {
    if (g_progressRequest != g_requestId || g_progressStage.empty()) return std::string();
    const std::string& st = g_progressStage;
    const std::string& who = g_progressDetail;
    if (st == "hearing") return Indicator("hear", "Hearing you...");
    if (st == "transcribing") return Indicator("think", "Understanding what you said...");
    if (st == "player_line") return Indicator("think", "Writing your line...");
    if (st == "scene_prepare") return Indicator("think", "Choosing nearby speakers...");
    if (st == "scene_writing") return Indicator("think", "Writing nearby dialogue...");
    if (st == "voicing_player") return Indicator("talk", "Voicing your line...");
    if (st == "npc_answer") return Indicator("think", who.empty() ? std::string("Waiting for an answer...") : who + " is answering...");
    if (st == "voicing_npc" || st == "voicing")
        return Indicator("talk", who.empty() ? std::string("Voicing the reply...") : "Voicing " + who + "...");
    return std::string();
}

// One indicator for every state of the AI, so the player never has to guess what it is doing.
void RefreshHudStatus(bool menuMode) {
    if (menuMode) {
        SetHudStatus("");
        return;
    }
    PollAiHealth();
    if (!g_requested.empty() || !g_offered.empty()) {
        const bool req = !g_requested.empty();
        SetHudStatus(Indicator("talk", std::string(req ? "Requested: " : "Offered: ") + ItemNames(req ? g_requested : g_offered) +
                                           (req ? "  [Y] give  [N] refuse" : "  [Y] accept  [N] decline")));
        return;
    }
    // Nothing works without the AI program: say so before anything else.
    if (IpcAiReachable() == 0 && !g_health.fresh) {
        SetHudStatus(Indicator("error", "AI offline - waiting for Sentient to start"));
        return;
    }
    if (g_health.fresh && g_health.model == "down") {
        SetHudStatus(Indicator("error", "AI model not answering - NPC replies paused"));
        return;
    }
    const std::string step = ProgressIndicator();
    if (IsPlayerTurn(g_pending)) {
        if (!step.empty()) {
            SetHudStatus(step);
        } else if (g_pending == Pending::PlayerSpeak) {
            SetHudStatus(Indicator("think", "Writing your line..."));
        } else if (g_pending == Pending::Describe) {
            SetHudStatus(Indicator("think", "Looking around..."));
        } else {
            SetHudStatus(Indicator("think", (g_targetName.empty() ? std::string("They are") : g_targetName + " is") + " thinking..."));
        }
        return;
    }
    if (LinesPlaying()) {
        const std::string who = CurrentLineSpeaker();
        if (CurrentLineSilent() && g_health.fresh && (g_health.voice == "starting" || g_health.voice == "down")) {
            SetHudStatus(Indicator("wait", g_health.voice == "starting" ? "Voices warming up - subtitles only" : "Voices offline - subtitles only"));
        } else if (g_targetRef) {
            SetHudStatus(Indicator("talk", who.empty() ? "Talking with " + g_targetName : who + " is speaking"));
        } else {
            SetHudStatus(Indicator("listen", who.empty() ? std::string("Overhearing nearby talk") : "Overhearing " + who));
        }
        return;
    }
    if (g_pending == Pending::Mic) {
        if (!step.empty()) {
            SetHudStatus(step);
        } else if (g_health.fresh && g_health.mic == "starting") {
            SetHudStatus(Indicator("wait", "Speech recognition starting..."));
        } else if (g_health.fresh && g_health.mic == "down") {
            SetHudStatus(Indicator("error", "Speech recognition offline"));
        } else {
            SetHudStatus(g_cfg.micReadyIcon ? Indicator("mic", g_targetRef ? "Listening - speak to " + g_targetName : std::string("Listening - speak now"))
                                            : std::string());
        }
        return;
    }
    if (IsSceneKind(g_pending)) {
        SetHudStatus(step.empty() ? Indicator("listen", "Waiting for Sentient to start nearby dialogue...") : step);
        return;
    }
    if (g_gather.anchor) {
        SetHudStatus(Indicator("listen", "Nearby NPCs are gathering to talk"));
        return;
    }
    if (g_micMode && g_listenAfterReply) {
        SetHudStatus(Indicator("mic", "Mic on - listening next"));
        return;
    }
    if (g_targetRef) {
        SetHudStatus(g_micMode ? Indicator("mic", "Mic on - talking with " + g_targetName) : Indicator("talk", "Talking with " + g_targetName));
        return;
    }
    if (g_listenMode) {
        SetHudStatus(Indicator("listen", "Listen-in on"));
        return;
    }
    if (g_health.fresh && g_health.model == "starting") {
        SetHudStatus(Indicator("wait", "AI model loading..."));
        return;
    }
    if (g_health.fresh && g_health.voice == "starting") {
        SetHudStatus(Indicator("wait", "NPC voices warming up..."));
        return;
    }
    if (g_micMode && g_health.fresh && g_health.mic == "starting") {
        SetHudStatus(Indicator("wait", "Speech recognition starting..."));
        return;
    }
    SetHudStatus("");
}

void ControllerFrame() {
    FlushLineReports();
    const bool micEdge = MicRisingEdge();
    SanitizePlayerTransform();
    std::uint64_t now = NowMs();
    if (now >= g_nextHeartbeat) {
        g_nextHeartbeat = now + 2000;
        ReloadGameplayConfig(false);
        Log("Heartbeat: world %s player=%d cell=%d gameMode=%d menuMode=%d", g_worldReady ? "ready" : "not ready",
            Player() ? 1 : 0, PlayerCellPtr() ? 1 : 0, IsGameMode() ? 1 : 0, IsMenuMode() ? 1 : 0);
    }
    if (!g_worldReady) {
        if (!WorldSettled()) {
            // Still poll hotkeys once the player is in a cell.
        } else {
        g_worldReady = true;
        g_nextRadiantAt = now + 1500;
        g_nextBarkAt = now + 11000;
        {
            auto nearby = NearbyActors(1500.0f, 32);
            Log("World ready: plugin active in %s, nearby %u playerPos=%.0f,%.0f,%.0f", CellName().c_str(),
                static_cast<unsigned>(nearby.size()), Player() ? Player()->position.x : 0.f,
                Player() ? Player()->position.y : 0.f, Player() ? Player()->position.z : 0.f);
            for (size_t i = 0; i < nearby.size() && i < 8; ++i)
                Log("  nearby[%u] %s dist=%.0f", static_cast<unsigned>(i), nearby[i].name.c_str(), nearby[i].distance);
        }
        if (g_loadSnapshotPending) {
            g_loadSnapshotPending = false;
            SendLoadSnapshot();
        } else {
            // New game / first settle: daemon still needs a world id and a load_game packet.
            g_pendingCheckpoint.clear();
            SendLoadSnapshot();
        }
        }
    }
    if (!PlayerCellPtr()) {  // cell transition: pause again until the world settles
        g_worldReady = false;
        g_readySince = 0;
        return;
    }
    if (g_pending == Pending::Mic && g_micDeadlineMs && NowMs() >= g_micDeadlineMs) {
        const std::uint32_t requestId = g_requestId;
        IpcSend(BasePayload("cancel_microphone_listen") + "}");
        IpcCancel();
        g_pending = Pending::None;
        g_micDeadlineMs = 0;
        Log("Mic ERROR: transcription timed out req=%u after 15 seconds; solution=check Whisper availability and retry",
            requestId);
        HudMessage("Sentient mic error: transcription timed out.", 4.0f);
    }
    IpcFrame f;
    while (IpcPoll(f)) HandleFrame(f);
    RefreshHudStatus(IsMenuMode() || !g_worldReady);
    PresentationTick();
    if (g_gazeSpeaker && now >= g_gazeCheckAt && IsGameMode()) {
        g_gazeCheckAt = now + 250;
        ActorInfo speaker;
        ActorInfo partner;
        TESObjectREFR* target = g_gazeTarget == 0x14 ? Player() :
                                 FindActor(g_gazeTarget, partner) && !partner.dead && !Sleeping(partner.ref) ? partner.ref : nullptr;
        if (!FindActor(g_gazeSpeaker, speaker) || speaker.dead || InCombat(speaker.ref) ||
            !CanHeadTrack(speaker.ref, target)) EndSpeakerGaze(true);
    }
    bool menu = IsMenuMode();
    bool focus = GameHasFocus();
    WorldEventsTick(menu, focus);
    if (!Player()) return;
    if (!menu) {
        TESObjectREFR* look = CrosshairRef();
        ActorInfo lookInfo;
        if (look && IsLivingActor(look) && Describe(look, lookInfo) && lookInfo.refId != g_nameplateRef) {
            g_nameplateRef = lookInfo.refId;
            if (g_cfg.showActiveNpcName) HudMessage(DisplayActorName(lookInfo), 1.2f);
        } else if (!look) {
            g_nameplateRef = 0;
        }
        ConversationWatch();
        if (g_listenAfterReply && g_micMode && g_pending == Pending::None && !LinesPlaying()) {
            g_listenAfterReply = false;
            StartMicListen();
        }
        ReleaseAfterLoadTick(NowMs());
        // No world talk before the load snapshot names the world: a scene started while a save was still loading
        // went out as world "default", and the AI filed it, its names and its memories under world_Traveler
        // (2026-12-07: one Primm resident was "Norm Ingram" in the lines and "Vic Quinlan" everywhere else).
        if (g_worldReady) {
            SceneCircleTick();
            SceneTick();
            ConversationHeadsTick(NowMs());
        }
    }
    if (!focus || !IsGameMode() || IsMenuOpen(kMenuType_Loading) || IsMenuOpen(kMenuType_Start)) {
        for (auto& kv : g_keyDown) kv.second = true;
        return;
    }
    if (Pressed('K')) OnTalk();
    if (micEdge) OnMic();
    if (Pressed('L') && !micEdge) OnListen();
    if (Pressed('O')) OnPlayerSpeak();
    if (Pressed('D')) OnDescribe();  // optional narrator key (HOTKEY_NARRATE), unbound by default
    if (Pressed('Y')) OnAcceptOrDecline(true);
    if (Pressed('N')) OnAcceptOrDecline(false);
}

std::string ControllerOnSave() {
    ++g_saveSeq;
    std::string ts = Timestamp();
    std::string frozen = "world_" + SafeId(PlayerName()) + "_" + ts + "_" + std::to_string(g_saveSeq);
    std::string next = frozen + "_session_" + ts;
    IpcSend("{\"command\":\"save_game\",\"world_id\":" + JsonStr(frozen) + ",\"parent_world_id\":" + JsonStr(g_worldId) +
            ",\"new_session_id\":" + JsonStr(next) + ",\"save_id\":" + JsonStr(frozen) + ",\"active_cell\":" + JsonStr(CellName()) +
            ",\"weather\":" + JsonStr(WeatherText()) + ",\"game_time\":" + JsonStr(GameTimeText()) + ",\"player_data\":" + PlayerDataJson() +
            ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    Log("Save checkpoint %s (continuing on %s)", frozen.c_str(), next.c_str());
    g_worldId = next;
    return frozen;
}

std::vector<std::uint32_t> ControllerHeldActors() {
    std::vector<std::uint32_t> ids = g_heldActors;
    ids.insert(ids.end(), g_releaseAfterLoad.begin(), g_releaseAfterLoad.end());
    return ids;
}

void ControllerReleaseAfterLoad(const std::vector<std::uint32_t>& ids) {
    g_releaseAfterLoad = ids;
    g_nextReleaseCheck = 0;
    if (!ids.empty()) Log("The save had %u NPC(s) held by a conversation: releasing them once they are near",
                          static_cast<unsigned>(ids.size()));
}

void ControllerOnLoad(const std::string& savedCheckpointId) {
    // Called at the START of loading a save: reset our own state only; the snapshot waits for the loading gate.
    Log("Save loading: plugin paused until the world is ready");
    EndConversation(true, false);
    g_gather = GatherState{};  // never run script lines while a save is loading
    g_heldActors.clear();
    g_heldReleaseAt = 0;
    g_turnTo.clear();
    g_keptLook.clear();
    WorldEventsReset();
    g_worldReady = false;
    g_readySince = 0;
    g_pendingCheckpoint = savedCheckpointId;
    g_loadSnapshotPending = true;
}

void ControllerOnNewGame() {
    Log("New game or save without plugin data: plugin paused until the world is ready");
    EndConversation(true, false);
    g_turnTo.clear();
    g_keptLook.clear();
    WorldEventsReset();
    g_worldReady = false;
    g_readySince = 0;
    g_worldId = "world_new_" + Timestamp();
    g_pendingCheckpoint.clear();
    g_loadSnapshotPending = true;
}

}  // namespace fnvai
