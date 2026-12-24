"""Simple one-click local launcher for Sentient Vegas (ported from Sentient Morrowind 4.2).

Starts the AI (main.py) and opens the Web Control Panel. Then start the game the way you always do:
Mod Organizer 2 / Vortex users launch NVSE from their mod manager; manual installs can use the
"Start New Vegas (NVSE)" button, which runs nvse_loader.exe from the game folder.
Local-only Python source: it never downloads anything.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, ttk

try:
    import sentient_oneclick
except ImportError:  # an older download without the one-click kit
    sentient_oneclick = None


SCRIPT_ROOT = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_ROOT / ".sentient_launcher.json"
READY_PATH_NAME = "daemon_ready.json"
READY_CONTRACT = "sentient_falloutnv.daemon_ready.v1"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GAME_KEY = "newvegas"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"install_root": str(SCRIPT_ROOT)}


class LauncherWindow:
    def __init__(self, root_window: tk.Tk) -> None:
        self.window = root_window
        self.window.title("Sentient Vegas")
        self.window.resizable(False, False)
        self.config = load_config()
        self.install_root = Path(self.config.get("install_root") or SCRIPT_ROOT).expanduser()
        self.status = tk.StringVar(value="Press Start the AI: it starts LM Studio's server and the model for you.")
        self.autoplay = "--play" in sys.argv[1:]
        self.daemon = None
        self.panel_url = "http://127.0.0.1:50008"

        frame = ttk.Frame(root_window, padding=16)
        frame.grid(sticky="nsew")
        ttk.Label(frame, text="Sentient Vegas", font=("Segoe UI", 15, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(frame, text=f"Game folder: {self.install_root}", wraplength=520).grid(row=1, column=0, pady=(4, 12), sticky="w")
        ttk.Label(frame, textvariable=self.status, wraplength=520).grid(row=2, column=0, pady=(0, 12), sticky="w")
        self.start_button = ttk.Button(frame, text="Start the AI", command=self.start)
        self.start_button.grid(row=3, column=0, sticky="ew")
        self.game_button = ttk.Button(frame, text="Start New Vegas", command=self.start_game)
        self.game_button.grid(row=4, column=0, pady=(8, 0), sticky="ew")
        ttk.Button(frame, text="Open Control Panel", command=lambda: webbrowser.open(self.panel_url)).grid(
            row=5, column=0, pady=(8, 0), sticky="ew"
        )
        ttk.Label(
            frame,
            text="Mod Organizer 2 users: Start New Vegas runs NVSE through MO2, so your mods load.",
            wraplength=520,
            foreground="#666",
        ).grid(row=6, column=0, pady=(12, 0), sticky="w")
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        if self.autoplay:
            self.window.after(300, self.start)

    def start(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            messagebox.showinfo("Sentient Vegas", "The AI is already running.")
            return
        main_py = self.install_root / "main.py"
        if not main_py.is_file():
            messagebox.showerror("Sentient Vegas", f"main.py was not found in:\n{self.install_root}\n\nRun sentient_newvegas_setup.pyw first.")
            return
        if not (self.install_root / "FalloutNV.exe").is_file():
            if not messagebox.askyesno("Check the game folder", "FalloutNV.exe was not found here. Start the AI anyway?"):
                return
        ready_path = self.install_root / READY_PATH_NAME
        try:
            ready_path.unlink(missing_ok=True)
        except OSError:
            pass
        env_template = self.install_root / "env_template.txt"
        env_path = self.install_root / ".env"
        if not env_path.exists() and env_template.is_file():
            try:
                shutil.copyfile(env_template, env_path)
            except OSError as exc:
                messagebox.showerror("Sentient Vegas", f"Could not create .env:\n{exc}")
                return
        self.start_button.configure(state="disabled")
        if sentient_oneclick is None:
            self._spawn_daemon(main_py)
            return
        self.status.set("Starting LM Studio and the AI model...")

        def say(message: str) -> None:
            self.window.after(0, lambda: self.status.set(message))

        def prepare() -> None:
            try:
                sentient_oneclick.ensure_ai_running(self.install_root, say)
            except Exception as exc:
                error = str(exc)
                self.window.after(0, lambda: self.fail_start(error))
                return
            self.window.after(0, lambda: self._spawn_daemon(main_py))

        threading.Thread(target=prepare, daemon=True).start()

    def _spawn_daemon(self, main_py: Path) -> None:
        try:
            private = sentient_oneclick.runtime_python() if sentient_oneclick else None
            python_exe = private or Path(sys.executable)
            if python_exe.name.lower() == "pythonw.exe" and (python_exe.parent / "python.exe").is_file():
                python_exe = python_exe.parent / "python.exe"
            flags = sentient_oneclick.PY_FLAGS if private else []
            self.daemon = subprocess.Popen(
                [str(python_exe), *flags, "-B", str(main_py)],
                cwd=str(self.install_root),
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self.fail_start(f"Could not start the AI:\n{exc}")
            return
        self.status.set("Starting the AI...")
        self._wait_for_daemon()

    def _wait_for_daemon(self, started_at: float | None = None) -> None:
        if started_at is None:
            started_at = time.time()
        if self.daemon is None or self.daemon.poll() is not None:
            self.fail_start("The AI stopped before it became ready. See daemon_debug.log in the game folder.")
            return
        ready_path = self.install_root / READY_PATH_NAME
        try:
            if ready_path.is_file() and ready_path.stat().st_mtime >= started_at:
                ready = json.loads(ready_path.read_text(encoding="utf-8"))
                if ready.get("pid") == self.daemon.pid and ready.get("contract") == READY_CONTRACT:
                    self.panel_url = str(ready.get("web_panel_url") or self.panel_url)
                    webbrowser.open(self.panel_url)
                    self.status.set("AI ready. Now start New Vegas (the button below).")
                    if self.autoplay:
                        self.autoplay = False
                        self.start_game()
                    return
        except (OSError, ValueError):
            pass
        if time.time() - started_at > 60:
            self.fail_start("The AI did not become ready within 60 seconds. See daemon_debug.log in the game folder.")
            return
        self.window.after(250, lambda: self._wait_for_daemon(started_at))

    def start_game(self) -> None:
        if sentient_oneclick is not None:
            try:
                cfg = sentient_oneclick.GAMES[GAME_KEY]
                self.status.set(sentient_oneclick.launch_game(cfg, self.install_root, SCRIPT_ROOT))
            except Exception as exc:
                messagebox.showerror("Sentient Vegas", f"The game could not start: {exc}")
            return
        loader = self.install_root / "nvse_loader.exe"
        if not loader.is_file():
            messagebox.showerror("Sentient Vegas", "nvse_loader.exe was not found. Install xNVSE into the game folder first.")
            return
        try:
            subprocess.Popen([str(loader)], cwd=str(self.install_root))
        except OSError as exc:
            messagebox.showerror("Sentient Vegas", f"The game could not start: {exc}")

    def fail_start(self, message: str) -> None:
        self.stop_daemon()
        self.status.set(message)
        self.start_button.configure(state="normal")
        messagebox.showerror("Sentient Vegas", message)

    def stop_daemon(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            try:
                self.daemon.terminate()
                self.daemon.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    self.daemon.kill()
                except OSError:
                    pass
        self.daemon = None

    def close(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            if not messagebox.askyesno("Sentient Vegas", "Stop the AI and close this launcher?"):
                return
        self.stop_daemon()
        self.window.destroy()


if __name__ == "__main__":
    app = tk.Tk()
    LauncherWindow(app)
    app.mainloop()
