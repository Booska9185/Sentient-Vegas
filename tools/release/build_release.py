"""Build the Sentient New Vegas Nexus archive (release/Sentient_New_Vegas_<version>.zip).

Stages an explicit allowlist into release/Sentient New Vegas <version>/, writes release_manifest.json, checks
that the staged Python imports on its own (no dev-only modules), and zips it. Never packs .env, logs, saves,
worlds, databases, decompiled files, game archives or voice clips (those are built on the player's PC).

    "C:\\Program Files\\Python311\\python.exe" tools\\release\\build_release.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

VERSION = "1.1.2"
NAME = "Sentient Vegas"
ROOT = Path(__file__).resolve().parents[2]            # Fallout New Vegas
WORKSPACE = ROOT.parent                               # BETHESDA MODDING
SHARED_VOICE = WORKSPACE / "tools" / "voice-clone"
RELEASE_DIR = ROOT / "release"
STAGE = RELEASE_DIR / NAME
ZIP_PATH = RELEASE_DIR / f"Sentient Vegas-{VERSION}-Nexus.zip"

FORBIDDEN_SUFFIXES = (".log", ".db", ".db-wal", ".db-shm", ".pdb", ".exe", ".bsa", ".esm", ".bak", ".tmp", ".pyc", ".wav", ".ogg", ".lip")
FORBIDDEN_PARTS = {"__pycache__", "decompiled", "worlds", "saves", "logs", ".env", "speakers", "venv"}
ALLOWED_BINARIES = {"Data/NVSE/Plugins/FalloutNVAIChat.dll", "Data/Sentient.esp"}

ROOT_FILES = [
    "main.py", "game_ipc.py", "game_memory.py", "prompt_generator.py", "voice_adapter.py", "fnv_lip.py", "fo3_lip.py",
    "fnv_target_descriptor.py", "env_template.txt", "README_INSTALL.txt", "sentient_components.py",
    "sentient_newvegas_setup.pyw", "sentient_newvegas_launcher.pyw",
]
PACKAGES = ["sentient_core", "voice_core", "fallout3_adapters"]


def sources() -> dict[str, Path]:
    """published path -> source file"""
    out: dict[str, Path] = {}
    for rel in ROOT_FILES:
        out[rel] = ROOT / rel
    for pkg in PACKAGES:
        for f in sorted((ROOT / pkg).glob("*.py")):
            out[f"{pkg}/{f.name}"] = f
    out["sentient_core/panel.html"] = ROOT / "sentient_core" / "panel.html"
    for f in sorted((ROOT / "sentient_data").iterdir()):
        if f.suffix in (".json", ".csv"):
            out[f"sentient_data/{f.name}"] = f
    out["fomod/ModuleConfig.xml"] = ROOT / "fomod" / "ModuleConfig.xml"
    out["fomod/info.xml"] = ROOT / "fomod" / "info.xml"
    out["Data/Sentient.esp"] = ROOT / "Data" / "Sentient.esp"
    # The DLL the player tested, plus version information (src/FalloutNVAIChat/build-release; code bytes identical).
    out["Data/NVSE/Plugins/FalloutNVAIChat.dll"] = ROOT / "src" / "FalloutNVAIChat" / "build-release" / "FalloutNVAIChat.dll"
    out["tools/voice-clone/setup_voice.py"] = ROOT / "tools" / "release" / "voice-clone" / "setup_voice.py"
    out["tools/voice-clone/README_VOICE.txt"] = ROOT / "tools" / "release" / "voice-clone" / "README_VOICE.txt"
    for name in ("build_voices_fallout.py", "build_voices_creation.py", "clone_server.py"):
        out[f"tools/voice-clone/{name}"] = SHARED_VOICE / name
    return out


def check_allowed(rel: str) -> None:
    parts = set(Path(rel).parts)
    if rel not in ALLOWED_BINARIES and (rel.lower().endswith(FORBIDDEN_SUFFIXES) or parts & FORBIDDEN_PARTS):
        raise SystemExit(f"refusing to pack {rel}")


def main() -> int:
    files = sources()
    missing = [f"{rel} <- {src}" for rel, src in files.items() if not src.is_file()]
    if missing:
        raise SystemExit("missing release files:\n  " + "\n  ".join(missing))
    if STAGE.exists():
        shutil.rmtree(STAGE)
    for rel, src in files.items():
        check_allowed(rel)
        dst = STAGE / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if rel.endswith(".py"):
            # Drop developer-machine paths (e.g. the dev PC's Oblivion lip-model folder) from shipped source.
            text = dst.read_text(encoding="utf-8")
            lines = [ln for ln in text.splitlines(keepends=True) if "BETHESDA MODDING" not in ln]
            if len(lines) != len(text.splitlines(keepends=True)):
                dst.write_text("".join(lines), encoding="utf-8")
    # No hotkeys.json in the archive: the DLL defaults to F6/F7/F8/F10/Y/N, and under MO2 a packaged copy would
    # shadow the one the Control Panel writes to the real Data folder.
    (STAGE / "VERSION.txt").write_text(f"Sentient Vegas {VERSION}\n", encoding="utf-8")
    (STAGE / "package.json").write_text(
        json.dumps({"name": "Sentient Vegas", "version": VERSION, "game": "Fallout New Vegas"}, indent=2) + "\n",
        encoding="utf-8",
    )
    (STAGE / "RELEASE_NOTES.txt").write_text(
        "Sentient Vegas 1.1.2\n"
        "Fallout New Vegas 1.4.0.525 + xNVSE\n\n"
        "Creature speech is on by default. Dogs, radroaches, bighorners, securitrons, and every other creature "
        "speak English with human NPCs. The Settings tab toggle is CREATURE_SPEECH: all (on), sentient, or none. "
        "It is stored in the game .env and in Data/NVSE/Plugins/Sentient/config/gameplay.json. "
        "sentient_core/dm_director.py reads the same switch.\n\n"
        "Conversations run about six lines. The player can cut in. NPCs already within earshot talk in place, "
        "including anyone sitting or working. Only a far NPC in the same interior walks over. The anchor keeps "
        "its pose. Dead and sleeping NPCs stay out. Combat banter does not take over AI. If a walker is stuck, "
        "the scene is logged and dropped, and that pair waits before trying again.\n\n"
        "3D voice: generated lines play from the speaking NPC, so direction and level follow them as you turn or move.\n\n"
        "F7 opens and closes the microphone once per press and does not open a menu. "
        "The first time an NPC answers, they say their own name. Animals speak real English sentences. "
        "Creature speech can be turned off in Settings.\n\n"
        "The control panel uses the burnt-orange desert look, with New Vegas dirt, grime, dust, and concrete.\n",
        encoding="utf-8",
    )
    published = sorted(str(p.relative_to(STAGE)).replace("\\", "/") for p in STAGE.rglob("*") if p.is_file())
    published.append("release_manifest.json")
    (STAGE / "release_manifest.json").write_text(
        json.dumps({"format": 1, "name": "Sentient Vegas", "version": VERSION, "files": sorted(published)}, indent=2) + "\n",
        encoding="utf-8",
    )

    # The staged app must import on its own: no dev-only modules, no missing files.
    probe = subprocess.run([sys.executable, "-B", "-c", "import main, sentient_core.web_panel, sentient_core.gameplay, voice_adapter; print('IMPORT_OK')"],
                           cwd=str(STAGE), capture_output=True, text=True, timeout=120)
    if "IMPORT_OK" not in probe.stdout:
        raise SystemExit("staged app failed to import:\n" + probe.stdout[-2000:] + probe.stderr[-2000:])
    # Importing creates runtime files (voice slots, caches): keep only what the manifest lists.
    keep = set(published)
    for p in sorted(STAGE.rglob("*"), reverse=True):
        rel = str(p.relative_to(STAGE)).replace("\\", "/")
        if p.is_file() and rel not in keep:
            p.unlink()
        elif p.is_dir() and not any(p.iterdir()):
            p.rmdir()

    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    count = 0
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in sorted(STAGE.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(STAGE)).replace("\\", "/")
                if rel not in ("release_manifest.json", "VERSION.txt"):
                    check_allowed(rel)
                zf.write(p, rel)
                count += 1
    print(f"{NAME}: {count} files, {ZIP_PATH.stat().st_size / 1e6:.1f} MB -> {ZIP_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
