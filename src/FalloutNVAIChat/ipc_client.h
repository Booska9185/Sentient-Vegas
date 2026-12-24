#pragma once
// TCP client for the Sentient daemon on 127.0.0.1:50007 (same "<length>\n<json>" framing as the MWSE client).
// All socket I/O runs on worker threads; the game thread only enqueues requests and drains frames.

#include <cstdint>
#include <string>

namespace fnvai {

struct IpcFrame {
    std::uint32_t requestId = 0;
    std::string json;     // one response frame; empty with error set when the request failed
    std::string error;
    bool last = false;    // no more frames for this request
};

void IpcStart();
void IpcStop();
// Streaming request: every frame the daemon sends comes back through IpcPoll until the final one.
std::uint32_t IpcRequest(const std::string& payload);
// A second connection. Does not cancel or wait behind the open-mic listen.
std::uint32_t IpcRequestParallel(const std::string& payload);
// Fire-and-forget (record_event, save_game, load_game, sync_environment ...): no frames come back.
void IpcSend(const std::string& payload);
// Fire-and-forget that keeps only the newest queued payload per tag (the 1 s live-map pose).
void IpcSendLatest(const std::string& tag, const std::string& payload);
// Drops frames of the current streaming request and closes its socket (new conversation, end talk).
// Parallel/world-talk frames are kept so ambient scenes can finish beside the open mic.
void IpcCancel();
bool IpcPoll(IpcFrame& out);
// 1 when the newest connection to the AI succeeded, 0 when it was refused, -1 before any attempt.
int IpcAiReachable();

}  // namespace fnvai
