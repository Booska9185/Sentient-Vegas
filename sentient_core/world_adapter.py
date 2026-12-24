"""Sentient World Engine: the Creation-family adapter (Skyrim SE/LE, Fallout 3/NV/4, Morrowind via OpenMW,
Oblivion via its bridge).

Master copy: "Sentient World Engine/world_adapter.py", stamped next to world_engine.py into each game's Python
package by stamp_world.py. It turns the game's own data (the lore library each game builds from its load order, the
relationship records where the game has them) and the daemon's payloads into the core's terms, and gives the
daemon small calls for its hooks. Each game is its own world: every path here is inside that game's own folder.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import world_engine as we

SETTINGS = {
    "skyrimse": "Skyrim", "skyrimle": "Skyrim", "fallout4": "the Commonwealth", "fallout3": "the Capital Wasteland",
    "newvegas": "the Mojave Wasteland", "morrowind": "Morrowind", "oblivion": "Cyrodiil",
}

# Tamriel's months (Morrowind sends a full date: "20:13, 16 Last Seed, 3E 427 (Evening)")
MONTHS = ["morning star", "sun's dawn", "first seed", "rain's hand", "second seed", "midyear", "sun's height",
          "last seed", "hearthfire", "frostfall", "sun's dusk", "evening star"]
MONTH_DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

# What a scheduled AI package is, from words in its editor id (the same habits in all seven games' data):
# (words, activity as people say it, the spot where people meet then)
_ACTIVITY_RULES = [
    (("sleep", "nap", "bed"), "sleep", "sleep"),
    (("breakfast", "lunch", "dinner", "supper", "eat", "food", "meal"), "a meal", "meal"),
    (("tavern", "inn", "taphouse", "saloon", "drink", "pub", "bar", "banneredmare", "huntsman", "cantina", "lantern"),
     "time at the inn", "inn"),
    (("pray", "worship", "temple", "chapel", "church", "shrine", "priest", "sermon", "preach"), "prayer at the temple", "temple"),
    (("market", "vendor", "shop", "store", "stall", "sell", "merchant", "counter"), "work at the market", "market"),
    (("carry", "basket", "sweep", "haul", "chore", "fetch", "water"), "chores", "town"),
    (("forge", "smith", "anvil", "smelt"), "work at the forge", "work"),
    (("farm", "field", "harvest", "crop", "garden"), "work in the fields", "work"),
    (("mine", "mining", "ore"), "work in the mine", "work"),
    (("mill", "chop", "lumber", "wood"), "work at the mill", "work"),
    (("cook", "kitchen"), "cooking", "work"),
    (("fish",), "fishing", "town"),
    (("guard", "post", "watch", "security", "gate", "sentry"), "guard duty", "post"),
    (("work", "shift", "serve", "service", "craft", "tend", "labor", "labour", "repair"), "work", "work"),
    (("practice", "train", "spar", "drill"), "training", "work"),
    (("read", "study", "library", "college", "research", "lecture"), "study", "work"),
    (("home", "house", "residence", "room", "quarters"), "time at home", "home"),
    (("patrol",), "a walk around town", "town"),
    (("sandbox", "wander", "loiter", "visit", "explore", "relax", "stroll", "sit", "idle", "walk"), "time about town", "town"),
]
_INN_WORDS = ("tavern", "inn", "taphouse", "saloon", "mare", "drink", "pub", "bar", "mess", "dining", "cantina", "lantern",
              "huntsman")
_GUARD_ROLES = ("guard", "soldier", "watch", "sentry", "security", "trooper", "ranger", "legion", "paladin", "knight")

# relationship records (Skyrim and Fallout 4 RELA records, from every plugin in the load order, as the lore library
# carries them) -> tie kinds
_REL_KIND = {
    "spouse": "spouse", "courting": "suitor", "siblings": "sibling", "parent child": "family",
    "grandparent grandchild": "family", "great grandparent greatgrandchild": "family", "aunt uncle": "family",
    "grand aunt uncle": "family", "cousins": "family", "in law parent child": "family", "in law brother sister": "family",
    "in law aunt uncle": "family", "in law grandparent grandchild": "family", "boss employee": "coworker",
    "master assistant": "coworker", "business partners": "coworker", "jarl housecarl": "coworker",
    "jarl steward": "coworker", "favor target": "acquaintance",
}
_REL_RANK = {"lover": "lover", "confidant": "friend", "friend": "friend", "ally": "friend", "acquaintance": "acquaintance",
             "rival": "rival", "foe": "enemy", "enemy": "enemy", "archnemesis": "enemy"}
# the games whose data has relationship records
_RELATION_GAMES = ("skyrimse", "skyrimle", "fallout4")
# The land a town is in, as its people would name it, when that is not the game's main land: DLC lands, other planes
# and new-lands mods (a world this table does not know keeps the name the game data gives it). City worldspaces inside
# the main land (Diamond City, Sanctuary Hills) are the main land.
_MAIN_LANDS = {
    "skyrimse": ("skyrim", "avoidance exterior"), "skyrimle": ("skyrim", "avoidance exterior"),
    "fallout4": ("commonwealth", "diamond city", "sanctuary hills"),
    "fallout3": ("wasteland", "adams air force base"),
    "newvegas": ("mojave wasteland",),
    "oblivion": ("pale pass",),
    "morrowind": (),
}
_LAND_NAMES = {
    "the island": "the Island (Far Harbor)", "realm of sheogorath": "the Shivering Isles",
    "wasteland": "the Capital Wasteland", "capital wasteland": "the Capital Wasteland",
    "adams air force base": "the Capital Wasteland", "the pitt": "the Pitt", "sacred bog": "Point Lookout",
    "soul cairn": "the Soul Cairn", "big mt": "the Big MT", "the divide": "the Divide",
    "plane of oblivion": "Oblivion", "realm of oblivion": "Oblivion", "wastes of oblivion": "Oblivion",
}


def _squash(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


# townsfolk trades by class name, for a game without daily schedules (Morrowind's classes; whole words, so a
# "Witchhunter" is not a hunter)
_TOWNSFOLK = re.compile(r"\b(commoner|noble|pauper|trader|smith|publican|pawnbroker|clothier|bookseller|alchemist|"
                        r"apothecary|enchanter|savant|guard|ordinator|armiger|farmer|herder|miner|shipmaster|caravaner|"
                        r"gondolier|guild guide|master-at-arms|drillmaster|wise woman|hunter|merchant|innkeeper|tailor|"
                        r"baker|brewer|fisher)\b", re.I)


def classify_package(edid: str, role: str = "") -> tuple[str, str]:
    low = str(edid or "").lower()
    guard = any(g in str(role or "").lower() for g in _GUARD_ROLES)
    for words, activity, spot in _ACTIVITY_RULES:
        if any(w in low for w in words):
            if spot == "meal":
                return activity, "inn" if any(w in low for w in _INN_WORDS) else "home"
            if activity == "a walk around town" and guard:
                return "guard duty", "post"
            return activity, spot
    return "", "town"


def parse_clock(value: Any) -> tuple[Optional[float], Optional[float]]:
    """(time of day in hours, absolute hours if the game sent a date). Unknown formats give (None, None)."""
    text = str(value or "").strip()
    if not text:
        return None, None
    m = re.match(r"^(\d{1,2}):(\d{2})", text)
    if not m:
        try:
            h = float(text)
        except ValueError:
            return None, None
        return (h % 24.0, None) if 0 <= h < 48 else (None, None)
    tod = int(m.group(1)) % 24 + int(m.group(2)) / 60.0
    d = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(re.escape(x) for x in MONTHS) + r")\b.*?(\d)E\s*(\d{1,4})",
                  text, re.IGNORECASE)
    if not d:
        return tod, None
    day, month, era, year = int(d.group(1)), MONTHS.index(d.group(2).lower()), int(d.group(3)), int(d.group(4))
    day_of_year = sum(MONTH_DAYS[:month]) + max(0, day - 1)
    return tod, float(((era * 1000 + year) * 365 + day_of_year) * 24) + tod


class CreationAdapter:
    """The game's data, read once in the background: people, places, ties, and how to voice them."""

    def __init__(self, game: str, game_root: str, *, lineage_fn: Optional[Callable[[str], list[str]]] = None,
                 lore_path: Optional[str] = None, grounding: Any = None) -> None:
        self.game = game
        self.game_root = game_root
        self.grounding = grounding
        self.setting = SETTINGS.get(game, "the world")
        self.lore_path = os.fspath(lore_path) if lore_path is not None else os.path.join(
            os.environ.get("SENTIENT_HOME") or game_root, "npc_mind_data", f"lore_{game}.sqlite")
        self._lineage_fn = lineage_fn
        self.town_world: dict[str, str] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------------------------------------- static data
    def lore_token(self) -> Optional[tuple]:
        from . import lore_index
        return lore_index.read_token(self.game, self.lore_path)

    def _lore(self) -> sqlite3.Connection:
        from . import lore_index
        token = self.lore_token()
        if token is None:
            raise we.WorldEngineError("the selected lore library has not been attested by the NPC engine")
        con = sqlite3.connect(Path(self.lore_path).resolve().as_uri() + "?mode=ro", uri=True)
        if lore_index.read_token(self.game, self.lore_path) != token:
            con.close()
            raise we.WorldEngineError("the selected lore library changed while opening")
        return con

    def roster(self) -> dict[str, dict]:
        con = self._lore()
        try:
            rows = con.execute("SELECT name, race, class, packages, creature, home, town, world FROM npcs WHERE name<>''").fetchall()
        finally:
            con.close()
        counts: dict[str, int] = {}
        for r in rows:
            k = we.pid(r[0])
            counts[k] = counts.get(k, 0) + 1
        out: dict[str, dict] = {}
        worlds: dict[str, dict[str, int]] = {}
        for name, race, cls, packages, creature, home, town, world in rows:
            p_id = we.pid(name)
            if not p_id or counts.get(p_id, 0) > 2 or we.TITLES.issuperset(p_id.split()):
                continue
            if town and world:
                worlds.setdefault(town, {}).setdefault(world, 0)
                worlds[town][world] += 1
            schedule = []
            schedule_destinations = []
            try:
                pk = json.loads(packages or "[]")
            except ValueError as exc:
                we.log(f"[WORLD ERROR] the lore library has unreadable packages for {name}: {exc}")
                pk = []
            for x in pk if isinstance(pk, list) else []:
                if not isinstance(x, dict):
                    continue
                try:
                    hour, dur = float(x.get("hour", -1)), float(x.get("dur", 0) or 0)
                except (TypeError, ValueError) as exc:
                    we.log(f"[WORLD ERROR] the lore library has an unreadable package time for {name}: {x!r} ({exc})")
                    continue
                if hour < 0 or dur <= 0:
                    continue
                activity, spot = classify_package(x.get("edid") or "", cls or "")
                # Preserve destinations the lore index actually resolved, without
                # changing simulation spot keys or guessing missing destinations.
                if self.game in ("skyrimse", "fallout4"):
                    destination = " ".join(str(x.get("place") or "").split())[:90]
                    if activity or destination:
                        row = (hour, dur, activity, destination)
                        if row not in schedule_destinations:
                            schedule_destinations.append(row)
                if spot in ("home", "work", "meal"):
                    spot = f"{spot}:{(home or town or '').lower()}"
                schedule.append((hour, dur, activity, spot))
            role = str(cls or "")
            child = "child" in role.lower() or "child" in str(race or "").lower()
            info = {"name": name, "race": race or "", "role": role, "kind": "creature" if creature else "person",
                    "town": town or "", "home": home or "", "child": child, "schedule": schedule}
            if schedule_destinations:
                info["schedule_destinations"] = schedule_destinations
            old = out.get(p_id)
            if old is None or (not old["town"] and town) or len(schedule) > len(old["schedule"]):
                out[p_id] = info
        self.town_world = {t: max(w.items(), key=lambda kv: kv[1])[0] for t, w in worlds.items()}
        # who lives a settled town life (the core needs a few per settlement): where the game has daily schedules,
        # someone with one; where it has none (Morrowind), someone whose class is a townsfolk trade. Never someone in
        # the wilderness: Morrowind names its open land by region ("Ashlands Region"), and a region is not a town.
        scheduled_game = any(info["schedule"] for info in out.values())
        for info in out.values():
            if info["town"].endswith(" Region"):
                info["settled"] = False
            elif scheduled_game:
                info["settled"] = bool(info["schedule"])
            else:
                info["settled"] = bool(_TOWNSFOLK.search(info["role"]))
        return out

    def places(self) -> dict[str, str]:
        con = self._lore()
        try:
            out = {str(name).lower(): str(town) for town, name in con.execute("SELECT town, name FROM places") if name and town}
            for home, town in con.execute("SELECT DISTINCT home, town FROM npcs WHERE home<>'' AND town<>''"):
                out.setdefault(str(home).lower(), str(town))
            for (town,) in con.execute("SELECT DISTINCT town FROM places"):
                out.setdefault(str(town).lower(), str(town))
        finally:
            con.close()
        return out

    def local_rooms(self, cell: str, home: str = "") -> tuple[str, ...]:
        """Walk real named door links within a property; unrelated doors are not part of it."""
        if self.game != "morrowind" or "," not in cell:
            return ()
        estate = cell.split(",", 1)[0].strip().casefold()
        if home and home.split(",", 1)[0].strip().casefold() != estate:
            return ()
        con = self._lore()
        try:
            # Old libraries remain readable while the existing background index rebuilds.
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_refs'").fetchone():
                return ()
            visible, frontier = {cell.casefold(): cell}, [cell]
            for _ in range(3):
                upcoming = []
                for here in frontier:
                    for (dest,) in con.execute(
                        "SELECT DISTINCT destination FROM room_refs WHERE cell=? AND destination<>'' ORDER BY destination LIMIT 16", (here,),
                    ):
                        if "," not in dest or dest.split(",", 1)[0].strip().casefold() != estate or dest.casefold() in visible:
                            continue
                        visible[dest.casefold()] = dest
                        upcoming.append(dest)
                frontier = upcoming[:12]
                if not frontier:
                    break
            return tuple(v for k, v in visible.items() if k != cell.casefold())[:12]
        finally:
            con.close()

    def property_inventory(self, cell: str, home: str = "", *, director=False) -> dict[str, list[dict]]:
        """Both views come from the existing load-order index. Inventories are initial records, never current stock."""
        if self.game != "morrowind" or not cell or "," not in cell:
            return {}
        if not director and (not home or home.split(",",1)[0].casefold().strip() != cell.split(",",1)[0].casefold().strip()):
            return {}
        rooms = (cell, *self.local_rooms(cell, home))
        con = self._lore()
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tes3_placements'").fetchone():
                return {}
            out = {}
            for room in rooms:
                rows = con.execute("""
                    SELECT o.kind,o.label,p.object_id,o.script,p.owner,p.key_id,p.lock,o.initial_contents,p.plugin,COUNT(*)
                    FROM tes3_placements p JOIN tes3_objects o ON o.id=p.object_id WHERE p.cell=?
                    GROUP BY p.object_id,o.kind,o.label,o.script,p.owner,p.key_id,p.lock,p.plugin
                    ORDER BY CASE o.kind WHEN 'NPC_' THEN 0 WHEN 'BOOK' THEN 1 WHEN 'ACTI' THEN 2
                                WHEN 'DOOR' THEN 3 WHEN 'CONT' THEN 4 WHEN 'STAT' THEN 6 ELSE 5 END,o.label,p.object_id
                    LIMIT 110""", (room,)).fetchall()
                visible = []
                for kind,label,objid,script,owner,key_id,lock,contents,plugin,count in rows:
                    if not director and (owner or key_id or (lock or 0)>0 or "hidden" in objid.lower()):
                        continue
                    if kind == "STAT" and not label:
                        known = {"loom":"loom","spinningwheel":"spinning wheel","fireplace":"fireplace",
                                 "kegstand":"keg stand","winerack":"wine rack","practice_dummy":"practice dummy",
                                 "bookshelf":"bookshelf","stove":"stove"}
                        label = next((label for token,label in known.items() if token in objid), "")
                    if not director and not label:
                        continue
                    if director:
                        visible.append({"kind":kind,"label":label,"id":objid,"script":script,"owner":owner,
                                        "key":key_id,"lock":lock,"initial_contents":json.loads(contents),"plugin":plugin,"count":count})
                    elif kind not in ("DOOR","LIGH","MISC"):
                        visible.append({"kind":kind,"label":label,"count":count})
                if visible:
                    out[room] = visible
            return out
        finally:
            con.close()

    def property_brief(self, cell: str, home: str, player_text: str = "") -> tuple[str,...]:
        data = self.property_inventory(cell, home)
        if not data:
            return ()
        query = player_text.casefold()
        def room_order(item):
            room, _items = item
            short = room.split(",",1)[-1].casefold().strip()
            return (short not in query, room.casefold() != cell.casefold(), room)
        lines = []
        for room, items in sorted(data.items(), key=room_order)[:7]:
            types = {"NPC_": "placed NPC record, not a confirmed occupant", "BOOK": "book title",
                     "ACTI": "interactive object", "STAT": "fixture", "INGR": "ingredient", "CONT": "container"}
            picks = list(dict.fromkeys(f"{types[x['kind']]} {json.dumps(str(x['label']), ensure_ascii=False)}"
                                       for x in items if x["kind"] in types and x.get("label")))
            if picks:
                lines.append(f"- {room.split(',',1)[-1].strip()}: " + ", ".join(picks[:4]) + ".")
        return tuple(lines)

    def local_secret_lead(self, cell: str, home: str, disposition: Any, role: str) -> str:
        """A role-consistent, earned hint; never disclose the world index's whole secret record."""
        try:
            trusted = float(disposition) >= 70
        except (ValueError,TypeError):
            trusted = False
        if not trusted or not home or not cell or home.casefold() != cell.casefold():
            return ""
        if not re.search(r"\b(?:guard|constable|steward|lord|lady|knight|warden|captain|noble)\b", role, re.I):
            return ""
        rooms = self.property_inventory(cell, home, director=True)
        for room, records in rooms.items():
            for record in records:
                if record["kind"] == "DOOR" and "hidden" in record["id"].lower():
                    return (f"Earned clue from actual placement: there is a concealed door in the {room.split(',',1)[-1].strip()}. "
                           f"You may hint at it. You do not know from this record what lies beyond it.")
        return ""

    _PUBLIC_MW_TOPICS = ("specific place", "services", "travel", "transportation", "silt strider")

    # TES4-family places have no TES3 public-dialogue cell filters. Use indexed location
    # names only, not conditional dialogue or assumed residents, inventories or directions.
    _PUBLIC_LOCATION = re.compile(r"\b(?:clinic|hospital|surgery center|chapel|church|temple|saloon|tavern|inn|taphouse|"
                                  r"general (?:store|goods)|supply|market|schoolhouse|library|stables|gas station|"
                                  r"radio|water processing plant|security office|forge|meadery|store|shop)\b", re.I)
    _PRIVATE_LOCATION = re.compile(r"\b(?:house|home|residence|shack|basement|cellar|quarters|dungeon|"
                                   r"hidden|secret|hideout|vault|bunker|cave|test|dummy|restroom)\b", re.I)

    def _public_location_rows(self) -> list[tuple[str, str]]:
        con = self._lore()
        try:
            return [(str(town), str(name)) for town, name in con.execute(
                "SELECT DISTINCT town, name FROM places WHERE town<>'' AND name<>'' ORDER BY town, name")]
        finally:
            con.close()

    def _public_location_name(self, name: str) -> bool:
        return bool(self._PUBLIC_LOCATION.search(name) and not self._PRIVATE_LOCATION.search(name))

    def _creation_public_place_records(self, names: Sequence[str], limit: int) -> dict[str, dict[str, str]]:
        result = {}
        rows = self._public_location_rows()
        for name in tuple(dict.fromkeys(str(n).strip().casefold() for n in names if n))[:10]:
            town_rows = [(town, place) for town, place in rows if town.casefold() == name]
            if town_rows and not self._PRIVATE_LOCATION.search(name):
                town = town_rows[0][0]
                nearby = list(dict.fromkeys(place for _, place in town_rows if self._public_location_name(place)))
                fact = f"{town} is a named place in the game records."
                if nearby:
                    fact += " Indexed public-facing location names include " + ", ".join(nearby[:6]) + "."
                result[name] = {"place": town, "topic": "indexed geography", "fact": fact,
                                "source": "active load-order places index"}
            elif not self._PRIVATE_LOCATION.search(name):
                matches = list(dict.fromkeys((town, place) for town, place in rows
                                            if place.casefold() == name and self._public_location_name(place)))
                if len(matches) == 1:
                    town, place = matches[0]
                    result[name] = {"place": place, "topic": "indexed geography",
                                    "fact": f"{place} is indexed under {town}.",
                                    "source": "active load-order places index"}
            if len(result) >= limit:
                break
        return result

    def _creation_public_places_mentioned(self, text: str, limit: int) -> tuple[str, ...]:
        rows = self._public_location_rows()
        names = set(town for town, _ in rows if not self._PRIVATE_LOCATION.search(town))
        names.update(place for _, place in rows if self._public_location_name(place))
        found = []
        query = text.casefold()
        for name in names:
            if len(name) < 3:
                continue
            match = re.search(r"(?<![\w'-])" + re.escape(name.casefold()) + r"(?![\w'-])", query)
            if match:
                found.append((match.start(), -len(name), name))
        picked, occupied = [], set()
        for start, neglen, name in sorted(found):
            span = set(range(start, start - neglen))
            if not occupied.intersection(span):
                picked.append(name)
                occupied.update(span)
        return tuple(picked[:limit])

    def public_place_records(self, names: Sequence[str], *, limit: int = 5) -> dict[str, dict[str, str]]:
        """Public geographic/service dialogue from the exact places, never quest journals or private rooms."""
        if self.game != "morrowind":
            return self._creation_public_place_records(names, limit)
        places = tuple(dict.fromkeys(str(n).strip().casefold() for n in names
                                     if n and "," not in str(n) and len(str(n)) <= 90))[:10]
        if not places:
            return {}
        topics = self._PUBLIC_MW_TOPICS
        name_args = ",".join("?" for _ in places)
        topic_args = ",".join("?" for _ in topics)
        con = self._lore()
        try:
            sql = (
                "SELECT cell, topic, response, winning_plugin FROM tes3_info_records "
                f"WHERE dialogue_type IN (0,1,2) AND lower(cell) IN ({name_args}) AND lower(topic) IN ({topic_args}) "
                "AND conditions='[]' AND quest_flags='[]' AND COALESCE(result_script,'')='' "
                "AND COALESCE(player_faction,'')='' AND COALESCE(rank,-1)=-1 AND COALESCE(player_rank,-1)=-1 "
                "AND COALESCE(disposition_or_journal_index,0)<=0 AND length(response)>=28 "
                "ORDER BY lower(cell), CASE lower(topic) WHEN 'specific place' THEN 0 WHEN 'services' THEN 1 ELSE 2 END, info_id LIMIT 100"
            )
            result = {}
            for place, topic, body, plugin in con.execute(sql, (*places, *topics)):
                key = place.casefold()
                if key in result:
                    continue
                body = " ".join(str(body).split())
                # Conditions and first-person hearsay aren't stable public map/service facts.
                if re.match(r"(?i)(?:i |we |you |if |someone |i've |we've )", body):
                    continue
                pieces = re.split(r"(?<=[.!?])\s+", body)
                evidence = " ".join(pieces[:2])
                if len(evidence) > 390:
                    evidence = pieces[0]
                if not 28 <= len(evidence) <= 390:
                    continue
                result[key] = {"place": str(place), "topic": str(topic), "fact": evidence, "source": str(plugin)}
                if len(result) >= limit:
                    break
            return result
        finally:
            con.close()

    def public_places_mentioned(self, text: str, *, limit: int = 3) -> tuple[str, ...]:
        """Return exact place names the player asked about, even outside the current region."""
        if not text:
            return ()
        query = text.casefold()
        if not re.search(r"\?|\b(where|which|what|how|route|travel|find|service|visit|tell me|know)\b", query):
            return ()
        if self.game != "morrowind":
            return self._creation_public_places_mentioned(text, limit)
        con = self._lore()
        try:
            slots = ",".join("?" for _ in self._PUBLIC_MW_TOPICS)
            entries = con.execute(
                f"SELECT DISTINCT place FROM docs WHERE kind='line' AND lower(topic) IN ({slots}) AND place<>''",
                self._PUBLIC_MW_TOPICS,
            ).fetchall()
        finally:
            con.close()
        found = []
        for (place,) in entries:
            place = str(place)
            if "," in place or len(place) < 4:
                continue
            match = re.search(r"(?<![\w'-])" + re.escape(place.casefold()) + r"(?![\w'-])", query)
            if match:
                found.append((match.start(), -len(place), place))
        named = []
        occupied = set()
        for start, neglen, place in sorted(found):
            span = set(range(start, start - neglen))
            if not occupied.intersection(span):
                named.append(place)
                occupied.update(span)
        return tuple(named[:limit])

    def exterior_places(self, cell: str) -> tuple[str, ...]:
        if self.game != "morrowind":
            return ()
        from . import live_map
        grounding = getattr(self, "grounding", None)
        cache = "map_cache_openmw" if grounding and grounding.runtime == "openmw" else "map_cache"
        cache_dir = Path(self.game_root) / "Data Files" / "scripts" / "sentient_morrowind" / cache
        return live_map.service(self.game_root, cache_dir, grounding=grounding).nearby_named_places(cell)

    @staticmethod
    def _morrowind_record_edid(con, reference_id: str) -> str:
        """Resolve an exact TES3 record, or a native reference's eight-hex suffix, only if unique."""
        key = str(reference_id or "").strip().split("#", 1)[0]
        if not key:
            return ""
        exact = con.execute("SELECT edid FROM npcs WHERE edid=? COLLATE NOCASE AND creature=0 LIMIT 2",
                            (key,)).fetchall()
        if exact:
            return str(exact[0][0]) if len(exact) == 1 else ""
        native = re.fullmatch(r"(.+)[0-9a-fA-F]{8}", key)
        if not native:
            return ""
        rows = con.execute("SELECT edid FROM npcs WHERE edid=? COLLATE NOCASE AND creature=0 LIMIT 2",
                           (native.group(1),)).fetchall()
        return str(rows[0][0]) if len(rows) == 1 else ""

    def class_description(self, record_id: str) -> dict:
        """The winning TES3 CLAS description for this exact actor's class, not inferred biography."""
        if self.game != "morrowind" or not record_id:
            return {}
        con = self._lore()
        try:
            edid = self._morrowind_record_edid(con, record_id)
            if not edid:
                return {}
            row = con.execute("SELECT c.key,c.edid,c.name,c.description,c.plugin FROM npcs n "
                              "JOIN tes3_classes c ON c.key=n.class_key WHERE n.edid=? COLLATE NOCASE",
                              (edid,)).fetchone()
            return dict(zip(("key","edid","name","description","plugin"),row)) if row else {}
        finally:
            con.close()

    @staticmethod
    def _decode_tes3_conditions(raw_conditions):
        """Decode only documented SCVR shape; raw bytes remain the authority."""
        import struct
        types={"2":"global","3":"local","4":"journal","5":"item","6":"dead","7":"not_id","8":"not_faction",
               "9":"not_class","A":"not_race","B":"not_cell","C":"not_local"}
        operators={"0":"=","1":"!=","2":">","3":">=","4":"<","5":"<="}
        output=[]
        for i,r in enumerate(raw_conditions):
            if r.get("tag")!="SCVR":continue
            rule=str(r.get("expression") or "")
            if len(rule)<5 or rule[4] not in operators:continue
            cond={"expression":rule,"comparison":operators[rule[4]]}
            if rule[0].isdigit():cond["index"]=int(rule[0])
            if rule[1]=="1" and rule[2:4].isdigit():
                cond.update(kind="function",function_id=int(rule[2:4]))
            elif rule[1] in types and rule[3]=="X" and len(rule)>5:
                cond.update(kind=types[rule[1]],variable=rule[5:])
            else:continue
            if i+1<len(raw_conditions):
                v=raw_conditions[i+1]
                if v.get("tag") in ("INTV","FLTV"):
                    b=bytes.fromhex(v["raw"])
                    if len(b)==4:
                        cond["value"]=struct.unpack("<i" if v["tag"]=="INTV" else "<f",b)[0]
            output.append(cond)
        return output

    def npc_dossier(self, record_id: str, *, include_raw: bool = False, include_dialogue: bool = True, include_placements: bool = True) -> dict:
        """100% deterministic installed-record dossier. Records are not live actor observations."""
        if self.game != "morrowind" or not record_id:return {}
        con=self._lore()
        try:
            edid=self._morrowind_record_edid(con,record_id)
            if not edid:return {}
            row=con.execute("SELECT kind,origin_plugin,winning_plugin,parsed_json,raw_subrecords FROM tes3_npc_records WHERE edid=? COLLATE NOCASE",(edid,)).fetchone()
            if not row:return {}
            result={"record_id":edid,"record_type":row[0],"origin_plugin":row[1],"winning_plugin":row[2],"base_record":json.loads(row[3]),
              "mod_added":str(row[1]).casefold() not in ("morrowind.esm","tribunal.esm","bloodmoon.esm"),
              "mod_modified":str(row[2]).casefold() not in ("morrowind.esm","tribunal.esm","bloodmoon.esm"),
              "source_scope":"installed base game/plugin records only; live possession, behavior, presence and private memories require separate evidence"}
            if include_raw:result["raw_subrecords"]=json.loads(row[4])
            c=con.execute("SELECT c.key,c.edid,c.name,c.description,c.plugin FROM npcs n JOIN tes3_classes c ON c.key=n.class_key WHERE n.edid=? COLLATE NOCASE",(edid,)).fetchone()
            result["class_description"]=dict(zip(("key","edid","name","description","plugin"),c)) if c else {}
            if include_placements:
                result["recorded_placements"]=[dict(zip(("origin","reference","cell","winning_plugin"),r)) for r in con.execute(
                    "SELECT origin,ref,cell,plugin FROM tes3_placements WHERE object_id=? COLLATE NOCASE ORDER BY origin,ref",(edid,))]
            if include_dialogue:
                cols=["topic","info_id","dialogue_type","previous_id","next_id","actor","race","class","faction","cell","player_faction",
                      "disposition_or_journal_index","rank","gender","player_rank","response","sound","result_script","quest_flags","conditions","raw_subrecords","winning_plugin"]
                result["actor_authored_dialogue"]=[]
                journal_refs={}
                for r in con.execute("SELECT "+",".join(cols)+" FROM tes3_info_records WHERE actor=? COLLATE NOCASE ORDER BY topic,info_id",(edid,)):
                    info=dict(zip(cols,r));info["quest_flags"]=json.loads(info["quest_flags"]);info["conditions"]=json.loads(info["conditions"])
                    raw=info.pop("raw_subrecords")
                    if include_raw:info["raw_subrecords"]=json.loads(raw)
                    info["decoded_conditions"]=self._decode_tes3_conditions(info["conditions"])
                    for cond in info["decoded_conditions"]:
                        if cond.get("kind")=="journal":
                            journal_refs.setdefault(cond["variable"].casefold(),[]).append({"via":"INFO condition","info_id":info["info_id"],"comparison":cond["comparison"],"value":cond.get("value")})
                    for literal in re.finditer(r'(?im)^\s*Journal\s+(?:"([^"]+)"|([\w-]+))\s+(-?\d+)',info["result_script"] or ""):
                        ident=literal.group(1) or literal.group(2)
                        journal_refs.setdefault(ident.casefold(),[]).append({"via":"literal INFO result-script mention, not executed","info_id":info["info_id"],"value":int(literal.group(3))})
                    info["availability"]="recorded response; live game must evaluate conditions"
                    result["actor_authored_dialogue"].append(info)
                result["authored_backstory_status"]="actor-specific dialogue exists; facts still require appropriate conditions" if result["actor_authored_dialogue"] else "no actor-specific authored INFO; backstory unknown"
                script_id=result["base_record"].get("script")
                if script_id:
                    sc=con.execute("SELECT id,source_text,compiled_hex,raw_subrecords,winning_plugin FROM tes3_script_records WHERE id=? COLLATE NOCASE",(script_id,)).fetchone()
                    if sc:
                        result["attached_script"]={"id":sc[0],"source_text":sc[1],"winning_plugin":sc[4],"scope":"static script; not proof a branch executed"}
                        if include_raw:result["attached_script"].update(compiled_hex=sc[2],raw_subrecords=json.loads(sc[3]))
                        for literal in re.finditer(r'(?im)^\s*Journal\s+(?:"([^"]+)"|([\w-]+))\s+(-?\d+)',sc[1] or ""):
                            ident=literal.group(1) or literal.group(2)
                            journal_refs.setdefault(ident.casefold(),[]).append({"via":"literal attached-script mention, not executed","script":sc[0],"value":int(literal.group(3))})
                    else:result["attached_script"]={"id":script_id,"scope":"reference present, winning script unavailable"}
                result["linked_journal_records"]=[]
                for quest,refs in sorted(journal_refs.items()):
                    entries=[dict(zip(("info_id","stage","response","quest_flags","winning_plugin"),r)) for r in con.execute(
                        "SELECT info_id,disposition_or_journal_index,response,quest_flags,winning_plugin FROM tes3_info_records WHERE dialogue_type=4 AND topic=? COLLATE NOCASE ORDER BY disposition_or_journal_index,info_id",(quest,))]
                    result["linked_journal_records"].append({"quest_id":quest,"explicit_references":refs,"recorded_entries":entries,"scope":"conditional record dependency, never proof of current quest state"})
            return result
        finally:con.close()

    def public_actor_topic_answer(self, record_id: str, utterance: str, *, active_cell: str = "") -> dict:
        """Exact requested topic and speaker; never run INFO result scripts or reveal unresolved conditional branches."""
        if self.game != "morrowind" or not record_id or not utterance:
            return {}
        q = utterance.casefold()
        if not re.search(r"\b(?:what|who|where|when|why|how|tell me|know|explain|about)\b", q):
            return {}
        if re.search(r"\b(?:take me|send me|give me|buy|sell|pay|accept|join|complete|unlock|transfer|deliver)\b", q):
            return {}
        def words(text):
            out = []
            for word in re.findall(r"[a-z0-9]+", text.casefold()):
                if word in ("indices", "indexes"):
                    word = "index"
                elif len(word) > 5 and word.endswith("s") and not word.endswith(("ss", "us")):
                    word = word[:-1]
                out.append(word)
            return out
        query = words(q)
        con = self._lore()
        try:
            edid = self._morrowind_record_edid(con, record_id)
            if not edid:
                return {}
            records = con.execute("""SELECT info_id,topic,response,winning_plugin,cell
                FROM tes3_info_records
                WHERE actor=? COLLATE NOCASE AND dialogue_type=0 AND conditions='[]' AND quest_flags='[]'
                AND COALESCE(player_faction,'')='' AND COALESCE(result_script,'')=''
                AND COALESCE(rank,-1)=-1 AND COALESCE(player_rank,-1)=-1
                AND COALESCE(disposition_or_journal_index,0)<=0 AND COALESCE(gender,-1)=-1
                ORDER BY topic,info_id""",(edid,)).fetchall()
            matches = []
            for info,topic,body,plugin,cell in records:
                if cell and cell.casefold()!=active_cell.casefold():
                    continue
                tokens = words(topic or "")
                if not tokens or any(t in ("secret","rumor","greeting") for t in tokens):
                    continue
                # Multiword phrase must appear together; single-word topic requires an explicit about/explanation.
                if len(tokens)==1 and (len(tokens[0])<5 or not re.search(r"\b(?:about|explain|know|what is|what are)\b",q)):
                    continue
                if not any(query[i:i+len(tokens)]==tokens for i in range(len(query)-len(tokens)+1)):
                    continue
                body = " ".join(str(body or "").split())
                if not body or "%" in body:
                    continue
                matches.append((len(tokens),str(topic),str(info),body,str(plugin)))
            if not matches:
                return {}
            score = max(x[0] for x in matches)
            best = [x for x in matches if x[0]==score]
            if len({x[3] for x in best})!=1:
                return {} # ambiguous authored branches: never choose by arbitrary record order
            _,topic,info,body,plugin=best[0]
            return {"edid":edid,"topic":topic,"info_id":info,"text":body,"plugin":plugin}
        finally:
            con.close()

    def public_actor_speech(self, record_id: str, *, limit: int = 3) -> tuple[dict, ...]:
        """Only exact winning speaker-linked public responses without extra unresolved conditions."""
        if self.game!="morrowind" or not record_id or not 1<=limit<=6:return ()
        con=self._lore()
        try:
            edid=self._morrowind_record_edid(con,record_id)
            if not edid:return ()
            rows=con.execute("""SELECT info_id,topic,response,winning_plugin FROM tes3_info_records
                WHERE actor=? COLLATE NOCASE AND dialogue_type IN (0,1,2) AND conditions='[]' AND quest_flags='[]'
                AND COALESCE(player_faction,'')='' AND COALESCE(result_script,'')=''
                AND COALESCE(rank,-1)=-1 AND COALESCE(player_rank,-1)=-1
                AND COALESCE(disposition_or_journal_index,0)<=0
                AND (topic LIKE 'Greeting %' OR topic IN ('little advice','popular potions','popular scrolls',
                    'Background','practice your skills','geography of Vvardenfell','my trade'))
                ORDER BY CASE WHEN topic LIKE 'Greeting %' THEN 0 WHEN topic='my trade' THEN 1
                    WHEN topic='little advice' THEN 2 ELSE 3 END,info_id LIMIT 24""",(edid,))
            result=[]
            for info,topic,body,plugin in rows:
                body=" ".join(str(body or "").split())
                if not body or "%" in body or re.search(r"\b(?:secret|mission|told me|stolen|killed|heard that|last night|have you found|you (?:promised|agreed)|caius cosades|blades)\b",body,re.I):continue
                result.append({"edid":edid,"doc_id":info,"info_id":info,"topic":topic,"text":body[:410],"plugin":plugin})
                if len(result)>=limit:break
            return tuple(result)
        finally:con.close()

    def record_sex(self, record_id: str) -> str:
        if self.game != "morrowind" or not record_id:
            return ""
        con = self._lore()
        try:
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='npc_record_sex'").fetchone():
                edid = self._morrowind_record_edid(con, record_id)
                row = con.execute("SELECT sex FROM npc_record_sex WHERE edid=? COLLATE NOCASE", (edid,)).fetchone() if edid else None
                return str(row[0]) if row else ""
            return ""
        finally:
            con.close()

    def record_profile(self, record_id: str) -> tuple:
        """Exact installed record, no display-name or title guessing."""
        if not record_id:
            return ()
        con = self._lore()
        try:
            if self.game != "morrowind":
                # Fully qualified index key or unique exact editor ID only.
                rows = con.execute(
                    "SELECT home, class, factions FROM npcs WHERE creature=0 AND "
                    "(edid=? COLLATE NOCASE OR key=? COLLATE NOCASE) LIMIT 2", (record_id, record_id),
                ).fetchall()
                return rows[0] if len(rows) == 1 else ()
            edid = self._morrowind_record_edid(con, record_id)
            if not edid:
                return ()
            return con.execute(
                "SELECT home, class, factions FROM npcs WHERE edid=? COLLATE NOCASE AND creature=0", (edid,),
            ).fetchone() or ()
        finally:
            con.close()

    def seed_ties(self, roster: Mapping[str, dict]) -> list[tuple[str, str, str, str]]:
        seeds: dict[tuple[str, str], tuple[str, str]] = {}

        def put(a: str, b: str, kind: str, lead: str = "", strong: bool = True) -> None:
            if not a or not b or a == b:
                return
            key = tuple(sorted((a, b)))
            if key in seeds and not strong:
                return
            seeds[key] = (kind, lead)

        # 1. the game's own relationship records (Skyrim, Fallout 4: RELA), from the lore library: the official game
        #    and every mod in the load order
        rel_count = 0
        if self.game in _RELATION_GAMES:
            con = self._lore()
            try:
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relations'").fetchone() is None:
                    rows = []
                    we.log(f"[WORLD ERROR] {self.game}: the lore library has no relationship records yet (it was built "
                           "before they were read); they load when the NPC engine rebuilds it")
                else:
                    rows = con.execute("SELECT na.name, nb.name, r.rank, r.kind FROM relations r "
                                       "JOIN npcs na ON na.key = r.a JOIN npcs nb ON nb.key = r.b").fetchall()
            finally:
                con.close()
            for a_name, b_name, rank, rel_kind in rows:
                a, b = we.pid(a_name), we.pid(b_name)
                if a not in roster or b not in roster:
                    continue
                kind = _REL_RANK.get(rank) if rank in ("rival", "foe", "enemy", "archnemesis") else None
                kind = kind or _REL_KIND.get(rel_kind) or _REL_RANK.get(rank)
                if kind:
                    put(a, b, kind, a if kind == "suitor" else "")
                    rel_count += 1
        # 2. households: named people who share a small home
        homes: dict[str, list[str]] = {}
        for p_id, info in roster.items():
            if info.get("kind") == "person" and info.get("home") and info.get("home") != info.get("town"):
                homes.setdefault(f"{info['town']}|{info['home']}", []).append(p_id)
        house_count = 0
        for members in homes.values():
            if 2 <= len(members) <= 6:
                for i, a in enumerate(members):
                    for b in members[i + 1:]:
                        put(a, b, "household", strong=False)
                        house_count += 1
        # 3. family names: people in one town who share a surname
        surnames: dict[str, list[str]] = {}
        for p_id, info in roster.items():
            parts = we.display_base(info.get("name")).split()
            if info.get("kind") != "person" or len(parts) < 2 or parts[0].lower() in we.TITLES or not info.get("town"):
                continue
            last = parts[-1].lower()
            if len(last) >= 4 and last not in ("guard", "settler", "trader", "merchant", "soldier", "the"):
                surnames.setdefault(f"{info['town']}|{last}", []).append(p_id)
        fam_count = 0
        for members in surnames.values():
            if 2 <= len(members) <= 6:
                for i, a in enumerate(members):
                    for b in members[i + 1:]:
                        put(a, b, "family", strong=False)
                        fam_count += 1
        we.log(f"[WORLD] {self.game}: ties from the game data: {rel_count} relationship records, {house_count} household "
               f"pairs, {fam_count} family-name pairs")
        return [(a, b, kind, lead) for (a, b), (kind, lead) in seeds.items()]

    def setting_for(self, town: str) -> str:
        world = self.town_world.get(town, "") if town else ""
        if not world or world.lower() in _MAIN_LANDS.get(self.game, ()):
            return self.setting
        return _LAND_NAMES.get(world.lower(), world)

    def relative_sex(self, name: str) -> str:
        """'female', 'male' or '' (unknown) for someone with no live actor, such as an off-screen relative. The game
        data's generated NPC description says it ("Ahlam is an established female Redguard Priest"); the lore library
        has no sex column. Without this the model guessed, and called Ahlam "he" (2026-12-14, Codex's fix)."""
        try:
            from prompt_generator import get_canonical_npc_lore
        except ImportError as exc:
            raise we.WorldEngineError(f"{self.game}: the NPC description library (prompt_generator) is missing: {exc}") from exc
        entry = get_canonical_npc_lore(name, name) or {}
        match = re.search(r"\bis an established (female|male)\b", str(entry.get("home_details") or ""), re.I)
        return match.group(1).lower() if match else ""

    def lineage(self, key: str) -> list[str]:
        return list(self._lineage_fn(key)) if self._lineage_fn else []

    # ---------------------------------------------------------------------------------------------- voices
    def _npc(self, info: Mapping[str, Any]):
        from . import npc_mind as _npc_mind
        m = _npc_mind.mind()
        if m is None:
            raise we.WorldEngineError("the NPC engine (npc_mind) is not running, so there are no voice samples")
        target = {"name": info.get("lore_name") or we.display_base(info.get("name")), "race": info.get("race") or ""}
        return m, m.resolve(info.get("game_id") or "", target["name"], target, info.get("place") or "",
                            info.get("kind") == "creature")

    def voice(self, info: Mapping[str, Any]) -> list[str]:
        m, npc = self._npc(info)
        _label, lines = m.voice_samples(npc, 3)
        return list(lines or [])

    def avoid(self, info: Mapping[str, Any]) -> list[str]:
        m, npc = self._npc(info)
        own = [r[0] for r in m._state().execute("SELECT text FROM said WHERE npc=? ORDER BY id DESC LIMIT 2", (npc.sid,))]
        openers = [o for o in (m.overused_openers() or [])[:2] if o]
        return [we.short_line(o) for o in own] + [f"{o}..." for o in openers]


# ================================================================================================ the daemon's calls
_ENGINE: Optional[we.Engine] = None
_ADAPTER: Optional[CreationAdapter] = None
_SEEN_PATTERNS: set[str] = set()
_START_LOCK = threading.Lock()

_EVENT_RULES = [
    ("killed", re.compile(r"^(?P<who>.+?) was killed by (?P<whom>.+?)(?: in (?P<where>.+?))?\.?$")),
    ("death", re.compile(r"^(?P<who>.+?) (?:died|drowned) in (?P<where>.+?)\.?$")),
    ("arrest", re.compile(r"^(?P<who>.+?) was arrested(?: (?:in|at) (?P<where>.+?))?\.?$")),
    ("fight", re.compile(r"^(?P<who>.+?) entered combat in (?P<where>.+?)\.?$")),
    ("theft", re.compile(r"^(?P<who>.+?) stole (?P<what>.+?)(?: from (?P<whom>.+?))?\.?$")),
]
_IGNORED_EVENTS = re.compile(r"(?i)\b(equipped|unequipped|picked up|searched|read the|read a|reads|used the terminal|"
                             r"placed|rested for|waited for|sold|traded|took|bought|purchased|traveled)\b|"
                             r"^quest journal updated")


def start(game: str, game_root: str, *, world_dir: Optional[Callable[[str], str]] = None,
          log: Callable[[str], None] = print, data_dir: str = "", lore_path: Optional[str] = None,
          grounding: Any = None) -> we.Engine:
    """Start the engine for this game (once). world_dir: the daemon's get_world_dir, for the save lineage files."""
    global _ENGINE, _ADAPTER
    with _START_LOCK:
        if _ENGINE is not None:
            if lore_path is not None and (_ADAPTER is None or _ADAPTER.game != game
                    or os.path.normcase(os.path.abspath(_ADAPTER.lore_path)) != os.path.normcase(os.path.abspath(lore_path))):
                raise we.WorldEngineError("world engine already bound to a different lore library")
            if _ADAPTER is not None and getattr(_ADAPTER, "grounding", None) != grounding:
                raise we.WorldEngineError("world engine already bound to a different runtime selection")
            return _ENGINE
        we.set_logger(log)

        def lineage(key: str) -> list[str]:
            if world_dir is None:
                return []
            path = os.path.join(world_dir(key), "heard_lineage.json")
            if not os.path.isfile(path):
                return []
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
                rows = raw.get("ancestors", []) if isinstance(raw, dict) and raw.get("version") == 2 else raw
                return [str(w).split("\x1f", 1)[0] for w, _top in reversed(rows)]

        _ADAPTER = CreationAdapter(game, game_root, lineage_fn=lineage, lore_path=lore_path, grounding=grounding)
        _ENGINE = we.Engine(_ADAPTER)
        from . import lore_index
        before = lore_index.read_token(game, _ADAPTER.lore_path)
        _ENGINE.attach(data_dir or os.path.join(os.environ.get("SENTIENT_HOME") or game_root, "npc_mind_data"))

        selected_path = os.path.normcase(os.path.abspath(_ADAPTER.lore_path))

        def rebuilt(built_game: str, path: Any, eng: we.Engine = _ENGINE) -> None:
            if built_game == game and os.path.normcase(os.path.abspath(path)) == selected_path:
                eng.reload_static()
        lore_index.on_built(rebuilt)
        # Close the startup race: verification may have completed between attach and subscription.
        after = lore_index.read_token(game, _ADAPTER.lore_path)
        if after is not None and after != before:
            _ENGINE.reload_static()
        store = _ENGINE.store
        if world_dir is not None:  # a bookmark lives as long as its save's world folder (the daemon prunes those)
            pruner = threading.Timer(120.0, store.prune, args=(lambda key: os.path.isdir(world_dir(key)),))
        else:
            pruner = threading.Timer(120.0, store.prune, args=(lambda key: True, 200))
        pruner.daemon = True  # a pending prune never holds the daemon open when Sentient closes
        pruner.start()
        return _ENGINE


def engine() -> we.Engine:
    if _ENGINE is None:
        raise we.WorldEngineError("the World Engine was not started")
    return _ENGINE


def _entity_info(ent: Mapping[str, Any]) -> Optional[dict]:
    name = str(ent.get("name") or "").strip()
    if not name or name.lower() == "player":
        return None
    etype = str(ent.get("type") or ent.get("entity_type") or ent.get("kind") or "").lower()
    creature = "creature" in etype or str(ent.get("gender") or "").lower() == "creature"
    dead = ent.get("isDead") if ent.get("isDead") is not None else ent.get("is_dead", ent.get("dead"))
    if dead is None and ent.get("alive") is not None:
        dead = not bool(ent.get("alive"))
    try:
        dist = float(ent.get("distance") if ent.get("distance") is not None else ent.get("distance_to_player"))
    except (TypeError, ValueError):
        dist = None
    # Preserve actual provided instance identity, not a guessed reference from display name.
    base_id = str(ent.get("raw_id") or str(ent.get("id") or ent.get("npc_id") or "").split("#",1)[0]).strip()
    instance = str(ent.get("instance_id") or "").strip()
    actor_ref = f"{base_id}#{instance}".casefold() if base_id and instance else ""
    return {
        "name": name, "actor_ref": actor_ref, "race": str(ent.get("race") or ""), "sex": str(ent.get("gender") or ""),
        "role": str(ent.get("class") or ent.get("class_name") or ""), "kind": "creature" if creature else "person",
        "dead": bool(dead) if dead is not None else None,
        "perceives": (dist is not None and dist <= 1500.0 and not dead),
        "game_id": str(ent.get("raw_id") or str(ent.get("id") or ent.get("npc_id") or "").split("#", 1)[0]),
        "lore_name": str(ent.get("raw_name") or ""),
        "child": "child" in str(ent.get("class") or "").lower() or "child" in str(ent.get("race") or "").lower(),
    }


import time as _pose_time

_last_interior = None


def note_interior(data):
    global _last_interior
    pose = data.get("pose")
    if isinstance(pose, dict) and pose.get("interior") in (True, False):
        _last_interior = (str(data.get("world_id") or "default"), _pose_time.monotonic(), bool(pose["interior"]))


def interior_for(data):
    player = data.get("player_data")
    pose = player.get("pose") if isinstance(player, dict) else None
    if isinstance(pose, dict) and pose.get("interior") in (True, False):
        return bool(pose["interior"])
    last = _last_interior
    if last and last[0] == str(data.get("world_id") or "default") and _pose_time.monotonic() - last[1] <= 15:
        return last[2]
    return None


def observe_request(world_id: str, parent_world_id: Any, request_data: Mapping[str, Any]) -> None:
    """Every request the game sends: the clock, the place, who is near and who died."""
    if not world_id:
        return
    eng = engine()
    pdata = request_data.get("player_data") if isinstance(request_data.get("player_data"), Mapping) else {}
    tod, absolute = parse_clock(request_data.get("game_time") or request_data.get("time"))
    people = []
    for ent in list(request_data.get("nearby_entities") or [])[:40]:
        if isinstance(ent, Mapping):
            info = _entity_info(ent)
            if info:
                people.append(info)
    place = str(request_data.get("active_cell") or pdata.get("cell") or "").strip()
    eng.observe(world_id, str(parent_world_id or ""), people=people, place=place, tod=tod, absolute_hours=absolute,
                weather=str(request_data.get("weather") or ""), indoors=request_data.get("_scene_interior"),
                player={"name": pdata.get("name") or request_data.get("player_name") or "", "sex": pdata.get("gender") or ""})



def event_text(world_id: str, text: Any, request_data: Mapping[str, Any]) -> None:
    """A sentence the game reported ("X was killed by Y.", "P traveled from A to B.")."""
    sentence = str(text or "").strip()
    if not world_id or not sentence:
        return
    eng = engine()
    place = str(request_data.get("active_cell") or "").strip()
    for kind, rx in _EVENT_RULES:
        m = rx.match(sentence)
        if not m:
            continue
        g = {k: (v or "").strip() for k, v in m.groupdict().items()}
        fields = {"who": g.get("who", ""), "whom": g.get("whom", ""), "what": g.get("what", ""),
                  "where": g.get("where") or place, "public": False}
        # This legacy text has no confirmed witness IDs or public disclosure receipt.
        # Record objective event only, not automatic witnessed knowledge.
        eng.event(world_id, kind, fields, [])
        return
    pattern = re.sub(r"\d+", "N", " ".join(sentence.split()[1:4]))
    if pattern not in _SEEN_PATTERNS:  # once per wording: the world keeps only what people would talk about
        _SEEN_PATTERNS.add(pattern)
        why = "the player's own business" if _IGNORED_EVENTS.search(sentence) else "no rule for this wording"
        we.log(f"[WORLD] event not kept as world news ({why}): {sentence[:90]}")


def world_copied(src: str, dst: str) -> None:
    engine().copied(src, dst)


def cast_info(p: Mapping[str, Any], place: str = "") -> dict:
    info = _entity_info(p) or {"name": str(p.get("name") or p.get("id") or "")}
    info["place"] = place
    if not info.get("game_id"):
        info["game_id"] = str(p.get("raw_id") or str(p.get("id") or "").split("#", 1)[0])
    return info


def quotes_for(world_id: str, participants: Sequence[Mapping[str, Any]], place: str) -> list[tuple[str, str, str]]:
    """Words the cast really heard (permanent verbatim memory), as (hearer, speaker, words)."""
    from . import heard_memory
    out = []
    names = [str(p.get("name") or "") for p in participants]
    for p in participants:
        pid_ = str(p.get("id") or "")
        if not pid_:
            continue
        others = [n for n in names if n and n != p.get("name")]
        for line in heard_memory.recall(world_id, pid_, names=others, place=place, limit=2):
            speaker, _sep, rest = line.partition(": ")
            words = re.sub(r"\s*\([^)]*\)\s*$", "", rest).strip()
            if speaker and words:
                out.append((str(p.get("name") or ""), speaker, words))
    return out


def _player_of(request_data: Mapping[str, Any]) -> dict:
    pdata = request_data.get("player_data") if isinstance(request_data.get("player_data"), Mapping) else {}
    return {"name": pdata.get("name") or "", "sex": pdata.get("gender") or ""}


def scene_options(world_id: str, participants: Sequence[Mapping[str, Any]], request_data: Mapping[str, Any],
                  presence: str, *, player_text: str = "", is_continue: bool = False, place: str = "",
                  quotes: Sequence[tuple[str, str, str]] = ()) -> list[dict]:
    """What a group could talk about, from the world's state, for the AI DM to choose from."""
    eng = engine()
    if not eng.static_ready():
        raise we.WorldEngineError("the game's verified people are not ready")
    place = place or str(request_data.get("active_cell") or "")
    return eng.scene_options(world_id, [cast_info(p, place) for p in participants], place=place,
                             presence="face" if player_text else str(presence or ""), player_text=player_text,
                             is_continue=is_continue, quotes=quotes, player=_player_of(request_data))


def plan_listen(world_id: str, participants: Sequence[Mapping[str, Any]], request_data: Mapping[str, Any],
                presence: str, n_lines: int, *, player_text: str = "", is_continue: bool = False,
                place: str = "", quotes: Sequence[tuple[str, str, str]] = (),
                choice: Optional[Mapping[str, Any]] = None, direction: Sequence[str] = (),
                story: Optional[Mapping[str, Any]] = None) -> we.ScenePlan:
    """The scene plan for a group the game already chose, as the AI DM directed it (choice, direction, story).
    Errors raise WorldEngineError (the scene fails visibly)."""
    eng = engine()
    if not eng.static_ready():
        raise we.WorldEngineError("the game's verified people are not ready")
    place = place or str(request_data.get("active_cell") or "")
    return eng.plan_scene(world_id, [cast_info(p, place) for p in participants], place=place,
                          presence="face" if player_text else str(presence or ""), n_lines=n_lines,
                          player_text=player_text, is_continue=is_continue, quotes=quotes,
                          player=_player_of(request_data), choice=choice, direction=direction, story=story,
                          **({"adaptive": True} if request_data.get("_inline_adaptive") is True else {}))


def bark_options(world_id: str, speaker: Mapping[str, Any], request_data: Mapping[str, Any], presence: str,
                 *, place: str = "") -> list[dict]:
    """What one person could say alone, for the AI DM to choose from."""
    eng = engine()
    if not eng.static_ready():
        raise we.WorldEngineError("the game's verified people are not ready")
    place = place or str(request_data.get("active_cell") or "")
    return eng.bark_options(world_id, cast_info(speaker, place), place=place, presence=str(presence or ""))


def plan_bark(world_id: str, speaker: Mapping[str, Any], request_data: Mapping[str, Any], presence: str,
              *, place: str = "", lines: int = 1, choice: Optional[Mapping[str, Any]] = None,
              angle: str = "") -> we.BarkPlan:
    eng = engine()
    if not eng.static_ready():
        raise we.WorldEngineError("the game's verified people are not ready")
    place = place or str(request_data.get("active_cell") or "")
    return eng.plan_bark(world_id, cast_info(speaker, place), place=place, presence=str(presence or ""), lines=lines,
                         choice=choice, angle=angle)


def mind_block_active(target: Mapping[str, Any]) -> list[str]:
    """'On your mind' for the NPC the player is talking to, in the world of the request being served."""
    eng = engine()
    if not eng.active:
        return []
    if not eng.static_ready():
        we.log("[WORLD] 'on your mind' left out of this answer: the game's verified people are not ready")
        return []
    return eng.mind_lines(eng.active, cast_info(target))
