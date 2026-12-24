"""Cyrodiil world-state, places, books, awareness, expertise, and recall helpers.

Unifies all zero-token Cyrodiil situational tracking so NPCs understand:
- Tamrielic calendar dates, fame/infamy reputation tiers, shared/public guild
  ranks, and guard-vs-civilian bounty rules.
- Quest-stage world events (``Data/cyrodiil_knowledge/quest_events.toml``)
  with 3-day rumor propagation and outdated-fact hiding (``hides_fact``).
- Exact Cyrodiil map-marker whereabouts (525+ markers cached in
  ``Data/esm_map_markers.json`` from ``Data/Oblivion.esm``).
- In-game lore books (220 books cached in ``Data/esm_books.json``) surfaced
  when mentioned by the player.
- NPC current activity (reading, eating, sitting, sleeping), categorized gear,
  weapon-out vs. fists-out distinction, and explicit armour weight comparison.
- Expertise depth (``DEEP``/``SOME``/``NONE``) and per-race speech notes from
  ``Data/cyrodiil_knowledge/setting_vanilla.toml``.
- Natural in-game elapsed time phrasing (``"yesterday"``, ``"3 days ago"``).
"""
from __future__ import annotations
import logging as _logging

import html
import json
import logging
import math
import re
import struct
import threading
import tomllib
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .models import Actor, Cell, GearItem, Player, World

log = logging.getLogger("oblivion_bridge")

NONE, SOME, DEEP = 0, 1, 2
SPREAD_DAYS = 3.0
WANTED_BOUNTY = 1000
REPUTATION_LEVELS = (10, 30, 60)

MAP_MARKER_STATIC = 0x10
CITY, TAVERN, SETTLEMENT, LANDMARK = 3, 8, 9, 7
NAMED_MARKER_KINDS = {CITY, TAVERN, SETTLEMENT, LANDMARK}
AT_UNITS = 4000.0
CITY_AT_UNITS = 6000.0
NEAR_UNITS = 12000.0

BOOK_MIN_TEXT = 1500
BOOK_POPULAR_COPIES = 60
BOOK_COMMON_CHARS = 400
BOOK_EXPERT_CHARS = 1400
_MAGIC_WORDS = (
    "spell", "magic", "magicka", "alchemy", "daedra", "daedric", "mage", "mages",
    "conjur", "enchant", "necromanc", "sorcer", "mystic", "illusion",
    "destruction", "alteration", "restoration",
)

WEAPONS = (
    "one-handed blade",
    "two-handed blade",
    "one-handed blunt weapon",
    "two-handed blunt weapon",
    "staff",
    "bow",
    "weapon",
)
GEAR_ORDER = WEAPONS + ("arrows", "shield", "heavy armor", "light armor", "clothing")
GEAR_WORDS = {"heavy armor": "heavy armour", "light armor": "light armour"}

_STAGE_RE = re.compile(r"^(\w+)\s*(>=|<=|==|>|<)\s*(\d+)$")


# --- ESM binary record scanner (shared for Oblivion.esm map markers & books) -

def _subrecords(body: bytes):
    i = 0
    while i + 6 <= len(body):
        tag = body[i : i + 4]
        (n,) = struct.unpack_from("<H", body, i + 4)
        yield tag, body[i + 6 : i + 6 + n]
        i += 6 + n


def _records(data: bytes, start: int, end: int, want: set[bytes]):
    i = start
    while i < end:
        tag = data[i : i + 4]
        (size,) = struct.unpack_from("<I", data, i + 4)
        if tag == b"GRUP":
            yield from _records(data, i + 20, i + size, want)
            i += size
            continue
        if tag in want:
            flags, fid = struct.unpack_from("<II", data, i + 8)
            body = data[i + 20 : i + 20 + size]
            if flags & 0x00040000:
                body = zlib.decompress(body[4:])
            yield tag, fid, body
        i += 20 + size


# --- Setting profile & expertise --------------------------------------------

@dataclass(frozen=True)
class ExpertiseArea:
    key: str
    label: str
    skills: tuple[str, ...] = ()
    factions: tuple[str, ...] = ()
    classes: tuple[str, ...] = ()
    lacking_note: bool = False


@dataclass(frozen=True)
class ExpertiseRules:
    deep: int = 60
    some: int = 35
    areas: tuple[ExpertiseArea, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "ExpertiseRules":
        raw = raw or {}
        areas = tuple(
            ExpertiseArea(
                key=str(k),
                label=str(a.get("label", k)),
                skills=tuple(a.get("skills", [])),
                factions=tuple(a.get("factions", [])),
                classes=tuple(a.get("classes", [])),
                lacking_note=bool(a.get("lacking_note", False)),
            )
            for k, a in (raw.get("areas") or {}).items()
            if isinstance(a, dict)
        )
        return cls(deep=int(raw.get("deep", 60)), some=int(raw.get("some", 35)), areas=areas)


@dataclass(frozen=True)
class SettingProfile:
    name: str = "Vanilla Cyrodiil"
    world_facts: tuple[str, ...] = ()
    ground_rules: tuple[str, ...] = ()
    race_notes: dict[str, str] = field(default_factory=dict)
    race_only_terms: dict[str, tuple[str, ...]] = field(default_factory=dict)
    banned_terms: tuple[str, ...] = ()
    fallback_lines: tuple[str, ...] = ()
    month_names: tuple[str, ...] = (
        "Morning Star", "Sun's Dawn", "First Seed", "Rain's Hand", "Second Seed", "Midyear",
        "Sun's Height", "Last Seed", "Hearthfire", "Frostfall", "Sun's Dusk", "Evening Star",
    )
    public_ranks: dict[str, tuple[str, ...]] = field(default_factory=dict)
    expertise: ExpertiseRules = field(default_factory=ExpertiseRules)

    def race_note(self, race: str) -> str:
        key = str(race or "").strip().lower()
        if key in self.race_notes:
            return self.race_notes[key]
        for known in sorted(self.race_notes, key=len, reverse=True):
            if known in key:
                return self.race_notes[known]
        return ""

    @classmethod
    def load(cls, path: Path) -> "SettingProfile":
        if not path.is_file():
            return cls()
        try:
            d = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, tomllib.TOMLDecodeError):
            return cls()
        return cls(
            name=str(d.get("name", "Vanilla Cyrodiil")),
            world_facts=tuple(str(x) for x in d.get("world_facts", [])),
            ground_rules=tuple(str(x) for x in d.get("ground_rules", [])),
            race_notes={str(k).lower(): str(v) for k, v in (d.get("race_notes") or {}).items()},
            race_only_terms={
                str(k).lower(): tuple(str(x) for x in v)
                for k, v in (d.get("race_only_terms") or {}).items()
            },
            banned_terms=tuple(str(x) for x in d.get("banned_terms", [])),
            fallback_lines=tuple(str(x) for x in d.get("fallback_lines", [])),
            month_names=tuple(str(x) for x in d.get("month_names", [])) or cls().month_names,
            public_ranks={
                str(k).lower(): tuple(str(t).lower() for t in v)
                for k, v in (d.get("public_ranks") or {}).items()
            },
            expertise=ExpertiseRules.from_dict(d.get("expertise")),
        )


def expertise_levels(actor: Actor, rules: ExpertiseRules, canon: dict[str, Any] | None = None) -> dict[str, int]:
    """Return ``area_key -> NONE|SOME|DEEP`` from skills, major skills, factions, and class."""
    skills = {k.lower(): v for k, v in actor.skills.items()}
    majors = {m.strip().lower() for m in actor.major_skills}
    factions = {f.strip().lower() for f in actor.factions} | {
        str(f).strip().lower() for f in ((canon or {}).get("factions") or ())
    }
    cls_name = (actor.class_name or str((canon or {}).get("class_name") or "")).strip().lower()
    out: dict[str, int] = {}

    def skill_lvl(name: str) -> int:
        v = skills.get(name.lower(), 0)
        if v >= rules.deep:
            return DEEP
        if v >= rules.some:
            return DEEP if name.lower() in majors else SOME
        return NONE

    for area in rules.areas:
        lvl = max((skill_lvl(s) for s in area.skills), default=NONE)
        in_faction = bool(factions & {f.lower() for f in area.factions})
        has_class = cls_name in {c.lower() for c in area.classes}
        if in_faction and has_class:
            lvl = max(lvl, DEEP)
        elif in_faction or has_class:
            lvl = max(lvl, SOME)
        out[area.key] = lvl
    return out


def _join_labels(labels: list[str]) -> str:
    if len(labels) == 1:
        return labels[0]
    if any("," in item or " and " in item for item in labels):
        return "; ".join(labels[:-1]) + "; and " + labels[-1]
    return ", ".join(labels[:-1]) + " and " + labels[-1]


def expertise_note(actor: Actor, rules: ExpertiseRules, canon: dict[str, Any] | None = None) -> str:
    if not rules.areas:
        return ""
    lv = expertise_levels(actor, rules, canon)
    if not actor.skills and not any(lv.values()):
        return ""
    by_key = {a.key: a for a in rules.areas}
    deep = [by_key[k].label for k, v in lv.items() if v == DEEP]
    some = [by_key[k].label for k, v in lv.items() if v == SOME]
    lacking = [by_key[k].label for k, v in lv.items() if v == NONE and by_key[k].lacking_note]
    parts: list[str] = []
    if deep:
        parts.append(
            f"You know {_join_labels(deep)} deeply; that is your own trade or study, and you can speak of it in detail."
        )
    if some:
        parts.append(f"You know something of {_join_labels(some)}, as a practised amateur would.")
    if lacking:
        joined = _join_labels(lacking)
        parts.append(
            f"{joined[0].upper() + joined[1:]} {'is' if len(lacking) == 1 else 'are'} beyond you: you know only what "
            "common folk say. If asked, say so plainly in your own way instead of explaining."
        )
    return " ".join(parts)


# --- Quest-Stage World Events & Rumor Spread --------------------------------

@dataclass(frozen=True)
class WorldEventRule:
    id: str
    trigger: str
    fact: str
    who_first: tuple[str, ...] = ("everyone",)
    only: bool = False
    ended: str = ""
    about_player: bool = False
    hides_fact: str = ""


def _check_one_condition(cond: str, state: dict[str, Any]) -> bool:
    cond = cond.strip()
    quests = state.get("quests") if isinstance(state.get("quests"), dict) else {}
    globals_ = state.get("globals") if isinstance(state.get("globals"), dict) else {}
    if cond.lower().startswith("global:"):
        name = cond.split(":", 1)[1].strip().lower()
        return any(k.lower() == name and v for k, v in globals_.items())
    q = {str(k).lower(): v for k, v in quests.items()}
    parts = cond.split(":")
    if len(parts) == 3 and parts[1].lower() == "done":
        info = q.get(parts[0].lower(), {})
        done_list = info.get("done", []) if isinstance(info, dict) else []
        return int(parts[2]) in [int(x) for x in done_list if isinstance(x, (int, float))]
    if len(parts) == 2 and parts[1].lower() == "completed":
        info = q.get(parts[0].lower(), {})
        return isinstance(info, dict) and bool(info.get("completed"))
    m = _STAGE_RE.match(cond)
    if m:
        info = q.get(m.group(1).lower(), {})
        stage = int(info.get("stage", 0)) if isinstance(info, dict) else 0
        n = int(m.group(3))
        op = m.group(2)
        return {">=": stage >= n, "<=": stage <= n, "==": stage == n, ">": stage > n, "<": stage < n}[op]
    return False


def check_event_trigger(trigger: str, state: dict[str, Any] | None) -> bool:
    if not trigger or not isinstance(state, dict) or not state:
        return False
    return all(_check_one_condition(c, state) for c in re.split(r"\s+and\s+", trigger.strip()))


class WorldEventsEngine:
    """Evaluates ``quest_events.toml`` against live ``world_state`` and 3-day rumor spread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.events: list[WorldEventRule] = []
        self.spread_days: float = SPREAD_DAYS
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = tomllib.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, tomllib.TOMLDecodeError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[cyrodiil_tracking.py:317] failed: data = tomllib.loads(self.path.read_text(encoding='utf-8-sig')): %r", _err)
            return
        self.spread_days = float(data.get("spread_days", SPREAD_DAYS))
        self.events = [
            WorldEventRule(
                id=str(e["id"]),
                trigger=str(e["trigger"]),
                fact=" ".join(str(e["fact"]).split()),
                who_first=tuple(str(w) for w in e.get("who_first", ["everyone"])),
                only=bool(e.get("only", False)),
                ended=str(e.get("ended", "")),
                about_player=bool(e.get("about_player", False)),
                hides_fact=str(e.get("hides_fact", "")),
            )
            for e in data.get("event", [])
            if isinstance(e, dict) and e.get("id") and e.get("trigger") and e.get("fact")
        ]

    def evaluate(
        self,
        world_state: dict[str, Any] | None,
        game_days: float,
        seen_store: dict[str, float] | None = None,
    ) -> tuple[list[tuple[WorldEventRule, float]], dict[str, float], bool]:
        """Return ``(active_events_with_age_days, updated_seen_map, changed)``."""
        seen = dict(seen_store or {})
        if not isinstance(world_state, dict) or not world_state:
            return [], seen, False
        active: list[tuple[WorldEventRule, float]] = []
        changed = False
        for ev in self.events:
            on = check_event_trigger(ev.trigger, world_state) and not (ev.ended and check_event_trigger(ev.ended, world_state))
            if not on:
                if ev.id in seen and not check_event_trigger(ev.trigger, world_state):
                    del seen[ev.id]
                    changed = True
                continue
            if ev.id not in seen:
                seen[ev.id] = float(game_days)
                changed = True
            ago = max(0.0, float(game_days) - seen[ev.id])
            active.append((ev, ago))
        return active, seen, changed

    @staticmethod
    def _concerns(who: str, actor: Actor, location: str, canon: dict[str, Any] | None) -> bool:
        kind, _, value = who.partition(":")
        value = value.strip().lower()
        if kind == "everyone":
            return True
        if kind == "locals":
            return bool(value) and value in location.lower()
        factions = [f.lower() for f in actor.factions] + [
            str(f).lower() for f in ((canon or {}).get("factions") or ())
        ]
        if kind == "faction":
            return any(f == value for f in factions)
        if kind == "class":
            cls_name = (actor.class_name or str((canon or {}).get("class_name") or "")).strip().lower()
            return cls_name == value
        return False

    def known_by(
        self,
        *,
        actor: Actor,
        location: str,
        canon: dict[str, Any] | None,
        world_state: dict[str, Any] | None,
        game_days: float,
        seen_store: dict[str, float] | None = None,
    ) -> tuple[list[WorldEventRule], set[str], dict[str, float], bool]:
        active, updated_seen, changed = self.evaluate(world_state, game_days, seen_store)
        known: list[WorldEventRule] = []
        hidden_facts: set[str] = set()
        for ev, ago in active:
            if any(self._concerns(w, actor, location, canon) for w in ev.who_first) or (
                not ev.only and ago >= self.spread_days
            ):
                known.append(ev)
                if ev.hides_fact:
                    hidden_facts.add(ev.hides_fact)
        return known, hidden_facts, updated_seen, changed


# --- Cyrodiil Map Markers (Places) ------------------------------------------

@dataclass(frozen=True)
class MapMarker:
    world: int
    name: str
    kind: int
    x: float
    y: float
    big: bool = False


def scan_map_markers(esm_path: Path) -> list[MapMarker]:
    data = esm_path.read_bytes()
    out: list[MapMarker] = []
    worlds: dict[int, tuple[str, int]] = {}

    def walk(start: int, end: int, world: int) -> None:
        i = start
        while i < end:
            tag = data[i : i + 4]
            (size,) = struct.unpack_from("<I", data, i + 4)
            if tag == b"GRUP":
                label, gtype = struct.unpack_from("<Ii", data, i + 8)
                walk(i + 20, i + size, label if gtype == 1 else world)
                i += size
                continue
            if tag == b"WRLD":
                fid = struct.unpack_from("<I", data, i + 12)[0]
                sd = dict(_subrecords(data[i + 20 : i + 20 + size]))
                parent = struct.unpack("<I", sd[b"WNAM"][:4])[0] if len(sd.get(b"WNAM", b"")) >= 4 else 0
                worlds[fid & 0xFFFFFF] = (
                    sd.get(b"FULL", b"").rstrip(b"\0").decode("cp1252", "replace"),
                    parent & 0xFFFFFF,
                )
            elif tag == b"REFR":
                flags = struct.unpack_from("<I", data, i + 8)[0]
                body = data[i + 20 : i + 20 + size]
                if flags & 0x00040000:
                    body = zlib.decompress(body[4:])
                sd = dict(_subrecords(body))
                if b"XMRK" in sd and sd.get(b"NAME", b"")[:4] == struct.pack("<I", MAP_MARKER_STATIC) and b"DATA" in sd:
                    x, y = struct.unpack_from("<ff", sd[b"DATA"])
                    name = sd.get(b"FULL", b"").rstrip(b"\0").decode("cp1252", "replace")
                    kind = sd.get(b"TNAM", b"\0")[0]
                    if name:
                        out.append(MapMarker(world & 0xFFFFFF, name, kind, x, y))
            i += 20 + size

    (header,) = struct.unpack_from("<I", data, 4)
    walk(20 + header, len(data), 0)

    groups: dict[tuple[int, str], list[MapMarker]] = {}
    for m in out:
        name, parent = worlds.get(m.world, ("", 0))
        if parent and name and "test" not in name.lower():
            city = "Imperial City" if name.startswith("Imperial City") else name
            groups.setdefault((parent, city), []).append(m)
    for (parent, city), ms in groups.items():
        out.append(MapMarker(parent, city, CITY, sum(m.x for m in ms) / len(ms), sum(m.y for m in ms) / len(ms), True))
    taken = {m.name for m in out if m.big}
    for idx, m in enumerate(out):
        if (
            m.kind == CITY
            and not m.big
            and not worlds.get(m.world, ("", 0))[1]
            and m.name not in taken
            and not any(w in m.name.lower() for w in ("castle", "lighthouse", "waterfront", "imperial city"))
        ):
            out[idx] = MapMarker(m.world, m.name, m.kind, m.x, m.y, True)
    return out


_TOWNS = (
    "imperial city", "chorrol", "skingrad", "bruma", "anvil",
    "bravil", "cheydinhal", "kvatch", "leyawiin",
)


def _best_marker_at(markers: list[MapMarker], world_hex: str, xy: tuple[float, float]) -> tuple[str, str]:
    try:
        world_int = int(world_hex, 16) & 0xFFFFFF if world_hex else 0
    except ValueError:
        return "", ""
    if not world_int or not markers:
        return "", ""
    here = [(math.hypot(m.x - xy[0], m.y - xy[1]), m) for m in markers if m.world == world_int]
    if not here:
        return "", ""
    here.sort(key=lambda t: t[0])
    dist, nearest = here[0]
    if (dist <= AT_UNITS and nearest.kind in (SETTLEMENT, TAVERN)) or (
        dist <= CITY_AT_UNITS and nearest.kind == CITY
    ):
        return nearest.name, ""
    cities = [(d, m) for d, m in here if m.big]
    parts: list[str] = []
    if cities:
        cd, city = cities[0]
        cname = "the Imperial City" if city.name == "Imperial City" else city.name
        way = MapMarkersIndex._walk(cd)
        parts.append(
            f"{way} of {cname}"
            if way == "just outside"
            else f"{way} {MapMarkersIndex._direction(xy[0] - city.x, xy[1] - city.y)} of {cname}"
        )
    small = [(d, m) for d, m in here if m.kind != CITY and d <= NEAR_UNITS]
    if small:
        parts.append(f"near {small[0][1].name}")
    return "", ", ".join(parts)


class MapMarkersIndex:
    """Resolves Cyrodiil worldspace/coordinates into landmark & distance descriptions."""

    def __init__(self, cache_path: Path, esm_path: Path | None = None) -> None:
        self.cache_path = cache_path
        self.esm_path = esm_path
        self._lock = threading.Lock()
        self.markers: list[MapMarker] = []
        self._load()

    def _load(self) -> None:
        with self._lock:
            esm = self.esm_path
            stamp = f"{esm.stat().st_size}-{int(esm.stat().st_mtime)}" if esm and esm.is_file() else ""
            if self.cache_path.is_file():
                try:
                    cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if (not stamp or cached.get("stamp") == stamp) and isinstance(cached.get("markers"), list):
                        self.markers = [
                            MapMarker(*m) for m in cached["markers"] if len(m) >= 6 and int(m[2]) in NAMED_MARKER_KINDS
                        ]
                        return
                except (OSError, ValueError, TypeError, KeyError) as _err:
                    _logging.getLogger("oblivion_bridge").warning("[cyrodiil_tracking.py:536] failed: cached = json.loads(self.cache_path.read_text(encoding='utf-8')): %r", _err)
                    pass
            if esm and esm.is_file():
                all_markers = scan_map_markers(esm)
                try:
                    self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                    self.cache_path.write_text(
                        json.dumps(
                            {
                                "stamp": stamp,
                                "markers": [[m.world, m.name, m.kind, m.x, m.y, m.big] for m in all_markers],
                            }
                        ),
                        encoding="utf-8",
                    )
                    log.info("MapMarkersIndex cached %d markers from Oblivion.esm", len(all_markers))
                except OSError as exc:
                    log.warning("Could not write MapMarkersIndex cache %s: %s", self.cache_path, exc)
                self.markers = [m for m in all_markers if m.kind in NAMED_MARKER_KINDS]

    @property
    def count(self) -> int:
        return len(self.markers)

    @staticmethod
    def _walk(units: float) -> str:
        if units < 12000:
            return "just outside"
        if units < 35000:
            return "a few hours' walk"
        if units < 80000:
            return "most of a day's walk"
        return "days of travel"

    @staticmethod
    def _direction(dx: float, dy: float) -> str:
        names = ["east", "northeast", "north", "northwest", "west", "southwest", "south", "southeast"]
        return names[int(((math.degrees(math.atan2(dy, dx)) + 360 + 22.5) % 360) // 45)]

    def describe_location(self, cell: Cell, pos: tuple[float, float, float]) -> str:
        name = cell.name or cell.worldspace_name or "Cyrodiil"
        if cell.interior:
            outside = cell.last_outdoor_worldspace_name
            if not outside and cell.last_outdoor_worldspace:
                at_name, _ = _best_marker_at(self.markers, cell.last_outdoor_worldspace, cell.last_outdoor_pos)
                outside = at_name
            # Guard against appending a different city if the interior already names one.
            names_a_town = any(t in name.lower() and t not in outside.lower() for t in _TOWNS)
            if outside and outside.lower() not in name.lower() and not names_a_town:
                place_full = f"{name}, in {outside}"
            else:
                place_full = name
            return (
                f"Indoors, inside {place_full} itself — never tell the traveller to go to {place_full} "
                "as if they aren't already here."
            )
        if cell.in_town:
            return f"On the streets of {cell.worldspace_name or name}."
        at_name, around = _best_marker_at(self.markers, cell.worldspace, (pos[0], pos[1]))
        if at_name:
            return f"Outdoors at {at_name}."
        if around:
            return f"Outdoors ({around})."
        return f"Outdoors in {name}."


# --- In-Game Lore Books Library ---------------------------------------------

@dataclass(frozen=True)
class LoreBook:
    title: str
    text: str
    copies: int

    @property
    def popular(self) -> bool:
        return self.copies >= BOOK_POPULAR_COPIES

    @property
    def area(self) -> str:
        t = (self.title + " " + self.text[:2000]).lower()
        return "magic" if sum(t.count(w) for w in _MAGIC_WORDS) >= 3 else "history"


def _clean_book_html(raw: str) -> str:
    t = re.sub(r"(?i)<br\s*/?>|</?p[^>]*>|</?div[^>]*>", " ", raw)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def scan_books(esm_path: Path) -> list[LoreBook]:
    data = esm_path.read_bytes()
    (header,) = struct.unpack_from("<I", data, 4)
    raw: dict[int, tuple[str, str, int]] = {}
    copies: Counter[int] = Counter()
    for tag, fid, body in _records(data, 20 + header, len(data), {b"BOOK", b"REFR"}):
        sd = dict(_subrecords(body))
        if tag == b"BOOK":
            raw[fid] = (
                sd.get(b"FULL", b"").rstrip(b"\0").decode("cp1252", "replace"),
                sd.get(b"DESC", b"").rstrip(b"\0").decode("cp1252", "replace"),
                sd.get(b"DATA", b"\0")[0],
            )
        elif len(sd.get(b"NAME", b"")) >= 4:
            copies[struct.unpack("<I", sd[b"NAME"][:4])[0]] += 1
    books: list[LoreBook] = []
    for fid, (title, desc, flags) in raw.items():
        text = _clean_book_html(desc)
        if flags & 1 or not title or len(text) < BOOK_MIN_TEXT or not copies[fid] or "test" in title.lower():
            continue
        books.append(LoreBook(title, text, copies[fid]))
    return books


def _norm_book_title(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
    s = re.sub(r"\b(the|a|an|of|on|v|vol|volume|book)\b", " ", s)
    return " ".join(s.split())


class BookLibrary:
    """Matches book titles in player speech and supplies concise excerpts."""

    def __init__(self, cache_path: Path, esm_path: Path | None = None) -> None:
        self.cache_path = cache_path
        self.esm_path = esm_path
        self._lock = threading.Lock()
        self.books: list[LoreBook] = []
        self._keys: list[tuple[str, LoreBook]] = []
        self._load()

    def _load(self) -> None:
        with self._lock:
            esm = self.esm_path
            stamp = f"{esm.stat().st_size}-{int(esm.stat().st_mtime)}" if esm and esm.is_file() else ""
            loaded: list[LoreBook] | None = None
            if self.cache_path.is_file():
                try:
                    cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if (not stamp or cached.get("stamp") == stamp) and isinstance(cached.get("books"), list):
                        loaded = [LoreBook(*b) for b in cached["books"] if len(b) >= 3]
                except (OSError, ValueError, TypeError, KeyError):
                    loaded = None
            if loaded is None and esm and esm.is_file():
                loaded = scan_books(esm)
                try:
                    self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                    self.cache_path.write_text(
                        json.dumps({"stamp": stamp, "books": [[b.title, b.text, b.copies] for b in loaded]}),
                        encoding="utf-8",
                    )
                    log.info("BookLibrary cached %d books from Oblivion.esm", len(loaded))
                except OSError as exc:
                    log.warning("Could not write BookLibrary cache %s: %s", self.cache_path, exc)
            self.books = loaded or []
            keys = [(_norm_book_title(b.title), b) for b in self.books]
            series: dict[str, LoreBook] = {}
            for key, b in sorted(keys, key=lambda t: t[0]):
                base = re.sub(r"( \d+)+$", "", key)
                if base != key and base not in series:
                    series[base] = b
            keys += [(k, b) for k, b in series.items() if all(k != ek for ek, _ in keys)]
            self._keys = sorted(keys, key=lambda t: -len(t[0]))

    @property
    def count(self) -> int:
        return len(self.books)

    def mentioned(self, talk: str) -> list[LoreBook]:
        text = f" {_norm_book_title(talk)} "
        hits: list[LoreBook] = []
        seen: set[str] = set()
        for key, b in self._keys:
            if len(key) >= 4 and f" {key} " in text and b.title not in seen:
                hits.append(b)
                seen.add(b.title)
        return hits

    def note_for_talk(self, talk: str, actor_expertise: dict[str, int] | None = None) -> str:
        exp = actor_expertise or {}
        for b in self.mentioned(talk):
            expert = exp.get(b.area, 0) >= SOME
            if not (b.popular or expert):
                continue
            n = BOOK_EXPERT_CHARS if expert else BOOK_COMMON_CHARS
            excerpt = b.text[:n].rsplit(" ", 1)[0] + "..."
            how = "You've read it closely" if expert else "It's a well-known book; you know its gist"
            return (
                f'The book "{b.title}": {how}. It begins: "{excerpt}" '
                "Speak of it in your own words, not by quoting it verbatim."
            )
        return ""


# --- Awareness, Gear Categorization & Armour Comparison ---------------------

def _group_gear(detailed: Sequence[GearItem], flat: Sequence[str] = ()) -> tuple[list[str], list[str], dict[str, list[str]]]:
    by_kind: dict[str, list[str]] = {}
    for item in detailed:
        if item.kind in GEAR_ORDER and item.name and item.name not in by_kind.get(item.kind, []):
            by_kind.setdefault(item.kind, []).append(item.name)
    parts = [f"{GEAR_WORDS.get(k, k)}: {', '.join(by_kind[k])}" for k in GEAR_ORDER if k in by_kind]
    weapons = [n for k in WEAPONS for n in by_kind.get(k, [])]
    if not parts and flat:
        parts = [", ".join(flat[:6])]
    return parts, weapons, by_kind


def describe_actor_activity(actor: Actor, game_hour: float | None = None) -> str:
    if actor.sleeping:
        return "You were asleep, and the traveller has just woken you."
    doing: list[str] = []
    if actor.reading:
        doing.append("reading a book")
    elif actor.used_item:
        doing.append(f"busy with {actor.used_item.lower()}")
    if actor.package == "eat":
        doing.append("having a meal")
    if not doing:
        if actor.package == "sleep":
            if game_hour is not None and 5.0 <= game_hour < 19.0:
                doing.append("heading off to get some rest")
            else:
                doing.append("about to turn in for the night")
        elif actor.travelling:
            doing.append("on your way somewhere")
        elif actor.package == "wander" and not actor.sitting:
            doing.append("passing the time")
    if actor.sitting:
        doing.insert(0, "sitting down")
    if not doing:
        return ""
    what = doing[0] if len(doing) == 1 else ", ".join(doing[:-1]) + " and " + doing[-1]
    return f"When the traveller came up to you, you were {what}."


def describe_actor_gear(actor: Actor) -> str:
    parts, weapons, _ = _group_gear(actor.equipment_detailed, actor.equipment)
    if not parts:
        return ""
    text = (
        "Your own gear (never deny it if asked, and speak of it naturally): "
        + "; ".join(parts)
        + "."
    )
    if actor.weapon_out:
        w = actor.equipped_weapon or (weapons[0] if weapons else "weapon")
        text += f" You have your {w} drawn."
    return text


def describe_player_seen(player: Player) -> list[str]:
    facts: list[str] = []
    parts, weapons, _ = _group_gear(player.equipment_detailed, player.equipment)
    if parts:
        facts.append("Wearing/carrying: " + "; ".join(parts) + ".")
    # Magical protection can raise the rating without changing visible gear.
    if (
        player.armor_rating is not None
        and not (player.equipment_detailed or player.equipment)
        and 0 <= player.clothing_value < 5
    ):
        facts.append("The traveller is barely dressed, in nothing but smallclothes.")
    elif player.clothing_value >= 1000:
        facts.append("The traveller is dressed in fine, costly clothes.")
    if player.sneaking:
        facts.append("crouching/sneaking nearby")
    if player.weapon_out and not player.in_combat:
        w = player.equipped_weapon or (weapons[0] if weapons else "weapon")
        facts.append(f"has their {w} drawn")
    elif player.fists_out and not player.in_combat:
        facts.append("has bare fists raised (no weapon equipped)")
    if player.health_pct < 35:
        facts.append("badly wounded")
    elif player.health_pct < 70:
        facts.append("looks hurt")
    return facts


def filter_world_facts(
    profile: SettingProfile,
    hidden_substrings: set[str],
    *,
    own_world: bool = False,
) -> list[str]:
    if own_world or not profile.world_facts:
        return []
    hidden = [h.strip().lower() for h in hidden_substrings if h and h.strip()]
    return [f for f in profile.world_facts if not any(h in f.lower() for h in hidden)]


def armour_weight(by_kind: dict[str, list[str]]) -> str:
    heavy = "heavy armor" in by_kind
    light = "light armor" in by_kind
    if heavy and light:
        return "a mix of heavy and light armour"
    if heavy:
        return "heavy armour"
    if light:
        return "light armour"
    return "no armour"


def compare_armour(actor: Actor, player: Player) -> str:
    _, _, mine = _group_gear(actor.equipment_detailed)
    _, _, theirs = _group_gear(player.equipment_detailed)
    if not mine or not theirs:
        return ""
    a, b = armour_weight(mine), armour_weight(theirs)
    same = " Neither of you is more heavily armoured than the other." if a == b else ""
    return (
        f"Armour note: YOU are wearing {a}, and {player.name} is wearing {b}.{same} "
        "Do not mix up whose armour is whose."
    )


# --- Tamrielic Calendar Date, Player Standing & Elapsed Time Recall ---------

def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def format_tamriel_date(world: World, profile: SettingProfile) -> str:
    if world.game_day <= 0 or not (0 <= world.game_month < len(profile.month_names)):
        return ""
    return f"the {_ordinal(world.game_day)} of {profile.month_names[world.game_month]}"


def describe_date_note(world: World, profile: SettingProfile) -> str:
    date = format_tamriel_date(world, profile)
    if not date:
        return ""
    return (
        f'Today is {date}. Only mention the date if asked or relevant; say simply "{date}".'
    )


_FAME_TIERS = (
    "",
    "You have heard good talk about this traveller's deeds.",
    "This traveller is well spoken of for good deeds, and you recognise them.",
    "This traveller is famous across Cyrodiil for great deeds; you recognise them at once.",
)
_INFAMY_TIERS = (
    "",
    "There are whispers that this traveller is not to be trusted.",
    "This traveller has a dark reputation as a thief or cutthroat.",
    "This traveller is notorious across Cyrodiil; people speak of them with fear.",
)


def describe_standing(actor: Actor, world: World, profile: SettingProfile, canon: dict[str, Any] | None = None) -> list[str]:
    p = world.player
    lines: list[str] = []
    npc_factions = {f.strip().lower() for f in actor.factions} | {
        str(f).strip().lower() for f in ((canon or {}).get("factions") or ())
    }
    for f in p.factions_detailed:
        fname = f.name.lower()
        rtitle = f.rank_title.lower()
        if fname in npc_factions:
            rank_bit = f" (rank: {f.rank_title})" if f.rank_title else ""
            lines.append(f"{p.name} is a fellow member of the {f.name}{rank_bit}.")
        elif rtitle and rtitle in profile.public_ranks.get(fname, ()):
            lines.append(f"Everyone knows {p.name} is the {f.rank_title} of the {f.name}.")
    is_guard = actor.guard or any(w in (actor.class_name or "").lower() for w in ("guard", "watch", "legion"))
    if p.bounty > 0 and is_guard:
        lines.append(f"As a guard, you know {p.name} has a {p.bounty}-gold bounty.")
    elif p.bounty >= WANTED_BOUNTY:
        lines.append(f"Word is that {p.name} is a wanted fugitive with a large bounty on their head.")
    fame_lvl = sum(p.fame >= t for t in REPUTATION_LEVELS)
    infamy_lvl = sum(p.infamy >= t for t in REPUTATION_LEVELS)
    if _FAME_TIERS[fame_lvl]:
        lines.append(_FAME_TIERS[fame_lvl])
    if _INFAMY_TIERS[infamy_lvl]:
        lines.append(_INFAMY_TIERS[infamy_lvl])
    return lines


def describe_ago(now_days: float | None, then_days: float | None) -> str:
    if now_days is None or then_days is None:
        return ""
    days = now_days - then_days
    if days < 0:
        return ""
    if days < 0.1:
        return "just a little while ago"
    if int(now_days) == int(then_days):
        return "earlier today"
    whole = int(now_days) - int(then_days)
    if whole == 1:
        return "yesterday"
    if whole < 7:
        return f"{whole} days ago"
    if whole < 14:
        return "about a week ago"
    if whole < 30:
        return f"about {whole // 7} weeks ago"
    if whole < 60:
        return "about a month ago"
    if whole < 365:
        return f"about {whole // 30} months ago"
    return "more than a year ago"
