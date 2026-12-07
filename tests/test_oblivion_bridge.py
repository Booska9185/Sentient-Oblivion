from __future__ import annotations

import json
import os
import random
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

if not os.environ.get("SENTIENT_NPC_MIND_STATE_DIR"):
    os.environ["SENTIENT_NPC_MIND_STATE_DIR"] = tempfile.mkdtemp(prefix="oblivion_npc_mind_")

from oblivion_bridge.actions import parse_micro_tags, validate_action
from oblivion_bridge.backends import StreamingBackend, choose_backend
from oblivion_bridge.config import BridgeConfig, SceneSettings
from oblivion_bridge.conversation import ConversationSessions, TurnSnapshot
from oblivion_bridge.hearing import (
    AwarenessTracker,
    RECENT,
    SEES,
    UNSEEN,
    VOICES,
    WORDS,
    player_hearers,
    player_hears_npc,
    resolve_addressees,
)
from oblivion_bridge.http_local import urlopen_local
from oblivion_bridge.lore import (
    WorldKnowledgeStore,
    get_action_lookup,
    get_canon_index,
    get_curated_lore,
    get_notable_bios,
)
from oblivion_bridge.memory import MemoryStore
from oblivion_bridge.models import Actor, Cell, Detection, Player, World, parse_world, voice_profile_for
from oblivion_bridge.name_generator import assign_unique_name, is_generic_name
from oblivion_bridge.scheduler import BACKGROUND, Job, ModelWorker, PLAYER, RADIANT, RadiantScheduler
from oblivion_bridge.sentences import ActionRequest, SpeakerParser, Spoken
from oblivion_bridge.server import BridgeServer

ROOT = Path(__file__).resolve().parents[1]


class FakeStreamingBackend:
    """Deterministic streaming test double."""

    def __init__(self, replies: list[str], *, chunk_delay: float = 0.0) -> None:
        self.replies = list(replies)
        self.chunk_delay = chunk_delay
        self.calls: list[dict[str, object]] = []
        self._idx = 0

    def stream(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int,
        first_token_timeout: float,
        total_timeout: float,
        opened=None,
        messages=None,
    ):
        self.calls.append({"system": system, "user": user, "messages": messages, "max_tokens": max_tokens})
        text = self.replies[min(self._idx, len(self.replies) - 1)]
        self._idx += 1
        cancelled = threading.Event()

        class Handle:
            def close(self_inner) -> None:
                cancelled.set()

        if opened:
            opened(Handle())

        def gen():
            for i in range(0, len(text), 12):
                if cancelled.is_set():
                    return
                if self.chunk_delay:
                    time.sleep(self.chunk_delay)
                yield text[i : i + 12]

        return gen()


def without_bridge_env():
    clean = {k: v for k, v in os.environ.items() if not k.startswith("OBLIVION_")}
    return mock.patch.dict(os.environ, clean, clear=True)


def wait_until(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class BridgeV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="oai_test_")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_armor_rating_distinguishes_engine_telemetry_from_legacy_base_values(self) -> None:
        from oblivion_bridge.cyrodiil_tracking import describe_player_seen
        from oblivion_bridge.models import GearItem

        for telemetry, expected in (
            ({"armor_rating": 4500}, None),
            ({"armor_rating_source": "engine", "armor_rating": None}, None),
            ({"armor_rating_source": "engine", "armor_rating": 0}, 0),
            ({"armor_rating_source": "engine", "armor_rating": 27}, 27),
        ):
            with self.subTest(telemetry=telemetry):
                self.assertEqual(parse_world({"player": telemetry}, Player()).player.armor_rating, expected)

        robes = Player(armor_rating=65, equipment_detailed=(GearItem("Robes", "clothing"),))
        self.assertEqual(describe_player_seen(robes), ["Wearing/carrying: clothing: Robes."])
        armored = Player(armor_rating=0, equipment_detailed=(GearItem("Legion Cuirass", "heavy armor"),))
        self.assertEqual(describe_player_seen(armored), ["Wearing/carrying: heavy armour: Legion Cuirass."])

    def test_world_snapshot_preserves_player_attributes_and_stats(self) -> None:
        world = parse_world({
            "type": "world",
            "game_days": 1,
            "game_hour": 12,
            "cell": {"id": "00000836", "name": "Imperial City", "interior": False},
            "player": {
                "ref": "00000014",
                "name": "Booska",
                "race": "Imperial",
                "sex": "male",
                "level": 8,
                "class": "Knight",
                "health": 80,
                "base_health": 100,
                "magicka": 90,
                "base_magicka": 100,
                "fatigue": 70,
                "base_fatigue": 100,
                "attributes": {"Strength": 6, "Luck": 9},
                "skills": {"Blade": 55, "Sneak": 42},
                "stats": {"encumbrance": 50.0, "resist_fire": 20.0},
            },
            "actors": [],
        }, Player())

        self.assertEqual(world.player.name, "Booska")
        self.assertEqual(world.player.race, "Imperial")
        self.assertEqual(world.player.attributes["Strength"], 6)
        self.assertEqual(world.player.attributes["Luck"], 9)
        self.assertEqual(world.player.skills["Blade"], 55)
        self.assertEqual(world.player.stats["encumbrance"], 50.0)
        self.assertEqual(world.player.stats["resist_fire"], 20.0)

    def test_defaults_and_unbound_hotkeys(self) -> None:
        with without_bridge_env():
            cfg = BridgeConfig.from_root(self.tmp)
        self.assertEqual(cfg.backend, "local")
        self.assertEqual(cfg.model, "google/gemma-4-12b-qat")
        self.assertEqual(cfg.openai_base_url, "http://127.0.0.1:1234/v1")
        self.assertEqual(cfg.web_panel_port, 17814)
        self.assertEqual(cfg.clone_server_url, "http://127.0.0.1:8021")
        self.assertEqual(
            (cfg.hotkeys.talk, cfg.hotkeys.mic, cfg.hotkeys.listen, cfg.hotkeys.describe, cfg.hotkeys.accept, cfg.hotkeys.decline),
            ("K", "V", "L", "O", "Y", "N"),
        )
        self.assertTrue(cfg.auto_open_browser)
        self.assertTrue(cfg.show_console)
        self.assertIsInstance(choose_backend(cfg), StreamingBackend)
        with self.assertRaisesRegex(ValueError, "GeminiAPIKey"):
            choose_backend(BridgeConfig(backend="gemini"))

    def test_voice_profile_resolution(self) -> None:
        self.assertEqual(voice_profile_for("Imperial", "male"), "ob_imperial_m")
        self.assertEqual(voice_profile_for("Breton", "female"), "ob_imperial_f")
        self.assertEqual(voice_profile_for("Dark Elf", "male"), "ob_highelf_m")
        self.assertEqual(voice_profile_for("Khajiit", "female"), "ob_argonian_f")
        self.assertEqual(voice_profile_for("Orc", "male"), "ob_nord_m")
        self.assertEqual(voice_profile_for("Imperial", "male", npc_name="Sheogorath"), "ob_sheogorath_m")

    def test_hearing_awareness_and_addressee_resolution(self) -> None:
        settings = SceneSettings()
        tracker = AwarenessTracker(settings)
        player = Player(pos=(0.0, 0.0, 0.0), heading=0.0)
        guard = Actor(ref="00010001", name="Captain Lex", race="Imperial", sex="male", pos=(0.0, 200.0, 0.0), cell="00001000", guard=True, player_detection=Detection(3, True))
        sneak_npc = Actor(ref="00010002", name="Baurus", race="Redguard", sex="male", pos=(250.0, 0.0, 0.0), cell="00001000", player_detection=Detection(1, False))
        far_npc = Actor(ref="00010003", name="Jauffre", race="Breton", sex="male", pos=(0.0, 700.0, 0.0), cell="00001000", player_detection=Detection(3, True))
        world = World(game_days=1.5, cell=Cell(id="00001000", name="Weynon Priory", interior=True), player=player, actors=(guard, sneak_npc, far_npc))
        tracker.observe(world, 10.0)

        hearers = player_hearers(world, "normal", settings, tracker, 10.0)
        by_ref = {h.actor.ref: h for h in hearers}
        self.assertEqual(by_ref["00010001"].band, WORDS)
        self.assertEqual(by_ref["00010001"].awareness, SEES)
        self.assertEqual(by_ref["00010002"].band, WORDS)
        self.assertEqual(by_ref["00010002"].awareness, UNSEEN)
        self.assertEqual(by_ref["00010003"].band, VOICES)

        addr = resolve_addressees("Hey Baurus, watch the door!", hearers, player, "", settings)
        self.assertIsNotNone(addr)
        self.assertEqual(addr.addressed[0].actor.ref, "00010002")
        self.assertEqual(addr.reason, "name")

    def test_player_hearing_radius_can_be_checked_at_the_admitted_loudness(self) -> None:
        settings = SceneSettings()
        world = World(
            game_days=1.0,
            cell=Cell(id="00001000", name="Market District", interior=False),
            player=Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0)),
            actors=(Actor(
                ref="00037FF9",
                name="Agronak gro-Malog",
                race="Orc",
                sex="male",
                pos=(1100.0, 0.0, 0.0),
                player_detection=Detection(state=3, los=True),
            ),),
        )

        self.assertIsNone(player_hears_npc(world, world.actors[0], settings))
        self.assertEqual(player_hears_npc(world, world.actors[0], settings, "raised"), WORDS)

    def test_outdoor_normal_distance_and_addressee_title_facing_rules(self) -> None:
        settings = SceneSettings()
        tracker = AwarenessTracker(settings)
        player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0)
        boldon = Actor(ref="0002ECB2", name="Boldon", pos=(0.0, -150.0, 0.0), player_detection=Detection(3, True))
        tavia = Actor(ref="0002ECB3", name="Tavia", pos=(0.0, 140.0, 0.0), player_detection=Detection(3, True))
        unseen_guard = Actor(ref="000700E4", name="Legion Forester", pos=(0.0, 300.0, 0.0), guard=True, player_detection=Detection(0, False))
        far_out = Actor(ref="00029999", name="Far Traveler", pos=(1100.0, 0.0, 0.0), player_detection=Detection(3, True))
        occluded_voice = Actor(ref="00029998", name="Hill Walker", pos=(420.0, 0.0, 0.0), player_detection=Detection(0, False))
        occluded_silent = Actor(ref="00029997", name="Distant Walker", pos=(500.0, 0.0, 0.0), player_detection=Detection(0, False))
        world = World(
            game_days=1.0,
            cell=Cell(id="0000DB86", name="Kvatch Encampment", interior=False),
            player=player,
            actors=(boldon, tavia, unseen_guard, far_out, occluded_voice, occluded_silent),
        )
        tracker.observe(world, 10.0)
        hearers = player_hearers(world, "normal", settings, tracker, 10.0)
        by_ref = {h.actor.ref: h for h in hearers}
        self.assertNotIn(far_out.ref, by_ref)
        self.assertEqual(by_ref[occluded_voice.ref].band, VOICES)
        self.assertNotIn(occluded_silent.ref, by_ref)

        # Facing away from both (heading=90), asking about "guards" in third-person plural
        # must not hijack to an unseen guard over last-speaker (Boldon).
        side_player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=90.0)
        addr = resolve_addressees("Where are the guards?", hearers, side_player, boldon.ref, settings)
        self.assertIsNotNone(addr)
        self.assertEqual(addr.addressed[0].actor.ref, boldon.ref)
        self.assertEqual(addr.reason, "last-speaker")

        # Turning to face Tavia (+Y, heading=0) overrides Boldon standing behind (-Y).
        addr_turn = resolve_addressees("What happened here?", hearers, player, boldon.ref, settings)
        self.assertIsNotNone(addr_turn)
        self.assertEqual(addr_turn.addressed[0].actor.ref, tavia.ref)
        self.assertEqual(addr_turn.reason, "facing")

    def test_open_face_to_face_and_recently_seen_player_stays_visible_while_stealth_is_preserved(self) -> None:
        settings = SceneSettings()
        tracker = AwarenessTracker(settings)
        open_player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0)

        # 1. Standing openly face-to-face with Noticed+LOS or a brief cache drop still counts as SEES.
        noticed_npc = Actor(ref="0002ECB9", name="Athrelor", pos=(0.0, 120.0, 0.0), player_detection=Detection(2, True))
        flickered_npc = Actor(ref="0002ECB2", name="Boldon", pos=(0.0, 120.0, 0.0), player_detection=Detection(1, False))
        crosshair_npc = Actor(ref="0002ECB3", name="Tavia", pos=(0.0, 350.0, 0.0), player_detection=Detection(1, False))
        self.assertEqual(tracker.state(noticed_npc, WORDS, open_player, 10.0), SEES)
        self.assertEqual(tracker.state(flickered_npc, WORDS, open_player, 10.0), SEES)
        aimed_player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0, crosshair=crosshair_npc.ref)
        self.assertEqual(tracker.state(crosshair_npc, WORDS, aimed_player, 10.0), SEES)

        # 2. Recently detected at t=10 then flickering to Detection(1, False) at gap=240 stays SEES when not sneaking.
        seen_cell = Cell(id="0000DB86", name="Kvatch Encampment", interior=False)
        seen_athrelor = Actor(ref="0002ECB9", name="Athrelor", pos=(0.0, 240.0, 0.0), player_detection=Detection(3, True))
        tracker.observe(World(game_days=1.0, cell=seen_cell, player=open_player, actors=(seen_athrelor,)), 10.0)
        flicker_athrelor = Actor(ref="0002ECB9", name="Athrelor", pos=(0.0, 240.0, 0.0), player_detection=Detection(1, False))
        self.assertEqual(tracker.state(flicker_athrelor, WORDS, open_player, 15.0), SEES)

        # 3. Sneaking, invisible, or high chameleon hides the player even face-to-face unless detected.
        fresh_tracker = AwarenessTracker(settings)
        sneak_player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0, sneaking=True)
        invis_player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0, invisibility=1.0)
        cham_player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0, chameleon=85.0)
        self.assertEqual(fresh_tracker.state(flickered_npc, WORDS, sneak_player, 10.0), UNSEEN)
        self.assertEqual(fresh_tracker.state(noticed_npc, WORDS, invis_player, 10.0), UNSEEN)
        self.assertEqual(fresh_tracker.state(noticed_npc, WORDS, cham_player, 10.0), UNSEEN)
        self.assertEqual(tracker.state(flicker_athrelor, WORDS, sneak_player, 15.0), RECENT)

    def test_speak_hotkey_prefers_npc_in_front_over_recent_speaker_behind(self) -> None:
        from dataclasses import replace
        from oblivion_bridge.scene import SceneEngine

        engine = SceneEngine(BridgeConfig(
            root=ROOT, memory_dir=self.tmp / "speak", world_knowledge_path=self.tmp / "wk.txt",
        ), lambda _: None)
        self.addCleanup(engine.stop)
        cell = Cell(id="00001000", name="Olav's Tap and Tack", interior=True)
        ongar = Actor(ref="00036285", name="Ongar", pos=(0, 140, 0), cell=cell.id,
                       player_detection=Detection(3, True))
        suurootan = Actor(ref="00036267", name="Suurootan", pos=(0, -70, 0), cell=cell.id,
                          player_detection=Detection(3, True))
        world = World(game_days=1.0, cell=cell, player=Player(heading=0), actors=(suurootan, ongar))
        engine._last_speaker_ref = suurootan.ref
        engine._last_speaker_at = 99
        self.assertEqual(engine._speak_listener(world, 100), ongar)
        target = replace(world, player=replace(world.player, crosshair=suurootan.ref))
        self.assertEqual(engine._speak_listener(target, 100), suurootan)

    def test_player_voice_profile_resolution(self) -> None:
        self.assertEqual(Player(race="Dark Elf", sex="male").voice_profile, "ob_highelf_m")
        self.assertEqual(Player(race="Breton", sex="female").voice_profile, "ob_imperial_f")
        self.assertEqual(Player(race="Ohmes", voice_race="Nord", sex="male").voice_profile, "ob_nord_m")

    def test_speak_hotkey_emits_voiced_player_say_before_npc_reply(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        cell = Cell(id="00001000", name="Olav's Tap and Tack", interior=True)
        ongar = Actor(
            ref="00036285", name="Ongar", race="Nord", sex="male",
            pos=(0, 120, 0), cell=cell.id, player_detection=Detection(3, True),
        )
        world = World(
            game_days=1.0, cell=cell,
            player=Player(ref="00000014", name="Booska", race="Dark Elf", sex="male", heading=0),
            actors=(ongar,),
        )
        backend = FakeStreamingBackend([
            "Booska: Quiet night in Bruma.",
            "Ongar: Too quiet if you ask me.",
        ])
        emitted: list[dict[str, object]] = []
        engine = SceneEngine(BridgeConfig(
            root=ROOT, memory_dir=self.tmp / "speak_voiced", world_knowledge_path=self.tmp / "speak_voiced_wk.txt",
        ), emitted.append, backend_factory=lambda: backend)
        self.addCleanup(engine.stop)
        engine.world = world
        engine._last_speaker_ref = ongar.ref
        engine._last_speaker_at = 99.0

        with mock.patch("oblivion_bridge.scene.console.feed") as feed:
            engine.handle_message({"type": "hotkey", "key": "describe"})
            self.assertTrue(engine.worker.wait_idle(3.0))

        say_msgs = [m for m in emitted if m.get("type") == "say"]
        self.assertEqual(len(say_msgs), 2)
        player_say, npc_say = say_msgs[0], say_msgs[1]
        self.assertEqual(player_say["speaker"], "00000014")
        self.assertEqual(player_say["listener"], ongar.ref)
        self.assertEqual(player_say["voice_profile"], "ob_highelf_m")
        self.assertEqual(npc_say["speaker"], ongar.ref)
        self.assertEqual((player_say["scene"], player_say["gen"]), (npc_say["scene"], npc_say["gen"]))

        with mock.patch("oblivion_bridge.scene.console.feed") as feed:
            engine.handle_message({
                "type": "said", "line_id": player_say["line_id"],
                "scene": player_say["scene"], "gen": player_say["gen"],
                "started": True, "seconds": 2.0,
            })
        feed.assert_any_call('Booska (normal): "Quiet night in Bruma."', "player")
        self.assertEqual(engine._last_speaker_ref, ongar.ref)

    def test_speak_hotkey_alone_emits_solo_voiced_player_say(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        cell = Cell(id="00001000", name="Wilds", interior=False)
        world = World(
            game_days=1.0, cell=cell,
            player=Player(ref="00000014", name="Booska", race="Dark Elf", sex="male", heading=0),
            actors=(),
        )
        backend = FakeStreamingBackend(["Booska: Long road back to Bruma."])
        emitted: list[dict[str, object]] = []
        engine = SceneEngine(BridgeConfig(
            root=ROOT, memory_dir=self.tmp / "speak_solo", world_knowledge_path=self.tmp / "speak_solo_wk.txt",
        ), emitted.append, backend_factory=lambda: backend)
        self.addCleanup(engine.stop)
        engine.world = world

        engine.handle_message({"type": "hotkey", "key": "describe"})
        self.assertTrue(engine.worker.wait_idle(3.0))

        say_msgs = [m for m in emitted if m.get("type") == "say"]
        self.assertEqual(len(say_msgs), 1)
        self.assertEqual(say_msgs[0]["speaker"], "00000014")
        self.assertEqual(say_msgs[0]["listener"], "")
        self.assertEqual(say_msgs[0]["voice_profile"], "ob_highelf_m")

        with mock.patch("oblivion_bridge.scene.console.feed") as feed:
            engine.handle_message({"type": "said", "line_id": say_msgs[0]["line_id"], "started": True, "seconds": 1.8})
        feed.assert_any_call('Booska: "Long road back to Bruma."', "player")

    def test_micro_tags_and_streaming_parser_security(self) -> None:
        cleaned, acts, reqs, offs = parse_micro_tags("Take these coins. [DISP:+10] [GIVE:septims 25] [QUEST:Lost Ring|Find the silver ring]")
        self.assertEqual(cleaned, "Take these coins.")
        self.assertEqual([a["action_type"] for a in acts], ["ModDisposition", "OrganicQuest"])
        self.assertEqual(offs, [{"item": "0000000F", "count": 25}])
        self.assertEqual(reqs, [])
        self.assertEqual(validate_action({"action_type": "RunScriptLine"})[0], "None")

        parser = SpeakerParser({"00010001": "Jauffre"}, "Hero", default_speaker="00010001")
        events = []
        # Stream split right across a micro-tag to ensure partial tags never leak into Spoken text.
        for chunk in ("Jauffre: Hold steady, friend. ", "[DISP:", "+8] [AI:FO", "LLOW]\nHero: I will!"):
            events.extend(parser.feed(chunk))
        events.extend(parser.finish())
        spoken = [e for e in events if isinstance(e, Spoken)]
        actions = [e for e in events if isinstance(e, ActionRequest)]
        self.assertEqual([s.text for s in spoken], ["Hold steady, friend."])
        self.assertEqual({a.action_type for a in actions}, {"ModDisposition", "AIFollow"})
        self.assertEqual(parser.stop_reason, "spoke-as-player")

    def test_radiant_scheduler_selects_mutual_idle_pair(self) -> None:
        player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0))
        a = Actor(
            ref="00000001",
            name="A",
            pos=(100.0, 0.0, 0.0),
            player_detection=Detection(state=3, los=True),
            sees={"00000002": Detection(state=3, los=True)},
        )
        b = Actor(
            ref="00000002",
            name="B",
            pos=(200.0, 0.0, 0.0),
            player_detection=Detection(state=3, los=True),
            sees={"00000001": Detection(state=3, los=True)},
        )
        world = World(
            game_days=1.0,
            cell=Cell(id="00000836", name="Test District", interior=False),
            player=player,
            actors=(a, b),
        )
        scheduler = RadiantScheduler(SceneSettings(), random.Random(7))

        group = scheduler.pick(world, set(), 100.0, force=True)

        self.assertEqual([actor.ref for actor in group], ["00000001", "00000002"])

    def test_radiant_scheduler_does_not_require_sparse_npc_detection_records(self) -> None:
        # Oblivion often omits idle NPC-to-NPC entries from HighProcess's
        # detection list.  Nearby audible actors must still be able to talk.
        player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0))
        a = Actor(
            ref="00000001",
            name="A",
            pos=(100.0, 0.0, 0.0),
            player_detection=Detection(state=3, los=True),
        )
        b = Actor(
            ref="00000002",
            name="B",
            pos=(200.0, 0.0, 0.0),
            player_detection=Detection(state=3, los=True),
        )
        world = World(
            game_days=1.0,
            cell=Cell(id="00000836", name="Test District", interior=False),
            player=player,
            actors=(a, b),
        )
        scheduler = RadiantScheduler(SceneSettings(), random.Random(7))

        group = scheduler.pick(world, set(), 100.0, force=True)

        self.assertEqual({actor.ref for actor in group}, {"00000001", "00000002"})

    def test_forced_radiant_talk_uses_scene_separation_radius(self) -> None:
        player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0))
        actors = (
            Actor(ref="00000001", name="A", pos=(100.0, 0.0, 0.0), player_detection=Detection(state=3, los=True)),
            Actor(ref="00000002", name="B", pos=(800.0, 0.0, 0.0), player_detection=Detection(state=3, los=True)),
        )
        world = World(
            game_days=1.0,
            cell=Cell(id="00000836", name="Test District", interior=False),
            player=player,
            actors=actors,
        )
        scheduler = RadiantScheduler(SceneSettings(), random.Random(7))

        group = scheduler.pick(world, set(), 100.0, force=True)

        self.assertEqual({actor.ref for actor in group}, {"00000001", "00000002"})

    def test_radiant_scheduler_falls_back_to_rendezvous_radius(self) -> None:
        player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0))
        actors = (
            Actor(ref="00000001", name="A", pos=(100.0, 0.0, 0.0), player_detection=Detection(state=3, los=True)),
            Actor(ref="00000002", name="B", pos=(800.0, 0.0, 0.0), player_detection=Detection(state=3, los=True)),
        )
        world = World(
            game_days=1.0,
            cell=Cell(id="00000836", name="Test District", interior=False),
            player=player,
            actors=actors,
        )
        scheduler = RadiantScheduler(SceneSettings(), random.Random(7))

        group = scheduler.pick(world, set(), 100.0)

        self.assertEqual({actor.ref for actor in group}, {"00000001", "00000002"})

    def test_ambient_bark_is_written_to_live_console(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        actor = Actor(ref="00000001", name="Severius Atius", race="Imperial", sex="male")
        world = World(
            game_days=1.0,
            cell=Cell(id="00000836", name="Test District", interior=False),
            player=Player(ref="00000014", name="Booska"),
            actors=(actor,),
        )
        backend = FakeStreamingBackend(["Severius Atius: The market is lively today."])
        config = BridgeConfig(
            root=ROOT,
            memory_dir=self.tmp / "ambient_console_mem",
            world_knowledge_path=self.tmp / "ambient_console_wk.txt",
        )
        emitted: list[dict[str, object]] = []
        engine = SceneEngine(config, emitted.append, backend_factory=lambda: backend)
        self.addCleanup(engine.stop)

        with mock.patch("oblivion_bridge.scene.console.feed") as feed:
            self.assertTrue(engine._start_ambient_bark(world, 100.0, forced_actor=actor))
            self.assertTrue(engine.worker.wait_idle(3.0))
            self.assertFalse(
                any(call.args and str(call.args[0]).startswith("[Bark]") for call in feed.call_args_list),
            )
            say_msgs = [m for m in emitted if m.get("type") == "say"]
            self.assertEqual(len(say_msgs), 1)
            engine.handle_message(
                {"type": "said", "line_id": say_msgs[0]["line_id"], "started": True, "seconds": 2.0}
            )

        feed.assert_any_call("[Bark] Severius Atius: The market is lively today.", "npc")

    def test_speech_end_releases_capture_gate_without_transcript(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        config = BridgeConfig(
            root=ROOT,
            memory_dir=self.tmp / "speech_end_mem",
            world_knowledge_path=self.tmp / "speech_end_wk.txt",
        )
        engine = SceneEngine(config, lambda _: None, backend_factory=lambda: FakeStreamingBackend(["unused"]))
        self.addCleanup(engine.stop)

        engine.handle_message({"type": "speech_start"})
        self.assertTrue(engine.status_snapshot()["capturing"])
        engine.handle_message({"type": "speech_end"})
        self.assertFalse(engine.status_snapshot()["capturing"])

    def test_session_end_records_explicit_reason(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        config = BridgeConfig(
            root=ROOT,
            memory_dir=self.tmp / "session_end_mem",
            world_knowledge_path=self.tmp / "session_end_wk.txt",
        )
        engine = SceneEngine(config, lambda _: None, backend_factory=lambda: FakeStreamingBackend(["unused"]))
        self.addCleanup(engine.stop)

        engine.handle_message({"type": "session_end", "reason": "game_exit"})
        snapshot = engine.status_snapshot()
        self.assertEqual(snapshot["session_state"], "ended")
        self.assertEqual(snapshot["session_end_reason"], "game_exit")

    def test_status_reports_world_feed_and_pipeline_blockers(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        config = BridgeConfig(
            root=ROOT,
            memory_dir=self.tmp / "diagnostic_status_mem",
            world_knowledge_path=self.tmp / "diagnostic_status_wk.txt",
        )
        engine = SceneEngine(config, lambda _: None, backend_factory=lambda: FakeStreamingBackend(["unused"]))
        self.addCleanup(engine.stop)

        before = engine.status_snapshot()
        self.assertEqual(before["world_update_count"], 0)
        self.assertIn("waiting_for_world", before["pipeline_blockers"])

        engine.handle_message({
            "type": "world",
            "game_days": 1.0,
            "cell": {"id": "00000836", "name": "Test District", "interior": False},
            "player": {"ref": "00000014", "name": "Booska", "pos": [0, 0, 0]},
            "actors": [],
        })
        after = engine.status_snapshot()
        self.assertEqual(after["world_update_count"], 1)
        self.assertEqual(after["last_world_cell"], "Test District")
        self.assertNotIn("waiting_for_world", after["pipeline_blockers"])

    def test_idle_scene_prefers_radiant_four_to_one_when_both_are_eligible(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        config = BridgeConfig(
            root=ROOT,
            memory_dir=self.tmp / "idle_priority_mem",
            world_knowledge_path=self.tmp / "idle_priority_wk.txt",
        )
        engine = SceneEngine(config, lambda _: None, backend_factory=lambda: FakeStreamingBackend(["unused"]))
        self.addCleanup(engine.stop)
        group = [Actor(ref="00000001", name="A"), Actor(ref="00000002", name="B")]
        bark_actor = Actor(ref="00000003", name="C")
        world = World(
            game_days=1.0,
            cell=Cell(id="00000836", name="Test District", interior=False),
            player=Player(ref="00000014", name="Booska"),
            actors=(),
        )

        with (
            mock.patch.object(engine.scheduler, "due", return_value=True),
            mock.patch.object(engine.scheduler, "bark_due", return_value=False),
            mock.patch.object(engine.scheduler, "reschedule") as reschedule_radiant,
            mock.patch.object(engine.scheduler, "reschedule_bark") as reschedule_bark,
            mock.patch.object(engine._rng, "random", return_value=0.79),
            mock.patch.object(engine.scheduler, "pick", return_value=group),
            mock.patch.object(engine.scheduler, "pick_bark", return_value=bark_actor),
            mock.patch.object(engine, "_start_radiant", return_value=True) as start_radiant,
            mock.patch.object(engine, "_start_ambient_bark", return_value=True) as start_bark,
        ):
            engine._maybe_schedule_idle_work(world, 100.0)
            start_radiant.assert_called_once_with(world, 100.0, force=False, group=group)
            start_bark.assert_not_called()
            reschedule_bark.assert_not_called()
            reschedule_radiant.assert_not_called()

        with (
            mock.patch.object(engine.scheduler, "due", return_value=True),
            mock.patch.object(engine.scheduler, "bark_due", return_value=False),
            mock.patch.object(engine.scheduler, "reschedule") as reschedule_radiant,
            mock.patch.object(engine.scheduler, "reschedule_bark"),
            mock.patch.object(engine._rng, "random", return_value=0.81),
            mock.patch.object(engine.scheduler, "pick", return_value=group),
            mock.patch.object(engine.scheduler, "pick_bark", return_value=bark_actor),
            mock.patch.object(engine, "_start_radiant", return_value=True) as start_radiant,
            mock.patch.object(engine, "_start_ambient_bark", return_value=True) as start_bark,
        ):
            engine._maybe_schedule_idle_work(world, 200.0)
            start_bark.assert_called_once_with(world, 200.0, forced_actor=bark_actor)
            start_radiant.assert_not_called()
            reschedule_radiant.assert_called_once_with(200.0)

    def test_scheduler_player_cancels_radiant_and_background(self) -> None:
        slow = FakeStreamingBackend(["A: " + ("word " * 80), "B: Fast player answer."], chunk_delay=0.05)
        worker = ModelWorker(lambda: slow)
        self.addCleanup(worker.stop)

        rad_done = threading.Event()
        rad_cancelled = []
        player_done = threading.Event()
        player_chunks = []

        worker.submit(Job(
            kind=RADIANT, system="s", user="u", max_tokens=100, first_token_timeout=5, total_timeout=10,
            on_text=lambda _j, _p: True,
            on_end=lambda j, _e: (rad_cancelled.append(j.cancelled), rad_done.set()),
        ))
        time.sleep(0.06)
        worker.submit(Job(
            kind=PLAYER, system="s", user="u", max_tokens=100, first_token_timeout=5, total_timeout=10,
            on_text=lambda _j, p: (player_chunks.append(p), True)[1],
            on_end=lambda _j, _e: player_done.set(),
        ))
        self.assertTrue(rad_done.wait(3.0))
        self.assertTrue(player_done.wait(3.0))
        self.assertEqual(rad_cancelled, [True])
        self.assertIn("Fast player answer.", "".join(player_chunks))

    def test_sqlite_timelines_cosave_branching_and_cuts(self) -> None:
        store = MemoryStore(self.tmp / "mem")
        self.addCleanup(store.close)
        store.append("00023999", kind="said", speaker="Jauffre", speaker_ref="00023999", text="Day 1 line", scene=1, game_days=1.0)
        store.record_checkpoint("cp_day1", game_days=1.0)
        store.append("00023999", kind="said", speaker="Jauffre", speaker_ref="00023999", text="Day 3 future", scene=2, game_days=3.0)

        # Loading day 1 checkpoint after progressing to day 3 creates a clean child branch hiding day 3.
        branch = store.sync_checkpoint_load("cp_day1", game_days=1.0)
        self.assertTrue(branch["branched"])
        visible = store.recent("00023999", 10)
        self.assertEqual([r["text"] for r in visible], ["Day 1 line"])

        # Timeline cut hides abandoned future in the same timeline.
        store.append("00023999", kind="said", speaker="Jauffre", speaker_ref="00023999", text="Branch day 4", scene=3, game_days=4.0)
        store.cut(2.0)
        self.assertEqual([r["text"] for r in store.recent("00023999", 10)], ["Day 1 line"])

    def test_evolving_bio_state_is_timeline_scoped_and_inherited(self) -> None:
        store = MemoryStore(self.tmp / "bio_mem")
        self.addCleanup(store.close)
        store.set_context("playthrough", "main")
        first = store.set_evolving_bio_state(
            "FF00AA01",
            {"current_goals": ["keep the caravan moving"], "confidence": "inferred"},
            "Mara is careful and practical.",
            base_id="FF00AA00",
            display_name="Mara the Tinker",
            source="modded-evolving",
            game_days=3.0,
        )
        self.assertEqual(first["evolution_count"], 1)
        branch = store.create_timeline("Branch", parent_id="main", branch_game_days=3.0)
        inherited = store.get_evolving_bio_state("FF00AA01")
        self.assertIsNotNone(inherited)
        self.assertEqual(inherited["rendered_bio"], "Mara is careful and practical.")
        self.assertEqual(inherited["profile"]["current_goals"], ["keep the caravan moving"])

        store.set_evolving_bio_state(
            "FF00AA01",
            {"current_goals": ["find a safe road"], "confidence": "observed"},
            "Mara has grown more wary after the road turned dangerous.",
            base_id="FF00AA00",
            display_name="Mara the Tinker",
            source="modded-evolving",
            game_days=5.0,
        )
        current = store.get_evolving_bio_state("FF00AA01")
        self.assertEqual(current["evolution_count"], 1)
        self.assertEqual(current["profile"]["current_goals"], ["find a safe road"])
        self.assertEqual(current["timeline_id"], branch["timeline_id"])

    def test_evolving_bio_backend_stays_local_when_dialogue_backend_is_remote(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        cfg = BridgeConfig(
            root=ROOT,
            backend="gemini",
            gemini_api_key="test-only",
            model="qwen3-14b-local",
            memory_dir=self.tmp / "local_bio_backend",
        )
        engine = SceneEngine(cfg, lambda _: None)
        self.addCleanup(engine.stop)
        bio_backend = engine._bio_backend_factory()
        self.assertEqual(getattr(bio_backend, "kind", ""), "openai")
        self.assertEqual(getattr(bio_backend, "model", ""), "qwen3-14b-local")

    def test_canon_index_and_world_knowledge(self) -> None:
        canon = get_canon_index(ROOT)
        self.assertGreaterEqual(canon.count, 2400)
        jauffre = canon.lookup(name="Jauffre")
        self.assertIsNotNone(jauffre)
        self.assertEqual(jauffre["race"], "Breton")
        self.assertEqual(jauffre["voice_profile"], "ob_breton_m")
        self.assertTrue(jauffre["locations"])
        self.assertTrue(jauffre["canon_lines"])

        curated = get_curated_lore(ROOT)
        self.assertGreaterEqual(curated.count, 150)
        hits = curated.select(location="Imperial City Market District", factions=["Imperial Watch"], talk="Where is the Arena?", own_world=False)
        self.assertTrue(hits)

        notables = get_notable_bios(ROOT)
        self.assertGreaterEqual(notables.count, 100)
        self.assertTrue(notables.lookup("Brother Jauffre") or notables.lookup("Jauffre") or notables.lookup("Velus Hosidius"))

        actions_idx = get_action_lookup(ROOT)
        self.assertEqual(actions_idx.resolve_item("septims"), "0000000F")
        self.assertTrue(len(actions_idx.resolve_item("Iron Sword")) == 8)
        self.assertTrue(bool(actions_idx.resolve_spell("Flare")))
        self.assertTrue(bool(actions_idx.resolve_faction("Fighters Guild")))

        wk = WorldKnowledgeStore(self.tmp / "world_knowledge.txt")
        state = wk.save("[on, replace]\nCyrodiil is under martial law.")
        self.assertTrue(state.enabled)
        self.assertEqual(state.mode, "replace")
        self.assertIn("martial law", state.text)

    def test_generic_npc_deterministic_naming_and_kv_sessions(self) -> None:
        self.assertTrue(is_generic_name("Imperial Watch"))
        self.assertFalse(is_generic_name("Jauffre"))
        n1 = assign_unique_name("00099901", "Imperial Watch", "Imperial", "male")
        n2 = assign_unique_name("00099901", "Imperial Watch", "Imperial", "male")
        self.assertEqual(n1, n2)
        self.assertNotEqual(n1, "Imperial Watch")

        sessions = ConversationSessions(max_turns=4)
        s1, first1, d1 = sessions.open_or_continue("k", "FIXED SYSTEM", TurnSnapshot(cell_name="Anvil", disposition=50))
        self.assertTrue(first1)
        self.assertEqual(d1, "")
        sessions.commit_turn("k", "Hello", "Guard: Well met.")
        s2, first2, d2 = sessions.open_or_continue("k", "DIFFERENT SYSTEM IGNORED", TurnSnapshot(cell_name="Skingrad", disposition=70))
        self.assertFalse(first2)
        self.assertEqual(s2.system_prompt, "FIXED SYSTEM")
        self.assertIn("Skingrad", d2)
        self.assertIn("70/100", d2)

    def test_end_to_end_ndjson_bridge_and_web_panel(self) -> None:
        npc_mind_patch = mock.patch("oblivion_bridge.npc_mind.mind", return_value=None)
        npc_mind_patch.start()
        self.addCleanup(npc_mind_patch.stop)
        fake = FakeStreamingBackend([
            "Jauffre: Welcome to Weynon Priory, traveler. [DISP:+5] [GIVE:gold 10]",
            "Weynon Priory stands quiet under the late morning sun.",
            "Jauffre: Ah, step closer friend. What brings you to the priory?",
        ])
        cfg = BridgeConfig(
            root=ROOT,
            port=0,
            web_panel_enabled=True,
            web_panel_port=0,
            memory_dir=self.tmp / "mem_e2e",
            world_knowledge_path=self.tmp / "wk.txt",
            actions_enabled=True,
        )
        server = BridgeServer(cfg, backend_factory=lambda: fake, start_web_panel=True)
        port, web_port = server.start_background()
        self.addCleanup(server.stop)

        # 1) Health + smoke_test do not pollute memory.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(b'{"health":"OblivionAIChat"}\n')
            health = json.loads(c.recv(4096).decode("utf-8").splitlines()[0])
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["version"], 2)

        # 2) Persistent plugin client round-trip (hello -> world -> heard -> said -> hotkey Y -> hotkey O).
        received: list[dict[str, object]] = []
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.settimeout(0.2)

            def send_msg(obj):
                sock.sendall((json.dumps(obj) + "\n").encode("utf-8"))

            def drain(seconds=0.8):
                end = time.monotonic() + seconds
                buf = b""
                while time.monotonic() < end:
                    try:
                        chunk = sock.recv(8192)
                        if not chunk:
                            break
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            received.append(json.loads(line.decode("utf-8")))
                    except socket.timeout:
                        if any(m.get("type") == "say" for m in received):
                            pass

            send_msg({"type": "hello", "plugin_version": 2, "player": {"ref": "00000014", "name": "Hero", "race": "Imperial", "sex": "male"}})
            send_msg({
                "type": "world", "game_days": 2.5, "game_hour": 10.5, "weather": "Clear",
                "cell": {"id": "00001000", "name": "Weynon Priory", "interior": True},
                "player": {
                    "ref": "00000014", "pos": [0, 0, 0], "heading": 0, "menu_open": False,
                    "armor_rating_source": "engine", "armor_rating": 27,
                },
                "actors": [{
                    "ref": "00023999", "base": "00023999", "name": "Jauffre", "race": "Breton", "sex": "male",
                    "pos": [0, 120, 0], "cell": "00001000", "player_detection": {"state": 3, "los": True},
                }],
            })
            time.sleep(0.05)
            send_msg({"type": "heard", "loudness": "normal", "db": -22.0, "text": "Hello Jauffre!"})
            self.assertTrue(wait_until(lambda: (drain(0.15) is None) and any(m.get("type") == "say" for m in received), 4.0))

            say_msg = next(m for m in received if m.get("type") == "say")
            self.assertEqual(say_msg["speaker"], "00023999")
            self.assertEqual(say_msg["voice_profile"], "ob_breton_m")
            self.assertIn("Welcome to Weynon Priory", say_msg["text"])
            self.assertTrue(any(m.get("type") == "action" and m.get("action_type") == "ModDisposition" for m in received))

            # Acknowledge line spoken and accept the gold offer via [Y] hotkey.
            send_msg({"type": "said", "line_id": say_msg["line_id"], "scene": say_msg["scene"], "gen": say_msg["gen"], "started": True, "seconds": 2.0})
            send_msg({"type": "hotkey", "key": "accept"})
            send_msg({"type": "hotkey", "key": "describe"})
            self.assertTrue(wait_until(lambda: (drain(0.15) is None) and any(m.get("action_type") == "AddItem" for m in received), 3.0))

            # [K] Talk hotkey toggles off active scene with same NPC, then starts a fresh greeted scene + enables mic.
            send_msg({"type": "hotkey", "key": "talk", "target": "00023999"})
            self.assertTrue(wait_until(lambda: (drain(0.1) is None) and any(m.get("type") == "cancel" for m in received), 2.0))
            send_msg({"type": "hotkey", "key": "talk", "target": "00023999"})
            self.assertTrue(wait_until(lambda: (drain(0.15) is None) and any(m.get("type") == "mic_set" and m.get("enabled") is True for m in received), 3.0))
            self.assertTrue(wait_until(lambda: (drain(0.15) is None) and sum(1 for m in received if m.get("type") == "say") >= 2, 3.0))

        # 3) Web Control Panel REST API checks (even with fake HTTP_PROXY set!).
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9"}):
            with urlopen_local(f"http://127.0.0.1:{web_port}/api/status", timeout=3) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(st["service"], "OblivionAIChat")
                self.assertGreaterEqual(st["canon_npc_count"], 2400)
                self.assertEqual(st["player"]["weapon_out"], False)
                self.assertEqual(st["player"]["armor_rating"], 27)
            with urlopen_local(f"http://127.0.0.1:{web_port}/api/npcs?q=Jauffre", timeout=3) as resp:
                npcs = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(any(item["name"] == "Jauffre" for item in npcs["items"]))
            with urlopen_local(f"http://127.0.0.1:{web_port}/api/timelines", timeout=3) as resp:
                tls = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(len(tls["timelines"]) >= 1)
            with urlopen_local(f"http://127.0.0.1:{web_port}/api/diagnostics", timeout=3) as resp:
                diag = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(diag["canon_count"], 2400)

    def test_unarmed_never_triggers_weapon_drawn_and_cyrodiil_tracking(self) -> None:
        from oblivion_bridge.cyrodiil_tracking import (
            WorldEventsEngine,
            compare_armour,
            describe_actor_activity,
            describe_ago,
            describe_player_seen,
        )
        from oblivion_bridge.models import Actor, Player, parse_world

        raw_unarmed = {
            "type": "world",
            "game_days": 5.5,
            "game_hour": 14.0,
            "game_day": 27,
            "game_month": 7,
            "cell": {"id": "00001001", "name": "Imperial City Waterfront", "interior": False},
            "world_state": {
                "quests": {"MQ05": {"stage": 100, "completed": True, "name": "Path of Dawn"}},
                "globals": {"KvatchDestroyed": 1.0},
            },
            "player": {
                "ref": "00000014",
                "name": "Booska",
                "race": "Imperial",
                "sex": "male",
                "level": 3,
                "weapon_out": False,
                "fists_out": True,
                "armor_rating": 0,
                "equipment_detailed": [{"name": "Sack Cloth Shirt", "kind": "clothing"}],
                "factions_detailed": [{"name": "Blades", "rank": 0, "rank_title": "Novice"}],
            },
            "actors": [
                {
                    "ref": "00092D8C",
                    "base": "00092B06",
                    "name": "Imperial Watch",
                    "race": "Imperial",
                    "sex": "male",
                    "class": "Guard",
                    "reading": True,
                    "used_item": "A Brief History of the Empire",
                    "equipment_detailed": [
                        {"name": "Imperial Watch Cuirass", "kind": "heavy armor"},
                        {"name": "Silver Longsword", "kind": "one-handed blade"},
                    ],
                }
            ],
        }
        w = parse_world(raw_unarmed, Player())
        self.assertFalse(w.player.weapon_out)
        self.assertTrue(w.player.fists_out)
        seen_lines = " ".join(describe_player_seen(w.player))
        self.assertNotIn("weapon drawn", seen_lines.lower())
        self.assertIn("bare fists", seen_lines.lower())

        guard = w.actors[0]
        self.assertIn("reading a book", describe_actor_activity(guard))
        armour_note = compare_armour(guard, w.player)
        self.assertIn("heavy armour", armour_note)
        self.assertIn("no armour", armour_note)
        self.assertEqual(describe_ago(5.5, 4.2), "yesterday")

        we = WorldEventsEngine(ROOT / "Data" / "cyrodiil_knowledge" / "quest_events.toml")
        known, _hidden, seen_map, changed = we.known_by(
            actor=guard,
            location="Imperial City",
            canon=None,
            world_state=w.world_state,
            game_days=5.5,
        )
        self.assertTrue(changed)
        self.assertIsInstance(seen_map, dict)
        self.assertGreaterEqual(len(known), 2)
        self.assertTrue(any("Kvatch has been destroyed" in ev.fact for ev in known))

    def test_memory_multiworld_migration_and_met_npc_browser_lookup(self) -> None:
        import sqlite3
        from oblivion_bridge.config import BridgeConfig
        from oblivion_bridge.scene import SceneEngine
        from oblivion_bridge.web_panel import WebPanelServer
        from oblivion_bridge.http_local import urlopen_local

        mem_dir = self.tmp / "legacy_mem"
        mem_dir.mkdir(parents=True, exist_ok=True)
        db_file = mem_dir / "oblivion_ai.db"
        # Seed a legacy database matching the v1 PK(timeline_id) quirk + cyrodiil_1234abcd data.
        conn = sqlite3.connect(str(db_file))
        conn.executescript(
            """
            CREATE TABLE timelines (
                timeline_id TEXT PRIMARY KEY,
                world_id TEXT NOT NULL,
                parent_id TEXT NOT NULL DEFAULT '',
                label TEXT NOT NULL DEFAULT 'Main Timeline',
                branch_game_days REAL NOT NULL DEFAULT 0.0,
                created_at REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                world_id TEXT NOT NULL,
                timeline_id TEXT NOT NULL,
                save_slot TEXT NOT NULL DEFAULT '',
                label TEXT NOT NULL DEFAULT '',
                game_days REAL NOT NULL DEFAULT 0.0,
                created_at REAL NOT NULL
            );
            CREATE TABLE npc_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                world_id TEXT NOT NULL,
                timeline_id TEXT NOT NULL,
                npc_key TEXT NOT NULL,
                t REAL NOT NULL,
                game_days REAL NOT NULL,
                scene INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL,
                speaker TEXT NOT NULL DEFAULT '',
                speaker_ref TEXT NOT NULL DEFAULT '',
                text TEXT
            );
            CREATE TABLE generated_names (
                world_id TEXT NOT NULL,
                timeline_id TEXT NOT NULL,
                ref_id TEXT NOT NULL,
                base_id TEXT NOT NULL DEFAULT '',
                assigned_name TEXT NOT NULL,
                race TEXT NOT NULL DEFAULT '',
                sex TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                PRIMARY KEY (world_id, timeline_id, ref_id)
            );
            INSERT INTO timelines VALUES ('main', 'default', '', 'Main Timeline', 0.0, 100.0, 1);
            INSERT INTO checkpoints VALUES ('cp_abc123', 'cyrodiil_1234abcd', 'main', '', 'Save 1', 1.25, 200.0);
            INSERT INTO generated_names VALUES ('cyrodiil_1234abcd', 'main', '00092D8C', '00092B06', 'Valerius Platorius', 'Imperial', 'male', 201.0);
            INSERT INTO npc_events (world_id, timeline_id, npc_key, t, game_days, scene, kind, speaker, speaker_ref, text)
            VALUES ('cyrodiil_1234abcd', 'main', '00092D8C', 202.0, 1.25, 1, 'said', 'Valerius Platorius', '00092D8C', 'Move along, citizen.');
            """
        )
        conn.commit()
        conn.close()

        cfg = BridgeConfig(
            root=ROOT,
            web_panel_enabled=True,
            web_panel_port=0,
            memory_dir=mem_dir,
            world_knowledge_path=self.tmp / "wk_mig.txt",
        )
        engine = SceneEngine(cfg, lambda _: None)
        panel = WebPanelServer(engine, "127.0.0.1", 0)
        port = panel.start()
        self.addCleanup(panel.stop)
        self.addCleanup(engine.stop)

        self.assertEqual(engine.memory.active_world_id, "cyrodiil_1234abcd")
        with urlopen_local(f"http://127.0.0.1:{port}/api/timelines", timeout=3) as resp:
            tl_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(tl_data["timelines"][0]["world_id"], "cyrodiil_1234abcd")
            self.assertEqual(tl_data["timelines"][0]["event_count"], 1)
            self.assertEqual(tl_data["timelines"][0]["checkpoints"][0]["checkpoint_id"], "cp_abc123")
        with urlopen_local(f"http://127.0.0.1:{port}/api/npcs?q=Valerius", timeout=3) as resp:
            npc_list = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(npc_list["total"], 1)
            self.assertEqual(npc_list["items"][0]["form_id"], "00092D8C")
            self.assertEqual(npc_list["items"][0]["name"], "Valerius Platorius")
        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/00092D8C", timeout=3) as resp:
            profile = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(profile["display_name"], "Valerius Platorius")
            self.assertEqual(profile["meta"]["base_id"], "00092B06")
            self.assertEqual(len(profile["recent_memories"]), 1)
            self.assertTrue(profile.get("agenda"))
        with urlopen_local(f"http://127.0.0.1:{port}/api/world", timeout=3) as resp:
            world_data = json.loads(resp.read().decode("utf-8"))
            self.assertIn("factions", world_data)

    def test_lore_quest_until_expertise_world_knowledge_and_narration_filter(self) -> None:
        from oblivion_bridge.cyrodiil_tracking import WorldEventsEngine, filter_world_facts, SettingProfile
        from oblivion_bridge.lore import CuratedLoreLibrary, WorldKnowledgeStore
        from oblivion_bridge.models import Actor
        from oblivion_bridge.sentences import SpeakerParser, is_narration

        # 1) Quest `until` / `quest` gating on kvatch.toml
        lore = CuratedLoreLibrary(ROOT / "Data" / "cyrodiil_knowledge" / "lore")
        before = " ".join(lore.select(location="Cyrodiil", factions=(), talk="Kvatch Count Goldwine", world_state={"globals": {}}))
        self.assertIn("Ormellius Goldwine", before)
        self.assertNotIn("ruined city", before)
        after = " ".join(
            lore.select(
                location="Kvatch",
                factions=(),
                talk="Kvatch city destroyed Savlian Matius",
                world_state={"globals": {"KvatchDestroyed": 1.0}},
            )
        )
        self.assertIn("Kvatch has been destroyed", after)
        self.assertNotIn("Ormellius Goldwine", after)

        # 2) Expertise gating (`depth = specialist`, `area = magic`)
        non_mage = " ".join(
            lore.select(
                location="Chorrol",
                factions=(),
                talk="Alteration Conjuration Destruction spells",
                expertise_levels={"magic": 0},
            )
        )
        self.assertIn("six schools of magic", non_mage)
        self.assertNotIn("magic of changing the physical world", non_mage)
        mage = " ".join(
            lore.select(
                location="Chorrol",
                factions=("Mages Guild",),
                talk="Alteration Conjuration Destruction spells",
                expertise_levels={"magic": 2},
            )
        )
        self.assertIn("Alteration", mage)

        # 3) Numbered world_knowledge entries + covers() + hides_fact filtering
        wk = WorldKnowledgeStore.parse(
            "[on, replace] 1: The Empire is at peace and the Emperor lives.\n[off] 2: Ignored entry.\n"
        )
        self.assertTrue(wk.enabled)
        self.assertEqual(wk.mode, "replace")
        self.assertIn("Emperor lives", wk.text)
        self.assertNotIn("Ignored entry", wk.text)
        self.assertTrue(wk.covers(("emperor", "empire", "tamriel")))

        prof = SettingProfile.load(ROOT / "Data" / "cyrodiil_knowledge" / "setting_vanilla.toml")
        filtered = filter_world_facts(prof, {"Septim line seems to have ended"}, own_world=False)
        self.assertFalse(any("Septim line seems to have ended" in f for f in filtered))
        self.assertTrue(any("Nine Divines" in f for f in filtered))

        # 4) MQ11:done:40 stage list recognition in WorldEventsEngine
        we = WorldEventsEngine(ROOT / "Data" / "cyrodiil_knowledge" / "quest_events.toml")
        guard = Actor(ref="00092D8C", name="Valerius Platorius", class_name="Guard")
        known, _hid, _seen, _chg = we.known_by(
            actor=guard,
            location="Anvil",
            canon=None,
            world_state={"quests": {"MQ11": {"stage": 30, "done": [40], "completed": False}}},
            game_days=10.0,
        )
        self.assertTrue(any(e.id == "M8-anvil-gate-closed" for e in known))

        # 5) Un-asterisked narration stripping in SpeakerParser
        self.assertTrue(is_narration("Valerius nods slowly toward the traveler.", "Valerius Platorius"))
        self.assertFalse(is_narration("Keep your hands where I can see them.", "Valerius Platorius"))
        parser = SpeakerParser({"00092D8C": "Valerius Platorius"}, "Booska", default_speaker="00092D8C")
        evs = parser.feed("Valerius Platorius: Valerius narrows his eyes at the traveler. Move along, citizen.\n") + parser.finish()
        spoken_text = " ".join(e.text for e in evs if hasattr(e, "text"))
        self.assertNotIn("narrows his eyes", spoken_text)
        self.assertIn("Move along, citizen.", spoken_text)

    def test_npc_lookup_pagination_true_bios_and_factions_directory(self) -> None:
        from urllib.error import HTTPError
        from urllib.request import Request
        from oblivion_bridge.config import BridgeConfig
        from oblivion_bridge.http_local import urlopen_local
        from oblivion_bridge.lore import get_canon_index, get_notable_bios
        from oblivion_bridge.scene import SceneEngine
        from oblivion_bridge.web_panel import WebPanelServer

        canon = get_canon_index(ROOT)
        notable = get_notable_bios(ROOT)
        self.assertTrue(notable.lookup("Jakben, Earl of Imbel"))

        for name in ("Raminus Polus", "Rohssan", "Simplicia the Slow"):
            rec = canon.lookup(name=name)
            self.assertIsNotNone(rec, name)
            bio_txt = canon.format_bio(rec or {})
            self.assertTrue(bio_txt and name in bio_txt, bio_txt)

        multi_total, multi_rows = canon.search("Mages Guild Chorrol", limit=50, notable_bios=notable)
        self.assertGreaterEqual(multi_total, 1)
        self.assertTrue(any(r["name"] == "Teekeeus" for r in multi_rows))

        jauffre_total, jauffre_rows = canon.search("Jauffre", limit=10, notable_bios=notable)
        self.assertGreaterEqual(jauffre_total, 1)
        self.assertEqual(jauffre_rows[0]["name"], "Jauffre")

        all_canon_total, _ = canon.search("", limit=10)
        self.assertGreater(all_canon_total, 2000)

        cfg = BridgeConfig(
            root=ROOT,
            web_panel_enabled=True,
            web_panel_port=0,
            memory_dir=self.tmp / "panel_mem",
            world_knowledge_path=self.tmp / "panel_wk.txt",
        )
        engine = SceneEngine(cfg, lambda _: None)
        panel = WebPanelServer(engine, "127.0.0.1", 0)
        port = panel.start()
        self.addCleanup(panel.stop)
        self.addCleanup(engine.stop)

        with urlopen_local(f"http://127.0.0.1:{port}/api/npcs?filter=all&q=&limit=50&offset=0", timeout=3) as resp:
            page1 = json.loads(resp.read().decode("utf-8"))
        with urlopen_local(f"http://127.0.0.1:{port}/api/npcs?filter=all&q=&limit=50&offset=50", timeout=3) as resp:
            page2 = json.loads(resp.read().decode("utf-8"))
        self.assertGreater(page1["total"], 2000)
        self.assertEqual(len(page1["items"]), 50)
        self.assertEqual(len(page2["items"]), 50)
        ids1 = {it["form_id"] for it in page1["items"]}
        ids2 = {it["form_id"] for it in page2["items"]}
        self.assertTrue(ids1.isdisjoint(ids2))

        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/00023999", timeout=3) as resp:
            jauffre = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(jauffre["bio_source"], "curated")
        self.assertTrue(jauffre["effective_bio"])
        self.assertTrue(jauffre["canon_bio"])
        self.assertTrue(jauffre["notable_bio"])

        save_req = Request(
            f"http://127.0.0.1:{port}/api/npc/00023999/bio",
            data=json.dumps({"bio_text": "Custom player note for Jauffre."}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen_local(save_req, timeout=3) as resp:
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/00023999", timeout=3) as resp:
            jauffre_custom = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(jauffre_custom["bio_source"], "custom")
        self.assertEqual(jauffre_custom["effective_bio"], "Custom player note for Jauffre.")

        del_req = Request(
            f"http://127.0.0.1:{port}/api/npc/00023999/bio",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="DELETE",
        )
        with urlopen_local(del_req, timeout=3) as resp:
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/00023999", timeout=3) as resp:
            jauffre_reset = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(jauffre_reset["bio_source"], "curated")

        # Non-notable NPC should still expose a rich Oblivion.esm canon bio.
        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/0001C458", timeout=3) as resp:
            simplicia = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(simplicia["bio_source"], "canon")
        self.assertIn("Simplicia the Slow", simplicia["effective_bio"])
        self.assertTrue(simplicia["canon_bio"])

        with urlopen_local(f"http://127.0.0.1:{port}/api/world", timeout=3) as resp:
            world_major = json.loads(resp.read().decode("utf-8"))
        facs = world_major["factions"]
        self.assertEqual(len({f["form_id"] for f in facs}), len(facs))
        by_name = {f["name"]: f for f in facs}
        self.assertIn("Fighters Guild", by_name)
        self.assertIn("Mages Guild", by_name)
        self.assertTrue(by_name["Fighters Guild"]["ranks"])
        self.assertGreater(by_name["Fighters Guild"]["member_count"], 0)
        self.assertNotIn("Amantius Allectus Door Owners", by_name)

        with urlopen_local(f"http://127.0.0.1:{port}/api/world?all_factions=1", timeout=3) as resp:
            world_all = json.loads(resp.read().decode("utf-8"))
        self.assertGreater(len(world_all["factions"]), 400)
        self.assertEqual(len({f["form_id"] for f in world_all["factions"]}), len(world_all["factions"]))

        with self.assertRaises(HTTPError) as ctx:
            urlopen_local(f"http://127.0.0.1:{port}/api/legend", timeout=3)
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(json.loads(ctx.exception.read().decode("utf-8"))["error"], "not_found")

    def test_awake_sleep_package_label_and_unique_npc_dedup_bio_reset(self) -> None:
        from urllib.request import Request
        from oblivion_bridge.config import BridgeConfig
        from oblivion_bridge.cyrodiil_tracking import describe_actor_activity
        from oblivion_bridge.http_local import urlopen_local
        from oblivion_bridge.models import Actor
        from oblivion_bridge.scene import SceneEngine
        from oblivion_bridge.web_panel import WebPanelServer

        # 1) Awake NPC with sleep schedule package must NOT display "Sleeping".
        awake_sleep_pkg = Actor(
            ref="0001FB5A",
            base="0001FB57",
            name="Carwen",
            race="Wood Elf",
            sex="female",
            sleeping=False,
            package="sleep",
        )
        self.assertEqual(describe_actor_activity(awake_sleep_pkg, game_hour=10.4), "When the traveller came up to you, you were heading off to get some rest.")
        self.assertEqual(describe_actor_activity(awake_sleep_pkg, game_hour=22.0), "When the traveller came up to you, you were about to turn in for the night.")

        cfg = BridgeConfig(
            root=ROOT,
            web_panel_enabled=True,
            web_panel_port=0,
            memory_dir=self.tmp / "carwen_mem",
            world_knowledge_path=self.tmp / "carwen_wk.txt",
        )
        engine = SceneEngine(cfg, lambda _: None)
        panel = WebPanelServer(engine, "127.0.0.1", 0)
        port = panel.start()
        self.addCleanup(panel.stop)
        self.addCleanup(engine.stop)

        # Feed world snapshot containing awake Carwen (package=4=sleep, sleeping=False) and an actually sleeping NPC.
        engine.handle_message(
            {
                "type": "world",
                "game_days": 1.43,
                "game_hour": 10.4,
                "cell": {"id": "00000836", "name": "Imperial City, Market District", "interior": False},
                "player": {"ref": "00000014", "pos": [0, 0, 0]},
                "actors": [
                    {"ref": "0001FB5A", "base": "0001FB57", "name": "Carwen", "race": "Wood Elf", "sex": "female", "pos": [10, 0, 0], "sleeping": False, "package": 4},
                    {"ref": "0001C32D", "base": "0001C32B", "name": "Imperial Watch", "race": "Imperial", "sex": "male", "pos": [20, 0, 0], "sleeping": True, "package": 4},
                ],
            }
        )
        snap = engine.status_snapshot()
        by_ref = {a["ref"]: a for a in snap["nearby_actors"]}
        self.assertEqual(by_ref["0001FB5A"]["activity"], "Heading to bed")
        self.assertEqual(by_ref["0001C32D"]["activity"], "Sleeping")

        # 2) Unique live NPC (Carwen ref 0001FB5A, base 0001FB57) must appear once (not duplicated with base card).
        with urlopen_local(f"http://127.0.0.1:{port}/api/npcs?q=Carwen", timeout=3) as resp:
            carwen_list = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(carwen_list["total"], 1)
        self.assertEqual(carwen_list["items"][0]["form_id"], "0001FB5A")

        # 3) Resetting bio via RefID (0001FB5A) also clears AI-generated bio stored under BaseID (0001FB57).
        engine.memory.set_bio("0001FB57", "AI generated bio on base", base_id="0001FB57", display_name="Carwen", source="generated")
        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/0001FB5A", timeout=3) as resp:
            before_reset = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(before_reset["bio_source"], "generated")

        del_req = Request(
            f"http://127.0.0.1:{port}/api/npc/0001FB5A/bio",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="DELETE",
        )
        with urlopen_local(del_req, timeout=3) as resp:
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/0001FB5A", timeout=3) as resp:
            after_reset = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(after_reset["bio_source"], "canon")
        self.assertFalse(after_reset["has_custom_bio"])

    def test_generic_npc_crosshair_display_name_emission_and_hud_name(self) -> None:
        from oblivion_bridge.config import BridgeConfig
        from oblivion_bridge.http_local import urlopen_local
        from oblivion_bridge.name_generator import assign_unique_name
        from oblivion_bridge.scene import SceneEngine
        from oblivion_bridge.web_panel import WebPanelServer

        emitted: list[dict[str, object]] = []
        cfg = BridgeConfig(
            root=ROOT,
            web_panel_enabled=True,
            web_panel_port=0,
            memory_dir=self.tmp / "hud_name_mem",
            world_knowledge_path=self.tmp / "hud_name_wk.txt",
        )
        engine = SceneEngine(cfg, emitted.append)
        panel = WebPanelServer(engine, "127.0.0.1", 0)
        port = panel.start()
        self.addCleanup(panel.stop)
        self.addCleanup(engine.stop)

        world_msg = {
            "type": "world",
            "game_days": 1.43,
            "game_hour": 10.4,
            "cell": {"id": "00000836", "name": "Imperial City, Market District", "interior": False},
            "player": {"ref": "00000014", "pos": [0, 0, 0]},
            "actors": [
                {"ref": "00092D8C", "base": "00092B06", "name": "Imperial Watch", "race": "Imperial", "sex": "male", "pos": [10, 0, 0]},
                {"ref": "0001FB5A", "base": "0001FB57", "name": "Carwen", "race": "Wood Elf", "sex": "female", "pos": [20, 0, 0]},
            ],
        }
        expected_guard_name = assign_unique_name("00092D8C", "Imperial Watch", "Imperial", "male")
        expected_hud_name = f"Imperial Watch - {expected_guard_name}"

        engine.handle_message(world_msg)
        dn_msgs = [m for m in emitted if m.get("type") == "display_name"]
        self.assertEqual(dn_msgs, [{"type": "display_name", "ref": "00092D8C", "name": expected_hud_name}])

        # Second world snapshot must not duplicate the same display_name message.
        emitted.clear()
        engine.handle_message(world_msg)
        self.assertFalse(any(m.get("type") == "display_name" for m in emitted))

        # After hello or reset, display_name re-emits for the new C++ state.
        engine.handle_message({"type": "hello", "player": {"ref": "00000014", "name": "Booska", "race": "Imperial", "sex": "male"}})
        engine.handle_message(world_msg)
        dn_after_hello = [m for m in emitted if m.get("type") == "display_name"]
        self.assertEqual(dn_after_hello, [{"type": "display_name", "ref": "00092D8C", "name": expected_hud_name}])

        emitted.clear()
        engine.handle_message({"type": "reset", "reason": "load", "game_days": 1.4})
        engine.handle_message(world_msg)
        dn_after_reset = [m for m in emitted if m.get("type") == "display_name"]
        self.assertEqual(dn_after_reset, [{"type": "display_name", "ref": "00092D8C", "name": expected_hud_name}])

        snap = engine.status_snapshot()
        by_ref = {a["ref"]: a for a in snap["nearby_actors"]}
        self.assertEqual(by_ref["00092D8C"]["name"], expected_guard_name)
        self.assertEqual(by_ref["00092D8C"]["hud_name"], expected_hud_name)
        self.assertEqual(by_ref["0001FB5A"]["hud_name"], "Carwen")

        with urlopen_local(f"http://127.0.0.1:{port}/api/npcs?q=00092D8C", timeout=3) as resp:
            list_data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(list_data["items"][0]["name"], expected_guard_name)
        self.assertEqual(list_data["items"][0]["hud_name"], expected_hud_name)

        with urlopen_local(f"http://127.0.0.1:{port}/api/npc/00092D8C", timeout=3) as resp:
            prof = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(prof["display_name"], expected_guard_name)
        self.assertEqual(prof["hud_name"], expected_hud_name)

    def test_base_game_without_dlcs_support(self) -> None:
        import shutil
        from oblivion_bridge.game_assets import GameAssets, Tes4Bsa
        from oblivion_bridge.lore import get_faction_directory, shivering_isles_installed
        from tools.build_oblivion_ai_esp import build_esp_bytes

        sim = self.tmp / "base_only_oblivion"
        data = sim / "Data"
        data.mkdir(parents=True, exist_ok=True)
        (data / "Oblivion.esm").write_bytes(b"TES4")
        (data / "OblivionAIChat.esp").write_bytes(build_esp_bytes())
        for fn in ("esm_npc_canon.json", "esm_action_lookup.json", "esm_fact.csv", "esm_qust.csv"):
            src = ROOT / "Data" / fn
            if src.is_file():
                shutil.copy2(src, data / fn)
        shutil.copytree(ROOT / "Data" / "cyrodiil_knowledge", data / "cyrodiil_knowledge")

        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(sim / "localappdata")}):
            self.assertFalse(shivering_isles_installed(sim))
            self.assertTrue(shivering_isles_installed(ROOT))

            canon = get_canon_index(sim)
            self.assertIsNone(canon.lookup(name="Relmyna Verenim"))
            self.assertIsNone(canon.lookup(name="Shelden"))
            self.assertIsNotNone(canon.lookup(name="Seed-Neeus"))
            self.assertIsNotNone(canon.lookup(name="Selena Orania"))
            self.assertIsNotNone(canon.lookup(name="Seridur"))
            self.assertIsNotNone(canon.lookup(name="Jauffre"))

            fdir = get_faction_directory(sim)
            major_names = {f["name"] for f in fdir.list_factions(include_all=False)}
            self.assertNotIn("Aureal", major_names)
            self.assertNotIn("Mazken", major_names)
            self.assertNotIn("Court of Madness", major_names)
            self.assertNotIn("Citizen of New Sheoth", major_names)
            self.assertIn("Fighters Guild", major_names)
            self.assertIn("Blades", major_names)
            self.assertIn("Mages Guild", major_names)
            all_names = {f["name"] for f in fdir.list_factions(include_all=True)}
            self.assertIn("Serethi sisters (Aleswell)", all_names)

            actions_idx = get_action_lookup(sim)
            self.assertEqual(actions_idx.resolve_item("apple"), "0003365D")
            self.assertEqual(actions_idx.resolve_item("mead"), "000B1201")
            self.assertEqual(actions_idx.resolve_item("steel arrow"), "000229C1")
            self.assertEqual(actions_idx.resolve_item("septims"), "0000000F")
            self.assertEqual(actions_idx.resolve_spell("cure poison"), "0003C3FC")
            self.assertEqual(actions_idx.resolve_spell("fortify health"), "000A9820")
            self.assertEqual(actions_idx.resolve_item("lesser madness shield"), "")
            self.assertNotIn("summon golden saint", actions_idx.spells)
            self.assertNotIn("court of madness", actions_idx.factions)

            bios = get_notable_bios(sim)
            self.assertEqual(bios.lookup("Kellen"), "")
            self.assertTrue(bool(bios.lookup("Jauffre")))

        esp_blob = build_esp_bytes()
        self.assertIn(b"Oblivion.esm\x00", esp_blob)
        self.assertIn(b"Clutter\\IconScroll1.dds\x00", esp_blob)
        self.assertNotIn(b"DLCShiveringIsles", esp_blob)
        self.assertNotIn(b"Knights.esp", esp_blob)

        wp_text = (ROOT / "oblivion_bridge" / "web_panel.py").read_text(encoding="utf-8")
        self.assertNotIn("iconpriestrobe", wp_text)
        base_tex = ROOT / "Data" / "Oblivion - Textures - Compressed.bsa"
        base_misc = ROOT / "Data" / "Oblivion - Misc.bsa"
        if base_tex.is_file() and base_misc.is_file():
            ga = GameAssets(sim)
            ga._archives = [Tes4Bsa(base_tex), Tes4Bsa(base_misc)]
            self.assertIsNotNone(ga.png("menus/icons/clothes/robemage/robemage"))
            self.assertIsNotNone(ga.png("menus/genericbackground/center_background"))

    def test_data_oblivion_bridge_matches_source_tree(self) -> None:
        data_pkg = ROOT / "Data" / "oblivion_bridge"
        if data_pkg.is_dir():
            for src in sorted((ROOT / "oblivion_bridge").glob("*.py")):
                dst = data_pkg / src.name
                self.assertTrue(dst.is_file(), f"Missing packaged module {dst}")
                self.assertEqual(dst.read_bytes(), src.read_bytes(), f"Drifted packaged module {dst}")
        data_srv = ROOT / "Data" / "oblivion_bridge_server.py"
        if data_srv.is_file():
            self.assertEqual(data_srv.read_bytes(), (ROOT / "oblivion_bridge_server.py").read_bytes())

    def test_player_scene_not_cancelled_idle_while_lines_pending_or_after_pause(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        now_box = [100.0]
        backend = FakeStreamingBackend([
            "Jauffre: Line one is still playing while line two is queued.",
            "Jauffre: Line two must not be cancelled.",
        ])
        emitted: list[dict[str, object]] = []
        engine = SceneEngine(
            BridgeConfig(
                root=ROOT,
                memory_dir=self.tmp / "idle_guard",
                world_knowledge_path=self.tmp / "idle_guard_wk.txt",
            ),
            emitted.append,
            backend_factory=lambda: backend,
            clock=lambda: now_box[0],
        )
        self.addCleanup(engine.stop)
        world_payload = {
            "type": "world",
            "game_days": 1.0,
            "game_hour": 12.0,
            "cell": {"id": "00001000", "name": "Weynon Priory", "interior": True},
            "player": {"ref": "00000014", "pos": [0, 0, 0], "heading": 0, "menu_open": False},
            "actors": [{
                "ref": "00023999",
                "base": "00023999",
                "name": "Jauffre",
                "race": "Breton",
                "sex": "male",
                "pos": [0, 120, 0],
                "cell": "00001000",
                "player_detection": {"state": 3, "los": True},
            }],
        }
        engine.handle_message(world_payload)
        engine.handle_message({"type": "heard", "loudness": "normal", "db": -20.0, "text": "Tell me everything."})
        self.assertTrue(engine.worker.wait_idle(3.0))
        say_msgs = [m for m in emitted if m.get("type") == "say"]
        self.assertTrue(say_msgs)
        self.assertIsNotNone(engine.active_scene)

        # Even if clock advances past scene_idle_seconds while lines are still pending in _pending_lines, no idle cancel fires.
        emitted.clear()
        now_box[0] = 140.0
        assert engine.world is not None
        engine._check_active_scene(engine.world, now_box[0])
        self.assertIsNotNone(engine.active_scene)
        self.assertFalse(any(m.get("type") == "cancel" for m in emitted))

        # Acknowledge all pending lines with 1s duration (playback_until = now + 1.5s), then simulate a 60s alt-tab gap.
        for m in say_msgs:
            engine.handle_message({
                "type": "said",
                "line_id": m["line_id"],
                "scene": m["scene"],
                "gen": m["gen"],
                "started": True,
                "seconds": 1.0,
            })
        now_box[0] = 200.0
        emitted.clear()
        engine.handle_message(world_payload)
        self.assertIsNotNone(engine.active_scene)
        self.assertFalse(any(m.get("type") == "cancel" for m in emitted))


if __name__ == "__main__":
    unittest.main()
