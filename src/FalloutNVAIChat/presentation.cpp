#include "presentation.h"

#include <windows.h>
#include <mmsystem.h>

#include <deque>
#include <vector>

#include "common.h"
#include "controller.h"
#include "game_state.h"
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
constexpr float kHudFullAlpha = 255.0f;
constexpr float kHudStatusAlpha = 235.0f;
// Keep the persistent control/status line below the subtitle band (FO3 parity).
constexpr float kHudStatusYOffset = 80.0f;
void* g_indHud = nullptr;
void* g_iconTile = nullptr;
void* g_labelTile = nullptr;
void* g_statusHud = nullptr;
void* g_statusRect = nullptr;
void* g_statusTile = nullptr;
std::string g_status;
std::string g_shownStatus;
std::string g_shownCenterStatus;
std::uint64_t g_statusWriteMs = 0;
std::uint64_t g_centerStatusWriteMs = 0;

std::string StatusIconName(const std::string& status) {
    if (status.rfind("icon:", 0) != 0) return std::string();
    const std::size_t bar = status.find('|');
    return status.substr(5, bar == std::string::npos ? std::string::npos : bar - 5);
}

std::string StatusIconLabel(const std::string& status) {
    if (status.rfind("icon:", 0) != 0) return std::string();
    // Belt-and-suspenders with controller Indicator(): while sneaking, never draw a corner
    // label — vanilla HIDDEN/DETECTED owns the top-center band.
    if (Sneaking(Player())) return std::string();
    const std::size_t bar = status.find('|');
    if (bar == std::string::npos) return std::string();
    std::string label = status.substr(bar + 1);
    if (label.size() > 72) label = label.substr(0, 69) + "...";
    return label;
}

// Fallout's HUD tiles are CP1252. Map common UTF-8 punctuation so em dashes / smart quotes do not become mojibake.
std::string SanitizeForHud(const std::string& utf8) {
    std::string out;
    out.reserve(utf8.size());
    const unsigned char* p = reinterpret_cast<const unsigned char*>(utf8.data());
    const std::size_t n = utf8.size();
    for (std::size_t i = 0; i < n;) {
        unsigned char c = p[i];
        if (c < 0x80) {
            out += static_cast<char>(c);
            ++i;
            continue;
        }
        if (c == 0xE2 && i + 2 < n && p[i + 1] == 0x80) {
            unsigned char b2 = p[i + 2];
            if (b2 == 0x94 || b2 == 0x93) { out += '-'; i += 3; continue; }         // em/en dash
            if (b2 == 0x98 || b2 == 0x99) { out += '\''; i += 3; continue; }        // smart single quotes
            if (b2 == 0x9C || b2 == 0x9D) { out += '"'; i += 3; continue; }         // smart double quotes
            if (b2 == 0xA6) { out += "..."; i += 3; continue; }                     // ellipsis
        }
        if (c == 0xC2 && i + 1 < n && p[i + 1] == 0xA0) { out += ' '; i += 2; continue; }  // NBSP
        if ((c & 0xE0) == 0xC0 && i + 1 < n) {
            std::uint32_t cp = ((c & 0x1Fu) << 6) | (p[i + 1] & 0x3Fu);
            if (cp <= 0xFF) out += static_cast<char>(cp);
            i += 2;
        } else if ((c & 0xF0) == 0xE0 && i + 2 < n) {
            i += 3;
        } else if ((c & 0xF8) == 0xF0 && i + 3 < n) {
            i += 4;
        } else {
            ++i;
        }
    }
    return out;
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
    // Do not add tiles while a loading menu owns the screen. That drops the load movie to black.
    if (IsMenuMode()) return;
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
            // Y is the bottom of a wrapped label. An error is two lines, and Y=26 put the first line above the screen.
            setFloat(label, addr::kTileValueY, 58.0f, true);
            setFloat(label, addr::kTileValueWrapWidth, 300.0f, true);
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

void ConfigureStatusTile(void* tile, float rectWidth) {
    if (!tile || IsBadReadPtr(tile, 8)) return;
    auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
    setFloat(tile, addr::kTileValueBrightness, kHudFullAlpha, true);
    setFloat(tile, addr::kTileValueSystemColor, 1.0f, true);
    setFloat(tile, addr::kTileValueX, rectWidth * 0.5f, true);
    setFloat(tile, addr::kTileValueWrapWidth, rectWidth, true);
    setFloat(tile, addr::kTileValueY, kHudStatusYOffset, true);
    setFloat(tile, addr::kTileValueAlpha, 0.0f, true);
    setFloat(tile, addr::kTileValueVisible, 0.0f, true);
}

void EnsureStatusTile(void* hud, void* rectTile) {
    if (IsMenuMode()) return;
    if (hud == g_statusHud && rectTile == g_statusRect && g_statusTile && !IsBadReadPtr(g_statusTile, 8)) return;
    g_statusHud = hud;
    g_statusRect = rectTile;
    g_statusTile = nullptr;
    g_shownCenterStatus = "\x01";  // force a write once bound
    if (!hud || !rectTile || IsBadReadPtr(hud, 8) || IsBadReadPtr(rectTile, 8)) return;
    float rectWidth = 750.0f;
    try {
        float w = reinterpret_cast<TileGetFloatFn>(addr::kTileGetFloatValue)(rectTile, addr::kTileValueWidth);
        if (w >= 200.0f && w <= 4096.0f) rectWidth = w;
    } catch (...) {
    }
    try {
        auto addTile = reinterpret_cast<MenuAddTileFn>(addr::kMenuAddTileFromTemplate);
        void* status = addTile(hud, rectTile, "template_justify_center_text", 0);
        if (status && !IsBadReadPtr(status, 8)) {
            ConfigureStatusTile(status, rectWidth);
            g_statusTile = status;
            Log("HUD status tile bound: hud=%p rect=%p status=%p width=%.0f y=%.0f", hud, rectTile, g_statusTile,
                rectWidth, kHudStatusYOffset);
        }
    } catch (...) {
        g_statusTile = nullptr;
        Log("HUD status tile template attach failed; center status stays off");
    }
}

// Non-icon status (offers/requests) sits below the subtitle band. Icon states stay in the corner.
void SyncStatusBelowSubtitles(bool subtitleShown) {
    const bool iconStatus = g_status.rfind("icon:", 0) == 0;
    const bool sneaking = Sneaking(Player());
    const bool statusShown = !g_status.empty() && !subtitleShown && !iconStatus && !sneaking;
    const std::string shown = statusShown ? g_status : std::string();
    const std::uint64_t now = NowMs();
    if (shown == g_shownCenterStatus && now - g_centerStatusWriteMs < 500) return;

    void** slot = reinterpret_cast<void**>(addr::kHUDMainMenuPtr);
    if (!slot || IsBadReadPtr(slot, sizeof(void*))) return;
    void* hud = *slot;
    if (!hud || IsBadReadPtr(hud, addr::kHudTileSubtitleRect + sizeof(void*))) return;
    void* rectTile = *reinterpret_cast<void**>(static_cast<std::uint8_t*>(hud) + addr::kHudTileSubtitleRect);
    if (!rectTile || IsBadReadPtr(rectTile, 8)) return;
    try {
        EnsureStatusTile(hud, rectTile);
        if (!g_statusTile || IsBadReadPtr(g_statusTile, 8)) return;
        auto setString = reinterpret_cast<TileSetStringFn>(addr::kTileSetStringValue);
        auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
        setString(g_statusTile, addr::kTileValueString, shown.c_str(), true);
        setFloat(g_statusTile, addr::kTileValueVisible, shown.empty() ? 0.0f : 1.0f, true);
        setFloat(g_statusTile, addr::kTileValueAlpha, shown.empty() ? 0.0f : kHudStatusAlpha, true);
        setFloat(g_statusTile, addr::kTileValueBrightness, kHudFullAlpha, true);
        // Keep the subtitle rect visible while either dialogue or a center status line is up.
        if (subtitleShown || statusShown) {
            setFloat(rectTile, addr::kTileValueVisible, 1.0f, true);
            setFloat(rectTile, addr::kTileValueAlpha, kHudFullAlpha, true);
        }
        g_shownCenterStatus = shown;
        g_centerStatusWriteMs = now;
    } catch (...) {
        Log("HUD status tile write failed");
        g_statusTile = nullptr;
    }
}

bool SetHudSubtitle(const std::string& text) {
    const std::string clean = SanitizeForHud(text);
    void** slot = reinterpret_cast<void**>(addr::kHUDMainMenuPtr);
    if (!slot || IsBadReadPtr(slot, sizeof(void*))) {
        LogSubtitleState(clean, "unavailable: HUDMainMenu pointer slot unreadable");
        return false;
    }
    void* hud = *slot;
    if (!hud || IsBadReadPtr(hud, addr::kHudTileSubtitleRect + sizeof(void*))) {
        LogSubtitleState(clean, "unavailable: HUDMainMenu missing");
        return false;
    }
    auto* base = static_cast<std::uint8_t*>(hud);
    void* textTile = *reinterpret_cast<void**>(base + addr::kHudTileSubtitleText);
    void* rectTile = *reinterpret_cast<void**>(base + addr::kHudTileSubtitleRect);
    bool wroteText = false;
    bool wroteRect = false;
    try {
        auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
        const bool show = !clean.empty();
        if (textTile && !IsBadReadPtr(textTile, 8)) {
            reinterpret_cast<TileSetStringFn>(addr::kTileSetStringValue)(textTile, addr::kTileValueString, clean.c_str(), true);
            // String alone stays invisible when the subtitle text tile's own alpha/visible is 0
            // (subtitles option off, or the menu refresh hides the words).
            setFloat(textTile, addr::kTileValueVisible, show ? 1.0f : 0.0f, true);
            setFloat(textTile, addr::kTileValueAlpha, show ? kHudFullAlpha : 0.0f, true);
            setFloat(textTile, addr::kTileValueBrightness, kHudFullAlpha, true);
            wroteText = true;
        }
        if (rectTile && !IsBadReadPtr(rectTile, 8)) {
            const bool keepRect = show || (!g_status.empty() && g_status.rfind("icon:", 0) != 0 && !Sneaking(Player()));
            setFloat(rectTile, addr::kTileValueVisible, keepRect ? 1.0f : 0.0f, true);
            // Tile alpha is 0..255 (Fallout 3 found 1.0 left its subtitle box nearly invisible).
            setFloat(rectTile, addr::kTileValueAlpha, keepRect ? kHudFullAlpha : 0.0f, true);
            wroteRect = true;
        }
        SyncStatusBelowSubtitles(!clean.empty());
    } catch (...) {
        LogSubtitleState(clean, "ERROR: tile write faulted");
        return false;
    }
    if (!wroteText || !wroteRect) {
        LogSubtitleState(clean, "ERROR: subtitle tile unavailable");
        return false;
    }
    LogSubtitleState(clean, "reasserted");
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

// Wait for the voice worker to finish copying a stable .ogg/.lip pair. The worker itself gives the
// daemon a few seconds; this covers that plus a short queue. 2.2s used Speakers before the mouth
// file existed; 100s left lines hung on Pending long after the pair had failed.
constexpr std::uint64_t kMaxVoiceWaitMs = 12000;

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

struct SubStep {
    std::string text;
    std::uint64_t until = 0;
};
std::deque<SubStep> g_subSteps;

// The whole line used to sit on screen at once, so the words were read before the voice reached them.
// Each piece stays up for its share of the voice length.
bool StartSubtitle(const std::string& speaker, const std::string& text, double seconds) {
    g_subSteps.clear();
    const std::string prefix = speaker.empty() ? std::string() : SanitizeForHud(speaker) + ": ";
    std::string rest = SanitizeForHud(text);
    std::vector<std::string> parts;
    constexpr std::size_t kRoom = 100;
    while (!rest.empty()) {
        const std::size_t room = kRoom > (parts.empty() ? prefix.size() : 0)
                                     ? kRoom - (parts.empty() ? prefix.size() : 0)
                                     : 40;
        if (rest.size() <= room) {
            parts.push_back(rest);
            break;
        }
        std::size_t cut = rest.rfind(' ', room);
        if (cut == std::string::npos || cut < room / 2) cut = room;
        parts.push_back(rest.substr(0, cut));
        rest.erase(0, cut);
        while (!rest.empty() && rest[0] == ' ') rest.erase(rest.begin());
    }
    if (parts.empty()) return false;
    double words = 0.0;
    std::vector<double> share;
    for (const std::string& part : parts) {
        double n = 1.0;
        for (char c : part) if (c == ' ') n += 1.0;
        share.push_back(n);
        words += n;
    }
    if (seconds < 0.2) seconds = EstimateSeconds(text);
    std::uint64_t at = NowMs();
    for (std::size_t i = 0; i < parts.size(); ++i) {
        at += static_cast<std::uint64_t>((share[i] / words) * seconds * 1000.0);
        g_subSteps.push_back(SubStep{prefix + parts[i], at});
    }
    g_activeSubtitle = g_subSteps.front().text;
    return SetHudSubtitle(g_activeSubtitle);
}

void AdvanceSubtitle() {
    if (g_subSteps.size() < 2 || NowMs() < g_subSteps.front().until) return;
    g_subSteps.pop_front();
    g_activeSubtitle = g_subSteps.front().text;
    SetHudSubtitle(g_activeSubtitle);
}

constexpr bool kUseVerifiedSpeakerFallback = false;
constexpr bool kBridgeNativeLipWithVerifiedWav = false;

void PlayFromSpeakers(const std::string& audio) {
    if (audio.empty()) {
        Log("Voice playback ERROR: Speakers fallback got empty audio path");
        return;
    }
    std::string path = GameRoot() + "Data\\";
    for (char c : audio) path += (c == '/') ? '\\' : c;
    if (path.size() >= MAX_PATH) {
        Log("Voice playback ERROR: Speakers path too long len=%u", static_cast<unsigned>(path.size()));
        return;
    }
    if (GetFileAttributesA(path.c_str()) == INVALID_FILE_ATTRIBUTES) {
        Log("Voice playback ERROR: generated WAV is missing path=%s", path.c_str());
        return;
    }
    if (!PlaySoundA(path.c_str(), nullptr, SND_FILENAME | SND_ASYNC | SND_NODEFAULT))
        Log("Voice playback ERROR: PlaySound rejected generated WAV path=%s", path.c_str());
    else
        Log("Voice playback: verified WAV accepted by host audio path=%s", path.c_str());
}

void Begin(const Line& line, LineFate fate) {
    const LineSpec& s = line.spec;
    const bool heard = fate == LineFate::Heard;
    if (!s.autoTalk) ReportLine(s, fate);
    double secs = s.seconds > 0.2 ? s.seconds : EstimateSeconds(s.text);
    Log("Begin line: speaker=%s text=%.120s audio=%s ticket=%u state=%d%s", s.speaker.c_str(), s.text.c_str(),
        s.audioFile.empty() ? "-" : s.audioFile.c_str(), static_cast<unsigned>(line.ticket),
        line.ticket ? static_cast<int>(NpcVoiceState(line.ticket)) : -1, heard ? "" : " (out of the player's earshot)");
    if (heard) {
        const bool shown = StartSubtitle(s.speaker, s.text, secs);
        if (s.autoTalk) {
            // New six-turn receipts mean actual native HUD tile writes, not merely dequeued lines.
            ReportLine(s, shown ? LineFate::Heard : LineFate::Dropped);
            if (!shown) {
                g_subSteps.clear();
                g_activeSubtitle.clear();
                Log("Auto Talk line not recorded: native subtitle tiles failed");
                return;
            }
        }
    } else {  // said where the player cannot hear: the game's 3D sound fades it, and no words go on screen
        g_subSteps.clear();
        g_activeSubtitle.clear();
        SetHudSubtitle("");
    }
    if (!s.audioFile.empty()) {
        const int voiceState = line.ticket ? static_cast<int>(NpcVoiceState(line.ticket)) : -1;
        if (kUseVerifiedSpeakerFallback) {
            Log("Playback diagnostic: native NV dispatch explicitly bypassed; ticket=%u state=%d; using verified WAV fallback",
                static_cast<unsigned>(line.ticket), voiceState);
            if (!s.worldTalk || heard) PlayFromSpeakers(s.audioFile);
        } else {
            bool fromNpc = line.ticket && voiceState == static_cast<int>(SlotState::Ready) &&
                           NpcVoiceSpeak(line.ticket, s.speakerRefId, s.toPlayer);
            if (fromNpc) BeginSpeakerGaze(s.speakerRefId, s.sceneRequest, s.toPlayer);
            Log("Begin line audio route=%s", fromNpc && !kBridgeNativeLipWithVerifiedWav ? "native-only" : "host-wav");
            if (fromNpc && kBridgeNativeLipWithVerifiedWav) {
                Log("Playback diagnostic: native NV lip calls returned; using verified WAV audio bridge ticket=%u",
                    static_cast<unsigned>(line.ticket));
                PlayFromSpeakers(s.audioFile);
            }
            if (fromNpc && !kBridgeNativeLipWithVerifiedWav)
                Log("Playback diagnostic: native NV 3D speech accepted; desktop WAV bridge disabled ticket=%u",
                    static_cast<unsigned>(line.ticket));
            if (!fromNpc && line.ticket)
                Log("Playback diagnostic: Speakers-instead-of-mouth ticket=%u state=%d; native NV / Say lip path unavailable",
                    static_cast<unsigned>(line.ticket), voiceState);
            if (!fromNpc && s.worldTalk && !heard)
                Log("World talk line has no NPC voice; not played through the speakers (out of earshot): %s", s.speaker.c_str());
            else if (!fromNpc) {
                Log("Playback diagnostic: %s Speakers fallback ticket=%u path=%s",
                    s.worldTalk ? "world talk desktop" : "desktop (no NPC mouth)",
                    static_cast<unsigned>(line.ticket), s.audioFile.c_str());
                PlayFromSpeakers(s.audioFile);
            }
        }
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
    std::string clean = SanitizeForHud(text);
    char buf[224] = {};
    strncpy_s(buf, clean.c_str(), sizeof(buf) - 1);
    try {
        reinterpret_cast<QueueUIMessageFn>(addr::kQueueUIMessage)(buf, 0, nullptr, nullptr, seconds);
    } catch (...) {
        Log("QueueUIMessage failed");
    }
}

void SetHudStatus(const std::string& status) {
    std::string clean = SanitizeForHud(status);
    if (clean == g_status) return;
    g_status = clean;
    Log("HUD status: %.120s", clean.c_str());
    SyncIndicator();
    SyncStatusBelowSubtitles(!g_activeSubtitle.empty());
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
    g_subSteps.clear();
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
    SyncStatusBelowSubtitles(!g_activeSubtitle.empty());
    if (g_lineActive && NowMs() < g_lineEndsAt) {
        // HUDMainMenu refreshes its subtitle tree during normal frame work.
        // Re-assert the current chunk so a refresh cannot erase the line.
        AdvanceSubtitle();
        if (!g_activeSubtitle.empty()) SetHudSubtitle(g_activeSubtitle);
        return;
    }
    if (g_lineActive) EndSpeakerGaze(true);
    if (g_lineActive && g_lines.empty()) {
        g_subSteps.clear();
        g_activeSubtitle.clear();
        SetHudSubtitle("");
    }
    g_lineActive = false;
    if (g_lines.empty()) return;
    Line& next = g_lines.front();
    // A cast departure invalidates the remaining unsaid Autotalk lines, including player lines.
    if (next.spec.autoTalk && !next.subtitleShown && !AutoTalkCastStillPresent(next.spec.sceneRequest)) {
        ReportLine(next.spec, LineFate::Dropped);
        g_lines.pop_front();
        g_activeSubtitle.clear();
        SetHudSubtitle("");
        return;
    }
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
    if (waiting) return;
    if (next.ticket && NpcVoiceState(next.ticket) == SlotState::Pending) {
        NpcVoiceFail(next.ticket, "presentation wait exceeded; recover with Speakers fallback if allowed");
        Log("Playback diagnostic: voice ticket=%u exceeded %llums Pending window; marked Failed for faster recovery",
            static_cast<unsigned>(next.ticket), static_cast<unsigned long long>(kMaxVoiceWaitMs));
    }
    Line line = next;
    g_lines.pop_front();
    Begin(line, line.subtitleShown ? LineFate::Heard : line.fate);
}

}  // namespace fnvai
