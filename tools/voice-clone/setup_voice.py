"""One-time setup for Sentient New Vegas's NPC voice server (XTTS v2 voice cloning).

Run once from a terminal in your Fallout New Vegas folder:
    python tools\\voice-clone\\setup_voice.py

It will:
  1. find a suitable Python (3.11-3.13; 3.12 preferred) and create tools\\voice-clone\\venv
  2. detect your graphics card and install the matching PyTorch:
       NVIDIA  -> CUDA build        AMD Radeon RX 6000/7000/9000 -> AMD ROCm build        otherwise -> CPU build
  3. install XTTS (coqui-tts) and its audio libraries
  4. ask you to accept the XTTS v2 model license (Coqui Public Model License, non-commercial)
  5. build NPC voice clips from YOUR OWN New Vegas (and, with TTW, Fallout 3) voice files (nothing from the game is shipped with the mod)
  6. download the voice model (~1.8 GB) and test-load it

After that you only start the game: the mod starts the voice server automatically.
Downloads total roughly 3-5 GB. Standard library only, so it runs with any Python 3.10+.

Options: --device nvidia|amd|cpu   --amd-arch gfx1201   --accept-license   --dry-run
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VENV = HERE / "venv"
VENV_PY = VENV / "Scripts" / "python.exe"
LICENSE_MARKER = HERE / "LICENSE_ACCEPTED.txt"
CPML_URL = "https://coqui.ai/cpml"

# AMD's Windows PyTorch build (ROCm 7.14). Tested on an RX 9070 XT (gfx1201).
AMD_INDEX = "https://repo.amd.com/rocm/whl-multi-arch/"
AMD_TORCH = "2.12.0+rocm7.14.0"
AMD_TORCHAUDIO = "2.11.0+rocm7.14.0"
NVIDIA_INDEX = "https://download.pytorch.org/whl/cu128"  # CUDA 12.8: GTX 16xx through RTX 50xx
CPU_INDEX = "https://download.pytorch.org/whl/cpu"

# Radeon model -> GPU architecture name AMD's packages use. Checked in order, so longer names come first.
AMD_ARCH_BY_MODEL = (
    ("rx 9070", "gfx1201"), ("rx 9060", "gfx1200"),
    ("rx 7900", "gfx1100"), ("rx 7800", "gfx1101"), ("rx 7700", "gfx1101"), ("rx 7600", "gfx1102"),
    ("rx 6950", "gfx1030"), ("rx 6900", "gfx1030"), ("rx 6800", "gfx1030"),
    ("rx 6750", "gfx1031"), ("rx 6700", "gfx1031"),
    ("rx 6650", "gfx1032"), ("rx 6600", "gfx1032"), ("rx 6500", "gfx1034"), ("rx 6400", "gfx1034"),
)


def say(msg: str = "") -> None:
    print(msg, flush=True)


def run(cmd: list[str], dry_run: bool) -> None:
    say("  > " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    if not dry_run:
        subprocess.run(cmd, check=True)


def gpu_names() -> list[str]:
    names: list[str] = []
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=20).stdout
            names += [n.strip() for n in out.splitlines() if n.strip()]
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            names += [n for n in display_adapters() if n not in names]
        except Exception:
            pass
    return names


def display_adapters() -> list[str]:
    """Graphics adapter names straight from Windows (EnumDisplayDevicesW)."""
    import ctypes
    from ctypes import wintypes

    class DisplayDevice(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32),
                    ("DeviceString", wintypes.WCHAR * 128), ("StateFlags", wintypes.DWORD),
                    ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]

    found: list[str] = []
    device = DisplayDevice()
    device.cb = ctypes.sizeof(device)
    index = 0
    while ctypes.windll.user32.EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
        name = device.DeviceString.strip()
        if name and name not in found:
            found.append(name)
        index += 1
    return found


def amd_arch_for(names: list[str]) -> str | None:
    for name in names:
        low = name.lower()
        if "radeon" not in low and "amd" not in low:
            continue
        for model, arch in AMD_ARCH_BY_MODEL:
            if model in low:
                return arch
    return None


def detect_device(names: list[str]) -> tuple[str, str | None]:
    """('nvidia'|'amd'|'cpu', amd_arch). A discrete card wins; built-in Radeon graphics do not count."""
    if any("nvidia" in n.lower() for n in names) and shutil.which("nvidia-smi"):
        return "nvidia", None
    arch = amd_arch_for(names)
    if arch:
        return "amd", arch
    return "cpu", None


def find_python() -> list[str] | None:
    """A Python 3.11-3.13 to build the venv with (PyTorch and XTTS do not support newer/older ones yet)."""
    if (3, 11) <= sys.version_info[:2] <= (3, 13):
        return [sys.executable]
    if shutil.which("py"):
        for ver in ("3.12", "3.13", "3.11"):
            probe = subprocess.run(["py", f"-{ver}", "-c", "print('ok')"], capture_output=True, text=True)
            if probe.returncode == 0 and "ok" in probe.stdout:
                return ["py", f"-{ver}"]
    return None


def accept_license(pre_accepted: bool) -> bool:
    if LICENSE_MARKER.is_file():
        return True
    say("NPC voices use the XTTS v2 voice model by Coqui. It is free for NON-COMMERCIAL use under the")
    say(f"Coqui Public Model License (CPML): {CPML_URL}")
    say("Playing the game and sharing this free mod is non-commercial. Selling voices made with it is not.")
    if pre_accepted:
        answer = "i accept"
    else:
        try:
            answer = input('Type "I accept" to accept the license and continue: ').strip().lower()
        except EOFError:
            answer = ""
    if answer != "i accept":
        say("License not accepted, so the voice model will not be installed. Run this again any time.")
        return False
    import datetime
    LICENSE_MARKER.write_text(
        f"The player accepted the Coqui Public Model License (CPML) for the XTTS v2 voice model on "
        f"{datetime.date.today().isoformat()}. Non-commercial use only. License: {CPML_URL}\n",
        encoding="utf-8",
    )
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up Sentient New Vegas's NPC voice server")
    parser.add_argument("--device", choices=["auto", "nvidia", "amd", "cpu"], default="auto")
    parser.add_argument("--amd-arch", help="AMD GPU architecture, e.g. gfx1201 (RX 9070), gfx1100 (RX 7900)")
    parser.add_argument("--accept-license", action="store_true", help="accept the CPML without the prompt")
    parser.add_argument("--dry-run", action="store_true", help="show what would be done, change nothing")
    args = parser.parse_args()
    dry = args.dry_run

    say("=== Sentient New Vegas voice server setup ===")
    names = gpu_names()
    say("Graphics found: " + (", ".join(names) if names else "none detected"))
    device, arch = detect_device(names)
    if args.device != "auto":
        device = args.device
    if args.amd_arch:
        arch = args.amd_arch
    if device == "amd" and not arch:
        say("Could not tell which Radeon card this is; use --amd-arch (e.g. gfx1201). Falling back to CPU.")
        device = "cpu"
    say({"nvidia": "Using your NVIDIA GPU (CUDA).",
         "amd": f"Using your AMD GPU (ROCm, {arch}). Needs a recent AMD Adrenalin driver.",
         "cpu": "No supported GPU found: voices will run on the CPU (about 10 s per line)."}[device])

    if not accept_license(args.accept_license):
        return 1

    if not VENV_PY.is_file():
        base = find_python()
        if not base:
            say("Python 3.11, 3.12 or 3.13 is needed for the voice server (3.12 recommended).")
            say("Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and run this again.")
            return 1
        say("Creating the voice server's own Python environment...")
        run(base + ["-m", "venv", str(VENV)], dry)
    pip = [str(VENV_PY), "-m", "pip"]
    run(pip + ["install", "--upgrade", "pip"], dry)

    say("Installing PyTorch (the biggest download, 1-3 GB)...")
    if device == "amd":
        run(pip + ["install", "--index-url", AMD_INDEX, "--extra-index-url", "https://pypi.org/simple",
                   f"torch[device-{arch}]=={AMD_TORCH}", f"torchaudio=={AMD_TORCHAUDIO}"], dry)
    else:
        run(pip + ["install", "--index-url", NVIDIA_INDEX if device == "nvidia" else CPU_INDEX,
                   "torch", "torchaudio"], dry)

    # Pin whatever torch was installed so XTTS's dependencies can never swap it for another build.
    constraints = HERE / "constraints.txt"
    if not dry:
        frozen = subprocess.run(pip + ["freeze"], capture_output=True, text=True, check=True).stdout
        pins = [ln for ln in frozen.splitlines() if ln.lower().startswith(("torch==", "torchaudio=="))]
        constraints.write_text("\n".join(pins + ["transformers>=4.57,<5"]) + "\n", encoding="utf-8")
    say("Installing XTTS and audio libraries...")
    run(pip + ["install", "-c", str(constraints), "coqui-tts", "soundfile", "numpy", "scipy", "six",
               "transformers>=4.57,<5"], dry)

    say("Building NPC voice clips from your New Vegas voice files...")
    run([str(VENV_PY), str(HERE / "build_voices_fallout.py")], dry)

    say("Downloading and test-loading the voice model (~1.8 GB)...")
    run([str(VENV_PY), str(HERE / "clone_server.py"), "--download-only"], dry)

    say()
    say("Done! Make sure VOICE_OUTPUT_ENABLED=true in your .env (or switch on 'Spoken NPC voices' in the")
    say("Web Control Panel). From now on just start the game: the voice server starts by itself.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as exc:
        print(f"\nA setup step failed (exit code {exc.returncode}). Scroll up for the error, fix it, and run this again.")
        sys.exit(exc.returncode or 1)
