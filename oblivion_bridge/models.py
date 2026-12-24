"""Wire models for the plugin <-> bridge link (notes/OPEN_MIC_DESIGN.md, "Contract").

Every message is one JSON object per line with a "type" field. Parsing is
forgiving: a missing or malformed field takes a neutral default, so one bad
value from the plugin never stops the brain.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

_FORM_ID = re.compile(r"^(?:0x)?[0-9A-Fa-f]{1,8}$")

# TESPackage types (xOBSE GameForms.h); the plugin may send the code or the name.
_PACKAGE_NAMES = (
    "find", "follow", "escort", "eat", "sleep", "wander", "travel", "accompany",
    "useitemat", "ambush", "fleenotcombat", "castmagic", "combatcontroller",
)
TRAVEL_PACKAGES = {"travel", "escort"}

# Oblivion voice-race mapping: several races share voice actors in Oblivion.esm.
VOICE_RACE_MAP = {
    "argonian": "argonian",
    "khajiit": "argonian",
    "breton": "breton",
    "dark elf": "highelf",
    "dunmer": "highelf",
    "high elf": "highelf",
    "altmer": "highelf",
    "wood elf": "highelf",
    "bosmer": "highelf",
    "imperial": "imperial",
    "nord": "nord",
    "orc": "nord",
    "orsimer": "nord",
    "redguard": "redguard",
    "dremora": "dremora",
    "golden saint": "goldensaint",
    "dark seducer": "darkseducer",
    "sheogorath": "sheogorath",
}


def voice_profile_for(race: str, sex: str, voice_race: str = "", npc_name: str = "") -> str:
    """Resolve an Oblivion actor's race/sex to the unified clone_server ``ob_*`` speaker ID."""
    low_name = text(npc_name).lower()
    if "sheogorath" in low_name:
        return "ob_sheogorath_m"
    raw_race = text(voice_race or race).lower().replace("_", " ").strip()
    mapped = VOICE_RACE_MAP.get(raw_race)
    if mapped is None:
        compact = raw_race.replace(" ", "")
        for key, target in VOICE_RACE_MAP.items():
            if key.replace(" ", "") == compact:
                mapped = target
                break
    mapped = mapped or "imperial"
    g = "f" if text(sex).lower().startswith("f") else "m"
    # Oblivion has no separate Breton female voice folder; Breton women share Imperial female.
    if mapped == "breton" and g == "f":
        mapped = "imperial"
    # Dremora and Sheogorath only have male voice folders in vanilla Oblivion.
    if mapped in {"dremora", "sheogorath"}:
        g = "m"
    return f"ob_{mapped}_{g}"


def text(value: Any, default: str = "") -> str:
    return str(value).replace("\x00", " ").strip() if value is not None else default


def form_id(value: Any) -> str:
    """Normalise a reference to eight upper-case hex digits; "" when absent or invalid."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return f"{value & 0xFFFFFFFF:08X}" if value else ""
    raw = text(value).lower().replace("0x", "")
    return raw.upper().zfill(8) if raw and _FORM_ID.match(raw) and int(raw, 16) else ""


def _number(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _flag(value: Any) -> bool:
    return value is True or value == 1 or str(value).lower() in {"true", "1", "yes"}


def _pos(value: Any) -> tuple[float, float, float]:
    if isinstance(value, (list, tuple)) and len(value) >= 3:
        return (_number(value[0]), _number(value[1]), _number(value[2]))
    return (0.0, 0.0, 0.0)


def _package(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        index = int(value)
        return _PACKAGE_NAMES[index] if 0 <= index < len(_PACKAGE_NAMES) else ""
    return text(value).lower().replace(" ", "")


def _str_tuple(value: Any, limit: int = 16, item_chars: int = 80) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    out: list[str] = []
    for item in value[:limit]:
        cleaned = text(item)[:item_chars]
        if cleaned:
            out.append(cleaned)
    return tuple(out)


@dataclass(frozen=True)
class Detection:
    """One entry of an actor's detection list: 0 Lost, 1 Unseen, 2 Noticed, 3 Seen."""

    state: int = 0
    los: bool = False

    @classmethod
    def from_dict(cls, raw: Any) -> "Detection":
        if not isinstance(raw, dict):
            return cls()
        return cls(int(_number(raw.get("state"))), _flag(raw.get("los")))

    @property
    def sees(self) -> bool:
        return self.state == 3 and self.los


@dataclass(frozen=True)
class FactionRank:
    name: str
    rank: int = 0
    rank_title: str = ""
    id: str = ""

    @classmethod
    def from_raw(cls, raw: Any) -> "FactionRank | None":
        if isinstance(raw, dict):
            nm = text(raw.get("name"))[:80]
            if not nm:
                return None
            return cls(
                name=nm,
                rank=int(_number(raw.get("rank"), 0)),
                rank_title=text(raw.get("rank_title"))[:80],
                id=form_id(raw.get("id")),
            )
        nm = text(raw)[:80]
        return cls(name=nm) if nm else None


@dataclass(frozen=True)
class GearItem:
    name: str
    kind: str = "item"

    @classmethod
    def from_raw(cls, raw: Any) -> "GearItem | None":
        if isinstance(raw, dict):
            nm = text(raw.get("name"))[:80]
            if not nm:
                return None
            return cls(name=nm, kind=text(raw.get("kind") or "item")[:32].lower())
        nm = text(raw)[:80]
        return cls(name=nm, kind="item") if nm else None


def _faction_ranks(raw: Any, limit: int = 10) -> tuple[FactionRank, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[FactionRank] = []
    for item in raw[:limit]:
        parsed = FactionRank.from_raw(item)
        if parsed is not None:
            out.append(parsed)
    return tuple(out)


@dataclass(frozen=True)
class InventoryItem:
    """One stack the player carries (plugin "inventory"). `icon` is relative to textures/menus/icons."""
    name: str
    count: int = 1
    group: str = "misc"
    kind: str = ""
    value: int = 0
    icon: str = ""
    equipped: bool = False


def _inventory_items(raw: Any, limit: int = 300) -> tuple[InventoryItem, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[InventoryItem] = []
    for entry in raw[:limit]:
        if not isinstance(entry, dict):
            continue
        name = text(entry.get("name"))[:80]
        count = int(_number(entry.get("count"), 0))
        if not name or count <= 0:
            continue
        icon = text(entry.get("icon"))[:160].replace("\\", "/")
        if ".." in icon or icon.startswith("/") or ":" in icon:
            icon = ""
        out.append(InventoryItem(
            name=name,
            count=count,
            group=text(entry.get("group") or "misc")[:20].lower(),
            kind=text(entry.get("kind"))[:32].lower(),
            value=max(0, int(_number(entry.get("value"), 0))),
            icon=icon,
            equipped=_flag(entry.get("equipped")),
        ))
    return tuple(out)


def _gear_items(raw: Any, flat_fallback: Any = None, limit: int = 12) -> tuple[GearItem, ...]:
    items = raw if isinstance(raw, (list, tuple)) and raw else flat_fallback
    if not isinstance(items, (list, tuple)):
        return ()
    out: list[GearItem] = []
    for entry in items[:limit]:
        parsed = GearItem.from_raw(entry)
        if parsed is not None:
            out.append(parsed)
    return tuple(out)


def _skills_dict(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        name = text(k)[:40]
        if name:
            out[name] = int(_number(v, 0))
    return out


def _spells(raw: Any, limit: int = 120) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[dict[str, Any]] = []
    for item in raw[:limit]:
        if not isinstance(item, dict) or not text(item.get("name")):
            continue
        spell: dict[str, Any] = {"name": text(item.get("name"))[:80], "type": text(item.get("type"), "Spell")[:20]}
        if text(item.get("school")):
            spell["school"] = text(item.get("school"))[:20]
        if item.get("cost") is not None:
            spell["cost"] = int(_number(item.get("cost"), 0))
        out.append(spell)
    return tuple(out)


def _attributes_dict(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        name = text(k)[:40]
        if name:
            out[name] = int(_number(v, 0))
    return out


@dataclass(frozen=True)
class Actor:
    ref: str
    name: str
    base: str = ""
    plugin: str = ""
    race: str = ""
    voice_race: str = ""
    sex: str = ""
    class_name: str = ""
    specialization: str = ""
    level: int = 1
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
    heading: float = 0.0
    cell: str = ""
    dead: bool = False
    in_combat: bool = False
    combat_target_is_player: bool = False
    sleeping: bool = False
    sitting: bool = False
    talking: bool = False
    reading: bool = False
    used_item: str = ""
    package: str = ""
    disposition: int = 50
    guard: bool = False
    essential: bool = False
    follower: bool = False
    creature: bool = False
    weapon_out: bool = False
    fists_out: bool = False
    equipped_weapon: str = ""
    health_pct: float = 100.0
    factions: tuple[str, ...] = ()
    factions_detailed: tuple[FactionRank, ...] = ()
    equipment: tuple[str, ...] = ()
    equipment_detailed: tuple[GearItem, ...] = ()
    major_skills: tuple[str, ...] = ()
    skills: dict[str, int] = field(default_factory=dict)
    player_detection: Detection = Detection()
    sees: dict[str, Detection] = field(default_factory=dict)
    room_los: bool | None = None
    house_goods: tuple[str, ...] | None = None  # None: not in a house cell. (): house cell, nothing owned.

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Actor":
        sees: dict[str, Detection] = {}
        for entry in raw.get("sees") or []:
            if isinstance(entry, dict) and form_id(entry.get("ref")):
                sees[form_id(entry.get("ref"))] = Detection.from_dict(entry)
        flat_factions = _str_tuple(raw.get("factions"), limit=64)
        det_factions = _faction_ranks(raw.get("factions_detailed") or raw.get("factions"), limit=64)
        flat_equip = _str_tuple(raw.get("equipment"), limit=12)
        det_equip = _gear_items(raw.get("equipment_detailed"), flat_equip, limit=12)
        return cls(
            ref=form_id(raw.get("ref")),
            name=text(raw.get("name"))[:120],
            base=form_id(raw.get("base")),
            plugin=text(raw.get("plugin"))[:80],
            race=text(raw.get("race"))[:40],
            voice_race=text(raw.get("voice_race"))[:40],
            sex=text(raw.get("sex")).lower()[:10],
            class_name=text(raw.get("class") or raw.get("class_name"))[:40],
            specialization=text(raw.get("specialization"))[:20].lower(),
            level=max(1, int(_number(raw.get("level"), 1))),
            pos=_pos(raw.get("pos")),
            heading=_number(raw.get("heading")),
            cell=form_id(raw.get("cell")),
            dead=_flag(raw.get("dead")) or _number(raw.get("health_pct"), 100.0) <= 0.0,  # a 0% corpse never talks
            in_combat=_flag(raw.get("in_combat")),
            combat_target_is_player=_flag(raw.get("combat_target_is_player")),
            sleeping=_flag(raw.get("sleeping")),
            sitting=_flag(raw.get("sitting")),
            talking=_flag(raw.get("talking")),
            reading=_flag(raw.get("reading")),
            used_item=text(raw.get("used_item"))[:80],
            package=_package(raw.get("package")),
            disposition=int(_number(raw.get("disposition"), 50)),
            guard=_flag(raw.get("guard")),
            essential=_flag(raw.get("essential")),
            follower=_flag(raw.get("follower")),
            creature=_flag(raw.get("creature")),
            weapon_out=_flag(raw.get("weapon_out")),
            fists_out=_flag(raw.get("fists_out")),
            equipped_weapon=text(raw.get("equipped_weapon"))[:80],
            health_pct=_number(raw.get("health_pct"), 100.0),
            factions=flat_factions,
            factions_detailed=det_factions,
            equipment=flat_equip,
            equipment_detailed=det_equip,
            major_skills=_str_tuple(raw.get("major_skills"), limit=7),
            skills=_skills_dict(raw.get("skills")),
            player_detection=Detection.from_dict(raw.get("player_detection")),
            sees=sees,
            room_los=(_flag(raw.get("room_los")) if "room_los" in raw and raw.get("room_los") is not None else None),
            house_goods=(_str_tuple(raw.get("house_goods"), limit=100000, item_chars=400) if isinstance(raw.get("house_goods"), list) else None),
        )

    @property
    def enemy(self) -> bool:
        return self.in_combat and self.combat_target_is_player

    @property
    def travelling(self) -> bool:
        return self.package in TRAVEL_PACKAGES

    @property
    def voice_profile(self) -> str:
        return voice_profile_for(self.race, self.sex, self.voice_race, self.name)


@dataclass(frozen=True)
class Player:
    ref: str = "00000014"
    name: str = "the player"
    race: str = ""
    voice_race: str = ""
    sex: str = ""
    level: int = 1
    class_name: str = ""
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
    heading: float = 0.0
    sneaking: bool = False
    invisibility: float = 0.0
    chameleon: float = 0.0
    bounty: int = 0
    fame: int = 0
    infamy: int = 0
    gold: int = 0
    crosshair: str = ""
    menu_open: bool = False
    in_combat: bool = False
    weapon_out: bool = False
    fists_out: bool = False
    equipped_weapon: str = ""
    armor_rating: int | None = None
    clothing_value: int = 0
    health: float = 100.0
    base_health: float = 100.0
    health_pct: float = 100.0
    magicka: float = 100.0
    base_magicka: float = 100.0
    fatigue: float = 100.0
    base_fatigue: float = 100.0
    factions: tuple[str, ...] = ()
    factions_detailed: tuple[FactionRank, ...] = ()
    equipment: tuple[str, ...] = ()
    equipment_detailed: tuple[GearItem, ...] = ()
    # Everything carried, for the web panel's Inventory page (plugins from 2026-12-03 on).
    inventory: tuple[InventoryItem, ...] = ()
    active_quests: tuple[str, ...] = ()
    skills: dict[str, int] = field(default_factory=dict)
    attributes: dict[str, int] = field(default_factory=dict)
    stats: dict[str, float] = field(default_factory=dict)
    # Spellbook from the plugin: {"name", "type" (Spell/Power/Lesser Power/Ability/Disease), "school", "cost"}.
    spells: tuple[dict[str, Any], ...] = ()

    @property
    def invisible(self) -> bool:
        return self.invisibility > 0

    @property
    def voice_profile(self) -> str:
        return voice_profile_for(self.race, self.sex, self.voice_race)


@dataclass(frozen=True)
class Cell:
    id: str = ""
    name: str = ""
    interior: bool = True
    in_town: bool = False
    worldspace: str = ""
    worldspace_name: str = ""
    last_outdoor_worldspace: str = ""
    last_outdoor_worldspace_name: str = ""
    last_outdoor_pos: tuple[float, float] = (0.0, 0.0)

    @property
    def space(self) -> str:
        """Interiors are their own space; exteriors share the worldspace's loaded cells."""
        return f"cell:{self.id}" if self.interior else f"world:{self.worldspace}"


@dataclass(frozen=True)
class World:
    game_days: float
    cell: Cell
    player: Player
    actors: tuple[Actor, ...]
    game_hour: float = 12.0
    game_day: int = 0
    game_month: int = 0
    game_year: int = 433
    weather: str = ""
    world_id: str = "default"
    timeline_id: str = "main"
    world_state: dict[str, Any] = field(default_factory=dict)

    def actor(self, ref: str) -> Actor | None:
        for actor in self.actors:
            if actor.ref == ref:
                return actor
        return None

    def present(self, actor: Actor) -> bool:
        """Living actor in the player's space: same interior cell, or any loaded exterior cell."""
        if actor.dead:
            return False
        return actor.cell == self.cell.id if self.cell.interior else True

    def bodies_near(self, radius: float = 1200.0) -> list[Actor]:
        """Corpses in the player's space within *radius* units, nearest first. Dead actors never speak, but the
        living around them must be told they are there, or they answer "I am quite well" to a question put to a body."""
        bodies = [
            a for a in self.actors
            if a.dead and (a.cell == self.cell.id if self.cell.interior else True)
            and math.dist(a.pos, self.player.pos) <= radius
        ]
        return sorted(bodies, key=lambda a: math.dist(a.pos, self.player.pos))


def parse_identity(raw: Any) -> Player:
    """The hello message's player block: {ref, name, race, sex}."""
    raw = raw if isinstance(raw, dict) else {}
    return Player(
        ref=form_id(raw.get("ref")) or "00000014",
        name=text(raw.get("name"))[:80] or "the player",
        race=text(raw.get("race"))[:40],
        voice_race=text(raw.get("voice_race"))[:40],
        sex=text(raw.get("sex")).lower()[:10],
    )


def parse_world(raw: dict[str, Any], identity: Player) -> World:
    cell_raw = raw.get("cell") if isinstance(raw.get("cell"), dict) else {}
    player_raw = raw.get("player") if isinstance(raw.get("player"), dict) else {}
    raw_out_pos = cell_raw.get("last_outdoor_pos")
    out_pos = (
        (_number(raw_out_pos[0]), _number(raw_out_pos[1]))
        if isinstance(raw_out_pos, (list, tuple)) and len(raw_out_pos) >= 2
        else (0.0, 0.0)
    )
    cell = Cell(
        id=form_id(cell_raw.get("id")),
        name=text(cell_raw.get("name"))[:120],
        interior=_flag(cell_raw.get("interior")),
        in_town=_flag(cell_raw.get("in_town")),
        worldspace=form_id(cell_raw.get("worldspace")) or text(cell_raw.get("worldspace"))[:60],
        worldspace_name=text(cell_raw.get("worldspace_name"))[:80],
        last_outdoor_worldspace=form_id(cell_raw.get("last_outdoor_worldspace")) or text(cell_raw.get("last_outdoor_worldspace"))[:60],
        last_outdoor_worldspace_name=text(cell_raw.get("last_outdoor_worldspace_name"))[:80],
        last_outdoor_pos=out_pos,
    )
    flat_factions = _str_tuple(player_raw.get("factions"), limit=12)
    det_factions = _faction_ranks(player_raw.get("factions_detailed") or player_raw.get("factions"), limit=12)
    flat_equip = _str_tuple(player_raw.get("equipment"), limit=12)
    det_equip = _gear_items(player_raw.get("equipment_detailed"), flat_equip, limit=12)
    # Older plugins sent the sum of raw item ratings in this field.
    armor_rating = player_raw.get("armor_rating") if player_raw.get("armor_rating_source") == "engine" else None
    player = Player(
        ref=form_id(player_raw.get("ref")) or identity.ref,
        name=text(player_raw.get("name"))[:80] or identity.name,
        race=text(player_raw.get("race"))[:40] or identity.race,
        voice_race=text(player_raw.get("voice_race"))[:40] or identity.voice_race,
        sex=text(player_raw.get("sex")).lower()[:10] or identity.sex,
        level=max(1, int(_number(player_raw.get("level"), 1))),
        class_name=text(player_raw.get("class") or player_raw.get("class_name"))[:40],
        pos=_pos(player_raw.get("pos")),
        heading=_number(player_raw.get("heading")),
        sneaking=_flag(player_raw.get("sneaking")),
        invisibility=_number(player_raw.get("invisibility")),
        chameleon=_number(player_raw.get("chameleon")),
        bounty=int(_number(player_raw.get("bounty"))),
        fame=int(_number(player_raw.get("fame"))),
        infamy=int(_number(player_raw.get("infamy"))),
        gold=int(_number(player_raw.get("gold"))),
        crosshair=form_id(player_raw.get("crosshair")),
        menu_open=_flag(player_raw.get("menu_open")),
        in_combat=_flag(player_raw.get("in_combat")),
        weapon_out=_flag(player_raw.get("weapon_out")),
        fists_out=_flag(player_raw.get("fists_out")),
        equipped_weapon=text(player_raw.get("equipped_weapon"))[:80],
        armor_rating=armor_rating if type(armor_rating) is int else None,
        clothing_value=int(_number(player_raw.get("clothing_value"))),
        health=_number(player_raw.get("health"), 100.0),
        base_health=_number(player_raw.get("base_health"), 100.0),
        health_pct=_number(player_raw.get("health_pct"), 100.0),
        magicka=_number(player_raw.get("magicka"), 100.0),
        base_magicka=_number(player_raw.get("base_magicka"), 100.0),
        fatigue=_number(player_raw.get("fatigue"), 100.0),
        base_fatigue=_number(player_raw.get("base_fatigue"), 100.0),
        factions=flat_factions,
        factions_detailed=det_factions,
        skills=_skills_dict(player_raw.get("skills")),
        spells=_spells(player_raw.get("spells")),
        equipment=flat_equip,
        equipment_detailed=det_equip,
        inventory=_inventory_items(player_raw.get("inventory")),
        active_quests=_str_tuple(player_raw.get("active_quests"), limit=10),
        attributes=_attributes_dict(player_raw.get("attributes")),
        stats={str(k)[:40]: float(_number(v, 0)) for k, v in player_raw.get("stats", {}).items()}
        if isinstance(player_raw.get("stats"), dict) else {},
    )
    actors = tuple(
        actor for actor in (Actor.from_dict(item) for item in raw.get("actors") or [] if isinstance(item, dict))
        if actor.ref and actor.name and actor.ref != player.ref
    )
    ws_raw = raw.get("world_state") if isinstance(raw.get("world_state"), dict) else {}
    return World(
        game_days=_number(raw.get("game_days")),
        cell=cell,
        player=player,
        actors=actors,
        game_hour=_number(raw.get("game_hour"), 12.0),
        game_day=int(_number(raw.get("game_day"), 0)),
        game_month=int(_number(raw.get("game_month"), 0)),
        game_year=int(_number(raw.get("game_year"), 433)),
        weather=text(raw.get("weather"))[:40],
        world_id=text(raw.get("world_id"), "default")[:80] or "default",
        timeline_id=text(raw.get("timeline_id"), "main")[:80] or "main",
        world_state=ws_raw,
    )
