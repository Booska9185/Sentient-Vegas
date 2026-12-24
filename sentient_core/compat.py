"""Compatibility recorder for the FOSE plugin IPC payloads (MWSE payload shape).

This is intentionally read-only with respect to the game. It records the
canonical event/observation contract beside the existing world data, allowing
the new runtime to be canaried before it replaces the legacy response handler.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping

from fallout3_adapters import MWSEAdapter, OpenMWAdapter

from .memory import MemoryStore
from .models import EventEnvelope
from .snapshot import observations_from_canonical, shadow_scene


def _safe(value: object, default: str) -> str:
    text = str(value or default).strip()
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", text)
    return text[:96] or default


class LegacyRuntimeBridge:
    """Ingest legacy requests into the shared core without altering responses."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or Path.cwd()).resolve()
        self._stores: dict[tuple[str, str], MemoryStore] = {}
        self._lock = threading.RLock()
        self._adapters = {
            "nvse": MWSEAdapter(),
            "fose": MWSEAdapter(),
            "mwse": MWSEAdapter(),
            "openmw": OpenMWAdapter(),
        }

    def _store(self, world_id: str, timeline_id: str) -> MemoryStore:
        key = (world_id, timeline_id)
        with self._lock:
            store = self._stores.get(key)
            if store is None:
                directory = self.root / "Data" / "NVSE" / "Plugins" / "Sentient" / "worlds" / world_id
                directory.mkdir(parents=True, exist_ok=True)
                store = MemoryStore(directory / "sentient_core.db", timeline_id=timeline_id)
                self._stores[key] = store
            return store

    def _canonical_db_path(self, world_id: str) -> Path:
        return (
            self.root
            / "Data"
            / "NVSE"
            / "Plugins"
            / "Sentient"
            / "worlds"
            / world_id
            / "sentient_core.db"
        )

    def _clone_canonical_db(self, source_world_id: str | None, target_world_id: str) -> bool:
        """Clone a source timeline DB once, preserving SQLite WAL state safely."""
        if not source_world_id or source_world_id == target_world_id:
            return False
        source = self._canonical_db_path(_safe(source_world_id, "default"))
        target = self._canonical_db_path(_safe(target_world_id, "default"))
        if not source.exists() or target.exists():
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        source_conn = sqlite3.connect(source, timeout=15.0)
        target_conn = sqlite3.connect(target, timeout=15.0)
        try:
            source_conn.backup(target_conn)
        finally:
            target_conn.close()
            source_conn.close()
        return True

    @staticmethod
    def _payload(value: Mapping[str, Any] | str) -> dict[str, Any] | None:
        if isinstance(value, Mapping):
            return dict(value)
        try:
            decoded = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return None
        return dict(decoded) if isinstance(decoded, Mapping) else None

    @staticmethod
    def _without_chat_vision(payload: dict[str, Any]) -> dict[str, Any]:
        command = str(payload.get("command", "")).lower()
        if command not in {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}:
            return payload
        cleaned = dict(payload)
        for key in ("image", "images", "screenshot", "screenshots", "vision", "vision_frame"):
            cleaned.pop(key, None)
        return cleaned

    @staticmethod
    def _shadow_scene(canonical: Mapping[str, Any], timeline_id: str) -> dict[str, Any]:
        """Core perception decision for this request. Recorded only, never sent to the game."""
        if observations_from_canonical(canonical) is None:
            return {"mode": "none", "npc_ids": [], "reason": "no observation block"}
        try:
            return shadow_scene(canonical, timeline_id=timeline_id)
        except Exception as exc:  # the shadow path must never break ingestion
            return {"error": f"{type(exc).__name__}: {exc}"}

    def ingest(self, payload: Mapping[str, Any] | str, engine: str) -> dict[str, Any] | None:
        raw = self._payload(payload)
        if raw is None:
            return None
        raw = self._without_chat_vision(raw)
        selected_engine = str(engine or raw.get("engine") or raw.get("source") or "nvse").lower()
        adapter = self._adapters.get(selected_engine, self._adapters["nvse"])
        command = str(raw.get("command", "observation"))
        world_id = _safe(raw.get("world_id", raw.get("worldId", "default")), "default")
        parent_world_id = _safe(raw.get("parent_world_id", raw.get("parentWorldId", "")), "")
        source_world_id = None
        if command == "fork":
            source_world_id = _safe(raw.get("old_world_id", raw.get("oldWorldId", "")), "")
            world_id = _safe(raw.get("new_world_id", raw.get("newWorldId", world_id)), world_id)
        elif command in {"save_game", "save_checkpoint", "quicksave", "load_game", "quickload"} and parent_world_id:
            original_parent = raw.get("parent_world_id", raw.get("parentWorldId", ""))
            if (isinstance(original_parent, str) and original_parent == parent_world_id
                    and re.fullmatch(r"world_[A-Za-z0-9_]+", parent_world_id)
                    and parent_world_id != world_id):
                source_world_id = parent_world_id
            if source_world_id and command in {"load_game", "quickload"}:
                try:
                    marker = self._canonical_db_path(source_world_id).parent / ".frozen"
                    if marker.read_text(encoding="utf-8").strip() != "locked":
                        source_world_id = None
                except OSError:
                    source_world_id = None
        if command in {"load_game", "quickload"} and not source_world_id:
            # A fresh/unrecognized checkpoint is a fresh isolated timeline.
            raw.pop("parent_world_id", None)
            raw.pop("parentWorldId", None)
            raw.pop("timeline_id", None)
            raw.pop("session_id", None)
        if source_world_id:
            self._clone_canonical_db(source_world_id, world_id)
        timeline_id = _safe(
            raw.get("timeline_id", raw.get("session_id", source_world_id or world_id)),
            source_world_id or world_id,
        )
        event_id = str(raw.get("event_id") or raw.get("request_id") or raw.get("id") or uuid.uuid4())
        if command in {"dialogue", "record_event", "record_dialogue"} or "reply" in raw or "event" in raw or "prompt" in raw:
            normalized = adapter.normalize_event(raw)
            event_type = str(normalized["event"].get("type") or command)
        else:
            normalized = adapter.normalize_observation(raw)
            event_type = "request." + command
        store = self._store(world_id, timeline_id)
        restored_branch = False
        if command in {"load_game", "quickload"} and source_world_id:
            # A loaded game must continue from the saved checkpoint on a new
            # writable timeline. Moving the cursor onto the historical save
            # timeline would append later dialogue to the past.
            checkpoint_name = _safe(
                raw.get("save_id") or source_world_id or raw.get("world_id"),
                command,
            )
            branch_id = _safe(raw.get("timeline_id") or raw.get("session_id") or world_id, world_id)
            if branch_id == source_world_id:
                branch_id = f"{branch_id}.restore"
            try:
                store.restore_branch(
                    name=checkpoint_name,
                    branch_id=branch_id,
                    timeline_id=source_world_id,
                )
                restored_branch = True
            except (LookupError, KeyError, ValueError):
                # Older worlds may not have a canonical checkpoint yet; keep
                # the legacy handler authoritative for those sessions.
                restored_branch = False
        elif source_world_id and world_id != timeline_id:
            try:
                # The copied DB retains the source root.  The first write in
                # the new game session must become an explicit branch.
                store.create_branch(
                    branch_id=world_id,
                    source_timeline_id=timeline_id,
                    source_sequence=store.active_timeline_tip,
                )
            except (KeyError, ValueError):
                # An already-created branch is safe to reuse after a daemon
                # restart; the event store remains idempotent.
                try:
                    store.load(timeline_id=world_id)
                except LookupError:
                    pass
        core_scene = self._shadow_scene(normalized, store.active_timeline_id)
        try:
            active_tl = store.active_timeline_id
        except LookupError:
            try:
                store.create_branch(branch_id=timeline_id, source_timeline_id='default', source_sequence=0)
            except Exception:
                pass
            active_tl = timeline_id
        try:
            event = store.append_event(EventEnvelope(
                event_id=event_id, timeline_id=active_tl, event_type=event_type,
                payload={"engine": selected_engine, "contract": normalized, "core_scene": core_scene},
            ))
        except LookupError:
            store.create_branch(branch_id=active_tl, source_timeline_id=store.root_timeline_id if hasattr(store, 'root_timeline_id') else 'default', source_sequence=0)
            event = store.append_event(EventEnvelope(
                event_id=event_id, timeline_id=active_tl, event_type=event_type,
                payload={"engine": selected_engine, "contract": normalized, "core_scene": core_scene},
            ))
        if command in {"save_game", "save_checkpoint", "quicksave"}:
            default_name = command if command in {"save_checkpoint", "quicksave"} else raw.get("world_id", command)
            name = _safe(raw.get("save_id") or default_name, command)
            metadata = {
                "engine": selected_engine,
                "request_id": event_id,
                "event_id": event.event_id,
                "canonical": normalized,
            }
            if command in {"save_checkpoint", "quicksave"}:
                store.quicksave(name=name, metadata=metadata)
            else:
                store.save(name=name, metadata=metadata)
        elif command in {"load_game", "quickload"} and source_world_id and not restored_branch:
            name = _safe(raw.get("save_id", raw.get("world_id", command)), command)
            try:
                store.quickload(name=name) if command == "quickload" else store.load(name=name)
            except LookupError:
                # The legacy save handler remains authoritative during canarying.
                pass
        # The live IPC bridge consumes this normalized contract immediately so
        # the legacy prompt/environment path and the canonical event store see
        # one identical observation.  The event store remains authoritative;
        # this return value is only the short-lived handoff to the daemon.
        return {
            "event_id": event.event_id,
            "timeline_id": event.timeline_id,
            "event_type": event.event_type,
            "canonical": normalized,
            "core_scene": core_scene,
        }

    def close(self) -> None:
        with self._lock:
            for store in self._stores.values():
                store.close()
            self._stores.clear()

