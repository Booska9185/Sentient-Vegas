Sentient Vegas 2.0 - INSTALL
==============================

Talk to anyone in the Mojave with your microphone. NPCs answer out loud in their own voices with lip sync,
remember what you said, talk to each other, and react to your reputation, karma and companions.

YOU NEED
--------
1. Fallout: New Vegas 1.4.0.525 (Steam or GOG). DLC optional. Tale of Two Wastelands optional.
2. xNVSE 6.x from https://github.com/xNVSE/NVSE/releases (nvse_loader.exe next to FalloutNV.exe).
3. Python 3.12 from https://www.python.org/downloads/ (enable Add python.exe to PATH).
4. A microphone and either a local AI model or a Gemini / OpenRouter API key.

INSTALL
-------
1. Install the archive with your mod manager and enable Sentient.esp. For a manual install, extract
   the archive into the folder that contains FalloutNV.exe and enable Sentient.esp in your load order.
2. Run sentient_newvegas_setup.pyw with Python 3.12. In Mod Organizer 2, right-click the mod and choose
   Open in Explorer to find the setup file. You can also run it from a terminal with
   py -3.12 sentient_newvegas_setup.pyw
3. Choose the folder with FalloutNV.exe. Select the components you need and click Install everything.
   Follow the voice setup prompts if you selected that component. It builds voices from your own game files
   and asks you to accept the XTTS voice model license.

PLAY
----
1. If you use LM Studio, start its local server and load your model. The default is google/gemma-4-12b-qat.
   For another model or a cloud provider, follow env_template.txt or use the Control Panel settings.
2. In the folder with FalloutNV.exe, run sentient_newvegas_launcher.pyw with Python 3.12 and click
   Start the AI. The launcher opens the Control Panel at http://127.0.0.1:50008 when the AI is ready.
3. Start New Vegas through the xNVSE entry in your mod manager, or click Start New Vegas in the launcher
   for a manual install.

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
Python source, the Control Panel, Sentient.esp, the xNVSE plugin FalloutNVAIChat.dll and game data tables.
The setup installs selected dependencies separately. Your conversations stay on your PC unless you choose
a cloud model.

CREDITS AND LICENSES
-------------------
xNVSE (xNVSE team) - required script extender.
whisper.cpp (ggml-org, MIT) and the OpenAI Whisper models (MIT) - speech recognition.
Silero VAD (MIT) - detects when you stop talking.
Coqui XTTS v2 (Coqui Public Model License, NON-COMMERCIAL) - NPC voice cloning; installed only after you accept it.
Python 3.12 (Python Software Foundation License; official python.org files, unmodified).
PyTorch, numpy, soundfile (BSD licenses).
LM Studio (installed by winget if you tick it) and Google Gemma - your AI model, under their own terms.
