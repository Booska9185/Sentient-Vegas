#include "npc_voice.h"

#include <atomic>
#include <condition_variable>
#include <cstdio>
#include <deque>
#include <fstream>
#include <map>
#include <mutex>
#include <sstream>
#include <thread>

#include "common.h"
#include "game_state.h"
#include "json_lite.h"

namespace fnvai {

namespace {

constexpr std::uint32_t kSlotCount = 16;
constexpr std::uint32_t kLocalInfoBase = 0x000810;  // Sentient.esp INFO records 0x..000810 - 0x..00081F

struct Job {
    std::uint32_t ticket = 0;
    std::uint32_t slot = 0;
    std::string srcBase;   // absolute path without extension
    std::string destDir;   // absolute voice-type folder with trailing backslash
    std::uint32_t modIndex = 0;
};

bool (*g_run)(const char*) = nullptr;
std::map<std::string, std::string> g_voiceTypeEdid;        // 8-hex voice type form id -> editor id
std::map<std::string, std::string> g_voiceTypeByLocalOffset;  // 24-bit local form id -> unique editor id (DLC load-order fallback)
float* g_slotGlobal = nullptr;
std::uint32_t g_espModIndex = 0;
bool g_checked = false;
std::uint32_t g_nextTicket = 1;
std::uint32_t g_slotCursor = 0;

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
    std::snprintf(local, sizeof(local), "%08X", kLocalInfoBase + job.slot);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));
    // The daemon publishes the .ogg/.lip pair a moment after the sentence frame.
    // Existence alone is not enough: the encoder can still be replacing one file
    // while the other is already visible. Require the pair to keep the same,
    // non-zero sizes for three polls before handing it to the game.
    std::uint64_t lastOggBytes = 0;
    std::uint64_t lastLipBytes = 0;
    int stablePolls = 0;
    for (int waited = 0; waited < 2000; waited += 50) {
        std::uint64_t oggBytes = 0;
        std::uint64_t lipBytes = 0;
        if (ReadVoicePairSizes(job.srcBase, oggBytes, lipBytes)) {
            if (oggBytes == lastOggBytes && lipBytes == lastLipBytes)
                ++stablePolls;
            else
                stablePolls = 1;
            lastOggBytes = oggBytes;
            lastLipBytes = lipBytes;
            if (stablePolls >= 3) {
                Log("NPC voice: source pair ready ticket=%u ogg=%llu lip=%llu",
                    job.ticket,
                    static_cast<unsigned long long>(oggBytes),
                    static_cast<unsigned long long>(lipBytes));
                break;
            }
        } else {
            stablePolls = 0;
            lastOggBytes = 0;
            lastLipBytes = 0;
        }
        Sleep(50);
    }
    if (stablePolls < 3)
        Log("NPC voice: source pair was not stable before timeout ticket=%u", job.ticket);
    bool ok = true;
    bool runtimeOk = true;
    Log("NPC voice: copying ticket=%u dir=%s", job.ticket, job.destDir.c_str());
    for (const char* ext : {".ogg", ".lip"}) {
        std::string src = job.srcBase + ext;
        if (GetFileAttributesA(src.c_str()) == INVALID_FILE_ATTRIBUTES) {
            ok = false;
            Log("NPC voice: missing %s", src.c_str());
            break;
        }
        const std::uint64_t sourceBytes = FileBytes(src);
        // NV installations in the wild resolve either the topic-only name or
        // the quest-prefixed name. Refresh both; leaving SentQ_SentTopic files
        // stale makes the engine play an older line while subtitles are new.
        for (const char* prefix : {"SentTopic_", "SentQ_SentTopic_"}) {
            const std::string localPath = job.destDir + prefix + local + "_1" + ext;
            const bool localCopied = CopyOne(src, localPath);
            ok = localCopied && FileMatches(localPath, sourceBytes) && ok;
            if (!localCopied || !FileMatches(localPath, sourceBytes))
                Log("NPC voice ERROR: local runtime file verification failed path=%s", localPath.c_str());
            if (job.modIndex) {
                const std::string runtimePath = job.destDir + prefix + runtime + "_1" + ext;
                const bool runtimeCopied = CopyOne(src, runtimePath);
                runtimeOk = runtimeCopied && FileMatches(runtimePath, sourceBytes) && runtimeOk;
                if (!runtimeCopied || !FileMatches(runtimePath, sourceBytes))
                    Log("NPC voice ERROR: loaded-form runtime file verification failed path=%s", runtimePath.c_str());
            }
        }
    }
    const bool ready = ok && (!job.modIndex || runtimeOk);
    Log("NPC voice: copy result ticket=%u local=%d runtime=%d ready=%d", job.ticket, ok ? 1 : 0, runtimeOk ? 1 : 0, ready ? 1 : 0);
    std::lock_guard<std::mutex> lk(g_lock);
    g_states[job.ticket] = ready ? SlotState::Ready : SlotState::Failed;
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
    LoadVoiceTypes();
    if (!g_running.exchange(true)) g_worker = std::thread(WorkerMain);
    Log("NPC voice: %u voice types known, console %s", static_cast<unsigned>(g_voiceTypeEdid.size()), g_run ? "ok" : "missing");
}

void NpcVoiceStop() {
    if (!g_running.exchange(false)) return;
    g_wake.notify_all();
    if (g_worker.joinable()) g_worker.join();
}

bool NpcVoiceAvailable() {
    if (!g_run) return false;
    if (!g_slotGlobal) {
        std::uint32_t fid = 0;
        g_slotGlobal = FindGlobalValue("SentSlot", &fid);
        if (g_slotGlobal) {
            g_espModIndex = fid >> 24;
            Log("NPC voice: Sentient.esp found at load index %02X; voices play from NPCs", g_espModIndex);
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
    job.slot = g_slotCursor++ % kSlotCount;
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

bool NpcVoiceSpeak(std::uint32_t ticket, std::uint32_t speakerRefId, bool toPlayer) {
    if (!g_slotGlobal || !g_run || !speakerRefId) return false;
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
    for (const char* prefix : {"SentTopic_", "SentQ_SentTopic_"}) {
        const std::string localOgg = job.destDir + prefix + local + "_1.ogg";
        const std::string runtimeOgg = job.destDir + prefix + runtime + "_1.ogg";
        if (FileBytes(job.modIndex ? runtimeOgg : localOgg) == 0) {
            Log("NPC voice ERROR: verified voice file is absent before Say ticket=%u path=%s", ticket,
                (job.modIndex ? runtimeOgg : localOgg).c_str());
            return false;
        }
    }
    try {
        *g_slotGlobal = static_cast<float>(slot);
    } catch (...) {
        return false;
    }
    const std::uint32_t modIndex = (speakerRefId >> 24) & 0xFFU;
    const std::uint32_t localId = speakerRefId & 0x00FFFFFFU;
    // Every line uses Say. SayTo aims the topic at the player; Say leaves the
    // voice on the speaking reference. Subtitles still follow toPlayer.
    (void)toPlayer;
    CutVanillaDialogue(speakerRefId);
    std::string line = "eval (BuildRef " + std::to_string(modIndex) + " " + std::to_string(localId) + ").Say SentTopic";
    Log("NPC voice: slot %u, positional Say: %s", static_cast<unsigned>(slot), line.c_str());
    try {
        if (!g_run(line.c_str())) {
            Log("NPC voice ERROR: engine rejected Say dispatch ticket=%u line=%s", ticket, line.c_str());
            return false;
        }
    } catch (...) {
        Log("NPC voice: %s faulted", line.c_str());
        return false;
    }
    Log("NPC voice: Say accepted ticket=%u; playback stays on the speaking reference", ticket);
    return true;
}

}  // namespace fnvai
