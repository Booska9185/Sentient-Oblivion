"""Unified Oblivion AI Scene Engine.

Coordinates open-mic hearing & awareness, fuzzy addressee resolution, KV-cached
multi-turn conversations, 2-5 actor radiant talks, ambient barks, hotkeys
(``L`` Listen In, ``O`` Speak to NPCs, ``Y``/``N`` Item Transfer consent),
3D physical staging, vanilla chatter suppression, vanilla DialogMenu line
ingestion, deterministic naming of generic NPCs, co-save timeline sync, and
opportunistic idle-slot background NPC bio pre-generation.
"""
from __future__ import annotations
import logging as _logging

import dataclasses
import json
import logging
import random
import re
import threading
import time
from collections import deque
from . import lore_check as _lore_check
from dataclasses import dataclass, field
from typing import Any, Callable

from . import console, fieldcraft, grounded_idle
from .actions import validate_action
from .backends import StreamingBackend, choose_backend
from .config import BridgeConfig
from .conversation import ConversationSessions, TurnSnapshot
from .cyrodiil_tracking import expertise_levels, filter_world_facts, format_tamriel_date
from .dm_director import DMDirector
from .hearing import (
    Addressing,
    AwarenessTracker,
    Hearer,
    RECENT,
    SEES,
    UNSEEN,
    VOICES,
    WORDS,
    distance,
    facing_offset,
    npc_line_hearers,
    player_hearers,
    player_hears_npc,
    resolve_addressees,
)
from .lore import (
    WorldKnowledgeStore,
    get_action_lookup,
    get_book_library,
    get_canon_index,
    get_curated_lore,
    get_map_markers,
    get_notable_bios,
    get_setting_profile,
    get_world_events,
)
from .lessons import clear_lessons, lesson_turn
from .memory import MemoryStore
from .models import Actor, Player, World, parse_identity, parse_world
from .name_generator import NameBook, is_generic_name
from .prompts import (
    build_ambient_bark_prompt,
    build_evolving_bio_prompt,
    build_describe_scene_prompt,
    build_player_system,
    build_speak_to_npcs_prompt,
    build_player_turn,
    build_radiant_prompt,
    format_evolving_bio,
    load_system_prefix,
)
from .scheduler import BACKGROUND, Job, ModelWorker, PLAYER, RADIANT, RadiantScheduler
from .sentences import ActionRequest, SpeakerParser, Spoken, clean_sentence

log = logging.getLogger("oblivion_bridge")


@dataclass
class PendingOffer:
    kind: str  # "give" | "request"
    speaker_ref: str
    speaker_name: str
    item: str
    count: int
    expires_at: float


@dataclass
class ActiveScene:
    scene_id: int
    kind: str  # "player" | "radiant" | "bark"
    gen: int
    participants: list[str] = field(default_factory=list)
    cell_space: str = ""
    # Player scenes retain the loudness that admitted the latest utterance so
    # the watchdog does not accept a raised/shouted turn and then check it
    # against the narrower normal-speaking radius.
    hearing_loudness: str = "normal"
    last_activity: float = 0.0
    job: Job | None = None
    out_of_range_since: dict[str, float] = field(default_factory=dict)
    # A streamed reply may already be in the native playback queue when a
    # later world snapshot notices that the player walked away.
    emitted_lines: int = 0
    # Radiant scenes whose cast stands apart first gather: the others walk to the anchor, then the talk starts.
    phase: str = "talk"  # "gathering" | "talk"
    anchor: str = ""
    gather_deadline: float = 0.0
    arrived: set[str] = field(default_factory=set)
    gather_started: float = 0.0
    walk_track: dict[str, tuple[tuple[float, float, float], float]] = field(default_factory=dict)
    walk_origin: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    last_hold: float = 0.0
    hold_targets: dict[str, str] = field(default_factory=dict)
    playing_line: int = 0
    generation_finished: bool = False
    playback_until: float = 0.0
    delivered_lines: int = 0
    regular_bark: bool = False


_PACKAGE_ACTIVITY_LABELS = {
    "sleep": "Heading to bed",
    "eat": "Heading to eat",
    "wander": "Wandering",
    "travel": "Traveling",
    "follow": "Following",
    "escort": "Escorting",
    "accompany": "Accompanying",
    "useitemat": "Using object",
    "find": "Searching",
    "ambush": "Waiting in ambush",
    "fleenotcombat": "Fleeing",
    "castmagic": "Casting magic",
}


# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; see npc_mind.py) ---
from . import npc_mind as _npc_mind



def _group_place(engine, world, group) -> str:
    """Where the speakers stand (their average position), described from the load order's map markers."""
    try:
        if world.cell.interior or not group:
            return ""
        xs = [a.pos[0] for a in group]; ys = [a.pos[1] for a in group]; zs = [a.pos[2] for a in group]
        pos = (sum(xs) / len(xs), sum(ys) / len(ys), sum(zs) / len(zs))
        return str(engine.map_markers.describe_location(world.cell, pos) or "")
    except Exception as place_err:
        print(f"[SCENE ERROR] Could not place the scene from the speakers' positions: {place_err}")
        return ""

def _scene_place(engine, world, group=()) -> str:
    """A short place name for the AI DM: the cell's own name, else the nearest map marker (Kvatch refugee camp
    is an unnamed wilderness cell, so the bare cell name left the AI with only "Cyrodiil" and it invented a market)."""
    cell = world.cell
    # Unnamed outdoor cells arrive named after the worldspace ("Cyrodiil", console "Location: Cyrodiil" at Kvatch camp).
    if cell.name and (cell.interior or cell.name.lower() not in ("cyrodiil", "tamriel", (cell.worldspace_name or "").lower())):
        return cell.name
    if cell.interior:
        return ""
    # Exteriors: the nearest named map marker first. Returning the worldspace name for "in town" cells gave every
    # Kvatch camp scene the place "Cyrodiil" (bridge.log 2026-12-15 17:09-17:13), and the model wrote market talk.
    if cell.in_town and cell.worldspace_name and cell.worldspace_name.lower() not in ("cyrodiil", "tamriel"):
        return cell.worldspace_name
    from .cyrodiil_tracking import _best_marker_at
    who = [a for a in group if a is not None] or [world.player]
    x = sum(a.pos[0] for a in who) / len(who)
    y = sum(a.pos[1] for a in who) / len(who)
    at_name, around = _best_marker_at(engine.map_markers.markers, cell.worldspace, (x, y))
    place = at_name or around or cell.worldspace_name
    if not place:
        log.warning("[PLACE] no map marker near (%.0f, %.0f) in %s; the AI DM gets no place name", x, y, cell.worldspace)
    return place

# --- world-engine: Sentient World Engine hooks (stamped by "Sentient World Engine/stamp_world.py") ---
from . import world_adapter as _world

_WORLD_KEY = {"key": "ob_default_main", "parent": ""}


def _world_call(where: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
    """A hook that only feeds the world: a failure is logged with its traceback and the bridge goes on."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        _world.we.log_error(where, exc)
        return None


def _world_setup(engine: "SceneEngine") -> None:
    _world.start("oblivion", str(engine.config.root), log=lambda msg: log.info("%s", msg))


def _world_info(actor: Any) -> dict:
    return {"name": actor.name, "race": actor.race, "gender": actor.sex, "class": actor.class_name,
            "type": "Creature" if actor.creature else "NPC", "raw_id": actor.base or actor.ref}


def _world_observe(world: "World") -> None:
    people = []
    for a in world.actors:
        if not a.name:
            continue
        people.append({"name": a.name, "race": a.race, "sex": a.sex, "role": a.class_name,
                       "kind": "creature" if a.creature else "person", "dead": a.dead,
                       "perceives": world.present(a) and distance(a.pos, world.player.pos) <= 1500.0,
                       "game_id": a.base or a.ref,
                       **({"house_goods": list(a.house_goods)} if a.house_goods is not None else {}),
                       **({"factions": [f"{f.name}, {f.rank_title}" if f.rank_title else f"{f.name}, rank {f.rank}" for f in a.factions_detailed]} if a.factions_detailed else {})})
    _world.engine().observe(_WORLD_KEY["key"], _WORLD_KEY["parent"], people=people[:40], place=world.cell.name,
                            absolute_hours=world.game_days * 24.0 if world.game_days else None,
                            tod=None if world.game_days else world.game_hour, weather=world.weather, indoors=world.cell.interior,
                            player={"name": world.player.name, "sex": world.player.sex})


def _world_band(world: "World", group: list) -> str:
    """The presence band, the same way _npc_presence_rule decides it."""
    from . import presence as _presence
    p = world.player
    gaps = [sum((a.pos[i] - p.pos[i]) ** 2 for i in range(3)) ** 0.5 for a in group]
    dets = [a.player_detection for a in group]
    reported = any(d.state or d.los for d in dets)
    return _presence.band(min(gaps) if gaps else 9999.0, los=any(d.los for d in dets) if reported else None,
                          detected=any(d.state >= 2 for d in dets) if reported else None,
                          sneaking=p.sneaking, invisible=p.invisible, interior=world.cell.interior)


def _ai_dm_llm(engine: "SceneEngine") -> Any:
    """The AI DM's one short call, on the same local backend as the bios and the NPC engine."""
    def call(system: str, user: str) -> str:
        backend = engine._bio_backend_factory()
        return "".join(backend.stream(system, user, max_tokens=400, first_token_timeout=25.0, total_timeout=45.0,
                                       json_object=True))
    return call


def _ai_dm_info(engine: "SceneEngine", actor: Any) -> dict:
    goods = list(actor.house_goods) if getattr(actor, "house_goods", None) else []
    facs = []
    for faction in getattr(actor, "factions_detailed", ()) or ():
        title = faction.rank_title or f"rank {faction.rank}"
        facs.append(f"{faction.name}, {title}")
    return {**_world_info(actor), "bio": engine._bio_text_for(actor), "house_goods": goods, "factions": facs}


def _radiant_director(engine, world, group, lines, scene):
    """Snapshot bridge-owned data, then let the model worker plan off the game connection."""
    from . import ai_dm
    key = _WORLD_KEY["key"]
    infos = [_world_info(a) for a in group]
    cast = [_ai_dm_info(engine, a) for a in group]
    band = _world_band(world, group)
    place = _scene_place(engine, world, group)
    chronicle = engine.memory.recent_chronicle(limit=3)
    def direct(job, opened):
        options = _world.scene_options(key, infos, {}, band, place=place)
        def call(system, user):
            text = "".join(engine._bio_backend_factory().stream(
                system, user, max_tokens=400, first_token_timeout=25.0, total_timeout=45.0,
                opened=opened, json_object=True))
            if job.cancelled:
                # The scheduler closed this stream because the scene was cancelled; the cut-off text is not a reply.
                raise ai_dm.Cancelled()
            return text
        try:
            result = ai_dm.direct_scene(cast, options, llm_call=call, place=place,
                weather=_world.we.scene_weather(world.weather, world.cell.interior),
                game_time=f"{world.game_hour:.0f}:00" if world.game_hour is not None else "",
                presence=band, chronicle=chronicle)
        except ai_dm.Cancelled:
            log.info("[DM DIRECTOR] stopped: the scene it was planning was cancelled")
            return None
        with engine._lock:
            if job.cancelled or engine.active_scene is not scene or key != _WORLD_KEY["key"]:
                job.cancelled = True
                return None
            if result.get("error"):
                # No fallback topic: a failed direction is an error and the scene ends (on_end -> "radiant-error").
                from .backends import BackendError
                raise BackendError(f"AI DM could not direct the scene: {result['error']}")
            return _world.plan_listen(key, infos, {}, band, lines, place=place,
                choice=result.get("choice"), direction=result.get("direction") or (), story=result.get("story"))
    return direct


def _world_plan_remark(engine: "SceneEngine", world: "World", actor: Any, presence: str) -> Any:
    """Oblivion's AI DM directs one solo remark."""
    from . import ai_dm
    info = _world_info(actor)
    place = _scene_place(engine, world, [actor])
    options = _world.bark_options(_WORLD_KEY["key"], info, {}, presence, place=place)
    call = ai_dm.direct_remark(_ai_dm_info(engine, actor), options, llm_call=_ai_dm_llm(engine),
                               place=place, weather=_world.we.scene_weather(world.weather, world.cell.interior),
                               game_time=f"{world.game_hour:.0f}:00" if world.game_hour is not None else "",
                               presence=presence, chronicle=engine.memory.recent_chronicle(limit=3))
    if call.get("error"):
        raise _world.we.WorldEngineError(f"AI DM: {call['error']}")
    return _world.plan_bark(_WORLD_KEY["key"], info, {}, presence, place=place,
                            choice=call["choice"], angle=call["angle"])


def _world_checkpoint(event: str, cp_id: str) -> None:
    if not cp_id:
        return
    if event == "save":
        _world.world_copied(_WORLD_KEY["key"], f"ob_cp_{cp_id}")
# --- end world-engine ---


def _npc_mind_setup(engine: "SceneEngine") -> None:
    """Start the engine for Oblivion; its writing and one-line fixes go through the bio (local) backend."""
    try:
        m = _npc_mind.configure("oblivion", engine.config.root, engine.config.root, __package__ or "oblivion_bridge",
                                log=lambda msg: log.info(msg))

        def llm(system: str, history: list, n: int) -> str:
            backend = engine._bio_backend_factory()
            user = str((history or [{}])[-1].get("text", ""))
            return "".join(backend.stream(system, user, max_tokens=n, first_token_timeout=25.0, total_timeout=45.0))

        m.bind_llm(llm)
    except Exception as err:  # never stop the bridge over the engine
        log.warning("NPC engine unavailable: %s", err)


def _npc_mind_events(engine: "SceneEngine", events: list[Any], player_text: str = "") -> list[Any]:
    """Second pass on each spoken line: kept, rewritten once, or dropped."""
    m = _npc_mind.mind()
    if m is None:
        return events
    out: list[Any] = []
    world = engine.world
    for ev in events:
        if not isinstance(ev, Spoken) and not (isinstance(ev, ActionRequest) and ev.action_type == "ModDisposition"):
            out.append(ev)
            continue
        actor = world.actor(ev.speaker) if world is not None else None
        npc_id = (actor.base if actor is not None else "") or engine._ref_to_base.get(ev.speaker, ev.speaker)
        if isinstance(ev, ActionRequest):
            delta = int((ev.args or {}).get("delta") or 0)
            if _npc_mind.safe(m.allow_disposition, npc_id, getattr(actor, "name", ""), delta, default=delta) == 0 and delta < 0:
                continue   # thick skin: no disposition drop for an order or a blunt question
        else:
            creature = bool(actor is not None and actor.creature)
            npc = _npc_mind.safe(m.resolve, npc_id, ev.name, creature=creature)
            text = _npc_mind.safe(m.review_sentence, npc.sid if npc is not None else npc_id,
                                  ev.name, ev.text, player_text, creature, default=ev.text)
            if not text:
                continue
            if world is not None and not (actor is not None and actor.creature):
                request = {"active_cell": world.cell.name, "player_name": world.player.name,
                           "nearby_entities": [{"name": a.name, "dead": a.dead, "race": a.race, "class": a.class_name}
                                               for a in world.actors]}
                text = _lore_check.validate(text, ev.name, world.world_id, request, world.cell.name)
                if not text:
                    continue
            if text != ev.text:
                ev = dataclasses.replace(ev, text=text)
        out.append(ev)
    return out


def _npc_presence_rule(world: "World", group: list) -> str:
    """Smart presence radius for a radiant talk: the rule for the speaker nearest the player ('' when hidden)."""
    try:
        from . import presence as _presence
        p = world.player
        gaps = [sum((a.pos[i] - p.pos[i]) ** 2 for i in range(3)) ** 0.5 for a in group]
        if not gaps:
            return ""
        gap = min(gaps)
        dets = [a.player_detection for a in group]
        reported = any(d.state or d.los for d in dets)   # all zero = the plugin sent nothing for this group
        band = _presence.band(gap, los=any(d.los for d in dets) if reported else None,
                              detected=any(d.state >= 2 for d in dets) if reported else None,
                              sneaking=p.sneaking, invisible=p.invisible, interior=world.cell.interior)
        log.info("Radiant presence: player %s (%.0f units)", band, gap)
        return _presence.rule(band, p.name, gap)
    except Exception as err:  # never lose a scene over the radius
        log.warning("Radiant presence skipped: %s", err)
        return ""


def _npc_mind_clean(world: "World | None", events: list[Any]) -> list[Any]:
    """Scene lines (radiant, overheard, barks): the engine's deterministic fixes, then the lore/fact check."""
    out: list[Any] = []
    for ev in events:
        if isinstance(ev, Spoken):
            text = _npc_mind.clean_spoken(ev.name, ev.text) if _npc_mind is not None else ev.text
            actor = world.actor(ev.speaker) if world is not None else None
            if text and world is not None and not (actor is not None and actor.creature):
                request = {"active_cell": world.cell.name, "player_name": world.player.name,
                           "nearby_entities": [{"name": a.name, "dead": a.dead, "race": a.race, "class": a.class_name}
                                               for a in world.actors]}
                text = _lore_check.validate(text, ev.name, world.world_id, request, world.cell.name)
            if not text:
                continue
            if text != ev.text:
                ev = dataclasses.replace(ev, text=text)
        out.append(ev)
    return out


def _npc_mind_checkpoint(event: str, cp_id: str) -> None:
    """What NPCs know of the player is frozen with each save and comes back with it on load."""
    m = _npc_mind.mind()
    if m is None or not cp_id:
        return
    if event == "save":
        _npc_mind.safe(m.save_game, cp_id)
# --- end npc-engine ---


def _speak_line(raw: str, player_name: str) -> str:
    """The O line as spoken words: no name label, quotes or emotes; at most two sentences."""
    text = " ".join(str(raw or "").replace('"', " ").split())
    names = "|".join(re.escape(n) for n in (player_name, "You", "Player") if n)
    label = re.match(r"^(?:%s)\s*:\s*" % names, text, re.I)
    if label:
        text = text[label.end():]
    text = clean_sentence(text)
    parts = re.split(r"(?<=[.!?])\s+", text)
    return " ".join(parts[:2]).strip()[:260]


class SceneEngine:
    """Stateful brain connected to ``OblivionAIChat.dll`` and the Web Control Panel."""

    def __init__(
        self,
        config: BridgeConfig,
        emit: Callable[[dict[str, Any]], None],
        *,
        backend_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self.config = config
        from .npc_watch import NpcWatch
        self.npc_watch = NpcWatch(config.log_path) if config.log_path else None
        self._emit_fn = emit
        self._clock = clock
        self._rng = rng or random.Random()
        self._lock = threading.RLock()

        self._backend: StreamingBackend | None = None
        self.backend_problem = ""
        self._custom_backend_factory = backend_factory is not None
        if backend_factory is not None:
            self._backend_factory = backend_factory
        else:
            try:
                self._backend = choose_backend(config)
                self._backend_factory = lambda: self._backend
            except ValueError as err:
                self.backend_problem = str(err)
                self._backend_factory = self._raise_backend_problem

        # Character-bible evolution is always local.  If dialogue is pointed
        # at another backend, keep the configured LM Studio model for this
        # background path so bios never depend on a cloud service.
        self._bio_backend: StreamingBackend | None = None
        self._configure_bio_backend(config)
        _lore_check.configure(config.root)
        _npc_mind_setup(self)  # npc-engine
        _world_setup(self)  # world-engine

        mem_dir = config.memory_dir or (config.root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat" / "Memories")
        self.memory = MemoryStore(mem_dir)
        self.canon = get_canon_index(config.root)
        self.memory.set_known_names(list(self.canon.by_name.keys()))  # canon NPC names, for memory tags
        self.curated_lore = get_curated_lore(config.root)
        self.notable_bios = get_notable_bios(config.root)
        self.action_lookup = get_action_lookup(config.root)
        self.setting_profile = get_setting_profile(config.root)
        self.world_events = get_world_events(config.root)
        self.map_markers = get_map_markers(config.root)
        self.book_library = get_book_library(config.root)
        wk_path = config.world_knowledge_path or (mem_dir.parent / "world_knowledge.txt")
        self.world_knowledge = WorldKnowledgeStore(wk_path)
        self.awareness = AwarenessTracker(config.scene)
        self.sessions = ConversationSessions(max_turns=max(4, config.max_history))
        self.director = DMDirector(self._rng)
        self.scheduler = RadiantScheduler(config.scene, self._rng)
        self.worker = ModelWorker(self._backend_factory)

        self.identity = Player()
        self._native_session_token = ""
        self._native_context_ready = False
        self._native_loaded_checkpoint = ""
        self._legacy_checkpoint_reset_pending = False
        self._legacy_checkpoint_reset_at = -1e9
        self.world: World | None = None
        self._last_world_at = 0.0
        self._last_world_mono = 0.0
        self._world_update_count = 0
        self._last_world_cell = ""
        self.active_scene: ActiveScene | None = None
        self._scene_seq = 0
        self._line_seq = 0
        self._capturing = False
        self._mic_active = False
        # Listen In is a mode, not a one-shot action. Radiant NPC-to-NPC
        # conversations are enabled by default and L toggles this mode.
        self._listen_in = True
        self._menu_open = False
        self._chatter_suppressed = False
        self._chatter_release_at = 0.0
        self._staged_refs: set[str] = set()
        self._last_player_at = -1e9
        self._last_speaker_ref = ""
        self._last_speaker_at = -1e9
        self._speak_pending = False  # an O (Speak to NPCs) line is being written
        self._auto_talk_6 = False
        self._last_bystander_chime_at = -1e9
        self._last_bio_attempt_at = -1e9
        self._bio_dirty: set[str] = set()
        self._bio_inflight: set[str] = set()
        self._gaze_since: dict[str, float] = {}
        self._greeted_until: dict[str, float] = {}
        # Groups before barks: a solo bark only after 6 group conversations, from a bystander, and only if heard.
        self._group_talks_since_bark = 0
        self._pending_offer: PendingOffer | None = None
        self._pending_lines: dict[int, dict[str, Any]] = {}
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=80)
        self._sent_display_names: dict[str, str] = {}
        self._ref_to_base: dict[str, str] = {}
        self._names: NameBook | None = None
        self._session_state = "waiting"
        self._session_end_reason = ""
        self._session_ended_at = 0.0

        now = self._clock()
        self._last_bio_attempt_at = now
        self.scheduler.reset(now)

    def _raise_backend_problem(self) -> Any:
        raise ValueError(self.backend_problem or "Model backend is not configured.")

    def _configure_bio_backend(self, config: BridgeConfig) -> None:
        """Pin bio evolution to the local OpenAI-compatible LM Studio route."""
        if self._custom_backend_factory or config.backend in {"local", "openai", "openai_compat"}:
            self._bio_backend_factory = self._backend_factory
            return
        local_config = dataclasses.replace(config, backend="local")
        self._bio_backend = StreamingBackend(local_config, "openai")
        self._bio_backend_factory = lambda: self._bio_backend

    def stop(self) -> None:
        self.worker.stop()
        self.memory.close()

    def _emit(self, payload: dict[str, Any]) -> None:
        self._recent_events.append({"t": round(time.time(), 2), "dir": "out", "msg": payload})
        try:
            self._emit_fn(payload)
        except Exception:
            log.exception("Failed to emit message to plugin.")

    def _notice(self, text: str) -> None:
        if text:
            self._emit({"type": "notice", "text": text})

    def _set_chatter_suppressed(self, suppressed: bool) -> None:
        if suppressed != self._chatter_suppressed:
            self._chatter_suppressed = suppressed
            self._emit({"type": "chatter_suppress", "suppressed": suppressed})

    def _stage_actors(self, refs: list[str], target: str) -> None:
        desired = set(refs)
        to_release = sorted(self._staged_refs - desired)
        for ref in to_release:
            self._emit({"type": "stage", "action": "release", "speaker": ref})
        for ref in refs:
            if ref:
                self._emit({"type": "stage", "action": "engage", "speaker": ref, "target": target})
        self._staged_refs = desired

    def _release_all_staging(self) -> None:
        for ref in sorted(self._staged_refs):
            self._emit({"type": "stage", "action": "release", "speaker": ref})
        self._staged_refs.clear()

    # --- Generic NPC Unique Naming (per refID, never mutating TESNPC) ---------

    def _name_book(self) -> NameBook:
        """Every generated name already handed out (all saves) plus canon names, so no name is ever repeated."""
        if self._names is None:
            canon_npcs = getattr(self.canon, "npcs", None) or {}
            book = NameBook(str(rec.get("name") or "") for rec in canon_npcs.values() if isinstance(rec, dict))
            for row in self.memory.generated_name_claims():
                book.claim(str(row["ref_id"]), str(row["assigned_name"]))
            self._names = book
        return self._names

    def _resolve_actor_names(self, world: World) -> World:
        updated: list[Actor] = []
        changed = False
        for actor in world.actors:
            if actor.ref and actor.base:
                self._ref_to_base[actor.ref] = actor.base
            if actor.creature:
                updated.append(actor)
                continue
            raw_name = actor.name
            generic = is_generic_name(raw_name)
            assigned = self.memory.get_generated_name(actor.ref)
            if assigned and generic and not self._name_book().claim(actor.ref, assigned):
                # Another NPC (or a canon character) already carries this name, first name or family name.
                log.info("Renaming %s: '%s' repeats a name already in use", actor.ref, assigned)
                assigned = None
            if not assigned and generic:
                assigned = self._name_book().generate(actor.ref, f"{actor.ref}|{raw_name}", race=actor.race, gender=actor.sex)
                self.memory.set_generated_name(
                    actor.ref,
                    assigned,
                    base_id=actor.base,
                    race=actor.race,
                    sex=actor.sex,
                )
            if assigned:
                if assigned != raw_name:
                    updated.append(dataclasses.replace(actor, name=assigned))
                    changed = True
                else:
                    updated.append(actor)
                base_label = ""
                if raw_name and raw_name.lower() != assigned.lower():
                    base_label = raw_name
                elif actor.base:
                    canon_rec = self.canon.lookup(base_id=actor.base)
                    if canon_rec and str(canon_rec.get("name", "")).lower() != assigned.lower():
                        base_label = str(canon_rec["name"])
                if base_label and base_label.lower() != assigned.lower():
                    hud_name = f"{base_label} - {assigned}"
                    if self._sent_display_names.get(actor.ref) != hud_name:
                        self._sent_display_names[actor.ref] = hud_name
                        self._emit({"type": "display_name", "ref": actor.ref, "name": hud_name})
            else:
                updated.append(actor)
        return dataclasses.replace(world, actors=tuple(updated)) if changed else world

    # --- Wire Message Entrypoint ----------------------------------------------

    def handle_message(self, raw: dict[str, Any]) -> None:
        mtype = str(raw.get("type", "")).strip().lower()
        self._recent_events.append({"t": round(time.time(), 2), "dir": "in", "type": mtype})
        with self._lock:
            if mtype == "hello":
                self._on_hello(raw)
            elif mtype == "world":
                self._on_world(raw)
            elif mtype == "speech_start":
                self._on_speech_start()
            elif mtype == "speech_end":
                self._on_speech_end()
            elif mtype == "heard":
                self._on_heard(raw)
            elif mtype == "said":
                self._on_said(raw)
            elif mtype == "playback_finished":
                scene = self.active_scene
                if (scene and scene.kind in {"radiant", "auto"} and scene.scene_id == raw.get("scene")
                        and scene.gen == raw.get("gen") and scene.playing_line == raw.get("line_id")):
                    scene.playing_line = 0
            elif mtype == "hotkey":
                self._on_hotkey(raw)
            elif mtype == "vanilla_dialog":
                self._on_vanilla_dialog(raw)
            elif mtype == "checkpoint":
                self._on_checkpoint(raw)
            elif mtype == "menu":
                self._menu_open = bool(raw.get("open"))
            elif mtype == "mic_state":
                self._mic_active = bool(raw.get("enabled"))
                console.feed(
                    "Microphone listening: ON (speak naturally)" if self._mic_active else "Microphone listening: OFF",
                    "quiet",
                )
            elif mtype == "reset":
                self._on_reset(raw)
            elif mtype == "session_end":
                self._on_session_end(raw)

    def get_dm_config(self) -> dict[str, str]:
        raw = self.memory.get_dm_state("dm_config")
        if isinstance(raw, dict):
            return {
                "archetype": str(raw.get("archetype") or "balanced"),
                "mood": str(raw.get("mood") or "immersive"),
                "notes": str(raw.get("notes") or ""),
            }
        return {"archetype": "balanced", "mood": "immersive", "notes": ""}

    def _dm_direction_note(self) -> str:
        dm = self.get_dm_config()
        bits: list[str] = []
        if dm["archetype"] and dm["archetype"] != "balanced":
            bits.append(f"Tone archetype: {dm['archetype']}.")
        if dm["mood"] and dm["mood"] != "immersive":
            bits.append(f"Campaign mood: {dm['mood']}.")
        if dm["notes"]:
            bits.append(f"Active threads: {dm['notes'][:220]}")
        return " ".join(bits)

    def _prepare_scene_lore(
        self,
        *,
        primary: Hearer,
        world: World,
        talk_text: str,
        canon_map: dict[str, dict[str, Any] | None],
        own_world: bool,
        world_knowledge: Any = None,
        recent_memories: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[str], list[str], list[str], str, str]:
        location_desc = self.map_markers.describe_location(world.cell, world.player.pos)
        seen_events = self.memory.get_dm_state("quest_events_seen")
        if own_world:
            known_events, hidden_facts = [], set()
        else:
            known_events, hidden_facts, updated_seen, changed = self.world_events.known_by(
                actor=primary.actor,
                location=f"{world.cell.name} {location_desc}",
                canon=canon_map.get(primary.actor.ref),
                world_state=world.world_state,
                game_days=world.game_days,
                seen_store=seen_events if isinstance(seen_events, dict) else None,
            )
            if changed:
                self.memory.set_dm_state("quest_events_seen", updated_seen)
        # Events tagged about_player (recognition as Hero of Kvatch / Grand Champion) only fire if NPC SEES player.
        event_facts = [
            e.fact for e in known_events if (not e.about_player or primary.awareness == SEES)
        ]
        world_facts = filter_world_facts(self.setting_profile, hidden_facts, own_world=own_world)

        combined_talk = talk_text
        if recent_memories:
            tail_txt = " ".join(str(r.get("text") or "") for r in recent_memories[-2:] if r.get("text"))
            if tail_txt:
                combined_talk = f"{talk_text} {tail_txt}"

        lv = expertise_levels(primary.actor, self.setting_profile.expertise, canon_map.get(primary.actor.ref))
        primary_factions = list(primary.actor.factions) + list((canon_map.get(primary.actor.ref) or {}).get("factions") or [])
        lore_notes = self.curated_lore.select(
            location=f"{world.cell.name} {location_desc}",
            factions=primary_factions,
            talk=combined_talk,
            own_world=own_world,
            hidden_ids=hidden_facts,
            world_state=world.world_state,
            expertise_levels=lv,
            world_knowledge=world_knowledge,
        )
        book_note = self.book_library.note_for_talk(combined_talk, lv)
        dm_note = self._dm_direction_note()
        return location_desc, world_facts, event_facts, lore_notes, book_note, dm_note

    def hot_reload_config(self) -> None:
        fresh = BridgeConfig.from_root(self.config.root)
        with self._lock:
            self.config = fresh
            self.awareness = AwarenessTracker(fresh.scene)
            self.scheduler = RadiantScheduler(fresh.scene, self._rng)
            self.scheduler.reset(self._clock())
            try:
                self._backend = choose_backend(fresh)
                self.backend_problem = ""
                self._backend_factory = lambda: self._backend
                self.worker._backend_factory = self._backend_factory
                self._custom_backend_factory = False
                self._configure_bio_backend(fresh)
            except ValueError as err:
                self.backend_problem = str(err)

    def _attest_native_context(self, raw: dict[str, Any], *, load: bool = False) -> None:
        """One exact current session; unknown co-save or missing legacy identity never inherits another playthrough."""
        wid = str(raw.get("world_id") or self.memory.active_world_id).strip()[:80]
        token = str(raw.get("session_id") or "").strip()[:80]
        cp = str(raw.get("loaded_checkpoint_id") or (raw.get("checkpoint_id") if load else "") or "").strip()[:80]
        day = float(raw.get("game_days") or (self.world.game_days if self.world else 0.0))
        if not token and not raw.get("world_id") and not load:
            return  # old non-world diagnostics have no authority to change durable context
        if token and self._native_context_ready and token == self._native_session_token and wid == self.memory.active_world_id and cp == self._native_loaded_checkpoint:
            return
        if not token and not load and self._native_context_ready and wid == self.memory.active_world_id:
            return
        old=(self.memory.active_world_id,self.memory.active_timeline_id)
        # Cancel stale model/voice callbacks on the old context before moving its persistent branch.
        self._reset_runtime_state();self.world=None
        if token:
            result=self.memory.open_native_session(token,world_id=wid,checkpoint_id=cp,game_days=day)
        else:
            result=self.memory.sync_checkpoint_load(cp if load else "",world_id=wid,game_days=day)
        now=(self.memory.active_world_id,self.memory.active_timeline_id)
        self._native_session_token=token;self._native_loaded_checkpoint=cp;self._native_context_ready=True
        key=f"ob_{now[0]}_{now[1]}";parent=f"ob_cp_{cp}" if result.get("known_checkpoint") and cp else ""
        if old!=now or _WORLD_KEY["key"]!=key:
            _WORLD_KEY.update(key=key,parent=parent)
            mind=_npc_mind.mind()
            if mind is not None:
                _npc_mind.safe(mind.set_save,key,cp if parent else "",bool(result.get("branched")))

    def _on_hello(self, raw: dict[str, Any]) -> None:
        self._auto_talk_6 = raw.get("auto_talk_turns") == 6
        self.identity = parse_identity(raw.get("player"))
        self._mic_active = bool(raw.get("mic_enabled", self.config.mic_enabled))
        self.world = None
        self._last_world_at = 0.0
        self._last_world_mono = 0.0
        self._world_update_count = 0
        self._last_world_cell = ""
        self._chatter_suppressed = False  # a (re)connected plugin starts with vanilla chatter restored
        self._chatter_release_at = 0.0
        self._session_state = "connected"
        self._session_end_reason = ""
        self._session_ended_at = 0.0
        self._sent_display_names.clear()
        self._ref_to_base.clear()
        self._bio_dirty.clear()
        self._bio_inflight.clear()
        self._attest_native_context(raw)
        console.feed(
            f"In-game session ready as {self.identity.name} ({self.identity.race or 'Cyrodiil'}).",
            "quiet",
        )
        console.feed(
            "Microphone listening: ON (speak naturally)" if self._mic_active else "Microphone listening: OFF",
            "quiet",
        )

    def _on_world(self, raw: dict[str, Any]) -> None:
        self._attest_native_context(raw)
        now = self._clock()
        world_gap = (now - self._last_world_mono) if self._last_world_mono > 0.0 else 0.0
        self._last_world_mono = now
        parsed = parse_world(raw, self.identity)
        world = self._resolve_actor_names(parsed)
        prev = self.world
        was_menu_open = self._menu_open
        self.world = world
        self._last_world_at = time.time()
        self._world_update_count += 1
        self._last_world_cell = world.cell.name
        self._menu_open = world.player.menu_open
        self.awareness.observe(world, now)
        _world_call("world observe", _world_observe, world)  # world-engine
        mind = _npc_mind.mind()
        if mind and prev is not None and prev.cell.name != world.cell.name:
            for actor in world.actors:
                if world.present(actor) and not actor.creature:
                    _npc_mind.safe(mind.observe_social, actor.ref, actor.name, world.cell.name)
        if mind and prev is not None and prev.cell.space == world.cell.space:
            previously_alive = {actor.ref for actor in prev.actors if not actor.dead}
            deaths = [actor for actor in world.actors if actor.dead and actor.ref in previously_alive]
            for victim in deaths:
                witnesses = [a for a in world.actors if world.present(a) and not a.creature
                             and distance(a.pos, victim.pos) <= 400]
                if witnesses:
                    witness = min(witnesses, key=lambda a: distance(a.pos, victim.pos))
                    fact = f"{victim.name} was killed in {world.cell.name}."
                    _npc_mind.safe(mind.observe_social, witness.ref, witness.name, world.cell.name, (), [(fact, world.cell.name)])

        if prev is None or prev.cell.id != world.cell.id:
            living = sum(1 for a in world.actors if not a.dead and not a.creature)
            console.feed(
                f"Location: {world.cell.name or 'Cyrodiil'} ({living} nearby NPC{'s' if living != 1 else ''})",
                "quiet",
            )

        # Expire stale item offers cleanly.
        if self._pending_offer and now >= self._pending_offer.expires_at:
            self._notice(f"Offer with {self._pending_offer.speaker_name} expired.")
            self._pending_offer = None

        # Detect cell/space change -> end scenes left behind.
        if prev is not None and prev.cell.space != world.cell.space:
            self._end_scene("cell-change")
            self.sessions.clear()

        if self.active_scene is None and self._chatter_suppressed and now >= self._chatter_release_at:
            self._set_chatter_suppressed(False)

        if self.active_scene is not None and world_gap > 0.0 and (
            world_gap > 4.0 or was_menu_open or self._menu_open or world.player.menu_open
        ):
            scene = self.active_scene
            scene.last_activity += world_gap
            if scene.playback_until > 0.0:
                scene.playback_until += world_gap
            scene.last_hold += world_gap
            if scene.gather_deadline > 0.0:
                scene.gather_deadline += world_gap
            for ref in list(scene.out_of_range_since):
                scene.out_of_range_since[ref] += world_gap

        if self.npc_watch is not None:
            try:
                self.npc_watch.observe(world, self.active_scene, now)
            except OSError as exc:
                log.error("[NPC WATCH] could not write npc_watch.log: %s", exc)
        # Monitor active scene health (separation, death, idle); combat does not cancel spoken AI scenes.
        if self.active_scene is not None:
            self._check_active_scene(world, now)

        # Schedule radiant talks, ambient barks, or idle background bio pre-gen.
        self._maybe_schedule_idle_work(world, now)

    def _check_active_scene(self, world: World, now: float) -> None:
        scene = self.active_scene
        if scene is None:
            return
        pending_lines = any(meta.get("scene") == scene.scene_id for meta in self._pending_lines.values())
        if self._menu_open:
            return
        if scene.kind == "auto":
            if not self._auto_cast_current(world, scene):
                self._finish_scene("auto-cast-unavailable")
            elif (scene.generation_finished and not pending_lines and not scene.playing_line
                  and now >= scene.playback_until):
                self._finish_scene("complete", emit_cancel=False)
            return
        if scene.kind == "radiant" and scene.phase == "gathering":
            self._check_gathering(world, now, scene)
            return
        if scene.kind == "radiant":
            participant_states = [world.actor(ref) for ref in scene.participants]
            if any(actor is not None and actor.dead for actor in participant_states):
                self._finish_scene("actor-dead")
                return
            # A completed generation may still have queued audio. Validate the
            # cast before keeping it staged, even while those lines play.
            if any(a is None or not world.present(a) for a in participant_states):
                self._finish_scene("left")
                return
            if any(a.package in {"ambush", "fleenotcombat", "accompany"} for a in participant_states):
                self._finish_scene("route-resumed")
                return
            # Hearing rule: once going, a scene never stops because the player walked away; the voice fades.
            _apart = [(a, b, distance(a.pos, b.pos)) for i, a in enumerate(participant_states)
                      for b in participant_states[i+1:]]
            if any(gap > self.config.scene.radiant_separation_units for _a, _b, gap in _apart):
                log.info("Radiant scene %s separated: %s (limit %.0f)", scene.scene_id,
                         "; ".join(f"{x.name}<->{y.name} {g:.0f} units" for x, y, g in _apart),
                         self.config.scene.radiant_separation_units)
                self._finish_scene("separated")
                return
            # on_end flushes the parser after the worker sets ended_at.
            # Wait for both that flush and native playback of the final turn.
            if (scene.generation_finished and not pending_lines and not scene.playing_line
                    and now >= scene.playback_until):
                self._finish_scene("complete", emit_cancel=False)
                self.scheduler.next_at = now
            return
        if (
            now - scene.last_activity >= self.config.scene.scene_idle_seconds
            and not self.worker.busy
            and not pending_lines
            and now >= scene.playback_until
        ):
            self._end_scene("idle")
            return
        alive: list[Actor] = []
        for ref in scene.participants:
            actor = world.actor(ref)
            if actor is None or actor.dead or not world.present(actor):
                if actor and actor.dead:
                    self._record_death_event(actor, world)
                continue
            alive.append(actor)

        if scene.kind == "player":
            if not alive:
                self._end_scene("left")
                return
            # Track speakers walking out of range for > leave_seconds; release vertical outliers immediately.
            for a in alive:
                if abs(a.pos[2] - world.player.pos[2]) > 220.0 and a.ref in self._staged_refs:
                    self._emit({"type": "stage", "action": "release", "speaker": a.ref})
                    self._staged_refs.discard(a.ref)
                if player_hears_npc(world, a, self.config.scene, scene.hearing_loudness) is None:
                    since = scene.out_of_range_since.setdefault(a.ref, now)
                    if now - since >= self.config.scene.leave_seconds:
                        self._end_scene("out-of-range", emit_cancel=scene.emitted_lines == 0)
                        return
                else:
                    scene.out_of_range_since.pop(a.ref, None)

    def _record_death_event(self, actor: Actor, world: World) -> None:
        self.memory.add_chronicle(
            "death",
            f"{actor.name} fell in {world.cell.name or 'Cyrodiil'}.",
            location=world.cell.name,
            actors=[actor.name],
            game_days=world.game_days,
        )

    def _end_scene(self, reason: str, *, emit_cancel: bool = True) -> None:
        scene = self.active_scene
        if scene is None:
            return
        self._finish_scene(reason, emit_cancel=emit_cancel)

    def _cancel_scene_voice(self, scene: ActiveScene, reason: str) -> None:
        self._pending_lines = {
            line_id: meta for line_id, meta in self._pending_lines.items()
            if meta["scene"] != scene.scene_id or meta.get("gen", scene.gen) > scene.gen
        }
        self._emit({"type": "cancel", "scene": scene.scene_id, "gen": scene.gen, "reason": reason})

    _END_WORDS = {
        "actor-dead": "someone in it died", "anchor-left": "the one they were meeting left",
        "anchor-unavailable": "the one they were meeting got busy or out of earshot",
        "cast-unavailable": "nobody left who could talk", "cell-change": "you changed area",
        "could-not-meet": "they could not reach each other in time", "complete": "finished",
        "idle": "went quiet", "left": "they walked off", "out-of-range": "out of range",
        "player-joined": "you joined in", "player-spoke": "you spoke", "player-talk": "you started talking",
        "radiant-error": "an error (see bridge.log)", "route-resumed": "they went back to their routine",
        "separated": "they drifted apart", "world-engine-error": "a world engine error (see bridge.log)",
    }

    def _finish_scene(self, reason: str, *, emit_cancel: bool = True) -> None:
        scene = self.active_scene
        if scene is None:
            return
        if scene.kind == "radiant":
            if reason == "complete" and scene.delivered_lines >= 2:
                self._group_talks_since_bark += 1
            # Key-step indicator (corner notice): every radiant scene says how it ended.
            self._notice(f"Conversation ended: {self._END_WORDS.get(reason, reason)}")
        if scene.job is not None:
            self.worker.cancel(scene.job)
        if emit_cancel:
            self._cancel_scene_voice(scene, reason)
        self.active_scene = None
        self._release_all_staging()
        # Keep vanilla ambient chatter quiet a little longer: with AI talks every 20-30 s, a vanilla conversation
        # starting in the gap ran on into the next AI scene (2026-12-01 "vanilla lines getting mixed up").
        self._chatter_release_at = self._clock() + self.config.scene.vanilla_quiet_after_seconds

    def _reassert_scene_holds(
        self, world: World, scene: ActiveScene, alive: list[Actor] | None = None
    ) -> None:
        actors = alive if alive is not None else [world.actor(ref) for ref in scene.participants]
        actors = [actor for actor in actors if actor is not None and world.present(actor) and not actor.in_combat]
        if len(actors) < 2:
            return
        for actor in actors:
            preferred = scene.hold_targets.get(actor.ref, "")
            target = next((other for other in actors if other.ref == preferred and other.ref != actor.ref), None)
            if target is None:
                target = next(other for other in actors if other.ref != actor.ref)
            self._emit({"type": "stage", "action": "engage", "speaker": actor.ref, "target": target.ref})

    def _on_speech_start(self) -> None:
        self._capturing = True
        # Only background work yields to a possible voice. NPC scenes stop when the player is actually heard
        # addressing someone (_on_heard, "player-joined"): the open mic also fires on game audio and footsteps
        # through the speakers, which ended NPC conversations as "barge-in" the instant they began
        # (OblivionAIChat.log 2026-12-01 00:00:54).
        self.worker.cancel_lower(BACKGROUND)

    def _on_speech_end(self) -> None:
        """Release the capture gate even when STT yields no usable transcript.

        ``heard`` is intentionally not guaranteed: STT can return an empty
        result, fail, or reject a transcript as self-echo.  The VAD segment
        ending is the authoritative point at which the scheduler may resume.
        """
        self._capturing = False

    def _on_heard(self, raw: dict[str, Any]) -> None:
        self._capturing = False
        text = str(raw.get("text") or "").strip()
        loudness = str(raw.get("loudness") or "normal").strip().lower()
        if loudness not in {"whisper", "normal", "raised", "shout"}:
            loudness = "normal"
        if not text:
            return
        if self.world is None or self._menu_open:
            return
        if self.backend_problem:
            self._notice(self.backend_problem)
            return

        now = self._clock()
        world = self.world
        self._last_player_at = now
        speak_player = bool(raw.get("speak_player", False))
        if not speak_player:
            console.feed(f'{world.player.name} ({loudness}): "{text}"', "player")

        hearers = player_hearers(world, loudness, self.config.scene, self.awareness, now)
        if not hearers:
            console.feed("No nearby NPC could hear you.", "quiet")
            return
        self._mark_bio_dirty(*(hearer.actor.ref for hearer in hearers))

        # Record voices-only hearers (1.5R band) into memory without triggering an LLM reply.
        for hearer in hearers:
            if hearer.band == VOICES:
                self.memory.append(
                    hearer.actor.ref,
                    kind="overheard",
                    speaker="Someone",
                    speaker_ref=world.player.ref,
                    text=None,
                    scene=self._scene_seq,
                    game_days=world.game_days,
                )

        active_partner = (
            self.active_scene.participants[0]
            if (self.active_scene is not None and self.active_scene.kind == "player" and self.active_scene.participants)
            else ""
        )
        last_speaker = active_partner or (
            self._last_speaker_ref
            if (now - self._last_speaker_at) <= self.config.scene.last_speaker_seconds
            else ""
        )
        addressing = None
        forced = str(raw.get("addressee") or "").strip()
        if forced:  # O (Speak to NPCs): the line was written TO this person, so they answer it
            picked = [h for h in hearers if h.band == WORDS and h.actor.ref == forced]
            if not picked:
                return
            addressing = Addressing((picked[0],), "spoken-to")
        if addressing is None:
            addressing = resolve_addressees(text, hearers, world.player, last_speaker, self.config.scene)
        if addressing is None or not addressing.addressed:
            return

        # Interrupt any prior radiant or player generation immediately.
        if self.active_scene is not None:
            if self.active_scene.kind in {"radiant", "bark", "auto"}:
                self._finish_scene("player-joined")
            elif self.active_scene.job is not None:
                self.worker.cancel(self.active_scene.job)
                self._cancel_scene_voice(self.active_scene, "new-player-turn")

        primary = addressing.addressed[0]
        addressed_refs = {h.actor.ref for h in addressing.addressed}
        word_hearers = [h for h in hearers if h.band == WORDS][: self.config.scene.max_hearers]
        bystanders = [h for h in word_hearers if h.actor.ref not in addressed_refs]
        invitation = fieldcraft.invitation(text)
        invited = None
        if invitation and not world.player.in_combat:
            wanted = fieldcraft.name_key(invitation)
            follower = wanted in {"my companion", "our companion", "my follower", "my teammate"}
            eligible = [h for h in word_hearers if not h.actor.in_combat and not h.actor.sleeping
                        and (h.actor.follower if follower else fieldcraft.name_key(h.actor.name) == wanted)]
            if len(eligible) == 1:
                invited = eligible[0]
        allow_chime = (now - self._last_bystander_chime_at) >= self.config.scene.chime_in_seconds
        if invitation:
            active_bystanders = [invited] if invited and invited.actor.ref != primary.actor.ref else []
            secondary = active_bystanders
        else:
            active_bystanders = bystanders[:1] if allow_chime and not addressing.exact_name else []
            secondary = list(addressing.addressed[1:2]) + active_bystanders

        # Keep scene ID if continuing with the same primary speaker; otherwise start a fresh scene.
        if (
            self.active_scene is not None
            and self.active_scene.kind == "player"
            and primary.actor.ref in self.active_scene.participants
        ):
            scene = self.active_scene
            scene.gen += 1
            scene.last_activity = now
            scene.hearing_loudness = loudness
            # A usable new utterance is proof that the target is currently
            # reachable.  Restart the leave grace period from this turn.
            scene.out_of_range_since.pop(primary.actor.ref, None)
        else:
            self._scene_seq += 1
            scene = ActiveScene(
                scene_id=self._scene_seq,
                kind="player",
                gen=1,
                participants=[primary.actor.ref] + [h.actor.ref for h in secondary],
                cell_space=world.cell.space,
                hearing_loudness=loudness,
                last_activity=now,
            )
            self.active_scene = scene

        if speak_player:
            self._line_seq += 1
            player_line_id = self._line_seq
            self._pending_lines[player_line_id] = {
                "scene": scene.scene_id,
                "gen": scene.gen,
                "speaker": world.player.ref,
                "name": world.player.name,
                "text": text,
                "listener": primary.actor.ref,
                "game_days": world.game_days,
                "is_player": True,
                "loudness": loudness,
            }
            self._emit(
                {
                    "type": "say",
                    "line_id": player_line_id,
                    "scene": scene.scene_id,
                    "gen": scene.gen,
                    "speaker": world.player.ref,
                    "speaker_name": world.player.name,
                    "listener": primary.actor.ref,
                    "text": text,
                    "voice_profile": world.player.voice_profile,
                }
            )

        # Write player speech into hearers' memory immediately.
        for hearer in word_hearers:
            if hearer.awareness == UNSEEN:
                self.awareness.mark_unseen(hearer.actor.ref, now)
                mem_kind = "heard-unseen"
                spk_name = "Unseen voice"
            elif hearer.actor.ref in addressed_refs:
                mem_kind = "heard"
                spk_name = world.player.name if hearer.awareness == SEES else "Someone"
            else:
                mem_kind = "overheard"
                spk_name = world.player.name if hearer.awareness == SEES else "Someone"
            self.memory.append(
                hearer.actor.ref,
                kind=mem_kind,
                speaker=spk_name,
                speaker_ref=world.player.ref,
                text=text,
                scene=scene.scene_id,
                game_days=world.game_days,
            )

        # Engage 0-token 3D physical staging & suppress vanilla chatter while conversing.
        should_hold = (
            primary.awareness in {SEES, RECENT}
            or addressing.reason == "spoken-to"
            or addressing.direct
        )
        if should_hold and not primary.actor.in_combat and fieldcraft.guide_destination(text) is None:
            held = [primary.actor.ref] + [h.actor.ref for h in secondary[:1] if h.awareness in {SEES, RECENT}]
            self._stage_actors(held, "player")
        self._set_chatter_suppressed(True)

        # Gather zero-token dossiers (ESM canon + 113 handwritten notable bios + sticky SQLite bios) & KV-cache session.
        wk = self.world_knowledge.load()
        own_world = wk.enabled and wk.mode == "replace"
        all_panel = [primary] + secondary
        canon_map = {
            h.actor.ref: self.canon.lookup(base_id=h.actor.base, name=h.actor.name) for h in all_panel
        }
        bio_map: dict[str, str] = {}
        rel_map: dict[str, int] = {}
        perm_map: dict[str, list[dict[str, Any]]] = {}
        recent_map: dict[str, list[dict[str, Any]]] = {}
        for h in all_panel:
            bio_map[h.actor.ref] = self._bio_text_for(h.actor, own_world=own_world)
            rel_map[h.actor.ref] = int(self.memory.get_relationship(h.actor.ref).get("disposition_delta", 0))
            recent_map[h.actor.ref] = self.memory.recent(h.actor.ref, min(6, self.config.max_history))
            _others = [o.actor.name for o in all_panel if o is not h]
            _recalled = self.memory.recall(h.actor.ref, names=_others, text=text,
                                           exclude=[r.get("text") for r in recent_map[h.actor.ref]])
            perm_map[h.actor.ref] = self.memory.get_permanent_memories(h.actor.ref, limit=6)[:2] + _recalled

        location_desc, world_facts, event_facts, lore_notes, book_note, dm_note = self._prepare_scene_lore(
            primary=primary,
            world=world,
            talk_text=text,
            canon_map=canon_map,
            own_world=own_world,
            world_knowledge=wk,
            recent_memories=recent_map.get(primary.actor.ref),
        )

        base_prefix = load_system_prefix(self.config.prompt_path, wk)
        system_candidate = build_player_system(
            base_prefix=base_prefix,
            actions_enabled=self.config.actions_enabled,
            primary=primary,
            secondary=secondary,
            world=world,
            canon_map=canon_map,
            bio_map=bio_map,
            rel_map=rel_map,
            perm_map=perm_map,
            recent_map=recent_map,
            active_quests=self.memory.list_custom_quests(status="active"),
            chronicle=self.memory.recent_chronicle(limit=3),
            legend=self.memory.get_legend(limit=3),
            setting_profile=self.setting_profile,
            location_desc=location_desc,
            world_facts=world_facts,
            world_event_facts=event_facts,
            dm_note=dm_note,
        )

        if grounded_idle.enabled(self.config):
            system_candidate += "\n" + grounded_idle.RULES + "\n" + grounded_idle.facts(world,[primary.actor])
        session_key = f"scene:{scene.scene_id}:{primary.actor.ref}"
        snap = TurnSnapshot(
            cell_name=world.cell.name,
            disposition=primary.actor.disposition + rel_map.get(primary.actor.ref, 0),
            awareness=primary.awareness,
            speaker_scope=tuple(sorted((h.actor.ref, h.awareness) for h in all_panel)),
            lore_generation=_lore_check.current_generation(),
            weather=world.weather,
            weapon_out=world.player.weapon_out,
            in_combat=primary.actor.in_combat,
            bounty=world.player.bounty,
        )
        session, _first, delta_block = self.sessions.open_or_continue(session_key, system_candidate, snap)
        anti_repeat = self.sessions.anti_repetition_hint(session_key)

        combat = primary.actor.in_combat
        max_sentences = self.config.scene.combat_sentences if combat else self.config.scene.max_sentences
        teacher = primary.actor
        canon = canon_map.get(teacher.ref) or {}
        lesson_note = lesson_turn(
            (self.memory.active_world_id, self.memory.active_timeline_id, teacher.ref),
            text, f"{teacher.name} {teacher.class_name} {canon.get('services', '')}",
            available=not (combat or world.player.in_combat or teacher.creature),
        )
        mind = _npc_mind.mind()
        effective = teacher.disposition + rel_map.get(teacher.ref, 0)
        if mind:
            _npc_mind.safe(mind.observe_social, teacher.ref, teacher.name, world.cell.name)
            effective = _npc_mind.safe(mind.social_turn, teacher.ref, text, effective, default=effective)
            lore_notes = list(lore_notes or []) + _npc_mind.safe(
                mind.social_news, teacher.ref, world.cell.name, teacher.disposition, default=[]
            )
        destination = fieldcraft.guide_destination(text)
        parley, toll = fieldcraft.truce_request(text)
        note = fieldcraft.journal_note(text)
        guide_ref = ""
        parley_cost = None
        cue = ""
        if note is not None:
            if mind:
                _npc_mind.safe(mind.journal_note, "Player note", teacher.name, world.cell.name, note)
            cue = "Briefly acknowledge the player's note for the memory journal."
        elif destination is not None:
            if primary.awareness != SEES or combat or world.player.in_combat or effective < 40:
                cue = "Decline to guide the player right now."
            elif not destination:
                cue = "Ask where the player wants to go."
            elif fieldcraft.name_key(destination) == fieldcraft.name_key(world.cell.name):
                cue = "Tell the player they are already there."
            else:
                matches = [a for a in world.actors if world.present(a) and a.ref != teacher.ref
                           and not a.in_combat and not a.sleeping and distance(a.pos, teacher.pos) <= 900
                           and fieldcraft.name_key(a.name) == fieldcraft.name_key(destination)]
                if len(matches) == 1 and distance(matches[0].pos, teacher.pos) > 160:
                    guide_ref = matches[0].ref
                    cue = f"Tell the player to follow you to {matches[0].name}."
                elif len(matches) == 1:
                    cue = f"Point out that {matches[0].name} is right here."
                else:
                    cue = "Ask for a nearby landmark or living person you can locate before offering to lead."
        elif parley:
            if (self.config.actions_enabled and primary.awareness == SEES and combat and teacher.combat_target_is_player
                    and not teacher.creature and not (teacher.guard and world.player.bounty)
                    and not any(a.ref != teacher.ref and a.combat_target_is_player for a in world.actors)
                    and fieldcraft.accepts_truce(text, effective, world.player.weapon_out or world.player.fists_out)
                    and (toll is None or (world.player.gold >= toll and fieldcraft.commits_toll(text)))):
                parley_cost = toll or 0
                cue = "Tell the player to stand down. Do not say the fight is already over or that money has changed hands."
            elif toll and world.player.gold < toll:
                cue = "The player does not have enough gold for the offered toll. Take no money."
            elif toll and not fieldcraft.commits_toll(text):
                cue = "No payment has changed hands. Ask the player to say they will pay if they mean to commit."
            else:
                cue = "Decline the proposed terms. Do not take money or promise to clear bounty, change factions, or end combat."
        elif invitation:
            if invited and invited.actor.ref != teacher.ref:
                cue = f"Let {invited.actor.name} speak after you. Give them their own labeled line in their own voice."
            elif not invited:
                cue = "The invited person cannot be identified or heard. Say so briefly."
        activity_note = " ".join(filter(None, (fieldcraft.relationship_cue(effective), lesson_note, cue)))
        user_turn = build_player_turn(
            text=text,
            loudness=loudness,
            primary=primary,
            bystanders=active_bystanders,
            world=world,
            wary=self.awareness.wary(primary.actor.ref, now),
            delta_block=delta_block,
            anti_repeat=anti_repeat,
            lore_notes=lore_notes,
            remembered=perm_map.get(primary.actor.ref),
            world_event_facts=event_facts,
            book_note=book_note,
            activity_note=activity_note,
            max_sentences=max_sentences,
            combat=combat,
        )
        wire_messages = self.sessions.build_messages(session, user_turn)

        speakers_map = {h.actor.ref: h.actor.name for h in all_panel}
        parser = SpeakerParser(
            speakers_map,
            world.player.name,
            default_speaker=primary.actor.ref,
            max_sentences=max_sentences,
            max_speakers=1 if combat else self.config.scene.max_speakers,
            sentence_chars=self.config.scene.sentence_chars,
            bystanders=[h.actor.ref for h in active_bystanders],
        )
        reply_chunks: list[str] = []
        emitted_actions: list[dict[str, Any]] = []
        scene_id, gen = scene.scene_id, scene.gen
        feature_sent = False

        def handle_events(events: list[Any]) -> None:
            nonlocal feature_sent
            for ev in events:
                if isinstance(ev, Spoken):
                    actor_obj = world.actor(ev.speaker)
                    if grounded_idle.enabled(self.config) and (actor_obj is None or grounded_idle.unsupported(ev.text, grounded_idle.facts(world,[actor_obj]))):
                        self._notice("Rejected an unsupported factual claim in dialogue.")
                        continue
                    scene.emitted_lines += 1
                    actor_obj = actor_obj or primary.actor
                    self._line_seq += 1
                    line_id = self._line_seq
                    if ev.speaker in {b.actor.ref for b in active_bystanders}:
                        self._last_bystander_chime_at = self._clock()
                    reply_chunks.append(f"{ev.name}: {ev.text}")
                    self._pending_lines[line_id] = {
                        "scene": scene_id,
                        "gen": gen,
                        "speaker": ev.speaker,
                        "name": ev.name,
                        "text": ev.text,
                        "player_text": text,
                        "listener": "player",
                        "game_days": world.game_days,
                        "actions": emitted_actions,
                        "console_prefix": "",
                    }
                    if ev.speaker == teacher.ref and not feature_sent:
                        feature_sent = True
                        self._pending_lines[line_id].update(
                            feature_first=True, guide_ref=guide_ref, parley_cost=parley_cost,
                            lesson_done=lesson_note.startswith("The player's answer was"),
                        )
                    self._emit(
                        {
                            "type": "say",
                            "line_id": line_id,
                            "scene": scene_id,
                            "gen": gen,
                            "speaker": ev.speaker,
                            "speaker_name": ev.name,
                            "listener": "player" if primary.awareness == SEES else None,
                            "text": ev.text,
                            "voice_profile": actor_obj.voice_profile,
                        }
                    )
                elif isinstance(ev, ActionRequest) and not (lesson_note or cue):
                    self._process_action_request(ev, world, speakers_map, emitted_actions)

        def on_text(_job: Job, piece: str) -> bool:
            with self._lock:
                if self.active_scene is None or self.active_scene.scene_id != scene_id or self.active_scene.gen != gen:
                    return False
                if snap.lore_generation is None or _lore_check.current_generation() != snap.lore_generation:
                    log.warning("SENTIENT_LORE_DEFERRED: conversation generation no longer attested")
                    return False
                handle_events(_npc_mind_events(self, parser.feed(piece)))
                return not parser.stopped

        def on_end(job: Job, error: str) -> None:
            with self._lock:
                if snap.lore_generation is None or _lore_check.current_generation() != snap.lore_generation:
                    self.sessions.drop(session_key)
                    if self.active_scene is not None and self.active_scene.scene_id == scene_id:
                        self._end_scene("lore-generation-unavailable", emit_cancel=False)
                    return
                if not job.cancelled:
                    handle_events(_npc_mind_events(self, parser.finish()))
                    if reply_chunks:
                        self.sessions.commit_turn(session_key, user_turn, "\n".join(reply_chunks))
                        if self.active_scene and self.active_scene.scene_id == scene_id:
                            self.active_scene.last_activity = self._clock()
                    elif error:
                        self._notice(error)

        job = Job(
            kind=PLAYER,
            system=session.system_prompt,
            user=user_turn,
            messages=wire_messages,
            max_tokens=160 if combat else 260,
            first_token_timeout=self.config.scene.player_first_token_seconds,
            total_timeout=self.config.scene.player_total_seconds,
            on_text=on_text,
            on_end=on_end,
        )
        scene.job = job
        self.worker.submit(job)

    def _process_action_request(
        self,
        ev: ActionRequest,
        world: World,
        speakers_map: dict[str, str],
        emitted_actions: list[dict[str, Any]],
    ) -> None:
        # The provider cannot choose a different live object or act after
        # the captured scene has become stale.
        latest = self.world
        actor = latest.actor(ev.speaker) if latest is not None else None
        if (ev.speaker not in speakers_map or latest is None or actor is None
                or latest.cell.space != world.cell.space or not latest.present(actor)):
            log.warning("SENTIENT_REJECT_ACTION: invalid/stale speaker %s for %s", ev.speaker, ev.action_type)
            return
        speaker_name = speakers_map[ev.speaker]
        if ev.action_type in {"AddItem", "RemoveItem"}:
            # Legacy Action JSON may otherwise bypass the explicit Y/N gate.
            log.warning("SENTIENT_REJECT_ACTION: direct item mutation from %s", ev.speaker)
            return
        self._mark_bio_dirty(ev.speaker)
        emitted_actions.append({"action_type": ev.action_type, "args": ev.args, "summary": ev.summary})

        # Item transfer offers always go through explicit player consent [Y]/[N].
        if ev.action_type == "GiveItemOffer":
            self._pending_offer = PendingOffer(
                kind="give",
                speaker_ref=ev.speaker,
                speaker_name=speaker_name,
                item=str(ev.args.get("item", "")),
                count=int(ev.args.get("count", 1)),
                expires_at=self._clock() + 30.0,
            )
            self._notice(
                f"{speaker_name} offers {self._pending_offer.count}x {self._pending_offer.item}. "
                f"Press [{self.config.hotkeys.accept}] to accept or [{self.config.hotkeys.decline}] to decline."
            )
            return
        if ev.action_type == "RequestItemOffer":
            self._pending_offer = PendingOffer(
                kind="request",
                speaker_ref=ev.speaker,
                speaker_name=speaker_name,
                item=str(ev.args.get("item", "")),
                count=int(ev.args.get("count", 1)),
                expires_at=self._clock() + 30.0,
            )
            self._notice(
                f"{speaker_name} asks for {self._pending_offer.count}x {self._pending_offer.item}. "
                f"Press [{self.config.hotkeys.accept}] to give or [{self.config.hotkeys.decline}] to refuse."
            )
            return

        # Organic quests are tracked directly in SQLite (safe even if C++ gameplay actions are off).
        if ev.action_type == "OrganicQuest":
            self.memory.add_custom_quest(
                str(ev.args.get("title", "Local Task")),
                str(ev.args.get("objective", "")),
                giver_ref=ev.speaker,
                giver_name=speaker_name,
                game_days=world.game_days,
            )
            self.memory.add_chronicle(
                "quest",
                f"{speaker_name} asked {world.player.name} to handle '{ev.args.get('title', '')}'.",
                location=world.cell.name,
                actors=[speaker_name, world.player.name],
                game_days=world.game_days,
            )
            self._notice(f"New task from {speaker_name}: {ev.args.get('title', '')}")
            return
        if ev.action_type == "CompleteQuest":
            title = str(ev.args.get("title", "")).strip()
            eligible = [q for q in self.memory.list_custom_quests(status="active")
                        if str(q.get("title", "")).casefold() == title.casefold()
                        and str(q.get("giver_ref", "")).casefold() == ev.speaker.casefold()
                        and q.get("timeline_id") == self.memory.active_timeline_id]
            if len(eligible) != 1:
                log.warning("SENTIENT_REJECT_ACTION: unverified task giver/timeline for %s", title)
                return
            if self.memory.update_custom_quest(eligible[0]["id"], status="completed"):
                self.memory.set_legend(
                    f"quest:{str(ev.args.get('title', '')).lower()[:40]}",
                    f"Completed '{ev.args.get('title', '')}' for {speaker_name}.",
                    game_days=world.game_days,
                )
                self._notice(f"Completed task: {ev.args.get('title', '')}")
            return

        if ev.action_type == "ModDisposition":
            self.memory.adjust_relationship(ev.speaker, int(ev.args.get("delta", 0)), note=ev.summary)

        if not self.config.actions_enabled:
            return
        resolved_args = dict(ev.args)
        if ev.action_type == "AddSpell" and resolved_args.get("spell"):
            mapped = self.action_lookup.resolve_spell(str(resolved_args["spell"]))
            if not mapped:
                return
            resolved_args["spell"] = mapped
        elif ev.action_type == "SetFactionRank" and resolved_args.get("faction"):
            mapped = self.action_lookup.resolve_faction(str(resolved_args["faction"]))
            if not mapped:
                return
            resolved_args["faction"] = mapped
        action_type, args, summary = validate_action(
            {"action_type": ev.action_type, "args": resolved_args, "summary": ev.summary}
        )
        if action_type == "None":
            return
        console.feed(f"Action ({speaker_name}): {action_type} {args}", "action")
        self._emit(
            {
                "type": "action",
                "speaker": ev.speaker,
                "action_type": action_type,
                "args": args,
                "summary": summary,
            }
        )

    def _on_said(self, raw: dict[str, Any]) -> None:
        line_id = int(raw.get("line_id") or 0)
        started = bool(raw.get("started", True))
        meta = self._pending_lines.get(line_id)
        if meta is None:
            return
        if meta.get("auto_batch"):
            scene = self.active_scene
            if (scene is None or scene.kind != "auto" or scene.scene_id != meta["scene"]
                    or raw.get("scene") != meta["scene"] or raw.get("gen") != meta["gen"]):
                return  # stale/wrong native acknowledgement cannot consume or commit a line
            prior = min((i for i,m in self._pending_lines.items() if m.get("scene")==scene.scene_id), default=line_id)
            if prior != line_id:
                return  # native batch acknowledgements must retain exact order
            if raw.get("started") is not True or raw.get("reports_finish") is not True:
                self._finish_scene("auto-native-rejected")
                return
            if raw.get("reports_finish"):
                scene.playing_line = line_id
        self._pending_lines.pop(line_id, None)
        if not started:
            scene_id = meta["scene"]
            if self.active_scene is not None and self.active_scene.scene_id == scene_id:
                if any(m.get("scene") == scene_id for m in self._pending_lines.values()):
                    self.active_scene.last_activity = self._clock()
            return
        if meta.get("is_player"):
            loud = str(meta.get("loudness") or "").strip()
            label = f"{meta['name']} ({loud})" if loud else meta["name"]
            console.feed(f'{label}: "{meta["text"]}"', "player")
            if meta.get("auto_batch") and self.active_scene is not None and self.world is not None:
                for ref in self.active_scene.participants:
                    a = self.world.actor(ref)
                    if a and self.world.present(a) and not a.dead and player_hears_npc(self.world,a,self.config.scene)==WORDS:
                        self.memory.append(ref, kind="heard", speaker=meta["name"], speaker_ref=meta["speaker"],
                                           text=meta["text"], scene=meta["scene"],game_days=meta["game_days"])
            scene_id = meta["scene"]
            if self.active_scene is not None and self.active_scene.scene_id == scene_id:
                self.active_scene.last_activity = self._clock()
                self.active_scene.playback_until = max(
                    self.active_scene.playback_until,
                    self._clock() + max(0.0, float(raw.get("seconds") or 0.0)) + 0.5,
                )
            return
        if self.active_scene and self.active_scene.scene_id == meta["scene"]:
            self.active_scene.delivered_lines += 1
            if self.active_scene.kind == "bark" and self.active_scene.regular_bark:
                self._group_talks_since_bark = 0
        if (self.active_scene and self.active_scene.kind == "radiant"
                and self.active_scene.scene_id == meta["scene"] and raw.get("reports_finish")):
            self.active_scene.playing_line = line_id
        if meta.get("world_turn"):
            plan, said, turn = meta["world_turn"]
            if turn >= len(said):
                said.extend([None] * (turn - len(said)))
                said.append({"speaker": meta["name"], "text": meta["text"]})
                _world_call("world consequences", plan.delivered, list(said))
        prefix = str(meta.get("console_prefix", ""))
        console.feed(f"{prefix}{meta['name']}: {meta['text']}", "npc")
        speaker_ref = meta["speaker"]
        speaker_name = meta["name"]
        current = self.active_scene
        if current is not None and current.kind == "player" and current.scene_id == meta["scene"]:
            self._last_speaker_ref = speaker_ref
            self._last_speaker_at = self._clock()
        if (meta.get("feature_first") and current is not None and current.scene_id == meta["scene"]
                and current.gen == meta["gen"] and self.world is not None):
            if meta.get("guide_ref"):
                self._release_all_staging()
                self._emit({"type": "stage", "action": "gather", "speaker": speaker_ref, "target": meta["guide_ref"]})
            if meta.get("parley_cost") is not None:
                self._emit({"type": "action", "speaker": speaker_ref, "action_type": "Parley",
                            "args": {"count": meta["parley_cost"]}})
            if meta.get("lesson_done"):
                mind = _npc_mind.mind()
                if mind:
                    _npc_mind.safe(mind.journal_note, "Lesson", speaker_name, self.world.cell.name,
                                   f"Practiced a local trade with {speaker_name}.")
        text = meta["text"]
        scene_id = meta["scene"]
        game_days = float(meta.get("game_days", 0.0))

        self.memory.append(
            speaker_ref,
            kind="said",
            speaker=speaker_name,
            speaker_ref=speaker_ref,
            text=text,
            scene=scene_id,
            game_days=game_days,
        )
        self._mark_bio_dirty(speaker_ref)

        # Propagate line to nearby NPCs who could hear it.
        if self.world is not None:
            speaker_actor = self.world.actor(speaker_ref)
            if speaker_actor is not None:
                for listener, hband in npc_line_hearers(self.world, speaker_actor, self.config.scene):
                    in_scene = self.active_scene is not None and listener.ref in self.active_scene.participants
                    self.memory.append(
                        listener.ref,
                        kind="heard" if in_scene and hband == WORDS else "overheard",
                        speaker=speaker_name,
                        speaker_ref=speaker_ref,
                        text=text if hband == WORDS else None,
                        scene=scene_id,
                        game_days=game_days,
                    )
                    self._mark_bio_dirty(listener.ref)

        # Deterministic 0-token permanent memory extraction.
        if meta.get("listener") == "player":
            extracted = self.director.extract_instant_memories(
                speaker_name=speaker_name,
                listener_name=self.identity.name,
                player_text=str(meta.get("player_text", "")),
                npc_text=text,
                actions=meta.get("actions") or [],
            )
            for summary, importance in extracted:
                mind = _npc_mind.mind()
                if mind and self.world:
                    _npc_mind.safe(mind.journal_note, "Conversation", speaker_name, self.world.cell.name, summary)
                self.memory.add_permanent_memory(
                    speaker_ref,
                    summary,
                    importance=importance,
                    game_days=game_days,
                )

        if self.active_scene is not None and self.active_scene.scene_id == scene_id:
            self.active_scene.last_activity = self._clock()
            if self.active_scene.kind == "radiant" and raw.get("reports_finish"):
                return
            self.active_scene.playback_until = max(
                self.active_scene.playback_until,
                self._clock() + max(0.0, float(raw.get("seconds") or 0.0)) + 0.5,
            )

    # --- Utility Hotkeys (K, L, O, Y, N) --------------------------------------

    def _on_hotkey(self, raw: dict[str, Any]) -> None:
        key = str(raw.get("key") or raw.get("action") or "").strip().lower()
        if key in {"talk", "k"}:
            self._trigger_talk(raw)
        elif key in {"accept", "y"}:
            self._resolve_offer(accept=True)
        elif key in {"decline", "n"}:
            self._resolve_offer(accept=False)
        elif key in {"listen", "l"}:
            self._toggle_listen_in()
        elif key in {"describe", "o"}:  # the O slot keeps its wire name; it now speaks to NPCs
            self._trigger_speak_to_npcs()

    def _pick_talk_target(self, world: World, explicit_ref: str = "") -> Actor | None:
        """Pick the NPC under crosshair, or the nearest living NPC in front of the player."""
        candidates = [a for a in world.actors if world.present(a) and not a.dead]
        if not candidates:
            return None
        by_ref = {a.ref: a for a in candidates}
        for ref in (explicit_ref.upper().zfill(8) if explicit_ref else "", world.player.crosshair):
            if ref and ref in by_ref:
                actor = by_ref[ref]
                if distance(actor.pos, world.player.pos) <= 550.0:
                    return actor
        # Prefer living humanoid NPCs in front of the player within 480 units.
        humans = [a for a in candidates if not a.creature]
        pool = humans or candidates
        in_cone = [
            (facing_offset(world.player, a.pos), distance(a.pos, world.player.pos), a)
            for a in pool
            if distance(a.pos, world.player.pos) <= 480.0 and facing_offset(world.player, a.pos) <= 45.0
        ]
        if in_cone:
            in_cone.sort(key=lambda item: (item[0] * 3.0 + item[1]))
            return in_cone[0][2]
        nearest = min(pool, key=lambda a: distance(a.pos, world.player.pos))
        return nearest if distance(nearest.pos, world.player.pos) <= 260.0 else None

    def _trigger_talk(self, raw: dict[str, Any]) -> None:
        if self.world is None or self._menu_open:
            return
        if self.backend_problem:
            self._notice(self.backend_problem)
            return
        now = self._clock()
        world = self.world
        explicit_ref = str(raw.get("target") or "").strip()
        target = self._pick_talk_target(world, explicit_ref)

        # Toggle off if already talking to the same NPC (or pressing K with no new target).
        if self.active_scene is not None and self.active_scene.kind == "player":
            current_ref = self.active_scene.participants[0] if self.active_scene.participants else ""
            if target is None or target.ref == current_ref:
                self._end_scene("talk-toggle")
                self._notice("Conversation ended.")
                console.feed("Conversation ended ([K]).", "quiet")
                return
            self._end_scene("switch-target")
        elif self.active_scene is not None:
            self._end_scene("player-talk")

        if target is None:
            self._notice("Look at a nearby character and press [K] to start talking.")
            console.feed("[K] No nearby character in range to talk to.", "quiet")
            return

        # Start a focused player conversation with target + enable mic automatically.
        self._last_player_at = now
        self._scene_seq += 1
        scene = ActiveScene(
            scene_id=self._scene_seq,
            kind="player",
            gen=1,
            participants=[target.ref],
            cell_space=world.cell.space,
            last_activity=now,
        )
        self.active_scene = scene
        self._last_speaker_ref = target.ref
        self._last_speaker_at = now

        if not target.in_combat:
            self._stage_actors([target.ref], "player")
        self._set_chatter_suppressed(True)
        self._emit({"type": "mic_set", "enabled": True})
        console.feed(f"[K] Talking to {target.name} ({target.race or 'NPC'}) â€” mic enabled.", "quiet")

        primary = Hearer(
            actor=target,
            distance=distance(target.pos, world.player.pos),
            band=WORDS,
            awareness=SEES,
        )
        wk = self.world_knowledge.load()
        own_world = wk.enabled and wk.mode == "replace"
        canon_map = {target.ref: self.canon.lookup(base_id=target.base, name=target.name)}
        self._mark_bio_dirty(target.ref)
        bio_map = {target.ref: self._bio_text_for(target, own_world=own_world)}
        rel_map = {target.ref: int(self.memory.get_relationship(target.ref).get("disposition_delta", 0))}
        recent_map = {target.ref: self.memory.recent(target.ref, min(6, self.config.max_history))}
        perm_map = {target.ref: self.memory.get_permanent_memories(target.ref, limit=6)[:2] + self.memory.recall(
            target.ref, names=[target.name], exclude=[r.get("text") for r in recent_map[target.ref]])}

        location_desc, world_facts, event_facts, lore_notes, _book_note, dm_note = self._prepare_scene_lore(
            primary=primary,
            world=world,
            talk_text=target.name,
            canon_map=canon_map,
            own_world=own_world,
            world_knowledge=wk,
            recent_memories=recent_map.get(target.ref),
        )
        base_prefix = load_system_prefix(self.config.prompt_path, wk)
        system_candidate = build_player_system(
            base_prefix=base_prefix,
            actions_enabled=self.config.actions_enabled,
            primary=primary,
            secondary=[],
            world=world,
            canon_map=canon_map,
            bio_map=bio_map,
            rel_map=rel_map,
            perm_map=perm_map,
            recent_map=recent_map,
            active_quests=self.memory.list_custom_quests(status="active"),
            chronicle=self.memory.recent_chronicle(limit=3),
            legend=self.memory.get_legend(limit=3),
            setting_profile=self.setting_profile,
            location_desc=location_desc,
            world_facts=world_facts,
            world_event_facts=event_facts,
            dm_note=dm_note,
        )
        if grounded_idle.enabled(self.config):
            system_candidate += "\n" + grounded_idle.RULES + "\n" + grounded_idle.facts(world,[target])
        session_key = f"scene:{scene.scene_id}:{target.ref}"
        snap = TurnSnapshot(
            cell_name=world.cell.name,
            disposition=target.disposition + rel_map[target.ref],
            awareness=SEES,
            speaker_scope=((target.ref, SEES),),
            lore_generation=_lore_check.current_generation(),
            weather=world.weather,
            weapon_out=world.player.weapon_out,
            in_combat=target.in_combat,
            bounty=world.player.bounty,
        )
        session, _first, delta_block = self.sessions.open_or_continue(session_key, system_candidate, snap)
        greet_prompt = f"{world.player.name} steps up to talk to you. Give a brief, natural in-character greeting (1-2 sentences)."
        if grounded_idle.enabled(self.config):
            greet_prompt += " Welcome the person in your own voice and ask what brings them here. Begin with a greeting or useful question, not a report of what you just did or who was here before. Use only the observed role, place, and authored affordances."
        user_turn = build_player_turn(
            text=greet_prompt,
            loudness="normal",
            primary=primary,
            bystanders=[],
            world=world,
            wary=False,
            delta_block=delta_block,
            anti_repeat=self.sessions.anti_repetition_hint(session_key),
            lore_notes=lore_notes,
            remembered=perm_map.get(target.ref),
            world_event_facts=event_facts,
            max_sentences=2,
            combat=target.in_combat,
        )
        wire_messages = self.sessions.build_messages(session, user_turn)
        speakers_map = {target.ref: target.name}
        parser = SpeakerParser(
            speakers_map,
            world.player.name,
            default_speaker=target.ref,
            max_sentences=2,
            max_speakers=1,
            sentence_chars=self.config.scene.sentence_chars,
        )
        reply_chunks: list[str] = []
        emitted_actions: list[dict[str, Any]] = []
        scene_id, gen = scene.scene_id, scene.gen

        def handle_events(events: list[Any]) -> None:
            for ev in events:
                if isinstance(ev, Spoken):
                    if grounded_idle.enabled(self.config) and grounded_idle.unsupported(ev.text, grounded_idle.facts(world,[target])):
                        self._notice("Rejected an unsupported factual claim in dialogue.")
                        continue
                    scene.emitted_lines += 1
                    self._line_seq += 1
                    line_id = self._line_seq
                    reply_chunks.append(f"{ev.name}: {ev.text}")
                    self._pending_lines[line_id] = {
                        "scene": scene_id,
                        "gen": gen,
                        "speaker": ev.speaker,
                        "name": ev.name,
                        "text": ev.text,
                        "player_text": "",
                        "listener": "player",
                        "game_days": world.game_days,
                        "actions": emitted_actions,
                        "console_prefix": "",
                    }
                    self._emit(
                        {
                            "type": "say",
                            "line_id": line_id,
                            "scene": scene_id,
                            "gen": gen,
                            "speaker": ev.speaker,
                            "speaker_name": ev.name,
                            "listener": "player",
                            "text": ev.text,
                            "voice_profile": target.voice_profile,
                        }
                    )
                elif isinstance(ev, ActionRequest):
                    self._process_action_request(ev, world, speakers_map, emitted_actions)

        def on_text(_job: Job, piece: str) -> bool:
            with self._lock:
                if self.active_scene is None or self.active_scene.scene_id != scene_id or self.active_scene.gen != gen:
                    return False
                if snap.lore_generation is None or _lore_check.current_generation() != snap.lore_generation:
                    log.warning("SENTIENT_LORE_DEFERRED: conversation generation no longer attested")
                    return False
                handle_events(_npc_mind_events(self, parser.feed(piece)))
                return not parser.stopped

        def on_end(job: Job, error: str) -> None:
            with self._lock:
                if snap.lore_generation is None or _lore_check.current_generation() != snap.lore_generation:
                    self.sessions.drop(session_key)
                    if self.active_scene is not None and self.active_scene.scene_id == scene_id:
                        self._end_scene("lore-generation-unavailable", emit_cancel=False)
                    return
                if not job.cancelled:
                    handle_events(_npc_mind_events(self, parser.finish()))
                    if reply_chunks:
                        self.sessions.commit_turn(session_key, user_turn, "\n".join(reply_chunks))
                        if self.active_scene and self.active_scene.scene_id == scene_id:
                            self.active_scene.last_activity = self._clock()
                    elif error:
                        console.feed(error, "error")
                        self._notice(error)

        job = Job(
            kind=PLAYER,
            system=session.system_prompt,
            user=user_turn,
            messages=wire_messages,
            max_tokens=120,
            first_token_timeout=self.config.scene.player_first_token_seconds,
            total_timeout=self.config.scene.player_total_seconds,
            on_text=on_text,
            on_end=on_end,
        )
        scene.job = job
        self.worker.submit(job)

    def _resolve_offer(self, *, accept: bool) -> None:
        offer = self._pending_offer
        if offer is None:
            return
        self._pending_offer = None
        if not accept:
            self._notice(f"Declined {offer.speaker_name}'s offer.")
            self.memory.add_permanent_memory(
                offer.speaker_ref,
                f"{self.identity.name} declined an exchange of {offer.count}x {offer.item}.",
                importance=4,
                game_days=self.world.game_days if self.world else 0.0,
            )
            return
        if not self.config.actions_enabled:
            self._notice("Accepted in spirit (enable [Actions] Enabled=1 in OblivionAIChat.ini for inventory transfers).")
            return
        current_actor = self.world.actor(offer.speaker_ref) if self.world else None
        if (current_actor is None or not self.world.present(current_actor)
                or self._clock() > offer.expires_at):
            self._notice("Exchange cancelled: the speaker is no longer available.")
            return
        resolved_form = self.action_lookup.resolve_item(offer.item)
        if not resolved_form:
            self._notice(f"Could not find Oblivion item '{offer.item}' in ESM records.")
            return
        action_type = "AddItem" if offer.kind == "give" else "RemoveItem"
        self._emit(
            {
                "type": "action",
                "speaker": offer.speaker_ref,
                "action_type": action_type,
                "args": {"form_id": resolved_form, "count": offer.count},
                "summary": f"Requested exchange of {offer.count}x {offer.item}",
            }
        )
        # The current native wire has no action-result receipt. A submitted
        # mutation is not proof that either actor's inventory changed.
        self._notice(f"Exchange requested: {offer.count}x {offer.item}. Engine result unverified.")

    def _toggle_listen_in(self) -> None:
        if self.world is None or self._menu_open:
            return
        now = self._clock()
        self._listen_in = not self._listen_in
        if not self._listen_in:
            if self.active_scene is not None and self.active_scene.kind == "radiant":
                self._end_scene("listen-in-off")
            self._notice("Listen In: OFF")
            console.feed("Listen In disabled ([L]); NPC-to-NPC scenes will pause.", "quiet")
            return

        self._notice("Listen In: ON")
        console.feed("Listen In enabled ([L]); looking for a nearby NPC conversation.", "quiet")
        if not self._start_radiant(self.world, now, force=True):
            diagnosis = self.scheduler.rejection_summary()
            if diagnosis:
                console.feed(
                    f"No nearby locals are ready to talk yet; Listen In remains ON. Blocked: {diagnosis}",
                    "quiet",
                )
            else:
                console.feed("No nearby locals are ready to talk yet; Listen In remains ON.", "quiet")

    def _trigger_describe_scene(self) -> None:
        if self.world is None or self._menu_open:
            return
        if self.backend_problem:
            self._notice(self.backend_problem)
            return
        world = self.world
        nearby = sorted(
            [a for a in world.actors if world.present(a)],
            key=lambda a: distance(a.pos, world.player.pos),
        )
        wk = self.world_knowledge.load()
        system, user = build_describe_scene_prompt(
            base_prefix=load_system_prefix(self.config.prompt_path, wk),
            world=world,
            nearby=nearby,
        )
        buf: list[str] = []

        def on_text(_job: Job, piece: str) -> bool:
            buf.append(piece)
            return len("".join(buf)) < 420

        def on_end(job: Job, error: str) -> None:
            if job.cancelled:
                return
            summary = " ".join("".join(buf).split()).strip()
            if summary:
                self._notice(summary[:320])
            elif error:
                self._notice(error)

        self.worker.submit(
            Job(
                kind=PLAYER,
                system=system,
                user=user,
                max_tokens=110,
                first_token_timeout=self.config.scene.player_first_token_seconds,
                total_timeout=self.config.scene.player_total_seconds,
                on_text=on_text,
                on_end=on_end,
            )
        )

    def _speak_listener(self, world: World, now: float) -> Actor | None:
        """Pick the crosshair target, current partner or an NPC in the player's field of view.

        Only people who can hear the words; creatures are never picked, and nobody in earshot gives None.
        """
        hearers = [h for h in player_hearers(world, "normal", self.config.scene, self.awareness, now)
                   if h.band == WORDS and not h.actor.creature and not h.actor.dead]
        active_partner = (
            self.active_scene.participants[0]
            if (self.active_scene is not None and self.active_scene.kind == "player" and self.active_scene.participants)
            else ""
        )
        addressing = resolve_addressees("", hearers, world.player, active_partner, self.config.scene)
        return addressing.addressed[0].actor if addressing is not None and addressing.addressed else None

    def _auto_cloud_provider(self) -> bool:
        from urllib.parse import urlsplit
        return self.config.backend == "gemini" or (
            self.config.backend in {"openai", "openai_compat"}
            and urlsplit(self.config.openai_base_url).hostname == "openrouter.ai"
            and self.config.model.endswith(":free"))

    def _auto_cast_current(self, world: World, scene: ActiveScene) -> bool:
        return (world.cell.space == scene.cell_space and not world.player.in_combat
                and all((a := world.actor(ref)) is not None and world.present(a) and not a.dead
                        and not a.sleeping and not a.in_combat and not a.creature
                        and player_hears_npc(world, a, self.config.scene) == WORDS
                        for ref in scene.participants))

    def _trigger_auto_talk_batch(self) -> None:
        """One cloud generation, six validated lines, existing exact native say/said receipts."""
        from .auto_talk_batch import Actor as BatchActor, BatchError, AUTO_JSON_SCHEMA, build_prompt, parse_batch, parse_structured_batch
        world = self.world
        if world is None or world.player.in_combat:
            return
        candidates = sorted((a for a in world.actors if world.present(a) and not a.dead and not a.sleeping
                             and not a.in_combat and not a.creature and player_hears_npc(world,a,self.config.scene)==WORDS),
                            key=lambda a:(distance(a.pos,world.player.pos),a.ref))
        unique = {a.ref: a for a in reversed(candidates)}
        chosen = list(reversed(list(unique.values())))[:2]
        if len(chosen)!=2:
            self._notice("Auto Talk needs two living NPCs in earshot.")
            return
        lore_generation = _lore_check.current_generation()
        if lore_generation is None:
            self._notice("Auto Talk requires a current game-data index.")
            return
        if self.active_scene is not None:
            self._finish_scene("new-auto-talk")
        self._scene_seq += 1
        scene=ActiveScene(self._scene_seq,"auto",1,[a.ref for a in chosen],world.cell.space,last_activity=self._clock())
        self.active_scene=scene
        self._last_player_at=self._clock()
        cast=[BatchActor(world.player.name,"player",world.player.class_name)]
        recent=[]
        for a in chosen:
            evidence=tuple(x for x in (f"Race: {a.race}" if a.race else "", f"Class: {a.class_name}" if a.class_name else "",
                                     "Factions: "+", ".join(a.factions[:4]) if a.factions else "") if x)
            services=grounded_idle.authored_service_evidence(a)
            cast.append(BatchActor(a.name,a.ref,a.class_name,evidence+((" ".join(services),) if services else ())))
            for item in self.memory.recent(a.ref,6):
                if isinstance(item,dict) and item.get("text"):recent.append(str(item["text"]))
        structured = self.config.model == "nvidia/nemotron-3.5-super-vl:free"
        recent=grounded_idle.recent_unique(recent)
        system,user=build_prompt("The Elder Scrolls IV: Oblivion",world.cell.name,cast,recent=recent,structured=structured,
             direction=grounded_idle.auto_direction(world,chosen))
        if structured:
            user += grounded_idle.auto_prompt_addendum(world,chosen)
        world_identity=(world.world_id,world.timeline_id)
        def submit(retry: int=0, reason: str=""):
            chunks=[]
            def on_text(job,piece):
                chunks.append(piece)
                return sum(map(len,chunks))<=4000
            def on_end(job,error):
                with self._lock:
                    current=self.world
                    if job.cancelled or self.active_scene is not scene:return
                    if (current is None or (current.world_id,current.timeline_id)!=world_identity
                        or not self._auto_cast_current(current,scene) or _lore_check.current_generation()!=lore_generation):
                        self._finish_scene("auto-grounding-changed");return
                    if error:
                        self._notice(str(error));self._finish_scene("auto-provider-error");return
                    try:
                        rows=(parse_structured_batch if structured else parse_batch)("".join(chunks),cast,recent=recent)
                        for row in rows:
                            if structured:
                                owner=current.actor(row["speaker_id"]) if not row["is_player"] else None
                                if grounded_idle.unsupported(row["text"],grounded_idle.facts(current,[owner] if owner else [])):
                                    raise BatchError("unsupported factual claim")
                            if not row["is_player"]:
                                events=_npc_mind_clean(current,[Spoken(row["speaker_id"],row["speaker"],row["text"])])
                                if len(events)!=1 or events[0].text!=row["text"]:
                                    raise BatchError("a line failed exact game-data validation")
                    except BatchError as exc:
                        if retry==0:submit(1,str(exc));return
                        self._notice("Auto Talk rejected: "+str(exc));self._finish_scene("auto-invalid-batch");return
                    # Publish no partial stream. Native receipts, not generated words, commit memory.
                    self._set_chatter_suppressed(True)
                    self._stage_actors(scene.participants,"player")
                    for row in rows:
                        actor=current.player if row["is_player"] else current.actor(row["speaker_id"])
                        self._line_seq+=1;line_id=self._line_seq
                        ref=actor.ref;listener=scene.participants[0] if row["is_player"] else "player"
                        self._pending_lines[line_id]={"scene":scene.scene_id,"gen":scene.gen,"speaker":ref,
                            "name":row["speaker"],"text":row["text"],"listener":listener,"game_days":current.game_days,
                            "is_player":row["is_player"],"auto_batch":True,"console_prefix":"[Auto] ","loudness":"normal"}
                        self._emit({"type":"say","line_id":line_id,"scene":scene.scene_id,"gen":scene.gen,
                            "speaker":ref,"speaker_name":row["speaker"],"listener":listener,"text":row["text"],
                            "voice_profile":actor.voice_profile})
                    scene.emitted_lines=6;scene.generation_finished=True
            job=Job(kind=PLAYER,system=system,user=user+("\nPrevious batch rejected: "+reason+". Return all six fresh lines." if retry else ""),
                    max_tokens=650,first_token_timeout=self.config.scene.player_first_token_seconds,
                    total_timeout=self.config.scene.player_total_seconds,on_text=on_text,on_end=on_end,
                    extra={"response_schema":AUTO_JSON_SCHEMA} if structured else {})
            scene.job=job
            if not self.worker.submit(job):self._finish_scene("auto-worker-busy")
        submit()

    def _trigger_speak_to_npcs(self) -> None:
        """O (Speak to NPCs): the player's character says one line TO a nearby person, who answers it.

        The line goes through the same path as a spoken mic line (_on_heard), pinned to that person, so memory,
        bystanders, voice and actions work exactly as when the player talks. With nobody in earshot it is a line
        said aloud.
        """
        if self.world is None or self._menu_open:
            return
        if self.backend_problem:
            self._notice(self.backend_problem)
            return
        if self._speak_pending or (self.active_scene is not None and self.active_scene.kind == "auto"):
            return
        if self._auto_talk_6 and self._auto_cloud_provider():
            self._trigger_auto_talk_batch()
            return
        world = self.world
        now = self._clock()
        self._last_player_at = now
        listener = self._speak_listener(world, now)
        gap = distance(listener.pos, world.player.pos) if listener is not None else 0.0
        history = self.memory.recent(listener.ref, 6) if listener is not None else []
        system, user = build_speak_to_npcs_prompt(world=world, listener=listener, gap=gap, history=history)
        name = world.player.name
        console.feed(f"[O] {name} speaks to {listener.name}." if listener is not None
                     else f"[O] {name} speaks aloud; nobody is in earshot.", "quiet")
        self._emit({"type": "hud", "text": f"{name} is thinking..."})
        buf: list[str] = []

        def on_text(_job: Job, piece: str) -> bool:
            buf.append(piece)
            return len("".join(buf)) < 400

        def on_end(job: Job, error: str) -> None:
            with self._lock:
                self._speak_pending = False
                if job.cancelled:
                    return
                line = _speak_line("".join(buf), name)
                if not line:
                    if error:
                        self._notice(error)
                    return

                def emit_solo_player_line() -> None:
                    if self.active_scene is not None and self.active_scene.kind in {"radiant", "bark"}:
                        self._finish_scene("player-spoke")
                    cur_world = self.world or world
                    self._line_seq += 1
                    line_id = self._line_seq
                    scene_id = self.active_scene.scene_id if self.active_scene is not None else 0
                    gen = self.active_scene.gen if self.active_scene is not None else 1
                    self._pending_lines[line_id] = {
                        "scene": scene_id,
                        "gen": gen,
                        "speaker": cur_world.player.ref,
                        "name": cur_world.player.name,
                        "text": line,
                        "listener": "",
                        "game_days": cur_world.game_days,
                        "is_player": True,
                        "loudness": "",
                    }
                    self._emit(
                        {
                            "type": "say",
                            "line_id": line_id,
                            "scene": scene_id,
                            "gen": gen,
                            "speaker": cur_world.player.ref,
                            "speaker_name": cur_world.player.name,
                            "listener": "",
                            "text": line,
                            "voice_profile": cur_world.player.voice_profile,
                        }
                    )

                if listener is None or self.world is None or self.world.cell.space != world.cell.space:
                    emit_solo_player_line()
                    return
                current = self.world.actor(listener.ref)
                if current is None or current.dead or current.sleeping or not self.world.present(current) or (
                    player_hears_npc(self.world, current, self.config.scene) != WORDS
                ):
                    emit_solo_player_line()
                    self._notice(f"{listener.name} is out of earshot.")
                    return
                self._on_heard({"text": line, "loudness": "normal", "addressee": listener.ref, "speak_player": True})

        self._speak_pending = True
        self.worker.submit(
            Job(
                kind=PLAYER,
                system=system,
                user=user,
                max_tokens=90,
                first_token_timeout=self.config.scene.player_first_token_seconds,
                total_timeout=self.config.scene.player_total_seconds,
                on_text=on_text,
                on_end=on_end,
            )
        )

    # --- Idle Radiant Talks, Ambient Barks & Background Bio Pre-Gen -----------

    def _maybe_schedule_idle_work(self, world: World, now: float) -> None:
        if self._menu_open or self._capturing or self.worker.busy or self.backend_problem:
            return
        if self.active_scene is not None:
            return
        if (now - self._last_player_at) < self.config.scene.player_quiet_seconds:
            return

        radiant_due = self.config.scene.radiant and self._listen_in and self.scheduler.due(now)
        bark_due = self.config.scene.ambient_barks and self.scheduler.bark_due(now)
        if radiant_due or bark_due:
            busy = set(self.active_scene.participants) if self.active_scene else set()
            group = self._pick_radiant_group(world, busy, now) if radiant_due else []
            bark_actor = self.scheduler.pick_bark(world, busy, now) if bark_due else None
            if bark_actor is not None and player_hears_npc(world, bark_actor, self.config.scene) is None:
                log.info("Bark held: player cannot hear %s", bark_actor.name)
                bark_actor = None
            # Group preference must not starve a solo NPC. Once six native-delivered groups have completed,
            # make room for an eligible due bark, then restart the preference counter.
            if group and (bark_actor is None or self._group_talks_since_bark < 6 or not bark_due):
                if self._start_radiant(world, now, force=False, group=group):
                    if bark_due:
                        self.scheduler.reschedule_bark(now)
                    return
            elif bark_actor is not None and self._start_ambient_bark(world, now, forced_actor=bark_actor):
                if radiant_due:
                    self.scheduler.reschedule(now)
                return

            if radiant_due:
                self.scheduler.reschedule(now)
            if bark_due:
                self.scheduler.reschedule_bark(now)

        # Gaze-triggered greeting: idle NPC standing close and looked at for >= 2.0s (once per 10 min).
        if self.config.scene.ambient_barks and self._maybe_start_gaze_greeting(world, now):
            return

        # Evolve one nearby character bible at a time.  This is deliberately
        # slower than dialogue generation: quality and continuity matter more
        # than filling a database with shallow one-shot bios.
        if (now - self._last_bio_attempt_at) >= 30.0:
            self._maybe_start_bio_evolution(world, now)

    def _maybe_start_gaze_greeting(self, world: World, now: float) -> bool:
        seen_now: set[str] = set()
        for actor in world.actors:
            if (
                actor.creature
                or not world.present(actor)
                or actor.sleeping
                or actor.talking
                or now < self._greeted_until.get(actor.ref, 0.0)
            ):
                continue
            if (
                self.awareness.sees(actor, world.player)
                and distance(actor.pos, world.player.pos) <= 220.0
                and facing_offset(world.player, actor.pos) <= 20.0
            ):
                seen_now.add(actor.ref)
                since = self._gaze_since.setdefault(actor.ref, now)
                if now - since >= 2.0:
                    self._greeted_until[actor.ref] = now + 600.0
                    self._gaze_since.pop(actor.ref, None)
                    return self._start_ambient_bark(
                        world,
                        now,
                        forced_actor=actor,
                        forced_cue=f"{world.player.name} stepped right up and is looking at you expectantly; give a natural in-character greeting.",
                    )
        for stale in list(self._gaze_since):
            if stale not in seen_now:
                self._gaze_since.pop(stale, None)
        return False

    def _pick_radiant_group(self, world: World, busy: set[str], now: float, *, force: bool = False) -> list[Actor]:
        """The DM decides how many NPCs to bring together; the scheduler finds them."""
        size = self.director.pick_radiant_cast_size(
            world,
            self.memory.recent_chronicle(limit=3),
            self.get_dm_config(),
            max_actors=self.config.scene.radiant_max_actors,
        )
        return self.scheduler.pick(world, busy, now, force=force, size=size)

    def _start_radiant(
        self,
        world: World,
        now: float,
        *,
        force: bool,
        group: list[Actor] | None = None,
    ) -> bool:
        busy = set(self.active_scene.participants) if self.active_scene else set()
        group = group or self._pick_radiant_group(world, busy, now, force=force)
        if len(group) < 2:
            return False
        anchor = group[0]
        # StartConversation attaches a DialoguePackage that yanks a seated or sleeping target out of
        # furniture. If the first speaker is seated/sleeping and everyone is already within radiant_units
        # (e.g., tavern patrons around a seated NPC), talk in place. If distant actors need gathering,
        # redirect the gather anchor to a nearby standing non-combat participant.
        # Seated rules (user, 2026-12-15): a seated anchor stays seated and the others walk over to it; anyone seated
        # within talking range already (a tavern table) stays seated; a seated NPC farther off stands up and comes.
        # Someone too far who cannot walk over (asleep, fighting, another floor) is left out.
        stuck = [
            a for a in group
            if a.ref != anchor.ref
            and (a.in_combat or a.sleeping or abs(a.pos[2] - anchor.pos[2]) > 180.0)
            and distance(a.pos, anchor.pos) > self.config.scene.radiant_units
        ]
        if stuck:
            log.info("Radiant group around %s: left out %s (too far and cannot walk over)", anchor.name,
                     ", ".join(f"{a.name} ({distance(a.pos, anchor.pos):.0f} units)" for a in stuck))
            group = [a for a in group if a not in stuck]
            if len(group) < 2:
                return False
        movers = [
            a for a in group
            if a.ref != anchor.ref
            and not a.in_combat
            and not a.sleeping
            and abs(a.pos[2] - anchor.pos[2]) <= 180.0
            and distance(a.pos, anchor.pos) > self.config.scene.radiant_meet_units
            and not (a.sitting and distance(a.pos, anchor.pos) <= self.config.scene.radiant_units)
        ]
        self.scheduler.record(group, now)
        self.scheduler.reschedule(now)
        self._scene_seq += 1
        scene = ActiveScene(
            scene_id=self._scene_seq,
            kind="radiant",
            gen=1,
            participants=[a.ref for a in group],
            cell_space=world.cell.space,
            last_activity=now,
            anchor=anchor.ref,
        )
        self.active_scene = scene
        self._set_chatter_suppressed(True)
        if movers:
            # Too far apart to talk: the others walk over to the anchor first (native StartConversation with the
            # silent OAIMeet topic), and the talk starts once they arrive (_check_gathering).
            scene.phase = "gathering"
            scene.gather_started = now
            scene.gather_deadline = now + self.config.scene.radiant_gather_seconds
            # The anchor waits where it is (Look + SetRestrained) instead of wandering off while the others come.
            if not anchor.in_combat:
                self._emit({"type": "stage", "action": "engage", "speaker": anchor.ref, "target": movers[0].ref})
                self._staged_refs.add(anchor.ref)
            for member in group:
                if member.ref != anchor.ref and member not in movers:
                    scene.arrived.add(member.ref)
                    if not member.in_combat:
                        self._emit({"type": "stage", "action": "engage", "speaker": member.ref, "target": anchor.ref})
                        self._staged_refs.add(member.ref)
            for mover in movers:
                self._emit({"type": "stage", "action": "gather", "speaker": mover.ref, "target": anchor.ref})
                self._staged_refs.add(mover.ref)
            log.info(
                "Gathering radiant scene around %s [%s]: %s walk over",
                anchor.name, anchor.ref, ", ".join(f"{m.name} ({distance(m.pos, anchor.pos):.0f} units)" for m in movers),
            )
            console.feed(f"[Radiant] {', '.join(m.name for m in movers)} heading over to {anchor.name}...", "quiet")
            self._notice(f"{', '.join(m.name for m in movers)} heading over to talk with {anchor.name}")
            return True
        return self._begin_radiant_talk(world, now, group, scene)

    def _check_gathering(self, world: World, now: float, scene: ActiveScene) -> None:
        anchor = world.actor(scene.anchor)
        if anchor and (anchor.package in {"ambush", "fleenotcombat", "accompany"}
                       or player_hears_npc(world, anchor, self.config.scene) is None):
            self._finish_scene("anchor-unavailable")
            return
        if anchor is None or not world.present(anchor):
            self._end_scene("anchor-left")
            return
        here = [anchor]
        walking = False
        for ref in scene.participants:
            actor = world.actor(ref)
            if ref == scene.anchor or actor is None or not world.present(actor) or actor.in_combat:
                continue
            # room_los is the PLAYER's sight of this NPC, not the walker's path to the anchor. Dropping walkers the
            # player could not see cancelled meet-ups (Tavia 15:28:06 2026-12-15: her walk order reached the game 4 s
            # late, she stood unseen, was released, scene "could-not-meet"). Only the gather deadline ends a walk.
            gap = distance(actor.pos, anchor.pos)
            origin = scene.walk_origin.setdefault(ref, actor.pos)
            walked = distance(origin, actor.pos) > 60.0
            last = scene.walk_track.get(ref)
            if last is None or distance(last[0], actor.pos) > 25.0:
                scene.walk_track[ref] = (actor.pos, now)  # still moving
                stopped = False
            else:
                stopped = now - last[1] >= 2.0
            # Arrived: close, or stopped walking near the anchor. The engine stages its meet-up a few steps apart,
            # so a fixed 150 units missed walkers who had arrived (live 2026-12-01 00:15 "nobody arrived").
            at_deadline = now >= scene.gather_deadline
            if ref in scene.arrived or gap <= self.config.scene.radiant_meet_units or (
                # "Stopped near" counts only after they really walked: a walk order can reach the game seconds late
                # (15:28:02 -> 15:28:06 on 2026-12-15), and an NPC who never set off is not standing where they meant to.
                stopped and walked and gap <= self.config.scene.radiant_units and now - scene.gather_started >= 3.0
            ) or (
                # A loaded actor can still be walking when the silent meet package's deadline arrives. If it is
                # already inside the normal speaking radius, keep it in the cast and hold it for the talk instead of
                # throwing away the whole scene. Actors still beyond that radius are released below.
                # Only someone who actually walked toward the anchor (17:41 Batul sat 478 units off, never moved).
                at_deadline and walked and gap <= self.config.scene.radiant_units
            ):
                here.append(actor)
                if ref not in scene.arrived:
                    # Hold them here, facing the anchor, or they wander off once the silent meet-up line ends.
                    scene.arrived.add(ref)
                    self._emit({"type": "stage", "action": "engage", "speaker": ref, "target": anchor.ref})
            else:
                walking = True
        if walking and now < scene.gather_deadline:
            return  # someone is still on the way
        # Anyone still walking at the deadline stays out of the talk: holding them mid-walk did not stop the engine's
        # walk-over, and they wandered off mid-conversation (live 2026-12-01 00:16 "separated").
        if len(here) < 2:
            log.info("Radiant gathering around %s ended: nobody arrived in %.0fs", anchor.name,
                     self.config.scene.radiant_gather_seconds)
            self._end_scene("could-not-meet")
            return
        log.info("Radiant cast gathered around %s: %s", anchor.name, ", ".join(a.name for a in here))
        self._notice(f"{', '.join(a.name for a in here if a.ref != anchor.ref)} reached {anchor.name}")
        scene.phase = "talk"
        scene.participants = [a.ref for a in here]
        scene.last_activity = now
        self._begin_radiant_talk(world, now, here, scene)

    def _grounded_idle_batch(self, world: World, group: list[Actor], scene: ActiveScene, *, bark: bool=False) -> bool:
        """Atomic one-call cloud speech for the observed public cast; native wire unchanged."""
        generation=_lore_check.current_generation()
        if generation is None:
            self._finish_scene("idle-grounding-unavailable")
            return False
        count=1 if bark else max(3,min(6,self.config.scene.radiant_lines))
        turns=[group[i % len(group)] for i in range(count)]
        prior=grounded_idle.recent_unique(item.get("text") for a in group for item in self.memory.recent(a.ref,6) if isinstance(item,dict))[:8]
        system,user,keys,evidence=grounded_idle.prompt(world,group,turns,bark=bark,recent=prior)
        chunks=[]
        def on_text(job,piece):
            chunks.append(piece)
            return sum(map(len,chunks))<=5000
        def on_end(job,error):
            with self._lock:
                current=self.world
                if job.cancelled or self.active_scene is not scene:return
                if (error or current is None or (current.world_id,current.timeline_id,current.cell.space)!=(world.world_id,world.timeline_id,world.cell.space)
                    or generation!=_lore_check.current_generation()
                    or any(current.actor(a.ref) is None or current.actor(a.ref).dead or not current.present(current.actor(a.ref)) for a in group)):
                    self._finish_scene("idle-grounding-changed")
                    return
                try:
                    texts=grounded_idle.parse("".join(chunks),keys,evidence,recent=prior,avoid_lodging=not bark and grounded_idle.recent_lodging_topic(prior))
                    for a,line in zip(turns,texts):
                        if grounded_idle.unsupported(line,grounded_idle.facts(current,[a])):raise ValueError("unsupported speaker-scoped claim")
                        events=_npc_mind_clean(current,[Spoken(a.ref,a.name,line)])
                        if len(events)!=1 or events[0].text!=line:raise ValueError("line failed current game-data validator")
                except (ValueError,TypeError) as exc:
                    self._notice("Grounded idle scene rejected: "+str(exc))
                    self._finish_scene("idle-invalid")
                    return
                for i,(a,line) in enumerate(zip(turns,texts)):
                    listener=("player" if self.awareness.sees(a,current.player) else None) if bark else turns[(i+1)%len(turns)].ref
                    if not bark and listener==a.ref: listener=next(x.ref for x in group if x.ref!=a.ref)
                    if listener and not bark: scene.hold_targets[a.ref]=listener
                    self._line_seq+=1;line_id=self._line_seq
                    self._pending_lines[line_id]={"scene":scene.scene_id,"gen":scene.gen,"speaker":a.ref,"name":a.name,"text":line,"listener":listener,
                                                "game_days":current.game_days,"console_prefix":"[Bark] " if bark else "[Radiant] "}
                    self._emit({"type":"say","line_id":line_id,"scene":scene.scene_id,"gen":scene.gen,"speaker":a.ref,"speaker_name":a.name,
                                "listener":listener,"text":line,"voice_profile":a.voice_profile})
                scene.emitted_lines=len(texts);scene.generation_finished=True
        job=Job(kind=RADIANT,system=system,user=user,max_tokens=500 if not bark else 100,
                first_token_timeout=self.config.scene.player_first_token_seconds,total_timeout=self.config.scene.radiant_total_seconds,
                on_text=on_text,on_end=on_end,extra={"response_schema":grounded_idle.schema(keys)})
        scene.job=job
        if not self.worker.submit(job):
            self._finish_scene("idle-worker-busy")
            return False
        return True

    def _begin_radiant_talk(self, world: World, now: float, group: list[Actor], scene: ActiveScene) -> bool:
        if (any(a.package in {"ambush", "fleenotcombat", "accompany"} for a in group)
                or all(player_hears_npc(world, a, self.config.scene) is None for a in group)):
            self._finish_scene("cast-unavailable")
            return False
        log.info(
            "Starting radiant scene: %s",
            ", ".join(f"{actor.name} [{actor.ref}]" for actor in group),
        )
        self._notice(f"{' and '.join(a.name for a in group)} are starting to talk")
        # Hold the whole cast in place for the talk, not just the first two: a third NPC used to wander away
        # mid-scene and end it as "separated".
        cast = {a.ref for a in group}
        for ref in sorted(self._staged_refs - cast):
            self._emit({"type": "stage", "action": "release", "speaker": ref})
        if not group[0].in_combat:
            self._emit({"type": "stage", "action": "engage", "speaker": group[0].ref, "target": group[1].ref})
            scene.hold_targets[group[0].ref] = group[1].ref
        for member in group[1:]:
            if not member.in_combat:
                self._emit({"type": "stage", "action": "engage", "speaker": member.ref, "target": group[0].ref})
                scene.hold_targets[member.ref] = group[0].ref
        self._staged_refs = {a.ref for a in group if not a.in_combat}
        scene.last_hold = now
        if grounded_idle.enabled(self.config) and not (world.player.in_combat or any(a.in_combat for a in group)):
            return self._grounded_idle_batch(world,group,scene)

        canon_map = {a.ref: self.canon.lookup(base_id=a.base, name=a.name) for a in group}
        for actor in group:
            self._mark_bio_dirty(actor.ref)
        bio_map = {a.ref: self._bio_text_for(a) for a in group}
        player_noticed = any(
            self.awareness.sees(a, world.player)
            and distance(a.pos, world.player.pos) <= self.config.scene.address_player_units
            for a in group
        )
        presence_rule = _npc_presence_rule(world, group)  # npc-engine: smart presence radius
        _w_plan, _w_said = None, []
        direct = None
        system = user = ""
        if not (any(a.in_combat for a in group) or world.player.in_combat):
            direct = _radiant_director(self, world, group, self.config.scene.radiant_lines, scene)
        else:
            beat = self.director.pick_radiant_beat(world, group, self.memory.recent_chronicle(limit=3))
            system, user = build_radiant_prompt(
                base_prefix=load_system_prefix(self.config.prompt_path, self.world_knowledge.load()),
                world=world, group=group, beat=beat, canon_map=canon_map, bio_map=bio_map,
                player_noticed=player_noticed, presence_rule=presence_rule,
                lines_target=self.config.scene.radiant_lines, place=_group_place(self, world, group))
        speakers_map = {a.ref: a.name for a in group}
        parser = SpeakerParser(
            speakers_map,
            world.player.name,
            default_speaker=group[0].ref,
            max_sentences=self.config.scene.radiant_lines,
            max_speakers=len(group),
            sentence_chars=self.config.scene.sentence_chars,
        )
        parser.whole_turns = direct is not None
        def prepare(job, opened):
            nonlocal _w_plan
            _w_plan = direct(job, opened)
            if _w_plan is not None:
                job.system, job.user = _w_plan.whole()

        scene_id, gen = scene.scene_id, scene.gen
        had_line = False

        def emit_events(events: list[Any]) -> None:
            nonlocal had_line
            for ev in events:
                if isinstance(ev, Spoken):
                    scene.emitted_lines += 1
                    had_line = True
                    turn = scene.emitted_lines - 1
                    actor_obj = world.actor(ev.speaker) or group[0]
                    other_ref = next((a.ref for a in group if a.ref != ev.speaker), group[0].ref)
                    self._line_seq += 1
                    line_id = self._line_seq
                    if _w_plan is not None and turn < len(_w_plan.moves):
                        move = _w_plan.moves[turn]
                        if move.listener == "player":
                            other_ref = "player"
                        else:
                            other_ref = next((a.ref for a in group if a.ref != ev.speaker
                                              and a.name == _w_plan.label(move.listener)), other_ref)
                    scene.hold_targets[ev.speaker] = other_ref
                    self._pending_lines[line_id] = {
                        "scene": scene_id,
                        "gen": gen,
                        "speaker": ev.speaker,
                        "name": ev.name,
                        "text": ev.text,
                        "listener": other_ref,
                        "game_days": world.game_days,
                        "console_prefix": "[Radiant] ",
                        "world_turn": (_w_plan, _w_said, turn) if _w_plan is not None else None,
                    }
                    self._emit(
                        {
                            "type": "say",
                            "line_id": line_id,
                            "scene": scene_id,
                            "gen": gen,
                            "speaker": ev.speaker,
                            "speaker_name": ev.name,
                            "listener": other_ref,
                            "text": ev.text,
                            "voice_profile": actor_obj.voice_profile,
                        }
                    )

        lore_generation = _lore_check.current_generation()
        def on_text(_job: Job, piece: str) -> bool:
            with self._lock:
                if self.active_scene is None or self.active_scene.scene_id != scene_id:
                    return False
                if lore_generation is None or _lore_check.current_generation() != lore_generation:
                    log.warning("SENTIENT_LORE_DEFERRED: radiant generation no longer attested")
                    return False
                emit_events(_npc_mind_clean(world, parser.feed(piece)))
                return not parser.stopped

        def on_end(job: Job, error: str) -> None:
            with self._lock:
                if job.cancelled or self.active_scene is not scene:
                    return
                if lore_generation is None or _lore_check.current_generation() != lore_generation:
                    self._end_scene("lore-generation-unavailable", emit_cancel=False)
                    return
                scene.generation_finished = True
                emit_events(_npc_mind_clean(world, parser.finish()))
                if error and not had_line:
                    self.scheduler.back_off(self._clock())
                    self._end_scene("radiant-error", emit_cancel=False)

        job = Job(
            kind=RADIANT,
            extra={"prepare": prepare} if direct is not None else {},
            system=system,
            user=user,
            max_tokens=1000,  # 6 turns of 2-4 sentences (user 2026-12-15: longer speeches)
            first_token_timeout=self.config.scene.player_first_token_seconds,
            total_timeout=self.config.scene.radiant_total_seconds,
            on_text=on_text,
            on_end=on_end,
        )
        scene.job = job
        self.worker.submit(job)
        return True

    def _start_ambient_bark(
        self,
        world: World,
        now: float,
        *,
        forced_actor: Actor | None = None,
        forced_cue: str = "",
    ) -> bool:
        actor = forced_actor or self.scheduler.pick_bark(world, set(), now)
        if actor is None:
            return False
        log.info("Starting ambient bark: %s [%s]", actor.name, actor.ref)
        self.scheduler.record_bark(actor, now)
        self.scheduler.reschedule_bark(now)
        self._scene_seq += 1
        scene = ActiveScene(
            scene_id=self._scene_seq,
            kind="bark",
            gen=1,
            participants=[actor.ref],
            cell_space=world.cell.space,
            last_activity=now,
        )
        scene.regular_bark = not bool(forced_cue)
        self.active_scene = scene
        # Barks run alongside the actor's current AI behavior, including combat. They only add a voiced line and
        # suppress new random chatter so vanilla speech cannot talk over the generated bark.
        self._set_chatter_suppressed(True)
        if grounded_idle.enabled(self.config) and not (forced_cue or actor.creature or actor.in_combat or world.player.in_combat):
            return self._grounded_idle_batch(world,[actor],scene,bark=True)
        canon = self.canon.lookup(base_id=actor.base, name=actor.name)
        wk = self.world_knowledge.load()
        own_world = wk.enabled and wk.mode == "replace"
        self._mark_bio_dirty(actor.ref)
        awareness_state = SEES if self.awareness.sees(actor, world.player) else UNSEEN
        mind = _npc_mind.mind()
        beat = None
        if mind and awareness_state == SEES and not (actor.creature or actor.in_combat or world.player.in_combat):
            _npc_mind.safe(mind.observe_social, actor.ref, actor.name, world.cell.name)
            quest = next((q for q in self.memory.list_custom_quests(status="active") if q.get("giver_ref") == actor.ref), None)
            beat = _npc_mind.safe(mind.social_bark, actor.ref, world.cell.name, actor.disposition, quest)
        _w_bark = None  # world-engine: the AI DM directs what this NPC remarks on
        if not forced_cue and not beat and not (actor.in_combat or world.player.in_combat):
            try:
                _w_bark = _world_plan_remark(self, world, actor, "near" if awareness_state == SEES else "hidden")
            except Exception as _w_err:
                _world.we.log_error("world bark plan", _w_err)
                self._end_scene("world-engine-error", emit_cancel=False)
                return False
        cue = forced_cue or (f"Say this directly to the player in your own voice: {beat[1]}" if beat else
                             ("" if _w_bark is not None else self.director.pick_ambient_bark_cue(world, actor, awareness_state)))
        system, user = (_w_bark.system, _w_bark.user) if _w_bark is not None else build_ambient_bark_prompt(
            base_prefix=load_system_prefix(self.config.prompt_path, wk),
            world=world,
            actor=actor,
            cue=cue,
            canon=canon,
            bio=self._bio_text_for(actor, own_world=own_world),
        )
        parser = SpeakerParser(
            {actor.ref: actor.name},
            world.player.name,
            default_speaker=actor.ref,
            max_sentences=1,
            max_speakers=1,
            sentence_chars=self.config.scene.sentence_chars,
        )
        scene_id, gen = scene.scene_id, scene.gen

        def emit_events(events: list[Any]) -> None:
            for ev in events:
                if isinstance(ev, Spoken):
                    scene.emitted_lines += 1
                    self._line_seq += 1
                    line_id = self._line_seq
                    self._pending_lines[line_id] = {
                        "scene": scene_id,
                        "gen": gen,
                        "speaker": ev.speaker,
                        "name": ev.name,
                        "text": ev.text,
                        "listener": "player" if awareness_state == SEES else None,
                        "game_days": world.game_days,
                        "console_prefix": "[Bark] ",
                    }
                    if beat and not forced_cue:
                        _npc_mind.safe(mind.delivered_bark, actor.ref, beat[0])
                    self._emit(
                        {
                            "type": "say",
                            "line_id": line_id,
                            "scene": scene_id,
                            "gen": gen,
                            "speaker": ev.speaker,
                            "speaker_name": ev.name,
                            "listener": "player" if awareness_state == SEES else None,
                            "text": ev.text,
                            "voice_profile": actor.voice_profile,
                        }
                    )

        lore_generation = _lore_check.current_generation()
        def on_text(_job: Job, piece: str) -> bool:
            with self._lock:
                if self.active_scene is None or self.active_scene.scene_id != scene_id:
                    return False
                if not actor.creature and (lore_generation is None or _lore_check.current_generation() != lore_generation):
                    log.warning("SENTIENT_LORE_DEFERRED: radiant generation no longer attested")
                    return False
                emit_events(_npc_mind_clean(world, parser.feed(piece)))
                return not parser.stopped

        def on_end(job: Job, _error: str) -> None:
            with self._lock:
                if not job.cancelled and (actor.creature or (lore_generation is not None and _lore_check.current_generation() == lore_generation)):
                    emit_events(_npc_mind_clean(world, parser.finish()))
                self._end_scene("bark-done", emit_cancel=False)

        job = Job(
            kind=RADIANT,
            system=system,
            user=user,
            max_tokens=80,
            first_token_timeout=15.0,
            total_timeout=25.0,
            on_text=on_text,
            on_end=on_end,
        )
        scene.job = job
        self.worker.submit(job)
        return True

    def _mark_bio_dirty(self, *refs: str) -> None:
        for ref in refs:
            key = str(ref or "").strip().upper()
            if key:
                self._bio_dirty.add(key)

    def _evolving_state_for(self, actor: Actor) -> dict[str, Any] | None:
        return self.memory.get_evolving_bio_state(actor.ref) or (
            self.memory.get_evolving_bio_state(actor.base) if actor.base else None
        )

    def _bio_text_for(self, actor: Actor, *, own_world: bool = False) -> str:
        """Only current live identity and exact attested records; never read stale generated biography."""
        fields=[f"Race: {actor.race}" if actor.race else "",f"Class/occupation: {actor.class_name}" if actor.class_name else "",
                "Factions: "+", ".join(actor.factions) if actor.factions else ""]
        mind=_npc_mind.mind()
        if mind and actor.base:
            resolved=_npc_mind.safe(mind.resolve,actor.base,"",{"race":actor.race,"class":actor.class_name,"factions":list(actor.factions)})
            if resolved and resolved.key:
                if not actor.race and resolved.race: fields.append("Recorded race: "+resolved.race)
                if not actor.class_name and resolved.cls: fields.append("Recorded class/occupation: "+resolved.cls)
                if not actor.factions and resolved.factions: fields.append("Recorded factions: "+", ".join(resolved.factions))
                if resolved.home: fields.append("Recorded home/reference location: "+resolved.home)
        sticky=self.memory.get_bio(actor.ref) or self.memory.get_bio(actor.base)
        if sticky and str(sticky.get("source") or "")=="user" and sticky.get("bio_text"):
            fields.append("Explicit user-authored roleplay lore (not game records): "+str(sticky["bio_text"]))
        return "; ".join(f for f in fields if f)

    @staticmethod
    def _bio_activity(actor: Actor) -> str:
        if actor.in_combat:
            return "in combat"
        if actor.sleeping:
            return "sleeping"
        if actor.reading:
            return f"reading {actor.used_item or 'a book'}"
        if actor.sitting:
            return "sitting"
        if actor.talking:
            return "already speaking"
        if actor.used_item:
            return f"using {actor.used_item}"
        if actor.package:
            return _PACKAGE_ACTIVITY_LABELS.get(actor.package, actor.package)
        return "idle or wandering"

    def _bio_entry(self, actor: Actor, world: World) -> dict[str, Any]:
        canon = self.canon.lookup(base_id=actor.base, name=actor.name)
        state = self._evolving_state_for(actor)
        sticky = self.memory.get_bio(actor.ref) or (self.memory.get_bio(actor.base) if actor.base else None)
        recent = self.memory.recent(actor.ref, limit=10)
        permanent = self.memory.get_permanent_memories(actor.ref, limit=10)
        return {
            "ref_id": actor.ref,
            "base_id": actor.base,
            "name": actor.name,
            "race": actor.race,
            "sex": actor.sex,
            "class_name": actor.class_name,
            "factions": list(actor.factions),
            "location": world.cell.name or "Cyrodiil",
            "activity": self._bio_activity(actor),
            "canon": canon,
            "static_bio": str(sticky.get("bio_text") or "") if sticky else "",
            "current_profile": (state or {}).get("profile", {}) if state else {},
            "relationship": int(self.memory.get_relationship(actor.ref).get("disposition_delta", 0)),
            "permanent_memories": permanent,
            "recent_memories": recent,
        }

    @staticmethod
    def _parse_evolving_bio(raw: str) -> tuple[dict[str, Any], str] | None:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            parsed = json.loads(raw[start : end + 1])
        except (TypeError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[scene.py:2699] failed: parsed = json.loads(raw[start:end + 1]): %r", _err)
            return None
        if not isinstance(parsed, dict):
            return None
        bio = " ".join(str(parsed.get("bio") or "").split()).strip()[:1200]
        if not bio:
            return None
        profile: dict[str, Any] = {"bio": bio}
        for key in ("temperament", "values", "current_goals", "fears"):
            value = parsed.get(key, [])
            if isinstance(value, str):
                value = [value]
            if isinstance(value, list):
                profile[key] = [" ".join(str(item).split())[:120] for item in value[:4] if str(item).strip()]
            else:
                profile[key] = []
        for key in ("current_pressure", "voice", "arc"):
            profile[key] = " ".join(str(parsed.get(key) or "").split())[:300]
        confidence = str(parsed.get("confidence") or "inferred").strip().lower()
        profile["confidence"] = confidence if confidence in {"canon", "observed", "inferred"} else "inferred"
        return profile, bio

    def _maybe_start_bio_evolution(self, world: World, now: float) -> None:
        """No background model biography; factual profiles are resolved on demand."""
        self._last_bio_attempt_at=now
        self._bio_dirty.clear()

    def _maybe_start_bio_batch(self, world: World, now: float) -> None:
        self._maybe_start_bio_evolution(world, now)

    # --- Vanilla DialogMenu Bridging, Checkpoints & Reset ---------------------

    def _on_vanilla_dialog(self, raw: dict[str, Any]) -> None:
        speaker_ref = str(raw.get("speaker") or "").strip()
        speaker_name = str(raw.get("speaker_name") or raw.get("name") or "NPC").strip()
        text = str(raw.get("text") or "").strip()
        if not speaker_ref or not text:
            return
        game_days = float(raw.get("game_days") or (self.world.game_days if self.world else 0.0))
        self.memory.append(
            speaker_ref,
            kind="vanilla_dialog",
            speaker=speaker_name,
            speaker_ref=speaker_ref,
            text=text[:400],
            scene=0,
            game_days=game_days,
        )
        self._mark_bio_dirty(speaker_ref)

    def _on_checkpoint(self, raw: dict[str, Any]) -> None:
        event = str(raw.get("event") or "save").strip().lower()
        cp_id = str(raw.get("checkpoint_id") or "").strip()
        world_id = str(raw.get("world_id") or self.memory.active_world_id).strip()
        game_days = float(raw.get("game_days") or (self.world.game_days if self.world else 0.0))
        label = str(raw.get("label") or "").strip()
        if event == "save":
            self._attest_native_context(raw)
            self.memory.record_checkpoint(cp_id, game_days=game_days, world_id=world_id, label=label)
            _npc_mind_checkpoint("save", cp_id)  # npc-engine
            _world_call("world bookmark", _world_checkpoint, "save", cp_id)  # world-engine
        elif event == "load":
            self._attest_native_context(raw,load=True)
            self._legacy_checkpoint_reset_pending=not bool(raw.get("session_id"))
            self._legacy_checkpoint_reset_at=self._clock()

    def _on_reset(self, raw: dict[str, Any]) -> None:
        clear_lessons()
        reason = str(raw.get("reason") or "load").strip().lower()
        self._reset_runtime_state()
        if reason in ("new_game","load_uncheckpointed"):
            self._attest_native_context(raw,load=True)
        elif reason == "load":
            # Legacy native code sends a duplicate generic post-load reset after the exact co-save event.
            # Without a co-save, start a clean independent timeline instead of day-cutting the abandoned one.
            if self._legacy_checkpoint_reset_pending and self._clock()-self._legacy_checkpoint_reset_at<=10.0:
                self._legacy_checkpoint_reset_pending=False
            else:
                self._attest_native_context(raw,load=True)
        # A v10 post_load notification only clears transient actor/scene state; provenance is already attested.

    def _on_session_end(self, raw: dict[str, Any]) -> None:
        reason = str(raw.get("reason") or "unknown").strip().lower()
        self._auto_talk_6 = False
        self._session_state = "ended"
        self._session_end_reason = reason
        self._session_ended_at = time.time()
        self._end_scene(f"session-{reason}", emit_cancel=False)
        self.worker.cancel_lower(PLAYER)
        self._capturing = False
        self._mic_active = False
        log.info("Game session ended: %s", reason)
        console.feed(f"Oblivion session ended ({reason}).", "quiet")

    def _reset_runtime_state(self) -> None:
        self._end_scene("reset")
        self.worker.cancel_lower(PLAYER)
        self.sessions.clear()
        self.awareness.clear()
        self._last_world_mono = 0.0
        self._sent_display_names.clear()
        self._ref_to_base.clear()
        self._pending_lines.clear()
        self._pending_offer = None
        self._capturing = False
        self._last_speaker_ref = ""
        self._last_speaker_at = -1e9
        self._bio_dirty.clear()
        self._bio_inflight.clear()
        self.scheduler.reset(self._clock())
        # The plugin restores vanilla chatter itself on load/new game; match it so the next scene re-silences.
        self._chatter_suppressed = False
        self._chatter_release_at = 0.0

    # --- Status & Smoke Test Helpers ------------------------------------------

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            world = self.world
            now_wall = time.time()
            world_age = round(now_wall - self._last_world_at, 1) if self._last_world_at else None
            pipeline_blockers: list[str] = []
            if world is None:
                pipeline_blockers.append("waiting_for_world")
            elif world_age is not None and world_age > 3.0:
                pipeline_blockers.append("world_stale")
            if self._menu_open:
                pipeline_blockers.append("menu_open")
            if self._capturing:
                pipeline_blockers.append("capturing")
            if self.worker.busy:
                pipeline_blockers.append(f"worker:{self.worker.current_kind}")
            if self.backend_problem:
                pipeline_blockers.append("backend_problem")
            if self.active_scene is not None:
                pipeline_blockers.append(f"scene:{self.active_scene.kind}")
            if world is not None and (now_wall - self._last_player_at) < self.config.scene.player_quiet_seconds:
                pipeline_blockers.append("player_quiet")
            nearby_list: list[dict[str, Any]] = []
            player_info: dict[str, Any] = {"name": self.identity.name, "cell": "", "nearby_actors": 0}
            if world is not None:
                p = world.player
                whereabouts = self.map_markers.describe_location(world.cell, p.pos)
                date_str = format_tamriel_date(world, self.setting_profile)
                player_info = {
                    "name": p.name,
                    "race": p.race,
                    "sex": p.sex,
                    "level": p.level,
                    "class_name": p.class_name,
                    "cell": world.cell.name,
                    "interior": world.cell.interior,
                    "in_town": world.cell.in_town,
                    "whereabouts": whereabouts,
                    "date_label": date_str,
                    "game_days": world.game_days,
                    "game_hour": world.game_hour,
                    "weather": world.weather,
                    "hp": round(p.health, 1),
                    "base_hp": round(p.base_health, 1),
                    "mp": round(p.magicka, 1),
                    "base_mp": round(p.base_magicka, 1),
                    "fp": round(p.fatigue, 1),
                    "base_fp": round(p.base_fatigue, 1),
                    "gold": p.gold,
                    "bounty": p.bounty,
                    "fame": p.fame,
                    "infamy": p.infamy,
                    "sneaking": p.sneaking,
                    "in_combat": p.in_combat,
                    "weapon_out": p.weapon_out,
                    "fists_out": p.fists_out,
                    "equipped_weapon": p.equipped_weapon,
                    "armor_rating": p.armor_rating,
                    "equipment": list(p.equipment),
                    "equipment_detailed": [{"name": g.name, "kind": g.kind} for g in p.equipment_detailed],
                    "inventory": [
                        {"name": i.name, "count": i.count, "group": i.group, "kind": i.kind, "value": i.value,
                         "icon": i.icon, "equipped": i.equipped}
                        for i in p.inventory
                    ],
                    "factions": list(p.factions),
                    "factions_detailed": [
                        {"name": f.name, "rank": f.rank, "rank_title": f.rank_title} for f in p.factions_detailed
                    ],
                    "skills": dict(p.skills),
                    "spells": [dict(s) for s in p.spells],
                    "attributes": dict(p.attributes),
                    "stats": dict(p.stats),
                    "active_quests": list(p.active_quests),
                    "nearby_actors": len(world.actors),
                }
                living = [a for a in world.actors if not a.dead]
                living.sort(key=lambda a: distance(a.pos, p.pos))
                for a in living[:24]:
                    canon = self.canon.lookup(base_id=a.base, name=a.name)
                    rel = self.memory.get_relationship(a.ref)
                    activity_bits: list[str] = []
                    if a.in_combat:
                        activity_bits.append("In combat")
                    elif a.reading:
                        activity_bits.append(f"Reading {a.used_item or 'book'}")
                    elif a.used_item:
                        activity_bits.append(f"Using {a.used_item}")
                    elif a.sleeping:
                        activity_bits.append("Sleeping")
                    elif a.sitting:
                        activity_bits.append("Sitting")
                    elif a.talking:
                        activity_bits.append("Speaking")
                    elif a.package:
                        activity_bits.append(_PACKAGE_ACTIVITY_LABELS.get(a.package, a.package.capitalize()))
                    if a.weapon_out:
                        activity_bits.append(f"{a.equipped_weapon or 'Weapon'} drawn")
                    elif a.fists_out:
                        activity_bits.append("Fists raised")
                    canon_name = (canon or {}).get("name", "")
                    hud_name = (
                        f"{canon_name} - {a.name}"
                        if (canon_name and canon_name.lower() != a.name.lower())
                        else a.name
                    )
                    nearby_list.append(
                        {
                            "ref": a.ref,
                            "base": a.base,
                            "name": a.name,
                            "hud_name": hud_name,
                            "canon_name": canon_name,
                            "race": a.race,
                            "sex": a.sex,
                            "class_name": a.class_name,
                            "level": a.level,
                            "distance": round(distance(a.pos, p.pos), 0),
                            "disposition": max(0, min(100, a.disposition + int(rel.get("disposition_delta", 0)))),
                            "sees_player": self.awareness.sees(a, p),
                            "guard": a.guard,
                            "follower": a.follower,
                            "activity": ", ".join(activity_bits) or "Idle",
                            "equipment": [{"name": g.name, "kind": g.kind} for g in a.equipment_detailed[:6]],
                            "voice_profile": a.voice_profile,
                        }
                    )
            return {
                "service": "OblivionAIChat",
                "version": 2,
                "backend": self.config.backend,
                "model": self.config.gemini_model if self.config.backend == "gemini" else self.config.model,
                "bio_backend": "game-data-only",
                "bio_model": self.config.model,
                "bio_evolution_pending": len(self._bio_dirty),
                "bio_evolution_inflight": len(self._bio_inflight),
                "backend_problem": self.backend_problem,
                "actions_enabled": self.config.actions_enabled,
                "voice_enabled": self.config.voice_enabled,
                "web_panel_port": self.config.web_panel_port,
                "canon_npc_count": self.canon.count,
                "map_marker_count": self.map_markers.count,
                "book_count": self.book_library.count,
                "world_id": self.memory.active_world_id,
                "timeline_id": self.memory.active_timeline_id,
                "dm_config": self.get_dm_config(),
                "worker_busy": self.worker.busy,
                "worker_kind": self.worker.current_kind,
                "capturing": self._capturing,
                "mic_active": self._mic_active,
                "listen_in": self._listen_in,
                "session_state": self._session_state,
                "session_end_reason": self._session_end_reason,
                "session_ended_at": self._session_ended_at,
                "last_world_at": self._last_world_at,
                "world_update_count": self._world_update_count,
                "world_age_seconds": world_age,
                "last_world_cell": self._last_world_cell,
                "pipeline_blockers": pipeline_blockers,
                "menu_open": self._menu_open,
                "chatter_suppressed": self._chatter_suppressed,
                "active_scene": (
                    {
                        "scene_id": self.active_scene.scene_id,
                        "kind": self.active_scene.kind,
                        "gen": self.active_scene.gen,
                        "participants": list(self.active_scene.participants),
                    }
                    if self.active_scene
                    else None
                ),
                "player": player_info,
                "nearby_actors": nearby_list,
                "sessions": self.sessions.stats(),
                "recent_events": list(self._recent_events)[-30:],
            }

    def run_smoke_test(self, npc_name: str, player_message: str) -> dict[str, Any]:
        """Synchronous real-model smoke test that never reads or writes NPC memory."""
        if self.backend_problem:
            return {"ok": False, "error": "backend_unavailable", "detail": self.backend_problem}
        backend = self._backend_factory()
        wk = self.world_knowledge.load()
        system = load_system_prefix(self.config.prompt_path, wk)
        user = f'Speak as {npc_name} in one brief sentence to a traveler who says: "{player_message}"'
        chunks: list[str] = []
        try:
            for piece in backend.stream(
                system,
                user,
                max_tokens=90,
                first_token_timeout=self.config.scene.player_first_token_seconds,
                total_timeout=self.config.scene.player_total_seconds,
            ):
                chunks.append(piece)
        except Exception as err:
            return {"ok": False, "error": "backend_unavailable", "detail": str(err)}
        raw_reply = "".join(chunks).strip()
        parser = SpeakerParser({ "00F00001": npc_name }, "Traveler", default_speaker="00F00001", max_sentences=2)
        events = parser.feed(raw_reply) + parser.finish()
        spoken = " ".join(ev.text for ev in events if isinstance(ev, Spoken)) or raw_reply
        return {"ok": True, "npc_name": npc_name, "dialogue_text": spoken}
