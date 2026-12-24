"""New Vegas Name Database & Procedural Generator (Mojave Wasteland, plus the Capital Wasteland under TTW).

Zero-token, standard-library-only (<1ms) identity generator for generic NPCs
and non-humanoid actors reported by the FOSE plugin.

Same guarantees and public API as the generator it was ported from:
- Canon Exclusion Set lazily loaded from ``sentient_data/esm_npcs.csv`` (fallback
  ``esm_npc_canon.json`` and an iconic New Vegas + Fallout 3 baseline) so generated names
  NEVER collide with real Fallout3.esm/DLC characters.
- Curated ethnicity + gender pools for every New Vegas human race plus ghouls,
  and pools for super mutants, robots, feral ghouls and creatures.
- Procedural syllable fallback so exhausted pools NEVER degrade to ``"Name 2"``.
- Generic detection, instance-number stripping, per-instance entity keying,
  and ``"<Name> (<Role>)"`` display formatting.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import threading
from pathlib import Path
from typing import Iterable

# ── Normalization & generic-actor detection ───────────────────────────────────

_INSTANCE_SUFFIX_RE = re.compile(r"(?:\s+#?\d+|#\d+)\s*$")
_TRAILING_ROLE_PAREN_RE = re.compile(r"\s*\([^()]+\)\s*$")
_NON_ALPHA_RE = re.compile(r"[^a-z]")

_GENERIC_ROLE_SUFFIXES = (
    " guard", " security", " officer", " soldier", " trooper", " sentry", " patrol", " gunner", " sniper",
    " raider", " slaver", " mercenary", " merc", " regulator", " outcast", " paladin", " knight", " initiate",
    " scribe", " squire", " lancer", " settler", " wastelander", " scavenger", " drifter", " vagrant", " beggar",
    " merchant", " trader", " caravaneer", " citizen", " resident", " worker", " laborer", " doctor", " medic",
    " bartender", " dweller", " scientist", " technician", " prisoner", " slave", " cultist", " tribal",
    " swampfolk", " hunter", " brute", " thug", " survivor", " refugee",
)

GENERIC_ACTOR_NAMES: frozenset[str] = frozenset({
    "guard", "soldier", "security", "raider", "raiderveteran", "raiderwaster", "raiderdecimator", "raiderravager",
    "slaver", "slaverguard", "mercenary", "talonmerc", "taloncompanymerc", "taloncompanymercenary", "regulator",
    "brotherhoodpaladin", "brotherhoodknight", "brotherhoodinitiate", "brotherhoodscribe", "brotherhoodsquire",
    "brotherhoodlancer", "brotherhoodoutcast", "outcast", "outcastknight", "outcastpaladin", "starpaladin",
    "enclavesoldier", "enclaveofficer", "enclavescientist", "enclavehellfiretrooper", "enclaveeyebot",
    "vaultsecurity", "vaultsecurityofficer", "vaultdweller", "vaultresident", "megatonsettler", "megatonresident",
    "rivetcitysecurity", "rivetcityresident", "rivetcityguard", "tenpennysecurity", "tenpennyresident",
    "caravanguard", "caravanmerchant", "caravaneer", "trader", "merchant", "settler", "wastelander", "scavenger",
    "drifter", "vagrant", "wanderer", "beggar", "slave", "prisoner", "citizen", "resident", "worker", "doctor",
    "scientist", "chineseremnant", "chineseremnantsoldier", "chinesesoldier", "swampfolk", "tribal", "pittraider",
    "pittslave", "pittworker", "steeltownworker", "anchoragesoldier", "anchoragesimulation", "underworldresident",
    "ghoulwastelander", "ghoulsettler", "ghoul", "child", "kid", "lostboy", "littlelamplightkid", "familymember",
    "brotherhoodofsteelinitiate", "brotherhoodofsteelknight", "brotherhoodofsteelpaladin", "brotherhoodofsteelscribe",
    "childofatom", "bandit", "smuggler", "hitman", "hunter", "patient", "secretary", "wildman", "littlelamplighter",
    "americangreasemonkey", "americaninfernounit", "americanlauncher", "chineseinfernounit", "chineselauncher",
    "chineseremnantsargeant", "crimsondragoon", "strike team grenadier", "striketeamgrenadier", "striketeaminfantryman",
    "striketeammissileunit", "raiderfighter", "slavefighter", "wastelandcaptive", "wastelandjunkie", "watercaravandriver",
    "testsubject", "usedfordialogueonly", "dlc05testnpc", "testliz",
    "kingsgangmember", "kingsmember", "omertathug", "omertaboss", "omertacapper", "omertachemdealer",
    "vipersgangmember", "jackalsgangmember", "fiend", "fiendgunner", "fiendwasteland", "ncrprisonguard",
    "ncrsoldier", "ncrvet", "ncrcaptain", "ncrranger", "ncrheavytroop", "legionexplorer", "legionary",
    "legionveteran", "legiondecimator", "greatkhan", "greatkhanpusher", "drifter", "traveler",
})

_GENERIC_CREATURE_SPECIES: frozenset[str] = frozenset({
    "radscorpion", "molerat", "radroach", "bloatfly", "ant", "fireant", "soldierant", "workerant", "mirelurk",
    "mirelurkking", "mirelurkhunter", "mirelurkqueen", "softshellmirelurk", "deathclaw", "yaoguai", "dog", "wilddog",
    "mongrel", "brahmin", "feralghoul", "feralghoulroamer", "feralghoulreaver", "glowingone", "supermutant",
    "supermutantbrute", "supermutantmaster", "supermutantoverlord", "centaur", "behemoth", "protectron", "misterhandy",
    "mistergutsy", "sentrybot", "eyebot", "robobrain", "turret", "securitybot", "swamplurk", "trog", "alien",
    "tunnelsnake", "crab", "rat", "roach", "fly", "scorpion", "lurk",
})

_CREATURE_MODIFIER_PREFIXES = (
    "giant ", "glowing ", "feral ", "albino ", "irradiated ", "enraged ", "alpha ", "young ", "mature ", "nest ",
    "reaver ", "roamer ", "master ", "overlord ", "hunter ", "king ", "bloated ", "rabid ", "wild ", "deranged ",
    "mutated ", "radioactive ", "enclave ", "outcast ", "military ", "police ", "fire ", "soldier ", "worker ",
)

_MODDED_CREATURE_WORD_RE = re.compile(
    r"\b(?:alien|ant|bear|beast|behemoth|bloatfly|bot|brahmin|centaur|claw|crab|creature|deathclaw|dog|drone|"
    r"eyebot|fly|gecko|ghoul|guai|handy|gutsy|hound|lurk|mantis|mirelurk|monster|mutant|nightstalker|protectron|"
    r"radroach|rat|roach|robobrain|robot|scorpion|sentry|spider|trog|turret|wasp|wolf|worm|zombie)\b",
    re.IGNORECASE,
)

# Iconic New Vegas (and Fallout 3, for TTW) canon names excluded even when data files are unavailable.
_BASELINE_CANON_EXCLUDED: frozenset[str] = frozenset({
    "benny", "robert house", "mr. house", "yes man", "caesar", "legate lanius", "vulpes inculta", "craig boone", "boone",
    "rose of sharon cassidy", "cass", "veronica", "veronica santangelo", "arcade gannon", "raul", "raul tejada", "lily",
    "lily bowen", "ed-e", "rex", "doc mitchell", "trudy", "sunny smiles", "easy pete", "joe cobb", "chet", "ringo",
    "victor", "the king", "julie farkas", "moore", "colonel hsu", "chief hanlon", "elder mcnamara", "papa khan",
    "big sal", "nero", "swank", "mr. new vegas", "ulysses", "joshua graham", "father elijah", "dean domino",
    "christine", "dog", "god", "marcus", "tabitha", "rhonda", "jean-baptiste cutting", "cachino", "gloria van graff",
    "jacob van graff", "mr. holdout", "manny vargas", "no-bark noonan", "cliff briscoe", "johnson nash", "ruby nash",
    "three dog", "lucas simms", "moira brown", "colin moriarty", "gob", "nova", "jericho", "mister burke",
    "allistair tenpenny", "elder lyons", "owyn lyons", "sarah lyons", "james", "amata", "amata almodovar",
    "butch", "butch deloria", "alphonse almodovar", "john henry eden", "colonel autumn", "augustus autumn",
    "fawkes", "charon", "clover", "harkness", "madison li", "doctor li", "star paladin cross", "paladin cross",
    "confessor cromwell", "billy creel", "jenny stahl", "leo stahl", "doc church", "eulogy jones", "sister",
    "roy phillips", "carol", "ahzrukhal", "bittercup", "rory maclaren", "red", "sydney", "lucy west",
    "ashur", "wernher", "desmond lockheart", "tobar", "sergeant rl-3", "dogmeat", "liberty prime", "uncle leo",
    "mister crowley", "agatha", "ronald laren", "abraham washington", "tulip", "winthrop", "seagrave holmes",
})

_UNIQUE_CANON_CREATURE_NAMES: frozenset[str] = frozenset({
    "yes man", "victor", "ed-e", "rex", "lily", "marcus", "tabitha", "rhonda", "muggy", "dog", "god",
    "dogmeat", "liberty prime", "fawkes", "uncle leo", "sergeant rl-3", "rl-3", "wadsworth", "andy",
    "deputy weld", "sticky", "the behemoth", "mister handy", "protectron", "mister gutsy", "sentry bot",
})

_CREATURE_CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("robot", re.compile(r"\b(?:robot|bot|protectron|handy|gutsy|eyebot|robobrain|turret|sentry|liberty prime)\b", re.I)),
    ("feral", re.compile(r"\b(?:feral|glowing one|reaver|roamer|ghoul)\b", re.I)),
    ("mutant", re.compile(r"\b(?:super ?mutant|brute|overlord|behemoth|centaur|master)\b", re.I)),
)


def strip_instance_number(name: str) -> str:
    """Strip trailing instance numbers (e.g. 'Raider 3' -> 'Raider')."""
    text = " ".join(str(name or "").strip().split())
    if not text:
        return ""
    cleaned = _INSTANCE_SUFFIX_RE.sub("", text).strip()
    return cleaned or text


def is_unique_canon_creature(name: str) -> bool:
    """Return True if *name* is a uniquely named canon creature, robot or companion."""
    cleaned = " ".join(strip_instance_number(name).casefold().split())
    if not cleaned:
        return False
    return cleaned in _UNIQUE_CANON_CREATURE_NAMES and cleaned not in ("mister handy", "protectron", "mister gutsy", "sentry bot")


def classify_creature_category(name_or_id: str, creature_type: str = "") -> str:
    """Map any vanilla or modded creature name/ID/creature_type to its naming pool.

    Returns one of ``'robot'``, ``'feral'``, ``'mutant'``, or ``'creature'``.
    """
    probe = " ".join(str(name_or_id or "").replace("_", " ").replace("-", " ").split())
    if probe:
        for category, pattern in _CREATURE_CATEGORY_PATTERNS:
            if pattern.search(probe):
                return category
    ctype_low = str(creature_type or "").strip().lower()
    if "robot" in ctype_low:
        return "robot"
    if "mutant" in ctype_low:
        return "mutant"
    return "creature"


def _strip_role_suffix(name: str) -> str:
    """Remove a trailing ' (Role)' suffix when comparing base personal names."""
    text = str(name or "").strip()
    if not text:
        return ""
    return _TRAILING_ROLE_PAREN_RE.sub("", text).strip()


def _normalize_alpha(text: str) -> str:
    return _NON_ALPHA_RE.sub("", str(text or "").casefold())


def _smart_title(text: str) -> str:
    """Title-case a role string without corrupting apostrophes like Moriarty's."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return ""
    if any(ch.isupper() for ch in cleaned):
        return cleaned

    def _cap_token(token: str) -> str:
        parts = token.split("-")
        return "-".join((p[:1].upper() + p[1:]) if p else p for p in parts)

    return " ".join(_cap_token(tok) for tok in cleaned.split(" "))


def is_generic_actor_name(name: str, *, db_count: int = 0, entity_type: str = "", creature_type: str = "") -> bool:
    """Return True if *name* represents a generic NPC role or creature/robot species (vanilla or modded)."""
    raw = str(name or "").strip()
    if not raw or _TRAILING_ROLE_PAREN_RE.search(raw):
        return False
    cleaned = strip_instance_number(raw)
    lowered = cleaned.casefold()
    if lowered.startswith("dead ") or lowered.endswith(" corpse"):
        return False
    if is_unique_canon_creature(cleaned):
        return False
    norm = _normalize_alpha(cleaned)
    if db_count > 1:
        # FO3 keeps several records for many named characters (DLC copies, quest variants), so a shared
        # name only means a generic actor when it is not a canonical personal name.
        return norm in GENERIC_ACTOR_NAMES or lowered not in get_canon_excluded_names()
    if norm in GENERIC_ACTOR_NAMES or norm in _GENERIC_CREATURE_SPECIES:
        return True
    if ":" in cleaned and _normalize_alpha(cleaned.split(":", 1)[0]) in GENERIC_ACTOR_NAMES:
        return True
    if " the " not in lowered and " of " not in lowered and "'s " not in lowered:
        if any(lowered.endswith(suffix) for suffix in _GENERIC_ROLE_SUFFIXES):
            return True
        if lowered.endswith(" member") and any(tok in lowered for tok in ("gang", "king", "family", "crew")):
            return True
        if any(tok in lowered for tok in ("gang member", " thug", " ganger", " chem addict", " pimp")):
            return True
    trimmed, changed = lowered, True
    while changed:
        changed = False
        for prefix in _CREATURE_MODIFIER_PREFIXES:
            if trimmed.startswith(prefix):
                trimmed, changed = trimmed[len(prefix):].strip(), True
                break
    if trimmed != lowered and _normalize_alpha(trimmed) in _GENERIC_CREATURE_SPECIES:
        return True
    if "creature" in str(entity_type or "").strip().lower():
        if "'s " not in lowered and " the " not in lowered and " of " not in lowered and not lowered.startswith("the "):
            if _MODDED_CREATURE_WORD_RE.search(cleaned.replace("-", " ").replace("_", " ")):
                return True
    return False


def format_generic_display_name(custom_name: str, raw_base_name: str, role: str = "") -> str:
    """Format a generated personal name with its clean role in parentheses.

    Examples:
        ('Earl Hendricks', 'Raider 3') -> 'Earl Hendricks (Raider)'
        ('Dottie Kowalski', 'Goodsprings Settler') -> 'Dottie Kowalski (Goodsprings Settler)'
    """
    personal = " ".join(str(custom_name or "").strip().split())
    if not personal:
        return strip_instance_number(raw_base_name) or str(raw_base_name or "").strip()
    if _TRAILING_ROLE_PAREN_RE.search(personal):
        return personal
    raw_clean = strip_instance_number(raw_base_name)
    if ":" in raw_clean:
        head, tail = [part.strip() for part in raw_clean.split(":", 1)]
        raw_clean = head if _normalize_alpha(head) in GENERIC_ACTOR_NAMES else (tail or raw_clean)
    chosen = raw_clean or strip_instance_number(role)
    if not chosen:
        return personal
    chosen_display = _smart_title(chosen)
    if not chosen_display or chosen_display.casefold() == personal.casefold():
        return personal
    return f"{personal} ({chosen_display})"


def canonical_generic_entity_key(entity_id: str, instance_id: str = "", *, is_generic: bool = False) -> str:
    """Return a per-instance storage key for generic actors (base form + reference form)."""
    eid = str(entity_id or "").strip()
    iid = str(instance_id or "").strip()
    if is_generic and eid and iid and "#" not in eid:
        return f"{eid}#{iid}"
    return eid


# ── Lazy Canon Exclusion Set (sentient_data/esm_npcs.csv + esm_npc_canon.json) ─

_CANON_LOCK = threading.Lock()
_CANON_EXCLUDED_CACHE: frozenset[str] | None = None


def _candidate_data_dirs() -> tuple[Path, ...]:
    repo_data = Path(__file__).resolve().parent.parent / "sentient_data"
    cwd_data = Path.cwd() / "sentient_data"
    if cwd_data.resolve() == repo_data.resolve():
        return (repo_data,)
    return (repo_data, cwd_data)


def _load_canon_excluded_names() -> frozenset[str]:
    names: set[str] = set(_BASELINE_CANON_EXCLUDED) | set(_UNIQUE_CANON_CREATURE_NAMES)
    for data_dir in _candidate_data_dirs():
        csv_path = data_dir / "esm_npcs.csv"
        if csv_path.is_file():
            try:
                with csv_path.open("r", encoding="utf-8", errors="ignore", newline="") as handle:
                    for row in csv.DictReader(handle):
                        raw_name = " ".join(str(row.get("name") or "").strip().split())
                        if raw_name and not is_generic_actor_name(raw_name):
                            names.add(raw_name.casefold())
                return frozenset(names)
            except OSError:
                continue
    for data_dir in _candidate_data_dirs():
        json_path = data_dir / "esm_npc_canon.json"
        if json_path.is_file():
            try:
                payload = json.loads(json_path.read_text(encoding="utf-8", errors="ignore"))
                for entry in (payload.values() if isinstance(payload, dict) else ()):
                    raw_name = " ".join(str((entry or {}).get("name") or "").strip().split())
                    if raw_name and not is_generic_actor_name(raw_name):
                        names.add(raw_name.casefold())
                break
            except (OSError, ValueError):
                continue
    return frozenset(names)


def get_canon_excluded_names() -> frozenset[str]:
    """Lazily load and cache all canonical named New Vegas NPC names."""
    global _CANON_EXCLUDED_CACHE
    if _CANON_EXCLUDED_CACHE is not None:
        return _CANON_EXCLUDED_CACHE
    with _CANON_LOCK:
        if _CANON_EXCLUDED_CACHE is None:
            _CANON_EXCLUDED_CACHE = _load_canon_excluded_names()
        return _CANON_EXCLUDED_CACHE


def is_canon_npc_name(name: str) -> bool:
    """Return True if *name* matches a canonical named New Vegas NPC."""
    cleaned = " ".join(_strip_role_suffix(name).casefold().split())
    return bool(cleaned) and cleaned in get_canon_excluded_names()


# ── Race & gender normalization ───────────────────────────────────────────────

_RACE_ALIASES: dict[str, str] = {
    "caucasian": "caucasian", "caucasianold": "caucasian", "caucasianchild": "caucasian", "white": "caucasian",
    "africanamerican": "africanamerican", "africanamericanold": "africanamerican",
    "africanamericanchild": "africanamerican", "black": "africanamerican",
    "asian": "asian", "asianold": "asian", "asianchild": "asian", "chinese": "asian",
    "hispanic": "hispanic", "hispanicold": "hispanic", "hispanicchild": "hispanic", "latino": "hispanic",
    "ghoul": "ghoul", "ghoulchild": "ghoul", "oldghoul": "ghoul",
    "supermutant": "mutant", "mutant": "mutant", "brute": "mutant", "overlord": "mutant", "behemoth": "mutant",
    "robot": "robot", "protectron": "robot", "misterhandy": "robot", "mistergutsy": "robot", "sentrybot": "robot",
    "eyebot": "robot", "robobrain": "robot", "turret": "robot", "automaton": "robot", "construct": "robot",
    "feral": "feral", "feralghoul": "feral", "glowingone": "feral", "undead": "feral",
    "creature": "creature", "beast": "creature", "animal": "creature", "monster": "creature", "dog": "creature",
    "brahmin": "creature", "radscorpion": "creature", "molerat": "creature", "deathclaw": "creature",
    "yaoguai": "creature", "mirelurk": "creature", "ant": "creature", "bloatfly": "creature", "radroach": "creature",
}

PLAYABLE_RACES: tuple[str, ...] = ("caucasian", "africanamerican", "asian", "hispanic", "ghoul")


def normalize_race(race: str) -> str:
    """Normalize any New Vegas race/creature label to a pool key (default 'caucasian')."""
    norm = _normalize_alpha(race)
    if not norm:
        return "caucasian"
    if norm in _RACE_ALIASES:
        return _RACE_ALIASES[norm]
    for alias, key in _RACE_ALIASES.items():
        if len(alias) > 4 and alias in norm:
            return key
    return "caucasian"


def normalize_gender(gender: str) -> str:
    """Normalize gender input to 'male', 'female', or '' (unspecified)."""
    norm = _normalize_alpha(gender)
    if norm in {"m", "male", "man", "masculine"}:
        return "male"
    if norm in {"f", "female", "woman", "feminine"}:
        return "female"
    return ""


# ── Curated Wasteland Name Database ───────────────────────────────────

_MALE_COMMON = ("Earl", "Walt", "Hank", "Floyd", "Leroy", "Clyde", "Otis", "Vernon", "Eddie", "Frank", "Gus", "Harold",
                "Jack", "Lloyd", "Marty", "Ned", "Ollie", "Ray", "Stan", "Ted", "Wade", "Buck", "Carl", "Dale", "Ernie",
                "Glen", "Herb", "Irv", "Jim", "Lou", "Mack", "Norm", "Pete", "Roy", "Sam", "Vic", "Wes", "Abe", "Bert",
                "Chet", "Dewey", "Elmer", "Fred", "Gene", "Hal", "Ike", "Joe", "Ken", "Lyle", "Mort")
_FEMALE_COMMON = ("Dottie", "Mabel", "Edna", "Gladys", "Hazel", "Irene", "June", "Lois", "Marge", "Nell", "Opal", "Pearl",
                  "Rose", "Ruth", "Sally", "Thelma", "Vera", "Wanda", "Betty", "Carol", "Doris", "Ethel", "Faye", "Grace",
                  "Helen", "Ida", "Joan", "Kitty", "Lucille", "Martha", "Norma", "Peggy", "Rita", "Shirley", "Trudy",
                  "Viola", "Alice", "Bonnie", "Connie", "Della", "Eva", "Flo", "Gwen", "Harriet", "Jean", "Lorraine")
_SURNAMES_COMMON = ("Hendricks", "Kowalski", "Mercer", "Dalton", "Pruitt", "Granger", "Holloway", "Whitaker", "Burke",
                    "Caldwell", "Dawson", "Fletcher", "Garrison", "Hatcher", "Jennings", "Keller", "Lawson", "Maddox",
                    "Nolan", "Osborne", "Pickett", "Quinlan", "Ridley", "Sawyer", "Tucker", "Vaughn", "Walker", "Yates",
                    "Barlow", "Crane", "Dugan", "Emery", "Fowler", "Gaines", "Harlan", "Ingram", "Judd", "Kirby",
                    "Lomax", "Mullins", "Norris", "Parnell", "Ramsey", "Shelton", "Tate", "Underwood", "Wiley")
_AFAM_MALE = ("Marcus", "Darnell", "Jerome", "Otis", "Clarence", "Leon", "Roland", "Willis", "Calvin", "Desmond",
              "Isaiah", "Lamar", "Moses", "Reggie", "Solomon", "Tyrone", "Booker", "Ezekiel", "Horace", "Jasper")
_AFAM_FEMALE = ("Loretta", "Bernice", "Odessa", "Hattie", "Mae", "Ophelia", "Clara", "Delphine", "Essie", "Georgia",
                "Inez", "Josephine", "Lula", "Minnie", "Nadine", "Pauline", "Rosa", "Sadie", "Viola", "Wilhelmina")
_AFAM_SUR = ("Washington", "Jefferson", "Freeman", "Banks", "Booker", "Coleman", "Dixon", "Ellis", "Gaines", "Hayes",
             "Jackson", "Mosley", "Pryor", "Robinson", "Simms", "Tolliver", "Wallace", "Whitfield", "Brooks", "Carver")
_ASIAN_MALE = ("Ken", "Hiro", "Wei", "Jin", "Tak", "Lee", "Min", "Sung", "Bao", "Kenji", "Ming", "Tao", "Yuan", "Shin")
_ASIAN_FEMALE = ("Mei", "Lin", "Suki", "Yumi", "Hana", "Jade", "Lian", "Kim", "Aiko", "Xiu", "Mai", "Rin", "Yoko")
_ASIAN_SUR = ("Li", "Chen", "Wong", "Tanaka", "Nakamura", "Park", "Kim", "Nguyen", "Huang", "Sato", "Lee", "Chang")
_HISP_MALE = ("Rafael", "Manuel", "Hector", "Luis", "Diego", "Ernesto", "Javier", "Marco", "Ramon", "Tomas", "Victor")
_HISP_FEMALE = ("Lupe", "Rosa", "Carmen", "Dolores", "Elena", "Inez", "Lucia", "Marisol", "Pilar", "Teresa", "Ynez")
_HISP_SUR = ("Garcia", "Martinez", "Lopez", "Ramirez", "Torres", "Vargas", "Mendoza", "Castillo", "Ortega", "Reyes")
_GHOUL_MALE = ("Winthrop", "Mortimer", "Ambrose", "Cornelius", "Ebenezer", "Fitzgerald", "Horatio", "Ignatius",
               "Lucius", "Murphy", "Percival", "Rutherford", "Silas", "Thaddeus", "Wilbur", "Bartholomew", "Clement")
_GHOUL_FEMALE = ("Gertrude", "Agnes", "Beatrice", "Cordelia", "Eudora", "Florence", "Henrietta", "Imogene", "Lavinia",
                 "Matilda", "Millicent", "Prudence", "Rosalind", "Winifred", "Ophelia", "Clementine", "Philippa")

_PAIRED_HUMANOID_DB: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "caucasian": (_MALE_COMMON, _FEMALE_COMMON, _SURNAMES_COMMON),
    "africanamerican": (_AFAM_MALE + _MALE_COMMON[:20], _AFAM_FEMALE + _FEMALE_COMMON[:20], _AFAM_SUR + _SURNAMES_COMMON[:20]),
    "asian": (_ASIAN_MALE + _MALE_COMMON[:10], _ASIAN_FEMALE + _FEMALE_COMMON[:10], _ASIAN_SUR + _SURNAMES_COMMON[:10]),
    "hispanic": (_HISP_MALE + _MALE_COMMON[:10], _HISP_FEMALE + _FEMALE_COMMON[:10], _HISP_SUR + _SURNAMES_COMMON[:10]),
    "ghoul": (_GHOUL_MALE + _MALE_COMMON[:15], _GHOUL_FEMALE + _FEMALE_COMMON[:15], _SURNAMES_COMMON),
}

NON_HUMANOID_POOLS: dict[str, tuple[str, ...]] = {
    "mutant": ("Grub", "Masher", "Gristle", "Knuckles", "Lumpy", "Hammerfist", "Grunt", "Rocko", "Thud", "Bonecrack",
               "Clobber", "Tank", "Sludge", "Boulder", "Moose", "Crusher", "Gnash", "Brick"),
    "robot": ("Unit RX-7", "Unit MK-12", "Unit TX-4", "Unit B-19", "Sergeant MG-3", "Corporal ZX-9", "Unit DC-77",
              "Unit P-104", "Unit VT-101", "Unit KL-22"),
    "feral": ("Moaner", "Shambles", "Gristlemouth", "Old Jitters", "Rattlejaw", "Hollow Pete", "Twitchy", "Mumbles"),
    "creature": ("Scraps", "Rusty", "Patches", "Snarl", "Tick", "Mange", "Clicker", "Stinger", "Burrow", "Grit",
                 "Ashes", "Hooch", "Scab", "Lucky", "Bones", "Tumbleweed"),
}

_NON_HUMANOID_PARTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "mutant": (("Big", "Bone", "Skull", "Rock", "Iron", "Blood", "Gut", "Meat"),
               ("Smasher", "Crusher", "Ripper", "Breaker", "Basher", "Masher", "Grinder", "Stomper")),
    "robot": (("RX", "MK", "TX", "ZX", "DC", "VT", "KL", "PX", "QB", "HR"),
              ("101", "117", "202", "303", "404", "512", "616", "707", "808", "909")),
    "feral": (("Rot", "Glow", "Ash", "Dust", "Bone", "Gray", "Hollow", "Old"),
              ("Moaner", "Shambler", "Groaner", "Twitcher", "Gnawer", "Lurcher")),
    "creature": (("Rad", "Dust", "Scrap", "Rust", "Ash", "Mud", "Bone", "Tin"),
                 ("Biter", "Claw", "Fang", "Tail", "Snout", "Gnasher", "Stinger", "Scuttler")),
}

_SYLLABLES = {
    "onset": ("Har", "Wal", "Ver", "Mar", "Del", "Car", "Bran", "Lan", "Mor", "Ros", "Jen", "El", "Gil", "Nor", "Ab"),
    "male_end": ("ley", "ton", "vin", "son", "bert", "ford", "mond", "ard", "ric", "don"),
    "female_end": ("lie", "ette", "na", "ine", "ella", "anne", "ie", "ora", "issa", "ice"),
    "sur_onset": ("Ash", "Black", "Brad", "Cald", "Dun", "Fair", "Hol", "Kings", "Mil", "Wood", "Stan", "Wex"),
    "sur_end": ("ford", "well", "ley", "worth", "ton", "by", "field", "brook", "man", "son"),
}


def _coprime_step(size: int, seed_int: int) -> int:
    """Return a deterministic stride coprime to *size* so probing visits every item."""
    if size <= 1:
        return 1
    candidate = (seed_int % size) | 1
    if candidate >= size:
        candidate = 1
    while math.gcd(candidate, size) != 1:
        candidate = (candidate + 1) % size or 1
    return candidate


def _hash_u32(seed: str, slot: int) -> int:
    digest = hashlib.sha256(f"{seed}|{slot}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")


def _synthesize_procedural_name(race: str, gender: str, seed_key: str, attempt: int) -> str:
    """Synthesize a pronounceable race-matched name (never 'Name 2')."""
    seed = f"proc|{race}|{gender}|{seed_key}|{attempt}"

    def pick(seq: tuple[str, ...], s: int) -> str:
        return seq[_hash_u32(seed, s) % len(seq)]

    if race in NON_HUMANOID_POOLS:
        lefts, rights = _NON_HUMANOID_PARTS[race]
        a, b, c = pick(lefts, 1), pick(rights, 2), pick(rights, 3)
        if attempt < len(lefts) * len(rights):
            return f"{a}-{b}"
        if c == b:
            c = rights[(_hash_u32(seed, 4) + 1) % len(rights)]
        return f"{a}-{b}-{c}"
    first = pick(_SYLLABLES["onset"], 1) + pick(_SYLLABLES["male_end"] if gender == "male" else _SYLLABLES["female_end"], 2)
    surname = pick(_SYLLABLES["sur_onset"], 3) + pick(_SYLLABLES["sur_end"], 4)
    return f"{first} {surname}"


# ── Core Name Generator ───────────────────────────────────────────────────────

def _iter_curated_candidates(race: str, gender: str, digest: bytes):
    """Yield curated race+gender names in deterministic pseudo-random order."""
    start_seed = int.from_bytes(digest[1:5], "big")
    step_seed = int.from_bytes(digest[5:9], "big")
    if race in _PAIRED_HUMANOID_DB:
        male_firsts, female_firsts, lasts = _PAIRED_HUMANOID_DB[race]
        firsts = male_firsts if gender == "male" else female_firsts
        total = len(firsts) * len(lasts)
        start, step = start_seed % total, _coprime_step(total, step_seed)
        for i in range(total):
            fi, li = divmod((start + i * step) % total, len(lasts))
            if firsts[fi][:4].casefold() != lasts[li][:4].casefold():
                yield f"{firsts[fi]} {lasts[li]}"
        return
    pool = NON_HUMANOID_POOLS.get(race, NON_HUMANOID_POOLS["creature"])
    start, step = start_seed % len(pool), _coprime_step(len(pool), step_seed)
    for i in range(len(pool)):
        yield pool[(start + i * step) % len(pool)]
    lefts, rights = _NON_HUMANOID_PARTS.get(race, _NON_HUMANOID_PARTS["creature"])
    total = len(lefts) * len(rights)
    start = int.from_bytes(digest[9:13], "big") % total
    step = _coprime_step(total, int.from_bytes(digest[13:17], "big"))
    for i in range(total):
        li, ri = divmod((start + i * step) % total, len(rights))
        if lefts[li].casefold() != rights[ri].casefold():
            yield f"{lefts[li]}-{rights[ri]}"


_PERSON_RACES = frozenset({"caucasian", "africanamerican", "asian", "hispanic", "ghoul"})
_CANON_PARTS: tuple[frozenset[str], frozenset[str]] | None = None


def _canon_name_parts() -> tuple[frozenset[str], frozenset[str]]:
    """(canon family names, canon one-word names): generated people never borrow either (Sentient Oblivion NameBook)."""
    global _CANON_PARTS
    if _CANON_PARTS is None:
        families: set[str] = set()
        singles: set[str] = set()
        for full in get_canon_excluded_names():
            parts = [w for w in str(full).replace("(", " ").replace(")", " ").split() if w]
            if len(parts) == 1 and len(parts[0]) >= 3:
                singles.add(parts[0].casefold())
            elif len(parts) >= 2 and len(parts[-1]) >= 3 and parts[-1].isalpha():
                families.add(parts[-1].casefold())
        _CANON_PARTS = (frozenset(families), frozenset(singles))
    return _CANON_PARTS


def generate_lore_name(
    seed_key: str,
    *,
    race: str = "caucasian",
    gender: str = "",
    role: str = "",
    used_names: Iterable[str] | None = None,
    append_role: bool = True,
    base_name: str = "",
) -> str:
    """Generate a deterministic, lore-authentic, canon-safe New Vegas actor name.

    Args:
        seed_key: Stable deterministic seed (e.g. ``f"{world_id}|{entity_key}"``).
        race: Actor race (New Vegas human races, ghoul, or non-humanoid category).
        gender: ``"male"``, ``"female"``, or ``""`` (deterministic 50/50).
        role: Fallback role title if ``base_name`` is empty.
        used_names: Already-assigned names in the current world to avoid collisions.
        append_role: When True, appends clean role as ``"<Name> (<Role>)"``.
        base_name: Raw actor display name from the engine (e.g. ``"Raider 3"``).
    """
    norm_race = normalize_race(race)
    norm_gender = normalize_gender(gender)
    digest = hashlib.sha256(f"{seed_key}|{norm_race}|{norm_gender}".encode("utf-8")).digest()
    eff_gender = norm_gender or ("male" if (digest[0] & 1) == 0 else "female")
    canon_excluded = get_canon_excluded_names()
    used_norm: set[str] = set()
    used_first: set[str] = set()
    used_family: set[str] = set()
    for entry in used_names or ():
        text = " ".join(str(entry or "").strip().split())
        if text:
            used_norm.add(text.casefold())
            stripped = _strip_role_suffix(text)
            if stripped:
                used_norm.add(stripped.casefold())
                parts = stripped.split()
                if len(parts) >= 2:
                    used_first.add(parts[0].casefold())
                    used_family.add(parts[-1].casefold())
    # People (not robots or creatures) get a first name and a family name nobody else has, and never a
    # canon character's family or one-word name (Sentient Oblivion NameBook, 2026-11-30).
    person = norm_race in _PERSON_RACES
    canon_families, canon_singles = _canon_name_parts() if person else (frozenset(), frozenset())

    def _accept(candidate: str, strict: bool = True) -> str | None:
        cleaned = " ".join(candidate.strip().split())
        if not cleaned or cleaned.casefold() in canon_excluded or cleaned.casefold() in used_norm:
            return None
        if person and strict:
            parts = cleaned.casefold().split()
            if len(parts) >= 2 and (parts[0] in used_first or parts[-1] in used_family
                                    or parts[-1] in canon_families or parts[0] in canon_singles):
                return None
        if append_role:
            formatted = format_generic_display_name(cleaned, base_name, role)
            return None if formatted.casefold() in used_norm else formatted
        return cleaned

    # Strict pass first (unique first + family names); once a race's pools are spent, unique full names only.
    for strict in ((True, False) if person else (False,)):
        for candidate in _iter_curated_candidates(norm_race, eff_gender, digest):
            accepted = _accept(candidate, strict)
            if accepted is not None:
                return accepted
        for attempt in range(1500 if strict else 10000):
            accepted = _accept(_synthesize_procedural_name(norm_race, eff_gender, seed_key, attempt), strict)
            if accepted is not None:
                return accepted
    fallback = _synthesize_procedural_name(norm_race, eff_gender, seed_key, 10001)
    return format_generic_display_name(fallback, base_name, role) if append_role else fallback


def get_pool_stats() -> dict[str, dict[str, int]]:
    """Return curated component counts and total combinations per race/category."""
    stats: dict[str, dict[str, int]] = {}
    for race, (males, females, surnames) in _PAIRED_HUMANOID_DB.items():
        stats[race] = {"male_first": len(males), "female_first": len(females), "surnames": len(surnames),
                       "curated_combos": (len(males) + len(females)) * len(surnames)}
    for cat, pool in NON_HUMANOID_POOLS.items():
        lefts, rights = _NON_HUMANOID_PARTS[cat]
        stats[cat] = {"curated_direct": len(pool), "part_combos": len(lefts) * len(rights),
                      "curated_combos": len(pool) + len(lefts) * len(rights)}
    return stats
