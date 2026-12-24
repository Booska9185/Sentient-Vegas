#!/usr/bin/env python3
"""Write Data/Sentient.esp: the records the NVSE plugin needs to make NPCs speak AI lines themselves.

Records (master FalloutNV.esm, local form IDs 0x800..):
  GLOB SentSlot    0x01000800  short; the plugin sets it to the slot about to be spoken
  QUST SentQ       0x01000801  start-game enabled, owns the topic
  DIAL SentTopic   0x01000802  topic the plugin makes the NPC Say / SayTo
  INFO x16         0x01000810-0x0100081F  response k is valid only while GetGlobalValue SentSlot == k
  DIAL SentMeet    0x01000803  legacy silent topic
                               (legacy ID retained for existing saves)
  INFO SentMeet    0x01000820  one empty response, no conditions

Voice files per response: Data/Sound/Voice/Sentient.esp/<voice type>/sentq_senttopic_<INFO id>_1.{ogg,lip},
which the plugin fills per sentence. Never touches FalloutNV.esm or any master.
"""

from __future__ import annotations

import argparse
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "Data" / "Sentient.esp"
SLOTS = 16
GLOB_ID, QUST_ID, DIAL_ID, INFO_BASE = 0x01000800, 0x01000801, 0x01000802, 0x01000810
MEET_DIAL_ID, MEET_INFO_ID = 0x01000803, 0x01000820
WALK_CELL_ID, WALK_MARKER_ID, WALK_PACKAGE_ID = 0x01000830, 0x01000831, 0x01000832
FORM_VERSION = 15
# Dialogue CTDA function index. GetIsID is 72, GetFactionRank 73, GetGlobalValue 74.
# The script opcode is 4170 (0x104A); a condition does not use that number.
FN_GET_GLOBAL_VALUE = 74


def sub(tag: str, data: bytes) -> bytes:
    return tag.encode("ascii") + struct.pack("<H", len(data)) + data


def zstr(text: str) -> bytes:
    return text.encode("cp1252") + b"\x00"


def record(tag: str, form_id: int, body: bytes, flags: int = 0) -> bytes:
    return tag.encode("ascii") + struct.pack("<IIIIHH", len(body), flags, form_id, 0, FORM_VERSION, 0) + body


def group(label: bytes, group_type: int, content: bytes) -> bytes:
    return b"GRUP" + struct.pack("<I4siHHHH", 24 + len(content), label, group_type, 0, 0, 0, 0) + content


def ctda_get_global_value(value: float, global_id: int) -> bytes:
    # type byte: comparison "equal to" (upper bits 000), no flags; then pad, comparison value, function, params, run-on, ref
    return struct.pack("<B3xfIIIII", 0x00, value, FN_GET_GLOBAL_VALUE, global_id, 0, 0, 0)


def trdt() -> bytes:
    # emotion Neutral, value 50, response number 1, no sound, flags 1 (every vanilla TRDT sampled)
    return struct.pack("<Ii4xB3xIB3x", 0, 50, 1, 0, 1)


def walk_records() -> bytes:
    # New interior cell used only to store the persistent destination marker.
    cell = record("CELL", WALK_CELL_ID, sub("EDID", zstr("SentWalkStorage")) + sub("DATA", b"\x01"))
    marker = record(
        "REFR", WALK_MARKER_ID,
        sub("EDID", zstr("SentWalkDestination")) + sub("NAME", struct.pack("<I", 0x3B)) + sub("DATA", bytes(24)),
        flags=0x400,
    )
    label = struct.pack("<I", WALK_CELL_ID)
    local_cell = WALK_CELL_ID & 0xFFFFFF
    block = struct.pack("<I", local_cell % 10)
    subblock = struct.pack("<I", (local_cell // 10) % 10)
    cells = group(b"CELL", 0, group(block, 2, group(subblock, 3,
        cell + group(label, 6, group(label, 8, marker)))))
    # Travel, must reach location, no sandbox behaviors or idle animations.
    # The engine uses the navmesh to approach the marker on foot.
    body = (sub("EDID", zstr("SentWalkToConversation"))
            + sub("PKDT", struct.pack("<IBxH4x", 0x01001002, 6, 0))
            + sub("PLDT", struct.pack("<IIi", 0, WALK_MARKER_ID, 64))
            + sub("PSDT", struct.pack("<bbBbi", -1, -1, 0, -1, 0)))
    for tag in ("POBA", "POEA", "POCA"):
        body += sub(tag, b"") + sub("INAM", bytes(4))
        body += sub("SCHR", struct.pack("<4xIIIHH", 0, 0, 0, 0, 1)) + sub("TNAM", bytes(4))
    return cells + group(b"PACK", 0, record("PACK", WALK_PACKAGE_ID, body))


def build() -> bytes:
    glob = record("GLOB", GLOB_ID, sub("EDID", zstr("SentSlot")) + sub("FNAM", b"s") + sub("FLTV", struct.pack("<f", 0.0)))
    qust = record("QUST", QUST_ID, sub("EDID", zstr("SentQ")) + sub("FULL", zstr("Sentient")) +
                  sub("DATA", struct.pack("<BB2xf", 0x01, 100, 0.0)))
    dial = record("DIAL", DIAL_ID, sub("EDID", zstr("SentTopic")) + sub("QSTI", struct.pack("<I", QUST_ID)) +
                  sub("FULL", zstr("SentTopic")) + sub("PNAM", struct.pack("<f", 50.0)) + sub("DATA", struct.pack("<BB", 0, 0)))
    infos = b""
    for k in range(SLOTS):
        prev = INFO_BASE + k - 1 if k else 0
        body = (sub("DATA", struct.pack("<BBBB", 0, 0, 0, 0)) + sub("QSTI", struct.pack("<I", QUST_ID)) +
                sub("PNAM", struct.pack("<I", prev)) + sub("TRDT", trdt()) + sub("NAM1", zstr("...")) +
                sub("NAM2", zstr("")) + sub("NAM3", zstr("")) + sub("CTDA", ctda_get_global_value(float(k), GLOB_ID)) +
                sub("SCHR", struct.pack("<4xIIIHH", 0, 0, 0, 0, 0)) + sub("NEXT", b"") +
                sub("SCHR", struct.pack("<4xIIIHH", 0, 0, 0, 0, 0)))
        infos += record("INFO", INFO_BASE + k, body)
    meet_dial = record("DIAL", MEET_DIAL_ID, sub("EDID", zstr("SentMeet")) + sub("QSTI", struct.pack("<I", QUST_ID)) +
                       sub("FULL", zstr("SentMeet")) + sub("PNAM", struct.pack("<f", 50.0)) + sub("DATA", struct.pack("<BB", 0, 0)))
    meet_info = record("INFO", MEET_INFO_ID, sub("DATA", struct.pack("<BBBB", 0, 0, 0, 0)) + sub("QSTI", struct.pack("<I", QUST_ID)) +
                       sub("PNAM", struct.pack("<I", 0)) + sub("TRDT", trdt()) + sub("NAM1", zstr("")) +
                       sub("NAM2", zstr("")) + sub("NAM3", zstr("")) +
                       sub("SCHR", struct.pack("<4xIIIHH", 0, 0, 0, 0, 0)) + sub("NEXT", b"") +
                       sub("SCHR", struct.pack("<4xIIIHH", 0, 0, 0, 0, 0)))
    records = 3 + SLOTS + 2 + 3
    hedr = sub("HEDR", struct.pack("<fII", 1.34, records, 0x833))
    tes4 = record("TES4", 0, hedr + sub("CNAM", zstr("Sentient")) + sub("SNAM", zstr("Sentient Fallout New Vegas: NPC voice slots")) +
                  sub("MAST", zstr("FalloutNV.esm")) + sub("DATA", struct.pack("<Q", 0)))
    return (tes4 + group(b"GLOB", 0, glob) + group(b"QUST", 0, qust) +
            group(b"DIAL", 0, dial + group(struct.pack("<I", DIAL_ID), 7, infos) +
                  meet_dial + group(struct.pack("<I", MEET_DIAL_ID), 7, meet_info)) + walk_records())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    data = build()
    old_times = None
    if args.out.exists():
        st = args.out.stat()
        old_times = (st.st_atime, st.st_mtime)
    args.out.write_bytes(data)
    if old_times:  # keep the file date so date-based load orders do not move the plugin
        import os
        os.utime(args.out, old_times)
    print(f"wrote {args.out} ({len(data)} bytes, {8 + SLOTS} records)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
