"""Sentient NPC Engine: the lore library, built from the player's own load order (read-only).

Every active plugin, vanilla and modded, in load order (the game's live_map resolves the order through MO2):

* books, notes and terminals, split into passages;
* every dialogue line with who may say it (GetIsID / GetInFaction / GetIsClass / GetIsRace / GetInCell
  conditions in TES4-family games; the actor / faction / class / race / cell fields of a TES3 INFO);
* quest names, stage journal text and objectives;
* NPC records (name, race, class, factions, AI packages with their schedules, source plugin);
* every named thing (places, factions, people, items, quests, books) for the invented-name check,
  and the vocabulary of all that text.

The result is one SQLite file with full-text search (FTS5), rebuilt only when the load order changes.
Standard library only. Stamped into each game's Python package by stamp.py.
"""
from __future__ import annotations

import hashlib
import json
import mmap
import os
import re
import sqlite3
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

VERSION = 13
# Each game's own library version: raising one rebuilds only that game's library.
#   fallout3, newvegas 1: towns named by map markers.  skyrimse, skyrimle, fallout4 1: relationship records.
GAME_VERSIONS: dict[str, int] = {"fallout3": 1, "newvegas": 2, "skyrimse": 2, "skyrimle": 2, "fallout4": 2, "morrowind": 6}
# Games whose towns are named by their map markers: they have no location tree, and their buildings' doors open onto
# unnamed exterior cells (Goodsprings, Tenpenny Tower), so without markers a saloon or a house became its own "town".
MARKER_TOWN_GAMES = ("fallout3", "newvegas")
# relationship ranks (RELA DATA), in the games' own order
_RANKS = ("lover", "ally", "confidant", "friend", "acquaintance", "rival", "foe", "enemy", "archnemesis")
# map marker types (REFR TNAM) that are places where people live: City, Settlement, Encampment, Military, Vault
_LIVED_MARKERS = (1, 2, 3, 8, 14)

# game -> (format, record header size, localized strings, light plugins)
ENGINES: dict[str, tuple[str, int, bool, bool]] = {
    "morrowind": ("tes3", 16, False, False),
    "oblivion": ("tes4", 20, False, False),
    "fallout3": ("tes4", 24, False, False),
    "newvegas": ("tes4", 24, False, False),
    "skyrimle": ("tes4", 24, True, False),
    "skyrimse": ("tes4", 24, True, True),
    "fallout4": ("tes4", 24, True, True),
}
BASE_MASTERS = {
    "morrowind": ("morrowind.esm", "tribunal.esm", "bloodmoon.esm"),
    "oblivion": ("oblivion.esm", "dlcshiveringisles.esp", "knights.esp", "dlcbattlehorncastle.esp",
                 "dlcfrostcrag.esp", "dlcthievesden.esp", "dlcvilelair.esp", "dlcmehrunesrazor.esp",
                 "dlcspelltomes.esp", "dlcorrery.esp", "dlchorsearmor.esp"),
    "fallout3": ("fallout3.esm", "anchorage.esm", "thepitt.esm", "brokensteel.esm", "pointlookout.esm", "zeta.esm"),
    "newvegas": ("falloutnv.esm", "deadmoney.esm", "honesthearts.esm", "oldworldblues.esm", "lonesomeroad.esm",
                 "gunrunnersarsenal.esm", "classicpack.esm", "mercenarypack.esm", "tribalpack.esm",
                 "caravanpack.esm"),
    "skyrimle": ("skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm"),
    "skyrimse": ("skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm"),
    "fallout4": ("fallout4.esm", "dlcrobot.esm", "dlcworkshop01.esm", "dlccoast.esm", "dlcworkshop02.esm",
                 "dlcworkshop03.esm", "dlcnukaworld.esm", "dlcultrahighresolution.esm"),
}


def is_base_plugin(game: str, plugin: str) -> bool:
    """Vanilla masters and official DLC (Creation Club content counts as vanilla too)."""
    low = (plugin or "").lower()
    return low in BASE_MASTERS.get(game, ()) or low.startswith("cc") or low.startswith("ttw") or low == "taleoftwowastelands.esm"


# Records whose FULL name goes into the names table, beyond the ones parsed in full.
NAME_TYPES = {
    b"ALCH", b"AMMO", b"ARMO", b"WEAP", b"MISC", b"KEYM", b"INGR", b"CONT", b"ACTI", b"SPEL", b"SHOU", b"CREA",
    b"BOOK", b"NOTE", b"TERM", b"FLOR", b"FURN", b"CLOT", b"SGST", b"SLGM", b"APPA", b"LIGH", b"REGN", b"HDPT",
    b"PERK", b"ENCH", b"MGEF", b"CMNY", b"CCRD", b"CHIP", b"CSNO", b"IMOD", b"RCPE", b"WTHR",
}
FULL_TYPES = {b"NPC_", b"RACE", b"CLAS", b"FACT", b"BOOK", b"NOTE", b"TERM", b"QUST", b"DIAL", b"CELL", b"WRLD",
              b"LCTN", b"PACK", b"CREA", b"KYWD", b"RELA", b"ASTP"}
# player homes and settlements: Skyrim / Fallout 4 tag their locations; the older games say it in the cell's editor id
HOME_KEYWORDS = {"loctypeplayerhouse": "house", "loctypeworkshopsettlement": "settlement"}
DEV_CELL = re.compile(r"(?i)\b(test(ing)?|holding (pen|cell)|dummy|debug|dev|unused|qa)\b")
TOWN_KEYWORDS = {"loctypecity", "loctypetown", "loctypesettlement", "loctypeworkshopsettlement"}
HOME_EDID = re.compile(r"(?i)player_?(house|home|room|suite|shack|manor|quarters)|presidentialsuite")
WANTED_TOP = FULL_TYPES | NAME_TYPES

F_GETINCELL, F_GETISCLASS, F_GETISRACE, F_GETINFACTION, F_GETISID = 67, 68, 69, 71, 72

_SUB = struct.Struct("<4sH")
_U32 = struct.Struct("<I")
_F32 = struct.Struct("<f")

PASSAGE = 420
MAX_PASSAGES = 14
WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\-]{1,30}")


# ----------------------------------------------------------------------------------------- text helpers
def _cstr(b: bytes) -> str:
    raw = bytes(b).split(b"\0", 1)[0]
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace").strip()


_TAG_RE = re.compile(r"<[^>]{0,200}>|\[pagebreak\]", re.I)
_MW_LINK_RE = re.compile(r"@([^#@]{1,60})#")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")


_NOTE_RE = re.compile(r"\{[^{}]{0,160}\}")


def clean_text(text: str) -> str:
    text = _NOTE_RE.sub(" ", _MW_LINK_RE.sub(r"\1", text or ""))   # {designer notes} in Fallout dialogue
    text = re.sub(r"<br\s*/?>|<p[^>]*>|</p>|<div[^>]*>", "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    lines = [_SPACE_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    out, blank = [], False
    for ln in lines:
        if not ln:
            if not blank and out:
                out.append("")
            blank = True
            continue
        out.append(ln)
        blank = False
    return "\n".join(out).strip()


def passages(text: str, size: int = PASSAGE, limit: int = MAX_PASSAGES) -> list[str]:
    """Paragraph-aware chunks of about ``size`` characters."""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    out: list[str] = []
    cur = ""
    for p in paras:
        if len(p) > size * 1.6:
            sents = re.split(r"(?<=[.!?])\s+", p)
        else:
            sents = [p]
        for s in sents:
            if cur and len(cur) + len(s) + 1 > size:
                out.append(cur)
                cur = s
                if len(out) >= limit:
                    return out
            else:
                cur = f"{cur} {s}".strip()
    if cur and len(out) < limit:
        out.append(cur)
    return out


def split_words(edid: str) -> list[str]:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", edid or "")
    s = re.sub(r"([A-Za-z])(\d)", r"\1 \2", s)
    s = re.sub(r"[_\-]+", " ", s)
    return [w.lower() for w in s.split() if w]


# ----------------------------------------------------------------------------------------- strings tables
def _parse_strings(data: bytes, prefixed: bool, legacy_encoding: Optional[str] = "cp1252") -> dict[int, str]:
    out: dict[int, str] = {}
    if not data:
        return out
    if len(data) < 8:
        raise ValueError("truncated localized string table header")
    count, size = struct.unpack_from("<II", data)
    base = 8 + 8 * count
    end = base + size
    if base > len(data) or end > len(data):
        raise ValueError("localized string table directory or payload truncated")
    for k in range(count):
        sid, off = struct.unpack_from("<II", data, 8 + 8 * k)
        a = base + off
        if a >= end:
            raise ValueError(f"localized string {sid} offset outside declared payload")
        if prefixed:
            if a + 4 > end:
                raise ValueError(f"localized string {sid} length truncated")
            n = _U32.unpack_from(data, a)[0]
            if a + 4 + n > end:
                raise ValueError(f"localized string {sid} bytes truncated")
            raw = data[a + 4:a + 4 + n].split(b"\0", 1)[0]
        else:
            b = data.find(b"\0", a, end)
            if b < 0:
                raise ValueError(f"localized string {sid} has no terminator")
            raw = data[a:b]
        try:
            value = raw.decode("utf-8")
        except UnicodeDecodeError:
            if not legacy_encoding:
                raise ValueError(f"localized string {sid}: unsupported non-UTF-8 encoding for selected language")
            value = raw.decode(legacy_encoding, "strict")
        if sid in out and out[sid] != value:
            raise ValueError(f"localized string {sid} has conflicting duplicate entries")
        out[sid] = value
    return out


def resolve_string_locale(game: str, game_root: Path, profile_lookup: Callable) -> tuple[str, str]:
    """Read the selected profile's configured locale, never guess a language from an archive name."""
    names = {"skyrimle": ("Skyrim", "Skyrim"), "skyrimse": ("Skyrim Special Edition", "Skyrim"),
             "fallout4": ("Fallout4", "Fallout4")}
    folder, stem = names[game]
    profile = profile_lookup(game_root)
    base = Path(os.environ.get("USERPROFILE") or Path.home()) / "Documents" / "My Games" / folder
    paths = []
    if profile is not None:
        prof = Path(profile["profile"])
        settings = prof / "settings.ini"
        flags = re.findall(r"(?im)^\s*LocalSettings\s*=\s*(true|false)\s*$",
                           settings.read_text(encoding="utf-8-sig", errors="replace"))
        if len(set(x.casefold() for x in flags)) != 1:
            raise RuntimeError("MO2 profile LocalSettings flag is missing or ambiguous")
        if flags[0].casefold() == "true":
            base = prof
        if (prof / "initweaks.ini").is_file():
            paths.append(prof / "initweaks.ini")
    primary = base / (stem + ".ini")
    if not primary.is_file():
        raise RuntimeError(f"configured game language INI missing: {primary}")
    paths.insert(0, primary)
    custom = base / (stem + "Custom.ini")
    if custom.is_file():
        paths.append(custom)
    found = []
    for path in paths:
        raw = path.read_bytes()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig", errors="replace")
        vals = re.findall(r"(?im)^\s*sLanguage\s*=\s*([A-Za-z_-]+)\s*(?:[;#].*)?$", text)
        found += [(v.casefold(), str(path.resolve())) for v in vals]
    values = {v for v, _ in found}
    if len(values) != 1:
        raise RuntimeError("game language missing or conflicting in selected INIs")
    return next(iter(values)), "|".join(sorted({path for _, path in found}))


class LStrings:
    """STRINGS / DLSTRINGS / ILSTRINGS of each localized plugin, found the way the game finds them."""

    def __init__(self, read_file: Callable[[str], Optional[bytes]], language: str = "english"):
        self.read_file = read_file
        self.language = language.casefold()
        # Only actual configured token (English's known two naming conventions are equivalent).
        self.languages = tuple(dict.fromkeys((self.language, "en" if self.language == "english" else "english"))) if self.language in ("english", "en") else (self.language,)
        self.tables: dict[tuple[str, str], dict[int, str]] = {}
        self.missing: set[tuple[str, str, int]] = set()

    def table(self, plugin: str, ext: str) -> dict[int, str]:
        stem = plugin.rsplit(".", 1)[0].lower()
        key = (stem, ext)
        if key not in self.tables:
            data = None
            for lang in self.languages:
                data = self.read_file(f"strings\\{stem}_{lang}.{ext}")
                if data:
                    break
            try:
                # Current installed English assets verify this legacy decoding. Other
                # language data may be UTF-8; never silently force English cp1252 onto it.
                self.tables[key] = _parse_strings(
                    data or b"", prefixed=ext != "strings",
                    legacy_encoding="cp1252" if self.language in ("english", "en") else None)
            except (ValueError, UnicodeError) as exc:
                raise ValueError(f"{plugin} {self.language}.{ext}: {exc}") from exc
        return self.tables[key]

    def get(self, plugin: str, sid: int, ext: str) -> str:
        if not sid:
            return ""
        s = self.table(plugin, ext).get(sid)
        if s is None:
            self.missing.add((plugin, ext, sid))
        return s or ""


# ----------------------------------------------------------------------------------------- collected data
class Collected:
    def __init__(self) -> None:
        self.docs: list[tuple] = []          # (kind, title, body, plugin, place, topic)
        self.links: list[tuple[int, str, str]] = []  # (doc index, link kind, key)
        self.npcs: dict[str, dict[str, Any]] = {}
        self.names: dict[str, tuple[str, str]] = {}   # lower -> (display, kind)
        self.fid_names: dict[str, tuple[str, str]] = {}  # canonical key -> (kind, name)
        self.packs: dict[str, dict[str, Any]] = {}
        self.pending_info: list[tuple[int, list[tuple[str, str]]]] = []  # doc index, [(link kind, raw key)]
        self.quest_docs: list[int] = []
        self.refs: dict[str, tuple] = {}   # placed ref -> (NPC base key, cell key, worldspace key, grid x, grid y)
        self.loc_kw: dict[str, tuple[str, list[str], str]] = {}   # location key -> (name, keyword keys, parent)
        self.places: set[tuple[str, str]] = set()           # (town, named place in it)
        self.doors: dict[str, tuple[str, str, int, int]] = {}   # door ref -> (cell, worldspace, grid x, grid y)
        self.grid: dict[tuple[str, int, int], str] = {}     # (worldspace, x, y) -> named exterior cell
        self.marks: dict[str, tuple[str, int, int, str, int, bool]] = {}  # map marker ref -> (worldspace, x, y, name,
        #                                                                     type, quest-enabled); an override replaces it
        self.world_cells: dict[str, int] = {}                # worldspace -> exterior cell count
        self.world_parent: dict[str, str] = {}               # worldspace -> parent worldspace
        self.tes3_rooms: dict[tuple[str, str], tuple[str, str, str]] = {}
        self.tes3_placed: dict[tuple[str, str], tuple[str, str, str, str, int | None, str]] = {}
        self.tes3_defs: dict[str, tuple[str, str, str, str, str]] = {}
        self.tes3_classes: dict[str, tuple[str, str, str, str]] = {}  # key -> (edid, name, description, winning plugin)
        self.tes3_npc_records: dict[str, tuple[str, str, str, str, str]] = {}
        self.tes3_npc_origins: dict[str, str] = {}
        self.tes3_infos: dict[tuple[str, str], tuple] = {}
        self.tes3_scripts: dict[str, tuple[str, str, str, str]] = {}
        self.teleports: list[tuple[str, str]] = []           # (cell the door is in, door it leads to)
        self.cells: dict[str, tuple[str, str, str]] = {}     # cell key -> (editor id, name, location key)
        self.homes: dict[str, tuple[str, str]] = {}          # lower name -> (name, "house" | "settlement")
        self.assoc: dict[str, str] = {}                      # association type (ASTP) -> editor id ("ParentChild")
        self.relas: dict[str, tuple[str, str, int, str]] = {}  # relationship (RELA) -> (parent NPC, child NPC, rank,
        #                                                        association type); an override replaces it
        self.relations: list[tuple[str, str, str, str]] = []  # (NPC, NPC, rank, kind "parent child"), named NPCs only
        self._lines: dict[str, int] = {}

    def name(self, text: str, kind: str) -> None:
        text = (text or "").strip()
        if 2 <= len(text) <= 80 and not text.startswith(("<", "[")):
            low = text.lower()
            if low not in self.names or kind in ("place", "faction", "npc"):
                self.names[low] = (text, kind)

    def doc(self, kind: str, title: str, body: str, plugin: str, place: str = "", topic: str = "") -> int:
        if not _english(body):
            kind = "foreign"   # a translation or foreign-language mod: kept for its links, never quoted
        if kind == "line":   # the same line under several records: one entry, every speaker link kept
            seen = self._lines.get(body)
            if seen is not None:
                return seen
            self._lines[body] = len(self.docs)
        self.docs.append((kind, title or "", body, plugin, place or "", topic or ""))
        return len(self.docs) - 1


_EN = set("""the and of to a in is it you that he was for on are with as i his they be at one have this from or had by not
but what all were we when your can said there an which she do how their if will up other about out many then them these so
some her would make like him into has two more no could my than been who its now did get come may me our""".split())


def _english(text: str) -> bool:
    """False for text in another script or another language (a translation mod), so NPCs never quote it."""
    words = re.findall(r"[A-Za-z']+", text or "")
    if len(text or "") >= 40 and sum(len(w) for w in words) < 0.5 * len(re.sub(r"\s", "", text)):
        return False
    if len(words) >= 10:
        return sum(w.lower() in _EN for w in words) / len(words) >= 0.12
    return True


# ----------------------------------------------------------------------------------------- TES4 family
def _subrecords(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    i, big, n = 0, None, len(data)
    while i + 6 <= n:
        typ, size = _SUB.unpack_from(data, i)
        i += 6
        if typ == b"XXXX":
            big = _U32.unpack_from(data, i)[0]
            i += size
            continue
        if big is not None:
            size, big = big, None
        yield typ, data[i:i + size]
        i += size


class Tes4Plugin:
    def __init__(self, game: str, name: str, path: Path, header: int):
        self.game, self.name, self.path, self.header = game, name, path, header
        self._fh = open(path, "rb")
        self.mm = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
        typ, size, flags = struct.unpack_from("<4sII", self.mm, 0)
        if typ != b"TES4":
            raise ValueError(f"{name}: not a TES4-format plugin")
        self.flags = flags
        self.localized = bool(flags & 0x80) and ENGINES[game][2]
        self.light = ENGINES[game][3] and (bool(flags & 0x200) or name.lower().endswith(".esl"))
        self.masters = [_cstr(v) for t, v in _subrecords(self.mm[header:header + size]) if t == b"MAST"]
        self.first = header + size
        self.owner_keys: list[Optional[str]] = []

    def close(self) -> None:
        try:
            self.mm.close()
            self._fh.close()
        except Exception:
            pass

    def key(self, fid: int) -> Optional[str]:
        """Canonical key of a form ID: the plugin that created it plus the low bits."""
        if not fid:
            return None
        hi = fid >> 24
        owner = self.owner_keys[hi] if hi < len(self.owner_keys) else self.owner_keys[-1]
        if owner is None:
            return None
        return f"{owner}:{fid & 0xFFFFFF:06X}"

    def owner(self, fid: int) -> str:
        hi = fid >> 24
        return self.masters[hi] if hi < len(self.masters) else self.name


class Tes4Scanner:
    def __init__(self, game: str, out: Collected, lstrings: Optional[LStrings]):
        self.game = game
        self.out = out
        self.lstrings = lstrings
        self.header = ENGINES[game][1]
        self.oblivion = game == "oblivion"
        # FNV INFOs override independently of their DIAL; defer publishing until the full load order.
        self._fnv_topics: dict[str, dict] = {}
        self._fnv_infos: dict[str, tuple | None] = {}
        self._cell = ""
        self._world = ""

    # -- strings
    def text(self, p: Tes4Plugin, v: bytes, ext: str = "strings") -> str:
        if p.localized and len(v) == 4 and self.lstrings is not None:
            return self.lstrings.get(p.name, _U32.unpack_from(v)[0], ext)
        return _cstr(v)

    def record(self, p: Tes4Plugin, off: int) -> tuple[bytes, int, int, bytes]:
        typ, size, flags, fid = struct.unpack_from("<4sIII", p.mm, off)
        data = p.mm[off + self.header: off + self.header + size]
        strict = self.game == "newvegas"
        if strict and len(data) != size:
            raise ValueError(f"{p.name}: truncated {typ!r} record at {off}")
        if flags & 0x00040000:
            try:
                if strict and len(data) < 4:
                    raise ValueError(f"{p.name}: invalid compressed record at {off}")
                declared = _U32.unpack_from(data)[0] if strict else None
                data = zlib.decompress(data[4:])
                if strict and len(data) != declared:
                    raise ValueError(f"{p.name}: compressed record size mismatch at {off}")
            except zlib.error as exc:
                if strict:
                    raise ValueError(f"{p.name}: corrupt compressed record at {off}") from exc
                data = b""
        return typ, flags, fid, data

    def scan(self, p: Tes4Plugin) -> None:
        mm, H = p.mm, self.header
        i, end = p.first, len(mm)
        while i + H <= end:
            typ, size, label = struct.unpack_from("<4sII", mm, i)
            if typ != b"GRUP":
                if self.game == "newvegas" and i + H + size > end:
                    raise ValueError(f"{p.name}: truncated top-level record at {i}")
                i += H + size
                continue
            gend = i + size
            if self.game == "newvegas" and (size < H or gend > end):
                raise ValueError(f"{p.name}: invalid top-level group at {i}")
            lab = struct.pack("<I", label)
            if lab in WANTED_TOP:
                self._walk(p, i + H, gend, lab, world=None)
            i = gend
        if self.game == "newvegas" and i != end:
            raise ValueError(f"{p.name}: truncated top-level header at {i}")

    def _walk(self, p: Tes4Plugin, start: int, end: int, top: bytes, world: Optional[str], topic: Optional[dict] = None) -> None:
        mm, H = p.mm, self.header
        i = start
        while i + H <= end:
            typ, size, label, gtype = struct.unpack_from("<4sIII", mm, i)
            if typ == b"GRUP":
                gend = i + size
                if self.game == "newvegas" and (size < H or gend > end):
                    raise ValueError(f"{p.name}: invalid nested group at {i}")
                if top == b"DIAL" and gtype == 7:
                    info_topic = {"key": p.key(label)} if self.game == "newvegas" else topic
                    self._walk(p, i + H, gend, b"INFO", world, info_topic)
                elif top in (b"CELL", b"WRLD") and gtype in (1, 2, 3, 4, 5):
                    if gtype == 1:
                        self._world = p.key(label) or ""
                    self._walk(p, i + H, gend, top, p.key(label) if gtype == 1 else world)
                elif top in (b"CELL", b"WRLD") and gtype == 6:
                    # cell children: exterior persistent refs name places; NPC placements (ACHR) say where people live
                    self._cell = p.key(label) or ""
                    self._walk(p, i + H, gend, b"REFR" if top == b"WRLD" else b"KIDS", world)
                elif top in (b"REFR", b"KIDS") and gtype in (8, 9):
                    self._walk(p, i + H, gend, top if gtype == 8 else b"TEMP", world)
                elif top == b"QUST" and gtype == 10:
                    self._walk(p, i + H, gend, b"DIAL", world)   # Fallout 4 keeps topics under their quest
                i = gend
                continue
            rec_end = i + H + size
            if self.game == "newvegas" and rec_end > end:
                raise ValueError(f"{p.name}: truncated group child at {i}")
            flags = struct.unpack_from("<I", mm, i + 8)[0]
            if self.game == "newvegas" and flags & 0x20 and typ in (b"DIAL", b"INFO"):
                deleted_id = p.key(struct.unpack_from("<I", mm, i + 12)[0])
                if deleted_id:
                    if typ == b"INFO":
                        self._fnv_infos[deleted_id] = None
                    else:
                        self._fnv_topics[deleted_id] = {"deleted": True}
            if not flags & 0x20:  # deleted
                if top in (b"REFR", b"KIDS", b"TEMP"):
                    if typ == b"ACHR":
                        self._achr(p, i, world)
                    elif typ == b"REFR" and top in (b"REFR", b"KIDS"):
                        self._refr(p, i, world, top == b"REFR")
                elif top == b"DIAL" and typ == b"DIAL":
                    topic = self._dial(p, i)
                elif top == b"INFO" and typ == b"INFO":
                    self._info(p, i, topic or {})
                elif typ in WANTED_TOP or typ == b"CELL":
                    self._rec(p, i, typ)
            i = rec_end
        if self.game == "newvegas" and i != end:
            raise ValueError(f"{p.name}: truncated group child header at {i}")

    # -- records
    def _rec(self, p: Tes4Plugin, off: int, typ: bytes) -> None:
        _t, _f, fid, data = self.record(p, off)
        key = p.key(fid)
        out = self.out
        edid = full = ""
        subs = list(_subrecords(data))
        for t, v in subs:
            if t == b"EDID":
                edid = _cstr(v)
            elif t == b"FULL" and not full:
                full = self.text(p, v)
        if typ == b"ASTP":   # an association type: "ParentChild", "Spouse", "Courting"
            if key:
                out.assoc[key] = edid
            return
        if typ == b"RELA":   # a relationship (Skyrim, Fallout 4): two NPCs, a rank and an association type
            data = next((v for t, v in subs if t == b"DATA" and len(v) >= 16), None)
            if key and data is not None:
                a, c, rank, _u, _fl, assoc = struct.unpack_from("<IIHBBI", data)
                out.relas[key] = (p.key(a) or "", p.key(c) or "", rank, (p.key(assoc) or "") if assoc else "")
            return
        kind = {b"NPC_": "npc", b"CREA": "npc", b"RACE": "race", b"CLAS": "class", b"FACT": "faction",
                b"CELL": "place", b"WRLD": "place", b"LCTN": "place", b"QUST": "quest", b"BOOK": "book",
                b"NOTE": "book", b"TERM": "terminal", b"REGN": "place"}.get(typ, "thing")
        if full:
            out.name(full, kind)
        if key and (full or edid):
            out.fid_names[key] = (kind, full or edid)
        if typ in (b"NPC_", b"CREA"):
            self._npc(p, key, edid, full, subs, typ == b"CREA")
        elif typ == b"PACK":
            self._pack(p, key, edid, subs)
        elif typ in (b"BOOK", b"NOTE", b"TERM"):
            self._book(p, typ, full or edid, subs)
        elif typ == b"QUST":
            self._quest(p, full, edid, subs)
        elif typ == b"LCTN" and key:
            kws = [p.key(x) for t, v in subs if t == b"KWDA" for x in struct.unpack_from(f"<{len(v) // 4}I", v)]
            parent = next((p.key(_U32.unpack_from(v, 0)[0]) for t, v in subs if t == b"PNAM" and len(v) >= 4), "")
            out.loc_kw[key] = (full, [k for k in kws if k], parent or "")
        elif typ == b"WRLD" and key:
            parent = next((p.key(_U32.unpack_from(v, 0)[0]) for t, v in subs if t == b"WNAM" and len(v) >= 4), "")
            if parent:
                out.world_parent[key] = parent   # a city worldspace (Whiterun, Chorrol, Diamond City) inside a bigger one
        elif typ == b"CELL" and key:
            loc = next((p.key(_U32.unpack_from(v, 0)[0]) for t, v in subs if t == b"XLCN" and len(v) >= 4), "")
            out.cells[key] = (edid, full, loc or "")
            grid = next((struct.unpack_from("<ii", v, 0) for t, v in subs if t == b"XCLC" and len(v) >= 8), None)
            if grid is not None and self._world:
                out.world_cells[self._world] = out.world_cells.get(self._world, 0) + 1
                if full:
                    out.grid[(self._world, grid[0], grid[1])] = full

    def _npc(self, p: Tes4Plugin, key: Optional[str], edid: str, full: str, subs: list, creature: bool) -> None:
        if not key:
            return
        rec = self.out.npcs.get(key) or {"key": key, "edid": edid, "name": full, "race": "", "class": "",
                                          "factions": [], "packages": [], "plugin": key.split(":", 1)[0],
                                          "creature": creature, "voice": ""}
        rec["edid"] = edid or rec["edid"]
        rec["name"] = full or rec["name"]
        facts, packs = [], []
        for t, v in subs:
            if t == b"RNAM" and len(v) >= 4:
                rec["race"] = p.key(_U32.unpack_from(v)[0]) or rec["race"]
            elif t == b"CNAM" and len(v) >= 4 and not creature:
                rec["class"] = p.key(_U32.unpack_from(v)[0]) or rec["class"]
            elif t == b"SNAM" and len(v) >= 5:
                k = p.key(_U32.unpack_from(v)[0])
                if k:
                    facts.append(k)
            elif t == b"PKID" and len(v) >= 4:
                k = p.key(_U32.unpack_from(v)[0])
                if k:
                    packs.append(k)
            elif t == b"VTCK" and len(v) >= 4:
                rec["voice"] = p.key(_U32.unpack_from(v)[0]) or ""
        if facts:
            rec["factions"] = facts
        if packs:
            rec["packages"] = packs
        self.out.npcs[key] = rec

    def _pack(self, p: Tes4Plugin, key: Optional[str], edid: str, subs: list) -> None:
        if not key:
            return
        hour, dur, ptype, loc = -1, 0, -1, ""
        for t, v in subs:
            if t == b"PSDT" and len(v) >= 8:
                hour = struct.unpack_from("<b", v, 3)[0]
                if len(v) >= 12:   # Skyrim / Fallout 4: month, weekday, date, hour, minute, 3 unused, minutes
                    dur = struct.unpack_from("<i", v, 8)[0] / 60.0
                else:
                    dur = float(struct.unpack_from("<i", v, 4)[0])
            elif t == b"PKDT" and len(v) >= 4:
                ptype = v[2] if (self.oblivion and len(v) < 8) else (v[4] if len(v) >= 5 else -1)
            elif t == b"PLDT" and len(v) >= 8 and _U32.unpack_from(v, 0)[0] == 1:   # "in cell"
                loc = p.key(_U32.unpack_from(v, 4)[0]) or ""
        self.out.packs[key] = {"edid": edid, "hour": hour, "dur": dur, "type": ptype, "loc": loc}

    def _book(self, p: Tes4Plugin, typ: bytes, title: str, subs: list) -> None:
        texts: list[str] = []
        for t, v in subs:
            if typ == b"BOOK" and t in (b"DESC",):
                texts.append(self.text(p, v, "dlstrings"))
            elif typ == b"NOTE" and t == b"TNAM":
                texts.append(self.text(p, v, "dlstrings"))
            elif typ == b"TERM" and t in (b"DESC", b"RNAM", b"ITXT", b"UNAM"):
                # Fallout 4 localized menu/result fields use STRINGS; DESC uses DLSTRINGS.
                texts.append(self.text(p, v, "dlstrings" if t == b"DESC" else "strings"))
        body = clean_text("\n\n".join(x for x in texts if x))
        if len(body) < 40:
            return
        kind = {b"TERM": "terminal", b"NOTE": "note"}.get(typ, "book")
        for n, chunk in enumerate(passages(body)):
            self.out.doc(kind, title if n == 0 else f"{title} ({n + 1})", chunk, p.name)

    def _quest(self, p: Tes4Plugin, full: str, edid: str, subs: list) -> None:
        if full:
            self.out.name(full, "quest")
        entries: list[str] = []
        for t, v in subs:
            if t == b"CNAM" and len(v) > 4 or (t == b"CNAM" and p.localized and len(v) == 4):
                s = clean_text(self.text(p, v, "dlstrings"))
                if len(s) > 20:
                    entries.append(s)
            elif t == b"NNAM":
                # Quest objective display text is STRINGS, unlike CNAM journal text.
                s = clean_text(self.text(p, v, "strings"))
                if len(s) > 8:
                    entries.append(s)
        if entries and (full or edid):
            body = " ".join(dict.fromkeys(entries))
            for n, chunk in enumerate(passages(body, limit=6)):
                idx = self.out.doc("quest", full or edid, chunk, p.name)
                self.out.quest_docs.append(idx)

    def _dial(self, p: Tes4Plugin, off: int) -> dict:
        _t, _f, fid, data = self.record(p, off)
        edid = full = ""
        for t, v in _subrecords(data):
            if t == b"EDID":
                edid = _cstr(v)
            elif t == b"FULL":
                full = self.text(p, v)
        result = {"edid": edid, "full": full}
        if self.game == "newvegas" and (key := p.key(fid)):
            self._fnv_topics[key] = result
        return result

    def _info(self, p: Tes4Plugin, off: int, topic: dict) -> None:
        _t, _f, fid, data = self.record(p, off)
        lines: list[str] = []
        links: list[tuple[str, str]] = []
        for t, v in _subrecords(data):
            if t == b"NAM1":
                s = self.text(p, v, "ilstrings")
                if s:
                    lines.append(s)
            elif t in (b"CTDA", b"CTDT") and len(v) >= 16:
                kind = v[0]
                if kind & 0x02 and (self.oblivion or len(v) < 28):   # run on target
                    continue
                op = kind >> 5
                func = struct.unpack_from("<H", v, 8)[0] & 0x0FFF
                param = _U32.unpack_from(v, 12)[0]
                comp = _F32.unpack_from(v, 4)[0] if not kind & 0x04 else 1.0
                if len(v) >= 28 and not self.oblivion:
                    run_on = _U32.unpack_from(v, 20)[0]
                    if run_on not in (0,):
                        continue
                positive = (op == 0 and comp >= 1.0) or (op == 1 and comp == 0.0)
                if not positive:
                    continue
                k = p.key(param)
                if not k:
                    continue
                link = {F_GETISID: "speaker", F_GETINFACTION: "faction", F_GETISCLASS: "class",
                        F_GETISRACE: "race", F_GETINCELL: "cell"}.get(func)
                if link:
                    links.append((link, k))
        text = clean_text(" ".join(lines))
        if self.game == "newvegas":
            key = p.key(fid)
            if key:
                # Even an empty winning response removes the prior version. Record the actual winner.
                self._fnv_infos[key] = (topic.get("key"), text, p.name, links) if len(text) >= 6 else None
            return
        if len(text) < 6:
            return
        title = topic.get("full") or topic.get("edid") or ""
        idx = self.out.doc("line", title, text, p.owner(fid), topic=topic.get("edid", ""))
        if links:
            self.out.pending_info.append((idx, links))

    def publish_fnv_dialogue(self) -> None:
        """Emit winning INFOs, preserving sibling records, including group-only overrides."""
        if self.game != "newvegas":
            return
        for info in self._fnv_infos.values():
            if info is None:
                continue
            topic_key, text, plugin, links = info
            topic = self._fnv_topics.get(topic_key, {})
            if topic.get("deleted"):
                continue
            title = topic.get("full") or topic.get("edid") or ""
            idx = self.out.doc("line", title, text, plugin, topic=topic.get("edid", ""))
            if links:
                self.out.pending_info.append((idx, links))
        self._fnv_infos.clear()
        self._fnv_topics.clear()

    def _achr(self, p: Tes4Plugin, off: int, world: Optional[str]) -> None:
        """An NPC placed in the world: the cell (or worldspace) they stand in is where they live."""
        _t, _f, fid, data = self.record(p, off)
        for t, v in _subrecords(data):
            if t == b"NAME" and len(v) >= 4:
                base = p.key(_U32.unpack_from(v, 0)[0])
                ref = p.key(fid)
                if base and ref:
                    pos = next((struct.unpack_from("<ff", d, 0) for t2, d in _subrecords(data) if t2 == b"DATA" and len(d) >= 8),
                               (0.0, 0.0))
                    self.out.refs[ref] = (base, self._cell, world or "", int(pos[0] // 4096), int(pos[1] // 4096))
                return

    def _refr(self, p: Tes4Plugin, off: int, world: Optional[str], named: bool) -> None:
        """Persistent references: an exterior marker's name is a place; a door says which street a building opens onto."""
        _t, _f, fid, data = self.record(p, off)
        ref = p.key(fid)
        is_door, pos, mark, mtype, quest = False, (0.0, 0.0), "", -1, False
        for t, v in _subrecords(data):
            if t == b"FULL" and named:
                name = self.text(p, v)
                if name:
                    self.out.name(name, "place")
                    mark = name
            elif t == b"TNAM" and named and v:
                mtype = v[0]   # map marker type
            elif t == b"XESP":
                quest = True   # enabled by a quest (a hidden Broken Steel marker named "Holy Light Monastery" sits by Vault 101)
            elif t == b"XTEL" and len(v) >= 4 and ref:
                dest = p.key(_U32.unpack_from(v, 0)[0])
                if dest:
                    self.out.teleports.append((self._cell, dest))
                    is_door = True
            elif t == b"DATA" and len(v) >= 8:
                pos = struct.unpack_from("<ff", v, 0)
        if is_door:
            self.out.doors[ref] = (self._cell, world or "", int(pos[0] // 4096), int(pos[1] // 4096))
        if mark and world and ref:
            self.out.marks[ref] = (world, int(pos[0] // 4096), int(pos[1] // 4096), mark, mtype, quest)


# ----------------------------------------------------------------------------------------- TES3 (Morrowind)
_R3 = struct.Struct("<4sIII")
_S3 = struct.Struct("<4sI")


def _subs3(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    pos, n = 0, len(data)
    while pos + 8 <= n:
        kind, size = _S3.unpack_from(data, pos)
        pos += 8
        yield kind, data[pos:pos + size]
        pos += size


TES3_WANTED = {b"NPC_", b"CREA", b"CLAS", b"RACE", b"FACT", b"BOOK", b"DIAL", b"INFO", b"CELL", b"REGN",
               b"ALCH", b"APPA", b"ARMO", b"CLOT", b"INGR", b"LOCK", b"MISC", b"PROB", b"REPA", b"WEAP",
               b"SPEL", b"ENCH", b"LIGH", b"CONT", b"ACTI", b"STAT", b"DOOR", b"SCPT"}


_TES3_SERVICES = (
    (1,"weapons"),(2,"armor"),(4,"clothing"),(8,"books"),(16,"ingredients"),(32,"lockpicks"),
    (64,"probes"),(128,"lights"),(256,"apparatus"),(512,"repair items"),(1024,"miscellaneous goods"),
    (2048,"spells"),(4096,"magic items"),(8192,"potions"),(16384,"training"),(32768,"spellmaking"),
    (65536,"enchanting"),(131072,"repair service"),
)


def _tes3_raw(subs):
    return json.dumps([[t.decode("ascii",errors="replace"),v.hex()] for t,v in subs],separators=(",",":"))


def _tes3_npc_record(subs, kind):
    """Winning base record data only. All original subrecord bytes remain available."""
    get={}
    for t,v in subs:get.setdefault(t,v)
    txt=lambda t:_cstr(get.get(t,b""))
    d={k:txt(t) for k,t in (("id",b"NAME"),("name",b"FNAM"),("race",b"RNAM"),("class",b"CNAM"),
       ("faction",b"ANAM"),("model",b"MODL"),("head",b"BNAM"),("hair",b"KNAM"),("script",b"SCRI"))}
    d["record_kind"]=kind.decode("ascii")
    d["source_scope"]="winning base record; not current inventory, position, activity or personal history"
    flag=get.get(b"FLAG",b"")
    if len(flag)==4:
        mask=struct.unpack("<I",flag)[0];d["flags_raw"]=mask
        if kind==b"NPC_":d.update(female=bool(mask&1),essential=bool(mask&2),respawn=bool(mask&4),autocalculate=bool(mask&16))
    a=get.get(b"NPDT",b"")
    if kind==b"NPC_":
        if len(a)==12:
            d["base_stats"]={"format":"autocalculated","level":struct.unpack_from("<h",a)[0],"disposition":a[2],
                             "reputation":a[3],"faction_rank":a[4],"base_gold":struct.unpack_from("<i",a,8)[0],
                             "note":"derived statistics are not present in this base record"}
        elif len(a)==52:
            hp,mp,fp=struct.unpack_from("<HHH",a,38)
            d["base_stats"]={"format":"explicit","level":struct.unpack_from("<h",a)[0],
                             "attributes_by_index":list(a[2:10]),"skills_by_index":list(a[10:37]),
                             "health":hp,"magicka":mp,"fatigue":fp,"disposition":a[44],"reputation":a[45],
                             "faction_rank":a[46],"base_gold":struct.unpack_from("<i",a,48)[0]}
        else:d["base_stats"]={"format":"unrecognized; original bytes retained"}
    a=get.get(b"AIDT",b"")
    if len(a)==12:
        mask=struct.unpack_from("<I",a,8)[0]
        d["ai_base"]={"hello":struct.unpack_from("<H",a)[0],"fight":a[2],"flee":a[3],"alarm":a[4],
                      "services_mask":mask,"recorded_services":[v for b,v in _TES3_SERVICES if mask&b]}
    d["base_inventory"]=[{"id":_cstr(v[4:36]),"count":struct.unpack_from("<i",v)[0]} for t,v in subs if t==b"NPCO" and len(v)==36]
    d["base_spells"]=[_cstr(v) for t,v in subs if t==b"NPCS"]
    packs=[]
    for t,v in subs:
        if t not in (b"AI_W",b"AI_T",b"AI_F",b"AI_E",b"AI_A",b"CNDT"):continue
        r={"tag":t.decode("ascii"),"raw":v.hex()}
        if t==b"AI_W" and len(v)==14:
            r.update(distance=struct.unpack_from("<h",v)[0],duration=struct.unpack_from("<h",v,2)[0],hour=v[4],idle=list(v[5:13]),repeat=bool(v[13]))
        elif t==b"AI_T" and len(v)>=13:
            r.update(position=list(struct.unpack_from("<fff",v)),repeat=bool(v[12]))
        elif t in (b"AI_F",b"AI_E") and len(v)>=47:
            r.update(position=list(struct.unpack_from("<fff",v)),duration=struct.unpack_from("<h",v,12)[0],
                     target_id=_cstr(v[14:46]),repeat=bool(v[46]))
        elif t==b"AI_A" and len(v)>=33:r.update(target_id=_cstr(v[:32]),repeat=bool(v[32]))
        elif t==b"CNDT":r["associated_cell"]=_cstr(v)
        packs.append(r)
    d["base_ai_packages"]=packs
    d["transport_subrecords"]=[{"tag":t.decode("ascii"),"raw":v.hex(),**({"cell":_cstr(v)} if t==b"DNAM" else {})}
                               for t,v in subs if t in (b"DODT",b"DNAM")]
    return json.dumps(d,ensure_ascii=False,separators=(",",":"))


def _tes3_info_record(topic,subs,plugin):
    """Exact INFO ordering/filter/result source; none of its conditions is assumed satisfied."""
    get={}
    for t,v in subs:get.setdefault(t,v)
    txt=lambda t:_cstr(get.get(t,b""))
    ident=txt(b"INAM")
    if not ident:return None
    data=get.get(b"DATA",b"");value=rank=gender=pcrank=None
    if len(data)==12:_t,value,rank,gender,pcrank=struct.unpack("<iibbbx",data)
    filters=[{"tag":t.decode("ascii"),"raw":v.hex(),**({"expression":_cstr(v)} if t==b"SCVR" else {})}
             for t,v in subs if t in (b"SCVR",b"INTV",b"FLTV")]
    return (topic["id"],ident,topic.get("type"),txt(b"PNAM"),txt(b"NNAM"),txt(b"ONAM"),txt(b"RNAM"),
            txt(b"CNAM"),txt(b"FNAM"),txt(b"ANAM"),txt(b"DNAM"),value,rank,gender,pcrank,txt(b"NAME"),
            txt(b"SNAM"),txt(b"BNAM"),json.dumps([t.decode("ascii") for t in (b"QSTN",b"QSTF",b"QSTR") if t in get]),
            json.dumps(filters,ensure_ascii=False),_tes3_raw(subs),plugin)


class Tes3Scanner:
    def __init__(self, out: Collected):
        self.out = out
        self.topic: dict[str, Any] = {}
        self.masters: list[str] = []

    def scan(self, name: str, path: Path) -> None:
        self.masters = []
        with open(path, "rb") as fh:
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                i, end = 0, len(mm)
                while i + 16 <= end:
                    typ, size, _h1, flags = _R3.unpack_from(mm, i)
                    body = i + 16
                    if typ == b"TES3":
                        self.masters = [_cstr(v) for t, v in _subs3(mm[body:body+size]) if t == b"MAST"]
                    if typ in TES3_WANTED and not flags & 0x20:
                        self._rec(name, typ, mm[body:body + size])
                    elif flags & 0x20 and typ in (b"CLAS",b"NPC_",b"CREA",b"DIAL",b"INFO",b"SCPT"):
                        self._delete_dossier_record(typ,list(_subs3(mm[body:body+size])))
                    i = body + size
            finally:
                mm.close()

    def _delete_dossier_record(self,typ,subs):
        get=dict(subs)
        rid=_cstr(get.get(b"SCHD",b"")[:32] if typ==b"SCPT" else get.get(b"INAM" if typ==b"INFO" else b"NAME",b"")).lower()
        if not rid:return
        if typ==b"SCPT":
            self.out.tes3_scripts.pop(rid,None)
            return
        if typ==b"CLAS":self.out.tes3_classes.pop(f"clas:{rid}",None)
        elif typ in (b"NPC_",b"CREA"):
            self.out.tes3_npc_records.pop(rid,None);self.out.npcs.pop(rid,None);self.out.tes3_defs.pop(rid,None)
        elif typ==b"INFO":
            self.out.tes3_infos.pop((str(self.topic.get("id","")).casefold(),rid),None)
        elif typ==b"DIAL":
            for k in [k for k in self.out.tes3_infos if k[0]==rid]:self.out.tes3_infos.pop(k,None)
            self.topic={"id":rid,"type":None,"deleted":True}

    def _rec(self, plugin: str, typ: bytes, data: bytes) -> None:
        out = self.out
        subs = list(_subs3(data))
        get = {}
        for t, v in subs:
            get.setdefault(t, v)
        rid = _cstr(get.get(b"NAME", b"")).lower()
        full = _cstr(get.get(b"FNAM", b"")) if typ != b"INFO" else ""
        if b"DELE" in get and typ in (b"CLAS",b"NPC_",b"CREA",b"DIAL",b"INFO",b"SCPT"):
            self._delete_dossier_record(typ,subs)
            return
        if typ == b"SCPT":
            header=get.get(b"SCHD",b"")
            sid=_cstr(header[:32]).casefold()
            if sid:
                # SCHD starts with the fixed script ID; compiled bytes and source are
                # both retained without execution or any AI interpretation.
                out.tes3_scripts[sid]=(_cstr(get.get(b"SCTX",b"")),get.get(b"SCDT",b"").hex(),
                                      _tes3_raw(subs),plugin)
            return
        if typ == b"DIAL":
            dtype = get.get(b"DATA", b"\0")[0] if get.get(b"DATA") else 0
            self.topic = {"id": _cstr(get.get(b"NAME", b"")), "type": dtype}
            if dtype == 4:
                out.name(self.topic["id"], "quest")
            return
        if typ == b"INFO":
            if not self.topic.get("deleted") and self.topic.get("id"):
                row=_tes3_info_record(self.topic,subs,plugin)
                if row:self.out.tes3_infos[(str(self.topic["id"]).casefold(),row[1].casefold())]=row
                self._info(plugin, get)
            return
        kind = {b"NPC_": "npc", b"CREA": "npc", b"CLAS": "class", b"RACE": "race", b"FACT": "faction",
                b"CELL": "place", b"REGN": "place", b"BOOK": "book"}.get(typ, "thing")
        if typ == b"CELL":
            full = _cstr(get.get(b"NAME", b""))
            if full:
                out.name(full.split(",")[0].strip(), "place")
                if "," in full:   # "Vivec, Arena Canalworks": people say the part after the comma
                    out.name(full.split(",", 1)[1].strip(), "place")
                out.name(full, "place")
                out.fid_names[f"cell:{full.lower()}"] = ("place", full)
            # Use the owning plugin plus local reference number. A later PLUG override replaces it.
            room_ref: list[tuple[bytes, bytes]] = []
            for t, v in [*subs, (b"FRMR", b"")]:
                if t == b"FRMR":
                    if room_ref:
                        row = dict(room_ref)
                        ref_no, placed = row.get(b"FRMR", b""), _cstr(row.get(b"NAME", b""))
                        if len(ref_no) == 4:
                            owner_ref = int.from_bytes(ref_no, "little")
                            master = owner_ref >> 24
                            origin = self.masters[master-1] if 0 < master <= len(self.masters) else plugin
                            ref_key = (origin.lower(), str(owner_ref & 0xFFFFFF))
                            if b"DELE" in row:
                                out.tes3_rooms.pop(ref_key, None)
                                out.tes3_placed.pop(ref_key, None)
                            elif full and placed:
                                dest = _cstr(row.get(b"DNAM", b"")) if b"DODT" in row else ""
                                owner = _cstr(row.get(b"ANAM", b""))
                                key = _cstr(row.get(b"KNAM", b""))
                                lock = struct.unpack("<i",row[b"FLTV"])[0] if len(row.get(b"FLTV",b"")) == 4 else None
                                out.tes3_placed[ref_key] = (full, placed.casefold(), owner, key, lock, plugin)
                                if dest or owner:
                                    out.tes3_rooms[ref_key] = (full, dest, owner)
                                else:
                                    out.tes3_rooms.pop(ref_key, None)
                    room_ref = [(t, v)]
                elif room_ref:
                    room_ref.append((t, v))
            where = full or _cstr(get.get(b"RGNN", b""))
            if where:   # NPCs placed in this cell live here (FRMR starts a reference; its NAME is the object)
                ref = False
                for t, v in subs:
                    if t == b"FRMR":
                        ref = True
                    elif t == b"NAME" and ref:
                        ref = False
                        obj = _cstr(v).lower()
                        if obj in out.npcs and not out.npcs[obj].get("home"):
                            out.npcs[obj]["home"] = where
            return
        if rid and typ in (b"STAT",b"DOOR",b"NPC_",b"CREA",b"CONT",b"ACTI",b"BOOK",b"ALCH",b"INGR",b"WEAP",b"ARMO",b"CLOT",b"LIGH",b"MISC"):
            if b"DELE" in get:
                out.tes3_defs.pop(rid, None)
            else:
                items = [(struct.unpack_from("<i",v)[0],_cstr(v[4:36]).casefold()) for t,v in subs
                         if t == b"NPCO" and len(v)>=36] if typ == b"CONT" else []
                out.tes3_defs[rid] = (typ.decode("ascii"),full,_cstr(get.get(b"SCRI",b"")),plugin,json.dumps(items))
        if full:
            out.name(full, kind)
        if rid:
            out.fid_names[f"{typ.decode().lower().rstrip('_')}:{rid}"] = (kind, full or rid)
        if typ == b"CLAS" and rid:
            key = f"clas:{rid}"
            if b"DELE" in get:
                out.tes3_classes.pop(key, None)
            else:
                out.tes3_classes[key] = (rid, full or rid, clean_text(_cstr(get.get(b"DESC", b""))), plugin)
        if typ in (b"NPC_", b"CREA"):
            if rid:
                origin=out.tes3_npc_origins.setdefault(rid,plugin)
                out.tes3_npc_records[rid]=(typ.decode("ascii"),origin,plugin,_tes3_npc_record(subs,typ),_tes3_raw(subs))
            factions = [_cstr(get[b"ANAM"]).lower()] if get.get(b"ANAM") else []
            ai = []
            for t, v in subs:
                if t == b"AI_W":
                    ai.append({"edid": "wander", "hour": -1, "dur": 0, "type": 5, "loc": ""})
                elif t == b"AI_T":
                    ai.append({"edid": "travel", "hour": -1, "dur": 0, "type": 6, "loc": ""})
            out.npcs[rid] = {"key": rid, "edid": rid, "name": full, "race": f"race:{_cstr(get.get(b'RNAM', b'')).lower()}" if get.get(b"RNAM") else "",
                             "class": f"clas:{_cstr(get.get(b'CNAM', b'')).lower()}" if get.get(b"CNAM") else "",
                             "factions": [f"fact:{f}" for f in factions if f], "packages": ai, "plugin": plugin,
                             "creature": typ == b"CREA", "voice": "",
                             "sex": ("female" if int.from_bytes(get[b"FLAG"], "little") & 1 else "male")
                             if typ == b"NPC_" and len(get.get(b"FLAG", b"")) == 4 else ""}
        elif typ == b"BOOK":
            body = clean_text(_cstr(get.get(b"TEXT", b"")))
            if len(body) >= 40:
                for n, chunk in enumerate(passages(body)):
                    out.doc("book", full if n == 0 else f"{full} ({n + 1})", chunk, plugin)

    def _info(self, plugin: str, get: dict) -> None:
        text = clean_text(_cstr(get.get(b"NAME", b"")))
        if len(text) < 6:
            return
        topic = self.topic.get("id", "")
        if self.topic.get("type") == 4:
            idx = self.out.doc("quest", topic, text, plugin)
            self.out.quest_docs.append(idx)
            return
        if self.topic.get("type") not in (0, 1, 2):
            return
        place = _cstr(get.get(b"ANAM", b""))
        idx = self.out.doc("line", topic, text, plugin, place=place, topic=topic)
        links = []
        for sub, kind, prefix in ((b"ONAM", "speaker", ""), (b"FNAM", "faction", "fact:"), (b"CNAM", "class", "clas:"),
                                  (b"RNAM", "race", "race:")):
            v = _cstr(get.get(sub, b"")).lower()
            if v and v != "ffff":
                links.append((kind, prefix + v))
        if place:
            links.append(("cell", f"cell:{place.lower()}"))
        if links:
            self.out.pending_info.append((idx, links))


# ----------------------------------------------------------------------------------------- build
SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE docs(id INTEGER PRIMARY KEY, kind TEXT, title TEXT, body TEXT, plugin TEXT, place TEXT, topic TEXT);
CREATE TABLE links(doc INTEGER, kind TEXT, key TEXT);
CREATE TABLE npcs(key TEXT PRIMARY KEY, edid TEXT, name TEXT, race TEXT, class TEXT, factions TEXT, packages TEXT,
                  plugin TEXT, creature INTEGER, voice TEXT, race_key TEXT, class_key TEXT, faction_keys TEXT, home TEXT,
                  town TEXT, world TEXT);
CREATE TABLE places(town TEXT, name TEXT);
CREATE TABLE names(lname TEXT PRIMARY KEY, name TEXT, kind TEXT) WITHOUT ROWID;
CREATE TABLE keynames(key TEXT PRIMARY KEY, kind TEXT, name TEXT) WITHOUT ROWID;
CREATE TABLE vocab(word TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE homes(lname TEXT PRIMARY KEY, name TEXT, kind TEXT) WITHOUT ROWID;
CREATE TABLE relations(a TEXT, b TEXT, rank TEXT, kind TEXT);
CREATE VIRTUAL TABLE docs_fts USING fts5(title, body, content='docs', content_rowid='id', tokenize='porter unicode61');
"""


def load_order_signature(order: list[tuple[str, Path]], game: str = "") -> str:
    h = hashlib.sha1(f"v{VERSION}".encode())
    if game in GAME_VERSIONS:
        h.update(f"/{game}{GAME_VERSIONS[game]}".encode())
    for name, path in order:
        try:
            st = path.stat()
            h.update(f"{name.lower()}|{st.st_size}|{int(st.st_mtime)}\n".encode())
        except OSError:
            h.update(f"{name.lower()}|missing\n".encode())
    return h.hexdigest()[:16]


def _manifest_snapshot(order: list[tuple[str, Path]]) -> tuple:
    """Identity of resolved plugin winners during one build; no content mutation."""
    if not order:
        raise ValueError("empty resolved plugin manifest")
    seen = set()
    snapshot = []
    for name, path in order:
        key = name.casefold()
        if not key or key in seen:
            raise ValueError(f"duplicate or empty plugin identity: {name!r}")
        seen.add(key)
        winner = Path(path).resolve(strict=True)
        if not winner.is_file():
            raise ValueError(f"plugin is not a file: {name} ({winner})")
        stat = winner.stat()
        snapshot.append((key, str(winner), stat.st_size, stat.st_mtime_ns))
    return tuple(snapshot)


def _finish(out: Collected, game: str) -> None:
    """Resolve pending condition links to names, and NPC race / class / faction keys to their names."""
    names = out.fid_names
    resolved: list[tuple[int, str, str]] = []
    for idx, links in out.pending_info:
        for kind, key in links:
            resolved.append((idx, kind, key))
            if kind == "cell":
                nm = names.get(key)
                if nm:
                    d = out.docs[idx]
                    out.docs[idx] = (d[0], d[1], d[2], d[3], nm[1], d[5])
    out.links = resolved
    for rec in out.npcs.values():
        rec["race_name"] = (names.get(rec.get("race") or "") or ("", ""))[1]
        rec["class_name"] = (names.get(rec.get("class") or "") or ("", ""))[1]
        rec["faction_names"] = [n for n in ((names.get(f) or ("", ""))[1] for f in rec.get("factions") or []) if n]
        packs = []
        for pk in rec.get("packages") or []:
            if isinstance(pk, dict):
                packs.append(pk)
            elif pk in out.packs:
                pd = dict(out.packs[pk])
                pd["place"] = (names.get(pd.get("loc") or "") or ("", ""))[1]
                packs.append(pd)
        rec["package_list"] = packs

    def shown(key: str) -> str:   # a cell or worldspace with a real in-game name (not an editor id)
        nm = names.get(key or "")
        return nm[1] if nm and nm[1].lower() in out.names else ""

    def root(world: str) -> str:
        seen = set()
        while world in out.world_parent and world not in seen:
            seen.add(world)
            world = out.world_parent[world]
        return world

    def spot(world: str, gx: int, gy: int) -> str:
        """The named exterior cell at (or within three cells of) a map position."""
        for r in range(4):
            best = [out.grid.get((world, gx + dx, gy + dy)) for dx in range(-r, r + 1) for dy in range(-r, r + 1)
                    if max(abs(dx), abs(dy)) == r]
            best = [b for b in best if b and b.lower() in out.names]
            if best:
                return best[0]
        return ""

    by_marker = game in MARKER_TOWN_GAMES
    mark_grid: dict[tuple[str, int, int], list[tuple[str, int]]] = {}
    for mworld, mx, my, mname, mkind, mquest in out.marks.values():
        if not mquest:   # a quest's own marker is not a place on the map
            mark_grid.setdefault((mworld, mx, my), []).append((mname, mkind))

    def marker_near(world: str, gx: int, gy: int) -> str:
        """The map marker a place stands by (Fallout 3 / New Vegas): the nearest lived-in one (city, settlement,
        camp, base, vault) within three cells, else any marker in the same or the next cell."""
        rings = [[m for dx in range(-r, r + 1) for dy in range(-r, r + 1) if max(abs(dx), abs(dy)) == r
                  for m in mark_grid.get((world, gx + dx, gy + dy), ())] for r in range(4)]
        for ring in rings:
            lived = [name for name, kind in ring if kind in _LIVED_MARKERS]
            if lived:
                return lived[0]
        for ring in rings[:2]:
            if ring:
                return ring[0][0]
        return ""

    # where people live: town (from the location tree in Skyrim / Fallout 4, the cell name elsewhere) and world
    def kw(k: str) -> str:
        return (names.get(k) or ("", ""))[1].lower()

    def town_of(loc: str) -> str:
        seen, hab = set(), ""
        while loc and loc not in seen and loc in out.loc_kw:
            seen.add(loc)
            lname, kws, parent = out.loc_kw[loc]
            eds = {kw(k) for k in kws}
            if lname and eds & TOWN_KEYWORDS:
                return lname
            if lname and not hab and "loctypehabitation" in eds:
                hab = lname
            loc = parent
        return hab

    def top_of(loc: str) -> str:
        seen, top = set(), ""
        while loc and loc not in seen and loc in out.loc_kw:
            seen.add(loc)
            top = out.loc_kw[loc][0] or top
            loc = out.loc_kw[loc][2]
        return top

    cell_loc = {ck: loc for ck, (_e, _f, loc) in out.cells.items() if loc}
    # a "world" is a real land (Skyrim, Solstheim, the Mojave, a new-lands mod), not a city or a small separate space
    big_worlds = {shown(w).lower() for w, n in out.world_cells.items() if n >= 150 and shown(w)}
    leads: dict[str, list[tuple[str, str]]] = {}
    for cell, dest in out.teleports:
        if cell and dest in out.doors:
            leads.setdefault(cell, []).append(out.doors[dest])

    def outside(cell: str) -> tuple[str, str]:
        """(town, world) for an interior: the named exterior cell or worldspace its doors open onto."""
        seen, frontier = {cell}, [cell]
        for _hop in range(3):
            nxt = []
            for c in frontier:
                for dcell, dworld, gx, gy in leads.get(c, []):
                    if dworld:
                        small = out.world_cells.get(dworld, 0) < 400   # a city worldspace (Chorrol, Megaton, the Strip)
                        town = shown(dcell) or (shown(dworld) if small else spot(dworld, gx, gy))
                        if not town and by_marker:
                            town = marker_near(dworld, gx, gy)
                        return (town, shown(root(dworld)))
                    if dcell and dcell not in seen:
                        seen.add(dcell)
                        nxt.append(dcell)
            frontier = nxt
        return ("", "")
    for base, cell, world, gx, gy in out.refs.values():
        rec = out.npcs.get(base)
        if rec is None or rec.get("home"):
            continue
        rec["home"] = shown(cell) or shown(world)
        loc = cell_loc.get(cell, "")
        out_town, out_world = outside(cell) if not world and not loc else ("", "")
        town = town_of(loc) or out_town or rec["home"]
        if world and out.world_cells.get(world, 0) >= 400 and town == shown(world):
            town = spot(world, gx, gy)   # out in the open: the nearest named place, not the whole wasteland
            if not town and by_marker:
                town = marker_near(world, gx, gy)
        rec["town"] = "" if DEV_CELL.search(town or "") else town
        cand = shown(root(world)) if world else (top_of(loc) or out_world)
        rec["world"] = cand if cand.lower() in big_worlds and not DEV_CELL.search(cand) else ""
        if DEV_CELL.search(rec["home"] or ""):
            rec["home"] = ""
    for ck, (_e, full, loc) in out.cells.items():
        t = town_of(loc) if loc else outside(ck)[0]
        if t and full and full.lower() in out.names and full.lower() != t.lower():
            out.places.add((t, full))
    for a, b, rank, assoc in out.relas.values():   # relationships between named people, from every plugin
        if a in out.npcs and b in out.npcs:
            kind = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", out.assoc.get(assoc, "")).strip().lower()
            out.relations.append((a, b, _RANKS[rank] if rank < len(_RANKS) else "", kind))
    if game == "morrowind":   # "Balmora, Lucky Lockup": the town is the part before the comma
        for rec in out.npcs.values():
            if rec.get("home"):
                rec["town"] = rec["home"].split(",")[0].strip()
        for low, (kind, full) in list(out.fid_names.items()):
            if low.startswith("cell:") and "," in full:
                out.places.add((full.split(",")[0].strip(), full.split(",", 1)[1].strip()))

    home_locs: dict[str, str] = {}
    for loc, (lname, kws, _parent) in out.loc_kw.items():
        kinds = [HOME_KEYWORDS.get((names.get(k) or ("", ""))[1].lower(), "") for k in kws]
        kind = "house" if "house" in kinds else ("settlement" if "settlement" in kinds else "")
        if kind:
            home_locs[loc] = kind
            if lname:
                out.homes[lname.lower()] = (lname, kind)
    plain: set[str] = set()
    from_cells: dict[str, tuple[str, str]] = {}
    for edid, full, loc in out.cells.values():
        kind = home_locs.get(loc) or ("house" if HOME_EDID.search(edid or "") else "")
        if not full:
            continue
        if kind:
            from_cells.setdefault(full.lower(), (full, kind))
        else:
            plain.add(full.lower())
    for low, v in from_cells.items():
        if low not in plain:   # "Sewer", "Holding Cell": names other, ordinary cells share are not a home
            out.homes.setdefault(low, v)


def _install_tes3_index(staged: Path, live: Path) -> None:
    deadline = time.monotonic() + 5
    def progress(status, _left, _total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise TimeoutError("the TES3 lore database is in use; existing data is unchanged")
    source = sqlite3.connect(staged.as_uri() + "?mode=ro", uri=True)
    try:
        target = sqlite3.connect(live.as_uri() + "?mode=rw", uri=True, timeout=0.4)
        try:
            source.backup(target, pages=128, progress=progress, sleep=0.1)
        finally:
            target.close()
    finally:
        source.close()


def build(game: str, game_root: Path, db_path: Path, resolve_load_order: Callable, read_file: Optional[Callable] = None,
          log: Callable[[str], None] = print, *, locale_resolver: Optional[Callable] = None) -> dict[str, Any]:
    """Scan the load order into ``db_path``. Returns a summary."""
    t0 = time.time()
    fmt, header, localized, light = ENGINES[game]
    order, source = resolve_load_order(Path(game_root))
    snapshot = _manifest_snapshot(order)
    sig = load_order_signature(order, game)
    locale = locale_resolver() if locale_resolver is not None else None
    out = Collected()
    runtime: list[tuple[str, bool]] = [] if fmt != "tes3" else [(n.lower(), False) for n, _ in order]
    if fmt == "tes3":
        sc3 = Tes3Scanner(out)
        for name, path in order:
            try:
                sc3.scan(name, path)
            except Exception as e:
                raise RuntimeError(f"lore scan failed for {name}: {e}; partial index not published") from e
    else:
        lstr = LStrings(read_file, locale[0] if locale else "english") if (localized and read_file) else None
        sc = Tes4Scanner(game, out, lstr)
        # The scanner uses canonical owner keys from this plugin's own masters.
        # Finish every active file or fail the whole build before publication.
        for name, path in order:
            try:
                p = Tes4Plugin(game, name, path, header)
                try:
                    p.owner_keys = [m.lower() for m in p.masters] + [p.name.lower()]
                    runtime.append((name.lower(), p.light))
                    sc.scan(p)
                finally:
                    p.close()
            except Exception as e:
                raise RuntimeError(f"lore scan failed for {name}: {e}; partial index not published") from e
        sc.publish_fnv_dialogue()
        if lstr and lstr.missing:
            log(f"[NPC ENGINE] lore: {len(lstr.missing)} localized references missing from their exact string tables; omitted")
    _finish(out, game)
    tmp = db_path.with_suffix(".building")
    try:
        tmp.unlink()
    except OSError:
        pass
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(tmp))
    try:
        con.executescript(SCHEMA)
        con.executemany("INSERT INTO docs(id, kind, title, body, plugin, place, topic) VALUES (?,?,?,?,?,?,?)",
                        ((i + 1, *d) for i, d in enumerate(out.docs)))
        con.executemany("INSERT INTO links(doc, kind, key) VALUES (?,?,?)", ((i + 1, k, key) for i, k, key in out.links))
        con.execute("CREATE INDEX links_key ON links(kind, key)")
        con.execute("CREATE INDEX links_doc ON links(doc)")
        con.executemany(
            "INSERT OR REPLACE INTO npcs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ((r["key"], r.get("edid", ""), r.get("name", ""), r.get("race_name", ""), r.get("class_name", ""),
              json.dumps(r.get("faction_names", [])), json.dumps(r.get("package_list", [])), r.get("plugin", ""),
              1 if r.get("creature") else 0, r.get("voice", ""), r.get("race") or "", r.get("class") or "",
              json.dumps(r.get("factions") or []), r.get("home") or "", r.get("town") or "", r.get("world") or "")
             for r in out.npcs.values()))
        con.execute("CREATE INDEX npcs_town ON npcs(town COLLATE NOCASE)")
        con.executemany("INSERT INTO places VALUES (?,?)", sorted(out.places))
        con.execute("CREATE INDEX places_town ON places(town COLLATE NOCASE)")
        if fmt == "tes3":
            con.execute("CREATE TABLE room_refs(cell TEXT COLLATE NOCASE, destination TEXT COLLATE NOCASE, owner TEXT COLLATE NOCASE)")
            con.executemany("INSERT INTO room_refs VALUES (?,?,?)", sorted(set(out.tes3_rooms.values())))
            con.execute("CREATE INDEX room_refs_cell ON room_refs(cell)")
            con.execute("CREATE INDEX room_refs_owner ON room_refs(owner)")
            con.execute("CREATE TABLE tes3_npc_records(edid TEXT PRIMARY KEY COLLATE NOCASE, kind TEXT, origin_plugin TEXT, winning_plugin TEXT, parsed_json TEXT, raw_subrecords TEXT)")
            con.executemany("INSERT INTO tes3_npc_records VALUES (?,?,?,?,?,?)",((k,*v) for k,v in out.tes3_npc_records.items()))
            con.execute("CREATE TABLE tes3_info_records(topic TEXT COLLATE NOCASE, info_id TEXT COLLATE NOCASE, dialogue_type INTEGER, previous_id TEXT, next_id TEXT, actor TEXT COLLATE NOCASE, race TEXT, class TEXT, faction TEXT, cell TEXT, player_faction TEXT, disposition_or_journal_index INTEGER, rank INTEGER, gender INTEGER, player_rank INTEGER, response TEXT, sound TEXT, result_script TEXT, quest_flags TEXT, conditions TEXT, raw_subrecords TEXT, winning_plugin TEXT, PRIMARY KEY(topic,info_id))")
            con.executemany("INSERT INTO tes3_info_records VALUES ("+",".join("?" for _ in range(22))+")",out.tes3_infos.values())
            con.execute("CREATE INDEX tes3_info_actor ON tes3_info_records(actor COLLATE NOCASE)")
            con.execute("CREATE TABLE tes3_script_records(id TEXT PRIMARY KEY COLLATE NOCASE, source_text TEXT, compiled_hex TEXT, raw_subrecords TEXT, winning_plugin TEXT)")
            con.executemany("INSERT INTO tes3_script_records VALUES (?,?,?,?,?)",((k,*row) for k,row in out.tes3_scripts.items()))
            con.execute("CREATE TABLE tes3_classes(key TEXT PRIMARY KEY COLLATE NOCASE, edid TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL, plugin TEXT NOT NULL)")
            con.executemany("INSERT INTO tes3_classes VALUES (?,?,?,?,?)",
                            ((key,*row) for key,row in out.tes3_classes.items()))
            con.execute("CREATE TABLE npc_record_sex(edid TEXT PRIMARY KEY COLLATE NOCASE, sex TEXT NOT NULL)")
            con.executemany("INSERT INTO npc_record_sex VALUES (?,?)",
                            ((rec["edid"], rec["sex"]) for rec in out.npcs.values() if rec.get("sex")))
            con.execute("CREATE TABLE tes3_placements(origin TEXT, ref TEXT, cell TEXT COLLATE NOCASE, object_id TEXT, owner TEXT, key_id TEXT, lock INTEGER, plugin TEXT, PRIMARY KEY(origin,ref))")
            con.executemany("INSERT INTO tes3_placements VALUES (?,?,?,?,?,?,?,?)",
                            ((a,b,*row) for (a,b),row in out.tes3_placed.items()))
            con.execute("CREATE INDEX tes3_placements_cell ON tes3_placements(cell)")
            con.execute("CREATE INDEX tes3_placements_object ON tes3_placements(object_id COLLATE NOCASE)")
            con.execute("CREATE TABLE tes3_objects(id TEXT PRIMARY KEY, kind TEXT, label TEXT, script TEXT, plugin TEXT, initial_contents TEXT)")
            con.executemany("INSERT INTO tes3_objects VALUES (?,?,?,?,?,?)",
                            ((k,*row) for k,row in out.tes3_defs.items()))
        con.execute("CREATE INDEX npcs_name ON npcs(name COLLATE NOCASE)")
        con.executemany("INSERT OR REPLACE INTO names VALUES (?,?,?)", ((k, v[0], v[1]) for k, v in out.names.items()))
        con.executemany("INSERT OR REPLACE INTO keynames VALUES (?,?,?)", ((k, v[0], v[1]) for k, v in out.fid_names.items()))
        con.executemany("INSERT OR REPLACE INTO homes VALUES (?,?,?)", ((k, v[0], v[1]) for k, v in out.homes.items()))
        con.executemany("INSERT INTO relations VALUES (?,?,?,?)", out.relations)
        vocab: set[str] = set()
        for d in out.docs:
            vocab.update(w.lower() for w in WORD_RE.findall(d[2]))
        for low in out.names:
            vocab.update(w.lower() for w in WORD_RE.findall(low))
        con.executemany("INSERT OR IGNORE INTO vocab VALUES (?)", ((w,) for w in vocab))
        con.execute("INSERT INTO docs_fts(docs_fts) VALUES ('rebuild')")
        summary = {"game": game, "signature": sig, "source": source, "plugins": len(order),
                   "docs": len(out.docs), "lines": sum(1 for d in out.docs if d[0] == "line"),
                   "books": sum(1 for d in out.docs if d[0] in ("book", "terminal")),
                   "quests": len(out.quest_docs), "npcs": len(out.npcs), "names": len(out.names),
                   "vocab": len(vocab), "seconds": round(time.time() - t0, 1),
                   "mod_plugins": [n for n, _ in order if not is_base_plugin(game, n)],
                   "runtime_order": runtime, "manifest": snapshot, "scan_complete": True, "locale": locale}
        con.executemany("INSERT INTO meta VALUES (?,?)", ((k, json.dumps(v)) for k, v in summary.items()))
        con.commit()
    finally:
        con.close()
    # Do not publish an index if the load order or a resolved file changed while scanning.
    latest, latest_source = resolve_load_order(Path(game_root))
    if (latest_source != source or _manifest_snapshot(latest) != snapshot
            or (locale_resolver is not None and locale_resolver() != locale)):
        raise RuntimeError("resolved plugin manifest or language changed during lore build; index not published")
    try:
        os.replace(tmp, db_path)
    except PermissionError:
        if game != "morrowind" or not db_path.is_file():
            raise
        # Windows disallows renaming over the cached readers' open file handle.
        # The completed staging database replaces the same SQLite contents atomically.
        _install_tes3_index(tmp, db_path)
        tmp.unlink()
    log(f"[NPC ENGINE] lore library built for {game}: {summary['docs']} passages/lines, {summary['npcs']} NPCs, "
        f"{summary['names']} names from {summary['plugins']} plugins in {summary['seconds']} s")
    return summary


_on_built: list[Callable[[str, Path], None]] = []


def on_built(fn: Callable[[str, Path], None]) -> None:
    """Notify readers once a library has been verified for this process (including reuse)."""
    _on_built.append(fn)


def current_signature(db_path: Path) -> str:
    try:
        con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = con.execute("SELECT v FROM meta WHERE k='signature'").fetchone()
            value = json.loads(row[0]) if row else ""
            return value if isinstance(value, str) else ""
        finally:
            con.close()
    except (sqlite3.Error, ValueError, TypeError):
        return ""


def manifest_attested(db_path: Path, expected: str, snapshot: tuple, source: str, locale: Optional[tuple] = None) -> bool:
    """The older size/seconds signature alone cannot identify a VFS winner."""
    try:
        con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            meta = {k: json.loads(v) for k, v in con.execute(
                "SELECT k,v FROM meta WHERE k IN ('signature','manifest','source','scan_complete','locale')")}
            return (meta.get("signature") == expected and meta.get("source") == source
                    and meta.get("manifest") == [list(row) for row in snapshot]
                    and meta.get("scan_complete") is True
                    and (locale is None or meta.get("locale") == list(locale)))
        finally:
            con.close()
    except (sqlite3.Error, ValueError, TypeError):
        return False


# Normal startup ensure may build once; subsequent bounded attestations are read-only.
# No manifest resolution runs on dialogue threads.
_ATTESTATION_TTL = 12.0
_ATTESTATION_POLL = 4.0
_attested: dict[tuple[str, str], tuple] = {}
_attestation_lock = threading.Lock()
_attestation_generation = 0


def _read_key(game: str, db_path: Path) -> tuple[str, str]:
    return game, os.path.normcase(os.path.abspath(db_path))


def _file_stamp(db_path: Path) -> tuple:
    st = Path(db_path).stat()
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino


def read_token(game: str, db_path: Path) -> Optional[tuple]:
    key = _read_key(game, db_path)
    with _attestation_lock:
        entry = _attested.get(key)
        if entry is not None:
            stamp, generation, expires = entry
            try:
                if time.monotonic() <= expires and _file_stamp(db_path) == stamp:
                    return stamp, generation
            except OSError:
                pass
            _attested.pop(key, None)
    return None


def _revoke(game: str, db_path: Path) -> None:
    with _attestation_lock:
        _attested.pop(_read_key(game, db_path), None)


def _permit(game: str, db_path: Path, log: Callable[[str], None]) -> None:
    global _attestation_generation
    key = _read_key(game, db_path)
    stamp = _file_stamp(db_path)
    now = time.monotonic()
    with _attestation_lock:
        previous = _attested.get(key)
        changed = previous is None or previous[0] != stamp or previous[2] < now
        if changed:
            _attestation_generation += 1
        generation = _attestation_generation if changed else previous[1]
        _attested[key] = (stamp, generation, now + _ATTESTATION_TTL)
    if changed:
        for fn in list(_on_built):
            try:
                fn(game, db_path)
            except Exception as e:
                log(f"[NPC ENGINE] lore: a reader of the verified library failed to reload: {e}")


_build_lock = threading.Lock()


def refresh_attestation(game: str, game_root: Path, db_path: Path, resolve_load_order: Callable,
                        log: Callable[[str], None] = print, *, locale_resolver: Optional[Callable] = None) -> bool:
    """Read-only refresh from exact resolver; NEVER builds or writes the database."""
    with _build_lock:
        had_token = read_token(game, db_path) is not None
        try:
            order, source = resolve_load_order(Path(game_root))
            snapshot = _manifest_snapshot(order)
            expected = load_order_signature(order, game)
            locale = locale_resolver() if locale_resolver is not None else None
            if not manifest_attested(db_path, expected, snapshot, source, locale):
                raise RuntimeError("selected manifest/language and index differ")
            latest, latest_source = resolve_load_order(Path(game_root))
            if (latest_source != source or _manifest_snapshot(latest) != snapshot
                    or (locale_resolver is not None and locale_resolver() != locale)):
                raise RuntimeError("plugin manifest/language changed while checking freshness")
            _permit(game, db_path, log)
            return True
        except Exception as e:
            _revoke(game, db_path)
            if had_token:
                log(f"[NPC ENGINE] lore attestation revoked: {e}; no automatic rebuild")
            return False


def ensure(game: str, game_root: Path, db_path: Path, resolve_load_order: Callable, read_file: Optional[Callable] = None,
           log: Callable[[str], None] = print, *, locale_resolver: Optional[Callable] = None) -> bool:
    """Build the library if the load order changed since it was last built. True when it is current."""
    with _build_lock:
        try:
            order, source = resolve_load_order(Path(game_root))
            snapshot = _manifest_snapshot(order)
            expected = load_order_signature(order, game)
        except Exception as e:
            _revoke(game, db_path)
            log(f"[NPC ENGINE] lore: load order unreadable: {e}; existing index is not attested")
            return False
        try:
            locale = locale_resolver() if locale_resolver is not None else None
            if not manifest_attested(db_path, expected, snapshot, source, locale):
                _revoke(game, db_path)
                kwargs = {"locale_resolver": locale_resolver} if locale_resolver is not None else {}
                build(game, game_root, db_path, resolve_load_order, read_file, log, **kwargs)
            latest, latest_source = resolve_load_order(Path(game_root))
            if (latest_source != source or _manifest_snapshot(latest) != snapshot
                    or (locale_resolver is not None and locale_resolver() != locale)
                    or not manifest_attested(db_path, expected, snapshot, source, locale)):
                raise RuntimeError("built index does not match the requested resolved manifest")
            _permit(game, db_path, log)
            return True
        except Exception as e:
            _revoke(game, db_path)
            log(f"[NPC ENGINE] lore: build failed: {e}; existing index is not attested")
            return False
