"""Local Web Control Panel on 127.0.0.1.

Provides the single management interface for Sentient Fallout New Vegas while the game is
running or closed:
- Saves & Timelines: every world/save with its AI checkpoints, branches, active branch,
  restore branch, and delete branch.
- Memories & Bios: each NPC's and creature's memory, sticky bio, stable name, canon
  Fallout3.esm and DLC lore (2,282 named NPCs), and voice profile, readable and correctable.
- World: factions (from data/esm_factions.csv), rumors, organic quests, and player history.
- Settings: local or cloud model, model address, voices, microphone, hotkeys, debug switch.
- Status: Sentient connected, current memory timeline, voice ready, mic ready, nearby actors.
- Diagnostics: recent errors and logs, hidden in the UI until deliberately opened.

Standard library only; bound strictly to 127.0.0.1.
"""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; the "Ask the DM" page at /dm) ---
try:
    from . import npc_dm_web as _npc_dm_web
except Exception:  # without the engine the panel is exactly as before
    _npc_dm_web = None
# --- end npc-engine ---
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlparse

import prompt_generator
from . import gameplay
from .http_local import urlopen_local
from .memory import MemoryStore
from .settings import debug_enabled, read_setting
from .worldbuilding import QuestSeed


DEFAULT_HOTKEYS = {
    # Keep Sentient controls off normal New Vegas gameplay keys.  In
    # particular, V is VATS and must never be used for microphone capture.
    "HOTKEY_TALK": "F6",
    "MICROPHONE_HOTKEY": "F7",
    "HOTKEY_LISTEN": "F8",
    "HOTKEY_DESCRIBE": "F10",
    "HOTKEY_ACCEPT": "Y",
    "HOTKEY_DECLINE": "N",
}

UNSAFE_GAMEPLAY_HOTKEYS = frozenset({"V"})
MAX_POST_BODY_BYTES = 1_048_576


_NATIVE_KEYS = {
    "HOTKEY_TALK": ("talk", "K"), "MICROPHONE_HOTKEY": ("mic", "V"),
    "HOTKEY_LISTEN": ("listen", "L"), "HOTKEY_DESCRIBE": ("describe", "O"),
    "HOTKEY_ACCEPT": ("accept", "Y"), "HOTKEY_DECLINE": ("decline", "N"),
}


def _native_key(disk, key, default):
    alias, letter = _NATIVE_KEYS[key]
    for name in (key,):
        default = _normalize_hotkey(disk.get(name) or disk.get(letter), default)
    return default


def _normalize_hotkey(raw: object, default: str) -> str:
    """Same token set as FalloutNVAIChat ParseVirtualKey (full names, not first letter)."""
    s = re.sub(r"[\s_-]+", "", str(raw or "").strip().upper())
    if s.startswith("VK"):
        s = s[2:]
    if s in UNSAFE_GAMEPLAY_HOTKEYS:
        return default
    if len(s) == 1 and (s.isalpha() or s.isdigit()):
        return s
    if s in {"GRAVE", "TILDE", "OEM3", "`", "~"}:
        return "GRAVE"
    if s.startswith("NUMPAD") and len(s) == 7 and s[6].isdigit():
        return f"NUMPAD{s[6]}"
    if s.startswith("F") and s[1:].isdigit():
        n = int(s[1:])
        if 1 <= n <= 24:
            return f"F{n}"
    return default

EDITABLE_SETTING_KEYS = (
    "API_PROVIDER",
    "LOCAL_LLM_URL",
    "LOCAL_LLM_MODEL",
    "PRIMARY_MODEL",
    "FALLBACK_MODEL",
    "LIGHTWEIGHT_MODEL",
    "MIC_ENABLED",
    "VOICE_OUTPUT_ENABLED",
    "AMBIENT_BARKS_ENABLED",
    "WHISPER_SERVER_URL",
    "XTTS_SERVICE_URL",
    "SENTIENT_DEBUG",
    "HOTKEY_TALK",
    "MICROPHONE_HOTKEY",
    "HOTKEY_LISTEN",
    "HOTKEY_DESCRIBE",
    "HOTKEY_ACCEPT",
    "HOTKEY_DECLINE",
    *gameplay.GAMEPLAY_SETTINGS.keys(),
)


def _safe_id(value: object, default: str = "default") -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or default).strip())
    return text[:96] or default


def _voice_profile_for(race: str, gender: str, npc_id: str = "") -> str:
    """The clone-server voice the game will use for this NPC (same resolver as voice_adapter)."""
    try:
        import voice_adapter
        clip = voice_adapter.resolve_speaker(race, gender, npc_id=npc_id)
        return Path(clip).stem if clip else "subtitles only (no voice clips yet)"
    except Exception:
        return "fnv_femaleadult01default" if str(gender or "").lower().startswith("f") else "fnv_maleadult01default"


class ControlPanelBackend:
    """Data & state operations backing the 127.0.0.1 Web Control Panel."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or Path.cwd()).resolve()
        self._lock = threading.RLock()
        self._active_world_override: str | None = None
        self._assets = None

    @property
    def assets(self):
        if self._assets is None:
            from .game_assets import GameAssets
            self._assets = GameAssets(self.root)
        return self._assets

    @property
    def worlds_dir(self) -> Path:
        return self.root / "Data" / "NVSE" / "Plugins" / "Sentient" / "worlds"

    # ---- live map (world + local) from the player's load order and the 1 s pose feed ----
    @property
    def live_map(self):
        from . import live_map
        return live_map.service(self.root, self.root / "Data" / "NVSE" / "Plugins" / "Sentient" / "map_cache")

    def _live_pose(self) -> dict[str, Any]:
        from . import live_map
        data = live_map.read_pose(self.worlds_dir / ".live_pose.json")
        if not data.get("pose"):  # no feed yet (older plugin or game closed): fall back to the last snapshot
            env = self._read_json_file(self.worlds_dir / self.active_world_id() / "environment.json") or {}
            player = env.get("player") if isinstance(env, Mapping) else None
            pose = player.get("pose") if isinstance(player, Mapping) else None
            if isinstance(pose, Mapping):
                data = {"pose": dict(pose), "actors": [], "at": 0}
        return data

    def _named_map_actors(self, actors: Any) -> list[Any]:
        names = self._assigned_actor_names()
        named: list[Any] = []
        for raw in actors or []:
            if not isinstance(raw, Mapping):
                named.append(raw)
                continue
            actor = dict(raw)
            actor["name"] = self._display_actor_name(actor, names)
            named.append(actor)
        return named

    def get_map(self) -> dict[str, Any]:
        lm = self.live_map
        feed = self._live_pose()
        pose = feed.get("pose") or {}
        out: dict[str, Any] = {"status": lm.status(), "pose": pose or None, "actors": self._named_map_actors(feed.get("actors") or []),
                               "age": round(time.time() - float(feed.get("at") or 0), 1) if feed.get("at") else None}
        if lm.ready():
            from . import live_map
            who = live_map.character_key(self.active_world_id())
            if pose:
                lm.note_pose(pose, who, self.worlds_dir / ".map_seen.json")
            else:
                lm.load_seen(self.worlds_dir / ".map_seen.json")
            out["place"] = lm.place_name(pose) if pose else None
            out["world"] = lm.world_view(pose, who)
        return out

    def get_map_local(self) -> dict[str, Any]:
        lm = self.live_map
        if not lm.ready():
            return {"status": lm.status()}
        pose = self._live_pose().get("pose") or {}
        return lm.local_view(pose) or {"mode": "none"}

    def get_map_ground(self, world: str, gx: int, gy: int) -> Optional[bytes]:
        pose = self._live_pose().get("pose") or {}
        return self.live_map.ground_tile(pose, world, gx, gy)

    @property
    def config_dir(self) -> Path:
        return self.root / "Data" / "NVSE" / "Plugins" / "Sentient" / "config"

    def _assigned_actor_names(self) -> dict[str, str]:
        path = self.worlds_dir.parent / "actor_names.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        raw = data.get("names") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return {}
        return {str(key).lower(): str(value) for key, value in raw.items() if key and value}

    def _display_actor_name(self, ent: Mapping[str, Any], names: dict[str, str]) -> str:
        vanilla = str(ent.get("name") or "Unknown")
        ref = str(ent.get("refId") or ent.get("instance_id") or "").lower().removeprefix("0x")
        base = str(ent.get("base") or ent.get("id") or "").lower().removeprefix("0x")
        # The live map puts the reference form in id and has no refId. character_names is also keyed by that ref alone.
        pose_id = str(ent.get("id") or "").lower().removeprefix("0x")
        keys = []
        if base and ref:
            keys.append(f"{base}#{ref}")
        if ref:
            keys.append(ref)
        elif pose_id:
            keys.append(pose_id)
        for key in keys:
            shown = names.get(key) or ""
            if shown:
                return shown
        return vanilla

    @property
    def env_path(self) -> Path:
        return self.root / ".env"

    @staticmethod
    def _world_last_activity(wdir: Path) -> float:
        latest = wdir.stat().st_mtime
        for fname in ("environment.json", "fallout3_ai.db", "sentient_core.db"):
            fp = wdir / fname
            if fp.exists():
                try:
                    latest = max(latest, fp.stat().st_mtime)
                except OSError:
                    pass
        return latest

    def _list_world_dirs(self) -> list[Path]:
        if not self.worlds_dir.exists():
            return []
        dirs = [
            p for p in self.worlds_dir.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        ]
        dirs.sort(key=self._world_last_activity, reverse=True)
        return dirs

    def active_world_id(self) -> str:
        with self._lock:
            if self._active_world_override:
                return self._active_world_override
        marker_path = self.worlds_dir / ".active_world.json"
        if marker_path.exists():
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                wid = str(marker.get("world_id") or "").strip()
                if wid and (self.worlds_dir / wid).is_dir():
                    return wid
            except Exception:
                pass
        dirs = self._list_world_dirs()
        for d in dirs:
            if d.name != "default" and not (d / ".frozen").exists():
                return d.name
        for d in dirs:
            if d.name != "default":
                return d.name
        return dirs[0].name if dirs else "default"

    def _probe_url(self, url: str, timeout: float = 0.6) -> bool:
        if not url:
            return False
        try:
            with urlopen_local(url, timeout=timeout) as resp:
                return 200 <= getattr(resp, "status", 200) < 500
        except Exception:
            return False

    def get_settings(self) -> dict[str, Any]:
        env_file = self.env_path if self.env_path.exists() else (self.root / "env_template.txt")
        values: dict[str, str] = {}
        for key in EDITABLE_SETTING_KEYS:
            if key in DEFAULT_HOTKEYS:
                continue  # native LoadConfig reads only hotkeys.json
            val = read_setting(key, environ={}, env_path=env_file)
            if val is not None:
                values[key] = val
        hk_path = self.config_dir / "hotkeys.json"
        if hk_path.exists():
            try:
                disk = json.loads(hk_path.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    for hk, default_val in DEFAULT_HOTKEYS.items():
                        values[hk] = _native_key(disk, hk, default_val)
            except (OSError, json.JSONDecodeError):
                pass
        for hk, default_val in DEFAULT_HOTKEYS.items():
            values.setdefault(hk, default_val)
        values.setdefault("API_PROVIDER", "local")
        values.setdefault("LOCAL_LLM_URL", "http://127.0.0.1:1234/v1")
        values.setdefault("LOCAL_LLM_MODEL", "google/gemma-4-e2b")
        values.setdefault("PRIMARY_MODEL", "gemini-3.1-flash-lite")
        values.setdefault("FALLBACK_MODEL", "gemini-3.1-flash-lite")
        values.setdefault("LIGHTWEIGHT_MODEL", "google/gemma-4-e2b")
        values.setdefault("MIC_ENABLED", "true")
        values.setdefault("VOICE_OUTPUT_ENABLED", "false")
        values.setdefault("AMBIENT_BARKS_ENABLED", "true")
        values.setdefault("WHISPER_SERVER_URL", "http://127.0.0.1:8080")
        values.setdefault("XTTS_SERVICE_URL", "http://127.0.0.1:8021")
        values.setdefault("SENTIENT_DEBUG", "1" if debug_enabled(env_path=env_file) else "0")
        for gp_key in gameplay.GAMEPLAY_SETTINGS:
            values[gp_key] = gameplay.get(gp_key, env_path=env_file)
        return {"settings": values, "gameplay_meta": gameplay.GAMEPLAY_SETTINGS}

    def sync_engine_config(self) -> None:
        """Write config/gameplay.json from the current .env for the xNVSE plugin."""
        env_file = self.env_path if self.env_path.exists() else (self.root / "env_template.txt")
        gameplay.write_engine_config(self.config_dir, env_path=env_file)

    def update_settings(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            clean_updates: dict[str, str] = {}
            for key in EDITABLE_SETTING_KEYS:
                if key in updates and updates[key] is not None:
                    val = str(updates[key]).strip().replace("\r", "").replace("\n", "")
                    if key.startswith("HOTKEY_") or key == "MICROPHONE_HOTKEY":
                        val = _normalize_hotkey(val, DEFAULT_HOTKEYS.get(key, "NUMPAD1"))
                    clean_updates[key] = val

            if not self.env_path.exists():
                template = self.root / "env_template.txt"
                if template.exists():
                    shutil.copyfile(template, self.env_path)
                else:
                    self.env_path.write_text("", encoding="utf-8")

            lines = self.env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            seen: set[str] = set()
            out_lines: list[str] = []
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("#"):
                    # Uncomment if the commented line defines a key being updated
                    uncommented = stripped.lstrip("#").strip()
                    name, sep, _ = uncommented.partition("=")
                    k = name.strip()
                    if sep and k in clean_updates and k not in seen:
                        out_lines.append(f"{k}={clean_updates[k]}")
                        seen.add(k)
                        continue
                name, sep, _ = line.partition("=")
                k = name.strip()
                if sep and k in clean_updates:
                    out_lines.append(f"{k}={clean_updates[k]}")
                    seen.add(k)
                else:
                    out_lines.append(line)

            for k, v in clean_updates.items():
                if k not in seen:
                    out_lines.append(f"{k}={v}")

            self.env_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

            existing: dict[str, str] = {}
            hk_path = self.config_dir / "hotkeys.json"
            if hk_path.exists():
                try:
                    loaded = json.loads(hk_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing = {str(k): str(v) for k, v in loaded.items()}
                except (OSError, json.JSONDecodeError):
                    existing = {}
            hotkeys_payload = {
                **{k: v for k, v in existing.items() if not any(k in pair for pair in _NATIVE_KEYS.values())},
                **{hk: _normalize_hotkey(
                    clean_updates.get(hk) or _native_key(existing, hk, default_val),
                    default_val,
                )
                for hk, default_val in DEFAULT_HOTKEYS.items()}
            }
            self.config_dir.mkdir(parents=True, exist_ok=True)
            hk_path.write_text(json.dumps(hotkeys_payload, indent=2) + "\n", encoding="utf-8")
            debug_enabled(env_path=self.env_path, refresh=True)
            gameplay.write_engine_config(self.config_dir, env_path=self.env_path)
            return {"status": "ok", "settings": self.get_settings()["settings"]}

    def get_status(self, *, probe_services: bool = False) -> dict[str, Any]:
        settings = self.get_settings()["settings"]
        active_world = self.active_world_id()
        ready_file = self.root / "daemon_ready.json"
        sup_file = self.root / "supervisor_status.json"
        ready_data = {}
        sup_data = {}
        if ready_file.exists():
            try:
                ready_data = json.loads(ready_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        if sup_file.exists():
            try:
                sup_data = json.loads(sup_file.read_text(encoding="utf-8"))
            except Exception:
                pass

        nearby_actors: list[dict[str, Any]] = []
        active_cell = "Unknown"
        weather = None
        game_time = None
        player_summary: dict[str, Any] = {}
        env_json = self.worlds_dir / active_world / "environment.json"
        if env_json.exists():
            try:
                env_data = json.loads(env_json.read_text(encoding="utf-8", errors="ignore"))
                p_obj = env_data.get("player") if isinstance(env_data.get("player"), Mapping) else {}
                active_cell = str(
                    env_data.get("active_cell")
                    or p_obj.get("cell")
                    or "Unknown"
                )
                weather = env_data.get("weather") or p_obj.get("weather")
                game_time = env_data.get("game_time") or p_obj.get("game_time")
                if p_obj:
                    player_summary = {
                        "name": p_obj.get("name"),
                        "race": p_obj.get("race"),
                        "gender": p_obj.get("gender"),
                        "class": p_obj.get("class"),
                        "level": p_obj.get("level"),
                        "bounty": p_obj.get("bounty"),
                        "reputation": p_obj.get("reputation"),
                        "karma": p_obj.get("karma"),
                        "is_sneaking": p_obj.get("is_sneaking"),
                        "health": p_obj.get("health"),
                        "magicka": p_obj.get("magicka"),
                        "fatigue": p_obj.get("fatigue"),
                        "factions": p_obj.get("factions"),
                        "skill_count": len(p_obj.get("skills") or {}) if isinstance(p_obj.get("skills"), Mapping) else 0,
                        "attribute_count": len(p_obj.get("attributes") or {}) if isinstance(p_obj.get("attributes"), Mapping) else 0,
                        "stats": p_obj.get("stats") if isinstance(p_obj.get("stats"), Mapping) else {},
                    }
                assigned_names = self._assigned_actor_names()
                for ent in env_data.get("nearby_entities") or []:
                    if not isinstance(ent, Mapping):
                        continue
                    actor_type = str(ent.get("entityType") or ent.get("type") or "").strip().lower()
                    if actor_type not in ("npc", "creature"):
                        continue
                    nearby_actors.append({
                        "id": ent.get("refId") or ent.get("id", ""),
                        "name": self._display_actor_name(ent, assigned_names),
                        "type": "NPC" if actor_type == "npc" else "Creature",
                        "distance": ent.get("distance"),
                    })
            except Exception:
                pass

        # Unnamed exterior cells only carry the worldspace name; name the spot from the nearest map marker.
        try:
            lm = self.live_map
            if lm.ready():
                pose = self._live_pose().get("pose") or {}
                place = lm.place_name(pose) if pose else None
                world = str(pose.get("world_name") or "").strip().lower()
                if place and active_cell.strip().lower() in ("unknown", "", world, "the " + world, "mojave wasteland", "the mojave wasteland"):
                    active_cell = place
        except Exception:
            pass

        llm_url = settings.get("LOCAL_LLM_URL", "http://127.0.0.1:1234/v1").rstrip("/")
        whisper_url = settings.get("WHISPER_SERVER_URL", "http://127.0.0.1:8080").rstrip("/")
        xtts_url = settings.get("XTTS_SERVICE_URL", "http://127.0.0.1:8021").rstrip("/")

        llm_ready = self._probe_url(f"{llm_url}/models") if probe_services else True
        mic_ready = (
            self._probe_url(whisper_url) if probe_services else (settings.get("MIC_ENABLED", "true").lower() == "true")
        )
        voice_ready = (
            self._probe_url(xtts_url)
            if probe_services
            else (settings.get("VOICE_OUTPUT_ENABLED", "false").lower() == "true")
        )

        return {
            "connected": True,
            "daemon_ready": bool(ready_data),
            "daemon": ready_data,
            "supervisor": sup_data,
            "provider": settings.get("API_PROVIDER", "local"),
            "model": (
                settings.get("LOCAL_LLM_MODEL", "google/gemma-4-e2b")
                if settings.get("API_PROVIDER", "local") == "local"
                else settings.get("PRIMARY_MODEL", "gemini-2.5-flash")
            ),
            "llm_ready": llm_ready,
            "mic_enabled": settings.get("MIC_ENABLED", "true").lower() == "true",
            "mic_ready": mic_ready,
            "voice_enabled": settings.get("VOICE_OUTPUT_ENABLED", "false").lower() == "true",
            "voice_ready": voice_ready,
            "active_world_id": active_world,
            "snapshot_at": self._snapshot_at(env_json) if player_summary else None,
            "active_cell": active_cell,
            "weather": weather,
            "game_time": game_time,
            "player": player_summary,
            "nearby_actors": nearby_actors[:15],
            "canon_npc_count": len(prompt_generator.CANONICAL_NPC_LORE),
        }

    def get_timelines(self) -> dict[str, Any]:
        active_world = self.active_world_id()
        worlds_out: list[dict[str, Any]] = []

        for wdir in self._list_world_dirs():
            wid = wdir.name
            core_db = wdir / "sentient_core.db"
            legacy_db = wdir / "fallout3_ai.db"
            branches: list[dict[str, Any]] = []
            checkpoints: list[dict[str, Any]] = []
            event_count = 0
            active_timeline_id = wid

            if core_db.exists():
                try:
                    conn = sqlite3.connect(core_db, timeout=5.0)
                    conn.row_factory = sqlite3.Row
                    try:
                        t_rows = conn.execute(
                            "SELECT timeline_id, parent_timeline_id, fork_sequence, created_at FROM timelines ORDER BY created_at"
                        ).fetchall()
                        for r in t_rows:
                            branches.append({
                                "timeline_id": r["timeline_id"],
                                "parent_timeline_id": r["parent_timeline_id"],
                                "fork_sequence": r["fork_sequence"],
                                "created_at": r["created_at"],
                            })
                        if branches:
                            active_timeline_id = branches[-1]["timeline_id"]
                        c_rows = conn.execute(
                            "SELECT checkpoint_id, timeline_id, name, sequence, kind, created_at FROM checkpoints ORDER BY created_at DESC"
                        ).fetchall()
                        for r in c_rows:
                            checkpoints.append({
                                "checkpoint_id": r["checkpoint_id"],
                                "timeline_id": r["timeline_id"],
                                "name": r["name"],
                                "sequence": r["sequence"],
                                "kind": r["kind"],
                                "created_at": r["created_at"],
                            })
                        ev_row = conn.execute("SELECT COUNT(*) AS cnt FROM events").fetchone()
                        event_count = int(ev_row["cnt"] or 0) if ev_row else 0
                    finally:
                        conn.close()
                except Exception:
                    pass

            npc_count = 0
            if legacy_db.exists():
                try:
                    conn = sqlite3.connect(legacy_db, timeout=5.0)
                    try:
                        tables = {
                            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                        }
                        if "character_memory" in tables:
                            row = conn.execute("SELECT COUNT(DISTINCT npc_id) FROM character_memory").fetchone()
                            npc_count = int(row[0] or 0) if row else 0
                        if npc_count == 0 and "npc_memories" in tables:
                            row = conn.execute("SELECT COUNT(*) FROM npc_memories").fetchone()
                            npc_count = int(row[0] or 0) if row else 0
                    finally:
                        conn.close()
                except Exception:
                    pass
            elif (wdir / "NPCs").is_dir():
                npc_count = len(list((wdir / "NPCs").iterdir()))

            worlds_out.append({
                "world_id": wid,
                "is_active": wid == active_world,
                "active_timeline_id": active_timeline_id,
                "updated_at": datetime.fromtimestamp(wdir.stat().st_mtime, tz=timezone.utc).isoformat(),
                "event_count": event_count,
                "npc_memory_count": npc_count,
                "branches": branches,
                "checkpoints": checkpoints,
            })

        return {
            "active_world_id": active_world,
            "worlds": worlds_out,
        }

    def restore_timeline_branch(
        self,
        world_id: str,
        checkpoint_name: str = "",
        timeline_id: str = "",
        branch_id: str = "",
    ) -> dict[str, Any]:
        wid = _safe_id(world_id)
        wdir = self.worlds_dir / wid
        if not wdir.exists():
            raise LookupError(f"World '{wid}' does not exist")

        core_db = wdir / "sentient_core.db"
        restored_timeline = timeline_id or wid
        restored_seq = 0

        if core_db.exists():
            store = MemoryStore(str(core_db), timeline_id=timeline_id or wid)
            try:
                if checkpoint_name:
                    new_branch = _safe_id(branch_id or f"{wid}.restored.{int(datetime.now().timestamp())}")
                    cp = store.restore_branch(
                        name=checkpoint_name,
                        branch_id=new_branch,
                        timeline_id=timeline_id or None,
                    )
                    restored_timeline = store.active_timeline_id
                    restored_seq = cp.sequence
                elif timeline_id:
                    store.load(timeline_id=timeline_id)
                    restored_timeline = store.active_timeline_id
                    restored_seq = store.active_sequence
            finally:
                store.close()

        with self._lock:
            self._active_world_override = wid

        return {
            "status": "restored",
            "active_world_id": wid,
            "active_timeline_id": restored_timeline,
            "sequence": restored_seq,
        }

    def delete_timeline_branch(self, world_id: str, timeline_id: str = "") -> dict[str, Any]:
        wid = _safe_id(world_id)
        if wid == "default" and not timeline_id:
            raise ValueError("Cannot delete the default root world directory")
        wdir = self.worlds_dir / wid
        if not wdir.exists():
            raise LookupError(f"World '{wid}' not found")

        if timeline_id:
            core_db = wdir / "sentient_core.db"
            if core_db.exists():
                conn = sqlite3.connect(core_db, timeout=5.0)
                try:
                    conn.execute("PRAGMA foreign_keys = OFF")
                    conn.execute("DELETE FROM checkpoints WHERE timeline_id = ?", (timeline_id,))
                    conn.execute("DELETE FROM events WHERE timeline_id = ?", (timeline_id,))
                    conn.execute("DELETE FROM timelines WHERE timeline_id = ?", (timeline_id,))
                    conn.commit()
                finally:
                    conn.close()
            return {"status": "deleted_branch", "world_id": wid, "timeline_id": timeline_id}

        shutil.rmtree(wdir, ignore_errors=True)
        with self._lock:
            if self._active_world_override == wid:
                self._active_world_override = None
        return {"status": "deleted_world", "world_id": wid}

    def get_memories(self, world_id: str = "", query: str = "") -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        legacy_db = wdir / "fallout3_ai.db"
        records: dict[str, dict[str, Any]] = {}

        if legacy_db.exists():
            try:
                conn = sqlite3.connect(legacy_db, timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    tables = {
                        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "character_memory" in tables:
                        for row in conn.execute(
                            "SELECT npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries FROM character_memory"
                        ).fetchall():
                            nid = str(row["npc_id"])
                            try:
                                st = json.loads(row["short_term"]) if row["short_term"] else []
                            except Exception:
                                st = []
                            try:
                                ic = json.loads(row["intermediate_chunks"]) if row["intermediate_chunks"] else []
                            except Exception:
                                ic = []
                            try:
                                pe = json.loads(row["permanent_entries"]) if row["permanent_entries"] else []
                            except Exception:
                                pe = []
                            records[nid] = {
                                "npc_id": nid,
                                "short_term": st,
                                "intermediate_chunks": ic,
                                "long_term_summary": str(row["long_term_summary"] or ""),
                                "permanent_entries": pe,
                                "personality_summary": "",
                                "long_term_goals": "",
                            }
                    if "character_personality" in tables:
                        for row in conn.execute(
                            "SELECT npc_id, personality_summary, long_term_goals FROM character_personality"
                        ).fetchall():
                            nid = str(row["npc_id"])
                            rec = records.setdefault(nid, {
                                "npc_id": nid,
                                "short_term": [],
                                "intermediate_chunks": [],
                                "long_term_summary": "",
                                "permanent_entries": [],
                            })
                            rec["personality_summary"] = str(row["personality_summary"] or "")
                            rec["long_term_goals"] = str(row["long_term_goals"] or "")
                    if "npc_memories" in tables:
                        for row in conn.execute("SELECT npc_id, data_json FROM npc_memories").fetchall():
                            nid = str(row["npc_id"])
                            if nid in records:
                                continue
                            try:
                                mem = json.loads(row["data_json"])
                            except Exception:
                                mem = {}
                            records[nid] = {
                                "npc_id": nid,
                                "short_term": mem.get("short_term") or [],
                                "intermediate_chunks": mem.get("intermediate_chunks") or [],
                                "long_term_summary": mem.get("long_term_summary") or "",
                                "permanent_entries": mem.get("permanent_entries") or [],
                                "personality_summary": "",
                                "long_term_goals": "",
                            }
                    if "npc_personalities" in tables:
                        for row in conn.execute("SELECT npc_id, summary, goals FROM npc_personalities").fetchall():
                            nid = str(row["npc_id"])
                            rec = records.setdefault(nid, {
                                "npc_id": nid,
                                "short_term": [],
                                "intermediate_chunks": [],
                                "long_term_summary": "",
                                "permanent_entries": [],
                            })
                            if not rec.get("personality_summary"):
                                rec["personality_summary"] = str(row["summary"] or "")
                            if not rec.get("long_term_goals"):
                                rec["long_term_goals"] = str(row["goals"] or "")
                finally:
                    conn.close()
            except Exception:
                pass

        npcs_dir = wdir / "NPCs"
        if npcs_dir.is_dir():
            for mf in npcs_dir.glob("*_memory.json"):
                nid = mf.name[: -len("_memory.json")]
                if nid not in records:
                    try:
                        mem = json.loads(mf.read_text(encoding="utf-8", errors="ignore"))
                    except Exception:
                        mem = {}
                    records[nid] = {
                        "npc_id": nid,
                        "short_term": mem.get("short_term") or [],
                        "intermediate_chunks": mem.get("intermediate_chunks") or [],
                        "long_term_summary": mem.get("long_term_summary") or "",
                        "permanent_entries": mem.get("permanent_entries") or [],
                        "personality_summary": "",
                        "long_term_goals": "",
                    }
            for pf in npcs_dir.glob("*_personality.json"):
                nid = pf.name[: -len("_personality.json")]
                try:
                    pers = json.loads(pf.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    pers = {}
                rec = records.setdefault(nid, {
                    "npc_id": nid,
                    "short_term": [],
                    "intermediate_chunks": [],
                    "long_term_summary": "",
                    "permanent_entries": [],
                })
                if not rec.get("personality_summary"):
                    rec["personality_summary"] = str(pers.get("personality_summary") or "")
                if not rec.get("long_term_goals"):
                    rec["long_term_goals"] = str(pers.get("long_term_goals") or "")

        q_low = str(query or "").strip().lower()
        actors_out: list[dict[str, Any]] = []

        for nid, rec in sorted(records.items()):
            canon = prompt_generator.get_canonical_npc_lore(nid) or {}
            display_name = canon.get("name") or nid.replace("_", " ").title()
            if q_low and q_low not in nid.lower() and q_low not in display_name.lower():
                continue
            race = "Caucasian"
            gender = "Male"
            details = str(canon.get("home_details") or "")
            for r_candidate in ("African American", "Caucasian", "Asian", "Hispanic", "Ghoul", "Super Mutant"):
                if r_candidate.lower() in details.lower():
                    race = r_candidate
                    break
            if "female" in details.lower():
                gender = "Female"
            actors_out.append({
                **rec,
                "display_name": display_name,
                "voice_profile": _voice_profile_for(race, gender, nid),
                "canon": canon,
            })

        # Also support searching the New Vegas canon index even before first conversation
        if q_low and len(actors_out) < 25:
            seen_ids = {a["npc_id"].lower() for a in actors_out}
            for key, canon in prompt_generator.CANONICAL_NPC_LORE.items():
                nid = str(canon.get("npc_id") or key).lower()
                name = str(canon.get("name") or key)
                if nid in seen_ids:
                    continue
                if q_low in nid or q_low in name.lower() or q_low in str(canon.get("cell", "")).lower():
                    seen_ids.add(nid)
                    details = str(canon.get("home_details") or "")
                    gender = "Female" if "female" in details.lower() else "Male"
                    race = "Caucasian"
                    for r_candidate in ("African American", "Caucasian", "Asian", "Hispanic", "Ghoul", "Super Mutant"):
                        if r_candidate.lower() in details.lower():
                            race = r_candidate
                            break
                    actors_out.append({
                        "npc_id": nid,
                        "display_name": name,
                        "short_term": [],
                        "intermediate_chunks": [],
                        "long_term_summary": "",
                        "permanent_entries": [],
                        "personality_summary": str(canon.get("home_details") or ""),
                        "long_term_goals": f"Maintain station at {canon.get('residence') or canon.get('cell') or 'the Mojave Wasteland'}.",
                        "voice_profile": _voice_profile_for(race, gender, nid),
                        "canon": canon,
                    })
                    if len(actors_out) >= 40:
                        break

        return {
            "world_id": wid,
            "actors": actors_out,
        }

    def update_memory(
        self,
        world_id: str,
        npc_id: str,
        *,
        personality_summary: str | None = None,
        long_term_goals: str | None = None,
        long_term_summary: str | None = None,
        permanent_entries: list[str] | None = None,
    ) -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        nid = _safe_id(npc_id, "npc").lower()
        wdir = self.worlds_dir / wid
        npcs_dir = wdir / "NPCs"
        npcs_dir.mkdir(parents=True, exist_ok=True)
        legacy_db = wdir / "fallout3_ai.db"

        mem_file = npcs_dir / f"{nid}_memory.json"
        pers_file = npcs_dir / f"{nid}_personality.json"

        mem_data = {
            "short_term": [],
            "intermediate_chunks": [],
            "long_term_summary": "",
            "permanent_entries": [],
        }
        if mem_file.exists():
            try:
                mem_data.update(json.loads(mem_file.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                pass

        pers_data = {"personality_summary": "", "long_term_goals": ""}
        if pers_file.exists():
            try:
                pers_data.update(json.loads(pers_file.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                pass

        conn = sqlite3.connect(legacy_db, timeout=10.0)
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS character_memory (
                    world_id TEXT, npc_id TEXT,
                    long_term_summary TEXT, intermediate_chunks TEXT,
                    short_term TEXT, permanent_entries TEXT,
                    PRIMARY KEY (world_id, npc_id))"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS character_personality (
                    world_id TEXT, npc_id TEXT,
                    personality_summary TEXT, long_term_goals TEXT,
                    initialized INTEGER DEFAULT 1,
                    PRIMARY KEY (world_id, npc_id))"""
            )
            conn.execute("CREATE TABLE IF NOT EXISTS npc_memories (npc_id TEXT PRIMARY KEY, data_json TEXT)")
            conn.execute("CREATE TABLE IF NOT EXISTS npc_personalities (npc_id TEXT PRIMARY KEY, summary TEXT, goals TEXT)")

            c_row = conn.execute(
                "SELECT long_term_summary, intermediate_chunks, short_term, permanent_entries FROM character_memory WHERE npc_id = ? ORDER BY (world_id = ?) DESC LIMIT 1",
                (nid, wid),
            ).fetchone()
            if c_row:
                mem_data["long_term_summary"] = str(c_row[0] or "")
                try:
                    mem_data["intermediate_chunks"] = json.loads(c_row[1]) if c_row[1] else []
                except Exception:
                    pass
                try:
                    mem_data["short_term"] = json.loads(c_row[2]) if c_row[2] else []
                except Exception:
                    pass
                try:
                    mem_data["permanent_entries"] = json.loads(c_row[3]) if c_row[3] else []
                except Exception:
                    pass
            else:
                row = conn.execute("SELECT data_json FROM npc_memories WHERE npc_id = ?", (nid,)).fetchone()
                if row and row[0]:
                    try:
                        mem_data.update(json.loads(row[0]))
                    except Exception:
                        pass

            cp_row = conn.execute(
                "SELECT personality_summary, long_term_goals FROM character_personality WHERE npc_id = ? ORDER BY (world_id = ?) DESC LIMIT 1",
                (nid, wid),
            ).fetchone()
            if cp_row:
                pers_data["personality_summary"] = str(cp_row[0] or pers_data["personality_summary"])
                pers_data["long_term_goals"] = str(cp_row[1] or pers_data["long_term_goals"])
            else:
                p_row = conn.execute("SELECT summary, goals FROM npc_personalities WHERE npc_id = ?", (nid,)).fetchone()
                if p_row:
                    pers_data["personality_summary"] = str(p_row[0] or pers_data["personality_summary"])
                    pers_data["long_term_goals"] = str(p_row[1] or pers_data["long_term_goals"])

            if long_term_summary is not None:
                mem_data["long_term_summary"] = str(long_term_summary).strip()
            if permanent_entries is not None:
                mem_data["permanent_entries"] = [str(x).strip() for x in permanent_entries if str(x).strip()]
            if personality_summary is not None:
                pers_data["personality_summary"] = str(personality_summary).strip()
            if long_term_goals is not None:
                pers_data["long_term_goals"] = str(long_term_goals).strip()

            conn.execute(
                """INSERT OR REPLACE INTO character_memory
                   (world_id, npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    wid,
                    nid,
                    mem_data["long_term_summary"],
                    json.dumps(mem_data.get("intermediate_chunks") or [], ensure_ascii=False),
                    json.dumps(mem_data.get("short_term") or [], ensure_ascii=False),
                    json.dumps(mem_data.get("permanent_entries") or [], ensure_ascii=False),
                ),
            )
            conn.execute(
                """INSERT OR REPLACE INTO character_personality
                   (world_id, npc_id, personality_summary, long_term_goals, initialized)
                   VALUES (?, ?, ?, ?, 1)""",
                (wid, nid, pers_data["personality_summary"], pers_data["long_term_goals"]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO npc_memories (npc_id, data_json) VALUES (?, ?)",
                (nid, json.dumps(mem_data, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT OR REPLACE INTO npc_personalities (npc_id, summary, goals) VALUES (?, ?, ?)",
                (nid, pers_data["personality_summary"], pers_data["long_term_goals"]),
            )
            conn.commit()
        finally:
            conn.close()

        mem_file.write_text(json.dumps(mem_data, indent=2, ensure_ascii=False), encoding="utf-8")
        pers_file.write_text(json.dumps(pers_data, indent=2, ensure_ascii=False), encoding="utf-8")

        return {
            "status": "updated",
            "world_id": wid,
            "npc_id": nid,
            "personality": pers_data,
            "memory": mem_data,
        }

    QUEST_STATUSES = ("offered", "active", "completed", "failed", "abandoned")

    @staticmethod
    def _read_json_file(path: Path) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return None

    _ITEM_CATEGORIES = {"WEAP": "Weapons", "ARMO": "Apparel", "ALCH": "Aid", "AMMO": "Ammo", "BOOK": "Books",
                        "NOTE": "Notes", "KEYM": "Keys", "MISC": "Misc", "IMOD": "Mods", "CCRD": "Caravan cards"}
    _item_types: dict[str, str] | None = None

    def _item_type_index(self) -> dict[str, str]:
        if ControlPanelBackend._item_types is None:
            index: dict[str, str] = {}
            path = self.root / "sentient_data" / "esm_items.csv"
            try:
                with path.open(encoding="utf-8", errors="replace", newline="") as fh:
                    for row in csv.DictReader(fh):
                        rtype = str(row.get("record_type") or "")
                        for key in (row.get("item_id"), row.get("name")):
                            if key:
                                index.setdefault(str(key).strip().lower(), rtype)
            except OSError:
                pass
            ControlPanelBackend._item_types = index
        return ControlPanelBackend._item_types

    def _with_item_category(self, item: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(item)
        index = self._item_type_index()
        rtype = index.get(str(item.get("id") or "").strip().lower()) or index.get(str(item.get("name") or "").strip().lower()) or ""
        if str(item.get("id") or "").lower() in ("caps001", "0000000f") or str(item.get("name") or "").lower() == "bottle cap":
            rtype = "CAPS"
        out["category"] = "Caps" if rtype == "CAPS" else self._ITEM_CATEGORIES.get(rtype, "Misc")
        return out

    @staticmethod
    def _snapshot_at(path: Path) -> str | None:
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
        except OSError:
            return None

    def get_character(self, world_id: str = "") -> dict[str, Any]:
        """The player's character sheet, from the live environment snapshot (Morrowind parity)."""
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        sheet = self._read_json_file(wdir / "character_sheet.json")
        sheet = dict(sheet) if isinstance(sheet, Mapping) else {}
        env = self._read_json_file(wdir / "environment.json")
        player = (env or {}).get("player") if isinstance(env, Mapping) else {}
        player = player if isinstance(player, Mapping) else {}
        for key in ("health", "magicka", "fatigue", "stamina", "action_points", "radiation"):
            if player.get(key) not in (None, ""):
                sheet[key] = player[key]
        for key in ("name", "race", "level", "bounty", "reputation", "karma", "gender", "gold", "caps"):
            if player.get(key) not in (None, ""):
                sheet[key] = player[key]
        if not sheet.get("class") and player.get("class"):
            sheet["class"] = {"name": player.get("class"), "major": [], "minor": []}
        if isinstance(player.get("attributes"), Mapping):
            sheet["attributes"] = [{"id": str(k).lower(), "name": k, "current": v}
                                   for k, v in player["attributes"].items()]
        if isinstance(player.get("skills"), Mapping):
            sheet["skills"] = [{"name": k, "current": v} for k, v in sorted(player["skills"].items())]
        if isinstance(player.get("stats"), Mapping):
            sheet["stats"] = dict(player["stats"])
        if isinstance(player.get("factions"), list):
            sheet["factions"] = player["factions"]
        sheet["snapshot_at"] = self._snapshot_at(wdir / "environment.json") if player else None
        sheet["active_quests"] = player.get("active_quests", player.get("quests")) or []
        sheet["inventory"] = [self._with_item_category(i) for i in (player.get("inventory") or []) if isinstance(i, Mapping)]
        sheet["perks"] = [x for x in (player.get("perks") or []) if isinstance(x, Mapping)]
        sheet["reputations"] = [x for x in (player.get("reputations") or []) if isinstance(x, Mapping)]
        sheet["companions"] = [x for x in (player.get("companions") or []) if isinstance(x, Mapping)]
        sheet["hardcore"] = player.get("hardcore")
        sheet["equipment"] = player.get("equipped_gear") or player.get("equipment") or []
        sheet["cell"] = (env or {}).get("active_cell") if isinstance(env, Mapping) else None
        sheet["world_id"] = wid
        return sheet

    def get_quests(self, world_id: str = "") -> dict[str, Any]:
        """The game's active quests plus Sentient's organic quests (Morrowind parity)."""
        wid = _safe_id(world_id or self.active_world_id())
        character = self.get_character(wid)
        organic = self._read_json_file(self.worlds_dir / wid / "organic_quests.json")
        organic = [q for q in organic if isinstance(q, dict)] if isinstance(organic, list) else []
        return {"world_id": wid, "snapshot_at": character.get("snapshot_at"), "journal": character.get("active_quests") or [], "organic": organic}

    def queue_quick_chat(self, text: str) -> dict[str, Any]:
        """Queue a player-spoken chat line for the NVSE plugin to deliver in-game."""
        clean = str(text or "").strip().replace("\r", " ").replace("\n", " ")
        if not clean:
            raise ValueError("Chat message cannot be empty")
        sentient_dir = self.root / "Data" / "NVSE" / "Plugins" / "Sentient"
        sentient_dir.mkdir(parents=True, exist_ok=True)
        target = sentient_dir / "pending_chat.json"
        tmp = sentient_dir / "pending_chat.tmp"
        payload = json.dumps(
            {"text": clean, "queued_at": datetime.now(timezone.utc).isoformat()},
            ensure_ascii=False,
        )
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
        return {"status": "queued", "text": clean, "message": "Sent to Fallout New Vegas."}

    def update_quest_status(self, world_id: str, quest_id: str, status: str) -> dict[str, Any]:
        """Mark a Sentient (organic) quest active / completed / failed / abandoned from the panel."""
        wid = _safe_id(world_id or self.active_world_id())
        status = str(status or "").strip().lower()
        if status not in self.QUEST_STATUSES:
            raise ValueError(f"Unknown quest status '{status}'")
        qid = str(quest_id or "").strip()
        if not qid:
            raise ValueError("quest_id is required")
        changed = 0
        db = self.worlds_dir / wid / "fallout3_ai.db"
        if db.exists():
            conn = sqlite3.connect(db, timeout=10.0)
            try:
                if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='custom_quests'").fetchone():
                    changed += conn.execute("UPDATE custom_quests SET status = ? WHERE quest_id = ?", (status, qid)).rowcount or 0
                    conn.commit()
            finally:
                conn.close()
        qfile = self.worlds_dir / wid / "organic_quests.json"
        quests = self._read_json_file(qfile)
        if isinstance(quests, list):
            for q in quests:
                if isinstance(q, dict) and str(q.get("quest_id") or "") == qid:
                    q["status"] = status
                    changed += 1
            qfile.write_text(json.dumps(quests, indent=2, ensure_ascii=False), encoding="utf-8")
        if not changed:
            raise LookupError(f"Quest '{qid}' not found")
        return {"status": "ok", "quest_id": qid, "quest_status": status}

    def get_world(self, world_id: str = "") -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid

        factions: list[dict[str, Any]] = []
        factions_csv = self.root / "sentient_data" / "esm_factions.csv"
        if factions_csv.exists():
            try:
                with open(factions_csv, "r", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        factions.append({
                            "faction_id": row.get("faction_id", ""),
                            "display_name": row.get("display_name", ""),
                            "ranks": [r for r in (row.get("ranks") or "").split("|") if r],
                        })
            except Exception:
                pass

        action_history: dict[str, Any] = {"short_term": [], "intermediate_chunks": [], "long_term_summary": ""}
        action_file = wdir / "Global_Action_Tracker_memory.json"
        if action_file.exists():
            try:
                action_history.update(json.loads(action_file.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                pass

        organic_quests: list[dict[str, Any]] = []
        quests_file = wdir / "organic_quests.json"
        if quests_file.exists():
            try:
                loaded_q = json.loads(quests_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(loaded_q, list):
                    organic_quests = loaded_q
            except Exception:
                pass

        dm_state: dict[str, Any] = {
            "archetype": "The Mojave Chronicler",
            "mood": "Grounded",
            "notes": "",
        }
        world_chronicle: list[dict[str, Any]] = []
        player_legend: dict[str, Any] = {}
        legacy_db = wdir / "fallout3_ai.db"
        if legacy_db.exists():
            try:
                conn = sqlite3.connect(legacy_db, timeout=5.0)
                conn.row_factory = sqlite3.Row
                try:
                    tables = {
                        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "dm_campaign_state" in tables:
                        d_row = conn.execute(
                            "SELECT archetype, mood, notes FROM dm_campaign_state ORDER BY (world_id = ?) DESC LIMIT 1",
                            (wid,),
                        ).fetchone()
                        if d_row:
                            dm_state = {
                                "archetype": str(d_row["archetype"] or "The Mojave Chronicler"),
                                "mood": str(d_row["mood"] or "Grounded"),
                                "notes": str(d_row["notes"] or ""),
                            }
                    if "world_chronicle" in tables:
                        for c_row in conn.execute(
                            "SELECT event_id, event_text, scope, generated_at FROM world_chronicle ORDER BY generated_at DESC LIMIT 20"
                        ).fetchall():
                            world_chronicle.append({
                                "event_id": str(c_row["event_id"]),
                                "event_text": str(c_row["event_text"]),
                                "scope": str(c_row["scope"] or "regional"),
                                "generated_at": str(c_row["generated_at"] or ""),
                            })
                    if "player_legend" in tables:
                        l_row = conn.execute(
                            "SELECT legend_json FROM player_legend ORDER BY (world_id = ?) DESC, updated_at DESC LIMIT 1",
                            (wid,),
                        ).fetchone()
                        if l_row and l_row["legend_json"]:
                            try:
                                parsed_leg = json.loads(l_row["legend_json"])
                                if isinstance(parsed_leg, dict):
                                    player_legend = parsed_leg
                            except Exception:
                                pass
                    if "custom_quests" in tables:
                        seen_qids = {str(q.get("quest_id") or "") for q in organic_quests if isinstance(q, dict)}
                        for q_row in conn.execute(
                            "SELECT quest_id, title, description, giver_npc_id, status, faction_id, location, stakes FROM custom_quests ORDER BY created_at DESC LIMIT 30"
                        ).fetchall():
                            qid = str(q_row["quest_id"] or "")
                            if qid and qid not in seen_qids:
                                seen_qids.add(qid)
                                organic_quests.append({
                                    "quest_id": qid,
                                    "title": str(q_row["title"] or ""),
                                    "giver_entity_id": str(q_row["giver_npc_id"] or ""),
                                    "objectives": [str(q_row["description"] or q_row["stakes"] or "")],
                                    "status": str(q_row["status"] or "offered"),
                                    "faction_id": str(q_row["faction_id"] or "") or None,
                                    "location": str(q_row["location"] or ""),
                                    "stakes": str(q_row["stakes"] or ""),
                                })
                    if "action_logs" in tables and not action_history.get("short_term"):
                        a_row = conn.execute(
                            "SELECT long_term_summary, intermediate_chunks, short_term FROM action_logs ORDER BY (world_id = ?) DESC LIMIT 1",
                            (wid,),
                        ).fetchone()
                        if a_row:
                            action_history["long_term_summary"] = str(a_row["long_term_summary"] or "")
                            try:
                                action_history["intermediate_chunks"] = json.loads(a_row["intermediate_chunks"]) if a_row["intermediate_chunks"] else []
                            except Exception:
                                pass
                            try:
                                action_history["short_term"] = json.loads(a_row["short_term"]) if a_row["short_term"] else []
                            except Exception:
                                pass
                finally:
                    conn.close()
            except Exception:
                pass

        from .actions import CELL_RUMORS
        return {
            "world_id": wid,
            "dm_state": dm_state,
            "world_chronicle": world_chronicle,
            "player_legend": player_legend,
            "factions": factions,
            "rumors": CELL_RUMORS,
            "organic_quests": organic_quests,
            "player_history": action_history,
        }

    def update_dm_state(
        self,
        world_id: str,
        *,
        archetype: str | None = None,
        mood: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        wdir.mkdir(parents=True, exist_ok=True)
        legacy_db = wdir / "fallout3_ai.db"
        state = {
            "archetype": "The Mojave Chronicler",
            "mood": "Grounded",
            "notes": "",
        }
        conn = sqlite3.connect(legacy_db, timeout=10.0)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS dm_campaign_state (world_id TEXT PRIMARY KEY, archetype TEXT, mood TEXT, notes TEXT)"
            )
            row = conn.execute(
                "SELECT archetype, mood, notes FROM dm_campaign_state ORDER BY (world_id = ?) DESC LIMIT 1",
                (wid,),
            ).fetchone()
            if row:
                state["archetype"] = str(row[0] or state["archetype"])
                state["mood"] = str(row[1] or state["mood"])
                state["notes"] = str(row[2] or "")
            if archetype is not None and str(archetype).strip():
                state["archetype"] = str(archetype).strip()
            if mood is not None and str(mood).strip():
                state["mood"] = str(mood).strip()
            if notes is not None:
                state["notes"] = str(notes).strip()
            conn.execute(
                """INSERT INTO dm_campaign_state (world_id, archetype, mood, notes) VALUES (?, ?, ?, ?)
                   ON CONFLICT(world_id) DO UPDATE SET archetype=excluded.archetype, mood=excluded.mood, notes=excluded.notes""",
                (wid, state["archetype"], state["mood"], state["notes"]),
            )
            conn.commit()
        finally:
            conn.close()
        return {"status": "updated", "world_id": wid, "dm_state": state}

    def create_organic_quest(self, world_id: str, quest_payload: Mapping[str, Any]) -> dict[str, Any]:
        wid = _safe_id(world_id or self.active_world_id())
        wdir = self.worlds_dir / wid
        wdir.mkdir(parents=True, exist_ok=True)
        seed = QuestSeed(
            quest_id=str(quest_payload.get("quest_id") or f"quest_{int(datetime.now().timestamp())}"),
            title=str(quest_payload.get("title") or "").strip(),
            giver_entity_id=str(quest_payload.get("giver_entity_id") or "").strip(),
            objectives=tuple(str(x).strip() for x in (quest_payload.get("objectives") or []) if str(x).strip()),
            faction_id=str(quest_payload.get("faction_id") or "").strip() or None,
            status=str(quest_payload.get("status") or "offered"),
            motivation=str(quest_payload.get("motivation") or ""),
            known_facts=tuple(str(x).strip() for x in (quest_payload.get("known_facts") or []) if str(x).strip()),
            unknown_facts=tuple(str(x).strip() for x in (quest_payload.get("unknown_facts") or []) if str(x).strip()),
            stakes=str(quest_payload.get("stakes") or ""),
            location=str(quest_payload.get("location") or ""),
            possible_outcomes=tuple(str(x).strip() for x in (quest_payload.get("possible_outcomes") or []) if str(x).strip()),
            player_involvement=str(quest_payload.get("player_involvement") or ""),
            memory_consequences=tuple(str(x).strip() for x in (quest_payload.get("memory_consequences") or []) if str(x).strip()),
        )
        quests_file = wdir / "organic_quests.json"
        existing: list[dict[str, Any]] = []
        if quests_file.exists():
            try:
                raw = json.loads(quests_file.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(raw, list):
                    existing = [q for q in raw if isinstance(q, dict) and q.get("quest_id") != seed.quest_id]
            except Exception:
                pass
        existing.append(seed.to_dict())
        quests_file.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"status": "created", "quest": seed.to_dict()}

    def get_diagnostics(self, max_lines: int = 80) -> dict[str, Any]:
        def _tail(path: Path) -> list[str]:
            if not path.exists():
                return []
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
                return lines[-max_lines:]
            except Exception:
                return []

        daemon_lines = _tail(self.root / "daemon_debug.log")
        sup_lines = _tail(self.root / "supervisor_debug.log")
        errors = [
            line for line in (daemon_lines + sup_lines)
            if any(tok in line.upper() for tok in ("ERROR", "WARNING", "EXCEPTION", "TRACEBACK", "FAILED"))
        ]
        return {
            "recent_errors": errors[-40:],
            "daemon_log": daemon_lines,
            "supervisor_log": sup_lines,
        }

    def get_feed(self, world_id: str = "") -> dict[str, Any]:
        """Return a compact read-only chronicle feed for the dashboard."""
        world = self.get_world(world_id=world_id)
        items: list[dict[str, Any]] = []
        for entry in world.get("world_chronicle") or []:
            if isinstance(entry, Mapping):
                items.append({"kind": "chronicle", "scope": entry.get("scope", "local"), "text": entry.get("event_text", ""), "at": entry.get("generated_at", "")})
        for entry in world.get("player_history", {}).get("short_term", [])[-20:]:
            items.append({"kind": "deed", "scope": "player", "text": str(entry), "at": ""})
        return {"world_id": world.get("world_id", self.active_world_id()), "items": items[-40:]}

    def get_health(self, *, probe_services: bool = False) -> dict[str, Any]:
        """Report panel/data health without mutating game or memory state."""
        status = self.get_status(probe_services=probe_services)
        timelines = self.get_timelines()
        diagnostics = self.get_diagnostics(max_lines=20)
        checks = [
            {"name": "control_panel", "ok": True, "detail": "localhost panel is serving"},
            {"name": "world_data", "ok": bool(status.get("active_world_id")), "detail": str(status.get("active_world_id") or "none")},
            {"name": "daemon", "ok": bool(status.get("daemon_ready")), "detail": "ready file present" if status.get("daemon_ready") else "no current ready file"},
            {"name": "model", "ok": bool(status.get("llm_ready", True)), "detail": str(status.get("model") or "unknown")},
        ]
        return {"ok": all(bool(c["ok"]) for c in checks), "checked_at": datetime.now(timezone.utc).isoformat(), "checks": checks, "totals": {"worlds": len(timelines.get("worlds") or []), "events": sum(int(w.get("event_count") or 0) for w in timelines.get("worlds") or []), "errors": len(diagnostics.get("recent_errors") or [])}}


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Sentient Fallout New Vegas — Web Control Panel</title>
<style>
  :root {
    --bg: #12100e;
    --panel: #1c1814;
    --border: #5a482e;
    --gold: #d4af63;
    --text: #e8dec8;
    --muted: #9e9078;
    --ok: #5cb85c;
    --warn: #e09f3e;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: Georgia, "Times New Roman", serif;
    background: var(--bg); color: var(--text);
  }
  header {
    padding: 16px 24px; border-bottom: 2px solid var(--border);
    display: flex; justify-content: space-between; align-items: center;
    background: #17130f;
  }
  h1 { margin: 0; font-size: 22px; color: var(--gold); letter-spacing: 0.5px; }
  nav {
    display: flex; gap: 8px; padding: 10px 24px;
    background: #17130f; border-bottom: 1px solid var(--border);
  }
  nav button {
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    padding: 8px 16px; cursor: pointer; font-family: inherit; font-size: 14px;
  }
  nav button.active { background: var(--gold); color: #12100e; font-weight: bold; }
  main { padding: 20px 24px; max-width: 1200px; margin: 0 auto; }
  .tab { display: none; }
  .tab.active { display: block; }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    padding: 16px; margin-bottom: 16px; border-radius: 3px;
  }
  .card h2, .card h3 { margin-top: 0; color: var(--gold); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px; }
  label { display: block; margin: 8px 0 4px; color: var(--gold); font-size: 13px; }
  input, select, textarea {
    width: 100%; padding: 8px; background: #100e0b; color: var(--text);
    border: 1px solid var(--border); font-family: inherit;
  }
  textarea { min-height: 76px; }
  button.action {
    background: var(--gold); color: #12100e; border: none;
    padding: 8px 14px; cursor: pointer; font-weight: bold; margin-top: 10px;
  }
  button.danger {
    background: #8c2f2f; color: #fff; border: none;
    padding: 6px 12px; cursor: pointer; margin-left: 8px;
  }
  pre {
    background: #0d0b09; padding: 12px; border: 1px solid var(--border);
    overflow-x: auto; font-size: 12px; color: #cfc3ad; max-height: 320px;
  }
  .badge {
    display: inline-block; padding: 2px 8px; font-size: 12px;
    border: 1px solid var(--gold); color: var(--gold); border-radius: 2px;
  }
  /* Amber field terminal. The live page is panel.html; this fallback stays on the same palette. */
  :root { --gold: #e86a22; --border: #8a3e16; --ok: #f08a3a; }
  body { background: radial-gradient(circle at 82% 0%, #8a3e16 0, #2a1208 46%, #140804 100%); }
  header { background: linear-gradient(115deg, #6a2c0c, #2a1208 58%, #c2410c); box-shadow: 0 6px 24px rgba(0,0,0,.35); }
  .panel-kicker { margin-top: 4px; color: #ffb07a; font: 11px/1.2 Consolas, monospace; letter-spacing: 2px; text-transform: uppercase; }
</style>
</head>
<body>
<header>
  <div><h1>Sentient Fallout New Vegas — Web Control Panel (127.0.0.1)</h1><div class="panel-kicker">MOJAVE SIGNAL · MEMORY · VOICE · CONSEQUENCE</div></div>
  <div id="status-pill" class="badge">Connecting...</div>
</header>
<nav>
  <a href="/journal" style="color:inherit;padding:.5rem">Memory Journal</a>
  <button class="active" onclick="showTab('status', this)">Status</button>
  <button onclick="showTab('character', this)">Character</button>
  <button onclick="showTab('timelines', this)">Saves &amp; Timelines</button>
  <button onclick="showTab('memories', this)">Memories &amp; Bios</button>
  <button onclick="showTab('world', this)">World &amp; Quests</button>
  <button onclick="showTab('health', this)">Health &amp; Feed</button>
  <button onclick="showTab('settings', this)">Settings &amp; Hotkeys</button>
  <button onclick="showTab('diagnostics', this)">Diagnostics</button>
</nav>
<main>
  <section id="tab-status" class="tab active">
    <div class="card">
      <h2>Live Sentient Status</h2>
      <div id="status-grid" class="grid"></div>
      <h3>Live Chronicle Feed</h3>
      <div id="feed-list"><p style="color:var(--muted)">Loading feed...</p></div>
    </div>
  </section>

  <section id="tab-character" class="tab"><div id="character-content">Loading...</div></section>
  <section id="tab-timelines" class="tab">
    <div class="card">
      <h2>Saves &amp; Timeline Branches</h2>
      <p style="color:var(--muted)">Every game save with its AI checkpoint and branches. Restore or delete branches without corrupting earlier history.</p>
      <div id="timelines-list"></div>
    </div>
  </section>

  <section id="tab-memories" class="tab">
    <div class="card">
      <h2>NPC &amp; Creature Memories, Bios &amp; Canon</h2>
      <div style="display:flex; gap:10px; margin-bottom:14px;">
        <input id="mem-search" placeholder="Search by NPC name, ID, or town (e.g. Sunny Smiles, Trudy, Boone, Goodsprings)..." oninput="loadMemories()">
      </div>
      <div id="memories-list"></div>
    </div>
  </section>

  <section id="tab-world" class="tab">
    <div class="card">
      <h2>World Factions, Rumors, Organic Quests &amp; Player History</h2>
      <div id="world-content"></div>
    </div>
  </section>

  <section id="tab-health" class="tab">
    <div class="card"><h2>Health Check &amp; Chronicle Feed</h2><p style="color:var(--muted)">Read-only checks for the local panel, world data, daemon readiness, and model route.</p><button class="action" onclick="loadHealth(true)">Run health check</button><div id="health-content" style="margin-top:14px"></div></div>
  </section>

  <section id="tab-settings" class="tab">
    <div class="card">
      <h2>Provider, Voice &amp; In-Game Hotkey Settings (.env + hotkeys.json)</h2>
      <form id="settings-form" onsubmit="saveSettings(event)">
        <div class="grid" id="settings-fields"></div>
        <button type="submit" class="action">Save Settings</button>
        <span id="settings-msg" style="margin-left:12px; color:var(--ok)"></span>
      </form>
    </div>
  </section>

  <section id="tab-diagnostics" class="tab">
    <div class="card">
      <h2>Diagnostics &amp; Recent Logs</h2>
      <details id="diag-drawer" ontoggle="if(this.open) loadDiagnostics()">
        <summary style="cursor:pointer; color:var(--gold); font-weight:bold;">
          Open recent errors and daemon/supervisor logs (hidden by default)
        </summary>
        <div id="diag-content" style="margin-top:14px;"></div>
      </details>
    </div>
  </section>
</main>
<script>
function esc(v) {
  return String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

async function loadCharacter() {
  const r = await fetch('/api/character');
  const c = await r.json();
  const bar = (label, v) => {
    if (v === undefined || v === null || v === '') return '';
    const cur = (typeof v === 'object') ? (v.current ?? v.value ?? '') : v;
    const base = (typeof v === 'object') ? (v.base ?? v.max ?? '') : '';
    return `<li><b>${esc(label)}</b>: ${esc(cur)}${base !== '' ? ' / ' + esc(base) : ''}</li>`;
  };
  const cls = (c.class && typeof c.class === 'object') ? c.class.name : c.class;
  const list = (items, fmt) => (items || []).map(fmt).join('') || '<li>None reported by the game yet.</li>';
  const attrs = list(c.attributes, a => `<li>${esc(a.name)}: <b>${esc(a.current)}</b></li>`);
  const skills = list(c.skills, s => `<li>${esc(s.name)}: <b>${esc(s.current)}</b></li>`);
  const factions = list(c.factions, f => `<li>${esc(typeof f === 'object' ? (f.name || f.faction_name || f.id) : f)}${(typeof f === 'object' && (f.rank_name || f.rank !== undefined)) ? ' — ' + esc(f.rank_name || f.rank) : ''}</li>`);
  const quests = list(c.active_quests, q => `<li>${esc(typeof q === 'object' ? (q.name || q.title || q.id) : q)}</li>`);
  const gear = list(c.equipment, g => `<li>${esc(typeof g === 'object' ? (g.name || g.id) : g)}</li>`);
  document.getElementById('character-content').innerHTML = `
    <div class="grid">
      <div class="card"><h3>${esc(c.name || 'Player')}</h3><ul>
        <li><b>Race</b>: ${esc(c.race || '?')}</li><li><b>Class</b>: ${esc(cls || '?')}</li><li><b>Level</b>: ${esc(c.level || '?')}</li>
        ${bar('Health', c.health)}${bar('Magicka', c.magicka)}${bar('Stamina', c.stamina ?? c.fatigue)}
        <li><b>Bounty</b>: ${esc(c.bounty ?? '?')}</li><li><b>Reputation</b>: ${esc(c.reputation ?? '?')}</li><li><b>Karma</b>: ${esc(c.karma ?? '?')}</li>
        <li><b>Location</b>: ${esc(c.cell || '?')}</li></ul></div>
      <div class="card"><h3>Attributes</h3><ul>${attrs}</ul></div>
      <div class="card"><h3>Skills</h3><ul>${skills}</ul></div>
      <div class="card"><h3>Factions</h3><ul>${factions}</ul></div>
      <div class="card"><h3>Active Quests</h3><ul>${quests}</ul></div>
      <div class="card"><h3>Equipped</h3><ul>${gear}</ul></div>
    </div>`;
}

function questButtons(worldId, q) {
  if (!q || !q.quest_id) return '';
  return ' ' + ['completed', 'failed', 'abandoned'].map(s =>
    `<button class="mini" onclick="setQuestStatus('${esc(worldId)}','${esc(q.quest_id)}','${s}')">${s}</button>`).join(' ');
}

async function setQuestStatus(worldId, questId, status) {
  await fetch('/api/quests/status', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({world_id: worldId, quest_id: questId, status: status})});
  loadWorld();
}

function showTab(name, btn) {
  document.querySelectorAll('.tab').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('nav button').forEach(el => el.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  btn.classList.add('active');
  if (name === 'status') loadStatus();
  if (name === 'character') loadCharacter();
  if (name === 'timelines') loadTimelines();
  if (name === 'memories') loadMemories();
  if (name === 'world') loadWorld();
  if (name === 'health') loadHealth(false);
  if (name === 'settings') loadSettings();
}

async function loadStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  document.getElementById('status-pill').textContent =
    `Timeline: ${d.active_world_id} | Model: ${d.model} (${d.provider})`;
  const actors = (d.nearby_actors || []).map(a => `${esc(a.name)} (${esc(a.type)})`).join(', ') || 'None in current snapshot';
  const p = d.player || {};
  const hp = p.health ? `${p.health.current ?? '?'}/${p.health.base ?? '?'}` : '?';
  const mp = p.magicka ? `${p.magicka.current ?? '?'}/${p.magicka.base ?? '?'}` : '?';
  const fp = p.fatigue ? `${p.fatigue.current ?? '?'}/${p.fatigue.base ?? '?'}` : '?';
  const pFacs = Array.isArray(p.factions) && p.factions.length
    ? p.factions.map(f => typeof f === 'string' ? esc(f) : `${esc(f.name || f.id)} (${esc(f.rank_name || ('Rank ' + (f.rank ?? 0)))})`).join(', ')
    : 'None';
  const playerCard = p.name ? `
    <div class="card">
      <h3>Live Player Telemetry</h3>
      <p><b>${esc(p.name)}</b> — Level ${esc(p.level ?? '?')} ${esc(p.race || '')} ${esc(p.class || '')}</p>
      <p>HP: <b>${hp}</b> | Magicka: <b>${mp}</b> | Fatigue: <b>${fp}</b></p>
      <p>Bounty: <b>${esc(p.bounty ?? '?')}</b> | Reputation: <b>${esc(p.reputation ?? '?')}</b> | Karma: <b>${esc(p.karma ?? '?')}</b> | Sneaking: <b>${p.is_sneaking == null ? '?' : (p.is_sneaking ? 'Yes' : 'No')}</b></p>
      <p>Factions: <b>${pFacs}</b></p>
    </div>` : '';
  document.getElementById('status-grid').innerHTML = `
    <div class="card"><h3>Sentient Core</h3><p>Connected: <b>Yes</b></p><p>Active Timeline: <b>${esc(d.active_world_id)}</b></p><p>Cell: <b>${esc(d.active_cell)}</b></p><p>Weather: <b>${esc(d.weather || 'Unknown')}</b></p><p>Time: <b>${esc(d.game_time || 'Unknown')}</b></p></div>
    ${playerCard}
    <div class="card"><h3>Model Provider</h3><p>Provider: <b>${esc(d.provider)}</b></p><p>Model: <b>${esc(d.model)}</b></p><p>Canon NPC Index: <b>${esc(d.canon_npc_count)} keys</b></p></div>
    <div class="card"><h3>Voice &amp; Mic</h3><p>Mic (whisper-server): <b>${d.mic_enabled ? 'Enabled' : 'Disabled'}</b></p><p>Cloned Voice (XTTS): <b>${d.voice_enabled ? 'Enabled' : 'Disabled'}</b></p></div>
    <div class="card"><h3>Nearby AI Actors</h3><p>${actors}</p></div>
  `;
  loadFeed();
}

async function loadFeed() {
  const r = await fetch('/api/feed'); const d = await r.json();
  const items = (d.items || []).slice().reverse().map(item => `<div style="padding:6px 0; border-bottom:1px solid var(--border)"><span class="badge">${esc(item.scope || item.kind)}</span> ${esc(item.text || '')}</div>`).join('');
  document.getElementById('feed-list').innerHTML = items || '<p style="color:var(--muted)">No chronicle entries yet.</p>';
}

async function loadHealth(probe) {
  const r = await fetch('/api/health' + (probe ? '?probe=1' : '')); const d = await r.json();
  const checks = (d.checks || []).map(c => `<p><span class="badge">${c.ok ? 'OK' : 'CHECK'}</span> <b>${esc(c.name)}</b> — ${esc(c.detail)}</p>`).join(''); const totals = d.totals || {};
  document.getElementById('health-content').innerHTML = `<p><b>${d.ok ? 'Ready for use' : 'Needs attention'}</b> · Worlds: ${esc(totals.worlds || 0)} · Events: ${esc(totals.events || 0)} · Recent errors: ${esc(totals.errors || 0)}</p>${checks}`;
}

async function loadTimelines() {
  const r = await fetch('/api/timelines');
  const d = await r.json();
  const html = (d.worlds || []).map(w => `
    <div class="card">
      <h3>${esc(w.world_id)} ${w.is_active ? '<span class="badge">ACTIVE</span>' : ''}</h3>
      <p>Active Branch: <b>${esc(w.active_timeline_id)}</b> | Events: <b>${esc(w.event_count)}</b> | NPC Memories: <b>${esc(w.npc_memory_count)}</b></p>
      <button class="action" onclick="restoreWorld('${esc(w.world_id)}')">Restore / Activate Timeline</button>
      ${w.world_id !== 'default' ? `<button class="danger" onclick="deleteWorld('${esc(w.world_id)}')">Delete Branch</button>` : ''}
    </div>
  `).join('');
  document.getElementById('timelines-list').innerHTML = html || '<p>No saved timelines yet.</p>';
}

async function restoreWorld(wid) {
  await fetch('/api/timelines/restore', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({world_id: wid})
  });
  loadTimelines(); loadStatus();
}

async function deleteWorld(wid) {
  await fetch('/api/timelines/delete', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({world_id: wid})
  });
  loadTimelines();
}

async function loadMemories() {
  const q = document.getElementById('mem-search').value || '';
  const r = await fetch('/api/memories?q=' + encodeURIComponent(q));
  const d = await r.json();
  const html = (d.actors || []).slice(0, 25).map((a, idx) => {
    const permText = (a.permanent_entries || []).join('\\n');
    return `
    <div class="card">
      <h3>${esc(a.display_name)} <span class="badge">${esc(a.npc_id)}</span> <span class="badge">Voice: ${esc(a.voice_profile)}</span></h3>
      <p style="color:var(--muted)">${esc((a.canon && a.canon.home_details) || '')}</p>
      <label>Demeanor &amp; Bio Summary</label>
      <textarea id="bio-${idx}">${esc(a.personality_summary || '')}</textarea>
      <label>Motivations &amp; Goals</label>
      <input id="goals-${idx}" value="${esc(a.long_term_goals || '')}">
      <label>Long-Term Memory of Player</label>
      <textarea id="mem-${idx}">${esc(a.long_term_summary || '')}</textarea>
      <label>Permanent Memories (one fact per line — survives compression &amp; saves)</label>
      <textarea id="perm-${idx}">${esc(permText)}</textarea>
      <button class="action" data-wid="${esc(d.world_id)}" data-nid="${esc(a.npc_id)}" onclick="saveMemory(this.dataset.wid, this.dataset.nid, ${idx})">Save Bio &amp; Memory</button>
    </div>`;
  }).join('');
  document.getElementById('memories-list').innerHTML = html || '<p>Type a name above (e.g. Fargoth, Divayth Fyr, Habasi) to inspect or edit any NPC.</p>';
}

async function saveMemory(wid, nid, idx) {
  const permRaw = document.getElementById('perm-' + idx).value || '';
  const permanent_entries = permRaw.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
  await fetch('/api/memories/update', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      world_id: wid,
      npc_id: nid,
      personality_summary: document.getElementById('bio-' + idx).value,
      long_term_goals: document.getElementById('goals-' + idx).value,
      long_term_summary: document.getElementById('mem-' + idx).value,
      permanent_entries
    })
  });
  loadMemories();
}

async function loadWorld() {
  const r = await fetch('/api/world');
  const d = await r.json();
  const dm = d.dm_state || {};
  const legend = d.player_legend || {};
  const deeds = (legend.notable_deeds || legend.deeds || []).slice(-10).map(x => `<li>${esc(x)}</li>`).join('') || '<li>No legendary deeds recorded yet.</li>';
  const chronHtml = (d.world_chronicle || []).slice(0, 15).map(c => `<li><span class="badge">${esc(c.scope || 'local')}</span> ${esc(c.event_text)}</li>`).join('') || '<li>No chronicle entries yet.</li>';
  const questsHtml = (d.organic_quests || []).map(q => `<li><b>${esc(q.title || q.quest_id)}</b> <span class="badge">${esc(q.status || 'offered')}</span> — Giver: ${esc(q.giver_entity_id || 'Unknown')} ${q.location ? '(' + esc(q.location) + ')' : ''}${q.objectives && q.objectives.length ? '<br><span style="color:var(--muted)">' + esc(q.objectives.join('; ')) + '</span>' : ''}${questButtons(d.world_id, q)}</li>`).join('') || '<li>No active organic quests yet.</li>';
  const facHtml = (d.factions || []).map(f => `<li><b>${esc(f.display_name)}</b> (${esc(f.faction_id)}): ${f.ranks.map(esc).join(' → ')}</li>`).join('');
  const histHtml = ((d.player_history && d.player_history.short_term) || []).slice(-15).map(e => `<li>${esc(e)}</li>`).join('') || '<li>No recorded events yet.</li>';
  document.getElementById('world-content').innerHTML = `
    <div class="card">
      <h3>DM Game Director (${esc(d.world_id)})</h3>
      <form onsubmit="saveDMState(event, '${esc(d.world_id)}')">
        <div class="grid">
          <div><label>DM Archetype</label><input id="dm-archetype" value="${esc(dm.archetype || 'The Mojave Chronicler')}"></div>
          <div><label>Campaign Mood</label><input id="dm-mood" value="${esc(dm.mood || 'Grounded')}"></div>
        </div>
        <label>DM Campaign Notes &amp; Active Threads</label>
        <textarea id="dm-notes">${esc(dm.notes || '')}</textarea>
        <button type="submit" class="action">Save DM Director State</button>
        <span id="dm-msg" style="margin-left:12px; color:var(--ok)"></span>
      </form>
    </div>
    <div class="grid">
      <div class="card">
        <h3>Player Legend</h3>
        <p>Renown: <b>${esc(legend.renown_tier || legend.reputation || 'Unknown')}</b></p>
        <ul>${deeds}</ul>
      </div>
      <div class="card">
        <h3>World Chronicle</h3>
        <ul>${chronHtml}</ul>
      </div>
    </div>
    <div class="card">
      <h3>Organic Quests (${(d.organic_quests || []).length})</h3>
      <ul>${questsHtml}</ul>
    </div>
    <h3>Player History &amp; Recent Deeds (${esc(d.world_id)})</h3>
    <ul>${histHtml}</ul>
    <h3>Extracted Factions (${(d.factions || []).length})</h3>
    <ul>${facHtml}</ul>
  `;
}

async function saveDMState(ev, wid) {
  ev.preventDefault();
  await fetch('/api/dm', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      world_id: wid,
      archetype: document.getElementById('dm-archetype').value,
      mood: document.getElementById('dm-mood').value,
      notes: document.getElementById('dm-notes').value
    })
  });
  const msg = document.getElementById('dm-msg');
  if (msg) msg.textContent = 'DM Director updated!';
}

async function loadSettings() {
  const r = await fetch('/api/settings');
  const d = await r.json();
  const s = d.settings || {};
  const keys = Object.keys(s);
  document.getElementById('settings-fields').innerHTML = keys.map(k => `
    <div>
      <label>${esc(k)}</label>
      <input name="${esc(k)}" value="${esc(String(s[k] || ''))}">
    </div>
  `).join('');
}

async function saveSettings(ev) {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  const payload = {};
  fd.forEach((v, k) => payload[k] = v);
  await fetch('/api/settings', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  document.getElementById('settings-msg').textContent = 'Saved to .env and config/hotkeys.json!';
  loadStatus();
}

async function loadDiagnostics() {
  const r = await fetch('/api/diagnostics');
  const d = await r.json();
  document.getElementById('diag-content').innerHTML = `
    <h3>Recent Errors &amp; Warnings</h3>
    <pre>${esc((d.recent_errors || []).join('\\n') || 'No recent errors.')}</pre>
    <h3>daemon_debug.log (tail)</h3>
    <pre>${esc((d.daemon_log || []).join('\\n'))}</pre>
    <h3>supervisor_debug.log (tail)</h3>
    <pre>${esc((d.supervisor_log || []).join('\\n'))}</pre>
  `;
}

loadStatus();
</script>
</body>
</html>
"""


def _dashboard_html() -> str:
    """Load the modern Mojave panel, falling back to the embedded dashboard."""
    panel_file = Path(__file__).with_name("panel.html")
    try:
        return panel_file.read_text(encoding="utf-8")
    except OSError:
        pass
    return _DASHBOARD_HTML.replace("Fallout 3", "Fallout New Vegas").replace("Capital Wasteland", "the Mojave Wasteland")


class WebControlPanelServer:
    """Threaded HTTP control panel server bound strictly to 127.0.0.1."""

    def __init__(self, root: str | Path | None = None, host: str = "127.0.0.1", port: int = 50008) -> None:
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("Web Control Panel must bind to 127.0.0.1 only")
        self.backend = ControlPanelBackend(root=root)
        self.host = "127.0.0.1"
        self._requested_port = int(port)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        if self._httpd is not None:
            return self.url

        backend = self.backend

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return  # Keep the console clear of per-request lines.

            def _send_json(self, payload: Any, status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_json_gz(self, payload: Any) -> None:
                """Big map payloads (cell objects, mesh outlines): gzip when the browser takes it."""
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if "gzip" not in (self.headers.get("Accept-Encoding") or "").lower():
                    self._send_json(payload)
                    return
                import gzip
                body = gzip.compress(body, compresslevel=5)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str, status: int = 200) -> None:
                body = html.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)

            def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(body)

            def _validate_post(self) -> bool:
                origin = self.headers.get("Origin")
                if origin:
                    try:
                        parsed = urlparse(origin)
                        same_origin = (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
                                       and parsed.netloc.casefold() == self.headers.get("Host", "").casefold())
                    except ValueError:
                        same_origin = False
                    if not same_origin:
                        self._send_json({"error": "Cross-origin POST rejected"}, status=403)
                        return False
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._send_json({"error": "Invalid Content-Length"}, status=400)
                    return False
                if length < 0:
                    self._send_json({"error": "Invalid Content-Length"}, status=400)
                    return False
                if length > MAX_POST_BODY_BYTES:
                    self._send_json({"error": "Request body too large"}, status=413)
                    return False
                return True

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                data = json.loads(raw)
                return dict(data) if isinstance(data, Mapping) else {}

            def do_GET(self) -> None:
                if _npc_dm_web is not None and _npc_dm_web.handle(self, "GET"):  # npc-engine: the DM page
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                qs = parse_qs(parsed.query)

                try:
                    if path == "/":
                        self._send_html(_dashboard_html())
                    elif path == "/classic":
                        self._send_html(_DASHBOARD_HTML.replace("Fallout 3", "Fallout New Vegas").replace("Capital Wasteland", "the Mojave Wasteland"))
                    elif path.startswith("/asset/"):
                        asset_key = unquote(path[len("/asset/"):]).strip("/")
                        key = asset_key.lower()
                        texture = None
                        if key.startswith("raw/textures/") and not key.startswith("raw/textures/interface/"):
                            texture = backend.live_map._texture_colors()
                        png = backend.assets.png(asset_key, read_texture=texture.read if texture else None)
                        if png is None:
                            self._send_json({"error": "Asset not found"}, status=404)
                        else:
                            self._send_bytes(png, "image/png")
                    elif path == "/api/status":
                        probe = (qs.get("probe") or ["0"])[0] == "1"
                        self._send_json(backend.get_status(probe_services=probe))
                    elif path == "/api/timelines":
                        self._send_json(backend.get_timelines())
                    elif path == "/api/memories":
                        wid = (qs.get("world_id") or [""])[0]
                        q = (qs.get("q") or [""])[0]
                        self._send_json(backend.get_memories(world_id=wid, query=q))
                    elif path == "/api/character":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_character(world_id=wid))
                    elif path == "/api/quests":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_quests(world_id=wid))
                    elif path == "/api/world":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_world(world_id=wid))
                    elif path == "/api/feed":
                        wid = (qs.get("world_id") or [""])[0]
                        self._send_json(backend.get_feed(world_id=wid))
                    elif path == "/api/health":
                        probe = (qs.get("probe") or ["0"])[0] == "1"
                        self._send_json(backend.get_health(probe_services=probe))
                    elif path == "/api/settings":
                        self._send_json(backend.get_settings())
                    elif path == "/api/diagnostics":
                        self._send_json(backend.get_diagnostics())
                    elif path == "/api/map":
                        self._send_json(backend.get_map())
                    elif path == "/api/map/local":
                        self._send_json_gz(backend.get_map_local())
                    elif path == "/api/map/shapes":  # mesh outlines the map is still missing
                        ids = [int(v) for v in (qs.get("ids") or [""])[0].split(",") if v.strip().isdigit()][:2000]
                        lm = backend.live_map
                        self._send_json_gz(lm.shapes(ids) if lm.ready() else {"shapes": {}, "pending": len(ids)})
                    elif path == "/api/map/ground":
                        world = (qs.get("w") or [""])[0]
                        try:
                            gx = int((qs.get("x") or [""])[0])
                            gy = int((qs.get("y") or [""])[0])
                        except ValueError:
                            blob = None
                        else:
                            blob = backend.get_map_ground(world, gx, gy)
                        if blob is None:
                            self._send_json({"error": "Ground tile unavailable"}, status=404)
                        else:
                            self._send_bytes(blob, "application/octet-stream")
                    elif path == "/api/map/terrain":
                        blob = backend.live_map.terrain((qs.get("w") or [""])[0]) if backend.live_map.ready() else None
                        if blob is None:
                            self._send_json({"error": "Map not ready"}, status=404)
                        else:
                            self._send_bytes(blob, "application/octet-stream")
                    else:
                        self._send_json({"error": "Not found"}, status=404)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    return
                except Exception as exc:
                    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
                        return
                    try:
                        self._send_json({"error": str(exc)}, status=500)
                    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                        return

            def do_POST(self) -> None:
                if not self._validate_post():
                    return
                if _npc_dm_web is not None and _npc_dm_web.handle(self, "POST"):  # npc-engine: the DM page
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/")
                try:
                    body = self._read_json()
                    if path == "/api/chat":
                        self._send_json(backend.queue_quick_chat(str(body.get("text") or "")))
                    elif path == "/api/timelines/restore":
                        res = backend.restore_timeline_branch(
                            world_id=str(body.get("world_id") or ""),
                            checkpoint_name=str(body.get("checkpoint_name") or ""),
                            timeline_id=str(body.get("timeline_id") or ""),
                            branch_id=str(body.get("branch_id") or ""),
                        )
                        self._send_json(res)
                    elif path == "/api/timelines/delete":
                        res = backend.delete_timeline_branch(
                            world_id=str(body.get("world_id") or ""),
                            timeline_id=str(body.get("timeline_id") or ""),
                        )
                        self._send_json(res)
                    elif path == "/api/memories/update":
                        res = backend.update_memory(
                            world_id=str(body.get("world_id") or ""),
                            npc_id=str(body.get("npc_id") or ""),
                            personality_summary=body.get("personality_summary"),
                            long_term_goals=body.get("long_term_goals"),
                            long_term_summary=body.get("long_term_summary"),
                            permanent_entries=body.get("permanent_entries"),
                        )
                        self._send_json(res)
                    elif path == "/api/quests/status":
                        res = backend.update_quest_status(
                            world_id=str(body.get("world_id") or ""),
                            quest_id=str(body.get("quest_id") or ""),
                            status=str(body.get("status") or ""),
                        )
                        self._send_json(res)
                    elif path == "/api/world/quest":
                        res = backend.create_organic_quest(
                            world_id=str(body.get("world_id") or ""),
                            quest_payload=body,
                        )
                        self._send_json(res)
                    elif path == "/api/dm":
                        res = backend.update_dm_state(
                            world_id=str(body.get("world_id") or ""),
                            archetype=body.get("archetype"),
                            mood=body.get("mood"),
                            notes=body.get("notes"),
                        )
                        self._send_json(res)
                    elif path == "/api/settings":
                        res = backend.update_settings(body)
                        self._send_json(res)
                    else:
                        self._send_json({"error": "Not found"}, status=404)
                except LookupError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=500)

        self._httpd = ThreadingHTTPServer((self.host, self._requested_port), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="Sentient-WebControlPanel",
            daemon=True,
        )
        self._thread.start()
        return self.url

    def close(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            finally:
                self._httpd = None
                self._thread = None


def start_web_control_panel(root: str | Path | None = None, port: int = 50008) -> WebControlPanelServer | None:
    """Start the 127.0.0.1 Web Control Panel on ``port`` (falling back to an ephemeral port if busy)."""
    for candidate_port in (port, 0):
        try:
            server = WebControlPanelServer(root=root, host="127.0.0.1", port=candidate_port)
            server.start()
            return server
        except OSError:
            continue
    return None
