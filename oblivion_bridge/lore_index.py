"""Sentient NPC Engine: the lore library, built from the player's own load order (read-only).

Every active plugin, vanilla and modded, in load order (the game's live_map resolves the order through MO2):

* books, notes and terminals, split into passages;
* every dialogue line with who may say it (GetIsID / GetInFaction / GetIsClass / GetIsRace / GetInCell
  conditions in TES4-family games; the actor / faction / class / race / cell fields of a TES3 INFO);
* quest names, stage journal text and objectives;
* NPC records (name, race, class, factions, AI packages with their schedules, source plugin);
* every named thing (places, factions, people, items, quests, books) for the invented-name check,
  and the vocabulary of all that text.

The result is one SQLite file with full-text search (FTS5), rebuilt only when the load order changes.
Standard library only. Stamped into each game's Python package by stamp.py.
"""
from __future__ import annotations
import logging as _logging

import hashlib
import json
import mmap
import os
import re
import sqlite3
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

VERSION = 13
# Each game's own library version: raising one rebuilds only that game's library.
#   fallout3, newvegas 1: towns named by map markers.  skyrimse, skyrimle, fallout4 1: relationship records.
GAME_VERSIONS: dict[str, int] = {"fallout3": 1, "newvegas": 1, "skyrimse": 1, "skyrimle": 1, "fallout4": 1}
# Games whose towns are named by their map markers: they have no location tree, and their buildings' doors open onto
# unnamed exterior cells (Goodsprings, Tenpenny Tower), so without markers a saloon or a house became its own "town".
MARKER_TOWN_GAMES = ("fallout3", "newvegas")
# relationship ranks (RELA DATA), in the games' own order
_RANKS = ("lover", "ally", "confidant", "friend", "acquaintance", "rival", "foe", "enemy", "archnemesis")
# map marker types (REFR TNAM) that are places where people live: City, Settlement, Encampment, Military, Vault
_LIVED_MARKERS = (1, 2, 3, 8, 14)

# game -> (format, record header size, localized strings, light plugins)
ENGINES: dict[str, tuple[str, int, bool, bool]] = {
    "morrowind": ("tes3", 16, False, False),
    "oblivion": ("tes4", 20, False, False),
    "fallout3": ("tes4", 24, False, False),
    "newvegas": ("tes4", 24, False, False),
    "skyrimle": ("tes4", 24, True, False),
    "skyrimse": ("tes4", 24, True, True),
    "fallout4": ("tes4", 24, True, True),
}
BASE_MASTERS = {
    "morrowind": ("morrowind.esm", "tribunal.esm", "bloodmoon.esm"),
    "oblivion": ("oblivion.esm", "dlcshiveringisles.esp", "knights.esp", "dlcbattlehorncastle.esp",
                 "dlcfrostcrag.esp", "dlcthievesden.esp", "dlcvilelair.esp", "dlcmehrunesrazor.esp",
                 "dlcspelltomes.esp", "dlcorrery.esp", "dlchorsearmor.esp"),
    "fallout3": ("fallout3.esm", "anchorage.esm", "thepitt.esm", "brokensteel.esm", "pointlookout.esm", "zeta.esm"),
    "newvegas": ("falloutnv.esm", "deadmoney.esm", "honesthearts.esm", "oldworldblues.esm", "lonesomeroad.esm",
                 "gunrunnersarsenal.esm", "classicpack.esm", "mercenarypack.esm", "tribalpack.esm",
                 "caravanpack.esm"),
    "skyrimle": ("skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm"),
    "skyrimse": ("skyrim.esm", "update.esm", "dawnguard.esm", "hearthfires.esm", "dragonborn.esm"),
    "fallout4": ("fallout4.esm", "dlcrobot.esm", "dlcworkshop01.esm", "dlccoast.esm", "dlcworkshop02.esm",
                 "dlcworkshop03.esm", "dlcnukaworld.esm", "dlcultrahighresolution.esm"),
}


def is_base_plugin(game: str, plugin: str) -> bool:
    """Vanilla masters and official DLC (Creation Club content counts as vanilla too)."""
    low = (plugin or "").lower()
    return low in BASE_MASTERS.get(game, ()) or low.startswith("cc") or low.startswith("ttw") or low == "taleoftwowastelands.esm"


# Records whose FULL name goes into the names table, beyond the ones parsed in full.
NAME_TYPES = {
    b"ALCH", b"AMMO", b"ARMO", b"WEAP", b"MISC", b"KEYM", b"INGR", b"CONT", b"ACTI", b"SPEL", b"SHOU", b"CREA",
    b"BOOK", b"NOTE", b"TERM", b"FLOR", b"FURN", b"CLOT", b"SGST", b"SLGM", b"APPA", b"LIGH", b"REGN", b"HDPT",
    b"PERK", b"ENCH", b"MGEF", b"CMNY", b"CCRD", b"CHIP", b"CSNO", b"IMOD", b"RCPE", b"WTHR",
}
FULL_TYPES = {b"NPC_", b"RACE", b"CLAS", b"FACT", b"BOOK", b"NOTE", b"TERM", b"QUST", b"DIAL", b"CELL", b"WRLD",
              b"LCTN", b"PACK", b"CREA", b"KYWD", b"RELA", b"ASTP"}
# player homes and settlements: Skyrim / Fallout 4 tag their locations; the older games say it in the cell's editor id
HOME_KEYWORDS = {"loctypeplayerhouse": "house", "loctypeworkshopsettlement": "settlement"}
DEV_CELL = re.compile(r"(?i)\b(test(ing)?|holding (pen|cell)|dummy|debug|dev|unused|qa)\b")
TOWN_KEYWORDS = {"loctypecity", "loctypetown", "loctypesettlement", "loctypeworkshopsettlement"}
HOME_EDID = re.compile(r"(?i)player_?(house|home|room|suite|shack|manor|quarters)|presidentialsuite")
WANTED_TOP = FULL_TYPES | NAME_TYPES

F_GETINCELL, F_GETISCLASS, F_GETISRACE, F_GETINFACTION, F_GETISID = 67, 68, 69, 71, 72

_SUB = struct.Struct("<4sH")
_U32 = struct.Struct("<I")
_F32 = struct.Struct("<f")

PASSAGE = 420
MAX_PASSAGES = 14
WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\-]{1,30}")


# ----------------------------------------------------------------------------------------- text helpers
def _cstr(b: bytes) -> str:
    raw = bytes(b).split(b"\0", 1)[0]
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace").strip()


_TAG_RE = re.compile(r"<[^>]{0,200}>|\[pagebreak\]", re.I)
_MW_LINK_RE = re.compile(r"@([^#@]{1,60})#")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")


_NOTE_RE = re.compile(r"\{[^{}]{0,160}\}")


def clean_text(text: str) -> str:
    text = _NOTE_RE.sub(" ", _MW_LINK_RE.sub(r"\1", text or ""))   # {designer notes} in Fallout dialogue
    text = re.sub(r"<br\s*/?>|<p[^>]*>|</p>|<div[^>]*>", "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    lines = [_SPACE_RE.sub(" ", ln).strip() for ln in text.splitlines()]
    out, blank = [], False
    for ln in lines:
        if not ln:
            if not blank and out:
                out.append("")
            blank = True
            continue
        out.append(ln)
        blank = False
    return "\n".join(out).strip()


def passages(text: str, size: int = PASSAGE, limit: int = MAX_PASSAGES) -> list[str]:
    """Paragraph-aware chunks of about ``size`` characters."""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    out: list[str] = []
    cur = ""
    for p in paras:
        if len(p) > size * 1.6:
            sents = re.split(r"(?<=[.!?])\s+", p)
        else:
            sents = [p]
        for s in sents:
            if cur and len(cur) + len(s) + 1 > size:
                out.append(cur)
                cur = s
                if len(out) >= limit:
                    return out
            else:
                cur = f"{cur} {s}".strip()
    if cur and len(out) < limit:
        out.append(cur)
    return out


def split_words(edid: str) -> list[str]:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", edid or "")
    s = re.sub(r"([A-Za-z])(\d)", r"\1 \2", s)
    s = re.sub(r"[_\-]+", " ", s)
    return [w.lower() for w in s.split() if w]


# ----------------------------------------------------------------------------------------- strings tables
def _parse_strings(data: bytes, prefixed: bool) -> dict[int, str]:
    out: dict[int, str] = {}
    if not data or len(data) < 8:
        return out
    count, _size = struct.unpack_from("<II", data)
    base = 8 + 8 * count
    if base > len(data):
        return out
    for k in range(count):
        sid, off = struct.unpack_from("<II", data, 8 + 8 * k)
        a = base + off
        if a >= len(data):
            continue
        if prefixed:
            if a + 4 > len(data):
                continue
            n = _U32.unpack_from(data, a)[0]
            raw = data[a + 4:a + 4 + n].split(b"\0", 1)[0]
        else:
            b = data.find(b"\0", a)
            raw = data[a:b if b >= 0 else len(data)]
        try:
            out[sid] = raw.decode("utf-8")
        except UnicodeDecodeError:
            out[sid] = raw.decode("cp1252", "replace")
    return out


class LStrings:
    """STRINGS / DLSTRINGS / ILSTRINGS of each localized plugin, found the way the game finds them."""

    def __init__(self, read_file: Callable[[str], Optional[bytes]]):
        self.read_file = read_file
        self.tables: dict[tuple[str, str], dict[int, str]] = {}

    def table(self, plugin: str, ext: str) -> dict[int, str]:
        stem = plugin.rsplit(".", 1)[0].lower()
        key = (stem, ext)
        if key not in self.tables:
            data = None
            for lang in ("english", "en"):
                data = self.read_file(f"strings\\{stem}_{lang}.{ext}")
                if data:
                    break
            self.tables[key] = _parse_strings(data or b"", prefixed=ext != "strings")
        return self.tables[key]

    def get(self, plugin: str, sid: int, ext: str) -> str:
        if not sid:
            return ""
        s = self.table(plugin, ext).get(sid)
        if s is None:
            for other in ("strings", "dlstrings", "ilstrings"):
                if other != ext:
                    s = self.table(plugin, other).get(sid)
                    if s is not None:
                        break
        return s or ""


# ----------------------------------------------------------------------------------------- collected data
class Collected:
    def __init__(self) -> None:
        self.docs: list[tuple] = []          # (kind, title, body, plugin, place, topic)
        self.links: list[tuple[int, str, str]] = []  # (doc index, link kind, key)
        self.npcs: dict[str, dict[str, Any]] = {}
        self.names: dict[str, tuple[str, str]] = {}   # lower -> (display, kind)
        self.fid_names: dict[str, tuple[str, str]] = {}  # canonical key -> (kind, name)
        self.packs: dict[str, dict[str, Any]] = {}
        self.pending_info: list[tuple[int, list[tuple[str, str]]]] = []  # doc index, [(link kind, raw key)]
        self.quest_docs: list[int] = []
        self.refs: dict[str, tuple] = {}   # placed ref -> (NPC base key, cell key, worldspace key, grid x, grid y)
        self.loc_kw: dict[str, tuple[str, list[str], str]] = {}   # location key -> (name, keyword keys, parent)
        self.places: set[tuple[str, str]] = set()           # (town, named place in it)
        self.doors: dict[str, tuple[str, str, int, int]] = {}   # door ref -> (cell, worldspace, grid x, grid y)
        self.grid: dict[tuple[str, int, int], str] = {}     # (worldspace, x, y) -> named exterior cell
        self.marks: dict[str, tuple[str, int, int, str, int, bool]] = {}  # map marker ref -> (worldspace, x, y, name,
        #                                                                     type, quest-enabled); an override replaces it
        self.world_cells: dict[str, int] = {}                # worldspace -> exterior cell count
        self.world_parent: dict[str, str] = {}               # worldspace -> parent worldspace
        self.teleports: list[tuple[str, str]] = []           # (cell the door is in, door it leads to)
        self.cells: dict[str, tuple[str, str, str]] = {}     # cell key -> (editor id, name, location key)
        self.homes: dict[str, tuple[str, str]] = {}          # lower name -> (name, "house" | "settlement")
        self.assoc: dict[str, str] = {}                      # association type (ASTP) -> editor id ("ParentChild")
        self.relas: dict[str, tuple[str, str, int, str]] = {}  # relationship (RELA) -> (parent NPC, child NPC, rank,
        #                                                        association type); an override replaces it
        self.relations: list[tuple[str, str, str, str]] = []  # (NPC, NPC, rank, kind "parent child"), named NPCs only
        self._lines: dict[str, int] = {}

    def name(self, text: str, kind: str) -> None:
        text = (text or "").strip()
        if 2 <= len(text) <= 80 and not text.startswith(("<", "[")):
            low = text.lower()
            if low not in self.names or kind in ("place", "faction", "npc"):
                self.names[low] = (text, kind)

    def doc(self, kind: str, title: str, body: str, plugin: str, place: str = "", topic: str = "") -> int:
        if not _english(body):
            kind = "foreign"   # a translation or foreign-language mod: kept for its links, never quoted
        if kind == "line":   # the same line under several records: one entry, every speaker link kept
            seen = self._lines.get(body)
            if seen is not None:
                return seen
            self._lines[body] = len(self.docs)
        self.docs.append((kind, title or "", body, plugin, place or "", topic or ""))
        return len(self.docs) - 1


_EN = set("""the and of to a in is it you that he was for on are with as i his they be at one have this from or had by not
but what all were we when your can said there an which she do how their if will up other about out many then them these so
some her would make like him into has two more no could my than been who its now did get come may me our""".split())


def _english(text: str) -> bool:
    """False for text in another script or another language (a translation mod), so NPCs never quote it."""
    words = re.findall(r"[A-Za-z']+", text or "")
    if len(text or "") >= 40 and sum(len(w) for w in words) < 0.5 * len(re.sub(r"\s", "", text)):
        return False
    if len(words) >= 10:
        return sum(w.lower() in _EN for w in words) / len(words) >= 0.12
    return True


# ----------------------------------------------------------------------------------------- TES4 family
def _subrecords(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    i, big, n = 0, None, len(data)
    while i + 6 <= n:
        typ, size = _SUB.unpack_from(data, i)
        i += 6
        if typ == b"XXXX":
            big = _U32.unpack_from(data, i)[0]
            i += size
            continue
        if big is not None:
            size, big = big, None
        yield typ, data[i:i + size]
        i += size


class Tes4Plugin:
    def __init__(self, game: str, name: str, path: Path, header: int):
        self.game, self.name, self.path, self.header = game, name, path, header
        self._fh = open(path, "rb")
        try:
            self.mm = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
            typ, size, flags = struct.unpack_from("<4sII", self.mm, 0)
            if typ != b"TES4" or header + size > len(self.mm):
                raise ValueError(f"{name}: invalid TES4 plugin header")
            self.flags = flags
            self.localized = bool(flags & 0x80) and ENGINES[game][2]
            self.light = ENGINES[game][3] and (bool(flags & 0x200) or name.lower().endswith(".esl"))
            self.masters = [_cstr(v) for t, v in _subrecords(self.mm[header:header + size]) if t == b"MAST"]
            self.first = header + size
            self.owner_keys: list[Optional[str]] = []
        except Exception:
            if hasattr(self, "mm"):
                self.mm.close()
            self._fh.close()
            raise

    def validate_structure(self) -> int:
        """Reject truncated, non-advancing or malformed Oblivion record/group frames."""
        count = 0
        stack = [(self.first, len(self.mm))]
        while stack:
            i, end = stack.pop()
            while i < end:
                if i + self.header > end:
                    raise ValueError(f"{self.name}: incomplete frame at {i:#x}")
                typ, size, flags = struct.unpack_from("<4sII", self.mm, i)
                if typ == b"GRUP":
                    if size < self.header or i + size > end:
                        raise ValueError(f"{self.name}: malformed group at {i:#x}")
                    stack.append((i + self.header, i + size))
                    i += size
                else:
                    stop = i + self.header + size
                    if stop > end:
                        raise ValueError(f"{self.name}: malformed record at {i:#x}")
                    if flags & 0x00040000:
                        data = self.mm[i + self.header:stop]
                        if len(data) < 4 or len(zlib.decompress(data[4:])) != _U32.unpack_from(data, 0)[0]:
                            raise ValueError(f"{self.name}: malformed compressed record at {i:#x}")
                    count += 1
                    i = stop
        return count

    def close(self) -> None:
        try:
            self.mm.close()
            self._fh.close()
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[lore_index.py:325] failed: self.mm.close(): %r", _err)
            pass

    def key(self, fid: int) -> Optional[str]:
        """Canonical key of a form ID: the plugin that created it plus the low bits."""
        if not fid:
            return None
        hi = fid >> 24
        owner = self.owner_keys[hi] if hi < len(self.owner_keys) else self.owner_keys[-1]
        if owner is None:
            return None
        return f"{owner}:{fid & 0xFFFFFF:06X}"

    def owner(self, fid: int) -> str:
        hi = fid >> 24
        return self.masters[hi] if hi < len(self.masters) else self.name


class Tes4Scanner:
    def __init__(self, game: str, out: Collected, lstrings: Optional[LStrings]):
        self.game = game
        self.out = out
        self.lstrings = lstrings
        self.header = ENGINES[game][1]
        self.oblivion = game == "oblivion"
        self._cell = ""
        self._world = ""

    # -- strings
    def text(self, p: Tes4Plugin, v: bytes, ext: str = "strings") -> str:
        if p.localized and len(v) == 4 and self.lstrings is not None:
            return self.lstrings.get(p.name, _U32.unpack_from(v)[0], ext)
        return _cstr(v)

    def record(self, p: Tes4Plugin, off: int) -> tuple[bytes, int, int, bytes]:
        typ, size, flags, fid = struct.unpack_from("<4sIII", p.mm, off)
        data = p.mm[off + self.header: off + self.header + size]
        if flags & 0x00040000:
            try:
                data = zlib.decompress(data[4:])
            except zlib.error:
                data = b""
        return typ, flags, fid, data

    def scan(self, p: Tes4Plugin) -> None:
        mm, H = p.mm, self.header
        i, end = p.first, len(mm)
        while i + H <= end:
            typ, size, label = struct.unpack_from("<4sII", mm, i)
            if typ != b"GRUP":
                i += H + size
                continue
            gend = i + size
            lab = struct.pack("<I", label)
            if lab in WANTED_TOP:
                self._walk(p, i + H, gend, lab, world=None)
            i = gend

    def _walk(self, p: Tes4Plugin, start: int, end: int, top: bytes, world: Optional[str], topic: Optional[dict] = None) -> None:
        mm, H = p.mm, self.header
        i = start
        while i + H <= end:
            typ, size, label, gtype = struct.unpack_from("<4sIII", mm, i)
            if typ == b"GRUP":
                gend = i + size
                if top == b"DIAL" and gtype == 7:
                    self._walk(p, i + H, gend, b"INFO", world, topic)
                elif top in (b"CELL", b"WRLD") and gtype in (1, 2, 3, 4, 5):
                    if gtype == 1:
                        self._world = p.key(label) or ""
                    self._walk(p, i + H, gend, top, p.key(label) if gtype == 1 else world)
                elif top in (b"CELL", b"WRLD") and gtype == 6:
                    # cell children: exterior persistent refs name places; NPC placements (ACHR) say where people live
                    self._cell = p.key(label) or ""
                    self._walk(p, i + H, gend, b"REFR" if top == b"WRLD" else b"KIDS", world)
                elif top in (b"REFR", b"KIDS") and gtype in (8, 9):
                    self._walk(p, i + H, gend, top if gtype == 8 else b"TEMP", world)
                elif top == b"QUST" and gtype == 10:
                    self._walk(p, i + H, gend, b"DIAL", world)   # Fallout 4 keeps topics under their quest
                i = gend
                continue
            rec_end = i + H + size
            flags = struct.unpack_from("<I", mm, i + 8)[0]
            if not flags & 0x20:  # deleted
                if top in (b"REFR", b"KIDS", b"TEMP"):
                    if typ == b"ACHR":
                        self._achr(p, i, world)
                    elif typ == b"REFR" and top in (b"REFR", b"KIDS"):
                        self._refr(p, i, world, top == b"REFR")
                elif top == b"DIAL" and typ == b"DIAL":
                    topic = self._dial(p, i)
                elif top == b"INFO" and typ == b"INFO":
                    self._info(p, i, topic or {})
                elif typ in WANTED_TOP or typ == b"CELL":
                    self._rec(p, i, typ)
            i = rec_end

    # -- records
    def _rec(self, p: Tes4Plugin, off: int, typ: bytes) -> None:
        _t, _f, fid, data = self.record(p, off)
        key = p.key(fid)
        out = self.out
        edid = full = ""
        subs = list(_subrecords(data))
        for t, v in subs:
            if t == b"EDID":
                edid = _cstr(v)
            elif t == b"FULL" and not full:
                full = self.text(p, v)
        if typ == b"ASTP":   # an association type: "ParentChild", "Spouse", "Courting"
            if key:
                out.assoc[key] = edid
            return
        if typ == b"RELA":   # a relationship (Skyrim, Fallout 4): two NPCs, a rank and an association type
            data = next((v for t, v in subs if t == b"DATA" and len(v) >= 16), None)
            if key and data is not None:
                a, c, rank, _u, _fl, assoc = struct.unpack_from("<IIHBBI", data)
                out.relas[key] = (p.key(a) or "", p.key(c) or "", rank, (p.key(assoc) or "") if assoc else "")
            return
        kind = {b"NPC_": "npc", b"CREA": "npc", b"RACE": "race", b"CLAS": "class", b"FACT": "faction",
                b"CELL": "place", b"WRLD": "place", b"LCTN": "place", b"QUST": "quest", b"BOOK": "book",
                b"NOTE": "book", b"TERM": "terminal", b"REGN": "place"}.get(typ, "thing")
        if full:
            out.name(full, kind)
        if key and (full or edid):
            out.fid_names[key] = (kind, full or edid)
        if typ in (b"NPC_", b"CREA"):
            self._npc(p, key, edid, full, subs, typ == b"CREA")
        elif typ == b"PACK":
            self._pack(p, key, edid, subs)
        elif typ in (b"BOOK", b"NOTE", b"TERM"):
            self._book(p, typ, full or edid, subs)
        elif typ == b"QUST":
            self._quest(p, full, edid, subs)
        elif typ == b"LCTN" and key:
            kws = [p.key(x) for t, v in subs if t == b"KWDA" for x in struct.unpack_from(f"<{len(v) // 4}I", v)]
            parent = next((p.key(_U32.unpack_from(v, 0)[0]) for t, v in subs if t == b"PNAM" and len(v) >= 4), "")
            out.loc_kw[key] = (full, [k for k in kws if k], parent or "")
        elif typ == b"WRLD" and key:
            parent = next((p.key(_U32.unpack_from(v, 0)[0]) for t, v in subs if t == b"WNAM" and len(v) >= 4), "")
            if parent:
                out.world_parent[key] = parent   # a city worldspace (Whiterun, Chorrol, Diamond City) inside a bigger one
        elif typ == b"CELL" and key:
            loc = next((p.key(_U32.unpack_from(v, 0)[0]) for t, v in subs if t == b"XLCN" and len(v) >= 4), "")
            out.cells[key] = (edid, full, loc or "")
            grid = next((struct.unpack_from("<ii", v, 0) for t, v in subs if t == b"XCLC" and len(v) >= 8), None)
            if grid is not None and self._world:
                out.world_cells[self._world] = out.world_cells.get(self._world, 0) + 1
                if full:
                    out.grid[(self._world, grid[0], grid[1])] = full

    def _npc(self, p: Tes4Plugin, key: Optional[str], edid: str, full: str, subs: list, creature: bool) -> None:
        if not key:
            return
        rec = self.out.npcs.get(key) or {"key": key, "edid": edid, "name": full, "race": "", "class": "",
                                          "factions": [], "packages": [], "plugin": key.split(":", 1)[0],
                                          "creature": creature, "voice": ""}
        rec["edid"] = edid or rec["edid"]
        rec["name"] = full or rec["name"]
        facts, packs = [], []
        for t, v in subs:
            if t == b"RNAM" and len(v) >= 4:
                rec["race"] = p.key(_U32.unpack_from(v)[0]) or rec["race"]
            elif t == b"CNAM" and len(v) >= 4 and not creature:
                rec["class"] = p.key(_U32.unpack_from(v)[0]) or rec["class"]
            elif t == b"SNAM" and len(v) >= 5:
                k = p.key(_U32.unpack_from(v)[0])
                if k:
                    facts.append(k)
            elif t == b"PKID" and len(v) >= 4:
                k = p.key(_U32.unpack_from(v)[0])
                if k:
                    packs.append(k)
            elif t == b"VTCK" and len(v) >= 4:
                rec["voice"] = p.key(_U32.unpack_from(v)[0]) or ""
        if facts:
            rec["factions"] = facts
        if packs:
            rec["packages"] = packs
        self.out.npcs[key] = rec

    def _pack(self, p: Tes4Plugin, key: Optional[str], edid: str, subs: list) -> None:
        if not key:
            return
        hour, dur, ptype, loc = -1, 0, -1, ""
        for t, v in subs:
            if t == b"PSDT" and len(v) >= 8:
                hour = struct.unpack_from("<b", v, 3)[0]
                if len(v) >= 12:   # Skyrim / Fallout 4: month, weekday, date, hour, minute, 3 unused, minutes
                    dur = struct.unpack_from("<i", v, 8)[0] / 60.0
                else:
                    dur = float(struct.unpack_from("<i", v, 4)[0])
            elif t == b"PKDT" and len(v) >= 4:
                ptype = v[2] if (self.oblivion and len(v) < 8) else (v[4] if len(v) >= 5 else -1)
            elif t == b"PLDT" and len(v) >= 8 and _U32.unpack_from(v, 0)[0] == 1:   # "in cell"
                loc = p.key(_U32.unpack_from(v, 4)[0]) or ""
        self.out.packs[key] = {"edid": edid, "hour": hour, "dur": dur, "type": ptype, "loc": loc}

    def _book(self, p: Tes4Plugin, typ: bytes, title: str, subs: list) -> None:
        texts: list[str] = []
        for t, v in subs:
            if typ == b"BOOK" and t in (b"DESC",):
                texts.append(self.text(p, v, "dlstrings"))
            elif typ == b"NOTE" and t == b"TNAM":
                texts.append(self.text(p, v, "dlstrings"))
            elif typ == b"TERM" and t in (b"DESC", b"RNAM", b"ITXT", b"UNAM"):
                texts.append(self.text(p, v, "dlstrings"))
        body = clean_text("\n\n".join(x for x in texts if x))
        if len(body) < 40:
            return
        kind = {b"TERM": "terminal", b"NOTE": "note"}.get(typ, "book")
        for n, chunk in enumerate(passages(body)):
            self.out.doc(kind, title if n == 0 else f"{title} ({n + 1})", chunk, p.name)

    def _quest(self, p: Tes4Plugin, full: str, edid: str, subs: list) -> None:
        if full:
            self.out.name(full, "quest")
        entries: list[str] = []
        for t, v in subs:
            if t == b"CNAM" and len(v) > 4 or (t == b"CNAM" and p.localized and len(v) == 4):
                s = clean_text(self.text(p, v, "dlstrings"))
                if len(s) > 20:
                    entries.append(s)
            elif t == b"NNAM":
                s = clean_text(self.text(p, v, "dlstrings"))
                if len(s) > 8:
                    entries.append(s)
        if entries and (full or edid):
            body = " ".join(dict.fromkeys(entries))
            for n, chunk in enumerate(passages(body, limit=6)):
                idx = self.out.doc("quest", full or edid, chunk, p.name)
                self.out.quest_docs.append(idx)

    def _dial(self, p: Tes4Plugin, off: int) -> dict:
        _t, _f, fid, data = self.record(p, off)
        edid = full = ""
        for t, v in _subrecords(data):
            if t == b"EDID":
                edid = _cstr(v)
            elif t == b"FULL":
                full = self.text(p, v)
        return {"edid": edid, "full": full}

    def _info(self, p: Tes4Plugin, off: int, topic: dict) -> None:
        _t, _f, fid, data = self.record(p, off)
        lines: list[str] = []
        links: list[tuple[str, str]] = []
        for t, v in _subrecords(data):
            if t == b"NAM1":
                s = self.text(p, v, "ilstrings")
                if s:
                    lines.append(s)
            elif t in (b"CTDA", b"CTDT") and len(v) >= 16:
                kind = v[0]
                if kind & 0x02 and (self.oblivion or len(v) < 28):   # run on target
                    continue
                op = kind >> 5
                func = struct.unpack_from("<H", v, 8)[0] & 0x0FFF
                param = _U32.unpack_from(v, 12)[0]
                comp = _F32.unpack_from(v, 4)[0] if not kind & 0x04 else 1.0
                if len(v) >= 28 and not self.oblivion:
                    run_on = _U32.unpack_from(v, 20)[0]
                    if run_on not in (0,):
                        continue
                positive = (op == 0 and comp >= 1.0) or (op == 1 and comp == 0.0)
                if not positive:
                    continue
                k = p.key(param)
                if not k:
                    continue
                link = {F_GETISID: "speaker", F_GETINFACTION: "faction", F_GETISCLASS: "class",
                        F_GETISRACE: "race", F_GETINCELL: "cell"}.get(func)
                if link:
                    links.append((link, k))
        text = clean_text(" ".join(lines))
        if len(text) < 6:
            return
        title = topic.get("full") or topic.get("edid") or ""
        idx = self.out.doc("line", title, text, p.owner(fid), topic=topic.get("edid", ""))
        if links:
            self.out.pending_info.append((idx, links))

    def _achr(self, p: Tes4Plugin, off: int, world: Optional[str]) -> None:
        """An NPC placed in the world: the cell (or worldspace) they stand in is where they live."""
        _t, _f, fid, data = self.record(p, off)
        for t, v in _subrecords(data):
            if t == b"NAME" and len(v) >= 4:
                base = p.key(_U32.unpack_from(v, 0)[0])
                ref = p.key(fid)
                if base and ref:
                    pos = next((struct.unpack_from("<ff", d, 0) for t2, d in _subrecords(data) if t2 == b"DATA" and len(d) >= 8),
                               (0.0, 0.0))
                    self.out.refs[ref] = (base, self._cell, world or "", int(pos[0] // 4096), int(pos[1] // 4096))
                return

    def _refr(self, p: Tes4Plugin, off: int, world: Optional[str], named: bool) -> None:
        """Persistent references: an exterior marker's name is a place; a door says which street a building opens onto."""
        _t, _f, fid, data = self.record(p, off)
        ref = p.key(fid)
        is_door, pos, mark, mtype, quest = False, (0.0, 0.0), "", -1, False
        for t, v in _subrecords(data):
            if t == b"FULL" and named:
                name = self.text(p, v)
                if name:
                    self.out.name(name, "place")
                    mark = name
            elif t == b"TNAM" and named and v:
                mtype = v[0]   # map marker type
            elif t == b"XESP":
                quest = True   # enabled by a quest (a hidden Broken Steel marker named "Holy Light Monastery" sits by Vault 101)
            elif t == b"XTEL" and len(v) >= 4 and ref:
                dest = p.key(_U32.unpack_from(v, 0)[0])
                if dest:
                    self.out.teleports.append((self._cell, dest))
                    is_door = True
            elif t == b"DATA" and len(v) >= 8:
                pos = struct.unpack_from("<ff", v, 0)
        if is_door:
            self.out.doors[ref] = (self._cell, world or "", int(pos[0] // 4096), int(pos[1] // 4096))
        if mark and world and ref:
            self.out.marks[ref] = (world, int(pos[0] // 4096), int(pos[1] // 4096), mark, mtype, quest)


# ----------------------------------------------------------------------------------------- TES3 (Morrowind)
_R3 = struct.Struct("<4sIII")
_S3 = struct.Struct("<4sI")


def _subs3(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    pos, n = 0, len(data)
    while pos + 8 <= n:
        kind, size = _S3.unpack_from(data, pos)
        pos += 8
        yield kind, data[pos:pos + size]
        pos += size


TES3_WANTED = {b"NPC_", b"CREA", b"CLAS", b"RACE", b"FACT", b"BOOK", b"DIAL", b"INFO", b"CELL", b"REGN",
               b"ALCH", b"APPA", b"ARMO", b"CLOT", b"INGR", b"LOCK", b"MISC", b"PROB", b"REPA", b"WEAP",
               b"SPEL", b"ENCH", b"LIGH", b"CONT", b"ACTI"}


class Tes3Scanner:
    def __init__(self, out: Collected):
        self.out = out
        self.topic: dict[str, Any] = {}

    def scan(self, name: str, path: Path) -> None:
        with open(path, "rb") as fh:
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                i, end = 0, len(mm)
                while i + 16 <= end:
                    typ, size, _h1, flags = _R3.unpack_from(mm, i)
                    body = i + 16
                    if typ in TES3_WANTED and not flags & 0x20:
                        self._rec(name, typ, mm[body:body + size])
                    i = body + size
            finally:
                mm.close()

    def _rec(self, plugin: str, typ: bytes, data: bytes) -> None:
        out = self.out
        subs = list(_subs3(data))
        get = {}
        for t, v in subs:
            get.setdefault(t, v)
        rid = _cstr(get.get(b"NAME", b"")).lower()
        full = _cstr(get.get(b"FNAM", b"")) if typ != b"INFO" else ""
        if typ == b"DIAL":
            dtype = get.get(b"DATA", b"\0")[0] if get.get(b"DATA") else 0
            self.topic = {"id": _cstr(get.get(b"NAME", b"")), "type": dtype}
            if dtype == 4:
                out.name(self.topic["id"], "quest")
            return
        if typ == b"INFO":
            self._info(plugin, get)
            return
        kind = {b"NPC_": "npc", b"CREA": "npc", b"CLAS": "class", b"RACE": "race", b"FACT": "faction",
                b"CELL": "place", b"REGN": "place", b"BOOK": "book"}.get(typ, "thing")
        if typ == b"CELL":
            full = _cstr(get.get(b"NAME", b""))
            if full:
                out.name(full.split(",")[0].strip(), "place")
                if "," in full:   # "Vivec, Arena Canalworks": people say the part after the comma
                    out.name(full.split(",", 1)[1].strip(), "place")
                out.name(full, "place")
                out.fid_names[f"cell:{full.lower()}"] = ("place", full)
            where = full or _cstr(get.get(b"RGNN", b""))
            if where:   # NPCs placed in this cell live here (FRMR starts a reference; its NAME is the object)
                ref = False
                for t, v in subs:
                    if t == b"FRMR":
                        ref = True
                    elif t == b"NAME" and ref:
                        ref = False
                        obj = _cstr(v).lower()
                        if obj in out.npcs and not out.npcs[obj].get("home"):
                            out.npcs[obj]["home"] = where
            return
        if full:
            out.name(full, kind)
        if rid:
            out.fid_names[f"{typ.decode().lower().rstrip('_')}:{rid}"] = (kind, full or rid)
        if typ in (b"NPC_", b"CREA"):
            factions = [_cstr(get[b"ANAM"]).lower()] if get.get(b"ANAM") else []
            ai = []
            for t, v in subs:
                if t == b"AI_W":
                    ai.append({"edid": "wander", "hour": -1, "dur": 0, "type": 5, "loc": ""})
                elif t == b"AI_T":
                    ai.append({"edid": "travel", "hour": -1, "dur": 0, "type": 6, "loc": ""})
            out.npcs[rid] = {"key": rid, "edid": rid, "name": full, "race": f"race:{_cstr(get.get(b'RNAM', b'')).lower()}" if get.get(b"RNAM") else "",
                             "class": f"clas:{_cstr(get.get(b'CNAM', b'')).lower()}" if get.get(b"CNAM") else "",
                             "factions": [f"fact:{f}" for f in factions if f], "packages": ai, "plugin": plugin,
                             "creature": typ == b"CREA", "voice": ""}
        elif typ == b"BOOK":
            body = clean_text(_cstr(get.get(b"TEXT", b"")))
            if len(body) >= 40:
                for n, chunk in enumerate(passages(body)):
                    out.doc("book", full if n == 0 else f"{full} ({n + 1})", chunk, plugin)

    def _info(self, plugin: str, get: dict) -> None:
        text = clean_text(_cstr(get.get(b"NAME", b"")))
        if len(text) < 6:
            return
        topic = self.topic.get("id", "")
        if self.topic.get("type") == 4:
            idx = self.out.doc("quest", topic, text, plugin)
            self.out.quest_docs.append(idx)
            return
        if self.topic.get("type") not in (0, 1, 2):
            return
        place = _cstr(get.get(b"ANAM", b""))
        idx = self.out.doc("line", topic, text, plugin, place=place, topic=topic)
        links = []
        for sub, kind, prefix in ((b"ONAM", "speaker", ""), (b"FNAM", "faction", "fact:"), (b"CNAM", "class", "clas:"),
                                  (b"RNAM", "race", "race:")):
            v = _cstr(get.get(sub, b"")).lower()
            if v and v != "ffff":
                links.append((kind, prefix + v))
        if place:
            links.append(("cell", f"cell:{place.lower()}"))
        if links:
            self.out.pending_info.append((idx, links))


# ----------------------------------------------------------------------------------------- build
SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE docs(id INTEGER PRIMARY KEY, kind TEXT, title TEXT, body TEXT, plugin TEXT, place TEXT, topic TEXT);
CREATE TABLE links(doc INTEGER, kind TEXT, key TEXT);
CREATE TABLE npcs(key TEXT PRIMARY KEY, edid TEXT, name TEXT, race TEXT, class TEXT, factions TEXT, packages TEXT,
                  plugin TEXT, creature INTEGER, voice TEXT, race_key TEXT, class_key TEXT, faction_keys TEXT, home TEXT,
                  town TEXT, world TEXT);
CREATE TABLE places(town TEXT, name TEXT);
CREATE TABLE names(lname TEXT PRIMARY KEY, name TEXT, kind TEXT) WITHOUT ROWID;
CREATE TABLE keynames(key TEXT PRIMARY KEY, kind TEXT, name TEXT) WITHOUT ROWID;
CREATE TABLE vocab(word TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE homes(lname TEXT PRIMARY KEY, name TEXT, kind TEXT) WITHOUT ROWID;
CREATE TABLE relations(a TEXT, b TEXT, rank TEXT, kind TEXT);
CREATE VIRTUAL TABLE docs_fts USING fts5(title, body, content='docs', content_rowid='id', tokenize='porter unicode61');
"""


def load_order_signature(order: list[tuple[str, Path]], game: str = "") -> str:
    h = hashlib.sha1(f"v{VERSION}".encode())
    if game in GAME_VERSIONS:
        h.update(f"/{game}{GAME_VERSIONS[game]}".encode())
    for name, path in order:
        try:
            st = path.stat()
            h.update(f"{name.lower()}|{st.st_size}|{int(st.st_mtime)}\n".encode())
        except OSError:
            h.update(f"{name.lower()}|missing\n".encode())
    return h.hexdigest()[:16]


def authoritative_path(game_root: Path, game: str = "oblivion") -> Path:
    """The native game-root library, not a duplicate under SENTIENT_HOME."""
    return Path(game_root).resolve() / "npc_mind_data" / f"lore_{game}.sqlite"


# Only successful attestation grants readers a bounded freshness lease. No
# resolver, build, or long-held build lock runs on dialogue/playback threads.
_ATTESTATION_TTL = 3.0
_attest_lock = threading.Lock()
_attested: dict[Path, tuple] = {}
_generation = 0


def _db_stamp(path: Path) -> tuple:
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def revoke_attestation(db_path: Path) -> None:
    with _attest_lock:
        _attested.pop(Path(db_path).resolve(), None)


def attestation_token(db_path: Path) -> int | None:
    """Return generation only while the same DB is covered by a fresh lease."""
    path = Path(db_path).resolve()
    with _attest_lock:
        state = _attested.get(path)
    if state is None or time.monotonic() > state[4]:
        return None
    try:
        same_file = _db_stamp(path) == state[0]
    except OSError:
        same_file = False
    with _attest_lock:
        latest = _attested.get(path)
        if latest is None or latest[:4] != state[:4]:
            return None   # a different generation was published while checking this one
        if not same_file:
            _attested.pop(path, None)
            return None
        return latest[3] if time.monotonic() <= latest[4] else None


def _grant_attestation(game: str, db_path: Path, expected: str, snapshot: tuple, source: str) -> None:
    global _generation
    path = Path(db_path).resolve()
    identity = (_db_stamp(path), expected, (snapshot, source))
    with _attest_lock:
        old = _attested.get(path)
        changed = old is None or old[:3] != identity
        if changed:
            _generation += 1
        token = _generation if changed else old[3]
        _attested[path] = (*identity, token, time.monotonic() + _ATTESTATION_TTL)
    if changed:
        for fn in list(_on_built):
            try:
                fn(game, path)
            except Exception as e:
                _logging.getLogger("oblivion_bridge").warning("lore reader reload failed: %s", e)


def _manifest_snapshot(order: list[tuple[str, Path]]) -> tuple:
    """Identity of the resolved winning files; precise stat and path, no writes."""
    if not order:
        raise ValueError("empty resolved plugin manifest")
    seen = set()
    snapshot = []
    for name, path in order:
        key = name.casefold()
        if not key or key in seen:
            raise ValueError(f"duplicate or empty plugin identity: {name!r}")
        seen.add(key)
        winner = Path(path).resolve(strict=True)
        if not winner.is_file():
            raise ValueError(f"plugin is not a file: {name} ({winner})")
        stat = winner.stat()
        snapshot.append((key, str(winner), stat.st_size, stat.st_mtime_ns))
    return tuple(snapshot)


def _finish(out: Collected, game: str) -> None:
    """Resolve pending condition links to names, and NPC race / class / faction keys to their names."""
    names = out.fid_names
    resolved: list[tuple[int, str, str]] = []
    for idx, links in out.pending_info:
        for kind, key in links:
            resolved.append((idx, kind, key))
            if kind == "cell":
                nm = names.get(key)
                if nm:
                    d = out.docs[idx]
                    out.docs[idx] = (d[0], d[1], d[2], d[3], nm[1], d[5])
    out.links = resolved
    for rec in out.npcs.values():
        rec["race_name"] = (names.get(rec.get("race") or "") or ("", ""))[1]
        rec["class_name"] = (names.get(rec.get("class") or "") or ("", ""))[1]
        rec["faction_names"] = [n for n in ((names.get(f) or ("", ""))[1] for f in rec.get("factions") or []) if n]
        packs = []
        for pk in rec.get("packages") or []:
            if isinstance(pk, dict):
                packs.append(pk)
            elif pk in out.packs:
                pd = dict(out.packs[pk])
                pd["place"] = (names.get(pd.get("loc") or "") or ("", ""))[1]
                packs.append(pd)
        rec["package_list"] = packs

    def shown(key: str) -> str:   # a cell or worldspace with a real in-game name (not an editor id)
        nm = names.get(key or "")
        return nm[1] if nm and nm[1].lower() in out.names else ""

    def root(world: str) -> str:
        seen = set()
        while world in out.world_parent and world not in seen:
            seen.add(world)
            world = out.world_parent[world]
        return world

    def spot(world: str, gx: int, gy: int) -> str:
        """The named exterior cell at (or within three cells of) a map position."""
        for r in range(4):
            best = [out.grid.get((world, gx + dx, gy + dy)) for dx in range(-r, r + 1) for dy in range(-r, r + 1)
                    if max(abs(dx), abs(dy)) == r]
            best = [b for b in best if b and b.lower() in out.names]
            if best:
                return best[0]
        return ""

    by_marker = game in MARKER_TOWN_GAMES
    mark_grid: dict[tuple[str, int, int], list[tuple[str, int]]] = {}
    for mworld, mx, my, mname, mkind, mquest in out.marks.values():
        if not mquest:   # a quest's own marker is not a place on the map
            mark_grid.setdefault((mworld, mx, my), []).append((mname, mkind))

    def marker_near(world: str, gx: int, gy: int) -> str:
        """The map marker a place stands by (Fallout 3 / New Vegas): the nearest lived-in one (city, settlement,
        camp, base, vault) within three cells, else any marker in the same or the next cell."""
        rings = [[m for dx in range(-r, r + 1) for dy in range(-r, r + 1) if max(abs(dx), abs(dy)) == r
                  for m in mark_grid.get((world, gx + dx, gy + dy), ())] for r in range(4)]
        for ring in rings:
            lived = [name for name, kind in ring if kind in _LIVED_MARKERS]
            if lived:
                return lived[0]
        for ring in rings[:2]:
            if ring:
                return ring[0][0]
        return ""

    # where people live: town (from the location tree in Skyrim / Fallout 4, the cell name elsewhere) and world
    def kw(k: str) -> str:
        return (names.get(k) or ("", ""))[1].lower()

    def town_of(loc: str) -> str:
        seen, hab = set(), ""
        while loc and loc not in seen and loc in out.loc_kw:
            seen.add(loc)
            lname, kws, parent = out.loc_kw[loc]
            eds = {kw(k) for k in kws}
            if lname and eds & TOWN_KEYWORDS:
                return lname
            if lname and not hab and "loctypehabitation" in eds:
                hab = lname
            loc = parent
        return hab

    def top_of(loc: str) -> str:
        seen, top = set(), ""
        while loc and loc not in seen and loc in out.loc_kw:
            seen.add(loc)
            top = out.loc_kw[loc][0] or top
            loc = out.loc_kw[loc][2]
        return top

    cell_loc = {ck: loc for ck, (_e, _f, loc) in out.cells.items() if loc}
    # a "world" is a real land (Skyrim, Solstheim, the Mojave, a new-lands mod), not a city or a small separate space
    big_worlds = {shown(w).lower() for w, n in out.world_cells.items() if n >= 150 and shown(w)}
    leads: dict[str, list[tuple[str, str]]] = {}
    for cell, dest in out.teleports:
        if cell and dest in out.doors:
            leads.setdefault(cell, []).append(out.doors[dest])

    def outside(cell: str) -> tuple[str, str]:
        """(town, world) for an interior: the named exterior cell or worldspace its doors open onto."""
        seen, frontier = {cell}, [cell]
        for _hop in range(3):
            nxt = []
            for c in frontier:
                for dcell, dworld, gx, gy in leads.get(c, []):
                    if dworld:
                        small = out.world_cells.get(dworld, 0) < 400   # a city worldspace (Chorrol, Megaton, the Strip)
                        town = shown(dcell) or (shown(dworld) if small else spot(dworld, gx, gy))
                        if not town and by_marker:
                            town = marker_near(dworld, gx, gy)
                        return (town, shown(root(dworld)))
                    if dcell and dcell not in seen:
                        seen.add(dcell)
                        nxt.append(dcell)
            frontier = nxt
        return ("", "")
    for base, cell, world, gx, gy in out.refs.values():
        rec = out.npcs.get(base)
        if rec is None or rec.get("home"):
            continue
        rec["home"] = shown(cell) or shown(world)
        loc = cell_loc.get(cell, "")
        out_town, out_world = outside(cell) if not world and not loc else ("", "")
        town = town_of(loc) or out_town or rec["home"]
        if world and out.world_cells.get(world, 0) >= 400 and town == shown(world):
            town = spot(world, gx, gy)   # out in the open: the nearest named place, not the whole wasteland
            if not town and by_marker:
                town = marker_near(world, gx, gy)
        rec["town"] = "" if DEV_CELL.search(town or "") else town
        cand = shown(root(world)) if world else (top_of(loc) or out_world)
        rec["world"] = cand if cand.lower() in big_worlds and not DEV_CELL.search(cand) else ""
        if DEV_CELL.search(rec["home"] or ""):
            rec["home"] = ""
    for ck, (_e, full, loc) in out.cells.items():
        t = town_of(loc) if loc else outside(ck)[0]
        if t and full and full.lower() in out.names and full.lower() != t.lower():
            out.places.add((t, full))
    for a, b, rank, assoc in out.relas.values():   # relationships between named people, from every plugin
        if a in out.npcs and b in out.npcs:
            kind = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", out.assoc.get(assoc, "")).strip().lower()
            out.relations.append((a, b, _RANKS[rank] if rank < len(_RANKS) else "", kind))
    if game == "morrowind":   # "Balmora, Lucky Lockup": the town is the part before the comma
        for rec in out.npcs.values():
            if rec.get("home"):
                rec["town"] = rec["home"].split(",")[0].strip()
        for low, (kind, full) in list(out.fid_names.items()):
            if low.startswith("cell:") and "," in full:
                out.places.add((full.split(",")[0].strip(), full.split(",", 1)[1].strip()))

    home_locs: dict[str, str] = {}
    for loc, (lname, kws, _parent) in out.loc_kw.items():
        kinds = [HOME_KEYWORDS.get((names.get(k) or ("", ""))[1].lower(), "") for k in kws]
        kind = "house" if "house" in kinds else ("settlement" if "settlement" in kinds else "")
        if kind:
            home_locs[loc] = kind
            if lname:
                out.homes[lname.lower()] = (lname, kind)
    plain: set[str] = set()
    from_cells: dict[str, tuple[str, str]] = {}
    for edid, full, loc in out.cells.values():
        kind = home_locs.get(loc) or ("house" if HOME_EDID.search(edid or "") else "")
        if not full:
            continue
        if kind:
            from_cells.setdefault(full.lower(), (full, kind))
        else:
            plain.add(full.lower())
    for low, v in from_cells.items():
        if low not in plain:   # "Sewer", "Holding Cell": names other, ordinary cells share are not a home
            out.homes.setdefault(low, v)


def build(game: str, game_root: Path, db_path: Path, resolve_load_order: Callable, read_file: Optional[Callable] = None,
          log: Callable[[str], None] = print) -> dict[str, Any]:
    """Scan the load order into ``db_path``. Returns a summary."""
    t0 = time.time()
    revoke_attestation(db_path)
    fmt, header, localized, light = ENGINES[game]
    order, source = resolve_load_order(Path(game_root))
    snapshot = _manifest_snapshot(order)
    sig = load_order_signature(order, game)
    out = Collected()
    runtime: list[tuple[str, bool]] = [] if fmt != "tes3" else [(n.lower(), False) for n, _ in order]
    if fmt == "tes3":
        sc3 = Tes3Scanner(out)
        for name, path in order:
            try:
                sc3.scan(name, path)
            except Exception as e:
                raise RuntimeError(f"incomplete lore scan: {name}: {e}") from e
    else:
        lstr = LStrings(read_file) if (localized and read_file) else None
        sc = Tes4Scanner(game, out, lstr)
        # Process each plugin completely or fail (a skipped plugin shifts runtime IDs).
        seen = set()
        for name, path in order:
            p = Tes4Plugin(game, name, path, header)
            try:
                if game == "oblivion":
                    missing = [m for m in p.masters if m.casefold() not in seen]
                    if missing:
                        raise ValueError(f"{name}: unresolved or out-of-order masters {missing!r}")
                    p.validate_structure()
                p.owner_keys = [m.lower() for m in p.masters] + [p.name.lower()]
                sc.scan(p)
                runtime.append((name.lower(), p.light))
                seen.add(name.casefold())
            finally:
                p.close()
    _finish(out, game)
    tmp = db_path.with_suffix(".building")
    tmp.unlink(missing_ok=True)  # a leftover from a failed build; any other error stops this build and is logged
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(tmp))
    try:
        con.executescript(SCHEMA)
        con.executemany("INSERT INTO docs(id, kind, title, body, plugin, place, topic) VALUES (?,?,?,?,?,?,?)",
                        ((i + 1, *d) for i, d in enumerate(out.docs)))
        con.executemany("INSERT INTO links(doc, kind, key) VALUES (?,?,?)", ((i + 1, k, key) for i, k, key in out.links))
        con.execute("CREATE INDEX links_key ON links(kind, key)")
        con.execute("CREATE INDEX links_doc ON links(doc)")
        con.executemany(
            "INSERT OR REPLACE INTO npcs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ((r["key"], r.get("edid", ""), r.get("name", ""), r.get("race_name", ""), r.get("class_name", ""),
              json.dumps(r.get("faction_names", [])), json.dumps(r.get("package_list", [])), r.get("plugin", ""),
              1 if r.get("creature") else 0, r.get("voice", ""), r.get("race") or "", r.get("class") or "",
              json.dumps(r.get("factions") or []), r.get("home") or "", r.get("town") or "", r.get("world") or "")
             for r in out.npcs.values()))
        con.execute("CREATE INDEX npcs_town ON npcs(town COLLATE NOCASE)")
        con.executemany("INSERT INTO places VALUES (?,?)", sorted(out.places))
        con.execute("CREATE INDEX places_town ON places(town COLLATE NOCASE)")
        con.execute("CREATE INDEX npcs_name ON npcs(name COLLATE NOCASE)")
        con.executemany("INSERT OR REPLACE INTO names VALUES (?,?,?)", ((k, v[0], v[1]) for k, v in out.names.items()))
        con.executemany("INSERT OR REPLACE INTO keynames VALUES (?,?,?)", ((k, v[0], v[1]) for k, v in out.fid_names.items()))
        con.executemany("INSERT OR REPLACE INTO homes VALUES (?,?,?)", ((k, v[0], v[1]) for k, v in out.homes.items()))
        con.executemany("INSERT INTO relations VALUES (?,?,?,?)", out.relations)
        vocab: set[str] = set()
        for d in out.docs:
            vocab.update(w.lower() for w in WORD_RE.findall(d[2]))
        for low in out.names:
            vocab.update(w.lower() for w in WORD_RE.findall(low))
        con.executemany("INSERT OR IGNORE INTO vocab VALUES (?)", ((w,) for w in vocab))
        con.execute("INSERT INTO docs_fts(docs_fts) VALUES ('rebuild')")
        summary = {"game": game, "signature": sig, "source": source, "plugins": len(order),
                   "docs": len(out.docs), "lines": sum(1 for d in out.docs if d[0] == "line"),
                   "books": sum(1 for d in out.docs if d[0] in ("book", "terminal")),
                   "quests": len(out.quest_docs), "npcs": len(out.npcs), "names": len(out.names),
                   "vocab": len(vocab), "seconds": round(time.time() - t0, 1),
                   "mod_plugins": [n for n, _ in order if not is_base_plugin(game, n)],
                   "runtime_order": runtime, "manifest": snapshot, "scan_complete": True}
        con.executemany("INSERT INTO meta VALUES (?,?)", ((k, json.dumps(v)) for k, v in summary.items()))
        con.commit()
    finally:
        con.close()
    # Do not publish if the actual resolver source or winner identity changed during scan.
    latest, latest_source = resolve_load_order(Path(game_root))
    if latest_source != source or _manifest_snapshot(latest) != snapshot:
        raise RuntimeError("resolved plugin manifest changed during lore build; index not published")
    # Readers (npc_mind keeps a read-only connection per thread) hold the old file open, and Windows refuses to
    # replace an open file ("[WinError 5] Access is denied", 2026-12-15). SQLite's backup copies the new library into
    # the existing file under its own write lock, which open readers allow; they reopen when its mtime changes.
    if db_path.exists():
        src = sqlite3.connect(str(tmp))
        dst = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        tmp.unlink()
    else:
        os.replace(tmp, db_path)
    log(f"[NPC ENGINE] lore library built for {game}: {summary['docs']} passages/lines, {summary['npcs']} NPCs, "
        f"{summary['names']} names from {summary['plugins']} plugins in {summary['seconds']} s")
    latest, latest_source = resolve_load_order(Path(game_root))
    if (latest_source != source or _manifest_snapshot(latest) != snapshot
            or not manifest_attested(db_path, sig, snapshot, source)):
        revoke_attestation(db_path)
        raise RuntimeError("published index cannot be attested against current manifest")
    _grant_attestation(game, db_path, sig, snapshot, source)
    return summary


_on_built: list[Callable[[str, Path], None]] = []


def on_built(fn: Callable[[str, Path], None]) -> None:
    """Call fn(game, db_path) after each rebuild in this process (the World Engine reloads its people and places)."""
    _on_built.append(fn)


def current_signature(db_path: Path) -> str:
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT v FROM meta WHERE k='signature'").fetchone()
            value = json.loads(row[0]) if row else ""
            return value if isinstance(value, str) else ""
        finally:
            con.close()
    except (sqlite3.Error, ValueError, TypeError):
        return ""


def manifest_attested(db_path: Path, expected: str, snapshot: tuple, source: str) -> bool:
    """Legacy/malformed/stale databases are not current merely because a file exists."""
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            meta = {k: json.loads(v) for k, v in con.execute("SELECT k,v FROM meta WHERE k IN ('signature','manifest','source','scan_complete','plugins','runtime_order')")}
            return (meta.get("signature") == expected and meta.get("source") == source
                    and meta.get("scan_complete") is True and meta.get("plugins") == len(snapshot)
                    and meta.get("manifest") == [list(row) for row in snapshot]
                    and [row[0] for row in meta.get("runtime_order", ())] == [row[0] for row in snapshot])
        finally:
            con.close()
    except (sqlite3.Error, ValueError, TypeError, IndexError):
        return False


def refresh_attestation(game: str, game_root: Path, db_path: Path, resolve_load_order: Callable) -> bool:
    """Read-only check for a background freshness lease; never calls build/ensure."""
    try:
        order, source = resolve_load_order(Path(game_root))
        snapshot = _manifest_snapshot(order)
        expected = load_order_signature(order, game)
        if manifest_attested(db_path, expected, snapshot, source):
            _grant_attestation(game, db_path, expected, snapshot, source)
            return True
    except Exception as exc:
        _logging.getLogger("oblivion_bridge").warning("read-only lore reattestation failed: %s", exc)
    revoke_attestation(db_path)
    return False


_build_lock = threading.Lock()


def ensure(game: str, game_root: Path, db_path: Path, resolve_load_order: Callable, read_file: Optional[Callable] = None,
           log: Callable[[str], None] = print) -> bool:
    """Build the library if the load order changed since it was last built. True when it is current."""
    with _build_lock:
        try:
            order, source = resolve_load_order(Path(game_root))
            snapshot = _manifest_snapshot(order)
            expected = load_order_signature(order, game)
        except Exception as e:
            revoke_attestation(db_path)
            log(f"[NPC ENGINE] lore: load order unreadable: {e}; existing index is not attested")
            return False
        if db_path.is_file() and manifest_attested(db_path, expected, snapshot, source):
            _grant_attestation(game, db_path, expected, snapshot, source)
            return True
        revoke_attestation(db_path)
        try:
            build(game, game_root, db_path, resolve_load_order, read_file, log)
            latest, latest_source = resolve_load_order(Path(game_root))
            if (latest_source != source or _manifest_snapshot(latest) != snapshot
                    or not manifest_attested(db_path, expected, snapshot, source)):
                raise RuntimeError("built index does not match the requested resolved manifest")
            return True
        except Exception as e:
            revoke_attestation(db_path)
            log(f"[NPC ENGINE] lore: build failed: {e}; existing index is not attested")
            return False
