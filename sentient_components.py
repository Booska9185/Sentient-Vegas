"""Optional parts that Sentient's setup window installs in one click.

Nothing here runs unless the player ticks a box and presses Install. Every download comes from the project's
official source, is pinned to an exact file, and is checked against its SHA-256 before it is used:

  * Python packages numpy + soundfile (NPC voice audio)            -> pip, from PyPI
  * whisper.cpp speech recognition (MIT) + Whisper model (MIT)      -> github.com/ggml-org, huggingface.co/ggerganov
  * Silero voice-activity model (MIT)                               -> huggingface.co/ggml-org
  * NPC voice server (XTTS v2, Coqui Public Model License)          -> opens tools\\voice-clone\\setup_voice.py in a
    console window, which asks the player to accept that license itself

Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

USER_AGENT = "Sentient-setup/1.1"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

WHISPER_RELEASE = "https://github.com/ggml-org/whisper.cpp/releases/download/b5907/"  # whisper.cpp v1.9.6 binaries
WHISPER_MODELS = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
VAD_MODELS = "https://huggingface.co/ggml-org/whisper-vad/resolve/main/"

# (url, file name, size in bytes, sha256)
WHISPER_ZIP = {
    "nvidia": (WHISPER_RELEASE + "whisper-bin-win-cuda-12.4.0-x64.zip", "whisper-bin-win-cuda-12.4.0-x64.zip",
               735571214, "34f872ce724ca1ff0a4afca481853e5ee74250f8cb22153e499f953562846039"),
    "cpu": (WHISPER_RELEASE + "whisper-blas-bin-x64.zip", "whisper-blas-bin-x64.zip",
            21955392, "98a4691eb23a3a2afe91b0773bea5b2b4bcd5e7432a49e588724e84268711f11"),
}
WHISPER_MODEL = {
    "nvidia": (WHISPER_MODELS + "ggml-large-v3-turbo-q8_0.bin", "ggml-large-v3-turbo-q8_0.bin",
               874188075, "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1"),
    "cpu": (WHISPER_MODELS + "ggml-base.en.bin", "ggml-base.en.bin",
            147964211, "a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002"),
}
VAD_MODEL = (VAD_MODELS + "ggml-silero-v6.2.0.bin", "ggml-silero-v6.2.0.bin",
             885098, "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987")

Log = Callable[[str], None]


def console_python() -> str:
    """Sentient's private Python when it is unpacked, else python.exe next to the running interpreter."""
    try:
        import sentient_oneclick
        private = sentient_oneclick.runtime_python()
        if private:
            return str(private)
    except ImportError:
        pass
    exe = Path(sys.executable)
    candidate = exe.with_name("python.exe")
    return str(candidate if candidate.is_file() else exe)


def has_nvidia() -> bool:
    return shutil.which("nvidia-smi") is not None


def whisper_flavor() -> str:
    return "nvidia" if has_nvidia() else "cpu"


def whisper_installed(game_root: Path) -> bool:
    base = game_root / "tools" / "whisper"
    exe = any((base / sub / "whisper-server.exe").is_file() for sub in ("Release", "bin", "."))
    models = base / "models"
    model = models.is_dir() and any(p.name.startswith("ggml-") and "silero" not in p.name for p in models.glob("*.bin"))
    return exe and model


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(spec: tuple[str, str, int, str], folder: Path, log: Log) -> Path:
    """Download one pinned file into folder, verify size + SHA-256, return its path (reuses a verified copy)."""
    url, name, size, sha = spec
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if target.is_file() and target.stat().st_size == size and _sha256(target) == sha:
        log(f"Already downloaded: {name}")
        return target
    part = folder / (name + ".part")
    log(f"Downloading {name} ({size / 1e6:.0f} MB) from {url.split('/')[2]} ...")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    done = 0
    next_report = 0.0
    with urllib.request.urlopen(request, timeout=60) as response, part.open("wb") as out:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if size and done / size >= next_report:
                log(f"  {name}: {min(100, int(done * 100 / size))}%")
                next_report += 0.1
    if done != size or digest.hexdigest() != sha:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{name} failed its integrity check (size {done}, expected {size}); nothing was installed.")
    os.replace(part, target)
    log(f"Verified {name} (SHA-256 OK)")
    return target


def install_whisper(game_root: Path, log: Log) -> None:
    """whisper.cpp server + model into <game>\\tools\\whisper (where Sentient's main.py looks)."""
    flavor = whisper_flavor()
    base = game_root / "tools" / "whisper"
    log("Speech recognition: " + ("NVIDIA GPU build (CUDA 12.4)" if flavor == "nvidia" else "CPU build (works on any PC)"))
    archive = download(WHISPER_ZIP[flavor], base / "downloads", log)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            parts = Path(member.filename).parts
            if member.is_dir() or not parts or ".." in parts or Path(member.filename).is_absolute():
                continue
            destination = base.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as source, destination.open("wb") as out:
                shutil.copyfileobj(source, out)
    archive.unlink(missing_ok=True)
    log("Extracted whisper-server to tools\\whisper\\Release")
    download(WHISPER_MODEL[flavor], base / "models", log)
    download(VAD_MODEL, base / "models", log)
    log("Speech recognition is ready. Sentient starts it by itself.")


def install_python_packages(log: Log) -> None:
    log("Installing Python packages numpy + soundfile (NPC voice audio) from PyPI ...")
    try:
        import sentient_oneclick
    except ImportError:
        sentient_oneclick = None
    if sentient_oneclick is not None:
        sentient_oneclick.pip_install(console_python(), ["numpy", "soundfile"], log)
        log("Python packages are ready.")
        return
    result = subprocess.run([console_python(), "-m", "pip", "install", "--user", "--upgrade", "numpy", "soundfile"],
                            capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
    tail = (result.stdout + result.stderr).strip().splitlines()[-3:]
    for line in tail:
        log("  " + line)
    if result.returncode != 0:
        raise RuntimeError("pip could not install numpy/soundfile (see above).")
    log("Python packages are ready.")


def start_voice_setup(game_root: Path, log: Log) -> None:
    script = game_root / "tools" / "voice-clone" / "setup_voice.py"
    if not script.is_file():
        raise RuntimeError(f"{script} is missing; install the files first.")
    subprocess.Popen([console_python(), str(script)], cwd=str(game_root), creationflags=CREATE_NEW_CONSOLE)
    log("NPC voice setup opened in its own window (3-5 GB, about 10-30 minutes). Follow it to the end.")


def lm_studio_models(url: str = "http://127.0.0.1:1234/v1") -> list[str] | None:
    """Model ids the local LM Studio server offers, or None when it is not running."""
    try:
        request = urllib.request.Request(url.rstrip("/") + "/models", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        return [str(m.get("id")) for m in payload.get("data", []) if m.get("id")]
    except Exception:
        return None


class ComponentsPanel:
    """Tick-box panel for the setup window. run() installs the ticked parts on a background thread."""

    def __init__(self, parent, row: int, columnspan: int = 3) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._tk = tk
        self.parent = parent
        frame = ttk.LabelFrame(parent, text="Also install (one click, downloads only what you tick)", padding=10)
        frame.grid(row=row, column=0, columnspan=columnspan, sticky="ew", pady=(10, 4))
        flavor = whisper_flavor()
        size = "1.6 GB, NVIDIA GPU" if flavor == "nvidia" else "170 MB, CPU"
        self.packages = tk.BooleanVar(value=True)
        self.whisper = tk.BooleanVar(value=True)
        self.voices = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text="Python audio packages numpy + soundfile (needed for NPC voices, 40 MB)",
                        variable=self.packages).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(frame, text=f"Speech recognition: whisper.cpp + Whisper model ({size}, needed for the microphone)",
                        variable=self.whisper).grid(row=1, column=0, sticky="w")
        ttk.Checkbutton(frame, text="NPC voices cloned from your own game files (opens the voice setup, 3-5 GB)",
                        variable=self.voices).grid(row=2, column=0, sticky="w")
        self.ai = tk.BooleanVar(value=True)
        ttk.Checkbutton(frame, text="AI model: LM Studio (free, installed if missing) + google/gemma-4-12b-qat "
                                    "(about 8 GB; skipped when a cloud key is set in .env)",
                        variable=self.ai).grid(row=3, column=0, sticky="w")
        self.text = tk.Text(frame, height=7, width=74, state="disabled", wrap="word")
        self.text.grid(row=4, column=0, sticky="ew", pady=(6, 0))

    def log(self, message: str) -> None:
        def write() -> None:
            self.text.configure(state="normal")
            self.text.insert("end", message + "\n")
            self.text.see("end")
            self.text.configure(state="disabled")
        self.parent.after(0, write)

    def run(self, game_root: Path, on_done: Callable[[list[str]], None]) -> None:
        jobs: list[tuple[str, Callable[[], None]]] = []
        if self.packages.get():
            jobs.append(("Python packages", lambda: install_python_packages(self.log)))
        if self.whisper.get():
            if whisper_installed(game_root):
                self.log("Speech recognition is already installed in tools\\whisper.")
            else:
                jobs.append(("Speech recognition", lambda: install_whisper(game_root, self.log)))
        if self.voices.get():
            jobs.append(("NPC voices", lambda: start_voice_setup(game_root, self.log)))
        if self.ai.get():
            try:
                import sentient_oneclick
                jobs.append(("AI model", lambda: sentient_oneclick.install_ai(game_root, self.log)))
            except ImportError:
                self.log("AI model: install LM Studio from https://lmstudio.ai and download google/gemma-4-12b-qat.")

        def work() -> None:
            failed: list[str] = []
            for name, job in jobs:
                try:
                    job()
                except Exception as exc:  # report and keep going: every part is optional
                    failed.append(name)
                    self.log(f"{name} failed: {exc}")
            self.parent.after(0, lambda: on_done(failed))

        threading.Thread(target=work, daemon=True).start()
