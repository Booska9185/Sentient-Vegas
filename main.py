import os
import sys
import json
import sqlite3
import shutil
import prompt_generator
import voice_adapter as sentient_voice
import socket
import re
import hashlib
import urllib.request
import urllib.error
import threading
import time
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

# ── Modular sub-systems ───────────────────────────────────────────────────────
import game_memory
import game_ipc
from fallout3_adapters.normalization import normalize_observation
from sentient_core import actions, console, dialogue_context, dm_director, game_lore, gameplay, llm_client

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; see sentient_core/npc_mind.py) ---
from sentient_core import npc_mind as _npc_mind
_npc_mind.configure("newvegas", os.path.dirname(os.path.abspath(__file__)), os.path.dirname(os.path.abspath(__file__)), "sentient_core")
from sentient_core import presence as _presence


def _presence_listen(perception, participants, request_data):
    """Smart presence radius: face to face, nearby or hidden decides how a group's talk treats the player."""
    out = _presence.apply_listen(perception, participants, request_data)
    print(f"[SENTIENT PRESENCE] listen scene: player {out.get('presence', '?')} (~{out.get('min_distance')} units)")
    return out


def _npc_mind_bind(api_key, model_name):
    """The engine's background writing and one-line fixes use the player's own provider and model."""
    m = _npc_mind.mind()
    if m is not None:
        m.bind_llm(lambda system, history, n: call_gemini_api(api_key, model_name, system, history, max_tokens=n))


def _npc_mind_review(speaker, sentence, player_text):
    m = _npc_mind.mind()
    if m is None:
        return sentence
    return _npc_mind.safe(m.review_sentence, speaker.npc_id, speaker.name, sentence, player_text, speaker.is_creature,
                          default=sentence)


def _npc_mind_finish(speaker, reply, streamed, player_text):
    m = _npc_mind.mind()
    if m is None or not reply:
        return reply
    texts = [str(item.get("text", "")) for item in streamed] if streamed is not None else None
    return _npc_mind.safe(m.finish_reply, speaker.npc_id, speaker.name, reply, texts, player_text, speaker.is_creature,
                          default=reply)


def _npc_mind_deflect(speaker):
    m = _npc_mind.mind()
    fallback = "Let's talk about something else."
    return _npc_mind.safe(m.deflection, speaker.npc_id, speaker.name, default=fallback) if m else fallback


def _npc_mind_llm_default():
    """The DM page can be used before anyone has talked: bind the player's own configured model from .env."""
    try:
        api_key, model_name, _fallback, _light = parse_env()
    except Exception:
        return
    if model_name:
        _npc_mind_bind(api_key, model_name)


_npc_mind.set_llm_fallback(_npc_mind_llm_default)


def _npc_mind_world(command, world_id, parent_world_id, request_data):
    """Each save keeps its own NPC-engine state (gossip, DM notes, who lives with you, what NPCs make of you),
    frozen and restored together with the game's own memories."""
    m = _npc_mind.mind()
    if m is None:
        return
    try:
        if command in ("save_game", "save_checkpoint", "quicksave"):
            new = request_data.get("new_session_id")
            new = sanitize_world_id(new) if new else ""
            m.save_game(world_id, new if new != world_id else "")
        elif command == "fork":
            m.fork_save(sanitize_world_id(request_data.get("old_world_id", "default")),
                        sanitize_world_id(request_data.get("new_world_id") or ""))
        elif request_data.get("world_id"):
            m.set_save(world_id, sanitize_world_id(parent_world_id) if parent_world_id else "",
                       command in ("load_game", "quickload"))
    except Exception as e:
        print(f"[NPC ENGINE] per-save state: {e}")
# --- end npc-engine ---
from sentient_core.actions import is_protected_quest_item, process_npc_action_tags
from sentient_core.compat import LegacyRuntimeBridge
from sentient_core.conversation import (
    ConversationSessions,
    compose_turn_message,
    conversation_signature,
    fingerprint,
    parse_multi_speaker_lines,
)
from sentient_core.http_local import urlopen_local
from sentient_core.model_stream import StreamStopped, parse_engine_action_tags, stream_lines, stream_sentences, stream_text
from sentient_core.scene_ledger import SceneLedger
from sentient_core.snapshot import gate_addressees, read_scene_authority
from sentient_core.settings import debug_enabled, read_setting
from sentient_core import fieldcraft
from sentient_core.lessons import clear_lessons, lesson_turn
from sentient_core.vision import BackgroundVisionGate, BackgroundVisionObservation
from game_memory import memory_write_lock, get_world_dir, get_primary_config_dir, ensure_world_dir

_canonical_bridge = LegacyRuntimeBridge()
_vision_gate = BackgroundVisionGate()
_conversations = ConversationSessions()


def _payload_command(payload):
    try:
        value = json.loads(payload) if isinstance(payload, str) else payload
        return str(value.get("command", "")).lower() if isinstance(value, dict) else ""
    except Exception:
        return ""


def ingest_live_payload(payload, engine):
    """Record canonical telemetry while preserving the legacy response path."""
    command = _payload_command(payload)
    if command in ("player_pose", "scene_lines", "scene_cancelled"):  # live-map pose and scene-line reports: plumbing, never stored as events
        return None
    chat_commands = {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}
    if command in chat_commands:
        _vision_gate.begin_chat()
    if command in {"background_vision", "vision_observation"} and not _vision_gate.can_start_background_probe():
        request_id = ""
        try:
            value = json.loads(payload) if isinstance(payload, str) else payload
            request_id = str(value.get("request_id") or value.get("event_id") or "")
        except Exception:
            pass
        return {"event_id": request_id, "vision_blocked": True, "event_type": "vision.paused"}
    result = _canonical_bridge.ingest(payload, engine)
    if isinstance(result, dict) and command in chat_commands:
        result["vision_chat_active"] = True
    return result


CORE_SHADOW_COMMANDS = {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}


def _log_core_shadow(req_obj, response):
    """Log the core's perception decision beside the legacy response. Never changes the response."""
    try:
        if not isinstance(req_obj, dict):
            return
        command = str(req_obj.get("command", "")).lower()
        if command not in CORE_SHADOW_COMMANDS:
            return
        request_id = req_obj.get("request_id") or req_obj.get("requestId") or ""
        context = req_obj.get("_canonical_context")
        core = context.get("core_scene") if isinstance(context, dict) else None
        if not isinstance(core, dict):
            print(f"[SENTIENT CORE SHADOW] cmd={command} request={request_id} core=none (no canonical context)")
            return
        if "error" in core:
            print(f"[SENTIENT CORE SHADOW] cmd={command} request={request_id} core_error={core['error']}")
            return
        legacy_mode = None
        try:
            decoded = json.loads(response) if isinstance(response, str) else None
            if isinstance(decoded, dict):
                legacy_mode = decoded.get("mode")
        except Exception:
            legacy_mode = None
        core_detected = bool(core.get("detected_player"))
        divergent = (
            (legacy_mode == "eavesdrop" and core_detected)
            or (legacy_mode == "player_speak" and not core_detected)
        )
        print(
            f"[SENTIENT CORE SHADOW] cmd={command} request={request_id} "
            f"core_mode={core.get('mode')} core_npcs={len(core.get('npc_ids', []))} "
            f"core_detected={core_detected} legacy_mode={legacy_mode or 'n/a'} "
            f"divergent={'yes' if divergent else 'no'}"
        )
    except Exception as exc:
        print(f"[SENTIENT CORE SHADOW WARNING] {exc}")

def init_windows_terminal():
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            # Clear ENABLE_QUICK_EDIT_MODE (0x0040) and set ENABLE_EXTENDED_FLAGS (0x0080)
            h_stdin = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
                new_mode = (mode.value & ~0x0040) | 0x0080
                kernel32.SetConsoleMode(h_stdin, new_mode)
            # Enable ENABLE_VIRTUAL_TERMINAL_PROCESSING (0x0004) for full ANSI colors
            h_stdout = kernel32.GetStdHandle(-11) # STD_OUTPUT_HANDLE
            out_mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(h_stdout, ctypes.byref(out_mode)):
                kernel32.SetConsoleMode(h_stdout, out_mode.value | 0x0004)
        except Exception:
            pass

init_windows_terminal()
disable_windows_quickedit = init_windows_terminal

_PROBLEM_TAG = re.compile(r"^\s*\[[^\]]*\b(ERROR|WARNING)\]")

class Logger(object):
    """daemon_debug.log gets every line. The console window gets only the plain-language
    feed (sentient_core.console), which includes each error and warning."""

    def __init__(self, filename="daemon_debug.log"):
        self.filename = filename
        # Each daemon start begins a fresh log. The previous session is kept as
        # daemon_debug.log.old, so the run before a restart stays readable.
        if os.path.exists(filename) and os.path.getsize(filename) > 0:
            try:
                # One step, so a log still held open by an older daemon keeps both
                # files intact (this start then appends) instead of losing the .old copy.
                os.replace(filename, filename + ".old")
            except OSError:
                pass
        self.log = open(filename, "a", encoding="utf-8", errors="ignore")
        self.log.write(f"\n--- DAEMON STARTED AT {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        self.log.flush()

    def write(self, message):
        self.log.write(message)
        self.log.flush()
        for line in str(message).splitlines():
            if line.startswith("Traceback (most recent call last):"):
                console.feed("Unexpected error. The details are in daemon_debug.log.", "error", log=False)
                continue
            problem = _PROBLEM_TAG.match(line)
            if problem:
                console.feed(console.plain(line), "error" if problem.group(1) == "ERROR" else "warn", log=False)

    def flush(self):
        self.log.flush()

def global_exception_handler(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    import traceback
    tb_lines = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    banner = f"""
================================================================================
[AI CORE DIAGNOSTIC REPORT]
AN UNHANDLED ERROR OCCURRED IN THE SENTIENT FALLOUT 3 DAEMON!
Please copy and send 'daemon_debug.log' to the developer for examination:
--------------------------------------------------------------------------------
{tb_lines}================================================================================
"""
    sys.stdout.write(banner)
    sys.stdout.flush()

def install_daemon_logging():
    """Route every line and uncaught error into daemon_debug.log, and show the
    plain-language feed (sentient_core.console) on the console this daemon started with.

    Called only from main(), so importing this module (tests, probes, tools) never
    rotates the live log or writes a false "DAEMON STARTED" header.
    """
    console.attach(sys.stdout)
    sys.stdout = Logger()
    sys.stderr = sys.stdout
    sys.excepthook = global_exception_handler

ENV_PATH = ".env"
should_shutdown = False
# memory_write_lock imported from game_memory
bg_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="AICoreBG")
server_socket = None
_shutdown_ref: list[bool] = [False]   # shared mutable ref for game_ipc

LLM_CONFIG = llm_client.LLM_CONFIG

def parse_env():
    env_file = None
    for candidate in [ENV_PATH, ".env.txt"]:
        if os.path.exists(candidate):
            env_file = candidate
            break

    if not env_file:
        print(f"[AI CORE ERROR] .env file not found in: {os.path.abspath('.')}")
        print("[AI CORE ERROR] Please open 'env_template.txt', paste your API key, and rename it to '.env'.")
        return None, None, None, None
        
    api_key = ""
    model_name = "google/gemma-4-12b-qat"
    fallback_model = "gemini-3.1-flash-lite"
    lightweight_model = "google/gemma-4-12b-qat"
    provider = "local"
    openrouter_api_key = ""
    openrouter_model = "anthropic/claude-3.5-sonnet"
    local_llm_url = "http://127.0.0.1:1234/v1"
    local_llm_model = "google/gemma-4-12b-qat"
    local_llm_api_key = "lm-studio"
    
    env_dict = {}
    try:
        with open(env_file, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    env_dict[k.strip()] = v.strip()
                if line.startswith("API_PROVIDER="):
                    provider = line.split("API_PROVIDER=", 1)[1].strip().lower()
                elif line.startswith("GEMINI_API_KEY="):
                    api_key = line.split("GEMINI_API_KEY=", 1)[1].strip()
                elif line.startswith("PRIMARY_MODEL="):
                    model_name = line.split("PRIMARY_MODEL=", 1)[1].strip()
                elif line.startswith("MODEL_NAME="):
                    model_name = line.split("MODEL_NAME=", 1)[1].strip()
                elif line.startswith("FALLBACK_MODEL="):
                    fallback_model = line.split("FALLBACK_MODEL=", 1)[1].strip()
                elif line.startswith("LIGHTWEIGHT_MODEL="):
                    lightweight_model = line.split("LIGHTWEIGHT_MODEL=", 1)[1].strip()
                elif line.startswith("OPENROUTER_API_KEY="):
                    openrouter_api_key = line.split("OPENROUTER_API_KEY=", 1)[1].strip()
                elif line.startswith("OPENROUTER_MODEL="):
                    openrouter_model = line.split("OPENROUTER_MODEL=", 1)[1].strip()
                elif line.startswith("LOCAL_LLM_URL="):
                    local_llm_url = line.split("LOCAL_LLM_URL=", 1)[1].strip()
                elif line.startswith("LOCAL_LLM_MODEL="):
                    local_llm_model = line.split("LOCAL_LLM_MODEL=", 1)[1].strip()
                elif line.startswith("LOCAL_LLM_API_KEY="):
                    local_llm_api_key = line.split("LOCAL_LLM_API_KEY=", 1)[1].strip()
    except Exception as e:
        print(f"[AI CORE ERROR] Error reading {env_file}: {e}")
        return None, None, None, None

    # Initialize modular voice framework
    sentient_voice.init_voice_config(env_dict)

    # Auto-detect provider if user left API_PROVIDER as default
    if provider == "gemini":
        if openrouter_api_key and openrouter_api_key not in ("YOUR_API_KEY_HERE", "YOUR_OPENROUTER_API_KEY_HERE") and not api_key:
            provider = "openrouter"
        elif local_llm_url and local_llm_url != "http://localhost:11434/v1" and not api_key:
            provider = "local"

    LLM_CONFIG["provider"] = provider
    LLM_CONFIG["openrouter_api_key"] = openrouter_api_key
    LLM_CONFIG["openrouter_model"] = openrouter_model or model_name
    LLM_CONFIG["local_llm_url"] = local_llm_url
    LLM_CONFIG["local_llm_model"] = local_llm_model or model_name
    LLM_CONFIG["local_llm_api_key"] = local_llm_api_key
    LLM_CONFIG["gemini_api_key"] = api_key

    if provider == "openrouter":
        if not openrouter_api_key or openrouter_api_key in ("YOUR_API_KEY_HERE", "YOUR_OPENROUTER_API_KEY_HERE"):
            print(f"[AI CORE ERROR] OPENROUTER_API_KEY in your {env_file} file is empty or placeholder!")
            print("[AI CORE ERROR] Please update .env with your key from https://openrouter.ai/keys")
            return None, None, None, None
        api_key = openrouter_api_key
        model_name = openrouter_model or model_name
        fallback_model = openrouter_model or model_name
        lightweight_model = openrouter_model or model_name
    elif provider == "local":
        api_key = local_llm_api_key or "local"
        model_name = local_llm_model or model_name
        lightweight_model = local_llm_model or lightweight_model
        # Keep FALLBACK_MODEL from .env as the cloud hop (Gemini), not another local alias.
        if not fallback_model or fallback_model == model_name:
            fallback_model = "gemini-3.1-flash-lite"
    else:
        if not api_key or api_key in ("YOUR_API_KEY_HERE", "YOUR_GEMINI_API_KEY_HERE"):
            print(f"[AI CORE ERROR] GEMINI_API_KEY in your {env_file} file is empty or set to the default placeholder!")
            print(f"[AI CORE ERROR] Please update {env_file} with your actual Gemini API key from https://aistudio.google.com/")
            return None, None, None, None

    LLM_CONFIG["api_key"] = api_key
    LLM_CONFIG["model_name"] = model_name
    LLM_CONFIG["fallback_model"] = fallback_model
    LLM_CONFIG["lightweight_model"] = lightweight_model
        
    return api_key, model_name, fallback_model, lightweight_model

# get_primary_config_dir and get_world_dir are imported from game_memory.
def open_db(world_id):  # forwarder → game_memory.open_db
    return game_memory.open_db(world_id)


def check_and_import_game_database(world_id):  # forwarder → game_memory
    return game_memory.check_and_import_game_database(world_id)


def check_and_import_custom_lore(world_id):  # forwarder → game_memory
    return game_memory.check_and_import_custom_lore(world_id)


def fork_world_memories(old_world_id, new_world_id):  # forwarder → game_memory
    return game_memory.fork_world_memories(old_world_id, new_world_id)


def get_clean_name_for_display(world_id, entity_id, name, **kwargs):  # forwarder → game_memory
    return game_memory.get_clean_name_for_display(world_id, entity_id, name, **kwargs)


def get_clean_memory_file_prefix(world_id, entity_id):
    if entity_id == "Narrator":
        return "Narrator"
    if entity_id == "Eavesdrop_Session":
        return "Eavesdrop_Session"

    base_id = str(entity_id or "")
    if "#" in base_id:
        base_id = base_id.split("#", 1)[0]
    elif not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{8}", base_id):
        while base_id and base_id[-1].isdigit():
            base_id = base_id[:-1]
        
    npc_name = base_id
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT name FROM game_database WHERE id = ?;"
        try:
            cursor.execute(sql, (base_id,))
            row = cursor.fetchone()
            if row and row[0]:
                npc_name = row[0]
        except Exception as e:
            print(f"[ERROR] SQL get_clean_memory_file_prefix error: {e}")
        db.close()
        
    display_name = get_clean_name_for_display(world_id, entity_id, npc_name)
    
    clean_name = ""
    for c in display_name:
        if c in '\\/:*?"<>|':
            clean_name += '_'
        elif c == ' ':
            clean_name += '_'
        else:
            clean_name += c
            
    return f"Memory_{clean_name}"

def save_memory(world_id, entity_id, mem):
    def _sanitize_st(entry):
        if isinstance(entry, dict):
            return {**entry, "text": clean_utf8_to_ansi(entry.get("text", ""))}
        return clean_utf8_to_ansi(str(entry))

    clean_st = [_sanitize_st(e) for e in mem.get("short_term", [])]
    clean_chunks = [clean_utf8_to_ansi(e) for e in mem.get("intermediate_chunks", [])]
    clean_lt = clean_utf8_to_ansi(mem.get("long_term_summary", ""))
    clean_perm = [clean_utf8_to_ansi(e) for e in mem.get("permanent_entries", [])]

    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        try:
            with memory_write_lock:
                cursor.execute(
                    "DELETE FROM character_memory WHERE world_id = ? AND LOWER(npc_id) = LOWER(?);",
                    (world_id, entity_id),
                )
                cursor.execute(
                    """INSERT OR REPLACE INTO character_memory
                       (world_id, npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries)
                       VALUES (?, ?, ?, ?, ?, ?);""",
                    (
                        world_id,
                        entity_id,
                        clean_lt,
                        json.dumps(clean_chunks),
                        json.dumps(clean_st),
                        json.dumps(clean_perm),
                    ),
                )
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save memory to SQLite: {e}")
        db.close()


def load_memory(world_id, entity_id):
    loaded = False
    mem = {
        "long_term_summary": "",
        "intermediate_chunks": [],
        "short_term": [],
        "permanent_entries": []
    }
    
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT long_term_summary, intermediate_chunks, short_term, permanent_entries, world_id FROM character_memory WHERE LOWER(npc_id) = LOWER(?) ORDER BY (world_id = ?) DESC LIMIT 1;"
        try:
            cursor.execute(sql, (entity_id, world_id))
            row = cursor.fetchone()
            if row:
                mem["long_term_summary"] = row[0] or ""
                mem["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                raw_st = json.loads(row[2]) if row[2] else []
                mem["short_term"] = [
                    m for m in raw_st
                    if not (
                        isinstance(m, dict)
                        and (
                            (m.get("text") or "").strip().startswith("Speak a short (1-2 sentences)")
                            or (m.get("text") or "").strip().startswith("Deliver an in-character initial greeting")
                        )
                    )
                ]
                mem["permanent_entries"] = json.loads(row[3]) if row[3] else []
                loaded = True
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load memory from SQLite: {e}")
        db.close()
        
    if not loaded:
        prefix = get_clean_memory_file_prefix(world_id, entity_id)
        world_dir = get_world_dir(world_id)
        if entity_id not in ("Narrator", "Eavesdrop_Session"):
            npc_folder_name = prefix
            if npc_folder_name.startswith("Memory_"):
                npc_folder_name = npc_folder_name[7:]
            target_dir = os.path.join(world_dir, "NPCs", npc_folder_name)
        else:
            target_dir = world_dir
            
        fst_p = os.path.join(target_dir, f"{prefix}_ShortTerm.json")
        fint_p = os.path.join(target_dir, f"{prefix}_Intermediate.json")
        flt_p = os.path.join(target_dir, f"{prefix}_LongTerm.json")
        fperm_p = os.path.join(target_dir, f"{prefix}_Permanent.json")
        
        if os.path.exists(fst_p) and os.path.exists(fint_p) and os.path.exists(flt_p) and os.path.exists(fperm_p):
            try:
                with open(fst_p, 'r', encoding='utf-8') as f:
                    raw_st = json.load(f).get("short_term", [])
                    mem["short_term"] = [
                        m for m in raw_st 
                        if not (m.get("text") or "").strip().startswith("Speak a short (1-2 sentences)")
                        and not (m.get("text") or "").strip().startswith("Deliver an in-character initial greeting")
                    ]
                with open(fint_p, 'r', encoding='utf-8') as f:
                    mem["intermediate_chunks"] = json.load(f).get("intermediate_chunks", [])
                with open(flt_p, 'r', encoding='utf-8') as f:
                    mem["long_term_summary"] = json.load(f).get("long_term_summary", "")
                with open(fperm_p, 'r', encoding='utf-8') as f:
                    mem["permanent_entries"] = json.load(f).get("permanent_entries", [])
                loaded = True
                save_memory(world_id, entity_id, mem)
            except Exception as e:
                print(f"[AI CORE ERROR] Error reading memory files: {e}")
        else:
            legacy_p = os.path.join(world_dir, f"ai_memory_{entity_id}.json")
            if not os.path.exists(legacy_p):
                legacy_p = os.path.join(world_dir, f"Memory_{prefix}.json")
            if os.path.exists(legacy_p):
                try:
                    with open(legacy_p, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        mem["long_term_summary"] = data.get("long_term_summary", "")
                        mem["intermediate_chunks"] = data.get("intermediate_chunks", [])
                        mem["short_term"] = data.get("short_term", [])
                        mem["permanent_entries"] = data.get("permanent_entries", [])
                    loaded = True
                    print(f"[AI CORE HUB] Fallback loaded memory from legacy JSON for '{entity_id}'")
                    save_memory(world_id, entity_id, mem)
                except Exception as e:
                    print(f"[AI CORE ERROR] Error reading legacy memory file: {e}")
                    
    return mem

def save_action_log(world_id, act):
    # Sanitize all tiers before saving so no raw Unicode curly quotes reach SQLite
    clean_short = [clean_utf8_to_ansi(e) for e in act.get("short_term", [])]
    clean_intermediate = [clean_utf8_to_ansi(e) for e in act.get("intermediate_chunks", [])]
    clean_longterm = clean_utf8_to_ansi(act.get("long_term_summary", ""))
    
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = """INSERT OR REPLACE INTO action_logs 
                 (world_id, long_term_summary, intermediate_chunks, short_term) 
                 VALUES (?, ?, ?, ?);"""
        try:
            with memory_write_lock:
                cursor.execute(sql, (
                    world_id,
                    clean_longterm,
                    json.dumps(clean_intermediate),
                    json.dumps(clean_short)
                ))
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save ActionLog to SQLite: {e}")
        db.close()

def load_dm_state(world_id):
    state = {
        "archetype": game_lore.CHRONICLER,
        "mood": "Immersive",
        "notes": game_lore.DEFAULT_NOTES
    }
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT archetype, mood, notes FROM dm_campaign_state ORDER BY (world_id = ?) DESC LIMIT 1;"
        try:
            cursor.execute(sql, (world_id,))
            row = cursor.fetchone()
            if row:
                state["archetype"] = game_lore.chronicler_name(row[0])
                state["mood"] = row[1] or "Immersive"
                state["notes"] = "" if row[2] in game_lore.LEGACY_NOTES else (row[2] or "")
            else:
                state["archetype"] = game_lore.CHRONICLER
                state["notes"] = game_lore.DEFAULT_NOTES
                state["mood"] = "Immersive"
                
                cursor.execute("INSERT OR REPLACE INTO dm_campaign_state (world_id, archetype, mood, notes) VALUES (?, ?, ?, ?);",
                               (world_id, state["archetype"], state["mood"], state["notes"]))
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load/init dm_state: {e}")
        db.close()
    return state

def save_dm_state(world_id, state):
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = """INSERT INTO dm_campaign_state (world_id, archetype, mood, notes) VALUES (?, ?, ?, ?)
                 ON CONFLICT(world_id) DO UPDATE SET archetype=excluded.archetype, mood=excluded.mood, notes=excluded.notes;"""
        try:
            cursor.execute(sql, (world_id, state.get("archetype", game_lore.CHRONICLER), state.get("mood", "Immersive"), state.get("notes", "")))
            db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save dm_state: {e}")
        db.close()


def load_action_log(world_id):
    loaded = False
    act = {
        "long_term_summary": "",
        "intermediate_chunks": [],
        "short_term": []
    }
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT long_term_summary, intermediate_chunks, short_term FROM action_logs ORDER BY (world_id = ?) DESC LIMIT 1;"
        try:
            cursor.execute(sql, (world_id,))
            row = cursor.fetchone()
            if row:
                act["long_term_summary"] = row[0] or ""
                act["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                act["short_term"] = json.loads(row[2]) if row[2] else []
                loaded = True
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load ActionLog: {e}")
        db.close()
        
    if not loaded:
        world_dir = get_world_dir(world_id)
        fst_p = os.path.join(world_dir, "Global_Action_ShortTerm.json")
        fint_p = os.path.join(world_dir, "Global_Action_Intermediate.json")
        flt_p = os.path.join(world_dir, "Global_Action_LongTerm.json")
        if os.path.exists(fst_p) and os.path.exists(fint_p) and os.path.exists(flt_p):
            try:
                with open(fst_p, 'r', encoding='utf-8') as f:
                    act["short_term"] = json.load(f).get("short_term", [])
                with open(fint_p, 'r', encoding='utf-8') as f:
                    act["intermediate_chunks"] = json.load(f).get("intermediate_chunks", [])
                with open(flt_p, 'r', encoding='utf-8') as f:
                    act["long_term_summary"] = json.load(f).get("long_term_summary", "")
                loaded = True
                save_action_log(world_id, act)
            except Exception as e:
                print(f"[AI CORE ERROR] Error reading action files: {e}")
        else:
            legacy_p = os.path.join(world_dir, "Global_Action_History.json")
            if not os.path.exists(legacy_p):
                legacy_p = os.path.join(world_dir, "ai_actions.json")
            if os.path.exists(legacy_p):
                try:
                    with open(legacy_p, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        act["long_term_summary"] = data.get("long_term_summary", "")
                        act["intermediate_chunks"] = data.get("intermediate_chunks", [])
                        act["short_term"] = data.get("short_term", [])
                    loaded = True
                    print(f"[AI CORE HUB] Fallback loaded ActionLog from legacy JSON for world '{world_id}'")
                    save_action_log(world_id, act)
                except Exception as e:
                    print(f"[AI CORE ERROR] Error reading legacy action file: {e}")
    return act

def save_quest_log(world_id, ql):
    # Sanitize before saving to SQLite
    clean_short = [clean_utf8_to_ansi(e) for e in ql.get("short_term", [])]
    clean_intermediate = [clean_utf8_to_ansi(e) for e in ql.get("intermediate_chunks", [])]
    clean_longterm = clean_utf8_to_ansi(ql.get("long_term_summary", ""))
    
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = """INSERT OR REPLACE INTO quest_logs 
                 (world_id, long_term_summary, intermediate_chunks, short_term) 
                 VALUES (?, ?, ?, ?);"""
        try:
            with memory_write_lock:
                cursor.execute(sql, (
                    world_id,
                    clean_longterm,
                    json.dumps(clean_intermediate),
                    json.dumps(clean_short)
                ))
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save QuestLog to SQLite: {e}")
        db.close()

def compress_quest_log(api_key, model_name, world_id, quest_log):
    journal_entries = [entry for entry in quest_log.get("short_term", []) if entry.startswith("Journal:")]
    
    if len(journal_entries) >= 40:
        print("[AI SCRIBE AUTO QUEST] Compressing quest log...")
        prompt = prompt_generator.build_quest_compression_prompt(journal_entries)
        prompt_generator.write_prompt_logic_info(world_id, "Quest Chunk Compression", None, prompt)
        chunk_summary = call_gemini_single_prompt(api_key, model_name, prompt)
        if chunk_summary:
            print(f"[AI SCRIBE AUTO QUEST] Quest chunk summary synthesized: {chunk_summary}")
            quest_log["intermediate_chunks"].append(chunk_summary)
            
        quest_log["short_term"] = [entry for entry in quest_log["short_term"] if not entry.startswith("Journal:")]
        
    if len(quest_log.get("intermediate_chunks", [])) >= 40:
        print("[AI SCRIBE AUTO QUEST] Intermediate quest chunks limit reached. Synthesizing permanent history...")
        prompt = prompt_generator.build_mega_quest_compression_prompt(quest_log.get('long_term_summary', ''), quest_log["intermediate_chunks"])
        prompt_generator.write_prompt_logic_info(world_id, "Mega Quest Compression", None, prompt)
        new_quest_lt = call_gemini_single_prompt(api_key, model_name, prompt)
        if new_quest_lt:
            quest_log["long_term_summary"] = new_quest_lt
        quest_log["intermediate_chunks"] = []

def load_quest_log(world_id):
    loaded = False
    ql = {
        "long_term_summary": "",
        "intermediate_chunks": [],
        "short_term": []
    }
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT long_term_summary, intermediate_chunks, short_term FROM quest_logs ORDER BY (world_id = ?) DESC LIMIT 1;"
        try:
            cursor.execute(sql, (world_id,))
            row = cursor.fetchone()
            if row:
                ql["long_term_summary"] = row[0] or ""
                ql["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                ql["short_term"] = json.loads(row[2]) if row[2] else []
                loaded = True
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load QuestLog: {e}")
        db.close()
        
    if not loaded:
        world_dir = get_world_dir(world_id)
        fst_p = os.path.join(world_dir, "Quest_ShortTerm.json")
        fint_p = os.path.join(world_dir, "Quest_Intermediate.json")
        flt_p = os.path.join(world_dir, "Quest_LongTerm.json")
        if os.path.exists(fst_p) and os.path.exists(fint_p) and os.path.exists(flt_p):
            try:
                with open(fst_p, 'r', encoding='utf-8') as f:
                    ql["short_term"] = json.load(f).get("short_term", [])
                with open(fint_p, 'r', encoding='utf-8') as f:
                    ql["intermediate_chunks"] = json.load(f).get("intermediate_chunks", [])
                with open(flt_p, 'r', encoding='utf-8') as f:
                    ql["long_term_summary"] = json.load(f).get("long_term_summary", "")
                loaded = True
                save_quest_log(world_id, ql)
            except Exception as e:
                print(f"[AI CORE ERROR] Error reading quest files: {e}")
    return ql


def scene_player_data(request_data, world_id):
    """The player as the game sent them with the request, or as the world last saved them (name and sex)."""
    player = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
    if player.get("gender"):
        return player
    name, _race, gender, _class_name, _factions = load_player_status_from_env_json(world_id)
    return {"name": player.get("name") or name, "gender": gender}


def load_player_status_from_env_json(world_id):
    path = os.path.join(get_world_dir(world_id), "environment.json")
    if not os.path.exists(path):
        return "the player", "", "", "", "None"
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            player = data.get("player", {})
            name = player.get("name") or "the player"
            race = player.get("race") or "Caucasian"
            gender = player.get("gender") or "Male"
            class_name = player.get("class") or ""
            faction_str = prompt_generator.format_factions_list(player.get("factions"))
            return name, race, gender, class_name, faction_str
    except Exception as e:
        print(f"[ERROR] load_player_status_from_env_json error: {e}")
        return "the player", "", "", "", "None"


def _append_organic_quest_context(ss, world_id):
    db = open_db(world_id)
    if not db:
        return
    try:
        rows = db.execute(
            """SELECT title, giver_npc_id, status, faction_id, location, stakes
               FROM custom_quests
              WHERE world_id = ? AND status NOT IN ('completed', 'failed')
              ORDER BY created_at DESC LIMIT 8""",
            (world_id,),
        ).fetchall()
        if not rows:
            return
        ss.append("\n### Organic Narrative Pressures (tracked, not engine actions)")
        for title, giver, status, faction, location, stakes in rows:
            tags = [str(status or "offered")]
            if faction:
                tags.append(f"faction={faction}")
            if location:
                tags.append(f"location={location}")
            if stakes:
                tags.append(f"stakes={stakes}")
            ss.append(f"- {title} (giver: {giver or 'unknown'}; {', '.join(tags)})")
    except Exception as exc:
        print(f"[AI CORE WARNING] Failed to read organic quest seeds: {exc}")
    finally:
        db.close()


def _append_background_vision_context(ss, world_dir):
    # A prior idle-time summary may enrich non-chat work. Never expose even a
    # stale vision result while an active conversation is in flight.
    if _vision_gate.context_for_chat() is None:
        return
    path = os.path.join(world_dir, "background_vision.json")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as vf:
            observation = json.load(vf)
        ss.append("\n### Idle Background Vision Summary")
        ss.append(f"- **Observed cell**: {observation.get('cell', 'unknown cell')}")
        if observation.get("summary"):
            ss.append(f"- **Summary**: {observation.get('summary')}")
        if observation.get("entities"):
            ss.append(f"- **Recognized entities**: {', '.join(str(item) for item in observation['entities'])}")
        if observation.get("confidence") is not None:
            ss.append(f"- **Confidence**: {observation.get('confidence')}")
    except Exception:
        return


def format_environment_context(world_id):
    world_dir = get_world_dir(world_id)
    path = os.path.join(world_dir, "environment.json")
    if not os.path.exists(path):
        return ""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print(f"[ERROR] format_environment_context error reading JSON: {e}")
        return ""
        
    cell = data.get("active_cell", "unknown cell")
    player = data.get("player", {}) or {}

    name = player.get("name", "Unknown")
    race = player.get("race", "Unknown")
    gender = player.get("gender", "Unknown")
    class_name = player.get("class", "Unknown")
    level = player.get("level")
    
    attributes = player.get("attributes") or {}
    skills = player.get("skills") or {}
    is_sneaking = bool(player.get("is_sneaking"))
    weather = data.get("weather") or player.get("weather")
    game_time = data.get("game_time") or player.get("game_time")

    faction_str = prompt_generator.format_factions_list(player.get("factions"))

    eq_gear = player.get("equipped_gear") or []
    inv = player.get("inventory") or []

    ss = []
    ss.append("### Player Status & Stats")
    ss.append(f"- **Name**: {name} | **Race**: {race} | **Gender**: {gender} | **Level**: {level if level is not None else 'Unknown'}")
    ss.append(f"- **Class**: {class_name}")
    vital_parts = []
    for label, key in (("Health", "health"), ("Magicka", "magicka"), ("Fatigue", "fatigue")):
        vital = player.get(key)
        if isinstance(vital, dict) and vital.get("current") is not None:
            base = vital.get("base", vital.get("max"))
            value = str(vital["current"]) if base is None else f"{vital['current']}/{base}"
            vital_parts.append(f"{label} {value}")
    if vital_parts:
        ss.append(f"- **Vitals**: {' | '.join(vital_parts)}")
    if is_sneaking:
        ss.append("- **Posture**: Sneaking / crouching")
    if game_time or weather:
        tw_parts = []
        if game_time and str(game_time).lower() != "unknown":
            tw_parts.append(f"Time: {game_time}")
        if weather and str(weather).lower() != "unknown":
            tw_parts.append(f"Weather: {weather}")
        if tw_parts:
            ss.append(f"- **World Conditions**: {' | '.join(tw_parts)}")
    
    if attributes:
        attr_parts = [f"{k}: {v}" for k, v in attributes.items()]
        ss.append(f"- **Attributes**: {', '.join(attr_parts)}")
    
    if player.get("bounty") is not None:
        ss.append(f"- **Bounty**: {player['bounty']}")
    if player.get("reputation") is not None:
        ss.append(f"- **Reputation**: {player['reputation']}")
    if player.get("karma") is not None:
        try:
            _k = float(player["karma"])
            _kt = "Very Good" if _k >= 750 else "Good" if _k >= 250 else "Neutral" if _k > -250 else "Evil" if _k > -750 else "Very Evil"
            ss.append(f"- **Karma**: {player['karma']} ({_kt})")
        except (TypeError, ValueError):
            ss.append(f"- **Karma**: {player['karma']}")
    reps = [r for r in (player.get("reputations") or []) if isinstance(r, dict)]
    if reps:
        rep_parts = []
        for r in reps:
            fame, infamy = int(r.get("fame") or 0), int(r.get("infamy") or 0)
            rep_parts.append(f"{r.get('name')}: {reputation_title(fame, infamy)} (fame {fame}, infamy {infamy})")
        ss.append(f"- **Faction reputation**: {'; '.join(rep_parts)}")
    comps = [c for c in (player.get("companions") or []) if isinstance(c, dict) and c.get("name")]
    if comps:
        ss.append(f"- **Travelling with**: {', '.join(str(c['name']) for c in comps)}")
    hc = player.get("hardcore") if isinstance(player.get("hardcore"), dict) else {}
    if hc.get("enabled"):
        st = player.get("stats") if isinstance(player.get("stats"), dict) else {}
        needs = [f"{label} {st[key]}" for label, key in (("thirst", "dehydration"), ("hunger", "hunger"), ("sleep loss", "sleep_deprivation")) if st.get(key) not in (None, "")]
        ss.append("- **Hardcore survival**: " + (", ".join(needs) if needs else "on"))
    perks = [str(p.get("name")) for p in (player.get("perks") or []) if isinstance(p, dict) and p.get("name")]
    if perks:
        ss.append(f"- **Perks & traits**: {', '.join(perks[:24])}")
    
    if faction_str != "None":
        ss.append(f"- **Factions**: {faction_str}")
        

    if skills:
        skill_parts = [f"{k}: {v}" for k, v in skills.items()]
        ss.append(f"- **Skills**: {', '.join(skill_parts)}")
        
    ss.append("\n### Equipped Gear")
    if eq_gear:
        for item in eq_gear:
            if isinstance(item, dict):
                item_name = item.get("name", "Unnamed")
                item_id = item.get("id")
                gear_str = f"- {item_name}"
                if item_id:
                    gear_str += f" (ID: {item_id})"
                ss.append(gear_str)
            else:
                ss.append(f"- {item}")
    else:
        ss.append("- None")
        
    ss.append("\n### Player Inventory")
    if inv:
        for item in inv:
            if isinstance(item, dict):
                item_name = item.get("name", "Unnamed")
                item_id = item.get("id")
                count = item.get("count", 1)
                inv_str = f"- {item_name} x{count}"
                if item_id:
                    inv_str += f" (ID: {item_id})"
                ss.append(inv_str)
            else:
                ss.append(f"- {item}")
    else:
        ss.append("- Empty")
        
    target = data.get("target")
    if target and target != "null" and isinstance(target, dict):
        t_id = target.get("id")
        if t_id and t_id != "null":
            t_name = target.get("name", "Unknown")
            t_type = target.get("type", "NPC")
            t_race = target.get("race", "Unknown")
            t_gender = target.get("gender", "Unknown")
            t_class = target.get("class", "Unknown")
            t_level = target.get("level", 1)
            t_inv = target.get("inventory") or []
            t_faction = prompt_generator.format_factions_list(target.get("factions") or target.get("faction"))
            t_disp = target.get("disposition")
            t_hp = target.get("health") if isinstance(target.get("health"), dict) else None
            t_mp = target.get("magicka") if isinstance(target.get("magicka"), dict) else None
            t_fp = target.get("fatigue") if isinstance(target.get("fatigue"), dict) else None
            
            t_attitude = "Friendly / Warm & Receptive"
            if t_disp is not None:
                try:
                    disp = int(t_disp)
                    if disp <= 20: t_attitude = "Hostile / Despises you"
                    elif disp < 50: t_attitude = "Guarded / Cautious"
                    elif disp <= 74: t_attitude = "Friendly / Warm & Receptive"
                    elif disp <= 89: t_attitude = "Very Warm / Fond & Highly Helpful"
                    else: t_attitude = "Adoring / Deeply Affectionate & Devoted"
                except ValueError:
                    pass
                    
            ss.append("\n### Target Status & Stats")
            ss.append(f"- **Name**: {t_name} | **Type**: {t_type} | **Race**: {t_race} | **Gender**: {t_gender}")
            ss.append(f"- **Class**: {t_class} | **Level**: {t_level}")
            if t_hp or t_mp or t_fp:
                th_cur = (t_hp or {}).get("current", 0)
                th_base = (t_hp or {}).get("base", (t_hp or {}).get("max", 0))
                tm_cur = (t_mp or {}).get("current", 0)
                tm_base = (t_mp or {}).get("base", (t_mp or {}).get("max", 0))
                tf_cur = (t_fp or {}).get("current", 0)
                tf_base = (t_fp or {}).get("base", (t_fp or {}).get("max", 0))
                ss.append(f"- **Target Vitals**: Health {th_cur}/{th_base} | Magicka {tm_cur}/{tm_base} | Fatigue {tf_cur}/{tf_base}")
            if t_disp is not None:
                ss.append(f"- **Disposition**: {t_disp} ({t_attitude})")
            if t_faction and t_faction not in ("None", "null"):
                ss.append(f"- **Faction**: {t_faction}")
                
            ss.append("\n### Target Inventory")
            if t_inv:
                for item in t_inv:
                    if isinstance(item, dict):
                        item_name = item.get("name", "Unnamed")
                        item_id = item.get("id")
                        count = item.get("count", 1)
                        t_inv_str = f"- {item_name} x{count}"
                        if item_id:
                            t_inv_str += f" (ID: {item_id})"
                        ss.append(t_inv_str)
            else:
                ss.append("- Empty")
                
    nearby = data.get("nearby_entities", [])
    corpses = [e for e in nearby if "Corpse" in e.get("type", "") or "Dead" in e.get("type", "")]
    if corpses:
        ss.append("\n### DEAD BODIES & CORPSES PRESENT IN CELL")
        for c in corpses:
            c_name = c.get("name", "Unnamed Corpse")
            c_dist = c.get("distance", 9999)
            ss.append(f"- **DEAD BODY / CORPSE**: {c_name} (Type: {c.get('type')}, Distance: {c_dist} units)")

    ss.append("\n### Surrounding Cell Contents")
    ss.append(f"- **Active Cell**: {cell}")
    if nearby:
        ss.append("| Type | ID | Name | Proximity / Distance |")
        ss.append("| --- | --- | --- | --- |")
        grouped_clutter = {}
        for ent in nearby:
            e_type = ent.get("type", "Other")
            e_id = ent.get("id", "Unknown")
            e_name = ent.get("name", "Unnamed")
            dist = ent.get("distance", 9999)
            spatial_depth = ent.get("spatial_depth") or ent.get("proximity") or ""
            
            is_actor_or_key = any(k in e_type for k in ["NPC", "Creature", "Container", "Door", "Corpse", "Dead"])
            if is_actor_or_key:
                prox_tag = f"{spatial_depth.upper() or 'VICINITY'} ({dist} units)"
                ss.append(f"| {e_type} | {e_id} | {e_name} | {prox_tag} |")
            else:
                key = (e_type, e_id, e_name)
                if key not in grouped_clutter:
                    grouped_clutter[key] = {"count": 1, "min_dist": dist, "max_dist": dist, "depth": spatial_depth}
                else:
                    grouped_clutter[key]["count"] += 1
                    grouped_clutter[key]["min_dist"] = min(grouped_clutter[key]["min_dist"], dist)
                    grouped_clutter[key]["max_dist"] = max(grouped_clutter[key]["max_dist"], dist)
                    
        for (g_type, g_id, g_name), g_info in grouped_clutter.items():
            cnt = g_info["count"]
            d_min, d_max = g_info["min_dist"], g_info["max_dist"]
            dist_str = f"{d_min} units" if d_min == d_max else f"{d_min}-{d_max} units"
            name_display = f"{g_name} (x{cnt})" if cnt > 1 else g_name
            prox_tag = f"{(g_info['depth'] or 'vicinity').upper()} ({dist_str})"
            ss.append(f"| {g_type} | {g_id} | {name_display} | {prox_tag} |")
    else:
        ss.append("- No surrounding entities detected in cell.")

    _append_organic_quest_context(ss, world_id)
    _append_background_vision_context(ss, world_dir)
        
    return "\n".join(ss)

def tokenize(text):
    if not text:
        return []
    words = re.findall(r'\b\w{3,}\b', text.lower())
    stop_words = {'the', 'and', 'you', 'was', 'for', 'with', 'that', 'this', 'from', 'they', 'have'}
    return [w for w in words if w not in stop_words]

def search_game_database(world_id, prompt):
    keywords = tokenize(prompt)[:30]  # Cap to prevent SQLite expression tree overflow
    if not keywords:
        return []
    db = open_db(world_id)
    if not db:
        return []
    
    cursor = db.cursor()
    query_parts = []
    params = []
    for kw in keywords:
        query_parts.append("name LIKE ?")
        params.append(f"%{kw}%")
        
    if not query_parts:
        db.close()
        return []
        
    sql = "SELECT name, id, type FROM game_database WHERE " + " OR ".join(query_parts) + " LIMIT 50"
    try:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    except Exception as e:
        print(f"[AI RAG ERROR] Game DB SQL error: {e}")
        db.close()
        return []
        
    ranked = []
    for name, entity_id, entity_type in rows:
        tokens = tokenize(name)
        score = sum(1 for kw in keywords if kw in tokens)
        if score > 0:
            ranked.append(((entity_type, name, entity_id), score))
            
    ranked.sort(key=lambda x: x[1], reverse=True)
    results = []
    for (entity_type, name, entity_id), score in ranked[:5]:
        results.append(f"{entity_type}: \"{name}\" (ID: {entity_id})")
    db.close()
    return results

def search_custom_lore(world_id, prompt):
    keywords = tokenize(prompt)[:30]  # Cap to prevent SQLite expression tree overflow
    if not keywords:
        return []
    db = open_db(world_id)
    if not db:
        return []
        
    cursor = db.cursor()
    query_parts = []
    params = []
    for kw in keywords:
        query_parts.append("name LIKE ? OR lore LIKE ?")
        params.extend([f"%{kw}%", f"%{kw}%"])
        
    if not query_parts:
        db.close()
        return []
        
    sql = "SELECT name, lore FROM custom_lore WHERE " + " OR ".join(query_parts) + " LIMIT 50"
    try:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    except Exception as e:
        print(f"[AI RAG ERROR] Custom lore SQL error: {e}")
        db.close()
        return []
        
    ranked = []
    for name, lore in rows:
        tokens = tokenize(name) + tokenize(lore)
        score = sum(1 for kw in keywords if kw in tokens)
        if score > 0:
            ranked.append(((name, lore), score))
            
    ranked.sort(key=lambda x: x[1], reverse=True)
    results = []
    for (name, lore), score in ranked[:5]:
        results.append(f"{name}: {lore}")
    db.close()
    return results

def retrieve_relevant_narrative(prompt, permanent_entries, top_n=3):
    prompt_tokens = tokenize(prompt)
    if not prompt_tokens or not permanent_entries:
        return []
    ranked = []
    for entry in permanent_entries:
        entry_tokens = tokenize(entry)
        score = sum(1 for pt in prompt_tokens if pt in entry_tokens)
        if score > 0:
            ranked.append((entry, score))
    if not ranked:
        return []
    ranked.sort(key=lambda x: x[1], reverse=True)
    res = []
    for entry, score in ranked[:top_n]:
        res.append(entry)
    return res

def _turn_knowledge_lines(world_id, prompt, narrator_mem, npc_mem, npc_id):
    """Lore and memory looked up for what was just said, as prompt lines (may be empty)."""
    lines = []
    global_rag = retrieve_relevant_narrative(prompt, narrator_mem.get("permanent_entries", []))
    if global_rag:
        lines.append("### Relevant Global Knowledge")
        lines.extend(f"- {entry}" for entry in global_rag)
        lines.append("")
    if npc_id != "Narrator" and npc_mem.get("permanent_entries"):
        npc_rag = retrieve_relevant_narrative(prompt, npc_mem["permanent_entries"])
        if npc_rag:
            lines.append("### Deep Memory of This Relationship")
            lines.extend(f"- {entry}" for entry in npc_rag)
            lines.append("")
    db_ref_entries = search_game_database(world_id, prompt)
    if db_ref_entries:
        lines.append("### Game Database Factsheet (ESM/ESP Records Referenced)")
        lines.extend(f"- {entry}" for entry in db_ref_entries)
        lines.append("")
    custom_lore_entries = search_custom_lore(world_id, prompt)
    if custom_lore_entries:
        lines.append("### Custom Lore & Mod Information")
        lines.extend(f"- {entry}" for entry in custom_lore_entries)
        lines.append("")
    return lines

def _feed_player_turn(request_data, prompt, npc_name, greeting):
    """The player's side of a conversation turn, as the console shows it."""
    player = str((request_data.get("player_data") or {}).get("name") or request_data.get("player_name") or "You")
    text = " ".join(str(prompt or "").split())
    if greeting:
        console.feed(f"{player} approaches {npc_name}.", "quiet")
    elif text.startswith("The player "):  # the game's notice of an item exchange
        for mine, theirs in ((" to you", f" to {npc_name}"), (" from you", f" from {npc_name}"), (" by you", f" by {npc_name}")):
            text = text.replace(mine, theirs)
        console.feed(player + text[len("The player"):], "quiet")
    else:
        console.feed(f"{player}: {text}", "player")

def _dialogue_observation(request_data):
    """This request's scene in the canonical shape both engine adapters share."""
    enriched = dict(request_data) if isinstance(request_data, dict) else {}
    # Hydrate missing player/nearby/world fields from persisted environment.json so
    # partial or legacy callers never send a blind scene to the model.
    if not enriched.get("player_data") and not enriched.get("player"):
        world_id = sanitize_world_id(enriched.get("world_id", "default"))
        env_path = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as ef:
                    saved = json.load(ef)
                if isinstance(saved, dict):
                    if saved.get("player"):
                        enriched["player"] = saved["player"]
                    if not enriched.get("nearby_entities") and saved.get("nearby_entities"):
                        enriched["nearby_entities"] = saved["nearby_entities"]
                    if not enriched.get("active_cell") and saved.get("active_cell"):
                        enriched["active_cell"] = saved["active_cell"]
                    if not enriched.get("weather") and saved.get("weather"):
                        enriched["weather"] = saved["weather"]
                    if not enriched.get("game_time") and saved.get("game_time"):
                        enriched["game_time"] = saved["game_time"]
            except Exception:
                pass
    return normalize_observation(
        enriched,
        engine=str(enriched.get("engine") or enriched.get("source") or "unknown"),
        adapter="dialogue_context",
    )["observations"]

def extract_json_from_text(text):
    if not text:
        return None
    clean = str(text).strip()
    clean = re.sub(r"<(?:thought|think)>.*?</(?:thought|think)>", "", clean, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"^```(?:json|javascript|js)?\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\s*```\s*$", "", clean).strip()
    md_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", clean, re.IGNORECASE)
    candidates = [clean]
    if md_match:
        candidates.insert(0, md_match.group(1).strip())
    first_brace = clean.find("{")
    last_brace = clean.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(clean[first_brace : last_brace + 1])
    first_brack = clean.find("[")
    last_brack = clean.rfind("]")
    if first_brack != -1 and last_brack > first_brack:
        candidates.append(clean[first_brack : last_brack + 1])

    def _try_load(blob):
        blob = blob.strip()
        if not blob:
            return None
        try:
            return json.loads(blob)
        except Exception:
            pass
        # Local models often emit a trailing comma before } or ].
        repaired = re.sub(r",(\s*[}\]])", r"\1", blob)
        try:
            return json.loads(repaired)
        except Exception:
            pass
        try:
            obj, _idx = json.JSONDecoder().raw_decode(blob)
            return obj
        except Exception:
            return None

    for cand in candidates:
        parsed = _try_load(cand)
        if parsed is not None:
            return parsed

    # OpenMW timestamp line-wrap and key quote repair fallback
    try:
        repaired = re.sub(r'\"?([a-zA-Z0-9_]+)\"?\s*:\s*\[\d{2}:\d{2}:\d{2}\.\d{3}\s*[\*\w]?\]\s*(-?\d+)', r'"\1": \2', clean)
        repaired = re.sub(r'\[\d{2}:\d{2}:\d{2}\.\d{3}\s*[\*\w]?\]', '', repaired)
        return _try_load(repaired)
    except Exception:
        pass

    return None


def call_openai_compatible_api(endpoint_url, api_key, model, system_instruction, conversation_history, max_tokens=600, headers_extra=None, response_mime_type=None, should_stop=None, on_sentence=None, on_line=None):
    """Delegate OpenAI-compatible chat completion to `sentient_core.llm_client`."""
    return llm_client.call_openai_compatible_api(
        endpoint_url,
        api_key,
        model,
        system_instruction,
        conversation_history,
        max_tokens=max_tokens,
        headers_extra=headers_extra,
        response_mime_type=response_mime_type,
        should_stop=should_stop,
        on_sentence=on_sentence,
        on_line=on_line,
        wait_for_local_llm=wait_for_autostarted_local_llm,
    )


def call_gemini_api(api_key, model, system_instruction, conversation_history, max_tokens=600, fallback_model="gemini-2.5-flash-lite", response_mime_type=None, should_stop=None, on_sentence=None, on_line=None):
    """Route a model completion through `sentient_core.llm_client` (local-first default)."""
    # AI_REPLY_LANGUAGE: ask for spoken text in the player's language (no-op for English).
    lang_note = gameplay.language_instruction()
    if lang_note:
        system_instruction = f"{system_instruction or ''}{lang_note}"
    return llm_client.call_llm(
        api_key,
        model,
        system_instruction,
        conversation_history,
        config=LLM_CONFIG,
        max_tokens=max_tokens,
        fallback_model=fallback_model,
        response_mime_type=response_mime_type,
        should_stop=should_stop,
        on_sentence=on_sentence,
        on_line=on_line,
        wait_for_local_llm=wait_for_autostarted_local_llm,
    )

def call_gemini_single_prompt(api_key, model, prompt, max_tokens=400, system_instruction="You are the Wasteland Master Mind chronicler, maintaining strict lore accuracy, dry authentic post-apocalyptic wit, and campaign chronicle consistency.", response_mime_type=None, should_stop=None):
    history = [{"role": "user", "text": game_lore.localize(prompt)}]
    return call_gemini_api(api_key, model, system_instruction, history, max_tokens=max_tokens, response_mime_type=response_mime_type, should_stop=should_stop)

def p_name_for_events(player):
    name = str((player or {}).get("name") or "").strip() if isinstance(player, dict) else ""
    return name or "The Courier"


def reputation_title(fame, infamy):
    """New Vegas-style reputation title from fame and infamy points."""
    fame, infamy = max(0, int(fame or 0)), max(0, int(infamy or 0))
    if fame == 0 and infamy == 0:
        return "Neutral"
    if infamy == 0:
        return "Accepted" if fame < 10 else "Liked" if fame < 25 else "Idolized"
    if fame == 0:
        return "Shunned" if infamy < 10 else "Hated" if infamy < 25 else "Vilified"
    if fame >= 2 * infamy:
        return "Good-Natured Rascal" if infamy >= 10 else "Smiling Troublemaker"
    if infamy >= 2 * fame:
        return "Sneering Punk" if fame < 10 else "Unpredictable"
    return "Mixed"


def clean_utf8_to_ansi(text):
    if not text:
        return ""
    replacements = {
        "\u2019": "'",
        "\u2018": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2014": " - ",
        "\u2013": "-",
        "\u2026": "...",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    if gameplay.is_english():
        return text.encode('ascii', errors='ignore').decode('ascii')
    # AI_REPLY_LANGUAGE is not English: keep letters of every script and drop only emoji/symbol blocks.
    return "".join(ch for ch in text if ord(ch) < 0x2000 or ch in "№")

def strip_memory_markdown(text):
    """Strip markdown formatting from a memory entry so it stores as clean readable text."""
    if not text:
        return text
    import re
    # Remove horizontal rules
    text = re.sub(r'\n\s*\*{3,}\s*\n', '\n', text)
    text = re.sub(r'\n\s*-{3,}\s*\n', '\n', text)
    # Remove markdown headers (## Header, ### Header etc.)
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
    # Remove bold/italic markers (**text** -> text, *text* -> text)
    text = re.sub(r'\*{2,3}(.*?)\*{2,3}', r'\1', text)
    text = re.sub(r'\*(.*?)\*', r'\1', text)
    # Remove leading bullet dashes that are part of markdown lists
    text = re.sub(r'^\*\s+', '', text, flags=re.MULTILINE)
    # Collapse excessive blank lines to a single newline
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

def load_target_stats_from_env(world_id, target_id):
    world_dir = get_world_dir(world_id)
    path = os.path.join(world_dir, "environment.json")
    if not os.path.exists(path):
        return None
    try:
        target_low = str(target_id or "").strip().lower()
        target_base = target_low.split("#", 1)[0]
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            target = data.get("target")
            if target and target != "null" and isinstance(target, dict):
                t_id = str(target.get("id") or "").strip().lower()
                t_inst = str(target.get("instance_id") or "").strip().lower()
                t_key = f"{t_id}#{t_inst}" if (t_id and t_inst and "#" not in t_id) else t_id
                if t_id and (t_key == target_low or t_id == target_low or t_id == target_base):
                    return target
    except Exception as e:
        print(f"[ERROR] load_target_stats_from_env error: {e}")
    return None

def get_or_create_personality(api_key, model_name, world_id, npc_id, npc_name, entity_type):
    if npc_id == "Narrator" or npc_id == "Eavesdrop_Session":
        return None, None
        
    db = open_db(world_id)
    if not db:
        return None, None
        
    cursor = db.cursor()
    try:
        # Discovery seeds an uninitialized baseline before the player can
        # speak. Return that baseline immediately; the batch worker upgrades
        # it asynchronously instead of starting a one-off LLM bio generation
        # inside an active conversation.
        cursor.execute(
            "SELECT personality_summary, long_term_goals, initialized FROM character_personality WHERE npc_id = ? ORDER BY (world_id = ?) DESC LIMIT 1",
            (npc_id, world_id),
        )
        row = cursor.fetchone()
        if row:
            summary, goals = row[0] or "", row[1] or ""
            canon_entry = prompt_generator.get_canonical_npc_lore(npc_id, npc_name)
            if canon_entry and any(bad in summary.lower() for bad in ["begging", "mud hut", "leave this dreadful", "awaiting a vessel", "dirt-farming"]):
                print(f"[AI CORE HEAL] Self-healing corrupted canonical personality for '{npc_name}' in SQLite...")
                summary = canon_entry["home_details"]
                goals = f"Maintain home at {canon_entry['residence']}, conduct daily affairs, and preserve standards."
                cursor.execute("UPDATE character_personality SET personality_summary = ?, long_term_goals = ? WHERE world_id = ? AND npc_id = ?",
                               (summary, goals, world_id, npc_id))
                db.commit()
            db.close()
            return summary, goals
    except Exception as e:
        print(f"[AI CORE ERROR] Failed to query personality from DB: {e}")
        db.close()
        return None, None
        
    db.close()
    
    target_stats = load_target_stats_from_env(world_id, npc_id) or {}
    t_name = target_stats.get('name', npc_name)
    t_type = target_stats.get('type', entity_type)
    t_race = target_stats.get('race', 'Caucasian')
    t_gender = target_stats.get('gender', 'Unknown')
    t_class = target_stats.get('class', 'citizen')
    t_level = target_stats.get('level', 1)
    t_faction = target_stats.get('faction', 'None')
    t_disp = target_stats.get('disposition')
    t_cell = target_stats.get('cell') or "Goodsprings"

    canon_entry = prompt_generator.get_canonical_npc_lore(str(npc_id or "").split("#", 1)[0], npc_name)
    if canon_entry:
        personality_summary = str(
            canon_entry.get("home_details")
            or f"Established resident of {canon_entry.get('cell', t_cell)}."
        )
        long_term_goals = (
            f"Maintain home at {canon_entry.get('residence', t_cell)} "
            f"and conduct daily affairs in {canon_entry.get('cell', t_cell)}."
        )
        init_flag = 1
    else:
        personality_summary, long_term_goals = dialogue_context.build_baseline_personality(
            t_name,
            race=str(t_race or "Caucasian"),
            class_name=str(t_class or "citizen"),
            faction=str(t_faction or ""),
            cell=str(t_cell or game_lore.place()),
            entity_type=str(t_type or entity_type or "NPC"),
        )
        init_flag = 0

    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        try:
            cursor.execute("""INSERT OR REPLACE INTO character_personality 
                             (world_id, npc_id, personality_summary, long_term_goals, initialized) 
                             VALUES (?, ?, ?, ?, ?)""", 
                           (world_id, npc_id, personality_summary, long_term_goals, init_flag))
            db.commit()
            print(f"[AI CORE HUB] Seeded instant role-grounded personality for '{npc_name}' ({t_race} {t_class}).")
        except Exception as ex:
            print(f"[AI CORE ERROR] Failed to save initial personality to SQLite: {ex}")
        db.close()

    return personality_summary, long_term_goals

# ==============================================================================
# BATCH DISCOVERY PRE-GENERATION & INTERACTIVE PRIORITY SYSTEM
# ==============================================================================
active_interactive_lock = threading.Lock()
active_interactive_count = 0
last_interactive_end = 0.0  # time.monotonic() when the last conversation request finished

# Background model calls wait this long after the player's last conversation request. The
# local model server keeps one conversation in its cache, so a background call between
# turns would make the player's next line re-read the whole conversation.
CONVERSATION_QUIET_SECONDS = 45.0

# Map updates and waiting for microphone input must not keep extending the quiet window.
NON_INTERACTIVE_COMMANDS = {
    "sync_environment", "record_event", "record_dialogue", "load_game", "quickload",
    "save_game", "save_checkpoint", "quicksave", "fork", "background_vision",
    "vision_observation", "radiant_conversation", "ambient_bark", "ping", "test",
    "shutdown", "cancel_microphone_listen", "play_host_audio", "player_pose", "listen_for_speech",
    "scene_lines", "scene_cancelled",
}

def begin_interactive_request():
    global active_interactive_count
    with active_interactive_lock:
        active_interactive_count += 1

def end_interactive_request():
    global active_interactive_count, last_interactive_end
    with active_interactive_lock:
        active_interactive_count = max(0, active_interactive_count - 1)
        last_interactive_end = time.monotonic()

def background_should_wait():
    """True while the player is in a conversation or spoke in the last
    CONVERSATION_QUIET_SECONDS, so background model calls never delay their reply."""
    with active_interactive_lock:
        return active_interactive_count > 0 or time.monotonic() - last_interactive_end < CONVERSATION_QUIET_SECONDS


def background_wait_seconds():
    """Seconds until background talk may run again (0 = now). While a conversation request is still open
    the whole quiet window is reported; the game simply asks again after it."""
    with active_interactive_lock:
        if active_interactive_count > 0:
            return CONVERSATION_QUIET_SECONDS
        return max(0.0, CONVERSATION_QUIET_SECONDS - (time.monotonic() - last_interactive_end))


def player_busy_skip():
    """The refusal for a radiant scene or bark while the player is talking. retry_after tells the game when
    to ask again, so it does not gather and hold NPCs for a scene that would be refused."""
    return json.dumps({
        "status": "skipped",
        "reason": "player_busy",
        "retry_after": round(max(1.0, background_wait_seconds()), 1),
    })


_radiant_lock = threading.Lock()
# A scene reaches the feed and memories only with the lines the game reports it played (Fallout 3 2026-12-07, New
# Vegas 2026-12-07): a scene the game ended (the group broke up, the player walked away, a door) is recorded as heard.
SCENE_LEDGER = SceneLedger()
_LISTEN_SESSION_LOCK = threading.Lock()
_LISTEN_SESSION_OWNER = {}  # world_id -> token of the newest scene; an older scene must not overwrite its transcript
_AMBIENT_BARK_COOLDOWN_SECONDS = 120.0
_ambient_bark_last = {}  # (world_id, npc_id.lower()) -> time.monotonic()
_ambient_bark_lock = threading.Lock()

# 3-Tier Eavesdrop Memory: remember which NPCs had live LOS + detection of the player
# in the current cell within the last 180s (cleared on load/quickload/fork).
_RECENT_SIGHTING_WINDOW_SECONDS = 180.0
_recent_player_sightings = {}  # (world_id, npc_key_lower) -> dict
_recent_sightings_lock = threading.Lock()


def clear_recent_player_sightings(world_id=None):
    """Clear recent player sightings for one world (or all worlds when world_id is None)."""
    with _recent_sightings_lock:
        if world_id is None:
            _recent_player_sightings.clear()
            return
        w_str = str(world_id or "").strip()
        for key in [k for k in _recent_player_sightings if k[0] == w_str]:
            _recent_player_sightings.pop(key, None)


def _infer_actor_race(entity_id, raw_name="", race="", entity_type="NPC", creature_type=""):
    """Return a clean New Vegas race or creature subtype ('robot'/'feral'/'mutant'/'creature')."""
    etype_low = str(entity_type or "NPC").strip().lower()
    raw_race = str(race or "").strip()
    raw_race_low = raw_race.lower()
    if "creature" in etype_low:
        if raw_race_low in ("robot", "feral", "mutant", "construct", "automaton"):
            return raw_race_low
        try:
            from sentient_core import name_generator as _ng
            return _ng.classify_creature_category(f"{entity_id or ''} {raw_name or ''}", creature_type=str(creature_type or ""))
        except Exception:
            return "creature"
    if raw_race and raw_race_low not in ("unknown", "none", "null", "creature", "npc"):
        return raw_race

    probe = f"{entity_id or ''} {raw_name or ''}".lower()
    if "ghoul" in probe:
        return "Ghoul"
    if any(tok in probe for tok in ("supermutant", "super mutant", "mutant")):
        return "SuperMutant"
    if any(tok in probe for tok in ("chinese", "asian", "remnant")):
        return "Asian"
    if "hispanic" in probe:
        return "Hispanic"
    if "africanamerican" in probe or "african american" in probe:
        return "AfricanAmerican"
    return "Caucasian"


def _is_generic_actor_identity(entity_id, raw_name="", entity_type="", creature_type=""):
    try:
        from sentient_core import name_generator as _ng
        return bool(
            _ng.is_generic_actor_name(
                str(raw_name or entity_id or ""),
                entity_type=str(entity_type or ""),
                creature_type=str(creature_type or ""),
            )
        )
    except Exception:
        return False


def _canonical_actor_key(entity_id, raw_name="", instance_id="", entity_type="", creature_type=""):
    """Build stable per-instance entity key (`recordId#instance_id`) for generic New Vegas actors (base form#reference form)."""
    base_id = str(entity_id or "").strip()
    inst = str(instance_id or "").strip()
    if not base_id:
        return ""
    if "#" in base_id or not inst:
        return base_id
    if not _is_generic_actor_identity(base_id, raw_name, entity_type=entity_type, creature_type=creature_type):
        return base_id
    try:
        from sentient_core import name_generator as _ng
        return str(_ng.canonical_generic_entity_key(base_id, inst, is_generic=True))
    except Exception:
        return f"{base_id}#{inst}"


def _resolve_actor_identity(
    world_id,
    entity_id,
    raw_name,
    *,
    race="",
    gender="",
    role="",
    entity_type="NPC",
    instance_id="",
    creature_type="",
):
    """Resolve canonical (effective_id, display_name) for any NPC/creature (vanilla or modded)."""
    base_id = str(entity_id or "").strip()
    raw_disp = str(raw_name or base_id).strip()
    if not base_id or base_id.lower() in ("player", "narrator"):
        return base_id, raw_disp

    inst = str(instance_id or "").strip()
    ctype = str(creature_type or "").strip()
    effective_id = _canonical_actor_key(base_id, raw_disp, inst, entity_type=entity_type, creature_type=ctype)
    if not gameplay.is_on("GENERATED_NAMES_ENABLED"):
        # Generated names switched off: keep each actor's own memory slot, but show the game's own name.
        from sentient_core import name_generator as _ng
        return effective_id, (_ng.strip_instance_number(raw_disp) or raw_disp)
    inferred_race = _infer_actor_race(base_id, raw_disp, race, entity_type, creature_type=ctype)
    effective_role = str(role or "").strip() or (
        "creature" if "creature" in str(entity_type or "").lower() else "citizen"
    )
    clean_gender = str(gender or "").strip()

    try:
        display_name = game_memory.get_clean_name_for_display(
            world_id,
            effective_id,
            raw_disp,
            race=inferred_race,
            role=effective_role,
            gender=clean_gender,
            instance_id=inst,
            entity_type=str(entity_type or ""),
            creature_type=ctype,
        )
    except TypeError:
        display_name = game_memory.get_clean_name_for_display(
            world_id,
            effective_id,
            raw_disp,
            race=inferred_race,
            role=effective_role,
        )
    return effective_id, str(display_name or raw_disp).strip()


def _resolve_actor_dict(world_id, actor_obj):
    """Return a shallow copy of an actor dict with persistent custom name & per-instance key."""
    if not isinstance(actor_obj, dict):
        return actor_obj
    out = dict(actor_obj)
    raw_id = str(out.get("id") or out.get("npc_id") or out.get("record_id") or "").strip()
    if not raw_id or raw_id.lower() in ("player", "narrator"):
        return out
    etype = str(out.get("type") or out.get("entity_type") or "NPC").strip()
    if etype.lower() in ("door", "container", "activator", "static", "item", "weapon", "armor", "book"):
        return out
    stats = out.get("stats") if isinstance(out.get("stats"), dict) else {}
    raw_name = str(out.get("raw_name") or out.get("name") or raw_id).strip()
    inst = str(out.get("instance_id") or "").strip()
    race = out.get("race") or stats.get("race") or ""
    gender = out.get("gender") or stats.get("gender") or ""
    role = out.get("class") or stats.get("class") or etype
    ctype = str(out.get("creature_type") or stats.get("creature_type") or "").strip()
    eff_id, disp_name = _resolve_actor_identity(
        world_id,
        raw_id,
        raw_name,
        race=race,
        gender=gender,
        role=role,
        entity_type=etype,
        instance_id=inst,
        creature_type=ctype,
    )
    out.setdefault("raw_id", raw_id.split("#", 1)[0])
    out.setdefault("raw_name", raw_name)
    out["id"] = eff_id
    if "npc_id" in out:
        out["npc_id"] = eff_id
    out["name"] = disp_name
    inferred_race = _infer_actor_race(raw_id, raw_name, race, etype)
    if not out.get("race") or str(out.get("race")).strip().lower() in ("unknown", "none"):
        out["race"] = inferred_race
    return out


def record_player_sighting(world_id, actor_key, cell, *, player_name="", player_race="", npc_name=""):
    """Record that an actor currently has live LOS + detection of the player in `cell`."""
    w_str = str(world_id or "").strip()
    akey = str(actor_key or "").strip().lower()
    if not w_str or not akey or akey in ("player", "narrator"):
        return
    now = time.monotonic()
    entry = {
        "ts": now,
        "cell": str(cell or "").strip().lower(),
        "player_name": str(player_name or "").strip(),
        "player_race": str(player_race or "").strip(),
        "npc_name": str(npc_name or actor_key).strip(),
    }
    with _recent_sightings_lock:
        _recent_player_sightings[(w_str, akey)] = entry
        if len(_recent_player_sightings) > 512:
            expired = [
                k for k, v in _recent_player_sightings.items()
                if (now - float(v.get("ts") or 0.0)) > _RECENT_SIGHTING_WINDOW_SECONDS
            ]
            for k in expired:
                _recent_player_sightings.pop(k, None)


def _extract_actor_los_and_det(actor_obj):
    if not isinstance(actor_obj, dict):
        return False, False
    los_val = actor_obj.get("los_to_player")
    if los_val is None:
        los_obj = actor_obj.get("line_of_sight")
        if isinstance(los_obj, dict) and los_obj.get("available") is not False:
            los_val = los_obj.get("visible")
    det_val = actor_obj.get("detected_player")
    if det_val is None:
        det_obj = actor_obj.get("detection")
        if isinstance(det_obj, dict) and det_obj.get("available") is not False:
            det_val = det_obj.get("detected")
    return (los_val is True), (det_val is True)


def record_sightings_from_payload(world_id, request_data):
    """Scan any incoming engine payload and record live LOS+detection sightings."""
    if not world_id or not isinstance(request_data, dict):
        return
    p_data = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
    active_cell = str(request_data.get("active_cell") or p_data.get("cell") or "").strip()
    player_name = str(p_data.get("name") or "").strip()
    player_race = str(p_data.get("race") or "").strip()

    # Honor explicit negative top-level perception overrides for the primary target NPC
    top_npc_raw = str(request_data.get("npc_id") or "").strip()
    top_target = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else {}
    top_inst = str(request_data.get("instance_id") or top_target.get("instance_id") or "").strip()
    top_name = str(request_data.get("npc") or top_target.get("name") or top_npc_raw).strip()
    top_key = _canonical_actor_key(top_npc_raw, top_name, top_inst).lower() if top_npc_raw else ""
    suppressed_keys = set()
    if top_key and (request_data.get("los_to_player") is False or request_data.get("detected_player") is False):
        suppressed_keys.add(top_key)
        suppressed_keys.add(top_npc_raw.lower())

    def _maybe_record(actor_obj):
        if not isinstance(actor_obj, dict):
            return
        raw_id = str(actor_obj.get("id") or actor_obj.get("npc_id") or "").strip()
        if not raw_id or raw_id.lower() in ("player", "narrator"):
            return
        raw_name = str(actor_obj.get("raw_name") or actor_obj.get("name") or raw_id).strip()
        inst = str(actor_obj.get("instance_id") or "").strip()
        eff_key = _canonical_actor_key(raw_id, raw_name, inst).lower()
        if eff_key in suppressed_keys or raw_id.lower() in suppressed_keys:
            return
        has_los, has_det = _extract_actor_los_and_det(actor_obj)
        if has_los and has_det:
            record_player_sighting(
                world_id,
                eff_key,
                active_cell or str(actor_obj.get("cell") or ""),
                player_name=player_name,
                player_race=player_race,
                npc_name=str(actor_obj.get("name") or raw_name),
            )

    for ent in (request_data.get("nearby_entities") or []):
        _maybe_record(ent)
    for part in (request_data.get("participants") or []):
        _maybe_record(part)
    for grp in (request_data.get("candidate_groups") or []):
        if isinstance(grp, list):
            for part in grp:
                _maybe_record(part)
    if top_target:
        _maybe_record(top_target)
    if top_key and request_data.get("los_to_player") is True and request_data.get("detected_player") is True:
        record_player_sighting(
            world_id,
            top_key,
            active_cell,
            player_name=player_name,
            player_race=player_race,
            npc_name=top_name,
        )


def get_recently_detected_speakers(world_id, participants, active_cell=""):
    """Return `(witness_names, meta)` for participants who spotted the player in this cell within 180s."""
    w_str = str(world_id or "").strip()
    if not w_str or not participants:
        return [], {}
    now = time.monotonic()
    cell_low = str(active_cell or "").strip().lower()
    witnesses = []
    seen_names = set()
    meta = {}

    with _recent_sightings_lock:
        for p_obj in participants:
            if not isinstance(p_obj, dict):
                continue
            pid = str(p_obj.get("id") or p_obj.get("npc_id") or "").strip()
            pname = str(p_obj.get("name") or pid).strip()
            raw_name = str(p_obj.get("raw_name") or pname).strip()
            inst = str(p_obj.get("instance_id") or "").strip()
            if not pid:
                continue
            eff_key = _canonical_actor_key(pid, raw_name, inst).lower()
            entry = _recent_player_sightings.get((w_str, eff_key))
            if entry is None and "#" not in eff_key and pid.lower() != eff_key:
                entry = _recent_player_sightings.get((w_str, pid.lower()))
            if not entry:
                continue
            age = now - float(entry.get("ts") or 0.0)
            if age > _RECENT_SIGHTING_WINDOW_SECONDS:
                _recent_player_sightings.pop((w_str, eff_key), None)
                continue
            seen_cell = str(entry.get("cell") or "").strip().lower()
            if cell_low and seen_cell and seen_cell != cell_low:
                continue
            label = pname or str(entry.get("npc_name") or pid)
            if label.lower() not in seen_names:
                seen_names.add(label.lower())
                witnesses.append(label)
            if not meta.get("player_race") and entry.get("player_race"):
                meta["player_race"] = entry["player_race"]
            meta["age_seconds"] = min(float(meta.get("age_seconds", age)), age)
    return witnesses, meta

KNOWN_INITIALIZED_NPCS = set() # Set of (world_id, npc_id.lower())
PENDING_PREGEN_QUEUE = []      # List of candidate dicts
PREGEN_IN_FLIGHT = set()       # (world_id, npc_id.lower()) of bios being written right now
PREGEN_LOCK = threading.Lock()
PREGEN_EVENT = threading.Event()

def _pregen_key(candidate):
    return (candidate.get("world_id"), str(candidate.get("id", "")).lower())

def _take_pregen_batch(limit):
    """Up to `limit` waiting candidates, now counted as in flight."""
    with PREGEN_LOCK:
        batch = PENDING_PREGEN_QUEUE[:limit]
        del PENDING_PREGEN_QUEUE[:len(batch)]
        PREGEN_IN_FLIGHT.update(_pregen_key(c) for c in batch)
    return batch

def _release_pregen_batch(batch, requeue=False):
    """These candidates are no longer in flight; with requeue they wait again, first in line."""
    with PREGEN_LOCK:
        if requeue:
            PENDING_PREGEN_QUEUE[:0] = batch
        PREGEN_IN_FLIGHT.difference_update(_pregen_key(c) for c in batch)

def build_batch_personality_init_prompt(candidates):
    char_descs = []
    for i, c in enumerate(candidates, 1):
        desc = (
            f"{i}. ID: {c['id']} | Name: {c['name']} | Type: {c['type']} | "
            f"Race: {c['race']} | Class: {c['class']} | Gender: {c['gender']} | "
            f"Faction: {c['faction']} | Location: {c['cell']}"
        )
        char_descs.append(desc)
    
    chars_text = "\n".join(char_descs)
    prompt = (
        "You are the Wasteland Master Mind personality engine for Fallout: New Vegas.\n"
        "Generate a distinct, immersive, lore-accurate personality and 1-2 realistic long-term goals "
        "grounded in the Mojave Wasteland for each of the following characters.\n\n"
        "Characters to initialize:\n"
        f"{chars_text}\n\n"
        "Directives:\n"
        "- Personality Summary: 1-2 sentences capturing their demeanor, accent/tone, and attitude toward life in the Mojave Wasteland.\n"
        "- Long-term Goals: 1-2 practical motivations anchored to their current job, faction, or survival (no random desires to leave).\n"
        "- Maintain authentic Fallout: New Vegas lore (frontier grit, NCR discipline, Legion brutality, House's cold calculation, Fiend and Powder Ganger menace, caps economy).\n\n"
        "Output MUST be a single raw JSON array containing an object for each character, matching this schema exactly:\n"
        "[\n"
        "  {\n"
        '    "id": "<Exact character ID>",\n'
        '    "personality_summary": "<Summary text>",\n'
        '    "long_term_goals": "<Goals text>"\n'
        "  }\n"
        "]"
    )
    return prompt

def discover_and_queue_nearby_entities(world_id, nearby_entities, active_cell):
    """
    Scans incoming nearby entities, identifies uninitialized actors,
    seeds instant baselines, and queues them for batched pre-generation.
    """
    global PENDING_PREGEN_QUEUE
    if not world_id or not nearby_entities or not isinstance(nearby_entities, list):
        return

    new_candidates = []
    db = open_db(world_id)
    cursor = db.cursor() if db else None

    with PREGEN_LOCK:
        queued_ids = {c["id"].lower() for c in PENDING_PREGEN_QUEUE if c.get("world_id") == world_id}
        queued_ids |= {npc_id for (w_id, npc_id) in PREGEN_IN_FLIGHT if w_id == world_id}

        for ent in nearby_entities:
            if not isinstance(ent, dict):
                continue
            raw_ent_id = str(ent.get("id") or ent.get("record_id") or "").strip()
            if not raw_ent_id or raw_ent_id.lower() == "player":
                continue

            ent_type = str(ent.get("type") or ent.get("entity_type") or "").strip()
            stats = ent.get("stats") or {}
            is_actor = "npc" in ent_type.lower() or "creature" in ent_type.lower() or bool(stats)
            if not is_actor:
                continue

            raw_actor_name = str(ent.get("raw_name") or ent.get("name") or raw_ent_id).strip()
            ent_instance_id = str(ent.get("instance_id") or "").strip()
            ent_creature_type = str(ent.get("creature_type") or stats.get("creature_type") or "").strip()
            c_race = _infer_actor_race(
                raw_ent_id,
                raw_actor_name,
                ent.get("race") or stats.get("race") or "",
                ent_type,
                creature_type=ent_creature_type,
            )
            c_gender = ent.get("gender") or stats.get("gender") or "Unknown"
            c_class = ent.get("class") or stats.get("class") or ("creature" if "creature" in ent_type.lower() else "citizen")
            c_faction = ent.get("faction") or stats.get("faction") or "None"
            ent_id, resolved_actor_name = _resolve_actor_identity(
                world_id,
                raw_ent_id,
                raw_actor_name,
                race=str(c_race),
                gender=str(c_gender),
                role=str(c_class),
                entity_type=ent_type or "NPC",
                instance_id=ent_instance_id,
                creature_type=ent_creature_type,
            )
            if not ent_id or ent_id.lower() in queued_ids:
                continue
            cache_key = (world_id, ent_id.lower())
            base_ent_id = ent_id.split("#", 1)[0]
            bio_fingerprint = hashlib.sha256(json.dumps({
                "name": raw_actor_name,
                "race": str(c_race),
                "gender": str(c_gender),
                "class": str(c_class),
                "faction": str(c_faction),
            }, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:32]
            bio_revision = 0

            # Check SQLite and invalidate only when authoritative actor facts
            # change.  This keeps bios stable while still allowing faction,
            # class, race, or identity changes to trigger a new batch job.
            is_in_db = False
            if cursor:
                try:
                    cursor.execute("""SELECT initialized, COALESCE(bio_fingerprint, ''),
                                           COALESCE(bio_revision, 0)
                                      FROM character_personality
                                     WHERE world_id = ? AND LOWER(npc_id) = ?""",
                                   (world_id, ent_id.lower()))
                    row = cursor.fetchone()
                    if row:
                        bio_revision = int(row[2] or 0)
                    if row and row[0] and row[1] == bio_fingerprint:
                        is_in_db = True
                        KNOWN_INITIALIZED_NPCS.add(cache_key)
                    elif row and row[1] != bio_fingerprint:
                        bio_revision += 1
                        cursor.execute("""UPDATE character_personality
                                            SET initialized = 0, bio_fingerprint = ?, bio_revision = ?
                                          WHERE world_id = ? AND npc_id = ?""",
                                       (bio_fingerprint, bio_revision, world_id, ent_id))
                        db.commit()
                except Exception:
                    pass

            if not is_in_db:
                # 0-Token Canon Check: Named NPCs in Fallout3.esm and the DLC masters
                # already have deterministic canon lore in data/esm_npc_canon.json. Seed them
                # as initialized=1 immediately without spending background LLM tokens.
                canon_entry = prompt_generator.get_canonical_npc_lore(base_ent_id, raw_actor_name)
                if canon_entry and cursor:
                    try:
                        canon_sum = canon_entry.get("home_details") or f"Established resident of {canon_entry.get('cell', active_cell)}."
                        canon_goals = f"Maintain home at {canon_entry.get('residence', active_cell)} and conduct daily affairs in {canon_entry.get('cell', active_cell)}."
                        cursor.execute("""INSERT OR REPLACE INTO character_personality
                                         (world_id, npc_id, personality_summary, long_term_goals,
                                          initialized, bio_revision, bio_fingerprint)
                                         VALUES (?, ?, ?, ?, 1, ?, ?)""",
                                       (world_id, ent_id, canon_sum, canon_goals, bio_revision, bio_fingerprint))
                        db.commit()
                        KNOWN_INITIALIZED_NPCS.add(cache_key)
                        continue
                    except Exception:
                        pass

                # Generic actors already received their persistent custom lore name above.
                c_name = resolved_actor_name
                # Instant baseline seed in SQLite so no delay if player talks immediately
                if cursor:
                    try:
                        base_sum = f"A {c_race} {c_class} living in {game_lore.place(active_cell)}."
                        base_goals = f"Carry out daily responsibilities as a {c_class} and survive."
                        cursor.execute("""INSERT OR IGNORE INTO character_personality
                                         (world_id, npc_id, personality_summary, long_term_goals,
                                          initialized, bio_revision, bio_fingerprint)
                                         VALUES (?, ?, ?, ?, 0, ?, ?)""",
                                       (world_id, ent_id, base_sum, base_goals, bio_revision, bio_fingerprint))
                        db.commit()
                    except Exception:
                        pass

                cand_info = {
                    "world_id": world_id,
                    "id": ent_id,
                    "name": c_name,
                    "type": "Creature" if "creature" in ent_type.lower() else "NPC",
                    "race": c_race,
                    "gender": c_gender,
                    "class": c_class,
                    "faction": c_faction,
                    "cell": active_cell or game_lore.place(),
                    "bio_revision": bio_revision,
                    "bio_fingerprint": bio_fingerprint,
                }
                new_candidates.append(cand_info)
                PENDING_PREGEN_QUEUE.append(cand_info)
                queued_ids.add(ent_id.lower())

    if db:
        try:
            db.close()
        except Exception:
            pass

    if new_candidates:
        print(f"[AI CORE DISCOVERY] Discovered {len(new_candidates)} uninitialized NPC(s) in {active_cell}: {', '.join(c['name'] for c in new_candidates)}. Queued for batch pre-generation.")
        PREGEN_EVENT.set()

def _save_pregenerated_bios(w_id, cand_list, raw_json):
    """Store the bios from one batch reply; returns how many were saved."""
    if not raw_json:
        return 0
    parsed_array = extract_json_from_text(raw_json)
    if isinstance(parsed_array, dict):
        if "personality_summary" in parsed_array:
            parsed_array = [parsed_array]
        else:
            for val in parsed_array.values():
                if isinstance(val, list):
                    parsed_array = val
                    break
            if isinstance(parsed_array, dict):
                dict_items = [v for v in parsed_array.values() if isinstance(v, dict) and "personality_summary" in v]
                if dict_items:
                    parsed_array = dict_items
    if not isinstance(parsed_array, list):
        return 0
    db = open_db(w_id)
    if not db:
        return 0
    saved = 0
    cur = db.cursor()
    for item in parsed_array:
        if isinstance(item, dict):
            c_id = item.get("id") or item.get("npc_id") or item.get("name")
            c_sum = item.get("personality_summary")
            c_goals = item.get("long_term_goals")
            if c_sum:
                try:
                    c_id_low = str(c_id or "").strip().lower()
                    candidate_meta = next(
                        (
                            candidate for candidate in cand_list
                            if str(candidate.get("id", "")).strip().lower() == c_id_low
                            or str(candidate.get("name", "")).strip().lower() == c_id_low
                        ),
                        None,
                    )
                    if candidate_meta is None and len(cand_list) == 1 and len(parsed_array) == 1:
                        candidate_meta = cand_list[0]
                    if candidate_meta is None:
                        candidate_meta = {}
                    authoritative_id = str(candidate_meta.get("id") or c_id or "").strip()
                    if not authoritative_id:
                        continue
                    bio_revision = int(candidate_meta.get("bio_revision", 0) or 0)
                    bio_fingerprint = str(candidate_meta.get("bio_fingerprint", ""))
                    cur.execute("""UPDATE character_personality
                                    SET personality_summary = ?, long_term_goals = ?,
                                        initialized = 1, bio_revision = ?,
                                        bio_fingerprint = ?, bio_updated_at = CURRENT_TIMESTAMP
                                  WHERE world_id = ? AND LOWER(npc_id) = LOWER(?)""",
                                (str(c_sum), str(c_goals or ""), bio_revision,
                                 bio_fingerprint, w_id, authoritative_id))
                    if cur.rowcount == 0:
                        cur.execute("""INSERT INTO character_personality
                                       (world_id, npc_id, personality_summary, long_term_goals,
                                        initialized, bio_revision, bio_fingerprint, bio_updated_at)
                                       VALUES (?, ?, ?, ?, 1, ?, ?, CURRENT_TIMESTAMP)""",
                                    (w_id, authoritative_id, str(c_sum), str(c_goals or ""),
                                     bio_revision, bio_fingerprint))
                    KNOWN_INITIALIZED_NPCS.add((w_id, authoritative_id.lower()))
                    saved += 1
                except Exception as db_e:
                    print(f"[AI CORE ERROR] Failed to save pre-generated personality: {db_e}")
    db.commit()
    db.close()
    return saved

def batch_pregen_worker(api_key, default_model, lightweight_model):
    """
    Dedicated background worker that batch pre-generates NPC personalities in a single LLM call.
    It waits while the player is in a conversation, and a call already running when one starts
    is dropped and its batch put back in the queue, so the player's reply never waits behind it.
    """
    print(f"[AI CORE PREGEN] Background Batch Pre-Generation Worker Active (Model: {lightweight_model or default_model}).")
    while not should_shutdown:
        try:
            PREGEN_EVENT.wait(timeout=2.0)
            PREGEN_EVENT.clear()

            # Debounce briefly to collect all nearby NPCs in cell
            time.sleep(1.0)
            if background_should_wait():
                continue

            # Up to 10 candidates per call, grouped by world
            by_world = {}
            for c in _take_pregen_batch(10):
                by_world.setdefault(c["world_id"], []).append(c)

            for w_id, cand_list in by_world.items():
                if background_should_wait():
                    _release_pregen_batch(cand_list, requeue=True)
                    continue
                started = time.perf_counter()
                stopped = False
                try:
                    raw_json = call_gemini_single_prompt(
                        api_key=api_key,
                        model=lightweight_model or default_model,
                        prompt=build_batch_personality_init_prompt(cand_list),
                        max_tokens=700,
                        system_instruction="You are the Wasteland Master Mind personality engine. Output strictly a JSON array.",
                        response_mime_type="application/json",
                        should_stop=background_should_wait,
                    )
                    saved = _save_pregenerated_bios(w_id, cand_list, raw_json)
                except StreamStopped:
                    stopped = True
                finally:
                    _release_pregen_batch(cand_list, requeue=stopped)
                seconds = time.perf_counter() - started
                if stopped:
                    print(f"[AI CORE PREGEN] Bios for {len(cand_list)} NPC(s): stopped after {seconds:.1f}s for a conversation; back in the queue.")
                    console.feed(f"Paused bios for {len(cand_list)} nearby people so your conversation goes first.", "quiet", log=False)
                else:
                    print(f"[AI CORE PREGEN] Bios for {len(cand_list)} NPC(s): {saved} saved in {seconds:.1f}s.")
                    if saved:
                        console.feed(f"Bios ready for {saved} of {len(cand_list)} nearby people ({seconds:.0f} s).", "quiet", log=False)
                    else:
                        console.feed(f"Bios for {len(cand_list)} nearby people failed; they will be tried again.", "warn", log=False)
        except Exception as e:
            print(f"[AI CORE PREGEN ERROR] Exception in pregen worker: {e}")
            time.sleep(2.0)

def _quest_field_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def persist_organic_quest_seed(world_id, quest):
    """Store a narrative quest seed without granting items or changing game state."""
    if not isinstance(quest, dict):
        return None
    title = str(quest.get("title") or "").strip()
    if not title:
        return None
    description = str(quest.get("description") or quest.get("motivation") or "").strip()
    giver = str(
        quest.get("giver_npc_id")
        or quest.get("originating_npc_id")
        or quest.get("origin_npc_id")
        or "Narrator"
    ).strip()
    quest_id = str(quest.get("quest_id") or "").strip()
    if not quest_id:
        seed = json.dumps({"world_id": world_id, "title": title, "giver": giver}, sort_keys=True)
        quest_id = "organic_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:20]
    quest_id = re.sub(r"[^A-Za-z0-9_.-]", "_", quest_id)[:96]
    db = open_db(world_id)
    if not db:
        return None
    try:
        cur = db.cursor()
        cur.execute("SELECT quest_id FROM custom_quests WHERE quest_id = ?", (quest_id,))
        if cur.fetchone():
            return quest_id
        values = (
            quest_id,
            world_id,
            title,
            description,
            giver,
            str(quest.get("status") or "offered"),
            str(quest.get("faction_id") or "").strip(),
            str(quest.get("motivation") or "").strip(),
            json.dumps(_quest_field_list(quest.get("known_facts")), ensure_ascii=False),
            json.dumps(_quest_field_list(quest.get("unknown_facts")), ensure_ascii=False),
            str(quest.get("stakes") or "").strip(),
            str(quest.get("location") or "").strip(),
            json.dumps(_quest_field_list(quest.get("possible_outcomes")), ensure_ascii=False),
            str(quest.get("player_involvement") or "").strip(),
            json.dumps(_quest_field_list(quest.get("memory_consequences")), ensure_ascii=False),
            json.dumps({"source": "organic_campaign_compression"}, ensure_ascii=False),
        )
        cur.execute(
            """INSERT INTO custom_quests
               (quest_id, world_id, title, description, giver_npc_id, status,
                faction_id, motivation, known_facts, unknown_facts, stakes,
                location, possible_outcomes, player_involvement,
                memory_consequences, provenance)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            values,
        )
        db.commit()
        return quest_id
    finally:
        db.close()


def handle_action_compression(api_key, model_name, world_id, act, custom_sys_prompt):
    if len(act.get("short_term", [])) >= 12:
        if background_should_wait():
            return

        p_name, p_race, p_gender, p_class, p_factions = load_player_status_from_env_json(world_id)
        env_context = format_environment_context(world_id)
        
        quest_log = load_quest_log(world_id)
        narrator_mem = load_memory(world_id, "Narrator")
        state = load_dm_state(world_id)
        dm_title = state.get("archetype", game_lore.CHRONICLER)

        actions_to_compress = list(act.get("short_term", []))
        prompt = prompt_generator.build_unified_action_compression_prompt(
            p_name, p_race, p_gender, p_class, p_factions, env_context, actions_to_compress,
            dm_title, state, quest_log.get("long_term_summary"), quest_log.get("intermediate_chunks"),
            narrator_mem.get("long_term_summary"), narrator_mem.get("intermediate_chunks")
        )
        prompt_generator.write_prompt_logic_info(world_id, "Unified Action Compression & DM Update", None, prompt)
        
        try:
            raw_reply = call_gemini_single_prompt(
                api_key,
                model_name,
                prompt,
                max_tokens=750,
                system_instruction="You are the master DM engine and campaign record-keeper for Fallout: New Vegas. Output only a valid raw JSON object.",
                response_mime_type="application/json",
                should_stop=background_should_wait,
            )
        except StreamStopped:
            print("[AI CORE DM] Yielded DM pulse to active player conversation; will resume when idle.")
            return
        if raw_reply:
            u_data = extract_json_from_text(raw_reply)
            if u_data and isinstance(u_data, dict):
                # 1. Action Chunk Summary + World Chronicle
                chunk_summary = u_data.get("chunk_summary", "")
                if chunk_summary:
                    clean_chunk = strip_memory_markdown(clean_utf8_to_ansi(chunk_summary))
                    act["intermediate_chunks"].append(clean_chunk)
                    dm_director.record_world_chronicle(world_id, clean_chunk, scope="regional")
                    dm_director.update_player_legend(world_id, deed=clean_chunk)
                    
                # 2. DM Persona Evolution
                new_archetype = u_data.get("dm_archetype")
                new_mood = u_data.get("dm_mood")
                new_notes = u_data.get("dm_notes")
                if new_archetype or new_mood or new_notes:
                    if new_archetype:
                        state["archetype"] = new_archetype
                    if new_mood:
                        state["mood"] = new_mood
                    if new_notes:
                        state["notes"] = new_notes
                    save_dm_state(world_id, state)
                    
                # 3. Quest Journal Entry
                journal_entry = u_data.get("journal_entry", "")
                if journal_entry:
                    clean_entry = strip_memory_markdown(clean_utf8_to_ansi(journal_entry))
                    if clean_entry:
                        quest_log["short_term"].append(f"Journal: {clean_entry}")
                        compress_quest_log(api_key, model_name, world_id, quest_log)
                        save_quest_log(world_id, quest_log)
                        print(f"[AI CORE JOURNAL] Recorded custom quest path: {clean_entry}")

                organic_quest = u_data.get("organic_quest")
                if isinstance(organic_quest, dict):
                    try:
                        quest_id = persist_organic_quest_seed(world_id, organic_quest)
                        if quest_id:
                            print(f"[AI CORE QUEST] Stored organic quest seed '{quest_id}'.")
                    except Exception as quest_error:
                        print(f"[AI CORE QUEST] Failed to store organic quest seed: {quest_error}")
                        
                # 4. DM Internal Campaign Thought
                dm_thought = u_data.get("dm_thought", "")
                if dm_thought:
                    clean_thought = strip_memory_markdown(clean_utf8_to_ansi(dm_thought))
                    if clean_thought:
                        narrator_mem["short_term"].append({"role": "model", "text": f"DM Chronicle Thought: {clean_thought}"})
                        handle_compression(api_key, model_name, world_id, "Narrator", narrator_mem, True)
                        save_memory(world_id, "Narrator", narrator_mem)
                        print(f"[AI CORE NARRATOR] Recorded DM internal thought: {clean_thought}")
            else:
                print(f"[AI CORE ERROR] Failed to parse unified action compression JSON. Raw: {raw_reply}")

            # Keep the last 2 actions as rolling short-term continuity after successful compression
            act["short_term"] = actions_to_compress[-2:]
        else:
            # Provider unavailable: keep bounded recent actions without losing everything
            if len(act["short_term"]) > 30:
                act["short_term"] = act["short_term"][-30:]
            return
            
        if len(act["intermediate_chunks"]) >= 12:
            try:
                prompt_m = prompt_generator.build_mega_action_compression_prompt(p_name, p_race, p_gender, p_class, p_factions, act.get('long_term_summary', ''), act["intermediate_chunks"])
                prompt_generator.write_prompt_logic_info(world_id, "Mega Action Log Compression", None, prompt_m)
                mega_summary = call_gemini_single_prompt(api_key, model_name, prompt_m, should_stop=background_should_wait)
                if mega_summary:
                    act["long_term_summary"] = mega_summary
                    act["intermediate_chunks"] = []
            except StreamStopped:
                pass

def handle_compression(api_key, model_name, world_id, entity_id, mem, is_narrator):
    short_term_threshold = 12
    intermediate_threshold = 8
    
    if len(mem.get("short_term", [])) >= short_term_threshold:
        if background_should_wait():
            return

        # Keep the last 4 messages intact for immediate conversational continuity while compressing older turns
        if is_narrator:
            to_compress = list(mem["short_term"])
            tail_keep = []
        else:
            to_compress = list(mem["short_term"][:-4]) if len(mem["short_term"]) > 6 else list(mem["short_term"])
            tail_keep = list(mem["short_term"][-4:]) if len(mem["short_term"]) > 6 else list(mem["short_term"][-2:])

        prompt = prompt_generator.build_short_term_compression_prompt(entity_id, is_narrator, to_compress)
        prompt_generator.write_prompt_logic_info(world_id, f"Short-term Memory Compression: {entity_id}", None, prompt)
        try:
            chunk_summary = call_gemini_single_prompt(api_key, model_name, prompt, should_stop=background_should_wait)
        except StreamStopped:
            print(f"[AI CORE MEMORY] Yielded compression for '{entity_id}' to active player conversation.")
            return
        if not chunk_summary:
            return
        mem["intermediate_chunks"].append(strip_memory_markdown(clean_utf8_to_ansi(chunk_summary)))
        mem["short_term"] = tail_keep
            
        # Distill relationship facts into permanent_entries so key promises & impressions are never forgotten
        if not is_narrator and mem.get("intermediate_chunks"):
            try:
                prompt_d = prompt_generator.build_distill_relationship_prompt(entity_id, mem.get('long_term_summary', ''), mem["intermediate_chunks"][-4:])
                prompt_generator.write_prompt_logic_info(world_id, f"Relationship Fact Distillation: {entity_id}", None, prompt_d)
                distilled = call_gemini_single_prompt(api_key, model_name, prompt_d, should_stop=background_should_wait)
                if distilled:
                    for line in distilled.split("\n"):
                        line = line.strip()
                        if line.startswith(("- ", "* ")):
                            line = line[2:].strip()
                        if line:
                            dm_director.append_permanent_memory(mem, line, max_entries=100)
            except StreamStopped:
                return
            except Exception as e_distill:
                print(f"[AI CORE ERROR] Failed to distill relationship for {entity_id}: {e_distill}")
            
        if len(mem["intermediate_chunks"]) >= intermediate_threshold:
            try:
                if is_narrator:
                    prompt_p = prompt_generator.build_permanent_history_prompt(mem["intermediate_chunks"])
                    prompt_generator.write_prompt_logic_info(world_id, "Permanent Historical Entries Generation", None, prompt_p)
                    new_entries_str = call_gemini_single_prompt(api_key, model_name, prompt_p, should_stop=background_should_wait)
                    if new_entries_str:
                        for line in new_entries_str.split("\n"):
                            line = line.strip()
                            if line.startswith(("- ", "* ")):
                                line = line[2:].strip()
                            if line:
                                dm_director.append_permanent_memory(mem, line, max_entries=150)
                        mem["intermediate_chunks"] = []
                else:
                    prompt_r = prompt_generator.build_mega_relationship_prompt(entity_id, mem.get('long_term_summary', ''), mem["intermediate_chunks"])
                    prompt_generator.write_prompt_logic_info(world_id, f"Mega Relationship Summary: {entity_id}", None, prompt_r)
                    mega_summary = call_gemini_single_prompt(api_key, model_name, prompt_r, should_stop=background_should_wait)
                    if mega_summary:
                        mem["long_term_summary"] = strip_memory_markdown(clean_utf8_to_ansi(mega_summary))
                        mem["intermediate_chunks"] = []
            except StreamStopped:
                pass

# Prompt functions moved to prompt_generator.py

def distribute_proximity_overhearing(world_id, nearby_entities, exclude_ids, dialogue_entry_text, max_dist=1200.0, event_desc=""):
    """
    Distributes an overheard dialogue event to all living NPCs / creatures within earshot.
    - exclude_ids: list or set of entity IDs / names (lowercased) that participated directly.
    - dialogue_entry_text: text to append to short_term memory.
    - max_dist: distance threshold in game units (default 1200 units ~ 20-25 meters).
    """
    if not nearby_entities or not isinstance(nearby_entities, list):
        return 0

    norm_excludes = {str(eid).strip().lower() for eid in exclude_ids if eid}
    norm_excludes.add("player")

    overheard_count = 0
    for ent in nearby_entities:
        if not isinstance(ent, dict):
            continue
        ent_id = str(ent.get("id") or ent.get("record_id") or "").strip()
        ent_name = str(ent.get("name") or ent_id).strip()
        if not ent_id:
            continue
        if ent_id.lower() in norm_excludes or ent_name.lower() in norm_excludes:
            continue

        ent_type = str(ent.get("type") or ent.get("entity_type") or "").lower()
        is_actor = "npc" in ent_type or "creature" in ent_type or (ent.get("stats") and isinstance(ent.get("stats"), dict))
        if not is_actor:
            continue

        dist = ent.get("distance")
        if dist is not None:
            try:
                dist = float(dist)
            except (ValueError, TypeError):
                dist = 9999.0
        else:
            prox = str(ent.get("proximity", "")).lower()
            dist = 200.0 if prox in ("immediate", "close") else (600.0 if prox in ("vicinity", "near") else 9999.0)

        if dist <= max_dist:
            try:
                b_mem = load_memory(world_id, ent_id)
                recent_texts = [m.get("text", "") for m in b_mem.get("short_term", [])[-4:]]
                if dialogue_entry_text not in recent_texts:
                    b_mem["short_term"].append({
                        "role": "user",
                        "text": dialogue_entry_text
                    })
                    if len(b_mem["short_term"]) > 30:
                        b_mem["short_term"] = b_mem["short_term"][-25:]
                    save_memory(world_id, ent_id, b_mem)
                    overheard_count += 1
            except Exception as e_mem:
                print(f"[AI PROXIMITY OVERHEAR ERROR] Failed to record overheard memory to '{ent_id}': {e_mem}")

    if overheard_count > 0 and event_desc:
        print(f"[AI PROXIMITY OVERHEAR] {overheard_count} nearby bystander(s) overheard: {event_desc}")
    return overheard_count

def save_player_dialogue_memory(world_id, p_name, entry_role, text):
    """
    Saves an interaction or overheard event into the player character's persistent memory.
    """
    try:
        if not p_name or p_name.lower() in ("you", "the player"):
            try:
                p_name_env, _, _, _, _ = load_player_status_from_env_json(world_id)
                if p_name_env and p_name_env.lower() not in ("you", "the player"):
                    p_name = p_name_env
            except Exception:
                pass
        safe_pname = re.sub(r'[^a-zA-Z0-9_]', '_', p_name)
        player_id = f"player_{safe_pname}"
        with _player_mem_lock:
            p_mem = load_memory(world_id, player_id)
            recent_texts = [m.get("text", "") for m in p_mem.get("short_term", [])[-4:]]
            if text in recent_texts:
                return
            p_mem["short_term"].append({"role": entry_role, "text": text})
            # Safety cap only: older entries are folded into chunks by the player-mind job, not dropped.
            if len(p_mem["short_term"]) > PLAYER_MEM_HARD_CAP:
                p_mem["short_term"] = p_mem["short_term"][-(PLAYER_MEM_HARD_CAP - 10):]
            save_memory(world_id, player_id, p_mem)
            short_len = len(p_mem["short_term"])
            chunk_len = len(p_mem.get("intermediate_chunks") or [])
        # In player memory "model" is the player: their own spoken words feed their personality.
        own_words = entry_role == "model"
        if own_words:
            _player_mind_note_words(world_id, player_id, text)
        mind = _player_mind_state(world_id, player_id)
        if (short_len >= PLAYER_MEM_COMPRESS_AT or chunk_len >= PLAYER_CHUNKS_FOLD_AT
                or int(mind.get("lines_since_evolve") or 0) >= PLAYER_EVOLVE_EVERY):
            schedule_player_mind_job(world_id, p_name, player_id)
    except Exception as pe:
        print(f"[AI CORE ERROR] Failed to update player memory: {pe}")


# --- The player character's own evolving mind -------------------------------------------------
# Memory: short_term -> first-person chunks -> a first-person chronicle (read by the player-line prompt).
# Personality + goals: rewritten from the player's own spoken words and what happened around them.
PLAYER_MEM_COMPRESS_AT = 16   # compress when short-term memory reaches this many entries
PLAYER_MEM_KEEP_RAW = 6       # newest entries always stay word-for-word
PLAYER_MEM_HARD_CAP = 60      # only if compression keeps failing
PLAYER_CHUNKS_FOLD_AT = 6     # fold this many chunks into the chronicle
PLAYER_EVOLVE_EVERY = 6       # personality/goals update after this many new player lines
PLAYER_OWN_WORDS_KEEP = 16
PLAYER_MIND_MAX_WAIT = 900.0  # give up waiting for a quiet moment after 15 min; the next line re-queues it

_player_mem_lock = threading.RLock()
_player_mind_running = set()
_player_mind_running_lock = threading.Lock()
_PLAYER_MIND_MODEL = {"api_key": None, "model": None}


def _player_mind_path(world_id):
    return os.path.join(get_world_dir(world_id), "player_mind.json")


def _player_mind_load_all(world_id):
    try:
        with open(_player_mind_path(world_id), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _player_mind_save_all(world_id, data):
    path = _player_mind_path(world_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _player_mind_state(world_id, player_id):
    with _player_mem_lock:
        state = _player_mind_load_all(world_id).get(player_id)
    return state if isinstance(state, dict) else {}


def _player_mind_update(world_id, player_id, fn):
    with _player_mem_lock:
        data = _player_mind_load_all(world_id)
        state = data.get(player_id) if isinstance(data.get(player_id), dict) else {}
        fn(state)
        data[player_id] = state
        _player_mind_save_all(world_id, data)
        return state


def _player_mind_note_words(world_id, player_id, text):
    def _add(state):
        words = [w for w in (state.get("own_words") or []) if isinstance(w, str)]
        words.append(str(text)[:400])
        state["own_words"] = words[-PLAYER_OWN_WORDS_KEEP:]
        state["lines_since_evolve"] = int(state.get("lines_since_evolve") or 0) + 1
    try:
        _player_mind_update(world_id, player_id, _add)
    except Exception as exc:
        print(f"[AI PLAYER MIND] Could not note the player's words: {exc}")


def schedule_player_mind_job(world_id, p_name, player_id):
    """One background job per player at a time; it waits for a quiet moment so the player's
    own conversations are never slowed down."""
    key = (str(world_id), player_id)
    with _player_mind_running_lock:
        if key in _player_mind_running:
            return
        _player_mind_running.add(key)

    def _run():
        try:
            run_player_mind_job(world_id, p_name, player_id)
        except Exception as exc:
            print(f"[AI PLAYER MIND] Job failed: {exc}")
        finally:
            with _player_mind_running_lock:
                _player_mind_running.discard(key)

    threading.Thread(target=_run, name="AI-PlayerMind", daemon=True).start()


def _player_mind_wait_for_quiet():
    waited = 0.0
    while background_should_wait():
        if should_shutdown or waited >= PLAYER_MIND_MAX_WAIT:
            return False
        time.sleep(3.0)
        waited += 3.0
    return not should_shutdown


def build_player_memory_compression_prompt(p_name, entries):
    lines = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        text = str(e.get("text") or "").strip()
        if text:
            lines.append(f"Me: {text}" if e.get("role") == "model" else text)
    return (
        f"These are memories of {p_name}, the player character in the wasteland, oldest first. "
        f"Lines starting \"Me:\" are what {p_name} said or did; the others are what people said to {p_name} "
        f"or what {p_name} saw and overheard.\n\n" + "\n".join(lines) + "\n\n"
        f"Write a first-person summary of 3 to 5 sentences as {p_name} (\"I ...\"). Keep names, places, "
        f"promises made by me or to me, what I learned, and how people treated me. "
        f"Plain text only: no list, no heading, nothing that is not in the memories above."
    )


def build_player_chronicle_prompt(p_name, long_term, chunks):
    chunk_lines = "\n".join(f"- {c}" for c in chunks if str(c or "").strip())
    return (
        f"This is the life story of {p_name}, the player character in the wasteland, in first person.\n\n"
        f"STORY SO FAR:\n{long_term.strip() if long_term else '(nothing yet)'}\n\n"
        f"NEWER CHAPTERS (oldest first):\n{chunk_lines}\n\n"
        f"Rewrite it as one first-person chronicle of at most 8 sentences as {p_name}. Keep the people, places, "
        f"promises and turning points that still matter; drop small talk. Plain text only, nothing invented."
    )


def build_player_evolution_prompt(p_name, personality, goals, own_words, memories, deeds):
    words = "\n".join(f"- {w}" for w in own_words) or "- (nothing yet)"
    mem_lines = "\n".join(f"- {m}" for m in memories) or "- (nothing yet)"
    deed_lines = "\n".join(f"- {d}" for d in deeds) or "- (nothing recorded)"
    return (
        f"You keep the character sheet of {p_name}, the player character in Fallout: New Vegas. "
        f"It must grow from what {p_name} actually says and does, never from guesses.\n\n"
        f"CURRENT PERSONALITY:\n{personality or '(not set)'}\n\n"
        f"CURRENT GOALS:\n{goals or '(not set)'}\n\n"
        f"WHAT {p_name.upper()} SAID OUT LOUD RECENTLY (their own words, oldest first):\n{words}\n\n"
        f"WHAT HAPPENED AROUND THEM (oldest first):\n{mem_lines}\n\n"
        f"RECENT DEEDS:\n{deed_lines}\n\n"
        f"Update the sheet.\n"
        f"- personality: 2 to 4 sentences, third person, present tense. Keep what still fits. Change or add only what "
        f"their own words and deeds show: tone, values, humor, temper, how they treat people, good or evil leanings. "
        f"If nothing new shows, keep it nearly the same.\n"
        f"- goals: 1 to 3 concrete goals in one or two sentences, taken from what they said they want, promised, or "
        f"keep pursuing. Drop goals they finished or gave up.\n"
        f"- Never invent events, people or places that are not listed above.\n"
        f"Reply with JSON only: {{\"personality\": \"...\", \"goals\": \"...\"}}"
    )


def _player_mind_call(prompt, max_tokens=400):
    api_key = _PLAYER_MIND_MODEL.get("api_key")
    model = _PLAYER_MIND_MODEL.get("model")
    if not model:
        return None
    return call_gemini_single_prompt(api_key, model, prompt, max_tokens=max_tokens,
                                     system_instruction="You keep a Fallout: New Vegas player character's memory and character sheet. Be faithful to the record.",
                                     should_stop=background_should_wait)


def _player_compress_memory(world_id, p_name, player_id):
    with _player_mem_lock:
        mem = load_memory(world_id, player_id)
        short = list(mem.get("short_term") or [])
    if len(short) >= PLAYER_MEM_COMPRESS_AT:
        batch = short[:-PLAYER_MEM_KEEP_RAW]
        summary = _player_mind_call(build_player_memory_compression_prompt(p_name, batch))
        summary = strip_memory_markdown(clean_utf8_to_ansi(summary or "")).strip()
        if summary:
            with _player_mem_lock:
                mem = load_memory(world_id, player_id)
                current = list(mem.get("short_term") or [])
                # Entries are only ever appended, so the compressed batch is still the oldest part.
                if current[:len(batch)] == batch:
                    mem["short_term"] = current[len(batch):]
                    mem.setdefault("intermediate_chunks", []).append(summary)
                    save_memory(world_id, player_id, mem)
                    print(f"[AI PLAYER MIND] Folded {len(batch)} memories of {p_name} into one chunk.")
    with _player_mem_lock:
        mem = load_memory(world_id, player_id)
        chunks = list(mem.get("intermediate_chunks") or [])
        long_term = mem.get("long_term_summary") or ""
    if len(chunks) >= PLAYER_CHUNKS_FOLD_AT:
        chronicle = _player_mind_call(build_player_chronicle_prompt(p_name, long_term, chunks), max_tokens=600)
        chronicle = strip_memory_markdown(clean_utf8_to_ansi(chronicle or "")).strip()
        if chronicle:
            with _player_mem_lock:
                mem = load_memory(world_id, player_id)
                current = list(mem.get("intermediate_chunks") or [])
                if current[:len(chunks)] == chunks:
                    mem["intermediate_chunks"] = current[len(chunks):]
                    mem["long_term_summary"] = chronicle
                    save_memory(world_id, player_id, mem)
                    print(f"[AI PLAYER MIND] Updated {p_name}'s life chronicle.")


def _player_load_sheet(world_id, player_id):
    db = open_db(world_id)
    if not db:
        return None
    try:
        row = db.execute("SELECT personality_summary, long_term_goals FROM character_personality WHERE world_id = ? AND npc_id = ?;",
                         (world_id, player_id)).fetchone()
        return (row[0] or "", row[1] or "") if row else ("", "")
    finally:
        db.close()


def _player_save_sheet(world_id, player_id, personality, goals):
    db = open_db(world_id)
    if not db:
        return False
    try:
        db.execute("""INSERT OR REPLACE INTO character_personality
                      (world_id, npc_id, personality_summary, long_term_goals, initialized)
                      VALUES (?, ?, ?, ?, 1)""", (world_id, player_id, personality, goals))
        db.commit()
        return True
    finally:
        db.close()


def _player_evolve_sheet(world_id, p_name, player_id):
    state = _player_mind_state(world_id, player_id)
    taken = int(state.get("lines_since_evolve") or 0)
    if taken < PLAYER_EVOLVE_EVERY:
        return
    sheet = _player_load_sheet(world_id, player_id)
    if sheet is None:
        return
    personality, goals = sheet
    if not personality:
        return  # seeded the first time the player speaks; nothing to grow from yet
    with _player_mem_lock:
        mem = load_memory(world_id, player_id)
    memories = [str(c) for c in (mem.get("intermediate_chunks") or [])[-2:]]
    memories += [str(e.get("text") or "") for e in (mem.get("short_term") or [])[-10:]
                 if isinstance(e, dict) and e.get("role") != "model"]
    try:
        action_log = load_action_log(world_id)
        deeds = [str(a) for a in (action_log.get("short_term") or [])[-8:]] if isinstance(action_log, dict) else []
    except Exception:
        deeds = []
    prompt = build_player_evolution_prompt(p_name, personality, goals, state.get("own_words") or [], memories, deeds)
    reply = _player_mind_call(prompt, max_tokens=500)
    data = extract_json_from_text(reply or "")
    if not isinstance(data, dict):
        print("[AI PLAYER MIND] Personality update skipped: the model's reply was not usable.")
        return
    new_p = strip_memory_markdown(clean_utf8_to_ansi(str(data.get("personality") or ""))).strip()
    new_g = strip_memory_markdown(clean_utf8_to_ansi(str(data.get("goals") or ""))).strip()
    if not (40 <= len(new_p) <= 900) or not (10 <= len(new_g) <= 600):
        print("[AI PLAYER MIND] Personality update skipped: the model's reply was not usable.")
        return
    if _player_save_sheet(world_id, player_id, new_p, new_g):
        def _done(s):
            s["lines_since_evolve"] = max(0, int(s.get("lines_since_evolve") or 0) - taken)
            s["evolutions"] = int(s.get("evolutions") or 0) + 1
            s["last_evolved"] = int(time.time())
        _player_mind_update(world_id, player_id, _done)
        print(f"[AI PLAYER MIND] {p_name}'s personality and goals grew from their own words.")
        post_ai_event(f"{p_name}'s personality grew from your words")


def run_player_mind_job(world_id, p_name, player_id):
    if not _player_mind_wait_for_quiet():
        return
    try:
        _player_compress_memory(world_id, p_name, player_id)
        _player_evolve_sheet(world_id, p_name, player_id)
    except StreamStopped:
        print("[AI PLAYER MIND] Yielded to the player's conversation; it runs again after the next line.")


def trigger_scribe_auto_narration(api_key, model_name, world_id, custom_sys_prompt):
    print("[AI SCRIBE AUTO] Triggering auto-narration at 20 actions milestone...")
    narrator_mem = load_memory(world_id, "Narrator")
    action_log = load_action_log(world_id)
    quest_log = load_quest_log(world_id)
    
    configs = prompt_generator.load_customization_files()
    dm_state = load_dm_state(world_id)
    try:
        player_status = load_player_status_from_env_json(world_id)
    except Exception:
        player_status = ("the player", "wanderer", "survivor", "none", "none")
    dm_prompt, dm_title = prompt_generator.get_dynamic_dm_prompt(world_id, dm_state, player_status, configs)
    print(f"[AI SCRIBE AUTO] Evolving DM Narrator personality selected: {dm_title}")
    
    env_context = format_environment_context(world_id)
    
    recent_events = "The player has performed several actions recently:\n"
    sz = len(action_log.get("intermediate_chunks", []))
    if sz >= 2:
        recent_events += f"- {action_log['intermediate_chunks'][-2]}\n"
        recent_events += f"- {action_log['intermediate_chunks'][-1]}\n"
    elif sz == 1:
        recent_events += f"- {action_log['intermediate_chunks'][0]}\n"
        
    narrator_mem["short_term"].append({"role": "user", "text": recent_events + "\nWrite the next entry in the chronicle based on these events and the environment."})
    
    # Search game database and custom lore for scribe context
    search_query = f"{env_context} {' '.join(action_log.get('short_term', []))}"
    db_ref_entries = search_game_database(world_id, search_query)
    custom_lore_entries = search_custom_lore(world_id, search_query)
    
    sys_prompt_str = prompt_generator.build_auto_narration_prompt(dm_prompt, custom_sys_prompt, quest_log, env_context, action_log, db_ref_entries, custom_lore_entries, configs)
    
    # Write prompt logic info
    prompt_generator.write_prompt_logic_info(world_id, sys_prompt_str, narrator_mem["short_term"], "Write the next entry in the chronicle based on these events and the environment.")
    
    print("[AI SCRIBE AUTO] Querying Gemini...")
    reply = call_gemini_api(api_key, model_name, sys_prompt_str, narrator_mem["short_term"])
    reply = clean_utf8_to_ansi(reply)
    
    # Remove the temporary user prompt entry to keep narrator memory clean
    if narrator_mem["short_term"]:
        narrator_mem["short_term"].pop()
        
    if not reply:
        return
        
    print(f"[AI SCRIBE AUTO] Narrative generated: {reply}")
    clean_reply = strip_memory_markdown(reply.strip())
    
    narrator_mem["short_term"].append({"role": "model", "text": clean_reply})
    handle_compression(api_key, model_name, world_id, "Narrator", narrator_mem, True)
    save_memory(world_id, "Narrator", narrator_mem)


def _evaluate_listen_player_perception(participants, request_data, world_id):
    """Determine 3-tier player perception for overheard/radiant conversations.

    Tier 1: Any participant has BOTH live LOS AND live detection -> player_can_be_included = True.
    Tier 2: Out of sight / undetected NOW, BUT one or more speakers detected the player
            recently (<=180s) in this same cell -> EAVESDROP PRIVACY (cannot see or address
            the player, but remember someone passed through the building/area moments ago).
    Tier 3: Out of sight / undetected NOW and NOT recently detected -> STRICT PRIVACY.
    """
    env_nearby = []
    env_player = {}
    env_cell = ""
    try:
        env_p = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_p):
            with open(env_p, "r", encoding="utf-8") as ef:
                ed = json.load(ef)
                env_nearby = ed.get("nearby_entities") or []
                env_player = ed.get("player") or {}
                env_cell = str(ed.get("active_cell") or "").strip()
    except Exception as e:
        print(f"[AI CORE LISTEN] Stealth env load fallback: {e}")

    req_nearby = request_data.get("nearby_entities") or []
    nearby_pool = req_nearby if req_nearby else env_nearby
    p_data = request_data.get("player_data") or env_player or {}
    p_skills = p_data.get("skills") or {}
    sneak_val = int(p_skills.get("Sneak") or p_skills.get("sneak") or 5)
    active_cell = str(request_data.get("active_cell") or p_data.get("cell") or env_cell or "").strip()

    def _find_nearby_match(pid, pname, p_inst=""):
        pid_l = str(pid or "").strip().lower()
        pid_base = pid_l.split("#", 1)[0]
        p_inst_l = str(p_inst or "").strip().lower()
        pname_l = str(pname or "").strip().lower()
        fallback = None
        for ent in nearby_pool:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("id") or "").strip().lower()
            e_inst = str(ent.get("instance_id") or "").strip().lower()
            e_key = f"{eid}#{e_inst}" if (eid and e_inst and "#" not in eid) else eid
            ename = str(ent.get("name") or "").strip().lower()
            if pid_l and (eid == pid_l or e_key == pid_l):
                return ent
            if p_inst_l and e_inst and e_inst == p_inst_l and pid_base and eid.split("#", 1)[0] == pid_base:
                return ent
            if fallback is None and ((pid_base and eid == pid_base and not p_inst_l) or (pname_l and ename == pname_l)):
                fallback = ent
        return fallback

    min_d = 9999
    any_los = False
    any_detected = False
    any_both = False
    saw_explicit_perception = False

    for p_obj in participants:
        pid = p_obj.get("id")
        pname = p_obj.get("name")
        p_inst = p_obj.get("instance_id") or ""
        ent = _find_nearby_match(pid, pname, p_inst)

        dist = p_obj.get("distance_to_player")
        if dist is None and ent is not None:
            dist = ent.get("distance")
        if dist is not None:
            try:
                min_d = min(min_d, int(float(dist)))
            except (TypeError, ValueError):
                pass

        los_val = p_obj.get("los_to_player")
        if los_val is None and ent is not None:
            los_obj = ent.get("line_of_sight")
            if isinstance(los_obj, dict) and los_obj.get("available"):
                los_val = los_obj.get("visible")

        det_val = p_obj.get("detected_player")
        if det_val is None and ent is not None:
            det_obj = ent.get("detection")
            if isinstance(det_obj, dict) and det_obj.get("available"):
                det_val = det_obj.get("detected")

        if los_val is not None or det_val is not None:
            saw_explicit_perception = True
            has_los = (los_val is True)
            has_det = (det_val is True)
            if has_los:
                any_los = True
            if has_det:
                any_detected = True
            if has_los and has_det:
                any_both = True

    if not saw_explicit_perception:
        # Conservative fallback when telemetry lacks LOS/detection: never include the player unless very close & unsneaking.
        any_los = False
        any_detected = False
        any_both = False

    player_can_be_included = bool(any_both)
    recent_witnesses = []
    recently_detected = False

    if not player_can_be_included:
        recent_witnesses, witness_meta = get_recently_detected_speakers(world_id, participants, active_cell)
        recently_detected = bool(recent_witnesses)
        reason = "no line of sight" if not any_los else "player is undetected"
        if recently_detected:
            w_list = ", ".join(recent_witnesses[:4])
            seen_race = str(witness_meta.get("player_race") or "").strip()
            traveler_desc = f"a {seen_race} traveler" if seen_race else "someone"
            where_desc = active_cell or "this area"
            stealth_context = (
                f"EAVESDROP PRIVACY ({reason} right now, ~{min_d} units away, Sneak {sneak_val}, recently spotted by {w_list}): "
                "None of the speakers can see the player right now, and they MUST NOT greet, address, glance at, "
                "or speak to the player, nor assume anyone is actively listening. "
                f"However, {w_list} saw {traveler_desc} in {where_desc} just moments ago—so they know someone may still be "
                "in the building or nearby area and may naturally keep their voices low or stay cautious about what they say."
            )
        else:
            stealth_context = (
                f"STRICT PRIVACY ({reason}, ~{min_d} units away, Sneak {sneak_val}): "
                "None of the speakers have both line of sight to the player and detection of the player. "
                "The player CANNOT be included in this conversation. NEVER mention, notice, greet, glance at, "
                "or refer to the player, a 'stranger', or any 'newcomer'. Speak exclusively with each other in complete privacy."
            )
    elif min_d <= 260 and sneak_val < 30:
        stealth_context = (
            f"The player is standing openly in direct line of sight and detected only {min_d} units away. "
            "The speakers remain focused on their own conversation, though they may naturally lower their voices "
            "or wrap up private remarks ('Hush, we have company...') without turning hostile."
        )
    else:
        stealth_context = (
            f"Someone is visible across the room ({min_d} units away), not part of this group. "
            "The speakers remain focused exclusively on each other and their own affairs."
        )

    return {
        "min_distance": min_d,
        "explicit_perception": saw_explicit_perception,  # npc-engine: telemetry present or missing
        "any_los": any_los,
        "any_detected": any_detected,
        "player_can_be_included": player_can_be_included,
        "recently_detected": recently_detected,
        "recent_witnesses": recent_witnesses,
        "stealth_context": stealth_context,
    }


def _build_lean_listen_env_context(world_id, active_cell, participants, player_can_be_included, recent_witnesses=None):
    """Build a compact cell & time summary for multi-NPC listening without dumping player inventory/stats."""
    lines = [f"- **Location**: {active_cell or game_lore.place()}"]
    try:
        env_p = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_p):
            with open(env_p, "r", encoding="utf-8") as ef:
                ed = json.load(ef)
                w = ed.get("weather") or ed.get("world", {}).get("weather")
                t = ed.get("game_time") or ed.get("time") or ed.get("world", {}).get("time")
                if w:
                    lines.append(f"- **Weather**: {w}")
                if t:
                    lines.append(f"- **Time**: {t}")
    except Exception:
        pass
    present_names = [str(p.get("name") or p.get("id") or "Resident") for p in participants]
    lines.append(f"- **Speakers Present Together**: {', '.join(present_names)}")
    if not player_can_be_included:
        if recent_witnesses:
            lines.append(
                f"- **Player Presence**: Out of sight right now (eavesdropping), though recently spotted in this area by {', '.join(recent_witnesses[:4])} — do NOT greet or speak to the player."
            )
        else:
            lines.append("- **Player Presence**: Not visible / undetected — strictly excluded from this scene.")
    return "\n".join(lines)


def handle_listen_to_conversation(api_key, model_name, world_id, request_data, *, is_radiant=False):
    participants = [
        p for p in (request_data.get("participants", []) or [])
        if isinstance(p, dict) and str(p.get("id") or "").lower() != "player"
    ][:5]
    raw_candidate_groups = request_data.get("candidate_groups")
    has_valid_candidate_group = isinstance(raw_candidate_groups, list) and any(
        isinstance(g, list) and sum(1 for p in g if isinstance(p, dict) and str(p.get("id") or "").lower() != "player") >= 2
        for g in raw_candidate_groups
    )
    if is_radiant and len(participants) < 2 and not has_valid_candidate_group:
        return json.dumps({"status": "skipped", "reason": "need_at_least_two"})
    if is_radiant and background_should_wait():
        return player_busy_skip()
    acquired_radiant = False
    if is_radiant:
        acquired_radiant = _radiant_lock.acquire(blocking=False)
        if not acquired_radiant:
            return json.dumps({"status": "skipped", "reason": "already_running"})

    try:
        game_ipc.emit_stream_progress("scene_prepare")
        record_sightings_from_payload(world_id, request_data)
        active_cell = request_data.get("active_cell") or "the area"
        participants = gameplay.filter_speaking_actors([_resolve_actor_dict(world_id, p) for p in participants])
        if isinstance(raw_candidate_groups, list):
            raw_candidate_groups = [
                gameplay.filter_speaking_actors([_resolve_actor_dict(world_id, p) for p in grp if isinstance(p, dict)])
                for grp in raw_candidate_groups
                if isinstance(grp, list)
            ]
        raw_nearby = request_data.get("nearby_entities") or []
        nearby_entities = [
            _resolve_actor_dict(world_id, ent) if isinstance(ent, dict) else ent
            for ent in raw_nearby
        ]
        resolved_request_data = dict(request_data)
        resolved_request_data["participants"] = participants
        resolved_request_data["nearby_entities"] = nearby_entities
        if raw_candidate_groups is not None:
            resolved_request_data["candidate_groups"] = raw_candidate_groups

        raw_is_continue = (not is_radiant) and (str(request_data.get("is_continue") or "").strip().lower() == "true")
        try:
            raw_scene_round = int(request_data.get("scene_round") or 1)
        except (TypeError, ValueError):
            raw_scene_round = 1
        previous_participants = request_data.get("previous_participants")

        listen_mem = load_memory(world_id, "Listen_Session")
        initial_perception = _evaluate_listen_player_perception(participants, resolved_request_data, world_id)
        initial_perception = _presence_listen(initial_perception, participants, resolved_request_data)  # npc-engine: smart presence radius

        dm_weather = str(request_data.get("weather") or "").strip()
        dm_game_time = str(request_data.get("game_time") or "").strip()
        if not dm_weather or not dm_game_time:
            try:
                env_p = os.path.join(get_world_dir(world_id), "environment.json")
                if os.path.exists(env_p):
                    with open(env_p, "r", encoding="utf-8", errors="ignore") as ef:
                        ed = json.load(ef)
                        if isinstance(ed, dict):
                            if not dm_weather:
                                dm_weather = str(ed.get("weather") or (ed.get("world") or {}).get("weather") or "").strip()
                            if not dm_game_time:
                                dm_game_time = str(ed.get("game_time") or ed.get("time") or (ed.get("world") or {}).get("time") or "").strip()
            except Exception:
                pass

        has_dm_casting_context = (
            ("candidate_groups" in request_data)
            or ("scene_round" in request_data)
            or ("previous_participants" in request_data)
            or ("is_continue" in request_data)
            or bool(nearby_entities)
            or bool(listen_mem.get("short_term"))
            or bool(request_data.get("dm_direct"))
        )

        def _dm_llm_call(dm_sys: str, dm_prompt: str) -> str:
            return call_gemini_single_prompt(
                api_key,
                model_name,
                dm_prompt,
                max_tokens=110,
                system_instruction=dm_sys,
                response_mime_type="application/json",
                should_stop=background_should_wait if is_radiant else None,
            )

        # The game's own scene starts skip the director's extra AI call (about 4.7 s on the local model; the user,
        # 2026-12-07: the time to start a conversation "as low as possible"). The deterministic director casts them and
        # the scene writer invents the moment. A cast the game gathered for a conversation (forced_cast) is never
        # swapped for a bystander's remark.
        quick_start = bool(request_data.get("quick_start"))
        forced_cast = bool(request_data.get("forced_cast"))
        try:
            dm_scene = dm_director.direct_listen_scene(
                world_id,
                participants,
                llm_call=_dm_llm_call if (has_dm_casting_context and not quick_start) else None,
                candidate_groups=raw_candidate_groups,
                nearby_entities=[] if forced_cast else nearby_entities,
                previous_participants=previous_participants,
                recent_transcript=listen_mem.get("short_term") or [],
                active_cell=active_cell,
                weather=dm_weather,
                game_time=dm_game_time,
                is_continue=raw_is_continue,
                scene_round=raw_scene_round,
                is_radiant=is_radiant,
                player_can_be_included=initial_perception["player_can_be_included"],
                recently_detected_by=initial_perception.get("recent_witnesses") or [],
                canon_lookup=lambda aid, aname: prompt_generator.get_canonical_npc_lore(str(aid or "").split("#", 1)[0], aname),
            )
        except StreamStopped:
            print("[AI CORE RADIANT] Yielded DM scene casting to player conversation.")
            return json.dumps({"status": "skipped", "reason": "yielded_to_player"})

        if dm_scene.get("mode") == "error" or dm_scene.get("error"):
            err_msg = str(dm_scene.get("error") or "Scene director failed to plan nearby conversation.")
            return json.dumps({
                "status": "error",
                "done": True,
                "error": err_msg,
                "reason": "dm_director_failed",
            })

        if dm_scene.get("mode") == "bark" and not is_radiant:
            bark_actor = dm_scene.get("bark_actor") if isinstance(dm_scene.get("bark_actor"), dict) else {}
            bark_actor = _resolve_actor_dict(world_id, bark_actor)
            bark_npc_id = str(bark_actor.get("id") or bark_actor.get("npc_id") or "").strip()
            bark_npc_name = str(bark_actor.get("name") or bark_npc_id).strip()
            bark_los = bark_actor.get("los_to_player")
            bark_det = bark_actor.get("detected_player")
            bark_dist = bark_actor.get("distance_to_player")
            if bark_dist is None:
                bark_dist = bark_actor.get("distance")
            try:
                bark_dist_num = float(bark_dist) if bark_dist is not None else 9999.0
            except (TypeError, ValueError):
                bark_dist_num = 9999.0
            bark_mode = "pass_by" if (bark_los is True and bark_det is True and bark_dist_num <= 450.0) else "self"
            bark_req = {
                "command": "ambient_bark",
                "request_id": request_data.get("request_id") or f"dm_bark_{int(time.time() * 1000)}",
                "npc_id": bark_npc_id,
                "npc": bark_npc_name,
                "instance_id": bark_actor.get("instance_id") or "",
                "entity_type": bark_actor.get("type") or "NPC",
                "target_data": dict(bark_actor),
                "force_immediate": True,
                "_from_interactive_listen": True,
                "line_acks": request_data.get("line_acks") is True,
                "los_to_player": bark_los,
                "detected_player": bark_det,
                "distance_to_player": bark_dist,
                "bark_mode": bark_mode,
                "dm_cue": dm_scene.get("dm_beat") or "",
                "player_data": request_data.get("player_data") or {},
                "nearby_entities": nearby_entities,
                "active_cell": active_cell,
                "weather": dm_weather,
                "game_time": dm_game_time,
                "voice_enabled": request_data.get("voice_enabled", True),
            }
            bark_raw = handle_ambient_bark(api_key, model_name, world_id, bark_req)
            try:
                bark_res = json.loads(bark_raw)
            except Exception:
                bark_res = {}
            if isinstance(bark_res, dict) and bark_res.get("status") == "ok":
                print(
                    f"[AI CORE DM SCENE] action=bark round=0 cast=[{bark_npc_name}] "
                    f"source={dm_scene.get('dm_source', 'deterministic')}"
                )
                bark_res["scene_action"] = "bark"
                bark_res["scene_round"] = 0
                bark_res["active_speaker_ids"] = []
                return json.dumps(bark_res, ensure_ascii=False)
            # If bark was skipped (e.g. disabled), fall back gracefully to a fresh conversation scene
            fallback_cast = dm_scene.get("fallback_participants") or participants
            if not fallback_cast:
                return bark_raw
            dm_scene = {
                "mode": "conversation",
                "scene_action": "new_scene",
                "participants": list(fallback_cast)[:5],
                "bark_actor": None,
                "is_continue": False,
                "scene_round": 1,
                "dm_beat": dm_scene.get("dm_beat") or "",
                "dm_source": dm_scene.get("dm_source", "deterministic"),
            }

        participants = list(dm_scene.get("participants") or participants)[:5]
        effective_is_continue = bool(dm_scene.get("is_continue", False))
        effective_scene_action = str(dm_scene.get("scene_action") or ("continue" if effective_is_continue else "new_scene"))
        effective_scene_round = int(dm_scene.get("scene_round") or 1)
        dm_beat = str(dm_scene.get("dm_beat") or "").strip()

        npc_names = []
        npc_ids = []
        participant_sheets = []
        rel_entries = []
        participant_by_key = {}

        for p_obj in participants:
            p_id = p_obj.get("id")
            name = p_obj.get("name") or p_id
            p_type = p_obj.get("type", "NPC")
            canon_id = str(p_obj.get("raw_id") or str(p_id or "").split("#", 1)[0])
            canon_name = str(p_obj.get("raw_name") or name or "")
            canon = prompt_generator.get_canonical_npc_lore(canon_id, canon_name) or {}
            race = p_obj.get("race") or canon.get("race") or "Unknown"
            gender = p_obj.get("gender") or canon.get("gender") or "Unknown"
            class_name = p_obj.get("class") or canon.get("class") or "Unknown"
            faction = p_obj.get("faction") or canon.get("faction") or "None"
            level = p_obj.get("level", 1)

            # Backfill canonical race/gender onto participant dict for accurate cloned voice routing
            if not p_obj.get("race") and race != "Unknown":
                p_obj["race"] = race
            if not p_obj.get("gender") and gender != "Unknown":
                p_obj["gender"] = gender

            if p_id:
                npc_ids.append(p_id)
                npc_names.append(name)
                participant_by_key[str(p_id).lower()] = p_obj
                if name:
                    participant_by_key[str(name).lower()] = p_obj
                p_mem = load_memory(world_id, p_id)
                sheet = f"### {name} ({p_type})\n- **Race/Gender/Class**: {race} {gender}, {class_name} (Lv {level})"
                shown_faction = dialogue_context._public_faction(faction)
                if shown_faction:
                    sheet += f" | **Faction**: {shown_faction}"
                sheet += "\n"
                if canon.get("home_details"):
                    sheet += f"- **Identity & Role**: {canon['home_details']}\n"
                elif canon.get("residence"):
                    sheet += f"- **Residence**: {canon['residence']}\n"
                if canon.get("services"):
                    svcs = canon["services"]
                    svc_str = ", ".join(svcs) if isinstance(svcs, list) else str(svcs)
                    if svc_str:
                        sheet += f"- **Services**: {svc_str}\n"
                if canon.get("canon_facts"):
                    facts = canon["canon_facts"]
                    if isinstance(facts, list):
                        facts_str = " | ".join(str(x) for x in facts[:3] if x)
                    else:
                        facts_str = str(facts)[:240]
                    if facts_str:
                        sheet += f"- **Canon Knowledge**: {facts_str}\n"
                if canon.get("neighborhood_matrix"):
                    rel_entries.append(f"- {name}: {canon['neighborhood_matrix']}")
                if p_mem.get("permanent_entries"):
                    sheet += "- **Permanent Memories**: " + " | ".join(str(x)[:140] for x in p_mem["permanent_entries"][-4:]) + "\n"
                if p_mem.get("short_term"):
                    sheet += "- **Recent Memories**:\n"
                    for m in p_mem["short_term"][-4:]:
                        if isinstance(m, dict):
                            sheet += f"  - {m.get('role', 'memory')}: {str(m.get('text', ''))[:200]}\n"
                        else:
                            sheet += f"  - {str(m)[:200]}\n"
                if p_mem.get("long_term_summary"):
                    sheet += f"- **History**: {str(p_mem['long_term_summary'])[:320]}\n"
                participant_sheets.append(sheet)

        print(
            f"[AI CORE DM SCENE] action={effective_scene_action} round={effective_scene_round} "
            f"cast={npc_names} source={dm_scene.get('dm_source', 'deterministic')}"
        )

        perception = _evaluate_listen_player_perception(participants, resolved_request_data, world_id)
        perception = _presence_listen(perception, participants, resolved_request_data)  # npc-engine: smart presence radius
        stealth_context = perception["stealth_context"]
        player_can_be_included = perception["player_can_be_included"]
        recent_witnesses = perception.get("recent_witnesses") or []

        is_continue = effective_is_continue
        custom_sys_prompt = request_data.get("system_prompt", "")

        action_log = load_action_log(world_id)
        quest_log = load_quest_log(world_id)

        if not is_continue:
            listen_mem["short_term"] = []
        if is_continue:
            listen_nudge = "Continue the scene natively following the Game Master direction. Deepen, escalate, or twist the moment—do NOT repeat or rephrase previous dialogue."
        else:
            listen_nudge = "Begin the scene natively mid-conversation following the Game Master direction. Jump straight into vivid, grounded Mojave Wasteland dialogue."
        group_line_limit = dialogue_context.LISTEN_GROUP_LINE_COUNT if len(npc_names) >= 2 else 0
        if group_line_limit:
            listen_nudge += f" Write exactly {group_line_limit} spoken lines."
        listen_mem["short_term"].append({"role": "user", "text": listen_nudge})

        configs = prompt_generator.load_customization_files()
        env_context = _build_lean_listen_env_context(
            world_id, active_cell, participants, player_can_be_included, recent_witnesses=recent_witnesses
        )
        participant_relationships = "\n".join(rel_entries) if rel_entries else None

        search_query = f"{' '.join(npc_names)} {active_cell}"
        db_ref_entries = (search_game_database(world_id, search_query) or [])[:4]
        custom_lore_entries = (search_custom_lore(world_id, search_query) or [])[:3]

        dm_listen_notes = dm_director.build_listen_dm_direction(
            world_id,
            active_cell,
            player_can_be_included,
            dm_beat=dm_beat,
            scene_action=effective_scene_action,
            recently_detected_by=recent_witnesses,
        )
        if dm_listen_notes:
            custom_sys_prompt = (f"{custom_sys_prompt}\n{dm_listen_notes}").strip() if custom_sys_prompt else dm_listen_notes

        sys_prompt_str = dialogue_context.build_listen_scene_prompt(
            npc_names=npc_names,
            participant_sheets=participant_sheets,
            is_continue=is_continue,
            custom_sys_prompt=custom_sys_prompt,
            action_log=action_log if player_can_be_included else {"short_term": (action_log.get("short_term") or [])[-3:], "long_term_summary": ""},
            quest_log={"short_term": [], "intermediate_chunks": []} if not player_can_be_included else quest_log,
            env_context=env_context,
            db_ref_entries=db_ref_entries,
            custom_lore_entries=custom_lore_entries,
            configs=configs,
            stealth_context=stealth_context,
            participant_relationships=participant_relationships,
            player_identity=dialogue_context.player_identity_line(scene_player_data(request_data, world_id)),
        )

        if is_radiant and background_should_wait():
            return player_busy_skip()

        req_id_base = str(request_data.get("request_id", ""))
        tts_on = bool(sentient_voice.VOICE_CONFIG.get("tts_enabled", False))
        # The game reports each line it plays or drops; the scene is recorded with the played lines only.
        scene_key = SCENE_LEDGER.open(req_id_base) if request_data.get("line_acks") is True else ""
        if scene_key and SCENE_LEDGER.request_cancelled(req_id_base):
            SCENE_LEDGER.discard(scene_key)
            print(f"[AI CORE LISTEN] {req_id_base}: the game ended this scene before it was written.")
            return json.dumps({"status": "skipped", "reason": "dropped_by_game"})
        listen_owner = object()
        with _LISTEN_SESSION_LOCK:
            _LISTEN_SESSION_OWNER[world_id] = listen_owner
        generated_lines = []
        seen_group_lines = set()
        last_stream_speaker = [participants[0] if participants else {}]

        def _synth_line_entry(line_item, idx):
            spk = line_item["speaker"]
            spk_id = line_item.get("speaker_id", "")
            race_val = line_item.get("race")
            gender_val = line_item.get("gender")
            p_match = participant_by_key.get(str(spk_id).lower()) or participant_by_key.get(str(spk).lower()) or {}
            p_match_stats = p_match.get("stats") if isinstance(p_match.get("stats"), dict) else {}
            p_etype = str(p_match.get("type") or p_match.get("entity_type") or "NPC").strip()
            p_ctype = str(p_match.get("creature_type") or p_match_stats.get("creature_type") or "").strip()
            is_p_creature = "creature" in p_etype.lower() or str(p_match.get("gender") or "").lower() == "creature"
            if not race_val or not gender_val or is_p_creature:
                canon_m = prompt_generator.get_canonical_npc_lore(str(spk_id or ""), str(spk or "")) or {}
                raw_r = race_val or p_match.get("race") or p_match_stats.get("race") or canon_m.get("race") or ""
                if is_p_creature:
                    race_val = _infer_actor_race(
                        str(p_match.get("raw_id") or spk_id or ""),
                        str(p_match.get("raw_name") or spk or ""),
                        raw_r,
                        "Creature",
                        creature_type=p_ctype,
                    )
                    gender_val = "creature"
                else:
                    race_val = raw_r or "caucasian"
                    gender_val = gender_val or p_match.get("gender") or p_match_stats.get("gender") or canon_m.get("gender") or "m"
            entry = {
                "speaker": spk,
                "speaker_id": spk_id,
                "text": line_item["text"],
            }
            if scene_key:
                entry["line_key"] = SceneLedger.line_key(scene_key, idx)
            if tts_on and line_item["text"]:
                try:
                    game_ipc.emit_stream_progress("voicing", spk)
                    audio_vfs = sentient_voice.generate_npc_speech(
                        line_item["text"],
                        race=race_val,
                        gender=gender_val,
                        npc_name=spk,
                        creature_key=(str(p_match.get("raw_id") or spk_id) if is_p_creature else None),
                        creature_type=(p_ctype or None) if is_p_creature else None,
                        voice_type=(p_match.get("voice_type") if isinstance(p_match, dict) else None),
                        npc_id=str(p_match.get("raw_id") or spk_id) if isinstance(p_match, dict) else spk_id,
                        req_id=f"{req_id_base}_line_{idx}",
                    )
                    if audio_vfs:
                        entry["audio_file"] = audio_vfs
                        dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
                        if dur and dur > 0:
                            entry["audio_duration"] = dur
                except Exception as v_err:
                    print(f"[AI VOICE WARNING] Line {idx} TTS failed for '{spk}': {v_err}")
            return entry

        def _append_listen_lines(raw_line: str, *, emit: bool) -> None:
            if scene_key and SCENE_LEDGER.request_cancelled(req_id_base):
                return  # the game ended the scene: no more lines are voiced for it
            clean_raw = clean_utf8_to_ansi(raw_line)
            if not clean_raw:
                return
            roster_for_line = list(participants)
            if last_stream_speaker[0] and last_stream_speaker[0] not in roster_for_line:
                roster_for_line.insert(0, last_stream_speaker[0])
            parsed = parse_multi_speaker_lines(clean_raw, roster_for_line)
            for item in parsed:
                if group_line_limit and len(generated_lines) >= group_line_limit:
                    return
                cleaned_text = clean_dialogue_text(item["text"], item["speaker"], world_id)
                if not cleaned_text:
                    continue
                item = {**item, "text": cleaned_text}
                matched_p = participant_by_key.get(str(item.get("speaker_id") or "").lower()) or participant_by_key.get(str(item["speaker"]).lower())
                if group_line_limit:
                    if not matched_p:
                        continue
                    line_key = (matched_p["id"], " ".join(cleaned_text.casefold().split()))
                    if line_key in seen_group_lines:
                        continue
                    seen_group_lines.add(line_key)
                if matched_p:
                    last_stream_speaker[0] = matched_p
                idx = len(generated_lines)
                entry = _synth_line_entry(item, idx)
                generated_lines.append(entry)
                if emit:
                    if scene_key:
                        SCENE_LEDGER.emitted(scene_key, idx, entry)
                    game_ipc.emit_stream_sentence(
                        idx,
                        entry["speaker"],
                        entry["text"],
                        entry.get("audio_file"),
                        entry.get("audio_duration"),
                        speaker_id=entry.get("speaker_id") or None,
                        line_key=entry.get("line_key"),
                    )

        def _on_listen_line(raw_line: str) -> None:
            _append_listen_lines(raw_line, emit=True)

        part_ids = [p.get("id") for p in participants if p.get("id")]
        part_names = [p.get("name") or p.get("id") for p in participants if p.get("name") or p.get("id")]
        elapsed_box = [0.0]

        def _record_heard_scene(said_lines):
            """The scene as it was said. The people in it, and anyone standing by, remember all of it: a conversation
            goes on when the player walks away (2026-12-07). The player's memory and the feed get only what the player
            heard; a line said out of the player's earshot carries "unheard"."""
            said_lines = [item for item in said_lines or [] if isinstance(item, dict) and str(item.get("text") or "").strip()]
            if not said_lines:
                print(f"[AI CORE LISTEN] {req_id_base}: no line of this scene was said; nothing recorded.")
                return
            heard_lines = [item for item in said_lines if not item.get("unheard")]
            said = "\n".join(f"{item['speaker']}: {item['text']}" for item in said_lines)
            heard = "\n".join(f"{item['speaker']}: {item['text']}" for item in heard_lines)
            with _LISTEN_SESSION_LOCK:
                owns_transcript = _LISTEN_SESSION_OWNER.get(world_id) is listen_owner
            if owns_transcript:
                listen_mem["short_term"].append({"role": "model", "text": said})
                if len(listen_mem["short_term"]) > 12:
                    listen_mem["short_term"] = listen_mem["short_term"][-12:]
                save_memory(world_id, "Listen_Session", listen_mem)

            # Fast SQLite memory updates stay synchronous so joining immediately via K/V remembers everything;
            # slow LLM memory compression runs in the background so playback never stalls.
            compress_targets = []
            for p_obj in participants:
                p_id = p_obj.get("id")
                p_name = p_obj.get("name") or p_id
                if p_id:
                    try:
                        other_names = [name for name in part_names if name.lower() != str(p_name).lower()]
                        with_whom = f" with {', '.join(other_names)}" if other_names else ""
                        npc_mem = load_memory(world_id, p_id)
                        npc_mem["short_term"].append({"role": "user", "text": f"Conversed{with_whom} in {active_cell} (Overheard discussion):\n{said}"})
                        save_memory(world_id, p_id, npc_mem)
                        compress_targets.append((p_id, p_name, npc_mem))
                    except Exception as e:
                        print(f"[AI CORE ERROR] Failed to save conversation log to participant {p_id} memory: {e}")

            if compress_targets:
                def _bg_compress_participants(targets_copy):
                    for cid, cname, cmem in targets_copy:
                        try:
                            if background_should_wait():
                                break
                            handle_compression(api_key, model_name, world_id, cname, cmem, False)
                            save_memory(world_id, cid, cmem)
                        except Exception as comp_err:
                            print(f"[AI CORE WARNING] Background listen compression failed for {cid}: {comp_err}")
                threading.Thread(target=_bg_compress_participants, args=(compress_targets,), daemon=True).start()

            overhear_text = f"[Overheard {', '.join(part_names)} conversing nearby in {active_cell}]:\n{said}"
            distribute_proximity_overhearing(
                world_id=world_id,
                nearby_entities=request_data.get("nearby_entities") or [],
                exclude_ids=part_ids + part_names,
                dialogue_entry_text=overhear_text,
                max_dist=1200.0,
                event_desc=f"{', '.join(part_names)} conversing in {active_cell}"
            )

            if not heard_lines:
                print(f"[AI CORE LISTEN] {req_id_base}: said out of the player's earshot; the people in it remember it.")
                return
            try:
                p_name_env, _, _, _, _ = load_player_status_from_env_json(world_id)
            except Exception:
                p_name_env = "You"
            save_player_dialogue_memory(world_id, p_name_env, "user", f"[Eavesdropped on {', '.join(part_names)} in {active_cell}]:\n{heard}")

            feed_heading = (
                f"Nearby ({' & '.join(part_names)}) [{elapsed_box[0]:.1f}s]:"
                if is_radiant
                else f"Overheard {' and '.join(part_names)} [{elapsed_box[0]:.1f}s]:"
            )
            console.feed(feed_heading, "quiet")
            for line_item in heard_lines:
                console.feed(f"  {line_item['speaker']}: {line_item['text']}", "npc")

        def _scene_should_stop():
            if scene_key and SCENE_LEDGER.request_cancelled(req_id_base):
                return True  # the game ended the scene: stop writing it
            return bool(is_radiant) and background_should_wait()

        stream_locally = LLM_CONFIG.get("provider") == "local"
        listen_started = time.perf_counter()

        def _generate_listen_dialogue(history):
            line_count = len(generated_lines)
            call_kwargs = {
                "max_tokens": 550,
                "should_stop": _scene_should_stop if (is_radiant or scene_key) else None,
            }
            if stream_locally:
                call_kwargs["on_line"] = _on_listen_line
            game_ipc.emit_stream_progress("scene_writing")
            result = call_gemini_api(
                api_key,
                model_name,
                sys_prompt_str,
                history,
                **call_kwargs,
            )
            if group_line_limit and len(generated_lines) == line_count:
                _append_listen_lines(result, emit=stream_locally)
            return result

        try:
            reply = _generate_listen_dialogue(listen_mem["short_term"])
            if (group_line_limit and 0 < len(generated_lines) < group_line_limit
                    and not (scene_key and SCENE_LEDGER.request_cancelled(req_id_base))):
                remaining = group_line_limit - len(generated_lines)
                opening = "\n".join(f"{item['speaker']}: {item['text']}" for item in generated_lines)
                _generate_listen_dialogue([
                    *listen_mem["short_term"],
                    {"role": "model", "text": opening},
                    {"role": "user", "text": (
                        f"Continue the same scene with exactly {remaining} more spoken "
                        f"{'line' if remaining == 1 else 'lines'} from the same cast. "
                        "Output only those new lines. Do not repeat or rephrase the opening."
                    )},
                ])
        except StreamStopped:
            elapsed_box[0] = time.perf_counter() - listen_started
            if scene_key:
                # Lines already sent may still play; they are recorded once the game reports them.
                SCENE_LEDGER.finish(scene_key, list(generated_lines), _record_heard_scene)
                if SCENE_LEDGER.request_cancelled(req_id_base):
                    print(f"[AI CORE LISTEN] {req_id_base}: the game ended this scene; stopped writing it.")
                    return json.dumps({"status": "skipped", "reason": "dropped_by_game"})
            print("[AI CORE RADIANT] Yielded to player conversation.")
            return json.dumps({"status": "skipped", "reason": "yielded_to_player"})

        listen_elapsed = time.perf_counter() - listen_started
        elapsed_box[0] = listen_elapsed
        if scene_key and SCENE_LEDGER.request_cancelled(req_id_base):
            SCENE_LEDGER.finish(scene_key, list(generated_lines), _record_heard_scene)
            print(f"[AI CORE LISTEN] {req_id_base}: the game ended this scene while it was written.")
            return json.dumps({"status": "skipped", "reason": "dropped_by_game"})
        reply = clean_utf8_to_ansi(reply)
        if generated_lines:
            out_lines = generated_lines
            reply = "\n".join(f"{item['speaker']}: {item['text']}" for item in out_lines)
            if group_line_limit and len(out_lines) < group_line_limit:
                print(f"[AI CORE DM SCENE] Model delivered {len(out_lines)} of {group_line_limit} requested lines.")
        elif group_line_limit:
            if scene_key:
                SCENE_LEDGER.discard(scene_key)
            return json.dumps({"status": "skipped", "reason": "empty_reply"})
        elif not reply:
            if is_radiant:
                if scene_key:
                    SCENE_LEDGER.discard(scene_key)
                return json.dumps({"status": "skipped", "reason": "empty_reply"})
            reply = "*(The voices fade into whispers. You hear nothing.)*"
            out_lines = [{"speaker": (npc_names[0] if npc_names else "Resident"), "speaker_id": (npc_ids[0] if npc_ids else ""), "text": reply}]
        else:
            raw_lines = parse_multi_speaker_lines(reply, participants)
            lines = []
            for item in raw_lines:
                cleaned_line = clean_dialogue_text(item["text"], item["speaker"], world_id)
                if cleaned_line:
                    lines.append({**item, "text": cleaned_line})
            if not lines:
                fallback_speaker = (npc_names[0] if npc_names else None) or "Resident"
                fallback_id = npc_ids[0] if npc_ids else ""
                fallback_text = clean_dialogue_text(reply, fallback_speaker, world_id)
                lines = [{"speaker": fallback_speaker, "speaker_id": fallback_id, "text": fallback_text or reply}]
            reply = "\n".join(f"{item['speaker']}: {item['text']}" for item in lines)
            out_lines = [_synth_line_entry(line_item, idx) for idx, line_item in enumerate(lines)]

        # Recorded (feed, memories, transcript) with the lines the game reports it played, once they are accounted for.
        if scene_key:
            SCENE_LEDGER.finish(scene_key, out_lines, _record_heard_scene)
        else:
            _record_heard_scene(out_lines)

        res_dict = {
            "status": "ok",
            "done": True,
            "reply": reply,
            "lines": out_lines,
            "sentences": out_lines,
            "subtitle": {"speaker": out_lines[0]["speaker"], "text": out_lines[0]["text"]},
            "mode": "radiant" if is_radiant else "eavesdrop",
            "scene_action": effective_scene_action,
            "scene_complete": bool(group_line_limit),
            "scene_round": effective_scene_round,
            "active_speaker_ids": npc_ids,
            "player_is_participant": False,
            "player_has_los": perception["any_los"],
            "player_detected": perception["any_detected"],
            "player_can_be_included": player_can_be_included,
            "player_recently_detected": perception.get("recently_detected", False),
            "recent_witnesses": perception.get("recent_witnesses", []),
        }
        if out_lines[0].get("audio_file"):
            res_dict["audio_file"] = out_lines[0]["audio_file"]
        if out_lines[0].get("audio_duration"):
            res_dict["audio_duration"] = out_lines[0]["audio_duration"]
        return json.dumps(res_dict)
    finally:
        if acquired_radiant:
            _radiant_lock.release()


def handle_ambient_bark(api_key, model_name, world_id, request_data):
    """Generate a single brief ambient NPC bark (pass-by remark or private self-mutter)."""
    bark_setting = read_setting("AMBIENT_BARKS_ENABLED")
    if bark_setting is not None and str(bark_setting).strip().lower() in {"false", "0", "no", "off"}:
        return json.dumps({"status": "skipped", "reason": "disabled"})

    force_immediate = request_data.get("force_immediate") is True
    from_interactive_listen = request_data.get("_from_interactive_listen") is True
    min_blocking_interactive = 2 if from_interactive_listen else 1
    if not force_immediate and background_should_wait():
        return player_busy_skip()
    if force_immediate:
        with active_interactive_lock:
            player_busy = active_interactive_count >= min_blocking_interactive
        if player_busy:
            return player_busy_skip()

    if not _radiant_lock.acquire(blocking=False):
        return json.dumps({"status": "skipped", "reason": "already_running"})

    try:
        game_ipc.emit_stream_progress("scene_prepare")
        record_sightings_from_payload(world_id, request_data)
        target_data = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else {}
        player_data = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
        nearby_entities = request_data.get("nearby_entities") if isinstance(request_data.get("nearby_entities"), list) else []

        raw_npc_id = str(request_data.get("npc_id") or target_data.get("id") or "").strip()
        raw_npc_name = str(request_data.get("npc") or target_data.get("raw_name") or target_data.get("name") or raw_npc_id).strip()
        if not raw_npc_id or raw_npc_id.lower() in {"player", "narrator"}:
            return json.dumps({"status": "skipped", "reason": "invalid_npc"})

        entity_type = str(request_data.get("entity_type") or target_data.get("type") or "NPC").strip() or "NPC"
        instance_id = str(request_data.get("instance_id") or target_data.get("instance_id") or "").strip()
        if not gameplay.creature_can_talk(entity_type=entity_type, record_id=raw_npc_id, name=raw_npc_name,
                                          creature_type=str(target_data.get("creature_type") or "")):
            return json.dumps({"status": "skipped", "reason": "creature_silent"})

        # Lightweight fallback from environment.json if world/player telemetry was omitted
        env_data = {}
        if not player_data or not request_data.get("weather") or not request_data.get("game_time") or not nearby_entities:
            try:
                env_p = os.path.join(get_world_dir(world_id), "environment.json")
                if os.path.exists(env_p):
                    with open(env_p, "r", encoding="utf-8", errors="ignore") as ef:
                        loaded_env = json.load(ef)
                        if isinstance(loaded_env, dict):
                            env_data = loaded_env
            except Exception:
                env_data = {}

        if not player_data and isinstance(env_data.get("player"), dict):
            player_data = env_data["player"]
        if not nearby_entities and isinstance(env_data.get("nearby_entities"), list):
            nearby_entities = env_data["nearby_entities"]

        # Match NPC in nearby_entities for fallback perception & stats (preferring exact instance_id)
        matched_ent = None
        raw_id_low = raw_npc_id.lower()
        raw_id_base = raw_id_low.split("#", 1)[0]
        raw_name_low = raw_npc_name.lower()
        inst_low = instance_id.lower()
        fallback_ent = None
        for ent in nearby_entities:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("id") or "").strip().lower()
            e_inst = str(ent.get("instance_id") or "").strip().lower()
            e_key = f"{eid}#{e_inst}" if (eid and e_inst and "#" not in eid) else eid
            ename = str(ent.get("name") or "").strip().lower()
            if raw_id_low and (eid == raw_id_low or e_key == raw_id_low):
                matched_ent = ent
                break
            if inst_low and e_inst and e_inst == inst_low and eid.split("#", 1)[0] == raw_id_base:
                matched_ent = ent
                break
            if fallback_ent is None and ((raw_id_base and eid == raw_id_base and not inst_low) or (raw_name_low and ename == raw_name_low)):
                fallback_ent = ent
        if matched_ent is None:
            matched_ent = fallback_ent
        if not instance_id and isinstance(matched_ent, dict):
            instance_id = str(matched_ent.get("instance_id") or "").strip()

        ent_stats = (
            matched_ent.get("stats")
            if isinstance(matched_ent, dict) and isinstance(matched_ent.get("stats"), dict)
            else {}
        )
        npc_creature_type = str(
            target_data.get("creature_type")
            or (matched_ent.get("creature_type") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("creature_type")
            or ""
        ).strip()
        canon_entry = prompt_generator.get_canonical_npc_lore(raw_npc_id.split("#", 1)[0], raw_npc_name) or {}
        npc_race = _infer_actor_race(
            raw_npc_id,
            raw_npc_name,
            target_data.get("race")
            or (matched_ent.get("race") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("race")
            or canon_entry.get("race")
            or "",
            entity_type,
            creature_type=npc_creature_type,
        )
        npc_gender = str(
            target_data.get("gender")
            or (matched_ent.get("gender") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("gender")
            or canon_entry.get("gender")
            or ("creature" if "creature" in str(entity_type or "").lower() else "m")
        ).strip()
        npc_class = str(
            target_data.get("class")
            or (matched_ent.get("class") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("class")
            or canon_entry.get("class")
            or (npc_creature_type or "Creature" if "creature" in str(entity_type or "").lower() else "Citizen")
        ).strip()
        npc_faction = str(
            target_data.get("faction")
            or (matched_ent.get("faction") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("faction")
            or canon_entry.get("faction")
            or ""
        ).strip()

        npc_id, display_name = _resolve_actor_identity(
            world_id,
            raw_npc_id,
            raw_npc_name,
            race=npc_race,
            gender=npc_gender,
            role=npc_class,
            entity_type=entity_type,
            instance_id=instance_id,
            creature_type=npc_creature_type,
        )
        npc_id_low = npc_id.lower()

        # Per-NPC cooldown check (manual [L] press with force_immediate bypasses cooldown)
        cooldown_key = (world_id, npc_id_low)
        now_mono = time.monotonic()
        if not force_immediate:
            with _ambient_bark_lock:
                last_ts = _ambient_bark_last.get(cooldown_key)
                if last_ts is not None and (now_mono - last_ts) < _AMBIENT_BARK_COOLDOWN_SECONDS:
                    return json.dumps({"status": "skipped", "reason": "cooldown"})

        active_cell = str(
            request_data.get("active_cell")
            or player_data.get("cell")
            or target_data.get("cell")
            or env_data.get("active_cell")
            or game_lore.place()
        ).strip()
        weather = request_data.get("weather") or player_data.get("weather") or env_data.get("weather") or ""
        game_time = request_data.get("game_time") or player_data.get("game_time") or env_data.get("game_time") or ""
        distance_to_player = request_data.get("distance_to_player")
        los_to_player = request_data.get("los_to_player")
        detected_player = request_data.get("detected_player")
        bark_mode = request_data.get("bark_mode")

        if distance_to_player is None and matched_ent is not None:
            distance_to_player = matched_ent.get("distance")

        # Strict Stealth & Line-of-Sight Enforcement:
        # An NPC may ONLY address the player if BOTH line-of-sight AND detection are True.
        if los_to_player is True:
            has_los = True
        elif los_to_player is False:
            has_los = False
        else:
            los_obj = matched_ent.get("line_of_sight") if isinstance(matched_ent, dict) else None
            has_los = bool(
                isinstance(los_obj, dict)
                and los_obj.get("available") is not False
                and (los_obj.get("visible") is True)
            )

        if detected_player is True:
            is_detected = True
        elif detected_player is False:
            is_detected = False
        else:
            det_obj = matched_ent.get("detection") if isinstance(matched_ent, dict) else None
            is_detected = bool(
                isinstance(det_obj, dict)
                and det_obj.get("available") is not False
                and (det_obj.get("detected") is True)
            )

        can_address_player = bool(has_los and is_detected)
        if not can_address_player:
            effective_mode = "self"
        else:
            effective_mode = "pass_by" if str(bark_mode or "pass_by").strip().lower() == "pass_by" else "self"

        # Gather 0-token local context
        pers_summary, pers_goals = get_or_create_personality(
            api_key, model_name, world_id, npc_id, display_name, entity_type
        )
        npc_mem = load_memory(world_id, npc_id)
        perm_memories = [
            str(entry).strip() for entry in (npc_mem.get("permanent_entries") or [])[-3:]
            if str(entry or "").strip()
        ]
        dm_snap = dm_director.load_dm_snapshot(world_id, npc_id=npc_id, active_cell=active_cell)
        dm_mood = str((dm_snap.get("dm_state") or {}).get("mood") or "").strip()
        top_npc_quest = None
        npc_base_low = npc_id_low.split("#", 1)[0].rstrip("0123456789")
        for q_item in (dm_snap.get("active_quests") or []):
            if not isinstance(q_item, dict):
                continue
            giver_low = str(q_item.get("giver_npc_id") or "").strip().lower()
            if giver_low and (
                giver_low == npc_id_low
                or (npc_base_low and giver_low.split("#", 1)[0].rstrip("0123456789") == npc_base_low)
            ):
                top_npc_quest = q_item
                break

        npc_disp = target_data.get("disposition")
        if npc_disp is None and isinstance(matched_ent, dict):
            npc_disp = matched_ent.get("disposition")
            if npc_disp is None:
                npc_disp = ent_stats.get("disposition")

        # Build lean, crisp system prompt for a single ambient bark
        is_creature_bark = (
            "creature" in str(entity_type or "").lower()
            or npc_race.lower() in ("creature", "robot", "feral", "mutant", "construct", "automaton")
        )
        if is_creature_bark:
            creature_role_desc = {
                "robot": "a pre-war robot still following its programming",
                "feral": "a feral ghoul",
                "mutant": "a super mutant",
            }.get(npc_race.lower(), "a conscious creature/monster")
            ctx_lines = [
                f"You are {display_name}, {creature_role_desc} in {active_cell}, the Mojave Wasteland of Fallout: New Vegas.",
                "Speak real English sentences about this place and anyone nearby. Never answer with only moo, bark, hiss, or growl.",
            ]
        else:
            ctx_lines = [
                f"You are {display_name} ({npc_race} {npc_class}"
                + (f", {npc_faction}" if npc_faction and npc_faction.lower() not in ("none", "null") else "")
                + f") in {active_cell}, the Mojave Wasteland of Fallout: New Vegas.",
            ]
        if weather or game_time:
            wt_parts = []
            if weather:
                wt_parts.append(f"Weather: {weather}")
            if game_time:
                wt_parts.append(f"Time: {game_time}")
            ctx_lines.append(" | ".join(wt_parts))
        if canon_entry.get("home_details"):
            ctx_lines.append(f"Background: {str(canon_entry['home_details'])[:220]}")
        elif pers_summary:
            ctx_lines.append(f"Demeanor: {str(pers_summary)[:220]}")
        if pers_goals:
            ctx_lines.append(f"Preoccupation: {str(pers_goals)[:160]}")
        if dm_mood and dm_mood.lower() not in ("grounded", "neutral", "immersive"):
            ctx_lines.append(f"Local Mood: {dm_mood}")

        p_name_check = str(player_data.get("name") or "").strip().lower()
        race_low = npc_race.lower()
        if "ghoul" in race_low:
            ctx_lines.append("Speech Style: Raspy gallows humor, long memory of the world before the bombs.")
        elif "mutant" in race_low:
            ctx_lines.append("Speech Style: Short, blunt, broken sentences.")

        mind = _npc_mind.mind()
        social_beat = None
        social_id = fieldcraft.name_key(instance_id or npc_id)
        if mind:
            _npc_mind.safe(mind.observe_social, social_id, display_name, active_cell, npc_mem.get("short_term") or ())
            if effective_mode == "pass_by" and not is_creature_bark and not target_data.get("hostile"):
                social_beat = _npc_mind.safe(mind.social_bark, social_id, active_cell, npc_disp, top_npc_quest)
        dm_cue = str(request_data.get("dm_cue") or "").strip()

        if effective_mode == "self":
            bark_witnesses, _bark_wmeta = get_recently_detected_speakers(
                world_id,
                [{"id": npc_id, "name": display_name, "instance_id": instance_id}],
                active_cell,
            )
            if dm_cue:
                ctx_lines.append(
                    f"DM Scene Cue: {dm_cue[:220]} "
                    "(Keep this strictly private to yourself—never mention or address any unseen listener.)"
                )
            if bark_witnesses:
                ctx_lines.append(
                    "MODE: PRIVATE SELF-MUTTER (EAVESDROP PRIVACY). You do NOT see the player right now, and you MUST NOT greet, address, or speak to anyone. "
                    "You remember someone passed through this area moments ago, so you may mutter quietly under your breath about keeping your guard up or your daily work."
                )
            else:
                ctx_lines.append(
                    "MODE: PRIVATE SELF-MUTTER (STRICT PRIVACY). You do NOT see or notice the player. "
                    "Mutter aloud ONLY to yourself about your work, tired legs, the weather, time of day, local rumors, or personal preoccupation. "
                    "NEVER mention, notice, greet, or refer to the player, any traveler, any 'stranger', or any 'newcomer'."
                )
            user_prompt = "Mutter one complete in-character thought aloud to yourself in exactly two natural sentences, 18-35 words total, all on one line."
        else:
            p_name = str(player_data.get("name") or "Traveler").strip()
            p_race = str(player_data.get("race") or "").strip()
            try:
                p_bounty = int(player_data.get("bounty") or 0)
            except (TypeError, ValueError):
                p_bounty = 0
            p_sneaking = player_data.get("is_sneaking") is True
            p_factions_raw = player_data.get("factions") or []
            p_fac_names = []
            if isinstance(p_factions_raw, list):
                for fac in p_factions_raw[:2]:
                    if isinstance(fac, dict):
                        fn = fac.get("name") or fac.get("id")
                        if fn:
                            p_fac_names.append(str(fn))
                    elif isinstance(fac, str) and fac.strip():
                        p_fac_names.append(fac.strip())

            traveler_bits = [p_name]
            p_gender = str(player_data.get("gender") or "").strip().lower()
            if p_gender in ("male", "female"):  # never guessed from the name (2026-12-07)
                traveler_bits.append("a man (he/him)" if p_gender == "male" else "a woman (she/her)")
            if p_race:
                traveler_bits.append(p_race)
            if p_fac_names:
                traveler_bits.append(f"factions: {', '.join(p_fac_names)}")
            if npc_disp is not None:
                traveler_bits.append(f"your disposition: {npc_disp}/100")
            if p_bounty > 0:
                traveler_bits.append(f"ACTIVE BOUNTY: {p_bounty} caps")
            if p_sneaking:
                traveler_bits.append("crouching/sneaking suspiciously")
            if distance_to_player is not None:
                try:
                    traveler_bits.append(f"~{int(float(distance_to_player))} units away")
                except (TypeError, ValueError):
                    pass
            ctx_lines.append("Passing Traveler: " + ", ".join(traveler_bits))
            if top_npc_quest:
                q_t = str(top_npc_quest.get("title") or "").strip()
                q_d = str(top_npc_quest.get("description") or "").strip()
                if q_t:
                    ctx_lines.append(f"Active Quest You Gave Them: {q_t}" + (f" ({q_d[:100]})" if q_d else ""))
            if perm_memories:
                ctx_lines.append("Permanent Memories: " + " | ".join(m[:120] for m in perm_memories))
            if dm_cue:
                ctx_lines.append(f"DM Scene Cue: {dm_cue[:220]}")
            ctx_lines.append(
                "MODE: PASSING REMARK. Speak one brief, natural passing remark to or about the traveler walking by, "
                "grounded in your role (guard, trader, villager, etc.), disposition, and current moment. "
                "Keep it casual and complete in one spoken line made of exactly two natural sentences, 18-35 words total."
            )
            user_prompt = "Speak one complete in-character passing remark as the traveler walks by: exactly two natural sentences, 18-35 words total, all on one line."

        ctx_lines.append(
            "STRICT RULES: This is NOT a conversation. Emit ONLY ONE complete, emotionally vivid Mojave Wasteland spoken line made of exactly two natural sentences (18-35 words total). "
            "Put genuine feeling into phrasing, natural contractions, and expressive punctuation ('!', '?', '...', commas) so it sounds alive, never flat. "
            "NO speaker name prefix, NO quotes, NO *stage directions*, NO (parentheticals), NO [TAGS], "
            "and NO multi-part questions inviting a full interview."
        )
        sys_prompt = "\n".join(ctx_lines)

        def _bark_should_stop():
            if force_immediate:
                with active_interactive_lock:
                    return active_interactive_count >= min_blocking_interactive
            return background_should_wait()

        if _bark_should_stop():
            return player_busy_skip()

        try:
            if social_beat:
                reply = social_beat[1]
            else:
                game_ipc.emit_stream_progress("scene_writing")
                reply = call_gemini_api(
                    api_key,
                    model_name,
                    sys_prompt,
                    [{"role": "user", "text": user_prompt}],
                    max_tokens=96,
                    should_stop=_bark_should_stop,
                )
        except StreamStopped:
            print(f"[AI CORE BARK] Yielded to player conversation ({display_name}).")
            return json.dumps({"status": "skipped", "reason": "yielded_to_player"})

        reply = clean_utf8_to_ansi(reply)
        if not reply:
            return json.dumps({"status": "skipped", "reason": "empty_reply"})

        # Strip any stray engine action tags or bracketed tags (ambient barks NEVER execute actions)
        clean_text, _ = parse_engine_action_tags(reply)
        clean_text = re.sub(r'<(?:thought|think)>.*?</(?:thought|think)>', '', clean_text, flags=re.DOTALL | re.IGNORECASE)
        clean_text = re.sub(r'\[[^\]]*\]', '', clean_text)
        clean_text = re.sub(r'\*[^*]+\*', '', clean_text)
        clean_text = re.sub(r'\([^)]+\)', '', clean_text)

        non_empty_lines = [ln.strip() for ln in clean_text.splitlines() if ln.strip()]
        clean_text = " ".join(non_empty_lines[:2]) if non_empty_lines else ""
        clean_text = clean_dialogue_text(clean_text, display_name, world_id)
        clean_text = strip_memory_markdown(clean_text)
        clean_text = clean_text.strip().strip('"').strip()
        if len(clean_text) >= 2 and clean_text[0] == "'" and clean_text[-1] == "'":
            clean_text = clean_text[1:-1].strip()

        if clean_text and len(clean_text) > 240:
            clipped = clean_text[:237].rsplit(" ", 1)[0].rstrip(" ,;:-")
            clean_text = (clipped or clean_text[:237]).rstrip() + "..."

        if not clean_text:
            return json.dumps({"status": "skipped", "reason": "empty_reply"})

        with _ambient_bark_lock:
            _ambient_bark_last[cooldown_key] = time.monotonic()

        bark_request_id = str(request_data.get("request_id") or "")
        bark_scene = ""
        if request_data.get("line_acks") is True and bark_request_id:
            if SCENE_LEDGER.request_cancelled(bark_request_id):
                return json.dumps({"status": "skipped", "reason": "dropped_by_game"})
            bark_scene = SCENE_LEDGER.open(bark_request_id)

        # Optional cloned voice synthesis
        audio_vfs = None
        audio_duration = None
        voice_is_enabled = bool(sentient_voice.VOICE_CONFIG.get("tts_enabled", False)) and bool(request_data.get("voice_enabled", True))
        if voice_is_enabled:
            try:
                bark_req_id = str(request_data.get("request_id") or f"bark_{int(time.time() * 1000)}")
                game_ipc.emit_stream_progress("voicing", display_name)
                audio_vfs = sentient_voice.generate_npc_speech(
                    clean_text,
                    race=npc_race,
                    gender=("creature" if is_creature_bark else npc_gender),
                    npc_name=display_name,
                    creature_key=(raw_npc_id.split("#", 1)[0] if is_creature_bark else None),
                    creature_type=(npc_creature_type or None) if is_creature_bark else None,
                    voice_type=(target_data.get("voice_type") if isinstance(target_data, dict) else None),
                    npc_id=raw_npc_id.split("#", 1)[0] if raw_npc_id else None,
                    req_id=bark_req_id,
                )
                if audio_vfs:
                    dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
                    if dur and dur > 0:
                        audio_duration = dur
            except Exception as v_err:
                print(f"[AI VOICE WARNING] Ambient bark TTS failed for '{display_name}': {v_err}")

        def _record_heard_bark(said_lines):
            """Memory note and delivered social beat once the NPC has said the remark; the feed line only if the player
            heard it."""
            if not said_lines:
                return
            # Lightweight memory note (capped, deduplicated; no LLM compression or DM pulse).
            # Read the memory again: the player may have talked to this NPC since the remark was written.
            try:
                note_mem = load_memory(world_id, npc_id)
                note_text = f"[Ambient remark in {active_cell}]: {clean_text}"
                st_list = note_mem.setdefault("short_term", [])
                recent_texts = [
                    (m.get("text", "") if isinstance(m, dict) else str(m)).strip()
                    for m in st_list[-3:]
                ]
                if note_text not in recent_texts:
                    st_list.append({"role": "model", "text": note_text})
                    if len(st_list) > 30:
                        note_mem["short_term"] = st_list[-30:]
                    save_memory(world_id, npc_id, note_mem)
            except Exception as mem_err:
                print(f"[AI CORE WARNING] Failed to save ambient bark memory note for '{npc_id}': {mem_err}")

            if social_beat:
                _npc_mind.safe(mind.delivered_bark, social_id, social_beat[0])
            if any(isinstance(item, dict) and not item.get("unheard") for item in said_lines):
                console.feed(f"{display_name}: {clean_text}", "npc", log=False)

        print(f"[AI CORE BARK] ({effective_mode}) {display_name} in {active_cell}: {clean_text}")

        res_dict = {
            "done": True,
            "status": "ok",
            "bark": True,
            "bark_mode": effective_mode,
            "speaker": display_name,
            "speaker_id": npc_id,
            "display_name": display_name,
            "reply": clean_text,
            "subtitle": {"speaker": display_name, "text": clean_text},
        }
        if audio_vfs:
            res_dict["audio_file"] = audio_vfs
        if audio_duration:
            res_dict["audio_duration"] = audio_duration
        heard_bark = [{"speaker": display_name, "text": clean_text}]
        if bark_scene:
            res_dict["line_key"] = SceneLedger.line_key(bark_scene, 0)
            SCENE_LEDGER.finish(bark_scene, heard_bark, _record_heard_bark)
        else:
            _record_heard_bark(heard_bark)
        return json.dumps(res_dict, ensure_ascii=False)
    finally:
        _radiant_lock.release()

def _player_speak_listeners(nearby_entities, request_data):
    """Who can hear the player and may answer: the one aimed at first, then those who can be
    spoken to (people; creatures only where the game lets them talk), nearest first.

    The O line is written TO the first of them, and the same list decides who answers, so the person spoken to
    is the person who replies (Morrowind's design, 2026-12-05).
    """
    partner_id = str(request_data.get("partner_id") or "").strip().lower()
    target_ref = str(request_data.get("target_ref_id") or "").strip().lower()

    def _aimed(ent):
        if target_ref:
            return str(ent.get("refId") or ent.get("instance_id") or "").strip().lower() == target_ref
        return bool(partner_id) and str(ent.get("id") or ent.get("record_id") or "").strip().lower() == partner_id

    nearby_candidates = []
    if nearby_entities and isinstance(nearby_entities, list):
        for ent in nearby_entities:
            if not isinstance(ent, dict):
                continue
            if ent.get("isDead") is True or ent.get("is_dead") is True or "dead" in str(ent.get("type") or "").lower():
                continue  # a body cannot be spoken to
            ent_type = str(ent.get("type") or ent.get("entity_type") or ent.get("entityType") or "").strip()
            ent_id = str(ent.get("id") or ent.get("record_id") or "").strip()
            if not ent_id or ent_id.lower() == "player":
                continue
            # Must be an NPC or creature close enough to be spoken to: 1000 units, 1500 for the one aimed at
            if "npc" in ent_type.lower() or "creature" in ent_type.lower() or ent.get("stats"):
                dist = ent.get("distance", 9999)
                try:
                    dist = float(dist)
                except Exception:
                    dist = 9999.0
                if dist <= 1000 or (dist <= 1500 and _aimed(ent)):
                    c_name = ent.get("name") or ent_id
                    c_stats = ent.get("stats") or {}
                    c_race = ent.get("race") or c_stats.get("race") or ""
                    c_gender = ent.get("gender") or c_stats.get("gender") or "male"
                    c_class = ent.get("class") or c_stats.get("class") or ""
                    nearby_candidates.append({
                        "id": ent_id,
                        "ref_id": str(ent.get("refId") or ent.get("instance_id") or ""),
                        "aimed": _aimed(ent),
                        # Who the line may be said TO: people, and creatures only where the game lets them talk.
                        "addressable": True,
                        "name": c_name,
                        "entity_type": ent_type,
                        "distance": dist,
                        "race": c_race,
                        "gender": c_gender,
                        "class": c_class,
                        # The NPC's own voice type, the one the game plays the line under.
                        "voice_type": str(ent.get("voice_type") or ent.get("voiceType") or c_stats.get("voice_type") or ""),
                    })

    # Spoken lines can be answered by actors who heard them, including actors outside the player's sight.
    nearby_candidates = gameplay.filter_speaking_actors(nearby_candidates)
    if read_scene_authority(os.environ, ".env") == "core":
        scene_context = request_data.get("_canonical_context")
        core_decision = scene_context.get("core_scene") if isinstance(scene_context, dict) else None
        nearby_candidates, gate_reason = gate_addressees(nearby_candidates, core_decision, allow_heard=True)
        print(f"[SENTIENT CORE AUTHORITY] player_speak: {gate_reason}")
    nearby_candidates.sort(key=lambda c: (0 if c.get("addressable") else 1, 0 if c.get("aimed") else 1, c["distance"]))
    return nearby_candidates


def handle_player_speak(api_key, model_name, world_id, request_data, custom_sys_prompt=""):
    print("[AI PLAYER SPEAK] Generating spoken out loud character dialogue...")
    p_data = request_data.get("player_data") or {}
    if not p_data or not isinstance(p_data, dict):
        world_dir = get_world_dir(world_id)
        env_p = os.path.join(world_dir, "environment.json")
        if os.path.exists(env_p):
            try:
                with open(env_p, 'r', encoding='utf-8') as f:
                    p_data = json.load(f).get("player", {})
            except Exception:
                pass

    p_name = p_data.get("name", "Traveler")
    p_race = p_data.get("race", "Caucasian")
    p_gender = p_data.get("gender", "Male")
    active_cell = request_data.get("active_cell") or p_data.get("cell", game_lore.place())
    nearby_entities = request_data.get("nearby_entities") or []
    # Pick who hears the line before writing it, so it is said TO them; step 5 lets the same person answer.
    nearby_candidates = _player_speak_listeners(nearby_entities, request_data)
    listener = nearby_candidates[0] if nearby_candidates and nearby_candidates[0].get("addressable") else None

    user_prompt = (request_data.get("prompt") or "").strip()
    is_custom_input = bool(
        user_prompt 
        and user_prompt != "__AUTO_SPEAK__" 
        and not user_prompt.startswith("__")
        and not user_prompt.lower().startswith("speak ")
        and not user_prompt.lower().startswith("reflect on")
        and not user_prompt.lower().startswith("ask ")
    )

    if is_custom_input:
        speech_text = user_prompt
    else:
        safe_name = re.sub(r'[^a-zA-Z0-9_]', '_', p_name)
        player_id = f"player_{safe_name}"
        player_mem = load_memory(world_id, player_id)
        action_log = load_action_log(world_id)
        quest_log = load_quest_log(world_id)

        # Retrieve or seed player's personality and long-term goals
        player_pers_summary = ""
        player_pers_goals = ""
        db = open_db(world_id)
        if db:
            cursor = db.cursor()
            try:
                cursor.execute("SELECT personality_summary, long_term_goals FROM character_personality WHERE world_id = ? AND npc_id = ? AND initialized = 1;", (world_id, player_id))
                row = cursor.fetchone()
                if row and row[0]:
                    player_pers_summary = row[0]
                    player_pers_goals = row[1] or ""
                else:
                    p_class = p_data.get("class", "Adventurer")
                    player_pers_summary = f"{p_name} is an observant, inquisitive {p_race} {p_class} traveling across {game_lore.place(active_cell)}, seeking to explore, understand local cultures, and connect with people."
                    player_pers_goals = f"Survive and thrive in {game_lore.place(active_cell)}, explore pre-war ruins, build rapport with honest locals, and master the {p_class} path."
                    cursor.execute("""INSERT OR REPLACE INTO character_personality 
                                     (world_id, npc_id, personality_summary, long_term_goals, initialized) 
                                     VALUES (?, ?, ?, ?, 1)""", 
                                   (world_id, player_id, player_pers_summary, player_pers_goals))
                    db.commit()
            except Exception as e:
                print(f"[AI CORE ERROR] Failed to query/seed player personality: {e}")
            db.close()

        p_data["personality_summary"] = player_pers_summary
        p_data["long_term_goals"] = player_pers_goals

        # Build enriched nearby descriptions with mutual memory / recent interactions
        nearby_descriptions = []
        listener_history = ""
        if nearby_entities and isinstance(nearby_entities, list):
            for ent in nearby_entities:
                if not isinstance(ent, dict):
                    continue
                ent_name = ent.get("name") or ent.get("id") or ""
                ent_id = str(ent.get("id") or "").strip()
                if not ent_name or ent_name.lower() in [p_name.lower(), "player"]:
                    continue
                dist = ent.get("distance", 999)
                try:
                    dist = int(float(dist))
                except Exception:
                    dist = 999
                
                interact_notes = []
                if ent_id:
                    ent_mem = load_memory(world_id, ent_id)
                    st_entries = ent_mem.get("short_term", [])[-2:]
                    for entry in st_entries:
                        txt = entry.get("text", "") if isinstance(entry, dict) else str(entry)
                        if txt:
                            txt_clean = re.sub(r'\s+', ' ', txt).strip()
                            if len(txt_clean) > 80:
                                txt_clean = txt_clean[:77] + "..."
                            interact_notes.append(txt_clean)
                
                # Check recent cell actions for this NPC
                for act in action_log.get("short_term", [])[-4:]:
                    if ent_name.lower() in act.lower():
                        clean_act = act.strip()
                        if len(clean_act) > 80:
                            clean_act = clean_act[:77] + "..."
                        if clean_act not in interact_notes:
                            interact_notes.append(clean_act)

                extra_rel = f" (Recent interaction: {'; '.join(interact_notes[:2])})" if interact_notes else ""
                nearby_descriptions.append(f"- {ent_name} (~{dist} units away){extra_rel}")
                if listener and ent_id and ent_id.lower() == str(listener["id"]).lower():
                    listener_history = "; ".join(interact_notes[:2])

        cell_context = {
            "active_cell": active_cell,
            "nearby_entities": nearby_entities,
            "nearby_descriptions": nearby_descriptions,
            # The person the line is said to (None when nobody close enough can be spoken to).
            "addressee": dict(listener, history=listener_history) if listener else None,
        }

        game_ipc.emit_stream_progress("player_line")  # HUD: "Writing your line"
        prompt = prompt_generator.build_player_spoken_prompt(p_data, player_mem, cell_context, action_log, quest_log)
        prompt_generator.write_prompt_logic_info(world_id, "Player Spoken Dialogue", player_mem.get("short_term", []), prompt)

        # A fresh character has no memory yet: give the model a real turn, not the client's "Greet the player.".
        speak_turns = player_mem.get("short_term") or [{"role": "user", "text": f"Write {p_name}'s line now."}]
        reply = call_gemini_api(api_key, model_name, prompt, speak_turns, max_tokens=150)
        reply = clean_utf8_to_ansi(reply)
        if not reply:
            reply = "Got a minute?" if listener else "Quite a strange day out here in the wasteland..."
        else:
            reply = clean_player_speech_text(reply)
            reply = strip_memory_markdown(reply)
            reply = reply.strip('"\'')
        speech_text = reply

    # 1. Synthesize 3D audio in the player's voice
    audio_vfs = None
    try:
        if sentient_voice.VOICE_CONFIG.get("enabled", False) and speech_text:
            game_ipc.emit_stream_progress("voicing_player")
            audio_vfs = sentient_voice.generate_player_speech(speech_text, p_name, p_race, p_gender, request_data.get("request_id", ""))
    except Exception as v_err:
        print(f"[AI VOICE WARNING] Player spoken voice synthesis failed: {v_err}")

    # 2. Distribute overheard dialogue to ALL nearby NPCs' memories!
    distribute_proximity_overhearing(
        world_id=world_id,
        nearby_entities=nearby_entities,
        exclude_ids=["player"],
        dialogue_entry_text=f"[Overheard {p_name} say aloud in {active_cell}]: \"{speech_text}\"",
        max_dist=1200.0,
        event_desc=f"{p_name} speaking aloud in {active_cell}"
    )

    # 3. Record in global action log
    try:
        action_log = load_action_log(world_id)
        action_log["short_term"].append(f"{p_name} spoke aloud in {active_cell}: \"{speech_text}\"")
        save_action_log(world_id, action_log)
    except Exception as e_act:
        print(f"[AI CORE ERROR] Failed to log spoken action event: {e_act}")

    # 4. Save to player's memory
    save_player_dialogue_memory(world_id, p_name, "model", f"I said aloud: \"{speech_text}\"")

    # 5. Dynamic nearby NPC reaction evaluation (Hub / Area mode). nearby_candidates was picked before the line
    # was written (_player_speak_listeners), so the person the player spoke to answers first.
    if nearby_candidates:
        eval_candidates = nearby_candidates[:4]  # already ordered: the person spoken to first
        # Same-named NPCs get distinct labels ("Guard #2"), so the answer names one person, and that person's ref
        # goes back to the game as speaker_id: the NPC whose voice is cloned is the NPC who speaks. By name alone
        # the daemon cloned the voice of one same-named NPC and the game played the line on another (Fallout 3,
        # Megaton's church, 2026-12-05: four "Child of Atom", so a man spoke with a woman's voice).
        name_totals, name_seen = {}, {}
        for c in eval_candidates:
            key = str(c["name"]).lower()
            name_totals[key] = name_totals.get(key, 0) + 1
        for c in eval_candidates:
            key = str(c["name"]).lower()
            if name_totals[key] > 1:
                name_seen[key] = name_seen.get(key, 0) + 1
                c["label"] = f"{c['name']} #{name_seen[key]}"
            else:
                c["label"] = c["name"]

        cand_profiles = []
        for c in eval_candidates:
            c_summary, c_goals = get_or_create_personality(api_key, model_name, world_id, c["id"], c["name"], "NPC")
            c_mem = load_memory(world_id, c["id"])
            c_recent = []
            for m in c_mem.get("short_term", [])[-3:]:
                txt = m.get("text", "") if isinstance(m, dict) else str(m)
                if txt:
                    clean_m = re.sub(r'\s+', ' ', txt).strip()
                    if len(clean_m) > 90:
                        clean_m = clean_m[:87] + "..."
                    c_recent.append(clean_m)
            
            # Check recent action log for this candidate
            for act in action_log.get("short_term", [])[-4:]:
                if c["name"].lower() in act.lower():
                    clean_act = act.strip()
                    if len(clean_act) > 90:
                        clean_act = clean_act[:87] + "..."
                    if clean_act not in c_recent:
                        c_recent.append(clean_act)

            recent_str = "; ".join(c_recent[:2]) if c_recent else "No recent interactions."
            profile_lines = (
                f"- Name: {c['label']} ({str(c.get('gender') or 'unknown').capitalize()}, Race: {c['race'] or 'Caucasian'}, Class: {c['class'] or 'Settler'}, Distance: {int(c['distance'])} units)\n"
                f"  * Personality & Mindset: {c_summary or 'A local resident living their life.'}\n"
                f"  * Motivations & Goals: {c_goals or 'Carry out their craft and prosper.'}\n"
                f"  * Shared History with {p_name}: {recent_str}"
            )
            cand_profiles.append(profile_lines)

        candidates_str = "\n".join(cand_profiles)

        # Who answers. A line written TO someone (the O key writes it to the listener) or aimed at the
        # partner/target is answered by that person, never by a bystander. Fallout 3, 2026-12-07: a line said to
        # Buck was answered by Mother Maya with an unrelated welcome, because the model was only told the
        # listener answers "unless that makes no sense". Vegas had the same rule.
        answerer = (
            listener
            if listener and eval_candidates and eval_candidates[0] is listener
            and (listener.get("aimed") or not is_custom_input)
            else None
        )
        if answerer:
            a_label = answerer.get("label") or answerer["name"]
            said_before = []
            for m in load_memory(world_id, answerer["id"]).get("short_term", [])[-8:]:
                if isinstance(m, dict) and m.get("role") == "model" and m.get("text"):
                    said_before.append(re.sub(r"\s+", " ", str(m["text"])).strip()[:140])
            addressed_rule = (
                f"- {p_name} said this TO {a_label}. {a_label} is the one who answers; the others only listen.\n"
                f"- {a_label} answers what {p_name} actually said: its question, its topic or its claim. "
                f"Never just greet or welcome them.\n"
                f"- HARD TOPIC LOCK: the quoted player turn below is the only active turn. Do not continue an older "
                f"NPC memory line or replace the player's subject with casinos, roads, caps, danger, work, or "
                f"another occupation topic unless the player actually brought it up.\n"
                f"- If the player asks a question or makes an accusation, the first sentence MUST answer, confirm, "
                f"deny, refuse, or plainly say you do not know about that exact question or accusation.\n"
            )
            if said_before:
                addressed_rule += (
                    f"- {a_label} already said to {p_name}: "
                    + " | ".join(f"\"{s_}\"" for s_ in said_before[-3:])
                    + ". Do not repeat or reword any of it; move the conversation on.\n"
                )
            who_answers = f"- Write {a_label}'s answer.\n"
            none_rule = ""
        else:
            addressed_rule = ""
            who_answers = f"- Determine if ANY of these nearby characters would react, chime in, answer, or acknowledge what {p_name} said aloud.\n"
            none_rule = "- If nobody would realistically respond (e.g. all nearby NPCs are completely preoccupied or distant), output strictly: NONE\n"

        # What the people here know (the game database and custom lore for what was said and where) and who
        # else is around. Fallout 3, 2026-12-07: asked where Confessor Cromwell was, Jericho said "He ain't around
        # here" in Megaton, because this prompt carried no lore and listed only the four nearest people.
        lore_query = f"{speech_text} {active_cell}"
        try:
            lore_lines = (search_game_database(world_id, lore_query) or [])[:4]
            lore_lines += (search_custom_lore(world_id, lore_query) or [])[:2]
        except Exception as e_lore:
            print(f"[AI CORE WARNING] Lore lookup for a spoken reply failed: {e_lore}")
            lore_lines = []
        lore_lines = [re.sub(r"\s+", " ", str(line)).strip()[:220] for line in lore_lines if str(line or "").strip()]
        listed = {str(c["id"]).lower() for c in eval_candidates}
        also_here = []
        for ent in nearby_entities or []:
            if not isinstance(ent, dict):
                continue
            if ent.get("isDead") is True or ent.get("is_dead") is True or "dead" in str(ent.get("type") or "").lower():
                continue  # same dead test as _player_speak_listeners
            e_id = str(ent.get("id") or "").strip()
            e_name = str(ent.get("name") or "").strip()
            if not e_id or not e_name or e_id.lower() in listed or e_id.lower() == "player" or e_name.lower() == p_name.lower():
                continue
            try:
                e_dist = int(float(ent.get("distance", 0)))
            except Exception:
                e_dist = 0
            also_here.append(f"{e_name} (~{e_dist} units away)")
            if len(also_here) >= 12:
                break
        knowledge_block = ""
        if lore_lines:
            knowledge_block += "What people here know:\n" + "\n".join(f"- {line}" for line in lore_lines) + "\n\n"
        if also_here:
            knowledge_block += f"Also here in {active_cell} right now: " + ", ".join(also_here) + "\n\n"
        knowledge_rule = (
            f"- Use what people here know and who is here. If {p_name} asks about a person or place covered above, "
            f"answer from it (where to find them, what they do). Never claim someone listed as here is not around.\n"
            if knowledge_block else ""
        )

        eval_prompt = (
            f"You are the Fallout: New Vegas NPC Reaction System in the Mojave Wasteland.\n"
            f"Location: {active_cell}\n"
            f"The player '{p_name}' ({p_race}) just spoke aloud in a relaxed, conversational manner:\n"
            f"\"{speech_text}\"\n\n"
            f"The following characters are nearby within earshot, each with their own personality, goals, and history with {p_name}:\n"
            f"{candidates_str}\n\n"
            f"{knowledge_block}"
            f"Instructions:\n"
            f"{who_answers}"
            f"{addressed_rule}"
            f"{knowledge_rule}"
            f"- CRITICAL PERSPECTIVE RULE: You are generating the dialogue of the RESPONDING NPC speaking TO the player '{p_name}'. The responding character is an established local resident speaking from THEIR own persona, trade, and life. They MUST NOT speak as '{p_name}', must NOT call themselves '{p_name}', must NOT act like a visiting explorer, and must speak directly to '{p_name}'!\n"
            f"- LIVING, RELAXED & EVOLVING CHARACTERS: Characters are living, breathing beings allowed to relax, live, and respond naturally. If a character was treated kindly, given gold/gifts, bartered with, or spoken to respectfully by {p_name}, their tone MUST be warm, hospitable, friendly or welcoming rather than hostile or paranoid. Warmth is the tone of the answer, never a replacement for it.\n"
            f"- PERSONA IS SECONDARY: use goals, occupation, memories, and local color only to shape an answer after it addresses the current turn. Never use them to change the subject.\n"
            f"- Only actively hostile enemies, aggressive creatures, or hardened criminals should give cold or aggressive rebukes.\n"
            f"- Tone and lore must follow the authentic Mojave Wasteland of Fallout: New Vegas.\n"
            f"- Usually answer in 2-3 natural spoken sentences, about 18-45 words. Use one sentence only for a genuinely terse reply; do not turn every answer into a one-liner.\n"
            f"- MOST IMPORTANT: the reply responds directly to what {p_name} just said, \"{speech_text}\": it answers "
            f"the question, takes up the topic or reacts to the claim. A greeting, welcome, counter-question or small "
            f"talk that ignores it is wrong.\n"
            f"- TURN ANCHOR / FINAL SELF-CHECK: silently identify the exact question, claim, request, and subject in "
            f"the player's quoted words. Rewrite the answer if its first sentence does not address that same subject. "
            f"Do not import a different topic from the background memories or candidate profiles.\n"
            f"{none_rule}"
            f"- If one character replies, output strictly in this format:\n"
            f"RESPONDING_NPC: <Exact Name of the NPC>\n"
            f"REPLY: <Their spoken dialogue>\n"
        )

        try:
            # Its own user turn: with an empty history the client adds "Greet the player.", which is how
            # "Welcome to our humble home, traveler" answered a question in Fallout 3 (2026-12-07), and why the
            # model sometimes replied as an assistant ("Please provide a line of dialogue").
            reaction_turn = [{
                "role": "user",
                "text": (
                    f"CURRENT TURN — answer this exact sentence and do not change its subject:\n"
                    f"{p_name} says: \"{speech_text}\"\n"
                    f"Write the reply now in the required format. The first sentence must answer this turn."
                ),
            }]
            game_ipc.emit_stream_progress("npc_answer", answerer["name"] if answerer else "")
            eval_reply = call_gemini_api(api_key, model_name, eval_prompt, reaction_turn, max_tokens=150)
            eval_reply = clean_utf8_to_ansi(eval_reply or "").strip()
            
            resp_npc_match = re.search(r'RESPONDING_NPC\s*:\s*(.+)', eval_reply, re.IGNORECASE)
            reply_match = re.search(r'REPLY\s*:\s*(.+)', eval_reply, re.IGNORECASE | re.DOTALL)
            
            if resp_npc_match and reply_match:
                cand_name = resp_npc_match.group(1).strip()
                npc_text = reply_match.group(1).strip()
                npc_text = clean_dialogue_text(npc_text, cand_name, world_id)
                npc_text = strip_memory_markdown(npc_text)
                npc_text = npc_text.strip('"\'')
                
                matched_cand = None
                cand_low = cand_name.lower()
                for c in eval_candidates:  # a label first: with same-named NPCs the bare name is ambiguous
                    if c.get("label") and c["label"] != c["name"] and c["label"].lower() in cand_low:
                        matched_cand = c
                        break
                for c in ([] if matched_cand else eval_candidates):
                    if (c["name"].lower() in cand_name.lower() or 
                        cand_name.lower() in c["name"].lower() or 
                        c["id"].lower() == cand_name.lower()):
                        matched_cand = c
                        break
                # The answer was written for the person spoken to; a bystander's name on it is a label slip.
                if answerer and npc_text and matched_cand is not answerer:
                    print(f"[AI CORE SPOKEN] Answer labelled '{cand_name}'; '{answerer['name']}' was spoken to and answers.")
                    matched_cand = answerer

                if matched_cand and npc_text:
                    # Save reply to the responding NPC's memory
                    try:
                        c_mem = load_memory(world_id, matched_cand["id"])
                        c_mem["short_term"].append({"role": "user", "text": f"{p_name} said aloud: \"{speech_text}\""})
                        c_mem["short_term"].append({"role": "model", "text": npc_text})
                        handle_compression(api_key, model_name, world_id, matched_cand["id"], c_mem, False)
                        save_memory(world_id, matched_cand["id"], c_mem)
                    except Exception as e_mem:
                        print(f"[AI CORE ERROR] Failed to save NPC spoken reply to memory: {e_mem}")

                    # Distribute NPC response to all other nearby bystanders within earshot
                    distribute_proximity_overhearing(
                        world_id=world_id,
                        nearby_entities=nearby_entities,
                        exclude_ids=["player", matched_cand["id"], matched_cand["name"]],
                        dialogue_entry_text=f"[Overheard {matched_cand['name']} reply to {p_name} in {active_cell}]: \"{npc_text}\"",
                        max_dist=1200.0,
                        event_desc=f"{matched_cand['name']} replying to {p_name} in {active_cell}"
                    )

                    # Update player's memory with the NPC's reply
                    save_player_dialogue_memory(world_id, p_name, "user", f"{matched_cand['name']} replied to me: \"{npc_text}\"")

                    # Save to global action log
                    try:
                        action_log = load_action_log(world_id)
                        action_log["short_term"].append(f"{matched_cand['name']} replied aloud to {p_name}: \"{npc_text}\"")
                        save_action_log(world_id, action_log)
                    except Exception as e_act:
                        print(f"[AI CORE ERROR] Failed to log NPC spoken reply event: {e_act}")

                    # Generate NPC voice
                    npc_audio_vfs = None
                    try:
                        if sentient_voice.VOICE_CONFIG.get("enabled", False) and npc_text:
                            req_id_npc = f"{request_data.get('request_id', '')}_npc"
                            cand_is_creature = (
                                "creature" in str(matched_cand.get("type") or "").lower()
                                or str(matched_cand.get("gender") or "").lower() == "creature"
                            )
                            game_ipc.emit_stream_progress("voicing_npc", matched_cand["name"])
                            npc_audio_vfs = sentient_voice.generate_npc_speech(
                                text=npc_text,
                                npc_name=matched_cand["name"],
                                race=matched_cand["race"],
                                gender=matched_cand["gender"],
                                creature_key=(str(matched_cand.get("id") or "").split("#", 1)[0] if cand_is_creature else None),
                                creature_type=(matched_cand.get("creature_type") or None) if cand_is_creature else None,
                                voice_type=matched_cand.get("voice_type"),
                                npc_id=str(matched_cand.get("id") or "").split("#", 1)[0] or None,
                                req_id=req_id_npc
                            )
                    except Exception as v_err:
                        print(f"[AI VOICE WARNING] Responding NPC voice synthesis failed: {v_err}")

                    print(f"[AI CORE SPOKEN] '{matched_cand['name']}' responded aloud to '{p_name}': \"{npc_text}\"")
                    console.feed(f"{p_name}: {speech_text}", "player", log=False)
                    console.feed(f"{matched_cand['name']}: {npc_text}", "npc", log=False)
                    res_dict = {
                        "done": True,
                        "player_text": speech_text,
                        "player_audio_file": audio_vfs,
                        "reply": npc_text,
                        "display_name": matched_cand["name"],
                        # The exact NPC (ref), so the game plays the line on the one whose voice was cloned.
                        "speaker_id": matched_cand.get("ref_id") or matched_cand["id"],
                        "audio_file": npc_audio_vfs,
                        "subtitle": {"speaker": matched_cand["name"], "text": npc_text},
                        "mode": "player_speak"
                    }
                    if audio_vfs:
                        p_dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
                        if p_dur and p_dur > 0:
                            res_dict["player_audio_duration"] = p_dur
                    if npc_audio_vfs:
                        npc_dur = sentient_voice.get_audio_duration_seconds(npc_audio_vfs)
                        if npc_dur and npc_dur > 0:
                            res_dict["audio_duration"] = npc_dur
                    return json.dumps(res_dict)
        except Exception as e_eval:
            print(f"[AI CORE ERROR] Dynamic NPC speech reaction evaluation failed: {e_eval}")

    console.feed(f"{p_name}: {speech_text}", "player")
    res_dict = {
        "done": True,
        "reply": speech_text,
        "display_name": p_name,
        "player_audio_file": audio_vfs,
        "subtitle": {"speaker": p_name, "text": speech_text},
        "mode": "player_speak"
    }
    if audio_vfs:
        res_dict["audio_file"] = audio_vfs
        p_dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
        if p_dur and p_dur > 0:
            res_dict["player_audio_duration"] = p_dur
    return json.dumps(res_dict)

def resolve_item_name(world_id, item_id):
    if not item_id:
        return ""
    if str(item_id).lower() in ["gold_001", "gold"]:
        return "Gold"
    # 1. Check SQLite game_database
    db = open_db(world_id)
    if db:
        try:
            cursor = db.cursor()
            cursor.execute("SELECT name FROM game_database WHERE LOWER(id) = LOWER(?);", (str(item_id),))
            row = cursor.fetchone()
            if row and row[0]:
                return row[0]
        except Exception:
            pass
        finally:
            db.close()
    # 2. Check environment.json player or target inventory
    try:
        env_path = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8", errors="ignore") as ef:
                edata = json.load(ef)
                for it in edata.get("player", {}).get("inventory", []):
                    if it.get("id", "").lower() == str(item_id).lower():
                        return it.get("name", "")
                for it in edata.get("target", {}).get("inventory", []):
                    if it.get("id", "").lower() == str(item_id).lower():
                        return it.get("name", "")
    except Exception:
        pass
    # 3. Formatted fallback
    clean = str(item_id).replace("_", " ")
    return re.sub(r'\b\w', lambda m: m.group(0).upper(), clean)

def clean_dialogue_text(text, npc_name, world_id):
    if not text:
        return ""
    text = _npc_mind.clean_spoken(npc_name, text)  # npc-engine: broken-off self-introductions
    
    # 0. Strip leading speaker name prefixes including parenthesized roles ("Name (Guard): ", "[Name]: ", repeated)
    if npc_name:
        escaped_npc = re.escape(str(npc_name).strip())
        text = re.sub(rf'^(?:\s*\[?{escaped_npc}\]?\s*:\s*)+', '', text, flags=re.IGNORECASE)
        base_npc = re.sub(r'\s*\([^)]*\)\s*', ' ', str(npc_name)).strip()
        if base_npc and base_npc.lower() != str(npc_name).strip().lower():
            text = re.sub(rf'^(?:\s*\[?{re.escape(base_npc)}\]?\s*:\s*)+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^(?:\s*\[?[A-Za-z][A-Za-z0-9_\'\s().-]{1,64}\]?\s*:\s*)+', '', text)

    # 1. Remove @ and # (topic markers)
    text = text.replace('@', '').replace('#', '')
    
    # 2. Remove standalone case-insensitive "link" or "[link]" or "link "
    text = re.sub(r'\b[Ll]ink\b', '', text)
    text = text.replace('[]', '')
    
    # 3. Replace player placeholders (case-insensitive)
    try:
        p_name, p_race, _, p_class, p_faction = load_player_status_from_env_json(world_id)
        if not p_faction or p_faction == "None":
            p_faction = "No faction"
    except Exception:
        p_name, p_race, p_class, p_faction = "the player", "wanderer", "survivor", "none"
        
    text = re.sub(r'%pcname\b', p_name, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcclass\b', p_class, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcrace\b', p_race, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcfaction\b', p_faction, text, flags=re.IGNORECASE)
    
    # 4. Replace NPC placeholders
    text = re.sub(r'%name\b', npc_name, text, flags=re.IGNORECASE)
    text = re.sub(r'%class\b', "commoner", text, flags=re.IGNORECASE)
    text = re.sub(r'%race\b', "native", text, flags=re.IGNORECASE)
    text = re.sub(r'%faction\b', "faction", text, flags=re.IGNORECASE)
    text = re.sub(r'%rank\b', "rank", text, flags=re.IGNORECASE)
    
    # 5. Clean up spacing and trailing punctuation
    text = re.sub(r'\s+', ' ', text)
    text = text.strip()
    if text.startswith('"') and text.endswith('"') and len(text) > 2:
        text = text[1:-1].strip()
    return text

def clean_player_speech_text(text):
    if not text:
        return ""
    # 1. If text contains both Internal Monologue and Spoken Dialogue, extract only Spoken Dialogue
    spoken_match = re.search(r'(?:Spoken Dialogue|Spoken|Out Loud|Dialogue)\s*:\s*(.*)', text, flags=re.IGNORECASE | re.DOTALL)
    if spoken_match:
        text = spoken_match.group(1).strip()
    else:
        # Strip any leading Internal Monologue or Thinking blocks
        text = re.sub(r'(?:Internal Monologue|Inner Thoughts?|Thoughts?|Thinking)\s*:\s*.*?(?=(?:Spoken Dialogue|Spoken|Out Loud|Dialogue)\s*:|$)', '', text, flags=re.IGNORECASE | re.DOTALL).strip()
    
    # Strip <thought>...</thought> tags if any
    text = re.sub(r'<thought>.*?</thought>', '', text, flags=re.DOTALL | re.IGNORECASE).strip()
    
    # Strip any bracketed labels like [Thoughts], [Spoken], [Player], etc.
    text = re.sub(r'\[\s*(?:Thoughts?|Player|Spoken|Internal Monologue)?\s*:?\s*\]?', '', text, flags=re.IGNORECASE).strip()
    
    # Strip any remaining labels at the start
    text = re.sub(r'^(?:Internal Monologue|Inner Thoughts?|Thoughts?|Thinking|Spoken Dialogue|Spoken|Dialogue)\s*:\s*', '', text, flags=re.IGNORECASE).strip()
    
    # Strip markdown asterisks and parentheticals like *grumbles*, (chuckles)
    text = re.sub(r'\*[^*]+\*', '', text).strip()
    text = re.sub(r'\([^)]+\)', '', text).strip()
    text = text.strip('"\'')
    return text.strip()

def format_compact_json(obj, indent=2, level=0):
    """
    Formats JSON data with clean, compact inline formatting for short dicts and array items,
    reducing vertical line height dramatically while preserving human readability.
    """
    if isinstance(obj, (int, float, bool, type(None))):
        return json.dumps(obj)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False)


    ind = " " * (indent * level)
    ind_next = " " * (indent * (level + 1))

    if isinstance(obj, dict):
        if not obj:
            return "{}"
        is_simple = len(obj) <= 4 and all(not isinstance(v, (dict, list)) for v in obj.values())
        if is_simple:
            compact_str = "{ " + ", ".join(f'"{k}": {json.dumps(v, ensure_ascii=False)}' for k, v in obj.items()) + " }"
            if len(compact_str) <= 100:
                return compact_str

        items = []
        for k, v in obj.items():
            val_str = format_compact_json(v, indent, level + 1)
            items.append(f'{ind_next}"{k}": {val_str}')
        return "{\n" + ",\n".join(items) + "\n" + ind + "}"

    if isinstance(obj, list):
        if not obj:
            return "[]"
        items = [format_compact_json(item, indent, level + 1) for item in obj]
        all_inline = all("\n" not in item for item in items)
        if all_inline and sum(len(item) for item in items) <= 80:
            return "[ " + ", ".join(items) + " ]"

        return "[\n" + ",\n".join(f"{ind_next}{item}" for item in items) + "\n" + ind + "]"

    return json.dumps(obj, ensure_ascii=False)


def _atomic_write_text(path, text):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=os.path.dirname(os.path.abspath(path)),
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = temp_file.name
            temp_file.write(text)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        for attempt in range(5):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError as exc:
                # A Windows reader can briefly hold the destination without delete sharing.
                if attempt == 4 or getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(0.01 * 2 ** attempt)
    except Exception:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError as cleanup_error:
                print(f"[AI CORE WARNING] Failed to remove temporary snapshot {temp_path}: {cleanup_error}")
        raise

def is_world_dir_populated(target_dir):
    """Return True only when legacy memory/world data (not merely an empty canonical DB) exists."""
    if not os.path.exists(target_dir):
        return False
    npc_dir = os.path.join(target_dir, "NPCs")
    if os.path.exists(npc_dir):
        try:
            if any(os.path.isdir(os.path.join(npc_dir, x)) for x in os.listdir(npc_dir)):
                return True
        except Exception:
            pass
    db_path = os.path.join(target_dir, "fallout3_ai.db")
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=2.0)
            cur = conn.cursor()
            for tbl in ("character_memory", "action_logs", "quest_logs", "character_personality", "custom_quests"):
                try:
                    row = cur.execute(f"SELECT count(*) FROM {tbl}").fetchone()
                    if row and row[0] > 0:
                        conn.close()
                        return True
                except sqlite3.Error:
                    pass
            conn.close()
        except Exception:
            pass
    return False

def ensure_world_state_inherited(world_id, parent_world_id=None):
    """
    When a new session snapshot directory (e.g. world_Courier_1785768940_session_1790020674) is created,
    inherit memory state strictly from its explicit parent save folder (parent_world_id) and rekey
    SQLite `world_id` rows so all inherited memories, permanent facts, quests, and DM state load cleanly.
    """
    if not world_id:
        return
    target_dir = get_world_dir(world_id)
    if not ensure_world_dir(target_dir):
        return

    # Check if target directory already has populated memory state
    if is_world_dir_populated(target_dir):
        return

    # Only inherit from an explicit parent save directory (never an abandoned session)
    if not parent_world_id or parent_world_id == world_id:
        return

    source_dir = get_world_dir(parent_world_id)
    if not os.path.exists(source_dir) or not is_world_dir_populated(source_dir):
        candidate_dir = None
        worlds_base = os.path.dirname(target_dir)
        if os.path.exists(worlds_base):
            # 1. Any session folder from the same parent save
            matching_sessions = [
                os.path.join(worlds_base, d) for d in os.listdir(worlds_base)
                if d.startswith(parent_world_id + "_session_") and os.path.join(worlds_base, d) != target_dir
            ]
            valid_sessions = [d for d in matching_sessions if is_world_dir_populated(d)]
            if valid_sessions:
                valid_sessions.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                candidate_dir = valid_sessions[0]
            # Do NOT fall back to arbitrary future player sessions, to preserve strict save timeline isolation.

        if candidate_dir:
            print(f"[AI CORE HUB RECOVERY] Parent save '{parent_world_id}' not found/unpopulated. Inheriting state from candidate session '{os.path.basename(candidate_dir)}'")
            source_dir = candidate_dir
            try:
                parent_dir = get_world_dir(parent_world_id)
                copy_memory_folder(candidate_dir, parent_dir, target_world_id=parent_world_id)
                with open(os.path.join(parent_dir, ".frozen"), "w") as f:
                    f.write("locked")
                print(f"[AI CORE HUB RECOVERY] Restored and froze parent save checkpoint '{parent_world_id}'")
            except Exception as pe:
                print(f"[AI CORE HUB RECOVERY WARNING] Failed to freeze parent save: {pe}")
        else:
            return

    print(f"[AI CORE HUB] Initializing new session snapshot '{world_id}' by inheriting state from parent save '{os.path.basename(source_dir)}'")
    copy_memory_folder(source_dir, target_dir, target_world_id=world_id, skip_existing_canonical=True)

def copy_memory_folder(src_dir, dst_dir, target_world_id=None, skip_existing_canonical=False):
    os.makedirs(dst_dir, exist_ok=True)
    for item in os.listdir(src_dir):
        if item.startswith("."):
            continue
        # NEVER copy SQLite WAL/SHM/journal sidecars directly: sqlite3.backup() already
        # captures all committed WAL pages cleanly, whereas copying raw sidecars over a
        # separately-checkpointed destination DB corrupts SQLite ('file is not a database').
        if item.lower().endswith(("-wal", "-shm", "-journal")):
            continue
        s = os.path.join(src_dir, item)
        d = os.path.join(dst_dir, item)
        if os.path.isfile(s):
            if item in ("fallout3_ai.db", "sentient_core.db"):
                if item == "sentient_core.db" and skip_existing_canonical and os.path.exists(d):
                    continue
                try:
                    src_conn = sqlite3.connect(s, timeout=15.0)
                    dst_conn = sqlite3.connect(d, timeout=15.0)
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                        src_conn.close()
                except Exception:
                    try:
                        shutil.copy2(s, d)
                    except Exception:
                        pass
                if item == "fallout3_ai.db" and target_world_id:
                    game_memory.rekey_world_db(d, target_world_id)
            else:
                try:
                    shutil.copy2(s, d)
                except Exception:
                    pass
        elif os.path.isdir(s) and item in ["NPCs", "Quests"]:
            try:
                shutil.copytree(s, d, dirs_exist_ok=True)
            except Exception:
                pass

def _record_active_world_marker(world_id, parent_world_id=None):
    """Persist the live active mutable session ID so the Web Control Panel follows loads/saves immediately."""
    if not world_id:
        return
    try:
        wdir = get_world_dir(world_id)
        worlds_root = os.path.dirname(wdir)
        os.makedirs(worlds_root, exist_ok=True)
        marker_path = os.path.join(worlds_root, ".active_world.json")
        tmp_path = marker_path + ".tmp"
        payload = {
            "world_id": str(world_id),
            "parent_world_id": str(parent_world_id or ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(tmp_path, "w", encoding="utf-8") as mf:
            json.dump(payload, mf)
        os.replace(tmp_path, marker_path)
    except Exception as exc:
        print(f"[AI CORE WARNING] Failed to write .active_world.json: {exc}")


def handle_save_game(frozen_save_id, prev_session_id, new_session_id):
    """
    1. Freeze current session into frozen_save_id, rekey its SQLite rows, and mark .frozen.
       Preserve `sentient_core.db` in frozen_save_id when already checkpointed by `compat.py`.
    2. Initialize mutable new_session_id from frozen_save_id (rekeyed) for continuing gameplay.
    """
    frozen_dir = get_world_dir(frozen_save_id)
    prev_dir   = get_world_dir(prev_session_id) if prev_session_id else None
    if new_session_id and new_session_id == frozen_save_id:
        new_session_id = f"{frozen_save_id}_session_{int(time.time())}"
    new_dir    = get_world_dir(new_session_id) if new_session_id else None

    if prev_dir and os.path.exists(prev_dir) and prev_dir != frozen_dir:
        print(f"[AI CORE HUB] Freezing save checkpoint '{frozen_save_id}' from active session '{prev_session_id}'")
        copy_memory_folder(prev_dir, frozen_dir, target_world_id=frozen_save_id, skip_existing_canonical=True)
        try:
            with open(os.path.join(frozen_dir, ".frozen"), "w") as f:
                f.write("locked")
        except Exception:
            pass
    elif os.path.exists(frozen_dir):
        game_memory.rekey_world_db(os.path.join(frozen_dir, "fallout3_ai.db"), frozen_save_id)
        try:
            with open(os.path.join(frozen_dir, ".frozen"), "w") as f:
                f.write("locked")
        except Exception:
            pass
    
    if new_dir and new_dir != frozen_dir and os.path.exists(frozen_dir):
        print(f"[AI CORE HUB] Initializing post-save active session '{new_session_id}'")
        copy_memory_folder(frozen_dir, new_dir, target_world_id=new_session_id, skip_existing_canonical=False)
        _record_active_world_marker(new_session_id, frozen_save_id)

def _live_map_module():
    from sentient_core import live_map
    return live_map


def _live_map():
    """The process-wide live map (shared with the web panel); indexes the load order in the background."""
    root = os.getcwd()
    return _live_map_module().service(root, os.path.join(root, "Data", "NVSE", "Plugins", "Sentient", "map_cache"))


def _apply_live_place(request_data, player):
    """Unnamed exterior cells report only the worldspace ("Mojave Wasteland"). Name the spot from the nearest
    map marker in the player's own load order ("Goodsprings"), for prompts, memories and the panel alike."""
    try:
        pose = player.get("pose") if isinstance(player, dict) else None
        if not isinstance(pose, dict) or pose.get("interior"):
            return
        place = _live_map().place_name(pose)
        if not place:
            return
        world = str(pose.get("world_name") or "").strip().lower()
        for holder, key in ((request_data, "active_cell"), (player, "cell")):
            cur = str(holder.get(key) or "").strip().lower()
            if not cur or cur == world or cur in ("mojave wasteland", "the mojave wasteland", "the " + world):
                holder[key] = place
    except Exception as place_err:
        print(f"[AI CORE WARNING] Live map place name failed: {place_err}")


def update_environment_from_payload(world_id, request_data):
    if not world_id:
        return
    world_dir = get_world_dir(world_id)
    if os.path.exists(os.path.join(world_dir, ".frozen")):
        return
    parent_world_id = request_data.get("parent_world_id")
    ensure_world_state_inherited(world_id, parent_world_id)
    os.makedirs(world_dir, exist_ok=True)
    
    env_path = os.path.join(world_dir, "environment.json")

    # Load existing single-snapshot environment to avoid stripping rich data on partial updates
    existing_env = {}
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r', encoding='utf-8') as evf:
                existing_env = json.load(evf)
        except Exception:
            pass
    existing_player = existing_env.get("player") if isinstance(existing_env.get("player"), dict) else {}

    incoming_player  = request_data.get("player_data")
    nearby_entities  = request_data.get("nearby_entities")
    incoming_target  = request_data.get("target_data")

    # Faction changes are noticed the moment they happen (Sentient Morrowind 4.2 parity): joining, leaving or
    # changing rank goes into the world chronicle, the player legend and the panel.
    try:
        if isinstance(incoming_player, dict) and isinstance(incoming_player.get("factions"), list)                 and isinstance(existing_player.get("factions"), list):
            def _fac_map(lst):
                out = {}
                for f in lst:
                    if isinstance(f, dict):
                        key = str(f.get("id") or f.get("name") or "").strip()
                        if key:
                            out[key] = (str(f.get("name") or key), f.get("rank"), str(f.get("rank_name") or ""))
                return out
            before, after = _fac_map(existing_player["factions"]), _fac_map(incoming_player["factions"])
            changes = []
            for key, (name, rank, rank_name) in after.items():
                if key not in before:
                    changes.append(f"{p_name_for_events(incoming_player)} joined {name}" + (f" as {rank_name}" if rank_name else ""))
                elif before[key][1] != rank and rank is not None:
                    changes.append(f"{p_name_for_events(incoming_player)} rose to {rank_name or ('rank ' + str(rank))} in {name}")
            for key, (name, _rank, _rn) in before.items():
                if key not in after:
                    changes.append(f"{p_name_for_events(incoming_player)} left {name}")
            for text in changes[:4]:
                print(f"[AI CORE FACTION] {text}")
                dm_director.record_world_chronicle(world_id, text, scope="local")
                dm_director.update_player_legend(world_id, deed=text)
    except Exception as fac_err:
        print(f"[AI CORE WARNING] Faction change tracking failed: {fac_err}")

    # 1. Merge player state into unified environment snapshot
    final_player = dict(existing_player)
    if isinstance(incoming_player, dict) and incoming_player:
        is_full_player_snapshot = ("health" in incoming_player and "skills" in incoming_player)
        for k, v in incoming_player.items():
            if is_full_player_snapshot and v is not None:
                # Full snapshot from game engine: allow empty lists (e.g. unequipped all gear)
                # and zero values (e.g. bounty cleared to 0) to overwrite stale cached values.
                final_player[k] = v
            elif v is not None and v != "" and v != {} and v != []:
                final_player[k] = v
            elif k not in final_player:
                final_player[k] = v

    # Sanitize engine-generated class identifier (e.g. "Generated:0xf2")
    p_class = str(final_player.get("class") or "").strip()
    if p_class.lower().startswith("generated:"):
        final_player.pop("class", None)
    if isinstance(incoming_player, dict) and "karma" in incoming_player:
        incoming_class = str(incoming_player.get("class") or "").strip()
        if not incoming_class or incoming_class.lower() == "wanderer":
            final_player.pop("class", None)
        for unavailable_stat in ("bounty", "reputation"):
            final_player.pop(unavailable_stat, None)

    if final_player:
        factions = final_player.get("factions")
        if factions and isinstance(factions, list):
            db = open_db(world_id)
            if db:
                cursor = db.cursor()
                try:
                    for f in factions:
                        f_id = None
                        f_rank_label = "Member"
                        if isinstance(f, dict):
                            f_id = f.get("name") or f.get("id")
                            r_name = str(f.get("rank_name") or "").strip()
                            f_rank = f.get("rank", 0)
                            f_rank_label = r_name or f"Rank {f_rank}"
                        elif isinstance(f, str) and f.strip():
                            m_fac = re.match(r"^(.*?)\s*\((.*?)\)\s*$", f.strip())
                            if m_fac:
                                f_id, f_rank_label = m_fac.group(1).strip(), m_fac.group(2).strip()
                            else:
                                f_id = f.strip()
                        if f_id:
                            cursor.execute("""INSERT OR REPLACE INTO player_factions 
                                             (world_id, faction_name, rank_name, is_custom, status)
                                             VALUES (?, ?, ?, 0, 'joined')""",
                                           (world_id, str(f_id), str(f_rank_label)))
                    db.commit()
                except Exception as fe:
                    print(f"[AI CORE ERROR] Failed to update player factions: {fe}")
                db.close()

    # 2. Separate actors from non-actor environment objects
    actors_list = []
    env_objects_list = []
    has_explicit_nearby = isinstance(nearby_entities, list)
    if has_explicit_nearby:
        for ent in nearby_entities:
            if isinstance(ent, dict):
                e_type = ent.get("type", "")
                if "NPC" in e_type or "Creature" in e_type or ent.get("stats"):
                    actors_list.append(ent)
                else:
                    env_objects_list.append(ent)
    else:
        env_objects_list = existing_env.get("cell_objects", [])

    existing_target = existing_env.get("target") if isinstance(existing_env.get("target"), dict) else {}
    final_target = dict(existing_target)
    if isinstance(incoming_target, dict) and incoming_target:
        final_target = incoming_target

    # 3. Write single unified environment.json snapshot (eliminates legacy player_tracker/entity_tracker writes)
    active_cell = request_data.get("active_cell") or final_player.get("cell") or existing_env.get("active_cell") or "Unknown Cell"
    weather = request_data.get("weather") or final_player.get("weather") or existing_env.get("weather")
    game_time = request_data.get("game_time") or final_player.get("game_time") or existing_env.get("game_time")
    tracked_nearby = list(nearby_entities) if has_explicit_nearby else existing_env.get("nearby_entities", [])
    if not has_explicit_nearby and not tracked_nearby:
        tracked_nearby = list(actors_list) + list(env_objects_list)
    env_payload = {
        "active_cell": active_cell,
        "weather": weather,
        "game_time": game_time,
        "player": final_player,
        "target": final_target,
        "nearby_entities": tracked_nearby,
        "cell_objects": env_objects_list
    }
    try:
        _atomic_write_text(env_path, format_compact_json(env_payload))
    except Exception as e:
        print(f"[AI CORE ERROR] Failed to write environment.json: {e}")

    # Record live LOS+detection sightings for 3-tier eavesdrop memory
    try:
        record_sightings_from_payload(world_id, request_data)
    except Exception as sight_err:
        print(f"[AI CORE WARNING] Failed to record player sightings: {sight_err}")

    # Scan and queue newly discovered nearby entities for batch personality pre-generation
    try:
        discovery_entities = list(nearby_entities) if isinstance(nearby_entities, list) else []
        if isinstance(incoming_target, dict) and incoming_target:
            discovery_entities.append(incoming_target)
        discover_and_queue_nearby_entities(world_id, discovery_entities, active_cell)
    except Exception as disc_err:
        print(f"[AI CORE ERROR] Failed to discover/queue nearby entities: {disc_err}")

def sanitize_world_id(raw_world_id):
    if not raw_world_id or not isinstance(raw_world_id, str):
        return "world_Traveler"
    w = raw_world_id.strip()
    if w in ["", "default", "world_", "world_unknown", "world_default"]:
        return "world_Traveler"
    if not w.startswith("world_"):
        w = "world_" + w
    w = re.sub(r'[^a-zA-Z0-9_]', '_', w)
    return w


_dialogue_interrupts = fieldcraft.DialogueTurns()


def _feature_turn(request, observation, npc_id, speaker, memory, text):
    m = _npc_mind.mind()
    target = observation.get("target") or {}
    raw_target = request.get("target_data") or {}
    social_id = fieldcraft.name_key(fieldcraft.actor_ref(raw_target) or request.get("instance_id") or npc_id)
    player = observation.get("player") or {}
    place = (observation.get("location") or {}).get("cell") or player.get("cell") or ""
    busy = any(row.get(key) for row in (request, raw_target, player) for key in ("in_combat", "hostile"))
    score = 50
    notes = []
    if m:
        _npc_mind.safe(m.observe_social, social_id, speaker.name, place, memory.get("short_term") or ())
        score = _npc_mind.safe(m.social_turn, social_id, text, target.get("disposition"), default=50)
        notes.extend(_npc_mind.safe(m.social_news, social_id, place, target.get("disposition"), default=[]))
    notes.append(fieldcraft.relationship_cue(score))
    companion = None
    truce_action = None
    cue = ""
    destination = fieldcraft.guide_destination(text)
    parley, toll = fieldcraft.truce_request(text)
    entry = fieldcraft.journal_note(text)
    if entry is not None:
        if m:
            _npc_mind.safe(m.journal_note, "Player note", speaker.name, place, entry)
        cue = "Briefly acknowledge that the player's note was written in the memory journal."
    elif destination is not None:
        cue = fieldcraft.local_guide(destination, observation) if not busy and score >= 40 else (
            "Decline to guide the player. Do not start a fight or take any other action."
        )
    elif parley:
        ref = fieldcraft.actor_ref(raw_target) or request.get("instance_id", "")
        cue = ("The player offered a toll. Decline the coin. Do not say safe passage was granted."
               if toll else "Acknowledge their attempt to negotiate without promising that guards, combat AI, or faction rules will change.")
        if (request.get("can_parley") is True and ref and fieldcraft.accepts_truce(text, score, False)
                and (toll is None or fieldcraft.commits_toll(text))):
            truce_action = {"action": "negotiated_truce", "ref": ref, "value": toll or 0}
            cue = "Tell the player to stand down. Do not say the fight is already over or that money has changed hands."
        elif toll and request.get("can_parley") is True and not fieldcraft.commits_toll(text):
            cue = "No payment has changed hands. Ask the player to say they will pay if they mean to commit."
        elif not busy and toll is None and score >= 55:
            cue = "The player is asking to pass. Make room socially if your role permits it. Make no promises about locks, guards, or legal access."
    elif fieldcraft.invitation(text):
        if not busy:
            companion = fieldcraft.invited_actor(text, request, fieldcraft.actor_ref(raw_target) or request.get("instance_id", ""), speaker.name)
        cue = ("The invited person can hear you. Give a short acknowledgment and leave the next line for them."
               if companion else "The invited person is unavailable or ambiguous. Say so briefly without speaking for them.")
    if cue:
        notes.append(cue + " Speak only, without action or inventory tags.")
    return notes, cue, companion, place, truce_action


def _companion_comment(api_key, model_name, world_id, request, companion, speaker, topic, reply, stop):
    name = str(companion.get("name") or "").strip()
    ref = fieldcraft.actor_ref(companion)
    base = str(companion.get("id") or companion.get("npc_id") or "")
    kind = str(companion.get("type") or companion.get("entity_type") or "NPC")
    if not gameplay.creature_can_talk(entity_type=kind, record_id=base, name=name):
        return None
    canon = prompt_generator.get_canonical_npc_lore(base.split("#", 1)[0], name) or {}
    stats = companion.get("stats") or {}
    role = companion.get("class") or stats.get("class") or canon.get("class") or "traveler"
    canon_text = canon.get("home_details") or canon.get("description") or ""
    recent = load_memory(world_id, f"{base}#{ref}").get("permanent_entries") or []
    system = (
        f"You are {name}, a {role}, a living participant nearby in this game's world. {str(canon_text)[:300]} "
        f"Your own established memories: {json.dumps(recent[-3:], ensure_ascii=False)[:420]}. "
        "The player invited you to weigh in. Reply in one brief spoken sentence in your own voice. "
        "Do not impersonate anyone else, claim to know private matters, or use inventory or action tags."
    )
    question = f"Player: {topic}\n{speaker.name}: {reply}"
    spoken = call_gemini_api(api_key, model_name, system, [{"role": "user", "text": question}],
                             max_tokens=75, should_stop=stop)
    if stop() or not spoken:
        return None
    spoken, _ = parse_engine_action_tags(spoken)
    spoken = re.sub(r"\[[^\]]*\]", "", spoken)
    spoken = clean_dialogue_text(spoken.splitlines()[0] if spoken.splitlines() else "", name, world_id)
    if not spoken:
        return None
    item = {"speaker": name, "speaker_id": ref, "text": spoken[:300], "invited_companion": True}
    if sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request.get("voice_enabled", True):
        try:
            audio = sentient_voice.generate_npc_speech(
                item["text"], npc_name=name, race=companion.get("race") or stats.get("race") or canon.get("race") or "",
                gender=companion.get("gender") or stats.get("gender") or canon.get("gender") or "m",
                npc_id=base.split("#", 1)[0], voice_type=companion.get("voice_type") or None,
                req_id=f"{request.get('request_id', 'request')}_companion",
            )
            if audio:
                item["audio_file"] = audio
                item["audio_duration"] = sentient_voice.get_audio_duration_seconds(audio)
        except Exception as exc:
            print(f"[AI VOICE WARNING] Companion voice: {exc}")
    return item


def process_request(api_key, model_name, payload):
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False)
    is_interactive = False
    is_vision_chat = False
    req_obj = None
    try:
        req_obj = json.loads(payload) if isinstance(payload, str) else payload
        cmd = req_obj.get("command") if isinstance(req_obj, dict) else None
        is_vision_chat = str(cmd or "").lower() in {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}
        is_interactive = cmd not in NON_INTERACTIVE_COMMANDS
    except Exception:
        is_interactive = False

    # game_ipc records the canonical contract immediately before invoking this
    # handler. Attach it to the request so environment tracking and prompt
    # construction consume the same normalized observation instead of a second
    # lossy parse of engine-specific fields.
    if isinstance(req_obj, dict):
        for key in ("request_id", "requestId", "event_id", "eventId", "id"):
            request_id = req_obj.get(key)
            if request_id:
                canonical_context = game_ipc.consume_canonical_context(str(request_id))
                if canonical_context:
                    req_obj = dict(req_obj)
                    req_obj["_canonical_context"] = canonical_context
                    payload = json.dumps(req_obj, ensure_ascii=False)
                break

    if is_vision_chat and isinstance(req_obj, dict):
        # Make the no-vision-during-chat rule explicit at the final handler
        # boundary as well as inside the canonical adapter.
        req_obj = dict(req_obj)
        for key in ("image", "images", "screenshot", "screenshots", "vision", "vision_frame"):
            req_obj.pop(key, None)
        payload = json.dumps(req_obj, ensure_ascii=False)

    interrupt = None
    if isinstance(req_obj, dict) and req_obj.get("command") in {"dialogue", "load_game", "quickload", "fork"}:
        interrupt = _dialogue_interrupts.begin(sanitize_world_id(req_obj.get("world_id", "default")))
    if is_vision_chat:
        _vision_gate.begin_chat()
    if is_interactive:
        begin_interactive_request()

    try:
        response = _process_request_impl(api_key, model_name, payload)
        _log_core_shadow(req_obj, response)
        return response
    except StreamStopped:
        return json.dumps({"done": True, "status": "skipped", "reason": "interrupted"})
    except Exception as e:
        print(f"[AI CORE ERROR] Exception in process_request: {e}")
        import traceback
        traceback.print_exc()
        return json.dumps({"reply": "*(An error occurred in the AI daemon. Please send daemon_debug.log to the developer for examination.)*"})
    finally:
        _dialogue_interrupts.finish(interrupt)
        if is_vision_chat:
            _vision_gate.end_chat()
        if is_interactive:
            end_interactive_request()

def _process_request_impl(api_key, model_name, payload):
    if model_name:  # the player-mind job runs later, off the request thread, with the same model
        _PLAYER_MIND_MODEL["api_key"], _PLAYER_MIND_MODEL["model"] = api_key, model_name
    request_data = extract_json_from_text(payload)
    if not isinstance(request_data, dict):
        preview = str(payload or "")[:500].replace("\n", "\\n")
        print("[AI CORE ERROR] Invalid JSON payload received.")
        print(f"[AI CORE ERROR] Raw payload preview: {preview}")
        return json.dumps({"reply": "*(Arcane static rings in your ears. The message was garbled.)*"})
        
    command = request_data.get("command")
    if command == "shutdown":
        print("[AI CORE HUB] Received remote shutdown request. Exiting...")
        global should_shutdown
        should_shutdown = True
        return json.dumps({"status": "shutdown_ok"})
        
    if command == "scene_lines":  # the game played (started) or dropped these scene lines (fire-and-forget)
        SCENE_LEDGER.report(played=request_data.get("played") or [], dropped=request_data.get("dropped") or [],
                            unheard=request_data.get("unheard") or [])
        return json.dumps({"status": "ok"})

    if command == "scene_cancelled":  # the game ended this scene request: stop writing it, record only what played
        SCENE_LEDGER.cancel(str(request_data.get("cancel_request_id") or ""))
        return json.dumps({"status": "ok"})

    if command == "player_pose":  # live map: where the player stands, once a second (fire-and-forget)
        try:
            _pose_root = os.path.dirname(get_world_dir(sanitize_world_id(request_data.get("world_id", "default"))))
            os.makedirs(_pose_root, exist_ok=True)
            _live_map_module().write_pose(Path(_pose_root) / ".live_pose.json", request_data.get("pose"), request_data.get("actors"))
            if isinstance(request_data.get("pose"), dict):
                _live_map().note_pose(request_data["pose"], _live_map_module().character_key(request_data.get("world_id")),
                                      Path(_pose_root) / ".map_seen.json")
        except Exception as pose_err:
            print(f"[AI CORE WARNING] Live map pose not stored: {pose_err}")
        return json.dumps({"status": "ok"})

    # Track Mojave vs Capital Wasteland (TTW) from the cell the plugin reports with every request.
    _pd = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
    _apply_live_place(request_data, _pd)
    game_lore.observe_cell(request_data.get("active_cell") or _pd.get("cell") or "")
    world_id = sanitize_world_id(request_data.get("world_id", "default"))
    parent_world_id = request_data.get("parent_world_id")
    ensure_world_state_inherited(world_id, parent_world_id)
    _npc_mind_world(command, world_id, parent_world_id, request_data)  # npc-engine: per-save NPC state
    custom_sys_prompt = request_data.get("system_prompt", "")
    
    if command == "ping" or command == "test":
        print("[AI CORE HUB] Received ping/test request from client successfully!")
        return json.dumps({"status": "ok", "reply": "Connection test successful! Backend is fully operational."})

    if command == "cancel_microphone_listen":
        try:
            sentient_voice.cancel_microphone_listen()
        except Exception:
            pass
        return json.dumps({"status": "cancelled"}, ensure_ascii=False)

    if command == "play_host_audio":
        audio_rel = str(request_data.get("audio_file") or "").strip()
        ok_play = sentient_voice.play_host_audio_async(audio_rel)
        return json.dumps({"status": "ok" if ok_play else "skipped"}, ensure_ascii=False)

    if command == "listen_for_speech":
        try:
            console.feed("Listening...", "quiet", log=True)
            # A plugin that asked for progress frames shows each step ("Hearing you", "Understanding what you
            # said"), so the player never wonders whether the mic caught them. Older plugins get no frames.
            audio_path = sentient_voice.listen_for_speech_auto_vad(
                str(request_data.get("request_id") or "vad"),
                max_wait_for_speech_seconds=float(request_data.get("timeout") or 12.0),
                on_speech_start=lambda: game_ipc.emit_stream_progress("hearing"),
            )
            if not audio_path:
                print("[AI VOICE] listen_for_speech: no_speech (no wav / timeout / cancelled)")
                return json.dumps({"status": "no_speech", "reason": "silence", "transcript": "", "audio_bytes": 0}, ensure_ascii=False)
            audio_bytes = 0
            try:
                audio_bytes = int(os.path.getsize(audio_path))
            except OSError:
                audio_bytes = -1
            game_ipc.emit_stream_progress("transcribing")
            transcript = sentient_voice.transcribe_audio(audio_path)
            print(f"[AI VOICE] listen_for_speech: audio_bytes={audio_bytes} transcript_len={len(transcript or '')}")
            if not str(transcript or "").strip():
                # Speech was heard but no words came out of it: the game says "Didn't catch that".
                return json.dumps({"status": "no_speech", "reason": "unclear", "transcript": "", "audio_bytes": audio_bytes}, ensure_ascii=False)
            p_name_sub = str(request_data.get("player_name") or "").strip()
            if not p_name_sub:
                p_name_sub = load_player_status_from_env_json(world_id)[0]
            if not p_name_sub or p_name_sub == "the player":
                p_name_sub = "Player"
            return json.dumps({
                "status": "ok",
                "transcript": transcript,
                "audio_bytes": audio_bytes,
                "audio_file": audio_path,
                "subtitle": {"speaker": p_name_sub, "text": transcript},
            }, ensure_ascii=False)
        except Exception as voice_error:
            err_str = str(voice_error)
            if "empty transcript" in err_str.lower():
                print(f"[AI VOICE] listen_for_speech: empty transcript ({err_str})")
                return json.dumps({"status": "no_speech", "reason": "unclear", "transcript": "", "audio_bytes": -1, "error": err_str}, ensure_ascii=False)
            print(f"[AI VOICE ERROR] Hands-free VAD listen failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": err_str,
                "reply": "Voice input unavailable.",
            }, ensure_ascii=False)

    if command == "record_microphone_start":
        try:
            recording_path = sentient_voice.start_microphone_recording(str(request_data.get("request_id") or "toggle"))
            console.feed("Listening...", "quiet", log=False)
            return json.dumps({"status": "recording", "audio_path": recording_path}, ensure_ascii=False)
        except Exception as voice_error:
            print(f"[AI VOICE ERROR] Toggle-to-talk start failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": str(voice_error),
                "reply": "Microphone unavailable; no fallback capture service is configured.",
            }, ensure_ascii=False)

    if command == "record_microphone_stop":
        try:
            audio_path = sentient_voice.stop_microphone_recording()
            transcript = sentient_voice.transcribe_audio(audio_path)
            p_name_sub = str(request_data.get("player_name") or "").strip()
            if not p_name_sub:
                p_name_sub = load_player_status_from_env_json(world_id)[0]
            if not p_name_sub or p_name_sub == "the player":
                p_name_sub = "Player"
            return json.dumps({
                "status": "ok",
                "transcript": transcript,
                "subtitle": {"speaker": p_name_sub, "text": transcript},
            }, ensure_ascii=False)
        except Exception as voice_error:
            print(f"[AI VOICE ERROR] Toggle-to-talk stop/transcription failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": str(voice_error),
                "reply": "Voice input unavailable; no fallback speech service is configured.",
            }, ensure_ascii=False)

    if command == "transcribe_audio":
        try:
            transcript = sentient_voice.transcribe_audio(str(request_data.get("audio_path") or ""))
            p_name_sub = str(request_data.get("player_name") or "").strip()
            if not p_name_sub:
                p_name_sub = load_player_status_from_env_json(world_id)[0]
            if not p_name_sub or p_name_sub == "the player":
                p_name_sub = "Player"
            return json.dumps({
                "status": "ok",
                "transcript": transcript,
                "subtitle": {"speaker": p_name_sub, "text": transcript},
            }, ensure_ascii=False)
        except Exception as voice_error:
            print(f"[AI VOICE ERROR] Toggle-to-talk transcription failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": str(voice_error),
                "reply": "Voice input unavailable; no fallback speech service is configured.",
            }, ensure_ascii=False)

    if command in {"background_vision", "vision_observation"}:
        context = request_data.get("_canonical_context") or {}
        if context.get("vision_blocked"):
            return json.dumps({
                "status": "paused",
                "reply": "Background vision paused while an active conversation is running.",
            }, ensure_ascii=False)
        observation_id = str(request_data.get("request_id") or request_data.get("event_id") or f"vision_{int(time.time() * 1000)}")
        observation = BackgroundVisionObservation(
            observation_id=observation_id,
            captured_at=str(request_data.get("captured_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
            cell=str(request_data.get("active_cell") or request_data.get("cell") or "unknown cell"),
            summary=str(request_data.get("summary") or request_data.get("description") or ""),
            entities=tuple(str(item) for item in (request_data.get("entities") or []) if str(item).strip()),
            confidence=float(request_data.get("confidence") or 0.0),
        )
        if not _vision_gate.complete_background_probe(observation):
            return json.dumps({"status": "paused", "reply": "Background vision is paused during dialogue."}, ensure_ascii=False)
        vision_path = os.path.join(get_world_dir(world_id), "background_vision.json")
        try:
            os.makedirs(os.path.dirname(vision_path), exist_ok=True)
            with open(vision_path, "w", encoding="utf-8") as vf:
                json.dump(observation.to_context(), vf, ensure_ascii=False, indent=2)
        except Exception as vision_error:
            return json.dumps({"status": "error", "error": str(vision_error)}, ensure_ascii=False)
        return json.dumps({"status": "ok", "vision": observation.to_context()}, ensure_ascii=False)
    
    if command in ["load_game", "quickload", "sync_environment"]:
        if command in ["load_game", "quickload"]:
            # Vision §10: invalidate stale conversation caches & discard abandoned background pregen jobs on load
            _conversations.clear()
            clear_lessons()
            with _ambient_bark_lock:
                _ambient_bark_last.clear()
            clear_recent_player_sightings(world_id)
            dm_director.reset_listen_scene_history(world_id)
            if parent_world_id:
                clear_recent_player_sightings(parent_world_id)
                dm_director.reset_listen_scene_history(parent_world_id)
            with PREGEN_LOCK:
                PENDING_PREGEN_QUEUE[:] = [c for c in PENDING_PREGEN_QUEUE if c.get("world_id") == world_id]
        check_and_import_game_database(world_id)
        check_and_import_custom_lore(world_id)
        update_environment_from_payload(world_id, request_data)
        game_memory.export_active_actor_names(world_id)
        _record_active_world_marker(world_id, parent_world_id)
        print(f"[AI CORE HUB] Activated active playing session '{world_id}' (Parent Save: '{parent_world_id}')")
        if command != "sync_environment":
            player = request_data.get("player_data") or {}
            where = f" in {player['cell']}" if player.get("cell") else ""
            console.feed(f"Game loaded: {player.get('name') or 'your character'}{where}.", log=False)
        return json.dumps({"status": "ok"})

    if command in ["save_game", "save_checkpoint", "quicksave"]:
        frozen_save_id  = world_id
        prev_session_id = sanitize_world_id(request_data.get("parent_world_id")) if request_data.get("parent_world_id") else None
        raw_new_sess    = request_data.get("new_session_id")
        new_session_id  = sanitize_world_id(raw_new_sess) if raw_new_sess else None
        # Update live session environment BEFORE freezing so the checkpoint captures up-to-the-second state
        if prev_session_id and prev_session_id != frozen_save_id:
            update_environment_from_payload(prev_session_id, request_data)
        handle_save_game(frozen_save_id, prev_session_id, new_session_id)
        if new_session_id and new_session_id != frozen_save_id:
            check_and_import_game_database(new_session_id)
            check_and_import_custom_lore(new_session_id)
            update_environment_from_payload(new_session_id, request_data)
            game_memory.export_active_actor_names(new_session_id)
            _record_active_world_marker(new_session_id, frozen_save_id)
        console.feed("Game saved; memories saved with it.", "quiet", log=False)
        return json.dumps({"status": "ok"})

    if command == "fork":
        old_world_id = sanitize_world_id(request_data.get("old_world_id", "default"))
        new_world_id = sanitize_world_id(request_data.get("new_world_id"))
        _conversations.clear()
        clear_lessons()
        with _ambient_bark_lock:
            _ambient_bark_last.clear()
        clear_recent_player_sightings(old_world_id)
        clear_recent_player_sightings(new_world_id)
        dm_director.reset_listen_scene_history(old_world_id)
        dm_director.reset_listen_scene_history(new_world_id)
        with PREGEN_LOCK:
            PENDING_PREGEN_QUEUE[:] = [c for c in PENDING_PREGEN_QUEUE if c.get("world_id") == new_world_id]
        fork_world_memories(old_world_id, new_world_id)
        game_memory.export_active_actor_names(new_world_id)
        _record_active_world_marker(new_world_id, old_world_id)
        return json.dumps({"status": "ok"})
        
    check_and_import_game_database(world_id)
    check_and_import_custom_lore(world_id)
    
    if command == "record_event":
        event_text = request_data.get("event")
        update_environment_from_payload(world_id, request_data)

        action_log = load_action_log(world_id)
        if event_text:
            action_log["short_term"].append(event_text)
            mind = _npc_mind.mind()
            if mind and isinstance(event_text, str) and (" was killed by " in event_text or " was arrested " in event_text):
                scene = _dialogue_observation(request_data)
                place = (scene.get("location") or {}).get("cell") or (scene.get("player") or {}).get("cell") or ""
                # Associate the public event with a living nearby witness reported by the engine.
                witnesses = [
                    row for row in scene.get("nearby_entities") or ()
                    if row.get("kind") == "npc" and row.get("alive") is not False
                    and fieldcraft.distance_to_player(row) <= 350 and row.get("name")
                    and (row.get("line_of_sight") or {}).get("visible") is not False
                    and row["name"].casefold() not in event_text.casefold()
                ]
                if place and witnesses:
                    witness = min(witnesses, key=fieldcraft.distance_to_player)
                    ref = fieldcraft.actor_ref(witness.get("source_payload") or {}) or witness.get("id")
                    _npc_mind.safe(mind.observe_social, fieldcraft.name_key(ref), witness["name"], place, (), [(event_text, place)])
            if isinstance(event_text, str) and event_text.startswith("Quest Journal Updated:"):
                journal_body = event_text[len("Quest Journal Updated:"):].strip()
                if journal_body:
                    if mind:
                        _npc_mind.safe(mind.journal_note, "Quest", "", request_data.get("active_cell") or "", journal_body)
                    quest_log = load_quest_log(world_id)
                    j_entry = f"Journal: {journal_body}"
                    if j_entry not in quest_log.get("short_term", []):
                        quest_log.setdefault("short_term", []).append(j_entry)
                        save_quest_log(world_id, quest_log)
                        print(f"[AI CORE JOURNAL] Recorded engine journal entry: {journal_body[:120]}")
            elif isinstance(event_text, str) and (" was killed by " in event_text or " drowned in " in event_text):
                dm_director.record_world_chronicle(world_id, event_text, scope="local")
                if " was killed by " in event_text:
                    dm_director.update_player_legend(world_id, deed=event_text)
        
        def _bg_event_compress():
            try:
                handle_action_compression(api_key, model_name, world_id, action_log, custom_sys_prompt)
                save_action_log(world_id, action_log)
            except Exception as e_act:
                print(f"[AI CORE ERROR] Background action compression error: {e_act}")
                
        bg_executor.submit(_bg_event_compress)
        return json.dumps({"status": "ok"})
        
    if command == "record_dialogue":
        npc_id = request_data.get("npc_id")
        npc_name = request_data.get("npc", "NPC")
        prompt_text = request_data.get("prompt")
        reply_text = request_data.get("reply")
        
        if not npc_id:
            print("[AI CORE ERROR] record_dialogue missing npc_id!")
            raise ValueError("npc_id is required for record_dialogue")
            
        try:
            update_environment_from_payload(world_id, request_data)
            cleaned_prompt = clean_dialogue_text(prompt_text, npc_name, world_id)
            cleaned_reply = clean_dialogue_text(reply_text, npc_name, world_id)
            
            npc_mem = load_memory(world_id, npc_id)
            if cleaned_prompt:
                npc_mem["short_term"].append({"role": "user", "text": cleaned_prompt})
            if cleaned_reply:
                npc_mem["short_term"].append({"role": "model", "text": cleaned_reply})
            handle_compression(api_key, model_name, world_id, npc_name, npc_mem, False)
            save_memory(world_id, npc_id, npc_mem)
            
            # Record this vanilla conversation in the global Action Log if not already present
            if cleaned_prompt and cleaned_reply:
                action_log = load_action_log(world_id)
                recent_entries = action_log.get("short_term", [])[-5:]
                if not any(cleaned_reply in existing_entry for existing_entry in recent_entries):
                    p_name, _, _, _, _ = load_player_status_from_env_json(world_id)
                    action_text = f"{p_name} spoke with {npc_name} about '{cleaned_prompt}', who responded: \"{cleaned_reply}\""
                    action_log["short_term"].append(action_text)
                    handle_action_compression(api_key, model_name, world_id, action_log, custom_sys_prompt)
                    save_action_log(world_id, action_log)
        except Exception as e:
            print(f"[AI CORE ERROR] Failed to record dialogue to SQLite/Log: {e}")
            import traceback
            traceback.print_exc()
            raise e
            
        return json.dumps({"status": "ok"})
        
    update_environment_from_payload(world_id, request_data)

    if command == "listen_to_conversation":
        return handle_listen_to_conversation(api_key, model_name, world_id, request_data)

    if command == "radiant_conversation":
        return handle_listen_to_conversation(api_key, model_name, world_id, request_data, is_radiant=True)

    if command == "ambient_bark":
        return handle_ambient_bark(api_key, model_name, world_id, request_data)

    if request_data.get("mode") in ["player_speak", "player_thoughts"] or command in ["player_speak", "player_thoughts"]:
        return handle_player_speak(api_key, model_name, world_id, request_data, custom_sys_prompt)
        
    prompt = request_data.get("prompt", "")
    raw_npc_name = request_data.get("npc", "Narrator")
    raw_npc_id = request_data.get("npc_id", "Narrator")
    entity_type = request_data.get("entity_type", "NPC")
    is_narrator = (raw_npc_id or "").strip().lower() == "narrator"

    target_data_init = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else {}
    target_instance_id = str(request_data.get("instance_id") or target_data_init.get("instance_id") or "").strip()
    # CREATURE_SPEECH: a creature that may not talk gets no AI reply.
    if not is_narrator and not gameplay.creature_can_talk(
        entity_type=entity_type, record_id=raw_npc_id, name=raw_npc_name,
        creature_type=str(target_data_init.get("creature_type") or ""),
    ):
        return json.dumps({"done": True, "status": "muted", "reply": "", "actions": []})
    if is_narrator:
        npc_id, npc_name = raw_npc_id, raw_npc_name
    else:
        npc_id, npc_name = _resolve_actor_identity(
            world_id,
            raw_npc_id,
            raw_npc_name,
            race=str(target_data_init.get("race") or ""),
            gender=str(target_data_init.get("gender") or ""),
            role=str(target_data_init.get("class") or entity_type or "citizen"),
            entity_type=entity_type,
            instance_id=target_instance_id,
        )
        # Direct 1-on-1 conversation counts as a recent player sighting in this cell
        if request_data.get("los_to_player") is not False and request_data.get("detected_player") is not False:
            p_data_sig = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
            sig_cell = str(request_data.get("active_cell") or p_data_sig.get("cell") or target_data_init.get("cell") or "").strip()
            record_player_sighting(
                world_id,
                npc_id,
                sig_cell,
                player_name=str(p_data_sig.get("name") or ""),
                player_race=str(p_data_sig.get("race") or ""),
                npc_name=npc_name,
            )
    
    npc_mem = load_memory(world_id, npc_id)
    narrator_mem = load_memory(world_id, "Narrator")
    action_log = load_action_log(world_id)
    quest_log = load_quest_log(world_id)
    player_text = None
    if not is_narrator:
        if prompt.startswith("Speak a short"):
            p_data_raw = request_data.get("player_data") or {}
            p_name = p_data_raw.get("name") or "You"
            p_race = p_data_raw.get("race") or "Caucasian"
            p_gender = p_data_raw.get("gender") or "Male"
            p_class = p_data_raw.get("class") or "Adventurer"
            active_cell = p_data_raw.get("cell") or request_data.get("active_cell") or game_lore.place()

            target_data_raw = request_data.get("target_data") or {}
            t_race = target_data_raw.get("race") or ""
            t_class = target_data_raw.get("class") or ""
            target_desc = f"{t_race} {t_class}".strip() or "local"

            # 1. Immediate visible surroundings (items, containers, doors, nearby actors)
            nearby_list = request_data.get("nearby_entities") or []
            surroundings_items = []
            for ent in nearby_list[:25]:
                ent_name = ent.get("name") or ent.get("id") or ""
                ent_type = ent.get("type") or ""
                ent_dist = ent.get("distance", 999)
                if not ent_name or ent_name.lower() in [p_name.lower(), npc_name.lower(), "player"]:
                    continue
                if any(k in ent_type for k in ["NPC", "Creature", "Container", "Door", "Item", "Weapon", "Armor", "Static"]):
                    surroundings_items.append(f"{ent_name} ({ent_type}, ~{ent_dist} units)")
            surroundings_str = "; ".join(surroundings_items[:8]) if surroundings_items else "Open, quiet surroundings"

            # 2. Extract recent conversation context between player and this NPC
            recent_turns = []
            for m in npc_mem.get("short_term", [])[-6:]:
                role = m.get("role", "")
                text = (m.get("text") or "").strip()
                if not text or text.startswith("Speak a short") or text.startswith("Deliver an in-character"):
                    continue
                text = re.sub(r'\[SYSTEM INSTRUCTION:[^\]]+\]', '', text).strip()
                speaker = p_name if role == "user" else npc_name
                recent_turns.append(f"{speaker}: \"{text}\"")
            dialogue_history_str = "\n".join(recent_turns) if recent_turns else "None (just initiated dialogue)."

            # 3. Last thing NPC said
            last_npc_said = None
            for m in reversed(npc_mem.get("short_term", [])):
                if m.get("role") == "model":
                    last_npc_said = (m.get("text") or "").strip()
                    break

            last_npc_cue = f'\n- {npc_name} just said to you: "{last_npc_said}". Respond naturally to this!' if last_npc_said else f"\n- Initiate the discussion with {npc_name} naturally based on your location and situation."

            player_gen_prompt = f"""You are {p_name} ({p_race} {p_gender} {p_class}), a survivor in the Mojave Wasteland of Fallout: New Vegas.
Current Location: {active_cell}
Speaking Directly To: {npc_name} ({target_desc})
Immediate Surroundings: {surroundings_str}

### Recent Conversation with {npc_name}:
{dialogue_history_str}
{last_npc_cue}

### DIRECTIVES:
- Speak 1 short, natural, in-character sentence directly to {npc_name}.
- React directly to what was just said or reference your immediate surroundings in {active_cell}.
- DO NOT repeat phrases, questions, or greetings you or {npc_name} already said earlier.
- DO NOT output internal thoughts, internal monologue, or thinking tags!
- DO NOT output quotes, asterisks, sound effects, or speaker labels. Output ONLY the raw spoken words."""

            # A real turn: an empty history makes the client ask the model to "Greet the player." (FO3 2026-12-07).
            player_spoken_reply = call_gemini_api(
                api_key, model_name, player_gen_prompt,
                [{"role": "user", "text": f"Write {p_name}'s line to {npc_name} now."}], max_tokens=75)
            player_spoken_reply = clean_player_speech_text(clean_utf8_to_ansi(player_spoken_reply))
            if not player_spoken_reply:
                player_spoken_reply = f"What do you make of this place, {npc_name}?"
            player_text = player_spoken_reply
            prompt = player_text

        effective_prompt = prompt
        prompt_lower = prompt.strip().lower()
        short_mem = npc_mem.get("short_term", [])
        
        p_name, _, _, _, _ = load_player_status_from_env_json(world_id)
        if "handed over " in prompt_lower:
            item_details = prompt.replace("The player handed over ", "").replace(" to you.", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player just handed over {item_details}. React naturally in character based on your personality and current disposition (at 50+ be warm and appreciative; otherwise guarded or casual)—acknowledge what was given organically without over-apologizing or fawning.]"
            action_log["short_term"].append(f"{p_name} handed over {item_details} to {npc_name}.")
            save_action_log(world_id, action_log)
        elif "refused to give" in prompt_lower or "refused the request" in prompt_lower:
            item_details = prompt.replace("The player refused to give you ", "").replace(".", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player just refused to give you {item_details}! Express disappointment, frustration, or sadness in alignment with your personality, reacting directly to their refusal in your spoken dialogue.]"
            action_log["short_term"].append(f"{p_name} refused to give {item_details} to {npc_name}.")
            save_action_log(world_id, action_log)
        elif "accepted " in prompt_lower:
            item_details = prompt.replace("The player accepted ", "").replace(" from you.", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player ALREADY accepted and received {item_details}! You MUST NOT append any '[GIVE_ITEM: ...]' tag again! Simply express pleasure, warmth, or satisfaction in spoken dialogue without attaching any item tags!]"
            action_log["short_term"].append(f"{npc_name} gave {item_details} to {p_name}.")
            save_action_log(world_id, action_log)
        elif "declined " in prompt_lower:
            item_details = prompt.replace("The player declined ", "").replace(" offered by you.", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player just declined {item_details}! Express surprise, polite acceptance, or mild disappointment in your spoken dialogue without attaching any item tags.]"
            action_log["short_term"].append(f"{p_name} declined {item_details} offered by {npc_name}.")
            save_action_log(world_id, action_log)
        elif prompt_lower in ["greet the player.", "greet the player"]:
            def is_valid_player_chat(m):
                if m.get("role") != "user":
                    return False
                t = (m.get("text") or "").strip()
                t_lower = t.lower()
                if not t:
                    return False
                if t_lower in ["voice", "greeting", "dialogue", "greet the player.", "greet the player"]:
                    return False
                if t.startswith("[Overheard") or t.startswith("Overheard"):
                    return False
                if t.startswith("Speak a short") or t.startswith("Describe what you observe"):
                    return False
                return True

            real_user_msgs = [m for m in short_mem if is_valid_player_chat(m)]
            if len(real_user_msgs) > 0:
                last_user_msg = real_user_msgs[-1].get("text", "").lower()
                if any(w in last_user_msg for w in ["goodbye", "farewell", "bye", "see you", "leaving"]):
                    effective_prompt = "The player previously said goodbye and has now returned shortly after to speak with you again. Deliver a natural re-engagement greeting acknowledging seeing them again so soon (e.g. 'Back so soon?', 'Did you forget to ask me something, sera?', 'Ah, you're back—what else is on your mind?'). Do NOT give a cold, first-time stranger intro!"
                else:
                    effective_prompt = "The player briefly stepped away or closed the dialogue window while you were speaking, and has now returned to talk with you again. Acknowledge their return naturally or ask what they need."
            else:
                eavesdrop_msgs = [m for m in short_mem if "overheard discussion" in str(m.get("text", "")).lower()]
                if eavesdrop_msgs:
                    effective_prompt = "The player has approached you directly right after you finished speaking with others nearby. Greet them naturally, transitioning smoothly from your previous conversation (e.g. 'Now then, sera, what can I do for you?', or 'Forgive me, I was just finishing up a word—what's on your mind?')."
                else:
                    effective_prompt = "Deliver an in-character initial greeting to the player character who has approached you. Introduce yourself or greet them naturally based on your disposition, race, faction, and location. Do NOT act like you already had an ongoing conversation with them."
        npc_mem["short_term"].append({"role": "user", "text": effective_prompt})
        handle_compression(api_key, model_name, world_id, npc_name, npc_mem, False)
    
    pers_summary, pers_goals = get_or_create_personality(api_key, model_name, world_id, npc_id, npc_name, entity_type)
    configs = prompt_generator.load_customization_files()
    knowledge_lines = _turn_knowledge_lines(world_id, prompt, narrator_mem, npc_mem, npc_id)

    # Detect repeating anchor words across recent turns to debounce loops (E7)
    forbidden_words = []
    if npc_mem.get("short_term"):
        recent_text = " ".join([m.get("text", "").lower() for m in npc_mem["short_term"][-4:] if isinstance(m, dict)])
        candidate_words = ["mud", "boots", "damp", "swamp", "linens", "mildew", "shoes", "ruined", "sewer", "socks", "wet", "rain"]
        for cw in candidate_words:
            if recent_text.count(cw) >= 2:
                forbidden_words.append(cw)

    if is_narrator:
        dm_state = load_dm_state(world_id)
        try:
            player_status = load_player_status_from_env_json(world_id)
        except Exception:
            player_status = ("the player", "wanderer", "survivor", "none", "none")
        dm_prompt, dm_title = prompt_generator.get_dynamic_dm_prompt(world_id, dm_state, player_status, configs)
        sys_prompt_lines = [dialogue_context.build_scene_description_prompt(
            dm_prompt=dm_prompt,
            custom_sys_prompt=custom_sys_prompt,
            env_context=format_environment_context(world_id),
            action_log=action_log,
            quest_log=quest_log,
            configs=configs,
        )] + knowledge_lines
        final_sys_prompt = "\n".join(sys_prompt_lines)
        narrator_mem["short_term"].append({"role": "user", "text": prompt + "\nDo NOT repeat previous scene descriptions. Focus on new ambient sights, sounds, wildlife, or subtle NPC movements."})
        prompt_generator.write_prompt_logic_info(world_id, final_sys_prompt, narrator_mem["short_term"], prompt)
        
        reply = call_gemini_api(api_key, model_name, final_sys_prompt, narrator_mem["short_term"])
        reply = clean_utf8_to_ansi(reply)
        
        if not reply:
            reply = "*(Dust drifts across the road in silence.)*"
            
        clean_reply = reply.strip()
        console.feed(f"Scene: {clean_reply}")
        narrator_mem["short_term"].append({"role": "model", "text": clean_reply})
        handle_compression(api_key, model_name, world_id, "Narrator", narrator_mem, True)
        save_memory(world_id, "Narrator", narrator_mem)
        
        try:
            quest_log = load_quest_log(world_id)
            quest_log["short_term"].append(f"Journal: Scene Description: {clean_reply}")
            compress_quest_log(api_key, model_name, world_id, quest_log)
            save_quest_log(world_id, quest_log)
            print(f"[AI CORE JOURNAL] Logged manual scene description to Quest Journal: {clean_reply}")
        except Exception as ex:
            print(f"[AI CORE ERROR] Failed to log manual scene description to Quest Journal: {ex}")
            
        return json.dumps({
            "done": True,
            "reply": clean_reply,
            "display_name": "Scene",
            "subtitle": {"speaker": "Scene", "text": clean_reply},
        })
    else:
        # A conversation keeps one fixed system prompt, so each request extends the previous
        # one and a local model server reuses its cache (sentient_core.conversation). What
        # changes during it travels in the turn message (sentient_core.dialogue_context).
        history = npc_mem.get("short_term") or [{"role": "user", "text": prompt}]
        latest = history[-1]
        latest_text = latest.get("text", "") if isinstance(latest, dict) else str(latest)
        speaker = dialogue_context.Speaker(
            npc_id=str(npc_id),
            name=npc_name,
            is_creature=str(entity_type).strip().lower() == "creature",
            personality=(pers_summary or "", pers_goals or ""),
            canon=prompt_generator.get_canonical_npc_lore(str(raw_npc_id or "").split("#", 1)[0], raw_npc_name),
        )
        _system_turn_prefixes = (
            "deliver an in-character initial greeting",
            "the player previously said goodbye",
            "the player briefly stepped away",
            "the player has approached you directly right after",
        )
        recent_spoken = tuple(
            str(m.get("text", ""))
            for m in history[-5:-1]
            if isinstance(m, dict)
            and not str(m.get("text", "")).strip().lower().startswith(_system_turn_prefixes)
        )

        def _repeat_key(value):
            """Normalize enough to catch a replay without rejecting natural overlap."""
            return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()

        def _repeats_recent(value):
            current = _repeat_key(value)
            if len(current) < 40:
                return False
            return any(
                current == previous
                or (len(previous) >= 40 and (current in previous or previous in current))
                for previous in (_repeat_key(item) for item in recent_spoken)
                if previous
            )

        _npc_mind_bind(api_key, model_name)  # npc-engine
        turn = dialogue_context.Turn(
            text=prompt,
            greeting=prompt.strip().lower() in ("greet the player.", "greet the player"),
            recent=recent_spoken,
        )
        observation = _dialogue_observation(request_data)
        session_key = (world_id, str(npc_id))
        session_signature = conversation_signature(npc_id, request_data)
        session = _conversations.resume(session_key, session_signature, fingerprint(history[:-1]))
        new_conversation = session is None
        if new_conversation:
            dm_notes_block = dm_director.build_dm_direction(
                world_id,
                str(npc_id),
                speaker.name,
                observation,
                is_creature=speaker.is_creature,
            )
            context = dialogue_context.start_context(
                speaker,
                observation,
                npc_mem,
                action_log,
                quest_log,
                configs,
                turn,
                custom_sys_prompt,
                dm_direction=dm_notes_block,
            )
            session = _conversations.start(
                session_key, session_signature, context.system_prompt, knowledge_lines, context=context
            )
            earlier, updates, lookups = dialogue_context.conversation_messages(history[:-1]), [], knowledge_lines
        else:
            earlier = session.messages
            updates = dialogue_context.continue_context(
                session.context, speaker, observation, npc_mem, action_log, configs, turn
            )
            lookups = _conversations.take_new_knowledge(session, knowledge_lines)
        final_sys_prompt = session.system_prompt
        lesson_note = ""
        if command == "dialogue" and not turn.greeting and not speaker.is_creature:
            teacher = observation.get("target") or {}
            canon = speaker.canon or {}
            role = " ".join(str(value or "") for value in (
                speaker.name, teacher.get("class"), canon.get("class"), canon.get("occupation"), canon.get("services"),
            ))
            lesson_note = lesson_turn(
                (str(world_id), str(npc_id)), turn.text, role,
                available=not bool(request_data.get("in_combat") or target_data_init.get("in_combat")
                                   or target_data_init.get("hostile")),
            )
        stop = _dialogue_interrupts.stopped
        feature_notes, feature_cue, invited, journal_place, truce_action = [], "", None, "", None
        if command == "dialogue" and not speaker.is_creature and not turn.greeting:
            feature_notes, feature_cue, invited, journal_place, truce_action = _feature_turn(
                request_data, observation, npc_id, speaker, npc_mem, turn.text,
            )
        guided_turn = bool(lesson_note or feature_cue)
        turn_notes = updates + lookups + feature_notes + ([lesson_note] if lesson_note else [])
        turn_text = compose_turn_message(latest_text, turn_notes, forbidden_words)
        request_history = earlier + [{"role": "user", "text": turn_text}]
        print(
            f"[SENTIENT CONTEXT] npc={npc_id} conversation={'new' if new_conversation else 'continued'} "
            f"groups={','.join(sorted(session.context.groups)) or 'none'} "
            f"system_chars={len(final_sys_prompt)} turn_chars={len(turn_text)}"
        )
        prompt_generator.write_prompt_logic_info(world_id, final_sys_prompt, request_history, prompt)

        _feed_player_turn(request_data, prompt, speaker.name, turn.greeting)
        reply_started = time.perf_counter()

        voice_is_enabled = sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request_data.get("voice_enabled", True)
        target_data_stream = request_data.get("target_data") or {}
        if not isinstance(target_data_stream, dict) or not target_data_stream.get("race"):
            env_target = load_target_stats_from_env(world_id, npc_id) or {}
            if isinstance(env_target, dict):
                merged_td = dict(env_target)
                if isinstance(target_data_stream, dict):
                    merged_td.update({k: v for k, v in target_data_stream.items() if v})
                target_data_stream = merged_td
            else:
                target_data_stream = {}
        canon_info = speaker.canon if isinstance(getattr(speaker, "canon", None), dict) else {}
        stream_creature_type = str(target_data_stream.get("creature_type") or "").strip()
        stream_race = _infer_actor_race(
            raw_npc_id,
            raw_npc_name,
            target_data_stream.get("race") or canon_info.get("race") or "",
            entity_type,
            creature_type=stream_creature_type,
        )
        stream_gender = (
            "creature"
            if speaker.is_creature
            else (target_data_stream.get("gender") or canon_info.get("gender") or "m")
        )
        stream_creature_key = str(raw_npc_id or npc_id).split("#", 1)[0] if speaker.is_creature else None
        stream_voice_type = str(target_data_stream.get("voice_type") or "").strip() or None
        stream_npc_id = str(npc_id or "").split("#", 1)[0] or None
        stream_req_id = str(request_data.get("request_id", ""))
        streamed_sentences = []
        repeat_streamed = [False]

        def _on_dialogue_sentence(raw_sentence: str) -> None:
            if stop():
                return
            clean_s = clean_dialogue_text(raw_sentence, speaker.name, world_id)
            if not clean_s:
                return
            clean_s = _npc_mind_review(speaker, clean_s, prompt)  # npc-engine: second pass on each sentence
            if not clean_s:
                return
            if _repeats_recent(clean_s):
                repeat_streamed[0] = True
                print(f"[AI CORE REPEAT GUARD] Suppressed streamed replay for '{speaker.name}': {clean_s}")
                return
            idx = len(streamed_sentences)
            audio_file = None
            audio_duration = None
            if voice_is_enabled:
                try:
                    if idx == 0:  # HUD: "Voicing <name>..." while the first clip is made
                        game_ipc.emit_stream_progress("voicing", speaker.name)
                    audio_file = sentient_voice.generate_npc_speech(
                        clean_s,
                        npc_name=speaker.name,
                        race=stream_race,
                        gender=stream_gender,
                        creature_key=stream_creature_key,
                        creature_type=stream_creature_type or None,
                        voice_type=stream_voice_type,
                        npc_id=stream_npc_id,
                        req_id=f"{stream_req_id}_s{idx}",
                    )
                    if audio_file:
                        dur = sentient_voice.get_audio_duration_seconds(audio_file)
                        if dur and dur > 0:
                            audio_duration = dur
                except Exception as v_err:
                    print(f"[AI VOICE WARNING] Streamed sentence {idx} TTS failed for '{speaker.name}': {v_err}")
            item = {"index": idx, "speaker": speaker.name, "text": clean_s}
            _notice = sentient_voice.pop_voice_notice() if hasattr(sentient_voice, "pop_voice_notice") else ""
            if _notice:
                item["notice"] = _notice
            if audio_file:
                item["audio_file"] = audio_file
            if audio_duration:
                item["audio_duration"] = audio_duration
            streamed_sentences.append(item)
            game_ipc.emit_stream_sentence(idx, speaker.name, clean_s, audio_file, audio_duration)

        on_sentence_cb = _on_dialogue_sentence if not guided_turn and LLM_CONFIG.get("provider") == "local" else None
        reply = call_gemini_api(
            api_key,
            model_name,
            final_sys_prompt,
            request_history,
            max_tokens=350,
            on_sentence=on_sentence_cb,
            should_stop=stop,
        )
        if stop():
            raise StreamStopped()
        reply = clean_utf8_to_ansi(reply)
        reply = _npc_mind_finish(speaker, reply, streamed_sentences if on_sentence_cb else None, prompt)  # npc-engine

        if repeat_streamed[0] or _repeats_recent(reply):
            print(f"[AI CORE REPEAT GUARD] Retrying repeated reply for '{speaker.name}'")
            streamed_sentences.clear()
            retry_history = request_history + [{
                "role": "user",
                "text": (
                    "RESPONSE QUALITY CHECK: your draft repeated a line this character already said. "
                    "Answer the player's newest message with a fresh, in-character response. "
                    "Do not reuse or closely paraphrase any recent line."
                ),
            }]
            reply = call_gemini_api(
                api_key,
                model_name,
                final_sys_prompt,
                retry_history,
                max_tokens=350,
                on_sentence=None,
                should_stop=stop,
            )
            if stop():
                raise StreamStopped()
            reply = clean_utf8_to_ansi(reply)
            if _repeats_recent(reply):
                reply = _npc_mind_deflect(speaker)  # npc-engine: an in-character deflection, not silence
        
        lua_cmds = []
        requested_items = []
        offered_items = []
        if not reply:
            provider_name = LLM_CONFIG.get("provider", "local")
            if provider_name == "local":
                unavail_msg = "AI provider unavailable (start local model server on 127.0.0.1:1234). Your game state and memory remain safe."
            else:
                unavail_msg = "AI provider unavailable. Your game state and memory remain safe."
            console.feed(f"{unavail_msg} ({time.perf_counter() - reply_started:.1f} s)", "warn")
            return json.dumps({
                "done": True,
                "status": "provider_unavailable",
                "reply": unavail_msg,
                "display_name": "Sentient New Vegas",
                "subtitle": {"speaker": "Sentient New Vegas", "text": unavail_msg},
                "commands": [],
                "actions": [],
            })
        else:
            reply, lua_cmds, requested_items, offered_items = process_npc_action_tags(reply, npc_name)
            if guided_turn:
                lua_cmds, requested_items, offered_items = [], [], []
            # Drop service actions this game or this speaker cannot honestly perform (Morrowind parity).
            from sentient_core.actions import validate_engine_actions as _validate_engine_actions
            _speaker_info = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else None
            lua_cmds, _dropped_actions = _validate_engine_actions(lua_cmds, _speaker_info, str(request_data.get("active_cell") or ""))
            for _why in _dropped_actions:
                print(f"[AI CORE ACTION] Dropped for {npc_name}: {_why}")
            reply = re.sub(r'\[\s*(?:GIVE|REQUEST)_ITEM\s*:\s*[^\]]+\]', '', reply, flags=re.IGNORECASE).strip()
            reply = clean_dialogue_text(reply, npc_name, world_id)

        # Heuristic Intent Fallback for Gold & Item Transactions
        # If the NPC and player discuss handing over gold or an item, but the model omitted the bracketed tag:
        p_lower = str(prompt).lower().strip()
        r_lower = str(reply).lower().strip()

        # Ignore completion notices from the engine so they don't trigger continuous transaction demands!
        is_trans_notice = any(p_lower.startswith(p) for p in [
            "the player handed over", "the player refused", "the player accepted",
            "the player declined", "the player gave", "accepted ", "refused to give", "declined "
        ])

        if not guided_turn and not requested_items and not offered_items and not is_narrator and not is_trans_notice:
            WORD_TO_NUM = {
                "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
                "twenty-five": 25, "thirty": 30, "forty": 40, "fifty": 50,
                "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
                "few": 15, "couple": 2, "some": 10, "handful": 25
            }

            def _extract_count(txt, default_val=10):
                m = re.search(r'\b(\d+)\b', txt)
                if m:
                    try:
                        v = int(m.group(1))
                        if v > 0:
                            return v
                    except (ValueError, TypeError):
                        pass
                for word, num in WORD_TO_NUM.items():
                    if re.search(r'\b' + re.escape(word) + r'\b', txt):
                        return num
                return default_val

            # 1. Currency & item terms & phrases
            _CAPS_IDS = {"caps001", "gold_001", "0000000f", "0x0000000f"}

            def _inv_id(it):
                return str(it.get("id") or it.get("recordId") or it.get("formId") or "").strip()

            def _inv_qty(it):
                raw_q = it.get("count") if it.get("count") is not None else it.get("quantity")
                try:
                    return int(raw_q or 0)
                except (ValueError, TypeError):
                    return 0

            def _has_word(txt, term):
                return bool(term and re.search(r"\b" + re.escape(term) + r"\b", txt))

            gold_terms = ["gold", "cap", "caps", "bottle cap", "bottle caps", "coin", "coins", "money", "cash", "pouch", "bribe", "payment"]
            player_offer_verbs = ["take", "give", "here", "heres", "here's", "hold", "holding", "ghold", "gholding", "hand", "handing", "pay", "paying", "offer", "offering", "for you"]
            npc_demand_terms = ["hand those", "hand them", "hand over", "let me see", "let's see", "drop those", "drop them", "into my hand", "into my palm", "in my hand", "in my palm", "give me", "bring them", "bring me", "pay me", "pay up", "see those caps", "see that gold", "your caps", "those bottle caps", "that gold", "hand it over", "costs", "price is", "pay for"]
            npc_offer_terms = ["take these few", "take these caps", "take this gold", "take these bottle caps", "take these coins", "take this as", "here are some caps", "here is some gold", "a token of my", "token of my gratitude", "token of my immense gratitude", "accept this gift", "accept these caps", "accept this token", "for your trouble", "for your help", "reward for", "take this reward", "take this for your"]

            player_inv = request_data.get("player_data", {}).get("inventory", [])
            player_gold_count = 0
            for it in player_inv:
                if _inv_id(it).lower() in _CAPS_IDS or str(it.get("name", "")).strip().lower() in ("bottle caps", "caps", "gold"):
                    player_gold_count = _inv_qty(it)
                    break

            target_inv = request_data.get("target_data", {}).get("inventory", [])
            target_gold_count = 0
            for it in target_inv:
                if _inv_id(it).lower() in _CAPS_IDS or str(it.get("name", "")).strip().lower() in ("bottle caps", "caps", "gold"):
                    target_gold_count = _inv_qty(it)
                    break

            # A. NPC offers caps to player (e.g. Moira rewarding caps, thanking player)
            npc_offering_gold = any(term in r_lower for term in npc_offer_terms) or (
                any(_has_word(r_lower, t) for t in gold_terms)
                and any(w in r_lower for w in ["token", "gratitude", "reward", "lifesaver", "here, take", "please, take", "take these", "accept this"])
            )
            if npc_offering_gold:
                parsed_c = _extract_count(r_lower, default_val=20)
                if target_gold_count > 0:
                    parsed_c = min(parsed_c, target_gold_count)
                offered_items = [{"id": "Caps001", "name": "Bottle Caps", "count": max(1, parsed_c)}]
                print(f"[AI CORE HEURISTIC] Detected NPC caps offer/reward intent (count={parsed_c}): auto-attaching [GIVE_ITEM: Caps001, {parsed_c}]")

            # B. NPC offers specific items from target inventory to player
            if not offered_items and target_inv:
                _npc_offer_phrases = ("here, take", "here is", "here's", "here are", "take this", "take these", "for you")
                _npc_offer_words = ("take", "accept", "reward", "gift", "keep")
                has_offer_intent = any(p in r_lower for p in _npc_offer_phrases) or any(_has_word(r_lower, w) for w in _npc_offer_words)
                if has_offer_intent:
                    for it in target_inv:
                        raw_id = _inv_id(it)
                        it_id = raw_id.lower()
                        it_name = str(it.get("name", "")).strip().lower()
                        if not raw_id or it_id in _CAPS_IDS or it_name in ("bottle caps", "caps", "gold") or is_protected_quest_item(it_id):
                            continue
                        name_match = len(it_name) >= 3 and _has_word(r_lower, it_name)
                        id_match = len(it_id) >= 4 and _has_word(r_lower, it_id)
                        if name_match or id_match:
                            print(f"[AI CORE HEURISTIC] Detected NPC item offer for '{it_name or raw_id}': auto-attaching [GIVE_ITEM: {raw_id}, 1]")
                            offered_items = [{"id": raw_id, "name": it.get("name") or raw_id, "count": 1}]
                            break

            # C. Player offers caps to NPC OR NPC demands caps from player
            if not offered_items:
                is_future_conditional = bool(
                    re.search(r"\b(?:if|when|once|later|tomorrow|hour|i'll|i will|would)\b", p_lower)
                )
                player_offered_gold = (not is_future_conditional) and (
                    (any(_has_word(p_lower, t) for t in gold_terms) and any(_has_word(p_lower, v) for v in player_offer_verbs))
                    or any(phrase in p_lower for phrase in ["here you go", "take them", "take it", "take these", "hold them", "holding them", "gholding them"])
                )

                npc_wants_gold = any(term in r_lower for term in npc_demand_terms) or (
                    any(_has_word(r_lower, t) for t in ["gold", "cap", "caps", "bottle cap", "bottle caps", "coin", "coins"]) and any(_has_word(r_lower, w) for w in ["hand", "give", "see", "bring", "drop", "palm", "purse", "cost", "fee"])
                )

                if (player_offered_gold or npc_wants_gold) and player_gold_count > 0:
                    count = _extract_count(p_lower, default_val=0)
                    if count == 0:
                        count = _extract_count(r_lower, default_val=10)
                    count = max(1, min(count, player_gold_count))
                    print(f"[AI CORE HEURISTIC] Detected caps request/transfer intent (count={count}): auto-attaching [REQUEST_ITEM: Caps001, {count}]")
                    requested_items = [{"id": "Caps001", "name": "Bottle Caps", "count": count}]

            # D. Item transfer heuristic for items currently in player inventory
            if not requested_items and not offered_items and player_inv:
                _player_offer = any(_has_word(p_lower, v) for v in player_offer_verbs)
                _npc_req = any(p in r_lower for p in ("let me see", "give me")) or any(_has_word(r_lower, w) for w in ("hand", "give", "bring", "drop"))
                for it in player_inv:
                    raw_id = _inv_id(it)
                    it_id = raw_id.lower()
                    it_name = str(it.get("name", "")).strip().lower()
                    if not raw_id or it_id in _CAPS_IDS or it_name in ("bottle caps", "caps", "gold") or is_protected_quest_item(it_id):
                        continue
                    p_match_item = (len(it_name) >= 3 and _has_word(p_lower, it_name)) or (len(it_id) >= 4 and _has_word(p_lower, it_id))
                    r_match_item = len(it_name) >= 3 and _has_word(r_lower, it_name)
                    if p_match_item and _player_offer:
                        print(f"[AI CORE HEURISTIC] Detected player item offer for '{it_name or raw_id}': auto-attaching [REQUEST_ITEM: {raw_id}, 1]")
                        requested_items = [{"id": raw_id, "name": it.get("name") or raw_id, "count": 1}]
                        break
                    elif r_match_item and _npc_req:
                        print(f"[AI CORE HEURISTIC] Detected NPC item request for '{it_name or raw_id}': auto-attaching [REQUEST_ITEM: {raw_id}, 1]")
                        requested_items = [{"id": raw_id, "name": it.get("name") or raw_id, "count": 1}]
                        break

        # Enrich requested and offered items with clean, human-readable display names
        if requested_items:
            for it in requested_items:
                if "name" not in it or not it["name"] or it["name"] == it.get("id"):
                    it["name"] = resolve_item_name(world_id, it.get("id", ""))
        if offered_items:
            for it in offered_items:
                if "name" not in it or not it["name"] or it["name"] == it.get("id"):
                    it["name"] = resolve_item_name(world_id, it.get("id", ""))
            
        console.feed(f"{speaker.name}: {reply}  ({time.perf_counter() - reply_started:.1f} s)", "npc")
        for verb, items in (("asks for", requested_items), ("offers", offered_items)):
            if items:
                listed = ", ".join(f"{it.get('name') or it.get('id')} x{it.get('count', 1)}" for it in items)
                console.feed(f"{speaker.name} {verb} {listed}.", "quiet")

        companion_line = (
            _companion_comment(api_key, model_name, world_id, request_data, invited, speaker, prompt, reply, stop)
            if invited else None
        )
        if stop():
            raise StreamStopped()
        npc_mem["short_term"].append({"role": "model", "text": reply})
        save_memory(world_id, npc_id, npc_mem)
        _conversations.finish_turn(
            session_key, session, request_history, reply,
            fingerprint(load_memory(world_id, npc_id).get("short_term", [])),
        )
        
        display_name = speaker.name
        if truce_action:
            lua_cmds.append(truce_action)
        engine_actions = [cmd for cmd in lua_cmds if isinstance(cmd, dict) and cmd.get("action")]
        active_cell_live = (
            (request_data.get("player_data") or {}).get("cell")
            or request_data.get("active_cell")
            or ""
        )
        p_name_live = (request_data.get("player_data") or {}).get("name") or load_player_status_from_env_json(world_id)[0]
        # Deterministically record unforgettable permanent memories immediately (0 extra GPU tokens)
        perm_added = False
        mind = _npc_mind.mind()
        for fact in dm_director.extract_permanent_memories(
            player_name=p_name_live,
            npc_name=display_name,
            prompt_text=prompt,
            engine_actions=engine_actions,
            active_cell=active_cell_live,
        ):
            if dm_director.append_permanent_memory(npc_mem, fact):
                perm_added = True
                if mind:
                    _npc_mind.safe(mind.journal_note, "Conversation", display_name, active_cell_live, fact)
        if mind and lesson_note.startswith("The player's answer was"):
            _npc_mind.safe(mind.journal_note, "Lesson", display_name, journal_place, "Practiced a local trade with " + display_name + ".")
        if perm_added:
            save_memory(world_id, npc_id, npc_mem)

        for act_obj in engine_actions:
            act_kind = str(act_obj.get("action") or "").lower()
            if act_kind == "organic_quest":
                q_title = act_obj.get("title") or "Local Task"
                q_obj = act_obj.get("objective") or ("Speak with " + display_name)
                try:
                    persist_organic_quest_seed(
                        world_id,
                        {
                            "title": q_title,
                            "description": q_obj,
                            "giver_npc_id": str(npc_id),
                            "status": "offered",
                            "location": active_cell_live,
                            "stakes": q_obj,
                        },
                    )
                    from sentient_core.web_panel import ControlPanelBackend
                    ControlPanelBackend(os.getcwd()).create_organic_quest(
                        world_id,
                        {
                            "title": q_title,
                            "giver_entity_id": str(npc_id),
                            "objectives": [q_obj],
                            "location": active_cell_live,
                        },
                    )
                    dm_director.record_world_chronicle(world_id, f"{display_name} tasked {p_name_live} with '{q_title}'.", scope="local")
                except Exception as q_err:
                    print(f"[AI CORE QUEST WARNING] Could not persist organic quest: {q_err}")
            elif act_kind == "complete_quest":
                q_title = str(act_obj.get("title") or "").strip()
                if q_title:
                    dm_director.complete_organic_quest(world_id, q_title, completed_by=p_name_live)
                    ql_cur = load_quest_log(world_id)
                    j_done = f"Journal: Completed '{q_title}' for {display_name}."
                    if j_done not in ql_cur.get("short_term", []):
                        ql_cur.setdefault("short_term", []).append(j_done)
                        save_quest_log(world_id, ql_cur)
            elif act_kind == "crime":
                dm_director.record_world_chronicle(world_id, f"{display_name} reported {p_name_live} for a crime in {active_cell_live or 'town'}.", scope="local")
                dm_director.update_player_legend(world_id, deed=f"Reported for crime by {display_name}")
            elif act_kind == "ai_combat":
                dm_director.record_world_chronicle(world_id, f"{display_name} attacked {p_name_live} in {active_cell_live or 'town'}.", scope="local")
            elif act_kind == "faction_join":
                fac_id = str(act_obj.get("faction_id") or "").strip()
                if fac_id:
                    dm_director.record_world_chronicle(world_id, f"{p_name_live} joined {fac_id} through {display_name}.", scope="regional")
                    dm_director.update_player_legend(world_id, deed=f"Inducted into {fac_id}")
            elif act_kind == "faction_promote":
                fac_id = str(act_obj.get("faction_id") or "").strip()
                if fac_id:
                    dm_director.record_world_chronicle(world_id, f"{p_name_live} was promoted in {fac_id} by {display_name}.", scope="regional")
                    dm_director.update_player_legend(world_id, deed=f"Promoted in {fac_id}")

        res_dict = {
            "done": True,
            "reply": reply,
            "display_name": display_name,
            "subtitle": {"speaker": display_name, "text": reply},
            "commands": lua_cmds,
            "actions": engine_actions,
        }
        if streamed_sentences:
            res_dict["sentences"] = streamed_sentences
        if player_text:
            res_dict["player_text"] = player_text
        if requested_items:
            res_dict["requested_items"] = requested_items
            res_dict["requested_item"] = requested_items[0]
        if offered_items:
            res_dict["offered_items"] = offered_items

        # Voice Synthesis Hook (NPC and Player)
        voice_is_enabled = sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request_data.get("voice_enabled", True)
        p_clean = prompt.strip().lower()
        is_system_prompt = (
            is_narrator or
            p_clean == "" or
            p_clean in ["voice", "greeting", "dialogue", "greet the player.", "greet the player"] or
            p_clean.startswith("[") or
            p_clean.startswith("the player ") or
            p_clean.startswith("the player") or
            p_clean.startswith("player ") or
            p_clean.startswith("greet the player") or
            p_clean.startswith("describe what you observe") or
            p_clean.startswith("speak a short") or
            p_clean.startswith("deliver an in-character") or
            p_clean.startswith("witnessed ") or
            p_clean.startswith("overheard ")
        )
        is_player_spoken = not is_system_prompt

        if voice_is_enabled:
            # 1. Player Spoken Dialogue Voiceover (only for player_speak/auto-speak mode; not mic turns)
            try:
                is_player_speak_mode = str(request_data.get("mode") or "").strip().lower() == "player_speak"
                if is_player_spoken and is_player_speak_mode:
                    p_name, p_race, p_gender, _, _ = load_player_status_from_env_json(world_id)
                    clean_player_prompt = clean_dialogue_text(prompt, npc_name, world_id)
                    req_id_str = str(request_data.get("request_id", "req"))
                    p_audio_vfs = sentient_voice.generate_player_speech(clean_player_prompt, p_name, p_race, p_gender, f"p_{req_id_str}")
                    if p_audio_vfs:
                        res_dict["player_audio_file"] = p_audio_vfs
                        p_dur = sentient_voice.get_audio_duration_seconds(p_audio_vfs)
                        if p_dur and p_dur > 0:
                            res_dict["player_audio_duration"] = p_dur
                        print(f"[AI VOICE SUCCESS] Synthesized player 1-on-1 speech for '{p_name}' ({p_dur}s): {p_audio_vfs}")
            except Exception as pv_err:
                print(f"[AI VOICE WARNING] Player voice synthesis failed: {pv_err}")

            # 2. NPC Spoken Dialogue Voiceover (3D Positional on NPC)
            try:
                if not streamed_sentences and reply and reply != "..." and not is_narrator:
                    npc_race = stream_race
                    npc_gender = stream_gender
                    audio_vfs = sentient_voice.generate_npc_speech(
                        reply,
                        race=npc_race,
                        gender=npc_gender,
                        npc_name=npc_name,
                        creature_key=stream_creature_key,
                        creature_type=stream_creature_type or None,
                        voice_type=stream_voice_type,
                        npc_id=stream_npc_id,
                        req_id=str(request_data.get("request_id", "")),
                    )
                    if audio_vfs:
                        res_dict["audio_file"] = audio_vfs
                        audio_duration = sentient_voice.get_audio_duration_seconds(audio_vfs)
                        if audio_duration and audio_duration > 0:
                            res_dict["audio_duration"] = audio_duration
            except Exception as v_err:
                print(f"[AI VOICE WARNING] Voice synthesis failed for '{npc_name}': {v_err}")

        # Post-dialogue background compression & DM action logging
        # Running this asynchronously prevents blocking the player UI while compression prompts execute!
        def _bg_post_process():
            try:
                handle_compression(api_key, model_name, world_id, npc_name, npc_mem, False)
                save_memory(world_id, npc_id, npc_mem)
                
                p_name, _, _, _, _ = load_player_status_from_env_json(world_id)
                action_text = f"{p_name} spoke with {npc_name}, who said: \"{reply}\""
                action_log["short_term"].append(action_text)
                handle_action_compression(api_key, model_name, world_id, action_log, custom_sys_prompt)
                save_action_log(world_id, action_log)

                # 1. Proximity overhearing for nearby NPCs
                nearby_list = request_data.get("nearby_entities") or []
                active_cell = request_data.get("active_cell") or request_data.get("player_data", {}).get("cell") or "the area"
                clean_p = clean_dialogue_text(prompt, npc_name, world_id)
                clean_r = clean_dialogue_text(reply, npc_name, world_id)
                
                is_valid_speech = bool(clean_p and not is_system_prompt)
                if is_valid_speech:
                    overhear_dialogue = f"[Overheard {p_name} and {npc_name} speaking nearby in {active_cell}]:\n{p_name}: \"{clean_p}\"\n{npc_name}: \"{clean_r}\""
                elif "handed over" in clean_p.lower() or "accepted" in clean_p.lower():
                    overhear_dialogue = f"[Witnessed {p_name} and {npc_name} trading in {active_cell}]: {p_name} and {npc_name} exchanged items. {npc_name}: \"{clean_r}\""
                else:
                    overhear_dialogue = f"[Overheard {npc_name} speaking to {p_name} in {active_cell}]: \"{clean_r}\""

                distribute_proximity_overhearing(
                    world_id=world_id,
                    nearby_entities=nearby_list,
                    exclude_ids=[npc_id, npc_name],
                    dialogue_entry_text=overhear_dialogue,
                    max_dist=1200.0,
                    event_desc=f"{p_name} & {npc_name} 1-on-1 dialogue in {active_cell}"
                )

                # 2. Player character persistent memory
                if is_valid_speech:
                    # In player memory the player is "model" (their own words) and everyone else is "user".
                    save_player_dialogue_memory(world_id, p_name, "model", f"I spoke to {npc_name}: \"{clean_p}\"")
                save_player_dialogue_memory(world_id, p_name, "user", f"{npc_name} said: \"{clean_r}\"")
            except Exception as bg_err:
                print(f"[AI CORE ERROR] Background post-process failed: {bg_err}")
                

        if companion_line:
            first = {"speaker": display_name, "speaker_id": target_instance_id, "text": reply}
            for key in ("audio_file", "audio_duration"):
                if key in res_dict:
                    first[key] = res_dict[key]
            res_dict["sentences"] = [first, companion_line]
            console.feed(f"{companion_line['speaker']}: {companion_line['text']}", "npc")
        bg_executor.submit(_bg_post_process)

        return json.dumps(res_dict)


def start_ipc_services(api_key, model_name):
    """Bind the game IPC endpoints before any external model health check.

    The game must be able to reach the daemon while the provider is slow,
    unavailable, or being checked. Provider readiness is a request concern;
    it must never determine whether the local bridge is listening.
    """
    global should_shutdown, server_socket

    ready_path = os.path.join(os.getcwd(), "daemon_ready.json")
    try:
        # A supervisor must never accept readiness from an earlier daemon
        # session. The supervisor also validates the PID written below.
        if os.path.exists(ready_path):
            os.remove(ready_path)
    except Exception:
        pass

    try:
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        test_sock.settimeout(0.5)
        test_sock.connect(('127.0.0.1', 50007))
        shutdown_cmd = json.dumps({"command": "shutdown"})
        header = f"{len(shutdown_cmd)}\n"
        test_sock.sendall((header + shutdown_cmd).encode('utf-8'))
        test_sock.close()
        print("[AI CORE HUB] Found running daemon instance. Sent shutdown signal and waiting for port release...")
        time.sleep(1.0)
    except Exception:
        pass

    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        # 127.0.0.1 only: bind('') collides with WinError 10013 when some other
        # app (here: Antigravity) already has 192.168.1.196:50007 as an ephemeral source.
        server_socket.bind(('127.0.0.1', 50007))
    except Exception as e:
        print(f"[AI CORE ERROR] Cannot bind to port 50007: {e}")
        raise

    server_socket.listen(5)
    print("[AI CORE HUB] Python TCP Server Active. Listening on port 50007...")
    print("[AI CORE HUB] Press Ctrl+C at any time to stop the server.")

    web_panel_url = ""
    try:
        # Refresh config/gameplay.json from .env so hand edits reach the plugin.
        from sentient_core.web_panel import ControlPanelBackend
        ControlPanelBackend(root=os.getcwd()).sync_engine_config()
    except Exception as cfg_err:
        print(f"[AI CORE WARNING] Could not write engine config files: {cfg_err}")
    try:
        _live_map()  # start indexing the load order now, so the first place names and the map are ready
    except Exception as map_err:
        print(f"[AI CORE WARNING] Live map could not start: {map_err}")
    try:
        from sentient_core.web_panel import start_web_control_panel
        panel_port = int(read_setting("WEB_PANEL_PORT") or "50008")
        panel_srv = start_web_control_panel(root=os.getcwd(), port=panel_port)
        if panel_srv is not None:
            web_panel_url = panel_srv.url
            print(f"[AI CORE HUB] Web Control Panel Active at {web_panel_url}")
            console.feed(f"Control panel: {web_panel_url}", log=False)
    except Exception as panel_err:
        print(f"[AI CORE WARNING] Web Control Panel could not start: {panel_err}")

    try:
        ready_payload = {
            "pid": os.getpid(),
            "port": 50007,
            "web_panel_url": web_panel_url,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "contract": "sentient_falloutnv.daemon_ready.v1",
        }
        ready_tmp = ready_path + ".tmp"
        with open(ready_tmp, "w", encoding="utf-8") as ready_file:
            json.dump(ready_payload, ready_file, ensure_ascii=False)
        os.replace(ready_tmp, ready_path)
    except Exception as ready_error:
        print(f"[AI CORE ERROR] Could not publish daemon readiness: {ready_error}")

    should_shutdown = False
    _shutdown_ref[0] = False
    game_ipc.configure(
        shutdown_ref=_shutdown_ref,
        request_handler=process_request,
        extract_json_fn=extract_json_from_text,
        ingest_payload_fn=ingest_live_payload,
    )

    listener = threading.Thread(
        target=game_ipc.socket_listener_thread,
        args=(api_key, model_name, server_socket),
        name="NVSE-TCP",
        daemon=True,
    )
    listener.start()
    # New Vegas has one active engine path (the xNVSE plugin over TCP); the
    # legacy MWSE/OpenMW file and log watchers stay unused.


_LOCAL_LLM_PROCESS = None
_LOCAL_LLM_STARTED_AT = 0.0
_LOCAL_AUX_PROCESSES = []


def _is_local_port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_local_host_port(url: str, default_port: int = 1234) -> tuple[str, int]:
    m = re.search(r"://([^/:]+)(?::(\d+))?", str(url or ""))
    if not m:
        return ("127.0.0.1", default_port)
    host = m.group(1) or "127.0.0.1"
    port = int(m.group(2)) if m.group(2) else default_port
    return (host, port)


def _resolve_local_llm_exe() -> str:
    configured = (read_setting("LOCAL_LLM_EXE") or "").strip()
    if configured and os.path.isfile(configured):
        return configured
    home = os.path.expanduser("~")
    preferred = os.path.join(
        home,
        r".lmstudio\extensions\backends\llama.cpp-win-x86_64-vulkan-avx2-2.21.0\llama-server.exe",
    )
    if os.path.isfile(preferred):
        return preferred
    backends_dir = os.path.join(home, ".lmstudio", "extensions", "backends")
    if os.path.isdir(backends_dir):
        candidates = []
        for entry in os.listdir(backends_dir):
            exe_path = os.path.join(backends_dir, entry, "llama-server.exe")
            if os.path.isfile(exe_path):
                is_vulkan = 1 if "vulkan" in entry.lower() else 0
                candidates.append((is_vulkan, entry, exe_path))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][2]
    return ""


def _resolve_local_llm_gguf(model_alias: str = "google/gemma-4-12b-qat") -> str:
    configured = (read_setting("LOCAL_LLM_GGUF") or read_setting("LOCAL_LLM_MODEL_PATH") or "").strip()
    if configured and os.path.isfile(configured):
        return configured
    home = os.path.expanduser("~")
    preferred = os.path.join(
        home,
        r".lmstudio\models\lmstudio-community\gemma-4-12B-it-QAT-GGUF\gemma-4-12B-it-QAT-Q4_0.gguf",
    )
    if os.path.isfile(preferred) and ("gemma-4-12b" in (model_alias or "").lower() or not model_alias):
        return preferred
    models_dir = os.path.join(home, ".lmstudio", "models")
    if os.path.isdir(models_dir):
        tokens = [t for t in re.split(r"[^a-z0-9]+", (model_alias or "google/gemma-4-12b-qat").rsplit("/", 1)[-1].lower()) if t]
        fallback_gguf = ""
        for root_dir, _, files in os.walk(models_dir):
            for fname in files:
                lower = fname.lower()
                if not lower.endswith(".gguf") or lower.startswith("mmproj"):
                    continue
                full = os.path.join(root_dir, fname)
                if not fallback_gguf:
                    fallback_gguf = full
                if all(tok in lower for tok in tokens):
                    return full
        return fallback_gguf
    return ""


def _find_aux_tool_dir(env_key: str, subdir_name: str, required_paths: tuple[str, ...] = ()) -> str:
    """Resolve optional local tool folders via .env override or portable relative tools/ lookup."""
    env_val = str(read_setting(env_key) or os.environ.get(env_key, "") or "").strip()
    def ready(folder: str) -> bool:
        return os.path.isdir(folder) and all(os.path.isfile(os.path.join(folder, item)) for item in required_paths)

    if env_val and ready(env_val):
        return env_val
    base_dir = os.path.dirname(os.path.abspath(__file__))
    for candidate in (
        os.path.join(base_dir, "tools", subdir_name),
        os.path.join(os.path.dirname(base_dir), "tools", subdir_name),
    ):
        if ready(candidate):
            return candidate
    return ""


def autostart_local_services() -> bool:
    """Auto-start local llama-server (and optional Whisper/XTTS services) if configured and not yet running."""
    global _LOCAL_LLM_PROCESS, _LOCAL_LLM_STARTED_AT
    import subprocess
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # 1. Local Whisper GPU server (127.0.0.1:8080) when MIC_ENABLED=true
    try:
        if sentient_voice.VOICE_CONFIG.get("mic_enabled", True) and not _is_local_port_open("127.0.0.1", 8080):
            whisper_dir = _find_aux_tool_dir(
                "WHISPER_DIR", "whisper-gpu", ("build-ninja/bin/whisper-server.exe", "models/ggml-large-v3-turbo-q8_0.bin"),
            ) or _find_aux_tool_dir("WHISPER_DIR", "whisper")
            # A local build (build-ninja/bin) or an official whisper.cpp release zip (Release\ or the folder itself).
            whisper_exe = next((c for c in (
                os.path.join(whisper_dir, "build-ninja", "bin", "whisper-server.exe"),
                os.path.join(whisper_dir, "Release", "whisper-server.exe"),
                os.path.join(whisper_dir, "bin", "whisper-server.exe"),
                os.path.join(whisper_dir, "whisper-server.exe"),
            ) if whisper_dir and os.path.isfile(c)), "")
            models_dir = os.path.join(whisper_dir, "models") if whisper_dir else ""
            whisper_model = os.path.join(models_dir, "ggml-large-v3-turbo-q8_0.bin") if whisper_dir else ""
            if whisper_dir and not os.path.isfile(whisper_model) and os.path.isdir(models_dir):
                found = sorted(f for f in os.listdir(models_dir) if f.startswith("ggml-") and f.endswith(".bin") and "silero" not in f)
                whisper_model = os.path.join(models_dir, found[0]) if found else whisper_model
            vad_model = os.path.join(models_dir, "ggml-silero-v6.2.0.bin") if whisper_dir else ""
            if whisper_dir and whisper_exe and os.path.isfile(whisper_model):
                w_log = open(os.path.join(whisper_dir, "whisper-server.log"), "w", encoding="utf-8")
                w_args = [
                    whisper_exe, "-m", whisper_model,
                    "--host", "127.0.0.1", "--port", "8080",
                    "-dev", "0", "-l", "en", "-bs", "5", "-t", "4", "-sns",
                ]
                if os.path.isfile(vad_model):
                    w_args.extend(["--vad", "-vm", vad_model])
                proc = subprocess.Popen(
                    w_args,
                    cwd=whisper_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=w_log,
                    stderr=subprocess.STDOUT,
                    creationflags=create_no_window,
                )
                _LOCAL_AUX_PROCESSES.append(proc)
                print("[AI CORE HUB] Auto-started Whisper GPU speech-to-text server on 127.0.0.1:8080.")
    except Exception as w_err:
        print(f"[AI CORE WARNING] Whisper GPU autostart skipped: {w_err}")

    # 2. Local XTTS Voice Clone server (127.0.0.1:8021) when VOICE_OUTPUT_ENABLED=true
    try:
        if sentient_voice.VOICE_CONFIG.get("tts_enabled", True) and not _is_local_port_open("127.0.0.1", 8021):
            clone_dir = _find_aux_tool_dir(
                "VOICE_CLONE_DIR", "voice-clone", ("clone_server.py", "venv/Scripts/pythonw.exe"),
            )
            clone_script = os.path.join(clone_dir, "clone_server.py") if clone_dir else ""
            clone_py = os.path.join(clone_dir, "venv", "Scripts", "pythonw.exe") if clone_dir else ""
            if clone_dir and os.path.isfile(clone_script) and os.path.isfile(clone_py):
                proc = subprocess.Popen(
                    [clone_py, "-B", clone_script],
                    cwd=os.path.dirname(clone_script),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=create_no_window,
                )
                _LOCAL_AUX_PROCESSES.append(proc)
                print("[AI CORE HUB] Auto-started XTTS voice clone server on 127.0.0.1:8021.")
                console.feed("Voice clone & mic servers active. Hotkeys: [F6] Talk  [F7] Mic Toggle  [F8] Listen  [F10] Scene", "quiet", log=False)
    except Exception as c_err:
        print(f"[AI CORE WARNING] Voice clone autostart skipped: {c_err}")

    # 3. Local LLM server (llama-server.exe on 127.0.0.1:1234) when API_PROVIDER=local
    if os.environ.get("SENTIENT_MANAGE_LM_STUDIO") == "1":
        return False  # MO2 starts LM Studio while the daemon brings up the local voice services.
    if LLM_CONFIG.get("provider", "gemini") != "local":
        return False

    base_url = LLM_CONFIG.get("local_llm_url") or "http://127.0.0.1:1234/v1"
    host, port = _parse_local_host_port(base_url, 1234)
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    if _is_local_port_open(host, port):
        return True

    model_alias = LLM_CONFIG.get("local_llm_model") or "google/gemma-4-12b-qat"
    llama_exe = _resolve_local_llm_exe()
    model_gguf = _resolve_local_llm_gguf(model_alias)
    if not llama_exe or not model_gguf:
        print(f"[AI CORE WARNING] Could not auto-start local LLM: exe={llama_exe!r}, gguf={model_gguf!r}")
        return False

    try:
        log_path = os.path.join(os.path.dirname(llama_exe), "sentient-local-llm.log")
        try:
            log_handle = open(log_path, "w", encoding="utf-8")
        except OSError:
            log_handle = open(os.path.join(os.getcwd(), "local_llm_server.log"), "w", encoding="utf-8")

        llm_args = [
            llama_exe,
            "-m", model_gguf,
            "-dev", read_setting("LOCAL_LLM_DEVICE") or "Vulkan0",
            "-ngl", "all",
            "-c", read_setting("LOCAL_LLM_CTX") or "32768",
            "-fa", "on",
            "-np", "1",
            "--cache-ram", "2048",
            "-rea", "off",
            "--alias", model_alias,
            "--host", host,
            "--port", str(port),
        ]
        _LOCAL_LLM_PROCESS = subprocess.Popen(
            llm_args,
            cwd=os.path.dirname(llama_exe),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=create_no_window,
        )
        _LOCAL_LLM_STARTED_AT = time.monotonic()
        print(f"[AI CORE HUB] Auto-starting local model '{model_alias}' on {host}:{port} via {llama_exe}...")
        console.feed(f"Starting local model {model_alias} on GPU...", "quiet", log=False)
        return True
    except Exception as exc:
        print(f"[AI CORE WARNING] Failed to auto-start local model '{model_alias}': {exc}")
        return False


def wait_for_autostarted_local_llm(timeout: float = 25.0) -> bool:
    """If local llama-server was auto-started and is currently loading into VRAM, wait until it answers."""
    if _LOCAL_LLM_PROCESS is None or _LOCAL_LLM_PROCESS.poll() is not None:
        return False
    elapsed = time.monotonic() - _LOCAL_LLM_STARTED_AT
    if elapsed > 45.0:
        return False
    base = (LLM_CONFIG.get("local_llm_url") or "http://127.0.0.1:1234/v1").rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    deadline = time.monotonic() + max(1.0, min(timeout, 45.0 - elapsed))
    while time.monotonic() < deadline:
        if _LOCAL_LLM_PROCESS.poll() is not None:
            return False
        try:
            with urlopen_local(f"{base}/models", timeout=1.0) as response:
                response.read()
            return True
        except Exception:
            time.sleep(0.4)
    return False


AI_HEALTH_PATH = os.path.join("Data", "NVSE", "Plugins", "Sentient", "ai_health.json")
_AI_HEALTH_STARTED = time.monotonic()
_AI_HEALTH_STARTUP_GRACE = 180.0  # a service still loading in this window is "starting", after it "down"


def _probe_local(url, timeout=1.5):
    with urlopen_local(url, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
    try:
        return json.loads(body)
    except Exception:
        return body


def probe_ai_health():
    """ready / starting / down / off for the model, NPC voices (XTTS) and speech recognition (Whisper)."""
    starting_or_down = "starting" if time.monotonic() - _AI_HEALTH_STARTED < _AI_HEALTH_STARTUP_GRACE else "down"
    health = {}
    if LLM_CONFIG.get("provider", "gemini") != "local":
        health["model"] = "ready"  # a cloud model has no cheap probe; a failed call shows on its own request
    else:
        base = (LLM_CONFIG.get("local_llm_url") or "").rstrip("/")
        if base.endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        try:
            _probe_local(f"{base}/models", timeout=2.0)
            health["model"] = "ready"
        except Exception:
            loading = _LOCAL_LLM_PROCESS is not None and _LOCAL_LLM_PROCESS.poll() is None
            health["model"] = "starting" if loading else "down"
    cfg = getattr(sentient_voice, "_config", None)
    if cfg is None or not sentient_voice.VOICE_CONFIG.get("enabled", False):
        health["voice"] = "off"
    else:
        try:
            body = _probe_local(cfg.xtts.service_url.rstrip("/") + "/status")
            state = str(body.get("status", "")).lower() if isinstance(body, dict) else ""
            health["voice"] = "ready" if state == "ok" else ("down" if state == "error" else "starting")
        except Exception:
            health["voice"] = starting_or_down
    if cfg is None or not sentient_voice.VOICE_CONFIG.get("mic_enabled", False):
        health["mic"] = "off"
    else:
        try:
            _probe_local(cfg.whisper.service_url.rstrip("/") + "/")
            health["mic"] = "ready"
        except urllib.error.HTTPError:
            health["mic"] = "ready"  # the server answered; that path is just not a page
        except Exception:
            health["mic"] = starting_or_down
    return health


_AI_EVENT = {"id": 0, "text": "", "time": 0}
_AI_EVENT_LOCK = threading.Lock()


def post_ai_event(text):
    """A one-off note for the game's HUD about background AI work (shown once, when fresh)."""
    with _AI_EVENT_LOCK:
        _AI_EVENT["id"] += 1
        _AI_EVENT["text"] = str(text)[:90]
        _AI_EVENT["time"] = int(time.time())


def write_ai_health(health, path=None):
    """Atomic write, so the game never reads half a file."""
    path = path or AI_HEALTH_PATH
    data = dict(health)
    data["updated"] = int(time.time())
    with _AI_EVENT_LOCK:
        if _AI_EVENT["id"]:
            data["event_id"] = _AI_EVENT["id"]
            data["event"] = _AI_EVENT["text"]
            data["event_time"] = _AI_EVENT["time"]
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def ai_health_worker():
    """Probe every 3 s (cheap local GETs, no model calls) and log each change once."""
    last = None
    while not should_shutdown:
        try:
            health = probe_ai_health()
            write_ai_health(health)
            if health != last:
                print("[AI HEALTH] " + ", ".join(f"{k}={v}" for k, v in health.items()))
                last = health
        except Exception as exc:
            print(f"[AI HEALTH] probe failed: {exc}")
        time.sleep(3.0)


def report_provider_status():
    """One startup line naming the active provider. For a local server it also checks,
    without generating anything, that the server answers."""
    provider = LLM_CONFIG.get("provider", "local")
    if provider != "local":
        print(f"[AI CORE HUB] Provider: {provider} (cloud).")
        console.feed(f"Model: {provider} (cloud).", log=False)
        return
    base = (LLM_CONFIG.get("local_llm_url") or "").rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    model = LLM_CONFIG.get("local_llm_model")
    try:
        with urlopen_local(f"{base}/models", timeout=2.0) as response:
            response.read()
        print(f"[AI CORE HUB] Provider: local model '{model}' at {base} (reachable).")
        console.feed(f"Model ready: {model} on this PC.", log=False)
    except Exception as exc:
        if _LOCAL_LLM_PROCESS is not None and _LOCAL_LLM_PROCESS.poll() is None:
            def _bg_wait_ready():
                if wait_for_autostarted_local_llm(timeout=30.0):
                    print(f"[AI CORE HUB] Provider: local model '{model}' at {base} (reachable).")
                    console.feed(f"Model ready: {model} on this PC.", log=False)
                else:
                    print(f"[AI CORE WARNING] Provider: auto-started local model '{model}' at {base} did not become ready in time.")
                    console.feed(f"Local model {model} failed to start; check local_llm_server.log.", "warn", log=False)
            threading.Thread(target=_bg_wait_ready, name="Local-LLM-Wait", daemon=True).start()
            return
        print(f"[AI CORE WARNING] Provider: local model '{model}' at {base} is NOT reachable ({exc}). "
              "Start the local server, or set API_PROVIDER=gemini in .env for cloud.")


def startup_model_check(api_key, model_name, fallback_model):
    """Run the optional provider smoke test without blocking game IPC."""
    print("[AI CORE HUB] Verifying AI model connection in background...")
    try:
        import random
        settler_dialogues = [
            ("Hey there, Trudy. Rough night at the Prospector? You look like the dust kicked you twice.",
             "You are Trudy, the no-nonsense owner of the Prospector Saloon in Goodsprings, Fallout: New Vegas. Reply in character with dry, practical frontier humor (1 short sentence max)."),
            ("Water's tasting extra glowy today. You think the pipes are finally giving out?",
             "You are a settler in Goodsprings, Fallout: New Vegas, talking to a worried neighbor. Reply in character with dry, sun-baked wit (1 short sentence max)."),
            ("Mr. New Vegas says the NCR pushed the Legion back from the dam again. You buying that?",
             "You are a grizzled drinker at the Prospector Saloon in Goodsprings, Fallout: New Vegas. Reply in character with skeptical, weathered humor (1 short sentence max)."),
        ]
        sample_line, sys_instruct = random.choice(settler_dialogues)
        sample_reply = call_gemini_api(
            api_key,
            model_name,
            sys_instruct,
            [{"role": "user", "text": sample_line}],
            max_tokens=60,
            fallback_model=fallback_model,
        )
        if sample_reply:
            sample_reply_text = sample_reply.strip()
            print(f"[AI CORE TEST] Settler: \"{sample_line}\"")
            print(f"[AI CORE TEST] Ghoul: \"{sample_reply_text}\"")
            try:
                if sentient_voice and hasattr(sentient_voice, "VOICE_CONFIG") and sentient_voice.VOICE_CONFIG.get("enabled"):
                    sentient_voice.generate_npc_voice(sample_reply_text, npc_name="Gob", race="ghoul", gender="m")
            except Exception:
                pass
        else:
            print("[AI CORE WARNING] Background sample generation returned an empty response. Provider readiness will be checked per request.")
    except Exception as sample_err:
        print(f"[AI CORE WARNING] Background sample generation failed: {sample_err}")


def main():
    global should_shutdown, server_socket
    install_daemon_logging()
    disable_windows_quickedit()
    print("[AI CORE HUB] Python Daemon starting...")
    verbose = debug_enabled()
    if verbose:
        print("[AI CORE HUB] Verbose logging ON (SENTIENT_DEBUG=1).")
    else:
        print("[AI CORE HUB] Verbose logging off. Set SENTIENT_DEBUG=1 in .env for the banner, per-request IPC trace and provider self-test.")
    emblem = r"""
            .-----.                                       ___
           ( o   o )     .--------------------------.      [___]
            \  ^  /     (     SENTIENT FALLOUT 3     )    ( o_o )
         ____\___/____   `--------------------------'    /|___|\
        |  VAULT  101 |   "War. War never changes."       |  |  |
        |_____________|   "Ad Victoriam, wastelander."    |__|__|
          [Vault Boy]                                    [Protectron]
    """
    if verbose:
        print(emblem)
    api_key, model_name, fallback_model, lightweight_model = parse_env()
    if not api_key:
        sys.exit(1)
        
    print(f"[AI CORE HUB] Loaded configuration: Primary={model_name}, Fallback={fallback_model}, Lightweight={lightweight_model}")
    
    # Ensure the Sentient config directory exists
    os.makedirs(get_primary_config_dir(), exist_ok=True)

    try:
        pruned_logs = console.prune_oversized_logs()
        if pruned_logs:
            print(f"[AI CORE HEALTH] Pruned oversized logs: {', '.join(pruned_logs)}")
    except Exception as prune_err:
        print(f"[AI CORE HEALTH WARNING] Log cap check skipped: {prune_err}")
    
    print("[AI CORE DIAGNOSTIC] Verifying game environment and mod installation...")
    lua_dir = os.path.join("Data", "NVSE", "Plugins", "Sentient")
    if os.path.exists(lua_dir):
        print(f"[AI CORE DIAGNOSTIC] Sentient data folder verified at: {os.path.abspath(lua_dir)}")
    else:
        print(f"[AI CORE WARNING] Could not find '{lua_dir}'! Make sure main.py is running directly inside your New Vegas game directory.")
        
    omw_script = os.path.join("Data", "NVSE", "Plugins", "FalloutNVAIChat.dll")
    if os.path.exists(omw_script):
        print(f"[AI CORE DIAGNOSTIC] xNVSE plugin verified: {omw_script}")
    else:
        print(f"[AI CORE WARNING] Missing '{omw_script}' ! xNVSE loads it from Data\\NVSE\\Plugins to connect the game to the AI.")
    
    # Auto-start local model server (and optional Whisper/XTTS servers) before game IPC starts,
    # so the GPU is already loading the GGUF while New Vegas boots.
    autostart_local_services()

    # Local IPC comes up immediately; external model checks cannot hold the
    # game at "connection refused" while DNS/API calls are slow or offline.
    try:
        start_ipc_services(api_key, model_name)
    except Exception:
        sys.exit(1)
    report_provider_status()
    threading.Thread(target=ai_health_worker, name="AI-Health", daemon=True).start()

    # The provider self-test spends a real model call, so it only runs in verbose mode.
    if verbose:
        startup_check = threading.Thread(
            target=startup_model_check,
            args=(api_key, model_name, fallback_model),
            name="Provider-Startup-Check",
            daemon=True,
        )
        startup_check.start()
    
    pregen_listener = threading.Thread(target=batch_pregen_worker, args=(api_key, model_name, lightweight_model), daemon=True)
    pregen_listener.start()
    
    try:
        while not should_shutdown:
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n[AI CORE HUB] Ctrl+C detected. Shutting down...")
        should_shutdown = True
        _shutdown_ref[0] = True
        
    try:
        server_socket.close()
    except Exception:
        pass
        
    print("[AI CORE HUB] Python Daemon stopped.")

if __name__ == "__main__":
    main()
