"""Mandatory, provider-contract-only voice boundary for Morrowind.

This package deliberately contains no transport, process spawning, audio
capture implementation, or voice-provider fallback.  Integrations implement
the protocols and report their observed service status to the boundary.
"""

from .cache import AudioCacheIdentity, audio_cache_key
from .config import (
    Diagnostic,
    MicrophoneConfig,
    VoicePipelineConfig,
    VoiceServiceStatus,
    WhisperServerConfig,
    XTTSConfig,
)
from .contracts import (
    CapturedAudio,
    RenderedVoice,
    ToggleToTalkMicrophone,
    ToggleToTalkMicrophoneContract,
    Transcript,
    WhisperSTT,
    WhisperSTTContract,
    XTTSService,
    XTTSTTSContract,
)
from .errors import (
    ArtifactValidationError,
    VoiceBoundaryError,
    VoiceConfigurationError,
    VoiceServiceUnavailableError,
)
from .lipsync import (
    LipSyncArtifact,
    LipSyncCue,
    is_valid_lipsync_artifact,
    validate_lipsync_artifact,
)
from .profiles import (
    NPCVoiceIdentity,
    VoiceProfile,
    VoiceProfileResolver,
    VoiceProfileSelection,
)
from .subtitles import (
    SubtitleSegment,
    SubtitleTrack,
    TranscriptSegment,
    build_subtitle_track,
    normalize_transcript,
)

__all__ = [
    "ArtifactValidationError",
    "AudioCacheIdentity",
    "CapturedAudio",
    "Diagnostic",
    "LipSyncArtifact",
    "LipSyncCue",
    "MicrophoneConfig",
    "NPCVoiceIdentity",
    "RenderedVoice",
    "SubtitleSegment",
    "SubtitleTrack",
    "Transcript",
    "TranscriptSegment",
    "ToggleToTalkMicrophone",
    "ToggleToTalkMicrophoneContract",
    "VoiceBoundaryError",
    "VoiceConfigurationError",
    "VoicePipelineConfig",
    "VoiceProfile",
    "VoiceProfileResolver",
    "VoiceProfileSelection",
    "VoiceServiceStatus",
    "VoiceServiceUnavailableError",
    "WhisperServerConfig",
    "WhisperSTT",
    "WhisperSTTContract",
    "XTTSConfig",
    "XTTSService",
    "XTTSTTSContract",
    "audio_cache_key",
    "build_subtitle_track",
    "is_valid_lipsync_artifact",
    "normalize_transcript",
    "validate_lipsync_artifact",
]
