#pragma once
// Read-only engine access for Fallout 3 1.7.0.3 and the JSON snapshots the Sentient daemon expects
// (player_data / target_data / nearby_entities in the same shape the MWSE client sends).

#include <cstdint>
#include <string>
#include <vector>

struct TESObjectREFR;

namespace fnvai {

struct ActorInfo {
    TESObjectREFR* ref = nullptr;
    std::uint32_t refId = 0;
    std::uint32_t baseId = 0;
    std::string name;
    std::string race;
    std::string className;
    std::string primaryFaction;
    bool female = false;
    bool creature = false;
    bool dead = false;
    int level = 1;
    std::uint32_t voiceTypeId = 0;
    double health = 0.0;
    double disposition = -1.0;  // toward the player; -1 when the engine reported nothing
    float distance = 0.0f;
    float x = 0.0f, y = 0.0f, z = 0.0f;
};

struct InvItem {
    std::uint32_t formId = 0;
    std::string id;
    std::string name;
    int count = 0;
    bool equipped = false;
    std::string slot;
};

void GameStateInit();
std::string LookupItemFormId(const std::string& idOrHex);
std::string LookupItemEditorId(std::uint32_t formId);

TESObjectREFR* Player();
// If player TESObjectREFR xyz is NaN/inf or far outside the world, log and restore last finite pos.
// Does not touch Havok bhkCharacterController (offsets not verified here).
void SanitizePlayerTransform();
TESObjectREFR* CrosshairRef();
bool IsMenuMode();
bool IsGameMode();  // InterfaceManager+0x0C == 1 (walking the world, HUD ok)
bool IsMenuOpen(std::uint32_t menuType);

// One vanilla line the NPC is showing in the DialogMenu (recorded into Sentient memory).
struct DialogMenuLine {
    std::uint32_t speakerRefId = 0;
    std::uint32_t speakerBaseId = 0;
    std::string speakerName;
    std::string prompt;
    std::string response;
};
bool ReadActiveDialogMenu(DialogMenuLine& out);
bool IsLivingActor(TESObjectREFR* ref);
bool Describe(TESObjectREFR* ref, ActorInfo& out);
std::vector<ActorInfo> NearbyActors(float radius, std::size_t limit);
std::vector<ActorInfo> NearbyCorpses(float radius, std::size_t limit);
std::vector<InvItem> ActorItems(TESObjectREFR* ref);
float ActorDistance(TESObjectREFR* a, TESObjectREFR* b);
TESObjectREFR* NearestActor(float radius);
bool IsPlayerTeammate(TESObjectREFR* ref);
bool Restrained(TESObjectREFR* ref);  // GetRestrained
std::string CellName();
std::string PlayerPoseJson();  // live map: {x,y,z,heading,cell_id,cell_name,interior,world_id,world_name} or null
std::string PoseActorsJson(const std::vector<ActorInfo>& actors);
std::string PlayerName();
std::string ActivePlayerNoteName();
std::string FormIdHex(std::uint32_t id);

// One of ref's factions by "0x0001B2A4", "0001B2A4" or its name. Returns its FormID (0 if ref isn't in it),
// with its display name and ref's rank there.
std::uint32_t FindFaction(TESObjectREFR* ref, const std::string& key, std::string& nameOut, int& rankOut);
// The current weather as a plain word ("clear", "cloudy", ...), or "" when the weather doesn't state one.
std::string WeatherText();

std::string PlayerDataJson();
std::string TargetDataJson(const ActorInfo& actor);
std::string NearbyJson(float radius);
std::string CellObjectsJson(float radius);
std::string HeardNearbyJson(float range);

// Engine condition evaluators (the same ones the game's scripts and dialogue conditions use).
bool HasLineOfSight(TESObjectREFR* from, TESObjectREFR* to);
bool CanHeadTrack(TESObjectREFR* from, TESObjectREFR* to);
bool FacePointAngleDegrees(TESObjectREFR* from, float tx, float ty, float deadzoneCos, float& degOut);
bool FaceTargetAngleDegrees(TESObjectREFR* from, TESObjectREFR* to, float deadzoneCos, float& degOut);
bool ClampActorHeadTrack(TESObjectREFR* ref, bool letGo = false);  // letGo: clear every head-track target
TESObjectREFR* LoadedActorRef(std::uint32_t refId);
// What the player sees of an actor's head this frame (head monitor): "Bip01 Head" rotation relative to the actor's
// root node (row-major 3x3) and the engine's head-track state.
struct HeadProbe {
    bool ok = false;
    float rel[9] = {};
    std::uint32_t target = 0;   // the engine's active head-track target (refID), 0 for none
    std::uint8_t slots = 0;     // bit i set: head-track slot i is in use
    std::uint8_t actor15c = 0;  // Actor+0x15C / +0x15D: flags Actor::HandleHeadTracking reads (0x008A3100)
    std::uint8_t actor15d = 0;
    bool talking = false;
    bool ragdoll = false;       // Actor+0xAC bhkRagdollController present; head tracking runs on it
    std::uint8_t ragB1 = 0, ragB2 = 0, ragB3 = 0, rag43 = 0;  // +0xB2 pauses tracking, +0xB3 running (0x008A3BF0, 0x00C75580)
    float ragQ120[4] = {};      // stored look rotations the reset (0x00C75580 with 0) sets to identity
    float ragQ170[4] = {};
};
bool ProbeHead(TESObjectREFR* ref, HeadProbe& out);
bool UsingFurniture(TESObjectREFR* ref);
bool Detects(TESObjectREFR* who, TESObjectREFR* target);
bool InCombat(TESObjectREFR* ref);
TESObjectREFR* CombatTargetOf(TESObjectREFR* ref);  // live combat target; null when none / unreadable
bool WeaponOut(TESObjectREFR* ref);
bool Sneaking(TESObjectREFR* ref);
bool Talking(TESObjectREFR* ref);
bool Sleeping(TESObjectREFR* ref);
double SitState(TESObjectREFR* ref);  // GetSitting: 0 standing, 2 sitting down, 3 seated, 4 standing up
// FalloutNV.exe 1.4.0.525 Actor::StopDialogue, vtable slot 0x288 (high, reviewed).
void CutVanillaDialogue(std::uint32_t refId);
bool SameInteriorCell(TESObjectREFR* a, TESObjectREFR* b);
bool SamePlace(TESObjectREFR* a, TESObjectREFR* b);  // same interior cell, or outdoors in the same worldspace
// Can the player hear someone speaking at a normal voice? Walls and floors block it (2026-12-07). Used both to pick
// conversations the player can overhear and to decide whether each world-talk line is heard at all.
enum class Hearing { Heard, TooFar, Blocked, OtherPlace, SceneUnavailable };
Hearing PlayerHears(TESObjectREFR* who, float range);
const char* HearingText(Hearing h);
double GameHour();
std::string GameTimeText();
const void* PlayerCellPtr();
const void* PlayerPlacePtr();  // interior cell, or the open world's worldspace (a door changes it); null while loading

// What the crosshair points at, for activation events: "container", "book", "note", "item", "corpse", "actor", "door", "terminal", or "".
std::string RefKind(TESObjectREFR* ref, std::string& displayName);

struct QuestStage {
    const void* quest = nullptr;
    std::string name;
    int stage = 0;
};
std::vector<QuestStage> RunningQuestStages();

// Finds a TESGlobal by editor name (globals keep their names at runtime); returns its value slot or null.
TESObjectREFR* ConversationTravelMarker(std::uint32_t* markerId = nullptr);
std::uint32_t ConversationTravelPackageId();
std::uint32_t ConversationTravelPackageId(int walkerIndex);
bool PlaceReferenceAt(TESObjectREFR* ref, TESObjectREFR* target);
bool ConversationTravelActive(TESObjectREFR* actor);
bool ConversationTravelActive(TESObjectREFR* actor, std::uint32_t packageId);
bool ConversationSight(TESObjectREFR* a, TESObjectREFR* b);
float* FindGlobalValue(const char* editorName, std::uint32_t* formId = nullptr);

}  // namespace fnvai
