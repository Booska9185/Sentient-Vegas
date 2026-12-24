"""
game_memory.py — SQLite world database setup and world-directory helpers.
Imported by main.py; provides open_db(), get_world_dir(), and DB import utilities.
"""
from __future__ import annotations
import re
import os
import json
import sqlite3
import shutil
import threading

from sentient_core import name_generator

memory_write_lock = threading.Lock()
_db_init_lock = threading.RLock()
_initialized_dbs: set[str] = set()


# ── World directory helpers ───────────────────────────────────────────────────

def get_primary_config_dir() -> str:
    clean = os.path.join("Data", "NVSE", "Plugins", "Sentient", "config")
    if os.path.exists(clean):
        return clean
    legacy = os.path.join("Data", "NVSE", "Plugins", "Sentient")
    if os.path.exists(legacy):
        return legacy
    return clean


def get_world_dir(world_id: str) -> str:
    legacy = os.path.join("Data", "NVSE", "Plugins", "Sentient", world_id)
    if os.path.exists(legacy):
        return legacy
    return os.path.join("Data", "NVSE", "Plugins", "Sentient", "worlds", world_id)


def ensure_world_dir(path: str) -> bool:
    """Create a world folder. Returns False instead of raising, so a best-effort
    world step (memory fork, lore import, inheritance) cannot fail the request."""
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except OSError as exc:
        print(f"[AI CORE WARNING] Could not create world folder '{path}': {exc}")
        return False

_WORLD_SCOPED_TABLES = (
    "character_memory",
    "action_logs",
    "quest_logs",
    "character_names",
    "character_personality",
    "dm_campaign_state",
    "custom_quests",
    "player_factions",
    "npc_world_state",
    "npc_relationships",
    "world_chronicle",
    "player_legend",
)


def rekey_world_db(db_path: str, new_world_id: str) -> None:
    """Update `world_id` across all world-scoped tables after cloning a save DB.

    Without rekeying, queries such as `WHERE world_id = ? AND npc_id = ?` in the
    cloned session/branch database return 0 rows because inherited rows still
    carry the parent save's `world_id`.
    """
    if not db_path or not new_world_id or not os.path.exists(db_path):
        return
    try:
        conn = sqlite3.connect(db_path, timeout=15.0)
        try:
            cur = conn.cursor()
            existing_tables = {
                row[0]
                for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            cur.execute("BEGIN IMMEDIATE;")
            for table in _WORLD_SCOPED_TABLES:
                if table not in existing_tables:
                    continue
                try:
                    cur.execute(f"UPDATE OR IGNORE {table} SET world_id = ? WHERE world_id != ?", (new_world_id, new_world_id))
                    cur.execute(f"DELETE FROM {table} WHERE world_id != ?", (new_world_id,))
                except sqlite3.Error as tbl_err:
                    print(f"[MW MEMORY WARNING] Rekey skipped on table '{table}': {tbl_err}")
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"[MW MEMORY WARNING] Failed to rekey '{db_path}' to '{new_world_id}': {exc}")


def fork_world_memories(old_world_id: str, new_world_id: str) -> None:
    new_dir = get_world_dir(new_world_id)
    if not ensure_world_dir(new_dir):
        return
    if not old_world_id or old_world_id == "default":
        return
    old_dir = get_world_dir(old_world_id)
    if os.path.exists(old_dir):
        for item in os.listdir(old_dir):
            if item.startswith(".") or item.lower().endswith(("-wal", "-shm", "-journal")):
                continue
            s = os.path.join(old_dir, item)
            d = os.path.join(new_dir, item)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
            elif item in {"fallout3_ai.db", "sentient_core.db"}:
                _backup_sqlite_file(s, d)
                if item == "fallout3_ai.db":
                    rekey_world_db(d, new_world_id)
            else:
                shutil.copy2(s, d)


def _backup_sqlite_file(source: str, destination: str) -> None:
    """Copy a live SQLite DB without copying a partial WAL snapshot."""
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    try:
        source_conn = sqlite3.connect(source, timeout=15.0)
        destination_conn = sqlite3.connect(destination, timeout=15.0)
        try:
            source_conn.backup(destination_conn)
        finally:
            destination_conn.close()
            source_conn.close()
    except Exception:
        # A cold copy is still better than silently dropping the timeline;
        # callers preserve the same legacy fallback behavior on failure.
        shutil.copy2(source, destination)


# ── Database setup ────────────────────────────────────────────────────────────

_SCHEMA_STMTS = [
    "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, val TEXT);",
    """CREATE TABLE IF NOT EXISTS game_database (
        id TEXT PRIMARY KEY, name TEXT, type TEXT);""",
    """CREATE TABLE IF NOT EXISTS character_memory (
        world_id TEXT, npc_id TEXT,
        long_term_summary TEXT, intermediate_chunks TEXT,
        short_term TEXT, permanent_entries TEXT,
        PRIMARY KEY (world_id, npc_id));""",
    """CREATE TABLE IF NOT EXISTS action_logs (
        world_id TEXT PRIMARY KEY,
        long_term_summary TEXT, intermediate_chunks TEXT, short_term TEXT);""",
    """CREATE TABLE IF NOT EXISTS quest_logs (
        world_id TEXT PRIMARY KEY,
        long_term_summary TEXT, intermediate_chunks TEXT, short_term TEXT);""",
    """CREATE TABLE IF NOT EXISTS character_names (
        world_id TEXT, id TEXT, name TEXT, PRIMARY KEY (world_id, id));""",
    """CREATE TABLE IF NOT EXISTS character_personality (
        world_id TEXT, npc_id TEXT,
        personality_summary TEXT, long_term_goals TEXT,
        initialized INTEGER DEFAULT 0,
        emotional_state TEXT DEFAULT '{}',
        cognitive_profile TEXT DEFAULT '{}',
        trauma_events TEXT DEFAULT '[]',
        bio_revision INTEGER DEFAULT 0,
        bio_fingerprint TEXT DEFAULT '',
        bio_updated_at TIMESTAMP,
        PRIMARY KEY (world_id, npc_id));""",
    """CREATE TABLE IF NOT EXISTS custom_lore (
        id TEXT PRIMARY KEY, name TEXT, lore TEXT);""",
    """CREATE TABLE IF NOT EXISTS dm_campaign_state (
        world_id TEXT PRIMARY KEY, archetype TEXT, mood TEXT, notes TEXT);""",
    """CREATE TABLE IF NOT EXISTS custom_quests (
        quest_id TEXT PRIMARY KEY, world_id TEXT, title TEXT,
        description TEXT, giver_npc_id TEXT, status TEXT,
        faction_id TEXT, motivation TEXT, known_facts TEXT,
        unknown_facts TEXT, stakes TEXT, location TEXT,
        possible_outcomes TEXT, player_involvement TEXT,
        memory_consequences TEXT, provenance TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);""",
    """CREATE TABLE IF NOT EXISTS player_factions (
        world_id TEXT, faction_name TEXT, rank_name TEXT,
        is_custom INTEGER DEFAULT 0,
        joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        status TEXT DEFAULT 'joined',
        PRIMARY KEY (world_id, faction_name));""",
    # Phase 2 intelligence tables (I-01, I-04, I-05, I-07)
    """CREATE TABLE IF NOT EXISTS npc_world_state (
        world_id TEXT, npc_id TEXT,
        last_activity TEXT, activity_summary TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (world_id, npc_id));""",
    """CREATE TABLE IF NOT EXISTS npc_relationships (
        world_id TEXT, npc_a TEXT, npc_b TEXT,
        disposition_delta INTEGER DEFAULT 0,
        relationship_type TEXT DEFAULT 'neutral',
        shared_events TEXT DEFAULT '[]',
        PRIMARY KEY (world_id, npc_a, npc_b));""",
    """CREATE TABLE IF NOT EXISTS world_chronicle (
        event_id TEXT PRIMARY KEY, world_id TEXT,
        event_text TEXT, generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        scope TEXT DEFAULT 'regional');""",
    """CREATE TABLE IF NOT EXISTS player_legend (
        world_id TEXT PRIMARY KEY,
        legend_json TEXT DEFAULT '{}',
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);""",
]


def open_db(world_id: str):
    world_dir = get_world_dir(world_id)
    os.makedirs(world_dir, exist_ok=True)
    db_path = os.path.abspath(os.path.join(world_dir, "fallout3_ai.db"))
    try:
        db = sqlite3.connect(db_path, timeout=20.0)
        db.execute("PRAGMA busy_timeout=20000;")
        if db_path not in _initialized_dbs or not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
            with _db_init_lock:
                cur = db.cursor()
                cur.execute("PRAGMA journal_mode=WAL;")
                for stmt in _SCHEMA_STMTS:
                    cur.execute(stmt)
                # Safe migration: add columns that may not exist in older DBs
                _safe_add_column(cur, "player_factions", "status", "TEXT DEFAULT 'joined'")
                _safe_add_column(cur, "character_personality", "emotional_state", "TEXT DEFAULT '{}'")
                _safe_add_column(cur, "character_personality", "cognitive_profile", "TEXT DEFAULT '{}'")
                _safe_add_column(cur, "character_personality", "trauma_events", "TEXT DEFAULT '[]'")
                _safe_add_column(cur, "character_personality", "bio_revision", "INTEGER DEFAULT 0")
                _safe_add_column(cur, "character_personality", "bio_fingerprint", "TEXT DEFAULT ''")
                _safe_add_column(cur, "character_personality", "bio_updated_at", "TIMESTAMP")
                for column, definition in (
                    ("faction_id", "TEXT"),
                    ("motivation", "TEXT"),
                    ("known_facts", "TEXT DEFAULT '[]'"),
                    ("unknown_facts", "TEXT DEFAULT '[]'"),
                    ("stakes", "TEXT"),
                    ("location", "TEXT"),
                    ("possible_outcomes", "TEXT DEFAULT '[]'"),
                    ("player_involvement", "TEXT"),
                    ("memory_consequences", "TEXT DEFAULT '[]'"),
                    ("provenance", "TEXT DEFAULT '{}'"),
                ):
                    _safe_add_column(cur, "custom_quests", column, definition)
                db.commit()
                _initialized_dbs.add(db_path)
        return db
    except Exception as exc:
        print(f"[MW MEMORY ERROR] Cannot open DB for world '{world_id}': {exc}")
        return None


def _safe_add_column(cur, table: str, col: str, col_def: str) -> None:
    try:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def};")
    except Exception:
        pass


# ── Game database / lore import ───────────────────────────────────────────────

def check_and_import_game_database(world_id: str) -> None:
    db_json = os.path.join(get_world_dir(world_id), "game_database.json")
    esm_items_csv = os.path.join("sentient_data", "esm_items.csv")
    if not os.path.exists(db_json) and not os.path.exists(esm_items_csv):
        return
    mtime = (
        str(os.path.getmtime(db_json))
        if os.path.exists(db_json)
        else ("esm_csv_" + str(os.path.getmtime(esm_items_csv)))
    )
    with _db_init_lock:
        db = open_db(world_id)
        if not db:
            return
        cur = db.cursor()
        cur.execute("SELECT val FROM metadata WHERE key='last_import_mtime'")
        row = cur.fetchone()
        if row and row[0] == mtime:
            db.close(); return
        try:
            db.execute("BEGIN IMMEDIATE;")
            if os.path.exists(db_json):
                print("[MW MEMORY] Importing game_database.json …")
                with open(db_json, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip().rstrip(",")
                        if not line or line in ("[", "]"):
                            continue
                        try:
                            obj = json.loads(line)
                            eid, name, etype = obj.get("id"), obj.get("name"), obj.get("type", "unknown")
                            if eid and name:
                                cur.execute("INSERT OR REPLACE INTO game_database VALUES (?,?,?)", (eid, name, etype))
                        except json.JSONDecodeError:
                            pass
            elif os.path.exists(esm_items_csv):
                import csv as _csv
                for csv_file, id_col, name_col, default_type in (
                    (os.path.join("sentient_data", "esm_items.csv"), "item_id", "name", "Item"),
                    (os.path.join("sentient_data", "esm_npcs.csv"), "npc_id", "name", "NPC"),
                    (os.path.join("sentient_data", "esm_creatures.csv"), "creature_id", "name", "Creature"),
                    (os.path.join("sentient_data", "esm_books.csv"), "book_id", "title", "Book"),
                ):
                    if os.path.exists(csv_file):
                        with open(csv_file, "r", encoding="utf-8", errors="ignore") as cf:
                            for r in _csv.DictReader(cf):
                                eid = r.get(id_col)
                                ename = r.get(name_col)
                                if eid and ename:
                                    cur.execute("INSERT OR REPLACE INTO game_database VALUES (?,?,?)", (eid, ename, default_type))
            cur.execute("INSERT OR REPLACE INTO metadata VALUES ('last_import_mtime',?)", (mtime,))
            db.execute("COMMIT;")
        except Exception as exc:
            db.execute("ROLLBACK;")
            print(f"[MW MEMORY ERROR] game_database import failed: {exc}")
        finally:
            db.close()


def check_and_import_custom_lore(world_id: str) -> None:
    default = os.path.join(get_primary_config_dir(), "custom_lore.json")
    world_dir = get_world_dir(world_id)
    db_json = os.path.join(world_dir, "custom_lore.json")
    if not os.path.exists(db_json) and os.path.exists(default):
        if ensure_world_dir(world_dir):
            shutil.copyfile(default, db_json)
    if not os.path.exists(db_json):
        return
    mtime = str(os.path.getmtime(db_json))
    with _db_init_lock:
        db = open_db(world_id)
        if not db:
            return
        cur = db.cursor()
        cur.execute("SELECT val FROM metadata WHERE key='last_custom_lore_import_mtime'")
        row = cur.fetchone()
        if row and row[0] == mtime:
            db.close(); return
        print("[MW MEMORY] Importing custom_lore.json …")
        try:
            db.execute("BEGIN IMMEDIATE;")
            with open(db_json, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip().rstrip(",")
                    if not line or line in ("[", "]"):
                        continue
                    try:
                        obj = json.loads(line)
                        eid, name, lore = obj.get("id"), obj.get("name"), obj.get("lore")
                        if eid and name:
                            cur.execute("INSERT OR REPLACE INTO custom_lore VALUES (?,?,?)", (eid, name, lore))
                    except json.JSONDecodeError:
                        pass
            cur.execute("INSERT OR REPLACE INTO metadata VALUES ('last_custom_lore_import_mtime',?)", (mtime,))
            db.execute("COMMIT;")
            print("[MW MEMORY] custom_lore.json import done.")
        except Exception as exc:
            db.execute("ROLLBACK;")
            print(f"[MW MEMORY ERROR] custom_lore import failed: {exc}")
        finally:
            db.close()


_ACTOR_NAMES_EXPORT_LOCK = threading.Lock()


def get_actor_names_export_path() -> str:
    return os.path.join("Data", "NVSE", "Plugins", "Sentient", "actor_names.json")


def export_active_actor_names(world_id: str) -> dict[str, str]:
    """Atomically write active world's custom actor names to ``actor_names.json`` for the FOSE plugin HUD."""
    mapping: dict[str, str] = {}
    if world_id:
        db = open_db(world_id)
        if db:
            try:
                cur = db.cursor()
                # Only current-world rows; intentional checkpoint copies rekey their inherited rows.
                cur.execute(
                    "SELECT id, name, world_id FROM character_names WHERE world_id = ?",
                    (world_id,),
                )
                for row in cur.fetchall():
                    raw_id = str(row[0] or "").strip()
                    disp = str(row[1] or "").strip()
                    if not raw_id or not disp:
                        continue
                    key_low = raw_id.lower()
                    mapping[key_low] = disp
                    if "#" in key_low:
                        _base, inst = key_low.split("#", 1)
                        if inst:
                            mapping[inst] = disp
            except Exception as exc:
                print(f"[MW MEMORY WARNING] Failed reading character_names for export: {exc}")
            finally:
                db.close()

    out_path = get_actor_names_export_path()
    try:
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = json.dumps(
            {"world_id": str(world_id or ""), "names": mapping},
            ensure_ascii=False,
        )
        tmp_path = out_path + ".tmp"
        with _ACTOR_NAMES_EXPORT_LOCK:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_path, out_path)
    except OSError as exc:
        print(f"[MW MEMORY WARNING] Failed writing {out_path}: {exc}")
    return mapping


def get_or_assign_stable_actor_name(
    world_id: str,
    entity_id: str,
    base_name: str,
    *,
    race: str = "caucasian",
    role: str = "citizen",
    gender: str = "",
    instance_id: str = "",
) -> str:
    """Return a persistent lore-authentic identity for a generic actor.

    The game remains authoritative for the actor's real record ID and
    existence.  This delegates generation to ``sentient_core.name_generator``
    and persists the assigned display name in ``character_names`` keyed by
    ``canonical_generic_entity_key(entity_id, instance_id, is_generic=True)``.
    """
    if not entity_id or not base_name:
        return base_name
    storage_id = name_generator.canonical_generic_entity_key(
        entity_id, instance_id, is_generic=True
    )
    db = open_db(world_id)
    if not db:
        return base_name
    try:
        cur = db.cursor()
        cur.execute(
            "SELECT name FROM character_names WHERE id=? AND world_id=? LIMIT 1",
            (storage_id, world_id),
        )
        existing = cur.fetchone()
        if existing and existing[0]:
            return str(existing[0])

        cur.execute("SELECT name FROM character_names WHERE world_id=?", (world_id,))
        used = {str(row[0]) for row in cur.fetchall() if row[0]}
        generated = name_generator.generate_lore_name(
            f"{world_id}|{storage_id}",
            race=race,
            gender=gender,
            role=role,
            used_names=used,
            append_role=True,
            base_name=base_name,
        )
        cur.execute(
            "INSERT OR REPLACE INTO character_names(world_id, id, name) VALUES (?,?,?)",
            (world_id, storage_id, generated),
        )
        db.commit()
        db.close()
        db = None
        export_active_actor_names(world_id)
        return generated
    except Exception as exc:
        print(f"[MW MEMORY WARNING] Stable actor naming failed for {storage_id}: {exc}")
        return base_name
    finally:
        if db is not None:
            db.close()


def get_clean_name_for_display(
    world_id: str,
    entity_id: str,
    name: str,
    *,
    race: str = "caucasian",
    role: str = "citizen",
    gender: str = "",
    instance_id: str = "",
    entity_type: str = "",
    creature_type: str = "",
) -> str:
    if entity_id in ("Narrator", "Eavesdrop_Session"):
        return name
    clean_lookup_name = name_generator.strip_instance_number(name) or name
    db = open_db(world_id)
    db_count = 0
    if db:
        try:
            cur = db.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM game_database WHERE name=? AND (type='NPC' OR type='Creature') "
                "AND id NOT GLOB '*[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]' "
                "AND id NOT LIKE '%test%' AND id NOT LIKE '%dummy%' "
                "AND id NOT LIKE '%template%' AND id NOT LIKE '%active%' AND id NOT LIKE '%copy%';",
                (clean_lookup_name,),
            )
            row = cur.fetchone()
            if row and row[0]:
                db_count = int(row[0])
        except Exception:
            pass
        finally:
            db.close()
    if name_generator.is_generic_actor_name(
        name, db_count=db_count, entity_type=entity_type, creature_type=creature_type
    ):
        return get_or_assign_stable_actor_name(
            world_id,
            entity_id,
            name,
            race=race,
            role=role or name,
            gender=gender,
            instance_id=instance_id,
        )
    return name


