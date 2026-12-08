"""Region-aware lore for Sentient New Vegas: the Mojave by default, the Capital Wasteland under TTW.

Every prompt in this port is written for the Mojave Wasteland (Fallout: New Vegas). When the player
runs Tale of Two Wastelands and stands in a Capital Wasteland location, ``localize`` rewrites the
region wording of the system prompt just before it reaches the model, so a Megaton resident is never
told they live in the Mojave. The region is tracked from the cell names the plugin reports
(``observe_cell``); a name both games share keeps the last known region.

Place names come from ``sentient_data/ttw_capital_places.json`` (built by
``tools/lore/build_ttw_places.py`` from the player's own ESM dump), with keyword fallbacks for
partial and modded cell names.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Iterable, Optional

MOJAVE = "mojave"
CAPITAL = "capital"

GAME_TITLE = "Fallout: New Vegas"
PLACE = "the Mojave Wasteland"
CHRONICLER = "The Mojave Chronicler"
DEFAULT_NOTES = "Chronicle initiated. Observing the Mojave Wasteland."
# Values written by the Fallout 3 code this port was copied from; treated as the defaults above.
LEGACY_CHRONICLERS = frozenset({"The Capital Wasteland Chronicler"})
LEGACY_NOTES = frozenset({"Chronicle initiated. Observing the Capital Wasteland."})

_CAPITAL_KEYWORDS: tuple[str, ...] = (
    "capital wasteland", "megaton", "rivet city", "tenpenny", "underworld", "vault 101", "vault 87", "vault 92",
    "vault 106", "vault 108", "vault 112", "citadel", "the pitt", "pittsburgh", "point lookout", "anchorage",
    "mothership zeta", "canterbury", "arefu", "big town", "paradise falls", "little lamplight", "georgetown",
    "dupont", "the mall", "galaxy news", "project purity", "jefferson memorial", "springvale", "minefield",
    "girdershade", "oasis", "andale", "grayditch", "evergreen mills", "germantown", "chevy chase",
    "takoma park", "falls church", "arlington", "seward square", "l'enfant", "pennsylvania avenue",
    "anacostia", "potomac", "adams air force", "raven rock", "fort constantine", "olney", "dunwich",
    "super-duper mart", "super duper mart", "moriarty's saloon", "craterside", "lincoln memorial",
    "washington monument", "capitol building", "museum of technology", "museum of history",
)
_MOJAVE_KEYWORDS: tuple[str, ...] = (
    "mojave", "goodsprings", "primm", "novac", "freeside", "the strip", "new vegas", "hoover dam",
    "mccarran", "boulder city", "nipton", "searchlight", "jacobstown", "red rock", "westside", "sloan",
    "quarry junction", "black mountain", "cottonwood cove", "the fort", "nellis", "helios one",
    "sierra madre", "zion", "big mt", "the divide", "lucky 38", "gomorrah", "tops casino", "ultra-luxe",
    "vault 21", "vault 22", "vault 3", "vault 11", "vault 19", "vault 34", "bitter springs", "camp golf",
    "camp forlorn hope", "camp searchlight", "nelson", "techatticup", "el dorado", "jean sky diving",
    "prospector saloon", "atomic wrangler", "aerotech", "north vegas", "crimson caravan", "mojave outpost",
    "mormon fort", "dino dee-lite", "repconn", "bonnie springs", "vegas", "legion", "ncr",
)

# Ordered longest-first in _localize_pairs(). Only used while the player is in the Capital Wasteland.
_CAPITAL_REWRITES: tuple[tuple[str, str], ...] = (
    ("the Mojave Wasteland of Fallout: New Vegas", "the Capital Wasteland (Washington, D.C.) of Fallout 3, reached through Tale of Two Wastelands"),
    ("Fallout: New Vegas", "Fallout 3 (Tale of Two Wastelands)"),
    ("Fallout New Vegas", "Fallout 3 (Tale of Two Wastelands)"),
    ("The Mojave Chronicler", "The Capital Wasteland Chronicler"),
    ("the Mojave Wasteland", "the Capital Wasteland"),
    ("Mojave Wasteland", "Capital Wasteland"),
    ("Mr. New Vegas talks about on Radio New Vegas", "Three Dog talks about on Galaxy News Radio"),
    ("Radio New Vegas", "Galaxy News Radio"),
    ("Mr. New Vegas", "Three Dog"),
    ("NCR rangers, Legion patrols, the Strip's casino families", "Brotherhood patrols, Talon Company mercenaries, Enclave soldiers"),
    ("NCR discipline, Legion brutality, House's cold calculation", "Brotherhood discipline, Enclave arrogance, Talon Company menace"),
    ("the NCR-Legion war over Hoover Dam", "the Brotherhood's war with the super mutants and the Enclave"),
    ("caravans on the Long 15", "caravans between Megaton and Rivet City"),
    ("the Courier", "the Lone Wanderer"),
)
# Bare "Mojave" is never rewritten: names such as "Mojave Express" or "Mojave Outpost" must survive.

_lock = threading.Lock()
_region = MOJAVE
_places: Optional[dict[str, frozenset[str]]] = None


def _norm(name: object) -> str:
    return " ".join(str(name or "").strip().lower().split())


def _load_places() -> dict[str, frozenset[str]]:
    global _places
    if _places is not None:
        return _places
    capital: set[str] = set()
    mojave: set[str] = set()
    for base in (Path(__file__).resolve().parent.parent / "sentient_data", Path.cwd() / "sentient_data"):
        path = base / "ttw_capital_places.json"
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                capital = {_norm(n) for n in data.get("capital", [])}
                mojave = {_norm(n) for n in data.get("mojave", [])}
            except (OSError, ValueError):
                pass
            break
    _places = {CAPITAL: frozenset(capital), MOJAVE: frozenset(mojave)}
    return _places


def region_of(cell: object) -> Optional[str]:
    """Return ``"capital"``, ``"mojave"`` or None (unknown / shared name) for a reported cell name."""
    text = _norm(cell)
    if not text or text in ("the mojave wasteland", "unknown", "none"):
        return MOJAVE if text == "the mojave wasteland" else None
    places = _load_places()
    parts = [text] + [p.strip() for p in text.split(",") if p.strip()]
    for part in parts:
        if part in places[CAPITAL]:
            return CAPITAL
        if part in places[MOJAVE]:
            return MOJAVE
    for word in _CAPITAL_KEYWORDS:
        if word in text:
            return CAPITAL
    for word in _MOJAVE_KEYWORDS:
        if word in text:
            return MOJAVE
    return None


def observe_cell(cell: object) -> str:
    """Record the player's current cell; returns the region now in effect."""
    global _region
    found = region_of(cell)
    with _lock:
        if found:
            _region = found
        return _region


def current_region() -> str:
    with _lock:
        return _region


def set_region(region: str) -> None:
    """Force a region (tests, or a panel override)."""
    global _region
    with _lock:
        _region = CAPITAL if region == CAPITAL else MOJAVE


def place(cell: object = None) -> str:
    """The wasteland the player is in, as prompt text ("the Mojave Wasteland" / "the Capital Wasteland")."""
    region = region_of(cell) if cell else None
    return "the Capital Wasteland" if (region or current_region()) == CAPITAL else PLACE


def chronicler_name(value: object) -> str:
    """Stored DM archetype, with the Fallout 3 default replaced by this port's default."""
    text = str(value or "").strip()
    return CHRONICLER if not text or text in LEGACY_CHRONICLERS else text


def chronicle_notes(value: object) -> str:
    text = str(value or "").strip()
    return DEFAULT_NOTES if not text or text in LEGACY_NOTES else text


def is_default_notes(value: object) -> bool:
    text = str(value or "").strip()
    return not text or text == DEFAULT_NOTES or text in LEGACY_NOTES


def _localize_pairs() -> Iterable[tuple[str, str]]:
    return sorted(_CAPITAL_REWRITES, key=lambda pair: len(pair[0]), reverse=True)


_REWRITE_RE = re.compile("|".join(re.escape(src) for src, _ in _localize_pairs()))
_REWRITE_MAP = dict(_CAPITAL_REWRITES)


def localize(text: object, region: Optional[str] = None) -> str:
    """Rewrite Mojave prompt wording for the Capital Wasteland when the player is there (TTW)."""
    value = "" if text is None else str(text)
    if (region or current_region()) != CAPITAL or not value:
        return value
    return _REWRITE_RE.sub(lambda m: _REWRITE_MAP[m.group(0)], value)
