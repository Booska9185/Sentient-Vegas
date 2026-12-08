"""Provider and transport-neutral contracts for the voice boundary."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:
    from .config import WhisperServerConfig, XTTSConfig
    from .lipsync import LipSyncArtifact
    from .profiles import VoiceProfile
    from .subtitles import TranscriptSegment


@dataclass(frozen=True)
class CapturedAudio:
    """Audio produced by a toggle-to-talk implementation."""

    path: Path
    sample_rate_hz: int = 16_000
    channels: int = 1


@runtime_checkable
class ToggleToTalkMicrophone(Protocol):
    """Press/release-independent toggle-to-talk microphone contract."""

    @property
    def recording(self) -> bool:
        """Whether the capture state is currently active."""

    def toggle(self) -> bool:
        """Toggle capture and return the new recording state."""

    def finish_capture(self) -> CapturedAudio:
        """Stop the active capture and return its audio artifact."""

    def cancel_capture(self) -> None:
        """Cancel an active capture without producing a transcript."""


@dataclass(frozen=True)
class Transcript:
    """Whisper result passed to subtitle generation."""

    text: str
    segments: Sequence["TranscriptSegment"] = ()
    language: str = "en"


@runtime_checkable
class WhisperSTT(Protocol):
    """External whisper-server speech-to-text provider contract."""

    def transcribe(self, audio: CapturedAudio, *, config: "WhisperServerConfig") -> Transcript:
        """Transcribe captured audio via the configured whisper-server."""


@dataclass(frozen=True)
class RenderedVoice:
    """XTTS output references; playback is owned by the game integration."""

    audio_path: Path
    audio_cache_key: str
    duration_seconds: float
    lip_sync: "LipSyncArtifact"


@runtime_checkable
class XTTSService(Protocol):
    """External XTTS synthesis service contract."""

    def synthesize(
        self,
        text: str,
        *,
        profile: "VoiceProfile",
        audio_cache_key: str,
        config: "XTTSConfig",
    ) -> RenderedVoice:
        """Render speech and its lip-sync artifact for one voice profile."""


# Explicit names for callers that prefer the word ``Contract`` in imports.
ToggleToTalkMicrophoneContract = ToggleToTalkMicrophone
WhisperSTTContract = WhisperSTT
XTTSTTSContract = XTTSService
