"""
New Vegas IPC boundary for Sentient Fallout: New Vegas.

The active path is the xNVSE TCP socket on 127.0.0.1:50007.  The legacy
MWSE/OpenMW observers remain available for their separate adapter work, but
they are not started by the New Vegas entry point and must not label NV data.
"""
from __future__ import annotations
import os
import re
import sys
import json
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from sentient_core.settings import debug

# ── Shared state set by main.py via configure() ──────────────────────────────
_should_shutdown: list[bool] = [False]   # mutable container so threads see updates
_request_handler: Callable | None = None
_extract_json: Callable | None = None
_ingest_payload: Callable | None = None

# The canonical adapter runs immediately before the legacy handler.  Keep the
# normalized result in a short-lived request-id mailbox so the handler can use
# the same observation without parsing the engine payload a second time.
_canonical_context: dict[str, dict] = {}
_canonical_context_lock = threading.Lock()
_MAX_CANONICAL_CONTEXT = 1024

processed_req_ids: set[str] = set()
processed_req_lock = threading.Lock()
_stream_tls = threading.local()


def set_stream_sink(sink: Callable | None) -> None:
    """Register a per-thread sentence sink for live streaming responses."""
    _stream_tls.sink = sink


def set_progress_sink(sink: Callable | None) -> None:
    """Register a per-thread sink for progress frames (what the AI is doing right now)."""
    _stream_tls.progress = sink


def emit_stream_progress(stage: str, detail: str = "") -> None:
    """Tell the game which step of a request is running ("hearing", "transcribing", "voicing", ...), so its
    HUD can say so and the player never has to guess. A no-op outside a streaming game request."""
    sink = getattr(_stream_tls, "progress", None)
    if sink is None:
        return
    try:
        sink(str(stage), str(detail or ""))
    except Exception as exc:
        debug(f"[NVSE IPC] Progress sink error: {exc}")


def emit_stream_sentence(
    index: int,
    speaker: str,
    text: str,
    audio_file: str | None = None,
    audio_duration: float | None = None,
    speaker_id: str | None = None,
    line_key: str | None = None,
) -> None:
    """Forward one completed sentence to the active IPC transport, if streaming.
    ``line_key`` is reported back by the game when it plays or drops the line."""
    sink = getattr(_stream_tls, "sink", None)
    if sink is not None:
        try:
            if line_key:
                sink(index, speaker, text, audio_file, audio_duration, speaker_id, line_key=line_key)
            else:
                sink(index, speaker, text, audio_file, audio_duration, speaker_id)
        except TypeError:
            try:
                sink(index, speaker, text, audio_file, audio_duration)
            except Exception as exc:
                debug(f"[MW IPC] Stream sink error: {exc}")
        except Exception as exc:
            debug(f"[MW IPC] Stream sink error: {exc}")


def configure(
    shutdown_ref: list[bool],
    request_handler: Callable,
    extract_json_fn: Callable,
    ingest_payload_fn: Callable | None = None,
) -> None:
    """Called once by main() before threads start."""
    global _should_shutdown, _request_handler, _extract_json, _ingest_payload
    _should_shutdown = shutdown_ref
    _request_handler = request_handler
    _extract_json = extract_json_fn
    _ingest_payload = ingest_payload_fn
    with _canonical_context_lock:
        _canonical_context.clear()


def _request_id_from_payload(payload: str | dict) -> str:
    try:
        value = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(value, dict):
            return ""
        for key in ("request_id", "requestId", "event_id", "eventId", "id"):
            candidate = value.get(key)
            if candidate is not None and str(candidate).strip():
                return str(candidate).strip()
    except Exception:
        pass
    return ""


def consume_canonical_context(request_id: str) -> dict | None:
    """Return and remove the normalized context for one live request."""
    key = str(request_id or "").strip()
    if not key:
        return None
    with _canonical_context_lock:
        return _canonical_context.pop(key, None)


def _record_canonical(payload: str | dict, engine: str) -> None:
    if _ingest_payload is None:
        return
    try:
        result = _ingest_payload(payload, engine)
        if isinstance(result, dict):
            request_id = _request_id_from_payload(payload) or str(result.get("event_id") or "")
            if request_id:
                with _canonical_context_lock:
                    _canonical_context[request_id] = dict(result)
                    while len(_canonical_context) > _MAX_CANONICAL_CONTEXT:
                        _canonical_context.pop(next(iter(_canonical_context)))
    except Exception as exc:
        print(f"[MW IPC] Canonical recorder skipped ({engine}): {exc}")


# ── MWSE TCP path ─────────────────────────────────────────────────────────────

def read_payload_from_socket(conn: socket.socket) -> str | None:
    data = b""
    header = b""
    while b"\n" not in header:
        chunk = conn.recv(1)
        if not chunk:
            return None
        header += chunk
    try:
        length = int(header.strip())
    except ValueError:
        return None
    received = 0
    while received < length:
        chunk = conn.recv(min(4096, length - received))
        if not chunk:
            break
        data += chunk
        received += len(chunk)
    return data.decode("utf-8", errors="replace") if data else None


def send_response_to_socket(conn: socket.socket, response_str: str) -> None:
    encoded = response_str.encode("utf-8")
    header = f"{len(encoded)}\n".encode("utf-8")
    conn.sendall(header + encoded)


def _with_done_flag(resp: str) -> str:
    if not resp:
        return resp
    try:
        parsed = json.loads(resp)
        if isinstance(parsed, dict) and "done" not in parsed:
            parsed["done"] = True
            return json.dumps(parsed)
    except Exception:
        pass
    return resp


def _ensure_request_id(payload: str) -> tuple[str, str]:
    try:
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            for key in ("request_id", "requestId", "event_id", "eventId", "id"):
                val = parsed.get(key)
                if val is not None and str(val).strip():
                    return payload, str(val).strip()
            req_id = f"ipc_{uuid.uuid4().hex[:12]}"
            parsed["request_id"] = req_id
            return json.dumps(parsed), req_id
    except Exception:
        pass
    return payload, ""


def handle_socket_connection(conn: socket.socket, addr: tuple, api_key: str, model_name: str) -> None:
    try:
        conn.settimeout(5.0)
        payload = read_payload_from_socket(conn)
        if payload and _request_handler:
            payload, _ = _ensure_request_id(payload)
            _record_canonical(payload, "nvse")
            is_fire_and_forget = False
            wants_progress = False
            try:
                # Progress frames only for a plugin that asks for them: the 2026-12-05 DLL treats any frame of a
                # mic listen as its final one, so a "hearing" frame would end its listen with no transcript.
                wants_progress = json.loads(payload).get("progress_frames") is True
            except Exception:
                pass
            try:
                is_fire_and_forget = json.loads(payload).get("command") in (
                    "fork", "record_event", "record_dialogue", "sync_environment", "player_pose",
                    "load_game", "quickload", "save_game", "save_checkpoint", "quicksave",
                    "cancel_microphone_listen", "play_host_audio", "scene_lines", "scene_cancelled",
                )
            except Exception:
                pass
            send_lock = threading.Lock()
            if not is_fire_and_forget:
                def _mwse_sink(
                    index: int,
                    speaker: str,
                    text: str,
                    audio_file: str | None,
                    audio_duration: float | None,
                    speaker_id: str | None = None,
                    line_key: str | None = None,
                ) -> None:
                    frame: dict = {
                        "done": False,
                        "display_name": speaker,
                        "sentence": {"index": index, "speaker": speaker, "text": text},
                    }
                    if speaker_id:
                        frame["sentence"]["speaker_id"] = speaker_id
                    if audio_file:
                        frame["sentence"]["audio_file"] = audio_file
                    if audio_duration and audio_duration > 0:
                        frame["sentence"]["audio_duration"] = audio_duration
                    if line_key:
                        frame["sentence"]["line_key"] = line_key
                    with send_lock:
                        send_response_to_socket(conn, json.dumps(frame))

                def _nvse_progress(stage: str, detail: str) -> None:
                    frame = {"done": False, "progress": {"stage": stage, "detail": detail}}
                    with send_lock:
                        send_response_to_socket(conn, json.dumps(frame))

                set_stream_sink(_mwse_sink)
                set_progress_sink(_nvse_progress if wants_progress else None)
            try:
                response_json = _request_handler(api_key, model_name, payload)
            finally:
                set_stream_sink(None)
                set_progress_sink(None)
            if not is_fire_and_forget:
                with send_lock:
                    send_response_to_socket(conn, _with_done_flag(response_json))
    except socket.timeout:
        pass
    except ConnectionResetError:
        pass
    except Exception as exc:
        print(f"[MW IPC ERROR] socket connection from {addr}: {exc}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def socket_listener_thread(api_key: str, model_name: str, server_sock: socket.socket) -> None:
    executor = ThreadPoolExecutor(max_workers=8)
    while not _should_shutdown[0]:
        try:
            conn, addr = server_sock.accept()
        except OSError:
            break
        except Exception as exc:
            print(f"[MW IPC ERROR] accept: {exc}")
            continue
        executor.submit(handle_socket_connection, conn, addr, api_key, model_name)
    executor.shutdown(wait=False)


# ── OpenMW file-IPC path ──────────────────────────────────────────────────────

_FILE_IPC_PATHS = [
    os.path.join("Data", "NVSE", "Plugins", "Sentient", "ai_request.json"),
    os.path.expanduser(r"~\Documents\My Games\OpenMW\ai_request.json"),
    os.path.join("OpenMW 0.52.0 RC1", "ai_request.json"),
    os.path.join("OpenMW 0.51.0", "ai_request.json"),
    "ai_request.json",
]


def file_ipc_watcher_thread(api_key: str, model_name: str) -> None:
    # Seed existing mtimes on boot so stale ai_request.json leftovers from an earlier session are never replayed.
    last_mtimes: dict[str, float] = {}
    for req_file in _FILE_IPC_PATHS:
        try:
            if os.path.exists(req_file):
                last_mtimes[req_file] = os.path.getmtime(req_file)
        except OSError:
            pass
    print("[MW IPC] File IPC watcher active (OpenMW ai_request.json).")
    while not _should_shutdown[0]:
        try:
            for req_file in _FILE_IPC_PATHS:
                if not os.path.exists(req_file):
                    continue
                mtime = os.path.getmtime(req_file)
                if mtime <= last_mtimes.get(req_file, 0):
                    continue
                last_mtimes[req_file] = mtime
                time.sleep(0.02)
                with open(req_file, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read()
                if not content.strip():
                    continue
                debug(f"[MW IPC] OpenMW file request ({len(content)} bytes): {req_file}")
                _record_canonical(content, "openmw")
                response_json = _request_handler(api_key, model_name, content) if _request_handler else "{}"
                res_file = req_file.replace("ai_request.json", "ai_response.json")
                _atomic_write(res_file, response_json)
                mwse_res = os.path.join("Data", "NVSE", "Plugins", "Sentient", "ai_response.json")
                if res_file != mwse_res:
                    _atomic_write(mwse_res, response_json, silent=True)
                debug("[MW IPC] Wrote ai_response.json for OpenMW.")
        except Exception:
            pass
        time.sleep(0.05)


def _atomic_write(path: str, content: str, silent: bool = False) -> None:
    tmp = path + f".tmp_{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception as exc:
        if not silent:
            print(f"[MW IPC WARNING] atomic write failed for {path}: {exc}")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception:
            pass


# ── OpenMW log-watcher path ───────────────────────────────────────────────────

def get_windows_documents_folder() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
        val, _ = winreg.QueryValueEx(key, "Personal")
        winreg.CloseKey(key)
        expanded = os.path.expandvars(val)
        return expanded if os.path.exists(expanded) else None
    except Exception:
        return None


def find_openmw_log() -> str:
    win_docs = get_windows_documents_folder()
    candidates = []
    if win_docs:
        candidates.append(os.path.join(win_docs, "My Games", "OpenMW", "openmw.log"))
    candidates += [
        os.path.expanduser(r"~\OneDrive\Documents\My Games\OpenMW\openmw.log"),
        os.path.expanduser(r"~\Documents\My Games\OpenMW\openmw.log"),
        os.path.expanduser("~/.config/openmw/openmw.log"),
        os.path.expanduser("~/.local/share/openmw/openmw.log"),
        os.path.join(os.getcwd(), "OpenMW 0.51.0", "openmw.log"),
        os.path.join(os.getcwd(), "OpenMW 0.52.0 RC1", "openmw.log"),
        os.path.join(os.getcwd(), "openmw.log"),
    ]
    existing = list(dict.fromkeys(os.path.normpath(p) for p in candidates if os.path.exists(p)))
    if existing:
        existing.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        active = existing[0]
        print(f"[MW IPC] OpenMW log detected: {active} ({os.path.getsize(active)/1024:.1f} KB)")
        return active
    fallback = os.path.join(win_docs, "My Games", "OpenMW", "openmw.log") if win_docs else "openmw.log"
    print("[MW IPC] No openmw.log found yet — will attach when OpenMW boots.")
    return fallback


_openmw_async_executor = ThreadPoolExecutor(max_workers=6)
_active_openmw_req_id: str = ""
_active_openmw_req_lock = threading.Lock()


def _set_active_openmw_req(r_id: str) -> None:
    global _active_openmw_req_id
    with _active_openmw_req_lock:
        _active_openmw_req_id = str(r_id or "")


def _clear_active_openmw_mic_req() -> None:
    global _active_openmw_req_id
    with _active_openmw_req_lock:
        if _active_openmw_req_id.startswith("mic_"):
            _active_openmw_req_id = ""


def _is_active_openmw_req(r_id: str) -> bool:
    if not r_id:
        return True
    with _active_openmw_req_lock:
        return _active_openmw_req_id == r_id


def _dispatch_openmw_payload(raw_payload: str, r_id: str, log_path: str, api_key: str, model_name: str) -> None:
    if r_id:
        with processed_req_lock:
            if r_id in processed_req_ids:
                return
            processed_req_ids.add(r_id)
            if len(processed_req_ids) > 100:
                processed_req_ids.clear()

    is_fire_and_forget = False
    cmd_name = ""
    try:
        req = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        cmd_name = str(req.get("command") or "")
        is_fire_and_forget = cmd_name in (
            "fork", "record_event", "record_dialogue", "sync_environment", "player_pose",
            "load_game", "save_game", "save_checkpoint", "quicksave",
            "cancel_microphone_listen", "play_host_audio", "scene_lines", "scene_cancelled",
        )
    except Exception:
        pass

    if cmd_name == "cancel_microphone_listen":
        _clear_active_openmw_mic_req()
        _run_openmw_payload_sync(raw_payload, r_id, log_path, api_key, model_name, True)
        return

    if not is_fire_and_forget:
        if r_id:
            _set_active_openmw_req(r_id)
        _openmw_async_executor.submit(_run_openmw_payload_sync, raw_payload, r_id, log_path, api_key, model_name, False)
        return

    _run_openmw_payload_sync(raw_payload, r_id, log_path, api_key, model_name, True)


def _run_openmw_payload_sync(
    raw_payload: str,
    r_id: str,
    log_path: str,
    api_key: str,
    model_name: str,
    is_fire_and_forget: bool,
) -> None:

    log_dir = os.path.dirname(log_path) if log_path else None
    targets = [
        os.path.join("Data", "NVSE", "Plugins", "Sentient", "ai_response.json"),
        os.path.join("Data", "NVSE", "Plugins", "Sentient", "ai_response.json"),
        "ai_response.json",
    ]
    if log_dir and os.path.exists(log_dir):
        t = os.path.join(log_dir, "ai_response.json")
        if t not in targets:
            targets.insert(0, t)

    streamed_sentences: list[dict] = []

    def _openmw_sink(
        index: int,
        speaker: str,
        text: str,
        audio_file: str | None,
        audio_duration: float | None,
        speaker_id: str | None = None,
        line_key: str | None = None,
    ) -> None:
        if not _is_active_openmw_req(r_id):
            return
        item: dict = {"index": index, "speaker": speaker, "text": text}
        if speaker_id:
            item["speaker_id"] = speaker_id
        if audio_file:
            item["audio_file"] = audio_file
        if audio_duration and audio_duration > 0:
            item["audio_duration"] = audio_duration
        streamed_sentences.append(item)
        chunk_payload = json.dumps({
            "request_id": r_id,
            "done": False,
            "display_name": speaker,
            "sentences": list(streamed_sentences),
        })
        for target in targets:
            _atomic_write(target, chunk_payload, silent=True)

    if not is_fire_and_forget:
        set_stream_sink(_openmw_sink)
    try:
        _record_canonical(raw_payload, "openmw")
        resp = _request_handler(api_key, model_name, raw_payload) if _request_handler else "{}"
    except Exception as exc:
        resp = json.dumps({"reply": f"Internal error: {exc}", "request_id": r_id})
    finally:
        set_stream_sink(None)

    if is_fire_and_forget:
        return

    if not _is_active_openmw_req(r_id):
        debug(f"[MW IPC] Suppressed stale OpenMW response write (req_id={r_id}).")
        return

    if r_id and resp:
        try:
            d = json.loads(resp)
            d["request_id"] = r_id
            if "done" not in d:
                d["done"] = True
            resp = json.dumps(d)
        except Exception:
            if resp.rstrip().endswith("}"):
                resp = resp.rstrip()[:-1] + f', "done": true, "request_id": "{r_id}"}}'

    for t in targets:
        _atomic_write(t, resp, silent=True)
    if r_id:
        debug(f"[MW IPC] OpenMW response written (req_id={r_id}).")


def openmw_log_watcher_thread(api_key: str, model_name: str) -> None:
    log_path = find_openmw_log()
    print(f"[MW IPC] OpenMW log watcher active: {log_path}")
    last_size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
    chunk_buffers: dict = {}

    while not _should_shutdown[0]:
        try:
            if not os.path.exists(log_path):
                log_path = find_openmw_log()
                last_size = os.path.getsize(log_path) if os.path.exists(log_path) else 0
            if os.path.exists(log_path):
                curr = os.path.getsize(log_path)
                if curr < last_size:
                    last_size = 0
                if curr > last_size:
                    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                        f.seek(last_size)
                        new_lines = f.readlines()
                        last_size = f.tell()
                    i, total = 0, len(new_lines)
                    while i < total:
                        line = new_lines[i]; i += 1
                        if "[SENTIENT_IPC_CHUNK:" in line:
                            m = re.search(r'\[SENTIENT_IPC_CHUNK:([^:]+):(\d+):(\d+)\]\s*(.*)', line)
                            if m:
                                cid, cidx, ctot, cdata = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
                                buf = chunk_buffers.setdefault(cid, {"total": ctot, "parts": {}, "ts": time.time()})
                                buf["parts"][cidx] = cdata
                                if len(buf["parts"]) == ctot:
                                    full = "".join(buf["parts"][j] for j in range(1, ctot + 1))
                                    del chunk_buffers[cid]
                                    chunk_buffers = {k: v for k, v in chunk_buffers.items() if time.time() - v["ts"] < 60}
                                    parsed = _extract_json(full) if _extract_json else None
                                    _dispatch_openmw_payload(json.dumps(parsed) if parsed else full, cid, log_path, api_key, model_name)
                            continue
                        if "[SENTIENT_IPC_REQ]" in line:
                            raw = line.split("[SENTIENT_IPC_REQ]", 1)[1].strip()
                            clean = re.sub(r'\[\d{2}:\d{2}:\d{2}\.\d{3}\s*[\*\w]?\]', '', raw)
                            parsed = _extract_json(clean) if _extract_json else None
                            retries = 0
                            while parsed is None and retries < 4:
                                while i < total:
                                    clean += re.sub(r'\[\d{2}:\d{2}:\d{2}\.\d{3}\s*[\*\w]?\]', '', new_lines[i]).rstrip("\r\n")
                                    i += 1
                                parsed = _extract_json(clean) if _extract_json else None
                                if parsed: break
                                time.sleep(0.05)
                                retries += 1
                            payload_str = json.dumps(parsed) if parsed else clean
                            req_id = ""
                            if parsed and isinstance(parsed, dict):
                                req_id = parsed.get("request_id", "")
                            else:
                                m2 = re.search(r'"request_id"\s*:\s*"([^"]+)"', clean)
                                if m2: req_id = m2.group(1)
                            _dispatch_openmw_payload(payload_str, req_id, log_path, api_key, model_name)
        except Exception as exc:
            print(f"[MW IPC LOG ERROR] {exc}")
        time.sleep(0.05)
