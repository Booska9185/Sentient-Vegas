"""Lossless, engine-neutral normalization helpers.

The input payloads are deliberately treated as untrusted JSON-like mappings.
Every normalized record retains its source record, while the top-level result
retains the complete source payload.  This makes a missing sentient_core field
observable instead of silently dropping engine tracking data.
"""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any, Iterable, Mapping

from .contracts import (
    ADAPTER_VERSION,
    CONTRACT_NAME,
    CONTRACT_VERSION,
    EVENT_ENVELOPE_NAME,
    EVENT_ENVELOPE_VERSION,
)


_MISSING = object()

_SKILL_NAMES = {
    "block": "block",
    "armorer": "armorer",
    "mediumarmor": "medium_armor",
    "heavyarmor": "heavy_armor",
    "bluntweapon": "blunt_weapon",
    "longblade": "long_blade",
    "axe": "axe",
    "spear": "spear",
    "athletics": "athletics",
    "enchant": "enchant",
    "destruction": "destruction",
    "alteration": "alteration",
    "illusion": "illusion",
    "conjuration": "conjuration",
    "mysticism": "mysticism",
    "restoration": "restoration",
    "alchemy": "alchemy",
    "unarmored": "unarmored",
    "security": "security",
    "sneak": "sneak",
    "acrobatics": "acrobatics",
    "lightarmor": "light_armor",
    "shortblade": "short_blade",
    "marksman": "marksman",
    "mercantile": "mercantile",
    "speechcraft": "speechcraft",
    "handtohand": "hand_to_hand",
}

_ATTRIBUTE_NAMES = {
    "strength": "strength",
    "intelligence": "intelligence",
    "willpower": "willpower",
    "agility": "agility",
    "speed": "speed",
    "endurance": "endurance",
    "personality": "personality",
    "luck": "luck",
}


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _copy(value: Any) -> Any:
    return deepcopy(value)


def _first(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _engine_ids(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Keep all common engine/reference identifiers under one stable key."""

    ids: dict[str, Any] = {}
    for name, value in raw.items():
        if value is None:
            continue
        normalized = _key(name)
        if normalized in {
            "id",
            "recordid",
            "formid",
            "formidvalue",
            "refid",
            "referenceid",
            "baseid",
            "entityid",
            "actorid",
            "npcid",
            "creatureid",
            "cellid",
            "worldid",
            "saveid",
            "sessionid",
            "requestid",
            "eventid",
        } or normalized.endswith("formid"):
            ids[str(name)] = _copy(value)
    return ids


def _canonical_mapping(raw: Any, aliases: Mapping[str, str]) -> Any:
    if not isinstance(raw, Mapping):
        return _copy(raw)
    result: dict[str, Any] = {}
    for name, value in raw.items():
        result[aliases.get(_key(name), str(name))] = _copy(value)
    return result


def _normalize_stat(value: Any) -> Any:
    if not isinstance(value, Mapping):
        return _copy(value)
    result: dict[str, Any] = {}
    current = _first(value, "current", "value", "modified")
    base = _first(value, "base", "max", "maximum")
    if current is not None:
        result["current"] = _copy(current)
    if base is not None:
        result["base"] = _copy(base)
    return result or _copy(value)


def _normalize_vitals(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    result: dict[str, Any] = {}
    for name in ("health", "magicka", "fatigue"):
        if name in raw:
            result[name] = _normalize_stat(raw[name])
    return result or None


def _normalize_items(raw: Any) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        values: Iterable[Any] = raw.values()
    elif isinstance(raw, (list, tuple)):
        values = raw
    else:
        values = [raw]
    result: list[dict[str, Any]] = []
    for item in values:
        source = item if isinstance(item, Mapping) else {"id": item, "name": item}
        item_id = _first(source, "id", "recordId", "formId", "item_id", "itemId")
        result.append(
            {
                "id": _copy(item_id),
                "name": _copy(_first(source, "name", "display_name", "displayName", default=item_id)),
                "count": _copy(_first(source, "count", "quantity", "amount")),
                "slot": _copy(_first(source, "slot", "equipment_slot", "equipmentSlot")),
                "equipped": _copy(_first(source, "equipped", "is_equipped", "isEquipped")),
                "description": _copy(_first(source, "description", "desc")),
                "cost": _copy(_first(source, "cost", "magicka_cost", "magickaCost")),
                "effects": _copy(source.get("effects")),
                "engine_ids": _engine_ids(source),
                "source_payload": _copy(source),
            }
        )
    return result


def _normalize_magic(actor: Mapping[str, Any]) -> dict[str, Any]:
    spell_source = _first(actor, "known_spells", "spells")
    powers_source = actor.get("powers")
    passive_source = _first(actor, "passive_abilities", "abilities")
    present = any(key in actor for key in (
        "known_spells", "spells", "powers", "passive_abilities", "abilities", "active_magic",
    ))
    if not present:
        return {"spells": None, "powers": None, "passive_abilities": None}
    return {
        "spells": _normalize_items(spell_source),
        "powers": _normalize_items(powers_source),
        "passive_abilities": _normalize_items(passive_source),
    }


def _normalize_factions(raw: Any) -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    values: list[tuple[Any, Any]] = []
    if isinstance(raw, Mapping):
        values = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        values = [(None, value) for value in raw]
    else:
        values = [(None, raw)]

    result: list[dict[str, Any]] = []
    for key, value in values:
        source = value if isinstance(value, Mapping) else {"value": value}
        text = value if isinstance(value, str) else None
        name = _first(source, "name", "faction", "faction_name", default=key)
        rank = _first(source, "rank_index", "rankIndex", "rank", "index")
        rank_name = _first(source, "rank_name", "rankName")
        if rank_name is None and isinstance(rank, str) and not rank.strip().isdigit():
            rank_name = rank
        if text:
            match = re.match(r"^(.*?)\s*\((.*?)\)\s*$", text)
            if match:
                name, rank_name = match.group(1), match.group(2)
            else:
                name = text
        result.append(
            {
                "id": _copy(_first(source, "id", "faction_id", "factionId")),
                "name": _copy(name),
                "rank": _copy(rank),
                "rank_name": _copy(rank_name),
                "reputation": _copy(_first(source, "reputation", "rep")),
                "engine_ids": _engine_ids(source),
                "source_payload": _copy(value),
            }
        )
    return result


def _record_list(raw: Any) -> list[Any] | None:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        return list(raw.values())
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return [raw]


def _normalize_quests(raw: Mapping[str, Any]) -> Any:
    value = _first(raw, "quests", "quest_state", "questState")
    records = _record_list(value)
    if records is None:
        return None
    return [
        {
            "value": _copy(record),
            "id": _copy(_first(record, "id", "quest_id", "questId")) if isinstance(record, Mapping) else None,
            "name": _copy(_first(record, "name", "title", "quest_name", "questName")) if isinstance(record, Mapping) else None,
            "status": _copy(_first(record, "status", "state")) if isinstance(record, Mapping) else None,
            "stage": _copy(_first(record, "stage", "index")) if isinstance(record, Mapping) else None,
            "source_payload": _copy(record),
        }
        for record in records
    ]


def _normalize_journal_entries(value: Any) -> list[dict[str, Any]] | None:
    records = _record_list(value)
    if records is None:
        return None
    return [
        {
            "value": _copy(record),
            "quest_id": _copy(_first(record, "quest_id", "questId", "id")) if isinstance(record, Mapping) else None,
            "index": _copy(_first(record, "index", "stage")) if isinstance(record, Mapping) else None,
            "text": _copy(_first(record, "text", "entry", "journal_text")) if isinstance(record, Mapping) else _copy(record),
            "source_payload": _copy(record),
        }
        for record in records
    ]


def _normalize_journal(raw: Mapping[str, Any]) -> Any:
    value = _first(raw, "journal", "journal_entries", "journalEntries", "quest_journal")
    if value is None:
        return None
    if isinstance(value, Mapping):
        entries = _first(value, "entries", "journal_entries", "journalTextEntries", default=value)
        topics = _first(value, "topics")
        return {"entries": _normalize_journal_entries(entries), "topics": _normalize_collection(topics)}
    return {"entries": _normalize_journal_entries(value), "topics": None}


def _normalize_collection(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        return {
            str(key): {
                "value": _copy(value),
                "source_payload": _copy(value),
            }
            for key, value in raw.items()
        }
    if isinstance(raw, (list, tuple)):
        return [
            {
                "value": _copy(value),
                "source_payload": _copy(value),
            }
            for value in raw
        ]
    return [{"value": _copy(raw), "source_payload": _copy(raw)}]


def _normalize_location(raw: Mapping[str, Any]) -> dict[str, Any]:
    cell = _first(raw, "active_cell", "activeCell", "cell", "cell_name", "cellName")
    location = raw.get("location")
    location_map = _mapping(location)
    if location_map:
        cell = _first(location_map, "name", "cell", "cell_name", default=cell)
    result = {
        "cell": _copy(cell),
        "cell_id": _copy(_first(raw, "cell_id", "cellId")),
        "grid": _copy(_first(raw, "grid", "cell_grid")),
        "position": _normalize_position(raw),
    }
    if location_map:
        result["source_payload"] = _copy(location_map)
    return result


def _normalize_dialogue(raw: Mapping[str, Any]) -> Any:
    value = _first(raw, "dialogue", "dialogue_event", "dialogueEvent", "conversation")
    if value is None:
        return None
    if not isinstance(value, Mapping):
        return _copy(value)
    return {
        "actor_id": _copy(_first(value, "actor_id", "actorId", "speaker_id", "speakerId", "npc_id", "npcId")),
        "actor": _copy(_first(value, "actor", "speaker", "npc", "npc_name")),
        "topic": _copy(_first(value, "topic", "topic_name", "topicName")),
        "text": _copy(_first(value, "text", "reply", "response")),
        "type": _copy(_first(value, "type", "dialogue_type", "dialogueType")),
        "source_payload": _copy(value),
    }


def _normalize_environmental_events(raw: Any) -> Any:
    records = _record_list(raw)
    if records is None:
        return None
    return [
        {
            "type": _copy(_first(record, "type", "event_type", "eventType")) if isinstance(record, Mapping) else None,
            "cell": _copy(_first(record, "cell", "cell_name", "cellName")) if isinstance(record, Mapping) else None,
            "weather": _copy(record.get("weather")) if isinstance(record, Mapping) else None,
            "cause": _copy(_first(record, "cause", "reason")) if isinstance(record, Mapping) else None,
            "entity_id": _copy(_first(record, "entity_id", "entityId", "actor_id", "actorId")) if isinstance(record, Mapping) else None,
            "source_payload": _copy(record),
        }
        for record in records
    ]


def _normalize_position(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    position = _mapping(raw.get("position"))
    source = position or raw
    values = {axis: _first(source, axis) for axis in ("x", "y", "z")}
    if all(value is None for value in values.values()):
        return None
    return values


def _normalize_los(raw: Mapping[str, Any]) -> Any:
    value = _first(raw, "line_of_sight", "lineOfSight", "los", "has_line_of_sight", "hasLOS")
    if value is None:
        return None
    if isinstance(value, Mapping):
        return {
            "available": _copy(_first(value, "available", "is_available")),
            "target_id": _copy(_first(value, "target_id", "targetId", "id")),
            "has_line_of_sight": _copy(_first(value, "has_line_of_sight", "hasLOS", "visible")),
            "visible": _copy(_first(value, "visible", "has_line_of_sight", "hasLOS")),
            "raycast": _copy(value.get("raycast")),
            "source": _copy(value.get("source")),
            "source_payload": _copy(value),
        }
    return {"has_line_of_sight": _copy(value)}


def _normalize_detection(raw: Mapping[str, Any]) -> Any:
    value = _first(raw, "detection", "detection_state", "detectionState", "detected", "is_detected", "isDetected", "player_detected", "isPlayerDetected")
    if value is None:
        return None
    if isinstance(value, Mapping):
        return {
            "available": _copy(_first(value, "available", "is_available")),
            "target_id": _copy(_first(value, "target_id", "targetId", "id")),
            "detected": _copy(_first(value, "detected", "is_detected", "isDetected")),
            "distance": _copy(value.get("distance")),
            "source": _copy(value.get("source")),
            "source_payload": _copy(value),
        }
    return {"detected": _copy(value)}


# Derived hearing uses the earshot the legacy daemon already applies to player
# speech (handle_player_speak). An engine-provided hearing value always wins.
HEARING_RANGE_UNITS = 1500.0


def _distance_units(raw: Mapping[str, Any]) -> float | None:
    value = raw.get("distance")
    if value is None and isinstance(raw.get("detection"), Mapping):
        value = raw["detection"].get("distance")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_hearing(raw: Mapping[str, Any]) -> dict[str, Any]:
    explicit = _first(
        raw,
        "hearing", "hearing_possible", "hearingPossible",
        "can_hear_player", "canHearPlayer", "hears_player", "audible",
    )
    if isinstance(explicit, Mapping):
        explicit = _first(explicit, "possible", "hearing_possible", "value")
    if explicit is not None:
        return {"possible": bool(explicit), "source": "engine"}
    distance = _distance_units(raw)
    if distance is None:
        return {"possible": None, "source": "unknown"}
    return {
        "possible": distance <= HEARING_RANGE_UNITS,
        "source": "derived_legacy_earshot",
        "range": HEARING_RANGE_UNITS,
        "distance": distance,
    }


def _normalize_entity(raw: Any, *, default_kind: str | None = None) -> dict[str, Any]:
    source = raw if isinstance(raw, Mapping) else {"id": raw, "name": raw}
    stats = _mapping(source.get("stats")) or {}
    type_value = _first(source, "entity_type", "entityType", "type", "kind", default=default_kind)
    type_text = str(type_value or "").lower()
    if "creature" in type_text:
        kind = "creature"
    elif "npc" in type_text or "actor" in type_text:
        kind = "npc"
    elif "player" in type_text:
        kind = "player"
    elif type_value is None:
        kind = default_kind
    else:
        kind = "object"

    dead_value = _first(source, "is_dead", "isDead", "dead", "alive")
    if "dead" in type_text or "corpse" in type_text:
        alive = False
    elif dead_value is not None:
        alive = not dead_value if _key("dead") in {_key("is_dead"), _key("isDead"), _key("dead")} else dead_value
        if "alive" in source:
            alive = bool(source["alive"])
    else:
        health = _normalize_vitals(source).get("health") if _normalize_vitals(source) else None
        current = health.get("current") if isinstance(health, Mapping) else None
        alive = current > 0 if isinstance(current, (int, float)) else None

    actor_stats = dict(stats)
    actor_stats.update({key: value for key, value in source.items() if key in {
        "health", "magicka", "fatigue", "attributes", "skills", "race", "gender", "class", "level", "disposition",
    }})
    vitals = _normalize_vitals(actor_stats)
    gender = _first(source, "gender", default=stats.get("gender"))
    if isinstance(gender, str):
        gender = gender.lower()
    return {
        "id": _copy(_first(source, "id", "recordId", "record_id", "formId", "form_id", "entity_id", "actor_id")),
        "name": _copy(_first(source, "name", "display_name", "displayName")),
        "kind": kind,
        "alive": alive,
        "race": _copy(_first(source, "race", default=stats.get("race"))),
        "gender": _copy(gender),
        "class": _copy(_first(source, "class", default=stats.get("class"))),
        "level": _copy(_first(source, "level", default=stats.get("level"))),
        "disposition": _copy(_first(source, "disposition", default=stats.get("disposition"))),
        "cell": _copy(_first(source, "cell", "cell_name", default=stats.get("cell"))),
        "position": _normalize_position(source),
        "distance": _copy(_first(source, "distance")),
        "proximity": _copy(_first(source, "proximity")),
        "vitals": vitals,
        "attributes": _canonical_mapping(_first(source, "attributes", default=stats.get("attributes")), _ATTRIBUTE_NAMES),
        "skills": _canonical_mapping(_first(source, "skills", default=stats.get("skills")), _SKILL_NAMES),
        "factions": _normalize_factions(_first(source, "factions", "faction", default=stats.get("factions"))),
        "inventory": _normalize_items(_first(source, "inventory", default=stats.get("inventory"))),
        "equipment": _normalize_items(_first(source, "equipped_gear", "equipment", default=stats.get("equipment"))),
        "magic": _normalize_magic(source),
        "line_of_sight": _normalize_los(source),
        "detection": _normalize_detection(source),
        "hearing": _normalize_hearing(source),
        "engine_ids": _engine_ids(source),
        "source_payload": _copy(raw),
    }


def _player_payload(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    player = _mapping(raw.get("player"))
    if player is not None:
        return player
    player_data = _mapping(raw.get("player_data"))
    if player_data is not None:
        return player_data
    return {}


def _nearby_payload(raw: Mapping[str, Any]) -> list[Any]:
    result: list[Any] = []
    # Both engines report actor telemetry and static cell references.  They are
    # all nearby entities in the shared observation contract; source records
    # remain attached to each normalized entity as well.
    for key in ("nearby_entities", "nearby_actors", "cell_objects", "nearby"):
        value = raw.get(key)
        if value is None:
            continue
        if isinstance(value, list):
            result.extend(value)
        elif isinstance(value, tuple):
            result.extend(value)
        else:
            result.append(value)
    return result


def _target_payload(raw: Mapping[str, Any]) -> Any:
    value = _first(raw, "target", "target_data", "active_target")
    return value if isinstance(value, Mapping) and value else None


def _event_type(raw: Mapping[str, Any], requested: str | None) -> str:
    if requested:
        return requested
    value = _first(raw, "event_type", "eventKind", "kind", "type")
    if isinstance(value, str) and value in {
        "observation", "dialogue", "journal", "location", "equipment", "inventory", "magic", "combat", "death", "environmental", "world",
    }:
        return value
    command = str(raw.get("command", "")).lower()
    text = str(raw.get("event", raw.get("text", ""))).lower()
    if command == "record_dialogue" or any(token in raw for token in ("reply", "prompt")):
        return "dialogue"
    if "journal" in text or "quest" in text:
        return "journal"
    if any(token in text for token in ("died", "death", "killed", "drowned")):
        return "death"
    if any(token in text for token in ("spell", "magic", "power", "ability")):
        return "magic"
    if any(token in text for token in ("equipped", "unequipped")):
        return "equipment"
    if any(token in text for token in ("traveled", "entered", "cell")):
        return "location"
    return "world"


def _provenance(
    *,
    engine: str,
    adapter: str,
    payload_kind: str,
    raw: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    supplied = dict(metadata or {})
    return {
        "engine": engine,
        "adapter": adapter,
        "adapter_version": supplied.pop("adapter_version", ADAPTER_VERSION),
        "payload_kind": payload_kind,
        "engine_version": supplied.pop("engine_version", _first(raw, "engine_version", "engineVersion")),
        "world_id": _first(raw, "world_id", "worldId"),
        "source_metadata": _copy(supplied),
    }


def normalize_observation(
    raw_payload: Mapping[str, Any],
    *,
    engine: str,
    adapter: str,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    raw = dict(raw_payload)
    player_raw = _player_payload(raw)
    target_raw = _target_payload(raw)
    nearby_raw = _nearby_payload(raw)
    player = _normalize_entity(player_raw, default_kind="player")
    player["kind"] = "player"
    player["bounty"] = _copy(_first(player_raw, "bounty"))
    player["reputation"] = _copy(_first(player_raw, "reputation"))
    player["is_sneaking"] = _copy(_first(player_raw, "is_sneaking", "isSneaking", "sneaking"))

    target = _normalize_entity(target_raw) if target_raw is not None else None
    nearby = [_normalize_entity(item) for item in nearby_raw]
    location = _normalize_location(raw)
    if location["cell"] is None:
        location["cell"] = player.get("cell")

    quests = _normalize_quests(raw)
    if quests is None and player_raw:
        quests = _normalize_quests(player_raw)
    journal = _normalize_journal(raw) or _normalize_journal(player_raw)
    dialogue = _normalize_dialogue(raw)
    combat = _copy(_first(raw, "combat", "combat_state", "combatState", "combat_event", "combatEvent"))
    death = _copy(_first(raw, "death", "death_state", "deathState", "death_event", "deathEvent"))
    environmental_events = _normalize_environmental_events(
        _first(raw, "environmental_events", "environment_events", "environmentEvents")
    )
    environment = _copy(raw.get("environment"))
    if environment is None:
        environment = {
            "custom_mod_info": _copy(raw.get("custom_mod_info")),
            "weather": _copy(_first(raw, "weather", default=player_raw.get("weather"))),
            "game_time": _copy(_first(raw, "game_time", "gameTime", default=player_raw.get("game_time"))),
            "ambient": _copy(raw.get("ambient")),
        }
        if all(value is None for value in environment.values()):
            environment = None
    elif isinstance(environment, dict):
        if environment.get("weather") is None:
            w_val = _first(raw, "weather", default=player_raw.get("weather"))
            if w_val is not None:
                environment["weather"] = _copy(w_val)
        if environment.get("game_time") is None:
            gt_val = _first(raw, "game_time", "gameTime", default=player_raw.get("game_time"))
            if gt_val is not None:
                environment["game_time"] = _copy(gt_val)

    observations = {
        "world": {
            "world_id": _copy(_first(raw, "world_id", "worldId")),
            "parent_world_id": _copy(_first(raw, "parent_world_id", "parentWorldId")),
            "session_id": _copy(_first(raw, "session_id", "sessionId")),
            "save_id": _copy(_first(raw, "save_id", "saveId")),
        },
        "location": location,
        "player": player,
        "target": target,
        "nearby_entities": nearby,
        "inventory": player["inventory"],
        "equipment": player["equipment"],
        "skills": player["skills"],
        "factions": player["factions"],
        "quests": quests,
        "journal": journal,
        "magic": player["magic"],
        "combat": combat,
        "death": death,
        "dialogue": dialogue,
        "line_of_sight": _normalize_los(raw),
        "detection": _normalize_detection(raw),
        "environmental_events": environmental_events,
        "environment": environment,
        "extensions": {
            "target_present": target_raw is not None,
            "nearby_count": len(nearby_raw),
            "nearby_objects": _copy(raw.get("cell_objects", [])),
        },
    }
    return {
        "contract": {"name": CONTRACT_NAME, "version": CONTRACT_VERSION},
        "provenance": _provenance(
            engine=engine,
            adapter=adapter,
            payload_kind="observation",
            raw=raw,
            metadata=metadata,
        ),
        "observations": observations,
        "source_payload": _copy(raw_payload),
    }


def normalize_event(
    raw_payload: Mapping[str, Any],
    *,
    engine: str,
    adapter: str,
    event_type: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    raw = dict(raw_payload)
    kind = _event_type(raw, event_type)
    player_data = _mapping(raw.get("player_data"))
    nearby = raw.get("nearby_entities")
    event_payload: dict[str, Any] = {
        "text": _copy(_first(raw, "event", "text", "message")),
        "actor": _copy(_first(raw, "actor", "npc", "npc_name")),
        "actor_id": _copy(_first(raw, "actor_id", "npc_id", "npcId")),
        "target": _copy(_first(raw, "target", "target_id", "targetId")),
        "prompt": _copy(raw.get("prompt")),
        "reply": _copy(raw.get("reply")),
        "topic": _copy(_first(raw, "topic", "topic_name", "topicName")),
        "combat": _copy(raw.get("combat")),
        "death": _copy(raw.get("death")),
        "line_of_sight": _normalize_los(raw),
        "detection": _normalize_detection(raw),
        "environmental_events": _normalize_environmental_events(
            _first(raw, "environmental_events", "environment_events", "environmentEvents")
        ),
        "source_payload": _copy(raw),
    }
    if player_data is not None or nearby is not None:
        observation_input: dict[str, Any] = {}
        if player_data is not None:
            observation_input["player"] = dict(player_data)
        if nearby is not None:
            observation_input["nearby_entities"] = _copy(nearby)
        for key in ("active_cell", "world_id", "target", "target_data", "environment", "line_of_sight", "detection"):
            if key in raw:
                observation_input[key] = _copy(raw[key])
        event_payload["observation"] = normalize_observation(
            observation_input,
            engine=engine,
            adapter=adapter,
            metadata=metadata,
        )

    event_id = _first(raw, "event_id", "eventId", "request_id", "requestId", "id")
    occurred_at = _first(raw, "occurred_at", "occurredAt", "timestamp", "captured_at", "capturedAt")
    event = {
        "event_id": _copy(event_id),
        "type": kind,
        "occurred_at": _copy(occurred_at),
        "world_id": _copy(_first(raw, "world_id", "worldId")),
        "payload": event_payload,
    }
    return {
        "contract": {"name": EVENT_ENVELOPE_NAME, "version": EVENT_ENVELOPE_VERSION},
        "provenance": _provenance(
            engine=engine,
            adapter=adapter,
            payload_kind="event",
            raw=raw,
            metadata=metadata,
        ),
        "event": event,
        "source_payload": _copy(raw_payload),
    }
