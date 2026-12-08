#include "presentation.h"

#include <windows.h>
#include <mmsystem.h>

#include <deque>

#include "common.h"
#include "controller.h"
#include "npc_voice.h"

#pragma comment(lib, "winmm.lib")

namespace fnvai {

namespace {

using QueueUIMessageFn = bool (*)(const char*, std::uint32_t, const char*, const char*, float);
using TileSetStringFn = void(__thiscall*)(void*, std::uint32_t, const char*, bool);
using TileSetFloatFn = void(__thiscall*)(void*, std::uint32_t, float, bool);
using TileGetFloatFn = float(__thiscall*)(void*, std::uint32_t);
using MenuAddTileFn = void*(__thiscall*)(void*, void*, const char*, std::uint32_t);

// --- AI indicator: a vault-boy icon in the top-right corner and a right-aligned label left of it --------------
// Vegas UI alpha is 0..255 (as in Fallout 3, where 1.0f was 1/255 and invisible).
constexpr float kIndicatorAlpha = 255.0f;
void* g_indHud = nullptr;
void* g_iconTile = nullptr;
void* g_labelTile = nullptr;
std::string g_status;
std::string g_shownStatus;
std::uint64_t g_statusWriteMs = 0;

std::string StatusIconName(const std::string& status) {
    if (status.rfind("icon:", 0) != 0) return std::string();
    const std::size_t bar = status.find('|');
    return status.substr(5, bar == std::string::npos ? std::string::npos : bar - 5);
}

std::string StatusIconLabel(const std::string& status) {
    if (status.rfind("icon:", 0) != 0) return std::string();
    const std::size_t bar = status.find('|');
    return bar == std::string::npos ? std::string() : status.substr(bar + 1);
}

const char* StatusIconFile(const std::string& status) {
    const std::string name = StatusIconName(status);
    if (name == "think") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_thinking.dds";
    if (name == "mic") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_surprised.dds";
    if (name == "listen") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_ninja.dds";
    if (name == "talk") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_very_happy.dds";
    if (name == "hear") return "Interface\\Icons\\Message Icons\\glow_message_radio_tower.dds";
    if (name == "error") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_in_pain.dds";
    if (name == "wait") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_neutral.dds";
    return nullptr;
}

// Creates the two tiles once per HUDMainMenu, under the HUD's root tile (Menu::tile at +4). Each template is
// tried once per HUD: a HUD replacer without one keeps whichever tile did attach, and nothing is re-added
// every refresh (Codex review 13:19).
void EnsureIndicatorTiles(void* hud) {
    if (hud == g_indHud) return;
    g_indHud = hud;
    g_iconTile = nullptr;
    g_labelTile = nullptr;
    g_shownStatus = "\x01";  // force a write once bound
    if (!hud || IsBadReadPtr(hud, 8)) return;
    void* root = *reinterpret_cast<void**>(static_cast<std::uint8_t*>(hud) + 4);
    if (!root || IsBadReadPtr(root, 8)) return;
    try {
        auto addTile = reinterpret_cast<MenuAddTileFn>(addr::kMenuAddTileFromTemplate);
        auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
        float screenW = 0.0f;
        try {
            screenW = reinterpret_cast<TileGetFloatFn>(addr::kTileGetFloatValue)(root, addr::kTileValueWidth);
        } catch (...) {
            screenW = 0.0f;
        }
        const float iconX = (screenW >= 640.0f && screenW <= 8192.0f) ? screenW - 56.0f : 1224.0f;
        void* icon = addTile(hud, root, "template_weapon_icon", 0);
        if (icon && !IsBadReadPtr(icon, 8)) {
            setFloat(icon, addr::kTileValueSystemColor, 0.0f, true);
            setFloat(icon, addr::kTileValueX, iconX, true);
            setFloat(icon, addr::kTileValueY, 18.0f, true);
            setFloat(icon, addr::kTileValueWidth, 36.0f, true);
            setFloat(icon, addr::kTileValueHeight, 36.0f, true);
            setFloat(icon, addr::kTileValueZoom, -1.0f, true);
            setFloat(icon, addr::kTileValueBrightness, kIndicatorAlpha, true);
            setFloat(icon, addr::kTileValueAlpha, 0.0f, true);
            setFloat(icon, addr::kTileValueVisible, 0.0f, true);
            g_iconTile = icon;
        }
        // Right-justified: its X is the text's right edge, just left of the icon.
        void* label = addTile(hud, root, "template_justify_right_text", 0);
        if (label && !IsBadReadPtr(label, 8)) {
            setFloat(label, addr::kTileValueSystemColor, 1.0f, true);
            setFloat(label, addr::kTileValueX, iconX - 8.0f, true);
            setFloat(label, addr::kTileValueY, 26.0f, true);
            setFloat(label, addr::kTileValueWrapWidth, 520.0f, true);
            setFloat(label, addr::kTileValueBrightness, kIndicatorAlpha, true);
            setFloat(label, addr::kTileValueAlpha, 0.0f, true);
            setFloat(label, addr::kTileValueVisible, 0.0f, true);
            g_labelTile = label;
        }
        Log("AI indicator bound: hud=%p root=%p icon=%p label=%p screenW=%.0f", hud, root, g_iconTile, g_labelTile, screenW);
    } catch (...) {
        g_iconTile = nullptr;
        g_labelTile = nullptr;
        Log("AI indicator: template attach failed; the corner indicator stays off");
    }
}

// Writes the indicator when it changed, and re-asserts it every 500 ms (the HUD refreshes its tiles).
void SyncIndicator() {
    const std::uint64_t now = NowMs();
    if (g_status == g_shownStatus && now - g_statusWriteMs < 500) return;
    if (g_status.empty() && g_shownStatus.empty()) return;
    void** slot = reinterpret_cast<void**>(addr::kHUDMainMenuPtr);
    if (!slot || IsBadReadPtr(slot, sizeof(void*))) return;
    void* hud = *slot;
    if (!hud || IsBadReadPtr(hud, 8)) return;
    try {
        EnsureIndicatorTiles(hud);
        auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
        auto setString = reinterpret_cast<TileSetStringFn>(addr::kTileSetStringValue);
        const char* file = StatusIconFile(g_status);
        const std::string label = file ? StatusIconLabel(g_status) : std::string();
        if (g_iconTile && !IsBadReadPtr(g_iconTile, 8)) {
            if (file) setString(g_iconTile, addr::kTileValueFilename, file, true);
            setFloat(g_iconTile, addr::kTileValueVisible, file ? 1.0f : 0.0f, true);
            setFloat(g_iconTile, addr::kTileValueAlpha, file ? kIndicatorAlpha : 0.0f, true);
        }
        if (g_labelTile && !IsBadReadPtr(g_labelTile, 8)) {
            setString(g_labelTile, addr::kTileValueString, label.c_str(), true);
            setFloat(g_labelTile, addr::kTileValueVisible, label.empty() ? 0.0f : 1.0f, true);
            setFloat(g_labelTile, addr::kTileValueAlpha, label.empty() ? 0.0f : kIndicatorAlpha, true);
        }
        g_shownStatus = g_status;
        g_statusWriteMs = now;
    } catch (...) {
        Log("AI indicator: tile write failed");
        g_iconTile = nullptr;
        g_labelTile = nullptr;
    }
}

void LogSubtitleState(const std::string& text, const char* state) {
    static std::string lastText;
    static std::string lastState;
    static std::uint64_t lastLogMs = 0;
    const std::uint64_t now = NowMs();
    const bool changed = text != lastText || state != lastState;
    const std::uint64_t minInterval = changed ? 1000 : 5000;
    if (now - lastLogMs < minInterval) return;
    lastText = text;
    lastState = state;
    lastLogMs = now;
    Log("HUD subtitle %s: len=%u text=%.120s", state, static_cast<unsigned>(text.size()), text.c_str());
}

bool SetHudSubtitle(const std::string& text) {
    void** slot = reinterpret_cast<void**>(addr::kHUDMainMenuPtr);
    if (!slot || IsBadReadPtr(slot, sizeof(void*))) {
        LogSubtitleState(text, "unavailable: HUDMainMenu pointer slot unreadable");
        return false;
    }
    void* hud = *slot;
    if (!hud || IsBadReadPtr(hud, addr::kHudTileSubtitleRect + sizeof(void*))) {
        LogSubtitleState(text, "unavailable: HUDMainMenu missing");
        return false;
    }
    auto* base = static_cast<std::uint8_t*>(hud);
    void* textTile = *reinterpret_cast<void**>(base + addr::kHudTileSubtitleText);
    void* rectTile = *reinterpret_cast<void**>(base + addr::kHudTileSubtitleRect);
    bool wroteText = false;
    bool wroteRect = false;
    try {
        if (textTile && !IsBadReadPtr(textTile, 8)) {
            reinterpret_cast<TileSetStringFn>(addr::kTileSetStringValue)(textTile, addr::kTileValueString, text.c_str(), true);
            wroteText = true;
        }
        if (rectTile && !IsBadReadPtr(rectTile, 8)) {
            const float vis = text.empty() ? 0.0f : 1.0f;
            reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue)(rectTile, addr::kTileValueVisible, vis, true);
            // Tile alpha is 0..255 (Fallout 3 found 1.0 left its subtitle box nearly invisible).
            reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue)(rectTile, addr::kTileValueAlpha, text.empty() ? 0.0f : 255.0f, true);
            wroteRect = true;
        }
    } catch (...) {
        LogSubtitleState(text, "ERROR: tile write faulted");
        return false;
    }
    if (!wroteText || !wroteRect) {
        LogSubtitleState(text, "ERROR: subtitle tile unavailable");
        return false;
    }
    LogSubtitleState(text, "reasserted; visual delivery remains unverified");
    return wroteText && wroteRect;
}

struct Line {
    LineSpec spec;
    std::uint32_t ticket = 0;
    std::uint64_t queuedAt = 0;
    bool subtitleShown = false;
    LineFate fate = LineFate::Heard;  // world talk: looked at again every 300 ms while the line waits its turn
    std::uint64_t fateAt = 0;
};

// The voice worker waits up to 100s for the daemon's .ogg and .lip. Leaving at 2.2s played the line
// through the speakers before the mouth file existed, so Say and lip sync never started.
constexpr std::uint64_t kMaxVoiceWaitMs = 100000;

std::deque<Line> g_lines;
void (*g_lineReporter)(const std::string&, LineFate) = nullptr;

void ReportLine(const LineSpec& s, LineFate fate) {
    if (g_lineReporter && !s.lineKey.empty()) g_lineReporter(s.lineKey, fate);
}
std::uint64_t g_lineEndsAt = 0;
bool g_lineActive = false;
bool g_lineSilent = false;     // the line now playing has no voice file (subtitle only)
std::string g_lineSpeaker;     // who is saying the line now playing
std::uint32_t g_lastSpeaker = 0;
std::string g_activeSubtitle;

double EstimateSeconds(const std::string& text) {
    double words = 1.0;
    for (char c : text) words += (c == ' ') ? 1.0 : 0.0;
    return words * 0.38 + 0.8;
}

void ShowChunked(const std::string& speaker, const std::string& text, double seconds) {
    // The HUD message box wraps poorly past ~110 characters; split on word boundaries.
    const size_t kMax = 110;
    std::string prefix = speaker.empty() ? "" : speaker + ": ";
    std::string rest = text;
    std::deque<std::string> chunks;
    while (!rest.empty()) {
        size_t room = kMax - (chunks.empty() ? prefix.size() : 0);
        if (rest.size() <= room) {
            chunks.push_back(rest);
            break;
        }
        size_t cut = rest.rfind(' ', room);
        if (cut == std::string::npos || cut < room / 2) cut = room;
        chunks.push_back(rest.substr(0, cut));
        rest.erase(0, cut);
        while (!rest.empty() && rest[0] == ' ') rest.erase(0, 1);
    }
    std::string shown = prefix;
    for (size_t i = 0; i < chunks.size(); ++i) {
        if (i) shown += " ";
        shown += chunks[i];
    }
    SetHudSubtitle(shown);
    g_activeSubtitle = shown;
    (void)seconds;
}

void PlayFromSpeakers(const std::string& audio) {
    std::string path = GameRoot() + "Data\\";
    for (char c : audio) path += (c == '/') ? '\\' : c;
    if (!PlaySoundA(path.c_str(), nullptr, SND_FILENAME | SND_ASYNC | SND_NODEFAULT)) Log("Voice playback failed for %s", path.c_str());
}

void Begin(const Line& line, LineFate fate) {
    const LineSpec& s = line.spec;
    const bool heard = fate == LineFate::Heard;
    ReportLine(s, fate);
    double secs = s.seconds > 0.2 ? s.seconds : EstimateSeconds(s.text);
    Log("Begin line: speaker=%s text=%.120s audio=%s ticket=%u state=%d%s", s.speaker.c_str(), s.text.c_str(),
        s.audioFile.empty() ? "-" : s.audioFile.c_str(), static_cast<unsigned>(line.ticket),
        line.ticket ? static_cast<int>(NpcVoiceState(line.ticket)) : -1, heard ? "" : " (out of the player's earshot)");
    if (heard) {
        ShowChunked(s.speaker, s.text, secs);
    } else {  // said where the player cannot hear: the game's 3D sound fades it, and no words go on screen
        g_activeSubtitle.clear();
        SetHudSubtitle("");
    }
    if (!s.audioFile.empty()) {
        const int voiceState = line.ticket ? static_cast<int>(NpcVoiceState(line.ticket)) : -1;
        bool fromNpc = line.ticket && voiceState == static_cast<int>(SlotState::Ready) &&
                       NpcVoiceSpeak(line.ticket, s.speakerRefId, s.toPlayer);
        Log("Begin line audio route=%s", fromNpc ? "npc-unverified" : "speakers");
        if (fromNpc) {
            BeginSpeakerGaze(s.speakerRefId, s.sceneRequest, s.toPlayer);
            Log("NPC voice WARNING: xNVSE accepted the dispatch, but the engine's selected audio has not been identity-verified ticket=%u text=%.120s",
                static_cast<unsigned>(line.ticket), s.text.c_str());
        }
        if (!fromNpc && line.ticket)
            Log("Playback diagnostic: NPC voice ticket=%u not ready (state=%d); solution=wait for stable OGG/LIP pair or use complete speaker fallback",
                static_cast<unsigned>(line.ticket), voiceState);
        // World talk is said by its NPC or not at all: a flat desktop WAV would not fade with distance.
        if (!fromNpc && s.worldTalk) Log("World talk line has no NPC voice; not played through the speakers: %s", s.speaker.c_str());
        else if (!fromNpc) PlayFromSpeakers(s.audioFile);
    }
    if (s.speakerRefId) g_lastSpeaker = s.speakerRefId;
    g_lineEndsAt = NowMs() + static_cast<std::uint64_t>(secs * 1000.0) + 250;
    g_lineSilent = s.audioFile.empty();
    g_lineSpeaker = s.speaker;
    g_lineActive = true;
}

}  // namespace

void HudMessage(const std::string& text, float seconds) {
    if (text.empty()) return;
    char buf[224] = {};
    strncpy_s(buf, text.c_str(), sizeof(buf) - 1);
    try {
        reinterpret_cast<QueueUIMessageFn>(addr::kQueueUIMessage)(buf, 0, nullptr, nullptr, seconds);
    } catch (...) {
        Log("QueueUIMessage failed");
    }
}

void SetHudStatus(const std::string& status) {
    if (status == g_status) return;
    g_status = status;
    Log("HUD status: %.120s", status.c_str());
    SyncIndicator();
}

void QueueLine(const LineSpec& spec) {
    if (spec.text.empty()) {
        Log("Queue line skipped: empty text audio=%s", spec.audioFile.empty() ? "-" : spec.audioFile.c_str());
        ReportLine(spec, LineFate::Dropped);
        return;
    }
    Line line;
    line.spec = spec;
    line.queuedAt = NowMs();
    if (!spec.audioFile.empty() && spec.speakerRefId && spec.voiceTypeId) line.ticket = NpcVoicePrepare(spec.audioFile, spec.voiceTypeId);
    Log("Queue line: speaker=%s text=%.120s audio=%s ref=%08X voice=%08X ticket=%u", spec.speaker.c_str(), spec.text.c_str(),
        spec.audioFile.empty() ? "-" : spec.audioFile.c_str(), static_cast<unsigned>(spec.speakerRefId),
        static_cast<unsigned>(spec.voiceTypeId), static_cast<unsigned>(line.ticket));
    g_lines.push_back(line);
}

void QueueLine(const std::string& speaker, const std::string& text, const std::string& audioFile, double seconds) {
    LineSpec s;
    s.speaker = speaker;
    s.text = text;
    s.audioFile = audioFile;
    s.seconds = seconds;
    QueueLine(s);
}

void StopAllLines(bool touchWorld) {
    EndSpeakerGaze(touchWorld);
    for (const Line& queued : g_lines) ReportLine(queued.spec, LineFate::Dropped);
    g_lines.clear();
    g_lineActive = false;
    g_activeSubtitle.clear();
    SetHudSubtitle("");
    PlaySoundA(nullptr, nullptr, 0);
}

bool LinesPlaying() { return g_lineActive || !g_lines.empty(); }

void SetLineReporter(void (*report)(const std::string& lineKey, LineFate fate)) { g_lineReporter = report; }

// The scene ended (its people broke up, or the player went through a door): its lines still waiting are not said.
void DropSceneLines(std::uint32_t sceneRequest) {
    if (!sceneRequest) return;
    bool shownWaiting = false;
    for (auto it = g_lines.begin(); it != g_lines.end();) {
        if (it->spec.sceneRequest != sceneRequest) {
            ++it;
            continue;
        }
        shownWaiting = shownWaiting || it->subtitleShown;
        ReportLine(it->spec, LineFate::Dropped);
        Log("Scene line dropped (the scene ended): %s", it->spec.speaker.c_str());
        it = g_lines.erase(it);
    }
    if (shownWaiting && !g_lineActive) {
        g_activeSubtitle.clear();
        SetHudSubtitle("");
    }
}

double CurrentLineSecondsLeft() {
    if (!g_lineActive) return 0.0;
    std::uint64_t now = NowMs();
    return now >= g_lineEndsAt ? 0.0 : static_cast<double>(g_lineEndsAt - now) / 1000.0;
}

std::uint32_t LastSpeakerRefId() { return g_lastSpeaker; }

bool CurrentLineSilent() { return g_lineActive && g_lineSilent; }

std::string CurrentLineSpeaker() { return g_lineActive ? g_lineSpeaker : std::string(); }

std::size_t QueuedLines() { return g_lines.size(); }

void PresentationTick() {
    SyncIndicator();
    if (g_lineActive && NowMs() < g_lineEndsAt) {
        // HUDMainMenu refreshes its subtitle tree during normal frame work.
        // Re-assert our line while it is active so a refresh cannot erase the
        // generated dialogue after the initial tile write.
        if (!g_activeSubtitle.empty()) SetHudSubtitle(g_activeSubtitle);
        return;
    }
    if (g_lineActive) EndSpeakerGaze(true);
    if (g_lineActive && g_lines.empty()) {
        g_activeSubtitle.clear();
        SetHudSubtitle("");
    }
    g_lineActive = false;
    if (g_lines.empty()) return;
    Line& next = g_lines.front();
    const std::uint64_t now = NowMs();
    // The mouth file can still be encoding. Show the words now; start Say when the file is ready.
    const bool waiting = next.ticket && NpcVoiceState(next.ticket) == SlotState::Pending && now - next.queuedAt < kMaxVoiceWaitMs;
    // World talk is heard, said out of the player's earshot (a conversation goes on when the player walks away), or
    // dropped. Once its words are on screen the line is said as heard.
    if (next.spec.worldTalk && !next.subtitleShown) {
        if (now >= next.fateAt) {
            next.fate = WorldLineFate(next.spec.speakerRefId, next.spec.sceneRequest);
            next.fateAt = now + 300;
        }
        if (next.fate == LineFate::Dropped) {
            Log("World talk line no longer in earshot: %s", next.spec.speaker.c_str());
            ReportLine(next.spec, LineFate::Dropped);
            g_lines.pop_front();
            g_activeSubtitle.clear();
            SetHudSubtitle("");
            return;
        }
        if (next.fate == LineFate::Waiting) return;  // its NPC is still walking over to the others
    }
    if (waiting) {
        if (!next.subtitleShown && next.fate == LineFate::Heard) {
            Log("Presentation waiting for voice ticket=%u; showing subtitle while pending", static_cast<unsigned>(next.ticket));
            ShowChunked(next.spec.speaker, next.spec.text, next.spec.seconds);
            next.subtitleShown = true;
        }
        return;
    }
    if (next.ticket && NpcVoiceState(next.ticket) == SlotState::Pending) {
        Log("Playback diagnostic: voice ticket=%u exceeded wait window; solution=mark the generated pair failed instead of starting partial audio",
            static_cast<unsigned>(next.ticket));
    }
    Line line = next;
    g_lines.pop_front();
    Begin(line, line.subtitleShown ? LineFate::Heard : line.fate);
}

}  // namespace fnvai
