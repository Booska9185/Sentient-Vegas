"""What an NPC is told when the player talks to them.

Built on facts measured on 2026-11-19 with the local llama.cpp server and gemma-4-12b:

- The server reuses its earlier work only when a request starts with the whole previous
  request unchanged. So the system prompt built here stays fixed for a conversation, and
  whatever changes during it goes into that turn's message (see sentient_core.conversation).
- A first turn costs in proportion to its prompt. The prompt this replaced sent all 46
  rules and every object in the cell to every NPC: about 6,700 tokens.

So only what applies is sent:

- the rules that always apply, the NPC's card, what they remember, and a short brief of the
  scene, read from the canonical observation that both engine adapters produce;
- situation rules (trade, romance, travel, ...) only when this NPC, the scene or the words
  spoken call for them. Rules that become relevant mid-conversation go into that turn's
  message, once;
- changes during the conversation (items, disposition, who is nearby, new events) as short
  updates in the turn message.

Rule wording comes unchanged from the config files the player edits. A fact appears only
when the game sent it: the FOSE plugin reports Karma as reputation and the relationship rank as disposition.
Everything said is still recorded; an exchange repeated word for word (a vanilla topic
clicked twice) reaches the model once, so the NPC doesn't think it is being pestered.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; see npc_mind.py) ---
try:
    from . import npc_mind as _npc_mind
except Exception:  # the engine is optional: without it the prompt is built exactly as before
    _npc_mind = None


def _npc_mind_filter(rules):
    """Core config rules minus the tone rules the standard replaces (player-added rules stay).

    Only while the engine runs (main.py configures it): it is what puts the standard in their place. Before,
    the rules went even when it was off, and the prompt was left with no "spoken words only" rule at all.
    """
    if _npc_mind is None or _npc_mind.mind() is None:
        return rules
    return _npc_mind.filter_core(rules)


def _npc_mind_npc(speaker, observation):
    m = _npc_mind.mind() if _npc_mind else None
    if m is None:
        return None, None
    target = observation.get("target") or {}
    env = observation.get("environment") if isinstance(observation.get("environment"), Mapping) else {}
    npc = _npc_mind.safe(m.resolve, speaker.npc_id, speaker.name, target, _cell(observation), speaker.is_creature, env)
    return (m, npc) if npc is not None else (None, None)


def _npc_mind_shape(out, speaker, observation, memory, action_log):
    m, npc = _npc_mind_npc(speaker, observation)
    if m is None:
        return out
    entries = [str(e) for e in (action_log or {}).get("short_term") or []]
    return _npc_mind.safe(m.shape_prompt, out, npc, memory, entries, _cell(observation), default=out)


def _npc_mind_turn(speaker, observation, turn):
    m, npc = _npc_mind_npc(speaker, observation)
    if m is None or turn.greeting:
        return []
    facts = _npc_mind.safe(m.turn_knowledge, npc, turn.text, default=[]) or []
    return ["### What you know that bears on this (use only what fits; you may be unsure)"] + facts if facts else []
# --- end npc-engine ---

CORE = "core"

# Per-section limits, in characters or entries, so one long record can't crowd out the rest.
LIMITS: Dict[str, int] = {
    "summary_chars": 1600,  # what the NPC remembers about the player
    "chunk_chars": 500,     # each recent memory
    "chunks": 3,
    "permanent_chars": 220, # each unforgettable permanent memory bullet
    "permanent": 12,
    "event_chars": 300,     # each recent event
    "events": 6,
    "deeds_chars": 1000,    # what people say the player has done
    "journal_chars": 300,   # each quest journal entry
    "journal": 5,
    "people": 6,            # people within earshot
    "dead": 4,
    "gear": 8,
    "carried": 10,          # the NPC's own items, outside trade
    "items": 40,            # each inventory list during trade
}

HEARING_RANGE_UNITS = 1500.0  # the earshot the adapters derive when the engine reports none
CLOSE_UNITS = 400.0

OPENING = (
    "You play one character in the Mojave Wasteland of Fallout: New Vegas, speaking aloud with the player. "
    "These rules apply to everything you say. Who you are, what you remember and where you are follow them."
)
CREATURE_OPENING = (
    "You play one creature in the Mojave Wasteland of Fallout: New Vegas, reacting aloud to the player. "
    "These rules apply to everything you do and say. Who you are and where you are follow them."
)
TURN_GUIDELINE = (
    "Respond to the player's latest turn in your own voice, using relevant scene facts, lore, and memories you could know. "
    "If you're unsure about a fact, say so in character. Move the conversation forward without recapping earlier lines. "
    "Follow the spoken reply format and the action tag rules below."
)
DEFAULT_NPC_BASE = (
    "You are the NPC {display_name} in the Mojave Wasteland of Fallout: New Vegas. Speak to the player directly."
)
DEFAULT_CREATURE_BASE = (
    "You are the creature/monster {display_name} in the Mojave Wasteland of Fallout: New Vegas. "
    "Speak to the player in real English sentences about what you want and what is happening around you."
)

GROUP_TITLES: Dict[str, str] = {
    "greeting": "Greeting the player",
    "memory": "Your history with the player",
    "address": "Wasteland forms of address",
    "trade": "Trade, gifts and items",
    "romance": "Romance and flirting",
    "travel": "Travel",
    "factions": "Factions of the Mojave Wasteland",
    "religion": "Faith and belief",
    "blight": "Dust, weather and radiation",
    "crime": "Crime, violence and the law",
    "creatures": "Creatures",
    "alchemy": "Chems and medicine",
}

# Situation rules, matched on how a rule's label starts (the text before its first colon).
# A rule matched by none of these goes to every conversation, so a rule added to the config
# is never dropped.
LABEL_GROUPS: Tuple[Tuple[str, str], ...] = (
    ("MID-CONVERSATION RESUME", "greeting"),
    ("RELATIONSHIP & TRANSACTION CONSISTENCY", "memory"),
    ("WASTELAND FORMS OF ADDRESS", "address"),
    ("CAPS & BARTER", "trade"),
    ("GIVING & REQUESTING ITEMS", "trade"),
    ("ITEM TRANSACTION", "trade"),
    ("RECEPTIVE TRADING", "trade"),
    ("MUTUAL CONSENT", "trade"),
    ("QUEST ITEM", "trade"),
    ("HUMAN LIMITS", "trade"),
    ("TAG MUTUAL EXCLUSIVITY", "trade"),
    ("MANDATORY ITEM TRANSFER", "trade"),
    ("SOCIAL & ROMANTIC", "romance"),
    ("TRAVEL MOTIVATIONS", "travel"),
    ("CARAVAN & TRAVEL", "travel"),
    ("FACTION TENSIONS", "factions"),
    ("FACTION RANK", "factions"),
    ("FAITH & BELIEF", "religion"),
    ("EXISTENTIAL DREAD", "blight"),
    ("THE DUST AND THE SKY", "blight"),
    ("RADIATION & SHADOWS", "blight"),
    ("GRITTY REALITY", "crime"),
    ("LAW ENFORCEMENT", "crime"),
    ("REALISTIC MONSTER", "creatures"),
    ("CHEMS & MEDICINE", "alchemy"),
)

# The item-tag rules the game's item exchange relies on that the config rules don't state.
ITEM_TAG_RULES: Tuple[str, ...] = (
    "- TAG MUTUAL EXCLUSIVITY: You are STRICTLY FORBIDDEN from using both '[REQUEST_ITEM: ...]' and "
    "'[GIVE_ITEM: ...]' in the exact same response! If you are requesting an item, ONLY output "
    "'[REQUEST_ITEM: ...]'. Do NOT attach '[GIVE_ITEM: ...]' until the next turn after the item is handed over.",
    "- MANDATORY ITEM TRANSFER EXECUTION (MULTIPLE ITEMS ALLOWED): If you claim or state in your dialogue that "
    "you are giving/handing items or caps to the player (e.g. 'Here, take this Stimpak and 5 caps...'), you "
    "MUST append '[GIVE_ITEM: item_id, count]' for EACH item given at the very end of your response (e.g. "
    "'[GIVE_ITEM: Stimpak, 1] [GIVE_ITEM: Caps001, 5]'). Without this tag, the engine cannot give the item.",
)


SERVICE_TAG_RULES: Tuple[str, ...] = (
    "- SERVICE TAGS (OPTIONAL, only what your station allows): [HEAL] when you, a doctor or medic, actually patch up the player's wounds; [TRAIN: skill name] when you, an expert in that skill, teach them one lesson after they paid; [FAME] rarely, when the player did something your people will praise them for; [INFAMY] rarely, when the player truly wronged your people. The game checks every tag; one you cannot honestly perform simply does nothing.",
)


def _words(pattern: str) -> "re.Pattern[str]":
    return re.compile(rf"\b(?:{pattern})\b", re.IGNORECASE)


_PLACES = (
    r"megaton|rivet city|tenpenny\w*|underworld|citadel|pentagon|paradise falls|canterbury\w*|arefu|"
    r"big town|little lamplight|minefield|springvale|grayditch|girdershade|evergreen mills|oasis|"
    r"vault \d+|galaxy news|gnr|the mall|georgetown|anacostia|dupont|the pitt|point lookout|anchorage|"
    r"adams air force|raven rock|jefferson memorial|lincoln memorial|washington monument"
)

# Words in the conversation that make a situation group relevant.
GROUP_WORDS: Dict[str, "re.Pattern[str]"] = {
    "trade": _words(
        r"gold|caps?|bottle caps?|coins?|money|pay|pays|paid|paying|payment|price[sd]?|costs?|"
        r"buy\w*|bought|sell\w*|sold|trade[sd]?|trading|barter\w*|merchants?|offer\w*|gifts?|brib\w*|"
        r"rewards?|give[sn]?|gave|giving|take (?:this|these|it|them)|hand\w* (?:it |them |this )?over|"
        r"here you go|accept\w*|declin\w*|refus\w*"
    ),
    "romance": _words(
        r"love[sdr]?|lovely|loving|kiss\w*|marr\w*|wedding|beautiful|pretty|handsome|cute|gorgeous|darling|"
        r"sweetheart|romanc\w*|romantic\w*|flirt\w*|desire\w*|attract\w*|embrac\w*|hug\w*|wife|husband|"
        r"courtship|court me|seduc\w*"
    ),
    "travel": _words(
        r"travel\w*|journey\w*|roads?|routes?|highways?|caravans?|metro|tunnels?|vertibird\w*|"
        r"maps?|directions?|how (?:do|can) i get|way to|" + _PLACES
    ),
    "factions": _words(
        r"brotherhood|paladins?|elder|lyons|outcasts?|enclave|eden|autumn|talon|regulators?|slavers?|"
        r"raiders?|children of atom|ranks?|promot\w*|join\w*|members?|factions?|sheriff|mayor|tenpenny"
    ),
    "religion": _words(
        r"atom|children of atom|cromwell|god|gods|pray\w*|faith\w*|bless\w*|church\w*|holy|divine|"
        r"heaven|hell|preach\w*|sermon\w*|soul\w*|codex"
    ),
    "blight": _words(
        r"radiation|rads?|irradiated|glow\w*|fallout|bombs?|nuke\w*|war|great war|dust\w*|storms?|"
        r"acid rain|weather|rain\w*|heat|sick\w*|diseas\w*|water|purif\w*|ruins?"
    ),
    "crime": _words(
        r"steal\w*|stole\w*|theft|thief|thieves|thieving|rob|robs|robbed|robber\w*|murder\w*|kill\w*|"
        r"assassin\w*|smuggl\w*|chems?|jet|psycho|contraband|bount(?:y|ies)|karma|guards?|crimes?|criminals?|"
        r"jail\w*|prison\w*|laws?|blood\w*|dead|death|corpses?|bod(?:y|ies)|fight\w*|"
        r"attack\w*|threat\w*|slaves?|slaver\w*|collars?"
    ),
    "creatures": _words(
        r"creatures?|monsters?|beasts?|animals?|hunt\w*|wasteland|caves?|radscorpions?|mole ?rats?|"
        r"mirelurks?|deathclaws?|yao guai|ghouls?|ferals?|super ?mutants?|muties?|ants?|bloatfl(?:y|ies)|"
        r"radroach\w*|dogs?|brahmin|robots?|protectrons?|centaurs?|behemoths?|cazadors?|geckos?|nightstalkers?|"
        r"bighorners?|coyotes?|lakelurks?|securitrons?|nightkin|spore carriers?|ghost people|marked men"
    ),
    "alchemy": _words(
        r"chems?|stimpaks?|radaway|rad-x|med-x|jet|psycho|mentats|buffout|ultrajet|drugs?|addict\w*|"
        r"medicine|medic\w*|doctor|heal\w*|cures?|remed(?:y|ies)|poisons?|surgery"
    ),
}

# What the speaker's class or factions make relevant from the first word.
CLASS_GROUPS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("trader", "merchant", "entrepreneur", "vendor", "shopkeeper", "bartender", "barkeep", "mechanic",
      "scavenger", "caravan"), "trade"),
    (("caravan", "trader", "guide"), "travel"),
    (("preacher", "confessor", "priest", "atom"), "religion"),
    (("guard", "sheriff", "security", "regulator", "soldier", "trooper", "ranger", "legionary", "securitron"), "crime"),
    (("doctor", "medic", "scientist", "chemist"), "alchemy"),
)
FACTION_GROUPS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("atom", "church"), "religion"),
    (("talon", "raider", "slaver", "paradise falls", "fiend", "powder ganger", "great khan", "omerta", "legion"), "crime"),
    (("brotherhood", "outcast", "enclave"), "factions"),
)
ASH_PLACES = (
    "glow", "radiation", "crater", "dc ruins", "downtown", "the mall", "vault 87", "irradiated",
    "point lookout", "the pitt", "olney", "dunwich",
    "black mountain", "vault 34", "camp searchlight", "the divide", "sierra madre",
)

# Outdoor sensory grounding by region, matched on the cell name.
AMBIENCE: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("goodsprings",),
     "Goodsprings: dry hills and Joshua trees, a creaking windmill, the Prospector Saloon's porch, and dust on every road."),
    (("primm", "bison steve"),
     "Primm: a dead roller coaster over a sun-bleached casino town, NCR troopers on edge, and convicts somewhere out in the scrub."),
    (("novac", "dino dee-lite"),
     "Novac: a quiet motel town under a giant green dinosaur, heat shimmer on the highway and a sniper's rifle on the roof."),
    (("freeside", "atomic wrangler", "old mormon fort", "westside", "north vegas"),
     "Freeside: crumbling casinos, junkies and thugs, the King's men on the corner and the Strip's walls looming overhead."),
    (("the strip", "lucky 38", "gomorrah", "tops", "ultra-luxe", "vault 21"),
     "The Strip: neon over clean streets, Securitrons rolling past, slot machines chiming and money changing hands."),
    (("hoover dam", "camp mccarran", "mccarran", "boulder city", "camp golf", "camp forlorn hope", "mojave outpost", "searchlight"),
     "NCR front: sandbags and barbed wire, troopers sweating in the sun, radio chatter about the Legion and short rations."),
    (("the fort", "cottonwood cove", "nipton", "legion"),
     "Legion ground: red banners, crucifixes on the road, disciplined legionaries and the hush of a frightened camp."),
    (("jacobstown", "red rock", "black mountain"),
     "High desert: cold pine air, red stone canyon walls, and wary eyes watching from the ridges."),
    (("sierra madre", "villa", "puesta del sol", "salida del sol"),
     "The Sierra Madre: poisonous red Cloud drifting through a dead Spanish-style resort and the hum of hidden speakers."),
    (("zion",),
     "Zion Canyon: running water between towering red cliffs, tribal paint, and the echo of distant war drums."),
    (("big mt", "higgs", "think tank"),
     "Big MT: a crater full of humming pre-war labs, crackling force fields and the faint chatter of robots."),
    (("the divide", "hopeville", "lonesome road"),
     "The Divide: shattered highways and nuked ruins, howling storms of dust and the drone of marked men."),
    (("megaton",),
     "Megaton: clanking scrap-metal walls, the hum of the bomb's crater, smell of rust, cooking brahmin and leaking water pipes."),
    (("rivet city", "potomac", "anacostia", "jefferson"),
     "Potomac waterfront: brackish river wind, gulls and mirelurk shells on the mud, creak of the beached carrier's hull."),
    (("tenpenny",),
     "Tenpenny Tower: polished brass and clean carpet against a dusty wasteland horizon, a guarded gate and haughty murmurs."),
    (("underworld", "museum", "the mall", "georgetown", "dupont", "downtown", "galaxy news"),
     "DC ruins: collapsed concrete, burned-out cars, super mutant war cries echoing between shattered buildings, choking dust."),
    (("the pitt", "pittsburgh"),
     "The Pitt: toxic yellow haze, molten steel glow, clanging mills, slave chatter and raider threats."),
    (("point lookout",),
     "Point Lookout: muggy swamp air, mosquitoes, rotting boardwalks, salt marsh stink and fog off the ocean."),
)

# Player renown by reputation; used only when the game reports reputation.
RENOWN: Tuple[Tuple[Optional[int], str], ...] = (
    (5, "UNREMARKABLE STRANGER (Reputation < 5). The player is an unfamiliar wanderer in town. Treat them with "
        "natural resident curiosity—ranging from casual greeting, asking what brings them to town, or commenting "
        "on the roads. At neutral or warm disposition (50+), be welcoming, hospitable, and conversational; only "
        "show coldness if disposition is low (<50)."),
    (15, "LOCAL WANDERER (Reputation 5-14). The player has begun making a minor name for themselves in local "
         "settlements. Acknowledge them with mild familiarity if relevant to your area or faction."),
    (30, "RESPECTED HERO (Reputation 15-29). The player is well-known across the Mojave Wasteland for significant deeds. "
         "Treat them with genuine respect, healthy professional caution, or faction pride."),
    (None, "LIVING LEGEND (Reputation 30+). The player is a legend Mr. New Vegas talks about on Radio New Vegas. "
           "Speak with awe, deep deference, or profound historical weight."),
)

_RACE_WORDS: Dict[str, Tuple[str, ...]] = {
    "caucasian": ("caucasian", "caucasianold", "caucasianchild"),
    "africanamerican": ("african american", "africanamerican", "africanamericanold", "africanamericanchild"),
    "asian": ("asian", "asianold", "asianchild"),
    "hispanic": ("hispanic", "hispanicold", "hispanicchild"),
    "ghoul": ("ghoul", "ghouls"),
    "supermutant": ("super mutant", "supermutant", "super mutants"),
}
_ITEM_NAME_STOPWORDS = {"common", "cheap", "expensive", "extravagant", "exquisite", "quality", "with", "from"}


@dataclass(frozen=True)
class Speaker:
    """The NPC or creature the player is talking to."""

    npc_id: str
    name: str
    is_creature: bool = False
    personality: Tuple[str, str] = ("", "")  # demeanor and voice; motivations and goals
    canon: Optional[Mapping[str, Any]] = None  # canonical residence and lore, when known


@dataclass(frozen=True)
class Turn:
    """What this turn's situation rules are chosen from."""

    text: str = ""  # the player's words, or the game's notice for this turn
    greeting: bool = False
    recent: Tuple[str, ...] = ()  # the lines just before it in this conversation


@dataclass
class DialogueContext:
    """A conversation's fixed system prompt, plus what has been told so far."""

    system_prompt: str
    groups: Set[str]
    facts: Dict[str, Any]


# --------------------------------------------------------------------------- rules


def rule_group(rule: str) -> str:
    """The situation group of a config rule, or CORE for rules that always apply."""
    head, sep, _ = str(rule).lstrip("-• ").partition(":")
    label = head.strip().upper() if sep else ""
    for prefix, group in LABEL_GROUPS:
        if label.startswith(prefix):
            return group
    return CORE


def _labelled(label: str, text: Any) -> str:
    text = str(text or "").strip()
    return f"- {label}: {text}" if text else ""


def rule_library(configs: Mapping[str, Any]) -> Dict[str, List[str]]:
    """Every NPC rule from the config files, by group, in config order, each once."""
    npc_cfg = configs.get("npc") or {}
    campaign = configs.get("rules") or {}
    library: Dict[str, List[str]] = {}

    def add(group: str, line: Any) -> None:
        line = str(line or "").strip()
        if line and line not in library.setdefault(group, []):
            library[group].append(line)

    add(CORE, _labelled("Dialogue & Tone", npc_cfg.get("dialogue_guidelines")))
    add(CORE, _labelled("General Formatting", campaign.get("strict_formatting")))
    for rule in (npc_cfg.get("system_templates") or {}).get("npc_constraints") or []:
        add(rule_group(rule), rule)
    for direction in (configs.get("mod") or {}).get("custom_directions") or []:
        add("romance" if GROUP_WORDS["romance"].search(str(direction)) else CORE, direction)
    add("romance", _labelled("Relationship Guidelines", npc_cfg.get("romance_guidelines")))
    for rule in ITEM_TAG_RULES:
        add("trade", rule)
    if CORE in library:  # npc-engine: the standard replaces the overlapping tone rules
        library[CORE] = _npc_mind_filter(library[CORE])
    return library


def _creature_rules(configs: Mapping[str, Any]) -> List[str]:
    creature = configs.get("creature") or {}
    lines = [
        _labelled("Dialogue Guidelines", creature.get("dialogue_guidelines")),
        _labelled("Behavior Rules", creature.get("creature_behaviors")),
        _labelled("Humor", (configs.get("rules") or {}).get("humor_profile")),
    ]
    lines += [str(rule).strip() for rule in (creature.get("system_templates") or {}).get("creature_constraints") or []]
    for direction in (configs.get("mod") or {}).get("custom_directions") or []:
        if not GROUP_WORDS["romance"].search(str(direction)):
            lines.append(str(direction).strip())
    return [line for line in lines if line]


def _races_in(text: str) -> Set[str]:
    lowered = str(text).lower().replace("_", " ")
    return {
        race for race, words in _RACE_WORDS.items()
        if any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in words)
    }


def race_key(race: Any) -> Optional[str]:
    found = _races_in(str(race or ""))
    return next(iter(found)) if len(found) == 1 else None


def race_speech(guidelines: Any, race: Any) -> str:
    """The part of the pronunciation guidelines about this race. All of it when the text is not
    written race by race; nothing when it says nothing about this race."""
    text = str(guidelines or "").strip()
    key = race_key(race)
    pieces: List[str] = []
    shared: List[str] = []  # parts naming no race (Fallout backgrounds: Brotherhood, raiders, settlers) apply to all
    by_race = False
    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
        parts = sentence.split(";") if len(_races_in(sentence)) > 1 else [sentence]
        for part in parts:
            part = part.strip()
            head, sep, tail = part.partition(":")
            if sep and not _races_in(head) and _races_in(tail):
                part = tail.strip()
            races = _races_in(part)
            if not races:
                if part:
                    shared.append(part if part.endswith((".", "!", "?")) else part + ".")
                continue
            by_race = True
            if key in races:
                pieces.append(part if part.endswith((".", "!", "?")) else part + ".")
    return " ".join(pieces + shared) if by_race else text


# --------------------------------------------------------------------------- reading the observation


def _key(value: Any) -> str:
    return str(value or "").strip().lower()


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip() + "..."


def _cell(observation: Mapping[str, Any]) -> str:
    location = observation.get("location") or {}
    player = observation.get("player") or {}
    return str(location.get("cell") or player.get("cell") or "").strip()


def _items(raw: Any) -> List[Mapping[str, Any]]:
    return [item for item in raw or [] if isinstance(item, Mapping)]


def _item_counts(raw: Any) -> Dict[str, Tuple[str, int, str]]:
    counts: Dict[str, Tuple[str, int, str]] = {}
    for item in _items(raw):
        item_id = str(item.get("id") or item.get("name") or "").strip()
        if not item_id:
            continue
        previous = counts.get(item_id.lower())
        count = _int(item.get("count"))
        count = 1 if count is None else count
        counts[item_id.lower()] = (
            str(item.get("name") or item_id),
            (previous[1] if previous else 0) + count,
            item_id,
        )
    return counts


def _item_lines(raw: Any) -> List[str]:
    entries = list(_item_counts(raw).values())
    lines = [f"- {name} x{count} (ID: {item_id})" for name, count, item_id in entries[: LIMITS["items"]]]
    if len(entries) > LIMITS["items"]:
        lines.append(f"- ...and {len(entries) - LIMITS['items']} more")
    return lines or ["- Empty"]


_PRIVATE_FACTION = re.compile(
    r"mesmetron|can be mezz|crime tracking|tracking faction",
    re.IGNORECASE,
)


def _public_faction(name: Any) -> str:
    """Drop internal faction labels the engine uses for tracking, not identity."""
    text = " ".join(str(name or "").split())
    if not text or text.lower() == "none":
        return ""
    if _PRIVATE_FACTION.search(text):
        return ""
    return text


def _faction_names(raw: Any, *, with_rank: bool = False) -> List[str]:
    names = []
    for faction in raw or []:
        if not isinstance(faction, Mapping) or not faction.get("name"):
            continue
        shown = _public_faction(faction.get("name"))
        if not shown:
            continue
        rank = faction.get("rank_name")
        names.append(f"{shown} ({rank})" if with_rank and rank else shown)
    return names


def _people(observation: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """NPCs, creatures and bodies near the speaker, nearest first, without the speaker or the player."""
    target = observation.get("target") or {}
    player = observation.get("player") or {}
    skip = {_key(target.get("id")), _key(target.get("name")), _key(player.get("id")), _key(player.get("name")), "player", ""}
    seen: Set[str] = set()
    people: List[Dict[str, Any]] = []
    for entity in observation.get("nearby_entities") or []:
        if not isinstance(entity, Mapping):
            continue
        dead = entity.get("alive") is False
        if entity.get("kind") not in ("npc", "creature") and not dead:
            continue
        name = str(entity.get("name") or entity.get("id") or "").strip()
        identity = _key(entity.get("id")) or _key(name)
        if _key(name) in skip or identity in skip or identity in seen:
            continue
        seen.add(identity)
        distance = _float(entity.get("distance"))
        hearing = entity.get("hearing") if isinstance(entity.get("hearing"), Mapping) else {}
        earshot = hearing.get("possible")
        if earshot is None:
            earshot = distance is not None and distance <= HEARING_RANGE_UNITS
        people.append({
            "name": name,
            "kind": entity.get("kind"),
            "dead": dead,
            "distance": distance,
            "earshot": bool(earshot),
        })
    people.sort(key=lambda person: (person["distance"] is None, person["distance"] or 0.0))
    return people


def disposition_label(value: int) -> str:
    if value <= 20:
        return "Hostile / Despises you"
    if value < 50:
        return "Guarded / Cautious"
    if value <= 74:
        return "Friendly / Warm & Receptive"
    if value <= 89:
        return "Very Warm / Fond & Highly Helpful"
    return "Adoring / Deeply Affectionate & Devoted"


def _a(words: str) -> str:
    return ("an " if words[:1].lower() in "aeiou" else "a ") + words


def _identity(entity: Mapping[str, Any]) -> str:
    race = str(entity.get("race") or "").strip()
    if race.islower():  # some sources send the record ID in lowercase, e.g. "ghoul"
        race = race.title()
    words = " ".join([str(entity.get("gender") or "").strip(), race, str(entity.get("class") or "").strip()]).split()
    if not words:
        return ""
    level = _int(entity.get("level"))
    return _a(" ".join(words)) + (f", level {level}" if level else "")


# --------------------------------------------------------------------------- choosing situation rules


def _mentions_an_item(text: str, *inventories: Any) -> bool:
    spoken = set(re.findall(r"[a-z']{4,}", text.lower()))
    for inventory in inventories:
        for item in _items(inventory):
            words = set(re.findall(r"[a-z']{4,}", str(item.get("name") or "").lower())) - _ITEM_NAME_STOPWORDS
            if words & spoken:
                return True
    return False


def _has_history(memory: Mapping[str, Any]) -> bool:
    return bool(memory.get("long_term_summary") or memory.get("intermediate_chunks") or memory.get("permanent_entries"))


def situation_groups(
    speaker: Speaker,
    observation: Mapping[str, Any],
    memory: Mapping[str, Any],
    turn: Turn,
) -> Set[str]:
    """The situation rule groups this NPC, this scene and these words call for."""
    if speaker.is_creature:
        return set()
    target = observation.get("target") or {}
    player = observation.get("player") or {}
    groups: Set[str] = set()

    spoken = " ".join([turn.text, *turn.recent])
    groups.update(group for group, words in GROUP_WORDS.items() if words.search(spoken))
    if _mentions_an_item(spoken, player.get("inventory"), target.get("inventory")):
        groups.add("trade")

    job = _key(target.get("class"))
    for words, group in CLASS_GROUPS:
        if any(word in job for word in words):
            groups.add(group)
    factions = " ".join(_faction_names(target.get("factions"))).lower()
    if factions:
        groups.add("factions")
        for words, group in FACTION_GROUPS:
            if any(word in factions for word in words):
                groups.add(group)
    if race_key(target.get("race")) in ("ghoul", "supermutant") or factions:
        groups.add("address")

    weather = _key((observation.get("environment") or {}).get("weather"))
    if any(place in _cell(observation).lower() for place in ASH_PLACES) or "dust" in weather or "rad" in weather or "storm" in weather:
        groups.add("blight")
    if (_int(player.get("bounty")) or 0) > 0:
        groups.add("crime")
    people = _people(observation)
    if any(person["dead"] for person in people):
        groups.add("crime")
    if any(person["kind"] == "creature" and person["earshot"] and not person["dead"] for person in people):
        groups.add("creatures")

    history = _has_history(memory)
    if history or turn.recent:
        groups.add("memory")
    if turn.greeting:
        groups.add("greeting")
    remembered = " ".join([str(memory.get("long_term_summary") or ""), *map(str, memory.get("intermediate_chunks") or [])])
    disposition = _int(target.get("disposition"))
    if GROUP_WORDS["romance"].search(remembered) or (
        _key(target.get("gender")) == "female" and history and (disposition is None or disposition >= 50)
    ):
        groups.add("romance")
    return groups


def _rule_blocks(library: Mapping[str, List[str]], groups: Iterable[str]) -> List[str]:
    wanted = set(groups)
    lines: List[str] = []
    for group, title in GROUP_TITLES.items():
        if group in wanted and library.get(group):
            lines += [f"### {title}"] + list(library[group])
    return lines


def _inventory_blocks(observation: Mapping[str, Any]) -> List[str]:
    player = observation.get("player") or {}
    target = observation.get("target") or {}
    lines: List[str] = []
    if player.get("inventory") is not None:
        lines += ["### Player Inventory"] + _item_lines(player.get("inventory"))
    if target.get("inventory") is not None:
        lines += ["### Target Inventory"] + _item_lines(target.get("inventory"))
    return lines


# --------------------------------------------------------------------------- the prompt sections


def _card(speaker: Speaker, target: Mapping[str, Any], configs: Mapping[str, Any], trade: bool) -> List[str]:
    if speaker.is_creature:
        base = ((configs.get("creature") or {}).get("system_templates") or {}).get("creature_base") or DEFAULT_CREATURE_BASE
    else:
        base = ((configs.get("npc") or {}).get("system_templates") or {}).get("npc_base") or DEFAULT_NPC_BASE
    lines = [str(base).replace("{display_name}", speaker.name)]
    identity = _identity(target)
    if identity:
        lines.append(f"- You are {identity}.")
    factions = _faction_names(target.get("factions"), with_rank=True)
    if factions:
        lines.append("- Your faction: " + ", ".join(factions) + ".")
    disposition = _int(target.get("disposition"))
    if disposition is not None:
        lines.append(f"- Your disposition toward the player: {disposition} ({disposition_label(disposition)}).")
    if not speaker.is_creature:
        speech = race_speech((configs.get("npc") or {}).get("accent_guidelines"), target.get("race"))
        if speech:
            lines.append(f"- Pronunciation & Dialects: {speech}")

    canon = speaker.canon or {}
    if canon:
        lines.append("CANONICAL RESIDENCE & LORE (GROUND TRUTH - YOU MUST OBEY THIS):")
        if canon.get("home_details"):
            lines.append(f"- {canon['home_details']}")
        if canon.get("residence"):
            lines.append(f"- Permanent Residence: {canon['residence']}")
        if canon.get("implicit_home_rule"):
            lines.append(f"- Natural Spatial Speech: {canon['implicit_home_rule']}")
        if canon.get("neighborhood_matrix"):
            lines.append(f"- Local Social Matrix & Neighborhood Dynamics: {canon['neighborhood_matrix']}")
        if canon.get("material_desires"):
            lines.append(f"- Material Desires & Everyday Needs: {canon['material_desires']}")
        if canon.get("canon_facts"):
            lines.append(f"- Personal Canon & Vanilla Lore: {canon['canon_facts']}")
        if canon.get("cell") and canon.get("residence"):
            lines.append(
                f"- As an established resident of {canon['cell']}, recognize your home ({canon['residence']}) "
                "and town naturally. NEVER deny owning your home or living here!"
            )

    demeanor, goals = (str(part or "").strip() for part in speaker.personality)
    if demeanor or goals:
        lines.append("YOUR UNIQUE STICKY CHARACTER SHEET (You MUST play according to this profile):")
        if demeanor:
            lines.append(f"- Demeanor & Voice: {demeanor}")
        if goals:
            lines.append(f"- Motivations & Long-term Goals: {goals}")

    if not trade:
        carried = [name for name, _, _ in _item_counts(target.get("inventory")).values()][: LIMITS["carried"]]
        if carried:
            lines.append("- You carry: " + ", ".join(carried) + ".")
    return lines


def _memory_lines(memory: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    permanent = [str(entry).strip() for entry in memory.get("permanent_entries") or [] if str(entry).strip()]
    if permanent:
        lines.append("### Permanent memories (unforgettable facts)")
        lines += [f"- {_clip(entry, LIMITS['permanent_chars'])}" for entry in permanent[-LIMITS["permanent"]:]]
    summary = str(memory.get("long_term_summary") or "").strip()
    if summary:
        lines += ["### What you remember about the player", _clip(summary, LIMITS["summary_chars"])]
    chunks = [str(chunk).strip() for chunk in memory.get("intermediate_chunks") or [] if str(chunk).strip()]
    if chunks:
        lines.append("### Recent events with the player")
        lines += [f"- {_clip(chunk, LIMITS['chunk_chars'])}" for chunk in chunks[-LIMITS["chunks"]:]]
    return lines


def _renown(reputation: Optional[int]) -> str:
    for ceiling, text in RENOWN:
        if ceiling is None or reputation < ceiling:
            return text
    return ""


def _scene(observation: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    cell = _cell(observation)
    if cell:
        ambience = "" if "," in cell else next(
            (text for places, text in AMBIENCE if any(place in cell.lower() for place in places)), ""
        )
        lines.append(f"- Location: {cell}." + (f" {ambience}" if ambience else ""))

    env_info = observation.get("environment") if isinstance(observation.get("environment"), Mapping) else {}
    game_time = str(env_info.get("game_time") or "").strip()
    weather = str(env_info.get("weather") or "").strip()
    tw_bits = []
    if game_time and game_time.lower() != "unknown":
        tw_bits.append(game_time)
    if weather and weather.lower() != "unknown":
        tw_bits.append(weather)
    if tw_bits:
        lines.append("- Time & weather: " + ", ".join(tw_bits) + ".")

    player = observation.get("player") or {}
    name = str(player.get("name") or "").strip()
    identity = _identity(player)
    if name or identity:
        line = "- The player: " + ", ".join(part for part in (name, identity) if part) + "."
        gear = [str(item.get("name") or item.get("id")) for item in _items(player.get("equipment"))][: LIMITS["gear"]]
        if gear:
            line += " Wearing: " + ", ".join(gear) + "."
        if player.get("is_sneaking") is True:
            line += " Currently sneaking."
        lines.append(line)
    factions = _faction_names(player.get("factions"), with_rank=True)
    if factions:
        lines.append("- The player belongs to: " + ", ".join(factions) + ".")
    bounty = _int(player.get("bounty"))
    if bounty:
        lines.append(f"- The player has a bounty of {bounty} caps.")
    reputation = _int(player.get("reputation"))
    if reputation is not None:
        lines.append(f"- Player renown: {_renown(reputation)}")

    if observation.get("nearby_entities"):
        people = _people(observation)
        within = [person for person in people if person["earshot"] and not person["dead"]][: LIMITS["people"]]
        if within:
            described = []
            for person in within:
                notes = ["creature"] if person["kind"] == "creature" else []
                if person["distance"] is not None and person["distance"] <= CLOSE_UNITS:
                    notes.append("close by")
                described.append(person["name"] + (f" ({', '.join(notes)})" if notes else ""))
            lines.append("- Within earshot: " + ", ".join(described) + ".")
        else:
            lines.append("- Nobody else is within earshot.")
        dead = [person["name"] for person in people if person["dead"]][: LIMITS["dead"]]
        if dead:
            lines.append("- Dead bodies here: " + ", ".join(dead) + ".")
    return lines


def _unique(entries: Iterable[str]) -> List[str]:
    """Entries in order, each once, keeping its latest position."""
    entries = [entry for entry in entries if entry]
    seen: Set[str] = set()
    kept: List[str] = []
    for entry in reversed(entries):
        if entry not in seen:
            seen.add(entry)
            kept.append(entry)
    return list(reversed(kept))


_CONVERSATION_MARKERS = ("spoke with", "handed over", "refused to give", "declined", " gave ")


def _recent_events(action_log: Mapping[str, Any], speaker_name: str) -> List[str]:
    """The latest action-log events, each once, without the records of this NPC's own
    conversation, which the NPC already has in its history."""
    name = _key(speaker_name)

    def own_conversation(entry: str) -> bool:
        lowered = entry.lower()
        return bool(name) and name in lowered and any(marker in lowered for marker in _CONVERSATION_MARKERS)

    entries = (str(entry).strip() for entry in action_log.get("short_term") or [])
    return [entry for entry in _unique(entries) if not own_conversation(entry)][-LIMITS["events"]:]


def _happenings(action_log: Mapping[str, Any], quest_log: Mapping[str, Any], speaker_name: str) -> List[str]:
    lines: List[str] = []
    events = _recent_events(action_log, speaker_name)
    if events:
        lines.append("### Recent events here (background, mention only if it fits)")
        lines += [f"- {_clip(event, LIMITS['event_chars'])}" for event in events]
    deeds = str(action_log.get("long_term_summary") or "").strip()
    if deeds:
        lines += ["### What people say the player has done (rumors, background)", _clip(deeds, LIMITS["deeds_chars"])]
    journal = [str(chunk).strip() for chunk in quest_log.get("intermediate_chunks") or []]
    journal += [entry[8:].strip() for entry in quest_log.get("short_term") or [] if isinstance(entry, str) and entry.startswith("Journal:")]
    journal = _unique(journal)[-LIMITS["journal"]:]
    if journal:
        lines.append("### The player's quest journal (background only; do not steer the talk to it)")
        lines += [f"- {_clip(entry, LIMITS['journal_chars'])}" for entry in journal]
    return lines


# --------------------------------------------------------------------------- conversation


def _facts(observation: Mapping[str, Any], action_log: Mapping[str, Any], speaker_name: str) -> Dict[str, Any]:
    player = observation.get("player") or {}
    target = observation.get("target") or {}
    people = _people(observation)
    return {
        "player_items": _item_counts(player.get("inventory")),
        "npc_items": _item_counts(target.get("inventory")),
        "disposition": _int(target.get("disposition")),
        "bounty": _int(player.get("bounty")),
        "earshot": sorted(person["name"] for person in people if person["earshot"] and not person["dead"]),
        "dead": sorted(person["name"] for person in people if person["dead"]),
        "events": _recent_events(action_log, speaker_name),
    }


def _item_changes(owner: str, before: Mapping[str, Tuple[str, int, str]], after: Mapping[str, Tuple[str, int, str]]) -> List[str]:
    gained, lost = [], []
    for key in sorted(set(before) | set(after)):
        old = before.get(key, ("", 0, key))
        new = after.get(key, ("", 0, key))
        change = new[1] - old[1]
        name, item_id = new[0] or old[0], new[2] or old[2]
        if change > 0:
            gained.append(f"{name} x{change} (ID: {item_id})")
        elif change < 0:
            lost.append(f"{name} x{-change} (ID: {item_id})")
    lines = []
    if gained:
        lines.append(f"- {owner} gained: " + ", ".join(gained) + ".")
    if lost:
        lines.append(f"- {owner} lost: " + ", ".join(lost) + ".")
    return lines


def _changes(before: Mapping[str, Any], after: Mapping[str, Any], *, items: bool) -> List[str]:
    lines: List[str] = []
    if items:
        lines += _item_changes("The player", before["player_items"], after["player_items"])
        lines += _item_changes("You", before["npc_items"], after["npc_items"])
    if after["disposition"] is not None and after["disposition"] != before["disposition"]:
        lines.append(f"- Your disposition toward the player is now {after['disposition']} ({disposition_label(after['disposition'])}).")
    if after["bounty"] is not None and after["bounty"] != before["bounty"]:
        lines.append(f"- The player's bounty is now {after['bounty']} caps.")
    arrived = [name for name in after["earshot"] if name not in before["earshot"]]
    left = [name for name in before["earshot"] if name not in after["earshot"]]
    died = [name for name in after["dead"] if name not in before["dead"]]
    if arrived:
        lines.append("- Now within earshot: " + ", ".join(arrived) + ".")
    if left:
        lines.append("- No longer within earshot: " + ", ".join(left) + ".")
    if died:
        lines.append("- Now dead: " + ", ".join(died) + ".")
    lines += [f"- Just happened: {_clip(event, LIMITS['event_chars'])}" for event in after["events"] if event not in before["events"]]
    return ["### What changed since you last spoke"] + lines if lines else []


def start_context(
    speaker: Speaker,
    observation: Mapping[str, Any],
    memory: Mapping[str, Any],
    action_log: Mapping[str, Any],
    quest_log: Mapping[str, Any],
    configs: Mapping[str, Any],
    turn: Turn,
    custom_prompt: str = "",
    dm_direction: str = "",
) -> DialogueContext:
    """The fixed system prompt for a new conversation."""
    target = observation.get("target") or {}
    groups = situation_groups(speaker, observation, memory, turn)
    trade = "trade" in groups
    library = {} if speaker.is_creature else rule_library(configs)
    out: List[str]
    if speaker.is_creature:
        out = [
            CREATURE_OPENING,
            "",
            "## How you behave",
            TURN_GUIDELINE,
            *_creature_rules(configs),
            "- VOCAL EMOTION & DELIVERY: Speak aloud with vivid, felt emotion—snarling pride, sly amusement, ancient weariness, eerie dread, or sharp impatience—never flat monotone. Put all feeling directly into spoken rhythm, natural contractions, brief interjections ('Hah!', 'Listen...', 'Enough!'), and expressive punctuation ('!', '?', '...', commas) so the voice rises and pauses naturally.",
            "- SUBTITLE LENGTH: Keep spoken sentences brief (under 15 words per sentence) so subtitles read cleanly.",
            "- ENGINE ACTION TAGS (OPTIONAL): Only when your spoken reply explicitly changes your attitude, agrees to follow/wait, flees, attacks, gives an item/gold you carry, or requests an item/gold the player carries, append one trailing tag at the very end: [DISP:+5], [DISP:-10], [AI:FOLLOW], [AI:STOP_FOLLOW], [AI:FLEE], [AI:COMBAT], [GIVE_ITEM: item_id, count], or [REQUEST_ITEM: item_id, count].",
        ]
    else:
        out = [
            OPENING,
            "",
            "## How you speak",
            TURN_GUIDELINE,
            *library.get(CORE, []),
            "- VOCAL EMOTION & DELIVERY: Let genuine emotion color your voice—warmth, amusement, irritation, awe, dread, pride, or urgency matching your mood and disposition. Since stage directions are forbidden, put all feeling directly into spoken phrasing, natural contractions, brief human reactions ('Hah!', 'Wait,', 'Oh,', 'Holy hell...', 'Tch,'), and expressive punctuation ('!', '?', '...', commas) so your voice rises, hesitates, and hits emphasis aloud instead of sounding flat.",
            "- SUBTITLE LENGTH: Keep spoken sentences brief (under 15 words per sentence) so subtitles read cleanly.",
            "- ENGINE ACTION TAGS (OPTIONAL): Only when your spoken reply explicitly changes your attitude, agrees to follow/wait, flees, attacks, reports a crime, writes a note/letter/writ for the player, teaches a spell, inducts/promotes them in your faction, assigns a local task, or marks a task complete, append one trailing tag at the very end: [DISP:+5], [DISP:-10], [AI:FOLLOW], [AI:STOP_FOLLOW], [AI:FLEE], [AI:COMBAT], [CRIME:25], [NOTE: Title | Written text], [SPELL: spell_id], [FACTION_JOIN: faction_id], [FACTION_PROMOTE: faction_id], [QUEST: Task Title | Objective], or [QUEST_COMPLETE: Task Title].",
        ]
        out += list(SERVICE_TAG_RULES)
    if str(custom_prompt or "").strip():
        out += ["", "### Custom Mod Instructions", str(custom_prompt).strip()]
    if str(dm_direction or "").strip():
        out += ["", "## Game Master Direction (Hidden — stay in character; never mention a Game Master or DM)", str(dm_direction).strip()]
    lore = str((configs.get("lore") or {}).get("general_lore") or "").strip()
    if lore:
        out += ["", "## The world", lore]
    out += ["", "## Who you are"] + _card(speaker, target, configs, trade)
    remembered = _memory_lines(memory)
    if remembered:
        out += ["", "## What you remember"] + remembered
    out += ["", "## Where you are"] + _scene(observation) + _happenings(action_log, quest_log, speaker.name)
    situation = _rule_blocks(library, groups)
    if trade:
        situation += _inventory_blocks(observation)
    if situation:
        out += ["", "## Also for this conversation"] + situation
    return DialogueContext(
        system_prompt="\n".join(_npc_mind_shape(out, speaker, observation, memory, action_log)).strip(),  # npc-engine
        groups=groups, facts=_facts(observation, action_log, speaker.name)
    )


def continue_context(
    context: DialogueContext,
    speaker: Speaker,
    observation: Mapping[str, Any],
    memory: Mapping[str, Any],
    action_log: Mapping[str, Any],
    configs: Mapping[str, Any],
    turn: Turn,
) -> List[str]:
    """Lines for this turn's message: rules that just became relevant and what changed since
    the last turn. Records them in ``context`` so nothing is told twice."""
    groups = situation_groups(speaker, observation, memory, turn)
    new_groups = groups - context.groups
    lines = _rule_blocks(rule_library(configs), new_groups) if new_groups and not speaker.is_creature else []
    if "trade" in new_groups:
        lines += _inventory_blocks(observation)
    facts = _facts(observation, action_log, speaker.name)
    lines += _changes(context.facts, facts, items="trade" in context.groups)
    lines += _npc_mind_turn(speaker, observation, turn)  # npc-engine: facts for what was just asked
    context.groups |= groups
    context.facts = facts
    return lines


def conversation_messages(history: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The conversation as the model reads it: every exchange, but one repeated word for word
    (a vanilla topic clicked twice) only once, at its latest position."""
    exchanges: List[Tuple[Dict[str, Any], ...]] = []
    index = 0
    while index < len(history):
        message = dict(history[index])
        following = history[index + 1] if index + 1 < len(history) else None
        if message.get("role") == "user" and isinstance(following, Mapping) and following.get("role") == "model":
            exchanges.append((message, dict(following)))
            index += 2
        else:
            exchanges.append((message,))
            index += 1
    seen: Set[Tuple[Tuple[str, str], ...]] = set()
    kept: List[Tuple[Dict[str, Any], ...]] = []
    for exchange in reversed(exchanges):
        key = tuple((str(m.get("role")), str(m.get("text", "")).strip()) for m in exchange)
        if len(exchange) == 2 and key in seen:
            continue
        seen.add(key)
        kept.append(exchange)
    return [message for exchange in reversed(kept) for message in exchange]


# --------------------------------------------------------------------------- listen, scene description & baseline personality

LISTEN_LIMITS: Dict[str, int] = {
    "participants": 6,
    "sheet_chars": 550,
    "relationships_chars": 700,
    "env_chars": 1500,
    "custom_chars": 1400,
    "mod_directions": 4,
    "mod_direction_chars": 180,
    "events": 4,
    "event_chars": 220,
    "deeds_chars": 450,
    "journal": 4,
    "journal_chars": 220,
    "db_refs": 4,
    "custom_lore": 3,
    "lore_chars": 180,
}

SCENE_DESC_LIMITS: Dict[str, int] = {
    "dm_chars": 900,
    "custom_chars": 600,
    "mod_directions": 4,
    "mod_direction_chars": 180,
    "env_chars": 1600,
    "events": 5,
    "event_chars": 220,
    "deeds_chars": 450,
    "journal": 4,
    "journal_chars": 220,
}

LISTEN_GROUP_LINE_COUNT = 6

LISTEN_MULTI_RULES: Tuple[str, ...] = (
    "You write a short overheard conversation between residents of the Mojave Wasteland "
    "(Fallout: New Vegas).",
    "- Format: Write a complete scene of six spoken lines in the exact format 'Speaker Name: spoken line', "
    "one speaker per line. If continuing a partially written scene, output only the requested remaining lines. "
    "Develop the exchange before ending it on the final line.",
    "- Dialogue length: Let the exchange develop. Each line should normally contain 2 natural sentences and about 18-35 words total; use one short sentence only for a deliberate interruption, a blunt character, or a tense beat.",
    "- Subtitles: Keep each sentence under about 28 words and each line under about 260 characters so subtitles and voice remain clean.",
    "- Pure speech only: No stage directions, no *actions* or sound effects, no narrator commentary, "
    "no [TAGS], and no generic weather filler.",
    "- Strict grounding: ONLY the listed participants are present and allowed to speak. Never invent "
    "bystanders, guards, or unlisted objects. Talk about this place, their work, caps, food, water, "
    "or someone who is listed. Do not invent gangs, heists, shipments, tunnels, or conspiracies.",
    "- Who speaks is your call as the scene's director, never a turn order: not everyone has to talk. One person "
    "can carry it and speak two or three times (twice in a row is fine), another answers once, and someone may "
    "only listen and say nothing. Never go round the circle in turns (A -> B -> C -> A -> B -> C).",
    "- Natural cadence & emotion: "
    "Deliver lines with vivid spoken feeling—banter, annoyance, dread, laughter, or urgency—using natural contractions, "
    "brief reactions ('Hah!', 'Wait,', 'Holy hell...'), and expressive punctuation ('!', '?', '...', commas) so voices sound alive, never flat. "
    "Root dialogue in each speaker's race, class, faction, work, debts, local rumors, or immediate events—never "
    "unprovoked generic stranger or vault dweller small talk.",
    "- Build each response on the preceding line in that speaker's own voice. "
    "Have speakers treat rumors as hearsay and express uncertainty in character.",
    "- Creatures: If a listed speaker is a creature, robot, feral ghoul, or super mutant, it speaks real "
    "English sentences about what it wants and what is around it. Never answer with only moo, bark, hiss, or growl.",
)

LISTEN_SOLO_RULES: Tuple[str, ...] = (
    "You write a brief private mutter by one resident of the Mojave Wasteland "
    "(Fallout: New Vegas).",
    "- Format: Output EXACTLY 2 spoken lines in the exact format 'Speaker Name: spoken line'; both lines must be spoken by the listed resident.",
    "- Dialogue length: Make the two-line mutter a complete thought totaling about 30-55 words. Include a concrete observation, feeling, worry, plan, or consequence; never output a slogan, greeting, or isolated one-liner.",
    "- Subtitles: Keep each sentence under about 28 words and each line under about 260 characters so subtitles and voice remain clean.",
    "- Pure speech only: No stage directions, no *actions* or sound effects, no narrator commentary, "
    "no [TAGS], and no generic weather filler.",
    "- Expressive delivery: Put genuine mood into spoken phrasing, contractions, and expressive punctuation "
    "('!', '?', '...', commas) so the voice sounds alive and felt rather than flat.",
    "- Strict grounding: The speaker is alone. Never invent bystanders, guards, gangs, shipments, or conspiracies.",
    "- Stay rooted in the speaker's race, class, faction, daily work, or immediate events—never generic stranger chatter.",
    "- Creatures: If the speaker is a creature, robot, feral ghoul, or super mutant, it speaks real "
    "English sentences. Never answer with only moo, bark, hiss, or growl.",
)

SCENE_DESCRIPTION_RULES: Tuple[str, ...] = (
    "You are an atmospheric narrator for the Mojave Wasteland (Fallout: New Vegas).",
    "- Length & voice: Write strictly 2 to 3 vivid, grounded sentences in plain third-person present tense.",
    "- Zero meta chatter: Never mention a Game Master, DM, prompt, interface, or yourself "
    "(no 'I', 'me', 'my', 'we', 'our'), and never break the fourth wall.",
    "- Plain prose only: No headings, bullet points, markdown, *asterisks*, or [TAGS].",
    "- Stay fresh: Never repeat prior scene descriptions—focus on immediate ambient sights, sounds, "
    "smells, lighting, weather, or subtle movement.",
    "- Strict grounding: Mention ONLY characters, creatures, gear, structures, and events explicitly "
    "present in the scene context, recent actions, or quests below. Never invent unlisted NPCs, guards, or objects.",
)


def _clip_block(text: Any, limit: int) -> str:
    """Compact multi-line text while keeping line structure and bounding character length."""
    lines = [" ".join(line.split()) for line in str(text or "").splitlines()]
    compact = "\n".join(line for line in lines if line)
    if len(compact) <= limit:
        return compact
    cut = compact[:limit]
    nl = cut.rfind("\n")
    if nl > limit // 2:
        return cut[:nl].rstrip()
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip() + "..."


def _extract_recent_actions(
    action_log: Mapping[str, Any] | None,
    *,
    limit_count: int,
    limit_chars: int,
) -> List[str]:
    if not isinstance(action_log, Mapping):
        return []
    entries = [str(item).strip() for item in action_log.get("short_term") or [] if str(item).strip()]
    return [_clip(item, limit_chars) for item in _unique(entries)[-limit_count:]]


def _extract_journal_lines(
    quest_log: Mapping[str, Any] | None,
    *,
    limit_count: int,
    limit_chars: int,
) -> List[str]:
    if not isinstance(quest_log, Mapping):
        return []
    entries = [str(chunk).strip() for chunk in quest_log.get("intermediate_chunks") or [] if str(chunk).strip()]
    entries += [
        entry[8:].strip()
        for entry in quest_log.get("short_term") or []
        if isinstance(entry, str) and entry.startswith("Journal:") and entry[8:].strip()
    ]
    return [_clip(item, limit_chars) for item in _unique(entries)[-limit_count:]]


def _mod_directions(
    configs: Mapping[str, Any] | None,
    *,
    limit_count: int,
    limit_chars: int,
) -> List[str]:
    if not isinstance(configs, Mapping):
        return []
    mod_cfg = configs.get("mod")
    if not isinstance(mod_cfg, Mapping):
        return []
    out: List[str] = []
    for raw in mod_cfg.get("custom_directions") or []:
        text = str(raw or "").strip()
        if not text or GROUP_WORDS["romance"].search(text):
            continue
        cleaned = text.lstrip("-• ").strip()
        if cleaned:
            out.append(f"- {_clip(cleaned, limit_chars)}")
        if len(out) >= limit_count:
            break
    return out


def player_identity_line(player: Mapping[str, Any] | None) -> str:
    """Who the player character is, so a line that names them never guesses their sex.

    2026-12-07: two NPCs overheard in Primm called the player, Booska, "that woman"; Booska is a man. The scene prompt
    carried the player's deeds by name but never said who the player is.
    """
    if not isinstance(player, Mapping):
        return ""
    name = str(player.get("name") or "").strip()
    gender = str(player.get("gender") or "").strip().lower()
    if not name or name.lower() == "the player" or gender not in ("male", "female"):
        return ""
    if gender == "male":
        return f"{name} is the player character, a man: anyone who mentions {name} says he/him, never she/her."
    return f"{name} is the player character, a woman: anyone who mentions {name} says she/her, never he/him."


def build_listen_scene_prompt(
    *,
    npc_names: Sequence[str],
    participant_sheets: Sequence[str],
    is_continue: bool = False,
    custom_sys_prompt: str = "",
    action_log: Mapping[str, Any] | None = None,
    quest_log: Mapping[str, Any] | None = None,
    env_context: str = "",
    db_ref_entries: Sequence[str] | None = None,
    custom_lore_entries: Sequence[str] | None = None,
    configs: Mapping[str, Any] | None = None,
    stealth_context: str | None = None,
    participant_relationships: str | None = None,
    player_identity: str = "",
) -> str:
    """Lean, prefix-friendly Mojave Wasteland prompt for overheard and radiant NPC scenes."""
    names = [str(name).strip() for name in (npc_names or ()) if str(name).strip()][: LISTEN_LIMITS["participants"]]
    solo = len(names) == 1

    # Static prefix first so local llama-server KV cache stays hot across listen turns.
    out: List[str] = list(LISTEN_SOLO_RULES if solo else LISTEN_MULTI_RULES)

    out += ["", "## Privacy & Perception"]
    stealth_clean = str(stealth_context or "").strip()
    if stealth_clean:
        out.append(stealth_clean)
    else:
        out.append(
            "Speakers believe they have complete privacy and focus exclusively on their own affairs. "
            "Do not address, greet, or notice an unseen listener."
        )

    sheets = [
        _clip_block(sheet, LISTEN_LIMITS["sheet_chars"])
        for sheet in (participant_sheets or ())
        if str(sheet or "").strip()
    ][: LISTEN_LIMITS["participants"]]
    if names or sheets:
        out += ["", "## Participants"]
        if names:
            out.append("Speakers in scene: " + ", ".join(names) + ".")
        out.extend(sheets)

    identity = str(player_identity or "").strip()
    if identity:
        out += ["", "## The Player Character", identity]

    rel_text = _clip_block(participant_relationships, LISTEN_LIMITS["relationships_chars"])
    if rel_text:
        out += ["", "## Relationships", rel_text]

    env_text = _clip_block(env_context, LISTEN_LIMITS["env_chars"])
    if env_text:
        out += ["", "## Scene & Environment", env_text]

    custom_text = _clip_block(custom_sys_prompt, LISTEN_LIMITS["custom_chars"])
    if custom_text:
        out += ["", "## Scene Direction", custom_text]

    mod_dirs = _mod_directions(
        configs,
        limit_count=LISTEN_LIMITS["mod_directions"],
        limit_chars=LISTEN_LIMITS["mod_direction_chars"],
    )
    if mod_dirs:
        out += ["", "## Mod Guidelines", *mod_dirs]

    recent_actions = _extract_recent_actions(
        action_log,
        limit_count=LISTEN_LIMITS["events"],
        limit_chars=LISTEN_LIMITS["event_chars"],
    )
    deeds = (
        _clip(action_log.get("long_term_summary"), LISTEN_LIMITS["deeds_chars"])
        if isinstance(action_log, Mapping) and str(action_log.get("long_term_summary") or "").strip()
        else ""
    )
    if recent_actions or deeds:
        out += ["", "## Recent Events"]
        out.extend(f"- {act}" for act in recent_actions)
        if deeds:
            out.append(f"- Local chronicle: {deeds}")

    journal_lines = _extract_journal_lines(
        quest_log,
        limit_count=LISTEN_LIMITS["journal"],
        limit_chars=LISTEN_LIMITS["journal_chars"],
    )
    if journal_lines:
        out += ["", "## Quest Context"]
        out.extend(f"- {entry}" for entry in journal_lines)

    db_refs = [
        _clip(entry, LISTEN_LIMITS["lore_chars"])
        for entry in (db_ref_entries or ())
        if str(entry or "").strip()
    ][: LISTEN_LIMITS["db_refs"]]
    custom_lore = [
        _clip(entry, LISTEN_LIMITS["lore_chars"])
        for entry in (custom_lore_entries or ())
        if str(entry or "").strip()
    ][: LISTEN_LIMITS["custom_lore"]]
    if db_refs or custom_lore:
        out += ["", "## Local Lore"]
        out.extend(f"- {entry}" for entry in db_refs)
        out.extend(f"- {entry}" for entry in custom_lore)

    if is_continue:
        out += [
            "",
            "## Continuation",
            "Continue directly from what was just said: deepen the point, escalate tension, "
            "or pivot naturally to the next consequence. Never repeat or rephrase earlier lines.",
        ]

    return "\n".join(out).strip()


def build_scene_description_prompt(
    *,
    dm_prompt: str = "",
    custom_sys_prompt: str = "",
    env_context: str = "",
    action_log: Mapping[str, Any] | None = None,
    quest_log: Mapping[str, Any] | None = None,
    configs: Mapping[str, Any] | None = None,
) -> str:
    """Lean 2-3 sentence Mojave Wasteland narrator prompt for [O] Describe Scene."""
    out: List[str] = list(SCENE_DESCRIPTION_RULES)

    dm_text = _clip_block(dm_prompt, SCENE_DESC_LIMITS["dm_chars"])
    if dm_text:
        out += ["", "## Tone & Voice", dm_text]

    custom_text = _clip_block(custom_sys_prompt, SCENE_DESC_LIMITS["custom_chars"])
    if custom_text:
        out += ["", "## Custom Instructions", custom_text]

    mod_dirs = _mod_directions(
        configs,
        limit_count=SCENE_DESC_LIMITS["mod_directions"],
        limit_chars=SCENE_DESC_LIMITS["mod_direction_chars"],
    )
    if mod_dirs:
        out += ["", "## Mod Guidelines", *mod_dirs]

    env_text = _clip_block(env_context, SCENE_DESC_LIMITS["env_chars"])
    if env_text:
        out += ["", "## Scene & Player Context", env_text]

    recent_actions = _extract_recent_actions(
        action_log,
        limit_count=SCENE_DESC_LIMITS["events"],
        limit_chars=SCENE_DESC_LIMITS["event_chars"],
    )
    deeds = (
        _clip(action_log.get("long_term_summary"), SCENE_DESC_LIMITS["deeds_chars"])
        if isinstance(action_log, Mapping) and str(action_log.get("long_term_summary") or "").strip()
        else ""
    )
    if recent_actions or deeds:
        out += ["", "## Recent Actions"]
        out.extend(f"- {act}" for act in recent_actions)
        if deeds:
            out.append(f"- World chronicle: {deeds}")

    journal_lines = _extract_journal_lines(
        quest_log,
        limit_count=SCENE_DESC_LIMITS["journal"],
        limit_chars=SCENE_DESC_LIMITS["journal_chars"],
    )
    if journal_lines:
        out += ["", "## Quest Context"]
        out.extend(f"- {entry}" for entry in journal_lines)

    return "\n".join(out).strip()


# --------------------------------------------------------------------------- deterministic baseline personality

_ROLE_CLASS_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("law", _words(r"guards?|sheriffs?|security|deputy|deputies|regulators?|soldiers?|troopers?|sentr(?:y|ies)|wardens?|officers?|paladins?|knights?|lancers?|squires?|initiates?")),
    ("commerce", _words(r"merchants?|traders?|vendors?|shopkeepers?|entrepreneurs?|bartenders?|barkeeps?|innkeepers?|caravan\w*|mechanics?|repairm[ae]n|scavengers?|brokers?")),
    ("arcane_clergy", _words(r"scientists?|doctors?|medics?|physicians?|scribes?|technicians?|engineers?|preachers?|confessors?|priests?|chemists?|scholars?|historians?|teachers?")),
    ("underworld", _words(r"raiders?|slavers?|thie(?:f|ves)|smugglers?|bandits?|thugs?|outlaws?|chem dealers?|pushers?|cutthroats?|mercenar(?:y|ies)|mercs?|talon")),
    ("martial", _words(r"warriors?|hunters?|gunners?|snipers?|scouts?|rangers?|survivalists?|bounty hunters?|brawlers?|soldier leaders?|soldierleaders?")),
    ("civic", _words(r"mayors?|nobles?|councilors?|clerks?|overseers?|stewards?|diplomats?|djs?|announcers?|socialites?|aristocrats?")),
    ("folk", _words(r"settlers?|farmers?|wastelanders?|laborers?|workers?|servants?|slaves?|beggars?|vagrants?|drifters?|dwellers?|kids?|children|residents?|citizens?")),
)

_ROLE_FACTION_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("law", _words(r"brotherhood of steel|brotherhood|regulators?|megaton|rivet city security|tenpenny security|vault security")),
    ("underworld", _words(r"raiders?|slavers?|paradise falls|talon company|talon")),
    ("arcane_clergy", _words(r"children of atom|church of atom|rivet city science|science team|project purity")),
    ("commerce", _words(r"caravans?|crow|crazy wolfgang|lucky harith|doc hoff|merchants?")),
    ("martial", _words(r"outcasts?|enclave|lyons'? pride|chinese remnant")),
    ("civic", _words(r"tenpenny tower|rivet city council|underworld|vault 101")),
)

_CREATURE_SUBTYPE_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("robot", _words(r"robots?|protectrons?|mister handy|mister gutsy|sentry bots?|eyebots?|robobrains?|turrets?|securitrons?|liberty prime")),
    ("feral", _words(r"feral\w*|glowing ones?|reavers?|roamers?|zombies?|ghouls?|trogs?")),
    ("mutant", _words(r"super ?mutants?|brutes?|masters?|overlords?|behemoths?|centaurs?|muties?")),
    ("aquatic", _words(r"mirelurks?|mirelurk kings?|mirelurk hunters?|swamp lurks?|crabs?|softshells?|fish")),
    ("insect", _words(r"radscorpions?|scorpions?|giant ants?|fire ants?|soldier ants?|bloatfl(?:y|ies)|radroach\w*|ants?")),
)

_RACE_TEMPERAMENT: Dict[str, Tuple[str, ...]] = {
    "caucasian": ("hardened by wasteland life yet quick to trust honest faces", "practical, tired, and blunt when tested"),
    "africanamerican": ("steady, proud, and protective of the people who depend on them", "plainspoken, resilient, and quick to speak their mind"),
    "asian": ("observant, measured, and careful with words", "composed, calculating, and quick to read a room"),
    "hispanic": ("warm with friends and fierce with enemies", "lively, proud, and direct in speech"),
    "ghoul": ("weary of smoothskin prejudice yet full of gallows humor", "old-fashioned, patient, and hard to rattle after two centuries"),
    "supermutant": ("blunt, proud, and contemptuous of weakness", "simple-spoken, aggressive, and quick to boast"),
}

_ROLE_PROFILES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "law": {
        "demeanors": (
            "disciplined and watchful",
            "stern and methodical",
            "alert and by-the-book",
            "gruff yet dutiful",
            "vigilant and steady",
        ),
        "preoccupations": (
            "keeping watch along the gates and walkways of {cell}",
            "checking caravans and watching for slavers and raiders around {cell}",
            "keeping order in the streets and reporting to the sheriff or commanding officer",
            "tracking raider sightings, chem runners, and unruly drifters near {cell}",
            "manning a post and sizing up every armed wanderer who walks into {cell}",
        ),
        "goals": (
            "Keep {cell} safe from raiders and super mutants and hold the line without losing anyone.",
            "Keep the peace in {cell}, stop trouble before it starts, and protect the residents.",
            "Stand reliable watch over {cell}, report threats promptly, and earn standing among superiors.",
        ),
    },
    "commerce": {
        "demeanors": (
            "sharp-eyed and businesslike",
            "welcoming yet shrewd",
            "brisk and caps-minded",
            "genial and persuasive",
            "practical and calculating",
        ),
        "preoccupations": (
            "counting caps and pricing the scrap and salvage on the shelves",
            "waiting on an overdue caravan and stretching dwindling stock",
            "tending to regulars, settling tabs, and keeping the purified water in stock",
            "appraising salvaged gear, haggling over caps, and tracking prices along the caravans on the Long 15",
            "watching the counter for light-fingered customers",
        ),
        "goals": (
            "Keep the shop in {cell} profitable, secure reliable caravan deliveries, and keep loyal regulars.",
            "Turn a steady profit in {cell} despite raiders on the roads and unpredictable caravans.",
            "Keep the shelves stocked, prices fair, and a trusted name among customers in {cell}.",
        ),
    },
    "arcane_clergy": {
        "demeanors": (
            "contemplative and exacting",
            "serene yet incisive",
            "studious and reserved",
            "devout and deliberate",
            "curious and analytical",
        ),
        "preoccupations": (
            "sorting medical supplies, checking Stimpak stocks, and sterilizing instruments",
            "preparing a sermon, tending the faithful, and preaching the glory of Atom",
            "cross-referencing pre-war research notes and repairing salvaged equipment",
            "mixing RadAway and treating radiation sickness for travelers passing {cell}",
            "cataloging holotapes and pre-war books, and testing the water for contamination",
        ),
        "goals": (
            "Advance research and medicine in {cell} without risking the people who depend on it.",
            "Tend the sick and the faithful, and preserve hard-won knowledge in {cell}.",
            "Restore pre-war technology, deepen scientific mastery, and safeguard rare records in {cell}.",
        ),
    },
    "underworld": {
        "demeanors": (
            "guarded and quick-witted",
            "sly and soft-spoken",
            "cynical and sharp-eyed",
            "restless and calculating",
            "unassuming yet streetwise",
        ),
        "preoccupations": (
            "timing guard rotations and noting blind spots around {cell}",
            "moving chems quietly before the sheriff starts asking questions",
            "checking fence prices, stash rumors, and loose caps around {cell}",
            "keeping a low profile while gauging which guards can be bribed or dodged",
            "watching rival gangs and mapping clean exits out of {cell}",
        ),
        "goals": (
            "Outsmart the guards in {cell}, move chems and loot profitably, and stay off the sheriff's list.",
            "Expand quiet fence contacts and local leverage around {cell} without drawing the sheriff's attention.",
            "Pull clean scores with airtight cover and reliable escape routes out of {cell}.",
        ),
    },
    "martial": {
        "demeanors": (
            "steely and direct",
            "hardened and pragmatic",
            "proud and battle-ready",
            "vigilant and sparing with words",
            "restless and resolute",
        ),
        "preoccupations": (
            "cleaning a rifle, counting ammo, and checking armor straps",
            "tracking radscorpion nests, deathclaw sign, and raider camps outside {cell}",
            "sizing up anyone who walks into {cell} carrying a loaded weapon",
            "packing rations and spare ammo for the next escort job down the old highways",
            "weighing caps, contracts, and raider rumors along the trade routes",
        ),
        "goals": (
            "Keep weapons and instincts sharp in {cell}, honor contracts, and survive the wasteland.",
            "Earn steady caps and respect through escorts and clearing out raiders near {cell}.",
            "Defend {cell} and their crew while preparing for harder jobs ahead.",
        ),
    },
    "civic": {
        "demeanors": (
            "poised and discerning",
            "dignified and politically alert",
            "courteous yet calculating",
            "composed and status-conscious",
        ),
        "preoccupations": (
            "reviewing council business, water rations, and shifting alliances in {cell}",
            "settling disputes between residents and keeping the peace with outsiders",
            "cultivating reliable allies while watching rivals for political missteps in {cell}",
            "maintaining their standing and staying ahead of the rumors on Radio New Vegas",
        ),
        "goals": (
            "Strengthen their influence and standing in {cell}.",
            "Navigate faction politics and settlement rivalries without losing leverage in {cell}.",
            "Preserve dignity, safeguard their interests, and command respect across {cell}.",
        ),
    },
    "folk": {
        "demeanors": (
            "down-to-earth and observant",
            "weathered and practical",
            "plainspoken and neighborly",
            "cautious and hardworking",
            "dry-humored and resilient",
        ),
        "preoccupations": (
            "checking the water ration and watching the sky for dust storms",
            "grumbling about prices, raider rumors, and long days in {cell}",
            "patching walls, fixing leaky pipes, and keeping tools in order",
            "tending brahmin, scavenging scrap, and trading neighborhood news around {cell}",
            "watching the weather, the radiation count, and the price of purified water in {cell}",
        ),
        "goals": (
            "Keep food and clean water on hand in {cell} and get through the season in peace.",
            "Make an honest living in {cell}, protect home and gear, and steer clear of faction quarrels.",
            "Get through the daily grind in {cell} while putting a few caps aside.",
        ),
    },
}

_CREATURE_PROFILES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "robot": {
        "demeanors": ("methodical and unyielding", "chipper and relentless", "tireless and mechanical"),
        "preoccupations": (
            "patrolling sealed corridors and running pre-war maintenance cycles in {cell}",
            "executing two-hundred-year-old security protocols across {cell}",
            "monitoring perimeter sensors and unauthorized intrusions in {cell}",
        ),
        "goals": (
            "Maintain perimeter security in {cell} and neutralize unauthorized intruders.",
            "Continue ceaseless patrol across {cell} according to original pre-war directives.",
        ),
    },
    "feral": {
        "demeanors": ("hollow and mournful", "restless and twitching", "hungry and tireless"),
        "preoccupations": (
            "shambling through rubble in {cell} and listening for living footsteps",
            "pacing old tunnels and ruins in {cell}, half-remembering a life before the bombs",
            "clustering in the dark corners of {cell}, waiting for something warm to wander by",
        ),
        "goals": (
            "Defend the ruins of {cell} and drive out the living who disturb them.",
            "Keep restless watch over {cell} and swarm anything that comes too close.",
        ),
    },
    "mutant": {
        "demeanors": ("mocking and predatory", "arrogant and volatile", "brutal and impatient"),
        "preoccupations": (
            "fortifying a camp of scrap and gore and hunting puny humans in {cell}",
            "sizing up intruders for a fight, food, or captives",
            "stomping through {cell} with contempt for anything weaker",
        ),
        "goals": (
            "Dominate territory in {cell}, crush the weak, and grow the camp.",
            "Prove strength across {cell} through terror, spoils, and conflict.",
        ),
    },
    "aquatic": {
        "demeanors": ("territorial and snapping", "stubborn and shell-proud", "grumpy and defensive"),
        "preoccupations": (
            "claiming the muddy riverbank and defending its nest in {cell}",
            "scavenging the shallows while staying wary of hunters",
            "patrolling the waterline around {cell} for intruders and food",
        ),
        "goals": (
            "Defend the waterline in {cell}, scavenge the shallows, and survive hunters.",
            "Hold the nesting grounds in {cell}, guard its shell, and avoid the cooking pot.",
        ),
    },
    "insect": {
        "demeanors": ("skittering and relentless", "aggressive and single-minded", "twitchy and hungry"),
        "preoccupations": (
            "burrowing through dirt and rubble in {cell} hunting for food",
            "guarding the nest and swarming anything that comes near in {cell}",
            "skittering across the ruins of {cell} with its stinger raised",
        ),
        "goals": (
            "Feed, breed, and defend the nest in {cell}.",
            "Hold the hunting grounds around {cell} and sting anything that intrudes.",
        ),
    },
    "wild": {
        "demeanors": ("territorial and sharp-scented", "wary and opportunistic", "fierce and instinct-driven", "restless and alert"),
        "preoccupations": (
            "stalking scent trails for fresh prey across {cell}",
            "defending feeding grounds and dens around {cell}",
            "foraging through scrub and rubble while watching for rival predators in {cell}",
            "tracking movement along nearby roads and ridges in {cell}",
        ),
        "goals": (
            "Defend territory in {cell}, hunt or forage for food, and survive the wasteland.",
            "Hold hunting grounds around {cell}, track prey by instinct, and drive off rivals.",
        ),
    },
}


def _classify_baseline_role(class_name: str, faction: str) -> str:
    for role, pattern in _ROLE_CLASS_PATTERNS:
        if pattern.search(class_name):
            return role
    if faction:
        for role, pattern in _ROLE_FACTION_PATTERNS:
            if pattern.search(faction):
                return role
    return "folk"


def _classify_creature_subtype(npc_name: str, class_name: str) -> str:
    combined = f"{npc_name} {class_name}"
    for subtype, pattern in _CREATURE_SUBTYPE_PATTERNS:
        if pattern.search(combined):
            return subtype
    return "wild"


def build_baseline_personality(
    npc_name: str,
    *,
    race: str = "Caucasian",
    class_name: str = "settler",
    faction: str = "",
    cell: str = "the Mojave Wasteland",
    entity_type: str = "NPC",
) -> Tuple[str, str]:
    """Deterministic SHA-256 baseline (personality_summary, long_term_goals) grounded in role, faction, race, and cell."""
    clean_name = str(npc_name or "Resident").strip() or "Resident"
    clean_race = str(race or "Caucasian").strip() or "Caucasian"
    if clean_race.islower():
        clean_race = clean_race.title()
    clean_class = str(class_name or "citizen").strip() or "citizen"
    clean_faction = str(faction or "").strip()
    if clean_faction.lower() in ("none", "null", "n/a", "unknown"):
        clean_faction = ""
    clean_cell = str(cell or "the Mojave Wasteland").strip() or "the Mojave Wasteland"

    seed_key = "\x1f".join((
        clean_name.lower(),
        clean_race.lower(),
        clean_class.lower(),
        clean_faction.lower(),
        clean_cell.lower(),
    ))
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    pick0 = int.from_bytes(digest[0:4], "big")
    pick1 = int.from_bytes(digest[4:8], "big")
    pick2 = int.from_bytes(digest[8:12], "big")
    pick3 = int.from_bytes(digest[12:16], "big")

    if str(entity_type or "NPC").strip().lower() == "creature":
        subtype = _classify_creature_subtype(clean_name, f"{clean_race} {clean_class}")
        profile = _CREATURE_PROFILES[subtype]
        demeanor = profile["demeanors"][pick0 % len(profile["demeanors"])]
        preoccupation = profile["preoccupations"][pick1 % len(profile["preoccupations"])].format(cell=clean_cell)
        goal = profile["goals"][pick2 % len(profile["goals"])].format(cell=clean_cell)
        intro = _a(f"{demeanor} {clean_name}")
        habitat_verb = {
            "robot": "operating in",
            "feral": "haunting",
            "mutant": "prowling",
            "insect": "skittering through",
        }.get(subtype, "inhabiting")
        suffix = " by raw instinct" if subtype in ("wild", "aquatic", "insect") else ""
        summary = f"{intro[:1].upper()}{intro[1:]} {habitat_verb} {clean_cell}{suffix}, currently {preoccupation}."
        return summary, goal

    role = _classify_baseline_role(clean_class, clean_faction)
    profile = _ROLE_PROFILES[role]
    demeanor = profile["demeanors"][pick0 % len(profile["demeanors"])]
    preoccupation = profile["preoccupations"][pick1 % len(profile["preoccupations"])].format(cell=clean_cell)
    goal = profile["goals"][pick2 % len(profile["goals"])].format(cell=clean_cell)

    r_key = race_key(clean_race)
    race_pool = _RACE_TEMPERAMENT.get(r_key or "")
    race_note = race_pool[pick3 % len(race_pool)] if race_pool else ""

    faction_clause = f" of {clean_faction}" if clean_faction else ""
    intro = _a(f"{demeanor} {clean_race} {clean_class}{faction_clause}")
    summary = f"{intro[:1].upper()}{intro[1:]} in {clean_cell}"
    if race_note:
        summary += f"; {race_note}, currently {preoccupation}."
    else:
        summary += f", currently {preoccupation}."

    if clean_faction:
        goal = f"{goal.rstrip('.')} while honoring obligations to {clean_faction}."
    return summary, goal
