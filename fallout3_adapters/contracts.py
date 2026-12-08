"""Public adapter-facing contracts used until ``sentient_core`` is available.

The real shared package is intentionally not vendored here.  These small
protocols and metadata objects describe the surface the adapters implement and
can be replaced by sentient_core's public types without changing the engine
adapters.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable


CONTRACT_NAME = "sentient_core.engine_observation"
CONTRACT_VERSION = "1.0.0"
EVENT_ENVELOPE_NAME = "sentient_core.event_envelope"
EVENT_ENVELOPE_VERSION = "1.0.0"
ADAPTER_VERSION = "0.1.0"

OBSERVATION_FEATURES: tuple[str, ...] = (
    "player_state",
    "npc_creature_state",
    "inventory_equipment",
    "skills",
    "factions_ranks",
    "quests_journal",
    "magic",
    "combat_death",
    "locations",
    "dialogue",
    "nearby_entities",
    "line_of_sight",
    "detection",
    "environmental_events",
)

EVENT_TYPES: tuple[str, ...] = (
    "observation",
    "dialogue",
    "journal",
    "location",
    "equipment",
    "inventory",
    "magic",
    "combat",
    "death",
    "environmental",
    "world",
)


@dataclass(frozen=True)
class AdapterCapabilities:
    """Machine-readable capability metadata for an engine adapter."""

    engine: str
    adapter: str
    adapter_version: str = ADAPTER_VERSION
    read_only: bool = True
    observation_features: Sequence[str] = OBSERVATION_FEATURES
    event_types: Sequence[str] = EVENT_TYPES
    action_capabilities: Sequence[str] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "contract": {"name": CONTRACT_NAME, "version": CONTRACT_VERSION},
            "engine": self.engine,
            "adapter": self.adapter,
            "adapter_version": self.adapter_version,
            "api_version": ADAPTER_VERSION,
            "read_only": self.read_only,
            "mode": "read_only" if self.read_only else "read_write",
            "observation_features": list(self.observation_features),
            "observation_capabilities": list(self.observation_features),
            "event_types": list(self.event_types),
            "action_capabilities": list(self.action_capabilities),
            "actions": {
                "supported": bool(self.action_capabilities),
                "read_only": self.read_only,
                "future_interface": "sentient_core.actions.ActionCapability",
            },
        }


@runtime_checkable
class ReadOnlyObservationInterface(Protocol):
    """The observation half of the eventual sentient_core engine interface."""

    @property
    def capabilities(self) -> AdapterCapabilities: ...

    def normalize_observation(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def normalize_event(
        self,
        payload: Mapping[str, Any],
        *,
        event_type: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class FutureActionInterface(Protocol):
    """Future action boundary; adapters deliberately do not implement it."""

    @property
    def capabilities(self) -> Sequence[str]: ...

    def execute(self, action: str, **parameters: Any) -> None: ...


class ReadOnlyActions:
    """Explicit action boundary that fails closed until gameplay actions exist."""

    capabilities: tuple[str, ...] = ()

    def execute(self, action: str, **parameters: Any) -> None:
        del parameters
        raise NotImplementedError(
            f"Gameplay action {action!r} is not implemented by the read-only adapter"
        )
