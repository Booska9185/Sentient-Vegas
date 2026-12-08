"""Build core snapshots and shadow scene decisions from canonical observations.

Read-only. Adapters have already normalized the engine payload; this module only
reshapes that record for the perception rules in ``perception.build_scene``. It
never sends anything to the game and never changes a legacy response.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from .models import EntityState, GameSnapshot
from .perception import build_scene
from .settings import read_setting

DEFAULT_MAX_NPCS = 5


def observations_from_canonical(canonical: Any) -> Optional[Dict[str, Any]]:
    """Return the observation block from an observation record or an event record.

    Observation commands store it at ``observations``. Dialogue events nest it at
    ``event.payload.observation.observations``.
    """
    if not isinstance(canonical, Mapping):
        return None
    observations = canonical.get("observations")
    if isinstance(observations, Mapping):
        return dict(observations)
    event = canonical.get("event")
    if isinstance(event, Mapping):
        payload = event.get("payload")
        if isinstance(payload, Mapping):
            nested = payload.get("observation")
            if isinstance(nested, Mapping) and isinstance(nested.get("observations"), Mapping):
                return dict(nested["observations"])
    return None


def _text(value: Any, fallback: str) -> str:
    text = "" if value is None else str(value).strip()
    return text or fallback


def _distance(entity: Mapping[str, Any]) -> Any:
    if entity.get("distance") is not None:
        return entity.get("distance")
    detection = entity.get("detection")
    if isinstance(detection, Mapping):
        return detection.get("distance")
    return None


def _entity_attributes(entity: Mapping[str, Any], *, addressed: bool = False) -> Dict[str, Any]:
    raw = {
        "alive": entity.get("alive"),
        "distance": _distance(entity),
        "cell": entity.get("cell"),
        "line_of_sight": entity.get("line_of_sight"),
        "detection": entity.get("detection"),
        # {"possible", "source"}: "engine" when the game reported it, otherwise
        # "derived_legacy_earshot" from distance, or "unknown" with no distance.
        "hearing": entity.get("hearing"),
    }
    if addressed:
        raw["addressed"] = True
    return {key: value for key, value in raw.items() if value is not None}


def _target_identity(entity: Mapping[str, Any]) -> Tuple[str, str]:
    return (
        _text(entity.get("id"), "").lower(),
        _text(entity.get("name"), "").lower(),
    )


def _matches_target(source: Mapping[str, Any], target_identity: Optional[Tuple[str, str]], target_distance: Any) -> bool:
    if target_identity is None:
        return False
    src_id, src_name = _target_identity(source)
    tgt_id, tgt_name = target_identity
    if not ((tgt_id and src_id == tgt_id) or (tgt_name and src_name == tgt_name)):
        return False
    # If the target already carried an explicit distance and this nearby record
    # is at a different distance, treat it as a separate actor with the same ID.
    src_dist = _distance(source)
    if target_distance is not None and src_dist is not None and target_distance != src_dist:
        return False
    return True


def snapshot_from_canonical(
    canonical: Any,
    *,
    timeline_id: str,
    event_sequence: int = 0,
) -> GameSnapshot:
    """Create a ``GameSnapshot`` from one canonical observation record.

    Entity IDs must be unique within a snapshot, but the engine reuses base record IDs
    (several guards can share one). Duplicate IDs get a ``#n`` suffix. Records that
    are identical to one already seen (for example, a target that also appears in
    the nearby list) are included once.
    """
    observations = observations_from_canonical(canonical)
    if observations is None:
        raise ValueError("canonical record has no observation block")

    location = observations.get("location") if isinstance(observations.get("location"), Mapping) else {}
    player = observations.get("player") if isinstance(observations.get("player"), Mapping) else {}
    cell = _text(location.get("cell") or player.get("cell"), "unknown")

    entities: List[EntityState] = [
        EntityState(
            entity_id="player",
            display_name=_text(player.get("name"), "Player"),
            kind="player",
            attributes=_entity_attributes(player),
        )
    ]
    used_ids: Set[str] = {"player"}
    seen_records: Set[str] = set()

    sources: List[Tuple[Mapping[str, Any], bool]] = []
    target = observations.get("target")
    target_identity: Optional[Tuple[str, str]] = None
    target_distance: Any = None
    nearby_list = [item for item in (observations.get("nearby_entities") or []) if isinstance(item, Mapping)]
    if isinstance(target, Mapping):
        merged_target = dict(target)
        target_identity = _target_identity(target)
        target_distance = _distance(target)
        for item in nearby_list:
            if _matches_target(item, target_identity, target_distance):
                for key, val in item.items():
                    if merged_target.get(key) is None and val is not None:
                        merged_target[key] = val
                break
        sources.append((merged_target, target.get("addressed") is not False))
    for item in nearby_list:
        if target_identity is not None and _matches_target(item, target_identity, target_distance):
            continue
        sources.append((item, False))

    for source, is_addressed in sources:
        record_key = json.dumps(source, sort_keys=True, default=str)
        if record_key in seen_records:
            continue
        seen_records.add(record_key)

        base = _text(source.get("id") or source.get("name"), "entity")
        entity_id = base
        suffix = 2
        while entity_id in used_ids:
            entity_id = f"{base}#{suffix}"
            suffix += 1
        used_ids.add(entity_id)

        entities.append(EntityState(
            entity_id=entity_id,
            display_name=_text(source.get("name"), entity_id),
            kind=_text(source.get("kind"), "unknown").lower(),
            attributes=_entity_attributes(source, addressed=is_addressed),
        ))

    return GameSnapshot(
        timeline_id=timeline_id,
        entities=tuple(entities),
        world_state={"cell": cell, "location": cell},
        event_sequence=event_sequence,
    )


SCENE_AUTHORITY_KEY = "SENTIENT_SCENE_AUTHORITY"


def read_scene_authority(environ: Mapping[str, str], env_path: str | Path | None = None) -> str:
    """Return ``"core"`` — the reimagined perception engine is always authoritative.

    Legacy rollback switches are removed per the Reimagined Vision; this helper is
    retained for API compatibility and always returns ``"core"``.
    """
    _ = (environ, env_path)
    return "core"


def gate_addressees(candidates: Any, core_scene: Any, *, allow_heard: bool = False) -> Tuple[list, str]:
    """Use the core's direct scene or audible actors to select responders.

    Returns ``(allowed, reason)``. Without a usable core decision the candidates
    pass through unchanged, so a failed shadow path never removes legacy behavior.
    Duplicate record IDs are matched by base ID, because the core suffixes them
    (``guard_01#2``) while the client sends the plain record ID.
    """
    candidates = list(candidates)
    if not isinstance(core_scene, Mapping) or "error" in core_scene or "reason" in core_scene:
        return candidates, "core decision unavailable; legacy candidates kept"
    if allow_heard:
        perception = core_scene.get("perception")
        if not isinstance(perception, Mapping) or not perception.get("heard_entity_ids"):
            return [], "no NPC heard the player; no direct addressee"
        allowed_ids = perception["heard_entity_ids"]
    else:
        if not core_scene.get("detected_player"):
            return [], "player not detected by any NPC; no direct addressee"
        allowed_ids = core_scene.get("npc_ids", [])
    allowed_bases = {str(npc_id).split("#", 1)[0] for npc_id in allowed_ids}
    allowed = [item for item in candidates if str(item.get("id")) in allowed_bases]
    mode = "audible" if allow_heard else "direct"
    return allowed, f"core {mode} scene: kept {len(allowed)} of {len(candidates)} candidates"


def shadow_scene(
    canonical: Any,
    *,
    timeline_id: str,
    max_npcs: int = DEFAULT_MAX_NPCS,
) -> Dict[str, Any]:
    """Return the core's scene decision for one canonical record.

    The result is JSON-serializable and is recorded beside the legacy response for
    comparison. It is not used to choose what the game receives.
    """
    snapshot = snapshot_from_canonical(canonical, timeline_id=timeline_id)
    scene = build_scene(snapshot, max_npcs=max_npcs)
    if not scene.npc_ids:
        mode = "none"
    elif scene.detected_player:
        mode = "direct"
    else:
        mode = "eavesdrop"
    perception = dict(scene.context.get("perception", {}))
    return {
        "scene_id": scene.scene_id,
        "mode": mode,
        "npc_ids": list(scene.npc_ids),
        "detected_player": scene.detected_player,
        "location_id": scene.location_id,
        "perception": perception,
        "entity_count": len(snapshot.entities) - 1,
    }
