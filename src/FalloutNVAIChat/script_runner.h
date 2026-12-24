#pragma once
// Console script-line executor (FO3 RunLine analogue). Runs when kEnableScriptRunner is true.

#include "common.h"
#include "engine_types.h"

namespace fnvai {

namespace addr {
constexpr std::size_t kConsoleScriptContextOff = 0x00; // ConsoleManager::scriptContext, first field (xNVSE GameAPI.h)
constexpr std::size_t kConsoleScriptObjectRefOff = 0xF0; // Console::RunScriptLine passes its +0xF0 reference
constexpr std::size_t kTemporaryScriptBytes = 0x54;
}  // namespace addr

// IPC and HUD loop on. Console RunLine still byte-checked on the first frame.
constexpr bool kEnableScriptRunner = true;

// thiscall engine entry points, invoked via __fastcall with an unused EDX.
using ThisCall0 = void(__fastcall*)(void* self, void* edx);
using ThisCallText = void(__fastcall*)(void* self, void* edx, const char* text);
using ScriptRunFn = bool(__fastcall*)(void* self, void* edx, void* scriptContext, int runAsConsole, void* objectRef);
using ConsoleGetSingletonFn = void*(__cdecl*)(char createIfMissing);

inline void* ConsoleManager() {
    return reinterpret_cast<ConsoleGetSingletonFn>(addr::kConsoleGetSingleton)(1);
}

inline void* ConsoleScriptContext(void* console) {
    if (!console) {
        return nullptr;
    }
    return *reinterpret_cast<void**>(static_cast<unsigned char*>(console) + addr::kConsoleScriptContextOff); // the pointer stored at the start of ConsoleManager
}

// First bytes of every engine function RunLine touches (FalloutNV.exe 1.4.0.525 GOG).
inline bool ScriptRunnerMatches() {
    struct Check {
        std::uintptr_t addr;
        unsigned char bytes[8];
    };
    static const Check kChecks[] = {
        {addr::kConsoleGetSingleton, {0x55, 0x8B, 0xEC, 0x6A, 0xFF, 0x68, 0xCB, 0x09}},
        {addr::kScriptCtor, {0x55, 0x8B, 0xEC, 0x6A, 0xFF, 0x68, 0x8E, 0x8B}},
        {addr::kFormMarkTemporary, {0x55, 0x8B, 0xEC, 0x51, 0x89, 0x4D, 0xFC, 0x8B}},
        {addr::kScriptSetText, {0x55, 0x8B, 0xEC, 0x83, 0xEC, 0x08, 0x89, 0x4D}},
        {addr::kScriptRun, {0x55, 0x8B, 0xEC, 0x6A, 0xFF, 0x68, 0x98, 0x9B}},
        {addr::kScriptDtor, {0x55, 0x8B, 0xEC, 0x6A, 0xFF, 0x68, 0x8E, 0x8B}},
    };
    for (const Check& c : kChecks) {
        const auto* live = reinterpret_cast<const unsigned char*>(c.addr);
        for (std::size_t i = 0; i < sizeof(c.bytes); ++i) {
            if (live[i] != c.bytes[i]) {
                return false;
            }
        }
    }
    return true;
}

// Same order as the in-game console (FUN_0071b210). Main thread only.
inline bool RunLine(const char* line, ::TESObjectREFR* target = nullptr) {
    if (!line || !*line) {
        return false;
    }
    if (!ScriptRunnerMatches()) {
        return false;
    }
    void* console = ConsoleManager();
    void* context = ConsoleScriptContext(console);
    if (!console || !context) {
        return false;
    }
    alignas(8) unsigned char storage[addr::kTemporaryScriptBytes] = {};
    void* script = storage;
    reinterpret_cast<ThisCall0>(addr::kScriptCtor)(script, nullptr);
    reinterpret_cast<ThisCall0>(addr::kFormMarkTemporary)(script, nullptr);
    reinterpret_cast<ThisCallText>(addr::kScriptSetText)(script, nullptr, line);
    void* objectRef = target;
    if (!objectRef) {
        objectRef = *reinterpret_cast<void**>(static_cast<unsigned char*>(console) + addr::kConsoleScriptObjectRefOff);
    }
    const bool ran = reinterpret_cast<ScriptRunFn>(addr::kScriptRun)(script, nullptr, context, 1, objectRef);
    reinterpret_cast<ThisCall0>(addr::kScriptDtor)(script, nullptr);
    return ran;
}

}  // namespace fnvai
