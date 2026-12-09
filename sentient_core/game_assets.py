"""Read New Vegas interface art from the player's own BSA archives for the Control Panel.

Reads loose files under Data\\ first, then Fallout - Textures2.bsa, Fallout - Textures.bsa, and
Fallout - Misc.bsa. Fallout 3 archives in a Tale of Two Wastelands install are skipped so the panel
cannot pick up the green Pip-Boy set. Decodes DDS and TGA to PNG with the standard library only.
Nothing is extracted to disk and no Bethesda art ships with the mod.
"""
from __future__ import annotations

import os
import struct
import threading
import zlib
from pathlib import Path
from typing import Callable, Optional


class Tes4Bsa:
    """Minimal reader for Bethesda BSA archives (version 103/104, including FO3 flags=0x107)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.index: dict[str, tuple[int, int, bool]] = {}
        with open(path, "rb") as fh:
            head = fh.read(36)
            magic, version, folder_offset, flags, folders, files, folder_names, file_names, _ff = struct.unpack(
                "<4sIIIIIIII", head
            )
            if magic != b"BSA\x00" or version not in (103, 104):
                raise ValueError(f"{path.name} is not a supported BSA archive")
            self.compressed_default = bool(flags & 0x4)
            self.embedded_names = version == 104 and bool(flags & 0x100)
            fh.seek(folder_offset)
            folder_recs = [struct.unpack("<QII", fh.read(16))[1] for _ in range(folders)]
            block = fh.read(folders + folder_names + 16 * files)
            names = fh.read(file_names).split(b"\x00")
        pos = 0
        n = 0
        for count in folder_recs:
            nlen = block[pos]
            folder = block[pos + 1 : pos + nlen].rstrip(b"\x00").decode("cp1252", "replace").lower()
            pos += 1 + nlen
            for _ in range(count):
                size, offset = struct.unpack_from("<II", block, pos + 8)
                pos += 16
                name = names[n].decode("cp1252", "replace").lower() if n < len(names) else ""
                n += 1
                compressed = self.compressed_default != bool(size & 0x40000000)
                self.index[f"{folder}\\{name}"] = (offset, size & 0x3FFFFFFF, compressed)

    def read(self, name: str) -> Optional[bytes]:
        hit = self.index.get(name.lower())
        if not hit:
            return None
        offset, size, compressed = hit
        with open(self.path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size)
        if self.embedded_names and data:
            data = data[1 + data[0] :]
        if compressed and len(data) > 4:
            return zlib.decompress(data[4:])
        return data


def _rgb565(c: int) -> tuple[int, int, int]:
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


def _palette(block: bytes, dxt1: bool) -> list[bytes]:
    c0, c1 = struct.unpack_from("<HH", block)
    p0, p1 = _rgb565(c0), _rgb565(c1)
    if c0 > c1 or not dxt1:
        p2 = tuple((2 * a + b) // 3 for a, b in zip(p0, p1))
        p3 = tuple((a + 2 * b) // 3 for a, b in zip(p0, p1))
        return [bytes(p0 + (255,)), bytes(p1 + (255,)), bytes(p2 + (255,)), bytes(p3 + (255,))]
    p2 = tuple((a + b) // 2 for a, b in zip(p0, p1))
    return [bytes(p0 + (255,)), bytes(p1 + (255,)), bytes(p2 + (255,)), b"\x00\x00\x00\x00"]


def _decode_dds(data: bytes) -> tuple[int, int, bytearray]:
    if data[:4] != b"DDS ":
        raise ValueError("not a DDS file")
    height, width = struct.unpack_from("<II", data, 12)
    pf_flags, fourcc, bitcount, rmask, gmask, bmask, amask = struct.unpack_from("<I4sIIIII", data, 80)
    pos = 128
    out = bytearray(width * height * 4)
    if pf_flags & 0x4:
        kind = fourcc.decode("ascii", "replace")
        if kind not in ("DXT1", "DXT3", "DXT5"):
            raise ValueError(f"unsupported DDS format {kind}")
        block_size = 8 if kind == "DXT1" else 16
        stride = width * 4
        for by in range(0, height, 4):
            rows = min(4, height - by)
            for bx in range(0, width, 4):
                block = data[pos : pos + block_size]
                pos += block_size
                if len(block) < block_size:
                    return width, height, out
                cols = min(4, width - bx)
                if kind == "DXT1":
                    pal = _palette(block, True)
                    bits = int.from_bytes(block[4:8], "little")
                    alphas = None
                else:
                    pal = _palette(block[8:], False)
                    bits = int.from_bytes(block[12:16], "little")
                    if kind == "DXT3":
                        raw = int.from_bytes(block[:8], "little")
                        alphas = [((raw >> (4 * i)) & 0xF) * 17 for i in range(16)]
                    else:
                        a0, a1 = block[0], block[1]
                        raw = int.from_bytes(block[2:8], "little")
                        if a0 > a1:
                            apal = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
                        else:
                            apal = [a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]
                        alphas = [apal[(raw >> (3 * i)) & 7] for i in range(16)]
                for y in range(rows):
                    o = (by + y) * stride + bx * 4
                    for x in range(cols):
                        i = y * 4 + x
                        px = pal[(bits >> (2 * i)) & 3]
                        if alphas is not None:
                            px = px[:3] + bytes((alphas[i],))
                        out[o : o + 4] = px
                        o += 4
        return width, height, out
    if not (pf_flags & 0x40) or bitcount not in (24, 32):
        raise ValueError("unsupported uncompressed DDS")

    def channel(px: int, mask: int) -> int:
        if not mask:
            return 255
        shift = (mask & -mask).bit_length() - 1
        top = mask >> shift
        return ((px & mask) >> shift) * 255 // top

    step = bitcount // 8
    for i in range(width * height):
        px = int.from_bytes(data[pos : pos + step], "little")
        pos += step
        out[i * 4 : i * 4 + 4] = bytes((
            channel(px, rmask),
            channel(px, gmask),
            channel(px, bmask),
            channel(px, amask) if (pf_flags & 0x1) else 255,
        ))
    return width, height, out


def _decode_tga(data: bytes) -> tuple[int, int, bytearray]:
    id_len, cmap_type, img_type = data[0], data[1], data[2]
    width, height, bpp, desc = struct.unpack_from("<HHBB", data, 12)
    if cmap_type != 0 or img_type not in (2, 3, 10, 11) or bpp not in (8, 24, 32):
        raise ValueError("unsupported TGA")
    pos = 18 + id_len
    step = bpp // 8
    pixels: list[bytes] = []
    total = width * height
    if img_type in (2, 3):
        for _ in range(total):
            pixels.append(data[pos : pos + step])
            pos += step
    else:
        while len(pixels) < total:
            head = data[pos]
            pos += 1
            run = (head & 0x7F) + 1
            if head & 0x80:
                px = data[pos : pos + step]
                pos += step
                pixels.extend([px] * run)
            else:
                for _ in range(run):
                    pixels.append(data[pos : pos + step])
                    pos += step
    out = bytearray(total * 4)
    top_down = bool(desc & 0x20)
    for i, px in enumerate(pixels[:total]):
        x, y = i % width, i // width
        if not top_down:
            y = height - 1 - y
        o = (y * width + x) * 4
        if step == 1:
            out[o : o + 4] = bytes((px[0], px[0], px[0], 255))
        else:
            out[o : o + 4] = bytes((px[2], px[1], px[0], px[3] if step == 4 else 255))
    return width, height, out


def _encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    stride = width * 4
    raw = b"".join(b"\x00" + bytes(rgba[y * stride : (y + 1) * stride]) for y in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


_LOGICAL_ROUTES: dict[str, str] = {
    "special/strength": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_strength.dds",
    "special/perception": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_perception.dds",
    "special/endurance": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_endurance.dds",
    "special/charisma": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_charisma.dds",
    "special/intelligence": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_intelligence.dds",
    "special/agility": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_agility.dds",
    "special/luck": "textures\\interface\\icons\\pipboyimages\\s.p.e.c.i.a.l\\special_luck.dds",
    "karma/saintly": "textures\\interface\\icons\\pipboyimages\\karma icons\\karma_saintly.dds",
    "karma/good": "textures\\interface\\icons\\pipboyimages\\karma icons\\karma_good.dds",
    "karma/neutral": "textures\\interface\\icons\\pipboyimages\\karma icons\\karma_neutral.dds",
    "karma/bad": "textures\\interface\\icons\\pipboyimages\\karma icons\\karma_bad.dds",
    "karma/evil": "textures\\interface\\icons\\pipboyimages\\karma icons\\karma_evil.dds",
    "mood/happy": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_very_happy.dds",
    "mood/neutral": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_neutral.dds",
    "mood/sad": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_sad.dds",
    "mood/pain": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_in_pain.dds",
    "mood/angry": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_angry.dds",
    "mood/thinking": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_thinking.dds",
    "mood/ninja": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_ninja.dds",
    "mood/surprised": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_surprised.dds",
    "mood/strip": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_strip.dds",
    "mood/goodsprings": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_goodsprings.dds",
    "mood/wasteland": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_wasteland.dds",
    "mood/lucky": "textures\\interface\\icons\\message icons\\glow_message_vaultboy_ncr.dds",
    "limb/head": "textures\\interface\\stats\\head.dds",
    "limb/head_broken": "textures\\interface\\stats\\head_broken.dds",
    "limb/torso": "textures\\interface\\stats\\torso.dds",
    "limb/torso_broken": "textures\\interface\\stats\\torso_broken.dds",
    "limb/left_arm": "textures\\interface\\stats\\left_arm.dds",
    "limb/left_arm_broken": "textures\\interface\\stats\\left_arm_broken.dds",
    "limb/right_arm": "textures\\interface\\stats\\right_arm.dds",
    "limb/right_arm_broken": "textures\\interface\\stats\\right_arm_broken.dds",
    "limb/left_leg": "textures\\interface\\stats\\left_leg.dds",
    "limb/left_leg_broken": "textures\\interface\\stats\\left_leg_broken.dds",
    "limb/right_leg": "textures\\interface\\stats\\right_leg.dds",
    "limb/right_leg_broken": "textures\\interface\\stats\\right_leg_broken.dds",
    "stat/rad_resistance": "textures\\interface\\icons\\pipboyimages\\derived statistics\\radiation_resistance.dds",
    "scene/vegas": "textures\\interface\\loading\\loading_vdsgsymbol.dds",
    "scene/skyline": "textures\\interface\\loading\\loading_screen01.dds",
    "scene/welcome": "textures\\interface\\loading\\loading_posters01.dds",
    "scene/billboard": "textures\\interface\\loading\\loading_billboard01.dds",
    "scene/background": "textures\\interface\\loading\\loading_background.dds",
    "grit/noise": "textures\\effects\\terrainnoise.dds",
    "grit/grime": "textures\\architecture\\wasteland\\concreteslab01.dds",
    "grit/dirt": "textures\\landscape\\dirtpathwasteland01.dds",
    "grit/dust": "textures\\landscape\\watergravelsandnv01.dds",
    "grit/concrete": "textures\\architecture\\strip\\nv_thetops-concrete.dds",
    # Unique Mojave imagery for every page: original loading-screen billboards,
    # magazine racks, and story paintings decoded from the player's FNV archives.
    "hero/overview": "textures\\interface\\loading\\loading_billboard09.dds",
    "hero/character": "textures\\interface\\loading\\loading_screen01.dds",
    "hero/perks": "textures\\interface\\loading\\loading_magazines01.dds",
    "hero/inventory": "textures\\interface\\loading\\loading_magazines02.dds",
    "hero/quests": "textures\\interface\\loading\\loading_billboard02.dds",
    "hero/legend": "textures\\interface\\loading\\loading_billboard04.dds",
    "hero/chronicle": "textures\\interface\\loading\\loading_billboard06.dds",
    "hero/people": "textures\\interface\\loading\\loading_posters01.dds",
    "hero/saves": "textures\\interface\\loading\\loading_posters02.dds",
    "hero/settings": "textures\\interface\\loading\\loading_posters03.dds",
    "hero/system": "textures\\interface\\loading\\loading_bulletinboard04.dds",
}


class GameAssets:
    """Locate a New Vegas interface asset by logical key or Data path and return PNG bytes."""

    MAX_CACHE = 400
    _PREFERRED = ("fallout - textures2.bsa", "fallout - textures.bsa", "fallout - misc.bsa")
    _SKIP = ("fallout3", "taleoftwowastelands", "ttw", "anchorage", "thepitt", "brokensteel", "pointlookout", "zeta", "voices", "sounds", "meshes", "invalidation")

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.data_dir = self.root / "Data"
        self._archives: Optional[list[Tes4Bsa]] = None
        self._cache: dict[str, Optional[bytes]] = {}
        self._lock = threading.Lock()
        self._load_lock = threading.Lock()

    def _load_archives(self) -> list[Tes4Bsa]:
        with self._load_lock:
            if self._archives is not None:
                return self._archives
            archives: list[Tes4Bsa] = []
            if self.data_dir.is_dir():
                found = [
                    p for p in self.data_dir.glob("*.bsa")
                    if not any(s in p.name.lower() for s in self._SKIP)
                    and any(h in p.name.lower() for h in ("texture", "misc"))
                ]
                found.sort(key=lambda p: (self._PREFERRED.index(p.name.lower()) if p.name.lower() in self._PREFERRED else 99, p.name.lower()))
                for bsa in found:
                    try:
                        archives.append(Tes4Bsa(bsa))
                    except Exception:
                        continue
            self._archives = archives
            return archives

    def resolve_logical(self, key: str) -> Optional[str]:
        clean = str(key or "").strip().lower().strip("/")
        if clean in _LOGICAL_ROUTES:
            return _LOGICAL_ROUTES[clean]
        if clean.startswith("perk/"):
            slug = clean[5:].replace("-", " ").replace("_", " ").strip()
            if not slug or ".." in slug:
                return None
            # Try exact match and underscore form in BSA/loose
            for candidate_name in (f"perk_{slug}.dds", f"perk_{slug.replace(' ', '_')}.dds"):
                path = f"textures\\interface\\icons\\pipboyimages\\perks\\{candidate_name}"
                if self._read_raw(path) is not None:
                    return path
            hits = self.find("textures\\interface\\icons\\pipboyimages\\perks\\", slug.split()[0])
            return hits[0] if hits else None
        if clean.startswith("raw/"):
            sub = clean[4:].replace("/", "\\").lstrip("\\")
            if ".." in sub or ":" in sub or not sub.startswith("textures\\"):
                return None
            return sub
        if clean.startswith("textures\\interface\\"):
            if ".." in clean or ":" in clean:
                return None
            return clean
        return None

    @staticmethod
    def candidates(game_path: str) -> list[str]:
        p = str(game_path or "").strip().lower().replace("/", "\\").lstrip("\\")
        if not p or ".." in p or ":" in p:
            return []
        stem, ext = os.path.splitext(p)
        exts = [ext] if ext else []
        exts += [e for e in (".dds", ".tga") if e not in exts]
        bases = [stem] if stem.startswith("textures\\") else ["textures\\" + stem, stem]
        return [b + e for b in bases for e in exts]

    def _read_raw(self, game_path: str) -> Optional[tuple[str, bytes]]:
        for cand in self.candidates(game_path):
            loose = self.data_dir / cand.replace("\\", os.sep)
            if loose.is_file():
                try:
                    return cand, loose.read_bytes()
                except OSError:
                    pass
        for cand in self.candidates(game_path):
            for archive in self._load_archives():
                data = archive.read(cand)
                if data:
                    return cand, data
        return None

    def png(self, key_or_path: str, *, read_texture: Optional[Callable[[str], Optional[bytes]]] = None) -> Optional[bytes]:
        resolved = self.resolve_logical(key_or_path) or str(key_or_path or "").strip().lower()
        if not resolved or ".." in resolved or ":" in resolved:
            return None
        cache_key = f"map/{resolved}" if read_texture else resolved
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]
        result: Optional[bytes] = None
        try:
            if read_texture:
                raw = next(((name, data) for name in self.candidates(resolved) if (data := read_texture(name))), None)
            else:
                raw = self._read_raw(resolved)
            if raw:
                name, data = raw
                if name.endswith(".dds"):
                    w, h, rgba = _decode_dds(data)
                elif name.endswith(".tga"):
                    w, h, rgba = _decode_tga(data)
                else:
                    w = h = 0
                    rgba = bytearray()
                if w and h and w * h <= 4096 * 4096:
                    result = _encode_png(w, h, rgba)
        except Exception:
            result = None
        with self._lock:
            if len(self._cache) >= self.MAX_CACHE:
                self._cache.clear()
            self._cache[cache_key] = result
        return result

    def find(self, prefix: str, contains: str = "") -> list[str]:
        prefix = prefix.lower().replace("/", "\\")
        contains = contains.lower()
        names: set[str] = set()
        for archive in self._load_archives():
            names.update(n for n in archive.index if n.startswith(prefix) and contains in n)
        base = self.data_dir / prefix.replace("\\", os.sep)
        if base.is_dir():
            for f in base.rglob("*"):
                if f.is_file():
                    rel = str(f.relative_to(self.data_dir)).lower().replace(os.sep, "\\")
                    if contains in rel:
                        names.add(rel)
        return sorted(names)
