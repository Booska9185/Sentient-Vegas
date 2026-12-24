"""Record a scene once the game has said what became of each of its lines.

The AI writes a scene before the game plays it, and the game can still drop it: the player goes
through a door, ends the conversation, the people in it break up, or a newer request replaces it.
A line never said must never reach the feed or anyone's memory. So every scene line carries a key,
and the game reports each key as played (the player heard it), unheard (its NPC said it out of the
player's earshot: a conversation goes on when the player walks away) or dropped (never said). The
scene is recorded with the lines said, once all of them are accounted for (or after a timeout, for
a line the game never reported); a line said out of earshot carries "unheard": True.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

Commit = Callable[[list], None]


@dataclass
class _Scene:
    request_id: str
    opened_at: float
    last_activity: float
    lines: dict = field(default_factory=dict)  # index -> line dict
    played: set = field(default_factory=set)
    unheard: set = field(default_factory=set)
    dropped: set = field(default_factory=set)
    total: int | None = None
    commit: Commit | None = None
    cancelled_at: float | None = None


class SceneLedger:
    """Thread-safe. ``open`` -> ``emitted`` (streamed lines) -> ``finish``; the game calls ``report``/``cancel``."""

    def __init__(
        self,
        *,
        settle_seconds: float = 240.0,
        cancel_grace_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = print,
        sweep_interval: float | None = 2.0,
    ) -> None:
        self._settle = float(settle_seconds)
        self._grace = float(cancel_grace_seconds)
        self._clock = clock
        self._log = log
        self._lock = threading.Lock()
        self._scenes: dict[str, _Scene] = {}
        self._cancelled_requests: dict[str, float] = {}
        self._sweep_interval = sweep_interval
        self._sweeper: threading.Thread | None = None

    # -- keys -------------------------------------------------------------
    @staticmethod
    def line_key(scene_key: str, index: int) -> str:
        return f"{scene_key}/{int(index)}"

    @staticmethod
    def _split(line_key: Any) -> tuple[str, int] | None:
        text = str(line_key or "").strip()
        scene_key, sep, index = text.rpartition("/")
        if not sep or not scene_key:
            return None
        try:
            i = int(index)
            return (scene_key, i) if i >= 0 else None
        except ValueError:
            return None

    # -- the AI side ----------------------------------------------------------
    def open(self, request_id: str) -> str:
        """Start a scene for one game request; returns the key its lines are reported under."""
        request_id = str(request_id or "").strip()
        scene_key = f"{request_id or 'scene'}~{uuid.uuid4().hex[:8]}"
        now = self._clock()
        with self._lock:
            scene = _Scene(request_id=request_id, opened_at=now, last_activity=now)
            if request_id and request_id in self._cancelled_requests:
                scene.cancelled_at = now
            self._scenes[scene_key] = scene
        self._ensure_sweeper()
        return scene_key

    def request_cancelled(self, request_id: str) -> bool:
        """True once the game said it dropped this request (the AI can stop writing it)."""
        request_id = str(request_id or "").strip()
        if not request_id:
            return False
        with self._lock:
            return request_id in self._cancelled_requests

    def emitted(self, scene_key: str, index: int, line: dict) -> None:
        """A streamed line is about to go to the game."""
        with self._lock:
            scene = self._scenes.get(scene_key)
            if scene is not None:
                i = int(index)
                if i < 0:
                    return
                entry = dict(line)
                key = entry.get("line_key")
                if key and self._split(key) != (scene_key, i):
                    self._log(f"[SCENE LEDGER] rejected foreign streamed line key for {scene_key}/{i}")
                    return
                if i in scene.lines and scene.lines[i] != entry:
                    self._log(f"[SCENE LEDGER] conflicting streamed line {scene_key}/{i}; retaining original")
                    return
                scene.lines[i] = entry
                scene.last_activity = self._clock()

    def finish(self, scene_key: str, lines: Iterable[dict], commit: Commit) -> None:
        """The AI is done with the scene: ``lines`` (in order) is everything the game was sent.
        ``commit(said_lines)`` runs once, with the lines the game said (in order; one said out of the
        player's earshot carries ``"unheard": True``); never when it said none."""
        ready = []
        with self._lock:
            scene = self._scenes.get(scene_key)
            if scene is None:
                return
            final = {}
            conflicts = set()
            for position, line in enumerate(lines or []):
                entry = dict(line)
                line_key = entry.get("line_key")
                parsed = self._split(line_key) if line_key else (scene_key, position)
                if parsed is None or parsed[0] != scene_key:
                    self._log(f"[SCENE LEDGER] ignored invalid/foreign final line for {scene_key}")
                    continue
                i = parsed[1]
                if i in final and final[i] != entry:
                    conflicts.add(i)
                final[i] = entry
            # Already emitted text is the native receipt's reference. A later final
            # list can be sparse, reordered or corrected; never relabel what was sent.
            for i, entry in final.items():
                if i in scene.lines:
                    if scene.lines[i] != entry:
                        self._log(f"[SCENE LEDGER] final differs from emitted {scene_key}/{i}; retaining original")
                elif i not in conflicts:
                    scene.lines[i] = entry
            scene.total = len(scene.lines)
            scene.commit = commit
            scene.last_activity = self._clock()
            ready = self._collect_ready_locked()
        self._run(ready)

    def discard(self, scene_key: str) -> None:
        """The AI dropped the scene itself (skipped, empty); nothing was sent to the game."""
        with self._lock:
            self._scenes.pop(scene_key, None)

    # -- the game side --------------------------------------------------------
    def report(self, played: Iterable[Any] = (), dropped: Iterable[Any] = (), unheard: Iterable[Any] = ()) -> None:
        """The game played these line keys where the player heard them, said them out of the player's
        earshot (unheard), or dropped them unsaid."""
        ready = []
        now = self._clock()
        with self._lock:
            for keys, bucket in ((played, "played"), (unheard, "unheard"), (dropped, "dropped")):
                for raw in keys or ():
                    parsed = self._split(raw)
                    if parsed is None:
                        continue
                    scene = self._scenes.get(parsed[0])
                    if scene is None:
                        continue
                    index = parsed[1]
                    if bucket == "played":
                        scene.played.add(index)
                        scene.unheard.discard(index)
                        scene.dropped.discard(index)
                    elif bucket == "unheard":
                        if index not in scene.played:
                            scene.unheard.add(index)
                            scene.dropped.discard(index)
                    elif index not in scene.played and index not in scene.unheard:
                        scene.dropped.add(index)
                    scene.last_activity = now
            ready = self._collect_ready_locked()
        self._run(ready)

    def cancel(self, request_id: str) -> None:
        """The game dropped this request: nothing more from it reaches the player."""
        request_id = str(request_id or "").strip()
        if not request_id:
            return
        now = self._clock()
        ready = []
        with self._lock:
            self._cancelled_requests[request_id] = now
            for scene in self._scenes.values():
                if scene.request_id == request_id and scene.cancelled_at is None:
                    scene.cancelled_at = now
                    scene.last_activity = now
            ready = self._collect_ready_locked()
        self._run(ready)

    def sweep(self) -> None:
        """Record scenes whose wait ran out (with the lines played so far) and forget stale entries."""
        with self._lock:
            ready = self._collect_ready_locked()
            now = self._clock()
            for key in [k for k, s in self._scenes.items() if s.total is None and now - s.last_activity >= 2 * self._settle]:
                self._scenes.pop(key, None)  # the AI never finished it (it failed); nothing was recorded
            for rid in [r for r, t in self._cancelled_requests.items() if now - t >= 2 * self._settle]:
                self._cancelled_requests.pop(rid, None)
        self._run(ready)

    def pending(self) -> int:
        with self._lock:
            return len(self._scenes)

    # -- internals ------------------------------------------------------------
    def _collect_ready_locked(self) -> list:
        now = self._clock()
        ready = []
        for key, scene in list(self._scenes.items()):
            if scene.total is None or scene.commit is None:
                continue
            accounted = all(i in scene.played or i in scene.unheard or i in scene.dropped for i in scene.lines)
            cancelled_out = scene.cancelled_at is not None and now - max(scene.cancelled_at, scene.last_activity) >= self._grace
            timed_out = now - scene.last_activity >= self._settle
            if not (accounted or cancelled_out or timed_out):
                continue
            self._scenes.pop(key, None)
            said = [
                dict(scene.lines[i], unheard=True) if i in scene.unheard else scene.lines[i]
                for i in sorted(scene.played | scene.unheard)
                if i in scene.lines
            ]
            why = "all lines accounted for" if accounted else ("dropped by the game" if cancelled_out else "timed out")
            ready.append((scene, said, why))
        return ready

    def _run(self, ready: list) -> None:
        for scene, said, why in ready:
            label = scene.request_id or "scene"
            if not said:
                self._log(f"[SCENE LEDGER] {label}: 0 of {scene.total} line(s) said ({why}); not recorded.")
                continue
            unheard = sum(1 for line in said if line.get("unheard"))
            self._log(f"[SCENE LEDGER] {label}: {len(said)} of {scene.total} line(s) said, {len(said) - unheard} heard by "
                      f"the player ({why}); recorded.")
            try:
                scene.commit(said)
            except Exception as exc:  # one bad commit must not stop the others
                self._log(f"[SCENE LEDGER] {label}: recording failed: {exc}")

    def _ensure_sweeper(self) -> None:
        if self._sweep_interval is None or self._sweeper is not None:
            return
        with self._lock:
            if self._sweeper is not None:
                return

            def _loop() -> None:
                while True:
                    time.sleep(self._sweep_interval)
                    try:
                        self.sweep()
                    except Exception as exc:
                        self._log(f"[SCENE LEDGER] sweep failed: {exc}")

            self._sweeper = threading.Thread(target=_loop, name="scene-ledger", daemon=True)
            self._sweeper.start()
