"""No two NPCs ever share a name (2026-11-30: three Imperial Watch guards were all "Hlervu", a canon family)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from oblivion_bridge.config import BridgeConfig
from oblivion_bridge.name_generator import _RACE_NAMES, NameBook, family_key, is_generic_name, split_name
from oblivion_bridge.scene import SceneEngine

ROOT = Path(__file__).resolve().parents[1]
CANON = ROOT / "Data" / "esm_npc_canon.json"


def canon_names() -> list[str]:
    raw = json.loads(CANON.read_text(encoding="utf-8"))
    return [str(r.get("name") or "") for r in raw["npcs"].values() if isinstance(r, dict)]


@unittest.skipUnless(CANON.is_file(), "canon NPC index not extracted")
class NameRepeatTests(unittest.TestCase):
    def test_hand_picked_names_never_borrow_a_canon_name_or_family(self) -> None:
        names = [n.strip() for n in canon_names() if n.strip() and not is_generic_name(n)]
        full = {n.lower() for n in names}
        singles = {n.lower() for n in names if " " not in n}
        families = {family_key(split_name(n)[1]) for n in names if " " in n}
        for race, sexes in _RACE_NAMES.items():
            for sex, (firsts, lasts) in sexes.items():
                for last in lasts:
                    self.assertNotIn(family_key(last), families, f"{race}/{sex} family {last} is canon")
                for first in firsts:
                    self.assertNotIn(first.lower(), singles | full, f"{race}/{sex} first name {first} is canon")

    def test_hundreds_of_npcs_share_no_full_first_or_family_name(self) -> None:
        book = NameBook(canon_names())
        canon_families = {family_key(split_name(n.lower())[1]) for n in canon_names() if " " in n.strip()}
        for race, sex, count in (("Imperial", "male", 400), ("Imperial", "female", 150), ("Nord", "male", 200),
                                 ("Argonian", "female", 120), ("Khajiit", "male", 120), ("Orc", "female", 120),
                                 ("Dark Elf", "male", 150), ("Redguard", "male", 150)):
            given = [book.generate(f"{race[:3]}{sex[0]}{i:05X}", f"{race}{sex}{i}|Imperial Watch", race=race, gender=sex)
                     for i in range(count)]
            firsts = [split_name(n)[0].lower() for n in given]
            families = [family_key(split_name(n)[1]) for n in given if split_name(n)[1]]
            self.assertEqual(len(set(given)), count, f"{race} {sex}: repeated full name")
            self.assertEqual(len(set(firsts)), count, f"{race} {sex}: repeated first name")
            self.assertEqual(len(set(families)), len(families), f"{race} {sex}: repeated family name")
            self.assertFalse(set(families) & canon_families, f"{race} {sex}: canon family handed out")

    def test_existing_repeats_are_renamed_but_the_first_holder_keeps_the_name(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="oai_names_"))
        cfg = BridgeConfig(root=ROOT, web_panel_enabled=False, memory_dir=tmp / "mem",
                           world_knowledge_path=tmp / "wk.txt")
        emitted: list[dict[str, object]] = []
        engine = SceneEngine(cfg, emitted.append)
        self.addCleanup(engine.stop)
        # Saved before this fix: two guards with one family name, and one with a canon family (Hlervu).
        engine.memory.set_generated_name("0001C337", "Gaius Varian", race="Imperial", sex="male")
        engine.memory.set_generated_name("0001C338", "Cassius Varian", race="Imperial", sex="male")
        engine.memory.set_generated_name("0001C32D", "Lucius Hlervu", race="Imperial", sex="male")
        guard = {"base": "0001C336", "name": "Imperial Watch", "race": "Imperial", "sex": "male"}
        engine.handle_message({
            "type": "world", "game_days": 1.4, "game_hour": 10.0,
            "cell": {"id": "00000836", "name": "Market District", "interior": False},
            "player": {"ref": "00000014", "pos": [0, 0, 0]},
            "actors": [dict(guard, ref="0001C337", pos=[10, 0, 0]), dict(guard, ref="0001C338", pos=[20, 0, 0]),
                       dict(guard, ref="0001C32D", pos=[30, 0, 0])],
        })
        names = {m["ref"]: str(m["name"]).split(" - ", 1)[1] for m in emitted if m.get("type") == "display_name"}
        self.assertEqual(names["0001C337"], "Gaius Varian")
        self.assertNotEqual(split_name(names["0001C338"])[1], "Varian")
        self.assertNotEqual(split_name(names["0001C32D"])[1], "Hlervu")
        firsts = [split_name(n)[0] for n in names.values()]
        families = [split_name(n)[1] for n in names.values()]
        self.assertEqual(len(set(firsts)), 3)
        self.assertEqual(len(set(families)), 3)
        self.assertEqual(engine.memory.get_generated_name("0001C338"), names["0001C338"])


if __name__ == "__main__":
    unittest.main()
