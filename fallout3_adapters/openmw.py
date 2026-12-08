"""OpenMW read-only observation adapter."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from .base import EngineAdapter
from .contracts import AdapterCapabilities


class OpenMWAdapter(EngineAdapter):
    engine = "openmw"
    adapter_name = "fallout3_adapters.openmw"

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

    @staticmethod
    def _coalesce_tracker_bundle(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """Coalesce the current OpenMW environment/tracker file shapes.

        The returned mapping is only an adapter view; the original bundle is
        still retained in the normalized result's ``source_payload``.
        """

        nested_names = {"environment", "player_tracker", "entity_tracker"}
        if not any(name in payload for name in nested_names):
            return payload
        merged: dict[str, Any] = {}
        environment = payload.get("environment")
        if isinstance(environment, Mapping):
            merged.update(deepcopy(environment))
        player_tracker = payload.get("player_tracker")
        if isinstance(player_tracker, Mapping):
            merged["player"] = deepcopy(player_tracker)
        entity_tracker = payload.get("entity_tracker")
        if isinstance(entity_tracker, Mapping):
            if "target" in entity_tracker:
                merged["target"] = deepcopy(entity_tracker["target"])
            if "nearby_actors" in entity_tracker:
                merged["nearby_actors"] = deepcopy(entity_tracker["nearby_actors"])
            for key, value in entity_tracker.items():
                merged.setdefault(key, deepcopy(value))
        for key, value in payload.items():
            if key not in nested_names:
                merged.setdefault(key, deepcopy(value))
        return merged

    def normalize_observation(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        # OpenMW emits player_data in IPC payloads and player_tracker /
        # entity_tracker files in the current project.  Both are supported.
        result = super().normalize_observation(
            self._coalesce_tracker_bundle(payload),
            metadata=metadata,
        )
        # The common normalizer receives a coalesced view, but provenance must
        # retain the exact recorded bundle (including all three source files).
        result["source_payload"] = deepcopy(payload)
        return result


def normalize_openmw(payload: Mapping[str, Any], *, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return OpenMWAdapter().normalize_observation(payload, metadata=metadata)


def normalize_openmw_event(
    payload: Mapping[str, Any],
    *,
    event_type: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return OpenMWAdapter().normalize_event(payload, event_type=event_type, metadata=metadata)


__all__ = ["OpenMWAdapter", "normalize_openmw", "normalize_openmw_event"]
