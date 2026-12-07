"""Oblivion FaceGen ``.lip`` encoder, decoder, and neural + fallback lip-sync generator.

Exact binary format verified against Oblivion's vanilla BSA ``.lip`` archives
(30 fps, 33 IEEE-754 float32 FaceGen tracks per frame):
- 12-byte outer header: ``<3I`` = ``(version=1, unpacked_struct_size=24 + 132*N, rle=1)``
- Zero-RLE payload encoding ``<Ii`` ``(N, offset)`` + ``N x 33 float32``
  (channels ``0..15`` = 16 FaceGen mouth shapes, ``16..32`` = blinks, brows,
  eye glances, and subtle head motion; trailing zeros stripped per vanilla convention).

At runtime, ``NeuralLipSync`` automatically loads the locally trained 29,681-track
PyTorch 1D-CNN (``lip_model.pt``) and 2,000-track vanilla facial gesture bank
(``gestures.npz``) when available on this PC, producing vanilla-grade lip motion
in milliseconds with zero retraining. When PyTorch or the cached weights are not
present (e.g. headless unit tests), ``generate_lip_from_wav`` cleanly falls back
to a deterministic text + RMS-envelope viseme synthesizer.
"""
from __future__ import annotations

import logging
import math
import random
import re
import struct
import wave
import zlib
from pathlib import Path
from typing import Any, Sequence

log = logging.getLogger("oblivion_lip")

LIP_FPS = 30
LIP_TRACKS = 33
LIP_VERSION = 1
NEURAL_RATE = 16_000
NEURAL_HOP = NEURAL_RATE // LIP_FPS  # 533 samples per 30 fps frame
NEURAL_WIN = 1024
NEURAL_MELS = 40
NEURAL_SHAPES = 16
NEURAL_MAX_WEIGHT = 1.4

VISEME_AAH = 0
VISEME_BIGAAH = 1
VISEME_BMP = 2
VISEME_CHJSH = 3
VISEME_DST = 4
VISEME_EEE = 5
VISEME_EH = 6
VISEME_FV = 7
VISEME_I = 8
VISEME_K = 9
VISEME_N = 10
VISEME_OH = 11
VISEME_OOHQ = 12
VISEME_R = 13
VISEME_TH = 14
VISEME_W = 15

TRACK_BLINK_L = 16
TRACK_BLINK_R = 17
TRACK_BROW_UP_L = 22
TRACK_BROW_UP_R = 23

_DIGRAPHS: tuple[tuple[str, int], ...] = (
    ("sh", VISEME_CHJSH),
    ("ch", VISEME_CHJSH),
    ("th", VISEME_TH),
    ("ph", VISEME_FV),
    ("wh", VISEME_W),
    ("oo", VISEME_OOHQ),
    ("ee", VISEME_EEE),
    ("ea", VISEME_EEE),
    ("ou", VISEME_OH),
    ("ow", VISEME_OH),
    ("aw", VISEME_BIGAAH),
    ("ay", VISEME_EH),
    ("ai", VISEME_EH),
    ("er", VISEME_R),
    ("ar", VISEME_AAH),
    ("ng", VISEME_K),
)

_CHAR_VISEME: dict[str, int] = {
    "a": VISEME_AAH, "b": VISEME_BMP, "c": VISEME_K, "d": VISEME_DST,
    "e": VISEME_EH, "f": VISEME_FV, "g": VISEME_K, "h": VISEME_AAH,
    "i": VISEME_I, "j": VISEME_CHJSH, "k": VISEME_K, "l": VISEME_N,
    "m": VISEME_BMP, "n": VISEME_N, "o": VISEME_OH, "p": VISEME_BMP,
    "q": VISEME_OOHQ, "r": VISEME_R, "s": VISEME_DST, "t": VISEME_DST,
    "u": VISEME_OOHQ, "v": VISEME_FV, "w": VISEME_W, "x": VISEME_DST,
    "y": VISEME_EEE, "z": VISEME_DST,
}


def rle_encode_zeros(raw: bytes) -> bytes:
    out = bytearray()
    n = len(raw)
    i = 0
    while i < n:
        if raw[i] == 0:
            run = 0
            while i < n and raw[i] == 0 and run < 0xFFFF:
                run += 1
                i += 1
            out.append(0)
            out.extend(struct.pack("<H", run))
        else:
            out.append(raw[i])
            i += 1
    return bytes(out)


def rle_decode_zeros(encoded: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(encoded)
    while i < n:
        b = encoded[i]
        i += 1
        if b == 0 and i + 2 <= n:
            run = struct.unpack_from("<H", encoded, i)[0]
            i += 2
            out.extend(b"\x00" * run)
        else:
            out.append(b)
    return bytes(out)


def encode_lip(frames: Sequence[Sequence[float]], *, start_offset: int = 0) -> bytes:
    """Encode ``N`` frames of 33 float32 FaceGen weights into Oblivion's ``.lip`` binary."""
    frame_count = max(1, len(frames))
    body = bytearray(struct.pack("<Ii", frame_count, int(start_offset)))
    pack_frame = struct.Struct("<33f").pack
    for row in frames:
        vals = [0.0] * LIP_TRACKS
        for idx in range(min(LIP_TRACKS, len(row))):
            v = float(row[idx])
            vals[idx] = max(0.0, min(NEURAL_MAX_WEIGHT, v)) if abs(v) >= 0.015 else 0.0
        body.extend(pack_frame(*vals))
    # Vanilla Oblivion .lip files strip trailing zero bytes prior to zero-RLE.
    trimmed = bytes(body).rstrip(b"\x00")
    rle = rle_encode_zeros(trimmed)
    header = struct.pack("<3I", LIP_VERSION, 24 + 132 * frame_count, 1)
    return header + rle


def decode_lip(data: bytes) -> tuple[int, int, list[tuple[float, ...]]]:
    """Decode any Oblivion ``.lip`` binary into ``(version, start_offset, frames)``."""
    if len(data) < 12:
        raise ValueError("LIP data too short")
    version, expected_struct_size, rle_flag = struct.unpack_from("<3I", data, 0)
    start = 12
    if version != 1:
        if data[:1] != b"\xff":
            raise ValueError(f"Unsupported LIP version: {version}")
        rle_flag, start = 1, 1
        version = 1
    raw = rle_decode_zeros(data[start:]) if rle_flag else data[start:]
    if len(raw) < 8:
        raise ValueError("LIP payload too short")
    frame_count, start_offset = struct.unpack_from("<Ii", raw, 0)
    needed = 132 * frame_count
    body = raw[8:].ljust(needed, b"\x00")[:needed]
    if start == 12 and expected_struct_size not in {24 + needed, 24 + needed - 15}:
        raise ValueError(f"LIP header size mismatch: {expected_struct_size} != {24 + needed}")
    unpack_frame = struct.Struct("<33f").unpack_from
    frames = [unpack_frame(body, i * 132) for i in range(frame_count)]
    return version, start_offset, frames


# --- Neural Lip-Sync Loader (Reuses Trained 29,681-Track Model + Gestures) ---

def default_lip_cache_dirs(game_root: Path | None = None) -> list[Path]:
    dirs: list[Path] = []
    if game_root is not None:
        dirs.append(game_root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat" / "lip")
    docs = Path.home() / "Documents" / "My Games" / "Oblivion"
    dirs.append(docs / "OblivionAIChat" / "lip")
    dirs.append(docs / "LivingCyrodiil" / "cache" / "lip")
    return dirs


class NeuralLipSync:
    """Lazy loader for the trained 1D-CNN lip model (``lip_model.pt``) + vanilla ``gestures.npz``."""

    def __init__(self, search_dirs: Sequence[Path] | None = None) -> None:
        self.search_dirs = list(search_dirs) if search_dirs is not None else default_lip_cache_dirs()
        self._loaded = False
        self._net: Any = None
        self._mean: Any = None
        self._std: Any = None
        self._gestures: list[Any] = []
        self._fb: Any = None
        self._window: Any = None
        self.model_path: Path | None = None

    @property
    def ready(self) -> bool:
        return self._net is not None

    def ensure_loaded(self) -> bool:
        if self._loaded:
            return self._net is not None
        self._loaded = True
        try:
            import numpy as np  # type: ignore
            import torch  # type: ignore
        except ImportError:
            return False

        model_file = next((d / "lip_model.pt" for d in self.search_dirs if (d / "lip_model.pt").is_file()), None)
        gesture_file = next((d / "gestures.npz" for d in self.search_dirs if (d / "gestures.npz").is_file()), None)
        if model_file is None:
            return False

        try:
            saved = torch.load(model_file, map_location="cpu", weights_only=False)
            nn = torch.nn

            class Block(nn.Module):
                def __init__(self, ch: int, dilation: int) -> None:
                    super().__init__()
                    self.conv = nn.Conv1d(ch, ch, 5, padding=2 * dilation, dilation=dilation)
                    self.norm = nn.BatchNorm1d(ch)

                def forward(self, x):
                    return x + torch.nn.functional.gelu(self.norm(self.conv(x)))

            class LipNet(nn.Module):
                def __init__(self, ch: int = 128) -> None:
                    super().__init__()
                    self.inp = nn.Conv1d(NEURAL_MELS, ch, 3, padding=1)
                    self.blocks = nn.Sequential(*[Block(ch, d) for d in (1, 2, 4, 1)])
                    self.out = nn.Conv1d(ch, NEURAL_SHAPES, 1)

                def forward(self, x):
                    h = torch.nn.functional.gelu(self.inp(x))
                    return NEURAL_MAX_WEIGHT * torch.sigmoid(self.out(self.blocks(h)))

            net = LipNet()
            net.load_state_dict(saved["net"])
            net.eval()
            self._net = net
            self._mean = np.asarray(saved["mean"], dtype=np.float32)
            self._std = np.asarray(saved["std"], dtype=np.float32)
            self.model_path = model_file

            # Precompute 40-band log-mel filterbank matching training features.
            def hz2mel(h: float) -> float:
                return 2595.0 * math.log10(1.0 + h / 700.0)

            def mel2hz(m):
                return 700.0 * (10.0 ** (m / 2595.0) - 1.0)

            pts = mel2hz(np.linspace(hz2mel(60.0), hz2mel(7600.0), NEURAL_MELS + 2))
            bins = np.floor((NEURAL_WIN + 1) * pts / NEURAL_RATE).astype(int)
            fb = np.zeros((NEURAL_MELS, NEURAL_WIN // 2 + 1), dtype=np.float32)
            for i in range(1, NEURAL_MELS + 1):
                l_b, c_b, r_b = bins[i - 1], bins[i], bins[i + 1]
                fb[i - 1, l_b:c_b] = (np.arange(l_b, c_b) - l_b) / max(1, c_b - l_b)
                fb[i - 1, c_b:r_b] = (r_b - np.arange(c_b, r_b)) / max(1, r_b - c_b)
            self._fb = fb
            self._window = np.hanning(NEURAL_WIN).astype(np.float32)

            if gesture_file is not None:
                gdata = np.load(gesture_file, allow_pickle=False)
                lengths = gdata["lengths"]
                flat = gdata["tracks"]
                cuts = np.cumsum(lengths)[:-1]
                self._gestures = list(np.split(flat, cuts))
            log.info("Loaded trained neural lip model (%s, gestures=%d)", model_file, len(self._gestures))
            return True
        except Exception:
            log.exception("Failed loading neural lip model %s; using fallback visemes", model_file)
            self._net = None
            return False

    def predict_from_pcm(self, mono_samples: Any, sample_rate: int, seed: int = 0) -> list[list[float]] | None:
        if not self.ensure_loaded():
            return None
        import numpy as np  # type: ignore
        import torch  # type: ignore

        x = np.asarray(mono_samples, dtype=np.float32).reshape(-1)
        if x.size == 0 or sample_rate <= 0:
            return None
        if sample_rate != NEURAL_RATE:
            new_len = max(1, int(round(x.size * NEURAL_RATE / float(sample_rate))))
            x = np.interp(np.linspace(0, x.size - 1, new_len), np.arange(x.size), x).astype(np.float32)
        frames = max(1, int(round(x.size / float(NEURAL_RATE) * LIP_FPS)))
        rms = float(np.sqrt(np.mean(x * x)))
        if rms > 1e-6:
            x = x * (0.1 / rms)
        pad = np.pad(x, (NEURAL_WIN // 2, NEURAL_WIN + frames * NEURAL_HOP))
        idx = np.arange(frames)[:, None] * NEURAL_HOP + np.arange(NEURAL_WIN)[None, :]
        spec = np.abs(np.fft.rfft(pad[idx] * self._window, axis=1)) ** 2
        feats = np.log(spec.astype(np.float32) @ self._fb.T + 1e-6).astype(np.float32)
        inp = torch.from_numpy(((feats - self._mean) / self._std).T[None].astype(np.float32))
        with torch.no_grad():
            shapes = self._net(inp)[0].numpy().T.copy()
        shapes[shapes < 0.02] = 0.0

        out = np.zeros((frames, LIP_TRACKS), dtype=np.float32)
        out[:, :NEURAL_SHAPES] = shapes
        if self._gestures:
            lengths = np.array([len(g) for g in self._gestures])
            near = np.argsort(np.abs(lengths - frames))[:8]
            picked = self._gestures[int(near[random.Random(seed).randrange(len(near))])].astype(np.float32)
            src = np.linspace(0, len(picked) - 1, frames)
            for c in range(min(LIP_TRACKS - 16, picked.shape[1])):
                out[:, 16 + c] = np.interp(src, np.arange(len(picked)), picked[:, c])
        else:
            _apply_blinks_array(out, seed)
        return out.tolist()


def _apply_blinks_array(out: Any, seed: int) -> None:
    rng = random.Random(seed)
    shape = (0.5, 1.0, 1.0, 0.65, 0.3)
    t = rng.randint(8, 40)
    frames = len(out)
    while t < frames:
        for k, w in enumerate(shape):
            if t + k < frames:
                out[t + k][TRACK_BLINK_L] = max(float(out[t + k][TRACK_BLINK_L]), w)
                out[t + k][TRACK_BLINK_R] = max(float(out[t + k][TRACK_BLINK_R]), w)
        t += rng.randint(30, 90)


_DEFAULT_NEURAL: NeuralLipSync | None = None


def get_neural_lipsync(game_root: Path | None = None) -> NeuralLipSync:
    global _DEFAULT_NEURAL
    if _DEFAULT_NEURAL is None:
        _DEFAULT_NEURAL = NeuralLipSync(default_lip_cache_dirs(game_root))
    return _DEFAULT_NEURAL


# --- Fallback Deterministic Text + RMS Viseme Generator ----------------------

def text_to_visemes(text: str) -> list[int]:
    clean = re.sub(r"[^a-z\s]", " ", text.lower())
    visemes: list[int] = []
    i, n = 0, len(clean)
    while i < n:
        ch = clean[i]
        if ch.isspace():
            i += 1
            continue
        matched = False
        if i + 1 < n:
            pair = clean[i : i + 2]
            for dg, vis in _DIGRAPHS:
                if pair == dg:
                    visemes.append(vis)
                    i += 2
                    matched = True
                    break
        if not matched:
            vis = _CHAR_VISEME.get(ch)
            if vis is not None:
                visemes.append(vis)
            i += 1
    return visemes or [VISEME_AAH]


def _read_wav_mono(wav_path: Path) -> tuple[list[float], int, float]:
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        total_frames = wf.getnframes()
        raw = wf.readframes(total_frames)
    if rate <= 0 or total_frames <= 0 or sampwidth != 2:
        return [], 0, 0.0
    duration = total_frames / float(rate)
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    if channels > 1:
        mono = [sum(samples[i : i + channels]) / (channels * 32768.0) for i in range(0, len(samples), channels)]
    else:
        mono = [s / 32768.0 for s in samples]
    return mono, rate, duration


def _fallback_viseme_frames(mono: list[float], rate: int, duration: float, text: str) -> list[list[float]]:
    n_frames = max(1, int(math.ceil(duration * LIP_FPS)))
    hop = max(1, int(round(rate / float(LIP_FPS))))
    energies: list[float] = []
    peak = 1e-6
    for f in range(n_frames):
        seg = mono[f * hop : (f + 1) * hop]
        rms = math.sqrt(sum(x * x for x in seg) / len(seg)) if seg else 0.0
        energies.append(rms)
        if rms > peak:
            peak = rms
    norm = [min(1.0, (e / peak) ** 0.72) if e > peak * 0.04 else 0.0 for e in energies]

    visemes = text_to_visemes(text)
    voiced = [i for i, e in enumerate(norm) if e > 0.08]
    raw_frames: list[list[float]] = [[0.0] * LIP_TRACKS for _ in range(n_frames)]
    if voiced:
        v_count, vis_count = len(voiced), len(visemes)
        for rank, f_idx in enumerate(voiced):
            energy = norm[f_idx]
            pos = (rank / max(1, v_count - 1)) * max(0, vis_count - 1) if v_count > 1 else 0.0
            lo = int(math.floor(pos))
            hi = min(vis_count - 1, lo + 1)
            frac = pos - lo
            amp = min(0.95, 0.25 + 0.70 * energy)
            if visemes[lo] == visemes[hi]:
                raw_frames[f_idx][visemes[lo]] = amp
            else:
                raw_frames[f_idx][visemes[lo]] = amp * (1.0 - frac)
                raw_frames[f_idx][visemes[hi]] = amp * frac
            if energy > 0.65:
                brow = min(0.32, (energy - 0.55) * 0.6)
                raw_frames[f_idx][TRACK_BROW_UP_L] = brow
                raw_frames[f_idx][TRACK_BROW_UP_R] = brow

    smoothed: list[list[float]] = [[0.0] * LIP_TRACKS for _ in range(n_frames)]
    for i in range(n_frames):
        p = raw_frames[max(0, i - 1)]
        c = raw_frames[i]
        nx = raw_frames[min(n_frames - 1, i + 1)]
        for ch in range(LIP_TRACKS):
            smoothed[i][ch] = 0.22 * p[ch] + 0.56 * c[ch] + 0.22 * nx[ch]
    _apply_blinks_array(smoothed, zlib.crc32(text.encode("utf-8")))
    return smoothed


def loudness_gate(mono: Sequence[float], rate: int, frames: int, *, lead: int = 1) -> list[float]:
    """Per-frame 0..1 mouth gate from the voice's own loudness.

    The neural model's shapes only loosely follow the audio: the mouth stayed open in pauses and shut mid-word
    (slot 3, 2026-11-30, in-game report "lip sync not timed correctly"). Scaling the mouth tracks by loudness shuts
    the mouth in silence and opens it on syllables. Vanilla .lip files lead the sound by ~1-4 frames, so each
    frame also looks *lead* frames ahead.
    """
    if frames <= 0 or rate <= 0 or not mono:
        return [1.0] * max(0, frames)
    hop = rate / float(LIP_FPS)
    levels: list[float] = []
    for i in range(frames):
        seg = mono[int(i * hop): int((i + 1) * hop)]
        power = sum(s * s for s in seg) / len(seg) if seg else 0.0
        levels.append(10.0 * math.log10(power + 1e-12))
    peak = sorted(levels)[int(0.95 * (len(levels) - 1))]
    floor = peak - 30.0
    raw = [min(1.0, max(0.0, (db - floor) / 18.0)) for db in levels]
    ahead = [max(raw[i:i + lead + 1]) for i in range(frames)]
    return [0.25 * ahead[max(0, i - 1)] + 0.5 * ahead[i] + 0.25 * ahead[min(frames - 1, i + 1)] for i in range(frames)]


def _gate_mouth(frames: list[list[float]], gate: Sequence[float]) -> list[list[float]]:
    out = []
    for row, g in zip(frames, gate):
        row = list(row)
        for ch in range(min(NEURAL_SHAPES, len(row))):  # the 16 FaceGen mouth shapes; blinks/brows untouched
            row[ch] = row[ch] * g
        out.append(row)
    return out + [list(r) for r in frames[len(gate):]]


def generate_lip_from_wav(
    wav_path: Path,
    text: str,
    out_lip_path: Path,
    *,
    game_root: Path | None = None,
    use_neural: bool = True,
) -> tuple[Path, float, int]:
    """Generate a 30 fps Oblivion ``.lip`` file synced to ``wav_path`` and ``text``.

    Uses the trained neural 1D-CNN + vanilla gesture bank when present, falling
    back cleanly to text+RMS visemes otherwise. Writes atomically via temp file.
    """
    mono, rate, duration = _read_wav_mono(wav_path)
    frames: list[list[float]] | None = None
    if use_neural and mono and rate > 0:
        frames = get_neural_lipsync(game_root).predict_from_pcm(mono, rate, seed=zlib.crc32(text.encode("utf-8")))
    if not frames:
        frames = _fallback_viseme_frames(mono, rate or 16000, duration or 0.5, text)
    if mono and rate > 0:
        frames = _gate_mouth(frames, loudness_gate(mono, rate, len(frames)))
    blob = encode_lip(frames, start_offset=0)
    out_lip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_lip_path.with_suffix(".liptmp")
    tmp.write_bytes(blob)
    tmp.replace(out_lip_path)
    return out_lip_path, duration, len(frames)
