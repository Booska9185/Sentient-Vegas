"""Transcript normalization and timestamped subtitle contracts."""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, TYPE_CHECKING

from .errors import ArtifactValidationError

if TYPE_CHECKING:
    from .config import XTTSConfig
    from .profiles import VoiceProfile


def normalize_transcript(text: str) -> str:
    """Normalize Whisper text without inventing or removing spoken content."""

    if not isinstance(text, str):
        raise TypeError("transcript text must be a string")
    normalized = unicodedata.normalize("NFKC", text).replace("\x00", "")
    return re.sub(r"\s+", " ", normalized).strip()


@dataclass(frozen=True)
class TranscriptSegment:
    start_seconds: float
    end_seconds: float
    text: str

    @property
    def normalized_text(self) -> str:
        return normalize_transcript(self.text)


@dataclass(frozen=True)
class SubtitleSegment:
    index: int
    start_seconds: float
    end_seconds: float
    text: str
    audio_cache_key: str

    def validation_errors(self) -> tuple[str, ...]:
        errors: list[str] = []
        if self.index < 0:
            errors.append("subtitle index must be non-negative")
        if not math.isfinite(self.start_seconds) or not math.isfinite(self.end_seconds):
            errors.append("subtitle timestamps must be finite")
        elif self.start_seconds < 0 or self.end_seconds <= self.start_seconds:
            errors.append("subtitle end_seconds must be greater than non-negative start_seconds")
        if not normalize_transcript(self.text):
            errors.append("subtitle text is required")
        if not self.audio_cache_key.strip():
            errors.append("subtitle audio_cache_key is required")
        return tuple(errors)


@dataclass(frozen=True)
class SubtitleTrack:
    segments: tuple[SubtitleSegment, ...]

    def validation_errors(self) -> tuple[str, ...]:
        errors: list[str] = []
        prior_end = 0.0
        prior_index = -1
        for segment in self.segments:
            errors.extend(f"segment {segment.index}: {error}" for error in segment.validation_errors())
            if segment.index <= prior_index:
                errors.append("subtitle segment indices must be strictly increasing")
            if segment.start_seconds < prior_end:
                errors.append("subtitle segments must not overlap")
            prior_index = segment.index
            prior_end = max(prior_end, segment.end_seconds)
        return tuple(errors)

    def validate(self) -> None:
        errors = self.validation_errors()
        if errors:
            raise ArtifactValidationError("; ".join(errors))


def build_subtitle_track(
    segments: Iterable[TranscriptSegment],
    *,
    profile: "VoiceProfile | str",
    config: "XTTSConfig | None" = None,
) -> SubtitleTrack:
    """Attach deterministic XTTS cache identities to Whisper segments."""

    from .cache import audio_cache_key

    built: list[SubtitleSegment] = []
    for index, segment in enumerate(segments):
        text = normalize_transcript(segment.text)
        built.append(
            SubtitleSegment(
                index=index,
                start_seconds=segment.start_seconds,
                end_seconds=segment.end_seconds,
                text=text,
                audio_cache_key=audio_cache_key(text, profile, config=config),
            )
        )
    track = SubtitleTrack(tuple(built))
    track.validate()
    return track
