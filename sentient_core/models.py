"""Typed, provider-neutral domain models used by the reimagined core."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple


class ValidationError(ValueError):
    """Raised when a domain object cannot represent a valid core value."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("%s must be a non-empty string" % field_name)
    return value


def _nonnegative(value: int, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValidationError("%s must be a non-negative integer" % field_name)
    return value


def _finite_unit(value: float, field_name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0.0 <= float(value) <= 1.0:
        raise ValidationError("%s must be between 0 and 1" % field_name)
    return float(value)


def _mapping(value: Mapping[str, Any], field_name: str) -> Dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError("%s must be a mapping" % field_name)
    copied = dict(value)
    try:
        json.dumps(copied, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValidationError("%s must contain JSON-serializable values" % field_name) from exc
    return copied


def _strings(values: Sequence[str], field_name: str) -> Tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValidationError("%s must be a sequence" % field_name)
    result = tuple(_text(value, field_name + " item") for value in values)
    if len(result) != len(set(result)):
        raise ValidationError("%s must not contain duplicates" % field_name)
    return result


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class EventEnvelope:
    event_id: str
    timeline_id: str
    event_type: str
    payload: Mapping[str, Any]
    sequence: Optional[int] = None
    occurred_at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _text(self.event_id, "event_id")
        _text(self.timeline_id, "timeline_id")
        _text(self.event_type, "event_type")
        if self.sequence is not None:
            _nonnegative(self.sequence, "sequence")
            if self.sequence == 0:
                raise ValidationError("sequence must be positive when supplied")
        _text(self.occurred_at, "occurred_at")
        object.__setattr__(self, "payload", _mapping(self.payload, "payload"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timeline_id": self.timeline_id,
            "event_type": self.event_type,
            "payload": dict(self.payload),
            "sequence": self.sequence,
            "occurred_at": self.occurred_at,
        }

    def to_json(self) -> str:
        return _json(self.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EventEnvelope":
        return cls(
            event_id=value["event_id"],
            timeline_id=value["timeline_id"],
            event_type=value["event_type"],
            payload=value["payload"],
            sequence=value.get("sequence"),
            occurred_at=value.get("occurred_at", utc_now()),
        )

    @classmethod
    def from_json(cls, value: str) -> "EventEnvelope":
        return cls.from_dict(json.loads(value))


@dataclass(frozen=True)
class EntityState:
    entity_id: str
    display_name: str
    kind: str
    attributes: Mapping[str, Any] = field(default_factory=dict)
    version: int = 0

    def __post_init__(self) -> None:
        _text(self.entity_id, "entity_id")
        _text(self.display_name, "display_name")
        _text(self.kind, "kind")
        _nonnegative(self.version, "version")
        object.__setattr__(self, "attributes", _mapping(self.attributes, "attributes"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "display_name": self.display_name,
            "kind": self.kind,
            "attributes": dict(self.attributes),
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EntityState":
        return cls(
            entity_id=value["entity_id"],
            display_name=value["display_name"],
            kind=value["kind"],
            attributes=value.get("attributes", {}),
            version=value.get("version", 0),
        )


@dataclass(frozen=True)
class GameSnapshot:
    timeline_id: str
    entities: Tuple[EntityState, ...] = ()
    world_state: Mapping[str, Any] = field(default_factory=dict)
    event_sequence: int = 0

    def __post_init__(self) -> None:
        _text(self.timeline_id, "timeline_id")
        if not isinstance(self.entities, (list, tuple)):
            raise ValidationError("entities must be a sequence")
        entities = tuple(self.entities)
        if any(not isinstance(entity, EntityState) for entity in entities):
            raise ValidationError("entities must contain EntityState values")
        if len({entity.entity_id for entity in entities}) != len(entities):
            raise ValidationError("entities must not contain duplicate entity IDs")
        object.__setattr__(self, "entities", entities)
        object.__setattr__(self, "world_state", _mapping(self.world_state, "world_state"))
        _nonnegative(self.event_sequence, "event_sequence")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timeline_id": self.timeline_id,
            "entities": [entity.to_dict() for entity in self.entities],
            "world_state": dict(self.world_state),
            "event_sequence": self.event_sequence,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "GameSnapshot":
        return cls(
            timeline_id=value["timeline_id"],
            entities=tuple(EntityState.from_dict(item) for item in value.get("entities", [])),
            world_state=value.get("world_state", {}),
            event_sequence=value.get("event_sequence", 0),
        )


@dataclass(frozen=True)
class PerceptionState:
    observer_entity_id: str
    visible_entity_ids: Tuple[str, ...] = ()
    detected_entity_ids: Tuple[str, ...] = ()
    heard_entity_ids: Tuple[str, ...] = ()
    location_id: Optional[str] = None

    def __post_init__(self) -> None:
        _text(self.observer_entity_id, "observer_entity_id")
        object.__setattr__(self, "visible_entity_ids", _strings(self.visible_entity_ids, "visible_entity_ids"))
        object.__setattr__(self, "detected_entity_ids", _strings(self.detected_entity_ids, "detected_entity_ids"))
        object.__setattr__(self, "heard_entity_ids", _strings(self.heard_entity_ids, "heard_entity_ids"))
        if self.location_id is not None:
            _text(self.location_id, "location_id")

    def detects(self, entity_id: str) -> bool:
        return entity_id in self.detected_entity_ids

    def to_dict(self) -> Dict[str, Any]:
        return {
            "observer_entity_id": self.observer_entity_id,
            "visible_entity_ids": list(self.visible_entity_ids),
            "detected_entity_ids": list(self.detected_entity_ids),
            "heard_entity_ids": list(self.heard_entity_ids),
            "location_id": self.location_id,
        }


@dataclass(frozen=True)
class ConversationScene:
    scene_id: str
    player_id: str
    npc_ids: Tuple[str, ...]
    detected_player: bool
    location_id: Optional[str] = None
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.scene_id, "scene_id")
        _text(self.player_id, "player_id")
        npc_ids = _strings(self.npc_ids, "npc_ids")
        if len(npc_ids) > 5:
            raise ValidationError("a conversation scene may contain at most 5 NPCs")
        if self.player_id in npc_ids:
            raise ValidationError("player_id must not also appear in npc_ids")
        object.__setattr__(self, "npc_ids", npc_ids)
        if not isinstance(self.detected_player, bool):
            raise ValidationError("detected_player must be a boolean")
        if self.location_id is not None:
            _text(self.location_id, "location_id")
        object.__setattr__(self, "context", _mapping(self.context, "context"))

    @property
    def mode(self) -> str:
        return "participant" if self.detected_player else "eavesdrop"

    @property
    def participant_ids(self) -> Tuple[str, ...]:
        if self.detected_player:
            return self.npc_ids + (self.player_id,)
        return self.npc_ids

    @property
    def player_is_participant(self) -> bool:
        return self.detected_player

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scene_id": self.scene_id,
            "player_id": self.player_id,
            "npc_ids": list(self.npc_ids),
            "detected_player": self.detected_player,
            "location_id": self.location_id,
            "context": dict(self.context),
            "mode": self.mode,
            "participant_ids": list(self.participant_ids),
        }


@dataclass(frozen=True)
class DialogueTurn:
    turn_id: str
    scene_id: str
    speaker_id: str
    text: str
    turn_index: int
    listener_ids: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text(self.turn_id, "turn_id")
        _text(self.scene_id, "scene_id")
        _text(self.speaker_id, "speaker_id")
        _text(self.text, "text")
        _nonnegative(self.turn_index, "turn_index")
        object.__setattr__(self, "listener_ids", _strings(self.listener_ids, "listener_ids"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "scene_id": self.scene_id,
            "speaker_id": self.speaker_id,
            "text": self.text,
            "turn_index": self.turn_index,
            "listener_ids": list(self.listener_ids),
        }


@dataclass(frozen=True)
class MemoryRecord:
    memory_id: str
    entity_id: str
    timeline_id: str
    kind: str
    content: str
    importance: float = 0.5
    source_event_id: Optional[str] = None
    version: int = 0

    def __post_init__(self) -> None:
        _text(self.memory_id, "memory_id")
        _text(self.entity_id, "entity_id")
        _text(self.timeline_id, "timeline_id")
        _text(self.kind, "kind")
        _text(self.content, "content")
        object.__setattr__(self, "importance", _finite_unit(self.importance, "importance"))
        if self.source_event_id is not None:
            _text(self.source_event_id, "source_event_id")
        _nonnegative(self.version, "version")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "entity_id": self.entity_id,
            "timeline_id": self.timeline_id,
            "kind": self.kind,
            "content": self.content,
            "importance": self.importance,
            "source_event_id": self.source_event_id,
            "version": self.version,
        }


@dataclass(frozen=True)
class TimelineCheckpoint:
    checkpoint_id: str
    timeline_id: str
    name: str
    sequence: int
    kind: str
    metadata: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _text(self.checkpoint_id, "checkpoint_id")
        _text(self.timeline_id, "timeline_id")
        _text(self.name, "name")
        _nonnegative(self.sequence, "sequence")
        if self.kind not in ("save", "quicksave"):
            raise ValidationError("kind must be 'save' or 'quicksave'")
        object.__setattr__(self, "metadata", _mapping(self.metadata, "metadata"))
        _text(self.created_at, "created_at")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "timeline_id": self.timeline_id,
            "name": self.name,
            "sequence": self.sequence,
            "kind": self.kind,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class BioBatchJob:
    job_id: str
    entity_id: str
    entity_version: int
    job_type: str
    priority: str = "background"
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.job_id, "job_id")
        _text(self.entity_id, "entity_id")
        _nonnegative(self.entity_version, "entity_version")
        if self.job_type not in ("bio", "relationship", "memory"):
            raise ValidationError("job_type must be bio, relationship, or memory")
        if self.priority not in ("interactive", "background"):
            raise ValidationError("priority must be interactive or background")
        object.__setattr__(self, "payload", _mapping(self.payload, "payload"))

    @property
    def dedupe_key(self) -> Tuple[str, int, str]:
        return self.entity_id, self.entity_version, self.job_type

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "entity_id": self.entity_id,
            "entity_version": self.entity_version,
            "job_type": self.job_type,
            "priority": self.priority,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class ActionExtension:
    """Typed future extension point; no gameplay action execution is included."""

    action_type: str
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.action_type, "action_type")
        object.__setattr__(self, "parameters", _mapping(self.parameters, "parameters"))

    def to_dict(self) -> Dict[str, Any]:
        return {"action_type": self.action_type, "parameters": dict(self.parameters)}


@dataclass(frozen=True)
class ResponseMetadata:
    request_id: str
    provider: str
    model: str
    deterministic: bool = True

    def __post_init__(self) -> None:
        _text(self.request_id, "request_id")
        _text(self.provider, "provider")
        _text(self.model, "model")
        if not isinstance(self.deterministic, bool):
            raise ValidationError("deterministic must be a boolean")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "provider": self.provider,
            "model": self.model,
            "deterministic": self.deterministic,
        }


@dataclass(frozen=True)
class StructuredResponse:
    response_id: str
    kind: str
    status: str
    payload: Mapping[str, Any]
    metadata: ResponseMetadata
    actions: Tuple[ActionExtension, ...] = ()
    error: Optional[str] = None

    def __post_init__(self) -> None:
        _text(self.response_id, "response_id")
        _text(self.kind, "kind")
        if self.status not in ("ok", "error"):
            raise ValidationError("status must be ok or error")
        if not isinstance(self.metadata, ResponseMetadata):
            raise ValidationError("metadata must be ResponseMetadata")
        object.__setattr__(self, "payload", _mapping(self.payload, "payload"))
        if not isinstance(self.actions, (list, tuple)) or any(not isinstance(item, ActionExtension) for item in self.actions):
            raise ValidationError("actions must contain ActionExtension values")
        object.__setattr__(self, "actions", tuple(self.actions))
        if self.error is not None:
            _text(self.error, "error")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "response_id": self.response_id,
            "kind": self.kind,
            "status": self.status,
            "payload": dict(self.payload),
            "metadata": self.metadata.to_dict(),
            "actions": [action.to_dict() for action in self.actions],
            "error": self.error,
        }


@dataclass(frozen=True)
class DialogueResponse:
    response_id: str
    scene_id: str
    speaker_id: str
    text: str
    metadata: ResponseMetadata
    memory_ids: Tuple[str, ...] = ()
    actions: Tuple[ActionExtension, ...] = ()
    status: str = "ok"

    def __post_init__(self) -> None:
        _text(self.response_id, "response_id")
        _text(self.scene_id, "scene_id")
        _text(self.speaker_id, "speaker_id")
        _text(self.text, "text")
        if not isinstance(self.metadata, ResponseMetadata):
            raise ValidationError("metadata must be ResponseMetadata")
        object.__setattr__(self, "memory_ids", _strings(self.memory_ids, "memory_ids"))
        if not isinstance(self.actions, (list, tuple)) or any(not isinstance(item, ActionExtension) for item in self.actions):
            raise ValidationError("actions must contain ActionExtension values")
        object.__setattr__(self, "actions", tuple(self.actions))
        if self.status not in ("ok", "error"):
            raise ValidationError("status must be ok or error")

    def to_structured(self) -> StructuredResponse:
        return StructuredResponse(
            response_id=self.response_id,
            kind="dialogue",
            status=self.status,
            payload={
                "scene_id": self.scene_id,
                "speaker_id": self.speaker_id,
                "text": self.text,
                "memory_ids": list(self.memory_ids),
            },
            metadata=self.metadata,
            actions=self.actions,
        )

    def to_dict(self) -> Dict[str, Any]:
        return self.to_structured().to_dict()


@dataclass(frozen=True)
class BatchItemResponse:
    entity_id: str
    entity_version: int
    job_type: str
    result: Mapping[str, Any]

    def __post_init__(self) -> None:
        _text(self.entity_id, "entity_id")
        _nonnegative(self.entity_version, "entity_version")
        if self.job_type not in ("bio", "relationship", "memory"):
            raise ValidationError("job_type must be bio, relationship, or memory")
        object.__setattr__(self, "result", _mapping(self.result, "result"))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "entity_version": self.entity_version,
            "job_type": self.job_type,
            "result": dict(self.result),
        }


@dataclass(frozen=True)
class BatchResponse:
    response_id: str
    items: Tuple[BatchItemResponse, ...]
    metadata: ResponseMetadata
    status: str = "ok"

    def __post_init__(self) -> None:
        _text(self.response_id, "response_id")
        if not isinstance(self.items, (list, tuple)) or any(not isinstance(item, BatchItemResponse) for item in self.items):
            raise ValidationError("items must contain BatchItemResponse values")
        object.__setattr__(self, "items", tuple(self.items))
        if not isinstance(self.metadata, ResponseMetadata):
            raise ValidationError("metadata must be ResponseMetadata")
        if self.status not in ("ok", "error"):
            raise ValidationError("status must be ok or error")

    def to_structured(self) -> StructuredResponse:
        return StructuredResponse(
            response_id=self.response_id,
            kind="batch",
            status=self.status,
            payload={"items": [item.to_dict() for item in self.items]},
            metadata=self.metadata,
        )

    def to_dict(self) -> Dict[str, Any]:
        return self.to_structured().to_dict()
