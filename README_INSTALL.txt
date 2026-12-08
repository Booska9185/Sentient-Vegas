Sentient Vegas 1.1.2 - INSTALL
==============================

Talk to anyone in the Mojave with your microphone. NPCs answer out loud in their own voices with lip sync,
remember what you said, talk to each other, and react to your reputation, karma and companions.

YOU NEED
--------
1. Fallout: New Vegas 1.4.0.525 (Steam or GOG). DLC optional. Tale of Two Wastelands optional.
2. xNVSE 6.x: https://github.com/xNVSE/NVSE/releases (JIP LN NVSE and Johnny Guitar are NOT required).
3. A microphone. Sentient Vegas is played by talking; there is no typing box.
You do NOT need to install Python: Sentient brings its own (see below). LM Studio and the AI model are installed
for you by the setup (or use your own Gemini / OpenRouter key in .env or the Control Panel instead).

INSTALL (one click)
-------------------
1. Install this archive with your mod manager (Mod Organizer 2 or Vortex) and enable it and Sentient.esp.
   No mod manager? Extract the archive into the folder that contains FalloutNV.exe.
2. Double-click "Install Sentient.cmd". In Mod Organizer 2: right-click the mod -> Open in Explorer.
   Check the Fallout New Vegas folder it found, leave the boxes ticked, and press "Install everything". It:
     - unpacks Sentient's own Python 3.12 into %LOCALAPPDATA%\Sentient (official python.org files; nothing is
       added to PATH and a Python you already have is never touched);
     - copies Sentient's files into your real game folder (the AI keeps its memories there);
     - installs the audio packages numpy + soundfile and speech recognition (whisper.cpp + a Whisper model);
     - opens the NPC voice setup, which builds voices from YOUR OWN game files and asks you to accept the XTTS
       voice model's non-commercial license. Follow that window to the end (3-5 GB, 10-30 minutes);
     - installs LM Studio (free, with Windows' winget) if you do not have it, and downloads the AI model
       google/gemma-4-12b-qat (about 8 GB);
     - puts a "Play Sentient Vegas" shortcut on your desktop and checks that xNVSE, the DLL and Sentient.esp are
       where the game will find them. Anything missing is explained in plain words.
   Untick anything you already have. You can run it again at any time; it never touches saves or settings.

PLAY (one click)
----------------
Double-click "Play Sentient Vegas" on your desktop. It starts LM Studio's server, loads the model, starts the AI,
opens the Control Panel (http://127.0.0.1:50008) and starts New Vegas through xNVSE. If Mod Organizer 2 manages
your game, it starts the game through MO2 (its NVSE entry), so your mods load.
The launcher window also has "Start the AI" and "Start New Vegas" buttons if you prefer to do it step by step.

HOTKEYS (change them in the Control Panel)
------------------------------------------
F6   Talk: the NPC you look at (or the best-placed one in front of you) answers
F7   Microphone on/off, hands-free: just speak; say a name to talk to someone specific
F8   Listening on/off: NPC chatter, group conversations and passing remarks (on by default)
F10  Speak to NPCs: your Courier says something to the NPC you face or the nearest one, who answers; alone, it is said aloud
Y/N  Accept / decline an offer or a request (stand close to the NPC)

MOD ORGANIZER 2 NOTE
--------------------
Start the launcher from Windows, not from inside MO2, so Sentient's memory files are written to the real game
folder. If you do add Python to MO2, put python.exe and pythonw.exe in Settings -> Workarounds -> Executables
Blacklist.

WHAT IS IN THIS DOWNLOAD
------------------------
Python source files, the Control Panel page, Sentient.esp, the xNVSE plugin FalloutNVAIChat.dll and data tables
read from the game's own master files, and Sentient's own Python 3.12 (runtime\sentient-python-3.12.10.zip:
the official python.org files, unmodified and signed by the Python Software Foundation; SENTIENT_RUNTIME.json
inside it lists every file's SHA-256). No game executables, Bethesda audio, voice clips, saves, logs or keys.
Nothing is downloaded unless you tick it in setup. Speech recognition files are exact, SHA-256-checked files from
their official source (see sentient_components.py); LM Studio comes from Windows' winget, which checks the
installer's hash; the AI model is downloaded by LM Studio itself. This mod generates NPC dialogue and voices with AI on your PC (or
through the cloud service you choose). Your conversations stay on your PC unless you choose a cloud model.

CREDITS AND LICENSES (only Python is included in this download)
----------------------------------------------------------------
xNVSE (xNVSE team) - required script extender.
whisper.cpp (ggml-org, MIT) and the OpenAI Whisper models (MIT) - speech recognition.
Silero VAD (MIT) - detects when you stop talking.
Coqui XTTS v2 (Coqui Public Model License, NON-COMMERCIAL) - NPC voice cloning; installed only after you accept it.
Python 3.12 (Python Software Foundation License; official python.org files, unmodified) - included.
PyTorch, numpy, soundfile (BSD licenses).
LM Studio (installed by winget if you tick it) and Google Gemma - your AI model, under their own terms.
