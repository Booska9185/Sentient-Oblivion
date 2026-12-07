from __future__ import annotations

import unittest

from oblivion_bridge.cyrodiil_tracking import SettingProfile
from oblivion_bridge.hearing import Hearer, SEES
from oblivion_bridge.lore import setting_descriptor
from oblivion_bridge.models import Actor, Cell, Player, World
from oblivion_bridge.prompts import (
    build_ambient_bark_prompt,
    build_bio_batch_prompt,
    build_evolving_bio_prompt,
    build_describe_scene_prompt,
    build_player_system,
    build_player_turn,
    build_radiant_prompt,
    load_system_prefix,
)


class OblivionPromptTests(unittest.TestCase):
    def test_all_prompt_surfaces_are_explicitly_cyrodiil(self) -> None:
        player = Player(name="Hero", race="Imperial", sex="male", pos=(0.0, 0.0, 0.0))
        actor = Actor(
            ref="00010001",
            name="Captain Lex",
            race="Imperial",
            sex="male",
            pos=(0.0, 200.0, 0.0),
        )
        world = World(
            game_days=1.0,
            game_hour=10.0,
            weather="clear",
            cell=Cell(id="00001000", name="Imperial City", interior=False),
            player=player,
            actors=(actor,),
        )
        hearer = Hearer(actor=actor, distance=200.0, band="words", awareness=SEES)
        base = load_system_prefix(None)
        canon = {actor.ref: None}
        bio = {actor.ref: "A watch captain."}

        player_system = build_player_system(
            base_prefix=base,
            actions_enabled=False,
            primary=hearer,
            secondary=[],
            world=world,
            canon_map=canon,
            bio_map=bio,
            rel_map={},
            perm_map={},
            recent_map={},
            active_quests=[],
            chronicle=[],
            legend=[],
            setting_profile=SettingProfile(),
        )
        player_turn = build_player_turn(
            text="Good morning.",
            loudness="normal",
            primary=hearer,
            bystanders=[],
            world=world,
            wary=False,
        )
        radiant_system, radiant_user = build_radiant_prompt(
            base_prefix=base,
            world=world,
            group=[actor],
            beat="A local rumor.",
            canon_map=canon,
            bio_map=bio,
            player_noticed=True,
        )
        bark_system, bark_user = build_ambient_bark_prompt(
            base_prefix=base,
            world=world,
            actor=actor,
            cue="A passing patrol.",
            canon=None,
        )
        narrator_system, narrator_user = build_describe_scene_prompt(
            base_prefix=base,
            world=world,
            nearby=[actor],
        )
        bio_system, bio_user = build_bio_batch_prompt(
            [{"form_id": actor.ref, "name": actor.name, "race": actor.race}]
        )

        prompt_packets = [
            (player_system, player_turn),
            (radiant_system, radiant_user),
            (bark_system, bark_user),
            (narrator_system, narrator_user),
            (bio_system, bio_user),
        ]
        for system, user in prompt_packets:
            self.assertIn(setting_descriptor(), system)
            packet = f"{system}\n{user}"
            self.assertIn("Cyrodiil", packet)
            self.assertNotIn("Fallout", packet)
            self.assertNotIn("Morrowind", packet)

    def test_living_npcs_are_told_about_a_corpse_nearby(self) -> None:
        # In play the living guard answered "I am quite well" to a question put to a dead guard beside him.
        player = Player(name="Hero", race="Imperial", sex="male", pos=(0.0, 0.0, 0.0))
        guard = Actor(ref="0001A0B1", name="Imperial Watch", race="Imperial", sex="male", pos=(0.0, 160.0, 0.0))
        corpse = Actor(ref="0001A0B2", name="Imperial Watch", race="Imperial", sex="male", pos=(120.0, 110.0, 0.0),
                       dead=True)
        far_corpse = Actor(ref="0001A0B4", name="Bandit", race="Nord", sex="male", pos=(5000.0, 0.0, 0.0), dead=True)
        world = World(game_days=1.0, cell=Cell(id="0002C3E9", name="Market District", interior=False),
                      player=player, actors=(guard, corpse, far_corpse))
        hearer = Hearer(actor=guard, distance=160.0, band="words", awareness=SEES)

        self.assertEqual([a.ref for a in world.bodies_near()], ["0001A0B2"])
        self.assertFalse(world.present(corpse))
        turn = build_player_turn(text="Hey you on the ground, are you alright?", loudness="normal",
                                 primary=hearer, bystanders=[], world=world, wary=False)
        self.assertIn("lying dead on the ground: Imperial Watch (right here)", turn)
        self.assertNotIn("Bandit", turn)
        _, narrator_user = build_describe_scene_prompt(base_prefix="", world=world, nearby=[guard])
        self.assertIn("lying dead", narrator_user)

        alive_only = World(game_days=1.0, cell=world.cell, player=player, actors=(guard,))
        turn = build_player_turn(text="Hello.", loudness="normal", primary=hearer, bystanders=[], world=alive_only,
                                 wary=False)
        self.assertNotIn("dead", turn)

    def test_evolving_bio_prompt_preserves_state_and_supports_modded_npcs(self) -> None:
        system, user = build_evolving_bio_prompt(
            {
                "ref_id": "FF00AA01",
                "base_id": "FF00AA00",
                "name": "Mara the Tinker",
                "race": "Breton",
                "sex": "female",
                "class_name": "Artificer",
                "factions": ["A mod-added caravan"],
                "location": "Anvil",
                "activity": "repairing a tool",
                "canon": {},
                "static_bio": "A traveler with a careful eye.",
                "current_profile": {"current_goals": ["keep the caravan moving"]},
                "relationship": 4,
                "permanent_memories": [{"summary": "The player returned a lost toolkit."}],
                "recent_memories": [{"kind": "heard", "text": "I can fix that."}],
            }
        )
        self.assertIn("valid JSON", system)
        self.assertIn("No canon record", user)
        self.assertIn("keep the caravan moving", user)
        for key in ("bio", "temperament", "current_goals", "current_pressure", "confidence"):
            self.assertIn(key, system)


if __name__ == "__main__":
    unittest.main()
