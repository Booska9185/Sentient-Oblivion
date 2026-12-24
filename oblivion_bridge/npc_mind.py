"""Sentient NPC Engine: what makes every NPC, vanilla or modded, feel like a real person who lives here.

One master file, stamped into each game's Python package by stamp.py. The game's own prompt code calls in:

1. the standard (``STANDARD``): one short, plain set of rules that replaces the overlapping tone rules;
2. lore library + knowledge scope: real books, dialogue and places from the player's own load order
   (lore_index.py), and only what this NPC would know (place, faction, job, the mod they come from);
3. voice samples: lines this NPC really says in the game files (or people like them), so they sound like themselves;
4. a character sheet per NPC: built at once from game data, then written by the model in the background and
   grown every few conversations;
5. their day: what their AI packages had them doing before the player walked up;
6. gossip: what the player did spreads from place to place with a delay, and gets distorted on the way;
7. repeat blocker: every NPC's past lines and the openers everyone overuses are remembered and avoided;
8. a second pass on each spoken sentence: stock phrases, repeats, meta talk, invented names, run-on length
   are fixed with one short rewrite (only when a sentence fails), or the sentence is dropped;
9. (quality_harness.py) a scripted test that scores all of this per game.

Standard library only. Nothing here blocks a reply: the library builds in the background, the model-written
sheets are made when no conversation is running, and every lookup falls back to nothing.
"""
from __future__ import annotations
import logging as _logging

import hashlib
import importlib
import json
import os
import queue
import random
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

try:
    from . import lore_index, social_dialogue
except ImportError:  # imported as a plain module by the harness
    import lore_index  # type: ignore
    import social_dialogue  # type: ignore

ENGINE_VERSION = "1.0.0"

GAME_TITLES = {
    "morrowind": ("The Elder Scrolls III: Morrowind", "Vvardenfell"),
    "oblivion": ("The Elder Scrolls IV: Oblivion", "Cyrodiil"),
    "fallout3": ("Fallout 3", "the Capital Wasteland"),
    "newvegas": ("Fallout: New Vegas", "the Mojave Wasteland"),
    "skyrimle": ("The Elder Scrolls V: Skyrim", "Skyrim"),
    "skyrimse": ("The Elder Scrolls V: Skyrim", "Skyrim"),
    "fallout4": ("Fallout 4", "the Commonwealth"),
}
FALLOUT = {"fallout3", "newvegas", "fallout4"}

# ----------------------------------------------------------------------------------------------- 1. the standard
STANDARD = (
    "## The standard for everything you say",
    "- You are a real person who lives here, with a job, a home, a past, opinions and worries of your own. Talk like it.",
    "- Never sound like a template: no stock greetings or farewells (\"Greetings, traveler\", \"What can I do for you?\", "
    "\"Stay safe out there\"), and never open the same way twice. Your first words are never your own name; if you give "
    "your name, fit it in later in the line. Never remark on how the player looks, how tired, dusty or weathered they "
    "seem, or how far they must have travelled, anywhere in a line.",
    "- Talk about now: what just happened, what the player said before, how your day has gone. Mention the weather or "
    "the heat only when it is unusual or matters to you.",
    "- Share what someone in your position would really know: your work, your town, your people, the news and rumors "
    "that reached you. Use the real names in what you know below.",
    "- If you don't know something, say so the way your character would. Never invent names, places or events.",
    "- Only point the player to things you know are really here; never make up a crate, chest, note or key nearby. If "
    "you promise to hand something over, give it with your offer or admit you don't have it. If the player says "
    "something you mentioned isn't there, believe them and correct yourself. When you give the player a job, name a "
    "real person and place from what you know below.",
    "- Answer what the player actually said. One or two sentences, three at most when they ask for information; "
    "under 15 words a sentence so the subtitles fit.",
    "- Keep one personality all the way through. Your mood follows your disposition: warm when it is high, cool and short when it is low.",
    "- Thick skin: orders, blunt words, rough jokes, haggling and requests are normal and never offend you. You may refuse or "
    "grumble in character, but you don't take offence. Only a real insult, a threat or harm to you or yours sours your mood, "
    "and even then you answer in proportion, like an adult: no wounded speeches, no lectures about tone or manners.",
    "- Rated-M adult world & romance: swear in your own voice. Use fuck, shit, damn, bloody hell and bastard "
    "without censoring them. Rough characters can curse casually among friends. Mix in local Tamrielic "
    "profanity when angry, stressed, drinking, fighting or passionate, dark humor, and raw adult attraction without PG-13 "
    "sanitization or priggishness. Unmarried adults are genuinely romanceable and receptive to charm, bold flirting, sensual "
    "tension and explicit intimacy. Interested adults may make the first move. When desire is mutual and both "
    "are clearly consenting adults, speak boldly and explicitly in the character's own voice. Respect a refusal "
    "immediately. Never mix sex with violence or coercion. Keep graphic violence and Daedric horror nonsexual. "
    "Let personal history shape whether someone responds with rage, eerie calm or a wicked joke. "
    "Married adults stay loyal unless disposition is very high, 75+, or an affair fits their lore. Children are "
    "strictly non-romantic at all times.",
    "- Spoken words only: no actions in asterisks or brackets, no lists, no narration, no talk of games, AI, prompts or rules.",
)
CREATURE_STANDARD = (
    "## The standard for everything you say",
    "- You are a living creature of this world with wants of your own: food, territory, safety, your kind.",
    "- Short, vivid spoken sentences, under 15 words each, one or two at a time.",
    "- React to what is happening right now and to the player. Never repeat yourself and never use stock lines.",
    "- Spoken words only: no actions in asterisks, no narration, no talk of games or AI.",
)
# Config rules the standard replaces, by the label before their first colon. Everything else is kept, so a
# rule a player adds to their config files still reaches every NPC.
SUPERSEDED = (
    "NATURAL, COLLOQUIAL", "HIGH CREATIVE VARIETY", "DYNAMIC CONVERSATIONAL TOPICS", "LIVING INDEPENDENCE",
    "WARMTH & DISPOSITION", "EXCELLENT GAME CHARACTERS", "NATURAL SPATIAL GROUNDING", "PUNCHY SPOKEN CADENCE",
    "CONVERSATIONAL AGENCY", "CURIOSITY, EVOLVING MINDS", "ORGANIC CONVERSATION", "GROUNDED PERSONALITY",
    "OCCUPATIONAL & GEOGRAPHICAL", "SURVIVAL DRIVES", "DRIVES & OCCUPATIONAL", "IMPLICIT SITUATIONAL AWARENESS",
    "REALISTIC INFORMATION FLOW", "STRICT NO HALLUCINATION", "SELF-CORRECTION AUDIT", "STRICT SPOKEN DIALOGUE ONLY",
    "NO NARRATION IN DIALOGUE", "NO ENGINE TOKENS", "ORGANIC COMMODITY DESIRES", "DIALOGUE & TONE",
)
DROPPED_LINES = ("- VOCAL EMOTION", "- SUBTITLE LENGTH")


def _label(rule: str) -> str:
    text = str(rule or "").strip().lstrip("-").strip()
    head = text.split(":", 1)[0] if ":" in text[:120] else ""
    return head.strip().upper()


def superseded(rule: str) -> bool:
    label = _label(rule)
    return bool(label) and any(label.startswith(s) for s in SUPERSEDED)


def filter_core(rules: Sequence[str]) -> list[str]:
    """The core config rules without the ones the standard replaces."""
    return [r for r in rules if not superseded(r)]


# ----------------------------------------------------------------------------------------------- small helpers
_EDID_LIKE = re.compile(r"^[A-Za-z0-9_]*[a-z][A-Z][A-Za-z0-9_]*$")
# A self-introduction the model starts and breaks off: "I'm S... surprised by the fuss". It copies a canon line
# that opens with the speaker's own name ("I'm Suurootan, proud owner...") and stops mid-name because the standard
# forbids opening with it; then it copies its own stub line after line (Oblivion, 2026-12-05).
_BROKEN_NAME = re.compile(r"\b(I'm|I am|[Nn]ame's|[Nn]ame is|[Cc]all me)\s+([A-Z][a-z]{0,3})(?:\.\.\.|…|-+)\s*(?=[a-z])")


def clean_spoken(name: str, sentence: str) -> str:
    """Deterministic fixes safe for any spoken line, NPC-to-NPC scenes included (no model call):
    "I'm S... surprised" -> "I'm surprised" when "S" starts the speaker's own name."""
    if not sentence:
        return sentence or ""
    words = [w.lower() for w in re.findall(r"[\w'\-]{3,}", name or "")]
    return _BROKEN_NAME.sub(
        lambda m: m.group(1) + " " if any(w.startswith(m.group(2).lower()) for w in words) else m.group(0), sentence)
STOP = set("""a an and are as at be been but by can could did do does doing for from had has have he her here hers him
his how i if in into is it its just me more most my no not now of on or our out over she so some such than that the
their them then there these they this those to too up us very was we were what when where which who why will with would
you your yours yeah yes hey okay ok tell know about any anything something someone around think going get got give want
like say said see well right good much many really still also maybe need could should thing things lot
happening happened lately recently recent news rumor rumors rumour rumours heard hear going been today these days
lately anything everything nothing place town city area things worth tell more else work around here""".split())
NEWS_Q = re.compile(r"\b(happening|happened|news|rumou?rs?|lately|going on|new around|heard anything|gossip)\b", re.I)
WORD = re.compile(r"[^\W\d_][^\W\d_]*(?:['\-][^\W\d_]+)*")


def _h(*parts: Any) -> int:
    return int(hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()[:12], 16)


def _pick(seq: Sequence[Any], *seed: Any) -> Any:
    return seq[_h(*seed) % len(seq)] if seq else None


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(text or "").lower()).strip()


def _tokens(text: str) -> list[str]:
    return [w for w in _norm(text).split() if w]


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip(" ,;:") + "..."


def _shown(name: str) -> bool:
    """A name worth showing: not an editor ID like vMojaveCivilianDialogueFaction."""
    name = str(name or "").strip()
    return bool(name) and " " in name or (bool(name) and not _EDID_LIKE.match(name) and "_" not in name)


def _hour(value: Any) -> Optional[float]:
    """Game hour from whatever the adapter sends: 14.5, "14:30", "2:30 PM", "Day 3, 14:00"."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v % 24 if 0 <= v < 48 else None
    s = str(value)
    m = re.search(r"(\d{1,2})[:.](\d{2})\s*([AaPp][Mm])?", s) or re.search(r"\b(\d{1,2})\s*([AaPp][Mm])\b", s)
    if not m:
        try:
            return float(s) % 24
        except ValueError:
            return None
    groups = m.groups()
    h = int(groups[0])
    minute = int(groups[1]) if len(groups) > 2 and groups[1] and groups[1].isdigit() else 0
    ampm = (groups[-1] or "").lower()
    if ampm == "pm" and h < 12:
        h += 12
    if ampm == "am" and h == 12:
        h = 0
    return (h + minute / 60.0) % 24


def _part_of_day(h: Optional[float]) -> str:
    if h is None:
        return ""
    return ("night" if h < 5 else "early morning" if h < 8 else "morning" if h < 12 else "afternoon" if h < 17
            else "evening" if h < 21 else "night")


# ----------------------------------------------------------------------------------------------- the NPC
ROLES = (
    ("guard", ("guard", "watch", "sentry", "militia", "legion", "trooper", "soldier", "ranger", "patrol", "enforcer",
               "security", "sheriff", "marshal", "minutemen", "brotherhood", "paladin", "knight")),
    ("merchant", ("merchant", "trader", "vendor", "shop", "pawn", "caravan", "clothier", "fence", "peddler", "store")),
    ("smith", ("smith", "armorer", "armourer", "blacksmith", "repair", "mechanic", "engineer", "gunsmith")),
    ("innkeeper", ("innkeeper", "publican", "bartender", "barkeep", "tavern", "saloon", "cook", "chef")),
    ("farmer", ("farmer", "farmhand", "rancher", "herder", "settler", "laborer", "labourer", "miner", "lumberjack")),
    ("priest", ("priest", "monk", "healer", "temple", "chapel", "preacher", "children of atom", "cleric", "acolyte")),
    ("scholar", ("mage", "wizard", "scholar", "scribe", "sage", "scientist", "doctor", "alchemist", "librarian",
                 "enchanter", "sorcerer", "battlemage", "nightblade", "institute", "follower")),
    ("noble", ("noble", "jarl", "steward", "count", "lord", "lady", "mayor", "councilor", "courier")),
    ("rogue", ("thief", "bandit", "raider", "assassin", "agent", "smuggler", "outlaw", "fiend", "powder ganger",
               "gunner", "khajiit caravan")),
    ("hunter", ("hunter", "scout", "trapper", "archer", "bard")),
)


def role_of(cls: str, factions: Sequence[str], name: str = "") -> str:
    text = " ".join([cls or "", *factions, name or ""]).lower()
    for role, words in ROLES:
        if any(w in text for w in words):
            return role
    return "common"


@dataclass
class Npc:
    id: str
    key: str
    name: str
    race: str = ""
    cls: str = ""
    factions: list[str] = field(default_factory=list)
    faction_keys: list[str] = field(default_factory=list)
    race_key: str = ""
    class_key: str = ""
    plugin: str = ""
    modded: bool = False
    creature: bool = False
    cell: str = ""
    home: str = ""          # where the game places them (their cell or worldspace)
    town: str = ""          # the town / settlement they belong to
    world: str = ""         # the world they live in (a new-lands mod has its own)
    household: str = ""     # "household" (spouse, housecarl, steward, settler...) or "companion", from live factions
    home_override: str = "" # where the DM page says they live now (the player's home, usually)
    packages: list[dict] = field(default_factory=list)
    gender: str = ""
    disposition: Optional[int] = None
    hour: Optional[float] = None
    weather: str = ""

    @property
    def sid(self) -> str:
        """Stable identity for memory: the record key when known, else the runtime id, else the name."""
        return self.key or self.id or self.name.lower()

    @property
    def role(self) -> str:
        return role_of(self.cls, self.factions, self.name)


# ----------------------------------------------------------------------------------------------- the mind
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS sheets(npc TEXT PRIMARY KEY, data TEXT, source TEXT, updated REAL, talks INTEGER DEFAULT 0,
                                  grown_at INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS said(id INTEGER PRIMARY KEY, npc TEXT, text TEXT, norm TEXT, opener TEXT, t REAL);
CREATE INDEX IF NOT EXISTS said_npc ON said(npc, id);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, h TEXT UNIQUE, text TEXT, place TEXT, t REAL);
CREATE TABLE IF NOT EXISTS canon(id INTEGER PRIMARY KEY, town TEXT, fact TEXT, source TEXT, t REAL, active INTEGER DEFAULT 1,
                                 note TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS canon_town ON canon(town, active);
CREATE TABLE IF NOT EXISTS corrections(id INTEGER PRIMARY KEY, npc TEXT, text TEXT, t REAL, uses INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS npc_town(npc TEXT PRIMARY KEY, town TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS dm_state(town TEXT PRIMARY KEY, last_said INTEGER DEFAULT 0, t REAL);
CREATE TABLE IF NOT EXISTS remember(id INTEGER PRIMARY KEY, npc TEXT, text TEXT, t REAL, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS hooks(id INTEGER PRIMARY KEY, npc TEXT, text TEXT, t REAL, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS overrides(npc TEXT PRIMARY KEY, household TEXT, home TEXT, t REAL);
CREATE TABLE IF NOT EXISTS dm_changes(id INTEGER PRIMARY KEY, t REAL, npc TEXT, request TEXT, reply TEXT, changes TEXT,
                                      undo TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS save_states(save TEXT PRIMARY KEY, data TEXT, t REAL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


class Mind:
    def __init__(self, game: str, backend_root: Path, game_root: Optional[Path] = None, package: str = "",
                 data_dir: Optional[Path] = None, log: Callable[[str], None] = print):
        self.game = game
        self.title, self.world = GAME_TITLES.get(game, ("the game", "this land"))
        self.backend_root = Path(backend_root)
        self.game_root = Path(game_root or backend_root)
        self.package = package
        self.data = Path(data_dir or (self.backend_root / "npc_mind_data"))
        self.data.mkdir(parents=True, exist_ok=True)
        self.lore_path = (self.data / f"lore_{game}.sqlite" if data_dir else
                          lore_index.authoritative_path(self.game_root, game))
        # Test suites set SENTIENT_NPC_MIND_STATE_DIR to a temp folder (inherited by their subprocesses) so a test
        # never writes the game's real NPC memory; unset, the state lives next to the lore library as always.
        state_dir = os.environ.get("SENTIENT_NPC_MIND_STATE_DIR", "").strip()
        if state_dir:
            Path(state_dir).mkdir(parents=True, exist_ok=True)
        self.state_path = (Path(state_dir) if state_dir else self.data) / f"state_{game}.sqlite"
        self.log = log
        self._local = threading.local()
        self._shared_lore_stamp = None
        self._lock = threading.RLock()
        self._llm: Optional[Callable[[str, list, int], str]] = None
        self._jobs: "queue.Queue[tuple]" = queue.Queue()
        self._queued: set[str] = set()
        self._last_activity = 0.0
        self._names: Optional[set[str]] = None
        self._vocab_cache: dict[str, bool] = {}
        self._phrase_cache: dict[str, bool] = {}
        self._resolved: dict[tuple, Npc] = {}
        self._runtime: Optional[tuple[list[str], list[str]]] = None
        self._conv: dict[str, dict[str, Any]] = {}
        self._ready = False
        with self._state() as con:
            con.executescript(STATE_SCHEMA + social_dialogue.SCHEMA)
            row = con.execute("SELECT v FROM meta WHERE k='save'").fetchone()
        self.save_id = row[0] if row else ""   # the save the player-specific tables belong to right now
        threading.Thread(target=self._worker, name="npc-mind-worker", daemon=True).start()

    # -- saves: what NPCs know about the player travels with each save, like the game's own memory
    SAVE_TABLES = ("events", "remember", "hooks", "overrides", "dm_changes") + social_dialogue.TABLES
    MAX_SAVES = 400

    def _snapshot(self, con: sqlite3.Connection) -> str:
        snap: dict[str, Any] = {}
        for table in self.SAVE_TABLES:
            order = " ORDER BY id DESC LIMIT 300" if table in {"events", "memory_journal"} else ""
            cur = con.execute(f"SELECT * FROM {table}{order}")
            snap[table] = {"cols": [d[0] for d in cur.description], "rows": [list(r) for r in cur.fetchall()]}
        snap["sheets"] = [list(r) for r in con.execute(
            "SELECT npc, data, source, talks, grown_at FROM sheets WHERE talks > 0 OR source = 'dm'")]
        return json.dumps(snap, ensure_ascii=False)

    def _restore(self, con: sqlite3.Connection, blob: Optional[str]) -> None:
        """Make the player-specific tables what they were in that save; None = a save that knows nothing yet."""
        snap = json.loads(blob) if blob else {}
        for table in self.SAVE_TABLES:
            con.execute(f"DELETE FROM {table}")
            part = snap.get(table) or {}
            live = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            idx = [i for i, c in enumerate(part.get("cols") or []) if c in live]
            if idx and part.get("rows"):
                cols = ",".join(part["cols"][i] for i in idx)
                con.executemany(f"INSERT OR REPLACE INTO {table}({cols}) VALUES ({','.join('?' * len(idx))})",
                                [[r[i] for i in idx] for r in part["rows"]])
        kept = {r[0]: r for r in snap.get("sheets") or []}
        for npc, data, source, talks, grown in con.execute(
                "SELECT npc, data, source, talks, grown_at FROM sheets WHERE talks > 0 OR source = 'dm'").fetchall():
            if npc in kept:
                continue
            if source == "dm" or grown:   # grown or edited in another save: written fresh the next time you meet
                con.execute("DELETE FROM sheets WHERE npc=?", (npc,))
            else:
                d = json.loads(data or "{}")
                d.pop("about_player", None)
                con.execute("UPDATE sheets SET talks=0, grown_at=0, data=? WHERE npc=?", (json.dumps(d), npc))
        con.executemany("INSERT OR REPLACE INTO sheets(npc, data, source, updated, talks, grown_at) VALUES (?,?,?,?,?,?)",
                        [(r[0], r[1], r[2], time.time(), r[3], r[4]) for r in kept.values()])

    def _keep_snapshot(self, con: sqlite3.Connection, save: str, blob: str) -> None:
        con.execute("INSERT OR REPLACE INTO save_states(save, data, t) VALUES (?,?,?)", (save, blob, time.time()))
        con.execute("DELETE FROM save_states WHERE save NOT IN (SELECT save FROM save_states ORDER BY t DESC LIMIT ?)",
                    (self.MAX_SAVES,))

    def _switched(self, save: str) -> None:
        self.save_id = save
        with self._lock:
            self._resolved.clear()
            self._conv.clear()

    def set_save(self, save: str, parent: str = "", loaded: bool = False) -> None:
        """The game is now playing `save` (a session the game named). On a load, `parent` is the save file it came
        from and wins over anything the session had."""
        save, parent = str(save or "").strip(), str(parent or "").strip()
        if not save or save.lower() == "default" or (save == self.save_id and not loaded):
            return
        con = self._state()
        with self._lock:
            with con:
                if self.save_id == save and not loaded:
                    return
                if self.save_id and self.save_id != save:
                    self._keep_snapshot(con, self.save_id, self._snapshot(con))
                get = lambda s: (con.execute("SELECT data FROM save_states WHERE save=?", (s,)).fetchone() or [None])[0] if s else None
                blob = (get(parent) or get(save)) if loaded else (get(save) or get(parent))
                if blob is not None or self.save_id or con.execute("SELECT 1 FROM save_states LIMIT 1").fetchone():
                    if blob is not None or save != self.save_id:
                        self._restore(con, blob)
                con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('save', ?)", (save,))
            self._switched(save)
        self.log(f"[NPC ENGINE] playing save '{save}'" + (f" (from '{parent}')" if parent else ""))

    def save_game(self, save: str, continue_as: str = "") -> None:
        """The game wrote `save`: freeze what NPCs know of the player with it; play goes on as `continue_as`."""
        save, continue_as = str(save or "").strip(), str(continue_as or "").strip()
        if not save:
            return
        con = self._state()
        with self._lock, con:
            blob = self._snapshot(con)
            self._keep_snapshot(con, save, blob)
            if continue_as:
                self._keep_snapshot(con, continue_as, blob)
                con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('save', ?)", (continue_as,))
        if continue_as:
            self.save_id = continue_as

    def fork_save(self, old: str, new: str) -> None:
        """A new session starts from `old`: it begins with what `old` knew."""
        old, new = str(old or "").strip(), str(new or "").strip()
        if not old or not new or old == new:
            return
        con = self._state()
        with self._lock, con:
            if old == self.save_id:
                self._keep_snapshot(con, old, self._snapshot(con))
            row = con.execute("SELECT data FROM save_states WHERE save=?", (old,)).fetchone()
            if row:
                self._keep_snapshot(con, new, row[0])

    # -- storage
    def _lore(self) -> Optional[sqlite3.Connection]:
        stamp = lore_index.attestation_token(self.lore_path)
        con = getattr(self._local, "lore", None)
        if stamp is None:
            if con is not None:
                con.close()
            self._local.lore, self._local.lore_stamp = None, None
            with self._lock:
                self._shared_lore_stamp = None
                self._names, self._runtime = None, None
                self._resolved.clear()
                self._vocab_cache.clear()
                self._phrase_cache.clear()
                self._conv.clear()
                self.__dict__.pop("_handed", None)
            return None
        if con is None or getattr(self._local, "lore_stamp", None) != stamp:
            try:
                if con is not None:
                    con.close()
            except Exception as _err:
                _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:449] failed: if con is not None: con.close(): %r", _err)
                pass
            con = sqlite3.connect(f"file:{self.lore_path}?mode=ro", uri=True, check_same_thread=False)
            self._local.lore, self._local.lore_stamp = con, stamp
            with self._lock:
                # A new IPC thread needs its own connection, not a cold shared index.
                if stamp != self._shared_lore_stamp:
                    self._shared_lore_stamp = stamp
                    self._names, self._runtime = None, None
                    self._vocab_cache.clear()
                    self._phrase_cache.clear()
                    self._resolved.clear()
                    self._conv.clear()
                    self.__dict__.pop("_handed", None)
        return con

    def _state(self) -> sqlite3.Connection:
        con = getattr(self._local, "state", None)
        if con is None:
            con = sqlite3.connect(str(self.state_path), timeout=10, check_same_thread=False)
            con.execute("PRAGMA journal_mode=WAL")
            self._local.state = con
        return con

    # -- lore library (built in the background from the game's own load order)
    def start_library(self) -> None:
        def run():
            try:
                lm = importlib.import_module(f"{self.package}.live_map") if self.package else importlib.import_module("live_map")
                read_file = None
                if lore_index.ENGINES[self.game][2]:
                    order, _ = lm.resolve_load_order(self.game_root)
                    lib = lm.MeshLibrary(self.game_root, [n for n, _ in order])

                    def read_file(rel: str) -> Optional[bytes]:
                        where, src = lib.locate(rel)
                        return lib.read(where, src, rel) if where else None
                ok = lore_index.ensure(self.game, self.game_root, self.lore_path, lm.resolve_load_order, read_file, self.log)
                self._ready = ok
                if ok:
                    self.revalidate_canon()
                # The existing one-time startup ensure above may build; every
                # subsequent freshness check is strictly read-only. A changed
                # manifest disables static evidence instead of guessing.
                while True:
                    time.sleep(1.0)
                    self._ready = lore_index.refresh_attestation(self.game, self.game_root, self.lore_path, lm.resolve_load_order)
            except Exception as e:
                self.log(f"[NPC ENGINE] lore library unavailable: {e}")
        threading.Thread(target=run, name="npc-mind-lore", daemon=True).start()

    def bind_llm(self, fn: Callable[[str, list, int], str]) -> None:
        self._llm = fn

    def touch(self) -> None:
        self._last_activity = time.time()

    # -- resolving the runtime NPC to its records
    def _runtime_order(self) -> tuple[list[str], list[str]]:
        con = self._lore()
        if con is None:
            return [], []
        if self._runtime is None:
            full, light = [], []
            if con is not None:
                row = con.execute("SELECT v FROM meta WHERE k='runtime_order'").fetchone()
                for name, is_light in json.loads(row[0]) if row else []:
                    (light if is_light else full).append(name)
            self._runtime = (full, light)
        return self._runtime

    def _key_for(self, npc_id: str) -> list[str]:
        if self.game == "morrowind":
            base = re.sub(r"\d{8}$", "", str(npc_id or "").strip().lower())
            return [base] if base else []
        keys = []
        full, light = self._runtime_order()
        for part in str(npc_id or "").replace("0x", "").split("#"):
            part = part.strip()
            if not re.fullmatch(r"[0-9A-Fa-f]{6,8}", part):
                continue
            v = int(part, 16)
            hi = v >> 24
            if hi == 0xFF:
                continue
            if hi == 0xFE and light:
                idx = (v >> 12) & 0xFFF
                if idx < len(light):
                    keys.append(f"{light[idx]}:{v & 0xFFF:06X}")
            elif hi < len(full):
                keys.append(f"{full[hi]}:{v & 0xFFFFFF:06X}")
        return keys

    def resolve(self, npc_id: Any, name: str, target: Optional[Mapping[str, Any]] = None, cell: str = "",
                creature: bool = False, environment: Optional[Mapping[str, Any]] = None) -> Npc:
        target = target or {}
        environment = environment or {}
        npc_id = str(npc_id or "").strip()
        name = str(name or target.get("name") or "").strip()
        cache_key = (npc_id, name)
        con = self._lore()  # validate even a resolved-NPC cache hit
        with self._lock:
            base = self._resolved.get(cache_key) if con is not None else None
        if base is None:
            base = Npc(id=npc_id, key="", name=name, creature=creature)
            con = self._lore()
            row = None
            if con is not None:
                for key in self._key_for(npc_id):
                    row = con.execute("SELECT * FROM npcs WHERE key=?", (key,)).fetchone()
                    if row:
                        break
                if row is None and name:
                    rows = con.execute("SELECT * FROM npcs WHERE name=? COLLATE NOCASE", (name,)).fetchall()
                    race = str(target.get("race") or "").lower()
                    rows.sort(key=lambda r: (race and r[3].lower() != race, r[8] != (1 if creature else 0)))
                    row = rows[0] if rows else None
            if row:
                cols = ["key", "edid", "name", "race", "class", "factions", "packages", "plugin", "creature", "voice",
                        "race_key", "class_key", "faction_keys", "home", "town", "world"]
                r = dict(zip(cols, row))
                base.home = r.get("home") or ""
                base.town, base.world = r.get("town") or "", r.get("world") or ""
                base.key = r["key"]
                base.race, base.cls = r["race"], r["class"]
                base.factions = [f for f in json.loads(r["factions"] or "[]") if _shown(f)]
                base.faction_keys = json.loads(r["faction_keys"] or "[]")
                base.race_key, base.class_key = r["race_key"] or "", r["class_key"] or ""
                base.plugin = r["plugin"] or ""
                base.modded = bool(base.plugin) and not lore_index.is_base_plugin(self.game, base.plugin)
                base.packages = json.loads(r["packages"] or "[]")
                base.creature = base.creature or bool(r["creature"])
            if con is not None:
                with self._lock:
                    self._resolved[cache_key] = base
        npc = Npc(**{**base.__dict__})
        # what the game says now beats the records
        npc.race = str(target.get("race") or npc.race or "").strip()
        npc.cls = str(target.get("class") or npc.cls or "").strip()
        live_factions = [str(f.get("name") if isinstance(f, Mapping) else f).strip() for f in target.get("factions") or []]
        raw_factions = live_factions + [str(f.get(k) or "") for f in target.get("factions") or [] if isinstance(f, Mapping)
                                        for k in ("id", "editor_id", "edid")]
        npc.household = ("household" if any(self.HOUSEHOLD.search(f) for f in raw_factions) else
                         "companion" if any(self.COMPANION.search(f) for f in raw_factions) else "")
        ov = self._override(npc.key or npc.id or npc.name.lower())
        if ov:
            npc.household = npc.household or ov[0]
            npc.home_override = ov[1]
        live_factions = [f for f in live_factions if f and _shown(f)]
        if live_factions:
            npc.factions = list(dict.fromkeys(live_factions + npc.factions))[:6]
        npc.cell = str(cell or target.get("cell") or "").strip()
        npc.gender = str(target.get("gender") or "").strip()
        try:
            npc.disposition = int(target.get("disposition")) if target.get("disposition") is not None else None
        except (TypeError, ValueError):
            npc.disposition = None
        npc.hour = _hour(environment.get("game_hour") if environment.get("game_hour") is not None else environment.get("game_time"))
        npc.weather = str(environment.get("weather") or "").strip()
        return npc

    # ------------------------------------------------------------------------------------------- 2. knowledge
    def _fts(self, con: sqlite3.Connection, terms: Iterable[str], limit: int = 80) -> list[tuple]:
        phrases = []
        for t in terms:
            t = re.sub(r"[^\w\s']", " ", str(t or "")).strip()
            if len(t) >= 2 and t.casefold() not in STOP:
                phrases.append('"' + t.replace('"', "") + '"')
        if not phrases:
            return []
        q = " OR ".join(dict.fromkeys(phrases))
        try:
            return con.execute(
                "SELECT d.id, d.kind, d.title, d.body, d.plugin, d.place, bm25(docs_fts), d.topic FROM docs_fts "
                "JOIN docs d ON d.id = docs_fts.rowid WHERE docs_fts MATCH ? ORDER BY bm25(docs_fts) LIMIT ?",
                (q, limit)).fetchall()
        except sqlite3.Error as exc:
            _logging.getLogger(__name__).warning("SENTIENT_RETRIEVAL_ERROR: lore FTS query failed: %s", exc)
            return []

    def _place_terms(self, cell: str) -> list[str]:
        cell = re.sub(r"\(.*?\)", "", cell or "")
        parts = [p.strip() for p in re.split(r"[,:\-]| - ", cell) if p.strip()]
        out = []
        for p in parts[:2]:
            out.append(p)
        return out

    def _own_doc_ids(self, con: sqlite3.Connection, npc: Npc) -> set[int]:
        if not npc.key:
            return set()
        return {r[0] for r in con.execute("SELECT doc FROM links WHERE kind='speaker' AND key=?", (npc.key,))}

    NOT_KNOWLEDGE_TOPIC = re.compile(r"ending|endslide|epilog|outro|narrat|slide|credits|tutorial|radio|dlc\d*intro", re.I)
    PLAYER_SIDE = re.compile(r"\b(told you|asked you|gave you|you (should|need to|must|can|could) (talk|find|go|speak|ask|return|report|look|see|meet|bring|retrieve)|your (quest|objective|pip-?boy))\b", re.I)
    SELF_INTRO = re.compile(r"\b(i'?m|my name'?s|my name is|they call me|welcome to)\b", re.I)

    def _usable(self, row: tuple) -> bool:
        _id, kind, title, body, plugin, place, _rank, topic = row
        if kind == "quest" or self.NOT_KNOWLEDGE_TOPIC.search(topic or "") or self.NOT_KNOWLEDGE_TOPIC.search(title or "") and kind == "line":
            return False
        if kind == "note" and (self.PLAYER_SIDE.search(body) or (re.search(r"(?i)\byour?\b", body)
                                                               and not re.search(r"\b(I|I'm|I've|my|me)\b", body))):
            return False   # Fallout quest notes are written to the player ("Trudy has offered to pay you...")
        return True

    def _speaker_of(self, con: sqlite3.Connection, doc_id: int) -> str:
        row = con.execute("SELECT n.name FROM links l JOIN npcs n ON n.key = l.key WHERE l.doc=? AND l.kind='speaker' "
                          "AND n.name <> '' LIMIT 1", (doc_id,)).fetchone()
        return row[0] if row else ""

    def _score(self, row: tuple, npc: Npc, query_hit: bool) -> float:
        _id, kind, title, body, plugin, place, rank, _topic = row
        s = -float(rank)
        low = body.lower()
        where = npc.cell or npc.home
        if where and place and place.lower() in where.lower():
            s += 4
        for p in self._place_terms(where):
            if p.lower() in low:
                s += 2.5
        for f in npc.factions[:4]:
            if f.lower() in low:
                s += 1.5
        if npc.modded and plugin and plugin.lower() == npc.plugin.lower():
            s += 5        # a mod's own NPC knows the mod's own world
        elif (npc.world and npc.world.lower() not in self.MAIN_WORLDS.get(self.game, set()) and plugin
              and lore_index.is_base_plugin(self.game, plugin) and plugin.lower() != npc.plugin.lower()):
            s -= 2.5      # another world's NPC: the main game's places are far away
        role = npc.role
        if kind in ("book", "terminal", "note"):
            s += 1.5 if role in ("scholar", "priest", "noble") else (0.5 if query_hit else -1.5)
        if kind == "line" and ("?" in body[-3:] or len(body) < 30):
            s -= 3
        return s

    def knowledge(self, npc: Npc, extra_terms: Sequence[str] = (), limit: int = 4, exclude: Optional[set] = None,
                  query_hit: bool = False) -> list[tuple[int, str]]:
        """(doc id, line) facts this NPC would know, best first."""
        con = self._lore()
        if con is None or npc.creature:
            return []
        terms = list(extra_terms) or (self._place_terms(npc.cell or npc.home) + npc.factions[:3] + ([npc.cls] if npc.cls else []))
        rows = self._fts(con, terms)
        if npc.modded and not extra_terms:
            rows += con.execute(
                "SELECT id, kind, title, body, plugin, place, -1.0, topic FROM docs WHERE plugin=? COLLATE NOCASE "
                "AND kind IN ('book','terminal','note','line') AND length(body) > 60 LIMIT 60", (npc.plugin,)).fetchall()
        own = self._own_doc_ids(con, npc)
        exclude = exclude or set()
        handed = self.__dict__.setdefault("_handed", {})   # book title / line id -> NPCs it was already given to

        def hkey(row: tuple) -> Any:   # every passage of one book counts as the same knowledge
            return f"{row[1]}:{row[2].split(' (')[0].lower()}" if row[1] in ("book", "note", "terminal") else row[0]

        scored = []
        for row in rows:
            if row[0] in own or row[0] in exclude or not self._usable(row):
                continue
            others = len(handed.get(hkey(row), set()) - {npc.sid})
            scored.append((self._score(row, npc, query_hit) - 3.5 * min(others, 3), row))   # everyone knowing the same thing is stale
        scored.sort(key=lambda x: -x[0])
        out, seen_titles, seen_norm, kinds = [], set(), [], {}
        for s, row in scored:
            _id, kind, title, body, plugin, place, _r, _topic = row
            if s < -2.5:
                continue
            nb = set(_tokens(body))
            if any(len(nb & o) / max(1, len(nb | o)) > 0.5 for o in seen_norm):
                continue
            tkey = (kind, title.split(" (")[0])
            speaker = self._speaker_of(con, _id) if kind == "line" else ""
            if kind == "line" and (speaker.lower() == npc.name.lower() or self.SELF_INTRO.search(body)):
                continue
            if kind in ("book", "terminal", "note") and tkey in seen_titles:
                continue
            if kinds.get(kind, 0) >= (2 if kind != "line" else 3):
                continue
            seen_titles.add(tkey)
            seen_norm.append(nb)
            kinds[kind] = kinds.get(kind, 0) + 1
            text = _clip(body, 230)
            if kind == "line":
                line = (f'- Indexed dialogue ({plugin}; {speaker}, not a witnessed event): "{text}"' if speaker else f'- Indexed dialogue ({plugin}; speaker unverified): "{text}"')
            elif kind == "terminal":
                line = f"- From a terminal entry ({_clip(title, 60)}): {text}"
            else:
                line = f"- From \"{_clip(title.split(' (')[0], 60)}\": {text}"
            out.append((_id, line))
            handed.setdefault(hkey(row), set()).add(npc.sid)
            if len(out) >= limit:
                break
        return out

    def turn_knowledge(self, npc: Npc, player_text: str) -> list[str]:
        """Facts that bear on what the player just asked, once per conversation each."""
        words = [w for w in WORD.findall(player_text or "") if len(w) >= 2 and w.casefold() not in STOP
                 and (len(w) >= 4 or w[0].isupper() or not w.isascii())]
        caps = [c.strip() for c in re.findall(r"(?:[A-Z][a-z'\-]+(?:\s+(?:of|the)\s+|\s+)?){1,3}", player_text or "")]
        caps = [c for c in caps if len(c) > 3 and re.sub(r"'s$", "", c.split()[0].lower()) not in STOP | self.ALLOWED_CAPS]
        terms = caps + words
        asks = "?" in (player_text or "") or re.search(r"\b(tell|know|heard|news|rumou?r|where|who|what|history|story|why)\b",
                                                          (player_text or "").lower())
        conv = self._conv.setdefault(npc.sid, {"given": set()})
        conv["player_text"] = player_text or ""
        if NEWS_Q.search(player_text or "") and not caps:
            # "what's new around here?": what this NPC's own place and people know, not a keyword match
            found = self.knowledge(npc, limit=2, exclude=conv["given"])
            conv["given"].update(i for i, _ in found)
            return [line for _, line in found]
        if not terms or not asks:
            return []
        found = self.knowledge(npc, terms[:8], limit=2, exclude=conv["given"], query_hit=True)
        conv["given"].update(i for i, _ in found)
        return [line for _, line in found]

    # ------------------------------------------------------------------------------------------- 3. voice samples
    def voice_samples(self, npc: Npc, n: int = 3) -> tuple[str, list[str]]:
        con = self._lore()
        if con is None:
            return "", []

        def lines_for(sql: str, args: tuple) -> list[str]:
            out = []
            for (body,) in con.execute(sql, args):
                words = len(body.split())
                if 4 <= words <= 26 and not re.search(r"[<>%{}\[\]]", body):
                    out.append(body.strip())
            return out

        if npc.key:
            own = lines_for("SELECT d.body FROM links l JOIN docs d ON d.id=l.doc WHERE l.kind='speaker' AND l.key=? LIMIT 400",
                            (npc.key,))
            if own:
                return "own", self._rotate(own, npc, n)
        groups: list[str] = []
        for fk in npc.faction_keys[:4]:
            groups += lines_for("SELECT d.body FROM links l JOIN docs d ON d.id=l.doc WHERE l.kind='faction' AND l.key=? LIMIT 200", (fk,))
            if len(groups) > 30:
                break
        if len(groups) < 6 and npc.class_key:
            groups += lines_for("SELECT d.body FROM links l JOIN docs d ON d.id=l.doc WHERE l.kind='class' AND l.key=? LIMIT 200", (npc.class_key,))
        if len(groups) < 6 and npc.race_key:
            groups += lines_for("SELECT d.body FROM links l JOIN docs d ON d.id=l.doc WHERE l.kind='race' AND l.key=? LIMIT 200", (npc.race_key,))
        return ("kin", self._rotate(groups, npc, n)) if groups else ("", [])

    def _rotate(self, lines: list[str], npc: Npc, n: int) -> list[str]:
        """A different handful each conversation, so examples never become a script."""
        talks = self._talks(npc)
        rng = random.Random(_h(npc.sid, talks))
        lines = list(dict.fromkeys(lines))
        rng.shuffle(lines)
        picked, seen = [], []
        for ln in lines:
            t = set(_tokens(ln))
            if any(len(t & s) / max(1, len(t | s)) > 0.4 for s in seen):
                continue
            picked.append(ln)
            seen.append(t)
            if len(picked) >= n:
                break
        return picked

    # ------------------------------------------------------------------------------------------- 4. character sheet
    TEMPERAMENTS = ("dry and unhurried", "warm but nosy", "blunt and impatient", "cheerful in a tired way", "suspicious of strangers",
                    "proud and touchy", "soft-spoken and careful", "sarcastic", "earnest and talkative", "gruff with a soft streak",
                    "anxious, always half-expecting trouble", "easygoing", "sharp-witted and a little vain", "melancholy",
                    "stubborn and opinionated", "practical, no patience for nonsense", "generous to a fault", "quietly ambitious",
                    "superstitious", "worn down but kind")
    SPEECH = ("short sentences, says what they mean", "rambles a little when nervous", "an old local saying now and then",
              "asks questions back", "trails off when a subject hurts", "swears mildly when annoyed", "jokes to cover worry",
              "formal with strangers, loose with friends", "gets animated about their work", "chooses words carefully",
              "speaks plainly and a bit too loudly", "quick, clipped answers")
    # Where an NPC really lives when a game carries another game's world (Tale of Two Wastelands in New Vegas).
    # player homes the library cannot tag from the game data (no location keywords in these games)
    KNOWN_HOMES = {
        "fallout3": {"empty house": "house", "tenpenny tower - empty suite": "house"},
        "newvegas": {"lucky 38 presidential suite": "house", "the tops presidential suite": "house", "the sink": "house",
                     "brotherhood of steel safehouse": "house", "caesar's legion safehouse": "house",
                     "followers safehouse": "house", "ncr ranger safehouse": "house", "empty house": "house",
                     "tenpenny tower - empty suite": "house"},
        "oblivion": {"rosethorn hall": "house", "benirus manor": "house", "dive rock": "house", "arborwatch": "house",
                     "frostcrag spire": "house", "deepscorn": "house", "battlehorn castle": "house", "house for sale": "house",
                     "shack for sale": "house"},
        "morrowind": {"rethan manor": "settlement", "indarys manor": "settlement", "tel uvirith": "settlement"},
        "skyrimle": {"severin manor": "house"}, "skyrimse": {"severin manor": "house"},
    }
    MAIN_WORLDS = {"skyrimle": {"skyrim", "tamriel", "avoidance exterior"}, "skyrimse": {"skyrim", "tamriel", "avoidance exterior"},
                   "fallout4": {"commonwealth", "diamond city", "sanctuary hills", "goodneighbor", "the institute", "vault 111"},
                   "fallout3": {"capital wasteland", "wasteland", "adams air force base"},
                   "newvegas": {"mojave wasteland", "wasteland", "capital wasteland", "adams air force base"},
                   "oblivion": {"tamriel", "cyrodiil", "pale pass"}, "morrowind": set()}
    HOUSEHOLD = re.compile(r"(?i)^(?!.*(potential|former|hasbeen|dismissed))(?=.*(married|spouse|housecarl|steward|adopt|"
                           r"playerhouse|workshopnpc|settler))")
    COMPANION = re.compile(r"(?i)^(?!.*(potential|former|hasbeen|dismissed|apocalypse))(?=.*(follower|companion|teammate|hireling))")
    GENERIC_NAME = re.compile(r"(?i)^(settler|guard|provisioner|farmer|citizen|patron|worker|merchant|traveler|refugee|resident|"
                              r"townsperson|villager|wastelander|child|kid|commoner|beggar|drunk|customer|scavenger)\b")

    def place_kind(self, cell: str) -> str:
        """'house' for a player home, 'settlement' for a player settlement, '' otherwise."""
        low = (cell or "").strip().lower()
        if not low:
            return ""
        con = self._lore()
        if con is not None:
            try:
                row = con.execute("SELECT kind FROM homes WHERE lname=?", (low,)).fetchone()
                if row:
                    return row[0]
            except sqlite3.Error as _err:
                _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:844] failed: row = con.execute('SELECT kind FROM homes WHERE lname=?', (low,)).fetc: %r", _err)
                pass
        for name, kind in self.KNOWN_HOMES.get(self.game, {}).items():
            if low == name or low.startswith(name + " ") or low.startswith(name + ","):
                return kind
        return ""

    def _override(self, sid: str) -> Optional[tuple[str, str]]:
        try:
            row = self._state().execute("SELECT household, home FROM overrides WHERE npc=?", (sid,)).fetchone()
        except sqlite3.Error as _err:
            _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:854] failed: row = self._state().execute('SELECT household, home FROM overrides WHE: %r", _err)
            return None
        return (row[0] or "", row[1] or "") if row else None

    def home_lines(self, npc: Npc) -> list[str]:
        """Who belongs where: a spouse in the player's house talks like it is home, never like a visitor."""
        kind = self.place_kind(npc.cell)
        cell = npc.cell
        lives_here = bool(npc.home) and npc.home.lower() == (cell or "").lower()
        if npc.home_override:
            ho = npc.home_override.lower()
            if cell and (cell.lower() == ho or cell.lower().startswith(ho + ",") or cell.lower().startswith(ho + " ")):
                lives_here, kind = True, kind or "house"
            else:
                extra = (" You travel with the player as their companion; orders like 'wait here' or 'follow me' are normal "
                         "between you." if npc.household == "companion" else "")
                return [f"- You live with the player at {npc.home_override} now; it is your home.{extra}"]
        if kind == "house":
            if npc.household == "household" or lives_here:
                return [f"- This is your home: you live here at {cell}, under one roof with the player. Talk about it as your "
                        "own place: the rooms, the chores, what needs fixing, life together. Never act like a visitor."]
            if npc.household == "companion":
                return [f"- You are staying at the player's home, {cell}, as their companion. You know the place and are at ease here. "
                        "Orders from the player are normal between you: take them in stride."]
            return [f"- You are in the player's home, {cell}. If you live here (spouse, family, housecarl, steward), it is your "
                    "home too and you talk about it that way. Never act like a stranger who wandered in."]
        if kind == "settlement":
            if npc.household or lives_here or not npc.home or self.GENERIC_NAME.search(npc.name or ""):
                return [f"- {cell} is your home: you live and work here with the others. Talk about it as yours: the work, "
                        "the defences, the people, what the place needs."]
            return []
        if npc.household == "household":
            return ["- You are part of the player's household (family, spouse, housecarl or steward); speak to them as someone close."]
        if npc.household == "companion":
            return ["- You travel with the player as their companion; speak to them as someone you know well. Orders like "
                    "'wait here', 'follow me' or 'give me that' are normal between you: do it, or grumble lightly in character."]
        return []

    def world_lines(self, npc: Npc) -> list[str]:
        """Their place in the world from the game data itself, so an NPC from a new-lands mod with no written dialogue
        still knows their world, their neighbours and the places around them."""
        con = self._lore()
        if con is None or npc.creature or not (npc.town or npc.world):
            return []
        out: list[str] = []
        try:
            if npc.town:
                rows = con.execute(
                    "SELECT name, class FROM npcs WHERE town=? COLLATE NOCASE AND key<>? AND creature=0 AND name<>'' "
                    "GROUP BY name HAVING COUNT(*)=1 LIMIT 80", (npc.town, npc.key)).fetchall()
                rows = [r for r in rows if _shown(r[0]) and not self.GENERIC_NAME.search(r[0]) and r[0] != npc.name]
                rows.sort(key=lambda r: _h(npc.sid, r[0]))
                if rows:
                    out.append("- Recorded residents nearby; not all are personal acquaintances: " + "; ".join(
                        f"{n} ({c.lower()})" if c and _shown(c) else n for n, c in rows[:6]) + ".")
                places = [r[0] for r in con.execute("SELECT DISTINCT name FROM places WHERE town=? COLLATE NOCASE LIMIT 60",
                                                    (npc.town,))]
                places.sort(key=lambda n: _h(npc.town, n))
                if places:
                    out.append(f"- Places in {npc.town}: " + ", ".join(places[:6]) + ".")
        except sqlite3.Error:
            return []
        if npc.world and npc.world.lower() not in self.MAIN_WORLDS.get(self.game, set()):
            out.append(f"- Your world is {npc.world}. It is the whole of your life: talk about its places and people. "
                       "Lands beyond it are far away and known only by hearsay.")
        return (["## Your place in the world"] + out) if out else []

    HOMEWORLD = {"newvegas": ({"fallout3.esm", "anchorage.esm", "thepitt.esm", "brokensteel.esm", "pointlookout.esm",
                               "zeta.esm", "taleoftwowastelands.esm"}, "the Capital Wasteland around Washington, D.C.",
                              "the Mojave")}
    FEARS = ("losing what little they have", "being forgotten", "the road at night", "getting old here", "debt",
             "someone finding out about their past", "sickness", "the people in charge", "being alone", "fire",
             "the next raid", "change")
    WANTS = {
        "guard": ("a quiet shift for once", "a promotion they keep being passed over for", "to catch whoever has been stealing"),
        "merchant": ("a good season of trade", "a supplier who doesn't cheat them", "to pay off what they owe"),
        "smith": ("better ore or parts than they can get", "an apprentice worth teaching", "a commission worth bragging about"),
        "innkeeper": ("paying customers who don't break things", "news from the road", "a night off"),
        "farmer": ("rain at the right time", "the crops to come in", "to keep the pests away"),
        "priest": ("to keep the faithful faithful", "answers they haven't found", "peace in their community"),
        "scholar": ("a book or record they haven't read", "proof of a theory", "funding, or at least respect"),
        "noble": ("to keep their standing", "loyalty they can count on", "a rival brought low"),
        "rogue": ("one more big score", "to stay a step ahead of the law", "to settle a grudge"),
        "hunter": ("a good hunt", "open country", "a trophy worth the trouble"),
        "common": ("a little more coin", "a better life for their family", "a bit of excitement", "to be left in peace"),
    }
    SECRETS = ("owe money to the wrong people", "once ran from a fight and never told anyone", "are quietly planning to leave",
               "are in love with someone nearby", "took something that wasn't yours", "don't believe what everyone here believes",
               "have family on the other side of a feud", "are better educated than you let on", "lied about where you come from",
               "are hiding how bad your health is")

    def _talks(self, npc: Npc) -> int:
        row = self._state().execute("SELECT talks FROM sheets WHERE npc=?", (npc.sid,)).fetchone()
        return int(row[0]) if row else 0

    def seed_sheet(self, npc: Npc) -> dict[str, Any]:
        """No seeded secrets, history, personality, or completed activities."""
        bits=[f"Race: {npc.race}" if npc.race else "",f"Class/occupation: {npc.cls}" if npc.cls else "",
              "Factions: "+", ".join(npc.factions) if npc.factions else "",
              "Recorded home/reference location: "+npc.home if npc.key and npc.home else ""]
        return {"background": "; ".join(x for x in bits if x), "temperament": "", "speech": "", "wants": "", "fears": "",
                "secret": "", "opinions": [], "people": [], "about_player": "", "_user_fields": {}}

    def sheet(self, npc: Npc) -> dict[str, Any]:
        data=self.seed_sheet(npc)
        con=self._state()
        row=con.execute("SELECT data, source FROM sheets WHERE npc=?", (npc.sid,)).fetchone()
        if row:
            # Old model/seed/DM rows are not factual. Only individually provenance-tagged
            # explicit user edits from the current DM request flow may be presented separately.
            try:
                stored=json.loads(row[0])
                if row[1]=="dm" and isinstance(stored,dict) and isinstance(stored.get("_user_fields"),dict):
                    data["_user_fields"]=stored["_user_fields"]
            except (ValueError,TypeError): pass
        else:
            with con:
                con.execute("INSERT OR IGNORE INTO sheets(npc,data,source,updated) VALUES (?,?,?,?)",
                            (npc.sid,json.dumps(data),"game-record",time.time()))
        return data

    def sheet_lines(self, npc: Npc) -> list[str]:
        d=self.sheet(npc)
        lines=["## Grounded profile (actual game identity; do not recite as metadata)"]
        if d.get("background"): lines.append("- "+_clip(d["background"],420))
        user=d.get("_user_fields") or {}
        if user:
            lines.append("## Explicit user-authored roleplay direction for this NPC, not game-record facts")
            for field,value in user.items():
                lines.append(f"- {field}: {_clip(str(value),240)}")
        return lines

    def note_talk(self, npc: Npc, memory_summary: str = "") -> None:
        """Keep conversation counts; never promote generated profiles into facts."""
        con=self._state();self.sheet(npc)
        with con:
            con.execute("UPDATE sheets SET talks=talks+1 WHERE npc=?", (npc.sid,))

    def _queue(self, kind: str, npc: Npc, payload: str = "") -> None:
        """No automatic model bio or world-canon jobs; explicit DM requests remain separate."""
        return

    def _worker(self) -> None:
        while True:
            kind, npc, payload = self._jobs.get()
            try:
                while self._llm is None or time.time() - self._last_activity < 45:   # never while someone is talking
                    time.sleep(1.0)
                if kind == "write":
                    self._write_sheet(npc)
                elif kind == "grow":
                    self._grow_sheet(npc, payload)
                elif kind == "dm":
                    self.dm_pass(payload)
            except Exception as e:
                self.log(f"[NPC ENGINE] sheet {kind} for {npc.name} failed: {e}")
            finally:
                with self._lock:
                    self._queued.discard(f"{kind}:{payload if kind == 'dm' else npc.sid}")

    def _ask_json(self, system: str, user: str, max_tokens: int = 420) -> Optional[dict]:
        if self._llm is None:
            return None
        raw = self._llm(system, [{"role": "user", "text": user}], max_tokens) or ""
        raw = re.sub(r"<(think|thought)>.*?</\1>", "", raw, flags=re.S | re.I)
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        blob = re.sub(r",(\s*[}\]])", r"\1", m.group(0))
        try:
            data = json.loads(blob)
        except ValueError as _err:
            _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:1063] failed: data = json.loads(blob): %r", _err)
            return None
        return data if isinstance(data, dict) else None

    def _facts_block(self, npc: Npc) -> str:
        kind, samples = self.voice_samples(npc, 5)
        facts = [f"Name: {npc.name}", f"Race: {npc.race or 'unknown'}", f"Class / job: {npc.cls or 'unknown'}"]
        if npc.factions:
            facts.append("Factions: " + ", ".join(npc.factions[:5]))
        if npc.cell:
            facts.append(f"Usually found at: {npc.cell}")
        if npc.modded:
            facts.append(f"Comes from the mod {npc.plugin} (not a vanilla character)")
        if samples:
            facts.append(("Lines they really say" if kind == "own" else "Lines people like them say") + ": "
                         + " | ".join(f'"{s}"' for s in samples))
        lore = [line for _, line in self.knowledge(npc, limit=4)]
        if lore:
            facts.append("Local facts:\n" + "\n".join(lore))
        return "\n".join(facts)

    def _write_sheet(self, npc: Npc) -> None:
        """Deprecated model biography route, intentionally inactive."""
        return

    def _grow_sheet(self, npc: Npc, memory_summary: str) -> None:
        """Deprecated model biography route, intentionally inactive."""
        return

    # ------------------------------------------------------------------------------------------- 5. their day
    ACTIVITY = (
        (("sleep", "bed", "rest"), "slept"),
        (("breakfast",), "had breakfast"), (("lunch",), "had lunch"), (("dinner", "supper"), "had supper"),
        (("eat", "meal", "food"), "ate"),
        (("patrol",), "walked their patrol"), (("guard", "watch", "sentry", "post"), "stood watch"),
        (("shop", "vend", "store", "counter", "sell", "merchant", "trade"), "minded the shop"),
        (("forge", "smith", "anvil", "craft", "repair", "work", "job", "chores", "clean", "sweep"), "worked"),
        (("farm", "field", "harvest", "crop", "garden", "tend"), "worked the fields"),
        (("pray", "chapel", "temple", "church", "shrine", "sermon", "preach"), "prayed"),
        (("read", "study", "library", "research"), "read for a while"),
        (("drink", "bar", "saloon", "tavern", "inn", "pub"), "had a drink"),
        (("travel", "walk", "goto", "commute", "caravan", "escort"), "was out on the road"),
        (("sandbox", "wander", "idle", "relax", "loiter", "hang", "sit", "default"), "passed the time around town"),
        (("practice", "train", "archery", "spar"), "practiced"),
        (("hunt", "fish", "gather", "scavenge"), "went out hunting and gathering"),
    )
    ROLE_DAY = {
        "guard": ("stood watch since first light", "walked the same patrol twice already", "came off a long night shift"),
        "merchant": ("haggled with three customers before noon", "counted stock that doesn't add up", "waited on a delivery that hasn't come"),
        "smith": ("had the forge going since dawn", "fixed the same broken thing twice", "worked through a backlog of orders"),
        "innkeeper": ("cleaned up after last night", "cooked for whoever came in", "listened to travelers' complaints all day"),
        "farmer": ("was up before dawn in the fields", "chased pests off the crops", "hauled water all morning"),
        "priest": ("led prayers this morning", "sat with someone who's sick", "spent the day on temple chores"),
        "scholar": ("lost the morning to reading", "argued over a translation", "took notes nobody will read"),
        "noble": ("sat through petitions", "dealt with someone else's mess", "had a long, dull meeting"),
        "rogue": ("kept their head down", "met someone they shouldn't have", "watched the road for marks"),
        "hunter": ("tracked something since dawn", "checked their traps", "skinned and salted the last catch"),
        "common": ("ran errands", "did the usual chores", "had a slow, ordinary day", "heard some gossip at the well"),
    }

    @staticmethod
    def _when(hh: int) -> str:
        if hh < 5:
            return "late last night"
        if hh < 12:
            return f"around {hh} in the morning"
        if hh == 12:
            return "around noon"
        if hh < 17:
            return f"around {hh - 12} in the afternoon"
        if hh < 21:
            return f"around {hh - 12} in the evening"
        return "late in the evening"

    def day_lines(self, npc: Npc) -> list[str]:
        """Packages are schedules, not evidence that an action happened."""
        if npc.creature:return []
        lines=[]
        if npc.hour is not None:lines.append(f"- Current observed local hour: {npc.hour:.0f}:00.")
        for pk in (npc.packages or [])[:5]:
            place=pk.get("place");hour=pk.get("hour",-1)
            if place and isinstance(hour,(int,float)) and hour>=0:
                lines.append(f"- Recorded schedule suggests {place} around {hour:.0f}:00; not proof you went there today.")
        return ["## Observed time and record-based schedule (not a history)"]+lines if lines else []

    # ------------------------------------------------------------------------------------------- 6. gossip
    def observe_social(self, npc, name, place, memory=(), evidence=(), day=None):
        with self._lock, self._state() as con:
            social_dialogue.observe(con, npc, name, place, memory, evidence, day)

    def social_bark(self, npc, place, disposition, quest=None, day=None):
        with self._lock:
            return social_dialogue.opener(self._state(), npc, place, disposition, quest, day)

    def delivered_bark(self, npc, topic):
        with self._lock, self._state() as con:
            social_dialogue.mark_opener(con, npc, topic)

    def social_score(self, npc, disposition=None):
        return social_dialogue.relationship(self._state(), npc, disposition)

    def social_turn(self, npc, text, disposition=None):
        with self._lock, self._state() as con:
            social_dialogue.remember_behavior(con, npc, text, self.hostile(text))
            return social_dialogue.relationship(con, npc, disposition)

    def journal_note(self, kind, npc, place, text):
        with self._lock, self._state() as con:
            social_dialogue.add_note(con, kind, npc, place, text)

    def memory_journal(self):
        with self._lock:
            return social_dialogue.journal(self._state())

    def sync_events(self, entries: Iterable[str], player_cell: str) -> None:
        now = time.time()
        rows = []
        for e in entries or []:
            text = " ".join(str(e or "").split())
            if len(text) < 12:
                continue
            rows.append((hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16], text, player_cell or "", now))
        if rows:
            with self._state() as con:
                con.executemany("INSERT OR IGNORE INTO events(h, text, place, t) VALUES (?,?,?,?)", rows)

    def sync_events_placed(self, entries: Iterable[tuple[str, str]]) -> None:
        """Events that carry their own place (Oblivion's chronicle)."""
        now = time.time()
        rows = []
        for text, place in entries or []:
            text = " ".join(str(text or "").split())
            if len(text) >= 12:
                rows.append((hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16], text, str(place or ""), now))
        if rows:
            with self._state() as con:
                con.executemany("INSERT OR IGNORE INTO events(h, text, place, t) VALUES (?,?,?,?)", rows)

    @staticmethod
    def _town(cell: str) -> str:
        return re.split(r"[,:(]| - ", (cell or "").lower())[0].strip()

    def social_news(self, npc, place, disposition=None):
        rows = social_dialogue.news(self._state(), npc, place)
        if not rows or self.social_score(npc, disposition) < 55:
            return []
        return ["### Secondhand news (name your source and keep the report as a rumor)"] + [
            f"- {source} told you: {fact}" for _, source, fact in rows
        ]

    # ------------------------------------------------------------------------------------------- the world keeper (DM)
    # Every town keeps a shared canon. In quiet moments the DM reads what NPCs there said lately, checks it against the
    # game's own data, keeps what fits (the world grows), retires canon that turned out wrong, and gives an NPC who
    # invented something a private correction to set straight next time. The game data always wins over canon, and
    # canon wins over one NPC's word. A town with no canon yet gets a first one written from its real people and places.
    DM_LINES = 6          # new lines in a town before the DM looks again
    CANON_SHOWN = 5

    def _town_key(self, npc: Npc) -> str:
        return (npc.town or self._town(npc.cell) or npc.home or "").strip()

    def dm_note(self, npc: Npc) -> None:
        town = self._town_key(npc)
        if not town or npc.creature:
            return
        con = self._state()
        with con:
            con.execute("INSERT OR REPLACE INTO npc_town(npc, town, name) VALUES (?,?,?)", (npc.sid, town.lower(), npc.name))
        have = con.execute("SELECT COUNT(*) FROM canon WHERE town=? AND active=1", (town.lower(),)).fetchone()[0]
        last = (con.execute("SELECT last_said FROM dm_state WHERE town=?", (town.lower(),)).fetchone() or (0,))[0]
        new = con.execute("SELECT COUNT(*) FROM said s JOIN npc_town n ON n.npc=s.npc WHERE n.town=? AND s.id>?",
                          (town.lower(), last)).fetchone()[0]
        if have == 0 or new >= self.DM_LINES:
            self._queue("dm", npc, town)

    def revalidate_canon(self) -> int:
        """After the library is (re)built: canon or corrections naming people or places that are no longer in this world
        (a mod was removed) are retired, so nobody keeps talking about a town that is gone."""
        con = self._state()
        gone = 0
        with con:
            for cid, fact in con.execute("SELECT id, fact FROM canon WHERE active=1").fetchall():
                if self.invented_names(fact, ""):
                    con.execute("UPDATE canon SET active=0, note='no longer in this world' WHERE id=?", (cid,))
                    gone += 1
            for cid, text in con.execute("SELECT id, text FROM corrections WHERE uses<2").fetchall():
                if self.invented_names(text, ""):
                    con.execute("UPDATE corrections SET uses=99 WHERE id=?", (cid,))
                    gone += 1
        if gone:
            self.log(f"[NPC ENGINE] DM: {gone} canon facts or corrections retired (their people or places are gone)")
        return gone

    def canon_lines(self, npc: Npc) -> list[str]:
        town = self._town_key(npc).lower()
        con = self._state()
        local_story = con.execute(
            "SELECT fact, source FROM canon WHERE town=? AND active=1 ORDER BY id DESC LIMIT ?",
            (town, self.CANON_SHOWN),
        ).fetchall() if town else []
        facts = [fact for fact, source in local_story if source == "player"]
        rumors = [fact for fact, source in local_story if source != "player"]
        fixes = con.execute("SELECT id, text FROM corrections WHERE npc=? AND uses<2 ORDER BY id DESC LIMIT 2",
                            (npc.sid,)).fetchall()
        out: list[str] = []
        if facts:
            out += ["## Town facts established by the player"]
            out += [f"- {_clip(f, 220)}" for f in facts]
        if rumors:
            out += ["## Unverified local talk (optional background; mention as hearsay)"]
            out += [f"- {_clip(rumor, 220)}" for rumor in rumors]
        if fixes:
            out += ["## Something you got wrong before (set it straight naturally if it comes up)"]
            out += [f"- {_clip(t, 220)}" for _i, t in fixes]
            with con:
                con.executemany("UPDATE corrections SET uses=uses+1 WHERE id=?", [(i,) for i, _t in fixes])
        return out

    def _town_data(self, town: str) -> tuple[list[str], list[str]]:
        con = self._lore()
        if con is None:
            return [], []
        people = [f"{n} ({c})" if c and _shown(c) else n for n, c in con.execute(
            "SELECT name, class FROM npcs WHERE town=? COLLATE NOCASE AND creature=0 AND name<>'' GROUP BY name "
            "HAVING COUNT(*)=1 LIMIT 40", (town,)) if _shown(n)]
        places = [r[0] for r in con.execute("SELECT DISTINCT name FROM places WHERE town=? COLLATE NOCASE LIMIT 30", (town,))]
        return people, places

    def dm_pass(self, town: str) -> dict[str, int]:
        """One look at a town. Returns what changed (for logs and the quality harness)."""
        town_l = (town or "").lower()
        con = self._state()
        result = {"added": 0, "retired": 0, "corrections": 0, "rejected": 0}
        if not town_l or self._llm is None:
            return result
        last = (con.execute("SELECT last_said FROM dm_state WHERE town=?", (town_l,)).fetchone() or (0,))[0]
        lines = con.execute("SELECT s.id, n.name, s.npc, s.text FROM said s JOIN npc_town n ON n.npc=s.npc "
                            "WHERE n.town=? AND s.id>? ORDER BY s.id LIMIT 40", (town_l, last)).fetchall()
        canon = con.execute("SELECT id, fact, source FROM canon WHERE town=? AND active=1 ORDER BY id DESC LIMIT 12", (town_l,)).fetchall()
        people, places = self._town_data(town)
        names_said = " ".join(t for _i, _n, _s, t in lines)
        caps = list(dict.fromkeys(re.findall(r"(?<![\w'])[A-Z][\w'\-]+(?:\s+(?:of|the)?\s*[A-Z][\w'\-]+)*", names_said)))[:10]
        facts = []
        lore = self._lore()
        if lore is not None and caps:
            for _id, kind, title, body, *_rest in self._fts(lore, caps, limit=12)[:6]:
                facts.append(f"[{kind}] {_clip(body, 200)}")
        world = f"{town} in {self.title}"
        system = (f"You are the keeper of the world for {world}. You keep the townsfolk's shared story consistent with the "
                  "game's real data. Game data and player-established facts are evidence. Unverified talk is hearsay, "
                  "even when many people repeat it. Never invent named people, "
                  "places or factions that are not in the data. Reply with one JSON object and nothing else.")
        data_block = ("People who live here: " + ("; ".join(people[:30]) or "unknown") + "\n"
                      "Places here: " + (", ".join(places[:20]) or "unknown") + "\n"
                      + ("Facts from the game data:\n" + "\n".join(facts) + "\n" if facts else ""))
        canon_block = "\n".join(
            f"#{i} ({'player-established' if source == 'player' else 'unverified talk'}): {fact}"
            for i, fact, source in canon
        ) or "(none yet)"
        if lines:
            said_block = "\n".join(f"{n}: {t}" for _i, n, _s, t in lines)
            task = ("Check what was said against the data and the canon. Return JSON with: "
                    '"add" (up to 3 short local rumors that fit known places and people; preserve the source and uncertainty), '
                    '"retire" (IDs contradicted by the supplied game data), '
                    '"fix" (list of {"name": speaker, "correction": one sentence supported by supplied game data}). '
                    'Leave retire and fix empty when the game data does not settle a claim.')
        else:
            said_block = "(nobody has talked here yet)"
            task = ('Return JSON with "add": up to 4 brief conversation topics grounded in the known people '
                    'and places above. Use ordinary duties or questions people might have. '
                    'Leave "retire" and "fix" empty.')
        user = f"{data_block}\nCurrent canon:\n{canon_block}\n\nWhat people said lately:\n{said_block}\n\n{task}"
        out = self._ask_json(system, user, max_tokens=500)
        top = lines[-1][0] if lines else last
        with con:
            con.execute("INSERT OR REPLACE INTO dm_state(town, last_said, t) VALUES (?,?,?)", (town_l, top, time.time()))
        if not out:
            return result
        context = (data_block + " " + canon_block).lower()
        now = time.time()
        with con:
            for f in (out.get("add") or [])[:4]:
                f = _clip(" ".join(str(f).split()), 220)
                if len(f) < 12:
                    continue
                if self.invented_names(f, context) or self.FOREIGN.search(f):
                    result["rejected"] += 1    # the DM may not hallucinate either
                    continue
                if any(self._sim(_tokens(f), _tokens(c)) > 0.6 for _i, c, _source in canon):
                    continue
                con.execute("INSERT INTO canon(town, fact, source, t) VALUES (?,?,?,?)",
                            (town_l, f, "seed" if not lines else "said", now))
                result["added"] += 1
            ids = {i for i, _f, source in canon if source != "player"}
            for r in out.get("retire") or []:
                try:
                    rid = int(str(r).lstrip("#"))
                except ValueError as _err:
                    _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:1422] failed: rid = int(str(r).lstrip('#')): %r", _err)
                    continue
                if rid in ids:
                    con.execute("UPDATE canon SET active=0, note='retired by the DM' WHERE id=?", (rid,))
                    result["retired"] += 1
            sids = {n.lower(): s for _i, n, s, _t in lines}
            for fx in out.get("fix") or []:
                if not isinstance(fx, Mapping):
                    continue
                sid = sids.get(str(fx.get("name") or "").lower())
                text = _clip(" ".join(str(fx.get("correction") or "").split()), 220)
                if sid and len(text) > 10 and not self.invented_names(text, context):
                    con.execute("INSERT INTO corrections(npc, text, t) VALUES (?,?,?)", (sid, text, now))
                    result["corrections"] += 1
        if any(result.values()):
            self.log(f"[NPC ENGINE] DM {town}: +{result['added']} canon, {result['retired']} retired, "
                     f"{result['corrections']} corrections, {result['rejected']} rejected")
        return result

    # ------------------------------------------------------------------------------------------- the DM page
    # The player asks the DM, out of character and in plain words, to adjust the world: "Hadvar keeps forgetting I saved
    # him at Helgen", "make Nazeem less smug", "I want Lydia to live at Breezehome with me". The DM changes only what NPCs
    # know, remember and say. NPCs keep their own will: a request that changes what someone wants or who they are loyal to
    # is granted only if it fits them; otherwise they get a fair, in-character price or condition they raise themselves.
    # Every change is recorded with what it replaced, so it can be undone.
    SHEET_FIELDS = ("background", "temperament", "speech", "wants", "fears", "secret", "opinions", "people", "about_player")

    def ensure_llm(self) -> bool:
        if self._llm is None and _LLM_FALLBACK is not None:
            try:
                _LLM_FALLBACK()
            except Exception as e:
                self.log(f"[NPC ENGINE] DM page could not reach the AI: {e}")
        return self._llm is not None

    def dm_lines(self, npc: Npc) -> list[str]:
        con = self._state()
        keys = [k for k in {npc.sid, npc.key, npc.id} if k]
        marks = ",".join("?" * len(keys))
        rem = [r[0] for r in con.execute(f"SELECT text FROM remember WHERE active=1 AND npc IN ({marks}) ORDER BY id", keys)]
        hooks = [r[0] for r in con.execute(f"SELECT text FROM hooks WHERE active=1 AND npc IN ({marks}) ORDER BY id", keys)]
        out: list[str] = []
        if rem:
            out += ["## Things you know for certain (never forget or contradict them)"] + [f"- {_clip(t, 240)}" for t in rem[-8:]]
        if hooks:
            out += ["## What you want before you agree (bring it up yourself when it fits; agree once it is done)"]
            out += [f"- {_clip(t, 240)}" for t in hooks[-3:]]
        return out

    def npc_by_sid(self, sid: str) -> Optional[Npc]:
        con = self._lore()
        name = ""
        if con is not None:
            row = con.execute("SELECT name FROM npcs WHERE key=?", (sid,)).fetchone()
            name = row[0] if row else ""
        if not name:
            row = self._state().execute("SELECT name FROM npc_town WHERE npc=?", (sid,)).fetchone()
            name = row[0] if row else ""
        if not name:
            return None
        npc = self.resolve("", name)
        if npc.sid != sid and con is not None:
            row = con.execute("SELECT * FROM npcs WHERE key=?", (sid,)).fetchone()
            if row:
                npc.key, npc.plugin = sid, row[7] or ""
        return npc

    def find_npcs(self, query: str = "", limit: int = 40) -> list[dict[str, Any]]:
        """NPCs for the DM page: the ones the player has talked to first, then the library."""
        out, seen = [], set()
        q = f"%{(query or '').strip().lower()}%"
        for sid, town, name in self._state().execute(
                "SELECT npc, town, name FROM npc_town WHERE lower(name) LIKE ? ORDER BY rowid DESC LIMIT ?", (q, limit)):
            seen.add(sid)
            out.append({"sid": sid, "name": name, "town": town, "met": True})
        con = self._lore()
        if con is not None and query.strip():
            for key, name, cls, plugin, town in con.execute(
                    "SELECT key, name, class, plugin, town FROM npcs WHERE creature=0 AND name LIKE ? COLLATE NOCASE "
                    "ORDER BY length(name) LIMIT ?", (q, limit)):
                if key not in seen and _shown(name):
                    seen.add(key)
                    out.append({"sid": key, "name": name, "class": cls, "town": town, "plugin": plugin, "met": False,
                                "modded": not lore_index.is_base_plugin(self.game, plugin)})
        return out[:limit]

    def npc_card(self, sid: str) -> dict[str, Any]:
        npc = self.npc_by_sid(sid)
        if npc is None:
            return {"error": "unknown NPC"}
        con = self._state()
        town = self._town_key(npc).lower()
        ov = self._override(npc.sid)
        return {
            "sid": npc.sid, "name": npc.name, "race": npc.race, "class": npc.cls, "factions": npc.factions,
            "plugin": npc.plugin, "modded": npc.modded, "home": npc.home, "town": npc.town, "world": npc.world,
            "sheet": self.sheet(npc), "household": (ov or ("", ""))[0], "lives_at": (ov or ("", ""))[1],
            "remember": [{"id": i, "text": t} for i, t in con.execute(
                "SELECT id, text FROM remember WHERE npc=? AND active=1 ORDER BY id", (npc.sid,))],
            "hooks": [{"id": i, "text": t} for i, t in con.execute(
                "SELECT id, text FROM hooks WHERE npc=? AND active=1 ORDER BY id", (npc.sid,))],
            "corrections": [{"id": i, "text": t} for i, t in con.execute(
                "SELECT id, text FROM corrections WHERE npc=? AND uses<2 ORDER BY id", (npc.sid,))],
            "canon": [{"id": i, "text": t, "source": src} for i, t, src in con.execute(
                "SELECT id, fact, source FROM canon WHERE town=? AND active=1 ORDER BY id", (town,))] if town else [],
            "said": [r[0] for r in con.execute("SELECT text FROM said WHERE npc=? ORDER BY id DESC LIMIT 8", (npc.sid,))],
            "people": self.world_lines(npc),
        }

    def dm_log(self, limit: int = 40) -> list[dict[str, Any]]:
        rows = self._state().execute("SELECT id, t, npc, request, reply, changes, undone FROM dm_changes ORDER BY id DESC LIMIT ?",
                                     (limit,)).fetchall()
        return [{"id": i, "t": t, "npc": n, "request": rq, "reply": rp, "changes": json.loads(ch or "[]"), "undone": bool(u)}
                for i, t, n, rq, rp, ch, u in rows]

    _FIRST = re.compile(r"\b(I|me|my|mine|myself|I'm|I've|I'll|I'd)\b")
    _SWAP = {"i am": "you are", "i was": "you were", "i'm": "you're", "i've": "you've", "i'll": "you'll", "i'd": "you'd",
             "i": "you", "me": "you", "my": "your", "mine": "yours", "myself": "yourself",
             "you are": "the player is", "you were": "the player was", "you're": "the player is",
             "you've": "the player has", "you": "the player", "your": "the player's", "yours": "the player's",
             "yourself": "the player"}

    def npc_voice(self, text: str) -> str:
        """A note the NPC reads: 'you' is the NPC. Flips a note written as the NPC talking ('You saved my life')."""
        if not self._FIRST.search(text):
            return text

        def swap(m: re.Match) -> str:
            word = m.group(0)
            out = self._SWAP[" ".join(word.lower().split())]
            return out[0].upper() + out[1:] if word[0].isupper() and (m.start() == 0 or text[m.start() - 2] in ".!?") else out
        return re.sub(r"\b(?:I am|I was|you are|you were|I'm|I've|I'll|I'd|you're|you've|myself|yourself|mine|yours|"
                      r"I|me|my|your|you)\b", swap, text, flags=re.I)

    def dm_request(self, text: str, sid: str = "") -> dict[str, Any]:
        """The player's plain-words request from the DM page: understood, checked, applied, recorded for undo."""
        text = " ".join(str(text or "").split())[:800]
        if not text:
            return {"reply": "Tell me what you'd like changed.", "changes": []}
        if not self.ensure_llm():
            return {"reply": "The AI isn't reachable yet. Start the game's AI (LM Studio) and try again.", "changes": []}
        con = self._state()
        lore = self._lore()
        npc = self.npc_by_sid(sid) if sid else None
        if npc is None:   # find who the request is about from the names in it
            for cap in re.findall(r"(?<![\w'])[A-Z][\w'\-]+(?:\s+(?:of|the|gro-|gra-)?\s*[A-Z][\w'\-]+)*", text):
                hits = self.find_npcs(cap, 3)
                if hits:
                    npc = self.npc_by_sid(hits[0]["sid"])
                    break
        town = self._town_key(npc).lower() if npc else ""
        card = self.npc_card(npc.sid) if npc else {}
        people, places = self._town_data(npc.town) if npc and npc.town else ([], [])
        facts = []
        if lore is not None:
            caps = re.findall(r"(?<![\w'])[A-Z][\w'\-]+(?:\s+[A-Z][\w'\-]+)*", text)
            for row in self._fts(lore, caps[:6], limit=10)[:5]:
                facts.append(f"[{row[1]}] {_clip(row[3], 180)}")
        about = ("No NPC named; the request may be about a town or the world." if npc is None else json.dumps({
            "name": npc.name, "race": npc.race, "class": npc.cls, "factions": npc.factions[:5], "town": npc.town,
            "world": npc.world, "lives_at": card.get("lives_at"), "household": card.get("household"),
            "sheet": card.get("sheet"), "remembers": card.get("remember"), "wants_before_agreeing": card.get("hooks"),
            "corrections": card.get("corrections"), "recent_lines": card.get("said")}, ensure_ascii=False))
        canon = card.get("canon") or []
        system = (f"You are the DM, the keeper of the world, for {self.title}. The player talks to you out of character and "
                  "asks you to adjust the world. You change only what people know, remember and say; never what they do. "
                  "Keep it a game: NPCs have their own will. If a request changes what an NPC wants, believes or whom they "
                  "are loyal to (join the player, move in, fall in love, betray someone), either the NPC is already willing "
                  "because it fits their sheet and history, or give them a fair, in-character price or condition as a 'hook' "
                  "that they will bring up themselves; a sworn servant, spouse or someone who already likes the player simply "
                  "agrees. A price is something the player can really do in this game (an errand, a gift, gold, a favour), "
                  "never something already true or impossible. Never let the game's own data be contradicted, never invent named people or places, and add no "
                  "details the player did not give. Every text you write is read by the NPC: call the NPC 'you' and the "
                  "player 'the player' (e.g. 'The player saved your life at the watchtower.'), never 'I' or 'me'. "
                  "Reply with one JSON object and nothing else.")
        user = ("About the NPC:\n" + about + "\n\n"
                + ("Town canon (id: fact):\n" + "\n".join(f"{c['id']}: {c['text']}" for c in canon) + "\n\n" if canon else "")
                + ("People here: " + "; ".join(people[:20]) + "\nPlaces here: " + ", ".join(places[:15]) + "\n\n" if people or places else "")
                + ("Facts from the game data:\n" + "\n".join(facts) + "\n\n" if facts else "")
                + f"The player asks: \"{text}\"\n\n"
                'Return JSON: {"reply": "one or two sentences to the player, out of character: what you changed and why, '
                'or the price the NPC asks", "ops": [ ... ]}. Allowed ops: '
                '{"op":"remember","text":"a fact this NPC will never forget, e.g. The player saved your life at ..."}, '
                '{"op":"forget","id":<id from remembers>}, '
                '{"op":"sheet","field":"background|temperament|speech|wants|fears|secret|about_player","value":"..."}, '
                '{"op":"person","text":"someone in their life and what they are to them"}, '
                '{"op":"correct","text":"something they got wrong and the truth"}, '
                '{"op":"hook","text":"what they want first, e.g. You want the player to ... before you ..."}, '
                '{"op":"hook_done","id":<id>}, '
                '{"op":"household","kind":"household|companion|none","home":"where they now live with the player, or empty"}, '
                '{"op":"canon_add","fact":"a fact the whole town knows"}, {"op":"canon_retire","id":<id>}.')
        data = self._ask_json(system, user, max_tokens=700) or {}
        ops = data.get("ops") if isinstance(data.get("ops"), list) else []
        context = (about + " " + " ".join(people + places) + " " + " ".join(c["text"] for c in canon) + " " + text).lower()
        changes, undo = [], []
        now = time.time()
        with con:
            for op in ops[:8]:
                if not isinstance(op, Mapping):
                    continue
                kind = str(op.get("op") or "")
                if npc is None and kind not in ("canon_add", "canon_retire"):
                    continue
                txt = _clip(" ".join(str(op.get("text") or op.get("value") or op.get("fact") or "").split()), 240)
                if kind in ("remember", "hook", "sheet", "person"):
                    txt = self.npc_voice(txt)
                if kind in ("remember", "correct", "hook") and len(txt) > 6:
                    table = {"remember": "remember", "hook": "hooks", "correct": "corrections"}[kind]
                    cur = con.execute(f"INSERT INTO {table}(npc, text, t) VALUES (?,?,?)", (npc.sid, txt, now))
                    undo.append({"table": table, "id": cur.lastrowid, "action": "remove"})
                    changes.append({"remember": "Will remember", "hook": "Wants first", "correct": "Correction"}[kind] + f": {txt}")
                elif kind in ("forget", "hook_done", "canon_retire"):
                    try:
                        rid = int(str(op.get("id")).lstrip("#"))
                    except (TypeError, ValueError) as _err:
                        _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:1636] failed: rid = int(str(op.get('id')).lstrip('#')): %r", _err)
                        continue
                    table, col = {"forget": ("remember", "active"), "hook_done": ("hooks", "active"),
                                  "canon_retire": ("canon", "active")}[kind]
                    row = con.execute(f"SELECT {'fact' if table == 'canon' else 'text'} FROM {table} WHERE id=? AND active=1",
                                      (rid,)).fetchone()
                    if row:
                        con.execute(f"UPDATE {table} SET active=0 WHERE id=?", (rid,))
                        undo.append({"table": table, "id": rid, "action": "restore"})
                        changes.append({"forget": "Forgets", "hook_done": "No longer asks for", "canon_retire": "Town no longer holds"}[kind]
                                       + f": {_clip(row[0], 160)}")
                elif kind in ("sheet", "person") and (kind == "person" or op.get("field") in self.SHEET_FIELDS) and len(txt) > 2:
                    sheet = self.sheet(npc)
                    field = "people" if kind == "person" else str(op.get("field"))
                    explicit=sheet.setdefault("_user_fields",{})
                    before = explicit.get(field)
                    explicit[field] = ([*(explicit.get("people") or []), txt][-4:] if kind == "person" else txt)
                    con.execute("UPDATE sheets SET data=?, source='dm', updated=? WHERE npc=?", (json.dumps(sheet), now, npc.sid))
                    undo.append({"table": "sheet", "npc": npc.sid, "field": field, "before": before, "user_field": True})
                    changes.append(f"{'Person in their life' if kind == 'person' else field.replace('_', ' ').capitalize()}: {txt}")
                elif kind == "household":
                    hk = str(op.get("kind") or "").lower()
                    home = _clip(str(op.get("home") or "").strip(), 80)
                    if hk not in ("household", "companion", "none"):
                        continue
                    if home and not (self.place_kind(home) or self._known_name(home, "")):
                        home = ""   # only a place that exists in this world
                    before = self._override(npc.sid)
                    if hk == "none" and not home:
                        con.execute("DELETE FROM overrides WHERE npc=?", (npc.sid,))
                    else:
                        con.execute("INSERT OR REPLACE INTO overrides(npc, household, home, t) VALUES (?,?,?,?)",
                                    (npc.sid, "" if hk == "none" else hk, home, now))
                    undo.append({"table": "overrides", "npc": npc.sid, "before": list(before) if before else None})
                    changes.append(f"Now {'part of your household' if hk == 'household' else 'your companion' if hk == 'companion' else 'on their own'}"
                                   + (f", living at {home}" if home else ""))
                elif kind == "canon_add" and len(txt) > 10 and town:
                    if self.invented_names(txt, context):
                        changes.append(f"Not added (names something not in this world): {txt}")
                        continue
                    cur = con.execute("INSERT INTO canon(town, fact, source, t) VALUES (?,?,?,?)", (town, txt, "player", now))
                    undo.append({"table": "canon", "id": cur.lastrowid, "action": "remove"})
                    changes.append(f"{town.title()} now holds: {txt}")
            reply = _clip(str(data.get("reply") or ("Done." if changes else "I couldn't work out a change for that.")), 400)
            cur = con.execute("INSERT INTO dm_changes(t, npc, request, reply, changes, undo) VALUES (?,?,?,?,?,?)",
                              (now, npc.sid if npc else "", text, reply, json.dumps(changes), json.dumps(undo)))
        self.log(f"[NPC ENGINE] DM page: {text!r} -> {len(changes)} change(s)")
        with self._lock:
            self._resolved.clear()
        return {"reply": reply, "changes": changes, "change_id": cur.lastrowid, "npc": npc.name if npc else "",
                "sid": npc.sid if npc else ""}

    def dm_undo(self, change_id: int) -> dict[str, Any]:
        con = self._state()
        row = con.execute("SELECT undo, undone FROM dm_changes WHERE id=?", (int(change_id),)).fetchone()
        if not row or row[1]:
            return {"ok": False}
        with con:
            for u in reversed(json.loads(row[0] or "[]")):
                t = u.get("table")
                if t in ("remember", "hooks", "canon") and u.get("action") == "remove":
                    con.execute(f"UPDATE {t} SET active=0 WHERE id=?", (u["id"],))
                elif t in ("remember", "hooks", "canon") and u.get("action") == "restore":
                    con.execute(f"UPDATE {t} SET active=1 WHERE id=?", (u["id"],))
                elif t == "corrections":
                    con.execute("UPDATE corrections SET uses=99 WHERE id=?", (u["id"],))
                elif t == "sheet":
                    r = con.execute("SELECT data FROM sheets WHERE npc=?", (u["npc"],)).fetchone()
                    if r:
                        d = json.loads(r[0] or "{}")
                        if u.get("user_field"):
                            fields=d.setdefault("_user_fields",{})
                            if u.get("before") is None:fields.pop(u["field"],None)
                            else:fields[u["field"]]=u["before"]
                        else:
                            d[u["field"]] = u.get("before")
                        con.execute("UPDATE sheets SET data=? WHERE npc=?", (json.dumps(d), u["npc"]))
                elif t == "overrides":
                    if u.get("before"):
                        con.execute("INSERT OR REPLACE INTO overrides(npc, household, home, t) VALUES (?,?,?,?)",
                                    (u["npc"], u["before"][0], u["before"][1], time.time()))
                    else:
                        con.execute("DELETE FROM overrides WHERE npc=?", (u["npc"],))
            con.execute("UPDATE dm_changes SET undone=1 WHERE id=?", (int(change_id),))
        with self._lock:
            self._resolved.clear()
        return {"ok": True}

    def dm_remove(self, kind: str, item_id: int) -> dict[str, Any]:
        """The page's small x buttons: retire one canon fact, memory, wish or correction (undoable like the rest)."""
        table = {"canon": "canon", "remember": "remember", "hook": "hooks", "correction": "corrections"}.get(kind)
        if not table:
            return {"ok": False}
        con = self._state()
        with con:
            if table == "corrections":
                con.execute("UPDATE corrections SET uses=99 WHERE id=?", (int(item_id),))
                undo = []
            else:
                con.execute(f"UPDATE {table} SET active=0 WHERE id=?", (int(item_id),))
                undo = [{"table": table, "id": int(item_id), "action": "restore"}]
            con.execute("INSERT INTO dm_changes(t, npc, request, reply, changes, undo) VALUES (?,?,?,?,?,?)",
                        (time.time(), "", f"remove {kind} #{item_id}", "Removed.", json.dumps([f"Removed {kind} #{item_id}"]),
                         json.dumps(undo)))
        return {"ok": True}

    # ------------------------------------------------------------------------------------------- 7. repeat blocker
    @staticmethod
    def opener(sentence: str) -> str:
        """The shape of how a line starts, names blanked: "I'm Marcus. You look..." -> "i'm X you look"."""
        words = re.findall(r"[A-Za-z][A-Za-z'\-]*", sentence or "")[:4]
        out = []
        for i, w in enumerate(words):
            out.append("X" if i > 0 and w[0].isupper() and w.lower() not in Mind.ALLOWED_CAPS else w.lower())
        return " ".join(out)

    def record(self, npc_sid: str, sentence: str) -> None:
        toks = _tokens(sentence)
        if len(toks) < 2:
            return
        with self._state() as con:
            con.execute("INSERT INTO said(npc, text, norm, opener, t) VALUES (?,?,?,?,?)",
                        (npc_sid, sentence.strip(), " ".join(toks), self.opener(sentence), time.time()))
            con.execute("DELETE FROM said WHERE id < (SELECT MAX(id) FROM said) - 4000")

    def _recent_own(self, sid: str, n: int = 40) -> list[str]:
        return [r[0] for r in self._state().execute("SELECT norm FROM said WHERE npc=? ORDER BY id DESC LIMIT ?", (sid, n))]

    def _recent_others(self, sid: str, n: int = 300) -> list[str]:
        return [r[0] for r in self._state().execute("SELECT norm FROM said WHERE npc<>? ORDER BY id DESC LIMIT ?", (sid, n))]

    def overused_openers(self) -> list[str]:
        rows = self._state().execute(
            "SELECT opener, COUNT(*), COUNT(DISTINCT npc) FROM (SELECT opener, npc FROM said ORDER BY id DESC LIMIT 300) "
            "GROUP BY opener HAVING COUNT(*) >= 2 AND COUNT(DISTINCT npc) >= 2 ORDER BY COUNT(*) DESC LIMIT 6").fetchall()
        return [r[0].replace("X", "<name>") for r in rows if r[0]]

    @staticmethod
    def _grams(text: str, n: int = 4) -> set[str]:
        words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'\-]*", text or "")]
        return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1) if any(w not in STOP for w in words[i:i + n])}

    def worn_phrases(self, sid: str = "", min_npcs: int = 2, limit: int = 300) -> dict[str, int]:
        """Four-word phrases several different characters said lately: the template showing through."""
        seen: dict[str, set] = {}
        for npc, text in self._state().execute("SELECT npc, text FROM said ORDER BY id DESC LIMIT ?", (limit,)):
            if npc != sid:
                for g in self._grams(text):
                    seen.setdefault(g, set()).add(npc)
        return {g: len(s) for g, s in seen.items() if len(s) >= min_npcs}

    ANGLES = (
        "start with what you are in the middle of doing right now",
        "start with something that has been on your mind today",
        "start with a short question for the player about where they came from or what they are after",
        "start with a remark about this place, in words only you would use",
        "start with a bit of news or gossip you picked up",
        "start with a complaint about something specific in your work (not aches, tiredness or the heat)",
        "start with a dry joke about your own situation",
        "start by reacting to the time of day or the weather, briefly and in your own way",
    )
    GUARDED = ("start guarded: make them state their business", "start short and cool; you have better things to do")

    def opening_angle(self, npc: Npc) -> str:
        """A different way in for every conversation, and never the same as the last few NPCs used."""
        if npc.disposition is not None and npc.disposition < 35:
            return _pick(self.GUARDED, npc.sid, self._talks(npc))
        recent = getattr(self, "_recent_angles", [])
        order = sorted(self.ANGLES, key=lambda a: _h(npc.sid, self._talks(npc), a))
        angle = next((a for a in order if a not in recent[-4:]), order[0])
        self._recent_angles = (recent + [angle])[-8:]
        return angle

    def avoid_lines(self, npc: Npc) -> list[str]:
        con = self._state()
        own = [r[0] for r in con.execute("SELECT text FROM said WHERE npc=? ORDER BY id DESC LIMIT 6", (npc.sid,))]
        openers = self.overused_openers()
        worn: list[str] = []
        for g, _n in sorted(self.worn_phrases(npc.sid, min_npcs=3).items(), key=lambda kv: -kv[1]):
            if not any(len(set(g.split()) & set(c.split())) >= 3 for c in worn):
                worn.append(g)
            if len(worn) >= 8:
                break
        if not own and not openers and not worn:
            return []
        lines = ["## Already said (say something new)"]
        if own:
            lines.append("- You have already told the player: " + " | ".join(f'"{_clip(o, 90)}"' for o in own))
        if openers:
            lines.append("- Openings everyone has worn out lately; never start with them: " + ", ".join(f'"{o}..."' for o in openers))
        if worn:
            lines.append("- Wording other people around here keep using; find your own: " + ", ".join(f'"{w}"' for w in worn))
        return lines

    @staticmethod
    def _sim(a: Sequence[str], b: Sequence[str]) -> float:
        sa, sb = set(a), set(b)
        return len(sa & sb) / max(1, len(sa | sb))

    def repeat_problem(self, sid: str, sentence: str) -> str:
        toks = _tokens(sentence)
        if len(toks) < 5:
            return ""
        for prev in self._recent_own(sid):
            if self._sim(toks, prev.split()) >= 0.6:
                return "it repeats something this character already said"
        for prev in self._recent_others(sid, 12):
            if self._sim(toks, prev.split()) >= 0.66:
                return "another character just said nearly the same line"
        for prev in self._recent_others(sid):
            if self._sim(toks, prev.split()) >= 0.75:
                return "another character said nearly the same line"
        return ""

    # ------------------------------------------------------------------------------------------- 8. second pass
    STOCK = [re.compile(p, re.I) for p in (
        r"\bgreetings,?\s+(traveler|traveller|stranger|friend|outlander|wanderer|citizen)\b",
        r"\bwhat can i do for you\b", r"\bhow (can|may) i (help|assist) you\b", r"^\s*well,?\s+well\b",
        r"\bah,?\s+a new face\b", r"\bstay safe out there\b", r"\bsafe travels\b", r"\bwhat brings you (here|to)\b",
        r"\bwelcome,?\s+(traveler|traveller|stranger)\b", r"\b(is|are) a dangerous place\b", r"\bdangerous times\b",
        r"\bi'?m just a simple\b", r"\bas you can see\b", r"\bnot many visitors\b", r"\bnot often we see\b",
        r"\bwhat'?s on your mind\b", r"\bwhat do you need,? (traveler|stranger)\b",
        # sizing up the player's looks: "You look like you've walked a long way", "the dust of the road"
        r"\byou look like (you|someone|somebody|a man|a woman|one)\b", r"\bwhat brings (a|someone|somebody) \w*\s*like you\b",
        r"\bthe look of (someone|somebody|a man|a woman|one)\b", r"\bdust of the road\b",
        r"\b(walked|travel+ed) a (long|fair) (way|piece|bit|road)\b", r"\bby the look of you\b", r"\byour weary\b",
        r"\b(left|leaves|leaving) (its|their|a) mark (on|upon) your\b", r"\byou'?ve got (that|the) look of\b",
        r"\b(you'?re|you are) look(in'?|ing) (a bit |a little |rather |mighty |pretty )?(weathered|tired|weary|worn|rough|ragged)\b",
        r"\b(road|trek|journey|wastes?|wasteland|trail|travels?)\b[^.?!]{0,40}\b(been unkind|taken its toll|worn you)",
        r"\bwhat business brings\b",
        r"\bof your (particular\W+)?(stature|station|size|build|appearance|bearing|sort)\b")]
    HOSTILE = re.compile(r"(?i)\b(idiot|stupid|dumb|fool|moron|imbecile|ugly|hate you|shut up|shut your|kill you|gonna kill|"
                         r"i'?ll kill|you'?re dead|bitch|bastard|asshole|dick|cunt|whore|worthless|pathetic|disgusting|loser|"
                         r"scum|filth|trash|coward|liar|n'wah|s'wit|fetcher|milk-drinker|smoothskin|or else|piece of)\b")
    OFFENDED = re.compile(r"(?i)\b(how dare you|(don'?t|do not) appreciate (your|that|being)|watch (your|that) (tone|mouth)|"
                          r"who do you think you are|i'?m not your (servant|slave|dog|errand|lackey|maid)|that'?s (rude|uncalled for)|"
                          r"i('?m| am) offended|the nerve of|i (don'?t|do not) take orders|don'?t (you )?order me|"
                          r"you can'?t (just )?order|mind your manners|a little respect|some respect|not appreciated|"
                          r"your tone|sharp tongue|(be|a bit|a little|much|lot|bit) more polite|more politely|your temper|"
                          r"patience (wears|is wearing|grows|is growing|runs|is running) thin|so aggressively|"
                          r"(quite|rather|very|awfully|so|pretty) (brusque|rude|curt)|(talk|speak) to me like that|"
                          r"where are your manners|no need (to be|for) (so |that )?(rude|harsh|nasty|tone))\b")
    _DISP_DOWN = re.compile(r"\s*\[\s*DISP(?:OSITION)?\s*:\s*-\s*\d+\s*\]", re.I)

    def hostile(self, player_text: str) -> bool:
        return bool(self.HOSTILE.search(player_text or ""))

    def allow_disposition(self, npc_id: str, name: str, delta: int, player_text: str = "") -> int:
        """A disposition drop only for a real insult or threat; an order or a blunt question costs nothing."""
        if delta >= 0:
            return delta
        conv = self._conv.get(self._sid_for(npc_id, name), {})
        return delta if self.hostile(player_text or conv.get("player_text", "")) else 0

    PROMPT_LEAK = re.compile(
        r"(?i)(?:\bwrite (?:only|exactly) (?:line|\d+|one|two|three|four|five|six)\b|"
        r"\beach speaker (?:picks up|answers)\b|\breply with (?:only|exactly|one)\b|"
        r"\bin the form ['\"]?speaker name|\blines so far:|\bscene direction \(private|"
        r"\bthis is the last line:|\bdo not force one turn per npc\b).*$",
        re.S,
    )

    @classmethod
    def strip_prompt_leak(cls, text: str) -> str:
        if not text:
            return ""
        cleaned = cls.PROMPT_LEAK.sub("", text).strip().rstrip(",;:- ")
        if cleaned and cleaned[-1] not in ".!?\"'":
            cleaned += "."
        return cleaned if len(cleaned.split()) >= 3 else ""

    META = re.compile(r"\b(as an ai|language model|my (prompt|instructions|programming)|role-?play|this game|npc|the player|"
                      r"game master|character sheet|system message)\b", re.I)
    NARRATION = re.compile(r"^\s*[\*(]|\*[^*]{2,}\*|\(\s*[a-z][^)]{3,}\)")
    # anything outside Latin letters (accents allowed, for Dunmer and Imperial names) and ordinary punctuation
    FOREIGN = re.compile("[^\u0000-ɏ‐-‧‰-› -ÿ]")
    ALLOWED_CAPS = set("""i i'm i'll i've i'd mister mr mrs ms miss sir ma'am madam god gods ok okay yes no hey oh ah well
    listen look hah huh hmm see now then sure aye nay thanks thank sorry please what who where when why how but and so
    if the a an my your our their his her its this that these those it we you they he she there here just still maybe
    monday tuesday wednesday thursday friday saturday sunday january february march april may june july august
    september october november december north south east west you're you've you'll you'd we're we've we'll they're
    they've it's that's name's he's she's there's here's what's who's let's don't can't won't didn't isn't ain't""".split())

    def _known_name(self, phrase: str, context: str) -> bool:
        low = phrase.lower().strip()
        if not low or low in self.ALLOWED_CAPS or low in context:
            return True
        con = self._lore()
        if con is None:
            return True
        if self._names is None:
            with self._lock:
                self._names = {r[0] for r in con.execute("SELECT lname FROM names")}
        if low in self._names:
            return True
        words = low.split()
        if len(words) == 1:
            if low not in self._vocab_cache:
                self._vocab_cache[low] = con.execute("SELECT 1 FROM vocab WHERE word=?", (low,)).fetchone() is not None
            return self._vocab_cache[low]
        if low not in self._phrase_cache:
            try:
                q = '"' + re.sub(r"[^\w\s']", " ", low) + '"'
                self._phrase_cache[low] = con.execute("SELECT 1 FROM docs_fts WHERE docs_fts MATCH ? LIMIT 1", (q,)).fetchone() is not None
            except sqlite3.Error:
                self._phrase_cache[low] = True
        return self._phrase_cache[low]

    def invented_names(self, sentence: str, context: str) -> list[str]:
        out = []
        for m in re.finditer(r"(?<![\w'\-])((?:[A-Z][\w'\-]*)(?:\s+(?:of|the|de|of the)?\s*(?:[a-z]{1,3}-)?[A-Z][\w'\-]*)*)",
                             sentence):
            phrase = m.group(1).strip()
            start = m.start(1)
            before = sentence[:start].rstrip()
            sentence_start = not before or before[-1] in ".!?\"'"
            parts = phrase.split()
            if sentence_start and len(parts) == 1:
                continue
            while parts and (parts[0].lower() in self.ALLOWED_CAPS or parts[0].lower() in STOP):
                parts = parts[1:]   # "I'm Squire Maxson" -> "Squire Maxson"
            if not parts or not parts[0][0].isupper():
                continue
            phrase = " ".join(parts)
            phrase = re.sub(r"'s$", "", phrase)
            if len(phrase) < 3:
                continue
            if not self._known_name(phrase, context):
                if sentence_start and len(parts) > 1 and self._known_name(re.sub(r"'s$", "", " ".join(parts[1:])), context):
                    continue   # "Ask Shadbak gra-Burbug": a capitalised first word, then a real name
                out.append(phrase)
        return out

    def problems(self, npc_sid: str, sentence: str, context: str = "", creature: bool = False, first: bool = False,
                 early: bool = False, player_text: Optional[str] = None) -> list[str]:
        out: list[str] = []
        if player_text is not None and self.OFFENDED.search(sentence) and not self.hostile(player_text):
            out.append("it takes offence at something ordinary the player said; stay even-tempered, refuse or grumble at most")
        if early:   # the opening lines of a conversation are where a shared template shows
            worn = self.worn_phrases(npc_sid)
            hit = [g for g in self._grams(sentence) if g in worn]
            if hit:
                out.append(f"it reuses wording other characters keep using (\"{hit[0]}\")")
        stock = next((m for m in (p.search(sentence) for p in self.STOCK) if m), None)
        if stock:
            out.append(f"it uses a stock, generic phrase (\"{stock.group(0)}\")")
        if self.META.search(sentence):
            out.append("it breaks character by mentioning games, AI or the player as 'the player'")
        if self.NARRATION.search(sentence):
            out.append("it narrates actions instead of only speaking")
        if len(sentence.split()) > 30:
            out.append("it is too long to speak in one breath")
        rep = self.repeat_problem(npc_sid, sentence)
        if rep:
            out.append(rep)
        if self.FOREIGN.search(sentence):
            out.append("it slips into another language or script; speak only English")
        lead = re.match(r"\s*([A-Za-z']+)\s*[,.!…—-]", sentence)
        if lead and len(lead.group(1)) <= 8:
            word = lead.group(1).lower()
            recent = [r[0] for r in self._state().execute(
                "SELECT text FROM said WHERE npc=? ORDER BY id DESC LIMIT 6", (npc_sid,))]
            if sum(1 for r in recent if re.match(rf"\s*{re.escape(word)}\s*[,.!…—-]", r, re.I)) >= 2:
                out.append(f"it starts with \"{lead.group(1)}\" again, a word this character keeps leaning on")
        if first:
            shape = self.opener(sentence)
            s3 = " ".join(shape.split()[:3])
            if len(s3.split()) >= 3:   # "The sun is..." twice in five NPCs is already a pattern
                rows = self._state().execute("SELECT opener FROM said WHERE npc<>? ORDER BY id DESC LIMIT 60",
                                             (npc_sid,)).fetchall()
                if any((r[0] or "").startswith(s3) for r in rows):
                    out.append("it opens the same way other characters keep opening")
        if not creature:
            names = self.invented_names(sentence, context)
            if names:
                out.append("it names something that does not exist here (" + ", ".join(names[:3]) + ")")
        return out

    def begin(self, npc: Npc, system_prompt: str) -> None:
        conv = self._conv.setdefault(npc.sid, {"given": set()})
        conv["context"] = (system_prompt or "").lower()
        conv["system"] = system_prompt or ""
        conv["changed"] = False
        conv["first"] = True
        conv["n"] = 0

    def review_sentence(self, npc_id: str, name: str, sentence: str, player_text: str = "", creature: bool = False) -> str:
        """The sentence to speak: as is, rewritten once, or '' to drop it."""
        self.touch()
        sentence = (sentence or "").strip()
        if not sentence:
            return ""
        label = re.match(r"\s*(?:(?:Name|Speaker|NPC|Character)\s*:\s*)?([A-Z][\w'\-]*(?:\s+[A-Z][\w'\-]*){0,3})\s*:\s+",
                         sentence)
        if label and set(label.group(1).lower().split()) & {w.lower() for w in re.findall(r"[\w'\-]{3,}", name or "")}:
            sentence = sentence[label.end():].strip()   # "Dynari: My feet..." -> the speaker label is not speech
            if not sentence:
                return ""
        if self.PROMPT_LEAK.search(sentence):
            self.log(f"[NPC ENGINE] stripped prompt leak in {name}: {sentence!r}")
            sentence = self.strip_prompt_leak(sentence)
            if not sentence:
                return ""
        sentence = clean_spoken(name, sentence)
        sid = self._sid_for(npc_id, name)
        conv = self._conv.setdefault(sid, {"given": set()})
        context = conv.get("context", "") + " " + (player_text or "").lower() + " " + (name or "").lower()
        first = conv.get("first", True)
        conv["first"] = False
        early = conv.get("n", 0) < 3
        conv["n"] = conv.get("n", 0) + 1
        player_text = player_text or conv.get("player_text", "")
        probs = self.problems(sid, sentence, context, creature, first, early, player_text)
        if not probs:
            self.record(sid, sentence)
            return sentence
        soft = ("names something", "too long", "opens the same way", "keeps leaning", "keep using")
        if all(any(k in p for k in soft) for p in probs):
            # Style notes only: the model's own in-character line beats a rewrite written without the character.
            self.record(sid, sentence)
            return sentence
        fixed = self._rewrite(name, sentence, probs, player_text, persona=conv.get("system", ""))
        conv["changed"] = True
        if fixed:
            conv["last_fix"] = fixed
        if fixed:
            hard = [p for p in self.problems(sid, fixed, context, creature) if "too long" not in p]
            if hard:   # one more try, free of the old wording: a fresh line beats a patched stock one
                again = self._rewrite(name, fixed, hard, player_text, fresh=True, persona=conv.get("system", ""))
                if again and not [p for p in self.problems(sid, again, context, creature) if "too long" not in p]:
                    fixed, hard = again, []
                    conv["last_fix"] = again
            if not hard:
                self.log(f"[NPC ENGINE] fixed line for {name}: {sentence!r} -> {fixed!r} ({'; '.join(probs)})")
                self.record(sid, fixed)
                return fixed
        if all(any(k in p for k in ("names something", "too long", "opens the same way", "keeps leaning", "keep using"))
               for p in probs):
            self.record(sid, sentence)  # better a slightly long or unverifiable line than silence
            return sentence
        self.log(f"[NPC ENGINE] dropped line for {name}: {sentence!r} ({'; '.join(probs)})")
        return ""

    def _sid_for(self, npc_id: str, name: str) -> str:
        with self._lock:
            for (rid, rname), npc in self._resolved.items():
                if rid == str(npc_id or "") and (not name or rname == name):
                    return npc.sid
        return str(npc_id or name or "").strip() or "unknown"

    def _rewrite(self, name: str, sentence: str, probs: list[str], player_text: str, fresh: bool = False,
                 persona: str = "") -> str:
        if self._llm is None:
            return ""
        # The rewrite speaks as the same character under the same rules (personality, memories, Rated M
        # romance guidelines); without them it produced flat, characterless stock answers.
        role = (persona.strip() + "\n\n") if persona.strip() else ""
        if fresh:
            system = (f"{role}You now write one spoken line for {name}, a character in {self.title}, true to everything "
                      "above. Reply with only the spoken line.")
            user = (f"The player said: \"{_clip(player_text, 300)}\"\nA draft answer was: \"{sentence}\"\n"
                    f"It failed because {'; '.join(probs)}.\nWrite a different answer that responds to exactly what the "
                    f"player said, in {name}'s own voice, mood and attitude, one or two spoken sentences. Use none of the "
                    "draft's wording and no greeting formula.")
            try:
                raw = self._llm(system, [{"role": "user", "text": user}], 60) or ""
            except Exception as _err:
                _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:2096] failed: raw = self._llm(system, [{'role': 'user', 'text': user}], 60) or '': %r", _err)
                return ""
            raw = re.sub(r"<(think|thought)>.*?</\1>", "", raw, flags=re.S | re.I).strip()
            raw = raw.splitlines()[0].strip() if raw else ""
            return re.sub(r"^[A-Z][\w' .\-]{0,40}:\s+", "", raw).strip().strip('"').strip()
        system = (f"{role}You now fix one spoken line for {name}, a character in {self.title}, true to everything above. "
                  "Keep the meaning, the heat and the character's voice. Reply with only the corrected spoken line.")
        user = (f"The player said: \"{_clip(player_text, 300)}\"\nThe line: \"{sentence}\"\nProblems: {'; '.join(probs)}.\n"
                "Rewrite it as natural speech (one or two sentences) that fixes every problem. If it named something "
                "that doesn't exist, say it without that name. If it was a stock phrase, say it the way only this person would.")
        try:
            raw = self._llm(system, [{"role": "user", "text": user}], 70) or ""
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:2108] failed: raw = self._llm(system, [{'role': 'user', 'text': user}], 70) or '': %r", _err)
            return ""
        raw = re.sub(r"<(think|thought)>.*?</\1>", "", raw, flags=re.S | re.I).strip()
        raw = raw.splitlines()[0].strip() if raw else ""
        raw = re.sub(r"^[A-Z][\w' .\-]{0,40}:\s+", "", raw)  # "Name: ..."
        return raw.strip().strip('"').strip()

    TAGS = re.compile(r"(\s*\[[A-Z_]+(?::[^\]]*)?\])+\s*$")

    def finish_reply(self, npc_id: str, name: str, reply: str, streamed: Optional[Sequence[str]], player_text: str = "",
                     creature: bool = False) -> str:
        """The reply to keep after the model finished. Streamed sentences were already reviewed one by one."""
        sid = self._sid_for(npc_id, name)
        conv = self._conv.setdefault(sid, {"given": set()})
        conv["first"] = streamed is None   # streamed sentences were reviewed already; the next reply starts fresh
        reply = reply or ""
        if not self.hostile(player_text or conv.get("player_text", "")) and self._DISP_DOWN.search(reply):
            self.log(f"[NPC ENGINE] {name}: disposition drop cancelled (nothing hostile was said)")
            reply = self._DISP_DOWN.sub("", reply)
        m = self.TAGS.search(reply)
        tags = m.group(0).strip() if m else ""
        body = reply[: m.start()] if m else reply
        if streamed is not None:
            if conv.get("changed") and streamed:
                conv["changed"] = False
                streamed = [self._DISP_DOWN.sub("", s) if not self.hostile(player_text) else s for s in streamed]
                return (" ".join(s for s in streamed if s) + (" " + tags if tags else "")).strip()
            if not streamed and conv.get("changed"):
                # Every streamed sentence was dropped. Never fall back to the raw, unreviewed reply.
                conv["changed"] = False
                self.log(f"[NPC ENGINE] {name}: every sentence of the reply was dropped; nothing spoken "
                         f"(raw reply was {_clip(body, 160)!r})")
                return tags
            return reply
        sentences = [s for s in re.split(r"(?<=[.!?])\s+", body.strip()) if s.strip()]
        kept = [self.review_sentence(npc_id, name, s, player_text, creature) for s in sentences]
        kept = [k for k in kept if k]
        conv["first"] = True
        if not kept:
            fix = conv.pop("last_fix", "")
            return (fix + (" " + tags if tags else "")).strip() if fix else reply  # never leave the player with silence
        return (" ".join(kept) + (" " + tags if tags else "")).strip()

    DEFLECT = ("We've been over that. Ask me something else.", "I've said my piece on that one.", "Nothing more to add there.",
               "You heard me the first time.", "Let's talk about something new.", "That's all I know about it, honestly.")

    def deflection(self, npc_id: str, name: str) -> str:
        sid = self._sid_for(npc_id, name)
        recent = set(self._recent_own(sid, 10))
        options = [d for d in self.DEFLECT if " ".join(_tokens(d)) not in recent] or list(self.DEFLECT)
        return _pick(options, sid, time.time() // 60)

    # ------------------------------------------------------------------------------------------- prompt assembly
    def prompt_sections(self, npc: Npc, memory: Optional[Mapping[str, Any]] = None) -> dict[str, list[str]]:
        """Everything the engine adds to a new conversation's fixed system prompt."""
        self.touch()
        self.dm_note(npc)
        self.note_talk(npc, str((memory or {}).get("long_term_summary") or ""))
        out: dict[str, list[str]] = {"standard": list(CREATURE_STANDARD if npc.creature else STANDARD)}
        out["identity"] = self.sheet_lines(npc) + self.dm_lines(npc)
        if npc.cell and not npc.creature:
            out["identity"].insert(1, f"- Current location & station: You are standing inside {npc.cell} right now (never speak of it as a distant town), and your actual station/role is {npc.cls or 'local resident'} (never claim guard watch, noble orders, or services outside your role).")
        if not npc.creature:
            out["identity"] += self.world_lines(npc)
            out["identity"] += self.canon_lines(npc)
            kind, samples = self.voice_samples(npc)
            if samples:
                head = ("## How you talk (lines you have really said; match this voice, never repeat them word for word)"
                        if kind == "own" else
                        "## How people like you talk (match the voice, never copy the words)")
                out["identity"] += [head] + [f'- "{s}"' for s in samples]
            out["identity"] += self.day_lines(npc)
            out["identity"] += ["## How you open this conversation", f"- When you first speak, {self.opening_angle(npc)}."]
            facts = self.knowledge(npc)
            conv = self._conv.setdefault(npc.sid, {"given": set()})
            conv["given"] = {i for i, _ in facts}
            if facts:
                out["knowledge"] = ["## What you know (real facts of this world; use what fits, never recite)"] + [l for _, l in facts]
            if npc.modded:
                out.setdefault("knowledge", []).append(
                    f"- Your authored record belongs to {npc.plugin.rsplit('.', 1)[0]}; do not infer how long you have lived here. "
                    "Talk about your own place and people.")
        out["gossip"] = self.social_news(npc.sid, npc.cell, npc.disposition)
        out["avoid"] = self.avoid_lines(npc)
        return out

    def shape_prompt(self, lines: Sequence[str], npc: Npc, memory: Optional[Mapping[str, Any]] = None,
                     action_entries: Iterable[str] = (), player_cell: str = "") -> list[str]:
        """Apply the engine to a system prompt laid out as '## ...' sections (the six shared ports)."""
        self.sync_events(action_entries, player_cell or npc.cell)
        sec = self.prompt_sections(npc, memory)
        out: list[str] = []
        lines = [ln for ln in lines if not any(str(ln).startswith(d) for d in DROPPED_LINES)]
        i = 0
        placed_identity = placed_where = False
        while i < len(lines):
            ln = lines[i]
            if ln.startswith("### Recent events here"):
                # replaced by gossip: what reached this NPC, when it could have
                i += 1
                while i < len(lines) and not lines[i].startswith("#") and lines[i].strip():
                    i += 1
                if sec.get("gossip"):
                    out += sec["gossip"]
                continue
            out.append(ln)
            if ln.startswith("## How you speak") or ln.startswith("## How you behave"):
                out += list(sec["standard"])[1:]
            if ln.startswith("## Who you are"):
                j = i + 1
                while j < len(lines) and not lines[j].startswith("## "):
                    out.append(lines[j])
                    j += 1
                out += [""] + sec["identity"]
                placed_identity = True
                i = j
                continue
            if ln.startswith("## Where you are"):
                j = i + 1
                while j < len(lines) and not lines[j].startswith("## "):
                    if lines[j].startswith("### Recent events here"):
                        break
                    out.append(lines[j])
                    j += 1
                placed_where = True
                i = j
                continue
            i += 1
        if not any(l.startswith("## How you speak") or l.startswith("## How you behave") for l in lines):
            out = list(sec["standard"]) + [""] + out
        if not placed_identity:
            out += [""] + sec["identity"]
        if sec.get("gossip") and not any(l.startswith("### Secondhand news") for l in out):
            out += [""] + sec["gossip"]
        if sec.get("knowledge"):
            out += [""] + sec["knowledge"]
        if sec.get("avoid"):
            out += [""] + sec["avoid"]
        prompt = "\n".join(out)
        self.begin(npc, prompt)
        return out


# ----------------------------------------------------------------------------------------------- module API
_MIND: Optional[Mind] = None


_LLM_FALLBACK: Optional[Callable[[], None]] = None


def set_llm_fallback(fn: Callable[[], None]) -> None:
    """main.py hands over a way to bind the player's configured model (used by the DM page before anyone has talked)."""
    global _LLM_FALLBACK
    _LLM_FALLBACK = fn


def configure(game: str, backend_root: Any, game_root: Any = None, package: str = "", log: Callable[[str], None] = print) -> Mind:
    """Once per process: the game's mind, with its lore library building in the background."""
    global _MIND
    if _MIND is None or _MIND.game != game:
        _MIND = Mind(game, Path(backend_root), Path(game_root) if game_root else None, package or (__package__ or ""), log=log)
        _MIND.start_library()
    return _MIND


def mind() -> Optional[Mind]:
    return _MIND


def safe(fn: Callable, *args: Any, default: Any = None, **kwargs: Any) -> Any:
    """Run an engine call; on any error, log it and carry on with ``default`` (a reply always goes out)."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # pragma: no cover - defensive
        try:
            (_MIND.log if _MIND else print)(f"[NPC ENGINE] {getattr(fn, '__name__', 'call')} failed: {e}")
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[npc_mind.py:2284] failed: (_MIND.log if _MIND else print)(f'[NPC ENGINE] {getattr(fn, '__name__': %r", _err)
            pass
        return default
