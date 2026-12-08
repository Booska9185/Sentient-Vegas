#pragma once
// Fallout 3 has no script event hooks in FOSE 1.2, so the events the MWSE client records (cell changes, deaths,
// combat, journal updates, pickups/searches, resting) are detected by polling and sent as "record_event" with the
// same wording. Also pushes the periodic "sync_environment" snapshot.

#include <functional>

#include "game_state.h"
#include <string>

namespace fnvai {

struct WorldEventSink {
    std::function<void(const std::string&)> record;   // sends record_event
    std::function<void(const DialogMenuLine&)> recordDialogue;  // sends record_dialogue from vanilla DialogMenu
    std::function<void()> syncEnvironment;           // sends sync_environment
    std::function<void(const std::string&)> syncPose;  // sends player_pose (live map) every second, given the actors JSON
    std::function<void()> onCellChanged;             // conversation/scene reset, like the MWSE cellChanged handler
};

void WorldEventsInit(const WorldEventSink& sink);
void WorldEventsReset();   // after a load or new game, so the first poll doesn't report stale changes
void WorldEventsTick(bool menuMode, bool gameFocused);

}  // namespace fnvai
