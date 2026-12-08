#pragma once
// FalloutNVAIChat - shared declarations. FalloutNV.exe 1.4.0.525 (xNVSE runtime 0x040020D0) only.
// Engine addresses: decompiled/plugin_address_map.csv. Byte-verify before patching.

#include <windows.h>
#include <cstdint>
#include <string>

namespace fnvai {

constexpr std::uint32_t kRuntime140525 = 0x040020D0;

namespace addr {
constexpr std::uintptr_t kPlayerPtr = 0x011DEA3C;           // PlayerCharacter**
constexpr std::uintptr_t kInterfaceManagerPtr = 0x011D8A80; // InterfaceManager**
constexpr std::uintptr_t kQueueUIMessage = 0x007052F0;  // vault-boy HUD; not used for dialogue subtitles
constexpr std::uintptr_t kHUDMainMenuPtr = 0x011D96C0;  // HUDMainMenu**; JIP GameUI.h Get()
constexpr std::uintptr_t kTileSetFloatValue = 0x00A012D0;  // Tile::SetFloatValue(id, num, propagate)
constexpr std::uintptr_t kTileSetStringValue = 0x00A01350; // Tile::SetStringValue(id, str, propagate)
constexpr std::uint32_t kTileValueVisible = 0x0FA3;
constexpr std::uint32_t kTileValueAlpha = 0x0FA9;
constexpr std::uint32_t kTileValueString = 0x0FC4;
// AI indicator tiles (2026-12-07). Trait ids from the engine's trait table (decompiled/native-all
// 009ff970: "x" 0xfa1 ... "systemcolor" 0xff4), identical to Fallout 3's.
constexpr std::uintptr_t kMenuAddTileFromTemplate = 0x00A1DDB0; // Tile* Menu::AddTileFromTemplate(Tile* dest, const char*, UInt32) (JIP GameUI.h)
constexpr std::uintptr_t kTileGetFloatValue = 0x00A011B0;       // float Tile::GetValueFloat(UInt32 id) (JIP ADDR_TileGetFloat)
constexpr std::uint32_t kTileValueX = 0x0FA1;
constexpr std::uint32_t kTileValueY = 0x0FA2;
constexpr std::uint32_t kTileValueHeight = 0x0FB0;
constexpr std::uint32_t kTileValueWidth = 0x0FB1;
constexpr std::uint32_t kTileValueZoom = 0x0FB8;
constexpr std::uint32_t kTileValueWrapWidth = 0x0FBA;
constexpr std::uint32_t kTileValueFilename = 0x0FCC;
constexpr std::uint32_t kTileValueSystemColor = 0x0FF4;
constexpr std::uint32_t kTileValueBrightness = 0x0FF5;
constexpr std::size_t kHudTileSubtitleText = 0x098;  // HUDMainMenu::tile098 Subtitles\justify_center_text
constexpr std::size_t kHudTileSubtitleRect = 0x13C;  // HUDMainMenu::tile13C Subtitles
constexpr std::uintptr_t kIsMenuMode = 0x00702360;
constexpr std::uintptr_t kEvalGetActorValue = 0x0059C4F0; // Cmd_GetActorValue_Eval(ref, av, unused, double*)
constexpr std::uintptr_t kEvalGetDisposition = 0x0059FDB0;
constexpr std::uintptr_t kDynamicCast = 0x00EC43FB;
constexpr std::uintptr_t kRttiTESForm = 0x01183028;
constexpr std::uintptr_t kRttiTESFullName = 0x01183158;
constexpr std::uintptr_t kMainLoopCallSite = 0x0086B386;    // xNVSE kMainLoopHookPatchAddr; E8 -> see plugin_hook.h
constexpr std::uintptr_t kTESPtr = 0x011DEA10;            // TES**
constexpr std::uintptr_t kSkyPtr = 0x011DEA20;              // Sky*; +0x10 = current TESWeather*
// High-process actors: g_actorProcessManager singleton (same list Cmd_KillAllActors_Execute walks).
// Do not walk loaded cells or the grid — same crash class as FO3 exterior streaming.
constexpr std::uintptr_t kProcessManager = 0x011E0E80;
// ProcessManager: unk000, NiTArray objects @ +0x04 (data pointer), beginOffsets @ +0x14, endOffsets @ +0x24,
// highActors tList @ +0x80. Previous +0x10/+0x20 read the array metadata, so NearbyActors always returned empty.
constexpr std::size_t kProcessOffObjects = 0x04;
constexpr std::size_t kProcessOffHighBegin = 0x14;
constexpr std::size_t kProcessOffHighEnd = 0x24;
constexpr std::size_t kProcessOffHighActors = 0x80;
constexpr std::size_t kProcessOffNearestActors = 0x88;  // Actor* nearestActors[50]
constexpr std::size_t kProcessOffNearestCount = 0x150;
// DirectInput keyboard: OSInputGlobals* at 0x011F35CC; currKeyStates[256] at +0x18F8 (DI scancodes).
// Gameplay keys never go through GetAsyncKeyState (that is only Alt+Tab in FUN_0086e650).
constexpr std::uintptr_t kOSInputGlobals = 0x011F35CC;
constexpr std::size_t kCurrKeyStates = 0x18F8;
constexpr std::uintptr_t kConsoleGetSingleton = 0x0071B160;
constexpr std::uintptr_t kScriptCtor = 0x005AA0F0;
constexpr std::uintptr_t kFormMarkTemporary = 0x00484490;
constexpr std::uintptr_t kScriptSetText = 0x005ABE50; // ScriptInfo::SetText; FO3 0x00517450
constexpr std::uintptr_t kScriptRun = 0x005AC400;
constexpr std::uintptr_t kScriptDtor = 0x005AA1A0;
constexpr std::uintptr_t kFaceGenEeeSlot = 0x0119B4B4;
constexpr std::uintptr_t kFaceGenEeeName = 0x010654C8;
}  // namespace addr

constexpr std::uint32_t kAVHealth = 16;
constexpr std::uint32_t kAVKarma = 23;

void Log(const char* fmt, ...);
std::string GameRoot();
std::uint64_t NowMs();

}  // namespace fnvai