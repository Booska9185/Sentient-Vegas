"""Errors raised at the mandatory voice boundary."""


class VoiceBoundaryError(Exception):
    """Base class for errors that must be visible to the caller."""


class VoiceConfigurationError(VoiceBoundaryError, ValueError):
    """The required voice configuration is absent or invalid."""


class VoiceServiceUnavailableError(VoiceBoundaryError, RuntimeError):
    """A required configured voice service was reported unavailable."""


class ArtifactValidationError(VoiceBoundaryError, ValueError):
    """A subtitle or lip-sync artifact violates its boundary contract."""
