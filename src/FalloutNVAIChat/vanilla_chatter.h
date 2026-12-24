#pragma once
// Vanilla ambient chatter mute while Sentient talks (port of Oblivion's set_chatter_suppressed_main).
//
// Random greetings ("Hello"), idle chatter, spectator/detection remarks and NPC-to-NPC random
// conversations are timed or gated by game settings (GMSTs). Quest dialogue, the dialogue menu,
// scripted Say/ForceGreet and bard or quest scenes do not use them, so they keep working.
//
// Each GMST is a static Setting object in the exe: { vtable*, Data data, const char* name } (x64 and
// x86 alike: data at one pointer, name at two pointers). The exe's own startup code sets the name
// pointer, and ESP GMST overrides write the same object, so reading `data` gives the live value.
// Located by scanning the image's writable sections for a pointer to the exact name string, no
// version-specific address. Header-only; every plugin includes it from its controller.

#include <windows.h>
#include <cstdint>
#include <cstring>
#include <string>

namespace sentient_chatter {

struct Gmst {
    const char* name;
    float quiet;
    float saved;
    float* value;
    bool looked;
};

inline Gmst g_gmsts[] = {
    {"fAISocialchanceForConversation", 0.0f, 0.0f, nullptr, false},          // NPC-to-NPC random talk (exterior)
    {"fAISocialchanceForConversationInterior", 0.0f, 0.0f, nullptr, false},  // ... (interior)
    {"fAISocialRadiusToTriggerConversation", 0.0f, 0.0f, nullptr, false},
    {"fAISocialRadiusToTriggerConversationInterior", 0.0f, 0.0f, nullptr, false},
    {"fAIMinGreetingDistance", 0.0f, 0.0f, nullptr, false},                  // "Hello" greetings
    {"fAIGreetingTimer", 100000.0f, 0.0f, nullptr, false},
    {"fAISpectatorCommentTimer", 100000.0f, 0.0f, nullptr, false},
    {"fIdleChatterCommentTimer", 100000.0f, 0.0f, nullptr, false},          // idle comments
    {"fDetectionCommentTimer", 100000.0f, 0.0f, nullptr, false},            // "What was that?" remarks
};
inline bool g_muted = false;

struct Range { std::uintptr_t lo, hi; };

inline bool ImageRanges(Range& image, Range* writable, int& nWritable, Range* readonlyData, int& nReadonly) {
    auto* base = reinterpret_cast<std::uint8_t*>(GetModuleHandleW(nullptr));
    if (!base) return false;
    auto* dos = reinterpret_cast<IMAGE_DOS_HEADER*>(base);
    auto* nt = reinterpret_cast<IMAGE_NT_HEADERS*>(base + dos->e_lfanew);
    image = {reinterpret_cast<std::uintptr_t>(base),
             reinterpret_cast<std::uintptr_t>(base) + nt->OptionalHeader.SizeOfImage};
    auto* sec = IMAGE_FIRST_SECTION(nt);
    nWritable = nReadonly = 0;
    for (unsigned i = 0; i < nt->FileHeader.NumberOfSections; ++i, ++sec) {
        const std::uintptr_t lo = image.lo + sec->VirtualAddress;
        const std::uintptr_t hi = lo + (sec->Misc.VirtualSize ? sec->Misc.VirtualSize : sec->SizeOfRawData);
        const DWORD c = sec->Characteristics;
        if (c & IMAGE_SCN_MEM_EXECUTE) continue;
        if ((c & IMAGE_SCN_MEM_WRITE) && nWritable < 16) writable[nWritable++] = {lo, hi};
        else if ((c & IMAGE_SCN_MEM_READ) && nReadonly < 16) readonlyData[nReadonly++] = {lo, hi};
    }
    return nWritable > 0 && nReadonly > 0;
}

inline bool InRanges(std::uintptr_t p, const Range* r, int n) {
    for (int i = 0; i < n; ++i) if (p >= r[i].lo && p < r[i].hi) return true;
    return false;
}

// Find every Setting named `name`; the GMST has exactly one. Returns its float slot, or nullptr with
// the reason in `why`.
inline float* FindGmst(const char* name, std::string& why) {
    Range image{}, w[16], ro[16];
    int nw = 0, nro = 0;
    if (!ImageRanges(image, w, nw, ro, nro)) { why = "could not read the game's section table"; return nullptr; }
    const std::size_t len = std::strlen(name) + 1;  // with the terminator: exact name only
    float* found = nullptr;
    int hits = 0;
    for (int s = 0; s < nro; ++s) {
        for (std::uintptr_t p = ro[s].lo; p + len <= ro[s].hi; ++p) {
            if (*reinterpret_cast<const char*>(p) != name[0] || std::memcmp(reinterpret_cast<const void*>(p), name, len)) continue;
            if (p > ro[s].lo && *reinterpret_cast<const char*>(p - 1) != '\0') continue;  // not a suffix of a longer name
            for (int k = 0; k < nw; ++k) {
                for (std::uintptr_t q = (w[k].lo + 2 * sizeof(void*) + sizeof(void*) - 1) & ~(sizeof(void*) - 1);
                     q + sizeof(void*) <= w[k].hi; q += sizeof(void*)) {
                    if (*reinterpret_cast<const std::uintptr_t*>(q) != p) continue;
                    const std::uintptr_t vtbl = *reinterpret_cast<const std::uintptr_t*>(q - 2 * sizeof(void*));
                    if (!InRanges(vtbl, ro, nro)) continue;  // a Setting starts with its vtable in read-only data
                    found = reinterpret_cast<float*>(q - sizeof(void*));
                    ++hits;
                }
            }
        }
    }
    if (hits == 1) return found;
    why = hits == 0 ? "no Setting object names it" : "more than one Setting object names it";
    return nullptr;
}

// Locate every setting once (a memory scan of a few hundred ms); call when the world first loads so
// the first conversation does not pay for it.
inline void Prepare(void (*log)(const char*, ...)) {
    for (auto& g : g_gmsts) {
        if (g.looked) continue;
        g.looked = true;
        std::string why;
        g.value = FindGmst(g.name, why);
        if (g.value) log("Vanilla chatter: found game setting %s = %g", g.name, static_cast<double>(*g.value));
        else log("Vanilla chatter: game setting %s not found (%s); it stays as it is", g.name, why.c_str());
    }
}

// Mute (true) or restore (false). Logs every setting it could not find and what changed.
inline void SetMuted(bool mute, void (*log)(const char*, ...)) {
    if (mute == g_muted) return;
    Prepare(log);
    std::string changed, missing;
    for (auto& g : g_gmsts) {
        if (!g.value) { missing += std::string(missing.empty() ? "" : ", ") + g.name; continue; }
        if (mute) { g.saved = *g.value; *g.value = g.quiet; }
        else *g.value = g.saved;
        changed += std::string(changed.empty() ? "" : ", ") + g.name;
    }
    g_muted = mute;
    log("Vanilla chatter %s while Sentient talks (%s)%s%s", mute ? "muted" : "restored", changed.c_str(),
        missing.empty() ? "" : "; not found: ", missing.c_str());
}

}  // namespace sentient_chatter
