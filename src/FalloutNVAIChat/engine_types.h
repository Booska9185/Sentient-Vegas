#pragma once
// Field layouts for FalloutNV.exe 1.4.0.525 used by FalloutNVAIChat.
// Public xNVSE plugin ABI + engine offsets only. No JIP LN or Johnny Guitar headers or APIs.

#include <cstddef>
#include <cstdint>
#include <cstring>

using UInt8 = std::uint8_t;
using UInt16 = std::uint16_t;
using UInt32 = std::uint32_t;
using SInt8 = std::int8_t;
using SInt32 = std::int32_t;

enum FormType : UInt8 {
    kFormType_TESGlobal = 0x06,
    kFormType_TESFaction = 0x08,
    kFormType_TESClass = 0x07,
    kFormType_TESRace = 0x0C,
    kFormType_BGSTerminal = 0x17,
    kFormType_TESObjectARMO = 0x18,
    kFormType_TESObjectBOOK = 0x19,
    kFormType_TESObjectCLOT = 0x1A,
    kFormType_TESObjectCONT = 0x1B,
    kFormType_TESObjectDOOR = 0x1C,
    kFormType_IngredientItem = 0x1D,
    kFormType_TESObjectMISC = 0x1F,
    kFormType_TESObjectWEAP = 0x28,
    kFormType_TESAmmo = 0x29,
    kFormType_TESNPC = 0x2A,
    kFormType_TESCreature = 0x2B,
    kFormType_TESKey = 0x2E,
    kFormType_AlchemyItem = 0x2F,
    kFormType_BGSNote = 0x31,
    kFormType_TESWeather = 0x35,
    kFormType_TESObjectCELL = 0x39,
    kFormType_TESObjectREFR = 0x3A,
    kFormType_Character = 0x3B,
    kFormType_Creature = 0x3C,
    kFormType_TESWorldSpace = 0x41,
    kFormType_TESQuest = 0x47,
};

constexpr UInt8 kFormType_Weapon = kFormType_TESObjectWEAP;
constexpr UInt8 kFormType_Armor = kFormType_TESObjectARMO;
constexpr UInt8 kFormType_Clothing = kFormType_TESObjectCLOT;
constexpr UInt8 kFormType_Misc = kFormType_TESObjectMISC;
constexpr UInt8 kFormType_Book = kFormType_TESObjectBOOK;
constexpr UInt8 kFormType_Ammo = kFormType_TESAmmo;
constexpr UInt8 kFormType_Key = kFormType_TESKey;
constexpr UInt8 kFormType_Note = kFormType_BGSNote;
constexpr UInt8 kFormType_Ingredient = kFormType_IngredientItem;
constexpr UInt8 kFormType_NPC = kFormType_TESNPC;
constexpr UInt8 kFormType_ACHR = kFormType_Character;
constexpr UInt8 kFormType_ACRE = kFormType_Creature;
constexpr UInt8 kFormType_Faction = kFormType_TESFaction;
constexpr UInt8 kFormType_Weather = kFormType_TESWeather;
constexpr UInt8 kFormType_Container = kFormType_TESObjectCONT;
constexpr UInt8 kFormType_Door = kFormType_TESObjectDOOR;
constexpr UInt8 kFormType_Terminal = kFormType_BGSTerminal;
constexpr UInt8 kFormType_Activator = 0x15;
constexpr UInt8 kFormType_Furniture = 0x23;
constexpr UInt8 kFormType_Light = 0x1E;
constexpr UInt8 kFormType_Static = 0x20;
constexpr UInt8 kFormType_MoveableStatic = 0x21;
constexpr UInt8 kFormType_Projectile = 0x33;

enum ExtraType : UInt8 {
    kExtraData_ContainerChanges = 0x15,
    kExtraData_Worn = 0x16,
    kExtraData_WornLeft = 0x17,
    kExtraData_FactionChanges = 0x5E,
};

enum MenuType : UInt32 {
    kMenuType_Loading = 0x3EF,
    kMenuType_Container = 0x3F0,
    kMenuType_Dialog = 0x3F1,  // 1009: tools/JIP-LN-NVSE-src/nvse/GameUI.h:1015 `class DialogMenu : public Menu // 1009`
    kMenuType_Start = 0x3F5,
    kMenuType_Book = 0x402,
    kMenuType_Barter = 0x41D,
    kMenuType_SPECIALBook = 0x422,
};

struct NiPoint3 {
    float x, y, z;
};

struct String {
    char* m_data;
    UInt16 m_dataLen;
    UInt16 m_bufLen;
};

template <typename T>
struct TList {
    struct Node {
        T* data;
        Node* next;
    };
    Node m_listHead;
    struct Iter {
        const Node* n = nullptr;
        explicit operator bool() const { return n && n->data; }
        T* Get() const { return n ? n->data : nullptr; }
        Iter& operator++() {
            if (n) n = n->next;
            return *this;
        }
    };
    Iter Begin() const { return Iter{&m_listHead}; }
};

struct TESForm {
    void* vtbl;
    UInt8 typeID;
    UInt8 pad005[3];
    UInt32 flags;
    UInt32 refID;
    TList<void> mods;
};

struct TESFullName {
    void* vtbl;
    String name;
};

struct TESFaction : TESForm {
    enum { kFlag_HiddenFromPC = 1 };
    struct Rank {
        String name;
        String femaleName;
        char pad10[0x0C];
    };
    TESFullName fullName;
    char pad024[0x34 - 0x24];
    UInt32 factionFlags;
    void* reputation;
    TList<Rank> ranks;
};

struct FactionListData {
    TESFaction* faction;
    SInt8 rank;
    UInt8 pad[3];
};

struct TESContainer {
    void* vtbl;
    struct FormCount {
        SInt32 count;
        TESForm* form;
        void* extra;
    };
    TList<FormCount> formCountList;
};

struct TESActorBaseData {
    enum { kFlags_Female = 1 };
    void* vtbl;
    UInt32 flags;
    char pad08[0x20 - 0x08];
    TESForm* voiceType;
    char pad24[0x2C - 0x24];
    TList<FactionListData> factionList;
};

struct TESActorBase : TESForm {
    char pad018[0x30 - 0x18];
    TESActorBaseData baseData;
    TESContainer container;
    char pad070[0x10C - 0x70];
};

struct TESNPC : TESActorBase {
    void* raceFormVtbl;
    TESForm* race;
    char pad114[0x130 - 0x114];
    TESForm* classID;
};

struct TESCreature : TESActorBase {
    char pad10C[0x128 - 0x10C];
    TESCreature* creatureTemplate;  // FOSE/NVSE: templated CREA voice often lives here
};
static_assert(offsetof(TESCreature, creatureTemplate) == 0x128, "TESCreature.creatureTemplate");

struct TESObjectARMO : TESForm {
    char pad018[0x70 - 0x18];
    void* bipedVtbl;
    UInt32 partMask;
};

struct TESObjectCLOT : TESForm {
    char pad018[0x68 - 0x18];
    void* bipedVtbl;
    UInt32 partMask;
};

enum BipedSlot : UInt32 {
    eSlot_Head = 1u << 0,
    eSlot_Hair = 1u << 1,
    eSlot_UpperBody = 1u << 2,
    eSlot_LeftHand = 1u << 3,
    eSlot_RightHand = 1u << 4,
    eSlot_PipBoy = 1u << 6,
    eSlot_Headband = 1u << 9,
    eSlot_Hat = 1u << 10,
    eSlot_Eyeglasses = 1u << 11,
    eSlot_Mask = 1u << 14,
};

struct TESBipedModelForm {
    enum {
        eSlot_Head = ::eSlot_Head,
        eSlot_Hair = ::eSlot_Hair,
        eSlot_UpperBody = ::eSlot_UpperBody,
        eSlot_LeftHand = ::eSlot_LeftHand,
        eSlot_RightHand = ::eSlot_RightHand,
        eSlot_PipBoy = ::eSlot_PipBoy,
        eSlot_Headband = ::eSlot_Headband,
        eSlot_Hat = ::eSlot_Hat,
        eSlot_Eyeglasses = ::eSlot_Eyeglasses,
        eSlot_Mask = ::eSlot_Mask,
    };
};

struct BSExtraData {
    void* vtbl;
    UInt8 type;
    UInt8 pad[3];
    BSExtraData* next;
};

struct ExtraDataList {
    void* vtbl;
    BSExtraData* m_data;
    UInt8 bits[0x18];
};

struct ExtraContainerChanges : BSExtraData {
    struct EntryData {
        TList<ExtraDataList>* extendData;
        SInt32 countDelta;
        TESForm* type;
    };
    struct Data {
        TList<EntryData>* objList;
        void* owner;
    };
    Data* data;
};

struct ExtraFactionChanges : BSExtraData {
    TList<FactionListData>* data;
};

struct TESObjectREFR;

struct TESObjectCELL : TESForm {
    TESFullName fullName;
    char pad024[0xAC - 0x24];
    TList<TESObjectREFR> objectList;
    char padObjectList[0xC0 - 0xAC - sizeof(TList<TESObjectREFR>)];
    TESForm* worldSpace;
};

struct TESObjectREFR : TESForm {
    char pad018[0x20 - 0x18];
    TESForm* baseForm;
    float rotX, rotY, rotZ;
    NiPoint3 position;
    float scale;
    TESObjectCELL* parentCell;
    ExtraDataList extraDataList;
    void* renderState;
};

struct MobileObject : TESObjectREFR {
    void* baseProcess;  // HighProcess* when the actor is loaded
};

struct PlayerCharacter : TESObjectREFR {
    char pad068[0x5E4 - 0x68];
    TESForm* note;
};

struct InterfaceManager {
    char pad000[0x0C];
    UInt32 currentMode;  // 1 = GameMode; FUN_007023a0 returns currentMode != 1
    char pad010[0xFC - 0x10];
    TESObjectREFR* crosshairRef;
};

struct TESGlobal : TESForm {
    String name;
    UInt8 type;
    UInt8 pad21[3];
    float data;
};

struct TESQuest : TESForm {
    enum { kFlag_IsRunning = 1 };
    char pad018[0x30 - 0x18];
    TESFullName fullName;
    UInt8 questFlags;
};

struct DataHandler {
    char pad000[0xE8];
    TList<TESGlobal> globalList;
    char padF0[0x118 - 0xF0];
    TList<TESQuest> questList;
};

using BGSVoiceType = TESForm;
using BGSNote = TESForm;

static_assert(sizeof(TESForm) == 0x18, "TESForm");
static_assert(sizeof(TESObjectREFR) == 0x68, "TESObjectREFR");
static_assert(offsetof(MobileObject, baseProcess) == 0x68, "baseProcess");
static_assert(offsetof(TESObjectREFR, baseForm) == 0x20, "baseForm");
static_assert(offsetof(TESObjectREFR, position) == 0x30, "position");
static_assert(offsetof(TESObjectREFR, parentCell) == 0x40, "parentCell");
static_assert(offsetof(TESActorBase, baseData) == 0x30, "baseData");
static_assert(sizeof(TESActorBase) == 0x10C, "TESActorBase");
static_assert(offsetof(TESNPC, race) == 0x110, "TESNPC.race");
static_assert(offsetof(TESNPC, classID) == 0x130, "TESNPC.classID");
static_assert(offsetof(TESObjectARMO, partMask) == 0x74, "ARMO.partMask");
static_assert(offsetof(TESObjectCLOT, partMask) == 0x6C, "CLOT.partMask");
static_assert(offsetof(TESObjectCELL, objectList) == 0xAC, "CELL.objectList");
static_assert(offsetof(TESObjectCELL, worldSpace) == 0xC0, "CELL.worldSpace");
static_assert(offsetof(InterfaceManager, currentMode) == 0x0C, "currentMode");
static_assert(offsetof(InterfaceManager, crosshairRef) == 0xFC, "crosshair");
static_assert(offsetof(DataHandler, globalList) == 0xE8, "globalList");
static_assert(offsetof(DataHandler, questList) == 0x118, "questList");
static_assert(offsetof(PlayerCharacter, note) == 0x5E4, "player note");
static_assert(offsetof(TESQuest, questFlags) == 0x3C, "quest flags");
static_assert(offsetof(TESGlobal, data) == 0x24, "global data");
