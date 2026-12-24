"""Build Sentient Vegas 2.1 Nexus-format release from the versioned source and verified native DLL.
No game files, user data, QA instrumentation or bundled runtime are read. Output must be a new ZIP.
"""
from pathlib import Path
import argparse, hashlib, json, zipfile
ROOT=Path(__file__).resolve().parents[2]
VERSION="2.1"
NATIVE="Data/NVSE/Plugins/FalloutNVAIChat.dll"
NATIVE_SHA="e03e9ba92a36034d4eb94774308346ef7ed7628abb0ac70b86f30f6835d80f0e"
FILES=['Data/NVSE/Plugins/FalloutNVAIChat.dll', 'Data/Sentient.esp', 'README_INSTALL.txt', 'RELEASE_NOTES.txt', 'VERSION.txt', 'env_template.txt', 'fallout3_adapters/__init__.py', 'fallout3_adapters/base.py', 'fallout3_adapters/contracts.py', 'fallout3_adapters/mwse.py', 'fallout3_adapters/normalization.py', 'fallout3_adapters/openmw.py', 'fnv_lip.py', 'fnv_target_descriptor.py', 'fo3_lip.py', 'fomod/ModuleConfig.xml', 'fomod/info.xml', 'game_ipc.py', 'game_memory.py', 'main.py', 'package.json', 'prompt_generator.py', 'sentient_components.py', 'sentient_core/__init__.py', 'sentient_core/actions.py', 'sentient_core/auto_talk_batch.py', 'sentient_core/compat.py', 'sentient_core/conduct.py', 'sentient_core/console.py', 'sentient_core/conversation.py', 'sentient_core/dialogue_context.py', 'sentient_core/dm_director.py', 'sentient_core/fieldcraft.py', 'sentient_core/free_only.py', 'sentient_core/game_assets.py', 'sentient_core/game_lore.py', 'sentient_core/gameplay.py', 'sentient_core/heard_memory.py', 'sentient_core/http_local.py', 'sentient_core/inline_director.py', 'sentient_core/lessons.py', 'sentient_core/live_map.py', 'sentient_core/llm_client.py', 'sentient_core/lore_check.py', 'sentient_core/lore_index.py', 'sentient_core/map_colors.py', 'sentient_core/memory.py', 'sentient_core/model_stream.py', 'sentient_core/models.py', 'sentient_core/name_generator.py', 'sentient_core/npc_dm_web.py', 'sentient_core/npc_mind.py', 'sentient_core/panel.html', 'sentient_core/perception.py', 'sentient_core/presence.py', 'sentient_core/provider.py', 'sentient_core/runtime.py', 'sentient_core/scene_ledger.py', 'sentient_core/scheduler.py', 'sentient_core/settings.py', 'sentient_core/snapshot.py', 'sentient_core/social_dialogue.py', 'sentient_core/vision.py', 'sentient_core/web_panel.py', 'sentient_core/wiki_lore.py', 'sentient_core/world_adapter.py', 'sentient_core/world_engine.py', 'sentient_core/worldbuilding.py', 'sentient_data/esm_books.csv', 'sentient_data/esm_creatures.csv', 'sentient_data/esm_factions.csv', 'sentient_data/esm_item_ids.json', 'sentient_data/esm_items.csv', 'sentient_data/esm_npc_canon.json', 'sentient_data/esm_npc_voices.json', 'sentient_data/esm_npcs.csv', 'sentient_data/esm_quest_items.json', 'sentient_data/esm_voice_types.json', 'sentient_data/ttw_capital_places.json', 'sentient_data/ttw_voice_types.json', 'sentient_newvegas_launcher.pyw', 'sentient_newvegas_setup.pyw', 'sentient_oneclick.py', 'tools/voice-clone/README_VOICE.txt', 'tools/voice-clone/build_voices_creation.py', 'tools/voice-clone/build_voices_fallout.py', 'tools/voice-clone/clone_server.py', 'tools/voice-clone/setup_voice.py', 'voice_adapter.py', 'voice_core/__init__.py', 'voice_core/cache.py', 'voice_core/config.py', 'voice_core/contracts.py', 'voice_core/errors.py', 'voice_core/lipsync.py', 'voice_core/profiles.py', 'voice_core/subtitles.py']
def sha(data): return hashlib.sha256(data).hexdigest()
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--native-dll",type=Path,required=True)
    ap.add_argument("--out",type=Path,required=True)
    args=ap.parse_args()
    native=args.native_dll.read_bytes()
    if sha(native)!=NATIVE_SHA: raise SystemExit("Native DLL does not match qualified release")
    data={rel:(native if rel==NATIVE else (ROOT/rel).read_bytes()) for rel in FILES}
    manifest={"format":1,"name":"Sentient Vegas","version":VERSION,"edition":"Nexus","files":sorted(FILES+["release_manifest.json"]),"file_sha256":{n:sha(b) for n,b in data.items()}}
    with zipfile.ZipFile(args.out,"x",compression=zipfile.ZIP_DEFLATED,compresslevel=9) as out:
        for name,body in data.items():out.writestr(name,body)
        out.writestr("release_manifest.json",json.dumps(manifest,indent=2)+"\n")
if __name__=="__main__": main()
