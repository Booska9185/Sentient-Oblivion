"""Live world map + local map for Oblivion, built from the player's own load order (read-only).

Everything comes from the active plugins, in load order, so mods that add or change land, map markers,
roads, buildings or interiors show up on their own:

* the load order is the MO2 profile's plugins.txt; each plugin file is found through MO2's overwrite folder,
  the enabled mods (highest priority first), then the game's Data folder;
* worldspaces (WRLD): name, parent, map bounds (MNAM), parent-map offset (ONAM), default water height;
* map markers: REFRs of the MapMarker static (0x10) with their name and type (TNAM);
* terrain: each exterior cell's LAND height grid (VHGT), water heights (XCLW), roads (road-piece REFRs);
* the cell the player stands in: every placed object with its base's object bounds (OBND), doors with
  their destinations, so an interior gets a real floor plan and an exterior a building-level local map;
* object outlines and materials from their NIF meshes, and native SpeedTree billboard textures for trees,
  using loose files and archives through the active load order.

The runtime sends the player's pose (x, y, z, heading, cell and worldspace form IDs) once a second; the
panel draws the map in the browser from the data served here. Python standard library only.
"""

from __future__ import annotations
import logging as _logging

import base64
import hashlib
import itertools
import json
import math
import mmap
import os
import re
import struct
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Iterable, Optional

from .map_colors import (MAP_COLORS_VERSION, Tes4LandColors, TextureColors, land_rgb_grid, model_colors,  # map-engine: colours
                         tes4_land_fields, model_mesh, nif_block_texture, nif_mesh, texture_mean_rgb,
                         NIF_TEXTURE)  # map-engine: meshes

# --------------------------------------------------------------------------------------------------
# Game profile (Oblivion, TES4 plugins with 20-byte record/group headers). Oblivion bases carry no object
# bounds (OBND): every footprint comes from the mesh outline; roads come from each world's ROAD network.
# --------------------------------------------------------------------------------------------------
GAME_NAME = "Oblivion"
APPDATA_DIR = "Oblivion"            # %LOCALAPPDATA%\Oblivion\plugins.txt when MO2 is not found
HEADER = 20
CELL = 4096.0                       # game units per exterior cell
GRID = 33                           # LAND samples per cell edge
STEP = CELL / (GRID - 1)            # 128 units between samples
MARKER_BASE = 0x00000010            # the MapMarker static every map marker REFR points at
DEFAULT_WORLD = "tamriel"
MARKER_TYPES = {  # TNAM -> world-map icon stem (world_map_icon_<name>.dds); checked against Oblivion.esm marker names
    0: "", 1: "camp", 2: "cave", 3: "city", 4: "elven_ruin", 5: "fort_ruin", 6: "mine", 7: "mountain_peak",  # 7 = landmark
    8: "tavern", 9: "settlement", 10: "daedric_shrine", 11: "door",  # 11 = Oblivion Gate (the arch icon)
}
MARKER_ICON = "textures\\menus50\\map\\world\\world_map_icon_{}.dds"
DOOR_ICON = "textures\\menus50\\map\\local\\local_map_icon_door_inactive.dds"
# Base record types worth drawing on a local map (Oblivion has no OBND; DEFAULT_BOUNDS until the outline is read).
OBND_TYPES = (b"STAT", b"DOOR", b"FURN", b"ACTI", b"CONT", b"TREE")
DEFAULT_BOUNDS = (-64, -64, 0, 64, 64, 128)
ROAD_WIDTH = 360                    # game units; ROAD records are centre lines
ROAD_RE = re.compile(r"road|highway|hwy|overpass|freeway|sidewalk|street", re.I)
ROAD_SKIP_RE = re.compile(r"sign|debris|barrier|cone|block|rubble|marker|lamp|light|car|bus|truck|fx", re.I)
ROCK_RE = re.compile(r"rock|boulder|cliff|mesa|butte", re.I)  # not "stone": Oblivion's stone walls and tombstones are built
POLE_RE = re.compile(r"utilitypole|telephonepole|powerline|powerpole|wire|cable|pylon", re.I)
# Effect volumes, LOD shells and invisible helpers: big bounds, nothing a map should draw.
SKIP_RE = re.compile(r"^(nv|dlc\d*|nvdlc\d*)?fx|fogvolume|lightbeam|lightray|godray|collision|roombound|occlusion|portal|blocker|trigger|"
                     r"skybox|lod$|_lod|distant", re.I)


def _skip_base(edid: str) -> bool:
    return bool(edid) and bool(SKIP_RE.search(edid))
LOCAL_R = 2                         # local map: the player's cell and two cells around it (5 x 5)
GROUND_DETAIL_SIZE = 256
SEEN_REACH = 9000.0                 # a marker counts as found once the player has been this close (about 2 cells)
FLAG_COMPRESSED = 0x00040000
FLAG_DELETED = 0x20
FLAG_DISABLED = 0x800

_I = struct.Struct("<I")
_HDR = struct.Struct("<4sIII")       # type, size, flags, form id
_GRP = struct.Struct("<4sII I")      # 'GRUP', size, label, group type
_F3 = struct.Struct("<3f")
_F6 = struct.Struct("<6f")
_H6 = struct.Struct("<6h")


def _cstr(b: bytes) -> str:
    return bytes(b).split(b"\0", 1)[0].decode("cp1252", "replace").strip()


def _subrecords(data: bytes) -> Iterable[tuple[bytes, bytes]]:
    i, big, n = 0, None, len(data)
    while i + 6 <= n:
        typ = bytes(data[i:i + 4])
        size = struct.unpack_from("<H", data, i + 4)[0]
        i += 6
        if typ == b"XXXX":
            big = _I.unpack_from(data, i)[0]
            i += size
            continue
        if big is not None:
            size, big = big, None
        yield typ, data[i:i + size]
        i += size


# --------------------------------------------------------------------------------------------------
# Load order (MO2 first: it is how every game here is launched).
# --------------------------------------------------------------------------------------------------
def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")


def _mo2_ini_value(text: str, key: str) -> str:
    m = re.search(r"^" + re.escape(key) + r"=(.*)$", text, re.M)
    if not m:
        return ""
    v = m.group(1).strip()
    if v.startswith("@ByteArray(") and v.endswith(")"):
        v = v[len("@ByteArray("):-1]
    return v.replace("\\\\", "\\")


def find_mo2_instance(game_root: Path) -> Optional[dict[str, Path]]:
    """The MO2 instance whose gamePath is this game folder: profile, mods and overwrite folders."""
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        base = Path(local) / "ModOrganizer"
        if base.is_dir():
            candidates += [p / "ModOrganizer.ini" for p in base.iterdir() if p.is_dir()]
    candidates.append(game_root / "ModOrganizer.ini")
    want = _norm(game_root)
    for ini in candidates:
        if not ini.is_file():
            continue  # most MO2 instance folders have no ModOrganizer.ini; looking is not a failure
        try:
            text = ini.read_text(encoding="utf-8", errors="replace")
        except OSError as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:139] failed: text = ini.read_text(encoding='utf-8', errors='replace'): %r", _err)
            continue
        if _norm(_mo2_ini_value(text, "gamePath")) != want:
            continue
        inst = ini.parent
        basedir = Path(_mo2_ini_value(text, "base_directory") or inst)
        profile = _mo2_ini_value(text, "selected_profile") or "Default"
        profiles = Path((_mo2_ini_value(text, "profiles_directory") or str(basedir / "profiles")).replace("%BASE_DIR%", str(basedir)))
        mods = Path((_mo2_ini_value(text, "mod_directory") or str(basedir / "mods")).replace("%BASE_DIR%", str(basedir)))
        overwrite = Path((_mo2_ini_value(text, "overwrite_directory") or str(basedir / "overwrite")).replace("%BASE_DIR%", str(basedir)))
        prof = profiles / profile
        if prof.is_dir():
            return {"profile": prof, "mods": mods, "overwrite": overwrite}
    return None


def resolve_load_order(game_root: Path) -> tuple[list[tuple[str, Path]], str]:
    """Active plugins in load order with the file each one resolves to, plus where the order came from."""
    game_root = Path(game_root).resolve()  # MO2 stores gamePath absolute; a relative root would never match it
    data = game_root / "Data"
    search: list[Path] = []
    plugins_txt: Optional[Path] = None
    source = "Data folder"
    mo2 = find_mo2_instance(game_root)
    if mo2:
        plugins_txt = mo2["profile"] / "plugins.txt"
        source = "MO2 profile " + mo2["profile"].name
        search.append(mo2["overwrite"])
        # A discovered MO2 profile is authoritative; do not silently fall back to physical Data.
        if not plugins_txt.is_file():
            raise FileNotFoundError(f"MO2 active plugins.txt missing: {plugins_txt}")
        lines = (mo2["profile"] / "modlist.txt").read_text(encoding="utf-8-sig").splitlines()
        for line in lines:  # top of modlist.txt = highest priority
            if line.startswith("+"):
                search.append(mo2["mods"] / line[1:].strip())
    else:
        local = os.environ.get("LOCALAPPDATA")
        if local:
            plugins_txt = Path(local) / APPDATA_DIR / "plugins.txt"
            source = "plugins.txt"
    search.append(data)
    names: list[str] = []
    explicit = bool(plugins_txt and plugins_txt.is_file())
    if explicit:
        for line in plugins_txt.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("*"):
                line = line[1:]
            names.append(line)
    if explicit and not names:
        raise ValueError("empty active plugins.txt; refusing to guess an active load order")
    if not names:  # no load order file: masters first, then plugins, by modified time
        found = [p for p in data.glob("*.es[mp]")]
        found.sort(key=lambda p: (p.suffix.lower() != ".esm", p.stat().st_mtime))
        names = [p.name for p in found]
        source = "Data folder (no plugins.txt)"
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for name in names:
        if Path(name).name != name or Path(name).suffix.casefold() not in (".esm", ".esp"):
            raise ValueError(f"invalid plugin filename: {name!r}")
        if name.casefold() in seen:
            raise ValueError(f"duplicate active plugin: {name}")
        for folder in search:
            f = folder / name
            if f.is_file():
                out.append((name, f))
                seen.add(name.casefold())
                break
        else:
            raise FileNotFoundError(f"active plugin cannot be resolved: {name}")
    if not out:
        raise ValueError("empty resolved plugin manifest")
    return out, source


# --------------------------------------------------------------------------------------------------
# Plugin reader
# --------------------------------------------------------------------------------------------------
class Plugin:
    def __init__(self, name: str, path: Path, index: int, order: dict[str, int]) -> None:
        self.name, self.path, self.index = name, path, index  # index: load-order position (form ID top byte)
        self.pos = -1  # position in MapIndex.plugins (what cell group tuples store)
        self._fh = open(path, "rb")
        self.mm = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)
        typ, size, flags, _fid = _HDR.unpack_from(self.mm, 0)
        if typ != b"TES4":
            raise ValueError(f"{name} is not a TES4 plugin")
        self.masters = [_cstr(v) for t, v in _subrecords(self.mm[HEADER:HEADER + size]) if t == b"MAST"]
        self._map = [order.get(m.lower()) for m in self.masters]
        self.first = HEADER + size

    def close(self) -> None:
        try:
            self.mm.close()
            self._fh.close()
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:228] failed: self.mm.close(): %r", _err)
            pass

    def canon(self, fid: int) -> Optional[int]:
        """Form ID as the running game numbers it (load-order index in the top byte)."""
        if not fid:
            return None
        hi = fid >> 24
        idx = self._map[hi] if hi < len(self._map) else self.index
        if idx is None:
            return None
        return (idx << 24) | (fid & 0xFFFFFF)

    def record(self, off: int) -> tuple[bytes, int, int, bytes]:
        typ, size, flags, fid = _HDR.unpack_from(self.mm, off)
        data = self.mm[off + HEADER: off + HEADER + size]
        if flags & FLAG_COMPRESSED:
            try:
                data = zlib.decompress(data[4:])
            except zlib.error:
                data = b""
        return typ, flags, fid, data

    def groups(self, start: int, end: int) -> Iterable[tuple[int, int, int, int]]:
        """Direct children of a range: (offset, size, label, group type) for groups, (offset, size, -1, -1) for records."""
        mm = self.mm
        i = start
        while i + HEADER <= end:
            typ, size, label, gtype = _GRP.unpack_from(mm, i)
            if typ == b"GRUP":
                yield i, size, label, gtype
                i += size
            else:
                yield i, size, -1, -1
                i += HEADER + size


def _ref_from(plugin: Plugin, flags: int, data: bytes) -> Optional[dict[str, Any]]:
    """Parse a placed reference: base, position, rotation, scale, door teleport, marker data."""
    if flags & (FLAG_DELETED | FLAG_DISABLED):
        return None
    base = None
    pos = rot = None
    scale = 1.0
    out: dict[str, Any] = {}
    for t, v in _subrecords(data):
        if t == b"NAME" and len(v) >= 4:
            base = plugin.canon(_I.unpack_from(v)[0])
        elif t == b"DATA" and len(v) >= 24:
            d = _F6.unpack_from(v)
            pos, rot = d[:3], d[3:]
        elif t == b"XSCL" and len(v) >= 4:
            scale = struct.unpack_from("<f", v)[0] or 1.0
        elif t == b"XTEL" and len(v) >= 4:
            out["tel"] = plugin.canon(_I.unpack_from(v)[0])
        elif t == b"XMRK":
            out["marker"] = True
        elif t == b"FULL":
            out["name"] = _cstr(v)
        elif t == b"TNAM" and len(v) >= 1:
            out["mtype"] = v[0]
        elif t == b"FNAM" and len(v) >= 1:
            out["mflags"] = v[0]
    if base is None or pos is None or not all(math.isfinite(c) for c in pos):
        return None
    out.update(base=base, x=pos[0], y=pos[1], z=pos[2], rz=rot[2] if rot else 0.0, s=scale)
    return out


def _decode_vhgt(v: bytes) -> Optional[list[list[float]]]:
    """VHGT: float offset, then 33x33 signed deltas (first column runs down the rows, the rest across)."""
    if len(v) < 4 + GRID * GRID:
        return None
    base = struct.unpack_from("<f", v)[0]
    deltas = struct.unpack_from(f"<{GRID * GRID}b", v, 4)
    rows: list[list[float]] = []
    start = base
    for r in range(GRID):
        row = deltas[r * GRID:(r + 1) * GRID]
        start += row[0]
        vals = list(itertools.accumulate(row[1:], initial=start))
        rows.append([h * 8.0 for h in vals])
    return rows  # rows[r][c]: r = south->north, c = west->east


# --------------------------------------------------------------------------------------------------
# Index
# --------------------------------------------------------------------------------------------------
class MapIndex:
    """What the map needs from every active plugin, merged in load order (later plugins override)."""

    def __init__(self) -> None:
        self.plugins: list[Plugin] = []
        self.worlds: dict[int, dict[str, Any]] = {}
        self.world_cells: dict[int, dict[tuple[int, int], list[tuple[int, int, int]]]] = {}
        self.cell_meta: dict[int, dict[str, Any]] = {}        # cell form -> grid / water / name
        self.world_persist: dict[int, dict[int, dict[str, Any]]] = {}
        self.interiors: dict[int, list[tuple[int, int, int]]] = {}
        self.ref_cell: dict[int, int] = {}                     # persistent ref -> cell form (door destinations)
        self.ref_world: dict[int, int] = {}                    # persistent exterior ref -> worldspace
        self.bases: dict[int, tuple[str, tuple[int, ...], str]] = {}
        self.scol: dict[int, list[tuple[int, list[tuple[float, ...]]]]] = {}  # static collection -> its parts
        self.roads: dict[int, list[tuple[float, float, float, float, float]]] = {}  # world -> ROAD segments
        self.ltex: dict[int, tuple[str, Any]] = {}  # land texture -> ('icon', path) | ('txst', texture set)
        self.txst: dict[int, str] = {}              # texture set -> its diffuse (TX00)
        self.models: dict[int, str] = {}  # base -> its mesh ('meshes\\...nif')
        self.tree_billboards: dict[int, tuple[str, float, float]] = {}
        self.signature = ""
        self.source = ""
        self.build_seconds = 0.0

    # ---- scanning ----
    def scan(self, p: Plugin) -> None:
        mm = p.mm
        for off, size, label, gtype in p.groups(p.first, len(mm)):
            if gtype != 0:
                continue
            tag = struct.pack("<I", label)
            if tag == b"WRLD":
                self._scan_worlds(p, off + HEADER, off + size)
            elif tag == b"CELL":
                self._scan_interiors(p, off + HEADER, off + size)
            elif tag in OBND_TYPES:
                self._scan_bases(p, tag.decode(), off + HEADER, off + size)
            elif tag in (b"LTEX", b"TXST"):
                self._scan_textures(p, tag, off + HEADER, off + size)

    def _scan_textures(self, p: Plugin, tag: bytes, start: int, end: int) -> None:
        """LTEX -> its texture (Oblivion ICON under textures\\landscape, or a TXST), TXST -> its diffuse TX00."""
        for off, _size, _label, gtype in p.groups(start, end):
            if gtype != -1:
                continue
            _t, flags, fid, data = p.record(off)
            cid = p.canon(fid)
            if cid is None:
                continue
            table = self.ltex if tag == b"LTEX" else self.txst
            if flags & FLAG_DELETED:
                table.pop(cid, None)
                continue
            icon, tnam, tx00 = "", None, ""
            for t, v in _subrecords(data):
                if t == b"ICON":
                    icon = _cstr(v)
                elif t == b"TNAM" and len(v) >= 4:
                    tnam = p.canon(_I.unpack_from(v)[0])
                elif t == b"TX00":
                    tx00 = _cstr(v)
            if tag == b"TXST":
                if tx00:
                    self.txst[cid] = tx00
            elif tnam is not None:
                self.ltex[cid] = ("txst", tnam)
            elif icon:
                self.ltex[cid] = ("icon", "landscape\\" + icon)

    def _scan_bases(self, p: Plugin, kind: str, start: int, end: int) -> None:
        for off, size, label, gtype in p.groups(start, end):
            if gtype != -1:
                continue
            _t, flags, fid, data = p.record(off)
            cid = p.canon(fid)
            if cid is None:
                continue
            edid, bounds, model = "", None, ""
            tree_wh: Optional[tuple[float, float]] = None
            parts: list[tuple[int, list[tuple[float, ...]]]] = []
            part_id: Optional[int] = None
            for t, v in _subrecords(data):
                if t == b"EDID":
                    edid = _cstr(v).lower()
                elif t == b"OBND" and len(v) >= 12:
                    bounds = _H6.unpack_from(v)
                elif t == b"BNAM" and kind == "TREE" and len(v) >= 8:
                    tree_wh = struct.unpack_from("<2f", v)
                elif t == b"MODL" and not model:
                    model = model_path(_cstr(v))
                    if kind not in ("SCOL", "TREE") and bounds is not None:
                        break
                elif t == b"ONAM" and len(v) >= 4:  # SCOL: the static of the next DATA placements
                    part_id = p.canon(_I.unpack_from(v)[0])
                elif t == b"DATA" and part_id is not None and kind == "SCOL":
                    places = [struct.unpack_from("<7f", v, k) for k in range(0, len(v) - 27, 28)]
                    parts.append((part_id, [(pl[0], pl[1], pl[2], pl[5], pl[6] or 1.0) for pl in places]))
                    part_id = None
            if bounds is None:  # no OBND in Oblivion: trees from their billboard size, the rest from the mesh outline
                if kind == "TREE" and tree_wh and all(math.isfinite(x) for x in tree_wh):
                    r = int(min(900.0, max(48.0, tree_wh[0] * 0.3)))  # 60% of the billboard: the crown's core, not its spread
                    bounds = (-r, -r, 0, r, r, int(min(8000.0, max(64.0, tree_wh[1]))))
                elif model:
                    bounds = DEFAULT_BOUNDS
            big_fx = kind in ("MSTT", "ACTI") and bounds and min(bounds[3] - bounds[0], bounds[4] - bounds[1]) > 6000
            if kind == "TREE":
                self.tree_billboards.pop(cid, None)
            if flags & FLAG_DELETED or _skip_base(edid) or big_fx:  # big_fx: flyovers, explosions, smoke columns
                self.bases.pop(cid, None)
                self.scol.pop(cid, None)
                self.models.pop(cid, None)
            elif bounds and any(bounds):
                self.bases[cid] = (kind, bounds, edid)
                if model:
                    self.models[cid] = model
                else:
                    self.models.pop(cid, None)
                if (kind == "TREE" and model.endswith(".spt") and tree_wh
                        and all(math.isfinite(value) and value > 0 for value in tree_wh)):
                    stem = model.rsplit("\\", 1)[-1][:-4]
                    self.tree_billboards[cid] = (f"textures\\trees\\billboards\\{stem}.dds", *tree_wh)
                if parts:
                    self.scol[cid] = parts

    def _scan_worlds(self, p: Plugin, start: int, end: int) -> None:
        for off, size, label, gtype in p.groups(start, end):
            if gtype == -1:
                _t, flags, fid, data = p.record(off)
                wid = p.canon(fid)
                if wid is None:
                    continue
                w = self.worlds.setdefault(wid, {"id": wid})
                w["plugin"] = p.name
                for t, v in _subrecords(data):
                    if t == b"EDID":
                        w["edid"] = _cstr(v)
                    elif t == b"FULL":
                        w["name"] = _cstr(v)
                    elif t == b"WNAM" and len(v) >= 4:
                        w["parent"] = p.canon(_I.unpack_from(v)[0])
                    elif t == b"MNAM" and len(v) >= 16:
                        uw, uh, nwx, nwy, sex, sey = struct.unpack_from("<2i4h", v)
                        if (nwx, nwy, sex, sey) != (0, 0, 0, 0) and sex > nwx and nwy > sey:
                            w["bounds"] = [nwx, sey, sex, nwy]  # min cell x, min cell y, max cell x, max cell y
                    elif t == b"ONAM" and len(v) >= 12:
                        w["onam"] = list(_F3.unpack_from(v))
                    elif t == b"DNAM" and len(v) >= 8:
                        lh, wh = struct.unpack_from("<2f", v)
                        w["land_height"] = lh if math.isfinite(lh) and abs(lh) < 1e6 else -2048.0
                        w["water_height"] = wh if math.isfinite(wh) and abs(wh) < 1e6 else -1e9
                    elif t == b"ICON":
                        w["icon"] = _cstr(v)
                w.setdefault("water_height", 0.0)    # Oblivion has no DNAM: sea level is 0
                w.setdefault("land_height", -2048.0)
            elif gtype == 1:
                wid = p.canon(label)
                if wid is not None:
                    self._scan_world_children(p, wid, off + HEADER, off + size)

    def _scan_cell_record(self, p: Plugin, off: int) -> tuple[Optional[int], dict[str, Any]]:
        _t, flags, fid, data = p.record(off)
        cid = p.canon(fid)
        meta: dict[str, Any] = {}
        for t, v in _subrecords(data):
            if t == b"XCLC" and len(v) >= 8:
                meta["grid"] = struct.unpack_from("<2i", v)
            elif t == b"DATA" and len(v) >= 1:
                meta["flags"] = v[0]
            elif t == b"XCLW" and len(v) >= 4:
                wl = struct.unpack_from("<f", v)[0]
                meta["water"] = wl if math.isfinite(wl) and abs(wl) < 1e6 else None  # FLT_MAX = no water
            elif t == b"FULL":
                meta["name"] = _cstr(v)
            elif t == b"EDID":
                meta["edid"] = _cstr(v)
        return cid, meta

    def _scan_world_children(self, p: Plugin, wid: int, start: int, end: int) -> None:
        cells = self.world_cells.setdefault(wid, {})
        for off, size, label, gtype in p.groups(start, end):
            if gtype == -1:  # the world's ROAD network (the persistent CELL record needs nothing)
                if bytes(p.mm[off:off + 4]) == b"ROAD":
                    self._scan_road(p, wid, off)
                continue
            elif gtype == 6:  # persistent cell children: markers, doors, other persistent refs
                self._scan_persistent(p, wid, off + HEADER, off + size)
            elif gtype == 4:
                for boff, bsize, _bl, bt in p.groups(off + HEADER, off + size):
                    if bt != 5:
                        continue
                    grid_of: dict[int, tuple[int, int]] = {}
                    for coff, csize, clabel, ct in p.groups(boff + HEADER, boff + bsize):
                        if ct == -1:
                            cid, meta = self._scan_cell_record(p, coff)
                            if cid is None or "grid" not in meta:
                                continue
                            old = self.cell_meta.get(cid, {})
                            old.update(meta)
                            old["world"] = wid
                            self.cell_meta[cid] = old
                            grid_of[cid] = tuple(meta["grid"])
                        elif ct == 6:
                            cid = p.canon(clabel)
                            g = grid_of.get(cid) if cid is not None else None
                            if g is None and cid is not None and "grid" in self.cell_meta.get(cid, {}):
                                g = tuple(self.cell_meta[cid]["grid"])
                            if g is not None:
                                cells.setdefault(g, []).append((p.pos, coff, csize))

    def _scan_road(self, p: Plugin, wid: int, off: int) -> None:
        """ROAD: points (PGRP: x, y, z, link count) and, per point, the positions it links to (PGRR)."""
        _t, flags, _fid, data = p.record(off)
        if flags & FLAG_DELETED:
            return
        pts: list[tuple[float, float, float, int]] = []
        links = b""
        for t, v in _subrecords(data):
            if t == b"PGRP":
                pts = [struct.unpack_from("<3fB", v, k) for k in range(0, len(v) - 15, 16)]
            elif t == b"PGRR":
                links = v
        segs: list[tuple[float, float, float, float, float]] = []
        q = 0
        for x, y, z, n in pts:
            for _ in range(n):
                if q + 12 > len(links):
                    break
                x2, y2, z2 = struct.unpack_from("<3f", links, q)
                q += 12
                if (x, y) < (x2, y2) and all(math.isfinite(c) for c in (x, y, x2, y2)):  # each link is listed from both ends
                    segs.append((x, y, x2, y2, (z + z2) / 2))
        self.roads[wid] = segs  # the last plugin to define a world's roads wins

    def _scan_persistent(self, p: Plugin, wid: int, start: int, end: int) -> None:
        store = self.world_persist.setdefault(wid, {})
        for off, size, label, gtype in p.groups(start, end):
            if gtype == -1:
                continue
            for roff, rsize, _rl, rt in p.groups(off + HEADER, off + size):
                if rt != -1:
                    continue
                typ, flags, fid, data = p.record(roff)
                if typ != b"REFR":
                    continue
                rid = p.canon(fid)
                if rid is None:
                    continue
                ref = _ref_from(p, flags, data)
                if ref is None:
                    store.pop(rid, None)
                    continue
                store[rid] = ref
                self.ref_world[rid] = wid

    def _scan_interiors(self, p: Plugin, start: int, end: int) -> None:
        for boff, bsize, _l, bt in p.groups(start, end):
            if bt != 2:
                continue
            for soff, ssize, _sl, st in p.groups(boff + HEADER, boff + bsize):
                if st != 3:
                    continue
                for coff, csize, clabel, ct in p.groups(soff + HEADER, soff + ssize):
                    if ct == -1:
                        cid, meta = self._scan_cell_record(p, coff)
                        if cid is not None:
                            old = self.cell_meta.get(cid, {})
                            old.update(meta)
                            old["interior"] = True
                            self.cell_meta[cid] = old
                    elif ct == 6:
                        cid = p.canon(clabel)
                        if cid is None:
                            continue
                        self.interiors.setdefault(cid, []).append((p.pos, coff, csize))
                        # door destinations: which cell each persistent ref lives in (record headers only)
                        for goff, gsize, _gl, gt in p.groups(coff + HEADER, coff + csize):
                            if gt != 8:
                                continue
                            for roff, _rs, _rl, rt in p.groups(goff + HEADER, goff + gsize):
                                if rt == -1:
                                    rid = p.canon(_HDR.unpack_from(p.mm, roff)[3])
                                    if rid is not None:
                                        self.ref_cell[rid] = cid

    # ---- reading cells on demand ----
    def cell_refs(self, groups: list[tuple[int, int, int]], colors: Optional[list] = None) -> tuple[dict[int, dict[str, Any]], Optional[list[list[float]]]]:
        refs: dict[int, dict[str, Any]] = {}
        land = None
        for pidx, off, size in groups:
            p = self.plugins[pidx]
            for goff, gsize, _gl, gt in p.groups(off + HEADER, off + size):
                if gt not in (8, 9, 10):
                    continue
                for roff, _rs, _rl, rt in p.groups(goff + HEADER, goff + gsize):
                    if rt != -1:
                        continue
                    typ, flags, fid, data = p.record(roff)
                    if typ == b"LAND":
                        subs = list(_subrecords(data))
                        for t, v in subs:
                            if t == b"VHGT":
                                land = _decode_vhgt(v) or land
                        if colors is not None:
                            fields = tes4_land_fields(subs, p.canon)
                            if fields is not None:
                                colors[:] = [fields]
                        continue
                    if typ != b"REFR":
                        continue
                    rid = p.canon(fid)
                    if rid is None:
                        continue
                    ref = _ref_from(p, flags, data)
                    if ref is None:
                        refs.pop(rid, None)
                    else:
                        refs[rid] = ref
        return refs, land


def _signature(order: list[tuple[str, Path]]) -> str:
    h = hashlib.sha1()
    for name, path in order:
        try:
            st = path.stat()
            h.update(f"{name.lower()}|{st.st_size}|{int(st.st_mtime)};".encode())
        except OSError:
            h.update(name.lower().encode())
    return h.hexdigest()[:16]


# --------------------------------------------------------------------------------------------------
# Live map service
# --------------------------------------------------------------------------------------------------
# --------------------------------------------------------------------------------------------------
# Mesh outlines: the top-down shape of each object's real mesh (NIF), so buildings, walls, curved
# roads and rooms look like themselves instead of boxes. Meshes resolve like the game sees them
# through MO2: overwrite, enabled mods (highest priority first), Data, then the BSA archives.
# --------------------------------------------------------------------------------------------------
NIF_NODES = {"NiNode", "BSFadeNode", "BSLeafAnimNode", "BSTreeNode", "BSMultiBoundNode", "BSOrderedNode", "BSValueNode",
             "BSBlastNode", "BSDamageStage", "BSDebrisNode", "NiBillboardNode", "NiSwitchNode", "NiLODNode", "BSRangeNode",
             "NiSortAdjustNode", "BSMasterParticleSystem", "NiBSAnimationNode", "NiBSParticleNode"}
NIF_SHAPES = {"NiTriShape", "NiTriStrips", "BSSegmentedTriShape", "BSLODTriShape"}
NIF_SKIP_NAME = re.compile(r"editormarker|collision|^marker|occlu|fog", re.I)
SHAPE_RES = 112         # cells across the longest side of an outline
SHAPE_MIN_CELL = 8.0    # finest outline cell, in game units
SHAPE_MAX_TRIS = 120000
SHAPE_CACHE_VERSION = 5  # Bind each Oblivion mesh part to its NIF texture property.
DEFAULT_LAND_TEXTURE = 'landscape\\default.dds'  # what the engine paints where a LAND quadrant names no texture
TERRAIN_COLOR_VERSION = 3


def model_path(raw: str) -> str:
    """MODL as the archives store it: 'meshes\\architecture\\megaton\\wall01.nif'."""
    p = raw.strip().replace("/", "\\").lstrip("\\").lower()
    if not p:
        return ""
    return p if p.startswith("meshes\\") else "meshes\\" + p


class _Nif:
    """Just enough of a Gamebryo NIF for triangles in model space.

    Files with a block-size table (20.2.0.5+) are walked directly. Oblivion's (10.x to 20.0.0.5) have none, so the
    blocks the map needs (nodes, tri strips/shapes and their data) are found in index order between the others,
    and each is checked strictly before it is trusted: printable name, every reference pointing at the right kind
    of block, an orthonormal rotation, triangle indices inside the vertex list."""

    DATA_TYPES = ("NiTriShapeData", "NiTriStripsData")
    _NAME_AT = re.compile(rb"(?s)(?=[\x00-\x7f]\x00\x00\x00)")           # a short name's uint32 length
    _DATA_AT = re.compile(rb"(?s)(?=\x00\x00\x00\x00..[\x00-\xff]\x00\x01)")   # group 0, count, flags, has vertices
    _DATA_AT_OLD = re.compile(rb"(?s)(?=..\x00\x00\x01)")                     # pre-10.1.0.114: no group id

    def __init__(self, data: bytes) -> None:
        self.d = d = data
        nl = d.find(b"\n", 0, 80)
        if nl < 0 or not d.startswith((b"Gamebryo File Format", b"NetImmerse File Format")):
            raise ValueError("not a NIF")
        p = nl + 1
        (v,) = struct.unpack_from("<I", d, p)
        self.version = v
        p += 4
        if v < 0x0A000100:
            raise ValueError("NIF version %08X" % v)
        if v >= 0x14000003:
            p += 1                                    # endian
        self.user = 0
        if v >= 0x0A000108:
            (self.user,) = struct.unpack_from("<I", d, p)
            p += 4
        (nblocks,) = struct.unpack_from("<I", d, p)
        p += 4
        self.bsver = 0
        if self.user >= 3 and (v in (0x0A000102, 0x14020007, 0x14000005) or (0x0A010000 <= v <= 0x14000004 and self.user <= 11)):
            (self.bsver,) = struct.unpack_from("<I", d, p)
            p += 4
            p += 1 + d[p]                             # author
            if self.bsver > 130:
                p += 4
            if self.bsver < 131:
                p += 1 + d[p]                         # process script
            p += 1 + d[p]                             # export script
            if self.bsver >= 103:
                p += 1 + d[p]                         # max filepath
        self.bs202 = v == 0x14020007 and self.bsver > 0
        (ntypes,) = struct.unpack_from("<H", d, p)
        p += 2
        types = []
        for _ in range(ntypes):
            (n,) = struct.unpack_from("<I", d, p)
            types.append(d[p + 4:p + 4 + n].decode("latin-1"))
            p += 4 + n
        tix = struct.unpack_from("<%dH" % nblocks, d, p)
        p += 2 * nblocks
        self.names = [types[t & 0x7FFF] if (t & 0x7FFF) < len(types) else "" for t in tix]
        self.nb = nblocks
        sizes = None
        if v >= 0x14020005:
            sizes = struct.unpack_from("<%dI" % nblocks, d, p)
            p += 4 * nblocks
        self.strings: list[str] = []
        if v >= 0x14010001:
            nstr, _mx = struct.unpack_from("<II", d, p)
            p += 8
            for _ in range(nstr):
                (n,) = struct.unpack_from("<I", d, p)
                self.strings.append(d[p + 4:p + 4 + n].decode("latin-1"))
                p += 4 + n
        if v >= 0x05000006:
            (ngroups,) = struct.unpack_from("<I", d, p)
            p += 4 + 4 * ngroups
        self._texture_refs: dict[int, tuple[int, int]] = {}
        self._texture_paths: dict[int, str] = {}
        self._shape_textures: dict[int, int] = {}
        if sizes is not None:
            self.blocks = []
            for i in range(nblocks):
                self.blocks.append((self.names[i], p, sizes[i]))
                p += sizes[i]
            if p > len(d):
                raise ValueError("truncated NIF")
        else:
            self.blocks = [(n, -1, 0) for n in self.names]
            self._locate(p)
            if 0x0A010000 <= v <= 0x14000005:
                self._locate_textures(p)

    # ---- kinds of block a reference may point at (strict checks for files without block sizes) ----
    def _is(self, ref: int, test) -> bool:
        return ref == -1 or (0 <= ref < self.nb and test(self.names[ref]))

    @staticmethod
    def _extra_kind(n: str) -> bool:
        return n.endswith("ExtraData") or n in ("BSXFlags", "BSBound", "BSFurnitureMarker", "BSInvMarker")

    @staticmethod
    def _av_kind(n: str) -> bool:
        return (n in NIF_NODES or n in NIF_SHAPES or "Node" in n or "Light" in n or "Camera" in n
                or "Particle" in n or n.startswith("NiTri") and not n.endswith("Data"))

    def _av(self, p: int, strict: bool = False,
            properties: Optional[list[int]] = None) -> Optional[tuple[str, int, tuple[float, ...], int]]:
        """NiObjectNET + NiAVObject: name, flags, (translation, rotation, scale), end."""
        d = self.d
        if self.version >= 0x14010003:
            (name_i,) = struct.unpack_from("<i", d, p)
            name = self.strings[name_i] if 0 <= name_i < len(self.strings) else ""
            p += 4
        else:
            (n,) = struct.unpack_from("<I", d, p)
            raw = d[p + 4:p + 4 + n]
            if strict and (n > 255 or len(raw) < n or any(c < 32 or c == 127 for c in raw)):
                return None
            name = raw.decode("latin-1")
            p += 4 + n
        (n_extra,) = struct.unpack_from("<I", d, p)
        if strict and n_extra > 64:
            return None
        extras = struct.unpack_from("<%di" % n_extra, d, p + 4)
        p += 4 + 4 * n_extra
        (ctrl,) = struct.unpack_from("<i", d, p)
        p += 4
        if strict and not (all(self._is(r, self._extra_kind) for r in extras)
                           and self._is(ctrl, lambda n: n.endswith("Controller") or n.endswith("Manager"))):
            return None
        if self.bsver > 26:
            (flags,) = struct.unpack_from("<I", d, p)
            p += 4
        else:
            (flags,) = struct.unpack_from("<H", d, p)
            p += 2
        t = struct.unpack_from("<13f", d, p)
        p += 52
        if strict:
            if not all(math.isfinite(x) for x in t) or max(abs(x) for x in t[:3]) > 1e6 or not 1e-4 < t[12] < 1e4:
                return None
            r = t[3:12]
            for a in range(3):
                if abs(r[3 * a] ** 2 + r[3 * a + 1] ** 2 + r[3 * a + 2] ** 2 - 1.0) > 0.03:
                    return None
            for a, b in ((0, 1), (0, 2), (1, 2)):
                if abs(r[3 * a] * r[3 * b] + r[3 * a + 1] * r[3 * b + 1] + r[3 * a + 2] * r[3 * b + 2]) > 0.03:
                    return None
        if self.bsver <= 34:
            (n_props,) = struct.unpack_from("<I", d, p)
            if strict and n_props > 32:
                return None
            props = struct.unpack_from("<%di" % n_props, d, p + 4)
            p += 4 + 4 * n_props
            if strict and not all(r >= 0 and self._is(r, lambda n: n.endswith("Property")) for r in props):
                return None
            if properties is not None:
                properties.extend(props)
        (coll,) = struct.unpack_from("<i", d, p)
        p += 4                                        # collision object
        if strict and not self._is(coll, lambda n: n.startswith("bhk") or "Collision" in n):
            return None
        return name, flags, t, p

    def _node_end(self, p: int) -> Optional[int]:
        av = self._av(p, True)
        if not av:
            return None
        q = av[3]
        d = self.d
        (nc,) = struct.unpack_from("<I", d, q)
        if nc > 4096:
            return None
        kids = struct.unpack_from("<%di" % nc, d, q + 4)
        q += 4 + 4 * nc
        if not all(self._is(c, self._av_kind) for c in kids):
            return None
        if self.bsver < 130:
            (ne,) = struct.unpack_from("<I", d, q)
            if ne > 64:
                return None
            fx = struct.unpack_from("<%di" % ne, d, q + 4)
            q += 4 + 4 * ne
            if not all(self._is(c, lambda n: "Light" in n or "Effect" in n or "Texture" in n) for c in fx):
                return None
        return q

    def _shape_end(self, p: int) -> Optional[int]:
        av = self._av(p, True)
        if not av:
            return None
        q = av[3]
        d = self.d
        data_ref, skin = struct.unpack_from("<ii", d, q)
        q += 8
        if not (0 <= data_ref < self.nb and self.names[data_ref] in self.DATA_TYPES):
            return None
        if not self._is(skin, lambda n: "Skin" in n):
            return None
        if 0x0A000100 <= self.version <= 0x14010003:
            has = d[q]
            q += 1
            if has > 1:
                return None
            if has:
                (n,) = struct.unpack_from("<I", d, q)
                if n > 255:
                    return None
                q += 4 + n + 4
        return q

    def _locate(self, start: int) -> None:
        want = [i for i, n in enumerate(self.names) if n in NIF_NODES or n in NIF_SHAPES or n in self.DATA_TYPES]
        pos, prev = start, -1
        for i in want:
            hit = self._find(i, pos, exact=True) if i == prev + 1 else None
            if hit is None:
                hit = self._find(i, pos, exact=False)
            if hit is None:
                break
            off, end = hit
            self.blocks[i] = (self.names[i], off, end - off)
            pos, prev = end, i

    def _find(self, i: int, pos: int, exact: bool) -> Optional[tuple[int, int]]:
        typ = self.names[i]
        if typ in self.DATA_TYPES:
            def check(q: int) -> Optional[int]:
                g = self._parse_geometry(q, len(self.d), typ, True)
                return g[2] if g else None
            pat = self._DATA_AT if self.version >= 0x0A010072 else self._DATA_AT_OLD
        else:
            check = self._node_end if typ in NIF_NODES else self._shape_end
            pat = self._NAME_AT
        if exact:
            try:
                end = check(pos)
            except (struct.error, IndexError):
                end = None
            return (pos, end) if end else None
        for m in pat.finditer(self.d, pos, min(len(self.d), pos + 8_000_000)):
            q = m.start()
            try:
                end = check(q)
            except (struct.error, IndexError) as _err:
                _logging.getLogger("oblivion_bridge").warning("[live_map.py:914] failed: end = check(q): %r", _err)
                continue
            if end:
                return q, end
        return None

    def _texture_payload(self, p: int, end: int) -> Optional[int]:
        """Locate the data after a legacy texture or property's NiObjectNET header."""
        d = self.d
        (length,) = struct.unpack_from("<I", d, p)
        if length > 127 or p + 12 + length > end or any(c < 32 for c in d[p + 4:p + 4 + length]):
            return None
        p += 4 + length
        (count,) = struct.unpack_from("<I", d, p)
        if count > 32 or p + 8 + 4 * count > end:
            return None
        refs = struct.unpack_from(f"<{count + 1}i", d, p + 4)
        if not all(self._is(ref, self._extra_kind) for ref in refs[:-1]):
            return None
        if not self._is(refs[-1], lambda name: name.endswith("Controller")):
            return None
        return p + 8 + 4 * count

    def _texture_desc(self, p: int, end: int) -> Optional[tuple[int, int, int]]:
        source, clamp, filter_mode, uv_set = struct.unpack_from("<iIII", self.d, p)
        if not self._is(source, lambda name: name == "NiSourceTexture") or clamp > 3 or filter_mode > 7 or uv_set > 63:
            return None
        p += 16 + (4 if self.version <= 0x0A040001 else 0)
        transform = self.d[p]
        if transform > 1:
            return None
        p += 1 + (32 if transform else 0)
        return (source, uv_set, p) if p <= end else None

    def _legacy_texture_property(self, p: int, end: int) -> Optional[tuple[int, int, int]]:
        mode, count = struct.unpack_from("<II", self.d, p)
        if mode > 8 or count > 10:
            return None
        p += 8
        base, uv_set = -1, 0
        for slot in range(max(5, count)):
            has_texture = self.d[p]
            p += 1
            if has_texture > 1:
                return None
            if not has_texture:
                continue
            entry = self._texture_desc(p, end)
            if entry is None:
                return None
            source, uv, p = entry
            if slot == 0:
                base, uv_set = source, uv
            elif slot == 5:
                p += 24  # Bump luma scale, luma offset and 2 by 2 matrix.
        (shader_count,) = struct.unpack_from("<I", self.d, p)
        if shader_count > 16:
            return None
        p += 4
        for _ in range(shader_count):
            used = self.d[p]
            p += 1
            if used > 1:
                return None
            if used:
                entry = self._texture_desc(p, end)
                if entry is None:
                    return None
                p = entry[2] + 4  # Shader map index.
        return (base, uv_set, p) if p <= end else None

    def _legacy_texture_source(self, p: int, end: int) -> Optional[tuple[str, int]]:
        external, length = struct.unpack_from("<BI", self.d, p)
        if external > 1 or length > 512:
            return None
        start = p + 5
        p = start + length
        size = 17 + (1 if self.version >= 0x0A010067 else 0)
        if p + size > end:
            return None
        raw = self.d[start:p].rstrip(b"\0")
        if external and (not raw.lower().endswith((b".dds", b".tga", b".bmp")) or any(c < 32 for c in raw)):
            return None
        (pixel_ref,) = struct.unpack_from("<i", self.d, p)
        if not self._is(pixel_ref, lambda name: name in ("NiPixelData", "NiPersistentSrcTextureRendererData")):
            return None
        if any(flag > 1 for flag in self.d[p + 16:p + size]):
            return None
        return (raw.decode("cp1252", "replace") if external else "", p + size)

    def _locate_textures(self, start: int) -> None:
        """Resolve materials within the gaps between already identified geometry blocks."""
        anchors = [(i, p, size) for i, (_name, p, size) in enumerate(self.blocks) if p >= 0]
        left, pos = -1, start
        for right, end, size in anchors + [(self.nb, len(self.d), 0)]:
            for i in range(left + 1, right):
                kind = self.names[i]
                if kind not in ("NiTexturingProperty", "NiSourceTexture"):
                    continue
                for match in self._NAME_AT.finditer(self.d, pos, end):
                    try:
                        payload = self._texture_payload(match.start(), end)
                        if payload is None:
                            continue
                        if kind == "NiTexturingProperty":
                            parsed = self._legacy_texture_property(payload, end)
                            if parsed is None:
                                continue
                            source, uv_set, pos = parsed
                            self._texture_refs[i] = source, uv_set
                        else:
                            parsed_source = self._legacy_texture_source(payload, end)
                            if parsed_source is None:
                                continue
                            path, pos = parsed_source
                            self._texture_paths[i] = path
                    except (IndexError, struct.error) as _err:
                        _logging.getLogger("oblivion_bridge").warning("[live_map.py:1030] failed: payload = self._texture_payload(match.start(), end): %r", _err)
                        continue
                    break
            left, pos = right, end + size

    def texture_block_of(self, i: int) -> Optional[int]:
        return self._shape_textures.get(i)

    def triangles(self, spans=None) -> list[tuple[float, ...]]:
        """Every visible triangle as (x1, y1, z1, x2, y2, z2, x3, y3, z3) in model space."""
        out: list[tuple[float, ...]] = []
        self._corner_uv = []
        if not self.blocks or self.blocks[0][1] < 0:
            return out
        ident = ((1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0), (0.0, 0.0, 0.0), 1.0)
        self._shape_textures.clear()
        stack = [(0, ident, True, None)]
        seen: set[int] = set()
        while stack:
            i, (R, T, S), root, inherited = stack.pop()
            if i in seen or not 0 <= i < len(self.blocks):
                continue
            seen.add(i)
            typ, p, size = self.blocks[i]
            if p < 0 or (typ not in NIF_NODES and typ not in NIF_SHAPES):
                continue
            properties: list[int] = []
            av = self._av(p, properties=properties)
            if not av:
                continue
            name, flags, t, q = av
            if flags & 1 or NIF_SKIP_NAME.search(name):   # hidden, or editor/collision helpers
                continue
            texture = next((self._texture_refs[prop] for prop in properties if prop in self._texture_refs), inherited)
            if root:   # the root's own placement is replaced by the reference's
                R2, T2, S2 = R, T, S
            else:
                lr, lt, ls = t[3:12], t[0:3], t[12]
                R2 = tuple(sum(lr[3 * a + m] * R[3 * m + b] for m in range(3)) for a in range(3) for b in range(3))
                T2 = tuple(S * (lt[0] * R[b] + lt[1] * R[3 + b] + lt[2] * R[6 + b]) + T[b] for b in range(3))
                S2 = S * ls
            if typ in NIF_NODES:
                (nc,) = struct.unpack_from("<I", self.d, q)
                for c in struct.unpack_from("<%di" % nc, self.d, q + 4):
                    if c >= 0:
                        stack.append((c, (R2, T2, S2), False, texture))
                continue
            (data_ref,) = struct.unpack_from("<i", self.d, q)
            source, uv_set = texture if texture is not None else (None, 0)
            geo = self._geometry(data_ref, uv_set)
            if not geo:
                continue
            if source is not None:
                self._shape_textures[i] = source
            verts, tris = geo[0], geo[1]
            uv = geo[2] if len(geo) > 2 else None
            r = R2
            pts = []
            for k in range(0, len(verts), 3):
                x, y, z = verts[k], verts[k + 1], verts[k + 2]
                pts.append((S2 * (x * r[0] + y * r[3] + z * r[6]) + T2[0],
                            S2 * (x * r[1] + y * r[4] + z * r[7]) + T2[1],
                            S2 * (x * r[2] + y * r[5] + z * r[8]) + T2[2]))
            n = len(pts)
            first = len(out)
            for k in range(0, len(tris) - 2, 3):
                a, b, c = tris[k], tris[k + 1], tris[k + 2]
                if a < n and b < n and c < n and a != b and b != c and a != c:
                    out.append(pts[a] + pts[b] + pts[c])
                    if uv and 2 * c + 1 < len(uv):
                        self._corner_uv.append((uv[2 * a], uv[2 * a + 1], uv[2 * b], uv[2 * b + 1], uv[2 * c], uv[2 * c + 1]))
                    else:
                        self._corner_uv.append(None)
            if spans is not None and len(out) > first:
                spans.append((i, first, len(out)))  # which shape block made these triangles
            if len(out) > SHAPE_MAX_TRIS:
                break
        return out

    def block_types(self) -> list[str]:
        return [b[0] for b in self.blocks]

    def texture_of(self, i: int) -> Optional[str]:
        """The texture a block names (the map colours each part by it). Files without block sizes: the n-th
        NiSourceTexture is the n-th texture path in the file."""
        typ, p, size = self.blocks[i]
        if i in self._texture_paths:
            return self._texture_paths[i] or None
        if p >= 0 and size > 0:
            return nif_block_texture(self.d, typ, p, p + size, self.strings)
        if typ != "NiSourceTexture":
            return None
        if getattr(self, "_source_paths", None) is None:
            srcs = [k for k, b in enumerate(self.blocks) if b[0] == "NiSourceTexture"]
            paths = [m.group(0).decode("cp1252", "replace") for m in NIF_TEXTURE.finditer(self.d)]
            self._source_paths = dict(zip(srcs, paths)) if len(srcs) == len(paths) else {}
        return self._source_paths.get(i)

    def _geometry(self, i: int, uv_set: int = 0) -> Optional[tuple[tuple[float, ...], tuple[int, ...], Optional[tuple[float, ...]]]]:
        if not 0 <= i < len(self.blocks):
            return None
        typ, p, size = self.blocks[i]
        if p < 0 or typ not in self.DATA_TYPES:
            return None
        try:
            g = self._parse_geometry(p, p + size if size else len(self.d), typ, False, uv_set)
        except (struct.error, IndexError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1136] failed: g = self._parse_geometry(p, p + size if size else len(self.d), typ, Fa: %r", _err)
            return None
        return (g[0], g[1], getattr(self, "_parsed_uv", None)) if g else None

    def _parse_geometry(self, p: int, end: int, typ: str, strict: bool, uv_set: int = 0):
        """NiGeometryData + NiTriShapeData/NiTriStripsData: (vertices, triangle indices, end) or None."""
        d, v = self.d, self.version
        start = p
        if v >= 0x0A010072:
            p += 4                                    # group id
        (nv,) = struct.unpack_from("<H", d, p)
        p += 2
        if v >= 0x0A010000:
            p += 2                                    # keep / compress flags
        if d[p] != 1 or nv == 0:
            return None
        p += 1
        verts = struct.unpack_from("<%df" % (3 * nv), d, p)
        p += 12 * nv
        if strict and not all(math.isfinite(x) and abs(x) < 1e7 for x in verts):
            return None
        (flags,) = struct.unpack_from("<H", d, p)
        p += 2
        if self.bs202 and self.bsver > 34:
            p += 4                                    # material CRC
        if d[p] > 1:
            return None
        if d[p]:                                      # normals (+ tangent space)
            p += 1 + 12 * nv + (24 * nv if flags & 4096 else 0)
        else:
            p += 1
        cx, cy, cz, rad = struct.unpack_from("<4f", d, p)
        p += 16
        if strict and not (all(math.isfinite(x) for x in (cx, cy, cz, rad)) and 0 <= rad < 1e7):
            return None
        if d[p] > 1:
            return None
        p += 1 + (16 * nv if d[p] else 0)             # vertex colours
        nuv = (flags & 1) if self.bs202 else (flags & 63)
        if strict and nuv > 8:
            return None
        self._parsed_uv = None
        uv_start = p + 8 * nv * uv_set
        if uv_set < nuv and uv_start + 8 * nv <= end:
            self._parsed_uv = struct.unpack_from("<%df" % (2 * nv), d, uv_start)
        p += 8 * nv * nuv
        (cons,) = struct.unpack_from("<H", d, p)
        p += 2
        if strict and cons not in (0, 0x4000, 0x8000):
            return None
        if v >= 0x14000004:
            (add,) = struct.unpack_from("<i", d, p)
            p += 4
            if strict and not -1 <= add < self.nb:
                return None
        (ntri,) = struct.unpack_from("<H", d, p)
        p += 2
        if typ == "NiTriShapeData":
            (npts,) = struct.unpack_from("<I", d, p)
            p += 4
            has = 1
            if v >= 0x0A010000:
                has = d[p]
                p += 1
            if has and npts == 3 * ntri and p + 6 * ntri <= end:
                tris = struct.unpack_from("<%dH" % (3 * ntri), d, p)
                p += 6 * ntri
            elif strict:
                return None
            else:
                return verts, self._tris_from_end(start + 13 + 12 * nv, end), end
            (nm,) = struct.unpack_from("<H", d, p)
            p += 2
            for _ in range(nm):
                (c,) = struct.unpack_from("<H", d, p)
                p += 2 + 2 * c
            if strict and (has > 1 or (tris and max(tris) >= nv) or p > end):
                return None
            return verts, tris, p
        (ns,) = struct.unpack_from("<H", d, p)
        p += 2
        lens = struct.unpack_from("<%dH" % ns, d, p)
        p += 2 * ns
        has = 1
        if v >= 0x0A000103:
            has = d[p]
            p += 1
        if has > 1 or not has:
            return None
        if strict and (ns == 0 or sum(max(0, ln - 2) for ln in lens) != ntri):
            return None
        tris: list[int] = []
        for ln in lens:
            if p + 2 * ln > end:
                return None
            s = struct.unpack_from("<%dH" % ln, d, p)
            p += 2 * ln
            if strict and s and max(s) >= nv:
                return None
            for k in range(ln - 2):
                a, b, c = (s[k], s[k + 1], s[k + 2]) if k % 2 == 0 else (s[k + 1], s[k], s[k + 2])
                tris += (a, b, c)
        return verts, tuple(tris), p

    def _tris_from_end(self, lo: int, end: int) -> tuple[int, ...]:
        """Fallback when an unexpected field moved things: the list sits just before the match groups (usually none)."""
        d = self.d
        if end - 2 < lo or struct.unpack_from("<H", d, end - 2)[0] != 0:
            return ()
        for ntri in range(min(65535, (end - 2 - lo) // 6), 0, -1):
            q = end - 2 - 6 * ntri
            if q - 7 >= lo and struct.unpack_from("<HIB", d, q - 7) == (ntri, 3 * ntri, 1):
                return struct.unpack_from("<%dH" % (3 * ntri), d, q)
        return ()


def _outline(tris: list[tuple[float, ...]]) -> Optional[dict[str, Any]]:
    """Two top-down layers on one grid: 'f' = flat surfaces (floors, roofs, roads), 'w' = steep ones (walls).
    Each set cell also keeps the height range it covers (4 bits low, 4 bits high, over the mesh's height), so an
    interior can be cut like a floor plan: the walls at waist height and the floor under the player's feet."""
    if not tris:
        return None
    xs = [t[k] for t in tris for k in (0, 3, 6)]
    ys = [t[k] for t in tris for k in (1, 4, 7)]
    zs_ = [t[k] for t in tris for k in (2, 5, 8)]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    z0, z1 = min(zs_), max(zs_)
    zq = max(1.0, (z1 - z0) / 15.0)
    cs = max(SHAPE_MIN_CELL, max(x1 - x0, y1 - y0) / SHAPE_RES)
    gw, gh = int((x1 - x0) / cs) + 1, int((y1 - y0) / cs) + 1
    if gw * gh > (SHAPE_RES + 2) ** 2:
        return None
    n = gw * gh
    layers = {"f": ([16] * n, [-1] * n), "w": ([16] * n, [-1] * n)}

    def mark(layer: str, x: float, y: float, z: float) -> None:
        c, r = int((x - x0) / cs), int((y - y0) / cs)
        if 0 <= c < gw and 0 <= r < gh:
            k = r * gw + c
            q = min(15, max(0, int((z - z0) / zq + 0.5)))
            lo, hi = layers[layer]
            if q < lo[k]:
                lo[k] = q
            if q > hi[k]:
                hi[k] = q

    def line(layer: str, ax: float, ay: float, az: float, bx: float, by: float, bz: float) -> None:
        steps = int(max(abs(bx - ax), abs(by - ay)) / (cs * 0.5)) + 1
        for s in range(steps + 1):
            f = s / steps
            mark(layer, ax + (bx - ax) * f, ay + (by - ay) * f, az + (bz - az) * f)

    for ax, ay, az, bx, by, bz, cx, cy, cz in tris:
        ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        ln = math.sqrt(nx * nx + ny * ny + nz * nz)
        if ln <= 1e-9:
            continue
        if abs(nz) / ln < 0.5:                        # steeper than 60 degrees: a wall seen from above is its edges
            line("w", ax, ay, az, bx, by, bz)
            line("w", bx, by, bz, cx, cy, cz)
            line("w", cx, cy, cz, ax, ay, az)
            continue
        c0, c1 = max(0, int((min(ax, bx, cx) - x0) / cs)), min(gw - 1, int((max(ax, bx, cx) - x0) / cs))
        r0, r1 = max(0, int((min(ay, by, cy) - y0) / cs)), min(gh - 1, int((max(ay, by, cy) - y0) / cs))
        den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(den) < 1e-9:
            continue
        for r in range(r0, r1 + 1):
            py = y0 + (r + 0.5) * cs
            for c in range(c0, c1 + 1):
                px = x0 + (c + 0.5) * cs
                l1 = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / den
                l2 = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / den
                if l1 >= -0.02 and l2 >= -0.02 and l1 + l2 <= 1.02:
                    mark("f", px, py, l1 * az + l2 * bz + (1 - l1 - l2) * cz)
        mark("f", ax, ay, az)
        mark("f", bx, by, bz)
        mark("f", cx, cy, cz)
    out: dict[str, Any] = {"b": [round(x0, 1), round(y0, 1), round(cs, 3), gw, gh, round(z0, 1), round(zq, 3)]}
    for name, (lo, hi) in layers.items():
        bits = bytearray((n + 7) // 8)
        zb = bytearray()
        for k in range(n):
            if hi[k] >= 0:
                bits[k >> 3] |= 1 << (k & 7)
                zb.append((lo[k] << 4) | hi[k])
        out[name] = base64.b64encode(bytes(bits)).decode("ascii")
        out[name + "z"] = base64.b64encode(bytes(zb)).decode("ascii")
    if not out["fz"] and not out["wz"]:
        return None
    return out


def asset_folders(game_root: Path) -> list[Path]:
    """Folders the game reads loose files from, highest priority first: MO2 overwrite, enabled mods, then Data."""
    game_root = Path(game_root).resolve()
    out: list[Path] = []
    mo2 = find_mo2_instance(game_root)
    if mo2:
        out.append(mo2["overwrite"])
        try:
            lines = (mo2["profile"] / "modlist.txt").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        out += [mo2["mods"] / line[1:].strip() for line in lines if line.startswith("+")]
    out.append(game_root / "Data")
    return [p for p in out if p.is_dir()]


class MeshLibrary:
    """Finds a mesh the way the game would (loose files beat archives) and turns it into an outline."""

    def __init__(self, game_root: Path, plugin_order: list[str]) -> None:
        self.folders = asset_folders(game_root)
        self.plugin_order = [n.rsplit(".", 1)[0].lower() for n in plugin_order]
        self._bsas: Optional[list[Any]] = None

    def _archives(self) -> list[Any]:
        if self._bsas is None:
            from .game_assets import Tes4Bsa
            found: dict[str, Path] = {}
            for folder in reversed(self.folders):          # a mod's copy of an archive beats Data's
                for f in folder.glob("*.bsa"):
                    low = f.name.lower()
                    if any(s in low for s in ("voices", "sound", "music")):
                        continue
                    found[low] = f

            def rank(item: tuple[str, Path]) -> tuple[int, str]:
                stem = item[0][:-4]
                hits = [i for i, p in enumerate(self.plugin_order) if stem == p or stem.startswith(p + " - ")]
                return (hits[0] if hits else -1, item[0])
            arcs = []
            for low, f in sorted(found.items(), key=rank):      # later archives win
                try:
                    arcs.append(Tes4Bsa(f))
                except Exception as _err:
                    _logging.getLogger("oblivion_bridge").warning("[live_map.py:1373] failed: arcs.append(Tes4Bsa(f)): %r", _err)
                    continue
            self._bsas = arcs[::-1]
        return self._bsas

    def locate(self, model: str) -> tuple[str, Any]:
        """('loose', Path) or ('bsa', archive) or ('', None), plus a stamp that changes when the file does."""
        rel = model.replace("\\", os.sep)
        for folder in self.folders:
            f = folder / rel
            if f.is_file():
                return "loose", f
        for arc in self._archives():
            if model in arc.index:
                return "bsa", arc
        return "", None

    @staticmethod
    def stamp(where: str, src: Any) -> str:
        try:
            if where == "loose":
                st = src.stat()
                return f"L|{st.st_size}|{int(st.st_mtime)}|{src}"
            if where == "bsa":
                st = src.path.stat()
                return f"B|{st.st_size}|{int(st.st_mtime)}|{src.path.name}"
        except OSError as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1399] failed: if where == 'loose': st = src.stat() return f'L|{st.st_size}|{int(st.s: %r", _err)
            pass
        return ""

    @staticmethod
    def read(where: str, src: Any, model: str) -> Optional[bytes]:
        try:
            if where == "loose":
                return src.read_bytes()
            if where == "bsa":
                return src.read(model)
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1410] failed: if where == 'loose': return src.read_bytes(): %r", _err)
            return None
        return None

    @staticmethod
    def outline(data: Optional[bytes]) -> Optional[dict[str, Any]]:
        if not data:
            return None
        try:
            return _outline(_Nif(data).triangles())
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1420] failed: return _outline(_Nif(data).triangles()): %r", _err)
            return None

    def tree_outline(self, path: str, width: float, height: float) -> Optional[dict[str, Any]]:
        """Place the original Oblivion tree image on two crossed, alpha-tested cards."""
        where, src = self.locate(path)
        data = self.read(where, src, path)
        if not data:
            return None
        radius = width * 0.5
        triangles = []
        for x, y in ((radius, 0), (0, radius)):
            a, b = (-x, -y, 0), (x, y, 0)
            c, d = (x, y, height), (-x, -y, height)
            triangles.extend((a + b + c, a + c + d))
        uv = [(0, 1, 1, 1, 1, 0), (0, 1, 1, 0, 0, 0)] * 2
        rgb = texture_mean_rgb(data) or (80, 106, 62)
        mesh = model_mesh([(rgb, triangles, uv, path)])
        if mesh is None:
            return None
        return {"b": [-radius, -radius, width, 1, 1, 0, height / 15], "rgb": rgb, "m": mesh}


class LiveMap:
    def __init__(self, game_root: str | Path, cache_dir: str | Path | None = None) -> None:
        self.root = Path(game_root)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._index: Optional[MapIndex] = None
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self.error = ""
        self.state = "idle"
        self._terrain_cache: dict[int, bytes] = {}
        self._ground_cache: dict[tuple[int, int, int], bytes] = {}
        self._ground_lock = threading.Lock()
        self._local_cache: dict[tuple, dict[str, Any]] = {}
        self._last_exterior: Optional[dict[str, Any]] = None
        self._seen: dict[str, dict[str, list[str]]] = {}
        self._seen_path: Optional[Path] = None
        self._shape_lock = threading.Lock()
        self._model_ids: dict[str, int] = {}
        self._id_models: list[str] = []
        self._shapes: dict[str, Optional[dict[str, Any]]] = {}
        self._shape_todo: list[str] = []
        self._shape_queued: set[str] = set()
        self._shape_thread: Optional[threading.Thread] = None
        self._shape_disk: dict[str, Any] = {}
        self._meshes: Optional[MeshLibrary] = None
        self._textures: Optional[TextureColors] = None
        self._texture_lock = threading.Lock()

    def _texture_colors(self) -> Optional[TextureColors]:
        idx = self._index
        if not idx:
            return None
        with self._texture_lock:
            if self._textures is None:
                lib = MeshLibrary(self.root, [p.name for p in idx.plugins])  # its own: the shape worker owns _meshes

                def read(path: str) -> Optional[bytes]:
                    where, src = lib.locate(path)
                    return lib.read(where, src, path) if where else None

                self._textures = TextureColors(read)
            return self._textures

    def _ltex_path(self, idx: MapIndex, fid: Optional[int]) -> str:
        entry = idx.ltex.get(fid)
        if entry is not None:
            kind, value = entry
            path = value if kind == "icon" else idx.txst.get(value, "")
            if path:
                return path
        return DEFAULT_LAND_TEXTURE

    def _ltex_rgb(self, fid: Optional[int]) -> tuple[int, int, int]:
        idx, tex = self._index, self._texture_colors()
        if tex is None or idx is None:
            return (118, 108, 90)
        return tex.color(self._ltex_path(idx, fid))

    def _land_colors(self, fields: Optional[dict]) -> Optional[Tes4LandColors]:
        return Tes4LandColors(fields, self._ltex_rgb) if fields else None

    # ---- lifecycle ----
    def start(self) -> None:
        with self._lock:
            if self._thread is not None or self._index is not None:
                return
            self.state = "building"
            self._thread = threading.Thread(target=self._build, name="live-map-index", daemon=True)
            self._thread.start()

    def _build(self) -> None:
        t0 = time.time()
        try:
            order, source = resolve_load_order(self.root)
            idx = MapIndex()
            idx.source = source
            names = {name.lower(): i for i, (name, _p) in enumerate(order)}
            for i, (name, path) in enumerate(order):
                try:
                    p = Plugin(name, path, i, names)
                except Exception as _err:
                    _logging.getLogger("oblivion_bridge").warning("[live_map.py:1524] failed: p = Plugin(name, path, i, names): %r", _err)
                    continue
                p.pos = len(idx.plugins)
                idx.plugins.append(p)
            for p in idx.plugins:
                try:
                    idx.scan(p)
                except Exception as _err:
                    _logging.getLogger("oblivion_bridge").warning("[live_map.py:1531] failed: idx.scan(p): %r", _err)
                    continue  # one unreadable plugin must not cost the whole map
            idx.signature = _signature(order)
            idx.build_seconds = round(time.time() - t0, 2)
            with self._lock:
                self._index = idx
                self.state = "ready"
        except Exception as exc:  # never take the bridge down over the map
            self.error = f"{type(exc).__name__}: {exc}"
            self.state = "error"

    def ready(self) -> bool:
        return self._index is not None

    def status(self) -> dict[str, Any]:
        idx = self._index
        return {
            "state": self.state,
            "error": self.error,
            "plugins": len(idx.plugins) if idx else 0,
            "load_order_source": idx.source if idx else "",
            "build_seconds": idx.build_seconds if idx else 0,
        }

    # ---- helpers ----
    @staticmethod
    def _hex_id(v: Any) -> Optional[int]:
        try:
            s = str(v or "").strip()
            return int(s, 16) if s else None
        except ValueError:
            return None

    def _world_for(self, pose: dict[str, Any]) -> Optional[int]:
        idx = self._index
        if not idx:
            return None
        wid = self._hex_id(pose.get("world_id"))
        if wid in idx.worlds:
            return wid
        name = str(pose.get("world_name") or "").lower()
        if name:  # load order differs from the file we read: match by name and the low form-ID bits
            low = (wid or 0) & 0xFFFFFF
            hits = [k for k, w in idx.worlds.items() if str(w.get("name") or "").lower() == name]
            exact = [k for k in hits if (k & 0xFFFFFF) == low]
            if exact or hits:
                return (exact or hits)[-1]
        return None

    def _cell_for(self, pose: dict[str, Any]) -> Optional[int]:
        idx = self._index
        if not idx:
            return None
        cid = self._hex_id(pose.get("cell_id"))
        if cid in idx.interiors:
            return cid
        low = (cid or 0) & 0xFFFFFF
        name = str(pose.get("cell_name") or "").lower()
        hits = [k for k in idx.interiors if (k & 0xFFFFFF) == low]
        if len(hits) > 1 and name:
            hits = [k for k in hits if str(idx.cell_meta.get(k, {}).get("name") or "").lower() == name] or hits
        return hits[-1] if hits else None

    def _map_world(self, wid: int) -> tuple[int, list[float]]:
        """The worldspace whose map shows this one, and the offset (scale, dx, dy) onto it (ONAM)."""
        idx = self._index
        assert idx
        w = idx.worlds.get(wid, {})
        parent = w.get("parent")
        # Oblivion's city worldspaces sit at their real place in Tamriel (no ONAM): the world map is Cyrodiil's.
        if parent in idx.worlds and parent != wid and idx.worlds[parent].get("bounds"):
            return parent, w.get("onam") or [1.0, 0.0, 0.0]
        return wid, [1.0, 0.0, 0.0]

    # ---- place names ----
    def markers(self, wid: int, who: str = "") -> list[dict[str, Any]]:
        idx = self._index
        if not idx:
            return []
        seen = self._seen_for(who, wid) if who else set()
        # A child worldspace drawn on this map (Megaton, Freeside...) keeps its markers in its own world; they
        # belong on this map too, moved through the child's offset (ONAM).
        sources: list[tuple[int, list[float]]] = [(wid, [1.0, 0.0, 0.0])]
        for cid, cw in idx.worlds.items():
            if cid != wid and cw.get("parent") == wid:
                mid, onam = self._map_world(cid)
                if mid == wid:
                    sources.append((cid, onam))
        out = []
        for src, (sc, dx, dy) in sources:
            for rid, r in idx.world_persist.get(src, {}).items():
                if r.get("base") != MARKER_BASE and not r.get("marker"):
                    continue
                name = r.get("name") or ""
                if not name:
                    continue
                kind = MARKER_TYPES.get(int(r.get("mtype") or 0), "")
                out.append({"id": f"{rid:08X}", "name": name, "type": kind, "x": round(r["x"] * sc + dx), "y": round(r["y"] * sc + dy),
                            "visible": bool(int(r.get("mflags") or 0) & 1), "seen": f"{rid:08X}" in seen})
        return out

    # ---- places the player has been (the Pip-Boy only marks what you have found) ----
    def _seen_for(self, who: str, wid: int) -> set[str]:
        return set((self._seen.get(who) or {}).get(f"{wid:08X}") or [])

    def load_seen(self, path: Path) -> None:
        if self._seen_path == path:
            return
        self._seen_path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._seen = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self._seen = {}

    def note_pose(self, pose: dict[str, Any], who: str, path: Path) -> None:
        """Markers within reach of where the player stands count as found, kept per character."""
        if not self._index or not isinstance(pose, dict) or pose.get("interior") or "x" not in pose:
            return
        self.load_seen(path)
        wid = self._world_for(pose)
        if wid is None:
            return
        mid, (sc, dx, dy) = self._map_world(wid)
        try:
            x, y = float(pose["x"]) * sc + dx, float(pose["y"]) * sc + dy
        except (TypeError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1657] failed: x, y = (float(pose['x']) * sc + dx, float(pose['y']) * sc + dy): %r", _err)
            return
        known = self._seen.setdefault(who, {}).setdefault(f"{mid:08X}", [])
        have = set(known)
        added = [m["id"] for m in self.markers(mid) if m["id"] not in have and math.hypot(m["x"] - x, m["y"] - y) <= SEEN_REACH]
        if wid != mid:  # inside a child worldspace: its own markers count too
            added += [m["id"] for m in self.markers(wid) if m["id"] not in have and math.hypot(m["x"] - float(pose["x"]), m["y"] - float(pose["y"])) <= SEEN_REACH]
        added = list(dict.fromkeys(added))
        if not added:
            return
        known.extend(added)
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._seen, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1672] failed: tmp = path.with_suffix('.tmp'): %r", _err)
            pass

    def place_name(self, pose: dict[str, Any]) -> Optional[str]:
        """'Goodsprings' for the unnamed exterior cells around Goodsprings; 'near X' a little further out."""
        if not pose or pose.get("interior") or not self._index:
            return None
        if str(pose.get("cell_name") or "").strip():
            return None
        wid = self._world_for(pose)
        if wid is None:
            return None
        try:
            x, y = float(pose["x"]), float(pose["y"])
        except (KeyError, TypeError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1686] failed: x, y = (float(pose['x']), float(pose['y'])): %r", _err)
            return None
        best, best_d = None, 1e18
        child = self._map_world(wid)[0] != wid  # Freeside, the Strip...: the worldspace name already says where
        for m in self.markers(wid):
            d = math.hypot(m["x"] - x, m["y"] - y)
            if d < best_d:
                best, best_d = m, d
        world = str(pose.get("world_name") or "")
        if best is None:
            return None
        if best_d <= (1800 if child else 5200):
            return best["name"]
        if child:
            return None
        if best_d <= 16000:
            return f"{world}, near {best['name']}" if world else f"near {best['name']}"
        return None

    # ---- world map ----
    def world_view(self, pose: dict[str, Any], who: str = "") -> Optional[dict[str, Any]]:
        idx = self._index
        if not idx:
            return None
        if pose and not pose.get("interior"):
            self._last_exterior = dict(pose)
        ext = pose if pose and not pose.get("interior") else (self._last_exterior or {})
        wid = self._world_for(ext) if ext else None
        if wid is None:
            wid = next((k for k, w in idx.worlds.items() if str(w.get("edid", "")).lower() == DEFAULT_WORLD), None)
        if wid is None:
            return None
        mid, (sc, dx, dy) = self._map_world(wid)
        w = idx.worlds.get(mid, {})
        b = self._bounds(mid)
        pin = None
        if ext and "x" in ext:
            try:
                pin = {"x": float(ext["x"]) * sc + dx, "y": float(ext["y"]) * sc + dy, "heading": float(ext.get("heading") or 0),
                       "stale": bool(pose.get("interior")) if pose else True}
            except (TypeError, ValueError):
                pin = None
        return {
            "world": f"{mid:08X}", "name": w.get("name") or w.get("edid") or "World", "edid": w.get("edid", ""),
            "in_world": f"{wid:08X}", "in_name": idx.worlds.get(wid, {}).get("name", ""),
            "bounds": b, "cell": CELL, "markers": self.markers(mid, who), "pin": pin,
            "terrain": f"/api/map/terrain?w={mid:08X}&v={idx.signature}&c={TERRAIN_COLOR_VERSION}",
        }

    def _data_bounds(self, wid: int) -> list[int]:
        idx = self._index
        cells = idx.world_cells.get(wid, {}) if idx else {}
        if not cells:
            return [-8, -8, 8, 8]
        xs = [g[0] for g in cells]
        ys = [g[1] for g in cells]
        return [min(xs), min(ys), max(xs), max(ys)]

    def _bounds(self, wid: int) -> list[int]:
        """Map area: the worldspace's own map bounds (MNAM) cut down to the cells that exist (DLC worlds often
        copy the Mojave's MNAM); a worldspace without MNAM uses the extent of its cells."""
        idx = self._index
        data = self._data_bounds(wid)
        mn = (idx.worlds.get(wid, {}).get("bounds") if idx else None) or None
        if not mn:
            return data
        cut = [max(mn[0], data[0]), max(mn[1], data[1]), min(mn[2], data[2]), min(mn[3], data[3])]
        if cut[0] > cut[2] or cut[1] > cut[3]:
            return data
        return cut

    def terrain(self, wid_hex: str) -> Optional[bytes]:
        """World map terrain: uint32 JSON length, JSON header, then int16 heights (/4) row-major north->south."""
        idx = self._index
        wid = self._hex_id(wid_hex)
        if not idx or wid is None or wid not in idx.worlds:
            return None
        with self._build_lock:
            if wid in self._terrain_cache:
                return self._terrain_cache[wid]
            cache_file = None
            if self.cache_dir:
                cache_file = self.cache_dir / f"terrain_{wid:08X}_c{TERRAIN_COLOR_VERSION}_{idx.signature}.bin"
                if cache_file.is_file():
                    data = cache_file.read_bytes()
                    self._terrain_cache[wid] = data
                    return data
            data = self._build_terrain(wid)
            self._terrain_cache[wid] = data
            if cache_file:
                try:
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    for old in cache_file.parent.glob(f"terrain_{wid:08X}_*.bin"):
                        old.unlink(missing_ok=True)
                    cache_file.write_bytes(data)
                except OSError as _err:
                    _logging.getLogger("oblivion_bridge").warning("[live_map.py:1781] failed: cache_file.parent.mkdir(parents=True, exist_ok=True): %r", _err)
                    pass
            return data

    def _build_terrain(self, wid: int) -> bytes:
        idx = self._index
        assert idx
        w = idx.worlds[wid]
        minx, miny, maxx, maxy = self._bounds(wid)
        ncx, ncy = maxx - minx + 1, maxy - miny + 1
        per = 32
        while per > 4 and max(ncx, ncy) * per > 2200:
            per //= 2
        step = (GRID - 1) // per
        width, height = ncx * per, ncy * per
        NO = -32768
        grid = [NO] * (width * height)
        default_land = float(w.get("land_height", -2048.0))
        default_water = float(w.get("water_height", -1e9))
        water: list[float] = []
        roads: list[list[float]] = []
        color_per = 64 if max(ncx, ncy) * 64 <= 4200 else 32
        color_w = ncx * color_per
        rgb = bytearray(color_w * ncy * color_per * 3)
        tex = self._texture_colors()

        def landscape_image(fid: Optional[int]) -> Optional[bytes]:
            return tex.image(self._ltex_path(idx, fid)) if tex is not None else None

        cells = idx.world_cells.get(wid, {})
        road_bases = {k for k, (kind, _b, ed) in idx.bases.items() if kind in ("STAT", "SCOL") and ROAD_RE.search(ed) and not ROAD_SKIP_RE.search(ed)}
        for gy in range(maxy, miny - 1, -1):
            for gx in range(minx, maxx + 1):
                groups = cells.get((gx, gy))
                wl = None
                land = None
                fields: list = []
                if groups:
                    refs, land = idx.cell_refs(groups, fields)
                    for r in refs.values():
                        if r["base"] in road_bases:
                            kind, bnd, _ed = idx.bases[r["base"]]
                            roads.append([round(r["x"]), round(r["y"]), round(r["rz"], 3), round((bnd[3] - bnd[0]) * r["s"]),
                                          round((bnd[4] - bnd[1]) * r["s"])])
                cmeta = self._cell_meta_at(wid, gx, gy)
                if cmeta and (cmeta.get("flags", 0) & 0x02):
                    wl = cmeta.get("water", default_water)
                    wl = wl if isinstance(wl, (int, float)) and abs(wl) < 1e6 else None
                water.append(round(wl, 1) if wl is not None and wl > -1e8 else -99999.0)
                shades = self._land_colors(fields[0]) if fields else None
                if shades is not None:
                    cy0 = (maxy - gy) * color_per
                    detail = shades.paint(landscape_image, color_per, gx, gy)
                    for r in range(color_per):
                        row_bytes = color_per * 3
                        at = ((cy0 + r) * color_w + (gx - minx) * color_per) * 3
                        source = (color_per - 1 - r) * row_bytes
                        rgb[at:at + row_bytes] = detail[source:source + row_bytes]
                ox = (gx - minx) * per
                oy = (maxy - gy) * per  # north row first
                for r in range(per):
                    src_r = (per - 1 - r) * step  # image row r counts down from the north edge of the cell
                    row_vals = land[src_r] if land else None
                    base = (oy + r) * width + ox
                    for c in range(per):
                        hv = row_vals[c * step] if row_vals else default_land
                        grid[base + c] = max(-32767, min(32767, int(round(hv / 4.0))))
        for x1, y1, x2, y2, _z in idx.roads.get(wid, []):
            ln = math.hypot(x2 - x1, y2 - y1)
            if ln > 1:
                roads.append([round((x1 + x2) / 2), round((y1 + y2) / 2), round(math.atan2(x2 - x1, y2 - y1), 3),
                              ROAD_WIDTH, round(ln + ROAD_WIDTH * 0.5)])
        header = {
            "world": f"{wid:08X}", "bounds": [minx, miny, maxx, maxy], "per_cell": per, "width": width, "height": height,
            "scale": 4, "cell": CELL, "water": water, "water_cols": ncx, "roads": roads,
            "default_water": default_water if default_water > -1e8 else None,
            "color": {"per_cell": color_per, "width": color_w, "height": ncy * color_per},
        }
        hj = json.dumps(header, separators=(",", ":")).encode("utf-8")
        pad = (-(4 + len(hj))) % 2
        return _I.pack(len(hj) + pad) + hj + b" " * pad + struct.pack(f"<{len(grid)}h", *grid) + bytes(rgb)

    def _cell_meta_at(self, wid: int, gx: int, gy: int) -> Optional[dict[str, Any]]:
        idx = self._index
        if not idx:
            return None
        key = (wid, gx, gy)
        cache = getattr(self, "_grid_meta", None)
        if cache is None or cache.get("_sig") != idx.signature:
            cache = {"_sig": idx.signature}
            for cid, meta in idx.cell_meta.items():
                if "grid" in meta and "world" in meta:
                    cache[(meta["world"], meta["grid"][0], meta["grid"][1])] = meta
            self._grid_meta = cache
        return cache.get(key)

    # ---- local map ----
    def ground(self, wid_hex: str, gx: int, gy: int) -> Optional[bytes]:
        idx = self._index
        if idx is None:
            return None
        wid = self._hex_id(wid_hex)
        if not wid_hex:
            wid = next((fid for fid, world in idx.worlds.items()
                        if str(world.get("edid", "")).lower() == DEFAULT_WORLD), None)
        if wid not in idx.worlds:
            return None
        grid = (gx, gy)
        key = (wid, gx, gy)
        with self._ground_lock:
            hit = self._ground_cache.get(key)
            if hit is not None:
                return hit
            groups = idx.world_cells.get(wid, {}).get(grid)
            fields = []
            _, land = idx.cell_refs(groups, fields) if groups else ({}, None)
            if land is None:
                pwid, (scale, dx, dy) = self._map_world(wid)
                if pwid == wid or (scale, dx, dy) != (1.0, 0.0, 0.0):
                    return None
                groups = idx.world_cells.get(pwid, {}).get(grid)
                if not groups:
                    return None
                fields.clear()
                _, land = idx.cell_refs(groups, fields)
            tex = self._texture_colors()
            if land is None or not fields or tex is None:
                return None
            shades = Tes4LandColors(fields[0], lambda fid: tex.color(self._ltex_path(idx, fid)))
            hit = shades.paint(lambda fid: tex.image(self._ltex_path(idx, fid)), GROUND_DETAIL_SIZE, gx, gy)
            if len(self._ground_cache) >= 64:
                self._ground_cache.pop(next(iter(self._ground_cache)))
            self._ground_cache[key] = hit
            return hit

    def local_view(self, pose: dict[str, Any]) -> Optional[dict[str, Any]]:
        idx = self._index
        if not idx or not pose or "x" not in pose:
            return None
        try:
            px, py, pz = float(pose["x"]), float(pose["y"]), float(pose.get("z") or 0)
        except (TypeError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:1922] failed: px, py, pz = (float(pose['x']), float(pose['y']), float(pose.get('z') : %r", _err)
            return None
        if pose.get("interior"):
            cid = self._cell_for(pose)
            if cid is None:
                return {"mode": "interior", "name": pose.get("cell_name") or "Interior", "objects": [], "doors": [], "known": False}
            key = ("i", cid)
            hit = self._local_cache.get(key)
            if hit is None:
                refs, _land = idx.cell_refs(idx.interiors.get(cid, []))
                hit = self._objects(refs, None)
                meta = idx.cell_meta.get(cid, {})
                hit.update(mode="interior", known=True, no_bounds=True, name=meta.get("name") or pose.get("cell_name") or "Interior",
                           cell=f"{cid:08X}")
                self._remember(key, hit)
            return hit
        wid = self._world_for(pose)
        if wid is None:
            return None
        gx, gy = math.floor(px / CELL), math.floor(py / CELL)
        key = ("e", wid, gx, gy)
        hit = self._local_cache.get(key)
        if hit is None:
            refs: dict[int, dict[str, Any]] = {}
            lands: list[dict[str, Any]] = []
            cells = idx.world_cells.get(wid, {})
            # A city worldspace (Imperial City districts, Anvil, Bruma...) only holds its own cells; the land, lake and
            # buildings around it live in the parent world at the same coordinates (no ONAM offset). Cells the city
            # lacks are read from the parent, so the local map shows what really surrounds the walls, not a void.
            pwid, (psc, pdx, pdy) = self._map_world(wid)
            pcells = idx.world_cells.get(pwid, {}) if pwid != wid and psc == 1.0 and pdx == 0.0 and pdy == 0.0 else {}
            for cy in range(gy - LOCAL_R, gy + LOCAL_R + 1):
                for cx in range(gx - LOCAL_R, gx + LOCAL_R + 1):
                    src, groups = wid, cells.get((cx, cy))
                    fields = []
                    r, land = idx.cell_refs(groups, fields) if groups else ({}, None)
                    if not land and pcells.get((cx, cy)):
                        src, pfields = pwid, []
                        pr, land = idx.cell_refs(pcells[(cx, cy)], pfields)
                        if not groups:
                            r = pr          # the whole cell is outside the city: take the parent's objects too
                        fields = pfields
                    elif not groups:
                        continue
                    refs.update(r)
                    meta = self._cell_meta_at(src, cx, cy) or {}
                    w = idx.worlds.get(src, {})
                    water = meta.get("water", w.get("water_height")) if (meta.get("flags", 0) & 0x02) else None
                    water = water if isinstance(water, (int, float)) and abs(water) < 1e6 else None
                    if water is not None and pcells and src == wid:
                        # City cells often keep a stray water plane under their paving (Market District: 3450 under
                        # streets at ~3530). It is never seen in game; only water at the parent world's level (the lake,
                        # the sea) is real.
                        pmeta = self._cell_meta_at(pwid, cx, cy) or {}
                        pwater = pmeta.get("water", idx.worlds.get(pwid, {}).get("water_height")) if (pmeta.get("flags", 0) & 0x02) else None
                        if not isinstance(pwater, (int, float)) or abs(water - pwater) > 64:
                            water = None
                    if land:
                        entry = {"gx": cx, "gy": cy, "h": [[round(v) for v in row] for row in land],
                                 "water": round(water, 1) if isinstance(water, (int, float)) and water > -1e8 else None}
                        shades = self._land_colors(fields[0]) if fields else None
                        if shades is not None:
                            entry["rgb"] = base64.b64encode(land_rgb_grid(shades, range(GRID), range(GRID))).decode("ascii")
                        lands.append(entry)
            x0, y0 = (gx - LOCAL_R) * CELL, (gy - LOCAL_R) * CELL
            x1, y1 = (gx + LOCAL_R + 1) * CELL, (gy + LOCAL_R + 1) * CELL
            for rid, r in idx.world_persist.get(wid, {}).items():
                if x0 <= r["x"] < x1 and y0 <= r["y"] < y1:
                    refs[rid] = r
            hit = self._objects(refs, (x0, y0, x1, y1))
            for rx1, ry1, rx2, ry2, rz in idx.roads.get(wid, []):  # ROAD centre lines as road strips
                if min(rx1, rx2) < x1 and max(rx1, rx2) >= x0 and min(ry1, ry2) < y1 and max(ry1, ry2) >= y0:
                    hw, hl = ROAD_WIDTH / 2, math.hypot(rx2 - rx1, ry2 - ry1) / 2 + ROAD_WIDTH / 4
                    hit["objects"].insert(0, [round((rx1 + rx2) / 2), round((ry1 + ry2) / 2), round(rz),
                                              round(math.atan2(rx2 - rx1, ry2 - ry1), 3), 1.0, -hw, -hl, 0, hw, hl, 0, "road", -1])
            hit.update(mode="exterior", known=True, no_bounds=True, world=f"{wid:08X}", cell=[gx, gy], radius=LOCAL_R, lands=lands, grid=GRID, cell_size=CELL,
                       ground_detail_n=GROUND_DETAIL_SIZE, markers=[m for m in self.markers(wid) if x0 - CELL <= m["x"] < x1 + CELL and y0 - CELL <= m["y"] < y1 + CELL])
            self._remember(key, hit)
        return hit

    def _remember(self, key: tuple, value: dict[str, Any]) -> None:
        if len(self._local_cache) > 24:
            self._local_cache.pop(next(iter(self._local_cache)))
        self._local_cache[key] = value

    def _objects(self, refs: dict[int, dict[str, Any]], box: Optional[tuple[float, float, float, float]]) -> dict[str, Any]:
        """Footprints: [x, y, z, rotZ, scale, minX, minY, minZ, maxX, maxY, maxZ, kind, outline id (-1: box only)]."""
        idx = self._index
        assert idx
        objs: list[list[Any]] = []
        doors: list[dict[str, Any]] = []

        def classify(kind: str, edid: str) -> str:
            if kind == "TREE":
                return "tree"
            if kind == "DOOR":
                return "door"
            if kind == "PWAT":
                return "water"
            if POLE_RE.search(edid):
                return "pole"
            if kind in ("FURN", "CONT", "TERM", "ACTI", "TACT"):
                return "prop"
            if ROAD_RE.search(edid) and not ROAD_SKIP_RE.search(edid):
                return "road"
            if ROCK_RE.search(edid):
                return "rock"
            return "build"

        def emit(x: float, y: float, z: float, rz: float, s: float, base: int, depth: int = 0) -> None:
            b = idx.bases.get(base)
            if not b:
                return
            kind, bnd, edid = b
            parts = idx.scol.get(base)
            if parts and depth < 2:  # a static collection: draw its real parts, not one box around all of them
                cs, sn = math.cos(rz), math.sin(rz)
                for part, places in parts:
                    for px, py, pz, prz, ps in places:
                        emit(x + (px * cs + py * sn) * s, y + (-px * sn + py * cs) * s, z + pz * s, rz + prz, s * ps, part, depth + 1)
                return
            k = classify(kind, edid)
            if k == "pole":
                bnd = (-24, -24, bnd[2], 24, 24, bnd[5])
            if k == "tree":
                mid = self._model_id(f"tree:{base:08x}") if base in idx.tree_billboards else -1
            else:
                use_model = box is None or k not in ("pole", "door")
                mid = self._model_id(idx.models.get(base, "")) if use_model else -1
            objs.append([round(x), round(y), round(z), round(rz, 3), round(s, 3)] + list(bnd) + [k, mid])

        for rid, r in refs.items():
            emit(r["x"], r["y"], r["z"], r["rz"], r["s"], r["base"])
            b = idx.bases.get(r["base"])
            if b and b[0] == "DOOR" and r.get("tel"):
                doors.append({"x": round(r["x"]), "y": round(r["y"]), "z": round(r["z"]), "to": self._door_label(r["tel"])})
        return {"objects": objs, "doors": doors}

    # ---- mesh outlines (worker thread; the panel asks for the ones it is missing) ----
    def _model_id(self, model: str) -> int:
        if not model:
            return -1
        with self._shape_lock:
            mid = self._model_ids.get(model)
            if mid is None:
                mid = self._model_ids[model] = len(self._id_models)
                self._id_models.append(model)
            return mid

    def shapes(self, ids: Iterable[int]) -> dict[str, Any]:
        """Outlines ready for these model ids ({id: outline or None}); the rest are queued."""
        out: dict[str, Any] = {}
        missing = 0
        with self._shape_lock:
            for mid in ids:
                if not 0 <= mid < len(self._id_models):
                    continue
                model = self._id_models[mid]
                if model in self._shapes:
                    out[str(mid)] = self._shapes[model]
                else:
                    missing += 1
                    if model not in self._shape_queued:
                        self._shape_queued.add(model)
                        self._shape_todo.append(model)
            if self._shape_todo and (self._shape_thread is None or not self._shape_thread.is_alive()):
                self._shape_thread = threading.Thread(target=self._shape_worker, name="live-map-meshes", daemon=True)
                self._shape_thread.start()
        return {"shapes": out, "pending": missing}

    def _shape_cache_file(self) -> Optional[Path]:
        return self.cache_dir / f"outlines_v{SHAPE_CACHE_VERSION}.json" if self.cache_dir else None

    def _shape_worker(self) -> None:
        idx = self._index
        if not idx:
            return
        if self._meshes is None:
            self._meshes = MeshLibrary(self.root, [p.name for p in idx.plugins])
            f = self._shape_cache_file()
            if f and f.is_file():
                try:
                    self._shape_disk = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    self._shape_disk = {}
        lib, dirty, last_save = self._meshes, False, time.time()
        while True:
            with self._shape_lock:
                if not self._shape_todo:
                    break
                model = self._shape_todo.pop(0)
            try:
                if model.startswith("tree:"):
                    tree = idx.tree_billboards.get(int(model[5:], 16))
                    shape = lib.tree_outline(*tree) if tree else None
                else:
                    where, src = lib.locate(model)
                    stamp = lib.stamp(where, src) if where else ""
                    hit = self._shape_disk.get(model)
                    data = None
                    if hit and hit[0] == stamp:
                        shape = hit[1]
                    else:
                        data = lib.read(where, src, model) if where else None
                        shape = lib.outline(data)
                        self._shape_disk[model] = [stamp, shape]
                        dirty = True
                    if isinstance(shape, dict) and shape.get("rgbv") != MAP_COLORS_VERSION and (tex := self._texture_colors()):
                        if data is None and where:
                            data = lib.read(where, src, model)

                        def material(rel: str) -> Optional[bytes]:
                            mw, ms = lib.locate(rel)
                            return lib.read(mw, ms, rel) if mw else None

                        shape["rgb"], shape["roof"] = model_colors(data, tex, material)
                        try:
                            shape["m"] = nif_mesh(_Nif(data), tex, material, shape["rgb"]) if data else None
                        except Exception:
                            shape["m"] = None
                        shape["rgbv"] = MAP_COLORS_VERSION
                        dirty = True
            except Exception:
                shape = None
            with self._shape_lock:
                self._shapes[model] = shape
                self._shape_queued.discard(model)
            if dirty and time.time() - last_save > 5:
                self._save_shapes()
                dirty, last_save = False, time.time()
        if dirty:
            self._save_shapes()

    def _save_shapes(self) -> None:
        f = self._shape_cache_file()
        if not f:
            return
        try:
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._shape_disk, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, f)
        except OSError as _err:
            _logging.getLogger("oblivion_bridge").warning("[live_map.py:2164] failed: f.parent.mkdir(parents=True, exist_ok=True): %r", _err)
            pass

    def _door_label(self, dest_ref: int) -> str:
        idx = self._index
        if not idx:
            return ""
        cid = idx.ref_cell.get(dest_ref)
        if cid is not None:
            meta = idx.cell_meta.get(cid, {})
            return meta.get("name") or meta.get("edid") or "Interior"
        wid = idx.ref_world.get(dest_ref)
        if wid is not None:
            r = idx.world_persist.get(wid, {}).get(dest_ref)
            w = idx.worlds.get(wid, {})
            if r:
                near = self.place_name({"x": r["x"], "y": r["y"], "world_id": f"{wid:08X}", "world_name": w.get("name", "")})
                if near and not near.startswith(w.get("name", "\0")):
                    return near
            return w.get("name") or "Outside"
        return ""


_SERVICE: Optional[LiveMap] = None
_SERVICE_LOCK = threading.Lock()


def service(game_root: str | Path, cache_dir: str | Path | None = None) -> LiveMap:
    """The one live map for this process (shared by the bridge and the panel), started in the background."""
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = LiveMap(game_root, cache_dir)
            _SERVICE.start()
        return _SERVICE


def character_key(world_id: Any) -> str:
    """Extract a stable character name from a world/session ID."""
    m = re.match(r"^world_(.+?)_\d{4}_\d{2}_\d{2}_", str(world_id or ""))
    return re.sub(r"[^A-Za-z0-9_-]", "_", m.group(1)) if m else "default"


def read_pose(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_pose(path: Path, pose: Any, actors: Any) -> None:
    payload = {"pose": pose if isinstance(pose, dict) else None, "actors": actors if isinstance(actors, list) else [],
               "at": time.time()}
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as _err:
        _logging.getLogger("oblivion_bridge").warning("[live_map.py:2222] failed: tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-: %r", _err)
        pass
