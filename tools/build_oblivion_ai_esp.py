"""Generate staged ``plugin/build/OblivionAIChat.esp`` for native 3D SayTo speech,
companion follow package, and dynamic written note template.

Record map (local FormIDs 0x01000800..0x01000827, master: ``Oblivion.esm``):
- ``0x01000800`` GLOB ``OAISlot``          — selects active speech slot 0..7
- ``0x01000801`` QUST ``OAIQuest``         — start-game enabled, priority 95
- ``0x01000802`` PACK ``OAIFollowPlayer``  — Follow player (distance 180)
- ``0x01000803`` BOOK ``OAINoteTemplate``  — Scroll template cloned for [NOTE]
- ``0x01000810`` DIAL ``OAIReply``         — SayTo conversation topic
- ``0x01000820..0x01000827`` INFO slots 0..7, each conditioned on
  ``GetGlobalValue OAISlot == slot`` so rotating 8 slots avoids file-lock
  collisions while prefetched lines stream in.
- ``0x01000811`` DIAL ``OAIMeet`` + ``0x01000830`` INFO — one single-space (``" "``) goodbye line.
  ``StartConversation <anchor> OAIMeet`` makes a radiant NPC walk over to the
  scene's anchor without vanilla chatter; the AI talk starts once they meet.
  Uses ``" "`` instead of an empty ``""`` NAM1 because Oblivion's
  ``DialogueResponse::GetSaveSize`` (``0x006B8460``) and ``SaveGame`` (``0x006B84A0``)
  unconditionally ``strlen`` ``BSStringT::m_data`` without a NULL check when saving
  during an active walk-over, whereas ``" "`` (matching all 70 silent INFO records
  in vanilla ``Oblivion.esm``) allocates a valid ``" \0"`` buffer.

Writes to ``plugin/build/OblivionAIChat.esp`` by default (never touches ``Data/``).
"""
from __future__ import annotations

import argparse
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "plugin" / "build" / "OblivionAIChat.esp"

FID_SLOT_GLOB = 0x01000800
FID_QUEST = 0x01000801
FID_FOLLOW_PACK = 0x01000802
FID_NOTE_BOOK = 0x01000803
FID_REPLY_DIAL = 0x01000810
FID_MEET_DIAL = 0x01000811
FID_INFO_BASE = 0x01000820
FID_MEET_INFO = 0x01000830
SLOT_COUNT = 8

# Oblivion TES4 CTDA function index for GetGlobalValue
CTDA_GET_GLOBAL_VALUE = 74
FID_PLAYER_REF = 0x00000014


def _zstr(text: str) -> bytes:
    return text.encode("cp1252", errors="replace") + b"\x00"


def _sub(tag: bytes, data: bytes) -> bytes:
    assert len(tag) == 4
    return tag + struct.pack("<H", len(data)) + data


def _record(rtype: bytes, form_id: int, subrecords: list[bytes], flags: int = 0) -> bytes:
    body = b"".join(subrecords)
    # Oblivion TES4 record header is 20 bytes: <4sIIII
    return struct.pack("<4sIIII", rtype, len(body), flags, form_id, 0) + body


def _grup(label: bytes, group_type: int, payload: bytes) -> bytes:
    # Oblivion TES4 GRUP header is 20 bytes: <4sI4sII
    assert len(label) == 4
    total_size = 20 + len(payload)
    return struct.pack("<4sI4sII", b"GRUP", total_size, label, group_type, 0) + payload


def build_esp_bytes() -> bytes:
    glob_rec = _record(
        b"GLOB",
        FID_SLOT_GLOB,
        [
            _sub(b"EDID", _zstr("OAISlot")),
            _sub(b"FNAM", b"s"),
            _sub(b"FLTV", struct.pack("<f", 0.0)),
        ],
    )

    qust_rec = _record(
        b"QUST",
        FID_QUEST,
        [
            _sub(b"EDID", _zstr("OAIQuest")),
            _sub(b"FULL", _zstr("Oblivion AI Chat")),
            # flags: 0x01 Start Game Enabled | 0x04 Allow Repeated Conversation Topics = 0x05; priority = 95
            _sub(b"DATA", struct.pack("<BB", 0x05, 95)),
        ],
    )

    pack_rec = _record(
        b"PACK",
        FID_FOLLOW_PACK,
        [
            _sub(b"EDID", _zstr("OAIFollowPlayer")),
            # PKDT (8 bytes): generalFlags=0, aiType=1 (Follow), pad[3]
            _sub(b"PKDT", struct.pack("<IB3x", 0, 1)),
            # PSDT (8 bytes): month=-1, day=-1, date=0, time=-1, duration=0
            _sub(b"PSDT", struct.pack("<bbBbi", -1, -1, 0, -1, 0)[:8]),
            # PTDT (12 bytes): targetType=0 (Specific Reference), targetID=PlayerRef (0x14), distance=180
            _sub(b"PTDT", struct.pack("<IIi", 0, FID_PLAYER_REF, 180)),
        ],
    )

    book_rec = _record(
        b"BOOK",
        FID_NOTE_BOOK,
        [
            _sub(b"EDID", _zstr("OAINoteTemplate")),
            _sub(b"FULL", _zstr("Written Note")),
            _sub(b"MODL", _zstr(r"Clutter\Books\Scroll01.nif")),
            _sub(b"MODB", struct.pack("<f", 12.0)),
            _sub(b"ICON", _zstr(r"Clutter\IconScroll1.dds")),
            _sub(b"DESC", _zstr(" ")),
            # DATA (10 bytes): flags=0x01 (Scroll), teaches=-1, value=1, weight=0.1
            _sub(b"DATA", struct.pack("<BbIf", 0x01, -1, 1, 0.1)),
        ],
    )

    dial_rec = _record(
        b"DIAL",
        FID_REPLY_DIAL,
        [
            _sub(b"EDID", _zstr("OAIReply")),
            _sub(b"QSTI", struct.pack("<I", FID_QUEST)),
            _sub(b"FULL", _zstr("OAIReply")),
            # DATA (1 byte): 1 = Conversation (valid for SayTo without polluting Topic menu)
            _sub(b"DATA", b"\x01"),
        ],
    )

    info_recs: list[bytes] = []
    for slot in range(SLOT_COUNT):
        fid = FID_INFO_BASE + slot
        subs = [
            # DATA (3 bytes): dialogueType=1 (Conversation), nextSpeaker=0, flags=0
            _sub(b"DATA", struct.pack("<BBB", 1, 0, 0)),
            _sub(b"QSTI", struct.pack("<I", FID_QUEST)),
        ]
        if slot > 0:
            subs.append(_sub(b"PNAM", struct.pack("<I", fid - 1)))
        # TRDT (16 bytes): emotionType=0 (Neutral), emotionValue=50, unused=0, responseNum=1, pad[3]
        subs.extend(
            [
                _sub(b"TRDT", struct.pack("<IIIB3x", 0, 50, 0, 1)),
                _sub(b"NAM1", _zstr(f"(OblivionAIChat slot {slot + 1})")),
                _sub(b"NAM2", b"\x00"),
                # CTDA (24 bytes): op=0x00 (Equal To), pad[3], compValue=float(slot), func=74 (GetGlobalValue), pad[2], param1=OAISlot, param2=0, pad=0
                _sub(b"CTDA", struct.pack("<B3xfH2xIII", 0x00, float(slot), CTDA_GET_GLOBAL_VALUE, FID_SLOT_GLOB, 0, 0)),
                # SCHR (20 zero bytes): matches Oblivion's runtime INFO script-header expectation
                _sub(b"SCHR", bytes(20)),
            ]
        )
        info_recs.append(_record(b"INFO", fid, subs))

    topic_children_grup = _grup(struct.pack("<I", FID_REPLY_DIAL), 7, b"".join(info_recs))

    meet_dial_rec = _record(
        b"DIAL",
        FID_MEET_DIAL,
        [
            _sub(b"EDID", _zstr("OAIMeet")),
            _sub(b"QSTI", struct.pack("<I", FID_QUEST)),
            _sub(b"FULL", _zstr("OAIMeet")),
            _sub(b"DATA", b"\x01"),  # Conversation
        ],
    )
    meet_info_rec = _record(
        b"INFO",
        FID_MEET_INFO,
        [
            # flags 0x01 = Goodbye: the walk-over conversation ends on this silent line instead of running on into
            # vanilla follow-up lines while the AI talk starts.
            _sub(b"DATA", struct.pack("<BBB", 1, 0, 0x01)),
            _sub(b"QSTI", struct.pack("<I", FID_QUEST)),
            _sub(b"TRDT", struct.pack("<IIIB3x", 0, 50, 0, 1)),
            _sub(b"NAM1", _zstr(" ")),  # single space avoids NULL BSStringT::m_data crash on save (0x006B8480)
            _sub(b"NAM2", b"\x00"),
            _sub(b"SCHR", bytes(20)),
        ],
    )
    meet_children_grup = _grup(struct.pack("<I", FID_MEET_DIAL), 7, meet_info_rec)

    body_groups = [
        _grup(b"GLOB", 0, glob_rec),
        _grup(b"BOOK", 0, book_rec),
        _grup(b"DIAL", 0, dial_rec + topic_children_grup + meet_dial_rec + meet_children_grup),
        _grup(b"QUST", 0, qust_rec),
        _grup(b"PACK", 0, pack_rec),
    ]

    # numRecords counts every record and group after TES4:
    # 5 top GRUPs + 2 topic-children GRUPs + 1 GLOB + 1 BOOK + 2 DIAL + 9 INFO + 1 QUST + 1 PACK = 22
    num_records = 6 + 5 + SLOT_COUNT + 3
    tes4_rec = _record(
        b"TES4",
        0,
        [
            _sub(b"HEDR", struct.pack("<fII", 1.0, num_records, 0x00000900)),
            _sub(b"CNAM", _zstr("OblivionAIChat")),
            _sub(b"SNAM", _zstr("Dynamic 3D SayTo voice slots, companion package, and note template for OblivionAIChat.")),
            _sub(b"MAST", _zstr("Oblivion.esm")),
            _sub(b"DATA", struct.pack("<Q", 0)),
        ],
    )
    return tes4_rec + b"".join(body_groups)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    out = args.output.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    blob = build_esp_bytes()
    out.write_bytes(blob)
    print(f"wrote {out} ({len(blob)} bytes, slots={SLOT_COUNT})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
