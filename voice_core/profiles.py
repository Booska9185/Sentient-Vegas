"""Deterministic Morrowind NPC voice-reference/profile resolution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .errors import VoiceConfigurationError


def normalize_identifier(value: object | None) -> str:
    """Normalize names and tags for case-insensitive deterministic lookup."""

    if value is None:
        return ""
    return "_".join(str(value).strip().casefold().split())


@dataclass(frozen=True)
class VoiceProfile:
    """A voice reference selection, never a synthesis-engine fallback."""

    profile_id: str
    reference_id: str
    reference_path: Path | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not self.profile_id.strip():
            raise VoiceConfigurationError("voice profile_id is required")
        if not self.reference_id.strip():
            raise VoiceConfigurationError("voice reference_id is required")


@dataclass(frozen=True)
class NPCVoiceIdentity:
    """Game identity fields used by voice-reference resolution."""

    named_npc: str | None = None
    race: str | None = None
    gender: str | None = None
    creature_type: str | None = None
    archetype: str | None = None
    is_ghost: bool = False
    is_undead: bool = False
    is_robot: bool = False

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "NPCVoiceIdentity":
        def flag(name: str) -> bool:
            value = values.get(name, False)
            return value is True or str(value).strip().casefold() in {"1", "true", "yes", "on"}

        return cls(
            named_npc=values.get("named_npc", values.get("npc_name", values.get("name"))) and str(values.get("named_npc", values.get("npc_name", values.get("name")))),
            race=values.get("race") and str(values["race"]),
            gender=values.get("gender") and str(values["gender"]),
            creature_type=values.get("creature_type") and str(values["creature_type"]),
            archetype=values.get("archetype") and str(values["archetype"]),
            is_ghost=flag("is_ghost") or flag("ghost"),
            is_undead=flag("is_undead") or flag("undead"),
            is_robot=flag("is_robot") or flag("robot"),
        )

    def effective_archetype(self) -> str:
        explicit = normalize_identifier(self.archetype)
        if explicit in {"ghost", "undead", "robot"}:
            return explicit
        if self.is_ghost:
            return "ghost"
        if self.is_undead:
            return "undead"
        if self.is_robot:
            return "robot"
        creature = normalize_identifier(self.creature_type)
        return creature if creature in {"ghost", "undead", "robot"} else ""


@dataclass(frozen=True)
class VoiceProfileSelection:
    profile: VoiceProfile
    matched_by: str
    is_generic_fallback: bool = False


def _profile(value: VoiceProfile | str) -> VoiceProfile:
    if isinstance(value, VoiceProfile):
        return value
    normalized = normalize_identifier(value)
    if not normalized:
        raise VoiceConfigurationError("mapped voice profile cannot be empty")
    return VoiceProfile(profile_id=normalized, reference_id=normalized)


class VoiceProfileResolver:
    """Resolve named, archetype, creature, race/gender, and generic profiles."""

    def __init__(
        self,
        *,
        named_profiles: Mapping[str, VoiceProfile | str] | None = None,
        archetype_profiles: Mapping[str, VoiceProfile | str] | None = None,
        creature_gender_profiles: Mapping[tuple[str, str] | str, VoiceProfile | str] | None = None,
        creature_profiles: Mapping[str, VoiceProfile | str] | None = None,
        race_gender_profiles: Mapping[tuple[str, str] | str, VoiceProfile | str] | None = None,
        race_profiles: Mapping[str, VoiceProfile | str] | None = None,
        generic_profile: VoiceProfile | str = VoiceProfile("morrowind.generic", "morrowind.generic"),
    ) -> None:
        self.named_profiles = self._normalize_single(named_profiles)
        self.archetype_profiles = self._normalize_single(archetype_profiles)
        self.creature_profiles = self._normalize_single(creature_profiles)
        self.race_profiles = self._normalize_single(race_profiles)
        self.creature_gender_profiles = self._normalize_pair(creature_gender_profiles)
        self.race_gender_profiles = self._normalize_pair(race_gender_profiles)
        self.generic_profile = _profile(generic_profile)

    @staticmethod
    def _normalize_single(values: Mapping[str, VoiceProfile | str] | None) -> dict[str, VoiceProfile]:
        return {normalize_identifier(key): _profile(value) for key, value in (values or {}).items() if normalize_identifier(key)}

    @staticmethod
    def _normalize_pair(values: Mapping[tuple[str, str] | str, VoiceProfile | str] | None) -> dict[tuple[str, str], VoiceProfile]:
        result: dict[tuple[str, str], VoiceProfile] = {}
        for key, value in (values or {}).items():
            if isinstance(key, tuple):
                pair = tuple(normalize_identifier(part) for part in key)
            else:
                parts = [normalize_identifier(part) for part in str(key).replace("/", ":").split(":", 1)]
                pair = tuple(parts) if len(parts) == 2 else ()
            if len(pair) == 2 and all(pair):
                result[(pair[0], pair[1])] = _profile(value)
        return result

    def resolve(self, identity: NPCVoiceIdentity | Mapping[str, object]) -> VoiceProfileSelection:
        if not isinstance(identity, NPCVoiceIdentity):
            identity = NPCVoiceIdentity.from_mapping(identity)
        name = normalize_identifier(identity.named_npc)
        if name and name in self.named_profiles:
            return VoiceProfileSelection(self.named_profiles[name], "named_npc")

        archetype = identity.effective_archetype()
        if archetype and archetype in self.archetype_profiles:
            return VoiceProfileSelection(self.archetype_profiles[archetype], "archetype")

        creature = normalize_identifier(identity.creature_type)
        gender = normalize_identifier(identity.gender)
        if creature and gender and (creature, gender) in self.creature_gender_profiles:
            return VoiceProfileSelection(self.creature_gender_profiles[(creature, gender)], "creature_gender")
        if creature and creature in self.creature_profiles:
            return VoiceProfileSelection(self.creature_profiles[creature], "creature_type")

        race = normalize_identifier(identity.race)
        if race and gender and (race, gender) in self.race_gender_profiles:
            return VoiceProfileSelection(self.race_gender_profiles[(race, gender)], "race_gender")
        if race and race in self.race_profiles:
            return VoiceProfileSelection(self.race_profiles[race], "race")

        return VoiceProfileSelection(self.generic_profile, "generic", is_generic_fallback=True)

    def resolve_profile(self, identity: NPCVoiceIdentity | Mapping[str, object]) -> VoiceProfile:
        """Convenience form returning only the selected reference profile."""

        return self.resolve(identity).profile
