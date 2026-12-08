#pragma once
// High and mid-high process actor iteration (ProcessManager). Do not walk loaded cells.

#include "common.h"
#include "engine_types.h"

#include <cstddef>
#include <cstdint>

namespace fnvai {

inline bool ProcessActorSlice(int level, TESObjectREFR* const*& objects, std::uint32_t& begin, std::uint32_t& end) {
    const auto* mgr = reinterpret_cast<const std::uint8_t*>(addr::kProcessManager);
    objects = *reinterpret_cast<TESObjectREFR* const* const*>(mgr + addr::kProcessOffObjects);
    begin = *reinterpret_cast<const std::uint32_t*>(mgr + addr::kProcessOffHighBegin + static_cast<std::size_t>(level) * 4);
    end = *reinterpret_cast<const std::uint32_t*>(mgr + addr::kProcessOffHighEnd + static_cast<std::size_t>(level) * 4);
    if (!objects || begin > end || end > 4096u) {
        objects = nullptr;
        begin = end = 0;
        return false;
    }
    return true;
}

inline bool HighProcessActorSlice(TESObjectREFR* const*& objects, std::uint32_t& begin, std::uint32_t& end) {
    return ProcessActorSlice(0, objects, begin, end);
}

inline TList<TESObjectREFR>* HighActorList() {
    auto* mgr = reinterpret_cast<std::uint8_t*>(addr::kProcessManager);
    return reinterpret_cast<TList<TESObjectREFR>*>(mgr + addr::kProcessOffHighActors);
}

}  // namespace fnvai
