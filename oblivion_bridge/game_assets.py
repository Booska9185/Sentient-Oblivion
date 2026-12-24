"""Read menu art from the player's own Oblivion data for the Control Panel.

The panel is skinned with Oblivion's real interface art (parchment, borders, loading
screens, attribute / skill / magic-school / birthsign icons) read at runtime from the
player's installation: loose files in Data first, then the TES4 (version 103) .bsa
archives. DDS (DXT1/DXT3/DXT5 and uncompressed) and TGA are decoded and served as PNG.
Nothing is extracted to disk and no game asset ships with the mod.

Adapted from Morrowind's sentient_core/game_assets.py (Morrowind's copy is untouched).
Standard library only.
"""
from __future__ import annotations
import logging as _logging

import os
import struct
import threading
import zlib
from pathlib import Path
from typing import Callable, Optional


# ── TES4 BSA (Oblivion, version 103) ─────────────────────────────────────────

class Tes4Bsa:
    """Minimal reader for Oblivion BSA archives (version 103; 104 also parses)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.index: dict[str, tuple[int, int, bool]] = {}
        with open(path, "rb") as fh:
            head = fh.read(36)
            magic, version, folder_offset, flags, folders, files, folder_names, file_names, _ff = struct.unpack(
                "<4sIIIIIIII", head)
            if magic != b"BSA\x00" or version not in (103, 104):
                raise ValueError(f"{path.name} is not an Oblivion BSA")
            self.compressed_default = bool(flags & 0x4)
            self.embedded_names = version == 104 and bool(flags & 0x100)
            fh.seek(folder_offset)
            folder_recs = [struct.unpack("<QII", fh.read(16))[1] for _ in range(folders)]
            # Folder name + file records, then the file-name block.
            block = fh.read(folders + folder_names + 16 * files)
            names = fh.read(file_names).split(b"\x00")
        pos = 0
        n = 0
        for count in folder_recs:
            nlen = block[pos]
            folder = block[pos + 1:pos + nlen].rstrip(b"\x00").decode("cp1252", "replace").lower()
            pos += 1 + nlen
            for _ in range(count):
                size, offset = struct.unpack_from("<II", block, pos + 8)
                pos += 16
                name = names[n].decode("cp1252", "replace").lower() if n < len(names) else ""
                n += 1
                compressed = self.compressed_default != bool(size & 0x40000000)
                self.index[f"{folder}\\{name}"] = (offset, size & 0x3FFFFFFF, compressed)

    def read(self, name: str) -> Optional[bytes]:
        hit = self.index.get(name)
        if not hit:
            return None
        offset, size, compressed = hit
        with open(self.path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size)
        if self.embedded_names and data:
            data = data[1 + data[0]:]
        if compressed:
            return zlib.decompress(data[4:])
        return data


# ── Image decoders ───────────────────────────────────────────────────────────

def _rgb565(c: int) -> tuple[int, int, int]:
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


def _palette(block: bytes, dxt1: bool) -> list[bytes]:
    c0, c1 = struct.unpack_from("<HH", block)
    p0, p1 = _rgb565(c0), _rgb565(c1)
    if c0 > c1 or not dxt1:
        p2 = tuple((2 * a + b) // 3 for a, b in zip(p0, p1))
        p3 = tuple((a + 2 * b) // 3 for a, b in zip(p0, p1))
        return [bytes(p0 + (255,)), bytes(p1 + (255,)), bytes(p2 + (255,)), bytes(p3 + (255,))]
    p2 = tuple((a + b) // 2 for a, b in zip(p0, p1))
    return [bytes(p0 + (255,)), bytes(p1 + (255,)), bytes(p2 + (255,)), b"\x00\x00\x00\x00"]


def _decode_dds(data: bytes) -> tuple[int, int, bytearray]:
    if data[:4] != b"DDS ":
        raise ValueError("not a DDS file")
    height, width = struct.unpack_from("<II", data, 12)
    pf_flags, fourcc, bitcount, rmask, gmask, bmask, amask = struct.unpack_from("<I4sIIIII", data, 80)
    pos = 128
    out = bytearray(width * height * 4)
    if pf_flags & 0x4:  # compressed
        kind = fourcc.decode("ascii", "replace")
        if kind not in ("DXT1", "DXT3", "DXT5"):
            raise ValueError(f"unsupported DDS format {kind}")
        block_size = 8 if kind == "DXT1" else 16
        stride = width * 4
        for by in range(0, height, 4):
            rows = min(4, height - by)
            for bx in range(0, width, 4):
                block = data[pos:pos + block_size]
                pos += block_size
                if len(block) < block_size:
                    return width, height, out
                cols = min(4, width - bx)
                if kind == "DXT1":
                    pal = _palette(block, True)
                    bits = int.from_bytes(block[4:8], "little")
                    alphas = None
                else:
                    pal = _palette(block[8:], False)
                    bits = int.from_bytes(block[12:16], "little")
                    if kind == "DXT3":
                        raw = int.from_bytes(block[:8], "little")
                        alphas = [((raw >> (4 * i)) & 0xF) * 17 for i in range(16)]
                    else:
                        a0, a1 = block[0], block[1]
                        raw = int.from_bytes(block[2:8], "little")
                        if a0 > a1:
                            apal = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
                        else:
                            apal = [a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]
                        alphas = [apal[(raw >> (3 * i)) & 7] for i in range(16)]
                for y in range(rows):
                    o = (by + y) * stride + bx * 4
                    for x in range(cols):
                        i = y * 4 + x
                        px = pal[(bits >> (2 * i)) & 3]
                        if alphas is not None:
                            px = px[:3] + bytes((alphas[i],))
                        out[o:o + 4] = px
                        o += 4
        return width, height, out
    if not (pf_flags & 0x40) or bitcount not in (24, 32):
        raise ValueError("unsupported uncompressed DDS")

    def channel(px: int, mask: int) -> int:
        if not mask:
            return 255
        shift = (mask & -mask).bit_length() - 1
        top = mask >> shift
        return ((px & mask) >> shift) * 255 // top

    step = bitcount // 8
    for i in range(width * height):
        px = int.from_bytes(data[pos:pos + step], "little")
        pos += step
        out[i * 4:i * 4 + 4] = bytes((channel(px, rmask), channel(px, gmask), channel(px, bmask),
                                      channel(px, amask) if (pf_flags & 0x1) else 255))
    return width, height, out


def _decode_tga(data: bytes) -> tuple[int, int, bytearray]:
    id_len, cmap_type, img_type = data[0], data[1], data[2]
    width, height, bpp, desc = struct.unpack_from("<HHBB", data, 12)
    if cmap_type != 0 or img_type not in (2, 3, 10, 11) or bpp not in (8, 24, 32):
        raise ValueError("unsupported TGA")
    pos = 18 + id_len
    step = bpp // 8
    pixels: list[bytes] = []
    total = width * height
    if img_type in (2, 3):
        for _ in range(total):
            pixels.append(data[pos:pos + step])
            pos += step
    else:
        while len(pixels) < total:
            head = data[pos]
            pos += 1
            run = (head & 0x7F) + 1
            if head & 0x80:
                px = data[pos:pos + step]
                pos += step
                pixels.extend([px] * run)
            else:
                for _ in range(run):
                    pixels.append(data[pos:pos + step])
                    pos += step
    out = bytearray(total * 4)
    top_down = bool(desc & 0x20)
    for i, px in enumerate(pixels[:total]):
        x, y = i % width, i // width
        if not top_down:
            y = height - 1 - y
        o = (y * width + x) * 4
        if step == 1:
            out[o:o + 4] = bytes((px[0], px[0], px[0], 255))
        else:
            out[o:o + 4] = bytes((px[2], px[1], px[0], px[3] if step == 4 else 255))
    return width, height, out


def _encode_png(width: int, height: int, rgba: bytearray) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    stride = width * 4
    raw = b"".join(b"\x00" + bytes(rgba[y * stride:(y + 1) * stride]) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


# ── Asset lookup ─────────────────────────────────────────────────────────────

class GameAssets:
    """Finds an Oblivion file by its data path and returns it as PNG bytes."""

    MAX_CACHE = 400
    # Archives that can hold interface art; voices/sounds/meshes are never opened.
    _ART_HINTS = ("texture", "misc", "knights", "dlc")

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.data_dir = self.root / "Data"
        self._archives: Optional[list[Tes4Bsa]] = None
        self._cache: dict[str, Optional[bytes]] = {}
        self._lock = threading.Lock()
        self._load_lock = threading.Lock()

    def _load_archives(self) -> list[Tes4Bsa]:
        with self._load_lock:
            if self._archives is not None:
                return self._archives
            archives: list[Tes4Bsa] = []
            if self.data_dir.is_dir():
                preferred = ["oblivion - textures - compressed.bsa", "oblivion - misc.bsa"]
                found = [p for p in self.data_dir.glob("*.bsa")
                         if any(h in p.name.lower() for h in self._ART_HINTS)
                         and not any(s in p.name.lower() for s in ("voices", "sounds", "meshes"))]
                found.sort(key=lambda p: (preferred.index(p.name.lower()) if p.name.lower() in preferred else 99,
                                          p.name.lower()))
                for bsa in found:
                    try:
                        archives.append(Tes4Bsa(bsa))
                    except Exception as _err:
                        _logging.getLogger("oblivion_bridge").warning("[game_assets.py:244] failed: archives.append(Tes4Bsa(bsa)): %r", _err)
                        continue
            self._archives = archives
            return archives

    @staticmethod
    def candidates(game_path: str) -> list[str]:
        """Data paths like "textures\\menus\\shared\\x.dds" or "menus/shared/x" (textures\\ is implied)."""
        p = str(game_path or "").strip().lower().replace("/", "\\").lstrip("\\")
        if not p or ".." in p or ":" in p:
            return []
        stem, ext = os.path.splitext(p)
        exts = [ext] if ext else []
        exts += [e for e in (".dds", ".tga") if e not in exts]
        bases = [stem] if stem.startswith("textures\\") else ["textures\\" + stem, stem]
        return [b + e for b in bases for e in exts]

    def _read_raw(self, game_path: str) -> Optional[tuple[str, bytes]]:
        for cand in self.candidates(game_path):
            loose = self.data_dir / cand.replace("\\", os.sep)
            if loose.is_file():
                try:
                    return cand, loose.read_bytes()
                except OSError as _err:
                    _logging.getLogger("oblivion_bridge").warning("[game_assets.py:267] failed: return (cand, loose.read_bytes()): %r", _err)
                    pass
        # Later archives override earlier ones only when the same file is loose; otherwise first hit wins.
        for cand in self.candidates(game_path):
            for archive in self._load_archives():
                data = archive.read(cand)
                if data:
                    return cand, data
        return None

    @staticmethod
    def parse_crop(spec: str) -> Optional[tuple[int, int, int, int]]:
        """"x,y,w,h" in source pixels; anything malformed means no crop."""
        try:
            x, y, w, h = (int(v) for v in str(spec or "").split(","))
        except ValueError:
            return None
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            return None
        return x, y, w, h

    @staticmethod
    def _crop(width: int, height: int, rgba: bytearray,
              crop: tuple[int, int, int, int]) -> tuple[int, int, bytearray]:
        x, y, w, h = crop
        w = min(w, width - x)
        h = min(h, height - y)
        if w <= 0 or h <= 0:
            return width, height, rgba
        out = bytearray()
        for row in range(y, y + h):
            start = (row * width + x) * 4
            out += rgba[start:start + w * 4]
        return w, h, out

    def png(self, game_path: str, crop: Optional[tuple[int, int, int, int]] = None,
            *, read_texture: Optional[Callable[[str], Optional[bytes]]] = None) -> Optional[bytes]:
        key = str(game_path or "").strip().lower()
        if key.startswith("raw/"):
            key = key[4:]
        key = key.replace("/", "\\")
        cache_key = f"map/{key}" if read_texture else key
        if crop:
            cache_key += "|%d,%d,%d,%d" % crop
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]
        result: Optional[bytes] = None
        try:
            if read_texture:
                raw = next(((name, data) for name in self.candidates(key) if (data := read_texture(name))), None)
            else:
                raw = self._read_raw(key)
            if raw:
                name, data = raw
                if name.endswith(".dds"):
                    w, h, rgba = _decode_dds(data)
                elif name.endswith(".tga"):
                    w, h, rgba = _decode_tga(data)
                else:
                    w = h = 0
                    rgba = bytearray()
                if w and h and w * h <= 4096 * 4096:
                    if crop:
                        w, h, rgba = self._crop(w, h, rgba, crop)
                    result = _encode_png(w, h, rgba)
        except Exception:
            result = None
        with self._lock:
            if len(self._cache) >= self.MAX_CACHE:
                self._cache.clear()
            self._cache[cache_key] = result
        return result

    def find(self, prefix: str, contains: str = "") -> list[str]:
        """Archive and loose paths under `prefix` (e.g. "textures\\menus\\loading\\")."""
        prefix = prefix.lower().replace("/", "\\")
        contains = contains.lower()
        names = set()
        for archive in self._load_archives():
            names.update(n for n in archive.index if n.startswith(prefix) and contains in n)
        base = self.data_dir / prefix.replace("\\", os.sep)
        if base.is_dir():
            for f in base.rglob("*"):
                if f.is_file():
                    rel = str(f.relative_to(self.data_dir)).lower().replace(os.sep, "\\")
                    if contains in rel:
                        names.add(rel)
        return sorted(names)

    def warm(self, items: list[tuple[str, str]]) -> None:
        """Decode theme art ((path, crop-spec) pairs) in the background so the first panel load is instant."""
        def run() -> None:
            for path, crop in items:
                self.png(path, self.parse_crop(crop))
        threading.Thread(target=run, name="oblivion-art-warm", daemon=True).start()
