"""Pure, deterministic NPC action/item tag processing and regional cell rumors.

Replaces the legacy ``addon_manager.py`` immersion-addon
runtime hook registry without injecting prompt-bloating boilerplate into the
KV-cached system prompt.
"""
from __future__ import annotations

import re
from typing import Any

from .model_stream import parse_engine_action_tags


# --- LOCALIZED RUMORS ---
CELL_RUMORS: dict[str, list[str]] = {
    # Mojave Wasteland (Fallout: New Vegas). Capital Wasteland entries below are for Tale of Two Wastelands.
    "goodsprings": [
        "Doc Mitchell patched up a courier somebody shot and buried up at the cemetery. Tough one, that.",
        "Joe Cobb and his Powder Gangers keep mouthing off at the Prospector. Trudy's about had enough.",
        "Sunny Smiles takes folks out to shoot geckos by the well, if you want to learn.",
    ],
    "primm": [
        "Convicts from the NCR prison took over Primm after the deputy went missing.",
        "Johnson Nash says the Mojave Express still has jobs for couriers, if anyone's fool enough.",
        "The Vikki and Vance casino keeps Vance's own gun on display. Some say it's the real thing.",
    ],
    "novac": [
        "Boone watches the road from the dinosaur's mouth every night. Doesn't say much about why.",
        "Cliff Briscoe swears somebody keeps swiping his dinosaur toys.",
        "The ghouls out at the REPCONN test site keep talking about rockets and the stars.",
    ],
    "freeside": [
        "The King keeps the peace in Freeside, but the NCR squatters are making everyone tense.",
        "The Followers at the Old Mormon Fort take in anybody sick or hungry, no questions asked.",
        "Mick and Ralph's will sell you just about anything, if you know how to ask.",
    ],
    "the strip": [
        "Nobody's seen Mr. House in two hundred years, but his Securitrons still run the Strip.",
        "The Omertas at Gomorrah have been buying a lot of guns lately. Something's brewing.",
        "Benny at the Tops is throwing caps around like a man who just struck it rich.",
    ],
    "hoover dam": [
        "The NCR's digging in at the dam, and everyone knows the Legion is coming back across the river.",
    ],
    "camp mccarran": [
        "Somebody at Camp McCarran has been leaking NCR secrets. The brass are tearing the place apart.",
    ],
    "nipton": [
        "Nipton burned. The Legion lined the road with crosses and left a man alive to tell it.",
    ],
    "jacobstown": [
        "The super mutants up at Jacobstown are peaceful enough. Marcus keeps the Nightkin in line.",
    ],
    "megaton": [
        "Moira at Craterside Supply is looking for someone crazy enough to help with her Wasteland Survival Guide.",
        "There's a fella in a suit at Moriarty's, Mister Burke, asking strange questions about the bomb.",
        "Folks say Colin Moriarty knows something about a man from Vault 101 who came through a while back.",
    ],
    "rivet city": [
        "Doctor Li and her science team used to work on something big called Project Purity, before it fell apart.",
        "Someone's been asking about the Declaration of Independence. Abraham Washington at the Capitol Preservation Society wants it badly.",
        "Harkness runs security tight on the ship. Some say he isn't quite who he says he is.",
    ],
    "tenpenny tower": [
        "Mister Tenpenny doesn't let ghouls past the gate, and Roy Phillips is getting tired of asking nicely.",
        "Rich folks up in the tower pay good caps for anything that keeps the wasteland out of their lobby.",
        "Chief Gustavo keeps the security boys trigger-happy.",
    ],
    "underworld": [
        "Ahzrukhal at the Ninth Circle has a hired gun named Charon on contract. Buy the contract and he follows you anywhere.",
        "Carol runs Carol's Place, and she always keeps a warm bed for anyone, ghoul or smoothskin.",
        "Doctor Barrows thinks feral ghouls can tell him something about how ghouls go feral.",
    ],
    "canterbury commons": [
        "Two costumed weirdos, the AntAgonizer and the Mechanist, keep fighting in the streets and scaring off the caravans.",
        "The caravan merchants run their routes out of here: Crow, Crazy Wolfgang, Lucky Harith, and Doc Hoff.",
    ],
    "big town": [
        "Big Town keeps losing its kids to super mutants and slavers. They could use somebody who can shoot.",
        "Red and Shorty were taken to the police station up the road by super mutants.",
    ],
    "arefu": [
        "Somebody's been killing Arefu's brahmin at night, and folks blame a gang called the Family.",
        "Evan King's worried about his neighbor's son, Ian, who ran off with the Family.",
    ],
    "the citadel": [
        "Elder Lyons is fighting the super mutants out of the ruins with only a handful of Paladins.",
        "The Outcasts broke off from the Brotherhood because Lyons cared more about helping people than finding tech.",
    ],
}


def _load_protected_items() -> set[str]:
    """Editor IDs and form IDs of New Vegas keys, quest items and unique artifacts (from sentient_data)."""
    import json
    from pathlib import Path

    protected: set[str] = set()
    for base in (Path(__file__).resolve().parent.parent / "sentient_data", Path.cwd() / "sentient_data"):
        path = base / "esm_quest_items.json"
        if path.is_file():
            try:
                for entry in json.loads(path.read_text(encoding="utf-8")):
                    protected.add(str(entry.get("edid", "")).lower())
                    protected.add(str(entry.get("formid", "")).lower())
            except (OSError, ValueError):
                pass
            break
    protected.discard("")
    return protected


QUEST_ITEM_BLACKLIST: set[str] = {
    # New Vegas main quest
    "vplatinumchip", "vplatinumchipduplicate000", "pipboy", "pipboyglove",
    # Fallout 3 main quest (Tale of Two Wastelands)
    "mq08geck", "fissionbattery", "pipboy", "pipboyglove", "ms03guidemanuscript",
    # Capitol Preservation Society / Lincoln artifacts
    "ms15declarationrolled", "ms15magnacartarolled", "ms15billofrightsrolled", "ms06lincolnsrifle",
    "ms06lincolnshat", "ms06lincolndiary", "ms06pennies", "ms06poster", "ms06recording",
    # Unique weapons
    "weapuniquewazerwifle", "weapuniquemirv", "libertyprimelaser",
} | _load_protected_items()


_GIVE_TAG_PATTERN = r"GIVE_ITEM|GIVE|OFFER_ITEM"
_REQUEST_TAG_PATTERN = r"REQUEST_ITEM|REQUEST|TAKE_ITEM|DEMAND_ITEM"
_GIVE_TAG_RE = re.compile(r"\[\s*(?:" + _GIVE_TAG_PATTERN + r")\s*:\s*[^\]]*\]", re.IGNORECASE)
_REQUEST_TAG_RE = re.compile(r"\[\s*(?:" + _REQUEST_TAG_PATTERN + r")\s*:\s*[^\]]*\]", re.IGNORECASE)


MAX_ITEM_TRANSFER_COUNT = 10_000


def is_protected_quest_item(item_id: str) -> bool:
    """Return True if *item_id* is a protected main-quest item or major artifact."""
    if not item_id:
        return False
    item_lower = str(item_id).lower().strip()
    if item_lower in QUEST_ITEM_BLACKLIST:
        return True
    # Pattern-based protections: New Vegas main/side/DLC quest prefixes, plus Fallout 3 ones under TTW
    if item_lower.startswith(("vmq", "vms", "vfs", "vcg", "nvdlc0", "mq0", "mq1", "ms0", "ms1", "ms2")):
        return True
    return False


def _normalize_item_id(item_id: str) -> str:
    clean = str(item_id).strip().strip("\"'").lower()
    if clean in ("gold", "cap", "caps", "bottle cap", "bottle caps", "bottlecaps", "coin", "coins", "caps001", "0000000f", "f"):
        return "Caps001"
    return clean


def _item_aliases(value: Any) -> set[str]:
    clean = str(value or "").strip().strip("\"'").lower()
    if not clean:
        return set()
    vals = {clean}
    if clean.startswith("0x"):
        vals.add(clean[2:])
    return vals | {_normalize_item_id(v).lower() for v in vals}


def _positive_count(value: Any) -> int:
    if type(value) is int:
        return max(0, value)
    if isinstance(value, str) and len(value) <= 12 and value.isascii() and value.isdecimal():
        return int(value)
    return 0


def _inventory_count(inventory: Any, item_id: str) -> int | None:
    if not isinstance(inventory, list):
        return None
    wanted = _item_aliases(item_id)
    return sum(_positive_count(entry.get("count", entry.get("quantity")))
               for entry in inventory if isinstance(entry, dict)
               and any(wanted & _item_aliases(entry.get(k))
                       for k in ("id", "recordId", "formId", "name")))


def bound_item_transfers(items: list[dict[str, Any]], inventory: Any, *,
                         npc_name: str = "NPC", direction: str = "requested") -> tuple[list[dict[str, Any]], list[str]]:
    """Bound proposals by one finite, identity-resolved source inventory ledger.

    This is proposal-time evidence only; it is not an engine execution receipt.
    """
    kept: list[dict[str, Any]] = []
    reasons: list[str] = []
    label = "player inventory" if direction == "requested" else "NPC inventory"
    ledger: dict[str, dict[str, Any]] = {}
    for entry in inventory if isinstance(inventory, list) else []:
        if not isinstance(entry, dict):
            continue
        fields = {k: str(entry.get(k) or "").strip() for k in ("id", "recordId", "formId", "name")}
        record = fields["recordId"] or fields["id"] or fields["formId"]
        if not record:
            continue
        key = str(fields["formId"] or record).lower().removeprefix("0x")
        if "caps001" in _item_aliases(key):
            key = "caps001"
        aliases = set().union(*(_item_aliases(v) for v in fields.values()))
        row = ledger.setdefault(key, {"aliases": set(), "remaining": 0, "record": record, "name": fields["name"]})
        row["aliases"].update(aliases)
        row["remaining"] += _positive_count(entry.get("count", entry.get("quantity")))
    accepted: dict[str, dict[str, Any]] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "").strip()
        wanted = _item_aliases(item_id)
        count = _positive_count(item.get("count", 1))
        if not wanted or count <= 0:
            reasons.append(f"{item_id}: non-positive count")
            continue
        if not isinstance(inventory, list):
            reasons.append(f"{item_id}: {label} snapshot unavailable")
            continue
        matches = [key for key, row in ledger.items() if wanted & row["aliases"]]
        if len(matches) != 1:
            reasons.append(f"{item_id}: ambiguous inventory identity" if matches else f"{item_id}: not present in {label}")
            continue
        key = matches[0]
        row = ledger[key]
        if any(is_protected_quest_item(alias) for alias in row["aliases"]):
            reasons.append(f"{item_id}: protected inventory identity")
            continue
        prior = accepted.get(key, {}).get("count", 0)
        bounded = min(count, row["remaining"], MAX_ITEM_TRANSFER_COUNT - prior)
        if bounded <= 0:
            reasons.append(f"{item_id}: not present in {label} or proposal budget exhausted")
            continue
        if bounded != count:
            reasons.append(f"{item_id}: bounded {count} to {bounded}")
        row["remaining"] -= bounded
        if key not in accepted:
            result = dict(item)
            result.update(id=_normalize_item_id(row["record"]), count=bounded)
            if row["name"]:
                result["name"] = row["name"]
            accepted[key] = result
            kept.append(result)
        else:
            accepted[key]["count"] += bounded
    if reasons:
        print(f"[AI CORE SECURITY] Bounded {direction} item transfer for {npc_name}: {reasons}")
    return kept, reasons


def explicit_item_tag_counts(reply_text: str) -> tuple[int, int]:
    """Count raw requested and offered tags before the legacy parser filters them."""
    text = str(reply_text or "")
    return len(_REQUEST_TAG_RE.findall(text)), len(_GIVE_TAG_RE.findall(text))


def validate_trade_proposals(requested_items, offered_items, request_data, *,
                             npc_name="NPC", explicit_counts=(0, 0)):
    """Accept only a complete, finite, single-direction proposal, never a partial trade."""
    reasons = []
    if explicit_counts != (0, 0) and explicit_counts != (len(requested_items), len(offered_items)):
        reasons.append("malformed, blocked, or duplicate explicit item tag")
    if requested_items and offered_items:
        reasons.append("mixed request/offer unsupported")
    player_data = request_data.get("player_data")
    target_data = request_data.get("target_data")
    req, req_reasons = bound_item_transfers(requested_items,
        player_data.get("inventory") if isinstance(player_data, dict) else None,
        npc_name=npc_name, direction="requested")
    offer, offer_reasons = bound_item_transfers(offered_items,
        target_data.get("inventory") if isinstance(target_data, dict) else None,
        npc_name=npc_name, direction="offered")
    reasons.extend(req_reasons + offer_reasons)
    if len(req) != len(requested_items) or len(offer) != len(offered_items):
        reasons.append("duplicate or unresolvable inventory identity")
    if reasons:
        print(f"[AI CORE SECURITY] Rejected full item proposal for {npc_name}: {reasons}")
        return [], [], reasons
    return req, offer, []


def _parse_item_tags(tag_pattern: str, reply_text: str) -> list[tuple[str, int]]:
    """Parse ``[TAG: count item]``, ``[TAG: item, count]``, or ``[TAG: item]`` tags."""
    items: list[tuple[str, int]] = []
    raw_matches = re.findall(
        r"\[\s*(?:" + tag_pattern + r")\s*:\s*([^\]]+?)\s*\]",
        reply_text,
        re.IGNORECASE,
    )
    for raw_arg in raw_matches:
        arg = raw_arg.strip()
        if not arg:
            continue
        # Native inventory uses eight-digit FormIDs; explicit FormID,count wins
        # over the legacy count-first syntax when both fields are numeric.
        m_form_count = re.fullmatch(r"((?:0[xX])?[0-9A-Fa-f]{8})\s*[:,]\s*(\d+)", arg)
        if m_form_count:
            item_name, count_text = m_form_count.groups()
            norm_id = _normalize_item_id(item_name)
            count = _positive_count(count_text)
            if count > 0 and not any(it[0] == norm_id for it in items):
                items.append((norm_id, count))
            continue
        # Pattern 1: Count first: [TAG: 10 Caps001] or [TAG: 10, Caps001]
        m_count_first = re.match(r"^(\d+)[\s,:]+(.+)$", arg)
        if m_count_first:
            count = _positive_count(m_count_first.group(1))
            item_name = m_count_first.group(2)
        else:
            # Pattern 2: Item first: [TAG: item_id, count] / [TAG: item_id: count] / [TAG: item_id count] / [TAG: item_id]
            m_item_count = re.match(r"^(.+?)(?:\s*[,:]\s*|\s+)(\d+)$", arg)
            if m_item_count:
                item_name = m_item_count.group(1)
                count = _positive_count(m_item_count.group(2))
            else:
                item_name = arg
                count = 1
        norm_id = _normalize_item_id(item_name)
        if norm_id and count > 0 and not any(it[0] == norm_id for it in items):
            items.append((norm_id, count))
    return items


def process_npc_action_tags(
    reply_text: str,
    npc_name: str = "",
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract item transfer tags and single-pass engine action tags from *reply_text*.

    Returns ``(cleaned_reply, engine_actions, requested_items, offered_items)``.
    Protected quest items and major artifacts are blocked and logged.
    """
    if not reply_text:
        return "", [], [], []

    cleaned = str(reply_text)
    speaker = npc_name or "NPC"

    offered_items: list[dict[str, Any]] = []
    parsed_give = _parse_item_tags(_GIVE_TAG_PATTERN, cleaned)
    for item_id, count in parsed_give:
        if is_protected_quest_item(item_id):
            print(
                f"[AI CORE SECURITY] Blocked attempt by {speaker} to give "
                f"protected quest item/artifact: {item_id}"
            )
            continue
        offered_items.append({"id": item_id, "count": count})
    cleaned = _GIVE_TAG_RE.sub("", cleaned).strip()

    requested_items: list[dict[str, Any]] = []
    parsed_request = _parse_item_tags(_REQUEST_TAG_PATTERN, cleaned)
    for item_id, count in parsed_request:
        if is_protected_quest_item(item_id):
            print(
                f"[AI CORE SECURITY] Blocked attempt by {speaker} to request "
                f"protected quest item/artifact: {item_id}"
            )
            continue
        requested_items.append({"id": item_id, "count": count})
    cleaned = _REQUEST_TAG_RE.sub("", cleaned).strip()

    cleaned, engine_actions = parse_engine_action_tags(cleaned)
    if engine_actions:
        print(f"[AI CORE ACTION TAGS] Extracted single-pass engine actions for {speaker}: {engine_actions}")

    return cleaned, engine_actions, requested_items, offered_items


SERVICE_ACTIONS: tuple[str, ...] = ("heal", "train_skill")

# New Vegas reputations (REPU, FalloutNV.esm; form IDs from the local ESM dump). [FAME]/[INFAMY] move only the
# speaker's own faction's reputation, or the town they stand in. Order: most specific words first.
REPUTATIONS: dict[str, str] = {
    "000F43DE": "NCR", "000F43DD": "Caesar's Legion", "0011E662": "Brotherhood of Steel", "0011989B": "Great Khans",
    "000FFAE8": "Boomers", "00124AD1": "Followers of the Apocalypse", "001558E6": "Powder Gangers",
    "00118F61": "The Strip", "00116F16": "White Glove Society", "00129A7A": "Freeside", "00104C22": "Goodsprings",
    "00129A79": "Novac", "000F2406": "Primm",
}
_REPUTATION_WORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("white glove",), "00116F16"), (("powder gang",), "001558E6"), (("follower",), "00124AD1"),
    (("boomer",), "000FFAE8"), (("great khan", "khans"), "0011989B"), (("brotherhood",), "0011E662"),
    (("legion", "caesar", "frumentarii"), "000F43DD"), (("ncr", "ranger", "trooper", "new california"), "000F43DE"),
    (("omerta", "chairmen", "chairman", "securitron", "mr. house", "the strip", "strip"), "00118F61"),
    (("kings", "freeside"), "00129A7A"),
)
_TOWN_REPUTATIONS: tuple[tuple[str, str], ...] = (
    ("goodsprings", "00104C22"), ("primm", "000F2406"), ("novac", "00129A79"), ("freeside", "00129A7A"),
    ("the strip", "00118F61"), ("new vegas", "00118F61"),
)


def resolve_reputation(speaker: dict[str, Any] | None, cell: str = "") -> str | None:
    """The reputation form ID a [FAME]/[INFAMY] from this speaker affects, or None."""
    traits = _speaker_traits(speaker)
    for words, rep in _REPUTATION_WORDS:
        if any(w in traits for w in words):
            return rep
    low_cell = str(cell or "").lower()
    for word, rep in _TOWN_REPUTATIONS:
        if word in low_cell:
            return rep
    return None
# ModPCSkill/ModPCS [Actor Value, Amount, no ref] and these skill names are in the exe (2026-11-30).
SKILL_AVS: dict[str, str] = {'barter': 'Barter', 'energy weapons': 'EnergyWeapons', 'energyweapons': 'EnergyWeapons', 'explosives': 'Explosives', 'guns': 'Guns', 'lockpick': 'Lockpick', 'lockpicking': 'Lockpick', 'medicine': 'Medicine', 'melee weapons': 'MeleeWeapons', 'melee': 'MeleeWeapons', 'meleeweapons': 'MeleeWeapons', 'repair': 'Repair', 'science': 'Science', 'sneak': 'Sneak', 'speech': 'Speech', 'survival': 'Survival', 'unarmed': 'Unarmed'}  # heal: Cmd_RestoreActorValue_Execute, falloutnv-1.4.0.525 0x005BE080 (high, reviewed)

# Services a speaker may perform with a tag (Morrowind parity). Only what this game's plugin can
# actually do is kept; the rest is dropped with a logged reason so the game never claims a fake heal.
_HEALER_HINTS = ("healer", "priest", "priestess", "doctor", "medic", "physician", "apothecary", "alchemist",
                 "temple", "church", "chaplain", "monk", "surgeon", "nurse")
_LAW_HINTS = ("guard", "sheriff", "security", "captain", "jarl", "steward", "legion", "watch", "magistrate",
              "thieves guild")


def _speaker_traits(speaker: dict[str, Any] | None) -> str:
    if not isinstance(speaker, dict):
        return ""
    parts: list[Any] = [speaker.get("class"), speaker.get("name"), speaker.get("race")]
    for fac in speaker.get("factions") or []:
        parts.append(fac.get("name") if isinstance(fac, dict) else fac)
    return " ".join(str(p or "") for p in parts).lower()


def resolve_skill(name: Any) -> str | None:
    """Map a spoken skill name to this game's actor-value name (verified against the game exe)."""
    key = " ".join(str(name or "").replace("_", " ").split()).lower().strip(" .!'\"")
    if not key:
        return None
    if key in SKILL_AVS:
        return SKILL_AVS[key]
    flat = key.replace(" ", "").replace("-", "")
    for alias, av in SKILL_AVS.items():
        if alias.replace(" ", "").replace("-", "") == flat or av.lower() == flat:
            return av
    return None


def validate_engine_actions(
    actions: list[dict[str, Any]],
    speaker: dict[str, Any] | None = None,
    cell: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    """Drop service actions this game cannot perform or this speaker cannot honestly offer.

    Returns ``(kept_actions, reasons_for_dropped)``.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    traits = _speaker_traits(speaker)
    for act in actions or []:
        if not isinstance(act, dict):
            continue
        kind = str(act.get("action") or "").lower()
        if kind == "reputation":
            rep = resolve_reputation(speaker, cell)
            if not rep:
                dropped.append("reputation: the speaker speaks for no New Vegas reputation here")
                continue
            kept.append(dict(act, rep_id=rep, rep_name=REPUTATIONS[rep], index=1 if act.get("index") else 0, value=1))
            continue
        if kind in ("heal", "pardon", "train_skill"):
            if kind not in SERVICE_ACTIONS:
                dropped.append(f"{kind}: not part of this game")
                continue
            if kind == "heal" and speaker is not None and traits and not any(h in traits for h in _HEALER_HINTS):
                dropped.append("heal: the speaker is not a healer")
                continue
            if kind == "pardon" and speaker is not None and not any(h in traits for h in _LAW_HINTS):
                dropped.append("pardon: only the law can clear a bounty")
                continue
            if kind == "train_skill":
                av = resolve_skill(act.get("skill"))
                if not av:
                    dropped.append(f"train_skill: no skill '{act.get('skill')}' in this game")
                    continue
                act = dict(act, skill_av=av)
        kept.append(dict(act))
    return kept, dropped
