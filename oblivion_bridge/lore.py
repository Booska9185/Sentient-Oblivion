"""0-token Cyrodiil knowledge surface (<1 ms lookup):

1. ``CanonIndex`` — all 2,482 Oblivion.esm NPCs (``Data/esm_npc_canon.json``).
2. ``CuratedLoreLibrary`` — 188 curated Cyrodiil city/region/faction/magic/era
   entries (``Data/cyrodiil_knowledge/lore/*.toml``) scoped by NPC location,
   faction, keywords, and ``world_knowledge.txt`` replace-mode crisis gating.
3. ``NotableBioLibrary`` — 113 handwritten notable Cyrodiil character bios
   (``Data/cyrodiil_knowledge/bios/*.toml``) with title-insensitive matching.
4. ``ActionLookupIndex`` — 0-token display-name/EditorID -> FormID resolver for
   Oblivion items, spells, and factions (``Data/esm_action_lookup.json``).
5. ``WorldKnowledgeStore`` — live-reloading user overrides (``world_knowledge.txt``).
"""
from __future__ import annotations
import logging as _logging

import csv
import json
import re
import struct
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .cyrodiil_tracking import BookLibrary, DEEP, MapMarkersIndex, SOME, SettingProfile, WorldEventsEngine, check_event_trigger

_DIRECTIVE_RE = re.compile(
    r"^\s*\[\s*(on|off)\s*(?:,\s*(add|replace))?\s*\]\s*$",
    re.IGNORECASE,
)
_NUMBERED_WK_RE = re.compile(
    r"^\[\s*(on|off)\s*(?:,\s*(replace|add)\s*)?\]\s*(?:(\d+)\s*[:.)-]\s*)?(.*)$",
    re.IGNORECASE,
)
_WK_GENERIC = {
    "city", "town", "here", "news", "history", "old", "ancient", "guild", "guilds", "people",
    "land", "work", "job", "jobs", "trade", "book", "books", "map", "maps", "level", "levels",
    "learn", "power", "politics", "government", "war", "wars", "order", "symbol", "statue",
    "spell", "spells", "magic", "school", "schools", "food", "eat", "drink", "room", "bed",
}

_TITLES = (
    "high chancellor ", "chancellor ", "countess ", "count ", "brother ", "sister ", "prior ",
    "captain ", "lady ", "lord ", "sir ", "arch-mage ", "archmage ", "earl ", "duke ", "duchess ",
)
_MEDIAL_TITLE_RE = re.compile(r",\s*(?:earl|count|countess|lord|lady|duke|duchess)\s+of\s+", re.IGNORECASE)
_INTERNAL_FACTION_WORDS = (
    "door owners",
    "hate",
    "playahata",
    "no guards",
    "used for getting",
    "for identifying",
    "evil -- no affiliation",
    "faction of eeeevil",
    "no kill",
    "blah",
    "cell owner",
    "house ownership",
)

DEFAULT_WORLD_KNOWLEDGE = """[on, add]
# Cyrodiil Era & Setting
The year is 3E 433 in the Imperial Province of Cyrodiil, heartland of the Tamrielic Empire.
The Blades protect the Septim bloodline. The Nine Divines are worshipped in city chapels across Anvil, Bravil, Bruma, Cheydinhal, Chorrol, Leyawiin, Skingrad, Kvatch, and the Imperial City.
"""

OBLIVION_SETTING_DESCRIPTOR = (
    "Setting identity: The Elder Scrolls IV: Oblivion, the Imperial Province of Cyrodiil, 3E 433. "
    "Ground every NPC, player, and narrator response in this setting and the supplied current game state."
)


def setting_descriptor() -> str:
    """Return the stable Cyrodiil identity shared by every generated prompt."""
    return OBLIVION_SETTING_DESCRIPTOR


def _norm_id(value: str) -> str:
    clean = re.sub(r"[^0-9A-Fa-f]", "", str(value or "")).upper()
    return clean.zfill(8)[-8:] if clean else ""


def _norm_name(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _bio_key(name: str) -> str:
    n = _MEDIAL_TITLE_RE.sub(" ", _norm_name(name))
    n = re.sub(r"\s+", " ", n).strip()
    for title in _TITLES:
        if n.startswith(title):
            return n[len(title) :]
    return n


def _terms(query: str) -> list[str]:
    return [term.lower() for term in re.findall(r"[A-Za-z0-9_']+", query) if len(term) > 2]


_SI_EDID_RE = re.compile(r"^SE(?:\d|[A-Z])")
_SI_RACES = frozenset({"golden saint", "dark seducer", "sheogorath"})
_SI_MAJOR_FACTIONS = frozenset(
    {
        "aureal",
        "mazken",
        "court of madness",
        "house of mania",
        "house of dementia",
        "house of mania faction",
        "house of dementia faction",
        "heretic faction",
        "zealot faction",
        "citizen of new sheoth",
        "crucible citizen",
    }
)


def _is_shivering_isles_edid(edid: str) -> bool:
    return bool(_SI_EDID_RE.match(str(edid or "").strip()))


def _looks_like_oblivion_install(root: Path) -> bool:
    data_dir = root / "Data"
    if not data_dir.is_dir():
        return False
    return (data_dir / "Oblivion.esm").is_file() or any(data_dir.glob("Oblivion - *.bsa"))


def _resolve_install_load_order(root: Path) -> tuple[set[str], str] | None:
    if not _looks_like_oblivion_install(root):
        return None
    data_dir = root / "Data"
    try:
        from .live_map import resolve_load_order

        order, source = resolve_load_order(root)
        active = {name.lower() for name, _ in order} if order else {p.name.lower() for p in data_dir.glob("*.es[mp]")}
        return active, source
    except Exception:
        return {p.name.lower() for p in data_dir.glob("*.es[mp]")}, "Data folder"


def detect_active_plugins(root: Path) -> set[str] | None:
    """Return lowercase active plugin filenames for real installs, or ``None`` for synthetic fixture dirs."""
    resolved = _resolve_install_load_order(root)
    return resolved[0] if resolved is not None else None


def shivering_isles_installed(root: Path) -> bool:
    """True unless a real Oblivion install lacks active/installed Shivering Isles files."""
    resolved = _resolve_install_load_order(root)
    if resolved is None:
        return True
    active, source = resolved
    if "dlcshiveringisles.esp" in active:
        return True
    if source.startswith("Data folder"):
        return any((root / "Data").glob("DLCShiveringIsles*.bsa"))
    return False


class CanonIndex:
    """In-memory O(1) lookup over ``Data/esm_npc_canon.json``."""

    def __init__(self, path: Path, *, include_shivering_isles: bool = True) -> None:
        self.path = path
        self.include_shivering_isles = include_shivering_isles
        self._lock = threading.Lock()
        self._mtime: float = -1.0
        self.npcs: dict[str, dict[str, Any]] = {}
        self.by_edid: dict[str, str] = {}
        self.by_name: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        with self._lock:
            if not self.path.is_file():
                self.npcs, self.by_edid, self.by_name = {}, {}, {}
                self._mtime = -1.0
                return
            try:
                mtime = self.path.stat().st_mtime
                if mtime == self._mtime and self.npcs:
                    return
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as _err:
                _logging.getLogger("oblivion_bridge").warning("[lore.py:188] failed: mtime = self.path.stat().st_mtime: %r", _err)
                return
            if not isinstance(raw, dict):
                return
            raw_npcs = raw.get("npcs") if isinstance(raw.get("npcs"), dict) else {}
            if self.include_shivering_isles:
                self.npcs = raw_npcs
                self.by_edid = raw.get("by_edid") if isinstance(raw.get("by_edid"), dict) else {}
                self.by_name = raw.get("by_name") if isinstance(raw.get("by_name"), dict) else {}
            else:
                filtered_npcs: dict[str, dict[str, Any]] = {}
                by_edid: dict[str, str] = {}
                by_name: dict[str, str] = {}
                for fid, rec in raw_npcs.items():
                    if not isinstance(rec, dict):
                        continue
                    edid = str(rec.get("editor_id", ""))
                    race = str(rec.get("race", "")).strip().lower()
                    if _is_shivering_isles_edid(edid) or race in _SI_RACES:
                        continue
                    filtered_npcs[fid] = rec
                    if edid:
                        by_edid.setdefault(edid.strip().lower(), fid)
                    name = str(rec.get("name", "")).strip().lower()
                    if name:
                        by_name.setdefault(name, fid)
                self.npcs = filtered_npcs
                self.by_edid = by_edid
                self.by_name = by_name
            self._mtime = mtime

    @property
    def count(self) -> int:
        return len(self.npcs)

    def lookup(self, *, base_id: str = "", editor_id: str = "", name: str = "") -> dict[str, Any] | None:
        fid = _norm_id(base_id)
        if fid and fid in self.npcs:
            return self.npcs[fid]
        if editor_id:
            mapped = self.by_edid.get(editor_id.strip().lower(), "")
            if mapped and mapped in self.npcs:
                return self.npcs[mapped]
        if name:
            mapped = self.by_name.get(name.strip().lower(), "")
            if mapped and mapped in self.npcs:
                return self.npcs[mapped]
        return None

    def search(
        self,
        query: str = "",
        *,
        limit: int = 100,
        offset: int = 0,
        notable_bios: "NotableBioLibrary | None" = None,
        include_test: bool = False,
    ) -> tuple[int, list[dict[str, Any]]]:
        q = _norm_name(query)
        tokens = [t for t in q.split() if t]
        allow_test = include_test or q.startswith("test") or bool(re.fullmatch(r"(?:0x)?[0-9a-f]{6,8}", q))
        scored: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for rec in self.npcs.values():
            if not allow_test and self.is_dev_test(rec):
                continue
            name_str = str(rec.get("name", ""))
            name_low = name_str.lower()
            fid = str(rec.get("form_id", ""))
            notable_txt = notable_bios.lookup(name_str) if notable_bios is not None else ""
            if tokens:
                haystack = " ".join(
                    [
                        name_str,
                        fid,
                        str(rec.get("editor_id", "")),
                        str(rec.get("race", "")),
                        str(rec.get("sex", "")),
                        str(rec.get("class_name", "")),
                        " ".join(rec.get("factions") or []),
                        " ".join(rec.get("services") or []),
                        " ".join(rec.get("locations") or []),
                        notable_txt,
                    ]
                ).lower()
                if not all(tok in haystack for tok in tokens):
                    continue
                if name_low == q:
                    tier = 0
                elif name_low.startswith(q):
                    tier = 1
                elif q in name_low:
                    tier = 2
                elif all(tok in name_low for tok in tokens):
                    tier = 3
                else:
                    tier = 4
                has_rich = 0 if (rec.get("locations") or rec.get("canon_lines")) else 1
                sort_key: tuple[Any, ...] = (tier, 0 if notable_txt else 1, has_rich, name_low, fid)
            else:
                sort_key = (name_low, fid)
            scored.append((sort_key, rec))
        scored.sort(key=lambda item: item[0])
        matches = [rec for _, rec in scored]
        return len(matches), matches[offset : offset + limit]

    @staticmethod
    def is_dev_test(record: dict[str, Any]) -> bool:
        fid = str(record.get("form_id", "")).upper()
        edid = str(record.get("editor_id", "")).lower()
        name = str(record.get("name", "")).lower()
        return fid == "00000007" or edid.startswith("test") or name.startswith("test")

    @staticmethod
    def format_bio(record: dict[str, Any]) -> str:
        """Synthesize a clean, factual canonical Oblivion.esm bio for any NPC."""
        if not record:
            return ""
        name = str(record.get("name") or record.get("editor_id") or record.get("form_id") or "This resident").strip()
        race = str(record.get("race") or "").strip()
        sex = str(record.get("sex") or "").strip().lower()
        cls_name = str(record.get("class_name") or "").strip()
        if cls_name in {"-", "NONE", "None"}:
            cls_name = ""

        desc_parts = [p for p in (sex, race, cls_name) if p]
        if desc_parts:
            phrase = " ".join(desc_parts)
            article = "an" if phrase[:1].lower() in {"a", "e", "i", "o", "u"} else "a"
            lead = f"{name} is {article} {phrase}"
        else:
            lead = f"{name} is a resident of Cyrodiil"

        clean_factions: list[str] = []
        for fac in record.get("factions") or ():
            low = str(fac).lower()
            if not fac or any(bad in low for bad in _INTERNAL_FACTION_WORDS):
                continue
            cleaned = str(fac).replace(" (In Faction)", "").strip()
            if cleaned and cleaned not in clean_factions:
                clean_factions.append(cleaned)
            if len(clean_factions) >= 3:
                break
        if clean_factions:
            lead += f" affiliated with {', '.join(clean_factions)}"

        locs = [str(x).strip() for x in (record.get("locations") or ()) if str(x).strip()]
        if locs:
            lead += f", known around {', '.join(locs[:2])}"
        sentences = [lead + "."]

        services = [str(x).strip() for x in (record.get("services") or ()) if str(x).strip()]
        if services:
            sentences.append(f"Provides services in {', '.join(services[:5])}.")

        packages = [str(x).strip().lower() for x in (record.get("packages") or ()) if str(x).strip()]
        if packages:
            sentences.append(f"Typical daily routine centers on {', '.join(packages[:3])}.")

        ai = record.get("ai") or {}
        if isinstance(ai, dict) and ai:
            traits: list[str] = []
            if ai.get("confidence", 50) >= 80:
                traits.append("bold")
            elif ai.get("confidence", 50) <= 30:
                traits.append("cautious")
            if ai.get("responsibility", 50) >= 75:
                traits.append("law-abiding")
            elif ai.get("responsibility", 50) <= 25:
                traits.append("unscrupulous")
            if ai.get("aggression", 5) >= 40:
                traits.append("quick-tempered")
            if traits:
                sentences.append(f"Characterized as {', '.join(traits)}.")

        if record.get("essential"):
            sentences.append("Essential figure in Cyrodiil.")
        return " ".join(sentences)

    @staticmethod
    def format_card(record: dict[str, Any], *, max_chars: int = 420) -> str:
        if not record:
            return ""
        parts: list[str] = []
        identity = [x for x in (record.get("race"), record.get("sex"), record.get("class_name")) if x]
        if identity:
            parts.append(" ".join(identity))
        factions = record.get("factions") or []
        if factions:
            parts.append("Factions: " + ", ".join(factions[:4]))
        services = record.get("services") or []
        if services:
            parts.append("Services: " + ", ".join(services[:5]))
        locations = record.get("locations") or []
        if locations:
            parts.append("Known haunts: " + ", ".join(locations[:3]))
        ai = record.get("ai") or {}
        if isinstance(ai, dict) and ai:
            traits: list[str] = []
            if ai.get("confidence", 50) >= 80:
                traits.append("bold")
            elif ai.get("confidence", 50) <= 30:
                traits.append("cautious")
            if ai.get("responsibility", 50) >= 75:
                traits.append("law-abiding")
            elif ai.get("responsibility", 50) <= 25:
                traits.append("unscrupulous")
            if ai.get("aggression", 5) >= 40:
                traits.append("quick-tempered")
            if traits:
                parts.append("Temperament: " + ", ".join(traits))
        lines = record.get("canon_lines") or []
        if lines:
            quoted = " / ".join(f'"{line[:110]}"' for line in lines[:2])
            parts.append(f"Canon speech style: {quoted}")
        return "; ".join(parts)[:max_chars].rstrip()


@dataclass(frozen=True)
class CuratedLoreEntry:
    id: str
    text: str
    keywords: tuple[str, ...]
    known_by: str = "everyone"
    depth: str = "common"
    area: str = ""
    always: bool = False
    quest: str = ""
    until: str = ""
    crisis: bool = False


class CuratedLoreLibrary:
    """Scoped Cyrodiil lore loaded from ``Data/cyrodiil_knowledge/lore/*.toml``."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.entries: list[CuratedLoreEntry] = []
        self._patterns: dict[str, list[re.Pattern[str]]] = {}
        self._load()

    def _load(self) -> None:
        if not self.folder.is_dir():
            return
        seen: set[str] = set()
        for path in sorted(self.folder.glob("*.toml")):
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, tomllib.TOMLDecodeError) as _err:
                _logging.getLogger("oblivion_bridge").warning("[lore.py:435] failed: data = tomllib.loads(path.read_text(encoding='utf-8-sig')): %r", _err)
                continue
            for raw in data.get("entry", []):
                eid = str(raw.get("id", "")).strip()
                txt = " ".join(str(raw.get("text", "")).split()).strip()
                if not eid or not txt or eid in seen:
                    continue
                seen.add(eid)
                kws = tuple(str(k).strip().lower() for k in raw.get("keywords", []) if str(k).strip())
                entry = CuratedLoreEntry(
                    id=eid,
                    text=txt,
                    keywords=kws,
                    known_by=str(raw.get("known_by", "everyone")),
                    depth=str(raw.get("depth", "common")),
                    area=str(raw.get("area", "")),
                    always=bool(raw.get("always", False)),
                    quest=str(raw.get("quest", "")),
                    until=str(raw.get("until", "")),
                    crisis=bool(raw.get("crisis", False)),
                )
                self.entries.append(entry)
                self._patterns[eid] = [re.compile(rf"(?<![\w']){re.escape(k)}(?![\w'])") for k in kws]

    @property
    def count(self) -> int:
        return len(self.entries)

    @staticmethod
    def _belongs(entry: CuratedLoreEntry, location: str, factions: Sequence[str]) -> bool | None:
        kind, _, val = entry.known_by.partition(":")
        val = val.strip().lower()
        if kind == "everyone":
            return None
        if kind == "locals":
            return bool(val) and val in location.lower()
        if kind == "faction":
            return any(val in f.lower() for f in factions)
        return False

    def select(
        self,
        *,
        location: str,
        factions: Sequence[str],
        talk: str,
        own_world: bool = False,
        hidden_ids: set[str] | None = None,
        world_state: dict[str, Any] | None = None,
        expertise_levels: dict[str, int] | None = None,
        world_knowledge: "WorldKnowledgeState | None" = None,
        max_always: int = 2,
        max_matched: int = 4,
    ) -> list[str]:
        low_talk = talk.lower()
        hidden = hidden_ids or set()
        levels = expertise_levels or {}
        allowed: list[CuratedLoreEntry] = []
        for entry in self.entries:
            if entry.id in hidden:
                continue
            if own_world:
                if entry.crisis or entry.quest:
                    continue
            else:
                if entry.quest and not check_event_trigger(entry.quest, world_state):
                    continue
                if entry.until and check_event_trigger(entry.until, world_state):
                    continue
            belongs = self._belongs(entry, location, factions)
            if belongs is False:
                continue
            if world_knowledge and world_knowledge.enabled and world_knowledge.covers(entry.keywords):
                continue
            lvl = levels.get(entry.area, 0) if entry.area else 0
            if entry.depth == "specialist":
                # Allow domain specialists or locals/members; when expertise wasn't supplied, fall back to locals/non-area common.
                if not belongs and expertise_levels is not None and lvl < SOME:
                    continue
            elif entry.depth == "scholar":
                if not (belongs or (expertise_levels is not None and lvl >= DEEP)):
                    continue
            allowed.append(entry)

        always = (
            [e for e in allowed if e.always and not e.crisis][:max_always]
            + [e for e in allowed if e.always and e.crisis]
        )
        scored: list[tuple[int, int, int, CuratedLoreEntry]] = []
        for idx, entry in enumerate(allowed):
            if entry.always:
                continue
            score = sum(1 for pat in self._patterns.get(entry.id, ()) if pat.search(low_talk))
            if score > 0:
                local_bonus = 0 if self._belongs(entry, location, factions) else 1
                scored.append((-score, local_bonus, idx, entry))
        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        matched = [item[3] for item in scored[:max_matched]]
        return [e.text for e in always + matched]


class NotableBioLibrary:
    """Handwritten notable Cyrodiil bios loaded from ``Data/cyrodiil_knowledge/bios/*.toml``."""

    def __init__(self, folder: Path, *, active_plugins: set[str] | None = None) -> None:
        self.folder = folder
        self.active_plugins = {p.lower() for p in active_plugins} if active_plugins is not None else None
        self._by_key: dict[str, tuple[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if not self.folder.is_dir():
            return
        for path in sorted(self.folder.glob("*.toml")):
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, tomllib.TOMLDecodeError) as _err:
                _logging.getLogger("oblivion_bridge").warning("[lore.py:551] failed: data = tomllib.loads(path.read_text(encoding='utf-8-sig')): %r", _err)
                continue
            for raw in data.get("bio", []):
                plugin = str(raw.get("plugin", "")).strip().lower()
                if (
                    self.active_plugins is not None
                    and plugin
                    and plugin != "oblivion.esm"
                    and plugin not in self.active_plugins
                ):
                    continue
                name = str(raw.get("name", "")).strip()
                txt = " ".join(str(raw.get("text", "")).split()).strip()
                crisis = " ".join(str(raw.get("crisis", "")).split()).strip()
                if name and txt:
                    self._by_key[_bio_key(name)] = (txt, crisis)

    @property
    def count(self) -> int:
        return len(self._by_key)

    def lookup(self, name: str, *, own_world: bool = False) -> str:
        hit = self._by_key.get(_bio_key(name))
        if not hit:
            return ""
        text, crisis = hit
        return text if own_world or not crisis else f"{text} {crisis}"


class ActionLookupIndex:
    """0-token name/EditorID -> FormID lookup over ``Data/esm_action_lookup.json``."""

    def __init__(self, path: Path, *, include_shivering_isles: bool = True) -> None:
        self.path = path
        self.include_shivering_isles = include_shivering_isles
        self.items: dict[str, str] = {"gold": "0000000F", "septim": "0000000F", "septims": "0000000F"}
        self.spells: dict[str, dict[str, str]] = {}
        self.factions: dict[str, dict[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[lore.py:596] failed: raw = json.loads(self.path.read_text(encoding='utf-8')): %r", _err)
            return
        if isinstance(raw, dict):
            se_item_keys = (
                {str(k).lower() for k in raw.get("se_item_keys", ())}
                if not self.include_shivering_isles
                else set()
            )
            if isinstance(raw.get("items"), dict):
                if self.include_shivering_isles:
                    self.items.update(raw["items"])
                else:
                    self.items.update(
                        {k: v for k, v in raw["items"].items() if str(k).lower() not in se_item_keys}
                    )
            if isinstance(raw.get("spells"), dict):
                if self.include_shivering_isles:
                    self.spells = raw["spells"]
                else:
                    self.spells = {
                        k: v
                        for k, v in raw["spells"].items()
                        if not _is_shivering_isles_edid(v.get("editor_id", ""))
                    }
            if isinstance(raw.get("factions"), dict):
                if self.include_shivering_isles:
                    self.factions = raw["factions"]
                else:
                    self.factions = {
                        k: v
                        for k, v in raw["factions"].items()
                        if not _is_shivering_isles_edid(v.get("editor_id", ""))
                    }

    def resolve_item(self, token: str) -> str:
        clean = str(token or "").strip()
        if re.fullmatch(r"(?:0x)?[0-9A-Fa-f]{1,8}", clean):
            return _norm_id(clean)
        key = _norm_name(clean)
        if key in self.items:
            return self.items[key]
        if key.endswith("s") and key[:-1] in self.items:
            return self.items[key[:-1]]
        # Common Elder Scrolls phrasing variants (e.g. "iron sword" -> "iron longsword")
        if key.endswith(" sword"):
            for variant in (key[:-5] + "longsword", key[:-5] + "shortsword"):
                if variant in self.items:
                    return self.items[variant]
        return ""

    def resolve_spell(self, token: str) -> str:
        clean = str(token or "").strip()
        if re.fullmatch(r"(?:0x)?[0-9A-Fa-f]{1,8}", clean):
            return _norm_id(clean)
        hit = self.spells.get(_norm_name(clean))
        if hit:
            return hit.get("form_id") or hit.get("editor_id") or ""
        return clean if re.fullmatch(r"[A-Za-z0-9_]{1,48}", clean) else ""

    def resolve_faction(self, token: str) -> str:
        clean = str(token or "").strip()
        if re.fullmatch(r"(?:0x)?[0-9A-Fa-f]{1,8}", clean):
            return _norm_id(clean)
        hit = self.factions.get(_norm_name(clean))
        if hit:
            return hit.get("editor_id") or hit.get("form_id") or ""
        return clean if re.fullmatch(r"[A-Za-z0-9_]{1,48}", clean) else ""


@dataclass(frozen=True)
class WorldKnowledgeState:
    enabled: bool = True
    mode: str = "add"  # "add" | "replace"
    text: str = ""
    raw: str = ""
    entries: tuple[str, ...] = ()

    def covers(self, keywords: tuple[str, ...]) -> bool:
        """True if an active entry shares >= 2 non-generic keywords with this lore entry."""
        if not self.enabled or not self.text:
            return False
        targets = self.entries or (self.text,)
        for block in targets:
            low = block.lower()
            hits = {
                k
                for k in keywords
                if k not in _WK_GENERIC
                and len(k) >= 4
                and re.search(rf"(?<![\w']){re.escape(k)}(?![\w'])", low)
            }
            if len(hits) >= 2:
                return True
        return False


class WorldKnowledgeStore:
    """Live-reloading reader/writer for user-editable ``world_knowledge.txt``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._mtime: float = -1.0
        self._state = WorldKnowledgeState(enabled=False, mode="add", text="", raw="")

    def load(self) -> WorldKnowledgeState:
        with self._lock:
            if not self.path.is_file():
                self._state = WorldKnowledgeState(enabled=False, mode="add", text="", raw="")
                self._mtime = -1.0
                return self._state
            try:
                mtime = self.path.stat().st_mtime
                if mtime == self._mtime:
                    return self._state
                raw = self.path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return self._state
            self._state = self.parse(raw)
            self._mtime = mtime
            return self._state

    def save(self, raw: str) -> WorldKnowledgeState:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(raw, encoding="utf-8")
            self._mtime = self.path.stat().st_mtime
            self._state = self.parse(raw)
            return self._state

    @staticmethod
    def parse(raw: str) -> WorldKnowledgeState:
        lines = raw.splitlines()
        non_empty = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith(("#", "//"))]
        # Support both header-directive mode ([on, add] / [on, replace] / [off]) and numbered entries ([on] 1: ...).
        if any(_NUMBERED_WK_RE.match(ln) and not _DIRECTIVE_RE.match(ln) for ln in non_empty):
            parsed: list[dict[str, Any]] = []
            pending: dict[str, Any] | None = None
            for raw_ln in lines:
                stripped = raw_ln.strip()
                if not stripped or stripped.startswith(("#", "//")):
                    continue
                if raw_ln[:1].isspace() and pending is not None and not stripped.startswith("["):
                    pending["text"] += " " + stripped
                    continue
                nm = _NUMBERED_WK_RE.match(stripped)
                if not nm:
                    continue
                if pending is not None and pending["text"].strip():
                    parsed.append(pending)
                st, md, _num, bd = nm.groups()
                pending = {
                    "enabled": st.lower() == "on",
                    "replace": (md or "").lower() == "replace",
                    "text": bd.strip(),
                }
            if pending is not None and pending["text"].strip():
                parsed.append(pending)
            active_entries = tuple(" ".join(e["text"].split()) for e in parsed if e["enabled"] and e["text"].strip())
            mode = "replace" if any(e["enabled"] and e["replace"] for e in parsed) else "add"
            body = "\n".join(active_entries).strip()
            return WorldKnowledgeState(
                enabled=bool(active_entries),
                mode=mode,
                text=body,
                raw=raw,
                entries=active_entries,
            )

        enabled = True
        mode = "add"
        body_lines: list[str] = []
        header_checked = False
        for line in lines:
            stripped = line.strip()
            if not header_checked and not stripped:
                continue
            if not header_checked:
                header_checked = True
                match = _DIRECTIVE_RE.match(stripped)
                if match:
                    enabled = match.group(1).lower() == "on"
                    mode = (match.group(2) or "add").lower()
                    continue
            if stripped.startswith("//") or stripped.startswith("#"):
                continue
            body_lines.append(line.rstrip())
        body = "\n".join(body_lines).strip()
        return WorldKnowledgeState(
            enabled=enabled and bool(body),
            mode=mode,
            text=body,
            raw=raw,
            entries=(body,) if body and enabled else (),
        )


_CANON_CACHE: dict[tuple[Path, bool], CanonIndex] = {}
_CURATED_LORE_CACHE: dict[Path, CuratedLoreLibrary] = {}
_NOTABLE_BIOS_CACHE: dict[tuple[Path, frozenset[str] | None], NotableBioLibrary] = {}
_ACTION_LOOKUP_CACHE: dict[tuple[Path, bool], ActionLookupIndex] = {}
_FACTION_DIR_CACHE: dict[tuple[Path, bool], "FactionDirectory"] = {}
_SETTING_CACHE: dict[Path, SettingProfile] = {}
_WORLD_EVENTS_CACHE: dict[Path, WorldEventsEngine] = {}
_MAP_MARKERS_CACHE: dict[Path, MapMarkersIndex] = {}
_BOOK_LIB_CACHE: dict[Path, BookLibrary] = {}

_MAJOR_FACTION_NAMES = {
    "arena",
    "blackwood company",
    "blades",
    "court of madness",
    "dark brotherhood",
    "fighters guild",
    "imperial legion",
    "imperial legion battlemage",
    "imperial watch",
    "imperial trading company",
    "knights of the thorn",
    "knights of the white stallion",
    "mages guild",
    "moth priests",
    "mythic dawn",
    "nine divines",
    "nobility",
    "order of the dragon",
    "order of the virtuous blood",
    "thieves guild",
    "the black hand",
    "black horse courier vendors",
    "kvatch guards",
    "cheydinhal guards",
    "beggars",
    "bandit faction",
    "marauder faction",
    "vampire faction",
    "kyn",
    "aureal",
    "mazken",
    "house of mania",
    "house of dementia",
    "house of mania faction",
    "house of dementia faction",
    "heretic faction",
    "zealot faction",
    "citizen of new sheoth",
    "crucible citizen",
}


class FactionDirectory:
    """Clean, FormID-deduplicated Cyrodiil & Shivering Isles faction directory."""

    def __init__(
        self,
        csv_path: Path,
        canon: CanonIndex | None = None,
        *,
        include_shivering_isles: bool = True,
    ) -> None:
        self.csv_path = csv_path
        self.include_shivering_isles = include_shivering_isles
        self.factions: list[dict[str, Any]] = []
        self._load(canon)

    def _load(self, canon: CanonIndex | None) -> None:
        if not self.csv_path.is_file():
            return
        raw: dict[str, dict[str, Any]] = {}
        try:
            with self.csv_path.open("r", encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    fid = _norm_id(row.get("form_id", ""))
                    if not fid:
                        continue
                    edid = str(row.get("editor_id", "")).strip()
                    if not self.include_shivering_isles and _is_shivering_isles_edid(edid):
                        continue
                    entry = raw.setdefault(
                        fid,
                        {
                            "form_id": fid,
                            "editor_id": edid,
                            "name": "",
                            "hidden": False,
                            "ranks": {},
                        },
                    )
                    st = row.get("subrecord_type", "")
                    hx = row.get("data_hex", "")
                    if st == "FULL" and row.get("text"):
                        entry["name"] = str(row["text"]).strip()
                    elif st == "DATA" and len(hx) >= 2:
                        try:
                            entry["hidden"] = bool(int(hx[:2], 16) & 0x01)
                        except ValueError as _err:
                            _logging.getLogger("oblivion_bridge").warning("[lore.py:891] failed: entry['hidden'] = bool(int(hx[:2], 16) & 1): %r", _err)
                            pass
                    elif st == "RNAM" and len(hx) >= 8:
                        try:
                            entry["_cur_rank"] = struct.unpack("<i", bytes.fromhex(hx[:8]))[0]
                        except ValueError as _err:
                            _logging.getLogger("oblivion_bridge").warning("[lore.py:896] failed: entry['_cur_rank'] = struct.unpack('<i', bytes.fromhex(hx[:8]))[0]: %r", _err)
                            pass
                    elif st in {"MNAM", "FNAM"} and row.get("text") and "_cur_rank" in entry:
                        entry["ranks"].setdefault(entry["_cur_rank"], str(row["text"]).strip())
        except (OSError, UnicodeError, csv.Error) as _err:
            _logging.getLogger("oblivion_bridge").warning("[lore.py:900] failed: with self.csv_path.open('r', encoding='utf-8-sig', newline='') as stre: %r", _err)
            return

        member_counts: dict[str, int] = {}
        if canon is not None:
            for rec in canon.npcs.values():
                if canon.is_dev_test(rec):
                    continue
                seen_for_npc: set[str] = set()
                for fac_label in rec.get("factions") or ():
                    base = str(fac_label).split(" (", 1)[0].strip().lower()
                    if base and base not in seen_for_npc:
                        seen_for_npc.add(base)
                        member_counts[base] = member_counts.get(base, 0) + 1

        # Pick a single primary FormID per major faction name so quest duplicates never repeat.
        candidates: dict[str, list[dict[str, Any]]] = {}
        items: list[dict[str, Any]] = []
        for entry in raw.values():
            entry.pop("_cur_rank", None)
            display_name = entry["name"] or entry["editor_id"] or entry["form_id"]
            ranks_dict = entry["ranks"]
            ranks_list = [ranks_dict[k] for k in sorted(ranks_dict)]
            low_name = display_name.lower()
            if not self.include_shivering_isles and (
                _is_shivering_isles_edid(entry["editor_id"]) or low_name in _SI_MAJOR_FACTIONS
            ):
                continue
            item = {
                "form_id": entry["form_id"],
                "editor_id": entry["editor_id"],
                "name": display_name,
                "ranks": ranks_list,
                "member_count": member_counts.get(low_name, 0),
                "hidden": bool(entry["hidden"]),
                "is_major": False,
            }
            items.append(item)
            if low_name in _MAJOR_FACTION_NAMES:
                candidates.setdefault(low_name, []).append(item)

        for group in candidates.values():
            group.sort(
                key=lambda it: (
                    1 if it["hidden"] else 0,
                    -len(it["ranks"]),
                    -it["member_count"],
                    1 if re.search(r"MS\d+|SE06", it["editor_id"]) else 0,
                    len(it["editor_id"]),
                    it["form_id"],
                )
            )
            group[0]["is_major"] = True

        items.sort(key=lambda it: (it["name"].lower(), it["form_id"]))
        self.factions = items

    @property
    def total_count(self) -> int:
        return len(self.factions)

    @property
    def major_count(self) -> int:
        return sum(1 for f in self.factions if f["is_major"])

    def list_factions(self, *, include_all: bool = False) -> list[dict[str, Any]]:
        if include_all:
            return list(self.factions)
        return [f for f in self.factions if f["is_major"]]


def get_faction_directory(root: Path) -> FactionDirectory:
    path = (root / "Data" / "esm_fact.csv").resolve()
    include_si = shivering_isles_installed(root)
    key = (path, include_si)
    directory = _FACTION_DIR_CACHE.get(key)
    if directory is None:
        canon = get_canon_index(root)
        directory = FactionDirectory(path, canon, include_shivering_isles=include_si)
        _FACTION_DIR_CACHE[key] = directory
    return directory


def get_canon_index(root: Path) -> CanonIndex:
    path = (root / "Data" / "esm_npc_canon.json").resolve()
    include_si = shivering_isles_installed(root)
    key = (path, include_si)
    index = _CANON_CACHE.get(key)
    if index is None:
        index = CanonIndex(path, include_shivering_isles=include_si)
        _CANON_CACHE[key] = index
    else:
        index.reload()
    return index


def get_curated_lore(root: Path) -> CuratedLoreLibrary:
    folder = (root / "Data" / "cyrodiil_knowledge" / "lore").resolve()
    lib = _CURATED_LORE_CACHE.get(folder)
    if lib is None:
        lib = CuratedLoreLibrary(folder)
        _CURATED_LORE_CACHE[folder] = lib
    return lib


def get_notable_bios(root: Path) -> NotableBioLibrary:
    folder = (root / "Data" / "cyrodiil_knowledge" / "bios").resolve()
    active = detect_active_plugins(root)
    key = (folder, frozenset(active) if active is not None else None)
    lib = _NOTABLE_BIOS_CACHE.get(key)
    if lib is None:
        lib = NotableBioLibrary(folder, active_plugins=active)
        _NOTABLE_BIOS_CACHE[key] = lib
    return lib


def get_action_lookup(root: Path) -> ActionLookupIndex:
    path = (root / "Data" / "esm_action_lookup.json").resolve()
    include_si = shivering_isles_installed(root)
    key = (path, include_si)
    idx = _ACTION_LOOKUP_CACHE.get(key)
    if idx is None:
        idx = ActionLookupIndex(path, include_shivering_isles=include_si)
        _ACTION_LOOKUP_CACHE[key] = idx
    return idx


def get_setting_profile(root: Path) -> SettingProfile:
    path = (root / "Data" / "cyrodiil_knowledge" / "setting_vanilla.toml").resolve()
    prof = _SETTING_CACHE.get(path)
    if prof is None:
        prof = SettingProfile.load(path)
        _SETTING_CACHE[path] = prof
    return prof


def get_world_events(root: Path) -> WorldEventsEngine:
    path = (root / "Data" / "cyrodiil_knowledge" / "quest_events.toml").resolve()
    eng = _WORLD_EVENTS_CACHE.get(path)
    if eng is None:
        eng = WorldEventsEngine(path)
        _WORLD_EVENTS_CACHE[path] = eng
    return eng


def get_map_markers(root: Path) -> MapMarkersIndex:
    cache_path = (root / "Data" / "esm_map_markers.json").resolve()
    idx = _MAP_MARKERS_CACHE.get(cache_path)
    if idx is None:
        esm_path = (root / "Data" / "Oblivion.esm").resolve()
        idx = MapMarkersIndex(cache_path, esm_path if esm_path.is_file() else None)
        _MAP_MARKERS_CACHE[cache_path] = idx
    return idx


def get_book_library(root: Path) -> BookLibrary:
    cache_path = (root / "Data" / "esm_books.json").resolve()
    lib = _BOOK_LIB_CACHE.get(cache_path)
    if lib is None:
        esm_path = (root / "Data" / "Oblivion.esm").resolve()
        lib = BookLibrary(cache_path, esm_path if esm_path.is_file() else None)
        _BOOK_LIB_CACHE[cache_path] = lib
    return lib


def retrieve_lore(root: Path, request_text: str, npc_name: str, limit: int = 6) -> list[str]:
    """Fast read-only lookup combining canon NPC index + curated Cyrodiil lore + CSV fallback."""
    hits: list[str] = []
    index = get_canon_index(root)
    record = index.lookup(name=npc_name)
    if record:
        card = index.format_card(record)
        if card:
            hits.append(f"{record.get('name', npc_name)}: {card}")
    curated = get_curated_lore(root).select(
        location=" ".join(record.get("locations", [])) if record else "",
        factions=record.get("factions", []) if record else (),
        talk=f"{npc_name} {request_text}",
        max_always=1,
        max_matched=max(1, limit - len(hits)),
    )
    hits.extend(curated)
    if len(hits) >= limit:
        return hits[:limit]
    terms = _terms(f"{npc_name} {request_text}")
    if not terms:
        return hits
    data_dir = root / "Data"
    scored: list[tuple[int, str]] = []
    include_si = shivering_isles_installed(root)
    for path in (data_dir / "esm_qust.csv", data_dir / "esm_fact.csv"):
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    if not include_si and _is_shivering_isles_edid(row.get("editor_id", "")):
                        continue
                    text = " | ".join(str(value) for value in row.values() if value)
                    lower = text.lower()
                    score = sum(lower.count(term) for term in terms)
                    if score:
                        scored.append((score, f"{path.name}: {text[:360]}"))
        except (OSError, UnicodeError, csv.Error) as _err:
            _logging.getLogger("oblivion_bridge").warning("[lore.py:1103] failed: with path.open('r', encoding='utf-8-sig', newline='') as stream: for r: %r", _err)
            continue
    scored.sort(key=lambda item: item[0], reverse=True)
    for _, text in scored[: max(0, limit - len(hits))]:
        hits.append(text)
    return hits[:limit]
