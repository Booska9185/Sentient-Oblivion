"""Radiant NPCs walk over to each other before talking, in a cast the DM sizes (2026-11-30 request:
"encourage npcs to speak to each other then like move closer to talk", "up to 5", "let the AI DM decide")."""
from __future__ import annotations

import random
import struct
import tempfile
import unittest
import dataclasses
from pathlib import Path

from oblivion_bridge.config import BridgeConfig, SceneSettings
from oblivion_bridge.dm_director import DMDirector
from oblivion_bridge.hearing import VOICES, player_hears_npc
from oblivion_bridge.models import Actor, Cell, Detection, Player, World
from oblivion_bridge.scheduler import RadiantScheduler
from test_oblivion_bridge import FakeStreamingBackend

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("Gaius Varian", "Marcus Vici", "Titus Maro", "Quintus Ceno", "Decimus Caro")


def world_with(positions, *, cell_name="Market District", hour=14.0, weather="Clear") -> World:
    actors = tuple(
        Actor(ref=f"0000000{i + 1}", name=NAMES[i], race="Imperial", sex="male", pos=(float(x), float(y), 0.0),
              player_detection=Detection(state=3, los=True))
        for i, (x, y) in enumerate(positions)
    )
    return World(game_days=1.0, game_hour=hour, weather=weather,
                 cell=Cell(id="00000836", name=cell_name, interior=False),
                 player=Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0)), actors=actors)


class CastSizeTests(unittest.TestCase):
    def test_release_scene_cadence_and_cooldowns_are_read_from_ini(self) -> None:
        with tempfile.TemporaryDirectory(prefix="oai_scene_cfg_") as directory:
            root = Path(directory)
            ini = root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat.ini"
            ini.parent.mkdir(parents=True)
            ini.write_text(
                "[Scene]\nRadiantMinSeconds=12\nRadiantMaxSeconds=20\nRadiantGatherSeconds=18\n"
                "RadiantNpcCooldownSeconds=90\nRadiantPairCooldownSeconds=180\n",
                encoding="utf-8",
            )
            settings = BridgeConfig.from_root(root).scene
        self.assertEqual((settings.radiant_min_seconds, settings.radiant_max_seconds), (12.0, 20.0))
        self.assertEqual(settings.radiant_gather_seconds, 18.0)
        self.assertEqual((settings.npc_cooldown_seconds, settings.pair_cooldown_seconds), (90.0, 180.0))

    def test_dm_sizes_the_cast_to_the_story(self) -> None:
        dm = DMDirector(random.Random(3))
        lively = world_with([(0, 0)], cell_name="The Merchant Inn", hour=19.0)
        quiet = world_with([(0, 0)], cell_name="Red Ring Road", hour=23.0, weather="Rain")
        big = [dm.pick_radiant_cast_size(lively, [{"summary": "A guard fell"}], {"archetype": "dramatic"}) for _ in range(60)]
        small = [dm.pick_radiant_cast_size(quiet, [], {"mood": "quiet"}) for _ in range(60)]
        self.assertTrue(all(2 <= n <= 5 for n in big + small))
        self.assertGreaterEqual(sum(big) / len(big), 4.0)
        self.assertLessEqual(sum(small) / len(small), 2.3)
        self.assertTrue(all(n <= 3 for n in (dm.pick_radiant_cast_size(lively, [{"summary": "x"}], {"archetype": "dramatic"},
                                                                         max_actors=3) for _ in range(20))))

    def test_scheduler_fills_the_dm_cast_with_the_nearest_npcs_in_walking_range(self) -> None:
        world = world_with([(100, 0), (300, 0), (700, 0), (2000, 0), (400, 300)])
        group = RadiantScheduler(SceneSettings(), random.Random(7)).pick(world, set(), 100.0, size=4)
        refs = [a.ref for a in group]
        self.assertEqual(len(refs), 4)
        self.assertEqual(len(set(refs)), 4)
        self.assertNotIn("00000004", refs)  # 2000 units away: too far to walk over

    def test_radiant_scene_can_interrupt_travel_packages_in_any_world_space(self) -> None:
        world = world_with([(100, 0), (300, 0)])
        travelers = tuple(dataclasses.replace(actor, package="travel") for actor in world.actors)
        exterior = dataclasses.replace(world, actors=travelers)
        interior_id = "0000ABCD"
        interior = dataclasses.replace(
            world,
            cell=Cell(id=interior_id, name="The Merchant Inn", interior=True),
            actors=tuple(dataclasses.replace(actor, cell=interior_id) for actor in travelers),
        )

        for scene_world in (exterior, interior):
            group = RadiantScheduler(SceneSettings(), random.Random(7)).pick(scene_world, set(), 100.0)
            self.assertEqual({actor.ref for actor in group}, {actor.ref for actor in travelers})

    def test_ambient_barks_can_run_during_travel_and_combat_but_not_sleep(self) -> None:
        world = world_with([(100, 0)])
        busy_actor = dataclasses.replace(world.actors[0], package="travel", in_combat=True)
        world = dataclasses.replace(world, actors=(busy_actor,))
        scheduler = RadiantScheduler(SceneSettings(), random.Random(7))
        self.assertEqual(scheduler.pick_bark(world, set(), 100.0), busy_actor)

        sleeping = dataclasses.replace(busy_actor, sleeping=True)
        world = dataclasses.replace(world, actors=(sleeping,))
        self.assertIsNone(scheduler.pick_bark(world, set(), 100.0))

    def test_scenes_and_barks_tolerate_occluded_line_of_sight_within_voice_range(self) -> None:
        settings = SceneSettings()
        occluded = world_with([(340, 0), (380, 0)])
        cell_id = "0000ABCD"
        actors = tuple(
            dataclasses.replace(actor, cell=cell_id, player_detection=Detection(state=0, los=False))
            for actor in occluded.actors
        )
        occluded = dataclasses.replace(
            occluded,
            cell=Cell(id=cell_id, name="The Merchant Inn", interior=True),
            actors=actors,
        )
        scheduler = RadiantScheduler(settings, random.Random(7))

        self.assertEqual(player_hears_npc(occluded, actors[0], settings), VOICES)
        self.assertEqual(len(scheduler.pick(occluded, set(), 100.0)), 2)
        self.assertEqual(scheduler.pick_bark(occluded, set(), 100.0), actors[0])

    def test_radiant_scheduler_skips_far_outdoor_pair_and_vertical_cliff_pair(self) -> None:
        settings = SceneSettings()
        far_out = world_with([(1500, 0), (1550, 0)])
        self.assertEqual(RadiantScheduler(settings, random.Random(7)).pick(far_out, set(), 100.0), [])

        cliff = world_with([(100, 0), (160, 0)])
        high, low = cliff.actors
        cliff = dataclasses.replace(cliff, actors=(high, dataclasses.replace(low, pos=(160.0, 0.0, -250.0))))
        self.assertEqual(RadiantScheduler(settings, random.Random(7)).pick(cliff, set(), 100.0), [])


class RecruitTests(unittest.TestCase):
    def test_npcs_beyond_earshot_are_recruited_to_walk_over_to_one_the_player_can_hear(self) -> None:
        # Live 2026-11-30 23:49: 15 actors, only 1 within earshot, so no conversation could ever start.
        near = Actor(ref="00000001", name="Rochelle Bantien", race="Breton", sex="female", pos=(300.0, 0.0, 0.0),
                     player_detection=Detection(state=3, los=True))
        far = Actor(ref="00000002", name="Irene Metrick", race="Imperial", sex="female", pos=(1300.0, 0.0, 0.0))
        busy_far = Actor(ref="00000003", name="Gaius Ceno", race="Imperial", sex="male", pos=(1200.0, 0.0, 0.0),
                         package="travel")
        world = World(game_days=1.0, cell=Cell(id="00000836", name="Market District", interior=False),
                      player=Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0)), actors=(near, far, busy_far))
        group = RadiantScheduler(SceneSettings(), random.Random(1)).pick(world, set(), 100.0, size=3)
        self.assertEqual({a.ref for a in group}, {"00000001", "00000002", "00000003"})


class GatheringTests(unittest.TestCase):
    def setUp(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        tmp = Path(tempfile.mkdtemp(prefix="oai_gather_"))
        self.emitted: list[dict] = []
        self.backend = FakeStreamingBackend(["Gaius Varian: Fine day for it.\nMarcus Vici: Aye, if the rain holds off."])
        cfg = BridgeConfig(root=ROOT, memory_dir=tmp / "mem", world_knowledge_path=tmp / "wk.txt")
        self.engine = SceneEngine(cfg, self.emitted.append, backend_factory=lambda: self.backend)
        self.addCleanup(self.engine.stop)

    def stages(self, action: str) -> list[dict]:
        return [m for m in self.emitted if m.get("type") == "stage" and m.get("action") == action]

    def test_radiant_cast_stays_held_until_generated_lines_finish_dispatching(self) -> None:
        from oblivion_bridge.scene import ActiveScene
        from oblivion_bridge.scheduler import Job, RADIANT

        world = world_with([(100, 0), (200, 0)])
        scene = ActiveScene(
            scene_id=44, kind="radiant", gen=1,
            participants=[actor.ref for actor in world.actors],
            cell_space=world.cell.space, last_activity=100.0, last_hold=100.0,
        )
        scene.job = Job(
            kind=RADIANT, system="", user="", max_tokens=1, first_token_timeout=1,
            total_timeout=1, on_text=lambda *_: True, on_end=lambda *_: None,
        )
        self.engine.active_scene = scene
        self.engine._staged_refs = set(scene.participants)
        self.engine._pending_lines[99] = {"scene": scene.scene_id}

        self.engine._end_scene("cell-change")
        self.assertIs(self.engine.active_scene, scene)
        self.assertEqual(scene.end_pending_reason, "cell-change")
        self.assertEqual(self.stages("release"), [])
        self.assertEqual([m for m in self.emitted if m.get("type") == "cancel"], [])

        scene.job.ended_at = 1.0
        scene.playback_until = 105.0
        self.engine._check_active_scene(world, 101.0)
        self.assertIs(self.engine.active_scene, scene)  # line still awaiting native dispatch
        del self.engine._pending_lines[99]
        self.engine._check_active_scene(world, 104.0)
        self.assertIs(self.engine.active_scene, scene)  # final voice is still playing
        self.engine._check_active_scene(world, 106.0)
        self.assertIsNone(self.engine.active_scene)
        self.assertEqual({m["speaker"] for m in self.stages("release")}, set(scene.participants))

    def test_radiant_holds_are_reasserted_every_two_seconds(self) -> None:
        world = world_with([(100, 0), (200, 0)])
        self.engine._start_radiant(world, 100.0, force=False, group=list(world.actors))
        initial = len(self.stages("engage"))
        self.engine._check_active_scene(world, 102.0)
        self.assertGreater(len(self.stages("engage")), initial)

    def test_combatants_can_talk_without_being_moved_restrained_or_cancelling_scene(self) -> None:
        base = world_with([(100, 0), (300, 0)])
        fighters = tuple(dataclasses.replace(actor, in_combat=True) for actor in base.actors)
        world = dataclasses.replace(base, actors=fighters)

        self.assertTrue(self.engine._start_radiant(world, 100.0, force=False, group=list(fighters)))
        self.assertEqual(self.stages("engage"), [])
        self.assertEqual(self.stages("gather"), [])

        self.engine._check_active_scene(world, 101.0)
        self.assertIsNotNone(self.engine.active_scene)

    def test_far_apart_npcs_walk_over_before_the_talk_starts(self) -> None:
        apart = world_with([(0, 100), (700, 100)])
        self.assertTrue(self.engine._start_radiant(apart, 100.0, force=False, group=list(apart.actors)))
        scene = self.engine.active_scene
        self.assertEqual(scene.phase, "gathering")
        self.assertEqual(self.stages("gather"), [{"type": "stage", "action": "gather", "speaker": "00000002", "target": "00000001"}])
        self.assertIsNone(scene.job)
        self.assertEqual(self.backend.calls, [])  # nobody talks across the street

        self.engine._check_active_scene(world_with([(0, 100), (450, 100)]), 104.0)  # still walking
        self.assertEqual(scene.phase, "gathering")

        self.assertIn({"type": "stage", "action": "engage", "speaker": "00000001", "target": "00000002"},
                      self.stages("engage"))  # the anchor waits instead of wandering off
        self.assertNotIn("00000002", {m["speaker"] for m in self.stages("engage")})  # the walker is not held yet

        self.engine._check_active_scene(world_with([(0, 100), (110, 100)]), 109.0)  # arrived
        self.assertEqual(scene.phase, "talk")
        self.assertIn({"type": "stage", "action": "engage", "speaker": "00000002", "target": "00000001"},
                      self.stages("engage"))
        self.assertTrue(self.engine.worker.wait_idle(3.0))
        said = [m["text"] for m in self.emitted if m.get("type") == "say"]
        self.assertEqual(said, ["Fine day for it.", "Aye, if the rain holds off."])

    def test_mic_noise_does_not_end_an_npc_conversation(self) -> None:
        # Live 2026-12-01 00:00:54: the open mic fired on game audio and the scene ended as "barge-in" on arrival.
        close = world_with([(0, 100), (120, 100)])
        self.engine._start_radiant(close, 100.0, force=False, group=list(close.actors))
        scene = self.engine.active_scene
        self.engine.handle_message({"type": "speech_start"})
        self.engine.handle_message({"type": "speech_end"})
        self.assertIs(self.engine.active_scene, scene)
        self.assertEqual([m for m in self.emitted if m.get("type") == "cancel"], [])

    def test_player_scene_uses_the_loudness_that_admitted_the_turn(self) -> None:
        from oblivion_bridge.scene import ActiveScene

        # Outdoor raised speech reaches 1,250 units; normal speech reaches
        # 687.5.
        world = world_with([(1100, 0)])
        self.engine.active_scene = ActiveScene(
            scene_id=1,
            kind="player",
            gen=1,
            participants=[world.actors[0].ref],
            hearing_loudness="raised",
            last_activity=100.0,
        )

        self.engine._check_active_scene(world, 103.0)
        self.assertIsNotNone(self.engine.active_scene)

        self.assertEqual(self.engine.active_scene.hearing_loudness, "raised")

        # If the scene is evaluated with the old normal-radius rule, the
        # existing three-second leave grace still ends it.
        self.engine.active_scene.hearing_loudness = "normal"
        self.engine._check_active_scene(world, 104.0)
        self.engine._check_active_scene(world, 107.1)
        self.assertIsNone(self.engine.active_scene)

    def test_npcs_already_together_talk_straight_away(self) -> None:
        close = world_with([(0, 100), (120, 100)])
        self.assertTrue(self.engine._start_radiant(close, 100.0, force=False, group=list(close.actors)))
        self.assertEqual(self.engine.active_scene.phase, "talk")
        self.assertEqual(self.stages("gather"), [])
        self.assertEqual(
            {(item["speaker"], item["target"]) for item in self.stages("engage")},
            {("00000001", "00000002"), ("00000002", "00000001")},
        )

    def test_seated_counter_pair_with_blocked_los_starts_in_place_facing_each_other(self) -> None:
        base = world_with([(340, 0), (380, 0)])
        cell_id = "0000ABCD"
        actors = tuple(
            dataclasses.replace(
                actor, cell=cell_id, sitting=True, player_detection=Detection(state=0, los=False)
            )
            for actor in base.actors
        )
        interior = dataclasses.replace(
            base,
            cell=Cell(id=cell_id, name="The Merchant Inn", interior=True),
            actors=actors,
        )

        self.assertEqual(player_hears_npc(interior, actors[0], self.engine.config.scene), VOICES)
        self.assertTrue(self.engine._start_radiant(interior, 100.0, force=False, group=list(actors)))
        self.assertEqual(self.engine.active_scene.phase, "talk")
        self.assertEqual(self.stages("gather"), [])
        self.assertEqual(
            {(item["speaker"], item["target"]) for item in self.stages("engage")},
            {("00000001", "00000002"), ("00000002", "00000001")},
        )

    def test_gathering_gives_up_when_nobody_arrives(self) -> None:
        apart = world_with([(0, 100), (800, 100)])
        self.engine._start_radiant(apart, 100.0, force=False, group=list(apart.actors))
        self.engine._check_active_scene(apart, 100.0 + self.engine.config.scene.radiant_gather_seconds + 1)
        self.assertIsNone(self.engine.active_scene)
        self.assertIn({"type": "stage", "action": "release", "speaker": "00000002"}, self.stages("release"))
        self.assertEqual(self.backend.calls, [])

    def test_walker_inside_speaking_radius_joins_at_deadline(self) -> None:
        cast = world_with([(0, 100), (420, 100), (800, 100)])
        self.engine._start_radiant(cast, 100.0, force=False, group=list(cast.actors))
        self.engine._check_active_scene(cast, 100.0 + self.engine.config.scene.radiant_gather_seconds + 1)
        scene = self.engine.active_scene
        self.assertIsNotNone(scene)
        self.assertEqual(scene.phase, "talk")
        self.assertEqual(scene.participants, ["00000001", "00000002"])
        self.assertIn({"type": "stage", "action": "release", "speaker": "00000003"}, self.stages("release"))

    def test_a_walker_who_stops_near_the_anchor_has_arrived_and_one_still_walking_is_left_out(self) -> None:
        # Live 2026-12-01 00:15: the engine stages its meet-up a few steps apart, so "within 150 units" missed walkers
        # who had arrived; and one still walking at the deadline was held mid-walk and wandered off mid-talk.
        cast = world_with([(0, 100), (100, 100), (420, 100), (850, 100)])
        self.engine._start_radiant(cast, 100.0, force=False, group=list(cast.actors))
        self.assertEqual(len(self.stages("gather")), 2)  # actors 3 and 4 walk; 2 is already beside the anchor
        self.engine._check_active_scene(cast, 103.0)
        self.assertEqual(self.engine.active_scene.phase, "gathering")
        self.engine._check_active_scene(cast, 106.0)  # actor 3 has stood still 420 units away for 3 s: arrived
        self.assertIn({"type": "stage", "action": "engage", "speaker": "00000003", "target": "00000001"},
                      self.stages("engage"))
        walking = world_with([(0, 100), (100, 100), (420, 100), (700, 100)])
        self.engine._check_active_scene(walking, 100.0 + self.engine.config.scene.radiant_gather_seconds + 1)
        scene = self.engine.active_scene
        self.assertEqual(scene.phase, "talk")
        self.assertEqual(scene.participants, ["00000001", "00000002", "00000003"])  # 850 units: left out
        # Every cast member is held for the talk (a third NPC used to wander off and end it "separated");
        # the one who never arrived is released.
        last_engage = {m["speaker"] for m in self.stages("engage")[-3:]}
        self.assertEqual(last_engage, {"00000001", "00000002", "00000003"})
        self.assertIn({"type": "stage", "action": "release", "speaker": "00000004"}, self.stages("release"))

    def test_player_scene_releases_vertically_displaced_actor(self) -> None:
        from oblivion_bridge.scene import ActiveScene

        world = world_with([(0, 120)])
        self.engine.active_scene = ActiveScene(
            scene_id=9, kind="player", gen=1, participants=["00000001"], last_activity=100.0
        )
        self.engine._staged_refs.add("00000001")
        floating = dataclasses.replace(
            world,
            actors=(dataclasses.replace(world.actors[0], pos=(0.0, 120.0, 300.0)),),
        )
        self.engine._check_active_scene(floating, 101.0)
        self.assertIn({"type": "stage", "action": "release", "speaker": "00000001"}, self.stages("release"))
        self.assertNotIn("00000001", self.engine._staged_refs)

    def test_seated_anchor_with_nearby_patrons_starts_in_place_without_gather(self) -> None:
        base = world_with([(0, 100), (170, 100), (207, 100)])
        actors = (dataclasses.replace(base.actors[0], sitting=True), base.actors[1], base.actors[2])
        tavern = dataclasses.replace(base, actors=actors)

        self.assertTrue(self.engine._start_radiant(tavern, 100.0, force=False, group=list(actors)))
        self.assertEqual(self.engine.active_scene.phase, "talk")
        self.assertEqual(self.stages("gather"), [])

    def test_distant_walkers_gather_to_standing_co_anchor_instead_of_seated_npc(self) -> None:
        base = world_with([(0, 100), (170, 100), (650, 100), (700, 100)])
        actors = (
            dataclasses.replace(base.actors[0], sitting=True),
            base.actors[1],
            base.actors[2],
            dataclasses.replace(base.actors[3], sitting=True),
        )
        tavern = dataclasses.replace(base, actors=actors)

        self.assertTrue(self.engine._start_radiant(tavern, 100.0, force=False, group=list(actors)))
        self.assertEqual(self.engine.active_scene.phase, "gathering")
        gathers = self.stages("gather")
        self.assertEqual(len(gathers), 1)
        self.assertEqual(gathers[0]["speaker"], "00000003")
        self.assertEqual(gathers[0]["target"], "00000002")  # standing co-anchor, never seated 00000001

    def test_interior_room_los_false_blocks_radiant_recruitment_while_same_room_patrons_talk(self) -> None:
        base = world_with([(150, 0), (180, 20), (300, 20)], cell_name="Olav's Tap and Tack")
        cell_id = "000302F4"
        actors = (
            dataclasses.replace(base.actors[0], cell=cell_id, room_los=False),
            dataclasses.replace(base.actors[1], cell=cell_id, room_los=True, player_detection=Detection(state=0, los=False)),
            dataclasses.replace(base.actors[2], cell=cell_id, room_los=True, player_detection=Detection(state=0, los=False)),
        )
        interior = dataclasses.replace(base, cell=Cell(id=cell_id, name="Olav's Tap and Tack", interior=True), actors=actors)
        sched = RadiantScheduler(SceneSettings(), random.Random(7))
        picked = sched.pick(interior, set(), 100.0, force=False)
        self.assertEqual({a.ref for a in picked}, {"00000002", "00000003"})
        reasons = sched._eligibility_reasons(actors[0], interior, set(), 100.0)
        self.assertIn("separate-room", reasons)

    def test_awareness_sees_respects_blocked_room_los_even_at_close_range(self) -> None:
        from oblivion_bridge.hearing import AwarenessTracker

        blocked = Actor(
            ref="00036265", name="Skjorta", race="Nord", sex="female",
            pos=(0.0, 150.0, 0.0), room_los=False, player_detection=Detection(state=0, los=False),
        )
        player = Player(ref="00000014", name="Booska", pos=(0.0, 0.0, 0.0), heading=0.0)
        self.assertFalse(AwarenessTracker.sees(blocked, player))



class OAIMeetTopicTests(unittest.TestCase):
    def test_esp_has_a_silent_meet_topic_for_start_conversation(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("build_esp", ROOT / "tools" / "build_oblivion_ai_esp.py")
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        esp = build.build_esp_bytes()
        records = {}
        pos = 0
        while pos < len(esp):
            sig, size = esp[pos:pos + 4], struct.unpack_from("<I", esp, pos + 4)[0]
            if sig == b"GRUP":
                pos += 20
                continue
            records[struct.unpack_from("<I", esp, pos + 12)[0]] = (sig, esp[pos + 20:pos + 20 + size])
            pos += 20 + size
        dial_sig, dial = records[build.FID_MEET_DIAL]
        info_sig, info = records[build.FID_MEET_INFO]
        self.assertEqual((dial_sig, info_sig), (b"DIAL", b"INFO"))
        self.assertIn(b"OAIMeet\x00", dial)
        self.assertIn(b"NAM1\x02\x00 \x00", info)  # single-space silent line: avoids NULL BSStringT::m_data crash on save
        self.assertNotIn(b"NAM1\x01\x00\x00", info)
        self.assertIn(b"DATA\x03\x00\x01\x00\x01", info)  # Conversation, Goodbye: no vanilla follow-up
        self.assertNotIn(b"CTDA", info)
        self.assertEqual(struct.unpack_from("<I", esp, 30)[0], 22)  # TES4 HEDR record count


if __name__ == "__main__":
    unittest.main()


class VanillaQuietTests(unittest.TestCase):
    def test_a_pause_inside_a_sentence_is_not_split_into_its_own_voiced_line(self) -> None:
        from oblivion_bridge.sentences import SpeakerParser, Spoken

        parser = SpeakerParser({"0000391B": "Fathis Ules"}, "Booska", default_speaker="0000391B")
        text = "Fathis Ules: The caravans are being squeezed, and that means higher prices for my particular... inventory.\n"
        events = []
        for i in range(0, len(text), 5):
            events += parser.feed(text[i:i + 5])
        events += parser.finish()
        lines = [e.text for e in events if isinstance(e, Spoken)]
        self.assertEqual(lines, ["The caravans are being squeezed, and that means higher prices for my particular... inventory."])

    def test_vanilla_chatter_stays_quiet_between_ai_scenes_then_returns(self) -> None:
        from oblivion_bridge.scene import SceneEngine

        tmp = Path(tempfile.mkdtemp(prefix="oai_quiet_"))
        emitted: list[dict] = []
        clock = [100.0]
        cfg = BridgeConfig(root=ROOT, memory_dir=tmp / "mem", world_knowledge_path=tmp / "wk.txt")
        engine = SceneEngine(cfg, emitted.append, backend_factory=lambda: FakeStreamingBackend(["Gaius Varian: Hm."]),
                             clock=lambda: clock[0])
        self.addCleanup(engine.stop)
        close = world_with([(0, 100), (120, 100)])
        engine._start_radiant(close, 100.0, force=False, group=list(close.actors))
        # Exercise the quiet-after timing after teardown; the normal end path now
        # drains any generated radiant lines before releasing the cast.
        engine._finish_scene("idle")
        quiet = lambda: [m["suppressed"] for m in emitted if m.get("type") == "chatter_suppress"]  # noqa: E731
        self.assertEqual(quiet(), [True])  # still silenced right after the scene
        world_msg = {"type": "world", "game_days": 1.0, "cell": {"id": "00000836", "name": "Market District"},
                     "player": {"ref": "00000014", "pos": [0, 0, 0]}, "actors": []}
        clock[0] = 100.0 + cfg.scene.vanilla_quiet_after_seconds - 1
        engine.handle_message(world_msg)
        self.assertEqual(quiet(), [True])
        clock[0] = 100.0 + cfg.scene.vanilla_quiet_after_seconds + 1
        engine.handle_message(world_msg)
        self.assertEqual(quiet(), [True, False])  # vanilla chatter back once the AI goes quiet
