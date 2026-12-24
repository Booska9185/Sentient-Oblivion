"""Sentient World Engine: the core. Genre-agnostic.

Design: tools/sentient_creation_port/SENTIENT_WORLD_ENGINE.md. Master copy: "Sentient World Engine/world_engine.py",
stamped into each game's Python package by stamp_world.py. Standard library only.

The core knows people, groups, places (a graph of names), a clock in hours, events with fields, a perception rule
given by the game, and text output. It never knows which game it runs in: an adapter (world_adapter.py for the
Creation family) turns game data and payloads into those terms.

What it does:
* keeps the world of one save line: people, ties, facts and who believes which version, towns, story threads, clock;
* runs that world forward when the clock moves (gossip, moods, town indicators, the storyteller) in a background
  thread, in small chunks, so a request never waits behind it;
* plans what a group says (topic, one dialogue act per line, who speaks) and writes the short prompt for each line;
* applies what each delivered line changes;
* keeps one snapshot per save bookmark in one database (nothing is copied), written by a background writer;
* measures itself against its speed budgets and logs every miss with the number.

Errors are never swallowed (the user's rule). Every failure is logged with its traceback; callers that cannot go
on get WorldEngineError and must fail visibly.
"""
from __future__ import annotations
import logging as _logging

import hashlib
import json
import math
import os
import queue
import random
import re
import sqlite3
import string
import threading
import time
import traceback
import zlib
import importlib.util
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

def _load_conduct():
    """Oblivion is not a sentient_core game. Load the shared scene script by file."""
    path = Path(__file__).resolve().parents[1] / "sentient_core" / "conduct.py"
    spec = importlib.util.spec_from_file_location("sentient_conduct", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

_conduct = _load_conduct()

VERSION = 1


class WorldEngineError(RuntimeError):
    """A World Engine failure the caller must surface: the scene that needed the engine fails visibly."""


# ------------------------------------------------------------------------------------------------ logging, budgets
_LOG: Callable[[str], None] = print


def set_logger(fn: Callable[[str], None]) -> None:
    global _LOG
    _LOG = fn


def log(message: str) -> None:
    try:
        _LOG(message)
    except Exception as exc:  # the logger itself failed: never lose the message
        print(f"[WORLD ERROR] logger failed ({exc.__class__.__name__}: {exc}); message: {message}")


def log_error(where: str, exc: BaseException) -> None:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    log(f"[WORLD ERROR] {where}: {exc.__class__.__name__}: {exc}\n{tb}")


class budget:
    """Times a block; a block over its budget is logged with the number (never tuned away, never hidden)."""

    def __init__(self, name: str, limit_ms: float) -> None:
        self.name, self.limit_ms, self.ms = name, float(limit_ms), 0.0

    def __enter__(self) -> "budget":
        self._t = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.ms = (time.perf_counter() - self._t) * 1000.0
        if self.ms > self.limit_ms:
            log(f"[WORLD BUDGET] {self.name} took {self.ms:.1f} ms (budget {self.limit_ms:.0f} ms)")
        return False


# ------------------------------------------------------------------------------------------------ names, time
TITLES = {
    "jarl", "lord", "lady", "sir", "dame", "captain", "brother", "sister", "father", "mother", "elder", "general",
    "legate", "commander", "doctor", "doc", "master", "mistress", "king", "queen", "prince", "princess", "uncle",
    "aunt", "old", "young", "big", "little", "lieutenant", "sergeant", "paladin", "knight", "baron", "count",
    "countess", "duke", "high", "grandma", "grandpa", "madam", "mister", "mr.", "mrs.", "miss",
}


def display_base(name: Any) -> str:
    """'Njal Strong-Arm (Whiterun Guard)' -> 'Njal Strong-Arm'."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", str(name or "")).strip()


def short_name(name: Any) -> str:
    parts = display_base(name).split()
    if not parts:
        return ""
    if len(parts) > 1 and parts[0].lower() in TITLES:
        return " ".join(parts[:2])
    return parts[0]


def pid(name: Any) -> str:
    """Stable person key: the name without its trailing '(Role)', lower case, single spaces."""
    return re.sub(r"\s+", " ", display_base(name).lower())


def _h(*parts: Any) -> int:
    return int(hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()[:8], 16)


def part_of_day(hour: float) -> str:
    h = hour % 24.0
    if 5 <= h < 11:
        return "morning"
    if 11 <= h < 14:
        return "midday"
    if 14 <= h < 18:
        return "afternoon"
    if 18 <= h < 22:
        return "evening"
    return "night"


def when_phrase(now: float, at: float, vague: bool = False) -> str:
    """How long ago, the way people say it."""
    d = max(0.0, now - at)
    day_now, day_at = int(now // 24), int(at // 24)
    if vague:
        if day_now == day_at:
            return "today"
        if day_now - day_at <= 3:
            return "a few days back"
        return "a while back"
    if d < 1.0:
        return "just now"
    if day_now == day_at:
        pod = part_of_day(at)
        if pod == "night":
            return "last night" if (at % 24) < 5 else "tonight"
        return {"morning": "this morning", "midday": "around midday", "afternoon": "this afternoon",
                "evening": "this evening"}[pod]
    if day_now - day_at == 1:
        return "last night" if part_of_day(at) == "night" else "yesterday"
    if day_now - day_at <= 4:
        return "a few days ago"
    return "some days ago"


def _fresh(now: float, at: float, half_life: float = 72.0) -> float:
    return math.exp(-max(0.0, now - at) / half_life)


def short_line(text: Any, limit: int = 90) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t if len(t) <= limit else t[: limit - 3].rsplit(" ", 1)[0] + "..."


def presence_text(presence: str, player: str) -> str:
    """The presence rule in a few words (the same rule as presence.py: face, near, hidden)."""
    who = player or "the player"
    if presence == "face":
        return (f"{who} (the player) stands right beside them and hears every word. Never talk about {who} as if "
                f"absent ('that traveler', 'him', 'her'); anything about {who} is said to {who} directly, as 'you'. "
                "Leave secrets unsaid.")
    if presence == "near":
        return (f"{who} (the player) is within earshot. Never gossip about {who} or any 'traveler' or 'stranger'; "
                "keep secrets unsaid.")
    if presence == "hidden":
        return "They believe nobody else is listening."
    return f"{who} (the player) may be near: never talk about {who} in the third person."


class _StrictFormatter(string.Formatter):
    """str.format that names the missing field instead of silently printing a blank."""

    def get_value(self, key, args, kwargs):
        if isinstance(key, str) and key not in kwargs:
            raise WorldEngineError(f"prompt template needs '{key}', which this move does not have")
        return super().get_value(key, args, kwargs)


_FMT = _StrictFormatter()


# ------------------------------------------------------------------------------------------------ world data
@dataclass
class Person:
    id: str
    name: str
    kind: str = "person"          # person | creature
    race: str = ""
    sex: str = ""
    role: str = ""
    town: str = ""
    home: str = ""
    child: bool = False
    mood: str = ""
    mood_i: float = 0.0
    mood_cause: str = ""
    mood_at: float = 0.0
    place: str = ""
    seen: float = -1.0
    alive: bool = True
    topics: list = field(default_factory=list)   # recent topic keys, newest last
    synced: float = -1.0                         # world clock when the town's news was last taken in
    house_goods: list = field(default_factory=list)    # last lines the game listed in their house, containers included
    house_missing: list = field(default_factory=list)  # lines that were there and a later visit did not find
    factions: list = field(default_factory=list)       # "Guild, Rank" from the game

    def dump(self) -> dict:
        return {k: getattr(self, k) for k in (
            "name", "kind", "race", "sex", "role", "town", "home", "child", "mood", "mood_i", "mood_cause",
            "mood_at", "place", "seen", "alive", "topics", "synced", "house_goods", "house_missing", "factions")}


@dataclass
class Tie:
    a: str
    b: str
    kind: str = "stranger"
    lead: str = ""                # directional kinds: the parent, the employer, the suitor
    affinity: float = 0.0
    trust: float = 20.0
    tension: float = 0.0
    talks: int = 0
    last: float = -1.0
    recent: list = field(default_factory=list)   # [[act, topic_key, at]] newest last, max 3

    def dump(self) -> list:
        return [self.a, self.b, self.kind, self.lead, round(self.affinity, 2), round(self.trust, 2),
                round(self.tension, 2), self.talks, self.last, self.recent]


@dataclass
class Fact:
    id: int
    kind: str
    who: str = ""
    whom: str = ""
    what: str = ""
    where: str = ""
    town: str = ""
    at: float = 0.0
    weight: float = 0.5
    public: bool = False
    text: str = ""

    def dump(self) -> dict:
        return {k: getattr(self, k) for k in ("kind", "who", "whom", "what", "where", "town", "at", "weight", "public", "text")}


@dataclass
class Town:
    name: str
    safety: float = 60.0
    fear: float = 20.0
    mood: float = 55.0
    recent: list = field(default_factory=list)   # fact ids, newest last, max 20
    news: dict = field(default_factory=dict)     # str(fact id) -> [fidelity, arrived_at]

    def dump(self) -> dict:
        return {"safety": round(self.safety, 2), "fear": round(self.fear, 2), "mood": round(self.mood, 2),
                "recent": self.recent, "news": self.news}


@dataclass
class Thread:
    id: int
    kind: str
    cast: list
    town: str
    stage: int = 0
    beats: int = 0
    heard: int = 0
    tension: float = 30.0
    started: float = 0.0
    next_at: float = 0.0
    about: int = 0
    status: str = "open"          # open | resolved
    outcome: str = ""
    note: str = ""                # where the seed came from (logged, shown on the DM page)

    def dump(self) -> dict:
        return {k: getattr(self, k) for k in ("kind", "cast", "town", "stage", "beats", "heard", "tension", "started",
                                              "next_at", "about", "status", "outcome", "note")}


TIE_BASE = {  # kind -> (affinity, trust, tension)
    "spouse": (60, 70, 10), "lover": (55, 60, 10), "family": (45, 60, 10), "sibling": (35, 55, 15),
    "friend": (40, 55, 5), "household": (30, 50, 10), "coworker": (15, 40, 10), "acquaintance": (5, 30, 5),
    "suitor": (10, 30, 15), "rival": (-20, 20, 40), "enemy": (-50, 10, 60), "stranger": (0, 20, 0),
}

# storylines the AI DM may start itself (user decision 2026-12-14: small and personal only) -> thread kind
STORY_KINDS = {"grudge": "feud", "debt": "feud", "feud": "feud", "rivalry": "rivalry", "romance": "courtship",
               "courtship": "courtship", "friendship": "friendship", "worry": "worry"}

THREADS = {
    "feud": (["grievance", "snipes", "confrontation"], ("made up", "estranged")),
    "courtship": (["noticing", "compliments", "admission"], ("together", "turned down")),
    "grief": (["fresh grief", "remembering", "moving on"], ("at peace",)),
    "worry": (["worry", "precautions"], ("relieved", "still frightened")),
    "rivalry": (["boasts", "comparing work"], ("grudging respect", "bad blood")),
    "friendship": (["banter", "a favour", "a shared memory"], ("closer",)),
}

# a trade two people can compete over (class or job words, all seven games)
TRADES = ("smith", "merchant", "trader", "vendor", "innkeeper", "bard", "alchemist", "apothecary", "farmer", "miner",
          "fisher", "hunter", "priest", "healer", "doctor", "scholar", "tailor", "carpenter", "cook", "brewer", "jeweler",
          "fletcher", "pawnbroker", "lumberjack", "baker", "butcher", "bartender", "barkeep", "scribe", "enchanter",
          "shopkeeper", "publican", "clothier", "armorer", "bookseller", "chef", "mechanic", "engineer", "scavenger")
# people whose life is not a town's life (enemies, monsters): no town stories for them
HOSTILE = ("bandit", "draugr", "dremora", "warlock", "necromancer", "vampire", "hagraven", "forsworn", "raider",
           "mutant", "feral", "predator", "atronach", "skeleton", "zombie", "ghost", "spriggan", "giant", "troll",
           "deathclaw", "assassin", "thug", "cultist", "conjurer", "fiend", "daedra", "slaver", "fiend", "jackal",
           "viper", "powder ganger", "fiends", "marauder", "smuggler", "pirate", "talos cultist", "silver hand")

FACT_WEIGHT = {"killed": 0.9, "death": 0.8, "arrest": 0.65, "theft": 0.6, "fight": 0.5, "monster": 0.85,
               "thread": 0.55, "public": 0.6, "deed": 0.35, "trade": 0.15, "arrival": 0.2}


class World:
    """The state of one save line. Every method is called with the engine lock held."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.parent = ""
        self.clock = -1.0
        self.tod = -1.0
        self.people: dict[str, Person] = {}
        self.ties: dict[str, Tie] = {}
        self.facts: dict[int, Fact] = {}
        self.beliefs: dict[str, dict[int, list]] = {}   # pid -> fact id -> [how, src, at, fidelity, told]
        self.towns: dict[str, Town] = {}
        self.threads: dict[int, Thread] = {}
        self.chronicle: list = []                        # [[at, text]]
        self.scenes: dict[str, dict] = {}               # cast key -> {"topic": {...}, "pos": n, "at": clock}
        self.story_used: dict[str, float] = {}           # pair/kind key -> clock
        self.spread: dict[str, float] = {}               # str(fact id) -> clock it went out to the other towns
        self.next_fact = 1
        self.next_thread = 1
        self.rng = random.Random(_h("world", key))
        self.dirty = False
        self.last_step = -1.0
        self.last_story = -1.0
        self.last_town_kind: dict[str, str] = {}
        self.player_name = ""
        self.player_sex = ""
        self.anchor_speaker = ""   # who spoke the last anchor; the next line is someone else
        self.anchor_cast = ""      # cast of that anchor; a different cast means someone joined or left
        self.town_now = ""
        self.place_now = ""
        self.weather = ""
        self.indoors: Optional[bool] = None  # True inside a building (from the game's pose feed); None = not told

    # ---------------------------------------------------------------------------------------------- clock
    def advance_clock(self, tod: float) -> float:
        tod = float(tod) % 24.0
        if self.clock < 0:
            self.clock = 24.0 + tod
            self.tod = tod
            self.dirty = True
            return 0.0
        delta = (tod - self.tod) % 24.0
        if delta > 23.5:  # the reading went back a few minutes (a reload, or clock jitter): not a whole day
            delta = 0.0
        self.tod = tod
        if delta:
            self.clock += delta
            self.dirty = True
        return delta

    def set_clock(self, absolute_hours: float) -> float:
        absolute_hours = float(absolute_hours)
        if self.clock < 0 or absolute_hours < self.clock:
            self.clock = absolute_hours
            self.tod = absolute_hours % 24.0
            self.dirty = True
            return 0.0
        delta = absolute_hours - self.clock
        self.clock = absolute_hours
        self.tod = absolute_hours % 24.0
        if delta:
            self.dirty = True
        return delta

    # ---------------------------------------------------------------------------------------------- towns, ties
    def town(self, name: str) -> Town:
        t = self.towns.get(name)
        if t is None:
            t = self.towns[name] = Town(name=name)
        return t

    @staticmethod
    def tie_key(a: str, b: str) -> str:
        return "|".join(sorted((a, b)))

    def chron(self, text: str) -> None:
        self.chronicle.append([round(self.clock, 2), text])
        if len(self.chronicle) > 300:
            del self.chronicle[: len(self.chronicle) - 300]
        self.dirty = True

    # ---------------------------------------------------------------------------------------------- facts, beliefs
    def add_fact(self, kind: str, **fields: Any) -> tuple[Fact, bool]:
        """The fact and whether it is new. The same event reported twice (the game and the daemon both say a death)
        within six hours is one fact."""
        who, whom = str(fields.get("who") or ""), str(fields.get("whom") or "")
        town = str(fields.get("town") or "")
        for f in reversed(list(self.facts.values())[-40:]):
            if f.kind in (kind, "death" if kind == "killed" else kind, "killed" if kind == "death" else kind) \
                    and pid(f.who) == pid(who) and pid(f.whom) == pid(whom) and f.town == town \
                    and abs(self.clock - f.at) <= 6.0 and (f.text == str(fields.get("text") or "") or not f.text):
                if kind == "killed" and f.kind == "death":  # the killer is now known: the fact gets sharper
                    f.kind, f.whom, f.weight = "killed", whom, max(f.weight, FACT_WEIGHT["killed"])
                    self.dirty = True
                return f, False
        f = Fact(id=self.next_fact, kind=kind, who=who, whom=whom, what=str(fields.get("what") or ""),
                 where=str(fields.get("where") or ""), town=town, at=float(fields.get("at", self.clock)),
                 weight=float(fields.get("weight", FACT_WEIGHT.get(kind, 0.4))),
                 public=bool(fields.get("public", False)), text=str(fields.get("text") or ""))
        self.next_fact += 1
        self.facts[f.id] = f
        if town:
            t = self.town(town)
            t.recent.append(f.id)
            if len(t.recent) > 20:
                del t.recent[: len(t.recent) - 20]
            if f.public:
                t.news[str(f.id)] = [1.0, self.clock]
        self.dirty = True
        return f, True

    def knows(self, person: str, fact_id: int) -> bool:
        return fact_id in self.beliefs.get(person, {})

    def believe(self, person: str, fact_id: int, how: str, src: str, fidelity: float) -> bool:
        if fact_id not in self.facts or not person:
            return False
        mine = self.beliefs.setdefault(person, {})
        old = mine.get(fact_id)
        if old is not None and old[3] >= fidelity:
            return False
        mine[fact_id] = [how, src, round(self.clock, 2), round(max(0.05, min(1.0, fidelity)), 3), old[4] if old else 0]
        if len(mine) > 60:  # keep what matters: the weightiest and freshest
            ranked = sorted(mine.items(), key=lambda kv: self.facts[kv[0]].weight * _fresh(self.clock, kv[1][2])
                            if kv[0] in self.facts else -1.0)
            for fid, _b in ranked[: len(mine) - 60]:
                del mine[fid]
        self.dirty = True
        return True

    def prune_facts(self) -> int:
        if len(self.facts) <= 1500:
            return 0
        keep = {th.about for th in self.threads.values() if th.status == "open"}
        victims = sorted((f for f in self.facts.values() if f.id not in keep and f.weight < 0.7),
                         key=lambda f: f.at)[: len(self.facts) - 1500]
        dead = {f.id for f in victims}
        for fid in dead:
            del self.facts[fid]
        for mine in self.beliefs.values():
            for fid in [x for x in mine if x in dead]:
                del mine[fid]
        for t in self.towns.values():
            for k in [k for k in t.news if int(k) in dead]:
                del t.news[k]
            t.recent = [x for x in t.recent if x not in dead]
        for k in [k for k in self.spread if int(k) in dead]:
            del self.spread[k]
        self.dirty = True
        return len(dead)

    # ---------------------------------------------------------------------------------------------- moods
    def set_mood(self, person: Person, label: str, intensity: float, cause: str) -> None:
        current = person.mood_i * (0.97 ** max(0.0, self.clock - person.mood_at)) if person.mood else 0.0
        if intensity >= current or label == person.mood:
            person.mood, person.mood_i, person.mood_cause, person.mood_at = label, min(1.0, intensity), cause, self.clock
            self.dirty = True

    def mood_now(self, person: Person) -> tuple[str, float, str]:
        if not person.mood:
            return "", 0.0, ""
        i = person.mood_i * (0.97 ** max(0.0, self.clock - person.mood_at))
        if i < 0.15:
            return "", 0.0, ""
        return person.mood, i, person.mood_cause

    # ---------------------------------------------------------------------------------------------- snapshot
    def to_state(self, key: Optional[str] = None, parent: Optional[str] = None) -> dict:
        return {
            "v": VERSION, "key": key or self.key, "parent": parent if parent is not None else self.parent,
            "clock": self.clock, "tod": self.tod,
            "people": {k: p.dump() for k, p in self.people.items() if p.seen >= 0 or p.mood or p.topics or not p.alive},
            "ties": [t.dump() for t in self.ties.values() if t.talks or t.recent or t.kind == "lover"
                     or (t.affinity, t.trust, t.tension) != TIE_BASE.get(t.kind, TIE_BASE["stranger"])],
            "facts": {str(k): f.dump() for k, f in self.facts.items()},
            "beliefs": {k: {str(fid): b for fid, b in v.items()} for k, v in self.beliefs.items() if v},
            "towns": {k: t.dump() for k, t in self.towns.items()},
            "threads": {str(k): t.dump() for k, t in self.threads.items()},
            "chronicle": self.chronicle, "scenes": self.scenes, "story_used": self.story_used, "spread": self.spread,
            "next_fact": self.next_fact, "next_thread": self.next_thread, "last_step": self.last_step,
            "last_story": self.last_story, "last_town_kind": self.last_town_kind,
            "player_name": self.player_name, "player_sex": self.player_sex,
        }

    def load_state(self, s: Mapping[str, Any]) -> None:
        if int(s.get("v", 0)) != VERSION:
            raise WorldEngineError(f"snapshot version {s.get('v')} is not {VERSION}")
        self.parent = str(s.get("parent") or "")
        self.clock, self.tod = float(s.get("clock", -1.0)), float(s.get("tod", -1.0))
        for k, d in (s.get("people") or {}).items():
            p = Person(id=k, name=str(d.get("name") or k))
            for attr, val in d.items():
                if hasattr(p, attr):
                    setattr(p, attr, val)
            self.people[k] = p
        for row in s.get("ties") or []:
            a, b, kind, lead, aff, trust, tension, talks, last, recent = row
            self.ties[self.tie_key(a, b)] = Tie(a=a, b=b, kind=kind, lead=lead, affinity=aff, trust=trust,
                                                tension=tension, talks=talks, last=last, recent=list(recent))
        for k, d in (s.get("facts") or {}).items():
            self.facts[int(k)] = Fact(id=int(k), **d)
        for k, v in (s.get("beliefs") or {}).items():
            self.beliefs[k] = {int(fid): list(b) for fid, b in v.items()}
        for k, d in (s.get("towns") or {}).items():
            self.towns[k] = Town(name=k, safety=d["safety"], fear=d["fear"], mood=d["mood"],
                                 recent=list(d.get("recent") or []), news=dict(d.get("news") or {}))
        for k, d in (s.get("threads") or {}).items():
            self.threads[int(k)] = Thread(id=int(k), **d)
        self.chronicle = list(s.get("chronicle") or [])
        self.scenes = dict(s.get("scenes") or {})
        self.story_used = dict(s.get("story_used") or {})
        self.spread = dict(s.get("spread") or {})
        self.next_fact = int(s.get("next_fact") or 1)
        self.next_thread = int(s.get("next_thread") or 1)
        self.last_step = float(s.get("last_step", -1.0))
        self.last_story = float(s.get("last_story", -1.0))
        self.last_town_kind = dict(s.get("last_town_kind") or {})
        self.player_name = str(s.get("player_name") or "")
        self.player_sex = str(s.get("player_sex") or "")


# ------------------------------------------------------------------------------------------------ dialogue acts
# Each act is one line's dramatic job: what the line does (raise, answer, press, turn, decide) and the concrete thing
# it carries. Hollow acts wrote small talk on 2026-12-14 ("asks how the day went" -> "How has your day gone?",
# "tells how the day went" -> "Just an ordinary day"), so every act names its material.
ACT_TEXT = {
    "tell": "tells {L} the news the way {S} heard it ({know}), with one concrete detail that makes it real",
    "react": "answers what {P} just said in {Spos} own way: surprise, doubt, a joke or a worry, whatever fits {S}",
    "doubt": "isn't convinced and asks {P} straight out where that came from",
    "worry_react": "takes it personally, because {why}, and says what frightens {S} about it",
    "detail": "adds how {S} came to hear it ({how}) and the one detail that stuck",
    "opinion": "says what {S} really thinks it means for {Spos} own life or work, and why",
    "agree": "agrees, then takes it a step further with something from {Spos} own experience",
    "push_back": "disagrees with {P} and gives one concrete reason",
    "close": "lands it with a decision, a last jab or a joke, then turns back to {activity}",
    "ask_news": "asks {L} straight out whether {Lhas} heard about {about}",
    "agree_version": "backs it up with the version {S} heard ({know})",
    "disagree_version": "tells {P} that's not how it went and gives the version {S} heard ({know})",
    "recall_quote": "brings up what {who} said (\"{quote}\") and what {S} makes of it",
    "gossip_player": "tells {L} what {S} heard about {player} ({know})",
    "work_problem": ("brings up one specific problem, grievance or decision in {Spos} work as {role}{day_note}, "
                     "naming the thing, place or person it involves"),
    "work_fix": "answers with a practical way to handle it, from something {S} has done before",
    "work_doubt": "doubts it is really a problem and says why, from what {S} has seen",
    "press": "presses the point with a reason or an example {P} hasn't thought of",
    "twist": "responds to the last point with a practical consequence of the choice already discussed",
    "ask_family": "asks {L} about {relative}{rel_note}",
    "tell_family": "talks about {relative}: what {rel_pron} is like or what {rel_pron} last did, inventing no news",
    "share_mood": "lets {L} see how {S} is feeling and why ({cause})",
    "respond_mood": "responds to how {P} is feeling, the way {S} would",
    "town_mood": "says what has changed in {town} lately ({about})",
    "precaution": "names one small, concrete precaution {S} is taking",
    "notice": "points out something specific about {weather_hour} here and what it means for {Spos} work or plans",
    "personal": "ties it to something in {Spos} own life: a memory, a plan or a worry",
    "creature_territory": "warns {L} off {Spos} territory",
    "creature_react": "reacts the way {Spos} kind would",
    "answer_player": "answers {player} directly as \"you\" in reply to \"{text}\"",
    "greet_player": "briefly acknowledges {player} in passing without involving them in the dispute or asking them to pay",
    "follow_player": "adds {Spos} own answer to {player} or reacts to what {P} just said",
    "snipe": "takes a dig at {L} over {about}",
    "retort": "hits back at {P}'s dig",
    "cool_off": "lets the quarrel drop for now without apologising",
    "compliment": "says something warm to {L} about something specific",
    "warm": "answers {P} warmly",
    "brush_off": "brushes {P} off, politely or not",
    "tease": "teases {L} about something specific, in a friendly way",
    "laugh": "laughs it off and teases {P} back",
    "recall_dead": "recalls one specific memory of {dead}",
    "comfort": "comforts {L} over {dead}",
    "grieve": "admits how much {S} misses {dead}",
    "reassure": "reassures {L} with something concrete",
    "share_worry": "admits sharing the same worry",
    "worry": "asks for one specific thing in plain words, leaving room for a refusal",
    "clarify_request": "asks what that would cost or points out a practical snag",
    "explain_request": "answers that exact objection with one small detail",
    "set_terms": "sets a condition or offers a smaller favor instead",
    "choose_terms": "accepts the condition or makes a counteroffer",
    "settle_terms": "gives a definite answer and says what happens next",
    "boast": "brags a little about {Spos} work as {role}, naming one piece of it",
    "counter": "counters with a boast about {Spos} own work",
    "concede": "grudgingly admits {P} has a point",
    "vent": "{vent}",
}

ACT_EFFECT = {
    "tell": "share", "gossip_player": "share", "agree_version": "share", "disagree_version": "share",
    "comfort": "comfort", "reassure": "comfort", "compliment": "court", "warm": "warm", "tease": "warm",
    "laugh": "warm", "concede": "warm", "work_fix": "warm", "brush_off": "rebuff", "snipe": "hurt", "retort": "hurt",
    "doubt": "doubt", "push_back": "doubt",
}

# "day" is the scene about the work in front of them (a real problem, an answer, a push, a turn, a decision);
# "weather" starts from the place and hour and turns personal. Kind names stay: saved worlds remember them.
SEQUENCES = {
    "tell": ["tell", "@react", "detail", "opinion", "@agree", "close"],
    "discuss": ["ask_news", "@version", "opinion", "@agree", "press", "close"],
    "quote": ["recall_quote", "opinion", "@agree", "press", "react", "close"],
    "player_gossip": ["gossip_player", "@react", "detail", "opinion", "@agree", "close"],
    "day": ["work_problem", "@work_answer", "press", "@agree", "twist", "close"],
    "family": ["ask_family", "tell_family", "opinion", "@agree", "react", "close"],
    "mood": ["share_mood", "respond_mood", "opinion", "@agree", "react", "close"],
    "town": ["town_mood", "@agree", "precaution", "press", "@agree", "close"],
    "weather": ["notice", "react", "personal", "opinion", "@agree", "close"],
    "creature": ["creature_territory", "creature_react", "creature_territory", "creature_react",
                 "creature_territory", "creature_react"],
    "player_joined": ["answer_player", "follow_player", "opinion", "react", "opinion", "close"],
    "thread:feud": ["snipe", "retort", "snipe", "retort", "cool_off", "close"],
    "thread:courtship": ["compliment", "@court_reply", "compliment", "@court_reply", "tease", "close"],
    "thread:grief": ["recall_dead", "comfort", "grieve", "reassure", "recall_dead", "close"],
    "thread:worry": ["worry", "clarify_request", "explain_request", "set_terms", "choose_terms", "settle_terms"],
    "thread:rivalry": ["boast", "counter", "boast", "concede", "counter", "close"],
    "thread:friendship": ["tease", "laugh", "tease", "laugh", "opinion", "close"],
    "thread_about": ["vent", "react", "opinion", "@agree", "press", "close"],
}

BARK_TEXT = {
    "news": "says what {S} makes of the news ({know})",
    "thread:feud": "grumbles about {other} ({about})",
    "thread:courtship": "thinks aloud fondly about {other}",
    "thread:grief": "speaks of missing {dead}",
    "thread:worry": "voices worry over {about}",
    "thread:rivalry": "mutters about {other}'s work compared to {Spos} own",
    "thread:friendship": "speaks fondly of {other}",
    "mood": "gives voice to {Spos} current mood ({cause})",
    "day": "says something only someone busy with {activity} would say: a complaint, a small pride or a worry about it",
    "weather": "notices {weather_hour} and what it means for {Spos} work or plans",
    "creature": "makes a remark fitting {Spos} kind",
}


@dataclass
class Topic:
    kind: str
    key: str
    score: float
    a: str
    b: str = ""
    fact: int = 0
    thread: int = 0
    data: dict = field(default_factory=dict)

    def dump(self) -> dict:
        return {"kind": self.kind, "key": self.key, "score": self.score, "a": self.a, "b": self.b,
                "fact": self.fact, "thread": self.thread, "data": self.data}


@dataclass
class Move:
    speaker: str
    listener: str
    act: str
    text: str
    know: str = ""
    effect: str = "none"
    fact: int = 0


THREAD_REST_HOURS = 3.0  # game hours a storyline sits out after it was talked about

class ScenePlan:
    """What a group says, decided by the world: one move per line, and the prompts that voice each one."""

    def __init__(self, engine: "Engine", key: str, topic: Topic, moves: list[Move], names: dict[str, str],
                 system: str, voices: dict[str, list[str]], avoid: dict[str, list[str]], cast_key: str,
                 start_pos: int, roles: Optional[dict[str, str]] = None) -> None:
        self.engine, self.key, self.topic, self.moves = engine, key, topic, moves
        self.static_generation = engine._static_generation
        self.names, self.system, self.voices, self.avoid = names, system, voices, avoid
        self.cast_key, self.start_pos = cast_key, start_pos
        self.roles = dict(roles or {})
        self.sheet = ""
        self.applied = 0
        self.talk_recorded = False
        self._sized = False

    def attach_sheet(self, sheet: str) -> None:
        """The game's scene sheet: character sheets, the place, lore, recent events, the player-presence rule and how
        people speak there. It is the material every line draws on; the world's part (who these people are to each
        other, their moods, what is at stake) follows it. Without it the plan wrote bare, generic lines."""
        self.sheet = str(sheet or "").strip()

    def system_text(self) -> str:
        return f"{self.sheet}\n\n{self.system}" if self.sheet else self.system

    def _measure(self, system: str, user: str) -> None:
        """The world's own part of a line prompt (the game's sheet is measured by the game)."""
        if self._sized:
            return
        self._sized = True
        words = len(system.split()) + len(user.split())
        if words > 420:
            log(f"[WORLD BUDGET] line prompt is {words} words without the scene sheet (budget 420)")

    # the label the game's parser expects: the display name given by the game
    def label(self, person: str) -> str:
        return self.names.get(person) or person

    def _voice_block(self, person: str) -> str:
        samples = [s for s in (self.voices.get(person) or []) if s][:2]
        if not samples:
            return ""
        name = short_name(self.label(person))
        return (f"Voice examples for {name}, possibly from similar speakers. Borrow rhythm and vocabulary only. "
                "These are not memories, promises or evidence of who knows whom. Never quote them: "
                + " / ".join(f'"{s}"' for s in samples))

    def line(self, index: int, so_far: Sequence[Any] = (), history: Sequence[Any] = (), retry: bool = False) -> tuple[str, str]:
        """(system, user) for line `index` (0-based) of a one-line-per-call scene loop."""
        if not self.moves:
            raise WorldEngineError("scene plan has no lines")
        mv = self.moves[min(index, len(self.moves) - 1)]
        parts: list[str] = []
        earlier = [_line_text(h) for h in history if _line_text(h)][-4:]
        now_items = [h for h in so_far if _line_text(h)]
        now_lines = [_line_text(h) for h in now_items]
        if earlier and not now_lines:
            parts.append("Earlier in this conversation (already said, never write it again):\n"
                         + "\n".join(_said_line(h) for h in [h for h in history if _line_text(h)][-4:]))
        if now_lines:
            # Quoted, not "Name: words": in the answer's own format the model re-printed the last line before its own
            # (sim 2026-12-14: 8 of 18 scenes died at line 1, the echo dropped as a repeat 8 times).
            parts.append("Already said (never write these again):\n" + "\n".join(_said_line(h) for h in now_items[-6:]))
        to = short_name(self.label(mv.listener)) if mv.listener and mv.listener != "player" else (
            self.engine.player_label(self.key) if mv.listener == "player" else "")
        sp_short = short_name(self.label(mv.speaker)) or self.label(mv.speaker)
        direction = mv.text.rstrip(".")
        role = self.roles.get(mv.speaker, "")
        parts.append(f"Line {index + 1} of {len(self.moves)}: {self.label(mv.speaker)}" + (f" ({role})" if role else "")
                     + " speaks" + (f" to {to}." if to else "."))
        if now_items:
            last_by, last_words = _line_speaker(now_items[-1]), _line_words(now_items[-1])
            if last_words and short_name(last_by) != sp_short:
                parts.append(f"{sp_short} answers what {short_name(last_by) or 'the last speaker'} just said, in new words.")
        parts.append(f"In this line, {sp_short} {direction}.")
        if mv.know and mv.know not in mv.text:
            parts.append(f"What {sp_short} knows: {mv.know}")
        vb = self._voice_block(mv.speaker)
        if vb:
            parts.append(vb)
        samples = [short_line(s) for s in (self.voices.get(mv.speaker) or []) if s][:2]
        avoid = ([a for a in (self.avoid.get(mv.speaker) or []) if a][:2] + samples)
        if avoid:
            parts.append("Do not reuse or quote: " + " / ".join(f'"{a}"' for a in dict.fromkeys(avoid)))
        if retry:
            parts.append("Your last try repeated something already said: say something new.")
        parts.append(f"Write it as: {self.label(mv.speaker)}: <the spoken words>")
        parts.append("The words after the colon are only this speaker. No second name, no colon, no sentence already said.")
        user = "\n".join(parts)
        self._measure(self.system, user)
        return self.system_text(), user

    def whole(self, history: Sequence[Any] = ()) -> tuple[str, str]:
        """(system, user) for games that write the whole scene in one call."""
        parts: list[str] = []
        earlier = [_line_text(h) for h in history if _line_text(h)][-4:]
        if earlier:
            parts.append("Earlier in this conversation:\n" + "\n".join(earlier))
        parts.append(self.plan_text())
        return self.system_text(), "\n".join(parts)

    def plan_text(self) -> str:
        rows = [f"Write exactly {len(self.moves)} lines, each as \"Name: spoken words\", in this order:"]
        for i, mv in enumerate(self.moves, 1):
            to = short_name(self.label(mv.listener)) if mv.listener and mv.listener != "player" else (
                self.engine.player_label(self.key) if mv.listener == "player" else "")
            direction = mv.text.rstrip(".")
            lead = f"{i}. {self.label(mv.speaker)} speaks to {to} and {direction}" if to else f"{i}. {self.label(mv.speaker)} {direction}"
            if mv.know and mv.know not in mv.text:
                lead += f" ({mv.know})"
            if i == 1:
                lead += " (one brief spoken sentence, at most 12 words)"
            rows.append(f"{lead}.")
        rows.append("Put each turn on its own line. Use these exact speaker labels in order: "
                    + " / ".join(self.label(m.speaker) for m in self.moves))
        voices = [self._voice_block(p) for p in dict.fromkeys(m.speaker for m in self.moves)]
        rows += [v for v in voices if v]
        rows.append("Keep one thread. Answer the last point in your own words. A third speaker can take a side "
                    "or question the plan without changing the subject. A greeting to the player is a brief aside. "
                    "Keep track of who asked, who offered and what each still needs. An offer stays open until "
                    "answered. Nobody arrives, pays or hands anything over just because someone mentions them. "
                    "End on a believable next step or let the disagreement stand.")
        return "\n".join(rows)

    def delivered(self, lines: Sequence[Any]) -> None:
        """Apply what the delivered lines change. `lines` are the scene's delivered lines so far (dicts or text)."""
        self.engine.apply_delivered(self, list(lines))


def _line_text(item: Any) -> str:
    if isinstance(item, Mapping):
        if item.get("speaker") and item.get("text"):
            return f"{item.get('speaker')}: {item.get('text')}"
        return str(item.get("text") or "").strip()
    return str(item or "").strip()


def _line_speaker(item: Any) -> str:
    if isinstance(item, Mapping):
        return str(item.get("speaker") or "")
    text = str(item or "")
    return text.split(":", 1)[0] if ":" in text else ""


def _said_line(item: Any) -> str:
    """A spoken line as quoted speech ('- Njal said: "..."'), so it never looks like the reply format 'Name: words'."""
    who = short_name(_line_speaker(item)) or "Someone"
    return f"- {who} said: \"{_line_words(item)}\""


def _line_words(item: Any) -> str:
    """The spoken words of a delivered line, without its speaker label."""
    if isinstance(item, Mapping):
        return str(item.get("text") or "").strip()
    text = str(item or "").strip()
    return text.split(":", 1)[1].strip() if ":" in text else text


@dataclass
class BarkPlan:
    system: str
    user: str
    topic: Topic


# ------------------------------------------------------------------------------------------------ persistence
class Store:
    """One database per game: snapshots keyed by save/session key. All writes go through one background thread."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._q: "queue.Queue[tuple]" = queue.Queue()
        self._pending: dict[str, bytes] = {}
        self._pending_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="WorldEngineWriter", daemon=True)
        con = self._connect()
        con.close()
        self._thread.start()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=30.0, check_same_thread=False)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("CREATE TABLE IF NOT EXISTS snapshots(key TEXT PRIMARY KEY, parent TEXT, clock REAL, state BLOB, ts REAL)")
        con.commit()
        return con

    def put(self, key: str, parent: str, clock: float, state_json: str) -> None:
        blob = zlib.compress(state_json.encode("utf-8"), 6)
        with self._pending_lock:
            self._pending[key] = blob
        self._q.put(("put", key, parent, clock, blob))

    def copy(self, src: str, dst: str) -> None:
        self._q.put(("copy", src, dst))

    def get(self, key: str) -> Optional[dict]:
        with self._pending_lock:
            blob = self._pending.get(key)
        if blob is None:
            con = sqlite3.connect(self.path, timeout=30.0)
            try:
                row = con.execute("SELECT state FROM snapshots WHERE key=?", (key,)).fetchone()
            finally:
                con.close()
            if row is None:
                return None
            blob = row[0]
        return json.loads(zlib.decompress(blob).decode("utf-8"))

    def has(self, key: str) -> bool:
        with self._pending_lock:
            if key in self._pending:
                return True
        con = sqlite3.connect(self.path, timeout=30.0)
        try:
            return con.execute("SELECT 1 FROM snapshots WHERE key=?", (key,)).fetchone() is not None
        finally:
            con.close()

    def keys(self) -> list[str]:
        con = sqlite3.connect(self.path, timeout=30.0)
        try:
            return [r[0] for r in con.execute("SELECT key FROM snapshots")]
        finally:
            con.close()

    def prune(self, keep: Callable[[str], bool], newest: int = 0) -> None:
        """Drop snapshots of saves that are gone (keep(key) is False), or all but the newest N when newest > 0."""
        self._q.put(("prune", keep, newest))

    def flush(self, timeout: float = 10.0) -> bool:
        done = threading.Event()
        self._q.put(("flush", done))
        return done.wait(timeout)

    def _run(self) -> None:
        con = self._connect()
        while True:
            item = self._q.get()
            try:
                if item[0] == "put":
                    _, key, parent, clock, blob = item
                    t0 = time.perf_counter()
                    con.execute("INSERT OR REPLACE INTO snapshots(key, parent, clock, state, ts) VALUES(?,?,?,?,?)",
                                (key, parent, clock, blob, time.time()))
                    con.commit()
                    with self._pending_lock:
                        if self._pending.get(key) is blob:
                            del self._pending[key]
                    ms = (time.perf_counter() - t0) * 1000.0
                    if ms > 250:
                        log(f"[WORLD BUDGET] snapshot write for '{key}' took {ms:.0f} ms (budget 250 ms, {len(blob)} bytes)")
                elif item[0] == "copy":
                    _, src, dst = item
                    with self._pending_lock:
                        blob = self._pending.get(src)
                    if blob is not None:
                        con.execute("INSERT OR REPLACE INTO snapshots(key, parent, clock, state, ts) "
                                    "VALUES(?, ?, (SELECT clock FROM snapshots WHERE key=?), ?, ?)",
                                    (dst, src, src, blob, time.time()))
                        con.commit()
                        log(f"[WORLD] bookmark: '{dst}' keeps the world of '{src}'")
                    else:
                        cur = con.execute("INSERT OR REPLACE INTO snapshots(key, parent, clock, state, ts) "
                                          "SELECT ?, key, clock, state, ? FROM snapshots WHERE key=?", (dst, time.time(), src))
                        con.commit()
                        if cur.rowcount:
                            log(f"[WORLD] bookmark: '{dst}' keeps the world of '{src}'")
                        else:
                            log(f"[WORLD] bookmark: '{src}' has no world state yet, so '{dst}' starts from its own line")
                elif item[0] == "prune":
                    _, keep, newest = item
                    rows = con.execute("SELECT key FROM snapshots ORDER BY ts DESC").fetchall()
                    drop = [k for i, (k,) in enumerate(rows) if (newest and i >= newest) or not keep(k)]
                    with self._pending_lock:
                        drop = [k for k in drop if k not in self._pending]
                    if drop:
                        con.executemany("DELETE FROM snapshots WHERE key=?", [(k,) for k in drop])
                        con.commit()
                        con.execute("VACUUM")
                    log(f"[WORLD] world bookmarks: {len(rows) - len(drop)} kept, {len(drop)} removed (their saves are gone)")
                elif item[0] == "flush":
                    item[1].set()
            except Exception as exc:
                log_error(f"snapshot writer ({item[0]} {item[1] if len(item) > 1 else ''})", exc)


# ------------------------------------------------------------------------------------------------ the engine
class Engine:
    """The facade the adapters call. Thread-safe: one lock around the world state; I/O happens outside it."""

    SIM_CHUNK_HOURS = 6
    AUTOSAVE_SECONDS = 300.0

    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter
        self.setting = str(getattr(adapter, "setting", "") or "the world")
        self._lock = threading.RLock()
        self._load_lock = threading.Lock()
        self._worlds: dict[str, World] = {}
        self._order: list[str] = []
        self.active = ""
        self.store: Optional[Store] = None
        self.roster: dict[str, dict] = {}
        self.by_town: dict[str, list[str]] = {}
        self.seeds: dict[str, list[tuple[str, str, str]]] = {}
        self.place_town: dict[str, str] = {}
        self.towns: set[str] = set()
        self.settlements: set[str] = set()
        self.ready = threading.Event()
        self._static_generation = None
        self._sim_thread: Optional[threading.Thread] = None
        self._last_autosave = time.monotonic()
        self._story_rotation = 0
        self._gossip_count = 0

    # ---------------------------------------------------------------------------------------------- start
    def attach(self, data_dir: str) -> None:
        os.makedirs(data_dir, exist_ok=True)
        self.store = Store(os.path.join(data_dir, "world_engine.db"))
        threading.Thread(target=self._load_static, name="WorldEngineRoster", daemon=True).start()
        self._sim_thread = threading.Thread(target=self._sim_loop, name="WorldEngineSim", daemon=True)
        self._sim_thread.start()
        log(f"[WORLD] engine attached: {self.setting}, state in {os.path.join(data_dir, 'world_engine.db')}")

    def static_current(self) -> bool:
        generation = getattr(self.adapter, "attestation_generation", None)
        if generation is None:  # adapters using independent, non-lore fixture sources
            return self.ready.is_set()
        token = generation()
        return self.ready.is_set() and token is not None and token == self._static_generation

    def _require_static(self) -> None:
        if getattr(self.adapter, "attestation_generation", None) is not None and not self.static_current():
            raise WorldEngineError("Oblivion static lore is not currently attested; scene deferred")

    def reload_static(self) -> None:
        """The lore library was rebuilt (the load order changed): load the people and places again, in the background."""
        self.ready.clear()
        log("[WORLD] the lore library was rebuilt (the load order changed): loading the world's people and places again")
        threading.Thread(target=self._load_static, name="WorldEngineRoster", daemon=True).start()

    def _load_static(self) -> None:
        t0 = time.perf_counter()
        generation = getattr(self.adapter, "attestation_generation", None)
        token = generation() if generation else None
        if generation and token is None:
            return
        try:
            roster = dict(self.adapter.roster() or {})
            place_town = {str(k).lower(): str(v) for k, v in (self.adapter.places() or {}).items()}
            seeds_list = list(self.adapter.seed_ties(roster) or [])
        except Exception as exc:
            log_error("loading the game's people and places", exc)
            if generation is None:
                self.ready.set()
            return
        by_town: dict[str, list[str]] = {}
        for p_id, info in roster.items():
            if info.get("town"):
                by_town.setdefault(info["town"], []).append(p_id)
        seeds: dict[str, list[tuple[str, str, str]]] = {}
        for a, b, kind, lead in seeds_list:
            if a == b:
                continue
            seeds.setdefault(a, []).append((b, kind, lead))
            seeds.setdefault(b, []).append((a, kind, lead))
        # a settlement: at least four civil people, a few of them settled (the adapter says who: a daily schedule, or
        # a townsfolk trade in a game without schedules, which is a weaker sign, so such a game needs three)
        scheduled_game = any(info.get("schedule") for info in roster.values())
        need = 2 if scheduled_game else 3
        settlements = set()
        for town, ids in by_town.items():
            civil = [i for i in ids if roster[i].get("kind") == "person" and not any(
                h in f"{roster[i].get('role') or ''} {roster[i].get('race') or ''}".lower() for h in HOSTILE)]
            if len(civil) >= 4 and sum(1 for i in civil if roster[i]["settled"]) >= need:
                settlements.add(town)
        with self._lock:
            if generation and generation() != token:
                return  # results from an old generation may never overwrite the current roster
            self._static_generation = token
            self.roster, self.by_town, self.seeds, self.place_town = roster, by_town, seeds, place_town
            self.towns = set(by_town) | set(place_town.values())
            self.settlements = settlements
        self.ready.set()
        log(f"[WORLD] {self.setting}: {len(roster)} people in {len(by_town)} places ({len(settlements)} settlements with "
            f"town life), {len(seeds_list)} ties from the game "
            f"data ({(time.perf_counter() - t0) * 1000:.0f} ms, in the background)")

    # ---------------------------------------------------------------------------------------------- worlds
    def world(self, key: str, parent: str = "") -> World:
        if not key:
            raise WorldEngineError("no world key")
        with self._lock:
            w = self._worlds.get(key)
            if w is not None:
                self.active = key
                return w
        with self._load_lock:
            with self._lock:
                w = self._worlds.get(key)
                if w is not None:
                    self.active = key
                    return w
            state, source = self._find_state(key, parent)
            w = World(key)
            if state is not None:
                w.load_state(state)
                w.key = key
                if source != key:
                    w.parent = source
            with self._lock:
                self._worlds[key] = w
                self._order = [k for k in self._order if k != key] + [key]
                while len(self._order) > 3:
                    old = self._order.pop(0)
                    ow = self._worlds.pop(old, None)
                    if ow is not None and ow.dirty:
                        self._snapshot(ow, old)
                self.active = key
            if state is None:
                log(f"[WORLD] '{key}': a new world (no saved world state in its line)")
            else:
                log(f"[WORLD] '{key}': world loaded from '{source}' (day {int(w.clock // 24)}, {len(w.people)} people, "
                    f"{len(w.facts)} facts, {sum(1 for t in w.threads.values() if t.status == 'open')} open stories)")
            return w

    def _find_state(self, key: str, parent: str) -> tuple[Optional[dict], str]:
        if self.store is None:
            raise WorldEngineError("engine not attached")
        chain = [key] + ([parent] if parent and parent != key else [])
        try:
            chain += [k for k in (self.adapter.lineage(key) or []) if k and k not in chain]
        except Exception as exc:
            log_error(f"reading the save line of '{key}'", exc)
        for k in chain:
            state = self.store.get(k)
            if state is not None:
                return state, k
        return None, ""

    def copied(self, src: str, dst: str) -> None:
        """The game copied a world (a save, or a session made from a save): dst keeps src's world as it is now."""
        if not src or not dst or src == dst or self.store is None:
            return
        with self._lock:
            w = self._worlds.get(src)
            if w is not None:
                with budget("save bookmark (serialise)", 40):
                    data = json.dumps(w.to_state(key=dst, parent=src), separators=(",", ":"))
                clock, people, facts = w.clock, len(w.people), len(w.facts)
            else:
                data = None
        if data is not None:
            self.store.put(dst, src, clock, data)
            log(f"[WORLD] bookmark: '{dst}' keeps the world of '{src}' (day {int(clock // 24)}, {people} people, {facts} facts)")
        else:
            self.store.copy(src, dst)

    def _snapshot(self, w: World, key: str) -> None:
        if self.store is None:
            return
        with budget("autosave (serialise)", 40):
            data = json.dumps(w.to_state(key=key), separators=(",", ":"))
        self.store.put(key, w.parent, w.clock, data)
        w.dirty = False

    def player_label(self, key: str) -> str:
        with self._lock:
            w = self._worlds.get(key)
            return (w.player_name if w and w.player_name else "the player")

    # ---------------------------------------------------------------------------------------------- people
    def _person(self, w: World, p_id: str, info: Optional[Mapping[str, Any]] = None) -> Person:
        p = w.people.get(p_id)
        static = self.roster.get(p_id) or {}
        if p is None:
            src = dict(static)
            if info:
                src.update({k: v for k, v in info.items() if v not in (None, "") and k in (
                    "name", "kind", "race", "sex", "role", "child")})
                if not src.get("town") and info.get("place"):
                    src["town"] = self.town_of(str(info["place"]))
            p = Person(id=p_id, name=str(src.get("name") or p_id), kind=str(src.get("kind") or "person"),
                       race=str(src.get("race") or ""), sex=str(src.get("sex") or ""), role=str(src.get("role") or ""),
                       town=str(src.get("town") or ""), home=str(src.get("home") or ""), child=bool(src.get("child")))
            w.people[p_id] = p
            w.dirty = True
        if static and not p.town and static.get("town"):  # made before the game data finished loading
            p.town, p.home = str(static["town"]), str(static.get("home") or p.home)
        if info:
            for attr in ("race", "sex", "role", "kind"):
                if not getattr(p, attr) and info.get(attr):
                    setattr(p, attr, str(info[attr]))
            if info.get("child") and not p.child:
                p.child = True
            if not p.town and info.get("place"):
                p.town = self.town_of(str(info["place"]))
            goods = info.get("house_goods")
            if isinstance(goods, list):
                seen = []
                for raw_name in goods:
                    name = str(raw_name).strip()
                    if name and name not in seen:
                        seen.append(name)
                    if len(seen) >= 8:
                        break
                if p.house_goods:
                    for gone in p.house_goods:
                        if gone not in seen and gone not in p.house_missing:
                            p.house_missing.append(gone)
                    p.house_missing = [g for g in p.house_missing if g not in seen]
                p.house_goods = seen
            facs = info.get("factions")
            if isinstance(facs, list):
                p.factions = [str(x).strip() for x in facs if str(x).strip()]
        return p

    def _tie(self, w: World, a: str, b: str) -> Tie:
        k = w.tie_key(a, b)
        t = w.ties.get(k)
        if t is None:
            kind, lead = "stranger", ""
            for other, skind, slead in self.seeds.get(a, ()):
                if other == b:
                    kind, lead = skind, slead
                    break
            if kind == "stranger":
                pa, pb = self.roster.get(a) or {}, self.roster.get(b) or {}
                if pa.get("home") and pa.get("home") == pb.get("home"):
                    kind = "household"
                elif pa.get("town") and pa.get("town") == pb.get("town"):
                    kind = "acquaintance"
            aff, trust, tension = TIE_BASE.get(kind, TIE_BASE["stranger"])
            t = w.ties[k] = Tie(a=a, b=b, kind=kind, lead=lead, affinity=aff, trust=trust, tension=tension)
            w.dirty = True
        return t

    def describe_tie(self, w: World, viewer: str, other: str) -> str:
        t = self._tie(w, viewer, other)
        kind = t.kind
        if kind == "family" and t.lead:
            word = "your child" if t.lead == viewer else "your parent"
        elif kind == "coworker" and t.lead:
            word = "works for you" if t.lead == viewer else "your employer"
        else:
            word = {"spouse": "your spouse", "lover": "your sweetheart", "family": "family", "sibling": "your sibling",
                    "friend": "a friend", "household": "someone you live with", "coworker": "someone you work with",
                    "acquaintance": "someone you know", "rival": "your rival", "enemy": "someone you can't stand",
                    "stranger": "someone you barely know", "suitor": "there's been some courting between you two"}.get(kind, "someone you know")
        if kind == "stranger" and t.talks:
            word = "someone you have spoken to before"
        if t.affinity <= -30 and kind not in ("enemy", "rival"):
            word += ", though you're at odds lately"
        elif t.affinity >= 60 and kind in ("acquaintance", "coworker", "stranger", "household"):
            word += ", and you've grown close"
        return word

    def _civil(self, p_id: str) -> bool:
        info = self.roster.get(p_id)
        if info is None:
            return True  # met in town by the player: the game put them there
        text = f"{info.get('role') or ''} {info.get('race') or ''}".lower()
        return info.get("kind") == "person" and not any(h in text for h in HOSTILE)

    def _possessive(self, w: World, p_id: str) -> str:
        if not p_id or p_id == "player":
            return {"m": "his", "f": "her"}.get((w.player_sex or "x")[:1].lower(), "their")
        sex = (self._person(w, p_id).sex or "x")[:1].lower()
        return {"m": "his", "f": "her"}.get(sex, "their")

    def _residents(self, w: World, town: str) -> list[str]:
        ids = list(self.by_town.get(town, ()))
        seen = set(ids)
        for p in w.people.values():
            if p.id not in seen and p.alive and p.kind == "person" and (p.town == town or (
                    p.seen >= w.clock - 3 and self.town_of(p.place) == town)):
                ids.append(p.id)
                seen.add(p.id)
        return ids

    def town_of(self, place: str) -> str:
        """The town a place belongs to: the place itself, any comma-separated part of it, or the longest town name
        it starts with ("Whiterun Plains District" -> Whiterun). Empty when the game data has no such town."""
        if not place:
            return ""
        low = str(place).lower().strip()
        parts = [low] + [p.strip() for p in low.split(",") if p.strip()]
        for part in parts:
            if part in self.place_town:
                return self.place_town[part]
        best = ""
        for t in self.towns:
            tl = t.lower()
            for part in parts:
                if (part == tl or part.startswith(tl + " ")) and len(t) > len(best):
                    best = t
        return best

    def _spot(self, p_id: str, hour: float) -> str:
        sched = (self.roster.get(p_id) or {}).get("schedule") or ()
        h = hour % 24.0
        for start, dur, _activity, spot in sched:
            try:
                start, dur = float(start), float(dur)
            except (TypeError, ValueError) as _err:
                _logging.getLogger("oblivion_bridge").warning("[world_engine.py:1237] failed: start, dur = (float(start), float(dur)): %r", _err)
                continue
            if start < 0 or dur <= 0:
                continue
            end = start + dur
            if start <= h < end or (end > 24 and h < end - 24):
                return spot or "town"
        return "sleep" if (h >= 23 or h < 6) else "town"

    def activity(self, p_id: str, hour: float) -> str:
        sched = (self.roster.get(p_id) or {}).get("schedule") or ()
        h = hour % 24.0
        for start, dur, act, _spot in sched:
            try:
                start, dur = float(start), float(dur)
            except (TypeError, ValueError) as _err:
                _logging.getLogger("oblivion_bridge").warning("[world_engine.py:1252] failed: start, dur = (float(start), float(dur)): %r", _err)
                continue
            end = start + dur
            if act and start >= 0 and (start <= h < end or (end > 24 and h < end - 24)):
                return str(act)
        return ""

    def day_summary(self, p_id: str, hour: float) -> str:
        sched = sorted(((float(s), str(a)) for s, d, a, _sp in ((self.roster.get(p_id) or {}).get("schedule") or ())
                        if a and a != "sleep" and isinstance(s, (int, float)) and 0 <= float(s) <= hour % 24.0),
                       key=lambda x: x[0])
        if not sched:
            # No schedule in the game data: nothing is known about their day. This used to say "an ordinary day",
            # and the model said it back ("Just an ordinary day").
            return ""
        label = {"morning": "this morning", "midday": "around midday", "afternoon": "this afternoon",
                 "evening": "this evening", "night": "early on"}
        return "; ".join(f"{label[part_of_day(start)]}, {act}" for start, act in sched[-3:])

    # ---------------------------------------------------------------------------------------------- observe
    def observe(self, key: str, parent: str = "", *, people: Sequence[Mapping[str, Any]] = (), place: str = "",
                tod: Optional[float] = None, absolute_hours: Optional[float] = None, weather: str = "",
                player: Optional[Mapping[str, Any]] = None, indoors: Optional[bool] = None) -> World:
        self._require_static()
        w = self.world(key, parent)
        with self._lock, budget("observe", 2):
            w.indoors = indoors
            if absolute_hours is not None:
                w.set_clock(absolute_hours)
            elif tod is not None:
                w.advance_clock(tod)
            if place:
                w.place_now = place
                town = self.town_of(place)
                if town:
                    w.town_now = town
            if weather:
                w.weather = weather
            if player:
                if player.get("name"):
                    w.player_name = str(player["name"])
                if player.get("sex"):
                    w.player_sex = str(player["sex"])
            died: list[Person] = []
            for info in people:
                p_id = pid(info.get("name"))
                if not p_id or p_id == "player":
                    continue
                first_sight = p_id not in w.people
                p = self._person(w, p_id, info)
                p.place, p.seen = place or p.place, w.clock
                if info.get("dead") is True and p.alive:
                    p.alive = False
                    if not first_sight:  # a body met for the first time died before anyone here can say when
                        died.append(p)
                elif info.get("dead") is False and not p.alive:
                    p.alive = True  # a reload brought them back: the state follows the game
            for p in died:
                witnesses = [pid(i.get("name")) for i in people if i.get("perceives") and pid(i.get("name")) != p.id
                             and not i.get("dead")]
                self._record(w, "death", {"who": p.name, "where": place, "town": self.town_of(place), "public": True},
                             witnesses)
        return w

    def event(self, key: str, kind: str, fields: Mapping[str, Any], witnesses: Iterable[str] = ()) -> Optional[Fact]:
        self._require_static()
        w = self.world(key)
        with self._lock:
            return self._record(w, kind, dict(fields), [pid(x) for x in witnesses if x])

    def _record(self, w: World, kind: str, fields: dict, witnesses: list[str]) -> Optional[Fact]:
        fields.setdefault("at", w.clock)
        if not fields.get("town") and fields.get("where"):
            fields["town"] = self.town_of(fields["where"])
        f, new = w.add_fact(kind, **fields)
        for wid in witnesses:
            if wid and wid != "player":
                self._person(w, wid)
                w.believe(wid, f.id, "saw", "", 1.0)
        if not new:
            return f
        town = f.town
        if town:
            t = w.town(town)
            if kind == "killed":
                t.safety, t.mood = max(0.0, t.safety - 12), max(0.0, t.mood - 8)
            elif kind == "death":
                t.safety, t.mood = max(0.0, t.safety - 6), max(0.0, t.mood - 6)
            elif kind == "fight":
                t.safety = max(0.0, t.safety - 4)
            elif kind == "monster":
                t.fear = min(100.0, t.fear + 18)
            elif kind == "arrest":
                t.safety = min(100.0, t.safety + 2)
        if kind in ("death", "killed"):
            victim = pid(f.who)
            for other, skind, _lead in self.seeds.get(victim, ()):
                if skind in ("spouse", "lover", "family", "sibling", "friend", "household"):
                    mourner = self._person(w, other)
                    if mourner.alive:
                        w.believe(other, f.id, "rumor" if other not in witnesses else "saw", "", 0.95)
                        w.set_mood(mourner, "grieving", 0.9, f"{display_base(f.who)} died")
        log(f"[WORLD] fact #{f.id} ({kind}): {self.render(w, f, 1.0)}; {len(witnesses)} witness(es)")
        return f

    # ---------------------------------------------------------------------------------------------- render facts
    def render(self, w: World, f: Fact, fidelity: float, viewer: str = "") -> str:
        """The fact as a person would say it, in their version: lower fidelity, vaguer and more wrong."""
        known = set()
        if viewer:
            known = {t.b if t.a == viewer else t.a for t in w.ties.values() if viewer in (t.a, t.b) and t.kind != "stranger"}
        who, whom = display_base(f.who), display_base(f.whom)
        if fidelity < 0.6:
            if who and pid(who) not in known and pid(who) != pid(w.player_name) and _h(f.id, viewer, "who") % 3 == 0:
                who = "someone"
            if whom and pid(whom) not in known and _h(f.id, viewer, "whom") % 2 == 0:
                whom = "someone"
        place = f.where if fidelity >= 0.85 else (f.town or f.where)
        at = (f" in {place}" if self.town_of(place) == place or place in self.towns else f" at {place}") \
            if place and f.kind != "public" else ""
        when = when_phrase(w.clock, f.at, vague=fidelity < 0.6)
        kind = f.kind
        if kind == "killed":
            verb = "murdered" if fidelity < 0.6 and _h(f.id, viewer, "verb") % 2 == 0 else "killed"
            core = f"{who} was {verb}" + (f" by {whom}" if whom else "") + at
        elif kind == "death":
            core = f"{who} died{at}"
        elif kind == "arrest":
            core = f"{who} was arrested{at}"
        elif kind == "fight":
            core = f"{who} got into a fight" + (f" with {whom}" if whom else "") + at
        elif kind == "theft":
            core = f"{who} stole {f.what or 'something'}" + (f" from {whom}" if whom else "") + at
        elif kind == "trade":
            core = f"{who} bought {f.what or 'something'}" + (f" from {whom}" if whom else "")
        elif kind == "monster":
            core = f"{f.what or 'a monster'} attacked{at}"
        elif kind == "arrival":
            core = f"{who} came to {f.town or f.where}"
        else:
            core = f.text or f"{who} {f.what}".strip()
            if kind in ("public", "thread") or not when:
                return core
            # Free-text reports may already end in sentence punctuation.
            return core.rstrip(" .,;:!?") + f", {when}"
        return f"{core} {when}"

    def version(self, w: World, viewer: str, fact_id: int, *, third_person: bool = False) -> tuple[str, str]:
        """(what the viewer believes, how they learned it)."""
        f = w.facts.get(fact_id)
        b = w.beliefs.get(viewer, {}).get(fact_id)
        if f is None or b is None:
            raise WorldEngineError(f"{viewer} has no belief about fact #{fact_id}")
        how, src, _at, fidelity, _told = b
        text = self.render(w, f, fidelity, viewer)
        if third_person:
            v_short = short_name(self._person(w, viewer).name) or viewer
            if how == "saw":
                how_text = f"firsthand witness by {v_short}"
            elif how == "told" and src:
                how_text = f"word from {short_name(self._person(w, src).name)}"
            else:
                how_text = "talk around town"
        else:
            if how == "saw":
                how_text = "you saw it yourself"
            elif how == "told" and src:
                how_text = f"{short_name(self._person(w, src).name)} told you"
            else:
                how_text = "you heard it around town"
        hedge = "" if how == "saw" or fidelity >= 0.6 else "people say "
        return f"{hedge}{text}", how_text

    # ---------------------------------------------------------------------------------------------- simulation
    def _sim_loop(self) -> None:
        while True:
            time.sleep(1.0)
            try:
                self.ready.wait()
                if not self.static_current():
                    continue
                with self._lock:
                    w = self._worlds.get(self.active) if self.active else None
                if w is None:
                    continue
                while True:
                    with self._lock:
                        if w.clock < 0:
                            break
                        if w.last_step < 0:
                            w.last_step = math.floor(w.clock)
                            break
                        due = math.floor(w.clock) - w.last_step
                        if due < 1:
                            break
                        hours = int(min(due, self.SIM_CHUNK_HOURS))
                        with budget(f"simulation step ({hours} h)", 5 * hours + 5):
                            for _ in range(hours):
                                w.last_step += 1
                                self._step_hour(w, w.last_step)
                    time.sleep(0)  # let a waiting request take the lock between chunks
                if time.monotonic() - self._last_autosave >= self.AUTOSAVE_SECONDS:
                    self._last_autosave = time.monotonic()
                    with self._lock:
                        if w.dirty:
                            self._snapshot(w, w.key)
            except Exception as exc:
                log_error("simulation step", exc)
                time.sleep(5.0)

    def _step_hour(self, w: World, hour_clock: float) -> None:
        hour = hour_clock % 24.0
        for t in w.towns.values():  # indicators drift back toward ordinary life
            t.safety += (60.0 - t.safety) * 0.02
            t.fear += (20.0 - t.fear) * 0.02
            t.mood += (55.0 - t.mood) * 0.02
        if w.town_now:
            self._gossip_count += self._gossip_hour(w, w.town_now, hour)
        if int(hour) % 6 == 0:
            if self._gossip_count:
                log(f"[WORLD] {w.town_now or 'town'}, day {int(hour_clock // 24)}: {self._gossip_count} piece(s) of news "
                    "changed hands in the last hours")
                self._gossip_count = 0
            for k in [k for k, v in w.scenes.items() if w.clock - float(v.get("at", 0)) > 48]:
                del w.scenes[k]
            self._spread_news(w)
            towns = [w.town_now] if w.town_now else []
            others = sorted(t for t in self.settlements if t != w.town_now)
            if others:
                start = self._story_rotation % len(others)
                towns += (others[start:] + others[:start])[:4]
                self._story_rotation += 4
            for town in towns:
                self._storyteller(w, town)
            pruned = w.prune_facts()
            if pruned:
                log(f"[WORLD] {pruned} old minor facts forgotten (the world keeps 1500)")

    def _sync_from_town(self, w: World, p_id: str, town: str) -> None:
        if not town:
            return
        p = self._person(w, p_id)
        pool = w.towns.get(town)
        if pool is None:
            p.synced = w.clock
            return
        for key, (fidelity, arrived) in pool.news.items():
            if arrived <= p.synced:
                continue
            fid = int(key)
            f = w.facts.get(fid)
            if f is None or w.knows(p_id, fid):
                continue
            if f.weight >= 0.6 or _h(p_id, fid) % 2 == 0:
                w.believe(p_id, fid, "rumor", "", float(fidelity) * 0.9)
        p.synced = w.clock

    def _gossip_hour(self, w: World, town: str, hour: float) -> int:
        spots: dict[str, list[str]] = {}
        for p_id in self._residents(w, town):
            p = w.people.get(p_id)
            if p is not None and (not p.alive or p.kind != "person"):
                continue
            spot = self._spot(p_id, hour)
            if spot != "sleep":
                spots.setdefault(spot, []).append(p_id)
        changed = 0
        for spot, members in spots.items():
            if len(members) < 2:
                continue
            for _ in range(min(2, len(members) // 2)):
                a, b = w.rng.sample(members, 2)
                self._sync_from_town(w, a, town)
                self._sync_from_town(w, b, town)
                teller, listener, fid = self._best_news(w, a, b)
                if not fid:
                    continue
                t = self._tie(w, teller, listener)
                chance = 0.35 + (0.25 if t.affinity > 20 else 0.0) + (0.2 if spot == "inn" and 18 <= hour < 23 else 0.0)
                if w.rng.random() < chance:
                    fidelity = w.beliefs[teller][fid][3] * 0.88
                    if w.believe(listener, fid, "told", teller, fidelity):
                        w.beliefs[teller][fid][4] += 1
                        changed += 1
        if changed:
            pool = w.town(town).news
            for p_id in self._residents(w, town):
                for fid, b in (w.beliefs.get(p_id) or {}).items():
                    if str(fid) not in pool and sum(1 for x in self._residents(w, town)[:60]
                                                    if fid in (w.beliefs.get(x) or {})) >= 2:
                        pool[str(fid)] = [b[3] * 0.95, w.clock]
        return changed

    def _best_news(self, w: World, a: str, b: str) -> tuple[str, str, int]:
        best = ("", "", 0, 0.0)
        for teller, listener in ((a, b), (b, a)):
            for fid, bel in (w.beliefs.get(teller) or {}).items():
                f = w.facts.get(fid)
                if f is None or w.knows(listener, fid) or pid(f.who) == listener or pid(f.whom) == listener:
                    continue
                score = f.weight * _fresh(w.clock, f.at) * bel[3]
                if score > best[3]:
                    best = (teller, listener, fid, score)
        return best[0], best[1], best[2]

    def _spread_news(self, w: World) -> None:
        if not self.towns:
            return
        for t in list(w.towns.values()):
            for key, (fidelity, arrived) in list(t.news.items()):
                if key in w.spread:
                    continue
                f = w.facts.get(int(key))
                if f is None or f.weight < 0.5:
                    continue
                delay = 12.0 + 36.0 * (1.0 - f.weight)
                if w.clock - arrived < delay:
                    continue
                for other in self.towns:
                    if other != t.name:
                        pool = w.town(other).news
                        if key not in pool:
                            pool[key] = [float(fidelity) * 0.8, w.clock]
                w.spread[key] = w.clock
                log(f"[WORLD] news reached the other towns: {self.render(w, f, float(fidelity) * 0.8)}")

    # ---------------------------------------------------------------------------------------------- storyteller
    def _storyteller(self, w: World, town: str) -> None:
        if town not in self.settlements:
            return
        stages_open = [th for th in w.threads.values() if th.town == town and th.status == "open"]
        for th in stages_open:
            if w.clock < th.next_at:
                continue
            if th.beats < 1 and w.clock - th.started < 96:
                continue  # nobody has played it out yet: give it time
            stages, _outcomes = THREADS[th.kind]
            th.stage += 1
            th.beats = 0
            th.next_at = w.clock + 24.0 * (1.5 + w.rng.random() * 1.5)
            if th.stage >= len(stages):
                self._resolve(w, th)
            else:
                if town == w.town_now:
                    log(f"[WORLD] story #{th.id} ({th.kind}, {town}): now '{stages[th.stage]}' "
                        f"({', '.join(display_base(self._person(w, c).name) for c in th.cast)})")
            w.dirty = True
        if sum(1 for th in w.threads.values() if th.town == town and th.status == "open") >= 3:
            return
        seed = self._seed_thread(w, town)
        if seed is None:
            return
        kind, cast, about, note = seed
        th = Thread(id=w.next_thread, kind=kind, cast=cast, town=town, started=w.clock,
                    next_at=w.clock + 24.0 * (1.0 + w.rng.random()), about=about, note=note,
                    tension=50.0 if kind in ("feud", "rivalry") else 30.0)
        w.next_thread += 1
        w.threads[th.id] = th
        w.story_used[f"{kind}:{'|'.join(sorted(cast))}"] = w.clock
        names = [display_base(self._person(w, c).name) for c in cast]
        mood = {"feud": ("irritated", 0.4), "courtship": ("flustered", 0.3), "worry": ("uneasy", 0.5),
                "grief": ("grieving", 0.9), "rivalry": ("competitive", 0.3), "friendship": ("in good spirits", 0.3)}[kind]
        for c in cast:
            w.set_mood(self._person(w, c), mood[0], mood[1], self.thread_about(w, th, c, third_person=True))
        if town == w.town_now:
            log(f"[WORLD] story #{th.id} starts in {town}: {kind} ({', '.join(names)}) — {note}")
        w.chron(f"{town}: {self.thread_line(w, th)}")

    def _seed_thread(self, w: World, town: str) -> Optional[tuple[str, list[str], int, str]]:
        residents = [r for r in self._residents(w, town) if (w.people.get(r) is None or w.people[r].alive)
                     and self._civil(r)]
        if len(residents) < 2:
            return None
        rset = set(residents)
        open_kinds = {th.kind for th in w.threads.values() if th.town == town and th.status == "open"}
        busy = {c for th in w.threads.values() if th.status == "open" for c in th.cast}

        def fresh_pair(kind: str, cast: Sequence[str]) -> bool:
            used = w.story_used.get(f"{kind}:{'|'.join(sorted(cast))}")
            return used is None or w.clock - used > 24 * 7

        # grief: a death with mourners living here
        if "grief" not in open_kinds:
            for fid in reversed(w.town(town).recent + [f.id for f in list(w.facts.values())[-30:]]):
                f = w.facts.get(fid)
                if f is None or f.kind not in ("death", "killed") or w.clock - f.at > 72:
                    continue
                victim = pid(f.who)
                for other, skind, _lead in self.seeds.get(victim, ()):
                    if other in rset and other not in busy and skind in ("spouse", "lover", "family", "sibling", "friend") \
                            and fresh_pair("grief", [other]):
                        return "grief", [other], f.id, f"{display_base(f.who)} died; {skind} tie in the game data"
        t = w.town(town)
        if "worry" not in open_kinds and (t.safety < 40 or t.fear > 60) and t.recent:
            pair = [r for r in residents if r not in busy and (w.people.get(r) is None or not w.people[r].child)]
            w.rng.shuffle(pair)
            if len(pair) >= 2 and fresh_pair("worry", pair[:2]):
                return "worry", pair[:2], t.recent[-1], f"{town} safety {t.safety:.0f}, fear {t.fear:.0f}"
        candidates: list[tuple[float, str, list[str], str]] = []
        for a in residents:
            if a in busy:
                continue
            for b, skind, lead in self.seeds.get(a, ()):
                if b not in rset or b in busy or a >= b:
                    continue
                kind = {"enemy": "feud", "rival": "feud", "suitor": "courtship", "lover": "courtship",
                        "friend": "friendship"}.get(skind)
                if kind and kind not in open_kinds and fresh_pair(kind, [a, b]):
                    cast = [lead, b if lead == a else a] if lead in (a, b) else [a, b]
                    candidates.append((1.0 + w.rng.random(), kind, cast, f"{skind} tie in the game data"))
        for k, tie in list(w.ties.items()):
            if tie.a in rset and tie.b in rset and tie.a not in busy and tie.b not in busy:
                if tie.tension >= 50 and "feud" not in open_kinds and fresh_pair("feud", [tie.a, tie.b]):
                    candidates.append((1.2 + w.rng.random(), "feud", [tie.a, tie.b], f"tension {tie.tension:.0f} between them"))
        if "rivalry" not in open_kinds:
            by_role: dict[str, list[str]] = {}
            for r in residents:
                info = self.roster.get(r) or {}
                role = str(info.get("role") or "").lower()
                if role and not info.get("child") and r not in busy and any(t in role for t in TRADES):
                    by_role.setdefault(role, []).append(r)
            for role, members in by_role.items():
                if len(members) >= 2:
                    a, b = sorted(members)[:2]
                    if self._tie(w, a, b).kind not in ("spouse", "family", "sibling", "lover") and fresh_pair("rivalry", [a, b]):
                        candidates.append((0.8 + w.rng.random(), "rivalry", [a, b], f"both work as {role}"))
        if not candidates:
            return None
        candidates.sort(key=lambda c: -c[0])
        _s, kind, cast, note = candidates[0]
        return kind, cast, 0, note

    def _to_listener(self, w: World, text: str, listener: str) -> str:
        """text with the listener's name turned into second person ("Adrianne's temper" -> "your temper")."""
        person = self._person(w, listener)
        for n in sorted({display_base(person.name), short_name(person.name)} - {""}, key=len, reverse=True):
            text = re.sub(rf"\b{re.escape(n)}'s\b", "your", text)
            text = re.sub(rf"\b{re.escape(n)}\b", "you", text)
        return text

    def thread_about(self, w: World, th: Thread, viewer: str, *, third_person: bool = False) -> str:
        base = self._thread_about_base(w, th, viewer, third_person=third_person)
        f = w.facts.get(th.about) if th.about else None
        if f is not None and f.kind == "story" and f.text and f.text not in base:
            return f"{base}: {f.text.rstrip('.')}"  # a storyline the AI DM started: what started it
        return base

    def _thread_about_base(self, w: World, th: Thread, viewer: str, *, third_person: bool = False) -> str:
        others = [display_base(self._person(w, c).name) for c in th.cast if c != viewer]
        other = short_name(others[0]) if others else ""
        if th.kind == "feud":
            return f"the bad blood with {other}" if other else "an old quarrel"
        if th.kind == "courtship":
            if third_person:
                spos = self._possessive(w, viewer)
                return f"{spos} feelings for {other}" if other else "someone admired from afar"
            return f"your feelings for {other}" if other else "someone you're sweet on"
        if th.kind == "grief":
            f = w.facts.get(th.about)
            return f"{display_base(f.who)}'s death" if f else "a death"
        if th.kind == "worry":
            f = w.facts.get(th.about)
            return self.render(w, f, 0.9, viewer) if f else f"how unsafe {th.town} feels"
        if th.kind == "rivalry":
            if third_person:
                spos = self._possessive(w, viewer)
                v_short = short_name(self._person(w, viewer).name) or viewer
                return f"who does the better work between {v_short} and {other}" if other else f"{spos} trade"
            return f"who does the better work, you or {other}" if other else "your trade"
        if third_person:
            spos = self._possessive(w, viewer)
            return f"{spos} friendship with {other}" if other else "a friend"
        return f"your friendship with {other}" if other else "a friend"

    def thread_line(self, w: World, th: Thread) -> str:
        names = [display_base(self._person(w, c).name) for c in th.cast]
        a = names[0] if names else "someone"
        b = names[1] if len(names) > 1 else ""
        if th.status == "resolved":
            f = w.facts.get(th.about)
            dead = display_base(f.who) if f else "the dead"
            return {
                ("feud", "made up"): f"{a} and {b} made peace after their quarrel",
                ("feud", "estranged"): f"{a} and {b} are no longer speaking",
                ("courtship", "together"): f"{a} and {b} are courting now",
                ("courtship", "turned down"): f"{b} turned {a} down",
                ("grief", "at peace"): f"{a} has begun to make peace with {dead}'s death",
                ("worry", "relieved"): f"{th.town} has calmed down again",
                ("worry", "still frightened"): f"{th.town} is still frightened",
                ("rivalry", "grudging respect"): f"{a} and {b} have come to respect each other's work",
                ("rivalry", "bad blood"): f"there's bad blood between {a} and {b} over their trade",
                ("friendship", "closer"): f"{a} and {b} have grown closer",
            }.get((th.kind, th.outcome), f"{a} and {b}: {th.outcome}")
        return {
            "feud": f"{a} and {b} have been at odds", "courtship": f"{a} is sweet on {b}",
            "grief": f"{a} is grieving", "worry": f"people in {th.town} are on edge",
            "rivalry": f"{a} and {b} compete over their trade", "friendship": f"{a} and {b} are close friends",
        }[th.kind]

    def _resolve(self, w: World, th: Thread) -> None:
        tie = self._tie(w, th.cast[0], th.cast[1]) if len(th.cast) > 1 else None
        if th.kind == "feud":
            th.outcome = "made up" if tie and tie.affinity >= -10 else "estranged"
        elif th.kind == "courtship":
            th.outcome = "together" if tie and tie.affinity >= 30 else "turned down"
        elif th.kind == "worry":
            th.outcome = "relieved" if w.town(th.town).safety >= 50 and w.town(th.town).fear <= 50 else "still frightened"
        elif th.kind == "rivalry":
            th.outcome = "grudging respect" if tie and tie.tension < 40 else "bad blood"
        else:
            th.outcome = THREADS[th.kind][1][0]
        th.status = "resolved"
        if tie is not None:
            if th.outcome in ("made up", "together", "grudging respect", "closer"):
                tie.affinity, tie.tension = min(100.0, tie.affinity + 20), max(0.0, tie.tension - 25)
                if th.outcome == "together" and tie.kind in ("suitor", "acquaintance", "stranger", "friend"):
                    tie.kind, tie.lead = "lover", ""
            else:
                tie.affinity, tie.tension = max(-100.0, tie.affinity - 25), min(100.0, tie.tension + 20)
        line = self.thread_line(w, th)
        f, _new = w.add_fact("thread", text=line, town=th.town, public=True, weight=0.55)
        for c in th.cast:
            w.believe(c, f.id, "saw", "", 1.0)
        w.chron(f"{th.town}: {line}")
        if th.town == w.town_now:
            log(f"[WORLD] story #{th.id} ends in {th.town}: {line}")

    # ---------------------------------------------------------------------------------------------- planning
    def _register_cast(self, w: World, cast: Sequence[Mapping[str, Any]], player: Optional[Mapping[str, Any]]
                       ) -> tuple[dict[str, str], dict[str, Mapping[str, Any]], list[str]]:
        """(display names, game infos, ids) of a scene's cast, each known to the world. Called with the lock held."""
        names: dict[str, str] = {}
        infos: dict[str, Mapping[str, Any]] = {}
        ids: list[str] = []
        for info in cast:
            p_id = pid(info.get("name"))
            if not p_id or p_id in names:
                continue
            self._person(w, p_id, info)
            names[p_id] = str(info.get("name"))
            infos[p_id] = info
            ids.append(p_id)
        if not ids:
            raise WorldEngineError("scene has no speakers")
        if player:
            if player.get("name"):
                w.player_name = str(player["name"])
            if player.get("sex"):
                w.player_sex = str(player["sex"])
        return names, infos, ids

    def scene_options(self, key: str, cast: Sequence[Mapping[str, Any]], *, place: str, presence: str,
                      player_text: str = "", is_continue: bool = False,
                      quotes: Sequence[tuple[str, str, str]] = (), player: Optional[Mapping[str, Any]] = None,
                      limit: int = 6) -> list[dict]:
        """What this group could talk about, from the world's state, for the AI DM to choose from: the DM directs, the
        world supplies the truth. Each option: {"topic": Topic dump, "kind", "premise", "note"}. When two of the cast
        are townsfolk, the last option is a new small, personal storyline the DM may start between them."""
        self._require_static()
        w = self.world(key)
        with self._lock, budget("scene options", 15):
            names, _infos, ids = self._register_cast(w, cast, player)
            town = self.town_of(place) or w.town_now
            for p_id in ids:
                self._sync_from_town(w, p_id, town)
            if player_text:
                t = Topic("player_joined", f"player:{_h(player_text) % 100000}", 1.0, ids[0], ids[1] if len(ids) > 1 else "")
                return [self._option(w, t, names, town, place, player_text)]
            if len(ids) == 1:
                p = self._person(w, ids[0])
                out = []
                for score, kind, data in self._bark_candidates(w, p, presence)[:limit]:
                    t_key, instruction = self._bark_text(w, p, kind, data)
                    t = Topic("solo", t_key, score, ids[0], data={"instruction": instruction})
                    out.append({"topic": t.dump(), "kind": "solo", "note": "",
                                "premise": f"{short_name(names[ids[0]])} {instruction.rstrip('.')}."})
                return out
            out: list[dict] = []
            cast_key = "|".join(sorted(ids))
            prev = w.scenes.get(cast_key) if is_continue else None
            if prev:
                d = prev.get("topic") or {}
                seq = self._sequence_name(d.get("kind", ""), w.threads.get(int(d.get("thread") or 0)))
                if d and prev.get("pos", 0) < len(SEQUENCES.get(seq, ())) - 1 and w.clock - float(prev.get("at", 0)) < 2:
                    t = Topic(d["kind"], d["key"], d["score"], d["a"], d.get("b", ""), int(d.get("fact") or 0),
                              int(d.get("thread") or 0), {**dict(d.get("data") or {}), "continue": True})
                    opt = self._option(w, t, names, town, place, "")
                    opt["premise"] = "Carry on with what they were just talking about: " + opt["premise"]
                    out.append(opt)
            seen = {o["topic"]["key"] for o in out}
            per_kind: dict[str, int] = {}
            for t in self._topic_candidates(w, ids, town, presence, quotes):
                if len(out) >= limit:
                    break
                if t.key in seen or per_kind.get(t.kind, 0) >= 2:
                    continue
                seen.add(t.key)
                per_kind[t.kind] = per_kind.get(t.kind, 0) + 1
                out.append(self._option(w, t, names, town, place, ""))
            persons = [i for i in ids if self._person(w, i).kind == "person" and self._civil(i)
                       and not self._person(w, i).child]
            if len(persons) >= 2 and not self._open_story_among(w, persons):
                who = " and ".join(short_name(names[i]) for i in persons[:2]) if len(persons) == 2 else "two of them"
                # A rivalry thread compares work: only two people of the same trade who are not spouses,
                # family or lovers (a preacher and a beggar, or a married smith couple, got "work rivalries").
                rivals = []
                for index, a in enumerate(persons):
                    role = self._person(w, a).role.strip().lower()
                    if not any(t in role for t in TRADES):
                        continue
                    for b in persons[index + 1:]:
                        if (self._person(w, b).role.strip().lower() == role
                                and self._tie(w, a, b).kind not in ("spouse", "family", "sibling", "lover")):
                            rivals.append((names[a], names[b], role))
                note = "Work rivalry allowed only for " + "; ".join(
                    f"{a} and {b} ({role})" for a, b, role in rivals) if rivals else ""
                out.append({"topic": {"kind": "new_story"}, "kind": "new_story", "note": note,
                            "rivals": rivals,
                            "premise": f"NEW STORY: start a small, personal storyline between {who} "
                                       "(a grudge, a debt, a romance, a friendship or a worry)."})
        return out

    @staticmethod
    def _open_story_among(w: World, ids: Sequence[str]) -> Optional[Thread]:
        """An open storyline between any two of these people. While one is open the DM builds it to its payoff instead
        of starting another (sim 2026-12-14: one pair got a new rivalry in each of 3 scenes in a row)."""
        for th in w.threads.values():
            if th.status == "open" and sum(1 for c in th.cast if c in ids) >= 2:
                return th
        return None

    def _option(self, w: World, t: Topic, names: dict[str, str], town: str, place: str, player_text: str) -> dict:
        """One choice for the DM: the topic, its premise in the world's words, and pacing notes."""
        premise = " ".join(self._premise(w, t, names, town, place, player_text))
        if not premise:
            premise = {"creature": "The creatures here react to each other the way their kind would."}.get(
                t.kind, f"{t.kind} talk")
        note = ""
        th = w.threads.get(t.thread) if t.thread else None
        if th is not None:
            stages, _outcomes = THREADS[th.kind]
            note = (f"storyline #{th.id}: {th.kind}, now '{stages[min(th.stage, len(stages) - 1)]}', tension "
                    f"{th.tension:.0f}, played {th.heard} time(s)")
        elif t.fact and t.fact in w.facts:
            note = f"news from {when_phrase(w.clock, w.facts[t.fact].at)}"
        tie = self._tie(w, t.a, t.b) if t.b and t.b != t.a and t.b != "player" else None
        if tie is not None and tie.recent:
            note = (note + "; " if note else "") + "they last talked about " + ", ".join(
                f"{k} ({when_phrase(w.clock, at)})" for k, _key, at in tie.recent[-2:])
        return {"topic": t.dump(), "kind": t.kind, "premise": premise, "note": note}

    def _chosen_topic(self, w: World, choice: Mapping[str, Any], story: Optional[Mapping[str, Any]],
                      ids: list[str], town: str, cast_key: str) -> tuple[Topic, int]:
        """The topic the AI DM chose from scene_options (or the storyline it started), and where its lines start."""
        kind = str(choice.get("kind") or "")
        if kind == "new_story":
            if not story:
                raise WorldEngineError("the AI DM chose a new storyline but did not say what it is")
            th = self._start_story(w, ids, town, story)
            return Topic(f"thread:{th.kind}", f"thread:{th.id}", 1.0, th.cast[0], th.cast[1], thread=th.id,
                         fact=th.about), 0
        t = Topic(kind, str(choice.get("key") or ""), float(choice.get("score") or 0.0), str(choice.get("a") or ""),
                  str(choice.get("b") or ""), int(choice.get("fact") or 0), int(choice.get("thread") or 0),
                  dict(choice.get("data") or {}))
        if t.a not in ids or (t.b and t.b not in ids):
            raise WorldEngineError(f"the AI DM's choice {t.key} names someone who is not in this scene")
        if kind != "solo" and self._sequence_name(kind, w.threads.get(t.thread)) not in SEQUENCES:
            raise WorldEngineError(f"the AI DM chose a kind of talk the world does not know: {kind!r}")
        start = 0
        if t.data.pop("continue", False) and cast_key in w.scenes:
            start = int(w.scenes[cast_key].get("pos", 0))
        if kind == "solo":
            p = self._person(w, t.a)
            p.topics = (p.topics + [t.key])[-12:]
        return t, start

    def _start_story(self, w: World, ids: list[str], town: str, story: Mapping[str, Any]) -> Thread:
        """A small, personal storyline the AI DM starts between two of the cast (user decision 2026-12-14: grudges,
        debts, rivalries, romances, friendships, worries; never deaths, attacks, thefts or quest outcomes). From here
        the storyteller carries it like any other: stages over the days, then an outcome from how they treat each other."""
        kind = STORY_KINDS.get(str(story.get("kind") or "").strip().lower())
        if not kind:
            raise WorldEngineError(f"the AI DM may not start a {story.get('kind')!r} storyline")
        seed = short_line(str(story.get("seed") or "").strip(), 600)
        if not seed:
            raise WorldEngineError("the AI DM started a storyline without saying what started it")
        between = [pid(n) for n in (story.get("between") or [])]
        if len(between) != 2 or between[0] == between[1] or any(b not in ids for b in between):
            raise WorldEngineError(f"the AI DM's storyline must be between two people in this scene, not {story.get('between')!r}")
        a, b = between
        if not all(self._civil(x) and self._person(w, x).kind == "person" for x in (a, b)):
            raise WorldEngineError("the AI DM may start storylines only between townsfolk")
        open_th = self._open_story_among(w, [a, b])
        if open_th is not None:
            raise WorldEngineError(f"the AI DM tried to start a second storyline between two people who already have "
                                   f"storyline #{open_th.id} open")
        f, _new = w.add_fact("story", who=self._person(w, a).name, whom=self._person(w, b).name, town=town, text=seed,
                             weight=0.45)
        for c in (a, b):
            w.believe(c, f.id, "saw", "", 1.0)
        th = Thread(id=w.next_thread, kind=kind, cast=[a, b], town=town, started=w.clock,
                    next_at=w.clock + 24.0 * (1.0 + w.rng.random()), about=f.id, note=f"the AI DM: {seed}",
                    tension=50.0 if kind in ("feud", "rivalry") else 30.0)
        w.next_thread += 1
        w.threads[th.id] = th
        w.story_used[f"{kind}:{'|'.join(sorted([a, b]))}"] = w.clock
        mood = {"feud": ("irritated", 0.4), "courtship": ("flustered", 0.3), "worry": ("uneasy", 0.5),
                "rivalry": ("competitive", 0.3), "friendship": ("in good spirits", 0.3)}[kind]
        for c in (a, b):
            w.set_mood(self._person(w, c), mood[0], mood[1], self.thread_about(w, th, c, third_person=True))
        log(f"[WORLD] story #{th.id} starts in {town or 'the area'}: {kind} "
            f"({display_base(self._person(w, a).name)}, {display_base(self._person(w, b).name)}) — the AI DM: {seed}")
        w.chron(f"{town}: {self.thread_line(w, th)}")
        w.dirty = True
        return th

    def plan_scene(self, key: str, cast: Sequence[Mapping[str, Any]], *, place: str, presence: str,
                   n_lines: int, player_text: str = "", is_continue: bool = False,
                   quotes: Sequence[tuple[str, str, str]] = (), player: Optional[Mapping[str, Any]] = None,
                   choice: Optional[Mapping[str, Any]] = None, direction: Sequence[str] = (),
                   story: Optional[Mapping[str, Any]] = None) -> ScenePlan:
        """Decide a scene. cast: dicts with name (as the game shows it), race, sex, role, kind, child, and whatever
        the adapter needs to find their voice. presence: face | near | hidden (from the game's presence rule).
        quotes: (hearer name, speaker name, words) things the cast really heard (verbatim memory).
        choice / direction / story: the AI DM's call (an option's topic from scene_options, its stakes, wants and beat,
        and the storyline it starts when it chose a new one); without a choice the world picks."""
        if n_lines < 1:
            raise WorldEngineError(f"scene asked for {n_lines} lines")
        self._require_static()
        w = self.world(key)
        with self._lock, budget("plan scene", 10):
            names, infos, ids = self._register_cast(w, cast, player)
            town = self.town_of(place) or w.town_now
            for p_id in ids:
                self._sync_from_town(w, p_id, town)
            cast_key = "|".join(sorted(ids))
            start_pos = 0
            topic: Optional[Topic] = None
            if choice is not None:
                topic, start_pos = self._chosen_topic(w, choice, story, ids, town, cast_key)
            elif player_text:
                topic = Topic("player_joined", f"player:{_h(player_text) % 100000}", 1.0, ids[0], ids[1] if len(ids) > 1 else "")
            elif is_continue and cast_key in w.scenes:
                prev = w.scenes[cast_key]
                d = prev.get("topic") or {}
                seq = self._sequence_name(d.get("kind", ""), w.threads.get(int(d.get("thread") or 0)))
                if d and prev.get("pos", 0) < len(SEQUENCES.get(seq, ())) - 1 and w.clock - float(prev.get("at", 0)) < 2:
                    topic = Topic(d["kind"], d["key"], d["score"], d["a"], d.get("b", ""), int(d.get("fact") or 0),
                                  int(d.get("thread") or 0), dict(d.get("data") or {}))
                    start_pos = int(prev.get("pos", 0))
            if topic is None and len(ids) == 1:
                score, t_key, instruction = self._bark_choice(w, self._person(w, ids[0]), presence)
                topic = Topic("solo", t_key, score, ids[0], data={"instruction": instruction})
            if topic is None:
                topic = self._choose_topic(w, ids, town, presence, quotes)
            # An NPC scene stays between the NPCs. Facing the player used to insert a first line
            # addressed to them (22:20:01 Batul:greet_player, then SayTo player).
            # Anchors alternate the speaker. A join or a leave is itself an anchor, so the same
            # person may speak again after the cast changes and must not speak twice when it does not.
            cast_now = "|".join(sorted(ids))
            anchor = "" if (w.anchor_cast and w.anchor_cast != cast_now) else w.anchor_speaker
            moves = self._moves(w, topic, ids, names, n_lines, start_pos, town, player_text, place, anchor)
            if moves:
                w.anchor_speaker = moves[-1].speaker
                w.anchor_cast = cast_now
            system = self._system_prompt(w, ids, names, place, town, presence_text(presence, w.player_name))
            premise = self._premise(w, topic, names, town, place, player_text)
            if topic.kind == "thread:worry":
                premise.append("Work out a small practical problem together. Keep any proposed solution in the future. "
                               "Nobody has already arranged help or settled the matter unless the facts say so.")
            else:
                premise.extend(d for d in direction if d)
            if premise:
                system += ("\n## What this talk is about (private direction from the DM: shape every line with it, "
                           "never say it aloud)\n" + "\n".join(premise))
            roles = {i: r for i in ids for r in [str(self._person(w, i).role or "").strip()]
                     if r and r.lower() not in ("citizen", "child")}
            w.scenes[cast_key] = {"topic": topic.dump(), "pos": start_pos + len(moves), "at": w.clock}
            if town:
                w.last_town_kind[town] = topic.kind
            w.dirty = True
            speakers = list(dict.fromkeys(m.speaker for m in moves))
        log(f"[WORLD] scene in {place or town or 'the area'}: {topic.kind} ({topic.key}) — "
            + " | ".join(f"{short_name(names.get(m.speaker, m.speaker))}:{m.act}" for m in moves))
        if premise:
            log(f"[WORLD] premise: {' '.join(premise)}")
        voices, avoid = {}, {}
        for s in speakers:
            try:
                voices[s] = list(self.adapter.voice(infos[s]) or [])
                avoid[s] = list(self.adapter.avoid(infos[s]) or [])
            except Exception as exc:
                log_error(f"voice samples for {names[s]}", exc)
                raise WorldEngineError(f"voice samples for {names[s]} failed: {exc}") from exc
        return ScenePlan(self, key, topic, moves, names, system, voices, avoid, cast_key, start_pos, roles)

    def _choose_topic(self, w: World, ids: list[str], town: str, presence: str,
                      quotes: Sequence[tuple[str, str, str]]) -> Topic:
        return self._topic_candidates(w, ids, town, presence, quotes)[0]

    def _topic_candidates(self, w: World, ids: list[str], town: str, presence: str,
                          quotes: Sequence[tuple[str, str, str]]) -> list[Topic]:
        """Everything this group could talk about, best first (the world's own pick is the first)."""
        cands: list[Topic] = []
        now = w.clock
        cast = set(ids)
        people = {i: self._person(w, i) for i in ids}
        player_id = pid(w.player_name) if w.player_name else "player"
        player_ok = presence == "hidden"
        if any(p.kind == "creature" for p in people.values()):
            a = next(i for i in ids if people[i].kind == "creature")
            b = next((i for i in ids if i != a), "")
            return [Topic("creature", f"creature:{a}", 2.0, a, b)]
        # A storyline rests for THREAD_REST_HOURS after a scene used it: one open story ("Boldon needs Hirtel's
        # favour") was offered to every group with Boldon in it and won every time (Oblivion 2026-12-15, 9 scenes).
        rested_at: dict[int, float] = {}
        for sc in w.scenes.values():
            d = sc.get("topic") or {}
            tid = int(d.get("thread") or 0)
            if tid:
                rested_at[tid] = max(rested_at.get(tid, -1e9), float(sc.get("at", -1e9)))
        for th in w.threads.values():
            if th.status != "open":
                continue
            if w.clock - rested_at.get(th.id, -1e9) < THREAD_REST_HOURS:
                continue
            inside = [c for c in th.cast if c in cast]
            if not inside:
                continue
            if len(inside) >= 2 or (len(th.cast) == 1 and len(ids) >= 2):
                a = inside[0]
                b = inside[1] if len(inside) >= 2 else next(i for i in ids if i != a)
                cands.append(Topic(f"thread:{th.kind}", f"thread:{th.id}", 1.0 + th.tension / 100 + 0.2 * th.stage, a, b,
                                   thread=th.id, fact=th.about))
            elif len(ids) >= 2:
                a = inside[0]
                b = next(i for i in ids if i != a)
                cands.append(Topic("thread_about", f"thread:{th.id}", 0.65 + th.tension / 200, a, b, thread=th.id,
                                   fact=th.about))
        for s in ids:
            for fid, bel in (w.beliefs.get(s) or {}).items():
                f = w.facts.get(fid)
                if f is None:
                    continue
                about_player = player_id and (pid(f.who) == player_id or pid(f.whom) == player_id)
                if about_player and not player_ok:
                    continue
                if pid(f.who) in cast or pid(f.whom) in cast:
                    continue
                base = f.weight * _fresh(now, f.at) * (0.6 + 0.4 * bel[3])
                for l in ids:
                    if l == s:
                        continue
                    close = any(o in (pid(f.who), pid(f.whom)) and k in ("spouse", "lover", "family", "sibling", "friend")
                                for o, k, _ld in self.seeds.get(l, ()))
                    if about_player and not w.knows(l, fid):
                        cands.append(Topic("player_gossip", f"fact:{fid}", base * 1.1, s, l, fact=fid))
                    elif not w.knows(l, fid):
                        cands.append(Topic("tell", f"fact:{fid}", base * (1.3 if close else 1.0), s, l, fact=fid,
                                           data={"close": close}))
                    else:
                        dispute = abs(w.beliefs[l][fid][3] - bel[3]) >= 0.25
                        cands.append(Topic("discuss", f"fact:{fid}", base * (1.0 if dispute else 0.8), s, l, fact=fid,
                                           data={"dispute": dispute}))
        for hearer_name, speaker_name, words in quotes:
            h_id, s_id = pid(hearer_name), pid(speaker_name)
            if h_id not in cast or s_id in cast or not words:
                continue
            if s_id in (player_id, "player") and not player_ok:
                continue
            l = next((i for i in ids if i != h_id), "")
            if l:
                cands.append(Topic("quote", f"quote:{_h(words) % 1000000}", 0.45, h_id, l,
                                   data={"who": display_base(speaker_name), "quote": words[:160]}))
        persons = [i for i in ids if people[i].kind == "person"]
        if len(persons) >= 2:
            for a in persons:
                b = next(i for i in persons if i != a)
                cands.append(Topic("day", f"day:{a}", 0.30 + (0.05 if part_of_day(now) == "evening" else 0.0), a, b))
                mood, inten, cause = w.mood_now(people[a])
                if mood and inten >= 0.35:
                    cands.append(Topic("mood", f"mood:{a}:{mood}", 0.4 + 0.4 * inten, a, b, data={"cause": cause}))
                for other, skind, _ld in self.seeds.get(a, ()):
                    if skind in ("spouse", "lover", "family", "sibling") and other not in cast:
                        rel = self._person(w, other)
                        if rel.alive:
                            cands.append(Topic("family", f"family:{a}:{other}", 0.33, b, a, data={"relative": other}))
                        break
            if town:
                t = w.town(town)
                if t.safety < 45 or t.fear > 55:
                    dev = max(45 - t.safety, t.fear - 55)
                    cands.append(Topic("town", f"town:{town}:{int(now // 24)}", 0.45 + dev / 100, persons[0], persons[1],
                                       fact=t.recent[-1] if t.recent else 0))
            cands.append(Topic("weather", f"weather:{int(now // 24)}:{part_of_day(now)}", 0.18, persons[0], persons[1]))
        if not cands:
            a = ids[0]
            b = ids[1] if len(ids) > 1 else ""
            return [Topic("weather", f"weather:{int(now // 24)}:{part_of_day(now)}", 0.1, a, b)]
        recent = set()
        for i in ids:
            recent.update(people[i].topics[-12:])
        last_kind = w.last_town_kind.get(town, "")
        for c in cands:
            if c.key in recent:
                c.score *= 0.15
            if c.kind == last_kind:
                c.score *= 0.75
            c.score *= 0.85 + 0.3 * w.rng.random()
        cands.sort(key=lambda c: -c.score)
        return cands

    def _sequence_name(self, kind: str, th: Optional[Thread]) -> str:
        if kind.startswith("thread:") and th is not None:
            return f"thread:{th.kind}"
        return kind

    def _moves(self, w: World, topic: Topic, ids: list[str], names: dict[str, str], n: int, start: int, town: str,
               player_text: str, place: str = "", anchor: str = "") -> list[Move]:
        th = w.threads.get(topic.thread) if topic.thread else None
        if topic.kind == "solo":
            return [Move(speaker=topic.a, listener="", act="solo" if i == 0 else "solo_more",
                         text=topic.data["instruction"] if i == 0 else "follows up with one more thought building on the previous remark")
                    for i in range(n)]
        seq = list(SEQUENCES[self._sequence_name(topic.kind, th)])
        order = [topic.a] + ([topic.b] if topic.b and topic.b != topic.a else []) + [i for i in ids if i not in (topic.a, topic.b)]
        if len(order) == 1:
            order.append(order[0])  # a lone speaker (a creature, or a cast of one): every line is theirs
        acts = []
        for pos in range(start, start + n):
            act = seq[pos] if pos < len(seq) else ("opinion" if pos % 2 else "react")
            acts.append(act)
        if n >= 5 and acts[-1] != "close" and start + n >= len(seq):
            acts[-1] = "close"
        elif n < 5 and acts and acts[-1] == "close":
            acts[-1] = "opinion"
        moves: list[Move] = []
        prev_speaker = anchor if anchor in ids else ""
        third = order[2] if len(order) >= 3 else ""
        for i, act0 in enumerate(acts):
            pos = start + i
            speaker = order[pos % 2] if not third or pos != 2 else third
            if len(order) > 2 and topic.kind == "thread:worry":
                speaker = (order[:2] + order[2:] + order[:2])[pos % (len(order) + 2)]
                if 2 <= pos < len(order):
                    act0 = "opinion" if pos == 2 else "press"
            elif len(order) > 3 and 2 <= pos < len(order):
                speaker = order[pos]
                if pos > 2:
                    act0 = "react"
            elif third and pos > 2 and pos % 3 == 2:
                speaker = third
            if speaker == prev_speaker and len(order) > 1:
                speaker = next((who for who in order if who != speaker), speaker)
            listener = prev_speaker if prev_speaker and prev_speaker != speaker else next(
                (o for o in order if o != speaker), "")
            if act0 in ("answer_player",) or (act0 == "follow_player"):
                listener = "player"
            # Rotating the cast must not transfer a feud to a bystander.
            feud = self._sequence_name(topic.kind, th) == "thread:feud" and topic.b and topic.a != topic.b
            witness = feud and speaker not in (topic.a, topic.b)
            if witness:
                act0 = "react"
            elif feud and act0 in ("snipe", "retort", "cool_off"):
                listener = topic.b if speaker == topic.a else topic.a
                if act0 == "retort" and prev_speaker != listener:
                    act0 = "snipe"
            act = self._resolve_act(w, act0, speaker, listener or speaker, topic)
            ctx = self._context(w, topic, speaker, listener, prev_speaker or listener, names, town, player_text, th, place)
            text = _FMT.format(ACT_TEXT[act], **ctx)
            if witness:
                text = (f"reacts as a bystander to the argument between {names[topic.a]} and {names[topic.b]}. "
                        "Respond to what was just said without taking either person's place or inventing a claim")
            elif feud:
                text += ". Keep who did what to whom exactly as stated in the premise. Speak from your own side"
            if act == "work_problem" and town.casefold() == "kvatch":
                text = "raises a practical question about surviving in the camp with what little they saved"
            elif act == "work_problem" and ctx["role"].casefold() in ("commoner", "citizen"):
                text = "raises a specific everyday decision about food, lodging or someone they care about"
            know = ctx.get("know", "") if act in ("tell", "detail", "gossip_player", "agree_version", "disagree_version",
                                                  "ask_news", "town_mood", "worry") else ""
            moves.append(Move(speaker=speaker, listener=listener, act=act, text=text, know=know,
                              effect=ACT_EFFECT.get(act, "none"), fact=topic.fact))
            prev_speaker = speaker
        return moves

    def _resolve_act(self, w: World, act: str, speaker: str, listener: str, topic: Topic) -> str:
        if not act.startswith("@"):
            return act
        tie = self._tie(w, speaker, listener) if listener and listener != speaker and listener != "player" else None
        if act == "@react":
            if tie is not None and tie.trust < 25:
                return "doubt"
            if topic.data.get("close"):
                return "worry_react"
            return "react"
        if act == "@agree":
            if tie is not None and (tie.tension > 40 or _h(topic.key, speaker, "agree") % 4 == 0):
                return "push_back"
            return "agree"
        if act == "@version":
            if topic.fact and w.knows(speaker, topic.fact):
                return "disagree_version" if topic.data.get("dispute") else "agree_version"
            return "react"
        if act == "@work_answer":
            if tie is not None and (tie.tension > 30 or tie.affinity <= -20 or _h(topic.key, speaker, "work") % 3 == 0):
                return "work_doubt"
            return "work_fix"
        if act == "@court_reply":
            return "warm" if tie is not None and tie.affinity >= 20 else "brush_off"
        if act == "@reassure":
            mood, _i, _c = w.mood_now(self._person(w, speaker))
            return "share_worry" if mood == "uneasy" else "reassure"
        raise WorldEngineError(f"unknown act choice {act}")

    def _context(self, w: World, topic: Topic, speaker: str, listener: str, prev: str, names: dict[str, str],
                 town: str, player_text: str, th: Optional[Thread], place: str = "") -> dict[str, str]:
        sp = self._person(w, speaker)
        def nm(p_id: str) -> str:
            if p_id == "player":
                return w.player_name or "the player"
            return short_name(names.get(p_id) or self._person(w, p_id).name)
        s_short = nm(speaker)
        s_pos = self._possessive(w, speaker)
        day = self.day_summary(speaker, w.clock)
        ctx = {
            "where": place or town or "here", "day_note": f" ({day})" if day else "",
            "rel_note": "", "rel_pron": "they", "Lrole": "",
            "S": s_short, "Spos": s_pos,
            "L": nm(listener) if listener else "them", "P": nm(prev) if prev else "them",
            "Lpos": self._possessive(w, listener),
            "Lhas": {"his": "he's", "her": "she's"}.get(self._possessive(w, listener), "they've"),
            "player": w.player_name or "the player", "text": player_text, "town": town or "this place",
            "role": (sp.role or f"{s_pos} trade").lower(),
            "activity": self.activity(speaker, w.clock) or f"{s_pos} own business",
            "day": self.day_summary(speaker, w.clock),
            "weather_hour": (f"the {w.weather.lower()} {part_of_day(w.clock)}" if w.weather and w.weather.lower() not in ("unknown", "none")
                             else f"the {part_of_day(w.clock)}"),
            "know": "", "how": "", "about": "", "why": "", "relative": "", "cause": "", "who": "", "quote": "",
            "dead": "", "vent": "",
        }
        if topic.fact and topic.fact in w.facts:
            f = w.facts[topic.fact]
            holder = speaker if w.knows(speaker, topic.fact) else topic.a
            if w.knows(holder, topic.fact):
                know, how = self.version(w, holder, topic.fact, third_person=True)
                ctx["know"], ctx["how"] = f"that {know}", how
            else:
                ctx["know"] = self.render(w, f, 0.7, holder)
            ctx["about"] = self.render(w, f, 0.7, speaker)
            if topic.data.get("close"):
                rel = next((display_base(x) for x in (f.who, f.whom) if x), f"someone close to {s_short}")
                ctx["why"] = f"it concerns {short_name(rel)}"
            ctx["dead"] = short_name(f.who) if f.kind in ("death", "killed") else ""
        if th is not None:
            ctx["about"] = self.thread_about(w, th, speaker, third_person=True)
            if listener and listener != speaker and listener in th.cast:
                # Said to that person's face: name them as "you", or the model says "Adrianne's temper" to Adrianne.
                ctx["about"] = self._to_listener(w, ctx["about"], listener)
            if th.kind == "grief":
                f = w.facts.get(th.about)
                ctx["dead"] = short_name(f.who) if f else "the one who died"
            if topic.kind == "thread_about":
                others = [c for c in th.cast if c != speaker]
                other = nm(others[0]) if others else ""
                ctx["vent"] = {
                    "feud": f"complains to {ctx['L']} about {other}",
                    "courtship": f"confides in {ctx['L']} about {other}",
                    "grief": f"tells {ctx['L']} how hard things have been since {ctx['dead']} died",
                    "worry": f"tells {ctx['L']} about worrying over {ctx['about']}",
                    "rivalry": f"grumbles to {ctx['L']} about {other}'s work",
                    "friendship": f"speaks fondly to {ctx['L']} about {other}",
                }[th.kind]
        if listener and listener not in ("player", speaker):
            ctx["Lrole"] = str(self._person(w, listener).role or "").lower()
        if topic.kind == "family":
            rel_id = str(topic.data.get("relative", ""))
            ctx["relative"] = nm(rel_id)
            rel = self._person(w, rel_id)
            # An off-screen relative has no live actor, so no sex from the game: the adapter reads it from the game
            # data. Unknown stays unknown ("they"): the model guessed wrong before (Ahlam, 2026-12-14).
            sex = (rel.sex or self.adapter.relative_sex(display_base(rel.name)) or "")[:1].lower()
            ctx["rel_pron"] = {"f": "she", "m": "he"}.get(sex, "they")
            owner = topic.b
            kind = self._tie(w, owner, rel_id).kind if owner and owner != rel_id else ""
            word = {"spouse": {"f": "wife", "m": "husband"}.get(sex, "spouse"), "lover": "sweetheart", "suitor": "sweetheart",
                    "sibling": {"f": "sister", "m": "brother"}.get(sex, "sibling"), "family": "family",
                    "household": "housemate"}.get(kind, "")
            role = str(rel.role or "").lower()
            bits = [b for b in ((f"{nm(owner)}'s {word}" if word and owner else ""),
                                (role if role and role not in ("citizen", "child") else "")) if b]
            ctx["rel_note"] = f" ({', '.join(bits)})" if bits else ""
        if topic.kind == "mood":
            ctx["cause"] = re.sub(r"\byour\b", s_pos, topic.data.get("cause") or "an unspoken mood")
        if topic.kind == "quote":
            ctx["who"], ctx["quote"] = topic.data.get("who", ""), topic.data.get("quote", "")
        if topic.kind == "town":
            ctx["about"] = ctx["about"] or f"how {town} has been since the last trouble"
        if topic.kind in ("day", "weather") and not ctx["about"]:
            ctx["about"] = "the day"
        if not ctx["dead"]:
            ctx["dead"] = "the one who died"
        return ctx

    def _premise(self, w: World, topic: Topic, names: dict[str, str], town: str, place: str,
                 player_text: str) -> list[str]:
        """The situation and what each side wants from it, said once as private direction. A scene with something at
        stake gives every line a job; without one the lines were small talk ("How has your day gone?")."""
        if topic.kind in ("solo", "creature") or not topic.b or topic.b == topic.a:
            return []
        th = w.threads.get(topic.thread) if topic.thread else None
        c = self._context(w, topic, topic.a, topic.b, topic.b, names, town, player_text, th, place)
        s, l, s_pos, l_pos = c["S"], c["L"], c["Spos"], c["Lpos"]
        tie = self._tie(w, topic.a, topic.b)
        cold = tie.tension > 30 or tie.affinity <= -20
        k = topic.kind
        seed_fact = w.facts.get(th.about) if th is not None and th.about else None
        if k.startswith("thread:") and seed_fact is not None and seed_fact.kind == "story" and seed_fact.text:
            lead = {"thread:feud": f"{s} and {l} have bad blood and neither will back down",
                    "thread:rivalry": f"{s} and {l} are rivals",
                    "thread:courtship": f"{s} is sweet on {l}",
                    "thread:worry": f"{s} needs an answer from {l}",
                    "thread:friendship": f"{s} and {l} are friends who look out for each other"}.get(k, f"{s} and {l}")
            from .ai_dm import ungrounded_words
            known = " ".join(
                part for part in (
                    place, town, s, l,
                    str(self._person(w, topic.a).role), str(self._person(w, topic.b).role),
                    str(self._person(w, topic.a).race), str(self._person(w, topic.b).race),
                    " ".join(self._person(w, topic.a).factions), " ".join(self._person(w, topic.b).factions),
                    " ".join(self._person(w, topic.a).house_goods), " ".join(self._person(w, topic.b).house_goods),
                ) if part
            )
            invented = ungrounded_words(seed_fact.text, known)
            if invented:
                return [f"{lead}."]
            return [f"{lead}. What started it: {seed_fact.text.rstrip('.')}."]
        if k == "player_joined":
            return [f"{c['player']} just spoke to them: \"{player_text[:200]}\".",
                    f"{s} and {l} answer {c['player']} directly, each from what they know and think."]
        if k == "tell":
            if tie.trust < 25:
                stake = f"{l} won't take {s}'s word for it."
            elif topic.data.get("close"):
                stake = f"It touches {l} closely: {c['why']}."
            else:
                stake = f"{l} wants to know what it means for them both."
            return [f"{s} has news {l} hasn't heard: {c['know']}.", f"{s} wants {l} to take it seriously. {stake}"]
        if k == "player_gossip":
            return [f"{s} has heard something about {c['player']} that {l} hasn't: {c['know']}.",
                    f"{s} enjoys passing it on; {l} " + ("doesn't trust the gossip." if tie.trust < 25
                                                         else "isn't sure what to make of it.")]
        if k == "discuss":
            if topic.data.get("dispute"):
                return [f"{s} and {l} both heard about {c['about']}, but their versions don't match; "
                        "each is sure the other has it wrong."]
            return [f"{s} and {l} both heard about {c['about']} and are working out what it means for them; "
                    f"{l} has a theory of {l_pos} own."]
        if k == "quote":
            return [f"{s} keeps turning over what {c['who']} said: \"{c['quote']}\".",
                    f"{l} " + ("thinks it was nonsense." if cold else "sees it differently.")]
        if k == "day":
            if town.casefold() == "kvatch":
                return [f"{s} needs to decide how to get through the next night at the refugee camp.",
                        f"{l} has a different priority. They have only what they escaped with."]
            if c["role"].casefold() in ("commoner", "citizen"):
                return [f"{s} faces a practical choice about daily life here. {l} sees another option."]
            return [f"{s} has a real problem, grievance or decision in {s_pos} work as {c['role']} right now, "
                    "something specific to their work here, in the place where they stand right now.",
                    f"{l} " + (f"thinks {s} is making too much of it." if cold
                               else f"has {l_pos} own way of handling things like that.")]
        if k == "family":
            return [f"{s} asks {l} about {c['relative']}{c['rel_note']}. Nobody here has news of {c['relative']}: "
                    f"they talk about what {c['rel_pron']} is like and what {c['rel_pron']} means to {l}, and invent no news."]
        if k == "mood":
            mood, _inten, cause = w.mood_now(self._person(w, topic.a))
            return [f"{s} is {mood or 'out of sorts'}" + (f" ({cause})" if cause else "") + " and it shows.",
                    f"{l} " + ("has little patience for it." if cold else "wants to help without making it worse.")]
        if k == "town":
            return [f"{c['town']} has felt unsafe lately ({c['about']}).",
                    f"{s} is worried; {l} " + ("thinks it's overblown." if _h(topic.key) % 2
                                               else "thinks someone ought to do something about it.")]
        if k == "weather":
            return [f"It is {c['weather_hour']} at {c['where']}. {s} notices something about it that matters to "
                    f"{s_pos} work or plans, and it turns personal; {l} has {l_pos} own take."]
        if k == "thread:feud":
            return [f"{s} and {l} have bad blood over {c['about']}; neither will back down."]
        if k == "thread:courtship":
            return [f"{s} is sweet on {l}; {l} " + ("isn't interested." if cold or tie.affinity < 20
                                                     else "doesn't mind it at all.")]
        if k == "thread:grief":
            return [f"{s} is grieving {c['dead']}. {l} wants to comfort {s} without saying the wrong thing."]
        if k == "thread:worry":
            return [f"{s} is worried about {c['about']}. {l} tries to keep {s} steady."]
        if k == "thread:rivalry":
            return [f"{s} and {l} are rivals in their work; each is sure their own is better."]
        if k == "thread:friendship":
            return [f"{s} and {l} are old friends who tease each other and look out for each other underneath it."]
        if k == "thread_about":
            return [f"{s} needs to get something off {s_pos} chest: {c['about']}. {l} listens, and has opinions."]
        return []

    def _system_prompt(self, w: World, ids: list[str], names: dict[str, str], place: str, town: str,
                       presence_rule: str, bark: bool = False) -> str:
        where = place or town or "here"
        if town and town.lower() not in where.lower():
            where += f", in {town}"
        when = part_of_day(w.clock)
        weather = w.weather.lower() if w.weather and w.weather.lower() not in ("unknown", "none") else ""
        setting_for = getattr(self.adapter, "setting_for", None)
        setting = setting_for(town) if setting_for else self.setting
        lines = [f"You voice people in {setting}. Write only the spoken words: no narration, no actions, no stage directions.",
                 f"Where: everyone speaking is at {where} right now, together. It is where they stand: they call it "
                 "'here' or 'this place' and never name it or talk about it as somewhere else. "
                 f"When: {when}" + (f", {weather}" if weather else "") + "."]
        if w.indoors is not None:
            lines.append(location_context(w.indoors))
        children = False
        for i in ids:
            p = self._person(w, i)
            noun = "child" if p.child else {"female": "woman", "male": "man", "f": "woman", "m": "man"}.get(p.sex.lower(), "")
            pronouns = {"female": "she/her", "male": "he/him", "f": "she/her", "m": "he/him"}.get(p.sex.lower(), "")
            who_is = " ".join(b for b in (p.race, noun) if b) or ("a creature" if p.kind == "creature" else "a local")
            if p.kind == "creature":
                who_is += ", a talking creature"
            elif p.role and p.role.lower() not in ("citizen", "child"):
                who_is += f", {p.role.lower()}"
            if p.town and p.town.lower() not in where.lower():
                who_is += f", lives in {p.town}"
            card = f"- {names[i]}: {who_is}." + (f" Always {pronouns}." if pronouns else "")
            if p.factions:
                card += " Factions, from the game: " + "; ".join(p.factions) + "."
            if p.home:
                card += f" Home, from the game: {p.home}."
            if p.house_goods:
                card += " In that house, from the game: " + "; ".join(p.house_goods) + "."
            if p.house_missing:
                card += " No longer there, from the game: " + "; ".join(p.house_missing) + "."
            ties = [f"To {short_name(names[o])}: {self.describe_tie(w, i, o)}." for o in ids if o != i]
            if ties:
                card += " " + " ".join(ties)
            mood, inten, cause = w.mood_now(p)
            if mood and inten >= 0.25:
                card += f" Feeling {mood}" + (f" ({cause})." if cause else ".")
            lines.append(card)
            children = children or p.child
        if children:
            lines.append("Children speak like children; adults speak to them as to a child.")
        if presence_rule:
            lines.append(presence_rule.strip())
        if w.player_name and w.player_sex:
            sex = w.player_sex.lower()
            if sex.startswith("m"):
                lines.append(f"{w.player_name} is the player character, a man (he/him).")
            elif sex.startswith("f"):
                lines.append(f"{w.player_name} is the player character, a woman (she/her).")
        facts = _conduct.LAW
        lines.append("Anchors alternate: a different person speaks each line. "
                     "Someone joining or leaving is an anchor, so the same person may speak again only after that.")
        lines.append("The sex written on each person is final. Do not call a woman a man or a man a woman.")
        lines.append("A home, a faction rank, and the things in the house are only the lines marked from the game. "
                     "A chest, barrel, crate, or other container is listed with what is inside it. "
                     "Mention one when the talk is about home, work, a faction, or that thing. "
                     "Do not invent a room, a container, or a belonging the game did not list.")
        lines.extend(_conduct.scene_lines(setting, [names[i] for i in ids], where, [self._person(w, i).role for i in ids]))
        if bark:
            lines.append("Say one thing only this person would say, about something concrete in their life or right here. "
                         "No small talk.")
            lines.append("Each line: one short remark, at most 20 words. " + facts)
        else:
            lines.append("Use the ties and memories above. People who know each other can pick up where they "
                         "left off without introductions. Neighbours can share local knowledge even if their "
                         "personal history is unknown. Let familiarity come through in what goes unsaid. "
                         "Only claim a friendship, debt, feud or family tie when established. "
                         "Speak plainly in each person's own voice. Let their relationship set the tone. "
                         "Answer the previous speaker directly. Give a reason, make a counteroffer or ask a relevant "
                         "question. A quiet reply is fine. Keep jokes and insults proportionate to what was said. "
                         "Avoid theatrical metaphors, forced exclamations and repeating the last word as a question.")
            lines.append("Open with one sentence of at most 12 words. After that, use two to four sentences, "
                         "usually 25 to 45 words per turn. Use contractions and everyday language. "
                         "React to what was actually said. Show conflict through words and choices. "
                         "Only refer to physical actions or changes in possessions established by game facts. "
                         "Anyone here can answer for themselves. Speak to them directly. "
                         "Keep private notes out of dialogue. Skip formal requests, vague warnings, agreement filler "
                         "and explanations of feelings. Stick to the established problem. " + facts)
        # The game's own situation and content rules (a ruined city, a camp, Rated-M content): game facts the scene
        # must stand on, given by the adapter. Without them scenes used only this generic prompt (Oblivion 2026-12-15:
        # no Rated-M content at all, Kvatch refugees talking like market traders).
        rules_for = getattr(self.adapter, "scene_rules", None)
        if rules_for is not None:
            extra = str(rules_for(town, place) or "").strip()
            if extra:
                lines.append(extra)
        return "\n".join(lines)

    # ---------------------------------------------------------------------------------------------- barks
    def _bark_choice(self, w: World, p: Person, presence: str) -> tuple[float, str, str]:
        """(score, topic key, instruction): the world's own pick for one person speaking alone. Lock held."""
        score, kind, data = self._bark_candidates(w, p, presence)[0]
        topic_key, instruction = self._bark_text(w, p, kind, data)
        p.topics = (p.topics + [topic_key])[-12:]
        w.dirty = True
        return score, topic_key, instruction

    def _bark_candidates(self, w: World, p: Person, presence: str) -> list[tuple[float, str, dict]]:
        """What one person could say alone, best first: their story, news they hold, their mood, what they are
        doing, the hour. Called with the lock held."""
        s_id = p.id
        player_id = pid(w.player_name) if w.player_name else "player"
        cands: list[tuple[float, str, dict]] = []
        if p.kind == "creature":
            cands.append((2.0, "creature", {}))
        for th in w.threads.values():
            if th.status == "open" and s_id in th.cast:
                others = [c for c in th.cast if c != s_id]
                ctx = {"other": short_name(self._person(w, others[0]).name) if others else "them",
                       "about": self.thread_about(w, th, s_id, third_person=True), "dead": ""}
                if th.kind == "grief":
                    f = w.facts.get(th.about)
                    ctx["dead"] = short_name(f.who) if f else "the one who died"
                cands.append((0.9 + th.tension / 200, f"thread:{th.kind}", ctx))
        for fid, bel in (w.beliefs.get(s_id) or {}).items():
            f = w.facts.get(fid)
            if f is None or pid(f.who) == s_id:
                continue
            if (pid(f.who) == player_id or pid(f.whom) == player_id) and presence != "hidden":
                continue
            know, _how = self.version(w, s_id, fid, third_person=True)
            cands.append((f.weight * _fresh(w.clock, f.at) * bel[3], "news", {"know": know, "fid": fid}))
        mood, inten, cause = w.mood_now(p)
        if mood and inten >= 0.35:
            clean_cause = re.sub(r"\byour\b", self._possessive(w, s_id), cause or mood)
            cands.append((0.35 + 0.4 * inten, "mood", {"cause": clean_cause}))
        act = self.activity(s_id, w.clock)
        if act and act != "sleep":
            cands.append((0.3, "day", {"activity": act}))
        cands.append((0.15, "weather", {}))
        recent = p.topics[-12:]
        scored = []
        for score, kind, data in cands:
            c_key = f"news:{data.get('fid')}" if kind == "news" else kind
            if c_key in recent:
                score *= 0.2
            scored.append((score * (0.85 + 0.3 * w.rng.random()), kind, data))
        scored.sort(key=lambda c: -c[0])
        return scored

    def _bark_text(self, w: World, p: Person, kind: str, data: Mapping[str, Any]) -> tuple[str, str]:
        """(topic key, instruction) for one of _bark_candidates."""
        s_pos = self._possessive(w, p.id)
        act = self.activity(p.id, w.clock)
        ctx = {"S": short_name(p.name) or p.name, "Spos": s_pos,
               "know": data.get("know", ""), "other": data.get("other", ""), "about": data.get("about", ""),
               "dead": data.get("dead", ""), "cause": data.get("cause", ""),
               "activity": data.get("activity") or act or f"{s_pos} own business",
               "weather_hour": (f"the {w.weather.lower()} {part_of_day(w.clock)}"
                                if w.weather and w.weather.lower() not in ("unknown", "none") else f"the {part_of_day(w.clock)}")}
        topic_key = f"news:{data['fid']}" if kind == "news" else kind
        return topic_key, _FMT.format(BARK_TEXT[kind], **ctx)

    def bark_options(self, key: str, speaker: Mapping[str, Any], *, place: str, presence: str = "near",
                     limit: int = 5) -> list[dict]:
        """What one person could say alone, for the AI DM to choose from: {"key", "kind", "instruction", "score"}."""
        self._require_static()
        w = self.world(key)
        with self._lock, budget("bark options", 5):
            s_id = pid(speaker.get("name"))
            if not s_id:
                raise WorldEngineError("bark without a speaker name")
            p = self._person(w, s_id, speaker)
            self._sync_from_town(w, s_id, self.town_of(place) or w.town_now)
            out: list[dict] = []
            seen: set[str] = set()
            for score, kind, data in self._bark_candidates(w, p, presence):
                t_key, instruction = self._bark_text(w, p, kind, data)
                if t_key in seen:
                    continue
                seen.add(t_key)
                out.append({"key": t_key, "kind": kind, "instruction": instruction, "score": round(score, 3)})
                if len(out) >= limit:
                    break
        return out

    def plan_bark(self, key: str, speaker: Mapping[str, Any], *, place: str, presence: str = "near",
                  lines: int = 1, choice: Optional[Mapping[str, Any]] = None, angle: str = "") -> BarkPlan:
        """One NPC says something aloud. presence: face/near (the player is there: a remark the player may hear,
        never gossip about the player) or hidden (a private mutter). lines: how many lines the game asks for at once.
        choice / angle: the AI DM's pick from bark_options and the angle it gives the remark."""
        self._require_static()
        w = self.world(key)
        with self._lock, budget("plan bark", 5):
            s_id = pid(speaker.get("name"))
            if not s_id:
                raise WorldEngineError("bark without a speaker name")
            p = self._person(w, s_id, speaker)
            town = self.town_of(place) or w.town_now
            self._sync_from_town(w, s_id, town)
            if choice is not None:
                topic_key, instruction = str(choice.get("key") or ""), str(choice.get("instruction") or "")
                if not topic_key or not instruction:
                    raise WorldEngineError("the AI DM's choice for this remark is empty")
                score = float(choice.get("score") or 0.0)
                p.topics = (p.topics + [topic_key])[-12:]
                w.dirty = True
            else:
                score, topic_key, instruction = self._bark_choice(w, p, presence)
            name = str(speaker.get("name"))
            system = self._system_prompt(w, [s_id], {s_id: name}, place, town, presence_text(presence, w.player_name),
                                         bark=True)
            player = w.player_name or "the player"
        voice = list(self.adapter.voice(speaker) or [])
        avoid = list(self.adapter.avoid(speaker) or [])
        if presence == "hidden":
            frame = f"{name} mutters to themself; nobody seems to be around to hear."
        else:
            frame = f"{name} says something aloud as {player} passes; it is said to {player} or to nobody in particular."
        sp_short = short_name(name) or name
        user = [f"{frame} {sp_short} {instruction.rstrip('.')}."]
        if angle:
            user.append(f"The DM's angle for this remark (private: shape it with this, never say it aloud): {angle}")
        if voice:
            user.append(f"Cadence reference only for {short_name(name)} (match the tone, NEVER copy or paraphrase): "
                        + " / ".join(f'"{v}"' for v in voice[:2]))
        bark_avoid = [a for a in avoid[:2] if a] + [short_line(v) for v in voice[:2] if v]
        if bark_avoid:
            user.append("Do not reuse or quote: " + " / ".join(f'"{a}"' for a in dict.fromkeys(bark_avoid)))
        if lines > 1:
            user.append(f"Say it in {lines} short lines, one per line; each builds on the one before.")
        user.append("Write only the spoken words, no name label.")
        log(f"[WORLD] bark for {short_name(name)}: {topic_key}, player {presence or 'unknown'}")
        return BarkPlan(system=system, user="\n".join(user), topic=Topic(topic_key.split(":")[0], topic_key, score, s_id))

    # ---------------------------------------------------------------------------------------------- direct talk
    def mind_lines(self, key: str, person: Mapping[str, Any]) -> list[str]:
        """'On your mind' for the NPC the player talks to: mood, their top concern, news they hold (their version)."""
        self._require_static()
        w = self.world(key)
        with self._lock, budget("mind lines", 3):
            p_id = pid(person.get("name"))
            if not p_id:
                return []
            p = self._person(w, p_id, person)
            if p.kind != "person":
                return []
            self._sync_from_town(w, p_id, self.town_of(p.place) or p.town or w.town_now)
            out: list[str] = []
            mood, inten, cause = w.mood_now(p)
            if mood and inten >= 0.25:
                out.append(f"- You feel {mood}" + (f" ({cause})." if cause else "."))
            stories = [th for th in w.threads.values() if th.status == "open" and p_id in th.cast]
            if stories:
                th = max(stories, key=lambda t: t.tension)
                out.append(f"- On your mind: {self.thread_about(w, th, p_id)}.")
            news = []
            for fid, bel in (w.beliefs.get(p_id) or {}).items():
                f = w.facts.get(fid)
                if f is None or pid(f.who) == p_id:
                    continue
                news.append((f.weight * _fresh(w.clock, f.at) * bel[3], fid))
            for _s, fid in sorted(news, reverse=True)[:2]:
                know, how = self.version(w, p_id, fid)
                out.append(f"- News you know: {know} ({how}).")
        if not out:
            return []
        return ["## On your mind (your life here; use it only if it fits)"] + out

    # ---------------------------------------------------------------------------------------------- consequences
    def apply_delivered(self, plan: ScenePlan, lines: list[Any]) -> None:
        if getattr(self.adapter, "attestation_generation", None) is not None:
            self._require_static()
            if plan.static_generation != self._static_generation:
                raise WorldEngineError("Oblivion plan belongs to an obsolete lore generation")
        w = self.world(plan.key)
        with self._lock:
            upto = min(len(lines), len(plan.moves))
            for i in range(plan.applied, upto):
                mv = plan.moves[i]
                if lines[i] is None:
                    continue  # playback skipped this turn
                spoken_by = pid(_line_speaker(lines[i]))
                if spoken_by and spoken_by != mv.speaker:
                    log(f"[WORLD] line {i + 1} came from {display_base(_line_speaker(lines[i]))}, planned for "
                        f"{display_base(plan.label(mv.speaker))}: its effect is skipped")
                    continue
                self._apply_move(w, plan, mv)
            if upto > plan.applied and not plan.talk_recorded:
                plan.talk_recorded = True
                ids = list(dict.fromkeys(m.speaker for m in plan.moves))
                for a in ids:
                    p = self._person(w, a)
                    p.topics = (p.topics + [plan.topic.key])[-12:]
                    for b in ids:
                        if a < b:
                            t = self._tie(w, a, b)
                            t.talks += 1
                            t.last = w.clock
                            t.recent = (t.recent + [[plan.topic.kind, plan.topic.key, round(w.clock, 2)]])[-3:]
                if plan.topic.thread and plan.topic.thread in w.threads:
                    th = w.threads[plan.topic.thread]
                    th.beats += 1
                    th.heard += 1
            plan.applied = max(plan.applied, upto)
            w.dirty = True

    def _apply_move(self, w: World, plan: ScenePlan, mv: Move) -> None:
        if not mv.listener or mv.listener in ("player", mv.speaker):
            return
        t = self._tie(w, mv.speaker, mv.listener)
        listener = self._person(w, mv.listener)
        if mv.effect == "share" and mv.fact and w.knows(mv.speaker, mv.fact):
            fidelity = w.beliefs[mv.speaker][mv.fact][3] * 0.9
            if w.believe(mv.listener, mv.fact, "told", mv.speaker, fidelity):
                w.beliefs[mv.speaker][mv.fact][4] += 1
            t.affinity = min(100.0, t.affinity + 1)
        elif mv.effect == "warm":
            t.affinity = min(100.0, t.affinity + 2)
        elif mv.effect == "comfort":
            t.affinity = min(100.0, t.affinity + 3)
            if listener.mood in ("grieving", "uneasy"):
                listener.mood_i = max(0.0, listener.mood_i - 0.15)
        elif mv.effect == "court":
            t.affinity = min(100.0, t.affinity + 3)
            if not listener.mood:
                w.set_mood(listener, "flustered", 0.3, f"{short_name(plan.label(mv.speaker))}'s attention")
        elif mv.effect == "rebuff":
            t.affinity, t.tension = max(-100.0, t.affinity - 2), min(100.0, t.tension + 2)
        elif mv.effect == "hurt":
            t.affinity, t.tension = max(-100.0, t.affinity - 3), min(100.0, t.tension + 6)
            w.set_mood(listener, "irritated", 0.4, f"{short_name(plan.label(mv.speaker))}'s digs")
        elif mv.effect == "doubt":
            t.trust = max(0.0, t.trust - 1)
        w.dirty = True


def safe_call(where: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run fn; on failure log the traceback and raise WorldEngineError (the caller decides how to fail visibly)."""
    try:
        return fn(*args, **kwargs)
    except WorldEngineError as exc:
        log_error(where, exc)
        raise
    except Exception as exc:
        log_error(where, exc)
        raise WorldEngineError(f"{where}: {exc.__class__.__name__}: {exc}") from exc


def location_context(indoors):
    if indoors is True:
        return ("Everyone is indoors. Weather is outside. You can discuss it, recall being out in it "
                "or plan for it. Do not assume a view of the sky, windows, sunlight or outdoor exposure.")
    return "Everyone is outdoors." if indoors is False else ""


def scene_weather(weather, indoors):
    return " ".join(filter(None, [str(weather or "").strip(), location_context(indoors)]))
