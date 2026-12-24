Sentient Vegas 2.1 - installation
====================================

Living-world AI dialogue for Fallout: New Vegas.

SUPPORTED GAME CONFIGURATION
----------------------------
- Fallout: New Vegas 1.4.0.525 and separately installed xNVSE 6.x.
- Use a physical, stock base-game installation and a base-only engine-selected plugin order of exactly:
    FalloutNV.esm
    Sentient.esp
  FalloutNV.esm must be first, Sentient.esp second; no DLC, TTW, JIP LN, Johnny Guitar, other masters, or other plugins enabled.
- Base-only qualification is intentional. Existing Tale of Two Wastelands installations or DLC-enabled/modded profiles are NOT supported by this release. Do not install into or alter a TTW profile. A separate physical base-only install/profile is required.
- The game data selected by the actual engine must match the two-plugin order; simply hiding an active plugin in an unrelated manager UI is not sufficient.

INSTALL
-------
1. Install Python 3.12 from python.org. Install this archive through your mod manager or extract it into the physical base-only FalloutNV.exe directory. Enable Sentient.esp and ensure the xNVSE plugin is present under Data/NVSE/Plugins.
2. Run sentient_newvegas_setup.pyw from the extracted or MO2 mod folder. Choose the real stock game folder. Select optional voice/model components only if desired. Configure a cloud provider in the control panel or .env; never share API keys.
3. Run sentient_newvegas_launcher.pyw (or the Play Sentient Vegas shortcut created by setup). Start the AI and launch the correct base-only New Vegas through xNVSE or the existing base-only MO2 entry. If it cannot start that MO2 entry, start it from MO2 after the AI is ready. Control panel: http://127.0.0.1:50008.
4. F6 direct talk; F7 microphone; F8 Listen; F10 Courier speaks; Y/N accept/decline an offer. Hotkeys are configurable. Text chat and subtitles do not require a microphone or voice setup. Keep ordinary saves and .env/settings.

This package contains mod source, authored Sentient native plugin and ESP, and game-data-derived metadata. It does not contain stock game executables, extenders, renderer wrappers, personal saves, credentials or voice clips. xNVSE: https://github.com/xNVSE/NVSE/releases. Optional voice cloning uses the applicable model license; build from your own game files.
