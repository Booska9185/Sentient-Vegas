"""Build Skyrim (skyrim_<voicetype>.wav) and Fallout 4 (fo4_<voicetype>.wav) voice-clone reference clips
from the player's own Creation Engine BSA/BA2 voice archives (read-only; never modifies game archives).

Reads Skyrim BSA v104/v105 and Fallout 4 BA2 GNRL archives directly, strips .fuz headers, decodes .xwm/.wav
speech clips via xwmaencode.exe / soundfile, and writes ~22 s 24,000 Hz mono 16-bit WAVs into ./speakers
for high-fidelity multi-chunk XTTS v2 speaker conditioning.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import os
import re
import struct
import subprocess
import sys
import tempfile
import wave
import zlib
from pathlib import Path

import numpy as np
import soundfile as sf

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[1]
DEFAULT_XWMA = WORKSPACE / "Steam" / "steamapps" / "common" / "Fallout 4" / "Tools" / "Audio" / "xwmaencode.exe"

OUT_SR = 24000
TARGET_SECONDS = 22.0
MAX_SECONDS = 26.5
GAP_SECONDS = 0.28
MAX_CANDIDATES_PER_VOICE = 14

NON_SPEECH_TOKENS = (
    "attack", "hit", "flee", "death", "die", "power", "yield", "assault", "murder",
    "scream", "grunt", "groan", "breath", "cough", "laugh", "sigh", "gasp", "roar",
    "howl", "snarl", "bark", "hiss", "shout", "bash", "stagger", "bleedout", "taunt",
    "combat", "alert", "lost", "notice", "pain", "sing", "song", "chant",
)
PREFERRED_PLUGINS = ("skyrim.esm", "fallout4.esm")
PREFERRED_TOKENS = ("dialogue", "hello", "greet", "generic", "citizen", "guard", "scene", "conv", "quest")


def sanitize_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def prepare_24k(mono: np.ndarray, sr: int) -> np.ndarray | None:
    if len(mono) < 200:
        return None
    if sr != OUT_SR:
        from scipy.signal import resample_poly
        g = int(np.gcd(int(sr), OUT_SR))
        mono = resample_poly(mono, OUT_SR // g, int(sr) // g).astype(np.float32)
    level = np.abs(mono)
    peak = float(level.max())
    if peak < 0.025:
        return None
    voiced = np.where(level > peak * 0.045)[0]
    if len(voiced) < 100:
        return None
    pad = int(OUT_SR * 0.05)
    trimmed = mono[max(0, int(voiced[0]) - pad): min(len(mono), int(voiced[-1]) + pad)]
    # Normalize individual sentence clip cleanly so loud/quiet lines blend evenly
    cpeak = float(np.abs(trimmed).max())
    if cpeak > 1e-6:
        trimmed = trimmed / cpeak * 0.85
    return trimmed.astype(np.float32)


def assemble_24k(decoded: list[np.ndarray]) -> np.ndarray | None:
    clips = [a for a in decoded if 2.4 * OUT_SR <= len(a) <= 9.0 * OUT_SR]
    if len(clips) < 2:
        clips = [a for a in decoded if len(a) >= 1.0 * OUT_SR]
    if not clips:
        return None
    clips.sort(key=len, reverse=True)
    gap = np.zeros(int(OUT_SR * GAP_SECONDS), dtype=np.float32)
    out: list[np.ndarray] = []
    total = 0.0
    for clip in clips:
        dur = len(clip) / OUT_SR
        if total >= TARGET_SECONDS:
            break
        if total + dur > MAX_SECONDS:
            continue
        if out:
            out.append(gap)
            total += GAP_SECONDS
        out.append(clip)
        total += dur
    if not out:
        out = [clips[0][: int(OUT_SR * MAX_SECONDS)]]
    joined = np.concatenate(out)
    peak = float(np.abs(joined).max())
    return (joined / max(peak, 1e-6) * 0.89).astype(np.float32)


def write_wav_24k(path: Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(OUT_SR)
        wf.writeframes(pcm.tobytes())


class CreationBsa:
    """Read-only reader for Skyrim LE (v104) and Skyrim SE (v105) BSA archives."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.files: dict[str, tuple[int, int]] = {}
        with open(path, "rb") as f:
            head = f.read(36)
            magic, version, folder_off, flags, folders, _files, _dir_len, file_len, _ = struct.unpack("<4s8I", head)
            if magic != b"BSA\x00" or version not in (104, 105):
                raise ValueError(f"{path.name}: unsupported BSA version {version}")
            self.version = version
            self.compressed = bool(flags & 0x4)
            self.embed_names = bool(flags & 0x100)
            f.seek(folder_off)
            folder_entries: list[tuple[int, int]] = []
            for _ in range(folders):
                if version == 105:
                    _nh, count, _unk, off = struct.unpack("<QIIQ", f.read(24))
                else:
                    _nh, count, off = struct.unpack("<QII", f.read(16))
                folder_entries.append((count, off - file_len))
            records: list[tuple[str, int, int]] = []
            for count, fpos in folder_entries:
                f.seek(fpos)
                name_len = f.read(1)[0]
                folder = f.read(name_len).rstrip(b"\x00").decode("cp1252", "replace")
                for _ in range(count):
                    _hash, size, offset = struct.unpack("<QII", f.read(16))
                    records.append((folder, size, offset))
            names = f.read(file_len).split(b"\x00")
        for (folder, size, offset), name in zip(records, names):
            rel = f"{folder}\\{name.decode('cp1252', 'replace')}".lower()
            self.files[rel] = (size, offset)

    def read(self, inner: str) -> bytes:
        size, offset = self.files[inner]
        compressed = self.compressed ^ bool(size & 0x40000000)
        raw_size = size & 0x3FFFFFFF
        with open(self.path, "rb") as f:
            f.seek(offset)
            data = f.read(raw_size)
        if self.embed_names and data:
            nlen = data[0]
            data = data[1 + nlen:]
        if compressed:
            if self.version == 105:
                import lz4.frame  # type: ignore[import-not-found]
                return lz4.frame.decompress(data[4:])
            return zlib.decompress(data[4:])
        return data


class CreationBa2:
    """Read-only reader for Fallout 4 BA2 GNRL archives."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.files: dict[str, tuple[int, int, int]] = {}
        with open(path, "rb") as f:
            magic, version, kind, count, name_table_off = struct.unpack("<4sI4sIQ", f.read(24))
            if magic != b"BTDX" or kind != b"GNRL":
                raise ValueError(f"{path.name}: unsupported BA2 header {magic!r}/{kind!r} v{version}")
            entries: list[tuple[int, int, int]] = []
            for _ in range(count):
                _nh, _ext, _dh, _unk, offset, packed, unpacked, _align = struct.unpack("<I4sIIQIII", f.read(36))
                entries.append((offset, packed, unpacked))
            f.seek(name_table_off)
            names: list[str] = []
            for _ in range(count):
                nlen = struct.unpack("<H", f.read(2))[0]
                names.append(f.read(nlen).decode("cp1252", "replace").replace("/", "\\").lower())
        for name, entry in zip(names, entries):
            self.files[name] = entry

    def read(self, inner: str) -> bytes:
        offset, packed, unpacked = self.files[inner]
        with open(self.path, "rb") as f:
            f.seek(offset)
            if packed:
                return zlib.decompress(f.read(packed))
            return f.read(unpacked)


def unwrap_fuz(blob: bytes) -> bytes:
    if len(blob) > 16 and blob[:4] == b"FUZE":
        lip_size = struct.unpack_from("<I", blob, 8)[0]
        start = 12 + lip_size
        if start < len(blob):
            return blob[start:]
    return blob


def decode_audio_blob(blob: bytes, xwma_exe: Path, tmp_dir: Path, tag: str) -> np.ndarray | None:
    audio_bytes = unwrap_fuz(blob)
    if len(audio_bytes) < 64 or audio_bytes[:4] != b"RIFF":
        return None
    kind = audio_bytes[8:12]
    if kind == b"WAVE":
        try:
            arr, sr = sf.read(io.BytesIO(audio_bytes), dtype="float32", always_2d=True)
            return prepare_24k(arr.mean(axis=1), int(sr))
        except Exception:
            return None
    if kind == b"XWMA":
        in_p = tmp_dir / f"{tag}.xwm"
        out_p = tmp_dir / f"{tag}.wav"
        try:
            in_p.write_bytes(audio_bytes)
            proc = subprocess.run(
                [str(xwma_exe), str(in_p), str(out_p)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if proc.returncode != 0 or not out_p.is_file():
                return None
            arr, sr = sf.read(str(out_p), dtype="float32", always_2d=True)
            return prepare_24k(arr.mean(axis=1), int(sr))
        except Exception:
            return None
        finally:
            for p in (in_p, out_p):
                try:
                    p.unlink()
                except OSError:
                    pass
    return None


def collect_groups(archives: list[CreationBsa | CreationBa2]) -> dict[str, list[tuple[CreationBsa | CreationBa2, str, int]]]:
    groups: dict[str, list[tuple[CreationBsa | CreationBa2, str, int]]] = {}
    for arc in archives:
        for inner, meta in arc.files.items():
            if not inner.endswith((".fuz", ".xwm", ".wav")):
                continue
            parts = inner.split("\\")
            if len(parts) < 5 or parts[0] != "sound" or parts[1] != "voice":
                continue
            vtype = sanitize_key(parts[3])
            fname = parts[-1]
            if not vtype or any(tok in fname for tok in NON_SPEECH_TOKENS):
                continue
            raw_sz = (meta[0] & 0x3FFFFFFF) if len(meta) == 2 else (meta[2] or meta[1])
            groups.setdefault(vtype, []).append((arc, inner, raw_sz))
    return groups


def _rank_item(item: tuple[CreationBsa | CreationBa2, str, int]) -> tuple[int, int, str]:
    inner = item[1]
    parts = inner.split("\\")
    plugin = parts[2] if len(parts) > 2 else ""
    fname = parts[-1]
    base_rank = 0 if plugin in PREFERRED_PLUGINS else 1
    conv_rank = 0 if any(tok in fname for tok in PREFERRED_TOKENS) else 1
    return (base_rank, conv_rank, inner)


def build_one_voice(
    prefix: str,
    vtype: str,
    items: list[tuple[CreationBsa | CreationBa2, str, int]],
    out_dir: Path,
    xwma_exe: Path,
    tmp_dir: Path,
    force: bool,
) -> tuple[str, str]:
    voice_name = f"{prefix}_{vtype}"
    target = out_dir / f"{voice_name}.wav"
    if target.is_file() and not force:
        return ("kept", voice_name)
    # Prefer 3.5-8.5 s conversational sentences (~22 KB - 65 KB including LIP header) from base game first.
    sized = sorted((it for it in items if 22_000 <= it[2] <= 68_000), key=_rank_item)
    if len(sized) < 5:
        sized = sorted((it for it in items if it[2] >= 10_000), key=lambda it: (_rank_item(it)[:2], -it[2]))
    if not sized:
        return ("missing", voice_name)
    # Spread picks across top-ranked conversational pool
    pool_slice = sized[: max(MAX_CANDIDATES_PER_VOICE * 4, len(sized) // 2)]
    step = max(1, len(pool_slice) // MAX_CANDIDATES_PER_VOICE)
    picks = pool_slice[::step][:MAX_CANDIDATES_PER_VOICE]
    clips: list[np.ndarray] = []
    total_sec = 0.0
    for idx, (arc, inner, _sz) in enumerate(picks):
        arr = decode_audio_blob(arc.read(inner), xwma_exe, tmp_dir, f"{voice_name}_{idx}")
        if arr is not None:
            clips.append(arr)
            if 2.4 * OUT_SR <= len(arr) <= 9.0 * OUT_SR:
                total_sec += len(arr) / OUT_SR
            if total_sec >= TARGET_SECONDS + 2.0:
                break
    audio = assemble_24k(clips)
    if audio is None:
        return ("missing", voice_name)
    write_wav_24k(target, audio)
    return ("made", voice_name)


def run_game(prefix: str, archives: list[CreationBsa | CreationBa2], out_dir: Path, xwma_exe: Path, force: bool) -> None:
    groups = collect_groups(archives)
    print(f"[{prefix}] Indexed {len(groups)} voice folders across {len(archives)} archive(s).", flush=True)
    made, kept, missing = [], [], []
    with tempfile.TemporaryDirectory(prefix=f"sentient_{prefix}_vo_") as td:
        tmp_dir = Path(td)
        with ThreadPoolExecutor(max_workers=min(16, (os.cpu_count() or 8))) as pool:
            futures = [
                pool.submit(build_one_voice, prefix, vtype, items, out_dir, xwma_exe, tmp_dir, force)
                for vtype, items in sorted(groups.items())
            ]
            for fut in futures:
                status, name = fut.result()
                if status == "made":
                    made.append(name)
                elif status == "kept":
                    kept.append(name)
                else:
                    missing.append(name)
    print(f"[{prefix}] Made {len(made)} clips, kept {len(kept)}, {len(missing)} without speech.", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skyrim-data", default=str(WORKSPACE / "Steam" / "steamapps" / "common" / "Skyrim Special Edition" / "Data"))
    ap.add_argument("--fo4-data", default=str(WORKSPACE / "Steam" / "steamapps" / "common" / "Fallout 4" / "Data"))
    ap.add_argument("--xwma", default=str(DEFAULT_XWMA))
    ap.add_argument("--out", default=str(HERE / "speakers"))
    ap.add_argument("--only", choices=("all", "skyrim", "fo4"), default="all")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    xwma_exe = Path(args.xwma)
    if not xwma_exe.is_file():
        print(f"xwmaencode.exe not found at {xwma_exe}", file=sys.stderr)
        return 1
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.only in ("all", "skyrim"):
        sk_data = Path(args.skyrim_data)
        sk_bsas = [CreationBsa(p) for p in sorted(sk_data.glob("*Voices*.bsa")) if p.is_file()]
        if sk_bsas:
            run_game("skyrim", sk_bsas, out_dir, xwma_exe, args.force)

    if args.only in ("all", "fo4"):
        fo4_data = Path(args.fo4_data)
        fo4_ba2s = [CreationBa2(p) for p in sorted(fo4_data.glob("*Voices*.ba2")) if p.is_file()]
        if fo4_ba2s:
            run_game("fo4", fo4_ba2s, out_dir, xwma_exe, args.force)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
