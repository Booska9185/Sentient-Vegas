"""Shared settings reader (environment first, then .env) and the verbose-logging switch.

Errors, warnings, and lifecycle lines always print. Only chatty trace output goes
through debug(), which prints when SENTIENT_DEBUG=1 is set in the environment or .env.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional, Union

ENV_FILE = ".env"
DEBUG_KEY = "SENTIENT_DEBUG"
_TRUE_VALUES = {"1", "true", "yes", "on"}
_debug_cache: Optional[bool] = None


def read_setting(
    key: str,
    environ: Optional[Mapping[str, str]] = None,
    env_path: Union[str, Path, None] = ENV_FILE,
) -> Optional[str]:
    """Return a setting from the environment, else from the .env file, else None."""
    environ = os.environ if environ is None else environ
    value = environ.get(key)
    if value is not None:
        return value.strip()
    if env_path is None or not Path(env_path).exists():
        return None
    for line in Path(env_path).read_text(encoding="utf-8", errors="ignore").splitlines():
        name, separator, raw_value = line.partition("=")
        if separator and name.strip() == key:
            return raw_value.strip().strip("\"'")
    return None


def debug_enabled(
    environ: Optional[Mapping[str, str]] = None,
    env_path: Union[str, Path, None] = ENV_FILE,
    *,
    refresh: bool = False,
) -> bool:
    """True when SENTIENT_DEBUG is on. Read once and cached; refresh=True re-reads."""
    global _debug_cache
    if _debug_cache is None or refresh:
        value = read_setting(DEBUG_KEY, environ, env_path)
        _debug_cache = str(value or "").strip().lower() in _TRUE_VALUES
    return _debug_cache


def debug(message: str) -> None:
    """Print a trace line only when SENTIENT_DEBUG is on."""
    if debug_enabled():
        print(message)
