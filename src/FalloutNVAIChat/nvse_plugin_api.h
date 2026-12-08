#pragma once
// Minimal xNVSE plugin ABI used by FalloutNVAIChat (no JIP/xNVSE SDK headers).

#include <cstdint>

using UInt32 = std::uint32_t;
using PluginHandle = UInt32;

enum { kPluginHandle_Invalid = 0xFFFFFFFF };
enum {
    kInterface_Serialization = 0,
    kInterface_Console = 1,
    kInterface_Messaging = 2,
};

struct NVSEInterface {
    UInt32 nvseVersion;
    UInt32 runtimeVersion;
    UInt32 editorVersion;
    UInt32 isEditor;
    bool (*RegisterCommand)(void* info);
    void (*SetOpcodeBase)(UInt32 opcode);
    void* (*QueryInterface)(UInt32 id);
    PluginHandle (*GetPluginHandle)(void);
};

struct NVSESerializationInterface {
    enum { kVersion = 1 };
    using EventCallback = void (*)(void* reserved);
    UInt32 version;
    void (*SetSaveCallback)(PluginHandle plugin, EventCallback callback);
    void (*SetLoadCallback)(PluginHandle plugin, EventCallback callback);
    void (*SetNewGameCallback)(PluginHandle plugin, EventCallback callback);
    bool (*WriteRecord)(UInt32 type, UInt32 version, const void* buf, UInt32 length);
    bool (*OpenRecord)(UInt32 type, UInt32 version);
    bool (*WriteRecordData)(const void* buf, UInt32 length);
    bool (*GetNextRecordInfo)(UInt32* type, UInt32* version, UInt32* length);
    UInt32 (*ReadRecordData)(void* buf, UInt32 length);
    bool (*ResolveRefID)(UInt32 refID, UInt32* outRefID);
};

struct NVSEMessagingInterface {
    struct Message {
        const char* sender;
        UInt32 type;
        UInt32 dataLen;
        void* data;
    };
    enum {
        kMessage_PostLoad = 0,
        kMessage_ExitGame,
        kMessage_ExitToMainMenu,
        kMessage_LoadGame,
        kMessage_SaveGame,
        kMessage_ScriptPrecompile,
        kMessage_PreLoadGame,
        kMessage_ExitGame_Console,
        kMessage_PostLoadGame,
        kMessage_PostPostLoad,
        kMessage_RuntimeScriptError,
        kMessage_DeleteGame,
        kMessage_RenameGame,
        kMessage_RenameNewGame,
        kMessage_NewGame,
        kMessage_DeleteGameName,
        kMessage_RenameGameName,
        kMessage_RenameNewGameName,
        kMessage_DeferredInit,
        kMessage_ClearScriptDataCache,
        kMessage_MainGameLoop,
    };
    using EventCallback = void (*)(Message* msg);
    UInt32 version;
    bool (*RegisterListener)(PluginHandle listener, const char* sender, EventCallback handler);
    bool (*Dispatch)(PluginHandle sender, UInt32 messageType, void* data, UInt32 dataLen, const char* receiver);
};

struct PluginInfo {
    enum { kInfoVersion = 1 };
    UInt32 infoVersion;
    const char* name;
    UInt32 version;
};
