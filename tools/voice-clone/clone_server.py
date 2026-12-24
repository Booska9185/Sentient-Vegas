"""Sentient Morrowind voice-clone server: XTTS v2 on 127.0.0.1:8021.

Speaks the API morrowind_voice_adapter.py already uses (same as xtts-api-server):
  POST /tts_to_audio/   {"text": ..., "speaker_wav": "mw_dunmer_m", "language": "en"}  -> audio/wav (16-bit PCM)
  GET  /speakers_list   -> ["mw_dunmer_m", ...]
  GET  /                -> {"status": "ok", "device": ..., "gpu": ...}

The daemon starts this automatically (venv\\Scripts\\pythonw.exe -B clone_server.py), so players only start the game.

GPU choice works on any PC: it picks the strongest GPU torch can see (NVIDIA via CUDA, AMD via ROCm), so a
discrete card always wins over a CPU's built-in graphics; with no usable GPU it runs on the CPU.
Overrides: --device cpu|cuda, --gpu-index N, or the XTTS_DEVICE / XTTS_GPU_INDEX environment variables.

The XTTS v2 model is under the Coqui Public Model License (CPML, non-commercial). Each player accepts it themselves
when they run setup_voice.py, which writes LICENSE_ACCEPTED.txt; without that file the server will not download or
load the model.
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG_PATH = HERE / "clone_server.log"
LICENSE_MARKER = HERE / "LICENSE_ACCEPTED.txt"
MODEL_NAME = "tts_models/multilingual/multi-dataset/xtts_v2"
SAMPLE_RATE = 24000
XTTS_LANGS = {"en", "es", "fr", "de", "it", "pt", "pl", "tr", "ru", "nl", "cs", "ar", "zh-cn", "ja", "hu", "ko", "hi"}
MAX_CHUNK_CHARS = 220  # XTTS quality drops on very long single inputs
# At 1.0 XTTS copies the slow, dramatic pace of Morrowind's voice actors (~135 words/min); 1.15 gives a natural
# ~170-180 words/min. The mod sends its VOICE_SPEED setting with each request; this is only the fallback.
DEFAULT_SPEED = 1.15

# Voices the mod may ask for that have no clip of their own: use the closest race voice instead.
FALLBACK_VOICES = {
    "mw_vampire": "mw_dunmer_m",
    "mw_ordinator": "mw_dunmer_m",
    "mw_werewolf": "mw_nord_m",
    "mw_ascended_sleeper": "mw_dunmer_m",
}
# Voice-name prefix -> that game's everyday voice, used when a requested voice has no clip.
GAME_DEFAULT_VOICE = {"mw": "mw_dunmer", "ob": "ob_imperial"}

log = logging.getLogger("clone_server")


def _setup_logging() -> None:
    logging.basicConfig(
        filename=str(LOG_PATH),
        filemode="w",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )


def install_audio_shims() -> None:
    """Read reference clips with soundfile instead of torchcodec.

    coqui-tts refuses to import on PyTorch 2.9+ unless torchcodec is installed, and torchcodec on Windows also
    needs separate FFmpeg DLLs. XTTS only reads audio in one place (the reference clip, plain 16-bit WAV here),
    so a soundfile loader does the same job with no FFmpeg setup on anyone's PC.
    """
    import importlib.machinery
    import importlib.util
    import types

    # Show a placeholder only for coqui's one import-time check, then remove it again so transformers and
    # torchaudio still see torchcodec as absent (transformers reads package metadata a placeholder lacks).
    added = False
    if importlib.util.find_spec("torchcodec") is None:
        shim = types.ModuleType("torchcodec")
        shim.__spec__ = importlib.machinery.ModuleSpec("torchcodec", None)
        sys.modules["torchcodec"] = shim
        added = True
    try:
        import TTS  # noqa: F401 - runs coqui's torchcodec check while the placeholder is present
    finally:
        if added:
            sys.modules.pop("torchcodec", None)

    import soundfile as sf
    import torch
    import torchaudio
    from TTS.tts.models import xtts

    def load_audio(audiopath, sampling_rate):  # same contract as TTS.tts.models.xtts.load_audio
        data, sr = sf.read(str(audiopath), dtype="float32", always_2d=True)
        audio = torch.from_numpy(data.T.copy())
        if audio.size(0) != 1:
            audio = torch.mean(audio, dim=0, keepdim=True)
        if sr != sampling_rate:
            audio = torchaudio.functional.resample(audio, sr, sampling_rate)
        return audio.clip_(-1, 1)

    xtts.load_audio = load_audio


def pick_device(requested: str, gpu_index: int | None) -> tuple[str, str]:
    """('cuda:N', name) for the strongest GPU, or ('cpu', 'CPU')."""
    import torch

    if requested == "cpu" or not torch.cuda.is_available():
        return "cpu", "CPU"
    count = torch.cuda.device_count()
    if gpu_index is not None and 0 <= gpu_index < count:
        return f"cuda:{gpu_index}", torch.cuda.get_device_name(gpu_index)
    best, best_score = 0, -1.0
    for i in range(count):
        props = torch.cuda.get_device_properties(i)
        # Compute units first (a discrete card has many times more than built-in graphics), then memory.
        score = props.multi_processor_count * 1e6 + props.total_memory / 2**20
        log.info("GPU %d: %s, %d compute units, %.1f GB", i, props.name, props.multi_processor_count,
                 props.total_memory / 2**30)
        if score > best_score:
            best, best_score = i, score
    return f"cuda:{best}", torch.cuda.get_device_name(best)


def split_text(text: str) -> list[str]:
    text = " ".join(str(text or "").split())
    if len(text) <= MAX_CHUNK_CHARS:
        return [text] if text else []
    parts, cur = [], ""
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        if len(cur) + len(sentence) + 1 <= MAX_CHUNK_CHARS:
            cur = f"{cur} {sentence}".strip()
        else:
            if cur:
                parts.append(cur)
            while len(sentence) > MAX_CHUNK_CHARS:  # one very long sentence: cut at a comma or space
                cut = max(sentence.rfind(",", 0, MAX_CHUNK_CHARS), sentence.rfind(" ", 0, MAX_CHUNK_CHARS))
                cut = cut if cut > 40 else MAX_CHUNK_CHARS
                parts.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip(" ,")
            cur = sentence
    if cur:
        parts.append(cur)
    return parts


def to_wav_bytes(samples) -> bytes:
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


class VoiceEngine:
    def __init__(self, device: str, speakers_dir: Path) -> None:
        self.device = device
        self.speakers_dir = speakers_dir
        self.lock = threading.Lock()
        self.latents: dict[str, tuple] = {}
        self.model = None

    def load(self) -> None:
        if not LICENSE_MARKER.is_file():
            raise RuntimeError(
                "The XTTS v2 model license (CPML) has not been accepted on this PC. "
                "Run setup_voice.py once and accept it."
            )
        os.environ["COQUI_TOS_AGREED"] = "1"  # accepted by the player in setup_voice.py
        install_audio_shims()
        from TTS.api import TTS

        import torch

        if getattr(torch.version, "hip", None) and self.device.startswith("cuda"):
            # AMD (ROCm): MIOpen re-tunes every convolution for each new sentence length, which made the voice
            # decoder ~3x slower on an RX 9070 XT (x2.0 vs x0.64 of real time). PyTorch's own convolutions
            # avoid that. NVIDIA keeps cuDNN.
            torch.backends.cudnn.enabled = False
            log.info("AMD GPU: using PyTorch convolutions instead of MIOpen for steady speed")
        started = time.perf_counter()
        tts = TTS(MODEL_NAME, progress_bar=False).to(self.device)
        self.model = tts.synthesizer.tts_model
        log.info("XTTS v2 loaded on %s in %.1f s", self.device, time.perf_counter() - started)

    def speakers(self) -> list[str]:
        return sorted(p.stem for p in self.speakers_dir.glob("*.wav"))

    def resolve_speaker(self, requested: str) -> Path:
        raw = str(requested or "").strip()
        direct = Path(raw)
        if raw and direct.suffix.lower() == ".wav" and direct.is_file():
            return direct
        name = Path(raw).stem.lower() or "mw_dunmer_m"
        prefix = name.split("_", 1)[0]
        if prefix in ("skyrim", "fo4"):
            exact = self.speakers_dir / f"{name}.wav"
            if exact.is_file():
                return exact
            # Unvoiced creatures/animals (e.g. skyrim_crchickenvoice, fo4_crdog) use a same-game OG monster/raspy voice.
            vpart = name.split("_", 1)[1] if "_" in name else ""
            if vpart.startswith("cr"):
                cr_fallback = "skyrim_malebrute" if prefix == "skyrim" else "fo4_crsupermutant"
                for alt in (cr_fallback, "skyrim_malenord" if prefix == "skyrim" else "fo4_malerough"):
                    alt_path = self.speakers_dir / f"{alt}.wav"
                    if alt_path.is_file():
                        log.info("Creature '%s' has no dialogue folder in BSA/BA2; using same-game '%s'", name, alt)
                        return alt_path
            raise FileNotFoundError(f"Missing OG {prefix} voice clip '{name}.wav' in {self.speakers_dir}")
        gender = "f" if name.endswith("_f") else "m"
        # Stay within the same game's voices: ob_* (Oblivion) falls back to Imperial, mw_* (Morrowind) to Dunmer.
        game_default = GAME_DEFAULT_VOICE.get(prefix, "mw_dunmer")
        for cand in (name, FALLBACK_VOICES.get(name, ""), f"{game_default}_{gender}", f"{game_default}_m",
                     f"mw_dunmer_{gender}"):
            if cand and (self.speakers_dir / f"{cand}.wav").is_file():
                if cand != name:
                    log.info("No clip for '%s'; using '%s'", name, cand)
                return self.speakers_dir / f"{cand}.wav"
        any_clip = next(iter(sorted(self.speakers_dir.glob("*.wav"))), None)
        if any_clip is None:
            raise FileNotFoundError(f"no voice clips in {self.speakers_dir}")
        return any_clip

    def _latents_for(self, clip: Path, prefix: str = "") -> tuple:
        key = str(clip).lower()
        cached = self.latents.get(key)
        if cached is None:
            if prefix in ("skyrim", "fo4"):
                cached = self.model.get_conditioning_latents(
                    audio_path=[str(clip)],
                    max_ref_length=30,
                    gpt_cond_len=24,
                    gpt_cond_chunk_len=4,
                )
            else:
                cached = self.model.get_conditioning_latents(audio_path=[str(clip)])
            self.latents[key] = cached
        return cached

    def synthesize(self, text: str, speaker: str, language: str, speed: float | None = None) -> bytes:
        import numpy as np
        import torch

        prefix = Path(str(speaker or "").strip()).stem.lower().split("_", 1)[0]
        default_spd = 1.0 if prefix in ("skyrim", "fo4") else DEFAULT_SPEED
        try:
            speed = float(speed if speed is not None else os.environ.get("XTTS_SPEED", default_spd))
        except (TypeError, ValueError):
            speed = default_spd
        speed = min(max(speed, 0.5), 2.0)
        with torch.inference_mode():
            return self._synthesize(text, speaker, language, np, speed, prefix)

    def _synthesize(self, text: str, speaker: str, language: str, np, speed: float, prefix: str = "") -> bytes:

        lang = str(language or "en").strip().lower()
        lang = "zh-cn" if lang.startswith("zh") else lang
        if lang not in XTTS_LANGS:
            lang = "en"
        chunks = split_text(text)
        if not chunks:
            return to_wav_bytes(np.zeros(int(SAMPLE_RATE * 0.05), dtype=np.float32))
        clip = self.resolve_speaker(speaker)
        temp = 0.50 if prefix in ("skyrim", "fo4") else 0.7
        top_p = 0.80 if prefix in ("skyrim", "fo4") else 0.85
        with self.lock:
            gpt_cond_latent, speaker_embedding = self._latents_for(clip, prefix)
            pieces = []
            for chunk in chunks:
                out = self.model.inference(
                    chunk,
                    lang,
                    gpt_cond_latent,
                    speaker_embedding,
                    temperature=temp,
                    top_p=top_p,
                    speed=speed,
                )
                pieces.append(np.asarray(out["wav"], dtype=np.float32))
                pieces.append(np.zeros(int(SAMPLE_RATE * 0.12), dtype=np.float32))
        return to_wav_bytes(np.concatenate(pieces[:-1]))


ENGINE: VoiceEngine | None = None
STATUS = {"status": "loading", "device": "", "gpu": ""}
# The HTTP port opens before the XTTS model and its first GPU kernels are
# ready. Keep that distinction visible: an open port must not make the game
# queue a real line against the cold model and then time out.
MODEL_READY = threading.Event()
LOADING_WAIT_SECONDS = 120.0


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?", 1)[0].rstrip("/")
        if path in ("", "/docs", "/status"):
            self._json(200, STATUS)
        elif path in ("/speakers_list", "/speakers"):
            names = ENGINE.speakers() if ENGINE else []
            self._json(200, names if path == "/speakers_list" else [{"name": n} for n in names])
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        if self.path.split("?", 1)[0].rstrip("/") != "/tts_to_audio":
            self._json(404, {"error": "not found"})
            return
        if not MODEL_READY.is_set():
            if STATUS.get("status") == "error":
                self._json(503, {"error": "voice model failed to load"})
                return
            MODEL_READY.wait(LOADING_WAIT_SECONDS)
        if not MODEL_READY.is_set() or ENGINE is None or ENGINE.model is None or STATUS.get("status") != "ok":
            self._json(503, {"error": "voice model is still warming up"})
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
            started = time.perf_counter()
            audio = ENGINE.synthesize(req.get("text", ""), req.get("speaker_wav", ""), req.get("language", "en"),
                                      req.get("speed"))
            log.info("Voiced %d chars as '%s' in %.2f s", len(str(req.get("text", ""))), req.get("speaker_wav"),
                     time.perf_counter() - started)
            self._send(200, audio, "audio/wav")
        except Exception as exc:  # report, never crash the server
            log.exception("Synthesis failed")
            self._json(500, {"error": str(exc)})

    def log_message(self, fmt, *args) -> None:  # keep the log to our own lines
        pass


def main() -> int:
    global ENGINE
    _setup_logging()
    parser = argparse.ArgumentParser(description="Sentient Morrowind XTTS v2 voice-clone server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8021)
    parser.add_argument("--device", default=os.environ.get("XTTS_DEVICE", "auto"), choices=["auto", "cuda", "cpu"])
    parser.add_argument("--gpu-index", type=int, default=None)
    parser.add_argument("--speakers", default=os.environ.get("XTTS_SPEAKERS_DIR") or str(HERE / "speakers"))
    parser.add_argument("--download-only", action="store_true",
                        help="download and test-load the voice model, then exit (used by setup_voice.py)")
    args = parser.parse_args()
    env_index = os.environ.get("XTTS_GPU_INDEX", "").strip()
    gpu_index = args.gpu_index if args.gpu_index is not None else (int(env_index) if env_index.isdigit() else None)

    speakers_dir = Path(args.speakers)
    speakers_dir.mkdir(parents=True, exist_ok=True)
    device, gpu_name = pick_device(args.device, gpu_index)
    STATUS.update(device=device, gpu=gpu_name)
    log.info("Using %s (%s); voice clips from %s", device, gpu_name, speakers_dir)

    ENGINE = VoiceEngine(device, speakers_dir)
    if args.download_only:
        try:
            ENGINE.load()
        except Exception as exc:
            log.exception("Could not load XTTS v2")
            print(f"Could not load the voice model: {exc}")
            return 1
        print(f"Voice model ready on {gpu_name} ({device}).")
        return 0
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("Listening on http://%s:%d (model loading...)", args.host, args.port)
    try:
        ENGINE.load()
        STATUS["status"] = "warming"
        # Warm up the GPU kernels so the first real line isn't slow. The
        # readiness event is deliberately set only after this completes.
        if ENGINE.speakers():
            ENGINE.synthesize("Well met, outlander.", ENGINE.speakers()[0], "en")
        STATUS["status"] = "ok"
        MODEL_READY.set()
        log.info("Ready.")
    except Exception:
        STATUS["status"] = "error"
        log.exception("Could not load XTTS v2")
        return 1
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
