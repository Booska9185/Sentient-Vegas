#pragma once
// Conversation state machine: Talk/Mic/Listen/Scene use F6/F7/F8/F10 by
// default, keeping clear of ordinary New Vegas gameplay bindings.

#include <cstdint>
#include <string>
#include <vector>

#include "presentation.h"
#include "engine_types.h"

namespace fnvai {

using ConsoleRunner = bool (*)(const char* line, ::TESObjectREFR* target);

void ControllerInit(ConsoleRunner runner);
void ControllerFrame();                         // game thread, every frame
LineFate WorldLineFate(std::uint32_t speaker, std::uint32_t sceneRequest = 0);  // heard, out of earshot, or dropped
bool AutoTalkCastStillPresent(std::uint32_t request);
void BeginSpeakerGaze(std::uint32_t speaker, std::uint32_t sceneRequest, bool toPlayer);
void EndSpeakerGaze(bool touchWorld);

// Save-branched memory timeline (same scheme as the MWSE client).
std::string ControllerOnSave();                 // returns the frozen checkpoint id to store in the co-save
void ControllerOnLoad(const std::string& savedCheckpointId);
void ControllerOnNewGame();
// NPCs a conversation holds in place (SetRestrained 1) are saved restrained: the co-save lists them and the load lets
// them go again once they are near.
std::vector<std::uint32_t> ControllerHeldActors();
std::vector<std::uint32_t> ControllerWalkingActors();
void ControllerReleaseTravelAfterLoad(const std::vector<std::uint32_t>& ids);
void ControllerReleaseAfterLoad(const std::vector<std::uint32_t>& ids);

}  // namespace fnvai
