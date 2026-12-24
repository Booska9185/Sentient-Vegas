// FalloutNVAIChat - xNVSE plugin entry. FalloutNV.exe 1.4.0.525.
// Loads with vanilla xNVSE only. Does not query, require, or call JIP LN or Johnny Guitar.

#include <cstdarg>
#include <cstdio>
#include <mutex>
#include <string>

#include "nvse_plugin_api.h"

#include "common.h"
#include "plugin_stubs.h"
#include "script_runner.h"

namespace fnvai {

namespace {

std::mutex g_logLock;
PluginHandle g_handle = static_cast<PluginHandle>(kPluginHandle_Invalid);
NVSESerializationInterface* g_serial = nullptr;
NVSEMessagingInterface* g_msg = nullptr;
bool g_scriptRunnerReady = false;
constexpr UInt32 kRecordWorld = 'WRLD';
constexpr UInt32 kOpcodeBase = 0x6F00;  // co-save id only (see NVSEPlugin_Load)
constexpr UInt32 kRecordWalk = 'WALK';
constexpr UInt32 kRecordHeld = 'HELD';  // NPCs a conversation held when the game was saved

void OnFrame() {
    static bool initialized = false;
    if (!initialized) {
        initialized = true;
        const bool bytesOk = ScriptRunnerMatches();
        g_scriptRunnerReady = kEnableScriptRunner && bytesOk;
        Log("Script runner: %s (bytes %s)",
            g_scriptRunnerReady ? "enabled" : "held off",
            bytesOk ? "ok" : "mismatch");
        if (kEnableScriptRunner) {
            IpcStart();
            ControllerInit(g_scriptRunnerReady ? RunLine : nullptr);
            Log("First frame: IPC worker started (mic listen frames log status/transcript/subtitle)");
        } else {
            Log("Sentient loop held off (scaffold only)");
        }
    }
    if (kEnableScriptRunner) {
        try {
            ControllerFrame();
        } catch (...) {
            Log("ControllerFrame faulted");
        }
    }
}

void OnNvseMessage(NVSEMessagingInterface::Message* msg) {
    if (!msg) return;
    switch (msg->type) {
        case NVSEMessagingInterface::kMessage_MainGameLoop:
            OnFrame();
            break;
        case NVSEMessagingInterface::kMessage_PostLoadGame:
            Log("xNVSE PostLoadGame (world load finished at engine; settle gate still applies)");
            break;
        case NVSEMessagingInterface::kMessage_NewGame:
            ControllerOnNewGame();
            break;
        case NVSEMessagingInterface::kMessage_ExitGame:
        case NVSEMessagingInterface::kMessage_ExitGame_Console:
        case NVSEMessagingInterface::kMessage_ExitToMainMenu:
            IpcStop();
            Log("IPC stopped (engine exit/menu)");
            break;
        default:
            break;
    }
}

void SaveCallback(void*) {
    std::string checkpoint = ControllerOnSave();
    if (g_serial && !checkpoint.empty()) {
        g_serial->WriteRecord(kRecordWorld, 1, checkpoint.data(), static_cast<UInt32>(checkpoint.size()));
    }
    const std::vector<std::uint32_t> held = ControllerHeldActors();
    if (g_serial && !held.empty())
        g_serial->WriteRecord(kRecordHeld, 1, held.data(), static_cast<UInt32>(held.size() * sizeof(std::uint32_t)));
    const auto walking = ControllerWalkingActors();
    if (g_serial && !walking.empty())
        g_serial->WriteRecord(kRecordWalk, 1, walking.data(), static_cast<UInt32>(walking.size() * sizeof(std::uint32_t)));
}

void LoadCallback(void*) {
    std::string checkpoint;
    std::vector<std::uint32_t> held, walking;
    UInt32 type = 0, version = 0, length = 0;
    while (g_serial && g_serial->GetNextRecordInfo(&type, &version, &length)) {
        if (type == kRecordWorld && length > 0 && length < 512) {
            std::string buf(length, '\0');
            g_serial->ReadRecordData(&buf[0], length);
            checkpoint = buf;
        } else if ((type == kRecordHeld || type == kRecordWalk) && length > 0 && length <= 1024 && length % sizeof(std::uint32_t) == 0) {
            std::vector<std::uint32_t> saved(length / sizeof(std::uint32_t));
            g_serial->ReadRecordData(saved.data(), length);
            for (std::uint32_t id : saved) {
                UInt32 now = 0;
                if (g_serial->ResolveRefID(id, &now) && now) (type == kRecordHeld ? held : walking).push_back(now);
            }
        }
    }
    ControllerOnLoad(checkpoint);
    ControllerReleaseAfterLoad(held);
    ControllerReleaseTravelAfterLoad(walking);
}

void NewGameCallback(void*) { ControllerOnNewGame(); }

}  // namespace

void Log(const char* fmt, ...) {
    char msg[1024];
    va_list args;
    va_start(args, fmt);
    vsnprintf(msg, sizeof(msg), fmt, args);
    va_end(args);
    std::lock_guard<std::mutex> lk(g_logLock);
    std::string path = GameRoot() + "FalloutNVAIChat.log";
    FILE* f = nullptr;
    if (fopen_s(&f, path.c_str(), "a") == 0 && f) {
        SYSTEMTIME st;
        GetLocalTime(&st);
        fprintf(f, "%02d:%02d:%02d.%03d %s\n", st.wHour, st.wMinute, st.wSecond, st.wMilliseconds, msg);
        fclose(f);
    }
}

std::string GameRoot() {
    static std::string root;
    if (root.empty()) {
        char path[MAX_PATH] = {};
        GetModuleFileNameA(nullptr, path, MAX_PATH);
        std::string p = path;
        root = p.substr(0, p.find_last_of("\\/") + 1);
    }
    return root;
}

std::uint64_t NowMs() {
    static std::uint64_t high = 0;
    static DWORD last = 0;
    DWORD now = GetTickCount();
    if (now < last) {
        high += 0x100000000ULL;
    }
    last = now;
    return high + now;
}

}  // namespace fnvai

extern "C" {

__declspec(dllexport) bool NVSEPlugin_Query(const NVSEInterface* nvse, PluginInfo* info) {
    info->infoVersion = PluginInfo::kInfoVersion;
    info->name = "FalloutNVAIChat";
    info->version = 1;
    if (nvse->isEditor != 0) {
        return false;
    }
    if (nvse->runtimeVersion != fnvai::kRuntime140525) {
        fnvai::Log("Refusing to load: runtime %08X is not FalloutNV 1.4.0.525 (%08X)", nvse->runtimeVersion,
                   fnvai::kRuntime140525);
        return false;
    }
    // No IsPluginInstalled / GetPluginVersion checks. JIP and Johnny Guitar are optional player mods.
    return true;
}

__declspec(dllexport) bool NVSEPlugin_Load(const NVSEInterface* nvse) {
    using namespace fnvai;
    Log("FalloutNVAIChat loading (NVSE %08X, runtime %08X)", nvse->nvseVersion, nvse->runtimeVersion);
    g_handle = nvse->GetPluginHandle();
    // xNVSE files a plugin's co-save data under its opcode base and skips the save callback of a plugin with none
    // ("default opcode base registered for serialization"), so without this no save ever kept its Sentient world
    // and every load started a new one (new names, no memories). No commands are registered: it is only an id.
    nvse->SetOpcodeBase(kOpcodeBase);
    g_serial = static_cast<NVSESerializationInterface*>(nvse->QueryInterface(kInterface_Serialization));
    if (g_serial) {
        g_serial->SetSaveCallback(g_handle, SaveCallback);
        g_serial->SetLoadCallback(g_handle, LoadCallback);
        g_serial->SetNewGameCallback(g_handle, NewGameCallback);
    } else {
        Log("Serialization interface unavailable");
    }
    // xNVSE later JMP-hooks 0x0086B386 itself; a second patch here is overwritten and OnFrame never runs.
    g_msg = static_cast<NVSEMessagingInterface*>(nvse->QueryInterface(kInterface_Messaging));
    if (g_msg && g_msg->RegisterListener(g_handle, "NVSE", OnNvseMessage)) {
        Log("Subscribed to xNVSE kMessage_MainGameLoop (msg ver %u)", g_msg->version);
    } else {
        Log("Messaging interface unavailable; frame loop idle");
        return false;
    }
    return true;
}

}  // extern "C"

BOOL WINAPI DllMain(HINSTANCE, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_DETACH) {
        fnvai::IpcStop();
    }
    return TRUE;
}