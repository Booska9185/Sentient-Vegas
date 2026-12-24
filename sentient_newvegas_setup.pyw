"""Nexus-safe first-run installer for Sentient Vegas (ported from Sentient Morrowind 4.2).

A Python source helper (no bundled executable). Mod Organizer 2 / Vortex users: install the archive as a mod, then
double-click this file from the mod's folder; it copies the Sentient files into your real Fallout New Vegas folder
(where FalloutNV.exe is), because the AI writes its memories there. It never replaces saves or your existing
settings. It downloads nothing unless you tick an optional part (see sentient_components.py for the exact,
SHA-256-pinned official sources).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import sentient_components

try:
    import sentient_oneclick
except ImportError:  # an older download without the one-click kit
    sentient_oneclick = None


PACKAGE_ROOT = Path(__file__).resolve().parent
GAME_KEY = "newvegas"
CONFIG_NAME = ".sentient_launcher.json"
PRESERVE_RELATIVE = {
    Path(".env"),
    Path(".sentient_launcher.json"),
    Path("daemon_ready.json"),
    Path("daemon_debug.log"),
    Path("daemon_debug.log.old"),
    Path("Data/NVSE/Plugins/Sentient/actor_names.json"),
    Path("Data/NVSE/Plugins/Sentient/config/gameplay.json"),
    Path("Data/NVSE/Plugins/Sentient/config/hotkeys.json"),
}


def release_files() -> list[Path]:
    """Only files listed in the release manifest are ever copied (never game files)."""
    manifest = PACKAGE_ROOT / "release_manifest.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        result = []
        for entry in payload.get("files", []):
            relative = Path(str(entry))
            if relative.is_absolute() or ".." in relative.parts:
                continue
            result.append(relative)
        if result and Path("release_manifest.json") not in result:
            result.append(Path("release_manifest.json"))
        return result
    except (OSError, ValueError, AttributeError):
        return []


def default_game_root() -> Path:
    """Prefer a nearby real New Vegas folder when the archive was extracted elsewhere (e.g. an MO2 mod folder)."""
    candidates = [PACKAGE_ROOT, PACKAGE_ROOT.parent, PACKAGE_ROOT.parent.parent]
    for env_key in ("ProgramFiles(x86)", "ProgramFiles"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Steam" / "steamapps" / "common" / "Fallout New Vegas")
            candidates.append(Path(base) / "GOG Galaxy" / "Games" / "Fallout New Vegas")
    for candidate in candidates:
        if (candidate / "FalloutNV.exe").is_file():
            return candidate
    return PACKAGE_ROOT


def copy_package(destination: Path) -> tuple[int, int]:
    files = release_files()
    lore_files = [relative for relative in files if relative.parts[:1] == ("sentient_data",)]
    if Path("sentient_data/esm_npc_canon.json") not in lore_files:
        raise OSError("Sentient's release manifest is missing or incomplete. Reinstall the full ZIP in your mod "
                      "manager, then run sentient_newvegas_setup.pyw from the installed mod folder.")

    # The daemon runs outside the mod manager. Put its lore tables in the real game folder,
    # whether the mod manager kept sentient_data at the root or under Data.
    lore_sources: dict[Path, Path] = {}
    missing_lore = []
    for relative in lore_files:
        source = PACKAGE_ROOT / relative
        if not source.is_file():
            source = PACKAGE_ROOT / "Data" / relative
        if source.is_file():
            lore_sources[relative] = source
        else:
            missing_lore.append(relative.as_posix())
    if missing_lore:
        raise OSError("Sentient lore files are missing from the installed mod. Reinstall the full ZIP, then run "
                      "sentient_newvegas_setup.pyw again.\n\n" + "\n".join(missing_lore))

    destination.mkdir(parents=True, exist_ok=True)
    copied = preserved = 0
    for relative in files:
        source = lore_sources.get(relative, PACKAGE_ROOT / relative)
        if not source.is_file():
            continue
        target = destination / relative
        if source.resolve() == target.resolve():
            continue
        if relative in PRESERVE_RELATIVE and target.exists():
            preserved += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        copied += 1
    return copied, preserved


class SetupWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Sentient Vegas Setup")
        self.root.resizable(False, False)
        self.destination = tk.StringVar(value=str(default_game_root()))
        self.status = tk.StringVar(value="Choose your Fallout New Vegas folder (the one with FalloutNV.exe), then install.")

        frame = ttk.Frame(root, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Sentient Vegas", font=("Segoe UI", 15, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(frame, text="This copies only Sentient files. It never replaces saves or your existing settings.",
                  wraplength=500).grid(row=1, column=0, columnspan=3, pady=(4, 14), sticky="w")
        ttk.Label(frame, text="Fallout New Vegas folder:").grid(row=2, column=0, sticky="w")
        ttk.Entry(frame, textvariable=self.destination, width=58).grid(row=3, column=0, columnspan=2, sticky="ew")
        ttk.Button(frame, text="Browse...", command=self.browse).grid(row=3, column=2, padx=(8, 0))
        self.parts = sentient_components.ComponentsPanel(frame, row=4)
        ttk.Label(frame, textvariable=self.status, wraplength=500).grid(row=5, column=0, columnspan=3, pady=(12, 12), sticky="w")
        self.install_button = ttk.Button(frame, text="Install everything", command=self.install)
        self.install_button.grid(row=6, column=0, columnspan=3, sticky="ew")

    def browse(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.destination.get() or str(PACKAGE_ROOT))
        if chosen:
            self.destination.set(chosen)

    def install(self) -> None:
        destination = Path(self.destination.get().strip().strip('"')).expanduser()
        if not (destination / "FalloutNV.exe").is_file():
            if not messagebox.askyesno("Check the game path", "FalloutNV.exe was not found there. Install the files anyway?"):
                return
        if not (destination / "nvse_loader.exe").is_file() and not (destination / "Data" / "NVSE" / "Plugins").is_dir():
            messagebox.showwarning("xNVSE needed", "xNVSE does not look installed in this folder. Sentient needs xNVSE 6.x.")
        try:
            copied, preserved = copy_package(destination)
            if not (destination / CONFIG_NAME).exists():
                (destination / CONFIG_NAME).write_text(json.dumps({"install_root": str(destination)}, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("Installation failed", str(exc))
            return
        self.status.set(f"Installed {copied} files; preserved {preserved} user/runtime files. Installing the ticked parts...")
        self.install_button.configure(state="disabled")
        if sentient_oneclick is not None:
            try:
                sentient_oneclick.unpack_runtime(PACKAGE_ROOT, self.parts.log)
            except (OSError, ValueError) as exc:
                self.parts.log(f"The private Python could not be unpacked: {exc}")

        def finished(failed: list[str]) -> None:
            self.install_button.configure(state="normal")
            note = f" These parts failed and can be retried: {', '.join(failed)}." if failed else ""
            if sentient_oneclick is None:
                self.status.set(f"Installed {copied} files; preserved {preserved} user/runtime files.{note} "
                                "Enable Sentient.esp in your load order.")
                if messagebox.askyesno("Sentient Vegas is ready", "Installation is complete. Open the Sentient launcher now?"):
                    launcher = destination / "sentient_newvegas_launcher.pyw"
                    if launcher.is_file():
                        os.startfile(str(launcher))
                return
            cfg = sentient_oneclick.GAMES[GAME_KEY]
            shortcut = ""
            try:
                sentient_oneclick.play_shortcut(cfg, destination)
                shortcut = f" Your desktop now has 'Play {cfg['title']}'."
            except Exception as exc:
                self.parts.log(f"Desktop shortcut: {exc}")
            problems = sentient_oneclick.install_checks(cfg, destination, PACKAGE_ROOT)
            self.status.set(f"Installed {copied} files; preserved {preserved} user/runtime files.{note}{shortcut}")
            if problems:
                messagebox.showwarning("Almost there", "Fix these, then play:\n\n- " + "\n- ".join(problems))
                return
            if messagebox.askyesno(f"{cfg['title']} is ready",
                                   f"Everything is installed.{shortcut}\n\nPlay now? (starts LM Studio, the AI and the game)"):
                pythonw, flags = sentient_oneclick.resolve_python(windowed=True)
                launcher = destination / cfg["launcher"]
                if launcher.is_file():
                    subprocess.Popen([str(pythonw), *flags, str(launcher), "--play"], cwd=str(destination))
                    self.root.destroy()

        self.parts.run(destination, finished)


if __name__ == "__main__":
    app = tk.Tk()
    SetupWindow(app)
    app.mainloop()
