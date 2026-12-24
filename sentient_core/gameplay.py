"""Player-facing gameplay switches shared by the daemon, the Web Control Panel and the xNVSE plugin.

Ported from Sentient Morrowind 4.2 (sentient_core/gameplay.py) for New Vegas. Every switch lives in `.env`
(editable from the Web Control Panel). The daemon reads them live on each request; the plugin reads the copy
written to `Data\\NVSE\\Plugins\\Sentient\\config\\gameplay.json`, refreshed when the daemon starts and whenever
settings are saved from the panel.

New Vegas is microphone-only (no typing box, no dialogue-menu chat topic), so Morrowind's TEXT_INPUT_ENABLED,
DIALOGUE_CHAT_VOICE and MWSE_TEXT_ENCODING switches do not exist here.

Defaults keep the mod behaving exactly as before, so a player who never opens the settings sees no change.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from . import name_generator
from .settings import ENV_FILE, read_setting

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

GAMEPLAY_SETTINGS: dict[str, dict[str, Any]] = {
    "MIC_TARGET_MODE": {
        "default": "open",
        "kind": "choice",
        "options": ["open", "look"],
        "label": "Microphone: who hears you",
        "help": "open = keep talking to your current partner (or whoever is nearest in front of you; say a name "
                "to pick someone). look = whoever is under your crosshair when you speak becomes your partner.",
    },
    "MIC_READY_ICON": {
        "default": "true",
        "kind": "bool",
        "label": "Mic-ready notice",
        "help": "Show a clear 'Listening...' notice only while your voice is actually being recorded.",
    },
    "SHOW_ACTIVE_NPC_NAME": {
        "default": "true",
        "kind": "bool",
        "label": "Show who you're talking to",
        "help": "Show the name of the person under your crosshair and of your conversation partner.",
    },
    "GENERATED_NAMES_ENABLED": {
        "default": "true",
        "kind": "bool",
        "label": "Generated NPC names",
        "help": "Give generic troopers, townsfolk, robots and creatures their own lore-friendly names. "
                "Turn off to keep the original names (e.g. 'NCR Trooper'), for example with another naming mod.",
    },
    "CREATURE_SPEECH": {
        "default": "all",
        "kind": "choice",
        "options": ["all", "sentient", "none"],
        "label": "Creature speech",
        "help": "Default all is ON: dogs, radroaches, bighorners, securitrons, and every other creature speak English. "
                "sentient = robots and intelligent creatures only. none = turn creature speech off.",
    },
    "VOICE_SPEED": {
        "default": "1.15",
        "kind": "choice",
        "options": ["0.9", "1.0", "1.1", "1.15", "1.2", "1.3", "1.4"],
        "label": "Voice speed",
        "help": "How fast NPCs speak. 1.15 is natural conversation; 1.0 is the slower pace of the game's own actors.",
    },
    "AI_REPLY_LANGUAGE": {
        "default": "English",
        "kind": "text",
        "label": "Language NPCs speak",
        "help": "The language NPCs answer in, e.g. English, Russian, German, French, Polish.",
    },
}

ENGINE_CONFIG_FILENAME = "gameplay.json"


def _env_path(env_path: Union[str, Path, None]) -> Path:
    return Path(env_path) if env_path else ENV_FILE


def _raw(key: str, env_path: Union[str, Path, None]) -> Optional[str]:
    return read_setting(key, env_path=_env_path(env_path))


def get(key: str, *, env_path: Union[str, Path, None] = None) -> str:
    """Current value of a gameplay switch, falling back to its default when unset or invalid."""
    meta = GAMEPLAY_SETTINGS[key]
    default = str(meta["default"])
    raw = _raw(key, env_path)
    if raw is None or not str(raw).strip():
        return default
    value = str(raw).strip()
    kind = meta["kind"]
    if kind == "bool":
        low = value.lower()
        if low in _TRUE_VALUES:
            return "true"
        if low in _FALSE_VALUES:
            return "false"
        return default
    if kind == "choice":
        options = [str(o) for o in meta.get("options", [])]
        return value if value in options else (value.lower() if value.lower() in options else default)
    return value


def is_on(key: str, *, env_path: Union[str, Path, None] = None) -> bool:
    return get(key, env_path=env_path) == "true"


def all_values(*, env_path: Union[str, Path, None] = None) -> dict[str, str]:
    return {key: get(key, env_path=env_path) for key in GAMEPLAY_SETTINGS}


def engine_config(*, env_path: Union[str, Path, None] = None) -> dict[str, Any]:
    """The subset of switches the xNVSE plugin needs, as plain JSON types."""
    return {
        "mic_target_mode": get("MIC_TARGET_MODE", env_path=env_path),
        "mic_ready_icon": is_on("MIC_READY_ICON", env_path=env_path),
        "show_active_npc_name": is_on("SHOW_ACTIVE_NPC_NAME", env_path=env_path),
        "generated_names_enabled": is_on("GENERATED_NAMES_ENABLED", env_path=env_path),
        "creature_speech": get("CREATURE_SPEECH", env_path=env_path),
    }


def write_engine_config(config_dir: Union[str, Path], *, env_path: Union[str, Path, None] = None) -> Path:
    target_dir = Path(config_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / ENGINE_CONFIG_FILENAME
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(engine_config(env_path=env_path), indent=2), encoding="utf-8")
    tmp.replace(target)
    return target


# ── Creature speech ────────────────────────────────────────────────────────────────────────────────────
# Thinking creatures of the Mojave (and the Capital Wasteland under TTW). Everything else is an animal.
_TALKING_CREATURE_WORDS = (
    "super mutant", "supermutant", "nightkin", "mutant", "behemoth", "overlord", "brute", "master",
    "securitron", "protectron", "eyebot", "ed-e", "mister handy", "mr. handy", "mister gutsy", "mr. gutsy",
    "robobrain", "robo-brain", "sentry bot", "victor", "yes man", "liberty prime", "festus", "muggy",
    "lobotomite", "ghost people", "glowing one",
)
_TALKING_CREATURE_NAMES = {"lily", "marcus", "tabitha", "rex", "rhonda", "dog", "god", "fawkes", "uncle leo"}
_MINDLESS_WORDS = ("feral", "roamer", "reaver", "trog")


def _is_creature(entity_type: str) -> bool:
    return "creature" in str(entity_type or "").strip().lower()


def creature_can_talk(
    *,
    entity_type: str = "NPC",
    record_id: str = "",
    name: str = "",
    creature_type: str = "",
    mode: Optional[str] = None,
    env_path: Union[str, Path, None] = None,
) -> bool:
    """Whether an actor may speak under the CREATURE_SPEECH setting. NPCs always may."""
    if not _is_creature(entity_type):
        return True
    mode = (mode or get("CREATURE_SPEECH", env_path=env_path)).lower()
    if mode == "all":
        return True
    if mode == "none":
        return False
    clean_name = name_generator.strip_instance_number(str(name or "")).strip().lower()
    base = clean_name.split("(", 1)[0].strip()
    probe = f"{clean_name} {str(record_id or '').split('#', 1)[0].lower()} {str(creature_type or '').lower()}"
    if base in _TALKING_CREATURE_NAMES or name_generator.is_unique_canon_creature(base):
        return True
    if any(word in probe for word in _MINDLESS_WORDS):
        return False
    if any(word in probe for word in _TALKING_CREATURE_WORDS):
        return True
    category = name_generator.classify_creature_category(probe, creature_type)
    return category in ("robot", "mutant")


def filter_speaking_actors(actors: Any, *, env_path: Union[str, Path, None] = None) -> list:
    """Drop creatures that may not talk from a list of actor dicts (participants, candidates...)."""
    mode = get("CREATURE_SPEECH", env_path=env_path)
    if not isinstance(actors, list):
        return []
    if mode == "all":
        return list(actors)
    kept = []
    for actor in actors:
        if not isinstance(actor, Mapping):
            continue
        stats = actor.get("stats") if isinstance(actor.get("stats"), Mapping) else {}
        entity_type = str(actor.get("entity_type") or actor.get("entityType") or actor.get("type")
                          or stats.get("entity_type") or "NPC")
        if creature_can_talk(
            entity_type=entity_type,
            record_id=str(actor.get("id") or actor.get("record_id") or ""),
            name=str(actor.get("name") or ""),
            creature_type=str(actor.get("creature_type") or stats.get("creature_type") or ""),
            mode=mode,
        ):
            kept.append(actor)
    return kept


def voice_speed(*, env_path: Union[str, Path, None] = None) -> float:
    """XTTS speaking speed for every voiced line (VOICE_SPEED)."""
    try:
        return min(max(float(get("VOICE_SPEED", env_path=env_path)), 0.5), 2.0)
    except ValueError:
        return float(GAMEPLAY_SETTINGS["VOICE_SPEED"]["default"])


# ── Language ──────────────────────────────────────────────────────────────────────────────────────────
_XTTS_LANGUAGES = {
    "english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it", "portuguese": "pt",
    "polish": "pl", "turkish": "tr", "russian": "ru", "dutch": "nl", "czech": "cs", "arabic": "ar",
    "chinese": "zh-cn", "japanese": "ja", "hungarian": "hu", "korean": "ko", "hindi": "hi",
}


def reply_language(*, env_path: Union[str, Path, None] = None) -> str:
    return get("AI_REPLY_LANGUAGE", env_path=env_path).strip() or "English"


def is_english(*, env_path: Union[str, Path, None] = None) -> bool:
    return reply_language(env_path=env_path).strip().lower() in {"english", "en", "en-us", "en-gb"}


def xtts_language(*, env_path: Union[str, Path, None] = None) -> Optional[str]:
    """XTTS language code for the reply language, or None to keep the configured default."""
    lang = reply_language(env_path=env_path).strip().lower()
    if lang in _XTTS_LANGUAGES.values():
        return lang
    return _XTTS_LANGUAGES.get(lang)


def language_instruction(*, env_path: Union[str, Path, None] = None) -> str:
    """A prompt line asking for spoken text in the configured language, or '' for English."""
    if is_english(env_path=env_path):
        return ""
    lang = reply_language(env_path=env_path)
    return (
        f"\n\nLANGUAGE: Write every spoken line, reply and description in {lang}. Keep character names, "
        f"place names, and any required tags, labels or format keywords (such as [GIVE_ITEM: ...], "
        f"RESPONDING_NPC:, NONE, or JSON keys) exactly as instructed, untranslated."
    )


# ── Empty / sparse prop anti-hallucination (used by dialogue_context) ───────────
PROP_SPARSE_MAX = 2  # at or below this count, force the sparse lock


def prop_grounding_lines(allowed: list[str] | tuple[str, ...] | None = None) -> list[str]:
    """Structured allowed-props lock for prompts. Never invents telemetry entries.

    Empty or sparse nearby/cell object lists must refuse invented named props/furniture
    and push the model toward actors, combat, weather, work, and feeling instead.
    """
    props = [str(p).strip() for p in (allowed or ()) if str(p).strip()]
    if not props:
        return [
            "- Allowed props: (none)",
            "- EMPTY PROP LOCK: Do not invent named props, furniture, notes, holotapes, bottles, food, "
            "weapons, keys, scrap, containers, counters, or anything 'on the table/floor'. "
            "Prefer people present, combat, weather, work, and feelings only. Do not invent telemetry.",
        ]
    listed = "; ".join(props)
    lines = [
        f"- Allowed props: {listed}",
        "- PROP LOCK: Name a physical prop only if it appears in Allowed props above. "
        "Do not invent extra furniture, notes, holotapes, bottles, or clutter. Do not invent telemetry.",
    ]
    if len(props) <= PROP_SPARSE_MAX:
        lines.append(
            "- SPARSE PROP LOCK: Prop telemetry is thin. Prefer actors, combat, weather, and work over "
            "object talk; refuse any named prop or furniture not listed in Allowed props."
        )
    return lines
