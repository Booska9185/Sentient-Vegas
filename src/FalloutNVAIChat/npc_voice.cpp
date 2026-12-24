#include <chrono>
#include "npc_voice.h"

#include <atomic>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <deque>
#include <fstream>
#include <map>
#include <mutex>
#include <sstream>
#include <thread>

#include "common.h"
#include "engine_types.h"
#include "game_state.h"
#include "json_lite.h"

namespace fnvai {

namespace {

constexpr std::uint32_t kSlotCount = 16;
constexpr std::uint32_t kLocalInfoBase = 0x000810;  // Sentient.esp INFO records 0x..000810 - 0x..00081F
// How long the worker waits for a stable daemon .ogg/.lip pair before failing the ticket.
constexpr int kSourcePairWaitMs = 8000;

struct Job {
    std::uint32_t ticket = 0;
    std::uint32_t slot = 0;
    std::string srcBase;   // absolute path without extension
    std::string destDir;   // absolute voice-type folder with trailing backslash
    std::uint32_t modIndex = 0;
};

// Matches Cmd_SpeakSound_Execute / MobileObject::DoSpeechLoadLipFiles (FalloutNV.exe 1.4.0.525).
struct SpeechLoadState {
    std::uint32_t value = 0xFFFFFFFFu;
    std::uint32_t flags = 0;
    std::uint32_t aux = 0;
};

using NativeSpeechLoadFn = void(__thiscall*)(
    void*, char*, SpeechLoadState*, std::uint32_t, std::uint32_t,
    std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
    std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
    std::uint32_t);
using HighProcessSpeechFn = void(__thiscall*)(void*, std::uint32_t);
using HighProcessSpeechFloatFn = void(__thiscall*)(void*, float);

constexpr std::size_t kActorSpeechLoadVtableSlot = 0x284 / sizeof(std::uintptr_t);
constexpr std::uint32_t kSpeechMode3D = 0;
constexpr std::size_t kEngineSpeechPathLimit = 0x200;
// FNV Cmd_SpeakSound_Execute: high-process follow-up at +0x310 / +0x318 (FO3 uses +0x30C / +0x314).
constexpr std::size_t kHighProcessSpeechStartVtableSlot = 0x310 / sizeof(std::uintptr_t);
constexpr std::size_t kHighProcessSpeechFinishVtableSlot = 0x318 / sizeof(std::uintptr_t);

bool (*g_run)(const char*) = nullptr;
bool g_consoleAvailable = false;
std::map<std::string, std::string> g_voiceTypeEdid;        // 8-hex voice type form id -> editor id
std::map<std::string, std::string> g_voiceTypeByLocalOffset;  // 24-bit local form id -> unique editor id (DLC load-order fallback)
float* g_slotGlobal = nullptr;
std::uint32_t g_espModIndex = 0;
bool g_checked = false;
std::uint32_t g_nextTicket = 1;
std::uint32_t g_slotCursor = 0;
long long g_slotBusyUntilTick[kSlotCount] = {};

std::mutex g_lock;
std::condition_variable g_wake;
std::deque<Job> g_jobs;
std::map<std::uint32_t, SlotState> g_states;
std::map<std::uint32_t, std::uint32_t> g_ticketSlot;
std::map<std::uint32_t, Job> g_ticketJobs;
std::thread g_worker;
std::atomic<bool> g_running{false};

bool CopyOne(const std::string& from, const std::string& to) {
    if (CopyFileA(from.c_str(), to.c_str(), FALSE) != 0) return true;
    const DWORD error = GetLastError();
    Log("NPC voice: copy failed err=%lu from=%s to=%s", static_cast<unsigned long>(error), from.c_str(), to.c_str());
    return false;
}

bool ReadVoicePairSizes(const std::string& base, std::uint64_t& oggBytes, std::uint64_t& lipBytes) {
    WIN32_FILE_ATTRIBUTE_DATA ogg{}, lip{};
    if (!GetFileAttributesExA((base + ".ogg").c_str(), GetFileExInfoStandard, &ogg) ||
        !GetFileAttributesExA((base + ".lip").c_str(), GetFileExInfoStandard, &lip))
        return false;

    ULARGE_INTEGER oggSize{};
    oggSize.LowPart = ogg.nFileSizeLow;
    oggSize.HighPart = ogg.nFileSizeHigh;
    ULARGE_INTEGER lipSize{};
    lipSize.LowPart = lip.nFileSizeLow;
    lipSize.HighPart = lip.nFileSizeHigh;
    oggBytes = oggSize.QuadPart;
    lipBytes = lipSize.QuadPart;
    return oggBytes > 0 && lipBytes > 0;
}

std::uint64_t FileBytes(const std::string& path) {
    WIN32_FILE_ATTRIBUTE_DATA data{};
    if (!GetFileAttributesExA(path.c_str(), GetFileExInfoStandard, &data)) return 0;
    ULARGE_INTEGER size{};
    size.LowPart = data.nFileSizeLow;
    size.HighPart = data.nFileSizeHigh;
    return size.QuadPart;
}

bool FileMatches(const std::string& path, std::uint64_t expectedBytes) {
    return expectedBytes > 0 && FileBytes(path) == expectedBytes;
}

void EnsureDir(const std::string& dir) {
    std::string partial;
    std::size_t start = 0;
    // Do not call CreateDirectoryA on a Windows drive root (for example,
    // C:\\). It is expected to exist and may report access denied even though
    // the actual destination tree is writable.
    if (dir.size() >= 3 && dir[1] == ':' && dir[2] == '\\') {
        partial = dir.substr(0, 3);
        start = 3;
    }
    for (std::size_t i = start; i < dir.size(); ++i) {
        const char c = dir[i];
        partial += c;
        if (c == '\\' && !CreateDirectoryA(partial.c_str(), nullptr)) {
            const DWORD error = GetLastError();
            if (error != ERROR_ALREADY_EXISTS)
                Log("NPC voice: create directory failed err=%lu path=%s", static_cast<unsigned long>(error), partial.c_str());
        }
    }
}

void Work(const Job& job) {
    EnsureDir(job.destDir);
    char local[16], runtime[16];
    std::snprintf(local, sizeof(local), "%08X", (kLocalInfoBase + job.slot) & 0x00FFFFFFu);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));
    // The daemon publishes the .ogg/.lip pair a moment after the sentence frame.
    // Existence alone is not enough: the encoder can still be replacing one file
    // while the other is already visible. Require the pair to keep the same,
    // non-zero sizes for three polls before handing it to the game.
    std::uint64_t lastOggBytes = 0;
    std::uint64_t lastLipBytes = 0;
    int stablePolls = 0;
    bool sawOgg = false;
    bool sawLip = false;
    for (int waited = 0; waited < kSourcePairWaitMs; waited += 50) {
        std::uint64_t oggBytes = 0;
        std::uint64_t lipBytes = 0;
        const bool hasOgg = GetFileAttributesA((job.srcBase + ".ogg").c_str()) != INVALID_FILE_ATTRIBUTES;
        const bool hasLip = GetFileAttributesA((job.srcBase + ".lip").c_str()) != INVALID_FILE_ATTRIBUTES;
        sawOgg = sawOgg || hasOgg;
        sawLip = sawLip || hasLip;
        if (ReadVoicePairSizes(job.srcBase, oggBytes, lipBytes)) {
            if (oggBytes == lastOggBytes && lipBytes == lastLipBytes)
                ++stablePolls;
            else
                stablePolls = 1;
            lastOggBytes = oggBytes;
            lastLipBytes = lipBytes;
            if (stablePolls >= 3) {
                Log("NPC voice: source pair ready ticket=%u ogg=%llu lip=%llu waited=%dms",
                    job.ticket,
                    static_cast<unsigned long long>(oggBytes),
                    static_cast<unsigned long long>(lipBytes),
                    waited);
                break;
            }
        } else {
            stablePolls = 0;
            lastOggBytes = 0;
            lastLipBytes = 0;
        }
        Sleep(50);
    }
    if (stablePolls < 3) {
        Log("NPC voice ERROR: source pair not ready ticket=%u waited=%dms ogg=%s lip=%s; failing without Speakers-first race",
            job.ticket, kSourcePairWaitMs, sawOgg ? "seen" : "missing", sawLip ? "seen" : "missing");
        std::lock_guard<std::mutex> lk(g_lock);
        g_states[job.ticket] = SlotState::Failed;
        return;
    }
    bool ok = true;
    Log("NPC voice: copying ticket=%u dir=%s id=%s", job.ticket, job.destDir.c_str(), local);
    for (const char* ext : {".ogg", ".lip"}) {
        std::string src = job.srcBase + ext;
        if (GetFileAttributesA(src.c_str()) == INVALID_FILE_ATTRIBUTES) {
            ok = false;
            Log("NPC voice: missing %s", src.c_str());
            break;
        }
        const std::uint64_t sourceBytes = FileBytes(src);
        if (!sourceBytes) {
            Log("NPC voice ERROR: source file is empty ticket=%u path=%s", job.ticket, src.c_str());
            ok = false;
            continue;
        }
        // NV installations resolve either topic-only or quest-prefixed response names.
        for (const char* prefix : {"SentTopic_", "SentQ_SentTopic_"}) {
            for (const char* id : {local, runtime}) {
                const std::string destination = job.destDir + prefix + id + "_1" + ext;
                const bool copied = CopyOne(src, destination);
                const bool verified = copied && FileMatches(destination, sourceBytes);
                ok = verified && ok;
                if (!verified)
                    Log("NPC voice ERROR: runtime file verification failed ticket=%u path=%s", job.ticket, destination.c_str());
            }
        }
    }
    Log("NPC voice: copy result ticket=%u ok=%d", job.ticket, ok ? 1 : 0);
    std::lock_guard<std::mutex> lk(g_lock);
    g_states[job.ticket] = ok ? SlotState::Ready : SlotState::Failed;
}

bool NativeSpeechLoad(const Job& job, std::uint32_t speakerRefId) {
    TESObjectREFR* form = LoadedActorRef(speakerRefId);
    if (!form || IsBadReadPtr(form, sizeof(TESObjectREFR)) ||
        (form->typeID != kFormType_ACHR && form->typeID != kFormType_ACRE)) {
        Log("NPC voice ERROR: native speech target is not a loaded NV actor ref=%08X", speakerRefId);
        return false;
    }

    auto* actor = reinterpret_cast<MobileObject*>(form);
    if (IsBadReadPtr(actor, sizeof(MobileObject)) || !actor->baseProcess || IsBadReadPtr(actor->baseProcess, 8)) {
        Log("NPC voice ERROR: native speech target has no active NV high process ref=%08X", speakerRefId);
        return false;
    }
    if (!UsingFurniture(form)) CutVanillaDialogue(speakerRefId);

    char local[16], runtime[16];
    std::snprintf(local, sizeof(local), "%08X", kLocalInfoBase + job.slot);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));

    std::string nativePath = job.destDir + "SentQ_SentTopic_" + runtime + "_1.ogg";
    if (!FileBytes(nativePath)) nativePath = job.destDir + "SentQ_SentTopic_" + local + "_1.ogg";
    if (!FileBytes(nativePath)) nativePath = job.destDir + "SentTopic_" + runtime + "_1.ogg";
    if (!FileBytes(nativePath)) nativePath = job.destDir + "SentTopic_" + local + "_1.ogg";
    if (!FileBytes(nativePath)) {
        Log("NPC voice ERROR: native speech OGG is absent ref=%08X", speakerRefId);
        return false;
    }
    {
        std::string lipPath = nativePath;
        const std::size_t dot = lipPath.find_last_of('.');
        if (dot != std::string::npos) lipPath.replace(dot, std::string::npos, ".lip");
        else lipPath += ".lip";
        if (!FileBytes(lipPath)) {
            Log("NPC voice ERROR: native speech LIP is absent ref=%08X path=%s", speakerRefId, lipPath.c_str());
            return false;
        }
    }

    const std::string root = GameRoot();
    if (nativePath.rfind(root, 0) == 0) nativePath.erase(0, root.size());
    for (char& c : nativePath) if (c == '/') c = '\\';
    if (nativePath.empty() || nativePath.size() >= kEngineSpeechPathLimit) {
        Log("NPC voice ERROR: speech path rejected len=%u limit=%u ref=%08X",
            static_cast<unsigned>(nativePath.size()), static_cast<unsigned>(kEngineSpeechPathLimit), speakerRefId);
        return false;
    }

    auto* actorVtable = *reinterpret_cast<std::uintptr_t**>(actor);
    if (!actorVtable || IsBadReadPtr(actorVtable + kActorSpeechLoadVtableSlot, sizeof(std::uintptr_t))) {
        Log("NPC voice ERROR: NV actor speech vtable is unreadable ref=%08X", speakerRefId);
        return false;
    }
    auto* processVtable = *reinterpret_cast<std::uintptr_t**>(actor->baseProcess);
    if (!processVtable ||
        IsBadReadPtr(processVtable + kHighProcessSpeechStartVtableSlot, sizeof(std::uintptr_t)) ||
        IsBadReadPtr(processVtable + kHighProcessSpeechFinishVtableSlot, sizeof(std::uintptr_t))) {
        Log("NPC voice ERROR: NV high-process speech vtable is unreadable ref=%08X", speakerRefId);
        return false;
    }

    auto load = reinterpret_cast<NativeSpeechLoadFn>(actorVtable[kActorSpeechLoadVtableSlot]);
    auto processStart = reinterpret_cast<HighProcessSpeechFn>(processVtable[kHighProcessSpeechStartVtableSlot]);
    auto processFinish = reinterpret_cast<HighProcessSpeechFloatFn>(processVtable[kHighProcessSpeechFinishVtableSlot]);
    if (!load || IsBadCodePtr(reinterpret_cast<FARPROC>(load)) || !processStart ||
        IsBadCodePtr(reinterpret_cast<FARPROC>(processStart)) || !processFinish ||
        IsBadCodePtr(reinterpret_cast<FARPROC>(processFinish))) {
        Log("NPC voice ERROR: NV speech vtable entries are not callable ref=%08X", speakerRefId);
        return false;
    }

    char pathBuf[kEngineSpeechPathLimit] = {};
    std::memcpy(pathBuf, nativePath.c_str(), nativePath.size());
    alignas(16) unsigned char stateBytes[64] = {};
    auto* state = reinterpret_cast<SpeechLoadState*>(stateBytes);
    state->value = 0xFFFFFFFFu;
    try {
        load(actor, pathBuf, state, 0, 50, 0, 0, 0, 0, 0, kSpeechMode3D, 0, 1, 1);
    } catch (...) {
        Log("NPC voice ERROR: native NV speech/lip loader faulted ref=%08X path=%s", speakerRefId, nativePath.c_str());
        return false;
    }

    // Loader can tear down process mid-call; re-validate before high-process follow-up.
    float spoken = 0.f;
    try {
        __asm { fstp dword ptr [spoken] }
        TESObjectREFR* still = LoadedActorRef(speakerRefId);
        auto* stillActor = reinterpret_cast<MobileObject*>(still);
        if (!still || still != form || IsBadReadPtr(stillActor, sizeof(MobileObject)) || !stillActor->baseProcess ||
            IsBadReadPtr(stillActor->baseProcess, 8)) {
            Log("NPC voice WARNING: skipping high-process follow-up; actor/process gone ref=%08X", speakerRefId);
        } else {
            processStart(stillActor->baseProcess, 1);
            processFinish(stillActor->baseProcess, spoken);
        }
    } catch (...) {
        Log("NPC voice ERROR: high-process speech follow-up faulted ref=%08X", speakerRefId);
    }
    const bool assigned = state->value != 0xFFFFFFFFu;
    Log("NPC voice: native NV speech/lip loader returned ref=%08X handle=%08X mode=3d assigned=%s ogg=%s",
        speakerRefId, state->value, assigned ? "yes" : "no", nativePath.c_str());
    return assigned;
}

bool SaySentTopic(std::uint32_t ticket, std::uint32_t slot, std::uint32_t speakerRefId, bool toPlayer) {
    if (!g_run || !speakerRefId) return false;
    TESObjectREFR* speaker = LoadedActorRef(speakerRefId);
    if (!speaker || IsBadReadPtr(speaker, sizeof(TESObjectREFR)) ||
        (speaker->typeID != kFormType_ACHR && speaker->typeID != kFormType_ACRE)) {
        Log("NPC voice ERROR: Say fallback target not a loaded actor ticket=%u ref=%08X", ticket, speakerRefId);
        return false;
    }
    const std::uint32_t modIndex = (speakerRefId >> 24) & 0xFFU;
    const std::uint32_t localId = speakerRefId & 0x00FFFFFFU;
    (void)toPlayer;
    CutVanillaDialogue(speakerRefId);
    std::string line = "eval (BuildRef " + std::to_string(modIndex) + " " + std::to_string(localId) + ").Say SentTopic";
    Log("NPC voice: slot %u, positional Say fallback: %s", static_cast<unsigned>(slot), line.c_str());
    try {
        if (!g_run(line.c_str())) {
            Log("NPC voice ERROR: engine rejected Say dispatch ticket=%u line=%s", ticket, line.c_str());
            return false;
        }
    } catch (...) {
        Log("NPC voice ERROR: Say fallback faulted ticket=%u line=%s", ticket, line.c_str());
        return false;
    }
    Log("NPC voice: Say fallback accepted ticket=%u", ticket);
    return true;
}

void WorkerMain() {
    while (g_running) {
        Job job;
        {
            std::unique_lock<std::mutex> lk(g_lock);
            g_wake.wait(lk, [] { return !g_jobs.empty() || !g_running; });
            if (!g_running) break;
            job = g_jobs.front();
            g_jobs.pop_front();
        }
        try {
            Work(job);
        } catch (...) {
            std::lock_guard<std::mutex> lk(g_lock);
            g_states[job.ticket] = SlotState::Failed;
        }
    }
}

void LoadVoiceTypes() {
    std::ifstream in(GameRoot() + "sentient_data\\esm_voice_types.json");
    if (!in) return;
    std::stringstream ss;
    ss << in.rdbuf();
    JsonValue v;
    if (!ParseJson(ss.str(), v)) return;
    std::map<std::string, int> localCounts;
    for (const auto& kv : v.fields) {
        std::string key = kv.first;
        for (char& c : key) c = static_cast<char>(toupper(static_cast<unsigned char>(c)));
        std::string edid = kv.second.Str();
        g_voiceTypeEdid[key] = edid;
        if (key.size() == 8) {
            std::string local = "00" + key.substr(2);
            ++localCounts[local];
            if (localCounts[local] == 1) g_voiceTypeByLocalOffset[local] = edid;
            else g_voiceTypeByLocalOffset.erase(local);
        }
    }
}

}  // namespace

void NpcVoiceInit(bool (*runLine)(const char*)) {
    g_run = runLine;
    g_consoleAvailable = runLine != nullptr;
    LoadVoiceTypes();
    if (!g_running.exchange(true)) g_worker = std::thread(WorkerMain);
    Log("NPC voice: %u voice types known, console %s", static_cast<unsigned>(g_voiceTypeEdid.size()),
        g_consoleAvailable ? "ok" : "missing");
}

void NpcVoiceStop() {
    if (!g_running.exchange(false)) return;
    g_wake.notify_all();
    if (g_worker.joinable()) g_worker.join();
}

bool NpcVoiceAvailable() {
    if (!g_consoleAvailable) return false;
    if (!g_slotGlobal) {
        std::uint32_t fid = 0;
        g_slotGlobal = FindGlobalValue("SentSlot", &fid);
        if (g_slotGlobal) {
            g_espModIndex = fid >> 24;
            Log("NPC voice: Sentient.esp found at load index %02X; native speech dispatch enabled", g_espModIndex);
        } else if (!g_checked) {
            Log("NPC voice: Sentient.esp is not active; voices play through the speakers");
        }
        g_checked = true;
    }
    return g_slotGlobal != nullptr;
}

std::uint32_t NpcVoicePrepare(const std::string& audioFileRel, std::uint32_t voiceTypeId) {
    if (audioFileRel.empty() || !voiceTypeId || !NpcVoiceAvailable()) return 0;
    std::string edid;
    auto it = g_voiceTypeEdid.find(FormIdHex(voiceTypeId));
    if (it != g_voiceTypeEdid.end() && !it->second.empty()) {
        edid = it->second;
    } else {
        auto itLocal = g_voiceTypeByLocalOffset.find(FormIdHex(voiceTypeId & 0x00FFFFFF));
        if (itLocal != g_voiceTypeByLocalOffset.end()) edid = itLocal->second;
    }
    if (edid.empty()) return 0;
    std::string rel = audioFileRel;
    for (char& c : rel) c = (c == '/') ? '\\' : c;
    size_t dot = rel.find_last_of('.');
    if (dot != std::string::npos) rel = rel.substr(0, dot);
    Job job;
    job.ticket = g_nextTicket++;
    {
        std::lock_guard<std::mutex> lk(g_lock);
        const long long nowTick = std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
        std::uint32_t chosen = g_slotCursor % kSlotCount;
        for (std::uint32_t probe = 0; probe < kSlotCount; ++probe) {
            const std::uint32_t cand = (g_slotCursor + probe) % kSlotCount;
            if (nowTick >= g_slotBusyUntilTick[cand]) { chosen = cand; break; }
        }
        g_slotCursor = (chosen + 1) % kSlotCount;
        g_slotBusyUntilTick[chosen] = nowTick + 25000LL;
        job.slot = chosen;
    }
    job.srcBase = GameRoot() + "Data\\" + rel;
    job.destDir = GameRoot() + "Data\\Sound\\Voice\\Sentient.esp\\" + edid + "\\";
    job.modIndex = g_espModIndex;
    Log("NPC voice: prepared ticket=%u source=%s voice_type=%s dest=%s", job.ticket, job.srcBase.c_str(), edid.c_str(), job.destDir.c_str());
    {
        std::lock_guard<std::mutex> lk(g_lock);
        g_states[job.ticket] = SlotState::Pending;
        g_ticketSlot[job.ticket] = job.slot;
        g_ticketJobs[job.ticket] = job;
        g_jobs.push_back(job);
        if (g_states.size() > 256) g_states.erase(g_states.begin());
        if (g_ticketSlot.size() > 256) g_ticketSlot.erase(g_ticketSlot.begin());
        if (g_ticketJobs.size() > 256) g_ticketJobs.erase(g_ticketJobs.begin());
    }
    g_wake.notify_one();
    return job.ticket;
}

SlotState NpcVoiceState(std::uint32_t ticket) {
    std::lock_guard<std::mutex> lk(g_lock);
    auto it = g_states.find(ticket);
    return it == g_states.end() ? SlotState::Failed : it->second;
}

void NpcVoiceFail(std::uint32_t ticket, const char* reason) {
    if (!ticket) return;
    std::lock_guard<std::mutex> lk(g_lock);
    auto it = g_states.find(ticket);
    if (it == g_states.end() || it->second != SlotState::Pending) return;
    it->second = SlotState::Failed;
    Log("NPC voice: ticket=%u marked Failed (%s)", ticket, reason ? reason : "unspecified");
}

bool NpcVoiceSpeak(std::uint32_t ticket, std::uint32_t speakerRefId, bool toPlayer) {
    if (!g_slotGlobal || IsBadWritePtr(g_slotGlobal, sizeof(float)) || !g_consoleAvailable || !speakerRefId)
        return false;
    if (!LoadedActorRef(speakerRefId)) {
        Log("NPC voice ERROR: speak target unloaded ticket=%u ref=%08X", ticket, speakerRefId);
        return false;
    }
    std::uint32_t slot = 0;
    Job job;
    {
        std::lock_guard<std::mutex> lk(g_lock);
        auto it = g_ticketSlot.find(ticket);
        if (it == g_ticketSlot.end()) return false;
        slot = it->second;
        auto jobIt = g_ticketJobs.find(ticket);
        if (jobIt == g_ticketJobs.end()) {
            Log("NPC voice ERROR: ticket=%u has no job record", ticket);
            return false;
        }
        job = jobIt->second;
    }
    char local[16], runtime[16];
    std::snprintf(local, sizeof(local), "%08X", kLocalInfoBase + job.slot);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));
    bool havePair = false;
    for (const char* prefix : {"SentQ_SentTopic_", "SentTopic_"}) {
        for (const char* id : {runtime, local}) {
            const std::string ogg = job.destDir + prefix + id + "_1.ogg";
            const std::string lip = job.destDir + prefix + id + "_1.lip";
            if (FileBytes(ogg) && FileBytes(lip)) {
                havePair = true;
                break;
            }
        }
        if (havePair) break;
    }
    if (!havePair) {
        Log("NPC voice ERROR: no verified OGG/LIP pair before native load ticket=%u dir=%s", ticket, job.destDir.c_str());
        return false;
    }
    try {
        *g_slotGlobal = static_cast<float>(slot);
    } catch (...) {
        Log("NPC voice ERROR: SentSlot write faulted ticket=%u", ticket);
        return false;
    }
    if (NativeSpeechLoad(job, speakerRefId)) {
        Log("NPC voice: native NV OGG/LIP dispatch returned ticket=%u", ticket);
        return true;
    }
    if (SaySentTopic(ticket, slot, speakerRefId, toPlayer)) {
        Log("NPC voice WARNING: native failed; Say fallback accepted ticket=%u", ticket);
        return true;
    }
    Log("NPC voice ERROR: native and Say paths failed ticket=%u", ticket);
    return false;
}

}  // namespace fnvai
