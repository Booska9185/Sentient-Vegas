"""Shared adapter implementation and future action boundary."""

from __future__ import annotations

from typing import Any, Mapping

from .contracts import AdapterCapabilities, FutureActionInterface, ReadOnlyActions
from .normalization import normalize_event, normalize_observation


class EngineAdapter:
    """Read-only engine adapter implemented by MWSE and OpenMW variants."""

    engine: str = "unknown"
    adapter_name: str = "fallout3_adapters.unknown"

    def __init__(self) -> None:
        self.actions: FutureActionInterface = ReadOnlyActions()

    @property
    def capabilities(self) -> AdapterCapabilities:
        raise NotImplementedError

    @property
    def observation(self) -> "EngineAdapter":
        """Expose the read-only observation interface explicitly."""

        return self

    def normalize_observation(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return normalize_observation(
            payload,
            engine=self.engine,
            adapter=self.adapter_name,
            metadata=metadata,
        )

    def normalize(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Short alias used by the shared-core observer registry."""

        return self.normalize_observation(payload, metadata=metadata)

    def observe(
        self,
        payload: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Semantic alias for callers that treat adapters as observers."""

        return self.normalize_observation(payload, metadata=metadata)

    def metadata(self) -> dict[str, Any]:
        return self.capabilities.as_dict()

    def normalize_event(
        self,
        payload: Mapping[str, Any],
        *,
        event_type: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return normalize_event(
            payload,
            engine=self.engine,
            adapter=self.adapter_name,
            event_type=event_type,
            metadata=metadata,
        )
