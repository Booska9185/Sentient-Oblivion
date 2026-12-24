"""Sentient World Engine: the Creation-family adapter (Skyrim SE/LE, Fallout 3/NV/4, Morrowind via OpenMW,
Oblivion via its bridge).

Master copy: "Sentient World Engine/world_adapter.py", stamped next to world_engine.py into each game's Python
package by stamp_world.py. It turns the game's own data (the lore library each game builds from its load order, the
relationship records where the game has them) and the daemon's payloads into the core's terms, and gives the
daemon small calls for its hooks. Each game is its own world: every path here is inside that game's own folder.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from . import world_engine as we

SETTINGS = {
    "skyrimse": "Skyrim", "skyrimle": "Skyrim", "fallout4": "the Commonwealth", "fallout3": "the Capital Wasteland",
    "newvegas": "the Mojave Wasteland", "morrowind": "Morrowind", "oblivion": "Cyrodiil",
}

# Tamriel's months (Morrowind sends a full date: "20:13, 16 Last Seed, 3E 427 (Evening)")
MONTHS = ["morning star", "sun's dawn", "first seed", "rain's hand", "second seed", "midyear", "sun's height",
          "last seed", "hearthfire", "frostfall", "sun's dusk", "evening star"]
MONTH_DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

# What a scheduled AI package is, from words in its editor id (the same habits in all seven games' data):
# (words, activity as people say it, the spot where people meet then)
_ACTIVITY_RULES = [
    (("sleep", "nap", "bed"), "sleep", "sleep"),
    (("breakfast", "lunch", "dinner", "supper", "eat", "food", "meal"), "a meal", "meal"),
    (("tavern", "inn", "taphouse", "saloon", "drink", "pub", "bar", "banneredmare", "huntsman", "cantina", "lantern"),
     "time at the inn", "inn"),
    (("pray", "worship", "temple", "chapel", "church", "shrine", "priest", "sermon", "preach"), "prayer at the temple", "temple"),
    (("market", "vendor", "shop", "store", "stall", "sell", "merchant", "counter"), "work at the market", "market"),
    (("carry", "basket", "sweep", "haul", "chore", "fetch", "water"), "chores", "town"),
    (("forge", "smith", "anvil", "smelt"), "work at the forge", "work"),
    (("farm", "field", "harvest", "crop", "garden"), "work in the fields", "work"),
    (("mine", "mining", "ore"), "work in the mine", "work"),
    (("mill", "chop", "lumber", "wood"), "work at the mill", "work"),
    (("cook", "kitchen"), "cooking", "work"),
    (("fish",), "fishing", "town"),
    (("guard", "post", "watch", "security", "gate", "sentry"), "guard duty", "post"),
    (("work", "shift", "serve", "service", "craft", "tend", "labor", "labour", "repair"), "work", "work"),
    (("practice", "train", "spar", "drill"), "training", "work"),
    (("read", "study", "library", "college", "research", "lecture"), "study", "work"),
    (("home", "house", "residence", "room", "quarters"), "time at home", "home"),
    (("patrol",), "a walk around town", "town"),
    (("sandbox", "wander", "loiter", "visit", "explore", "relax", "stroll", "sit", "idle", "walk"), "time about town", "town"),
]
_INN_WORDS = ("tavern", "inn", "taphouse", "saloon", "mare", "drink", "pub", "bar", "mess", "dining", "cantina", "lantern",
              "huntsman")
_GUARD_ROLES = ("guard", "soldier", "watch", "sentry", "security", "trooper", "ranger", "legion", "paladin", "knight")

# relationship records (Skyrim and Fallout 4 RELA records, from every plugin in the load order, as the lore library
# carries them) -> tie kinds
_REL_KIND = {
    "spouse": "spouse", "courting": "suitor", "siblings": "sibling", "parent child": "family",
    "grandparent grandchild": "family", "great grandparent greatgrandchild": "family", "aunt uncle": "family",
    "grand aunt uncle": "family", "cousins": "family", "in law parent child": "family", "in law brother sister": "family",
    "in law aunt uncle": "family", "in law grandparent grandchild": "family", "boss employee": "coworker",
    "master assistant": "coworker", "business partners": "coworker", "jarl housecarl": "coworker",
    "jarl steward": "coworker", "favor target": "acquaintance",
}
_REL_RANK = {"lover": "lover", "confidant": "friend", "friend": "friend", "ally": "friend", "acquaintance": "acquaintance",
             "rival": "rival", "foe": "enemy", "enemy": "enemy", "archnemesis": "enemy"}
# the games whose data has relationship records
_RELATION_GAMES = ("skyrimse", "skyrimle", "fallout4")
# The land a town is in, as its people would name it, when that is not the game's main land: DLC lands, other planes
# and new-lands mods (a world this table does not know keeps the name the game data gives it). City worldspaces inside
# the main land (Diamond City, Sanctuary Hills) are the main land.
_MAIN_LANDS = {
    "skyrimse": ("skyrim", "avoidance exterior"), "skyrimle": ("skyrim", "avoidance exterior"),
    "fallout4": ("commonwealth", "diamond city", "sanctuary hills"),
    "fallout3": ("wasteland", "adams air force base"),
    "newvegas": ("mojave wasteland",),
    "oblivion": ("pale pass",),
    "morrowind": (),
}
_LAND_NAMES = {
    "the island": "the Island (Far Harbor)", "realm of sheogorath": "the Shivering Isles",
    "wasteland": "the Capital Wasteland", "capital wasteland": "the Capital Wasteland",
    "adams air force base": "the Capital Wasteland", "the pitt": "the Pitt", "sacred bog": "Point Lookout",
    "soul cairn": "the Soul Cairn", "big mt": "the Big MT", "the divide": "the Divide",
    "plane of oblivion": "Oblivion", "realm of oblivion": "Oblivion", "wastes of oblivion": "Oblivion",
}


def _squash(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


# townsfolk trades by class name, for a game without daily schedules (Morrowind's classes; whole words, so a
# "Witchhunter" is not a hunter)
_TOWNSFOLK = re.compile(r"\b(commoner|noble|pauper|trader|smith|publican|pawnbroker|clothier|bookseller|alchemist|"
                        r"apothecary|enchanter|savant|guard|ordinator|armiger|farmer|herder|miner|shipmaster|caravaner|"
                        r"gondolier|guild guide|master-at-arms|drillmaster|wise woman|hunter|merchant|innkeeper|tailor|"
                        r"baker|brewer|fisher)\b", re.I)


def classify_package(edid: str, role: str = "") -> tuple[str, str]:
    low = str(edid or "").lower()
    guard = any(g in str(role or "").lower() for g in _GUARD_ROLES)
    for words, activity, spot in _ACTIVITY_RULES:
        if any(w in low for w in words):
            if spot == "meal":
                return activity, "inn" if any(w in low for w in _INN_WORDS) else "home"
            if activity == "a walk around town" and guard:
                return "guard duty", "post"
            return activity, spot
    return "", "town"


def parse_clock(value: Any) -> tuple[Optional[float], Optional[float]]:
    """(time of day in hours, absolute hours if the game sent a date). Unknown formats give (None, None)."""
    text = str(value or "").strip()
    if not text:
        return None, None
    m = re.match(r"^(\d{1,2}):(\d{2})", text)
    if not m:
        try:
            h = float(text)
        except ValueError:
            return None, None
        return (h % 24.0, None) if 0 <= h < 48 else (None, None)
    tod = int(m.group(1)) % 24 + int(m.group(2)) / 60.0
    d = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(re.escape(x) for x in MONTHS) + r")\b.*?(\d)E\s*(\d{1,4})",
                  text, re.IGNORECASE)
    if not d:
        return tod, None
    day, month, era, year = int(d.group(1)), MONTHS.index(d.group(2).lower()), int(d.group(3)), int(d.group(4))
    day_of_year = sum(MONTH_DAYS[:month]) + max(0, day - 1)
    return tod, float(((era * 1000 + year) * 365 + day_of_year) * 24) + tod


class CreationAdapter:
    """The game's data, read once in the background: people, places, ties, and how to voice them."""

    def __init__(self, game: str, game_root: str, *, lineage_fn: Optional[Callable[[str], list[str]]] = None) -> None:
        self.game = game
        self.game_root = game_root
        self.setting = SETTINGS.get(game, "the world")
        from . import lore_index
        self.lore_path = str(lore_index.authoritative_path(Path(game_root), game))
        self._lineage_fn = lineage_fn
        self.town_world: dict[str, str] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------------------------------------- static data
    def attestation_generation(self) -> int | None:
        from . import lore_index
        from pathlib import Path
        return lore_index.attestation_token(Path(self.lore_path))

    def _lore(self) -> sqlite3.Connection:
        if self.attestation_generation() is None:
            raise we.WorldEngineError(f"the lore library {self.lore_path} is not currently attested")
        return sqlite3.connect(f"file:{self.lore_path}?mode=ro", uri=True)

    def roster(self) -> dict[str, dict]:
        con = self._lore()
        try:
            rows = con.execute("SELECT name, race, class, packages, creature, home, town, world FROM npcs WHERE name<>''").fetchall()
        finally:
            con.close()
        counts: dict[str, int] = {}
        for r in rows:
            k = we.pid(r[0])
            counts[k] = counts.get(k, 0) + 1
        out: dict[str, dict] = {}
        worlds: dict[str, dict[str, int]] = {}
        for name, race, cls, packages, creature, home, town, world in rows:
            p_id = we.pid(name)
            if not p_id or counts.get(p_id, 0) > 2 or we.TITLES.issuperset(p_id.split()):
                continue
            if town and world:
                worlds.setdefault(town, {}).setdefault(world, 0)
                worlds[town][world] += 1
            schedule = []
            try:
                pk = json.loads(packages or "[]")
            except ValueError as exc:
                we.log(f"[WORLD ERROR] the lore library has unreadable packages for {name}: {exc}")
                pk = []
            for x in pk if isinstance(pk, list) else []:
                if not isinstance(x, dict):
                    continue
                try:
                    hour, dur = float(x.get("hour", -1)), float(x.get("dur", 0) or 0)
                except (TypeError, ValueError) as exc:
                    we.log(f"[WORLD ERROR] the lore library has an unreadable package time for {name}: {x!r} ({exc})")
                    continue
                if hour < 0 or dur <= 0:
                    continue
                activity, spot = classify_package(x.get("edid") or "", cls or "")
                if spot in ("home", "work", "meal"):
                    spot = f"{spot}:{(home or town or '').lower()}"
                schedule.append((hour, dur, activity, spot))
            role = str(cls or "")
            child = "child" in role.lower() or "child" in str(race or "").lower()
            info = {"name": name, "race": race or "", "role": role, "kind": "creature" if creature else "person",
                    "town": town or "", "home": home or "", "child": child, "schedule": schedule}
            old = out.get(p_id)
            if old is None or (not old["town"] and town) or len(schedule) > len(old["schedule"]):
                out[p_id] = info
        self.town_world = {t: max(w.items(), key=lambda kv: kv[1])[0] for t, w in worlds.items()}
        # who lives a settled town life (the core needs a few per settlement): where the game has daily schedules,
        # someone with one; where it has none (Morrowind), someone whose class is a townsfolk trade. Never someone in
        # the wilderness: Morrowind names its open land by region ("Ashlands Region"), and a region is not a town.
        scheduled_game = any(info["schedule"] for info in out.values())
        for info in out.values():
            if info["town"].endswith(" Region"):
                info["settled"] = False
            elif scheduled_game:
                info["settled"] = bool(info["schedule"])
            else:
                info["settled"] = bool(_TOWNSFOLK.search(info["role"]))
        return out

    def places(self) -> dict[str, str]:
        con = self._lore()
        try:
            out = {str(name).lower(): str(town) for town, name in con.execute("SELECT town, name FROM places") if name and town}
            for home, town in con.execute("SELECT DISTINCT home, town FROM npcs WHERE home<>'' AND town<>''"):
                out.setdefault(str(home).lower(), str(town))
            for (town,) in con.execute("SELECT DISTINCT town FROM places"):
                out.setdefault(str(town).lower(), str(town))
        finally:
            con.close()
        return out

    def seed_ties(self, roster: Mapping[str, dict]) -> list[tuple[str, str, str, str]]:
        seeds: dict[tuple[str, str], tuple[str, str]] = {}

        def put(a: str, b: str, kind: str, lead: str = "", strong: bool = True) -> None:
            if not a or not b or a == b:
                return
            key = tuple(sorted((a, b)))
            if key in seeds and not strong:
                return
            seeds[key] = (kind, lead)

        # 1. the game's own relationship records (Skyrim, Fallout 4: RELA), from the lore library: the official game
        #    and every mod in the load order
        rel_count = 0
        if self.game in _RELATION_GAMES:
            con = self._lore()
            try:
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relations'").fetchone() is None:
                    rows = []
                    we.log(f"[WORLD ERROR] {self.game}: the lore library has no relationship records yet (it was built "
                           "before they were read); they load when the NPC engine rebuilds it")
                else:
                    rows = con.execute("SELECT na.name, nb.name, r.rank, r.kind FROM relations r "
                                       "JOIN npcs na ON na.key = r.a JOIN npcs nb ON nb.key = r.b").fetchall()
            finally:
                con.close()
            for a_name, b_name, rank, rel_kind in rows:
                a, b = we.pid(a_name), we.pid(b_name)
                if a not in roster or b not in roster:
                    continue
                kind = _REL_RANK.get(rank) if rank in ("rival", "foe", "enemy", "archnemesis") else None
                kind = kind or _REL_KIND.get(rel_kind) or _REL_RANK.get(rank)
                if kind:
                    put(a, b, kind, a if kind == "suitor" else "")
                    rel_count += 1
        # 2. households: named people who share a small home
        homes: dict[str, list[str]] = {}
        for p_id, info in roster.items():
            if info.get("kind") == "person" and info.get("home") and info.get("home") != info.get("town"):
                homes.setdefault(f"{info['town']}|{info['home']}", []).append(p_id)
        house_count = 0
        for members in homes.values():
            if 2 <= len(members) <= 6:
                for i, a in enumerate(members):
                    for b in members[i + 1:]:
                        put(a, b, "household", strong=False)
                        house_count += 1
        # 3. family names: people in one town who share a surname
        surnames: dict[str, list[str]] = {}
        for p_id, info in roster.items():
            parts = we.display_base(info.get("name")).split()
            if info.get("kind") != "person" or len(parts) < 2 or parts[0].lower() in we.TITLES or not info.get("town"):
                continue
            last = parts[-1].lower()
            if len(last) >= 4 and last not in ("guard", "settler", "trader", "merchant", "soldier", "the"):
                surnames.setdefault(f"{info['town']}|{last}", []).append(p_id)
        fam_count = 0
        for members in surnames.values():
            if 2 <= len(members) <= 6:
                for i, a in enumerate(members):
                    for b in members[i + 1:]:
                        put(a, b, "family", strong=False)
                        fam_count += 1
        we.log(f"[WORLD] {self.game}: ties from the game data: {rel_count} relationship records, {house_count} household "
               f"pairs, {fam_count} family-name pairs")
        return [(a, b, kind, lead) for (a, b), (kind, lead) in seeds.items()]

    def scene_rules(self, town: str, place: str) -> str:
        """Game facts and content rules every overheard scene and remark stands on (World Engine hook)."""
        if self.game != "oblivion":
            return ""
        from .prompts import oblivion_scene_rules
        return oblivion_scene_rules(town, place)

    def setting_for(self, town: str) -> str:
        world = self.town_world.get(town, "") if town else ""
        if not world or world.lower() in _MAIN_LANDS.get(self.game, ()):
            return self.setting
        return _LAND_NAMES.get(world.lower(), world)

    def relative_sex(self, name: str) -> str:
        """'female', 'male' or '' (unknown) for someone with no live actor, such as an off-screen relative. The game
        data's generated NPC description says it ("Ahlam is an established female Redguard Priest"); the lore library
        has no sex column. Without this the model guessed, and called Ahlam "he" (2026-12-14, Codex's fix)."""
        if self.game == "oblivion":
            # Oblivion has its own NPC canon (Data/esm_npc_canon.json) with the sex of every Oblivion.esm NPC.
            from pathlib import Path
            from .lore import get_canon_index
            rec = get_canon_index(Path(self.game_root)).lookup(name=name) or {}
            sex = str(rec.get("sex") or "").strip().lower()
            return "female" if sex.startswith("f") else "male" if sex.startswith("m") else ""
        try:
            from prompt_generator import get_canonical_npc_lore
        except ImportError as exc:
            raise we.WorldEngineError(f"{self.game}: the NPC description library (prompt_generator) is missing: {exc}") from exc
        entry = get_canonical_npc_lore(name, name) or {}
        match = re.search(r"\bis an established (female|male)\b", str(entry.get("home_details") or ""), re.I)
        return match.group(1).lower() if match else ""

    def lineage(self, key: str) -> list[str]:
        return list(self._lineage_fn(key)) if self._lineage_fn else []

    # ---------------------------------------------------------------------------------------------- voices
    def _npc(self, info: Mapping[str, Any]):
        from . import npc_mind as _npc_mind
        m = _npc_mind.mind()
        if m is None:
            raise we.WorldEngineError("the NPC engine (npc_mind) is not running, so there are no voice samples")
        target = {"name": info.get("lore_name") or we.display_base(info.get("name")), "race": info.get("race") or ""}
        return m, m.resolve(info.get("game_id") or "", target["name"], target, info.get("place") or "",
                            info.get("kind") == "creature")

    def voice(self, info: Mapping[str, Any]) -> list[str]:
        m, npc = self._npc(info)
        _label, lines = m.voice_samples(npc, 3)
        return list(lines or [])

    def avoid(self, info: Mapping[str, Any]) -> list[str]:
        m, npc = self._npc(info)
        own = [r[0] for r in m._state().execute("SELECT text FROM said WHERE npc=? ORDER BY id DESC LIMIT 2", (npc.sid,))]
        openers = [o for o in (m.overused_openers() or [])[:2] if o]
        return [we.short_line(o) for o in own] + [f"{o}..." for o in openers]


# ================================================================================================ the daemon's calls
_ENGINE: Optional[we.Engine] = None
_ADAPTER: Optional[CreationAdapter] = None
_NEAR: dict[str, list[str]] = {}          # world key -> people who could see what just happened
_SEEN_PATTERNS: set[str] = set()
_START_LOCK = threading.Lock()

_EVENT_RULES = [
    ("killed", re.compile(r"^(?P<who>.+?) was killed by (?P<whom>.+?)(?: in (?P<where>.+?))?\.?$")),
    ("death", re.compile(r"^(?P<who>.+?) (?:died|drowned) in (?P<where>.+?)\.?$")),
    ("arrest", re.compile(r"^(?P<who>.+?) was arrested(?: (?:in|at) (?P<where>.+?))?\.?$")),
    ("fight", re.compile(r"^(?P<who>.+?) entered combat in (?P<where>.+?)\.?$")),
    ("theft", re.compile(r"^(?P<who>.+?) stole (?P<what>.+?)(?: from (?P<whom>.+?))?\.?$")),
]
_IGNORED_EVENTS = re.compile(r"(?i)\b(equipped|unequipped|picked up|searched|read the|read a|reads|used the terminal|"
                             r"placed|rested for|waited for|sold|traded|took|bought|purchased|traveled)\b|"
                             r"^quest journal updated")


def start(game: str, game_root: str, *, world_dir: Optional[Callable[[str], str]] = None,
          log: Callable[[str], None] = print, data_dir: str = "") -> we.Engine:
    """Start the engine for this game (once). world_dir: the daemon's get_world_dir, for the save lineage files."""
    global _ENGINE, _ADAPTER
    with _START_LOCK:
        if _ENGINE is not None:
            return _ENGINE
        we.set_logger(log)

        def lineage(key: str) -> list[str]:
            if world_dir is None:
                return []
            path = os.path.join(world_dir(key), "heard_lineage.json")
            if not os.path.isfile(path):
                return []
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
                rows = raw.get("ancestors", []) if isinstance(raw, dict) and raw.get("version") == 2 else raw
                return [str(w).split("\x1f", 1)[0] for w, _top in reversed(rows)]

        _ADAPTER = CreationAdapter(game, game_root, lineage_fn=lineage)
        _ENGINE = we.Engine(_ADAPTER)
        from . import lore_index   # a changed load order rebuilds the library: the world takes in the new mods then

        def rebuilt(built_game: str, _path: Any, eng: we.Engine = _ENGINE) -> None:
            from pathlib import Path
            if built_game == game and Path(_path).resolve() == Path(eng.adapter.lore_path).resolve():
                eng.reload_static()
        lore_index.on_built(rebuilt)
        _ENGINE.attach(data_dir or os.path.join(game_root, "npc_mind_data"))
        store = _ENGINE.store
        if world_dir is not None:  # a bookmark lives as long as its save's world folder (the daemon prunes those)
            pruner = threading.Timer(120.0, store.prune, args=(lambda key: os.path.isdir(world_dir(key)),))
        else:
            pruner = threading.Timer(120.0, store.prune, args=(lambda key: True, 200))
        pruner.daemon = True  # a pending prune never holds the daemon open when Sentient closes
        pruner.start()
        return _ENGINE


def engine() -> we.Engine:
    if _ENGINE is None:
        raise we.WorldEngineError("the World Engine was not started")
    return _ENGINE


def _entity_info(ent: Mapping[str, Any]) -> Optional[dict]:
    name = str(ent.get("name") or "").strip()
    if not name or name.lower() == "player":
        return None
    etype = str(ent.get("type") or ent.get("entity_type") or ent.get("kind") or "").lower()
    creature = "creature" in etype or str(ent.get("gender") or "").lower() == "creature"
    dead = ent.get("isDead") if ent.get("isDead") is not None else ent.get("is_dead", ent.get("dead"))
    if dead is None and ent.get("alive") is not None:
        dead = not bool(ent.get("alive"))
    try:
        dist = float(ent.get("distance") if ent.get("distance") is not None else ent.get("distance_to_player"))
    except (TypeError, ValueError):
        dist = None
    return {
        "name": name, "race": str(ent.get("race") or ""), "sex": str(ent.get("gender") or ""),
        "role": str(ent.get("class") or ent.get("class_name") or ""), "kind": "creature" if creature else "person",
        "dead": bool(dead) if dead is not None else None,
        "perceives": (dist is not None and dist <= 1500.0 and not dead),
        "game_id": str(ent.get("raw_id") or str(ent.get("id") or ent.get("npc_id") or "").split("#", 1)[0]),
        "lore_name": str(ent.get("raw_name") or ""),
        "child": "child" in str(ent.get("class") or "").lower() or "child" in str(ent.get("race") or "").lower(),
    }


def observe_request(world_id: str, parent_world_id: Any, request_data: Mapping[str, Any]) -> None:
    """Every request the game sends: the clock, the place, who is near and who died."""
    if not world_id:
        return
    eng = engine()
    pdata = request_data.get("player_data") if isinstance(request_data.get("player_data"), Mapping) else {}
    tod, absolute = parse_clock(request_data.get("game_time") or request_data.get("time"))
    people = []
    for ent in list(request_data.get("nearby_entities") or [])[:40]:
        if isinstance(ent, Mapping):
            info = _entity_info(ent)
            if info:
                people.append(info)
    place = str(request_data.get("active_cell") or pdata.get("cell") or "").strip()
    eng.observe(world_id, str(parent_world_id or ""), people=people, place=place, tod=tod, absolute_hours=absolute,
                weather=str(request_data.get("weather") or ""),
                player={"name": pdata.get("name") or request_data.get("player_name") or "", "sex": pdata.get("gender") or ""})
    if people:
        _NEAR[world_id] = [p["name"] for p in people if p.get("perceives")]


def event_text(world_id: str, text: Any, request_data: Mapping[str, Any]) -> None:
    """A sentence the game reported ("X was killed by Y.", "P traveled from A to B.")."""
    sentence = str(text or "").strip()
    if not world_id or not sentence:
        return
    eng = engine()
    place = str(request_data.get("active_cell") or "").strip()
    for kind, rx in _EVENT_RULES:
        m = rx.match(sentence)
        if not m:
            continue
        g = {k: (v or "").strip() for k, v in m.groupdict().items()}
        fields = {"who": g.get("who", ""), "whom": g.get("whom", ""), "what": g.get("what", ""),
                  "where": g.get("where") or place, "public": kind in ("killed", "death", "arrest")}
        witnesses = [n for n in _NEAR.get(world_id, []) if we.pid(n) not in (we.pid(fields["who"]), we.pid(fields["whom"]))]
        eng.event(world_id, kind, fields, witnesses)
        return
    pattern = re.sub(r"\d+", "N", " ".join(sentence.split()[1:4]))
    if pattern not in _SEEN_PATTERNS:  # once per wording: the world keeps only what people would talk about
        _SEEN_PATTERNS.add(pattern)
        why = "the player's own business" if _IGNORED_EVENTS.search(sentence) else "no rule for this wording"
        we.log(f"[WORLD] event not kept as world news ({why}): {sentence[:90]}")


def world_copied(src: str, dst: str) -> None:
    engine().copied(src, dst)


def cast_info(p: Mapping[str, Any], place: str = "") -> dict:
    info = _entity_info(p) or {"name": str(p.get("name") or p.get("id") or "")}
    info["place"] = place
    if not info.get("game_id"):
        info["game_id"] = str(p.get("raw_id") or str(p.get("id") or "").split("#", 1)[0])
    return info


def quotes_for(world_id: str, participants: Sequence[Mapping[str, Any]], place: str) -> list[tuple[str, str, str]]:
    """Words the cast really heard (permanent verbatim memory), as (hearer, speaker, words)."""
    from . import heard_memory
    out = []
    names = [str(p.get("name") or "") for p in participants]
    for p in participants:
        pid_ = str(p.get("id") or "")
        if not pid_:
            continue
        others = [n for n in names if n and n != p.get("name")]
        for line in heard_memory.recall(world_id, pid_, names=others, place=place, limit=2):
            speaker, _sep, rest = line.partition(": ")
            words = re.sub(r"\s*\([^)]*\)\s*$", "", rest).strip()
            if speaker and words:
                out.append((str(p.get("name") or ""), speaker, words))
    return out


def _player_of(request_data: Mapping[str, Any]) -> dict:
    pdata = request_data.get("player_data") if isinstance(request_data.get("player_data"), Mapping) else {}
    return {"name": pdata.get("name") or "", "sex": pdata.get("gender") or ""}


def scene_options(world_id: str, participants: Sequence[Mapping[str, Any]], request_data: Mapping[str, Any],
                  presence: str, *, player_text: str = "", is_continue: bool = False, place: str = "",
                  quotes: Sequence[tuple[str, str, str]] = ()) -> list[dict]:
    """What a group could talk about, from the world's state, for the AI DM to choose from."""
    eng = engine()
    if not eng.static_current():
        raise we.WorldEngineError("the game's people are still loading")
    place = place or str(request_data.get("active_cell") or "")
    return eng.scene_options(world_id, [cast_info(p, place) for p in participants], place=place,
                             presence="face" if player_text else str(presence or ""), player_text=player_text,
                             is_continue=is_continue, quotes=quotes, player=_player_of(request_data))


def plan_listen(world_id: str, participants: Sequence[Mapping[str, Any]], request_data: Mapping[str, Any],
                presence: str, n_lines: int, *, player_text: str = "", is_continue: bool = False,
                place: str = "", quotes: Sequence[tuple[str, str, str]] = (),
                choice: Optional[Mapping[str, Any]] = None, direction: Sequence[str] = (),
                story: Optional[Mapping[str, Any]] = None) -> we.ScenePlan:
    """The scene plan for a group the game already chose, as the AI DM directed it (choice, direction, story).
    Errors raise WorldEngineError (the scene fails visibly)."""
    eng = engine()
    if not eng.static_current():
        raise we.WorldEngineError("the game's people are still loading")
    place = place or str(request_data.get("active_cell") or "")
    return eng.plan_scene(world_id, [cast_info(p, place) for p in participants], place=place,
                          presence="face" if player_text else str(presence or ""), n_lines=n_lines,
                          player_text=player_text, is_continue=is_continue, quotes=quotes,
                          player=_player_of(request_data), choice=choice, direction=direction, story=story)


def bark_options(world_id: str, speaker: Mapping[str, Any], request_data: Mapping[str, Any], presence: str,
                 *, place: str = "") -> list[dict]:
    """What one person could say alone, for the AI DM to choose from."""
    eng = engine()
    if not eng.static_current():
        raise we.WorldEngineError("the game's people are still loading")
    place = place or str(request_data.get("active_cell") or "")
    return eng.bark_options(world_id, cast_info(speaker, place), place=place, presence=str(presence or ""))


def plan_bark(world_id: str, speaker: Mapping[str, Any], request_data: Mapping[str, Any], presence: str,
              *, place: str = "", lines: int = 1, choice: Optional[Mapping[str, Any]] = None,
              angle: str = "") -> we.BarkPlan:
    eng = engine()
    if not eng.static_current():
        raise we.WorldEngineError("the game's people are still loading")
    place = place or str(request_data.get("active_cell") or "")
    return eng.plan_bark(world_id, cast_info(speaker, place), place=place, presence=str(presence or ""), lines=lines,
                         choice=choice, angle=angle)


def mind_block_active(target: Mapping[str, Any]) -> list[str]:
    """'On your mind' for the NPC the player is talking to, in the world of the request being served."""
    eng = engine()
    if not eng.active:
        return []
    if not eng.static_current():
        we.log("[WORLD] 'on your mind' left out of this answer: the game's people are still loading")
        return []
    return eng.mind_lines(eng.active, cast_info(target))
