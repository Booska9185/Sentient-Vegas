"""Structured perception only: no screenshots, image prompts, or vision calls."""
from __future__ import annotations

from uuid import uuid4

from .models import ConversationScene, EntityState, GameSnapshot, PerceptionState


def _flag(entity: EntityState, *names: str) -> bool:
    """Read scalar or structured engine perception without truthy-dict bugs."""

    for name in names:
        value = entity.attributes.get(name)
        if isinstance(value, dict):
            if value.get("available") is False:
                continue
            for key in ("visible", "has_line_of_sight", "detected", "possible", "value"):
                if value.get(key) is not None:
                    return bool(value[key])
            continue
        if value is not None:
            return bool(value)
    return False


def _distance(entity: EntityState) -> float:
    value = entity.attributes.get("distance", entity.attributes.get("distance_to_player", 999999.0))
    try:
        return float(value)
    except (TypeError, ValueError):
        return 999999.0


def build_scene(
    snapshot: GameSnapshot,
    *,
    max_npcs: int = 5,
    active_entity_ids: tuple[str, ...] = (),
) -> ConversationScene:
    """Create a bounded direct or eavesdrop scene from telemetry flags.

    LOS, hearing, and detection are read from adapter-provided structured
    attributes.  No image/screenshot data is accepted or forwarded.
    """
    if not 1 <= max_npcs <= 5:
        raise ValueError("max_npcs must be between 1 and 5")
    actors = [entity for entity in snapshot.entities if entity.kind.lower() not in {"player", "world"}]
    addressed = [entity for entity in actors if _flag(entity, "addressed")]
    visible = [entity for entity in actors if entity in addressed or _flag(entity, "line_of_sight", "visible", "can_see_player")]
    audible = [entity for entity in actors if entity in visible or _flag(entity, "can_hear_player", "audible", "hears_player", "hearing")]
    detected = [entity for entity in visible if entity in addressed or _flag(entity, "detects_player", "detected_player", "has_detected_player", "detection")]
    selected = set(active_entity_ids)
    pool = detected or visible or audible
    if selected:
        filtered = [entity for entity in pool if entity.entity_id in selected]
        if filtered:
            pool = filtered
    pool = sorted(pool, key=lambda item: (item not in addressed, _distance(item), item.entity_id))[:max_npcs]
    npc_ids = tuple(item.entity_id for item in pool)
    player_detected = bool(npc_ids) and all(
        item in addressed or _flag(item, "detects_player", "detected_player", "has_detected_player", "detection")
        for item in pool
    )
    perception = PerceptionState(
        observer_entity_id="player",
        visible_entity_ids=tuple(item.entity_id for item in visible),
        detected_entity_ids=tuple(item.entity_id for item in detected),
        heard_entity_ids=tuple(item.entity_id for item in audible),
        location_id=str(snapshot.world_state.get("cell", snapshot.world_state.get("location", "unknown"))),
    )
    return ConversationScene(
        scene_id=str(uuid4()), player_id="player", npc_ids=npc_ids,
        detected_player=player_detected,
        location_id=perception.location_id,
        context={"timeline_id": snapshot.timeline_id, "perception": perception.to_dict(), "vision": False},
    )

