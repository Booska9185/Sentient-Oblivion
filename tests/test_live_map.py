"""Live map for Oblivion: load order, roads, city worlds, mesh outlines, snapshot pose (synthetic data)."""

import math
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from oblivion_bridge import live_map as lm  # noqa: E402
from oblivion_bridge import web_panel  # noqa: E402


def _sub(tag: bytes, data: bytes) -> bytes:
    return tag + struct.pack("<H", len(data)) + data


def test_oblivion_profile_uses_20_byte_headers_and_its_own_icons():
    assert lm.HEADER == 20 and lm.DEFAULT_WORLD == "tamriel"
    assert lm.MARKER_TYPES[3] == "city" and lm.MARKER_TYPES[10] == "daedric_shrine"
    assert "menus50" in lm.MARKER_ICON


def test_road_records_become_segments_listed_once():
    pgrp = struct.pack("<3fB3x", 0.0, 0.0, 10.0, 1) + struct.pack("<3fB3x", 1000.0, 0.0, 30.0, 1)
    pgrr = struct.pack("<3f", 1000.0, 0.0, 30.0) + struct.pack("<3f", 0.0, 0.0, 10.0)
    data = _sub(b"PGRP", pgrp) + _sub(b"PGRR", pgrr)
    fake = SimpleNamespace(record=lambda off: (b"ROAD", 0, 0x123, data))
    idx = lm.MapIndex()
    idx._scan_road(fake, 0x3C, 0)
    assert idx.roads[0x3C] == [(0.0, 0.0, 1000.0, 0.0, 20.0)]


def test_city_worlds_use_the_tamriel_map():
    m = lm.LiveMap(Path("."))
    idx = lm.MapIndex()
    idx.worlds[0x3C] = {"id": 0x3C, "edid": "Tamriel", "bounds": [-59, -58, 59, 47]}
    idx.worlds[0x3633E] = {"id": 0x3633E, "edid": "ChorrolWorld", "name": "Chorrol", "parent": 0x3C}
    idx.worlds[0x9F18] = {"id": 0x9F18, "edid": "SEWorld", "bounds": [-32, -29, 31, 33]}
    m._index, m.state = idx, "ready"
    assert m._map_world(0x3633E) == (0x3C, [1.0, 0.0, 0.0])
    assert m._map_world(0x9F18) == (0x9F18, [1.0, 0.0, 0.0])


def test_place_name_from_nearest_marker():
    idx = lm.MapIndex()
    idx.worlds[0x3C] = {"id": 0x3C, "edid": "Tamriel", "name": "Cyrodiil", "bounds": [-59, -58, 59, 47]}
    idx.world_persist[0x3C] = {
        0x11: {"base": lm.MARKER_BASE, "marker": True, "name": "Chorrol", "mtype": 3, "x": -45000.0, "y": 70000.0, "z": 0.0, "rz": 0.0, "s": 1.0},
    }
    m = lm.LiveMap(Path("."))
    m._index, m.state = idx, "ready"
    pose = {"x": -45200.0, "y": 70100.0, "world_id": "0000003C", "world_name": "Cyrodiil", "cell_name": "", "interior": False}
    assert m.place_name(pose) == "Chorrol"
    assert m.place_name(dict(pose, interior=True)) is None


def test_real_mesh_outline_when_the_game_is_installed():
    import pytest
    lib = lm.MeshLibrary(Path(__file__).resolve().parents[1], [])
    model = r"meshes\architecture\arena\chorrolarenabalcony01.nif"
    where, src = lib.locate(model)
    if not where:
        pytest.skip("game meshes not installed")
    shape = lib.outline(lib.read(where, src, model))
    assert shape and (shape["fz"] or shape["wz"])


def test_pose_comes_from_the_world_snapshot():
    cell = SimpleNamespace(id="0001A2B3", name="Chorrol", interior=False, worldspace="0003633E", worldspace_name="Chorrol",
                           last_outdoor_worldspace="", last_outdoor_worldspace_name="", last_outdoor_pos=(0.0, 0.0))
    player = SimpleNamespace(pos=(-45000.0, 70000.0, 9000.0), heading=90.0)
    guard = SimpleNamespace(ref="00012345", name="Chorrol Guard", pos=(-44900.0, 70050.0, 9000.0), heading=180.0,
                            creature=False, dead=False, disposition=60, in_combat=True, combat_target_is_player=True)
    engine = SimpleNamespace(world=SimpleNamespace(cell=cell, player=player, actors=[guard]))
    pose, actors, last = web_panel._map_pose(engine)
    assert pose["world_id"] == "0003633E" and not pose["interior"]
    assert math.isclose(pose["heading"], math.pi / 2)
    assert actors[0]["hostile"] is True and math.isclose(actors[0]["heading"], math.pi)
    assert last == {}


def test_map_page_is_in_the_panel():
    html = web_panel._HTML
    assert 'id="tab-map"' in html and "'map'" in html
    assert "const MAPCFG" in html and "function loadMap" in html
    assert "fetch('/api/" not in html.split("const MAPCFG", 1)[1].split("const VALID_TABS", 1)[0]
