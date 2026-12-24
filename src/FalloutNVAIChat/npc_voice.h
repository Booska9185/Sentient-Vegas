#pragma once
// Voice from the NPC's mouth with native lip sync, the FO3 counterpart of the MWSE client's tes3.say.
//
// Sentient.esp holds one topic (SentTopic) with 16 responses; response k plays only while the global SentSlot == k.
// For every sentence the daemon writes a unique .ogg/.lip pair; a worker thread copies both NV voice filename
// families (SentTopic and SentQ_SentTopic) into Data\Sound\Voice\Sentient.esp\<voice type>, then the game thread
// sets SentSlot and runs a typed-reference SayTo so the engine plays 3D audio and drives the lips itself.

#include <cstdint>
#include <string>

namespace fnvai {

void NpcVoiceInit(bool (*runLine)(const char*));
void NpcVoiceStop();
// True once Sentient.esp is loaded and the console runner exists (checked lazily after the game has loaded forms).
bool NpcVoiceAvailable();
// Starts copying the daemon's slot files for one sentence; returns a ticket (0 when NPC voice cannot be used).
std::uint32_t NpcVoicePrepare(const std::string& audioFileRel, std::uint32_t voiceTypeId);
enum class SlotState { Pending, Ready, Failed };
SlotState NpcVoiceState(std::uint32_t ticket);
// Marks a still-Pending ticket Failed so presentation can stop waiting and avoid Speakers-before-lip.
void NpcVoiceFail(std::uint32_t ticket, const char* reason);
// Plays a prepared slot from the speaker. toPlayer: SayTo the player (conversation) instead of Say (scenes).
bool NpcVoiceSpeak(std::uint32_t ticket, std::uint32_t speakerRefId, bool toPlayer);

}  // namespace fnvai
