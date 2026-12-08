"""Deterministic identity for XTTS audio cache entries."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .subtitles import normalize_transcript

if TYPE_CHECKING:
    from .config import XTTSConfig
    from .profiles import VoiceProfile


@dataclass(frozen=True)
class AudioCacheIdentity:
    """All semantic inputs that make one rendered voice artifact unique."""

    text: str
    profile_id: str
    reference_id: str
    model: str = "main"
    language: str = "en"
    speed: float = 1.0
    temperature: float = 0.75
    schema: str = "xtts-morrowind-v1"

    def canonical_payload(self) -> dict[str, object]:
        if not math.isfinite(self.speed) or self.speed <= 0:
            raise ValueError("speed must be finite and positive")
        if not math.isfinite(self.temperature) or self.temperature < 0:
            raise ValueError("temperature must be finite and non-negative")
        return {
            "schema": self.schema,
            "text": normalize_transcript(self.text),
            "profile_id": self.profile_id.strip().casefold(),
            "reference_id": self.reference_id.strip().casefold(),
            "model": self.model.strip().casefold(),
            "language": self.language.strip().casefold(),
            "speed": round(self.speed, 6),
            "temperature": round(self.temperature, 6),
        }

    def key(self) -> str:
        encoded = json.dumps(self.canonical_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return f"xtts-v1:{hashlib.sha256(encoded).hexdigest()}"


def audio_cache_key(
    text: str,
    profile: "VoiceProfile | str",
    reference_id: str | None = None,
    *,
    config: "XTTSConfig | None" = None,
    speed: float = 1.0,
    temperature: float = 0.75,
) -> str:
    """Return a stable key without contacting the XTTS service.

    The endpoint is intentionally not part of identity: moving the configured
    local XTTS service must not duplicate semantically identical audio.
    """

    if isinstance(profile, str):
        profile_id = profile
        resolved_reference = reference_id or ""
    else:
        profile_id = profile.profile_id
        resolved_reference = reference_id if reference_id is not None else profile.reference_id
    model = config.model if config is not None else "main"
    language = config.language if config is not None else "en"
    return AudioCacheIdentity(
        text=text,
        profile_id=profile_id,
        reference_id=resolved_reference,
        model=model,
        language=language,
        speed=speed,
        temperature=temperature,
    ).key()


make_audio_cache_key = audio_cache_key
