"""Non-blocking background vision gate; never exposes frames to active chat."""
from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Any, Mapping


@dataclass(frozen=True)
class BackgroundVisionObservation:
    observation_id: str
    captured_at: str
    cell: str
    summary: str
    entities: tuple[str, ...] = ()
    confidence: float = 0.0

    def to_context(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "captured_at": self.captured_at,
            "cell": self.cell,
            "summary": self.summary,
            "entities": list(self.entities),
            "confidence": self.confidence,
        }


class BackgroundVisionGate:
    """Stores only the last completed background result and gates chat access."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._chat_active = False
        self._last_completed: BackgroundVisionObservation | None = None

    def begin_chat(self) -> None:
        with self._lock:
            self._chat_active = True

    def end_chat(self) -> None:
        with self._lock:
            self._chat_active = False

    def can_start_background_probe(self) -> bool:
        with self._lock:
            return not self._chat_active

    def complete_background_probe(self, observation: BackgroundVisionObservation) -> bool:
        with self._lock:
            if self._chat_active:
                return False
            self._last_completed = observation
            return True

    def context_for_chat(self) -> Mapping[str, Any] | None:
        # Deliberately returns nothing for every active chat request.
        with self._lock:
            return None if self._chat_active or self._last_completed is None else self._last_completed.to_context()

