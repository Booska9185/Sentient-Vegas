"""Append-only SQLite event store with checkpointed timeline branching."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from .models import EventEnvelope, TimelineCheckpoint


class IdempotencyConflictError(ValueError):
    """An event ID was reused for a different event."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _payload_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"))


class MemoryStore:
    """A small event store whose timeline reads are ancestry-scoped."""

    def __init__(self, path: str = ":memory:", timeline_id: str = "main") -> None:
        if not timeline_id or not isinstance(timeline_id, str):
            raise ValueError("timeline_id must be a non-empty string")
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = FULL")
        self._initialize_schema()
        with self._lock:
            with self._transaction():
                self._ensure_timeline_locked(timeline_id, None, 0)
            self._active_timeline_id = timeline_id
            self._active_sequence = self._timeline_tip_locked(timeline_id)

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def _initialize_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS timelines (
                timeline_id TEXT PRIMARY KEY,
                parent_timeline_id TEXT REFERENCES timelines(timeline_id),
                fork_sequence INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                timeline_id TEXT NOT NULL REFERENCES timelines(timeline_id),
                sequence INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                UNIQUE(timeline_id, sequence)
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                timeline_id TEXT NOT NULL REFERENCES timelines(timeline_id),
                name TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                kind TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(timeline_id, name)
            );
            CREATE INDEX IF NOT EXISTS idx_events_timeline_sequence
                ON events(timeline_id, sequence);
            CREATE INDEX IF NOT EXISTS idx_checkpoints_name
                ON checkpoints(name);
            """
        )
        self._connection.commit()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self._connection.rollback()
            raise
        else:
            self._connection.commit()

    @property
    def active_timeline_id(self) -> str:
        with self._lock:
            return self._active_timeline_id

    @property
    def active_sequence(self) -> int:
        with self._lock:
            return self._active_sequence

    @property
    def active_timeline_tip(self) -> int:
        with self._lock:
            return self._timeline_tip_locked(self._active_timeline_id)

    def timeline_ids(self) -> Tuple[str, ...]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT timeline_id FROM timelines ORDER BY created_at, timeline_id"
            ).fetchall()
            return tuple(row["timeline_id"] for row in rows)

    def _ensure_timeline_locked(
        self, timeline_id: str, parent_timeline_id: Optional[str], fork_sequence: int
    ) -> None:
        existing = self._connection.execute(
            "SELECT timeline_id FROM timelines WHERE timeline_id = ?", (timeline_id,)
        ).fetchone()
        if existing is not None:
            return
        if parent_timeline_id is not None:
            parent = self._connection.execute(
                "SELECT timeline_id FROM timelines WHERE timeline_id = ?", (parent_timeline_id,)
            ).fetchone()
            if parent is None:
                raise KeyError("unknown parent timeline: %s" % parent_timeline_id)
        self._connection.execute(
            "INSERT INTO timelines(timeline_id, parent_timeline_id, fork_sequence, created_at) VALUES (?, ?, ?, ?)",
            (timeline_id, parent_timeline_id, fork_sequence, _now()),
        )

    def _timeline_row_locked(self, timeline_id: str) -> sqlite3.Row:
        row = self._connection.execute(
            "SELECT * FROM timelines WHERE timeline_id = ?", (timeline_id,)
        ).fetchone()
        if row is None:
            raise KeyError("unknown timeline: %s" % timeline_id)
        return row

    def _timeline_tip_locked(self, timeline_id: str) -> int:
        row = self._timeline_row_locked(timeline_id)
        event = self._connection.execute(
            "SELECT MAX(sequence) AS maximum FROM events WHERE timeline_id = ?", (timeline_id,)
        ).fetchone()
        own_tip = int(event["maximum"] or 0)
        return max(int(row["fork_sequence"]), own_tip)

    def _event_from_row(self, row: sqlite3.Row) -> EventEnvelope:
        return EventEnvelope(
            event_id=row["event_id"],
            timeline_id=row["timeline_id"],
            event_type=row["event_type"],
            payload=json.loads(row["payload_json"]),
            sequence=row["sequence"],
            occurred_at=row["occurred_at"],
        )

    def _effective_events_locked(
        self, timeline_id: str, until_sequence: Optional[int] = None
    ) -> List[EventEnvelope]:
        row = self._timeline_row_locked(timeline_id)
        tip = self._timeline_tip_locked(timeline_id)
        limit = tip if until_sequence is None else min(until_sequence, tip)
        if limit < 0:
            return []
        events: List[EventEnvelope] = []
        parent_id = row["parent_timeline_id"]
        if parent_id is not None and limit > 0:
            parent_limit = min(limit, int(row["fork_sequence"]))
            events.extend(self._effective_events_locked(parent_id, parent_limit))
        own_rows = self._connection.execute(
            "SELECT * FROM events WHERE timeline_id = ? AND sequence > ? AND sequence <= ? ORDER BY sequence",
            (timeline_id, int(row["fork_sequence"]), limit),
        ).fetchall()
        if parent_id is None:
            own_rows = self._connection.execute(
                "SELECT * FROM events WHERE timeline_id = ? AND sequence <= ? ORDER BY sequence",
                (timeline_id, limit),
            ).fetchall()
        events.extend(self._event_from_row(item) for item in own_rows)
        return events

    def events(
        self,
        timeline_id: Optional[str] = None,
        *,
        include_ancestors: bool = True,
        until_sequence: Optional[int] = None,
    ) -> Tuple[EventEnvelope, ...]:
        with self._lock:
            target = timeline_id or self._active_timeline_id
            if include_ancestors:
                if until_sequence is None and target == self._active_timeline_id:
                    until_sequence = self._active_sequence
                return tuple(self._effective_events_locked(target, until_sequence))
            self._timeline_row_locked(target)
            limit = self._timeline_tip_locked(target) if until_sequence is None else until_sequence
            rows = self._connection.execute(
                "SELECT * FROM events WHERE timeline_id = ? AND sequence <= ? ORDER BY sequence",
                (target, limit),
            ).fetchall()
            return tuple(self._event_from_row(row) for row in rows)

    def _ensure_writable_locked(self) -> None:
        tip = self._timeline_tip_locked(self._active_timeline_id)
        if self._active_sequence >= tip:
            return
        self._active_timeline_id = self._create_branch_locked(
            self._active_timeline_id, self._active_sequence, None
        )

    def _create_branch_locked(
        self, source_timeline_id: str, source_sequence: int, branch_id: Optional[str]
    ) -> str:
        source_tip = self._timeline_tip_locked(source_timeline_id)
        if source_sequence < 0 or source_sequence > source_tip:
            raise ValueError("branch sequence must be between 0 and the source timeline tip")
        new_id = branch_id or "%s.branch.%s" % (source_timeline_id, uuid.uuid4().hex[:12])
        self._ensure_timeline_locked(new_id, source_timeline_id, source_sequence)
        return new_id

    def create_branch(
        self,
        branch_id: Optional[str] = None,
        *,
        source_timeline_id: Optional[str] = None,
        source_sequence: Optional[int] = None,
    ) -> str:
        with self._lock:
            with self._transaction():
                source = source_timeline_id or self._active_timeline_id
                if source_sequence is None:
                    source_sequence = self._active_sequence if source == self._active_timeline_id else self._timeline_tip_locked(source)
                new_id = self._create_branch_locked(source, source_sequence, branch_id)
            self._active_timeline_id = new_id
            self._active_sequence = int(source_sequence)
            return new_id

    def _existing_event_locked(self, event_id: str) -> Optional[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()

    def _insert_event_locked(self, event: EventEnvelope) -> EventEnvelope:
        existing = self._existing_event_locked(event.event_id)
        payload = _payload_json(event.payload)
        if existing is not None:
            if (
                existing["timeline_id"] != event.timeline_id
                or existing["event_type"] != event.event_type
                or existing["payload_json"] != payload
            ):
                raise IdempotencyConflictError(
                    "event ID %s was already used for a different event" % event.event_id
                )
            return self._event_from_row(existing)
        timeline = self._timeline_row_locked(event.timeline_id)
        last = self._connection.execute(
            "SELECT MAX(sequence) AS maximum FROM events WHERE timeline_id = ?", (event.timeline_id,)
        ).fetchone()
        sequence = max(int(timeline["fork_sequence"]), int(last["maximum"] or 0)) + 1
        self._connection.execute(
            "INSERT INTO events(event_id, timeline_id, sequence, event_type, payload_json, occurred_at) VALUES (?, ?, ?, ?, ?, ?)",
            (event.event_id, event.timeline_id, sequence, event.event_type, payload, event.occurred_at),
        )
        return EventEnvelope(
            event_id=event.event_id,
            timeline_id=event.timeline_id,
            event_type=event.event_type,
            payload=dict(event.payload),
            sequence=sequence,
            occurred_at=event.occurred_at,
        )

    def append_event(self, event: EventEnvelope) -> EventEnvelope:
        with self._lock:
            with self._transaction():
                self._timeline_row_locked(event.timeline_id)
                existing = self._existing_event_locked(event.event_id)
                if existing is not None:
                    result = self._insert_event_locked(event)
                    return result
                target = event.timeline_id
                if target == self._active_timeline_id:
                    self._ensure_writable_locked()
                    target = self._active_timeline_id
                if target != event.timeline_id:
                    event = EventEnvelope(
                        event_id=event.event_id,
                        timeline_id=target,
                        event_type=event.event_type,
                        payload=event.payload,
                        occurred_at=event.occurred_at,
                    )
                result = self._insert_event_locked(event)
            if result.timeline_id == self._active_timeline_id:
                self._active_sequence = result.sequence or self._active_sequence
            return result

    def append(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        event_id: Optional[str] = None,
        occurred_at: Optional[str] = None,
    ) -> EventEnvelope:
        event = EventEnvelope(
            event_id=event_id or str(uuid.uuid4()),
            timeline_id=self.active_timeline_id,
            event_type=event_type,
            payload=payload,
            occurred_at=occurred_at or _now(),
        )
        return self.append_event(event)

    def append_many(self, events: Sequence[EventEnvelope]) -> Tuple[EventEnvelope, ...]:
        events = tuple(events)
        if not events:
            return ()
        with self._lock:
            with self._transaction():
                if any(event.timeline_id != self._active_timeline_id for event in events):
                    raise ValueError("append_many events must target the active timeline")
                self._ensure_writable_locked()
                results = []
                for event in events:
                    if event.timeline_id != self._active_timeline_id:
                        event = EventEnvelope(
                            event_id=event.event_id,
                            timeline_id=self._active_timeline_id,
                            event_type=event.event_type,
                            payload=event.payload,
                            occurred_at=event.occurred_at,
                        )
                    results.append(self._insert_event_locked(event))
            self._active_sequence = results[-1].sequence or self._active_sequence
            return tuple(results)

    def _checkpoint_from_row(self, row: sqlite3.Row) -> TimelineCheckpoint:
        return TimelineCheckpoint(
            checkpoint_id=row["checkpoint_id"],
            timeline_id=row["timeline_id"],
            name=row["name"],
            sequence=row["sequence"],
            kind=row["kind"],
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
        )

    def _checkpoint_locked(self, name: str, timeline_id: Optional[str]) -> sqlite3.Row:
        if timeline_id is None:
            row = self._connection.execute(
                "SELECT * FROM checkpoints WHERE timeline_id = ? AND name = ?",
                (self._active_timeline_id, name),
            ).fetchone()
            if row is not None:
                return row
            row = self._connection.execute(
                "SELECT * FROM checkpoints WHERE name = ? ORDER BY created_at DESC LIMIT 1", (name,)
            ).fetchone()
        else:
            self._timeline_row_locked(timeline_id)
            row = self._connection.execute(
                "SELECT * FROM checkpoints WHERE timeline_id = ? AND name = ?",
                (timeline_id, name),
            ).fetchone()
        if row is None:
            raise LookupError("checkpoint not found: %s" % name)
        return row

    def save(
        self, name: str = "save", *, metadata: Optional[Mapping[str, Any]] = None
    ) -> TimelineCheckpoint:
        if not name:
            raise ValueError("checkpoint name must not be empty")
        with self._lock:
            with self._transaction():
                timeline_id = self._active_timeline_id
                sequence = self._active_sequence
                encoded = _payload_json(metadata or {})
                existing = self._connection.execute(
                    "SELECT checkpoint_id FROM checkpoints WHERE timeline_id = ? AND name = ?",
                    (timeline_id, name),
                ).fetchone()
                if existing is None:
                    checkpoint_id = str(uuid.uuid4())
                    self._connection.execute(
                        "INSERT INTO checkpoints(checkpoint_id, timeline_id, name, sequence, kind, metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (checkpoint_id, timeline_id, name, sequence, "save", encoded, _now()),
                    )
                else:
                    checkpoint_id = existing["checkpoint_id"]
                    self._connection.execute(
                        "UPDATE checkpoints SET sequence = ?, kind = ?, metadata_json = ?, created_at = ? WHERE checkpoint_id = ?",
                        (sequence, "save", encoded, _now(), checkpoint_id),
                    )
                row = self._connection.execute(
                    "SELECT * FROM checkpoints WHERE checkpoint_id = ?", (checkpoint_id,)
                ).fetchone()
            return self._checkpoint_from_row(row)

    def quicksave(
        self, *, name: str = "quicksave", metadata: Optional[Mapping[str, Any]] = None
    ) -> TimelineCheckpoint:
        with self._lock:
            with self._transaction():
                timeline_id = self._active_timeline_id
                sequence = self._active_sequence
                encoded = _payload_json(metadata or {})
                existing = self._connection.execute(
                    "SELECT checkpoint_id FROM checkpoints WHERE timeline_id = ? AND name = ?",
                    (timeline_id, name),
                ).fetchone()
                checkpoint_id = existing["checkpoint_id"] if existing is not None else str(uuid.uuid4())
                if existing is None:
                    self._connection.execute(
                        "INSERT INTO checkpoints(checkpoint_id, timeline_id, name, sequence, kind, metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (checkpoint_id, timeline_id, name, sequence, "quicksave", encoded, _now()),
                    )
                else:
                    self._connection.execute(
                        "UPDATE checkpoints SET sequence = ?, kind = ?, metadata_json = ?, created_at = ? WHERE checkpoint_id = ?",
                        (sequence, "quicksave", encoded, _now(), checkpoint_id),
                    )
                row = self._connection.execute(
                    "SELECT * FROM checkpoints WHERE checkpoint_id = ?", (checkpoint_id,)
                ).fetchone()
            return self._checkpoint_from_row(row)

    def load(self, name: str = "save", *, timeline_id: Optional[str] = None) -> TimelineCheckpoint:
        with self._lock:
            row = self._checkpoint_locked(name, timeline_id)
            self._active_timeline_id = row["timeline_id"]
            self._active_sequence = row["sequence"]
            return self._checkpoint_from_row(row)

    def restore_branch(
        self,
        name: str = "save",
        *,
        branch_id: str,
        timeline_id: Optional[str] = None,
    ) -> TimelineCheckpoint:
        """Restore a checkpoint into a new writable timeline branch.

        A normal ``load`` moves the active cursor onto the checkpoint's
        source timeline. A game save load must instead continue on a new
        branch, otherwise later AI events can be appended to the historical
        save and contaminate another playthrough.
        """

        if not branch_id or not isinstance(branch_id, str):
            raise ValueError("branch_id must be a non-empty string")
        with self._lock:
            with self._transaction():
                row = self._checkpoint_locked(name, timeline_id)
                source_timeline = str(row["timeline_id"])
                source_sequence = int(row["sequence"])
                existing = self._connection.execute(
                    "SELECT timeline_id FROM timelines WHERE timeline_id = ?", (branch_id,)
                ).fetchone()
                if existing is None:
                    self._create_branch_locked(source_timeline, source_sequence, branch_id)
                else:
                    existing_row = self._timeline_row_locked(branch_id)
                    if (
                        existing_row["parent_timeline_id"] != source_timeline
                        or int(existing_row["fork_sequence"]) != source_sequence
                    ):
                        raise ValueError("restore branch already exists with a different origin")
                self._active_timeline_id = branch_id
                self._active_sequence = source_sequence
            return self._checkpoint_from_row(row)

    def quickload(
        self, *, name: str = "quicksave", timeline_id: Optional[str] = None
    ) -> TimelineCheckpoint:
        return self.load(name, timeline_id=timeline_id)

    def save_checkpoint(
        self, name: str = "save", *, metadata: Optional[Mapping[str, Any]] = None
    ) -> TimelineCheckpoint:
        return self.save(name, metadata=metadata)

    def load_checkpoint(
        self, name: str = "save", *, timeline_id: Optional[str] = None
    ) -> TimelineCheckpoint:
        return self.load(name, timeline_id=timeline_id)

    def checkpoints(self, timeline_id: Optional[str] = None) -> Tuple[TimelineCheckpoint, ...]:
        with self._lock:
            target = timeline_id or self._active_timeline_id
            self._timeline_row_locked(target)
            rows = self._connection.execute(
                "SELECT * FROM checkpoints WHERE timeline_id = ? ORDER BY sequence, created_at",
                (target,),
            ).fetchall()
            return tuple(self._checkpoint_from_row(row) for row in rows)
