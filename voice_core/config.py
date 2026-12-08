"""Validated configuration for the required Whisper/XTTS voice path.

Configuration validation is local and deterministic.  It does not probe a
process or make an HTTP request; callers provide service-status observations
when they need readiness diagnostics.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping
from urllib.parse import urlsplit

from .errors import VoiceConfigurationError, VoiceServiceUnavailableError


@dataclass(frozen=True)
class Diagnostic:
    """One actionable configuration or readiness diagnostic."""

    component: str
    code: str
    message: str
    fatal: bool = True


def _text(value: object, *, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return _text(value).casefold() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class MicrophoneConfig:
    """Capture settings for a toggle-to-talk input device."""

    hotkey: str = "V"
    sample_rate_hz: int = 16_000
    channels: int = 1
    max_recording_seconds: float = 30.0

    def diagnostics(self) -> tuple[Diagnostic, ...]:
        issues: list[Diagnostic] = []
        if not self.hotkey.strip():
            issues.append(Diagnostic("microphone", "missing_hotkey", "toggle-to-talk hotkey is required"))
        if self.sample_rate_hz <= 0:
            issues.append(Diagnostic("microphone", "invalid_sample_rate", "sample_rate_hz must be positive"))
        if self.channels != 1:
            issues.append(Diagnostic("microphone", "invalid_channels", "toggle-to-talk capture must use one channel"))
        if self.max_recording_seconds <= 0:
            issues.append(Diagnostic("microphone", "invalid_max_duration", "max_recording_seconds must be positive"))
        return tuple(issues)

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "MicrophoneConfig":
        return cls(
            hotkey=_text(values.get("MICROPHONE_HOTKEY", values.get("VOICE_HOTKEY", "V")), default="V"),
            sample_rate_hz=int(values.get("MICROPHONE_SAMPLE_RATE", 16_000)),
            channels=int(values.get("MICROPHONE_CHANNELS", 1)),
            max_recording_seconds=float(values.get("MICROPHONE_MAX_SECONDS", 30.0)),
        )


@dataclass(frozen=True)
class WhisperServerConfig:
    """Running whisper.cpp ``whisper-server`` configuration for Sentient."""

    service_url: str = "http://127.0.0.1:8080"
    language: str = "en"
    timeout_seconds: float = 30.0

    def diagnostics(self) -> tuple[Diagnostic, ...]:
        issues: list[Diagnostic] = []
        parsed = urlsplit(self.service_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            issues.append(Diagnostic("whisper", "invalid_service_url", "WHISPER_SERVER_URL must be an absolute HTTP(S) URL"))
        if self.language.casefold() != "en":
            issues.append(Diagnostic("whisper", "unsupported_language", "the mandatory Whisper language is en"))
        if self.timeout_seconds <= 0:
            issues.append(Diagnostic("whisper", "invalid_timeout", "WHISPER_TIMEOUT_SECONDS must be positive"))
        return tuple(issues)

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "WhisperServerConfig":
        return cls(
            service_url=_text(values.get("WHISPER_SERVER_URL", cls.service_url), default=cls.service_url),
            language=_text(values.get("WHISPER_LANGUAGE", cls.language), default=cls.language),
            timeout_seconds=float(values.get("WHISPER_TIMEOUT_SECONDS", cls.timeout_seconds)),
        )


@dataclass(frozen=True)
class XTTSConfig:
    """External XTTS service configuration for Morrowind speech synthesis."""

    service_url: str = "http://127.0.0.1:8021"
    model: str = "main"
    language: str = "en"
    low_vram: bool = True
    enable_lip_sync: bool = True
    timeout_seconds: float = 30.0

    def diagnostics(self) -> tuple[Diagnostic, ...]:
        issues: list[Diagnostic] = []
        parsed = urlsplit(self.service_url.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            issues.append(Diagnostic("xtts", "invalid_service_url", "XTTS service_url must be an absolute HTTP(S) URL"))
        if self.model != "main":
            issues.append(Diagnostic("xtts", "unsupported_model", "the mandatory XTTS model is main"))
        if self.language.casefold() != "en":
            issues.append(Diagnostic("xtts", "unsupported_language", "the mandatory XTTS language is en"))
        if self.timeout_seconds <= 0:
            issues.append(Diagnostic("xtts", "invalid_timeout", "XTTS timeout_seconds must be positive"))
        return tuple(issues)

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "XTTSConfig":
        return cls(
            service_url=_text(values.get("XTTS_SERVICE_URL", cls.service_url), default=cls.service_url),
            model=_text(values.get("XTTS_MODEL", cls.model), default=cls.model),
            language=_text(values.get("XTTS_LANGUAGE", cls.language), default=cls.language),
            low_vram=_bool(values.get("XTTS_LOW_VRAM"), default=True),
            enable_lip_sync=_bool(values.get("XTTS_ENABLE_LIP_SYNC"), default=True),
            timeout_seconds=float(values.get("XTTS_TIMEOUT_SECONDS", 30.0)),
        )


@dataclass(frozen=True)
class VoiceServiceStatus:
    """Observed readiness supplied by an integration without doing I/O here."""

    microphone: bool
    whisper_service: bool
    xtts_service: bool

    def diagnostics(self, *, xtts_url: str, whisper_url: str = "http://127.0.0.1:8080") -> tuple[Diagnostic, ...]:
        checks = (
            (self.microphone, "microphone", "unavailable_microphone", "required toggle-to-talk microphone is unavailable"),
            (self.whisper_service, "whisper", "unavailable_whisper_service", f"required whisper-server is unavailable: {whisper_url}"),
            (self.xtts_service, "xtts", "unavailable_service", f"required XTTS service is unavailable: {xtts_url}"),
        )
        return tuple(Diagnostic(component, code, message) for ok, component, code, message in checks if not ok)


@dataclass(frozen=True)
class VoicePipelineConfig:
    """Complete mandatory voice boundary configuration."""

    microphone: MicrophoneConfig
    whisper: WhisperServerConfig
    xtts: XTTSConfig

    def diagnostics(
        self,
        *,
        service_status: VoiceServiceStatus | None = None,
    ) -> tuple[Diagnostic, ...]:
        issues = list(self.microphone.diagnostics())
        issues.extend(self.whisper.diagnostics())
        issues.extend(self.xtts.diagnostics())
        if service_status is not None:
            issues.extend(
                service_status.diagnostics(
                    xtts_url=self.xtts.service_url,
                    whisper_url=self.whisper.service_url,
                )
            )
        return tuple(issues)

    def validate(self) -> None:
        issues = self.diagnostics()
        if issues:
            raise VoiceConfigurationError("; ".join(issue.message for issue in issues))

    def require_ready(self, status: VoiceServiceStatus) -> None:
        config_issues = self.diagnostics()
        if config_issues:
            raise VoiceConfigurationError("; ".join(issue.message for issue in config_issues))
        service_issues = status.diagnostics(
            xtts_url=self.xtts.service_url,
            whisper_url=self.whisper.service_url,
        )
        if service_issues:
            raise VoiceServiceUnavailableError("; ".join(issue.message for issue in service_issues))

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "VoicePipelineConfig":
        return cls(
            microphone=MicrophoneConfig.from_mapping(values),
            whisper=WhisperServerConfig.from_mapping(values),
            xtts=XTTSConfig.from_mapping(values),
        )

    from_environment = from_mapping
