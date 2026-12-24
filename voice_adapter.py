"""New Vegas voice boundary: Whisper input and cloned XTTS output only.

Each generated line receives a unique source basename so a queued response can
never read a later line that reused a rotating voice slot.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Callable, Optional

from voice_core import (
    VoiceConfigurationError,
    VoicePipelineConfig,
    VoiceServiceUnavailableError,
    normalize_transcript,
)
from fnv_target_descriptor import FNV_TARGET
from sentient_core.http_local import urlopen_local

_ROOT = Path(os.environ.get("SENTIENT_GAME_ROOT") or Path(__file__).resolve().parent)
_vad_lib = _ROOT / "voice_core" / "_webrtc"
if _vad_lib.is_dir() and str(_vad_lib) not in sys.path:
    sys.path.append(str(_vad_lib))
_capture_context = threading.local()
_STARTED_AT = time.time()
# The game writes the plugin log under Data\; through MO2 (with python blacklisted, as for Sentient Morrowind)
# that write lands in the MO2 instance's overwrite folder instead.
_PLUGIN_LOGS = (
    _ROOT / "FalloutNVAIChat.log",
    _ROOT / "Data" / "NVSE" / "Plugins" / "Sentient" / "FalloutNVAIChat.log",
    Path(os.environ.get("LOCALAPPDATA", "")) / "ModOrganizer" / "Fallout New Vegas" / "overwrite" / "NVSE" / "Plugins" / "Sentient"
    / "FalloutNVAIChat.log",
)


def _engine_loads_ee() -> bool:
    """True when this game session's FOSE plugin pointed the engine at the meshes' "Ee" morph.

    Then .lip channel 5 works natively and fo3_lip must not remap it. Any doubt (no plugin activity since
    this backend started, unreadable log, patch refused) returns False, which keeps the remap: safe either way.
    """
    try:
        logs = [p for p in _PLUGIN_LOGS if p.is_file()]
        if not logs:
            return False
        newest = max(logs, key=lambda p: p.stat().st_mtime)
        if newest.stat().st_mtime < _STARTED_AT:
            return False
        with newest.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 65536))
            tail = fh.read().decode("utf-8", "ignore")
    except OSError:
        return False
    session = tail.rfind("FalloutNVAIChat loading")
    return session >= 0 and "FaceGen E morph fixed" in tail[session:]


VOICE_CONFIG: dict[str, object] = {
    "enabled": True,
    "mic_enabled": True,
    "tts_enabled": True,
    "provider": "xtts",
    "volume": 1.0,
}
_config: VoicePipelineConfig | None = None
_recording_lock = threading.RLock()
_recording_path: Path | None = None
_MCI_ALIAS = "sentientMic"
_VOICE_SLOT_COUNT = 64
_cancel_listen_event = threading.Event()


def _silent_wav_bytes(sample_rate: int = 24000, duration_ms: int = 40) -> bytes:
    import io
    num_samples = max(1, int(sample_rate * duration_ms / 1000))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * num_samples)
    return buf.getvalue()


def ensure_voice_slots() -> Path:
    """Pre-seed the fixed voice slot files the FOSE plugin plays, so their paths always exist."""
    output_dir = _ROOT / "Data" / "Sound" / "sentient_voice" / "generated"
    output_dir.mkdir(parents=True, exist_ok=True)
    placeholder = _silent_wav_bytes()
    for idx in range(_VOICE_SLOT_COUNT):
        slot_file = output_dir / f"voice_slot_{idx:02d}.wav"
        if not slot_file.is_file() or slot_file.stat().st_size < 44:
            try:
                slot_file.write_bytes(placeholder)
            except OSError:
                pass
    return output_dir

# Speaker clips are built on the player's machine by tools/voice-clone/build_voices_fallout.py from their own
# voice archives: fnv_<voicetype>.wav (New Vegas + DLC) and, with Tale of Two Wastelands, fo3_<voicetype>.wav.
# This port picks the clip itself and sends the clone server its full path, so the shared server's
# other-game fallbacks (Morrowind/Oblivion voices) can never be used for a New Vegas NPC.
_CREATURE_VOICES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("liberty prime",), "robotlibertyprime"),
    (("yes man",), "robotyesman"),
    (("victor",), "robotvictor"),
    (("ed-e", "ede", "eyebot", "enclave radio"), "robotede"),
    (("rex",), "robotuniquerex"),
    (("mister gutsy", "mr. gutsy", "gutsy"), "robotmistergutsy"),
    (("mister handy", "mr. handy", "handy", "wadsworth", "andy", "festus"), "robotmisterhandy"),
    (("protectron", "deputy weld", "securitron"), "robotprotectron"),
    (("sentry bot", "sentrybot", "turret"), "robotsentrybot"),
    (("robobrain", "robo-brain"), "robotrobobrain"),
    (("nightkin",), "creaturelowintsm"),
    (("lily",), "creatureuniquelily"),
    (("marcus",), "creatureuniquemarcus"),
    (("super mutant", "supermutant", "brute", "overlord", "behemoth", "centaur", "mutie", "fawkes", "uncle leo"), "creaturesupermutant"),
    (("lobotomite",), "nvdlc03lobotomitevoicemale"),
    (("feral", "glowing one", "reaver", "roamer", "trog"), "malegenericghoul"),
)

_SPEAKER_FAMILIES = ("fnv", "fo3")
_SPEAKER_CACHE_LOCK = threading.Lock()
_SPEAKER_CACHE: tuple[float, Optional[Path], frozenset[str]] = (0.0, None, frozenset())
_NO_CLIPS_WARNED = False


def _speakers_dir() -> Optional[Path]:
    """The voice-clone speakers folder (env override, the game's tools folder, or the dev workspace)."""
    env = os.environ.get("XTTS_SPEAKERS_DIR") or ""
    clone = os.environ.get("VOICE_CLONE_DIR") or ""
    for cand in (Path(env) if env else None, Path(clone) / "speakers" if clone else None,
                 _ROOT / "tools" / "voice-clone" / "speakers", _ROOT.parent / "tools" / "voice-clone" / "speakers"):
        if cand is not None and cand.is_dir():
            return cand
    return None


def _speaker_stems() -> tuple[Optional[Path], frozenset[str]]:
    """(speakers dir, lower-case stems of fnv_/fo3_ clips); refreshed every 60 s so new clips are picked up."""
    global _SPEAKER_CACHE
    now = time.monotonic()
    with _SPEAKER_CACHE_LOCK:
        stamp, folder, stems = _SPEAKER_CACHE
        if folder is not None and now - stamp < 60.0:
            return folder, stems
        folder = _speakers_dir()
        found: set[str] = set()
        if folder is not None:
            try:
                for clip in folder.glob("*.wav"):
                    stem = clip.stem.lower()
                    if stem.startswith(("fnv_", "fo3_")):
                        found.add(stem)
            except OSError:
                pass
        _SPEAKER_CACHE = (now, folder, frozenset(found))
        return folder, _SPEAKER_CACHE[2]


def _family_order() -> tuple[str, str]:
    try:
        from sentient_core import game_lore
        if game_lore.current_region() == game_lore.CAPITAL:
            return ("fo3", "fnv")
    except Exception:
        pass
    return ("fnv", "fo3")


def _has_clip(key: str) -> bool:
    _, stems = _speaker_stems()
    return any(f"{fam}_{key}{suffix}" in stems for fam in _SPEAKER_FAMILIES for suffix in ("", "dc"))


def _clip_path(voice_name: str, gender: str = "m") -> Optional[str]:
    """Turn ``<family>_<voicetype>`` into the absolute path of the best existing New Vegas/Fallout 3 clip."""
    global _NO_CLIPS_WARNED
    folder, stems = _speaker_stems()
    if folder is None or not stems:
        if not _NO_CLIPS_WARNED:
            _NO_CLIPS_WARNED = True
            print("[FNV VOICE WARNING] No New Vegas voice clips found. Run tools\voice-clone\\setup_voice.py "
                  "(or build_voices_fallout.py) once; NPC lines stay subtitles-only until then.")
        return None
    raw = str(voice_name or "").strip().lower()
    key = raw.split("_", 1)[1] if raw.startswith(("fnv_", "fo3_")) else _sanitize_voice_key(raw)
    female = key.startswith("female") or str(gender or "").strip().lower() in ("f", "female")
    order = _family_order()
    candidates = [key]
    if "ghoul" in key:
        candidates.append("femalegenericghoul" if female else "malegenericghoul")
    if "child" in key or "kid" in key:
        candidates.append("femalechild01" if female else "malechild01")
    if "old" in key:
        candidates.append("femaleold01" if female else "maleold01")
    if key.startswith(("robot", "creature")):
        candidates.append("robotprotectron" if key.startswith("robot") else "creaturesupermutant")
    candidates += ["femaleadult01default", "femaleadult02"] if female else ["maleadult01default", "maleadult02"]
    # TTW renames Fallout 3 voice types with a "DC" suffix (MaleAdult02 -> MaleAdult02DC).
    suffixes = ("dc", "") if order[0] == "fo3" else ("", "dc")
    for cand in candidates:
        for fam in order:
            for suffix in suffixes:
                stem = f"{fam}_{cand}{suffix}"
                if stem in stems:
                    return str(folder / f"{stem}.wav")
    return None


_DATA_DIR = _ROOT / "sentient_data"
_VOICE_INDEX_LOCK = threading.Lock()
_VOICE_INDEX: tuple[dict[str, str], dict[str, str]] | None = None
_SPACED_DASH_RE = re.compile(r"\s+(?:--|—|–|-)\s+")
_MULTI_EXCLAIM_RE = re.compile(r"!{2,}")
_MULTI_QUEST_RE = re.compile(r"\?{2,}")
_MIXED_PUNCT_RE = re.compile(r"(?:\?!|!\?)+")
_ROLE_PAREN_RE = re.compile(r"\(([^()]+)\)\s*$")


def _prepare_tts_prosody_text(text: str) -> str:
    """Shape text punctuation for TTS prosody without altering clean sentences.

    The tokenizer turns dashes (``-``, ``–``, ``—``) into bare spaces, erasing dramatic
    breaks. Converting spaced dashes into commas preserves natural pauses while keeping
    hyphenated names (e.g. ``Mister-Handy``) intact.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("…", "...")
    cleaned = _SPACED_DASH_RE.sub(", ", cleaned)
    cleaned = _MIXED_PUNCT_RE.sub("?", cleaned)
    cleaned = _MULTI_EXCLAIM_RE.sub("!", cleaned)
    cleaned = _MULTI_QUEST_RE.sub("?", cleaned)
    return cleaned


def _sanitize_voice_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _voice_index() -> tuple[dict[str, str], dict[str, str]]:
    """(voice type formid -> editor id, npc formid/editor id/name -> voice type editor id) from sentient_data."""
    global _VOICE_INDEX
    if _VOICE_INDEX is not None:
        return _VOICE_INDEX
    with _VOICE_INDEX_LOCK:
        if _VOICE_INDEX is None:
            loaded = []
            for name in ("esm_voice_types.json", "esm_npc_voices.json"):
                try:
                    loaded.append(json.loads((_DATA_DIR / name).read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    loaded.append({})
            _VOICE_INDEX = (loaded[0], loaded[1])
        return _VOICE_INDEX


_TTW_VOICE_TYPES: Optional[dict[str, str]] = None


def _ttw_voice_types() -> dict[str, str]:
    global _TTW_VOICE_TYPES
    if _TTW_VOICE_TYPES is None:
        try:
            _TTW_VOICE_TYPES = json.loads((_DATA_DIR / "ttw_voice_types.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _TTW_VOICE_TYPES = {}
    return _TTW_VOICE_TYPES


def _voice_from_type(voice_type: str) -> Optional[str]:
    """Map a voice type editor ID (or its form ID) to a clone-server voice that has real lines."""
    vt = str(voice_type or "").strip()
    if not vt:
        return None
    by_formid, _ = _voice_index()
    if re.fullmatch(r"(?:0x)?[0-9a-fA-F]{1,8}", vt):
        fid = vt.lower().replace("0x", "").zfill(8)
        # New Vegas masters first; otherwise a Tale of Two Wastelands Fallout 3 voice type (matched on low 24 bits).
        vt = by_formid.get(fid, "") or _ttw_voice_types().get(fid[-6:], "")
    key = _sanitize_voice_key(vt)
    if not key:
        return None
    if _has_clip(key):
        return f"{FNV_TARGET.voice_clone_namespace}_{key}"
    female = key.startswith("female")
    if "ghoul" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_femalegenericghoul" if female else f"{FNV_TARGET.voice_clone_namespace}_malegenericghoul"
    if "child" in key or "kid" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_femalechild01" if female else f"{FNV_TARGET.voice_clone_namespace}_malechild01"
    if "old" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_femaleold01" if female else f"{FNV_TARGET.voice_clone_namespace}_maleold01"
    if "raider" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_femalegroupraider" if female else f"{FNV_TARGET.voice_clone_namespace}_malegroupraider"
    if "enclave" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_femalegroupenclave" if female else f"{FNV_TARGET.voice_clone_namespace}_malegroupenclave"
    if "talon" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_malegrouptaloncompany"
    if "supermutant" in key or "mutant" in key:
        return f"{FNV_TARGET.voice_clone_namespace}_creaturesupermutant"
    for words, voice in _CREATURE_VOICES:
        if any(_sanitize_voice_key(w) in key for w in words):
            return f"{FNV_TARGET.voice_clone_namespace}_{voice}"
    return f"{FNV_TARGET.voice_clone_namespace}_femaleadult01default" if female else f"{FNV_TARGET.voice_clone_namespace}_maleadult01default"


def _flag(values: dict[str, str], key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _resolve_speaker_name(
    race: str = "Caucasian",
    gender: str = "m",
    *,
    npc_name: Optional[str] = None,
    creature_key: Optional[str] = None,
    creature_type: Optional[str] = None,
    voice_type: Optional[str] = None,
    npc_id: Optional[str] = None,
) -> str:
    """Map an FNV actor onto the existing clone-server speaker namespace."""
    direct = _voice_from_type(voice_type or "")
    if direct:
        return direct
    _, npc_voice = _voice_index()
    low_gender = str(gender or "").strip().lower()
    explicit_female = low_gender in ("f", "female")
    explicit_male = low_gender in ("m", "male")
    low_name = " ".join(str(npc_name or "").strip().lower().split())
    id_probe = str(npc_id or "").strip().lower()
    if id_probe and id_probe in npc_voice:
        resolved = _voice_from_type(npc_voice[id_probe])
        if resolved:
            return resolved
    name_probes = [low_name, re.sub(r"\s*\([^()]*\)\s*$", "", low_name)]
    role = _ROLE_PAREN_RE.search(low_name)
    if role:
        role_text = role.group(1).strip()
        female_role = explicit_female
        for word in ("raider", "enclave", "talon"):
            if word in role_text:
                return _voice_from_type(("female" if female_role else "male") + "group" + word) or f"{FNV_TARGET.voice_clone_namespace}_maleadult01default"
        name_probes.append(role_text)
    for probe in name_probes:
        if probe and probe in npc_voice:
            vt_raw = npc_voice[probe]
            vt_low = str(vt_raw).strip().lower()
            if "unique" not in vt_low:
                if explicit_female and vt_low.startswith("male"):
                    continue
                if explicit_male and vt_low.startswith("female"):
                    continue
            return _voice_from_type(vt_raw) or (f"{FNV_TARGET.voice_clone_namespace}_femaleadult01default" if explicit_female else f"{FNV_TARGET.voice_clone_namespace}_maleadult01default")
    creature_probe = " ".join(p for p in (str(creature_key or "").lower(), low_name, str(race or "").lower(),
                                         str(creature_type or "").lower()) if p).replace("_", " ")
    for words, voice in _CREATURE_VOICES:
        if any(w in creature_probe for w in words):
            return f"{FNV_TARGET.voice_clone_namespace}_{voice}"
    female = explicit_female
    low_race = str(race or "").strip().lower().replace(" ", "")
    if "ghoul" in low_race:
        return f"{FNV_TARGET.voice_clone_namespace}_femalegenericghoul" if female else f"{FNV_TARGET.voice_clone_namespace}_malegenericghoul"
    if "child" in low_race:
        return f"{FNV_TARGET.voice_clone_namespace}_femalechild01" if female else f"{FNV_TARGET.voice_clone_namespace}_malechild01"
    if low_race.endswith("old"):
        return f"{FNV_TARGET.voice_clone_namespace}_femaleold01" if female else f"{FNV_TARGET.voice_clone_namespace}_maleold01"
    return f"{FNV_TARGET.voice_clone_namespace}_femaleadult01default" if female else f"{FNV_TARGET.voice_clone_namespace}_maleadult01default"


def resolve_speaker(
    race: str = "Caucasian",
    gender: str = "m",
    *,
    npc_name: Optional[str] = None,
    creature_key: Optional[str] = None,
    creature_type: Optional[str] = None,
    voice_type: Optional[str] = None,
    npc_id: Optional[str] = None,
) -> Optional[str]:
    """Absolute path of the New Vegas (or, in TTW's Capital Wasteland, Fallout 3) clip for this actor, or None."""
    name = _resolve_speaker_name(race, gender, npc_name=npc_name, creature_key=creature_key,
                                 creature_type=creature_type, voice_type=voice_type, npc_id=npc_id)
    return _clip_path(name, gender)


# Compatibility aliases for existing Python callers.  The implementation and
# descriptor are target-aware; the aliases avoid a panel/native contract change.
resolve_fallout3_speaker = resolve_speaker
resolve_morrowind_speaker = resolve_speaker


def init_voice_config(env_dict: dict) -> None:
    global _config
    values = {str(k): str(v) for k, v in env_dict.items()}
    _config = VoicePipelineConfig.from_mapping(values)
    issues = _config.diagnostics()
    if issues:
        raise VoiceConfigurationError("; ".join(issue.message for issue in issues))

    legacy_voice = _flag(values, "VOICE_ENABLED", True)
    mic_enabled = _flag(values, "MIC_ENABLED", legacy_voice)
    tts_enabled = _flag(values, "VOICE_OUTPUT_ENABLED", legacy_voice)

    VOICE_CONFIG.update(
        enabled=tts_enabled,
        mic_enabled=mic_enabled,
        tts_enabled=tts_enabled,
        provider="xtts",
        volume=float(values.get("VOICE_VOLUME", "1.0") or "1.0"),
    )
    ensure_voice_slots()
    print(
        f"[{FNV_TARGET.voice_label} VOICE] Mic={'ON' if mic_enabled else 'OFF'} (whisper-server {_config.whisper.service_url}), "
        f"Voice output={'ON' if tts_enabled else 'OFF'} (XTTS {_config.xtts.service_url})."
    )


_VOICE_NOTICE = ""
_VOICE_NOTICE_AT = 0.0


def _set_voice_notice(text: str) -> None:
    """Queue one short HUD notice for the player (at most one every 20 s)."""
    global _VOICE_NOTICE, _VOICE_NOTICE_AT
    now = time.monotonic()
    if now - _VOICE_NOTICE_AT >= 20.0:
        _VOICE_NOTICE, _VOICE_NOTICE_AT = text, now


def pop_voice_notice() -> str:
    """The pending player-facing voice notice, once (empty when there is none)."""
    global _VOICE_NOTICE
    text, _VOICE_NOTICE = _VOICE_NOTICE, ""
    return text


def _wait_for_xtts_ready(max_seconds: float = 30.0) -> bool:
    """Poll the clone server's /status until it reports "ok" (Sentient Oblivion parity: XTTS needs ~60 s to load)."""
    url = _config.xtts.service_url.rstrip("/") + "/status"
    deadline = time.monotonic() + max_seconds
    while time.monotonic() < deadline:
        try:
            with urlopen_local(url, timeout=2.0) as response:
                status = json.loads(response.read().decode("utf-8", errors="replace") or "{}").get("status")
            if status == "ok":
                return True
            if status == "error":
                return False
        except Exception:
            pass
        time.sleep(1.0)
    return False


def _post_xtts(text: str, speaker_wav: str, req_id: str) -> str:
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    payload = {
        "text": text,
        "speaker_wav": speaker_wav,
        "language": _config.xtts.language,
    }
    try:  # VOICE_SPEED and AI_REPLY_LANGUAGE from the panel (sentient_core.gameplay)
        from sentient_core import gameplay
        payload["speed"] = gameplay.voice_speed()
        lang = gameplay.xtts_language()
        if lang:
            payload["language"] = lang
    except Exception:
        pass
    data = b""
    last_exc: Exception | None = None
    for attempt in range(8):
        request = urllib.request.Request(
            _config.xtts.service_url.rstrip("/") + "/tts_to_audio/",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Request-ID": req_id[:64]},
            method="POST",
        )
        try:
            with urlopen_local(request, timeout=_config.xtts.timeout_seconds) as response:
                data = response.read()
            last_exc = None
            break
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 503 and attempt == 0:
                # The voice model is still loading: wait for /status "ok", then ask once more.
                print("[FNV VOICE] Voice model is still loading; waiting up to 30 s before retrying.")
                if _wait_for_xtts_ready(30.0):
                    continue
                _set_voice_notice("NPC voices are still loading...")
            break
        except (urllib.error.URLError, OSError) as exc:
            last_exc = exc
            is_refused = (
                isinstance(getattr(exc, "reason", None), ConnectionRefusedError)
                or "10061" in str(exc)
                or "connection refused" in str(exc).lower()
            )
            if is_refused and "127.0.0.1:8021" in _config.xtts.service_url and attempt < 7:
                import time
                time.sleep(0.75)
                continue
            break
    if last_exc is not None:
        if not isinstance(last_exc, urllib.error.HTTPError):
            _set_voice_notice("NPC voice server is not running - subtitles only.")
        raise VoiceServiceUnavailableError(f"XTTS clone server failed: {last_exc}") from last_exc

    output_dir = ensure_voice_slots()
    # The NVSE plugin later copies each pair into one of Sentient.esp's runtime
    # response slots. The source file must remain immutable while that queued
    # line is waiting; rotating voice_slot_NN names allowed a later sentence
    # to replace the audio before the earlier line was dispatched.
    target = output_dir / f"voice_line_{uuid.uuid4().hex}.wav"
    target.write_bytes(data)
    _write_game_voice_files(target, text)
    # The FOSE plugin plays paths relative to the game's Data folder, not host paths.
    return f"Sound/sentient_voice/generated/{target.name}"


_FFMPEG_CANDIDATES = (
    "C:/Program Files/AMD/AI_Bundle/Amuse/ffmpeg.exe",
    "ffmpeg",
)


def _ffmpeg() -> Optional[str]:
    import shutil
    for cand in _FFMPEG_CANDIDATES:
        if os.path.isfile(cand):
            return cand
        found = shutil.which(cand)
        if found:
            return found
    return None


def _write_game_voice_files(wav_path: Path, text: str) -> None:
    """Write a unique 44.1 kHz mono Vorbis/.lip pair next to the WAV.

    The NVSE plugin copies the pair into Data/Sound/Voice/Sentient.esp/<voice type>/ so the speaking NPC says
    the line through the engine (3D audio, FaceGen lip sync). On failure the plugin plays the WAV through the
    speakers instead, and the reason is printed here.
    """
    ogg = wav_path.with_suffix(".ogg")
    lip = wav_path.with_suffix(".lip")
    # Remove the previous cycle's files for this slot now, so the plugin can never copy a stale pair;
    # encoding then runs off the sentence pipeline and publishes each file atomically.
    for stale in (ogg, lip):
        try:
            stale.unlink()
        except OSError:
            pass
    threading.Thread(target=_encode_game_voice_files, args=(wav_path, text), name="fnv-voice-encode", daemon=True).start()


def _encode_game_voice_files(wav_path: Path, text: str) -> None:
    ogg = wav_path.with_suffix(".ogg")
    lip = wav_path.with_suffix(".lip")
    tmp_ogg = wav_path.with_suffix(".tmp.ogg")
    ffmpeg = _ffmpeg()
    try:
        if ffmpeg:
            import subprocess
            subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(wav_path), "-ac", "1", "-ar", "44100",
                 "-c:a", "libvorbis", "-q:a", "5", str(tmp_ogg)],
                check=True, capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            import soundfile as sf
            samples, rate = sf.read(str(wav_path), dtype="float32")
            sf.write(str(tmp_ogg), samples, rate, format="OGG", subtype="VORBIS")
        os.replace(tmp_ogg, ogg)
    except Exception as exc:
        print(f"[FNV VOICE ERROR] OGG encode failed for {wav_path.name}: {exc}")
        return
    try:
        import fo3_lip
        fo3_lip.generate_lip_from_wav(wav_path, text, lip, game_root=_ROOT, fix_eee=not _engine_loads_ee())
    except Exception as exc:
        print(f"[FNV VOICE ERROR] .lip generation failed for {wav_path.name}: {exc}")


def generate_npc_speech(
    text: str,
    race_code: str = "Caucasian",
    gender: str = "m",
    output_path: Optional[str] = None,
    creature_key: Optional[str] = None,
    npc_name: Optional[str] = None,
    race: Optional[str] = None,
    req_id: str = "",
    creature_type: Optional[str] = None,
    voice_type: Optional[str] = None,
    npc_id: Optional[str] = None,
) -> Optional[str]:
    if not VOICE_CONFIG.get("tts_enabled") or not str(text or "").strip():
        return None
    race_name = race or race_code or "Caucasian"
    speaker_wav = resolve_speaker(
        race_name,
        gender,
        npc_name=npc_name,
        creature_key=creature_key,
        creature_type=creature_type,
        voice_type=voice_type,
        npc_id=npc_id,
    )
    if not speaker_wav:
        return None  # no New Vegas clip: subtitles only, never another game's voice
    tts_text = _prepare_tts_prosody_text(text)
    if not tts_text:
        return None
    return _post_xtts(tts_text, speaker_wav, req_id or speaker_wav)


def generate_npc_voice(*args, **kwargs) -> Optional[str]:
    return generate_npc_speech(*args, **kwargs)


def generate_multi_npc_speech(text: str, participants: list, req_id: str = "") -> Optional[str]:
    p = participants[0] if participants else {}
    if hasattr(p, "get"):
        return generate_npc_speech(
            text,
            p.get("race", p.get("race_code", "Caucasian")),
            p.get("gender", "m"),
            npc_name=p.get("name", "speaker"),
            req_id=req_id,
            voice_type=p.get("voice_type"),
            npc_id=p.get("id"),
        )
    return generate_npc_speech(
        text,
        getattr(p, "race", "Caucasian"),
        getattr(p, "gender", "m"),
        npc_name=getattr(p, "display_name", "speaker"),
        req_id=req_id,
        voice_type=getattr(p, "voice_type", None),
        npc_id=getattr(p, "id", None),
    )


def generate_player_speech(
    text: str,
    player_name: str = "",
    race_code: str = "Caucasian",
    gender: str = "m",
    req_id: str = "",
) -> Optional[str]:
    return generate_npc_speech(text, race_code, gender, npc_name=player_name or "player", req_id=req_id)


def _encode_multipart(file_name: str, audio_bytes: bytes, fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = f"----SentientBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
            f"Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8")
        + audio_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def transcribe_audio(audio_path: str) -> str:
    """Transcribe one finished toggle-to-talk recording via whisper-server HTTP."""
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    if not VOICE_CONFIG.get("mic_enabled"):
        raise VoiceConfigurationError("microphone input is disabled by configuration")
    _config.validate()
    source = Path(audio_path).expanduser().resolve()
    if not source.is_file():
        raise VoiceServiceUnavailableError(f"toggle-to-talk recording is unavailable: {source}")

    fields = {"language": _config.whisper.language, "response_format": "json"}
    classified = getattr(_capture_context, "classified", None) == source
    _capture_context.classified = None
    if classified:
        # Whisper's second VAD can discard the entire WebRTC-approved utterance.
        # Leave server defaults intact for push-to-talk and RMS-only capture.
        fields["vad"] = "false"
    body, content_type = _encode_multipart(source.name, source.read_bytes(), fields)
    url = _config.whisper.service_url.rstrip("/") + "/inference"
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    raw = ""
    for attempt in range(2):
        request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
        try:
            with urlopen_local(request, timeout=_config.whisper.timeout_seconds) as response:
                raw = response.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip() if exc.fp else str(exc)
            if attempt == 0 and exc.code >= 500:
                print(f"[FNV VOICE] whisper-server HTTP {exc.code}; retrying once.")
                time.sleep(0.8)
                continue
            _set_voice_notice("Speech recognition failed - please say it again.")
            raise VoiceServiceUnavailableError(f"whisper-server HTTP {exc.code}: {detail[-300:]}") from exc
        except (urllib.error.URLError, OSError) as exc:
            _set_voice_notice("Speech recognition is not running.")
            raise VoiceServiceUnavailableError(f"whisper-server unavailable at {url}: {exc}") from exc

    text_raw = raw
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            if "text" not in parsed:
                raise VoiceServiceUnavailableError("Whisper response lacks the text field")
            text_raw = str(parsed.get("text") or "")
    except ValueError:
        pass

    transcript = normalize_transcript(text_raw)
    if not transcript:
        gate = "local WebRTC" if classified else "server default"
        raise VoiceServiceUnavailableError(f"whisper-server returned an empty transcript (VAD={gate}, file={source.name})")
    return transcript


def _mci_command(command: str, *, ignore_errors: bool = False) -> None:
    """Run one Windows Media Control Interface command."""
    if sys.platform != "win32":
        raise VoiceServiceUnavailableError("native toggle-to-talk capture requires Windows")
    try:
        import ctypes

        winmm = ctypes.windll.winmm
        winmm.mciSendStringW.restype = ctypes.c_uint
        error_code = int(winmm.mciSendStringW(command, None, 0, None))
    except Exception as exc:
        if ignore_errors:
            return
        raise VoiceServiceUnavailableError(f"native microphone capture unavailable: {exc}") from exc
    if error_code and not ignore_errors:
        raise VoiceServiceUnavailableError(f"native microphone capture command failed ({error_code}): {command}")


def start_microphone_recording(req_id: str = "") -> str:
    """Start one native Windows microphone recording for toggle-to-talk."""
    global _recording_path
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    if not VOICE_CONFIG.get("mic_enabled"):
        raise VoiceConfigurationError("microphone input is disabled by configuration")
    _config.validate()
    with _recording_lock:
        if _recording_path is not None:
            return str(_recording_path)
        output_dir = _ROOT / "Data" / "Sound" / "sentient_voice" / "recordings"
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(req_id or "toggle"))[:48] or "toggle"
        target = output_dir / f"mic_{safe_id}_{os.getpid()}.wav"
        _mci_command(f"close {_MCI_ALIAS}", ignore_errors=True)
        _mci_command(f"open new type waveaudio alias {_MCI_ALIAS}")
        _mci_command(
            f"set {_MCI_ALIAS} time format ms bitspersample 16 channels 1 samplespersec 16000 alignment 2 bytespersec 32000",
            ignore_errors=True,
        )
        try:
            _mci_command(f"record {_MCI_ALIAS}")
        except Exception:
            _mci_command(f"close {_MCI_ALIAS}", ignore_errors=True)
            raise
        _recording_path = target
        return str(target)


def stop_microphone_recording() -> str:
    """Stop and save the current native recording, returning its WAV path."""
    global _recording_path
    with _recording_lock:
        if _recording_path is None:
            raise VoiceServiceUnavailableError("no toggle-to-talk recording is active")
        target = _recording_path
        try:
            _mci_command(f"stop {_MCI_ALIAS}")
            escaped = str(target).replace('"', "")
            _mci_command(f'save {_MCI_ALIAS} "{escaped}"')
            _mci_command(f"close {_MCI_ALIAS}", ignore_errors=True)
        finally:
            _recording_path = None
        if not target.is_file():
            raise VoiceServiceUnavailableError(f"native microphone recording was not saved: {target}")
        return str(target)


def get_audio_duration_seconds(path: Optional[str]) -> float:
    if not path:
        return 0.0
    candidate = Path(path)
    if not candidate.is_file():
        candidate = _ROOT / "Data" / path.replace("/", "\\")
    if not candidate.is_file():
        return 0.0
    with wave.open(str(candidate), "rb") as wav:
        return wav.getnframes() / max(wav.getframerate(), 1)


def play_host_audio_async(path: Optional[str]) -> bool:
    """Fallback host audio player via Windows winsound if the game does not play a slot."""
    if not path or sys.platform != "win32":
        return False
    candidate = Path(path)
    if not candidate.is_file():
        candidate = _ROOT / "Data" / path.replace("/", "\\")
    if not candidate.is_file():
        return False
    try:
        import winsound
        winsound.PlaySound(str(candidate), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        return True
    except Exception as exc:
        print(f"[AI VOICE WARNING] Host winsound fallback failed for '{candidate}': {exc}")
        return False


def cancel_microphone_listen() -> None:
    """Signal any in-progress hands-free VAD microphone listen to stop immediately."""
    _cancel_listen_event.set()


def listen_for_speech_auto_vad(
    req_id: str = "",
    *,
    max_wait_for_speech_seconds: float = 12.0,
    silence_after_speech_seconds: float = 1.15,
    max_utterance_seconds: float = 22.0,
    on_speech_start: Optional[Callable[[], None]] = None,
) -> Optional[str]:
    """Hands-free microphone capture with automatic speech-start and silence-end detection.

    Records 16kHz 16-bit mono PCM chunks via Windows winmm waveInOpen, keeps a 0.5s pre-roll buffer,
    starts capturing when voice energy rises above the ambient noise floor, and automatically stops and
    returns the saved WAV path as soon as the speaker pauses for ``silence_after_speech_seconds``.
    Returns ``None`` if no speech occurred before timeout or if cancelled via ``cancel_microphone_listen()``.
    """
    if _config is None:
        raise VoiceConfigurationError("voice is not initialized")
    if not VOICE_CONFIG.get("mic_enabled"):
        raise VoiceConfigurationError("microphone input is disabled by configuration")
    if sys.platform != "win32":
        raise VoiceServiceUnavailableError("native hands-free microphone capture requires Windows")

    import ctypes
    import struct
    import time
    from collections import deque

    class WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", ctypes.c_ushort),
            ("nChannels", ctypes.c_ushort),
            ("nSamplesPerSec", ctypes.c_uint),
            ("nAvgBytesPerSec", ctypes.c_uint),
            ("nBlockAlign", ctypes.c_ushort),
            ("wBitsPerSample", ctypes.c_ushort),
            ("cbSize", ctypes.c_ushort),
        ]

    class WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", ctypes.c_uint),
            ("dwBytesRecorded", ctypes.c_uint),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", ctypes.c_uint),
            ("dwLoops", ctypes.c_uint),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    sample_rate = 16000
    # RMS measures loudness alone. Classify the PCM before reporting an interruption.
    _capture_context.classified = None
    try:
        import webrtcvad
        detector = webrtcvad.Vad(2)
    except (ImportError, OSError):
        detector = None
    frame_bytes = sample_rate // 50 * 2  # 20 ms, signed mono PCM16
    chunk_ms = 100  # 0.10s per buffer
    chunk_samples = (sample_rate * chunk_ms) // 1000
    chunk_bytes = chunk_samples * 2
    num_buffers = 8

    with _recording_lock:
        _cancel_listen_event.clear()
        winmm = ctypes.windll.winmm
        wfx = WAVEFORMATEX(1, 1, sample_rate, sample_rate * 2, 2, 16, 0)
        hwi = ctypes.c_void_p()
        rc = int(winmm.waveInOpen(ctypes.byref(hwi), 0xFFFFFFFF, ctypes.byref(wfx), 0, 0, 0))
        if rc != 0:
            raise VoiceServiceUnavailableError(f"waveInOpen failed with error code {rc}")

        buffers = [ctypes.create_string_buffer(chunk_bytes) for _ in range(num_buffers)]
        headers = [
            WAVEHDR(ctypes.cast(buf, ctypes.c_char_p), chunk_bytes, 0, 0, 0, 0, None, 0)
            for buf in buffers
        ]
        for hdr in headers:
            winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))

        winmm.waveInStart(hwi)
        pre_roll: deque[bytes] = deque(maxlen=6)  # 0.6s lookback before speech trigger
        recorded_chunks: list[bytes] = []
        noise_samples: list[int] = []
        noise_floor = 120.0
        speech_started = False
        speech_trigger_count = 0
        silence_chunks = 0
        silence_chunks_needed = max(6, int(round(silence_after_speech_seconds / 0.10)))
        max_wait_chunks = max(20, int(round(max_wait_for_speech_seconds / 0.10)))
        max_speech_chunks = max(40, int(round(max_utterance_seconds / 0.10)))
        total_chunks = 0
        speech_chunks = 0
        buf_idx = 0

        try:
            while not _cancel_listen_event.is_set():
                hdr = headers[buf_idx]
                wait_loops = 0
                while not (hdr.dwFlags & 0x01):  # WHDR_DONE
                    if _cancel_listen_event.is_set():
                        break
                    time.sleep(0.01)
                    wait_loops += 1
                    if wait_loops > 150:
                        break
                if _cancel_listen_event.is_set():
                    break

                n_bytes = int(hdr.dwBytesRecorded)
                raw_pcm = buffers[buf_idx].raw[:n_bytes] if n_bytes > 0 else b""
                hdr.dwFlags &= ~0x01
                hdr.dwBytesRecorded = 0
                winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                buf_idx = (buf_idx + 1) % num_buffers

                if len(raw_pcm) < 4:
                    continue

                n_short = len(raw_pcm) // 2
                samples = struct.unpack(f"<{n_short}h", raw_pcm[: n_short * 2])
                rms = (sum(s * s for s in samples) / max(1, n_short)) ** 0.5
                total_chunks += 1
                voiced = True
                if detector is not None:
                    votes = sum(detector.is_speech(raw_pcm[j:j + frame_bytes], sample_rate)
                                for j in range(0, len(raw_pcm) - frame_bytes + 1, frame_bytes))
                    voiced = votes >= 3


                if not speech_started:
                    pre_roll.append(raw_pcm)
                    if len(noise_samples) < 4 and rms < 550:
                        noise_samples.append(int(rms))
                        noise_floor = max(80.0, sum(noise_samples) / len(noise_samples))
                    threshold = max(340.0, min(1400.0, noise_floor * 2.6 + 140.0))
                    if voiced and rms >= threshold:
                        speech_trigger_count += 1
                        if speech_trigger_count >= 2:  # 0.20s of voice above threshold
                            speech_started = True
                            recorded_chunks.extend(pre_roll)
                            speech_chunks = len(recorded_chunks)
                            silence_chunks = 0
                            if on_speech_start is not None:  # the game shows "Hearing you" from here
                                try:
                                    on_speech_start()
                                except Exception:
                                    pass
                    else:
                        speech_trigger_count = 0
                        if rms < noise_floor * 1.5:
                            noise_floor = 0.88 * noise_floor + 0.12 * max(70.0, rms)
                    if not speech_started and total_chunks >= max_wait_chunks:
                        break
                else:
                    recorded_chunks.append(raw_pcm)
                    speech_chunks += 1
                    end_threshold = max(250.0, min(1000.0, noise_floor * 1.9 + 90.0))
                    if not voiced or rms < end_threshold:
                        silence_chunks += 1
                        if silence_chunks >= silence_chunks_needed:
                            break
                    else:
                        silence_chunks = 0
                    if speech_chunks >= max_speech_chunks:
                        break
        finally:
            try:
                winmm.waveInReset(hwi)
                for hdr in headers:
                    winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
                winmm.waveInClose(hwi)
            except Exception:
                pass

        if _cancel_listen_event.is_set():
            return None
        if not speech_started or len(recorded_chunks) < 4:
            return None

        output_dir = _ROOT / "Data" / "Sound" / "sentient_voice" / "recordings"
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(req_id or "vad"))[:48] or "vad"
        target = output_dir / f"mic_{safe_id}_{os.getpid()}.wav"
        with wave.open(str(target), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"".join(recorded_chunks))
        if detector is not None:
            _capture_context.classified = target.resolve()
        return str(target)


ensure_voice_slots()
