"""Validated, provider-neutral seeds for names, factions, and organic quests."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from .models import ValidationError
from .name_generator import generate_lore_name


class NameRegistry:
    """Stable names for generic actors, deterministic per world and entity."""

    def __init__(self, reserved: Mapping[str, str] | None = None) -> None:
        self._by_entity = dict(reserved or {})
        self._used_raw: set[str] = {
            str(value) for value in self._by_entity.values() if str(value).strip()
        }

    def assign(
        self,
        entity_id: str,
        *,
        kind: str = "npc",
        race: str = "caucasian",
        role: str = "citizen",
        seed: str = "",
        gender: str = "",
    ) -> str:
        if entity_id in self._by_entity:
            return self._by_entity[entity_id]
        if kind.casefold() not in {"npc", "creature", "robot", "construct", "feral", "mutant"}:
            raise ValidationError("name registry only assigns actor identities")
        name = generate_lore_name(
            f"{entity_id}|{seed}|{role}",
            race=race if kind.casefold() == "npc" else kind,
            gender=gender,
            role=role,
            used_names=self._used_raw,
            append_role=False,
        )
        self._by_entity[entity_id] = name
        self._used_raw.add(name)
        return name

    def to_dict(self) -> dict[str, str]:
        return dict(self._by_entity)


@dataclass(frozen=True)
class FactionSeed:
    faction_id: str
    name: str
    values: tuple[str, ...]
    goals: tuple[str, ...]
    relations: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.faction_id.strip() or not self.name.strip() or not self.values or not self.goals:
            raise ValidationError("faction seeds require an id, name, values, and goals")
        if any(not item.strip() for item in (*self.values, *self.goals)):
            raise ValidationError("faction seed entries cannot be blank")


@dataclass(frozen=True)
class QuestSeed:
    quest_id: str
    title: str
    giver_entity_id: str
    objectives: tuple[str, ...]
    faction_id: str | None = None
    status: str = "offered"
    motivation: str = ""
    known_facts: tuple[str, ...] = ()
    unknown_facts: tuple[str, ...] = ()
    stakes: str = ""
    location: str = ""
    possible_outcomes: tuple[str, ...] = ()
    player_involvement: str = ""
    memory_consequences: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not all(value.strip() for value in (self.quest_id, self.title, self.giver_entity_id)):
            raise ValidationError("quest seeds require an id, title, and giver")
        if not self.objectives or any(not item.strip() for item in self.objectives):
            raise ValidationError("quest seeds require non-empty objectives")
        if self.status not in {"offered", "active", "completed", "failed"}:
            raise ValidationError("invalid quest seed status")
        for field_name, values in (
            ("known_facts", self.known_facts),
            ("unknown_facts", self.unknown_facts),
            ("possible_outcomes", self.possible_outcomes),
            ("memory_consequences", self.memory_consequences),
        ):
            if not isinstance(values, (list, tuple)) or any(not str(item).strip() for item in values):
                raise ValidationError("%s must contain only non-empty strings" % field_name)

    def to_dict(self) -> dict[str, object]:
        return {
            "quest_id": self.quest_id,
            "title": self.title,
            "giver_entity_id": self.giver_entity_id,
            "objectives": list(self.objectives),
            "faction_id": self.faction_id,
            "status": self.status,
            "motivation": self.motivation,
            "known_facts": list(self.known_facts),
            "unknown_facts": list(self.unknown_facts),
            "stakes": self.stakes,
            "location": self.location,
            "possible_outcomes": list(self.possible_outcomes),
            "player_involvement": self.player_involvement,
            "memory_consequences": list(self.memory_consequences),
        }

