"""Permanent verbatim memory: every line an NPC hears or says, kept forever, no AI summaries.

Five parts (user design, 2026-12-14):
1. One row per spoken line (`utterances`), linked to everyone who heard or said it (`heard_by`).
2. A background writer: lines are queued in memory and saved in one transaction every few seconds,
   so conversations never wait on the disk or the database lock.
3. A full-text index (SQLite FTS5, `utterance_fts`) for millisecond lookups over any number of lines.
4. Tags saved with each line, without AI: speaker, place, game names mentioned (`utterance_tags`).
5. A fixed recall budget per prompt: the few older lines that best match who is present, where they are
   and what was just said. Prompt size stays the same however much an NPC remembers.

Anti-bloat (2026-12-14):
- Save markers, not copies: all lines live in ONE shared `permanent_memory.db` next to the world folders.
  Each `heard_by` link records the world (session or save) it was written in and a global sequence
  number. Each world folder holds `heard_lineage.json`: its ancestor worlds, each with the last sequence
  number visible from it. A world sees its own links plus each ancestor's links up to that marker, so
  loading an older save still hides everything said after it. Saves no longer copy any lines.
- Cleanup: session folders older than 7 days whose own save checkpoint still exists are deleted at start.
  Lines are never deleted from the shared log, so no save can lose words.

Only words spoken (or seen) in the game are stored, never prompt instructions to the model.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import threading
import time
import uuid
from typing import Callable, Iterable, List, Optional, Sequence

DB_NAME = "permanent_memory.db"
LINEAGE_FILE = "heard_lineage.json"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS utterances (id INTEGER PRIMARY KEY, h TEXT UNIQUE, speaker TEXT, "
    "text TEXT, place TEXT, kind TEXT, ts REAL)",
    "CREATE TABLE IF NOT EXISTS heard_by (seq INTEGER PRIMARY KEY, world TEXT, npc_id TEXT, utt_id INTEGER, "
    "role TEXT, UNIQUE (world, npc_id, utt_id))",
    "CREATE INDEX IF NOT EXISTS heard_by_npc ON heard_by (npc_id, world, seq)",
    "CREATE TABLE IF NOT EXISTS utterance_tags (utt_id INTEGER, tag TEXT, PRIMARY KEY (tag, utt_id)) WITHOUT ROWID",
    "CREATE VIRTUAL TABLE IF NOT EXISTS utterance_fts USING fts5(text, speaker, place, "
    "content='utterances', content_rowid='id')",
)

_world_dir: Optional[Callable[[str], str]] = None
_name_of: Optional[Callable[[str], str]] = None
_queue: "queue.Queue[tuple]" = queue.Queue()
_seen: set = set()          # (world, npc, hash) already queued this run: skip re-queuing on every save
_seen_lock = threading.Lock()
_names: dict = {}           # lowercased game name -> display name (NPCs), for tags
_flush_done = threading.Condition()
_pending = 0
_started = False
_lineage_cache: dict = {}
_ready_paths: set = set()

SKIP_ENTITIES = ("narrator", "listen_session")


def start(world_dir: Callable[[str], str], known_names: Iterable[str] = (),
          name_of: Optional[Callable[[str], str]] = None) -> None:
    """Called once by the daemon. world_dir maps a world id to its folder (get_world_dir);
    name_of maps a memory id (form id) to the NPC's display name, in memory, no database."""
    global _world_dir, _started, _name_of
    _world_dir = world_dir
    _name_of = name_of
    for n in known_names:
        n = str(n or "").strip()
        if len(n) >= 3:
            _names[n.lower()] = n
    if not _started:
        _started = True
        threading.Thread(target=_writer, name="HeardMemoryWriter", daemon=True).start()


# ----------------------------------------------------------------------------------------- storage paths
def _worlds_root(world_id: str) -> str:
    return os.path.dirname(os.path.abspath(_world_dir(world_id)))


def _connect(world_id: str) -> Optional[sqlite3.Connection]:
    if not _world_dir or not world_id:
        return None
    path = os.path.join(_worlds_root(world_id), DB_NAME)
    db = sqlite3.connect(path, timeout=20.0)
    db.execute("PRAGMA busy_timeout=20000")
    if path not in _ready_paths:
        db.execute("PRAGMA journal_mode=WAL")
        for stmt in _SCHEMA:
            db.execute(stmt)
        db.commit()
        _ready_paths.add(path)
    return db


def _marker(world_id: str) -> tuple[Optional[str], list]:
    """A physical world folder has a storage generation and frozen ancestor generation markers.
    Old list-form markers keep their original storage key; never rewrite existing rows."""
    if not _world_dir:
        return None, []
    if world_id in _lineage_cache:
        return _lineage_cache[world_id]
    path = os.path.join(_world_dir(world_id), LINEAGE_FILE)
    own, lin = world_id, []
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                if raw.get("version") != 2:
                    raise ValueError("unrecognized generation marker version")
                own = raw.get("storage_world")
                if (not isinstance(own, str) or not own.startswith(world_id + "\x1f")
                        or not re.fullmatch(r"[0-9a-f]{32}", own.rsplit("\x1f", 1)[-1])):
                    raise ValueError("generation does not belong to this world folder")
                raw = raw["ancestors"]
            if not isinstance(raw, list):
                raise ValueError("invalid ancestor markers")
            lin = [[str(w), int(m)] for w, m in raw]
            if any(not w or m < 0 for w, m in lin):
                raise ValueError("invalid ancestor bound")
        except Exception as exc:
            print(f"[HEARD MEMORY ERROR] reading {path} failed: {exc}; memory unavailable until valid marker")
            own, lin = None, []
    _lineage_cache[world_id] = own, lin
    return own, lin


def _lineage(world_id: str) -> list:
    return _marker(world_id)[1]


def capture_lineage(src_world_id: str) -> list:
    """Freeze the source's visible ancestor markers and committed own generation at copy initiation."""
    if not src_world_id:
        return []
    own, lin = _marker(src_world_id)
    if own is None:
        raise ValueError("cannot inherit a world with an invalid memory generation")
    db = _connect(src_world_id)
    try:
        top = db.execute("SELECT COALESCE(MAX(seq), 0) FROM heard_by WHERE world=?", (own,)).fetchone()[0]
    finally:
        db.close()
    return [[str(w), int(m)] for w, m in lin] + [[own, int(top)]]


def on_world_copied(src_world_id: str, dst_world_id: str, *, captured: Optional[list] = None) -> None:
    """Publish frozen source markers into a fresh generation, even when the destination folder is reused."""
    if not src_world_id or not dst_world_id or src_world_id == dst_world_id:
        return
    frozen = capture_lineage(src_world_id) if captured is None else captured
    lin = [[str(w), int(m)] for w, m in frozen]
    if any(not w or m < 0 for w, m in lin):
        raise ValueError("invalid captured ancestor bound")
    storage = dst_world_id + "\x1f" + uuid.uuid4().hex
    path = os.path.join(_world_dir(dst_world_id), LINEAGE_FILE)
    # Existing save operation owns this marker. Publish only the complete new generation.
    staged = path + ".pending"
    with open(staged, "w", encoding="utf-8") as f:
        json.dump({"version": 2, "storage_world": storage, "ancestors": lin}, f)
    os.replace(staged, path)
    _lineage_cache[dst_world_id] = storage, lin


def _visible_sql(world_id: str) -> tuple:
    """SQL condition + params: only this generation's own links and frozen ancestor bounds."""
    own, lin = _marker(world_id)
    if own is None:
        return "(0)", []
    parts, params = ["h.world = ?"], [own]
    for anc, top in lin:
        parts.append("(h.world = ? AND h.seq <= ?)")
        params += [anc, top]
    return "(" + " OR ".join(parts) + ")", params


# ----------------------------------------------------------------------------------------- writing
def _hash(speaker: str, text: str) -> str:
    return hashlib.sha1(f"{speaker.strip().lower()}|{text.strip()}".encode("utf-8", "replace")).hexdigest()[:24]


def remember(world_id: str, npc_id: str, role: str, speaker: str, text: str, place: str = "",
             kind: str = "speech") -> None:
    """Queue one line for npc_id. role = 'said' or 'heard'. Returns at once (background writer)."""
    global _pending
    text = str(text or "").strip()
    speaker = str(speaker or "").strip()
    npc_id = str(npc_id or "").strip()
    if not world_id or not npc_id or not text or npc_id.lower() in SKIP_ENTITIES:
        return
    own, _lin = _marker(world_id)
    if own is None:
        return
    h = _hash(speaker, text)
    key = (own, npc_id.lower(), h)
    with _seen_lock:
        if key in _seen:
            return
        _seen.add(key)
    with _flush_done:
        _pending += 1
    # Freeze the generation at enqueue time, not when the background writer eventually wakes.
    _queue.put((world_id, npc_id, role, speaker, text, str(place or "").strip(), kind, h, time.time(), own))


# Memory entries are written by many code paths. These patterns pull only spoken words out of them.
_LINE = re.compile(r"^\s*([A-Z][^:\n]{0,60}?):\s+(.+?)\s*$")
_SAID_ALOUD = re.compile(r"^(.{1,60}?) (?:said aloud|replied aloud to [^:]+?)\s*:\s*\"(.+)\"\s*$", re.S)
_PLACE = re.compile(r" in (.+?)(?: \(Overheard| \[|:|\n|$)")
_PROMPTISH = re.compile(r"^(speak|deliver|write|respond|reply|you are|do not|generate|describe)\b", re.I)


def remember_memory_entries(world_id: str, npc_id: str, npc_name: str, entries: Sequence) -> None:
    """Called from save_memory with an NPC's short-term entries. Model-role entries are the NPC's own
    words; user-role entries yield only 'Name: words' lines and quoted speech, never instructions."""
    if not npc_id or str(npc_id).lower() in SKIP_ENTITIES or str(npc_id).lower().startswith("player_"):
        return
    if not npc_name and _name_of:
        try:
            npc_name = _name_of(str(npc_id).split("#", 1)[0]) or ""
        except Exception as exc:
            print(f"[HEARD MEMORY ERROR] name lookup for '{npc_id}' failed: {exc}")
            npc_name = ""
    for e in entries or ():
        if not isinstance(e, dict):
            continue
        role = str(e.get("role") or "")
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        if role == "model":
            if "\n" in text and _LINE.match(text.split("\n", 1)[0]):
                _remember_block(world_id, npc_id, npc_name, text, "")
            elif not _PROMPTISH.match(text):
                remember(world_id, npc_id, "said", npc_name or npc_id, text)
            continue
        m = _SAID_ALOUD.match(text)
        if m:
            remember(world_id, npc_id, "heard", m.group(1).strip(), m.group(2).strip())
            continue
        if text.startswith("Conversed") or "(Overheard" in text:
            head, _, body = text.partition("\n")
            pm = _PLACE.search(head)
            _remember_block(world_id, npc_id, npc_name, body, pm.group(1).strip() if pm else "")


def _remember_block(world_id, npc_id, npc_name, block, place):
    for line in str(block or "").split("\n"):
        m = _LINE.match(line)
        if not m:
            continue
        speaker, words = m.group(1).strip(), m.group(2).strip()
        if _PROMPTISH.match(words):
            continue
        role = "said" if npc_name and speaker.lower() == str(npc_name).lower() else "heard"
        remember(world_id, npc_id, role, speaker, words, place)


def _tags(speaker: str, text: str, place: str) -> List[str]:
    """Game names mentioned, found by matching 1-3 word spans against known NPC names."""
    out = {"speaker:" + speaker.lower()} if speaker else set()
    if place:
        out.add("place:" + place.lower())
    words = re.findall(r"[A-Za-z'\-]+", text)
    for n in (1, 2, 3):
        for i in range(len(words) - n + 1):
            span = " ".join(words[i:i + n]).lower()
            if span in _names:
                out.add("name:" + span)
    return sorted(out)


def _writer() -> None:
    """One thread, one transaction every couple of seconds."""
    global _pending
    while True:
        batch = [_queue.get()]
        deadline = time.time() + 2.0
        while time.time() < deadline:
            try:
                batch.append(_queue.get(timeout=max(0.05, deadline - time.time())))
            except queue.Empty:
                break
        by_root: dict = {}
        for item in batch:
            by_root.setdefault(_worlds_root(item[0]), []).append(item)
        for items in by_root.values():
            _write(items)
        with _flush_done:
            _pending -= len(batch)
            _flush_done.notify_all()


def _write(items: list) -> None:
    if not items:
        return
    try:
        db = _connect(items[0][0])
    except Exception as exc:
        print(f"[HEARD MEMORY ERROR] could not open the permanent log: {exc}; {len(items)} line(s) not saved")
        return
    if db is None:
        print("[HEARD MEMORY ERROR] permanent log is not initialized; lines not saved")
        return
    try:
        cur = db.cursor()
        for item in items:
            # Older direct test fixtures use the original nine fields and physical world key.
            world_id, npc_id, role, speaker, text, place, kind, h, ts = item[:9]
            storage = item[9] if len(item) > 9 else world_id
            cur.execute("INSERT OR IGNORE INTO utterances (h, speaker, text, place, kind, ts) VALUES (?,?,?,?,?,?)",
                        (h, speaker, text, place, kind, ts))
            if cur.rowcount:
                uid = cur.lastrowid
                cur.execute("INSERT INTO utterance_fts (rowid, text, speaker, place) VALUES (?,?,?,?)",
                            (uid, text, speaker, place))
                cur.executemany("INSERT OR IGNORE INTO utterance_tags (utt_id, tag) VALUES (?,?)",
                                [(uid, t) for t in _tags(speaker, text, place)])
            else:
                uid = cur.execute("SELECT id FROM utterances WHERE h = ?", (h,)).fetchone()[0]
            cur.execute("INSERT OR IGNORE INTO heard_by (world, npc_id, utt_id, role) VALUES (?,?,?,?)",
                        (storage, npc_id.lower(), uid, role))
        db.commit()
    except Exception as exc:
        print(f"[HEARD MEMORY ERROR] saving {len(items)} line(s) failed: {exc}")
        try:
            db.rollback()
        except Exception as rb:
            print(f"[HEARD MEMORY ERROR] rollback failed: {rb}")
    finally:
        db.close()


def flush(timeout: float = 5.0) -> None:
    """Wait until queued lines are on disk (called before a save marks its lineage)."""
    end = time.time() + timeout
    with _flush_done:
        while _pending > 0:
            left = end - time.time()
            if left <= 0:
                print(f"[HEARD MEMORY ERROR] flush timed out with {_pending} line(s) still queued")
                return
            _flush_done.wait(left)


# ----------------------------------------------------------------------------------------- recall
_STOP = set("the a an and or but if of to in on at for with you your i me my we our is are was were be it "
            "that this what who how why when where not no do does did have has had will would can could "
            "just so as they them their he she his her him".split())


def recall(world_id: str, npc_id: str, *, names: Sequence[str] = (), place: str = "", text: str = "",
           exclude: Iterable[str] = (), limit: int = 4) -> List[str]:
    """The best few remembered lines for this moment, verbatim, as 'Speaker: words (place)'.
    Only lines visible on this world's save lineage. Ranked by names present, then what was just said."""
    if not npc_id or not world_id:
        return []
    skip = {str(x).strip() for x in exclude if x}
    out: List[str] = []
    try:
        db = _connect(world_id)
    except Exception as exc:
        print(f"[HEARD MEMORY ERROR] could not open the permanent log for recall: {exc}")
        return []
    if db is None:
        return []
    try:
        vis, vparams = _visible_sql(world_id)
        npc = str(npc_id).lower()
        tags = ["name:" + n.lower() for n in names if n] + ["speaker:" + n.lower() for n in names if n]
        rows = []
        if tags:
            q = ",".join("?" * len(tags))
            rows += db.execute(
                f"SELECT u.speaker, u.text, u.place FROM heard_by h JOIN utterances u ON u.id = h.utt_id "
                f"JOIN utterance_tags t ON t.utt_id = u.id WHERE h.npc_id = ? AND {vis} AND t.tag IN ({q}) "
                f"GROUP BY u.id ORDER BY count(*) DESC, u.id DESC LIMIT ?",
                (npc, *vparams, *tags, limit * 3)).fetchall()
        words = [w for w in re.findall(r"[A-Za-z']{3,}", text.lower()) if w not in _STOP][:12]
        if words:
            match = " OR ".join('"' + w.replace('"', "") + '"' for w in words)
            rows += db.execute(
                f"SELECT u.speaker, u.text, u.place FROM utterance_fts f JOIN utterances u ON u.id = f.rowid "
                f"JOIN heard_by h ON h.utt_id = u.id WHERE h.npc_id = ? AND {vis} AND utterance_fts MATCH ? "
                f"ORDER BY bm25(utterance_fts) LIMIT ?", (npc, *vparams, match, limit * 3)).fetchall()
        if place and len(rows) < limit:
            rows += db.execute(
                f"SELECT u.speaker, u.text, u.place FROM heard_by h JOIN utterances u ON u.id = h.utt_id "
                f"JOIN utterance_tags t ON t.utt_id = u.id WHERE h.npc_id = ? AND {vis} AND t.tag = ? "
                f"ORDER BY h.seq DESC LIMIT ?", (npc, *vparams, "place:" + place.lower(), limit)).fetchall()
        for speaker, words_, where in rows:
            if words_ in skip or any(words_ in s for s in skip):
                continue
            line = f"{speaker}: {words_}" + (f" ({where})" if where else "")
            if line not in out:
                out.append(line)
            if len(out) >= limit:
                break
    except Exception as exc:
        print(f"[HEARD MEMORY ERROR] recall for '{npc_id}' in '{world_id}' failed: {exc}")
    finally:
        db.close()
    return out


# ----------------------------------------------------------------------------------------- cleanup
def cleanup_abandoned_sessions(worlds_root: str, active_world_ids: Iterable[str] = (), days: float = 7.0) -> int:
    """Delete session folders ('<save>_session_<time>') older than `days` whose save checkpoint folder
    ('<save>') still exists, and that are not active. Their lines stay in the shared log (later saves
    made from them reference them through their lineage)."""
    if not os.path.isdir(worlds_root):
        return 0
    active = {str(w) for w in active_world_ids if w}
    cutoff = time.time() - days * 86400
    removed = 0
    for name in os.listdir(worlds_root):
        path = os.path.join(worlds_root, name)
        if "_session_" not in name or name in active or not os.path.isdir(path):
            continue
        parent = name.split("_session_", 1)[0]
        if not os.path.isdir(os.path.join(worlds_root, parent)):
            continue  # the session is the only copy of its save's state (recovery uses it): keep
        try:
            newest = max([os.path.getmtime(path)] + [os.path.getmtime(os.path.join(path, f)) for f in os.listdir(path)])
        except OSError as exc:
            print(f"[MEMORY CLEANUP ERROR] reading {path} failed: {exc}")
            continue
        if newest > cutoff:
            continue
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError as exc:
            print(f"[MEMORY CLEANUP ERROR] deleting {path} failed: {exc}")
    if removed:
        print(f"[MEMORY CLEANUP] deleted {removed} abandoned session folder(s) older than {days:g} days in {worlds_root}")
    return removed


# ----------------------------------------------------------------------------------------- deleted saves
_SAVE_REF = re.compile(rb"world_[A-Za-z0-9_]{6,}")
SAVE_EXTS = (".skse", ".f4se", ".fose", ".nvse", ".obse", ".omwsave")


def referenced_world_ids(save_dirs: Iterable[str], candidates: Iterable[str]) -> Optional[set]:
    """Which candidate world folders a co-save still names. Co-saves store the id with no terminator
    (the next record's bytes follow it), so each folder name is matched exactly: found in the bytes
    and not followed by another id character that would make it a longer id (_3 vs _30).
    None (nothing may be deleted) when no save folder exists, no co-save exists, or ANY co-save
    carries no world id: that save's memories cannot be tied to a folder, so no folder is provably unused."""
    names = [n.encode("ascii", "replace") for n in candidates]
    ids: set = set()
    found_dir = False
    cosaves = 0
    for d in save_dirs:
        d = os.path.expandvars(os.path.expanduser(d))
        if not os.path.isdir(d):
            continue
        found_dir = True
        for base, _dirs, files in os.walk(d):
            for f in files:
                if not f.lower().endswith(SAVE_EXTS):
                    continue
                try:
                    with open(os.path.join(base, f), "rb") as fh:
                        data = fh.read()
                except OSError as exc:
                    print(f"[MEMORY CLEANUP ERROR] reading save {f} failed: {exc}; deleted-save check skipped")
                    return None
                cosaves += 1
                if not _SAVE_REF.search(data):
                    print(f"[MEMORY CLEANUP] co-save {f} has no Sentient world id; deleted-save check skipped")
                    return None
                for n in names:
                    i = data.find(n)
                    while i >= 0:
                        nxt = data[i + len(n):i + len(n) + 2]
                        # longer id = next byte is a digit, or "_" followed by a digit
                        if not (nxt[:1].isdigit() or (nxt[:1] == b"_" and nxt[1:2].isdigit())):
                            ids.add(n.decode("ascii"))
                            break
                        i = data.find(n, i + 1)
    if not found_dir or not cosaves:
        print("[MEMORY CLEANUP] no save folder or co-save found; deleted-save check skipped")
        return None
    return ids


def cleanup_deleted_saves(worlds_root: str, save_dirs: Iterable[str], save_days: float = 1.0,
                          session_days: float = 7.0) -> int:
    """Delete save folders whose save file is gone (deleted or overwritten), older than save_days, and
    their session folders older than session_days. Lines stay in the shared log."""
    if not os.path.isdir(worlds_root):
        return 0
    ids = referenced_world_ids(save_dirs, [n for n in os.listdir(worlds_root) if n.startswith("world_")])
    if ids is None:
        return 0
    now = time.time()
    removed = 0
    for name in os.listdir(worlds_root):
        path = os.path.join(worlds_root, name)
        if not name.startswith("world_") or not os.path.isdir(path):
            continue
        save_id = name.split("_session_", 1)[0]
        if save_id in ids:
            continue
        is_session = "_session_" in name
        if not is_session and not os.path.isfile(os.path.join(path, ".frozen")):
            continue  # not a save checkpoint (an unsaved new game): leave it
        try:
            age = now - os.path.getmtime(path)
        except OSError as exc:
            print(f"[MEMORY CLEANUP ERROR] reading {path} failed: {exc}")
            continue
        if age < (session_days if is_session else save_days) * 86400:
            continue
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError as exc:
            print(f"[MEMORY CLEANUP ERROR] deleting {path} failed: {exc}")
    if removed:
        print(f"[MEMORY CLEANUP] deleted {removed} folder(s) of saves that no longer exist in {worlds_root}")
    return removed


def cleanup_all(worlds_root: str, save_dirs: Iterable[str]) -> None:
    cleanup_deleted_saves(worlds_root, list(save_dirs))
    cleanup_abandoned_sessions(worlds_root)
