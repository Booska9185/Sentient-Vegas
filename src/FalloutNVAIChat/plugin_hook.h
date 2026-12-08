#pragma once
// Main-loop hook layout (xNVSE patch site). Verified against FalloutNV.exe 1.4.0.525 via tools/re/resolve_main_loop.py.

#include "common.h"

namespace fnvai {

namespace addr {
// Original E8 callee at kMainLoopCallSite (xNVSE kMainLoopHookPatchAddr).
constexpr std::uintptr_t kMainLoopTarget = 0x0043C4B0;       // FUN_0043c4b0
constexpr std::uintptr_t kMainLoopReturn = 0x0086B38B;       // xNVSE kMainLoopHookRetnAddr
// Per-frame tick (Alt+Tab gate + sim); FO3 analogue 0x006EDBE0 — separate call at 0x0086B3E3.
constexpr std::uintptr_t kMainLoopFrameUpdate = 0x0086E650;
constexpr std::uintptr_t kMainLoopFrameCallSite = 0x0086B3E3;
}  // namespace addr

inline bool MainLoopPatchSiteMatches() {
    const auto* site = reinterpret_cast<const unsigned char*>(addr::kMainLoopCallSite);
    if (site[0] != 0xE8) {
        return false;
    }
    const auto rel = *reinterpret_cast<const std::int32_t*>(site + 1);
    return addr::kMainLoopCallSite + 5 + rel == addr::kMainLoopTarget;
}

}  // namespace fnvai