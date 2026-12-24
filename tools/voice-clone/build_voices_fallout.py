"""Build Fallout: New Vegas (fnv_<voicetype>.wav) and Tale of Two Wastelands Fallout 3 (fo3_<voicetype>.wav)
voice-clone reference clips from the player's OWN game voice archives (read-only; never modifies a BSA).

Reads every BSA (v104) in the New Vegas Data folder, keeps spoken .ogg lines under sound\\voice\\<plugin>\\<voicetype>\\,
and writes ~22 s 24,000 Hz mono 16-bit WAVs into ./speakers for XTTS v2 speaker conditioning.

  New Vegas plugins (FalloutNV.esm + DLC)  -> fnv_<voicetype>.wav
  Fallout 3 plugins (TTW: Fallout3.esm + DLC) -> fo3_<voicetype>.wav   (only when TTW's archives are installed)

Nothing from the game is shipped with Sentient New Vegas; every clip is made on the player's machine.
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from build_voices_creation import (  # noqa: E402  (shared, unmodified helpers)
    MAX_CANDIDATES_PER_VOICE,
    NON_SPEECH_TOKENS,
    OUT_SR,
    TARGET_SECONDS,
    CreationBsa,
    assemble_24k,
    prepare_24k,
    sanitize_key,
    write_wav_24k,
)

NV_PLUGINS = {
    "falloutnv.esm", "deadmoney.esm", "honesthearts.esm", "oldworldblues.esm", "lonesomeroad.esm",
    "gunrunnersarsenal.esm", "caravanpack.esm", "classicpack.esm", "mercenarypack.esm", "tribalpack.esm",
}
FO3_PLUGINS = {"fallout3.esm", "anchorage.esm", "thepitt.esm", "brokensteel.esm", "pointlookout.esm", "zeta.esm"}
BASE_PLUGINS = ("falloutnv.esm", "fallout3.esm")
# Radio and announcer lines are read, not spoken to someone; use them only when a voice has nothing else.
BROADCAST_TOKENS = ("radio", "rnv", "gnr", "broadcast", "announcer", "intercom", "holotape", "pa_")
CONVERSATION_TOKENS = ("greeting", "hello", "goodbye", "topic", "dialogue", "conv", "_vms", "_vfs", "_vmq", "scene",
                       "barter", "rumor", "hello", "idle")


def default_data_dir() -> Path:
    """The New Vegas Data folder: <game>\\Data when run from the game's tools\\voice-clone, else the dev workspace."""
    for cand in (HERE.parents[1] / "Data", HERE.parents[1] / "Fallout New Vegas" / "Data"):
        if (cand / "FalloutNV.esm").is_file():
            return cand
    return HERE.parents[1] / "Data"


def family_of(plugin: str) -> str | None:
    if plugin in NV_PLUGINS:
        return "fnv"
    if plugin in FO3_PLUGINS:
        return "fo3"
    return None


def collect_groups(archives: list[CreationBsa]) -> dict[tuple[str, str], list[tuple[CreationBsa, str, int]]]:
    groups: dict[tuple[str, str], list[tuple[CreationBsa, str, int]]] = {}
    sep = "\\"
    for arc in archives:
        for inner, meta in arc.files.items():
            if not inner.endswith((".ogg", ".wav")):
                continue
            parts = inner.split(sep)
            if len(parts) < 5 or parts[0] != "sound" or parts[1] != "voice":
                continue
            family = family_of(parts[2])
            vtype = sanitize_key(parts[3])
            fname = parts[-1]
            if not family or not vtype or any(tok in fname for tok in NON_SPEECH_TOKENS):
                continue
            groups.setdefault((family, vtype), []).append((arc, inner, meta[0] & 0x3FFFFFFF))
    return groups


def _rank(item: tuple[CreationBsa, str, int]) -> tuple[int, int, int, str]:
    inner = item[1]
    parts = inner.split("\\")
    fname = parts[-1]
    base = 0 if parts[2] in BASE_PLUGINS else 1
    broadcast = 1 if any(tok in fname for tok in BROADCAST_TOKENS) else 0
    conv = 0 if any(tok in fname for tok in CONVERSATION_TOKENS) else 1
    return (broadcast, base, conv, inner)


def decode_ogg(blob: bytes) -> np.ndarray | None:
    try:
        arr, sr = sf.read(io.BytesIO(blob), dtype="float32", always_2d=True)
    except Exception:
        return None
    return prepare_24k(arr.mean(axis=1), int(sr))


def build_one(family: str, vtype: str, items: list[tuple[CreationBsa, str, int]], out_dir: Path, force: bool) -> tuple[str, str]:
    name = f"{family}_{vtype}"
    target = out_dir / f"{name}.wav"
    if target.is_file() and not force:
        return ("kept", name)
    # Vorbis voice lines run ~6-12 KB/s: prefer ~3-9 s sentences, then anything that is not a grunt.
    sized = sorted((it for it in items if 20_000 <= it[2] <= 140_000), key=_rank)
    if len(sized) < 5:
        sized = sorted((it for it in items if it[2] >= 8_000), key=lambda it: (_rank(it)[:3], -it[2]))
    if not sized:
        return ("missing", name)
    pool = sized[: max(MAX_CANDIDATES_PER_VOICE * 4, len(sized) // 2)]
    step = max(1, len(pool) // MAX_CANDIDATES_PER_VOICE)
    picks = pool[::step][:MAX_CANDIDATES_PER_VOICE]
    clips: list[np.ndarray] = []
    total = 0.0
    for arc, inner, _size in picks:
        try:
            arr = decode_ogg(arc.read(inner))
        except Exception:
            arr = None
        if arr is None:
            continue
        clips.append(arr)
        if 2.4 * OUT_SR <= len(arr) <= 9.0 * OUT_SR:
            total += len(arr) / OUT_SR
        if total >= TARGET_SECONDS + 2.0:
            break
    audio = assemble_24k(clips)
    if audio is None:
        return ("missing", name)
    write_wav_24k(target, audio)
    return ("made", name)


def main() -> int:
    ap = argparse.ArgumentParser(description="Build Sentient New Vegas voice clips from your own voice archives")
    ap.add_argument("--data", default=str(default_data_dir()), help="Fallout New Vegas Data folder")
    ap.add_argument("--out", default=str(HERE / "speakers"))
    ap.add_argument("--only", choices=("all", "fnv", "fo3"), default="all")
    ap.add_argument("--force", action="store_true", help="rebuild clips that already exist")
    args = ap.parse_args()

    data = Path(args.data)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not (data / "FalloutNV.esm").is_file():
        print(f"FalloutNV.esm was not found in {data}. Pass --data <your New Vegas Data folder>.", flush=True)
        return 2
    archives: list[CreationBsa] = []
    for bsa in sorted(data.glob("*.bsa")):
        try:
            arc = CreationBsa(bsa)
        except Exception:
            continue  # not a voice-capable v104 archive (e.g. a v103 mod archive)
        if any(k.startswith("sound\\voice\\") for k in arc.files):
            archives.append(arc)
    groups = collect_groups(archives)
    if args.only != "all":
        groups = {k: v for k, v in groups.items() if k[0] == args.only}
    fams = sorted({k[0] for k in groups})
    print(f"Indexed {len(groups)} voice types ({', '.join(fams) or 'none'}) across {len(archives)} archive(s).", flush=True)
    made = kept = missing = 0
    with tempfile.TemporaryDirectory(prefix="sentient_fnv_vo_"):
        with ThreadPoolExecutor(max_workers=min(12, os.cpu_count() or 8)) as pool:
            futures = [pool.submit(build_one, fam, vt, items, out_dir, args.force) for (fam, vt), items in sorted(groups.items())]
            for fut in futures:
                status, _name = fut.result()
                made += status == "made"
                kept += status == "kept"
                missing += status == "missing"
    print(f"Made {made} clips, kept {kept}, {missing} voice types without usable speech. Clips: {out_dir}", flush=True)
    return 0 if (made or kept) else 1


if __name__ == "__main__":
    sys.exit(main())
