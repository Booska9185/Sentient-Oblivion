"""Sentient Map Engine: colour core, shared by all seven games and stamped into each game's package.

The master copy lives in Sentient Map Engine. Edit it there and run ``stamp.py``.
Never edit the stamped copies in the games.

What it reproduces, engine by engine:

* TES3 (Morrowind). LAND ``VTEX`` holds 16x16 land-texture tiles, stored as 4x4 blocks of 4x4. A value of 0 is the
  default texture; any other value ``n`` is the LTEX with ``INTV == n - 1`` in the same plugin. ``VCLR`` holds 65x65
  RGB vertex colours that the engine multiplies onto the texture.
* TES4 family (Oblivion, Fallout 3, New Vegas, Skyrim LE/SE, Fallout 4). LAND is split into four quadrants of 17x17
  vertices: 0 = south-west, 1 = south-east, 2 = north-west, 3 = north-east. ``BTXT`` gives each quadrant its base
  texture. Each ``ATXT`` (followed by ``VTXT``: vertex index inside the quadrant, then opacity) paints a layer over
  the base, in layer order. ``VCLR`` (33x33 RGB) multiplies on top. LTEX names its texture through ``ICON``
  (Oblivion, relative to ``textures\\landscape\\``) or through ``TNAM -> TXST -> TX00`` (Fallout 3 onward,
  relative to ``textures\\``).
* Models. A NIF names its textures as plain strings: ``NiSourceTexture`` (Morrowind, Oblivion) and
  ``BSShaderTextureSet`` (Fallout 3 through Skyrim SE). In Fallout 4 the strings point at ``.bgsm`` materials, and the
  first texture a material names is its diffuse.

Only the standard library is used. Texture bytes come through a reader callable that each game supplies, so every
game keeps its own loose-file and archive rules (MO2 folders, BSA v103/104/105, BA2 GNRL/DX10).
"""
from __future__ import annotations

import base64
import bisect
import math
import re
import struct
from typing import Callable, Iterable, Optional

MAP_COLORS_VERSION = 5  # 2: model meshes (real geometry, each part in its own texture's colour); 3-4: no effect parts (fx-only models draw nothing); 5: Fallout 4 absolute material paths
RGB = tuple[int, int, int]

# --------------------------------------------------------------------------------------------------
# Texture decoding: the average colour of a texture, read from a small mip so it stays fast.
# --------------------------------------------------------------------------------------------------


def _rgb565(c: int) -> RGB:
    r, g, b = (c >> 11) & 0x1F, (c >> 5) & 0x3F, c & 0x1F
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


def _bc1_block(block: bytes, out: list, punch: bool) -> None:
    c0, c1, bits = struct.unpack_from("<HHI", block)
    p0, p1 = _rgb565(c0), _rgb565(c1)
    if c0 > c1 or not punch:
        pal = [p0, p1, tuple((2 * a + b) // 3 for a, b in zip(p0, p1)), tuple((a + 2 * b) // 3 for a, b in zip(p0, p1))]
        transparent = -1
    else:
        pal = [p0, p1, tuple((a + b) // 2 for a, b in zip(p0, p1)), (0, 0, 0)]
        transparent = 3
    for i in range(16):
        k = (bits >> (2 * i)) & 3
        if k != transparent:
            out.append(pal[k])


def _bc7_get(bits: int, pos: int, n: int) -> tuple[int, int]:
    return (bits >> pos) & ((1 << n) - 1), pos + n


# BC7 modes: subsets, partition bits, rotation bits, index-selector bits, colour bits, alpha bits, endpoint p-bits,
# shared p-bits. Only the endpoints are decoded; their mean is the block's mean colour to within a few percent.
_BC7_MODES = [
    (3, 4, 0, 0, 4, 0, 1, 0), (2, 6, 0, 0, 6, 0, 0, 1), (3, 6, 0, 0, 5, 0, 0, 0), (2, 6, 0, 0, 7, 0, 1, 0),
    (1, 0, 2, 1, 5, 6, 0, 0), (1, 0, 2, 0, 7, 8, 0, 0), (1, 0, 0, 0, 7, 7, 1, 0), (2, 6, 0, 0, 5, 5, 1, 0),
]


def _bc7_block(block: bytes, out: list) -> None:
    bits = int.from_bytes(block, "little")
    mode = 0
    while mode < 8 and not (bits >> mode) & 1:
        mode += 1
    if mode >= 8:
        return
    subsets, pb, rb, isb, cb, ab, epb, spb = _BC7_MODES[mode]
    pos = mode + 1 + pb + rb + isb
    n = subsets * 2
    chans = []
    for _ in range(3):
        vals = []
        for _ in range(n):
            v, pos = _bc7_get(bits, pos, cb)
            vals.append(v)
        chans.append(vals)
    if ab:
        for _ in range(n):
            _v, pos = _bc7_get(bits, pos, ab)
    pbits = []
    if epb:
        for _ in range(n):
            v, pos = _bc7_get(bits, pos, 1)
            pbits.append(v)
    elif spb:
        for _ in range(subsets):
            v, pos = _bc7_get(bits, pos, 1)
            pbits.extend([v, v])
    width = cb + (1 if pbits else 0)
    for e in range(n):
        rgb = []
        for ch in range(3):
            v = chans[ch][e]
            if pbits:
                v = (v << 1) | pbits[e]
            v <<= 8 - width
            v |= v >> width
            rgb.append(v & 0xFF)
        out.append(tuple(rgb))


def dds_mean_rgb(data: bytes, want: int = 16) -> Optional[RGB]:
    """Mean colour of a DDS (DXT1/3/5, BC4/5 skipped, BC7, uncompressed 16/24/32-bit, legacy or DX10 header)."""
    if len(data) < 128 or data[:4] != b"DDS ":
        return None
    flags, height, width, _pitch, _depth, mips = struct.unpack_from("<IIIIII", data, 8)
    pf_flags, fourcc, bitcount, rmask, gmask, bmask, amask = struct.unpack_from("<I4sIIIII", data, 80)
    pos = 128
    kind = ""
    bpp = 0
    if pf_flags & 0x4:
        if fourcc == b"DX10":
            dxgi = struct.unpack_from("<I", data, 128)[0]
            pos = 148
            kind = {70: "BC1", 71: "BC1", 72: "BC1", 73: "BC2", 74: "BC2", 75: "BC2", 76: "BC3", 77: "BC3", 78: "BC3",
                    97: "BC7", 98: "BC7", 99: "BC7", 28: "RGBA", 29: "RGBA", 87: "BGRA", 88: "BGRX", 91: "BGRA"}.get(dxgi, "")
            if kind in ("RGBA", "BGRA", "BGRX"):
                bpp = 4
                rmask, gmask, bmask = ((0xFF, 0xFF00, 0xFF0000) if kind == "RGBA" else (0xFF0000, 0xFF00, 0xFF))
                amask = 0xFF000000 if kind != "BGRX" else 0
                kind = "RAW"
        else:
            kind = {b"DXT1": "BC1", b"DXT2": "BC2", b"DXT3": "BC2", b"DXT4": "BC3", b"DXT5": "BC3",
                    b"BC7\x00": "BC7"}.get(fourcc, "")
    elif pf_flags & 0x40 and bitcount in (16, 24, 32):
        kind, bpp = "RAW", bitcount // 8
    if not kind:
        return None
    mips = mips if (flags & 0x20000) and mips > 0 else 1
    block = 8 if kind == "BC1" else 16

    def level_size(w: int, h: int) -> int:
        if kind == "RAW":
            return w * h * bpp
        return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * block

    w, h = max(1, width), max(1, height)
    for _ in range(mips - 1):
        if max(w, h) <= want or w < 8 or h < 8:
            break
        nxt = pos + level_size(w, h)
        if nxt + level_size(max(1, w // 2), max(1, h // 2)) > len(data):
            break
        pos, w, h = nxt, max(1, w // 2), max(1, h // 2)
    pixels: list = []
    if kind == "RAW":
        def channel(px: int, mask: int) -> int:
            if not mask:
                return 255
            shift = (mask & -mask).bit_length() - 1
            top = mask >> shift
            return ((px & mask) >> shift) * 255 // top if top else 0
        step = max(1, (w * h) // 1024)
        for i in range(0, w * h, step):
            o = pos + i * bpp
            if o + bpp > len(data):
                break
            px = int.from_bytes(data[o:o + bpp], "little")
            if amask and channel(px, amask) < 16:
                continue
            pixels.append((channel(px, rmask), channel(px, gmask), channel(px, bmask)))
    else:
        count = max(1, (w + 3) // 4) * max(1, (h + 3) // 4)
        stride = max(1, count // 256)
        for i in range(0, count, stride):
            o = pos + i * block
            blk = data[o:o + block]
            if len(blk) < block:
                break
            if kind == "BC1":
                _bc1_block(blk, pixels, True)
            elif kind in ("BC2", "BC3"):
                _bc1_block(blk[8:], pixels, False)
            else:
                _bc7_block(blk, pixels)
    if not pixels:
        return None
    n = len(pixels)
    return (round(sum(p[0] for p in pixels) / n), round(sum(p[1] for p in pixels) / n),
            round(sum(p[2] for p in pixels) / n))


def tga_mean_rgb(data: bytes) -> Optional[RGB]:
    """Mean colour of an uncompressed or RLE TGA (24/32-bit colour, 8-bit grey)."""
    if len(data) < 18:
        return None
    id_len, cmap, kind = data[0], data[1], data[2]
    width, height, bpp = struct.unpack_from("<HHB", data, 12)
    if cmap or kind not in (2, 3, 10, 11) or bpp not in (8, 24, 32) or not width or not height:
        return None
    step, pos, total = bpp // 8, 18 + id_len, width * height
    px: list[bytes] = []
    if kind in (2, 3):
        px = [data[pos + i * step:pos + i * step + step] for i in range(0, total, max(1, total // 4096))]
    else:
        count = 0
        while count < total and pos < len(data):
            head = data[pos]
            pos += 1
            run = (head & 0x7F) + 1
            if head & 0x80:
                px.extend([data[pos:pos + step]] * min(run, 64))
                pos += step
            else:
                px.extend(data[pos + i * step:pos + i * step + step] for i in range(0, run, 4))
                pos += run * step
            count += run
    r = g = b = n = 0
    for p in px:
        if len(p) < step:
            continue
        if step == 1:
            r += p[0]; g += p[0]; b += p[0]
        else:
            if step == 4 and p[3] < 16:
                continue
            b += p[0]; g += p[1]; r += p[2]
        n += 1
    return (round(r / n), round(g / n), round(b / n)) if n else None


def texture_mean_rgb(data: Optional[bytes]) -> Optional[RGB]:
    if not data:
        return None
    try:
        return dds_mean_rgb(data) if data[:4] == b"DDS " else tga_mean_rgb(data)
    except (struct.error, IndexError, ValueError, ZeroDivisionError):
        return None


# Used only when a texture cannot be read: a colour guessed from the file name.
FALLBACK_COLORS = (
    (r"lava|magma", (150, 52, 22)), (r"snow|ice|glacier|frost", (214, 220, 228)), (r"ash", (96, 86, 78)),
    (r"grass|moss|lichen|fern|forest|meadow", (92, 104, 50)), (r"sand|beach|dune", (176, 158, 116)),
    (r"mud|swamp|bog|marsh", (82, 74, 48)), (r"dirt|road|path|soil|ground", (122, 98, 70)),
    (r"rock|stone|cliff|scree|gravel|mountain", (116, 108, 98)), (r"water", (40, 70, 80)),
)


def fallback_rgb(name: str) -> RGB:
    low = name.lower()
    return next((rgb for pattern, rgb in FALLBACK_COLORS if re.search(pattern, low)), (118, 108, 90))


def data_relative(name: str) -> str:
    """A path as the archives store it: lower case, backslashes, no drive or build tree before Data\\ (Fallout 4
    meshes name materials by the developer's absolute path: C:\\Projects\\Fallout4\\Build\\PC\\Data\\materials\\...)."""
    low = name.strip().strip("\x00").replace("/", "\\").lower()
    k = low.rfind("\\data\\")
    if k >= 0:
        low = low[k + 6:]
    elif low.startswith("data\\"):
        low = low[5:]
    return low.lstrip("\\")


def material_key(name: str) -> str:
    """A Fallout 4 material path under materials\\, however the mesh wrote it."""
    low = data_relative(name)
    return low if low.startswith("materials\\") else "materials\\" + low


def texture_key(name: str) -> str:
    """Normalise a texture path the way the engines look it up: lower case, backslashes, under textures\\."""
    key = data_relative(name)
    if not key.startswith("textures\\"):
        key = "textures\\" + key
    return key


class TextureColors:
    """Mean colour of any texture path, through the game's own file reader (loose files first, then archives)."""

    def __init__(self, read: Callable[[str], Optional[bytes]]) -> None:
        self.read = read
        self.colors: dict[str, RGB] = {}

    def color(self, name: str) -> RGB:
        key = texture_key(name)
        hit = self.colors.get(key)
        if hit is not None:
            return hit
        stem = key[:-4] if key[-4:] in (".dds", ".tga", ".bmp") else key
        rgb = None
        for ext in (".dds", ".tga"):
            try:
                rgb = texture_mean_rgb(self.read(stem + ext))
            except OSError:
                rgb = None
            if rgb:
                break
        self.colors[key] = rgb or fallback_rgb(stem)
        return self.colors[key]


# --------------------------------------------------------------------------------------------------
# Terrain: the colour at each LAND vertex, blended the way the engine blends it.
# --------------------------------------------------------------------------------------------------


class Tes3LandColors:
    """Morrowind: texture tile mean (blended across the four tiles touching the vertex) times the vertex colour."""

    GRID = 65

    def __init__(self, tiles: list[RGB], vclr: Optional[bytes]) -> None:
        self.tiles, self.vclr = tiles, vclr

    @classmethod
    def from_land(cls, vtex: Optional[bytes], vclr: Optional[bytes], tile: Callable[[int], RGB]) -> "Tes3LandColors":
        default = tile(0)
        tiles = [default] * 256
        if vtex is not None and len(vtex) >= 512:
            ids = struct.unpack_from("<256H", vtex)
            pos = 0
            for y1 in range(4):
                for x1 in range(4):
                    for y2 in range(4):
                        for x2 in range(4):
                            tiles[(y1 * 4 + y2) * 16 + x1 * 4 + x2] = tile(ids[pos])
                            pos += 1
        return cls(tiles, vclr if vclr is not None and len(vclr) >= cls.GRID * cls.GRID * 3 else None)

    def at(self, row: int, col: int) -> RGB:
        t = self.tiles
        r0, r1 = max(0, row - 1) >> 2, min(self.GRID - 2, row) >> 2
        c0, c1 = max(0, col - 1) >> 2, min(self.GRID - 2, col) >> 2
        a, b, c, d = t[r0 * 16 + c0], t[r0 * 16 + c1], t[r1 * 16 + c0], t[r1 * 16 + c1]
        r, g, bl = (a[0] + b[0] + c[0] + d[0]) >> 2, (a[1] + b[1] + c[1] + d[1]) >> 2, (a[2] + b[2] + c[2] + d[2]) >> 2
        if self.vclr is not None:
            o = (row * self.GRID + col) * 3
            v = self.vclr
            r, g, bl = r * v[o] // 255, g * v[o + 1] // 255, bl * v[o + 2] // 255
        return r, g, bl


def tes4_land_fields(subrecords: Iterable[tuple[bytes, bytes]], canon: Callable[[int], Optional[int]]) -> Optional[dict]:
    """The colour fields of a TES4-family LAND record: VCLR, BTXT per quadrant, ATXT/VTXT layers (form IDs canonical).

    Never None: a quadrant with no BTXT shows the default land texture, as in game."""
    out: dict = {"vclr": None, "base": {}, "layers": []}
    layer = None
    for tag, value in subrecords:
        if tag == b"VCLR" and len(value) >= 33 * 33 * 3:
            out["vclr"] = bytes(value[:33 * 33 * 3])
        elif tag == b"BTXT" and len(value) >= 8:
            fid, quad = struct.unpack_from("<IB", value)
            out["base"][quad & 3] = canon(fid) if fid else None
        elif tag == b"ATXT" and len(value) >= 8:
            fid, quad, _unk, index = struct.unpack_from("<IBBH", value)
            layer = {"quad": quad & 3, "index": index, "fid": canon(fid) if fid else None, "alpha": {}}
            out["layers"].append(layer)
        elif tag == b"VTXT" and layer is not None:
            for k in range(0, len(value) - 7, 8):
                vpos, _pad, opacity = struct.unpack_from("<HHf", value, k)
                if vpos < 289 and opacity == opacity:
                    layer["alpha"][vpos] = max(0.0, min(1.0, opacity))
            layer = None
    # A LAND with no texture fields is still painted by the engine: every quadrant gets the default land texture.
    out["layers"].sort(key=lambda item: (item["quad"], item["index"]))
    return out


class Tes4LandColors:
    """Oblivion to Fallout 4: quadrant base texture, alpha layers painted over it in order, then the vertex colour."""

    GRID = 33

    def __init__(self, fields: dict, ltex_rgb: Callable[[Optional[int]], RGB]) -> None:
        self.vclr = fields.get("vclr")
        self.base = {q: ltex_rgb(fid) for q, fid in fields.get("base", {}).items()}
        self.default = ltex_rgb(None)
        self.layers: dict[int, list[tuple[dict, RGB]]] = {}
        for layer in fields.get("layers", []):
            self.layers.setdefault(layer["quad"], []).append((layer["alpha"], ltex_rgb(layer["fid"])))

    def at(self, row: int, col: int) -> RGB:
        quad = (1 if col > 16 else 0) + (2 if row > 16 else 0)
        qr, qc = row - (16 if row > 16 else 0), col - (16 if col > 16 else 0)
        vpos = qr * 17 + qc
        r, g, b = self.base.get(quad, self.default)
        for alpha, rgb in self.layers.get(quad, ()):
            a = alpha.get(vpos, 0.0)
            if a > 0.0:
                r, g, b = r + (rgb[0] - r) * a, g + (rgb[1] - g) * a, b + (rgb[2] - b) * a
        if self.vclr is not None:
            o = (row * self.GRID + col) * 3
            v = self.vclr
            r, g, b = r * v[o] / 255, g * v[o + 1] / 255, b * v[o + 2] / 255
        return int(r), int(g), int(b)


def land_rgb_grid(colors, rows: Iterable[int], cols: Iterable[int]) -> bytes:
    """RGB bytes for the given vertex rows (south first) and columns of one LAND."""
    out = bytearray()
    cols = list(cols)
    for row in rows:
        for col in cols:
            out.extend(colors.at(row, col))
    return bytes(out)


# --------------------------------------------------------------------------------------------------
# Models: wall and roof colours from the textures (or Fallout 4 materials) a NIF names.
# --------------------------------------------------------------------------------------------------

NIF_TEXTURE = re.compile(rb"[A-Za-z0-9_\\/ .\-]{2,160}\.(?:dds|tga|bmp)", re.I)
NIF_MATERIAL = re.compile(rb"[A-Za-z0-9_\\/ .\-]{2,160}\.bgsm", re.I)
NIF_TEXTURE_SKIP = re.compile(
    r"glow|_g\.dds|_env|envmap|_e\.dds|_em\.dds|_m\.dds|_n\.dds|_nm\b|_msn|_s\.dds|_sk\.dds|_p\.dds|_h\.dds|_r\.dds|"
    r"_spec|_bl\.dds|shadow|(?:^|[\\/])fx|black|alpha|blank|cubemap|noise|lightmap", re.I)
NIF_ROOF_TEXTURE = re.compile(r"roof|topedge|_top|shingle|thatch|tile|dome|canopy", re.I)


def _is_diffuse(name: str) -> bool:
    low = name.lower()
    if low.endswith("_d.dds"):
        return True  # Fallout 4 diffuse suffix
    return not NIF_TEXTURE_SKIP.search(low)


def bgsm_diffuse(data: Optional[bytes]) -> Optional[str]:
    """First texture a Fallout 4 BGSM material names: its diffuse."""
    if not data or data[:4] != b"BGSM":
        return None
    hit = NIF_TEXTURE.search(data)
    return hit.group(0).decode("cp1252", "replace") if hit else None


def model_texture_counts(data: Optional[bytes], read_material: Optional[Callable[[str], Optional[bytes]]] = None) -> dict[str, int]:
    """Diffuse texture paths a NIF uses, with how often each is named (a stand-in for how much it covers)."""
    counts: dict[str, int] = {}
    if not data:
        return counts
    for raw in NIF_TEXTURE.findall(data):
        name = raw.decode("cp1252", "replace").strip().lower()
        if _is_diffuse(name):
            counts[name] = counts.get(name, 0) + 1
    if read_material is not None:
        for raw in NIF_MATERIAL.findall(data):
            mat = material_key(raw.decode("cp1252", "replace"))
            try:
                diffuse = bgsm_diffuse(read_material(mat))
            except OSError:
                diffuse = None
            if diffuse:
                counts[diffuse.lower()] = counts.get(diffuse.lower(), 0) + 2
    return counts


def _weighted(counts: dict[str, int], textures: TextureColors) -> Optional[list[int]]:
    r = g = b = n = 0
    for name, weight in counts.items():
        cr, cg, cb = textures.color(name)
        r, g, b, n = r + cr * weight, g + cg * weight, b + cb * weight, n + weight
    return [round(r / n), round(g / n), round(b / n)] if n else None


def model_colors(data: Optional[bytes], textures: TextureColors,
                 read_material: Optional[Callable[[str], Optional[bytes]]] = None) -> tuple[Optional[list[int]], Optional[list[int]]]:
    """(wall, roof) mean colours of a model; roof is None when no texture reads as a roof."""
    counts = model_texture_counts(data, read_material)
    walls = {k: v for k, v in counts.items() if not NIF_ROOF_TEXTURE.search(k.rsplit("\\", 1)[-1])}
    roofs = {k: v for k, v in counts.items() if k not in walls}
    wall = _weighted(walls, textures) or _weighted(roofs, textures)
    return wall, _weighted(roofs, textures)


# --------------------------------------------------------------------------------------------------
# Model meshes: a model's real geometry, simplified, each part in the colour of its own texture.
#
# Every game's NIF reader supplies the same three things (its ``_Nif``):
#   triangles(spans) -> model-space triangles; ``spans`` gets (shape block, first, end) for every shape read
#   block_types()    -> the type name of every block
#   texture_of(i)    -> the texture (or Fallout 4 material) a texture-carrying block names, or None
# --------------------------------------------------------------------------------------------------
NIF_SHAPE_BLOCKS = frozenset({"NiTriShape", "NiTriStrips", "BSSegmentedTriShape", "BSLODTriShape", "BSTriShape",
                              "BSMeshLODTriShape", "BSSubIndexTriShape", "BSDynamicTriShape"})
NIF_TEXTURE_BLOCKS = frozenset({"NiSourceTexture", "BSShaderTextureSet", "BSLightingShaderProperty",
                                "BSEffectShaderProperty", "BSShaderNoLightingProperty", "TallGrassShaderProperty",
                                "TileShaderProperty", "SkyShaderProperty", "BSSkyShaderProperty"})
NIF_MATERIAL_NAME = re.compile(r"\.bg[sem]m$", re.I)
# Shader blocks that draw light, sky or water rather than a surface; a shape wearing one is left off the map mesh.
NIF_FX_BLOCKS = frozenset({"BSEffectShaderProperty", "SkyShaderProperty", "BSSkyShaderProperty", "BSWaterShaderProperty",
                           "WaterShaderProperty"})
# Texture or material paths of effects: glow cards, light rays and cones, fog, smoke, steam, clouds, decal shadows.
NIF_FX_PATH = re.compile(r"\.bgem$|(?:^|[\\/])(?:effects|fx|vfx|sky)[\\/]|(?:^|[\\/])vfx_|glow|lightray|godray|lightbeam|"
                         r"lightcone|fxlight|volumetric|fog|smoke|steam|cloud|mist|shadow|blank|cubemap", re.I)
MESH_MIN_EXTENT = 24.0     # smaller models (cups, coins) are not worth a mesh
MESH_MAX_TRIS = 1600       # the biggest models; smaller ones get fewer (extent / 2.5), so a town stays smooth to draw


def nif_block_texture(data: bytes, typ: str, start: int, end: int, strings: list[str]) -> Optional[str]:
    """The texture or material path a NIF block names (start/end: the block's bytes; strings: the header strings)."""
    if start < 0 or end <= start:
        return None
    if typ == "BSShaderTextureSet":                      # int count, then length-prefixed paths; the first is diffuse
        if start + 8 > end:
            return None
        n, ln = struct.unpack_from("<iI", data, start)
        if n <= 0 or not 0 < ln < 260 or start + 8 + ln > end:
            return None
        return data[start + 8:start + 8 + ln].decode("cp1252", "replace").rstrip("\x00").strip() or None
    if typ == "NiSourceTexture" and strings:             # 20.1+: NiObjectNET, use-external byte, file name string index
        name_i, n_extra = struct.unpack_from("<iI", data, start)
        q = start + 8 + 4 * n_extra + 4
        if q + 5 <= end and data[q]:
            (si,) = struct.unpack_from("<i", data, q + 1)
            if 0 <= si < len(strings):
                return strings[si] or None
        return None
    if strings:                                          # Fallout 4: the shader property's name is its material
        for off in (0, 4):
            if start + off + 4 <= end:
                (si,) = struct.unpack_from("<i", data, start + off)
                if 0 <= si < len(strings) and NIF_MATERIAL_NAME.search(strings[si]):
                    return strings[si]
    hit = NIF_TEXTURE.search(data, start, end)           # a path written inline (Morrowind, Oblivion, effect shaders)
    return hit.group(0).decode("cp1252", "replace").strip() if hit else None


def nif_part_textures(types: list[str], shapes: Iterable[int], texture_of: Callable[[int], Optional[str]]) -> dict[int, str]:
    """Which texture (or material) each shape block wears.

    Bethesda's exporters write a shape's own property blocks right after it (depth first), so the first block naming a
    texture between a shape and the next shape is its own. A shape whose properties were written earlier (shared with
    another shape) takes the nearest one before it."""
    shape_ix = [i for i, t in enumerate(types) if t in NIF_SHAPE_BLOCKS]
    tex_ix = [i for i, t in enumerate(types) if t in NIF_TEXTURE_BLOCKS]
    seen: dict[int, Optional[str]] = {}

    def tex(i: int) -> Optional[str]:
        if i not in seen:
            try:
                seen[i] = texture_of(i)
            except Exception:
                seen[i] = None
        return seen[i]

    out: dict[int, str] = {}
    for s in shapes:
        k = bisect.bisect_right(shape_ix, s)
        nxt = shape_ix[k] if k < len(shape_ix) else len(types)
        a, b = bisect.bisect_right(tex_ix, s), bisect.bisect_left(tex_ix, nxt)
        found = next((p for i in tex_ix[a:b] if (p := tex(i))), None)
        if found is None:
            found = next((p for i in reversed(tex_ix[:a]) if (p := tex(i))), None)
        if found:
            out[s] = found
    return out


def nif_fx_shapes(types: list[str], shapes: Iterable[int]) -> set[int]:
    """Shapes whose own property blocks (between the shape and the next shape) include an effect, sky or water shader."""
    shape_ix = [i for i, t in enumerate(types) if t in NIF_SHAPE_BLOCKS]
    out: set[int] = set()
    for s in shapes:
        k = bisect.bisect_right(shape_ix, s)
        nxt = shape_ix[k] if k < len(shape_ix) else len(types)
        if any(types[i] in NIF_FX_BLOCKS for i in range(s + 1, nxt)):
            out.add(s)
    return out


def part_rgb(path: str, textures: TextureColors,
             read_material: Optional[Callable[[str], Optional[bytes]]] = None) -> Optional[RGB]:
    """The real colour of one texture or Fallout 4 material (its diffuse); None for effects and non-colour maps."""
    low = data_relative(path)
    if low.endswith(".bgem"):
        return None                                      # effect material: glow, not a surface
    if low.endswith(".bgsm"):
        if read_material is None:
            return None
        mat = material_key(low)
        try:
            low = (bgsm_diffuse(read_material(mat)) or "").lower()
        except OSError:
            low = ""
        if not low:
            return None
    if not _is_diffuse(low):
        return None
    return textures.color(low)


def model_mesh(parts: list[tuple[Iterable[int], list[tuple[float, ...]]]], max_tris: int = MESH_MAX_TRIS) -> Optional[dict]:
    """Simplify a model's triangles (vertex clustering) and pack them for the map.

    ``parts``: (colour, triangles) pairs, triangles as 9-tuples in model space. Winding is not trusted (double-sided
    sheets, mirrored nodes): both sides of a face merge into one, and the map lights every face from above. Returns ``bb`` (bounds), ``v`` (uint16 x/y/z per vertex, over the bounds),
    ``i`` (uint16 corner indices), ``p`` (uint8 part per triangle) and ``c`` (part colours), the arrays base64."""
    colors: list[list[int]] = []
    keep: list[tuple[int, tuple[float, ...]]] = []
    for rgb, tris in parts:
        if not tris:
            continue
        if len(colors) == 255:
            break
        pi = len(colors)
        colors.append([int(v) for v in rgb])
        for t in tris:
            ax, ay, az, bx, by, bz, cx, cy, cz = t
            ux, uy, uz, vx, vy, vz = bx - ax, by - ay, bz - az, cx - ax, cy - ay, cz - az
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            ln = math.sqrt(nx * nx + ny * ny + nz * nz)
            if ln <= 1e-9:
                continue
            keep.append((pi, t))
    if not keep:
        return None
    xs = [v for _p, t in keep for v in (t[0], t[3], t[6])]
    ys = [v for _p, t in keep for v in (t[1], t[4], t[7])]
    zs = [v for _p, t in keep for v in (t[2], t[5], t[8])]
    x0, y0, z0, x1, y1, z1 = min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)
    ext = max(x1 - x0, y1 - y0, z1 - z0)
    if ext < MESH_MIN_EXTENT:
        return None
    budget = int(min(max_tris, max(24, ext / 2.5)))
    q = 192.0
    for _attempt in range(5):
        inv = q / ext
        vid: dict[tuple[int, int, int], int] = {}
        sums: list[list[float]] = []
        faces: dict[tuple[int, int, int], tuple[int, int, int, int]] = {}
        for pi, t in keep:
            ids = []
            for k in (0, 3, 6):
                x, y, z = t[k], t[k + 1], t[k + 2]
                key = (int((x - x0) * inv), int((y - y0) * inv), int((z - z0) * inv))
                j = vid.get(key)
                if j is None:
                    j = vid[key] = len(sums)
                    sums.append([x, y, z, 1.0])
                else:
                    s = sums[j]
                    s[0] += x; s[1] += y; s[2] += z; s[3] += 1.0
                ids.append(j)
            a, b, c = ids
            if a == b or b == c or a == c:
                continue
            faces.setdefault(tuple(sorted(ids)), (a, b, c, pi))
        if len(faces) <= budget or q <= 6:
            break
        q = max(6.0, q * math.sqrt(budget / len(faces)) * 0.92)
    if not faces:
        return None
    used = sorted({j for f in faces.values() for j in f[:3]})
    remap = {j: n for n, j in enumerate(used)}
    sx, sy, sz = 65535.0 / max(1e-6, x1 - x0), 65535.0 / max(1e-6, y1 - y0), 65535.0 / max(1e-6, z1 - z0)
    vbuf = bytearray()
    for j in used:
        s = sums[j]
        n = s[3]
        vbuf += struct.pack("<3H", round((s[0] / n - x0) * sx), round((s[1] / n - y0) * sy), round((s[2] / n - z0) * sz))
    ibuf, pbuf = bytearray(), bytearray()
    for a, b, c, pi in faces.values():
        ibuf += struct.pack("<3H", remap[a], remap[b], remap[c])
        pbuf.append(pi)
    return {
        "bb": [round(x0, 1), round(y0, 1), round(z0, 1), round(x1, 1), round(y1, 1), round(z1, 1)],
        "v": base64.b64encode(bytes(vbuf)).decode("ascii"),
        "i": base64.b64encode(bytes(ibuf)).decode("ascii"),
        "p": base64.b64encode(bytes(pbuf)).decode("ascii"),
        "c": colors,
    }


def nif_mesh(nif, textures: TextureColors, read_material: Optional[Callable[[str], Optional[bytes]]] = None,
             fallback: Optional[Iterable[int]] = None) -> Optional[dict]:
    """A model's map mesh from a game's NIF reader (see the protocol above), each shape coloured by its own texture."""
    spans: list[tuple[int, int, int]] = []
    tris = nif.triangles(spans)
    if not tris or not spans:
        return None
    types = nif.block_types()
    shapes = [s for s, _a, _b in spans]
    wear = nif_part_textures(types, shapes, nif.texture_of)
    fx = nif_fx_shapes(types, shapes)
    base = tuple(int(v) for v in fallback) if fallback else (128, 122, 112)
    grouped: dict[tuple[int, int, int], list[tuple[float, ...]]] = {}
    dropped = False
    for s, a, b in spans:
        path = wear.get(s)
        if s in fx or (path and NIF_FX_PATH.search(path.replace("/", "\\"))):
            dropped = True                               # light, sky, water or an effect card: not a surface
            continue
        rgb = part_rgb(path, textures, read_material) if path else None
        grouped.setdefault(tuple(rgb) if rgb else base, []).extend(tris[a:b])
    if not grouped:
        return {"fx": 1} if dropped else None            # an effect only (light cone, fog card): the map draws nothing
    return model_mesh(list(grouped.items()))
