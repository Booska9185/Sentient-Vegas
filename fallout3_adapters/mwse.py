"""MWSE read-only observation adapter."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from .base import EngineAdapter
from .contracts import AdapterCapabilities


class MWSEAdapter(EngineAdapter):
    engine = "mwse"
    adapter_name = "fallout3_adapters.mwse"

    @property
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            engine=self.engine,
            adapter=self.adapter_name,
            observation_features=(
                "player_state", "npc_creature_state", "inventory_equipment", "skills",
                "factions_ranks", "quests_journal", "magic", "combat_death", "locations",
                "dialogue", "nearby_entities", "line_of_sight", "detection", "environmental_events",
            ),
            event_types=(
                "observation", "dialogue", "journal", "location", "equipment", "inventory",
                "magic", "combat", "death", "environmental", "world",
            ),
            action_capabilities=(),
        )

    def normalize_observation(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        # MWSE's current serializer emits environment.json directly.  The
        # optional bundle form makes replaying a recorded tracker session
        # possible without changing the live Lua serializer.
        if isinstance(payload.get("environment"), Mapping):
            merged = dict(payload["environment"])
            for key, value in payload.items():
                if key != "environment":
                    merged.setdefault(key, value)
            result = super().normalize_observation(merged, metadata=metadata)
            result["source_payload"] = deepcopy(payload)
            return result
        return super().normalize_observation(payload, metadata=metadata)


def normalize_mwse(payload: Mapping[str, Any], *, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return MWSEAdapter().normalize_observation(payload, metadata=metadata)


def normalize_mwse_event(
    payload: Mapping[str, Any],
    *,
    event_type: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return MWSEAdapter().normalize_event(payload, event_type=event_type, metadata=metadata)


__all__ = ["MWSEAdapter", "normalize_mwse", "normalize_mwse_event"]
