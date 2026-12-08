"""Lip-sync artifact contract and strict local validation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import ArtifactValidationError


@dataclass(frozen=True)
class LipSyncCue:
    start_seconds: float
    end_seconds: float
    viseme: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "LipSyncCue":
        return cls(
            start_seconds=float(value.get("start_seconds", value.get("start", 0.0))),
            end_seconds=float(value.get("end_seconds", value.get("end", 0.0))),
            viseme=str(value.get("viseme", "")).strip(),
        )


@dataclass(frozen=True)
class LipSyncArtifact:
    """Versioned viseme timing artifact paired with exactly one audio key."""

    audio_cache_key: str
    duration_seconds: float
    cues: tuple[LipSyncCue, ...]
    format_version: int = 1

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "LipSyncArtifact":
        cues = tuple(LipSyncCue.from_mapping(item) for item in value.get("cues", ()))
        return cls(
            audio_cache_key=str(value.get("audio_cache_key", "")).strip(),
            duration_seconds=float(value.get("duration_seconds", value.get("duration", 0.0))),
            cues=cues,
            format_version=int(value.get("format_version", value.get("version", 1))),
        )

    def validation_errors(
        self,
        *,
        expected_cache_key: str | None = None,
        expected_duration_seconds: float | None = None,
    ) -> tuple[str, ...]:
        errors: list[str] = []
        if self.format_version != 1:
            errors.append("unsupported lip-sync format_version; expected 1")
        if not self.audio_cache_key:
            errors.append("lip-sync audio_cache_key is required")
        if expected_cache_key is not None and self.audio_cache_key != expected_cache_key:
            errors.append("lip-sync audio_cache_key does not match the rendered audio")
        if not math.isfinite(self.duration_seconds) or self.duration_seconds <= 0:
            errors.append("lip-sync duration_seconds must be finite and positive")
        if expected_duration_seconds is not None and abs(self.duration_seconds - expected_duration_seconds) > 0.05:
            errors.append("lip-sync duration does not match the rendered audio")
        if not self.cues:
            errors.append("lip-sync must contain at least one cue")

        prior_end = 0.0
        for index, cue in enumerate(self.cues):
            if not math.isfinite(cue.start_seconds) or not math.isfinite(cue.end_seconds):
                errors.append(f"cue {index} timestamps must be finite")
                continue
            if cue.start_seconds < 0 or cue.end_seconds <= cue.start_seconds:
                errors.append(f"cue {index} must have a positive interval from zero or later")
            if cue.start_seconds < prior_end:
                errors.append(f"cue {index} overlaps the previous cue")
            if cue.end_seconds > self.duration_seconds + 0.001:
                errors.append(f"cue {index} exceeds artifact duration")
            if not cue.viseme:
                errors.append(f"cue {index} viseme is required")
            prior_end = max(prior_end, cue.end_seconds)
        return tuple(errors)

    def validate(
        self,
        *,
        expected_cache_key: str | None = None,
        expected_duration_seconds: float | None = None,
    ) -> None:
        errors = self.validation_errors(
            expected_cache_key=expected_cache_key,
            expected_duration_seconds=expected_duration_seconds,
        )
        if errors:
            raise ArtifactValidationError("; ".join(errors))

    def to_mapping(self) -> dict[str, object]:
        return {
            "format_version": self.format_version,
            "audio_cache_key": self.audio_cache_key,
            "duration_seconds": self.duration_seconds,
            "cues": [
                {"start_seconds": cue.start_seconds, "end_seconds": cue.end_seconds, "viseme": cue.viseme}
                for cue in self.cues
            ],
        }


def validate_lipsync_artifact(
    artifact: LipSyncArtifact | Mapping[str, Any],
    *,
    expected_cache_key: str | None = None,
    expected_duration_seconds: float | None = None,
) -> bool:
    """Validate one artifact and return ``True``; invalid data raises."""

    resolved = LipSyncArtifact.from_mapping(artifact) if isinstance(artifact, Mapping) else artifact
    resolved.validate(
        expected_cache_key=expected_cache_key,
        expected_duration_seconds=expected_duration_seconds,
    )
    return True


def is_valid_lipsync_artifact(
    artifact: LipSyncArtifact | Mapping[str, Any],
    *,
    expected_cache_key: str | None = None,
    expected_duration_seconds: float | None = None,
) -> bool:
    try:
        validate_lipsync_artifact(
            artifact,
            expected_cache_key=expected_cache_key,
            expected_duration_seconds=expected_duration_seconds,
        )
    except (ArtifactValidationError, TypeError, ValueError):
        return False
    return True
