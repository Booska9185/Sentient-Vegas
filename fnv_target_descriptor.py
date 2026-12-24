"""Bounded content identity for the Fallout: New Vegas Python port.

This descriptor is deliberately limited to static content concerns.  It does not
describe executable versions, native bindings, offsets, or deployment paths.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FnvTargetDescriptor:
    game_id: str
    display_name: str
    world_name: str
    year: int
    source_files: tuple[str, ...]
    voice_clone_namespace: str
    voice_label: str
    narrator_title: str


FNV_TARGET = FnvTargetDescriptor(
    game_id="falloutnv",
    display_name="Fallout: New Vegas",
    world_name="the Mojave Wasteland",
    year=2281,
    source_files=(
        "FalloutNV.esm",
        "DeadMoney.esm",
        "HonestHearts.esm",
        "OldWorldBlues.esm",
        "LonesomeRoad.esm",
        "GunRunnersArsenal.esm",
        "CaravanPack.esm",
        "ClassicPack.esm",
        "MercenaryPack.esm",
        "TribalPack.esm",
    ),
    # Speaker clips built from the player's own New Vegas voice archives (fnv_<voicetype>.wav);
    # Tale of Two Wastelands' Fallout 3 voices use fo3_<voicetype>.wav (see voice_adapter._clip_path).
    voice_clone_namespace="fnv",
    voice_label="FNV",
    narrator_title="The Mojave Chronicler",
)

FNV_SOURCE_FILES = frozenset(FNV_TARGET.source_files)
