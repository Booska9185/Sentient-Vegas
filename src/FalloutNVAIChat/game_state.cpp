#include "game_state.h"

#include <algorithm>
#include <cstdint>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <map>
#include <set>
#include <sstream>

#include "engine_types.h"
#include "process_scan.h"
#include "common.h"
#include "json_lite.h"

namespace fnvai {

TESForm* LookupForm(std::uint32_t id);

namespace {
void AppendLiveCombatJson(std::string& j, TESObjectREFR* ref, bool isTeammate, double disposition);
}

namespace {

using DynamicCastFn = void* (*)(void*, UInt32, const void*, const void*, UInt32);
using MenuModeFn = UInt8 (*)();
using EvalAVFn = bool (*)(TESObjectREFR*, UInt32, void*, double*);
using EvalDispFn = bool (*)(TESObjectREFR*, TESObjectREFR*, void*, double*);
using Eval4Fn = bool (*)(TESObjectREFR*, void*, void*, double*);

constexpr std::uintptr_t kEvalMenuMode = 0x0059C380;
constexpr std::uintptr_t kEvalIsInCombat = 0x005A3180;
constexpr std::uintptr_t kEvalIsWeaponOut = 0x005A0550;
constexpr std::uintptr_t kEvalIsSneaking = 0x005A2F60;
constexpr std::uintptr_t kEvalIsTalking = 0x005A1150;
// Cmd_GetSleeping_Eval, FalloutNV.exe 1.4.0.525, high confidence, reviewed (knowledge query 0x0059DC90).
constexpr std::uintptr_t kEvalGetSleeping = 0x0059DC90;
constexpr std::uintptr_t kEvalGetSitting = 0x0059DD90;  // Cmd_GetSitting_Eval, runtime 1.4.0.525
constexpr std::uintptr_t kEvalGetLevel = 0x005A00C0;
constexpr std::uintptr_t kEvalGetCurrentTime = 0x0059C8E0;
constexpr std::uintptr_t kEvalGetStage = 0x0059E420;
// New Vegas standing (falloutnv-1.4.0.525 exe command table, high, reviewed): Cmd_GetReputation_Eval(ref, rep, index,
// double*) 0x005A5BD0 (index 1 = fame, 0 = infamy, as vanilla AddReputation scripts use it); Cmd_GetPlayerTeammate_Eval
// 0x005A4820; Cmd_IsHardcore_Eval 0x005A5F90.
constexpr std::uintptr_t kEvalGetReputation = 0x005A5BD0;
constexpr std::uintptr_t kEvalGetPlayerTeammate = 0x005A4820;
constexpr std::uintptr_t kEvalIsHardcore = 0x005A5F90;
// Cmd_GetRestrained_Eval, FalloutNV.exe 1.4.0.525 (high; matches Fallout 3's 0x00514CA0 by its strings).
constexpr std::uintptr_t kEvalGetRestrained = 0x0059FF90;
// Form lookup: the global forms map pointer at 0x011C54C0 (xNVSE GameAPI.cpp:130, JIP jip_core.h:55), an
// NiTPointerMap with numBuckets +4, buckets +8 and Entry {next, key, data} (xNVSE NiTypes.h:196-200, 362-365).
constexpr std::uintptr_t kAllFormsMap = 0x011C54C0;
constexpr UInt8 kFormType_Reputation = 0x68;  // xNVSE GameForms.h:116
constexpr std::uintptr_t kDataHandlerPtr = 0x011C3F2C;

struct ActorValueField {
    const char* name;
    UInt32 value;
};

// xNVSE EActorVals codes, not FalloutNV.esm AVIF form IDs.
constexpr ActorValueField kPlayerAttributes[] = {
    {"Strength", 5}, {"Perception", 6}, {"Endurance", 7}, {"Charisma", 8},
    {"Intelligence", 9}, {"Agility", 10}, {"Luck", 11},
};
constexpr ActorValueField kPlayerSkills[] = {
    {"Barter", 32}, {"Energy Weapons", 34}, {"Explosives", 35}, {"Lockpick", 36},
    {"Medicine", 37}, {"Melee Weapons", 38}, {"Repair", 39}, {"Science", 40},
    {"Guns", 41}, {"Sneak", 42}, {"Speech", 43}, {"Survival", 44}, {"Unarmed", 45},
};
constexpr ActorValueField kPlayerStats[] = {
    {"action_points", 12}, {"carry_weight", 13}, {"critical_chance", 14}, {"heal_rate", 15},
    {"melee_damage", 17}, {"damage_resistance", 18}, {"poison_resistance", 19},
    {"radiation_resistance", 20}, {"fatigue", 22}, {"experience", 24},
    {"head_condition", 25}, {"torso_condition", 26}, {"left_arm_condition", 27},
    {"right_arm_condition", 28}, {"left_leg_condition", 29}, {"right_leg_condition", 30},
    {"brain_condition", 31}, {"inventory_weight", 46}, {"fire_resistance", 52},
    {"radiation", 54}, {"electric_resistance", 58}, {"frost_resistance", 59},
    {"energy_resistance", 60}, {"emp_resistance", 61}, {"dehydration", 73},
    {"hunger", 74}, {"sleep_deprivation", 75}, {"damage_threshold", 76},
};

std::map<std::string, std::string> g_itemFormByEdid;  // lowercase editor id -> 8-hex form id
std::map<std::string, std::string> g_itemEdidByHex;   // 8-hex uppercase form id -> editor id

std::string SafeString(const char* text) {
    std::string out;
    try {
        if (text && !IsBadReadPtr(text, 1)) {
            for (int i = 0; i < 256 && text[i]; ++i) out += text[i];
        }
    } catch (...) {
        out.clear();
    }
    return out;
}

std::string ToLowerAscii(std::string s) {
    for (char& c : s) c = static_cast<char>(tolower(static_cast<unsigned char>(c)));
    return s;
}

const char* FullNameRaw(TESForm* form) {
    if (!form) return nullptr;
    try {
        auto cast = reinterpret_cast<DynamicCastFn>(addr::kDynamicCast);
        auto* full = static_cast<TESFullName*>(cast(form, 0, reinterpret_cast<const void*>(addr::kRttiTESForm),
                                                     reinterpret_cast<const void*>(addr::kRttiTESFullName), 0));
        return full ? full->name.m_data : nullptr;
    } catch (...) {
        return nullptr;
    }
}

std::string FullName(TESForm* form) { return SafeString(FullNameRaw(form)); }

double Eval(std::uintptr_t fn, TESObjectREFR* ref, void* arg) {
    double out = 0.0;
    if (!ref) return 0.0;
    try {
        reinterpret_cast<Eval4Fn>(fn)(ref, arg, &out, &out);
    } catch (...) {
        out = 0.0;
    }
    return out;
}

double EvalActorValue(TESObjectREFR* ref, UInt32 av) {
    double out = 0.0;
    try {
        // Cmd_GetActorValue_Eval is (ref, av, unused, double*). The Fallout 3 command is 3 arguments.
        // Passing the result pointer as the third argument left health at 0, so every actor looked dead.
        reinterpret_cast<EvalAVFn>(addr::kEvalGetActorValue)(ref, av, nullptr, &out);
    } catch (...) {
        out = 0.0;
    }
    return out;
}

bool TryEvalActorValue(TESObjectREFR* ref, UInt32 av, double& out) {
    if (!ref) return false;
    double value = 0.0;
    try {
        if (!reinterpret_cast<EvalAVFn>(addr::kEvalGetActorValue)(ref, av, nullptr, &value)) return false;
    } catch (...) {
        return false;
    }
    if (!std::isfinite(value)) return false;
    out = value;
    return true;
}

double EvalDisposition(TESObjectREFR* ref, TESObjectREFR* target) {
    double out = -1.0;
    try {
        reinterpret_cast<EvalDispFn>(addr::kEvalGetDisposition)(ref, target, nullptr, &out);
    } catch (...) {
        out = -1.0;
    }
    return out;
}

bool IsCarryableItemType(UInt8 t) {
    return t == kFormType_Weapon || t == kFormType_Armor || t == kFormType_Clothing || t == kFormType_Misc || t == kFormType_Book ||
           t == kFormType_Ammo || t == kFormType_AlchemyItem || t == kFormType_Key || t == kFormType_Note || t == kFormType_Ingredient;
}

std::string BipedSlotName(TESForm* form) {
    if (!form) return "";
    try {
        if (form->typeID == kFormType_Weapon) return "weapon";
        UInt32 mask = 0;
        if (form->typeID == kFormType_Armor) mask = static_cast<TESObjectARMO*>(form)->partMask;
        else if (form->typeID == kFormType_Clothing) mask = static_cast<TESObjectCLOT*>(form)->partMask;
        else return "";
        if (mask & TESBipedModelForm::eSlot_PipBoy) return "pipboy";
        if (mask & TESBipedModelForm::eSlot_UpperBody) return "body";
        if (mask & (TESBipedModelForm::eSlot_Head | TESBipedModelForm::eSlot_Hair | TESBipedModelForm::eSlot_Hat |
                    TESBipedModelForm::eSlot_Headband))
            return "head";
        if (mask & (TESBipedModelForm::eSlot_Eyeglasses | TESBipedModelForm::eSlot_Mask)) return "face";
        if (mask & (TESBipedModelForm::eSlot_LeftHand | TESBipedModelForm::eSlot_RightHand)) return "hands";
        return "apparel";
    } catch (...) {
        return "";
    }
}

bool ExtraListHasWorn(const ExtraDataList* edl) {
    if (!edl) return false;
    try {
        BSExtraData* cur = edl->m_data;
        for (int n = 0; cur && n < 32; ++n, cur = cur->next) {
            if (cur->type == kExtraData_Worn || cur->type == kExtraData_WornLeft) return true;
        }
    } catch (...) {
    }
    return false;
}

BSExtraData* FindExtraByType(const ExtraDataList& list, UInt8 xType) {
    try {
        BSExtraData* cur = list.m_data;
        for (int n = 0; cur && n < 64; ++n, cur = cur->next) {
            if (cur->type == xType) return cur;
        }
    } catch (...) {
    }
    return nullptr;
}

struct FacEntry {
    TESFaction* faction = nullptr;
    int rank = 0;
};

// The ref's factions and its rank in each: the base form's list, then ExtraFactionChanges (rank < 0 = removed).
std::vector<FacEntry> CollectFactions(TESObjectREFR* ref) {
    std::vector<FacEntry> list;
    if (!ref) return list;
    try {
        auto upsert = [&](TESFaction* fac, SInt8 rank) {
            if (!fac || fac->typeID != kFormType_Faction) return;
            for (auto it = list.begin(); it != list.end(); ++it) {
                if (it->faction == fac) {
                    if (rank < 0) list.erase(it);
                    else it->rank = rank;
                    return;
                }
            }
            if (rank >= 0) list.push_back({fac, static_cast<int>(rank)});
        };
        TESForm* base = ref->baseForm;
        if (base && (base->typeID == kFormType_NPC || base->typeID == kFormType_TESCreature)) {
            auto* ab = static_cast<TESActorBase*>(base);
            int n = 0;
            for (auto it = ab->baseData.factionList.Begin(); it && n < 32; ++it, ++n) {
                FactionListData* fd = it.Get();
                if (fd && fd->faction) upsert(fd->faction, static_cast<SInt8>(fd->rank));
            }
        }
        if (auto* efc = static_cast<ExtraFactionChanges*>(FindExtraByType(ref->extraDataList, kExtraData_FactionChanges))) {
            if (efc->data) {
                int n = 0;
                for (auto it = efc->data->Begin(); it && n < 32; ++it, ++n) {
                    FactionListData* fd = it.Get();
                    if (fd && fd->faction) upsert(fd->faction, static_cast<SInt8>(fd->rank));
                }
            }
        }
    } catch (...) {
        list.clear();
    }
    return list;
}

std::string ReadFactionsJson(TESObjectREFR* ref, bool isPlayer, bool female, std::string& primaryOut) {
    primaryOut.clear();
    if (!ref) return "[]";
    std::vector<FacEntry> list = CollectFactions(ref);
    std::string out = "[";
    bool first = true;
    for (const FacEntry& fe : list) {
        try {
            TESFaction* fac = fe.faction;
            if ((fac->factionFlags & TESFaction::kFlag_HiddenFromPC) != 0) continue;
            std::string facName = SafeString(fac->fullName.name.m_data);
            if (facName.empty()) continue;
            std::string rankName;
            int idx = 0;
            for (auto rit = fac->ranks.Begin(); rit && idx <= fe.rank && idx < 32; ++rit, ++idx) {
                if (idx == fe.rank) {
                    TESFaction::Rank* r = rit.Get();
                    if (r) {
                        if (female) rankName = SafeString(r->femaleName.m_data);
                        if (rankName.empty()) rankName = SafeString(r->name.m_data);
                    }
                    break;
                }
            }
            if (rankName.empty()) rankName = "Member";
            if (primaryOut.empty()) primaryOut = facName + " (" + rankName + ")";
            std::string fhex = FormIdHex(fac->refID);
            if (!first) out += ",";
            first = false;
            out += "{\"id\":" + JsonStr(fhex) + ",\"factionId\":" + JsonStr("0x" + fhex) + ",\"name\":" + JsonStr(facName) +
                   ",\"rank\":" + std::to_string(fe.rank) + ",\"rank_name\":" + JsonStr(rankName) + "}";
        } catch (...) {
        }
    }
    return out + "]";
}

TESForm* VoiceFromCreature(TESCreature* cre) {
    for (int depth = 0; cre && depth < 8; ++depth) {
        TESForm* vt = nullptr;
        try {
            vt = cre->baseData.voiceType;
        } catch (...) {
            vt = nullptr;
        }
        if (vt) return vt;
        try {
            cre = cre->creatureTemplate;
        } catch (...) {
            break;
        }
    }
    return nullptr;
}

std::uint32_t GuessCreatureVoiceTypeId(const std::string& name, const std::string& race) {
    const std::string blob = ToLowerAscii(name + " " + race);
    struct Hint {
        const char* needle;
        std::uint32_t formId;
    };
    static const Hint kHints[] = {
        {"eyebot", 0x00040D41u},  // RobotEyebot
        {"ed-e", 0x00040D41u},
        {"ede", 0x00040D41u},
        {"mister handy", 0x00019FDCu},
        {"mr. handy", 0x00019FDCu},
        {"mr handy", 0x00019FDCu},
        {"mister gutsy", 0x00019FDDu},
        {"mr. gutsy", 0x00019FDDu},
        {"protectron", 0x00019FDAu},
        {"sentry", 0x00019FDBu},
        {"robobrain", 0x00019FDEu},
        {"securitron", 0x0010512Eu},  // RobotVictor as a usable securitron route
        {"liberty prime", 0x00078DFFu},
    };
    for (const Hint& h : kHints) {
        if (blob.find(h.needle) != std::string::npos) return h.formId;
    }
    return 0;
}

void ReadNpcData(TESForm* base, ActorInfo& out) {
    try {
        if (base->typeID == kFormType_NPC) {
            auto* npc = static_cast<TESNPC*>(base);
            out.female = (npc->baseData.flags & TESActorBaseData::kFlags_Female) != 0;
            out.race = FullName(npc->race);
            out.className = FullName(reinterpret_cast<TESForm*>(npc->classID));
            BGSVoiceType* vt = npc->baseData.voiceType;
            out.voiceTypeId = vt ? vt->refID : 0;
        } else if (base->typeID == kFormType_TESCreature) {
            auto* cre = static_cast<TESCreature*>(base);
            TESForm* vt = VoiceFromCreature(cre);
            out.voiceTypeId = vt ? vt->refID : 0;
            out.creature = true;
            if (!out.voiceTypeId) out.voiceTypeId = GuessCreatureVoiceTypeId(out.name, out.race);
        }
    } catch (...) {
    }
}

float DistanceTo(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return 1.0e10f;
    const float dx = a->position.x - b->position.x, dy = a->position.y - b->position.y, dz = a->position.z - b->position.z;
    if (!std::isfinite(dx) || !std::isfinite(dy) || !std::isfinite(dz)) return 1.0e10f;
    return std::sqrt(dx * dx + dy * dy + dz * dz);
}

std::string Num(double v) {
    if (!std::isfinite(v)) v = 0.0;
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%.0f", v);
    return buf;
}

std::string ActorValuesJson(TESObjectREFR* ref, const ActorValueField* fields, std::size_t count) {
    static std::set<UInt32> loggedUnavailable;
    std::string json = "{";
    bool first = true;
    for (std::size_t i = 0; i < count; ++i) {
        double current = 0.0;
        if (!TryEvalActorValue(ref, fields[i].value, current)) {
            if (loggedUnavailable.insert(fields[i].value).second)
                Log("Unable to read player actor value %s (%u)", fields[i].name, fields[i].value);
            continue;
        }
        if (!first) json += ",";
        first = false;
        json += JsonStr(fields[i].name) + ":" + Num(current);
    }
    return json + "}";
}

std::string InventoryJson(const std::vector<InvItem>& items, std::size_t cap) {
    std::string j = "[";
    std::size_t written = 0;
    for (const InvItem& it : items) {
        if (written >= cap) break;
        if (written) j += ",";
        ++written;
        j += "{\"id\":" + JsonStr(it.id) + ",\"recordId\":" + JsonStr(it.id) + ",\"formId\":" + JsonStr("0x" + FormIdHex(it.formId)) +
             ",\"name\":" + JsonStr(it.name) + ",\"count\":" + std::to_string(it.count) + ",\"quantity\":" + std::to_string(it.count) +
             ",\"equipped\":" + (it.equipped ? "true" : "false") + "}";
    }
    return j + "]";
}

std::string EquipmentJson(const std::vector<InvItem>& items) {
    std::string j = "[";
    bool first = true;
    for (const InvItem& it : items) {
        if (!it.equipped) continue;
        if (!first) j += ",";
        first = false;
        j += "{\"id\":" + JsonStr(it.id) + ",\"formId\":" + JsonStr("0x" + FormIdHex(it.formId)) + ",\"name\":" + JsonStr(it.name) +
             ",\"equipmentSlot\":" + JsonStr(it.slot) + "}";
    }
    return j + "]";
}

// Minimal WEAP layout for eWeaponType (NVSE GameForms.h:0xF4). Defined here so game_state.cpp stays self-contained.
struct TESObjectWEAP : TESForm {
    enum EWeaponType {
        kWeapType_HandToHandMelee = 0,
        kWeapType_OneHandMelee,
        kWeapType_TwoHandMelee,
        kWeapType_OneHandPistol,
        kWeapType_OneHandPistolEnergy,
        kWeapType_TwoHandRifle,
        kWeapType_TwoHandAutomatic,
        kWeapType_TwoHandRifleEnergy,
        kWeapType_TwoHandHandle,
        kWeapType_TwoHandLauncher,
        kWeapType_OneHandGrenade,
        kWeapType_OneHandMine,
        kWeapType_OneHandLunchboxMine,
        kWeapType_OneHandThrown,
    };
    char pad018[0xF4 - 0x18];
    UInt8 eWeaponType;
};
static_assert(offsetof(TESObjectWEAP, eWeaponType) == 0xF4, "TESObjectWEAP.eWeaponType");

// Explicit combat grounding fields from the worn weapon (name + eWeaponType label). Never invents.
// Equipped weapons use BipedSlotName "weapon" (InvItem has no type field in FNV headers).
std::string EquippedWeaponFieldsJson(const std::vector<InvItem>& items) {
    for (const InvItem& it : items) {
        if (!it.equipped || it.slot != "weapon" || it.name.empty()) continue;
        std::string out = ",\"equipped_weapon\":" + JsonStr(it.name) + ",\"equipped_weapon_id\":" + JsonStr(it.id);
        try {
            TESForm* form = LookupForm(it.formId);
            if (form && form->typeID == kFormType_Weapon) {
                const auto* weap = static_cast<const TESObjectWEAP*>(form);
                const int code = static_cast<int>(weap->eWeaponType);
                const char* label = "unknown";
                switch (code) {
                    case TESObjectWEAP::kWeapType_HandToHandMelee: label = "unarmed_melee"; break;
                    case TESObjectWEAP::kWeapType_OneHandMelee:
                    case TESObjectWEAP::kWeapType_TwoHandMelee: label = "melee"; break;
                    case TESObjectWEAP::kWeapType_OneHandPistol:
                    case TESObjectWEAP::kWeapType_TwoHandRifle:
                    case TESObjectWEAP::kWeapType_TwoHandAutomatic: label = "ballistic"; break;
                    case TESObjectWEAP::kWeapType_OneHandPistolEnergy:
                    case TESObjectWEAP::kWeapType_TwoHandRifleEnergy: label = "energy"; break;
                    case TESObjectWEAP::kWeapType_TwoHandHandle: label = "heavy"; break;
                    case TESObjectWEAP::kWeapType_TwoHandLauncher: label = "launcher"; break;
                    case TESObjectWEAP::kWeapType_OneHandGrenade:
                    case TESObjectWEAP::kWeapType_OneHandMine:
                    case TESObjectWEAP::kWeapType_OneHandLunchboxMine: label = "explosive"; break;
                    case TESObjectWEAP::kWeapType_OneHandThrown: label = "thrown"; break;
                    default: break;
                }
                out += ",\"equipped_weapon_type\":" + JsonStr(label);
                out += ",\"equipped_weapon_type_code\":" + std::to_string(code);
            }
        } catch (...) {
        }
        return out;
    }
    return "";
}

std::string ActorJson(const ActorInfo& a, bool withPosition) {
    const bool teammate = a.ref && IsPlayerTeammate(a.ref);
    std::string j = "{\"id\":" + JsonStr(FormIdHex(a.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(a.refId)) +
                    ",\"instance_id\":" + JsonStr(FormIdHex(a.refId)) + ",\"formId\":" + JsonStr("0x" + FormIdHex(a.baseId)) +
                    ",\"name\":" + JsonStr(a.name) +
                    ",\"type\":" + JsonStr(a.dead ? (a.creature ? "Dead Creature" : "Dead NPC") : (a.creature ? "Creature" : "NPC")) +
                    ",\"entityType\":" + JsonStr(a.creature ? "creature" : "npc") +
                    ",\"race\":" + JsonStr(a.race) + ",\"gender\":" + JsonStr(a.creature ? "" : (a.female ? "female" : "male")) +
                    ",\"class\":" + JsonStr(a.className) + ",\"faction\":" + JsonStr(a.primaryFaction) +
                    ",\"level\":" + std::to_string(a.level) + ",\"voice_type\":" + JsonStr(a.voiceTypeId ? FormIdHex(a.voiceTypeId) : "") +
                    ",\"stats\":{\"health\":{\"current\":" + Num(a.health) + "}}" +
                    ",\"isDead\":" + (a.dead ? "true" : "false") +
                    ",\"is_dead\":" + (a.dead ? "true" : "false") +
                    ",\"is_teammate\":" + (teammate ? "true" : "false");
    if (a.disposition >= 0) j += ",\"disposition\":" + Num(a.disposition);
    if (withPosition && a.ref) {
        j += ",\"position\":{\"x\":" + Num(a.ref->position.x) + ",\"y\":" + Num(a.ref->position.y) + ",\"z\":" + Num(a.ref->position.z) + "}";
        j += ",\"distance\":" + Num(a.distance) + ",\"proximity\":" + JsonStr(a.distance < 300 ? "close" : "vicinity");
        AppendLiveCombatJson(j, a.ref, teammate, a.disposition);
    }
    return j + "}";
}


}  // namespace

std::uint32_t FindFaction(TESObjectREFR* ref, const std::string& key, std::string& nameOut, int& rankOut) {
    rankOut = -1;
    std::string want = ToLowerAscii(key);
    if (want.rfind("0x", 0) == 0) want = want.substr(2);
    bool isHex = !want.empty() && want.size() <= 8 && want.find_first_not_of("0123456789abcdef") == std::string::npos;
    std::uint32_t wantId = isHex ? static_cast<std::uint32_t>(std::strtoul(want.c_str(), nullptr, 16)) : 0;
    for (const FacEntry& fe : CollectFactions(ref)) {
        try {
            std::string name = SafeString(fe.faction->fullName.name.m_data);
            if ((isHex && fe.faction->refID == wantId) || (!name.empty() && ToLowerAscii(name) == want)) {
                nameOut = name.empty() ? FormIdHex(fe.faction->refID) : name;
                rankOut = fe.rank;
                return fe.faction->refID;
            }
        } catch (...) {
        }
    }
    return 0;
}

std::string WeatherText() {
    // Fallout 3 weathers have no display names, so only editor IDs that state the weather are mapped
    // (from decompiled\esm\records.csv WTHR; the other 28 vanilla weathers report nothing rather than a guess).
    // Fallout3.esm entries match the full FormID; DLC entries match the low 24 bits, since their load-order byte varies.
    struct Weather {
        std::uint32_t id;
        bool base;
        const char* word;
    };
    static const Weather kWeathers[] = {
        {0x0001E3F0, true, "overcast"},  // GNRRoofOvercast01
        {0x0001D776, true, "cloudy"},  // MegatonCloudy01
        {0x00017906, true, "cloudy"},  // SuburbanCloudy
        {0x0002BF97, true, "clear"},  // TranquilityClear
        {0x000154E5, true, "overcast"},  // UrbanOvercast
        {0x00022BD5, true, "overcast"},  // UrbanOvercast01Intro01
        {0x00064609, true, "clear"},  // WastelandClear
        {0x00054E12, true, "clear"},  // WastelandClearMegaton
        {0x000B419E, true, "clear"},  // WastelandClearNoLighting
        {0x00059869, true, "cloudy"},  // gUrbanCloudy01
        {0x0005CF9C, true, "clear"},  // gWastelandClear01
        {0x0005C8BD, true, "cloudy"},  // gWastelandCloudy
        {0x000022E4, false, "clear"},  // DLC02AnchWthrClear01 (Anchorage.esm)
        {0x000097E9, false, "pre-dawn"},  // DLC02AnchWthrPreDawn (Anchorage.esm)
        {0x0000C3F0, false, "pre-dawn"},  // DLC02AnchWthrPreDawn02 (Anchorage.esm)
        {0x00005589, false, "dark"},  // DLC03CitadelDarkOutWthr (BrokenSteel.esm)
        {0x00002868, false, "dark"},  // DLC03CitadelDarkWthr (BrokenSteel.esm)
    };
    try {
        // Sky::GetSingleton (0x0043C230) keeps Sky at 0x01072F90; Sky+0x10 is the current weather, the same field
        // Cmd_GetIsCurrentWeather_Eval (0x00514A90) compares against.
        auto* sky = *reinterpret_cast<const std::uint8_t* const*>(addr::kSkyPtr);
        if (!sky) return "";
        auto* weather = *reinterpret_cast<TESForm* const*>(sky + 0x10);
        if (!weather || weather->typeID != kFormType_Weather) return "";
        std::uint32_t id = weather->refID;
        for (const Weather& w : kWeathers) {
            if (w.base ? id == w.id : ((id >> 24) != 0 && (id & 0x00FFFFFFU) == w.id)) return w.word;
        }
    } catch (...) {
    }
    return "";
}

void GameStateInit() {
    if (!g_itemFormByEdid.empty()) return;
    std::ifstream items(GameRoot() + "sentient_data\\esm_item_ids.json");
    if (!items) return;
    std::stringstream ss;
    ss << items.rdbuf();
    JsonValue v;
    if (!ParseJson(ss.str(), v)) return;
    for (const auto& kv : v.fields) {
        std::string edid = kv.second.Str();
        std::string hex = kv.first;
        for (char& c : hex) c = static_cast<char>(toupper(static_cast<unsigned char>(c)));
        if (!edid.empty() && !hex.empty()) {
            g_itemFormByEdid[ToLowerAscii(edid)] = ToLowerAscii(hex);
            g_itemEdidByHex[hex] = edid;
        }
    }
}

std::string LookupItemFormId(const std::string& idOrHex) {
    std::string low = ToLowerAscii(idOrHex);
    if (low == "caps001" || low == "gold_001") return "0000000f";
    if (low.rfind("0x", 0) == 0) low = low.substr(2);
    bool hex = !low.empty() && low.size() <= 8 && low.find_first_not_of("0123456789abcdef") == std::string::npos;
    if (hex) return low;
    auto it = g_itemFormByEdid.find(low);
    return it == g_itemFormByEdid.end() ? "" : it->second;
}

std::string LookupItemEditorId(std::uint32_t formId) {
    std::string hex = FormIdHex(formId);
    auto it = g_itemEdidByHex.find(hex);
    if (it != g_itemEdidByHex.end() && !it->second.empty()) return it->second;
    std::string localHex = FormIdHex(formId & 0x00FFFFFFU);
    auto itLocal = g_itemEdidByHex.find(localHex);
    if (itLocal != g_itemEdidByHex.end() && !itLocal->second.empty()) return itLocal->second;
    return hex;
}

std::string FormIdHex(std::uint32_t id) {
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%08X", id);
    return buf;
}

TESObjectREFR* Player() {
    try {
        return *reinterpret_cast<TESObjectREFR**>(addr::kPlayerPtr);
    } catch (...) {
        return nullptr;
    }
}

namespace {
NiPoint3 g_lastGoodPlayerPos{};
bool g_haveLastGoodPlayerPos = false;

bool WorldPosOk(const NiPoint3& p) {
    auto finiteBound = [](float v, float lim) { return std::isfinite(v) && std::fabs(v) <= lim; };
    return finiteBound(p.x, 400000.0f) && finiteBound(p.y, 400000.0f) && finiteBound(p.z, 100000.0f);
}
}  // namespace

void SanitizePlayerTransform() {
    TESObjectREFR* p = Player();
    if (!p) return;
    NiPoint3 pos = p->position;
    if (WorldPosOk(pos)) {
        g_lastGoodPlayerPos = pos;
        g_haveLastGoodPlayerPos = true;
        return;
    }
    static std::uint64_t s_lastLog = 0;
    std::uint64_t now = NowMs();
    if (now - s_lastLog > 500) {
        s_lastLog = now;
        Log("Player pos invalid x=%g y=%g z=%g; %s", pos.x, pos.y, pos.z,
            g_haveLastGoodPlayerPos ? "restoring last finite TES xyz" : "no last finite, not writing");
    }
    if (g_haveLastGoodPlayerPos) p->position = g_lastGoodPlayerPos;
}

TESObjectREFR* CrosshairRef() {
    try {
        auto* im = *reinterpret_cast<InterfaceManager**>(addr::kInterfaceManagerPtr);
        return im ? im->crosshairRef : nullptr;
    } catch (...) {
        return nullptr;
    }
}

bool IsMenuMode() {
    try {
        return reinterpret_cast<MenuModeFn>(addr::kIsMenuMode)() != 0;
    } catch (...) {
        return true;
    }
}

bool IsGameMode() {
    try {
        auto* im = *reinterpret_cast<InterfaceManager**>(addr::kInterfaceManagerPtr);
        if (!im) return false;
        return im->currentMode == 1;
    } catch (...) {
        return false;
    }
}

bool IsMenuOpen(std::uint32_t menuType) {
    double out = 0.0;
    try {
        reinterpret_cast<Eval4Fn>(kEvalMenuMode)(nullptr, reinterpret_cast<void*>(static_cast<std::uintptr_t>(menuType)), &out, &out);
    } catch (...) {
        return false;
    }
    return out != 0.0;
}

bool IsLivingActor(TESObjectREFR* ref) {
    if (!ref || ref == Player()) return false;
    try {
        if (ref->typeID != kFormType_ACHR && ref->typeID != kFormType_ACRE) return false;
    } catch (...) {
        return false;
    }
    return EvalActorValue(ref, kAVHealth) > 0.0;
}

bool Describe(TESObjectREFR* ref, ActorInfo& out) {
    out = ActorInfo{};
    if (!ref) return false;
    TESForm* base = nullptr;
    try {
        out.ref = ref;
        out.refId = ref->refID;
        out.x = ref->position.x;
        out.y = ref->position.y;
        out.z = ref->position.z;
        base = ref->baseForm;
        out.baseId = base ? base->refID : 0;
    } catch (...) {
        return false;
    }
    if (!base) return false;
    out.name = FullName(base);
    ReadNpcData(base, out);
    if (out.name.empty()) out.name = out.creature ? "Creature" : "Wastelander";
    out.health = EvalActorValue(ref, kAVHealth);
    out.dead = out.health <= 0.0;
    out.disposition = EvalDisposition(ref, Player());
    out.distance = DistanceTo(ref, Player());
    out.level = (std::max)(1, static_cast<int>(Eval(kEvalGetLevel, ref, nullptr)));
    ReadFactionsJson(ref, ref == Player(), out.female, out.primaryFaction);
    return true;
}

std::vector<InvItem> ActorItems(TESObjectREFR* ref) {
    std::vector<InvItem> out;
    if (!ref) return out;
    std::map<TESForm*, int> baseCounts;
    std::set<TESForm*> visited;
    try {
        TESForm* base = ref->baseForm;
        if (base && (base->typeID == kFormType_NPC || base->typeID == kFormType_TESCreature)) {
            auto* ab = static_cast<TESActorBase*>(base);
            int n = 0;
            for (auto it = ab->container.formCountList.Begin(); it && n < 256; ++it, ++n) {
                TESContainer::FormCount* fc = it.Get();
                if (fc && fc->form && fc->count > 0 && IsCarryableItemType(fc->form->typeID)) baseCounts[fc->form] += fc->count;
            }
        }
        auto appendItem = [&](TESForm* form, int count, bool equipped) {
            if (!form || count <= 0 || !IsCarryableItemType(form->typeID)) return;
            std::string name = FullName(form);
            if (name.empty() && (form->refID & 0x00FFFFFFU) == 0x0000000FU) name = "Bottle Caps";
            if (name.empty()) return;
            InvItem item;
            item.formId = form->refID;
            item.id = LookupItemEditorId(form->refID);
            item.name = name;
            item.count = count;
            item.equipped = equipped;
            if (equipped) item.slot = BipedSlotName(form);
            out.push_back(std::move(item));
        };
        if (BSExtraData* ex = FindExtraByType(ref->extraDataList, kExtraData_ContainerChanges)) {
            auto* ecc = static_cast<ExtraContainerChanges*>(ex);
            if (ecc->data && ecc->data->objList) {
                int n = 0;
                for (auto it = ecc->data->objList->Begin(); it && n < 512; ++it, ++n) {
                    ExtraContainerChanges::EntryData* entry = it.Get();
                    if (!entry || !entry->type) continue;
                    visited.insert(entry->type);
                    int baseCount = 0;
                    if (auto bi = baseCounts.find(entry->type); bi != baseCounts.end()) baseCount = bi->second;
                    bool worn = false;
                    if (entry->extendData) {
                        int k = 0;
                        for (auto eit = entry->extendData->Begin(); eit && k < 32; ++eit, ++k) {
                            if (ExtraListHasWorn(eit.Get())) {
                                worn = true;
                                break;
                            }
                        }
                    }
                    int total = (baseCount == 0 && entry->countDelta == 0) ? 1 : (baseCount + entry->countDelta);
                    appendItem(entry->type, total, worn);
                }
            }
        }
        for (const auto& kv : baseCounts) {
            if (kv.second > 0 && visited.find(kv.first) == visited.end()) appendItem(kv.first, kv.second, false);
        }
    } catch (...) {
    }
    std::sort(out.begin(), out.end(), [](const InvItem& a, const InvItem& b) {
        bool aCaps = (a.formId & 0x00FFFFFFU) == 0x0000000FU;
        bool bCaps = (b.formId & 0x00FFFFFFU) == 0x0000000FU;
        if (aCaps != bCaps) return aCaps;
        if (a.equipped != b.equipped) return a.equipped;
        return a.formId < b.formId;
    });
    return out;
}

std::vector<ActorInfo> NearbyActors(float radius, std::size_t limit) {
    std::vector<ActorInfo> out;
    TESObjectREFR* player = Player();
    if (!player) return out;
    const bool playerPosOk =
        std::isfinite(player->position.x) && std::isfinite(player->position.y) && std::isfinite(player->position.z);
    auto isActorRef = [](TESObjectREFR* ref) -> bool {
        if (!ref) return false;
        if (ref->typeID == kFormType_ACHR || ref->typeID == kFormType_ACRE) return true;
        if (ref->typeID != kFormType_TESObjectREFR) return false;
        TESForm* base = ref->baseForm;
        return base && (base->typeID == kFormType_NPC || base->typeID == kFormType_TESCreature);
    };
    auto consider = [&](TESObjectREFR* ref) {
        if (!ref || ref == player) return;
        try {
            if (!isActorRef(ref)) return;
            const float dist = DistanceTo(ref, player);
            if (playerPosOk && (!std::isfinite(dist) || dist > radius)) return;
            for (const ActorInfo& existing : out)
                if (existing.ref == ref) return;
            ActorInfo info;
            if (Describe(ref, info)) out.push_back(std::move(info));
        } catch (...) {
        }
    };
    try {
        // Engine process lists only — do not walk cell object lists (exterior streaming crash).
        TESObjectREFR* const* objects = nullptr;
        std::uint32_t begin = 0, end = 0;
        for (int level = 0; level < 3; ++level) {  // High, Mid-High, Mid-Low (not Low)
            if (!ProcessActorSlice(level, objects, begin, end)) continue;
            for (std::uint32_t i = begin; i < end; ++i) consider(objects[i]);
        }
        if (TList<TESObjectREFR>* high = HighActorList()) {
            // JIP tList: first actor is m_listHead.data; next nodes follow (not a dummy skip).
            int n = 0;
            for (auto* node = &high->m_listHead; node && n < 256; node = node->next, ++n)
                consider(node->data);
        }
        const auto* mgr = reinterpret_cast<const std::uint8_t*>(addr::kProcessManager);
        const auto count = *reinterpret_cast<const std::uint32_t*>(mgr + addr::kProcessOffNearestCount);
        if (count > 0 && count <= 50) {
            auto* nearest = reinterpret_cast<TESObjectREFR* const*>(mgr + addr::kProcessOffNearestActors);
            for (std::uint32_t i = 0; i < count; ++i) consider(nearest[i]);
        }
    } catch (...) {
    }
    std::sort(out.begin(), out.end(), [](const ActorInfo& a, const ActorInfo& b) { return a.distance < b.distance; });
    if (out.size() > limit) out.resize(limit);
    if (out.empty() && radius >= 2000.0f) {
        static std::uint64_t s_lastEmptyLog = 0;
        std::uint64_t now = NowMs();
        if (now - s_lastEmptyLog > 2000) {
            s_lastEmptyLog = now;
            std::uint32_t b0 = 0, e0 = 0, b1 = 0, e1 = 0, ncount = 0;
            TESObjectREFR* const* objs = nullptr;
            ProcessActorSlice(0, objs, b0, e0);
            ProcessActorSlice(1, objs, b1, e1);
            ncount = *reinterpret_cast<const std::uint32_t*>(
                reinterpret_cast<const std::uint8_t*>(addr::kProcessManager) + addr::kProcessOffNearestCount);
            Log("Nearby empty r=%.0f highSlice=%u-%u midHigh=%u-%u nearestCount=%u playerPosOk=%d", radius, b0, e0, b1, e1,
                ncount, playerPosOk ? 1 : 0);
        }
    }
    return out;
}

std::vector<ActorInfo> NearbyCorpses(float radius, std::size_t limit) {
    std::vector<ActorInfo> out;
    TESObjectREFR* player = Player();
    if (!player) return out;
    const bool playerPosOk =
        std::isfinite(player->position.x) && std::isfinite(player->position.y) && std::isfinite(player->position.z);
    auto isActorRef = [](TESObjectREFR* ref) -> bool {
        if (!ref) return false;
        if (ref->typeID == kFormType_ACHR || ref->typeID == kFormType_ACRE) return true;
        if (ref->typeID != kFormType_TESObjectREFR) return false;
        TESForm* base = ref->baseForm;
        return base && (base->typeID == kFormType_NPC || base->typeID == kFormType_TESCreature);
    };
    auto consider = [&](TESObjectREFR* ref) {
        if (!ref || ref == player) return;
        try {
            if (!isActorRef(ref)) return;
            const float dist = DistanceTo(ref, player);
            if (playerPosOk && (!std::isfinite(dist) || dist > radius)) return;
            for (const ActorInfo& existing : out)
                if (existing.ref == ref) return;
            ActorInfo info;
            if (Describe(ref, info) && info.dead) out.push_back(std::move(info));
        } catch (...) {
        }
    };
    try {
        TESObjectREFR* const* objects = nullptr;
        std::uint32_t begin = 0, end = 0;
        for (int level = 0; level < 3; ++level) {
            if (!ProcessActorSlice(level, objects, begin, end)) continue;
            for (std::uint32_t i = begin; i < end; ++i) consider(objects[i]);
        }
        if (TList<TESObjectREFR>* high = HighActorList()) {
            int n = 0;
            for (auto* node = &high->m_listHead; node && n < 256; node = node->next, ++n)
                consider(node->data);
        }
        const auto* mgr = reinterpret_cast<const std::uint8_t*>(addr::kProcessManager);
        const auto count = *reinterpret_cast<const std::uint32_t*>(mgr + addr::kProcessOffNearestCount);
        if (count > 0 && count <= 50) {
            auto* nearest = reinterpret_cast<TESObjectREFR* const*>(mgr + addr::kProcessOffNearestActors);
            for (std::uint32_t i = 0; i < count; ++i) consider(nearest[i]);
        }
    } catch (...) {
    }
    std::sort(out.begin(), out.end(), [](const ActorInfo& a, const ActorInfo& b) { return a.distance < b.distance; });
    if (limit && out.size() > limit) out.resize(limit);
    return out;
}

TESObjectREFR* NearestActor(float radius) {
    TESObjectREFR* best = nullptr;
    float bestDist = radius;
    TESObjectREFR* fallback = nullptr;
    for (const ActorInfo& a : NearbyActors(radius, 64)) {
        if (a.dead) continue;
        if (!fallback) fallback = a.ref;
        if (std::isfinite(a.distance) && a.distance < bestDist) {
            bestDist = a.distance;
            best = a.ref;
        }
    }
    return best ? best : fallback;
}

float ActorDistance(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return 999999.0f;
    try {
        return DistanceTo(a, b);
    } catch (...) {
        return 999999.0f;
    }
}

std::string CellName() {
    TESObjectREFR* player = Player();
    if (!player) return "the Mojave Wasteland";
    std::string cellName, world;
    try {
        TESObjectCELL* cell = player->parentCell;
        if (cell) {
            cellName = SafeString(cell->fullName.name.m_data);
            if (cell->worldSpace) world = FullName(reinterpret_cast<TESForm*>(cell->worldSpace));
        }
    } catch (...) {
    }
    if (!cellName.empty() && !world.empty() && world != "Mojave Wasteland") return world + ", " + cellName;
    if (!cellName.empty()) return cellName;
    if (!world.empty()) return world;
    return "the Mojave Wasteland";
}

namespace {
std::string Fixed(double v, int decimals) {
    if (!std::isfinite(v)) v = 0.0;
    char buf[40];
    std::snprintf(buf, sizeof(buf), "%.*f", decimals, v);
    return buf;
}
}  // namespace

// Live-map pose: where the player stands, which way they face, and the cell/worldspace form IDs, so the
// panel can place the pin on the worldspace map (exterior) or draw the cell's floor plan (interior).
// Uses only the TESObjectREFR/TESObjectCELL fields already declared and size-checked in engine_types.h.
std::string PlayerPoseJson() {
    TESObjectREFR* p = Player();
    if (!p) return "null";
    try {
        const NiPoint3 pos = p->position;
        if (!std::isfinite(pos.x) || !std::isfinite(pos.y) || !std::isfinite(pos.z) || std::fabs(pos.x) > 400000.0f ||
            std::fabs(pos.y) > 400000.0f)
            return "null";
        std::string j = "{\"x\":" + Fixed(pos.x, 1) + ",\"y\":" + Fixed(pos.y, 1) + ",\"z\":" + Fixed(pos.z, 1) +
                        ",\"heading\":" + Fixed(p->rotZ, 4);
        TESObjectCELL* cell = p->parentCell;
        if (cell) {
            j += ",\"cell_id\":" + JsonStr(FormIdHex(cell->refID)) +
                 ",\"cell_name\":" + JsonStr(SafeString(cell->fullName.name.m_data));
            if (cell->worldSpace) {
                j += ",\"interior\":false,\"world_id\":" + JsonStr(FormIdHex(cell->worldSpace->refID)) +
                     ",\"world_name\":" + JsonStr(FullName(cell->worldSpace));
            } else {
                j += ",\"interior\":true";
            }
        }
        return j + "}";
    } catch (...) {
        return "null";
    }
}

// Actors around the player for the live local map: id, name, position, creature/dead flags.
std::string PoseActorsJson(const std::vector<ActorInfo>& actors) {
    std::string j = "[";
    bool first = true;
    for (const ActorInfo& a : actors) {
        if (!a.ref) continue;
        try {
            const NiPoint3 pos = a.ref->position;
            if (!std::isfinite(pos.x) || !std::isfinite(pos.y) || !std::isfinite(pos.z)) continue;
            if (!first) j += ",";
            first = false;
            j += "{\"id\":" + JsonStr(FormIdHex(a.refId)) + ",\"name\":" + JsonStr(a.name) + ",\"x\":" + Fixed(pos.x, 0) +
                 ",\"y\":" + Fixed(pos.y, 0) + ",\"z\":" + Fixed(pos.z, 0) + ",\"heading\":" + Fixed(a.ref->rotZ, 3) +
                 ",\"creature\":" + (a.creature ? "true" : "false") + ",\"dead\":" + (a.dead ? "true" : "false") +
                 (a.disposition >= 0 ? ",\"disposition\":" + Num(a.disposition) : std::string()) + "}";
        } catch (...) {
        }
    }
    return j + "]";
}

std::string PlayerName() {
    TESObjectREFR* p = Player();
    std::string name;
    try {
        if (p) name = FullName(p->baseForm);
    } catch (...) {
    }
    return name.empty() ? "Wanderer" : name;
}

std::string ActivePlayerNoteName() {
    TESObjectREFR* p = Player();
    if (!p) return "";
    try {
        auto* pc = static_cast<PlayerCharacter*>(p);
        if (TESForm* note = pc->note) return FullName(note);
    } catch (...) {
    }
    return "";
}

// Player perks and traits. Evidence (falloutnv-1.4.0.525): PlayerCharacter::GetPerkRankList 0x009397B0
// (high, reviewed; vtbl_PlayerCharacter slot 314) returns this->unk7C0 + 0x2f uints = this+0x87C for the
// player's own list; JIP LN GameObjects.h:1039 agrees (tList<PerkRank> perkRanksPC // 87C), and
// PerkRank = {BGSPerk* perk; UInt8 rank} (GameObjects.h:837). Read-only, guarded by /EHa.
constexpr std::size_t kPlayerPerkRanksOffset = 0x87C;

TESForm* LookupForm(std::uint32_t id) {
    try {
        const auto* map = *reinterpret_cast<const std::uint8_t* const*>(kAllFormsMap);
        if (!map) return nullptr;
        const UInt32 numBuckets = *reinterpret_cast<const UInt32*>(map + 4);
        const auto* const* buckets = *reinterpret_cast<const std::uint8_t* const* const*>(map + 8);
        if (!numBuckets || !buckets) return nullptr;
        int guard = 0;
        for (const auto* e = buckets[id % numBuckets]; e && guard < 4096; e = *reinterpret_cast<const std::uint8_t* const*>(e), ++guard) {
            if (*reinterpret_cast<const UInt32*>(e + 4) == id) return *reinterpret_cast<TESForm* const*>(e + 8);
        }
    } catch (...) {
    }
    return nullptr;
}

struct ReputationDef {
    std::uint32_t id;
    const char* name;
};
// FalloutNV.esm REPU records (local ESM dump, decompiled/esm/records.csv).
const ReputationDef kReputations[] = {
    {0x000F43DE, "NCR"}, {0x000F43DD, "Caesar's Legion"}, {0x0011E662, "Brotherhood of Steel"}, {0x0011989B, "Great Khans"},
    {0x000FFAE8, "Boomers"}, {0x00124AD1, "Followers of the Apocalypse"}, {0x001558E6, "Powder Gangers"},
    {0x00118F61, "The Strip"}, {0x00116F16, "White Glove Society"}, {0x00129A7A, "Freeside"}, {0x00104C22, "Goodsprings"},
    {0x00129A79, "Novac"}, {0x000F2406, "Primm"},
};

double EvalReputation(TESObjectREFR* p, TESForm* rep, int index) {
    double out = 0.0;
    try {
        reinterpret_cast<bool (*)(TESObjectREFR*, void*, void*, double*)>(kEvalGetReputation)(
            p, rep, reinterpret_cast<void*>(static_cast<std::uintptr_t>(index)), &out);
    } catch (...) {
        out = 0.0;
    }
    return std::isfinite(out) ? out : 0.0;
}

// Only reputations the player has earned something with are sent; the rest are "Neutral" and add nothing.
std::string ReputationsJson(TESObjectREFR* p) {
    std::string out = "[";
    int count = 0;
    for (const ReputationDef& def : kReputations) {
        TESForm* rep = LookupForm(def.id);
        if (!rep) continue;
        try {
            if (rep->typeID != kFormType_Reputation) continue;
        } catch (...) {
            continue;
        }
        int fame = static_cast<int>(EvalReputation(p, rep, 1));
        int infamy = static_cast<int>(EvalReputation(p, rep, 0));
        if (fame <= 0 && infamy <= 0) continue;
        if (count++) out += ",";
        out += "{\"id\":" + JsonStr(FormIdHex(def.id)) + ",\"name\":" + JsonStr(def.name) + ",\"fame\":" +
               std::to_string(fame) + ",\"infamy\":" + std::to_string(infamy) + "}";
    }
    return out + "]";
}

bool IsPlayerTeammate(TESObjectREFR* ref) { return ref && Eval(kEvalGetPlayerTeammate, ref, nullptr) != 0.0; }
bool Restrained(TESObjectREFR* ref) { return ref && Eval(kEvalGetRestrained, ref, nullptr) != 0.0; }

std::string CompanionsJson() {
    std::string out = "[";
    int count = 0;
    for (const ActorInfo& a : NearbyActors(4000.0f, 64)) {
        if (a.dead || !IsPlayerTeammate(a.ref)) continue;
        if (count++) out += ",";
        out += "{\"id\":" + JsonStr(FormIdHex(a.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(a.refId)) + ",\"name\":" +
               JsonStr(a.name) + ",\"distance\":" + std::to_string(static_cast<int>(a.distance)) + "}";
        if (count >= 8) break;
    }
    return out + "]";
}

std::string PerksJson(TESObjectREFR* p) {
    std::string out = "[";
    int count = 0;
    try {
        const auto* node = reinterpret_cast<const std::uint8_t*>(p) + kPlayerPerkRanksOffset;
        for (int guard = 0; node && guard < 256 && count < 128; ++guard) {
            const auto* data = *reinterpret_cast<const std::uint8_t* const*>(node);
            const auto* next = *reinterpret_cast<const std::uint8_t* const*>(node + 4);
            if (data) {
                TESForm* perk = *reinterpret_cast<TESForm* const*>(data);
                int rank = static_cast<int>(*(data + 4));
                std::string name = perk ? FullName(perk) : "";
                if (!name.empty()) {
                    if (count++) out += ",";
                    out += "{\"id\":" + JsonStr(FormIdHex(perk->refID)) + ",\"name\":" + JsonStr(name) +
                           ",\"rank\":" + std::to_string(rank < 1 ? 1 : rank) + "}";
                }
            }
            node = next;
        }
    } catch (...) {
    }
    return out + "]";
}

std::string PlayerDataJson() {
    TESObjectREFR* p = Player();
    ActorInfo me;
    if (p) {
        me.ref = p;
        try {
            me.refId = p->refID;
            me.baseId = p->baseForm ? p->baseForm->refID : 7;
            if (p->baseForm) ReadNpcData(p->baseForm, me);
        } catch (...) {
        }
    }
    double health = p ? EvalActorValue(p, kAVHealth) : 0.0;
    double karma = p ? EvalActorValue(p, kAVKarma) : 0.0;
    int level = p ? (std::max)(1, static_cast<int>(Eval(kEvalGetLevel, p, nullptr))) : 0;
    std::string dummyFac;
    std::string factionsJson = p ? ReadFactionsJson(p, true, me.female, dummyFac) : "[]";
    std::vector<InvItem> items = p ? ActorItems(p) : std::vector<InvItem>{};
    std::string json = "{\"id\":" + JsonStr(FormIdHex(me.baseId ? me.baseId : 7)) +
                       ",\"name\":" + JsonStr(PlayerName()) + ",\"race\":" + JsonStr(me.race) +
                       ",\"gender\":" + JsonStr(p ? (me.female ? "female" : "male") : "") +
                       ",\"class\":" + JsonStr(me.className);
    if (p) {
        json += ",\"level\":" + std::to_string(level) +
                ",\"is_sneaking\":" + (Sneaking(p) ? "true" : "false") +
                ",\"health\":{\"current\":" + Num(health) + "},\"karma\":" + Num(karma) +
                ",\"attributes\":" + ActorValuesJson(p, kPlayerAttributes, sizeof(kPlayerAttributes) / sizeof(kPlayerAttributes[0])) +
                ",\"skills\":" + ActorValuesJson(p, kPlayerSkills, sizeof(kPlayerSkills) / sizeof(kPlayerSkills[0])) +
                ",\"stats\":" + ActorValuesJson(p, kPlayerStats, sizeof(kPlayerStats) / sizeof(kPlayerStats[0])) +
                ",\"perks\":" + PerksJson(p) + ",\"reputations\":" + ReputationsJson(p) +
                ",\"companions\":" + CompanionsJson() +
                ",\"hardcore\":{\"enabled\":" + (Eval(kEvalIsHardcore, p, nullptr) != 0.0 ? "true" : "false") + "}";
        if (InCombat(p)) json += ",\"in_combat\":true";
        TESObjectREFR* combatTarget = CombatTargetOf(p);
        if (combatTarget) {
            ActorInfo info;
            if (Describe(combatTarget, info) && !info.name.empty())
                json += ",\"combat_target\":" + JsonStr(info.name) + ",\"combat_target_ref\":" + JsonStr(FormIdHex(info.refId));
        }
    }
    return json + ",\"cell\":" + JsonStr(CellName()) + ",\"pose\":" + PlayerPoseJson() + ",\"factions\":" + factionsJson +
           EquippedWeaponFieldsJson(items) +
           ",\"equipment\":" + EquipmentJson(items) + ",\"inventory\":" + InventoryJson(items, 48) + "}";
}

std::string TargetDataJson(const ActorInfo& actor) {
    std::string primary;
    std::string factionsJson = actor.ref ? ReadFactionsJson(actor.ref, false, actor.female, primary) : "[]";
    std::vector<InvItem> items = actor.ref ? ActorItems(actor.ref) : std::vector<InvItem>{};
    const bool teammate = actor.ref && IsPlayerTeammate(actor.ref);
    std::string j = "{\"id\":" + JsonStr(FormIdHex(actor.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(actor.refId)) +
                    ",\"instance_id\":" + JsonStr(FormIdHex(actor.refId)) + ",\"formId\":" + JsonStr("0x" + FormIdHex(actor.baseId)) +
                    ",\"name\":" + JsonStr(actor.name) + ",\"entityType\":" + JsonStr(actor.creature ? "creature" : "npc") +
                    ",\"race\":" + JsonStr(actor.race) + ",\"gender\":" + JsonStr(actor.creature ? "" : (actor.female ? "female" : "male")) +
                    ",\"class\":" + JsonStr(actor.className) + ",\"faction\":" + JsonStr(actor.primaryFaction) +
                    ",\"factions\":" + factionsJson + ",\"level\":" + std::to_string(actor.level) +
                    ",\"voice_type\":" + JsonStr(actor.voiceTypeId ? FormIdHex(actor.voiceTypeId) : "") +
                    ",\"stats\":{\"health\":{\"current\":" + Num(actor.health) + "}}" +
                    ",\"isDead\":" + (actor.dead ? "true" : "false") +
                    ",\"is_teammate\":" + (teammate ? "true" : "false") +
                    ",\"equipment\":" + EquipmentJson(items) + ",\"inventory\":" + InventoryJson(items, 32);
    if (actor.disposition >= 0) j += ",\"disposition\":" + Num(actor.disposition);
    AppendLiveCombatJson(j, actor.ref, teammate, actor.disposition);
    return j + "}";
}

// Never ask the engine for line of sight or detection. Cmd_GetLineOfSight_Eval (0x0059C990) and
// Cmd_GetDetected_Eval (0x0059D6E0) sample land on the spot. Fallout 3 crashed in that terrain code on actors
// whose exterior land was still loading. "Sees" and "detects" mean within 450 units until a cached flag is mapped.
// Vanilla dialogue capture (Fallout 3 / Morrowind parity), pure memory reads, falloutnv-1.4.0.525.
// Evidence: tools/JIP-LN-NVSE-src/nvse/GameUI.h:1015-1045 (DialogMenu singleton *(DialogMenu**)0x11D9510,
// TileText* tile038 +0x38, partnerRef +0x80; Menu::id +0x20 at :~1000), nvse/GameTiles.h:222-277 and
// GameTiles.cpp:13 (Tile values: data +0x14, count +0x18, sorted by id; Value{id +0, str +0x0C}),
// kTileValue_string 0xFC4 (GameTiles.h:63, also common.h kTileValueString).
const char* TileStringValue(const std::uint8_t* tile, std::uint32_t valueId) {
    const auto data = *reinterpret_cast<const std::uintptr_t* const*>(tile + 0x14);
    const auto count = *reinterpret_cast<const std::uint32_t*>(tile + 0x18);
    if (!data || count == 0 || count > 512) return nullptr;
    for (std::uint32_t i = 0; i < count; ++i) {
        const auto value = reinterpret_cast<const std::uint8_t*>(data[i]);
        if (value && *reinterpret_cast<const std::uint32_t*>(value) == valueId)
            return *reinterpret_cast<const char* const*>(value + 0x0C);
    }
    return nullptr;
}

bool ReadActiveDialogMenu(DialogMenuLine& out) {
    out = DialogMenuLine{};
    if (!IsMenuOpen(kMenuType_Dialog)) return false;
    try {
        const auto* dm = *reinterpret_cast<const std::uint8_t* const*>(0x011D9510);
        if (!dm || *reinterpret_cast<const std::uint32_t*>(dm + 0x20) != kMenuType_Dialog) return false;
        auto* speaker = *reinterpret_cast<TESObjectREFR* const*>(dm + 0x80);
        if (!speaker) return false;
        ActorInfo info;
        if (!Describe(speaker, info)) return false;
        const auto* textTile = *reinterpret_cast<const std::uint8_t* const*>(dm + 0x38);
        if (!textTile) return false;
        std::string resp = SafeString(TileStringValue(textTile, addr::kTileValueString));
        while (!resp.empty() && std::isspace(static_cast<unsigned char>(resp.front()))) resp.erase(resp.begin());
        while (!resp.empty() && std::isspace(static_cast<unsigned char>(resp.back()))) resp.pop_back();
        if (resp.empty() || resp == "...") return false;
        out.speakerRefId = info.refId;
        out.speakerBaseId = info.baseId;
        out.speakerName = info.name;
        out.prompt = "Dialogue";
        out.response = resp;
        return true;
    } catch (...) {
        return false;
    }
}

// Line of sight from the engine's own cached detection results (Morrowind parity) - a plain memory read, no raycast,
// so it cannot reach the terrain code that faulted when GetLineOfSight/GetDetected were evaluated on the spot.
// Layout (falloutnv-1.4.0.525), two independent sources agree: tools/JIP-LN-NVSE-src/nvse/GameObjects.h:235
// (Actor::baseProcess +0x68), nvse/GameProcess.h:686 (processLevel +0x28, 0 = high), :1120 (HighProcess::
// detectedActors +0x25C, tList<DetectionData>*), :70-84 (DetectionData actor +0x00, detectionValue +0x08,
// inLOS +0x1E); tools/xNVSE-sdk/nvse/nvse/GameProcess.h:1004 (detectedActors // 25C).
enum class Cached { Unavailable, NotDetected, Found };

Cached CachedDetection(TESObjectREFR* who, TESObjectREFR* target, bool& inLos, bool& detected) {
    inLos = detected = false;
    if (!who || !target || !IsLivingActor(who)) return Cached::Unavailable;
    try {
        const auto proc = *reinterpret_cast<const std::uintptr_t*>(reinterpret_cast<std::uintptr_t>(who) + 0x68);
        if (!proc || *reinterpret_cast<const std::uint32_t*>(proc + 0x28) != 0) return Cached::Unavailable;
        std::uintptr_t node = *reinterpret_cast<const std::uintptr_t*>(proc + 0x25C);
        if (!node) return Cached::Unavailable;
        for (int guard = 0; node && guard < 128; ++guard) {
            const auto data = *reinterpret_cast<const std::uintptr_t*>(node);
            if (data && *reinterpret_cast<const std::uintptr_t*>(data) == reinterpret_cast<std::uintptr_t>(target)) {
                detected = *reinterpret_cast<const std::int32_t*>(data + 0x08) > 0;
                inLos = *reinterpret_cast<const std::uint8_t*>(data + 0x1E) != 0;
                return Cached::Found;
            }
            node = *reinterpret_cast<const std::uintptr_t*>(node + 4);
        }
        return Cached::NotDetected;
    } catch (...) {
        return Cached::Unavailable;
    }
}

bool HasLineOfSight(TESObjectREFR* from, TESObjectREFR* to) {
    if (!from || !to) return false;
    const float d = DistanceTo(from, to);
    if (d > 1500.0f) return false;
    bool inLos = false, detected = false;
    switch (CachedDetection(from, to, inLos, detected)) {
        case Cached::Found: return inLos;
        case Cached::NotDetected: return false;
        default: return d <= 450.0f;
    }
}
bool CanHeadTrack(TESObjectREFR* from, TESObjectREFR* to) {
    if (!from || !to || from == to || !from->renderState || !to->renderState) return false;
    const auto* cell = from->parentCell;
    const auto* other = to->parentCell;
    if (!cell || !other || (cell != other && (!cell->worldSpace || cell->worldSpace != other->worldSpace))) return false;

    const float dx = to->position.x - from->position.x;
    const float dy = to->position.y - from->position.y;
    const float dz = to->position.z - from->position.z;
    const float horizontalSq = dx * dx + dy * dy;
    if (!(horizontalSq >= 100.0f && horizontalSq + dz * dz <= 550.0f * 550.0f)) return false;
    // GetHeadingAngle uses +Y as forward. Limit both yaw and pitch to about 35 degrees.
    constexpr float kCosMaxYaw = 0.819152f;
    if (!(std::cos(std::atan2(dx, dy) - from->rotZ) >= kCosMaxYaw && dz * dz <= horizontalSq * 0.49f)) return false;

    bool inLos = false, detected = false;
    // A proximity fallback is useful for perception, but cannot prove clear sight for gaze.
    return CachedDetection(from, to, inLos, detected) == Cached::Found && inLos;
}

bool Detects(TESObjectREFR* who, TESObjectREFR* target) {
    if (!who || !target) return false;
    const float d = DistanceTo(who, target);
    if (d > 650.0f) return false;
    bool inLos = false, detected = false;
    switch (CachedDetection(who, target, inLos, detected)) {
        case Cached::Found: return inLos || detected;
        case Cached::NotDetected: return false;
        default: return d <= 450.0f;
    }
}
bool InCombat(TESObjectREFR* ref) { return Eval(kEvalIsInCombat, ref, nullptr) != 0.0; }

// JIP Actor::combatTarget at +0x128 (FalloutNV 1.4.0.525).
TESObjectREFR* CombatTargetOf(TESObjectREFR* ref) {
    if (!ref) return nullptr;
    try {
        auto* target = *reinterpret_cast<TESObjectREFR**>(reinterpret_cast<std::uintptr_t>(ref) + 0x128);
        if (!target || IsBadReadPtr(target, 0x20)) return nullptr;
        return target;
    } catch (...) {
        return nullptr;
    }
}

namespace {
void AppendLiveCombatJson(std::string& j, TESObjectREFR* ref, bool isTeammate, double disposition) {
    if (!ref) return;
    const bool inCombat = InCombat(ref);
    if (inCombat) j += ",\"in_combat\":true";
    TESObjectREFR* player = Player();
    TESObjectREFR* target = CombatTargetOf(ref);
    if (target) {
        std::uint32_t targetRefId = 0;
        try {
            targetRefId = target->refID;
        } catch (...) {
            targetRefId = 0;
        }
        if (targetRefId) {
            j += ",\"combat_target_ref\":" + JsonStr(FormIdHex(targetRefId));
            if (player && target == player) {
                j += ",\"combat_target\":" + JsonStr(PlayerName());
                j += ",\"combat_target_is_player\":true";
                j += ",\"hostile\":true";
            } else {
                ActorInfo info;
                if (Describe(target, info) && !info.name.empty())
                    j += ",\"combat_target\":" + JsonStr(info.name);
                if (inCombat && !isTeammate && disposition >= 0.0 && disposition < 30.0) j += ",\"hostile\":true";
            }
        }
    } else if (inCombat && !isTeammate && disposition >= 0.0 && disposition < 30.0) {
        j += ",\"hostile\":true";
    }
}
}  // namespace

bool WeaponOut(TESObjectREFR* ref) { return Eval(kEvalIsWeaponOut, ref, nullptr) != 0.0; }
bool Sneaking(TESObjectREFR* ref) { return Eval(kEvalIsSneaking, ref, nullptr) != 0.0; }
bool Talking(TESObjectREFR* ref) { return ref && Eval(kEvalIsTalking, ref, nullptr) != 0.0; }

bool Sleeping(TESObjectREFR* ref) { return ref && Eval(kEvalGetSleeping, ref, nullptr) > 0.0; }
double SitState(TESObjectREFR* ref) {
    return ref ? Eval(kEvalGetSitting, ref, nullptr) : 0.0;
}
bool UsingFurniture(TESObjectREFR* ref) {
    return ref && (SitState(ref) != 0.0 || Sleeping(ref));
}
bool SameInteriorCell(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return false;
    try {
        TESObjectCELL* ca = a->parentCell;
        return ca && ca == b->parentCell && !ca->worldSpace;
    } catch (...) {
        return false;
    }
}
// The same interior cell, or both outdoors in the same worldspace: somewhere one can walk over to the other.
bool SamePlace(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return false;
    try {
        TESObjectCELL* ca = a->parentCell;
        TESObjectCELL* cb = b->parentCell;
        return ca && cb && (ca == cb || (ca->worldSpace && ca->worldSpace == cb->worldSpace));
    } catch (...) {
        return false;
    }
}

bool FacePointAngleDegrees(TESObjectREFR* from, float tx, float ty, float deadzoneCos, float& degOut) {
    if (!from || !std::isfinite(tx) || !std::isfinite(ty)) return false;
    try {
        const float dx = tx - from->position.x;
        const float dy = ty - from->position.y;
        if (dx * dx + dy * dy < 100.0f) return false;
        const float targetRad = std::atan2(dx, dy);
        if (!std::isfinite(targetRad) || std::cos(targetRad - from->rotZ) >= deadzoneCos) return false;
        float deg = targetRad * (180.0f / 3.14159265f);
        if (deg < 0.0f) deg += 360.0f;
        degOut = deg;
        return true;
    } catch (...) {
        return false;
    }
}

bool FaceTargetAngleDegrees(TESObjectREFR* from, TESObjectREFR* to, float deadzoneCos, float& degOut) {
    if (!from || !to || from == to || !SamePlace(from, to)) return false;
    try {
        return FacePointAngleDegrees(from, to->position.x, to->position.y, deadzoneCos, degOut);
    } catch (...) {
        return false;
    }
}

// Prevents Gamebryo's DEFAULT auto-headtracker (Actor::HandleHeadTracking 0x008A3100 -> 0x008A3ED0)
// from wrenching a talking or restrained/seated actor's head up to 120-180 degrees sideways via Havok IK.
// HighProcess vtable in FalloutNV.exe 1.4.0.525 = 0x01087864:
//   +0x268 SetDefaultHeadTrackHoldTimer (0x008D9760)
//   +0x660 ClearAllHeadTrackTargets     (0x00901310)
//   +0x678 GetActiveHeadTrackTarget     (0x009015F0)
bool ClampActorHeadTrack(TESObjectREFR* ref, bool letGo) {
    if (!ref || !IsLivingActor(ref)) return false;
    try {
        if (!ref->renderState) return false;
        const auto proc = *reinterpret_cast<const std::uintptr_t*>(reinterpret_cast<std::uintptr_t>(ref) + 0x68);
        if (!proc || IsBadReadPtr(reinterpret_cast<const void*>(proc), 0x420)) return false;
        if (*reinterpret_cast<const std::uint32_t*>(proc + 0x28) != 0) return false;
        if (*reinterpret_cast<const std::uintptr_t*>(proc) != 0x01087864u) return false;

        using GetTargetFn = TESObjectREFR* (__thiscall*)(void*);
        using ClearAllFn = void (__thiscall*)(void*);
        using SetHoldTimerFn = void (__thiscall*)(void*, float);

        auto* procPtr = reinterpret_cast<void*>(proc);
        const auto* vtable = *reinterpret_cast<const std::uintptr_t* const*>(proc);
        reinterpret_cast<SetHoldTimerFn>(vtable[0x268 / sizeof(std::uintptr_t)])(procPtr, 2.0f);

        TESObjectREFR* target =
            reinterpret_cast<GetTargetFn>(vtable[0x678 / sizeof(std::uintptr_t)])(procPtr);
        if (!target) return false;

        bool inCone = false;
        if (target != ref && SamePlace(ref, target)) {
            const float dx = target->position.x - ref->position.x;
            const float dy = target->position.y - ref->position.y;
            const float dz = target->position.z - ref->position.z;
            const float hSq = dx * dx + dy * dy;
            inCone = hSq >= 100.0f && std::cos(std::atan2(dx, dy) - ref->rotZ) >= 0.819152f &&
                     dz * dz <= hSq * 0.49f;
        }
        if (letGo || !inCone) {
            reinterpret_cast<ClearAllFn>(vtable[0x660 / sizeof(std::uintptr_t)])(procPtr);
            return true;
        }
        return false;
    } catch (...) {
        return false;
    }
}

// --- Head monitor (2026-12-07). Heads flipped upside down for a split second at every line end, and neither the log
// nor the head-track code saw it. This reads what the player sees: the "Bip01 Head" bone's world rotation relative to
// the actor's root node, plus the engine's head-track state that frame. Offsets: JIP-LN-NVSE netimmerse.h
// (NiObjectNET name 0x08, NiAVObject world rotation 0x68, NiNode children 0x9C) and GameObjects.h (renderState 0x64,
// RenderState::rootNode 0x14); HighProcess head-track slots as in ClampActorHeadTrack.
namespace {
struct HeadNodes {
    const void* root = nullptr;
    const void* head = nullptr;
};
std::map<const void*, HeadNodes> g_headNodes;

const void* FindNamedNode(const void* node, const char* name, int depth) {
    if (!node || depth > 40 || IsBadReadPtr(node, 0xAC)) return nullptr;
    const auto base = reinterpret_cast<std::uintptr_t>(node);
    const char* nm = *reinterpret_cast<const char* const*>(base + 0x08);
    if (nm && !IsBadReadPtr(nm, 12) && _stricmp(nm, name) == 0) return node;
    const auto* vt = *reinterpret_cast<const std::uintptr_t* const*>(node);
    if (!vt || IsBadReadPtr(vt, 0x10)) return nullptr;
    using GetNiNodeFn = void* (__thiscall*)(const void*);
    if (!reinterpret_cast<GetNiNodeFn>(vt[0x0C / sizeof(std::uintptr_t)])(node)) return nullptr;  // not a NiNode
    const auto* kids = *reinterpret_cast<const void* const* const*>(base + 0xA0);
    const std::uint16_t count = *reinterpret_cast<const std::uint16_t*>(base + 0xA6);
    if (!kids || count == 0 || count > 256 || IsBadReadPtr(kids, count * sizeof(void*))) return nullptr;
    for (std::uint16_t i = 0; i < count; ++i)
        if (const void* hit = FindNamedNode(kids[i], name, depth + 1)) return hit;
    return nullptr;
}
}  // namespace

bool ProbeHead(TESObjectREFR* ref, HeadProbe& out) {
    out = HeadProbe{};
    if (!ref || !IsLivingActor(ref)) return false;
    try {
        const auto* rs = reinterpret_cast<const std::uint8_t*>(ref->renderState);
        if (!rs || IsBadReadPtr(rs, 0x18)) return false;
        const void* root = *reinterpret_cast<const void* const*>(rs + 0x14);
        if (!root || IsBadReadPtr(root, 0xAC)) return false;
        HeadNodes& cache = g_headNodes[ref];
        if (cache.root != root || !cache.head) {
            cache.root = root;
            cache.head = FindNamedNode(root, "Bip01 Head", 0);
        }
        if (!cache.head || IsBadReadPtr(cache.head, 0x9C)) return false;
        const float* rootRot = reinterpret_cast<const float*>(reinterpret_cast<std::uintptr_t>(root) + 0x68);
        const float* headRot = reinterpret_cast<const float*>(reinterpret_cast<std::uintptr_t>(cache.head) + 0x68);
        for (int i = 0; i < 3; ++i)
            for (int j = 0; j < 3; ++j)
                out.rel[i * 3 + j] = rootRot[0 * 3 + i] * headRot[0 * 3 + j] + rootRot[1 * 3 + i] * headRot[1 * 3 + j] +
                                     rootRot[2 * 3 + i] * headRot[2 * 3 + j];
        const auto actor = reinterpret_cast<std::uintptr_t>(ref);
        out.actor15c = *reinterpret_cast<const std::uint8_t*>(actor + 0x15C);
        out.actor15d = *reinterpret_cast<const std::uint8_t*>(actor + 0x15D);
        const auto proc = *reinterpret_cast<const std::uintptr_t*>(actor + 0x68);
        if (proc && !IsBadReadPtr(reinterpret_cast<const void*>(proc), 0x424) &&
            *reinterpret_cast<const std::uint32_t*>(proc + 0x28) == 0 && *reinterpret_cast<const std::uintptr_t*>(proc) == 0x01087864u) {
            for (int slot = 0; slot < 6; ++slot)
                if (*reinterpret_cast<const std::uint8_t*>(proc + 0x410 + slot)) out.slots |= static_cast<std::uint8_t>(1u << slot);
            const auto* active = *reinterpret_cast<const TESForm* const*>(proc + 0x41C);
            if (active && !IsBadReadPtr(active, 0x10)) out.target = active->refID;
        }
        const auto rag = *reinterpret_cast<const std::uintptr_t*>(actor + 0xAC);
        if (rag && !IsBadReadPtr(reinterpret_cast<const void*>(rag), 0x184)) {
            out.ragdoll = true;
            out.ragB1 = *reinterpret_cast<const std::uint8_t*>(rag + 0xB1);
            out.ragB2 = *reinterpret_cast<const std::uint8_t*>(rag + 0xB2);
            out.ragB3 = *reinterpret_cast<const std::uint8_t*>(rag + 0xB3);
            out.rag43 = *reinterpret_cast<const std::uint8_t*>(rag + 0x43);
            for (int i = 0; i < 4; ++i) {
                out.ragQ120[i] = *reinterpret_cast<const float*>(rag + 0x120 + 4 * i);
                out.ragQ170[i] = *reinterpret_cast<const float*>(rag + 0x170 + 4 * i);
            }
        }
        out.talking = Talking(ref);
        out.ok = true;
        return true;
    } catch (...) {
        return false;
    }
}

// A loaded actor by reference ID, straight from the form table: cheap enough for every frame (NearbyActors reads a
// whole cell). Null for the player, for anything that is not an actor, and for an actor whose 3D is not loaded.
TESObjectREFR* LoadedActorRef(std::uint32_t refId) {
    if (!refId || refId == 0x14) return nullptr;
    try {
        TESForm* form = LookupForm(refId);
        if (!form || (form->typeID != kFormType_ACHR && form->typeID != kFormType_ACRE)) return nullptr;
        auto* ref = static_cast<TESObjectREFR*>(form);
        return ref->parentCell && ref->renderState ? ref : nullptr;
    } catch (...) {
        return nullptr;
    }
}

// --- Hearing (2026-12-07, the user: "if I can't hear it, it shouldn't play" and "walls and floors must be considered").
// Another cell (through a door) is never heard. Right next to each other, talk carries through a door or thin wall.
// Indoors a wall or floor is a missing line of sight, checked both ways. Outdoors (no raycasts: they crashed in the
// terrain code) someone mostly above or below the player, more than a storey away, has a floor between them.
constexpr float kThroughWallUnits = 250.0f;
constexpr float kStoryUnits = 200.0f;

const char* HearingText(Hearing h) {
    switch (h) {
        case Hearing::Heard: return "heard";
        case Hearing::TooFar: return "too far";
        case Hearing::Blocked: return "behind a wall or floor";
        case Hearing::SceneUnavailable: return "scene ended or changed";
        default: return "in another place";
    }
}

bool FloorBetween(float dx, float dy, float dz) {
    const float up = std::fabs(dz);
    const float across = std::sqrt(dx * dx + dy * dy);
    return up > kStoryUnits && across < 2.0f * up;  // a ramp or slope (mostly across) stays open
}

// Facing the other: within 60 degrees of straight ahead (GetHeadingAngle's +Y forward, as in CanHeadTrack).
bool Faces(TESObjectREFR* from, TESObjectREFR* to) {
    const float dx = to->position.x - from->position.x, dy = to->position.y - from->position.y;
    return std::cos(std::atan2(dx, dy) - from->rotZ) >= 0.5f;
}

Hearing PlayerHears(TESObjectREFR* who, float range) {
    TESObjectREFR* player = Player();
    if (!who || !player) return Hearing::OtherPlace;
    try {
        TESObjectCELL* cw = who->parentCell;
        TESObjectCELL* cp = player->parentCell;
        if (!cw || !cp) return Hearing::OtherPlace;
        if (cw != cp && (!cw->worldSpace || !cp->worldSpace || cw->worldSpace != cp->worldSpace)) return Hearing::OtherPlace;
        const float d = DistanceTo(who, player);
        if (d > range) return Hearing::TooFar;
        if (d <= kThroughWallUnits) return Hearing::Heard;
        const bool floor = FloorBetween(who->position.x - player->position.x, who->position.y - player->position.y,
                                        who->position.z - player->position.z);
        if (SameInteriorCell(who, player)) {
            // The engine's own cached line of sight (DetectionData::inLOS, a memory read), either way round. It is
            // kept only within the looker's view: someone with their back turned reads "no line of sight" with nothing
            // in between (Vikki and Vance 2026-12-07: everyone on the open casino floor was "behind a wall or floor").
            // So a missing line of sight is a wall only when the looker faces the other; otherwise the floor rule.
            bool inLos = false, detected = false;
            const Cached fromThem = CachedDetection(who, player, inLos, detected);
            if (fromThem == Cached::Found && inLos) return Hearing::Heard;
            const bool wallFromThem = fromThem == Cached::Found && Faces(who, player);
            const Cached fromPlayer = CachedDetection(player, who, inLos, detected);
            if (fromPlayer == Cached::Found && inLos) return Hearing::Heard;
            if (wallFromThem || (fromPlayer == Cached::Found && Faces(player, who))) return Hearing::Blocked;
        }
        return floor ? Hearing::Blocked : Hearing::Heard;
    } catch (...) {
        return Hearing::OtherPlace;
    }
}
double GameHour() { return Eval(kEvalGetCurrentTime, Player(), nullptr); }

std::string GameTimeText() {
    double h = GameHour();
    if (h <= 0.0 || h >= 24.0) return "";
    int hour = static_cast<int>(h);
    int minute = static_cast<int>((h - hour) * 60.0);
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%02d:%02d", hour, minute);
    return buf;
}

const void* PlayerCellPtr() {
    TESObjectREFR* p = Player();
    try {
        return p ? p->parentCell : nullptr;
    } catch (...) {
        return nullptr;
    }
}

// The player's place: the interior cell they are in, or the worldspace of the open world. Walking across the open world
// keeps the place; a door, or another worldspace, changes it. Null while a cell loads.
const void* PlayerPlacePtr() {
    TESObjectREFR* p = Player();
    try {
        TESObjectCELL* cell = p ? p->parentCell : nullptr;
        if (!cell) return nullptr;
        if (cell->worldSpace) return cell->worldSpace;
        return cell;
    } catch (...) {
        return nullptr;
    }
}

std::string RefKind(TESObjectREFR* ref, std::string& displayName) {
    displayName.clear();
    if (!ref) return "";
    TESForm* base = nullptr;
    UInt8 refType = 0;
    try {
        base = ref->baseForm;
        refType = ref->typeID;
    } catch (...) {
        return "";
    }
    if (!base) return "";
    displayName = FullName(base);
    UInt8 t = 0;
    try {
        t = base->typeID;
    } catch (...) {
        return "";
    }
    if (refType == kFormType_ACHR || refType == kFormType_ACRE) return IsLivingActor(ref) ? "actor" : "corpse";
    if (t == kFormType_Container) return "container";
    if (t == kFormType_Door) return "door";
    if (t == kFormType_Book) return "book";
    if (t == kFormType_Note) return "note";
    if (t == kFormType_Weapon || t == kFormType_Armor || t == kFormType_Clothing || t == kFormType_Misc ||
        t == kFormType_Ammo || t == kFormType_AlchemyItem || t == kFormType_Key || t == kFormType_Ingredient)
        return "item";
    if (t == kFormType_Terminal) return "terminal";
    if (t == kFormType_Activator) return "activator";
    if (t == kFormType_Furniture) return "furniture";
    if (t == kFormType_Projectile) return "projectile";
    if (t == kFormType_Light) return "light";
    if (t == kFormType_Static || t == kFormType_MoveableStatic) return "structure";
    return "";
}

std::vector<QuestStage> RunningQuestStages() {
    std::vector<QuestStage> out;
    TESObjectREFR* player = Player();
    std::vector<TESQuest*> quests;
    try {
        DataHandler* dh = *reinterpret_cast<DataHandler**>(kDataHandlerPtr);
        if (!dh || !player) return out;
        for (auto it = dh->questList.Begin(); it; ++it) {
            TESQuest* q = it.Get();
            if (q && (q->questFlags & TESQuest::kFlag_IsRunning) != 0) quests.push_back(q);
        }
    } catch (...) {
        return out;
    }
    for (TESQuest* q : quests) {
        QuestStage s;
        s.quest = q;
        s.stage = static_cast<int>(Eval(kEvalGetStage, player, q));
        try {
            s.name = SafeString(q->fullName.name.m_data);
        } catch (...) {
        }
        out.push_back(s);
    }
    return out;
}

float* FindGlobalValue(const char* editorName, std::uint32_t* formId) {
    try {
        DataHandler* dh = *reinterpret_cast<DataHandler**>(kDataHandlerPtr);
        if (!dh) return nullptr;
        for (auto it = dh->globalList.Begin(); it; ++it) {
            TESGlobal* g = it.Get();
            if (g && g->name.m_data && _stricmp(g->name.m_data, editorName) == 0) {
                if (formId) *formId = g->refID;
                return &g->data;
            }
        }
    } catch (...) {
    }
    return nullptr;
}

void CutVanillaDialogue(std::uint32_t refId) {
    if (!refId) return;
    TESForm* form = nullptr;
    try {
        form = LookupForm(refId);
    } catch (...) {
        return;
    }
    if (!form || IsBadReadPtr(form, sizeof(TESForm))) return;
    if (IsBadReadPtr(form, sizeof(void*))) return;
    auto* table = *reinterpret_cast<std::uintptr_t**>(form);
    constexpr std::size_t kStopDialogueSlot = 0x288 / sizeof(std::uintptr_t);
    if (!table || IsBadReadPtr(table + kStopDialogueSlot, sizeof(std::uintptr_t))) return;
    using StopFn = void(__thiscall*)(TESForm*);
    auto stop = reinterpret_cast<StopFn>(table[kStopDialogueSlot]);
    if (!stop || IsBadCodePtr(reinterpret_cast<FARPROC>(stop))) return;
    try {
        stop(form);
        Log("Stopped vanilla dialogue ref=%08X", refId);
    } catch (...) {
        Log("StopDialogue faulted ref=%08X", refId);
    }
}

namespace {
TESForm* ConversationTravelForm(std::uint32_t localId) {
    std::uint32_t slotId = 0;
    if (!FindGlobalValue("SentSlot", &slotId) || (slotId & 0x00FFFFFFu) != 0x800) return nullptr;
    const std::uint32_t id = (slotId & 0xFF000000u) | localId;
    return LookupForm(id);
}
}  // namespace

TESObjectREFR* ConversationTravelMarker(std::uint32_t* markerId) {
    TESForm* form = ConversationTravelForm(0x831);
    if (!form || form->typeID != kFormType_TESObjectREFR) return nullptr;
    if (markerId) *markerId = form->refID;
    return static_cast<TESObjectREFR*>(form);
}

std::uint32_t ConversationTravelPackageId() {
    return ConversationTravelPackageId(0);
}

std::uint32_t ConversationTravelPackageId(int walkerIndex) {
    static std::uint32_t pool[4] = {};
    static int count = -1;
    if (count < 0) {
        count = 0;
        TESForm* src = ConversationTravelForm(0x832);
        if (src) {
            pool[count++] = src->refID;
            using CreateFn = TESForm* (*)(UInt8);
            using CopyFn = void (__thiscall*)(TESForm*, const TESForm*);
            using AddFn = UInt32 (__thiscall*)(void*, TESForm*);
            auto create = reinterpret_cast<CreateFn>(0x00465110);          // CreateFormInstance, NV 1.4.0.525
            auto add = reinterpret_cast<AddFn>(0x004603B0);                // DataHandler::AddForm
            void** handler = *reinterpret_cast<void***>(0x011C3F2C);
            void** vtbl = *reinterpret_cast<void***>(src);
            for (int i = 1; i < 4 && handler && vtbl; ++i) {
                TESForm* clone = nullptr;
                try {
                    clone = create(src->typeID);
                    if (!clone) break;
                    reinterpret_cast<CopyFn>(vtbl[66])(clone, src);
                    add(handler, clone);
                } catch (...) {
                    clone = nullptr;
                }
                if (!clone || !clone->refID || clone->refID == src->refID) break;
                pool[count++] = clone->refID;
            }
        }
    }
    if (walkerIndex < 0 || walkerIndex >= count) return 0;
    return pool[walkerIndex];
}

bool PlaceReferenceAt(TESObjectREFR* ref, TESObjectREFR* target) {
    if (!ref || !target) return false;
    try {
        TESObjectCELL* cell = target->parentCell;
        if (!cell) return false;
        const float x = target->position.x;
        const float y = target->position.y;
        const float z = target->position.z;
        if (!std::isfinite(x) || !std::isfinite(y) || !std::isfinite(z)) return false;
        ref->position.x = x;
        ref->position.y = y;
        ref->position.z = z;
        using SetParentCellFn = void(__thiscall*)(TESObjectREFR*, TESObjectCELL*);
        reinterpret_cast<SetParentCellFn>(0x00575BB0)(ref, cell);
        return ref->parentCell == cell && ref->position.x == x && ref->position.y == y && ref->position.z == z;
    } catch (...) {
        return false;
    }
}

bool ConversationTravelActive(TESObjectREFR* actor, std::uint32_t packageId) {
    if (!actor || !packageId) return false;
    TESForm* package = LookupForm(packageId);
    constexpr std::uintptr_t kEvalGetIsCurrentPackage = 0x005A1C90;
    return package && Eval(kEvalGetIsCurrentPackage, actor, package) > 0.5;
}

bool ConversationTravelActive(TESObjectREFR* actor) {
    return ConversationTravelActive(actor, ConversationTravelPackageId(0));
}

bool ConversationSight(TESObjectREFR* a, TESObjectREFR* b) {
    bool inLos = false, detected = false;
    if (!SamePlace(a, b)) return false;
    if (CachedDetection(a, b, inLos, detected) == Cached::Found && inLos) return true;
    return CachedDetection(b, a, inLos, detected) == Cached::Found && inLos;
}

// Listen requests offer only people the player can hear (2026-12-07): a passing remark never goes to someone
// across town or behind a wall, where the line would be dropped and nothing would play.
namespace {
constexpr std::size_t kCellObjectScanCap = 2048;
constexpr std::size_t kCellObjectEmitCap = 24;

std::string ObjectEntityJson(TESObjectREFR* ref, TESObjectREFR* player, float radius) {
    if (!ref || !player || ref == player) return "";
    UInt8 refType = 0;
    try {
        refType = ref->typeID;
    } catch (...) {
        return "";
    }
    if (refType == kFormType_ACHR || refType == kFormType_ACRE) return "";
    std::string displayName;
    const std::string kind = RefKind(ref, displayName);
    if (kind.empty() || kind == "actor" || kind == "corpse") return "";
    if (displayName.empty()) displayName = kind;
    const float dist = DistanceTo(ref, player);
    if (!std::isfinite(dist) || dist > radius) return "";
    std::uint32_t baseId = 0;
    try {
        if (ref->baseForm) baseId = ref->baseForm->refID;
    } catch (...) {
    }
    std::string j = "{\"id\":" + JsonStr(FormIdHex(baseId)) + ",\"refId\":" + JsonStr(FormIdHex(ref->refID)) +
                    ",\"name\":" + JsonStr(displayName) + ",\"type\":" + JsonStr(kind) +
                    ",\"kind\":" + JsonStr(kind) + ",\"entityType\":" + JsonStr(kind) +
                    ",\"distance\":" + Num(dist);
    try {
        j += ",\"position\":{\"x\":" + Num(ref->position.x) + ",\"y\":" + Num(ref->position.y) +
             ",\"z\":" + Num(ref->position.z) + "}";
    } catch (...) {
    }
    return j + "}";
}

void AppendCellObjects(std::string& j, bool& first, float radius) {
    TESObjectREFR* player = Player();
    if (!player) return;
    TESObjectCELL* cell = nullptr;
    try {
        cell = player->parentCell;
    } catch (...) {
        return;
    }
    if (!cell) return;
    std::set<std::uint32_t> seen;
    std::size_t scanned = 0;
    std::size_t kept = 0;
    try {
        for (auto it = cell->objectList.Begin(); it && scanned < kCellObjectScanCap && kept < kCellObjectEmitCap; ++it, ++scanned) {
            TESObjectREFR* ref = it.Get();
            if (!ref) continue;
            std::uint32_t rid = 0;
            try {
                rid = ref->refID;
            } catch (...) {
                continue;
            }
            if (!rid || !seen.insert(rid).second) continue;
            const std::string obj = ObjectEntityJson(ref, player, radius);
            if (obj.empty()) continue;
            if (!first) j += ",";
            first = false;
            j += obj;
            ++kept;
        }
    } catch (...) {
    }
}
}  // namespace

std::string CellObjectsJson(float radius) {
    std::string j = "[";
    bool first = true;
    AppendCellObjects(j, first, radius);
    return j + "]";
}

std::string HeardNearbyJson(float range) {
    // Living people the player can hear, plus nearby corpses so listen/radiant/bark
    // combat grounding can name fallen allies (NearbyActors skips the dead).
    std::string j = "[";
    bool first = true;
    for (const ActorInfo& a : NearbyActors(range, 24)) {
        if (!a.ref || PlayerHears(a.ref, range) != Hearing::Heard) continue;
        if (!first) j += ",";
        first = false;
        j += ActorJson(a, true);
    }
    for (const ActorInfo& c : NearbyCorpses(range, 8)) {
        if (!first) j += ",";
        first = false;
        j += ActorJson(c, true);
    }
    return j + "]";
}

std::string NearbyJson(float radius) {
    std::string j = "[";
    bool first = true;
    for (const ActorInfo& a : NearbyActors(radius, 24)) {
        if (a.dead) continue;  // corpses are appended separately (FO3 NearbyJson parity)
        if (!first) j += ",";
        first = false;
        j += ActorJson(a, true);
    }
    for (const ActorInfo& c : NearbyCorpses(radius, 8)) {
        if (!first) j += ",";
        first = false;
        j += ActorJson(c, true);
    }
    AppendCellObjects(j, first, radius);
    return j + "]";
}

}  // namespace fnvai
