"""Local Oblivion v2 voice service: Open-Mic VAD + loudness + unified voice clone + MP3/.lip.

Wire contract with ``OblivionAIChat.dll`` (see ``notes/OPEN_MIC_DESIGN.md``):

- stdin commands:
  - ``listen-on`` / ``listen-off`` — enable/disable continuous hands-free open-mic capture
  - ``mic-pause`` / ``mic-resume`` — pause/resume open-mic capture during menus/loading
  - ``say<TAB><voice_profile><TAB><out_base_without_ext><TAB><text>`` — synthesize
    cloned speech via the unified voice-clone server (``http://127.0.0.1:8021``),
    encode 44.1 kHz mono 64 kbps ``.mp3`` + FaceGen ``.lip``, and reply on stdout
    with one JSON line:
    ``{"ok": true, "seconds": s, "mp3": path, "lip": lip_path}``
    or ``{"ok": false, "error": "plain sentence"}``.
- named pipe events (to plugin):
  - ``speech-start`` — emitted as soon as microphone speech starts (lets bridge
    cancel any radiant/background LLM generation immediately)
  - ``speech-end`` — emitted when the VAD segment ends, before asynchronous STT;
    this always releases the bridge capture gate, including empty/error/echo
    transcripts
  - ``heard<TAB><loudness><TAB><db><TAB><text>`` — loudness in
    ``whisper|normal|raised|shout``
  - ``notice<TAB><plain sentence>`` — player-facing diagnostics

Uses ``oblivion_bridge.http_local.urlopen_local`` so loopback calls to the local
voice clone server and whisper-server never fail under an environment proxy.
No cloud TTS, SAPI fallback, or copied game audio is ever used.
"""
from __future__ import annotations

import argparse
import configparser
import io
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections import deque
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oblivion_bridge.http_local import urlopen_local
from tools.oblivion_lip import default_lip_cache_dirs, generate_lip_from_wav, get_neural_lipsync

DEFAULT_STT_URL = "http://127.0.0.1:8080/inference"
DEFAULT_CLONE_URL = "http://127.0.0.1:8021"
DEFAULT_CLONE_SERVER = ""
DEFAULT_FFMPEG = ""


def resolve_ffmpeg(configured: str = "", game_root: Path | None = None) -> str:
    """Locate ffmpeg cleanly without hardcoded developer machine paths."""
    raw = str(configured or "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(raw)
        if found:
            return found
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        bundled = str(imageio_ffmpeg.get_ffmpeg_exe() or "")
        if bundled and Path(bundled).is_file():
            return bundled
    except Exception:
        pass
    local_app = os.environ.get("LOCALAPPDATA") or ""
    program_files = os.environ.get("ProgramFiles") or ""
    candidates: list[Path] = []
    if game_root is not None:
        candidates.extend((game_root / "ffmpeg.exe", game_root / "tools" / "ffmpeg.exe"))
    candidates.extend((ROOT / "ffmpeg.exe", ROOT / "tools" / "ffmpeg.exe"))
    if local_app:
        candidates.append(Path(local_app) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe")
    if program_files:
        candidates.extend((
            Path(program_files) / "ffmpeg" / "bin" / "ffmpeg.exe",
            Path(program_files) / "AMD" / "AI_Bundle" / "Amuse" / "ffmpeg.exe",
        ))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return raw if raw and raw != "ffmpeg" else ""


def resolve_lame(game_root: Path) -> Path:
    """Locate lame.exe in the game folder, staged root, or PATH."""
    for candidate in (game_root / "lame.exe", ROOT / "lame.exe"):
        if candidate.is_file():
            return candidate
    found = shutil.which("lame")
    if found and Path(found).is_file():
        return Path(found)
    return game_root / "lame.exe"

CAPTURE_RATE = 16000
FRAME_MS = 30
FRAME_SAMPLES = (CAPTURE_RATE * FRAME_MS) // 1000
STT_START_SECONDS = 90
STT_REPLY_SECONDS = 30
CLONE_START_SECONDS = 90
CLONE_REPLY_SECONDS = 90
# Give the first in-game line a chance to wait for the managed server's cold
# XTTS load/warm-up. If the server still is not ready, the caller gets the
# existing text-only fallback instead of hanging forever.
CLONE_FIRST_LINE_WAIT_SECONDS = 60.0
CLONE_LOADING_WAIT_SECONDS = 30.0


class VoicesStillLoading(RuntimeError):
    """The XTTS voice model has not finished loading; the line plays as text only."""


def oblivion_mp3_problem(head: bytes) -> str:
    """'' when *head* (the first bytes of an MP3) matches what Oblivion's own MP3 reader accepts.

    Oblivion 1.2.0416's reader (0x006B4500 counts FF FB frames; 0x006B3790 parses the header) takes only
    MPEG-1 Layer 3 without CRC, 32-64 kbps, 44.1/48/32 kHz, mono. Vanilla voices also begin directly with a frame.
    """
    if head[:3] == b"ID3":
        return "starts with an ID3 tag (vanilla voices start with an audio frame)"
    if len(head) < 4 or head[0] != 0xFF or head[1] != 0xFB:
        return "does not start with an MPEG-1 Layer 3 frame (FF FB)"
    if b"Xing" in head[:200] or b"Info" in head[:200]:
        return "has a Xing/Info header frame (vanilla voices have none)"
    bitrate_index, rate_index, mode = head[2] >> 4, (head[2] >> 2) & 3, head[3] >> 6
    if not 1 <= bitrate_index <= 5:
        return "bitrate is not 32-64 kbps"
    if rate_index > 2:
        return "invalid sample rate"
    if mode != 3:
        return "not mono"
    return ""
ECHO_WINDOW_SECONDS = 10.0
CREATE_NO_WINDOW = 0x08000000

_WORD_RE = re.compile(r"[a-z0-9']+")


def voice_settings(game_root: Path) -> dict[str, str]:
    """Read ``[Voice]`` keys from installed or staged ``OblivionAIChat.ini``."""
    ini = configparser.ConfigParser(interpolation=None)
    for candidate in (
        game_root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat.ini",
        game_root / "plugin" / "build" / "OblivionAIChat.ini",
    ):
        if candidate.is_file():
            ini.read(candidate, encoding="utf-8")
            break
    return {
        "stt_url": ini.get("Voice", "STTURL", fallback="").strip() or DEFAULT_STT_URL,
        "stt_server": ini.get("Voice", "STTServer", fallback="").strip(),
        "clone_url": ini.get("Voice", "CloneServerURL", fallback="").strip() or DEFAULT_CLONE_URL,
        "clone_server": ini.get("Voice", "CloneServerScript", fallback="").strip() or DEFAULT_CLONE_SERVER,
        "ffmpeg": resolve_ffmpeg(ini.get("Voice", "FFmpegPath", fallback="").strip() or DEFAULT_FFMPEG, game_root),
    }


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def rms_db(samples: Any) -> float:
    """Compute dBFS of a float32 audio array/sequence (floored at -90 dB)."""
    if len(samples) == 0:
        return -90.0
    try:
        import numpy as np  # type: ignore

        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        rms = float(np.sqrt(np.mean(arr * arr)))
    except ImportError:
        rms = math.sqrt(sum(float(x) * float(x) for x in samples) / len(samples))
    if rms <= 1e-6:
        return -90.0
    return max(-90.0, 20.0 * math.log10(rms))


def speech_rms_db(chunks: list[Any]) -> float:
    """Compute dBFS over active speech frames, ignoring trailing silence and quiet pre-roll."""
    chunk_dbs = [rms_db(c) for c in chunks if len(c) > 0]
    if not chunk_dbs:
        return -90.0
    peak = max(chunk_dbs)
    cutoff = peak - 15.0
    active = [c for c, db in zip((c for c in chunks if len(c) > 0), chunk_dbs) if db >= cutoff]
    if not active:
        return peak
    try:
        import numpy as np  # type: ignore

        joined = np.concatenate([np.asarray(c, dtype=np.float32).reshape(-1) for c in active])
    except ImportError:
        joined = [float(x) for c in active for x in c]
    return rms_db(joined)


class LoudnessTracker:
    """Running baseline speech loudness classifier with optional JSON persistence."""

    MIN_BASELINE_DB = -34.0
    MAX_BASELINE_DB = -12.0

    def __init__(self, calibration_path: Path | None = None, initial_baseline_db: float = -24.0) -> None:
        self.path = calibration_path
        self.baseline_db = max(self.MIN_BASELINE_DB, min(self.MAX_BASELINE_DB, float(initial_baseline_db)))
        self._load()

    def _load(self) -> None:
        if self.path and self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("baseline_db"), (int, float)):
                    loaded = float(raw["baseline_db"])
                    if -38.0 <= loaded <= -10.0:
                        self.baseline_db = max(self.MIN_BASELINE_DB, min(self.MAX_BASELINE_DB, loaded))
                    else:
                        # Heal drifted calibration (e.g. from pre-roll/trailing silence) back to default.
                        self._save()
            except (OSError, ValueError):
                pass

    def _save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"baseline_db": round(self.baseline_db, 2)}), encoding="utf-8")
        except OSError:
            pass

    def classify(self, utterance_db: float, *, adapt: bool = True) -> tuple[str, float]:
        """Classify ``utterance_db`` relative to the player's running baseline."""
        utt = float(utterance_db)
        delta = utt - self.baseline_db
        if delta <= -10.0:
            label = "whisper"
        elif delta >= 12.0:
            label = "shout"
        elif delta >= 6.0:
            label = "raised"
        else:
            label = "normal"
        if adapt:
            if label == "normal":
                # Gently adapt baseline on normal-band speech.
                self.baseline_db = 0.88 * self.baseline_db + 0.12 * utt
            elif -40.0 <= utt <= -6.0:
                # Slowly track persistent mic-gain changes so a drifted baseline recovers cleanly.
                self.baseline_db = 0.96 * self.baseline_db + 0.04 * utt
            self.baseline_db = max(self.MIN_BASELINE_DB, min(self.MAX_BASELINE_DB, self.baseline_db))
            self._save()
        return label, round(delta, 1)


class EchoFilter:
    """Drops microphone transcripts that echo a line this service voiced within 10 seconds."""

    def __init__(self, window_seconds: float = ECHO_WINDOW_SECONDS) -> None:
        self.window_seconds = float(window_seconds)
        self._recent: deque[tuple[float, list[str]]] = deque(maxlen=24)
        self._lock = threading.Lock()

    def remember(self, text: str, now: float | None = None) -> None:
        tokens = _words(text)
        if not tokens:
            return
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._recent.append((ts, tokens))

    def is_echo(self, transcript: str, now: float | None = None) -> bool:
        heard = _words(transcript)
        if not heard:
            return False
        ts = time.monotonic() if now is None else now
        heard_set = set(heard)
        with self._lock:
            while self._recent and (ts - self._recent[0][0]) > self.window_seconds:
                self._recent.popleft()
            for _t, spoken in self._recent:
                if not spoken:
                    continue
                overlap = len(heard_set.intersection(spoken)) / max(1, len(heard_set))
                if overlap >= 0.72 and len(heard) <= len(spoken) + 4:
                    return True
        return False


def _protocol_stdout() -> TextIO:
    """Reserve stdout strictly for JSON response lines; redirect stray prints to stderr."""
    protocol = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1, newline="\n")
    try:
        os.dup2(sys.stderr.fileno(), 1)
    except (AttributeError, OSError, ValueError):
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
    sys.stdout = sys.stderr if sys.stderr is not None else open(os.devnull, "w", encoding="utf-8")
    return protocol


def _port_open(url: str, timeout: float = 1.0) -> bool:
    parts = urllib.parse.urlsplit(url)
    try:
        with socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 80), timeout=timeout):
            return True
    except OSError:
        return False


def _wav_duration(wav_bytes: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate()
            return wf.getnframes() / float(rate) if rate > 0 else 0.0
    except wave.Error:
        return 0.0


def _trim_leading_silence_wav(wav_bytes: bytes, threshold_ratio: float = 0.0056, pad_seconds: float = 0.03) -> bytes:
    """Trim leading silence (< -45 dBFS) from 16-bit PCM WAV so MP3 and neural .lip share one timeline."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
    except wave.Error:
        return wav_bytes
    if sampwidth != 2 or channels <= 0 or rate <= 0 or nframes <= 0:
        return wav_bytes
    import struct

    frame_bytes = channels * 2
    hop = max(1, rate // 100)  # 10 ms step
    thresh = int(32768 * threshold_ratio)
    first_voiced = None
    for f in range(0, nframes, hop):
        end = min(nframes, f + hop)
        chunk = raw[f * frame_bytes : end * frame_bytes]
        samples = struct.unpack(f"<{len(chunk) // 2}h", chunk)
        if any(abs(s) >= thresh for s in samples):
            first_voiced = f
            break
    if first_voiced is None:
        return wav_bytes
    start_frame = max(0, first_voiced - int(rate * pad_seconds))
    if start_frame <= 0 or start_frame >= nframes - hop:
        return wav_bytes
    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(rate)
        wf.writeframes(raw[start_frame * frame_bytes :])
    return out.getvalue()


class VoiceService:
    def __init__(
        self,
        game_root: Path,
        *,
        stt_pipe: str = "",
        stt_url: str = DEFAULT_STT_URL,
        stt_server: str = "",
        clone_url: str = DEFAULT_CLONE_URL,
        clone_server: str = DEFAULT_CLONE_SERVER,
        ffmpeg_path: str = DEFAULT_FFMPEG,
        calibration_path: Path | None = None,
    ) -> None:
        self.game_root = Path(game_root)
        self.stt_pipe = stt_pipe
        self.stt_url = stt_url
        self.stt_server = stt_server
        self.clone_url = clone_url.rstrip("/")
        self.clone_server = clone_server
        self.ffmpeg_path = resolve_ffmpeg(ffmpeg_path, self.game_root)
        self.lame_path = resolve_lame(self.game_root)
        self.loudness = LoudnessTracker(calibration_path)
        self.echo_filter = EchoFilter()

        self._pipe: TextIO | None = None
        self._pipe_lock = threading.Lock()
        self._stt_lock = threading.Lock()
        self._clone_lock = threading.Lock()
        self._clone_warm = threading.Event()
        self._warming = False
        self._stt_process: subprocess.Popen[bytes] | None = None
        self._clone_process: subprocess.Popen[bytes] | None = None
        self._out: TextIO | None = None
        self._stop = threading.Event()

        # Open-mic VAD state
        self._listening = False
        self._paused = False
        self._audio_stream = None
        self._noise_floor_db = -50.0
        self._in_speech = False
        self._speech_frames: list[Any] = []
        self._pre_roll: deque[Any] = deque(maxlen=8)
        self._silence_count = 0
        self._speech_start_at = 0.0

    @staticmethod
    def capture_device() -> tuple[str, str]:
        try:
            import sounddevice as sd  # type: ignore
        except ImportError:
            return "", f"sounddevice is not installed for {sys.executable}"
        try:
            return str(sd.query_devices(kind="input")["name"]), ""
        except Exception as error:
            return "", f"no microphone available ({error})"

    def stt_answering(self, timeout: float = 1.0) -> bool:
        return _port_open(self.stt_url, timeout=timeout)

    def clone_answering(self, timeout: float = 1.0) -> bool:
        return _port_open(self.clone_url, timeout=timeout)

    def clone_model_state(self) -> str:
        """clone_server.py's GET /status: loading, warming, ok or error; empty when unavailable."""
        try:
            with urlopen_local(f"{self.clone_url}/status", timeout=2.0) as resp:
                return str(json.loads(resp.read().decode("utf-8")).get("status") or "")
        except (OSError, ValueError, AttributeError):
            return ""

    def clone_model_ready(self) -> bool:
        """True once clone_server.py reports its XTTS model loaded."""
        return self.clone_model_state() == "ok"

    def check(self) -> dict[str, object]:
        device, device_problem = self.capture_device()
        stt_ok = self.stt_answering()
        clone_ok = self.clone_answering()
        encoder_ok = (bool(self.ffmpeg_path) and Path(self.ffmpeg_path).is_file()) or self.lame_path.is_file()
        lip_model = next(
            (str(d / "lip_model.pt") for d in default_lip_cache_dirs(self.game_root) if (d / "lip_model.pt").is_file()),
            "",
        )
        return {
            "ready": bool(device) and encoder_ok and (stt_ok or (bool(self.stt_server) and Path(self.stt_server).is_file()))
            and (clone_ok or (bool(self.clone_server) and Path(self.clone_server).is_file())),
            "capture_device": device,
            "capture_problem": device_problem,
            "stt_url": self.stt_url,
            "stt_answering": stt_ok,
            "stt_server": self.stt_server,
            "clone_url": self.clone_url,
            "clone_answering": clone_ok,
            "clone_server": self.clone_server,
            "encoder_available": encoder_ok,
            "neural_lip_model": lip_model,
            "baseline_db": self.loudness.baseline_db,
            "python": sys.executable,
        }

    # --- Managed Local Servers (Whisper STT & Unified Voice Clone) ------------

    def ensure_stt_server(self) -> str:
        with self._stt_lock:
            if self.stt_answering():
                return ""
            if not self.stt_server:
                return f"nothing answers at {self.stt_url} and no STTServer is configured"
            server = Path(self.stt_server)
            if not server.is_file():
                return f"STTServer file {server} does not exist"
            if self._stt_process is None or self._stt_process.poll() is not None:
                cmd = ["cmd.exe", "/d", "/c", str(server)] if server.suffix.lower() in {".bat", ".cmd"} else [str(server)]
                self._stt_process = subprocess.Popen(
                    cmd,
                    cwd=str(server.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                )
            deadline = time.monotonic() + STT_START_SECONDS
            while time.monotonic() < deadline:
                if self.stt_answering():
                    return ""
                if self._stt_process.poll() is not None:
                    return f"STTServer {server.name} exited while starting"
                time.sleep(0.5)
            return f"STTServer {server.name} did not answer within {STT_START_SECONDS}s"

    def ensure_clone_server(self) -> str:
        with self._clone_lock:
            if self.clone_answering():
                return ""
            if not self.clone_server:
                return f"nothing answers at {self.clone_url} and no CloneServerScript is configured"
            script = Path(self.clone_server)
            if not script.is_file():
                return f"CloneServerScript {script} does not exist"
            if self._clone_process is None or self._clone_process.poll() is not None:
                self._clone_process = subprocess.Popen(
                    [sys.executable, str(script)],
                    cwd=str(script.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW,
                )
            deadline = time.monotonic() + CLONE_START_SECONDS
            while time.monotonic() < deadline:
                if self.clone_answering():
                    return ""
                if self._clone_process.poll() is not None:
                    return f"voice clone server {script.name} exited while starting"
                time.sleep(0.5)
            return f"voice clone server did not answer at {self.clone_url} within {CLONE_START_SECONDS}s"

    def _kill_proc(self, proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            pass

    def stop_managed_servers(self) -> None:
        self._kill_proc(self._stt_process)
        self._stt_process = None
        self._kill_proc(self._clone_process)
        self._clone_process = None

    # --- Synthesis via Unified clone_server.py + MP3 + .lip -------------------

    def _warm_clone(self) -> None:
        """Start or reuse the voice clone server and wait for its managed warm-up."""
        try:
            if self.ensure_clone_server():
                return
            deadline = time.monotonic() + 300.0
            while time.monotonic() < deadline and self.clone_model_state() in {"loading", "warming"}:
                time.sleep(2.0)
            state = self.clone_model_state()
            if state not in {"ok", ""}:
                return
            # The managed clone server now reports "ok" only after it has
            # already run its own GPU warm-up line. Avoid synthesizing a
            # second hidden line here, which used to delay the first real NPC
            # response and race the game's scene timeout.
            logging.info("Voice clone server warm; NPC lines are voiced from now on")
        except Exception:
            logging.exception("voice clone warm-up failed")
        finally:
            self._warming = False
            self._clone_warm.set()

    def request_clone_wav(self, voice_profile: str, text: str) -> bytes:
        if self._warming and not self._clone_warm.is_set():
            if not self._clone_warm.wait(timeout=CLONE_FIRST_LINE_WAIT_SECONDS):
                raise VoicesStillLoading("NPC voices are still loading; this line is text only.")
        problem = self.ensure_clone_server()
        if problem:
            raise RuntimeError(problem)
        if self.clone_model_state() in {"loading", "warming"}:
            # XTTS needs ~70 s after launch. Asking now held the line 28 s in clone_server.py and then timed out at
            # 45 s (OblivionAIChat.log 2026-11-30 20:10:18), so the player waited and still got no voice. Say it as
            # text right away instead; lines after the model loads are voiced.
            raise VoicesStillLoading("NPC voices are still loading (about a minute after launch); this line is text only.")
        payload = json.dumps({"text": text.strip(), "speaker_wav": voice_profile, "language": "en"}).encode("utf-8")
        wav_bytes = b""
        for attempt in range(2):
            req = urllib.request.Request(
                f"{self.clone_url}/tts_to_audio/",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urlopen_local(req, timeout=CLONE_REPLY_SECONDS) as resp:
                    wav_bytes = resp.read()
                break
            except urllib.error.HTTPError as err:
                if err.code != 503 or attempt:
                    raise
                # 503 = the voice model is still loading. Wait for it instead of dropping the NPC's voice.
                deadline = time.monotonic() + CLONE_LOADING_WAIT_SECONDS
                while time.monotonic() < deadline and not self.clone_model_ready():
                    time.sleep(1.0)
                if not self.clone_model_ready():
                    raise VoicesStillLoading(
                        "NPC voices are still loading (about a minute after launch); this line is text only."
                    ) from err
        if not wav_bytes.startswith(b"RIFF"):
            raise RuntimeError(f"voice clone server returned non-WAV payload for {voice_profile}")
        return wav_bytes

    def encode_mp3(self, wav_path: Path, mp3_path: Path) -> None:
        """Encode WAV to Oblivion-compatible 44.1 kHz mono 64 kbps CBR MP3 (atomic replace)."""
        mp3_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp3 = mp3_path.with_suffix(".mp3tmp")
        ffmpeg = Path(self.ffmpeg_path) if self.ffmpeg_path else None
        if ffmpeg is not None and ffmpeg.is_file():
            # Prevent clipping without shifting start time so MP3 and neural .lip stay sample-aligned.
            af = "alimiter=limit=0.95"
            cmd = [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(wav_path),
                "-af",
                af,
                "-ar",
                "44100",
                "-ac",
                "1",
                "-b:a",
                "64k",
                "-codec:a",
                "libmp3lame",
                # Vanilla voice MP3s start straight with an audio frame: no ID3 tag, no Xing/Info frame
                # (Oblivion - Voices*.bsa, checked 2026-11-30). ffmpeg adds both unless told not to.
                "-map_metadata",
                "-1",
                "-id3v2_version",
                "0",
                "-write_id3v1",
                "0",
                "-write_xing",
                "0",
                "-f",
                "mp3",
                str(tmp_mp3),
            ]
        elif self.lame_path.is_file():
            cmd = [str(self.lame_path), "--quiet", "-t", "-m", "m", "--resample", "44.1", "-b", "64", str(wav_path), str(tmp_mp3)]
        else:
            raise FileNotFoundError("Neither ffmpeg.exe nor lame.exe is available for Oblivion MP3 encoding.")
        result = subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW, check=False)
        if result.returncode != 0 or not tmp_mp3.is_file() or tmp_mp3.stat().st_size == 0:
            tmp_mp3.unlink(missing_ok=True)
            raise RuntimeError(f"MP3 encoding failed (exit {result.returncode}): {result.stderr.decode('utf-8', 'replace')[:180]}")
        problem = oblivion_mp3_problem(tmp_mp3.read_bytes()[:4096])
        if problem:
            tmp_mp3.unlink(missing_ok=True)
            raise RuntimeError(f"encoded MP3 would not play in Oblivion: {problem}")
        tmp_mp3.replace(mp3_path)

    def synthesize_to_files(self, voice_profile: str, out_base: Path, text: str) -> dict[str, Any]:
        """Generate ``<out_base>.mp3`` + ``<out_base>.lip`` for Oblivion ``SayTo`` playback."""
        clean_text = _one_line(text)
        if not clean_text:
            return {"ok": False, "error": "Empty speech text."}
        wav_bytes = _trim_leading_silence_wav(self.request_clone_wav(voice_profile, clean_text))
        seconds = _wav_duration(wav_bytes)
        mp3_path = out_base.with_suffix(".mp3")
        lip_path = out_base.with_suffix(".lip")
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_wav = Path(tmp.name)
            tmp.write(wav_bytes)
        try:
            self.encode_mp3(tmp_wav, mp3_path)
            lip_out: str | None = None
            try:
                _, lip_sec, _ = generate_lip_from_wav(tmp_wav, clean_text, lip_path, game_root=self.game_root)
                lip_out = str(lip_path)
                if seconds <= 0:
                    seconds = lip_sec
            except Exception:
                logging.exception("LIP generation failed; keeping MP3 playback")
        finally:
            try:
                tmp_wav.unlink(missing_ok=True)
            except OSError:
                pass
        self.echo_filter.remember(clean_text)
        return {"ok": True, "seconds": round(max(0.2, seconds), 3), "mp3": str(mp3_path), "lip": lip_out}

    # --- STT & Open-Mic VAD ---------------------------------------------------

    def transcribe_wav(self, wav: bytes) -> str:
        boundary = "----OblivionAIChatBoundary"
        payload = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="oblivion.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("ascii") + wav + f"\r\n--{boundary}--\r\n".encode("ascii")
        raw: Any = None
        for attempt in range(2):
            request = urllib.request.Request(
                self.stt_url,
                data=payload,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            try:
                with urlopen_local(request, timeout=STT_REPLY_SECONDS) as response:
                    raw = json.loads(response.read().decode("utf-8"))
                break
            except urllib.error.HTTPError as err:
                # whisper-server answered 500 once in play (2026-11-30 19:14, while XTTS was loading onto the same
                # GPU); the same audio decodes fine on a second try.
                if err.code < 500 or attempt:
                    raise
                time.sleep(0.5)
        return _one_line(raw.get("text", "") if isinstance(raw, dict) else "")

    @staticmethod
    def _wav_bytes(chunks: list[Any], sample_rate: int = CAPTURE_RATE) -> bytes:
        try:
            import numpy as np  # type: ignore

            values = np.concatenate([np.asarray(c, dtype=np.float32).reshape(-1) for c in chunks]) if chunks else np.zeros(0, dtype=np.float32)
            values = np.clip(values, -1.0, 1.0)
            pcm = (values * 32767.0).astype(np.int16).tobytes()
        except ImportError:
            flat = [max(-1.0, min(1.0, float(x))) for c in chunks for x in c]
            pcm = b"".join(int(x * 32767.0).to_bytes(2, "little", signed=True) for x in flat)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)
        return buf.getvalue()

    def _connect_pipe(self) -> None:
        if not self.stt_pipe:
            return
        while not self._stop.is_set():
            try:
                pipe = open(self.stt_pipe, "w", encoding="utf-8", buffering=1, newline="\n")
                with self._pipe_lock:
                    self._pipe = pipe
                logging.info("connected to OBSE speech pipe")
                return
            except OSError:
                time.sleep(0.25)

    def _write_pipe(self, line: str) -> bool:
        with self._pipe_lock:
            pipe = self._pipe
            if pipe is None:
                return False
            try:
                pipe.write(line)
                pipe.flush()
                return True
            except OSError:
                return False

    def notify(self, sentence: str) -> None:
        text = _one_line(sentence)
        logging.warning("notice: %s", text)
        self._write_pipe(f"notice\t{text}\n")

    def process_utterance(self, chunks: list[Any]) -> None:
        """Transcribe one VAD-segmented utterance, filter self-echo, and emit ``heard``."""
        if not chunks:
            return
        problem = self.ensure_stt_server()
        if problem:
            self.notify(f"Speech-to-text unavailable: {problem}.")
            return
        try:
            text = self.transcribe_wav(self._wav_bytes(chunks))
        except urllib.error.HTTPError as err:
            logging.exception("STT request failed")
            self.notify(f"Speech-to-text could not read that (HTTP {err.code}); please say it again.")
            return
        except (OSError, ValueError, TypeError):
            logging.exception("STT request failed")
            self.notify(f"Speech-to-text server at {self.stt_url} did not answer.")
            return
        if not text:
            return
        if self.echo_filter.is_echo(text):
            logging.info("dropped self-echo transcript: %s", text)
            return
        utt_db = speech_rms_db(chunks)
        loudness, delta_db = self.loudness.classify(utt_db)
        logging.info("heard (%s, %.1f dB, base=%.1f dB): %s", loudness, utt_db, self.loudness.baseline_db, _one_line(text)[:80])
        self._write_pipe(f"heard\t{loudness}\t{delta_db:.1f}\t{_one_line(text)}\n")

    def feed_audio_frame(self, frame: Any) -> None:
        """Process one 30 ms mono float32 frame through open-mic VAD."""
        if not self._listening or self._paused:
            return
        db = rms_db(frame)
        threshold = max(-42.0, self._noise_floor_db + 11.0)
        if not self._in_speech:
            self._pre_roll.append(frame)
            if db < threshold:
                self._noise_floor_db = 0.96 * self._noise_floor_db + 0.04 * db
            else:
                self._in_speech = True
                self._speech_start_at = time.monotonic()
                self._silence_count = 0
                self._speech_frames = list(self._pre_roll)
                self._write_pipe("speech-start\n")
        else:
            self._speech_frames.append(frame)
            if db < threshold - 3.0:
                self._silence_count += 1
            else:
                self._silence_count = 0
            elapsed = time.monotonic() - self._speech_start_at
            if self._silence_count >= 20 or elapsed >= 15.0:  # ~600 ms trailing silence
                chunks = list(self._speech_frames)
                self._speech_frames = []
                self._in_speech = False
                self._silence_count = 0
                self._write_pipe("speech-end\n")
                if len(chunks) >= 8:  # >= ~240 ms utterance
                    threading.Thread(target=self.process_utterance, args=(chunks,), daemon=True).start()

    def start_listening(self) -> None:
        if self._listening:
            return
        try:
            import sounddevice as sd  # type: ignore
        except ImportError:
            self.notify(f"Open-mic capture unavailable: sounddevice is not installed for {sys.executable}.")
            return
        threading.Thread(target=self.ensure_stt_server, daemon=True).start()

        def callback(indata, _frames, _time, _status):
            self.feed_audio_frame(indata[:, 0].copy())

        try:
            self._audio_stream = sd.InputStream(
                samplerate=CAPTURE_RATE,
                channels=1,
                blocksize=FRAME_SAMPLES,
                dtype="float32",
                callback=callback,
            )
            self._audio_stream.start()
            self._listening = True
            self._paused = False
        except Exception as err:
            self._audio_stream = None
            self.notify(f"Could not open microphone: {_one_line(str(err))}")

    def stop_listening(self) -> None:
        self._listening = False
        self._in_speech = False
        self._speech_frames = []
        stream = self._audio_stream
        self._audio_stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    # --- Main Protocol Loop ---------------------------------------------------

    def _reply(self, payload: dict[str, Any]) -> None:
        out = self._out or sys.stdout
        out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        out.flush()

    def run(self, out: TextIO, commands: TextIO) -> None:
        self._out = out
        if self.stt_pipe:
            threading.Thread(target=self._connect_pipe, daemon=True).start()
            threading.Thread(target=lambda: get_neural_lipsync(self.game_root).ensure_loaded(), daemon=True).start()
            if self.clone_server and Path(self.clone_server).is_file():
                self._warming = True
                threading.Thread(target=self._warm_clone, daemon=True).start()
        try:
            for raw in commands:
                line = raw.rstrip("\r\n")
                if line == "listen-on":
                    self.start_listening()
                elif line == "listen-off":
                    self.stop_listening()
                elif line == "mic-pause":
                    self._paused = True
                elif line == "mic-resume":
                    self._paused = False
                elif line.startswith("say\t"):
                    parts = line.split("\t", 3)
                    if len(parts) < 4:
                        self._reply({"ok": False, "error": "Malformed say command."})
                        continue
                    _, profile, out_base_str, text = parts
                    try:
                        result = self.synthesize_to_files(profile.strip(), Path(out_base_str.strip()), text)
                    except VoicesStillLoading as err:
                        logging.warning("voice for %s skipped: %s", profile, err)
                        msg = str(err)
                        self.notify(msg)
                        result = {"ok": False, "error": msg}
                    except Exception as err:
                        logging.exception("voice synthesis failed for %s", profile)
                        msg = f"NPC voice synthesis failed ({_one_line(str(err))[:160]})."
                        self.notify(msg)
                        result = {"ok": False, "error": msg}
                    self._reply(result)
        finally:
            self._stop.set()
            self.stop_listening()
            self.stop_managed_servers()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--game-root", required=True, type=Path)
    parser.add_argument("--stt-events", default="")
    parser.add_argument("--stt-url", default="")
    parser.add_argument("--clone-url", default="")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    game_root = args.game_root.resolve()
    runtime_dir = game_root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=runtime_dir / "voice-service.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    settings = voice_settings(game_root)
    service = VoiceService(
        game_root,
        stt_pipe=args.stt_events,
        stt_url=args.stt_url or settings["stt_url"],
        stt_server=settings["stt_server"],
        clone_url=args.clone_url or settings["clone_url"],
        clone_server=settings["clone_server"],
        ffmpeg_path=settings["ffmpeg"],
        calibration_path=runtime_dir / "voice_calibration.json",
    )
    if args.check:
        report = service.check()
        print(json.dumps(report, indent=2))
        return 0 if report["ready"] else 1
    commands = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    service.run(_protocol_stdout(), commands)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
