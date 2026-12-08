"""The live console: a short feed, in plain words, of what Sentient is doing.

The supervisor shows this feed in its window for both engines: who said what, how long a
reply took, background work, saves, and problems. Every technical line still goes to
daemon_debug.log, which is where the details are.
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Iterable, Optional, TextIO

STYLES = {
    "info": "",
    "player": "\033[96m",  # what the player says
    "npc": "\033[93m",     # what NPCs say
    "quiet": "\033[90m",   # background work
    "warn": "\033[33m",
    "error": "\033[91m",
}
RESET = "\033[0m"
_LEADING_TAG = re.compile(r"^\s*\[[^\]]*\]\s*")

_stream: Optional[TextIO] = None
_lock = threading.Lock()


def attach(stream: Optional[TextIO]) -> None:
    """Show the feed on this stream: the console window, or the supervisor's pipe to it."""
    global _stream
    _stream = stream


def plain(message: str, limit: int = 220) -> str:
    """A log line without its leading [TAG], on one line, short enough to read at a glance."""
    text = " ".join(_LEADING_TAG.sub("", str(message)).split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def feed(text: str, style: str = "info", *, log: bool = True) -> None:
    """One line in the console window and, unless ``log`` is false, in daemon_debug.log."""
    line = f"{time.strftime('%H:%M:%S')}  {' '.join(str(text).split())}"
    with _lock:
        if _stream is not None:
            color = STYLES.get(style, "")
            try:
                _stream.write(f"{color}{line}{RESET}\n" if color else f"{line}\n")
                _stream.flush()
            except (OSError, ValueError):
                pass
    if log:
        print(f"[FEED] {line}")


def _default_log_paths() -> list[str]:
    return [
        "daemon_debug.log",
        "openmw.log",
        os.path.expanduser(r"~\Documents\My Games\OpenMW\openmw.log"),
        os.path.expanduser(r"~\OneDrive\Documents\My Games\OpenMW\openmw.log"),
        os.path.expanduser("~/.config/openmw/openmw.log"),
        os.path.expanduser("~/.local/share/openmw/openmw.log"),
    ]


def prune_oversized_logs(
    log_paths: Iterable[str | os.PathLike[str]] | None = None,
    max_mb: float = 5.0,
    lines_to_keep: int = 3000,
) -> list[str]:
    """Prune log files exceeding *max_mb* to keep only the last *lines_to_keep* lines."""
    paths = [os.fspath(p) for p in log_paths] if log_paths is not None else _default_log_paths()
    pruned_files: list[str] = []
    max_bytes = max_mb * 1024 * 1024
    for path in paths:
        if os.path.exists(path) and os.path.isfile(path):
            try:
                sz = os.path.getsize(path)
                if sz > max_bytes:
                    with open(path, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()
                    if len(lines) > lines_to_keep:
                        pruned = lines[-lines_to_keep:] if lines_to_keep > 0 else []
                        with open(path, "w", encoding="utf-8") as f:
                            f.writelines(pruned)
                        pruned_files.append(f"{os.path.basename(path)} ({sz / (1024 * 1024):.1f} MB -> pruned)")
            except OSError:
                pass
    return pruned_files
