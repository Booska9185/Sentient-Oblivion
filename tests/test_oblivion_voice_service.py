from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("oblivion_voice_service", ROOT / "tools" / "oblivion_voice_service.py")
voice = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(voice)

from tools.oblivion_lip import decode_lip


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def make_sine_wav(seconds: float = 0.6, rate: int = 22050, freq: float = 220.0) -> bytes:
    n = int(seconds * rate)
    samples = [int(14000 * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(n)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return buf.getvalue()


class VoiceServiceV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="oai_voice_")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def make_service(self, *, stt_url: str = "http://127.0.0.1:9/inference", clone_url: str = "http://127.0.0.1:9") -> object:
        svc = voice.VoiceService(
            self.root,
            stt_url=stt_url,
            stt_server="",
            clone_url=clone_url,
            clone_server="",
            calibration_path=self.root / "cal.json",
        )
        svc._pipe = io.StringIO()
        self.addCleanup(svc.stop_managed_servers)
        return svc

    def test_settings_read_from_staged_or_installed_ini(self) -> None:
        ini = self.root / "plugin" / "build" / "OblivionAIChat.ini"
        ini.parent.mkdir(parents=True)
        ini.write_text(
            "[Voice]\nSTTURL=http://127.0.0.1:9991/inference\nCloneServerURL=http://127.0.0.1:8029\n",
            encoding="utf-8",
        )
        cfg = voice.voice_settings(self.root)
        self.assertEqual(cfg["stt_url"], "http://127.0.0.1:9991/inference")
        self.assertEqual(cfg["clone_url"], "http://127.0.0.1:8029")

    def test_loudness_classification_and_calibration_persistence(self) -> None:
        cal = self.root / "cal.json"
        tracker = voice.LoudnessTracker(cal, initial_baseline_db=-24.0)
        self.assertEqual(tracker.classify(-36.0)[0], "whisper")
        self.assertEqual(tracker.classify(-24.0)[0], "normal")
        self.assertEqual(tracker.classify(-17.0)[0], "raised")
        self.assertEqual(tracker.classify(-10.0)[0], "shout")
        self.assertTrue(cal.is_file())

    def test_echo_filter_drops_recent_npc_lines_and_expires(self) -> None:
        ef = voice.EchoFilter(window_seconds=10.0)
        ef.remember("Halt! Stop right there, criminal scum.", now=100.0)
        self.assertTrue(ef.is_echo("Stop right there criminal scum", now=104.0))
        self.assertFalse(ef.is_echo("Where is the tavern?", now=104.0))
        self.assertFalse(ef.is_echo("Stop right there criminal scum", now=112.0))

    def test_stt_and_open_mic_vad_bypass_http_proxy(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.dumps({"text": "  Hail,\n friend! "}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

        svc = self.make_service(stt_url=f"http://127.0.0.1:{http.server_port}/inference")
        svc._listening = True
        svc._noise_floor_db = -55.0

        # Feed 10 loud frames then 22 quiet frames to trigger VAD speech-start + utterance end.
        loud_frame = [0.15] * 480
        quiet_frame = [0.0005] * 480
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9"}):
            for _ in range(10):
                svc.feed_audio_frame(loud_frame)
            for _ in range(22):
                svc.feed_audio_frame(quiet_frame)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and "heard\t" not in svc._pipe.getvalue():
                time.sleep(0.05)

        lines = svc._pipe.getvalue().splitlines()
        self.assertIn("speech-start", lines)
        self.assertIn("speech-end", lines)
        heard_lines = [l for l in lines if l.startswith("heard\t")]
        self.assertEqual(len(heard_lines), 1)
        self.assertTrue(heard_lines[0].endswith("\tHail, friend!"))

    def test_say_command_produces_mp3_and_valid_lip_via_clone_server(self) -> None:
        wav_payload = make_sine_wav(0.6)
        seen_bodies: list[dict[str, object]] = []

        class CloneHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                seen_bodies.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav_payload)))
                self.end_headers()
                self.wfile.write(wav_payload)

            def log_message(self, *_args):
                return

        http = ThreadingHTTPServer(("127.0.0.1", 0), CloneHandler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

        svc = self.make_service(clone_url=f"http://127.0.0.1:{http.server_port}")
        out_base = self.root / "voice_out" / "OAIQuest_OAIReply_01000820_1"
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9"}):
            svc.run(stdout, io.StringIO(f"say\tob_imperial_m\t{out_base}\tStand aside, citizen.\n"))

        reply = json.loads(stdout.getvalue().strip())
        self.assertTrue(reply["ok"], reply)
        self.assertGreater(reply["seconds"], 0.4)
        self.assertTrue(Path(reply["mp3"]).is_file())
        self.assertTrue(Path(reply["lip"]).is_file())
        self.assertEqual(seen_bodies[0]["speaker_wav"], "ob_imperial_m")

        ver, start_off, frames = decode_lip(Path(reply["lip"]).read_bytes())
        self.assertEqual(ver, 1)
        self.assertEqual(start_off, 0)
        self.assertGreaterEqual(len(frames), 15)
        # Newly spoken text is also registered in the 10-second self-echo filter.
        self.assertTrue(svc.echo_filter.is_echo("Stand aside citizen"))

    def test_failed_say_reports_plain_error_and_notice(self) -> None:
        svc = self.make_service(clone_url=f"http://127.0.0.1:{free_port()}")
        stdout = io.StringIO()
        with self.assertLogs(level="WARNING"):
            svc.run(stdout, io.StringIO(f"say\tob_imperial_m\t{self.root / 'fail'}\tHello.\n"))
        reply = json.loads(stdout.getvalue().strip())
        self.assertFalse(reply["ok"])
        self.assertTrue(any(line.startswith("notice\t") for line in svc._pipe.getvalue().splitlines()))


def serve(handler_cls: type) -> ThreadingHTTPServer:
    http = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    return http


class VoiceServerStartupTests(unittest.TestCase):
    """Live failures from 2026-11-30: XTTS answered 503 while loading, Whisper answered 500 once."""

    setUp = VoiceServiceV2Tests.setUp
    make_service = VoiceServiceV2Tests.make_service

    def _clone_server(self, *, posts_503: int, status: str) -> tuple[ThreadingHTTPServer, list[int]]:
        calls: list[int] = []
        wav = make_sine_wav()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"status": status}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                calls.append(1)
                code, body = (503, b'{"error": "voice model is still loading"}') if len(calls) <= posts_503 else (200, wav)
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        http = serve(Handler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        return http, calls

    def test_voice_waits_for_a_loading_clone_server_then_speaks(self) -> None:
        http, calls = self._clone_server(posts_503=1, status="ok")
        svc = self.make_service(clone_url=f"http://127.0.0.1:{http.server_port}")
        wav = svc.request_clone_wav("ob_imperial_m", "Greetings, citizen.")
        self.assertTrue(wav.startswith(b"RIFF"))
        self.assertEqual(len(calls), 2)

    def test_voice_still_loading_is_text_right_away(self) -> None:
        http, calls = self._clone_server(posts_503=99, status="loading")
        svc = self.make_service(clone_url=f"http://127.0.0.1:{http.server_port}")
        started = time.monotonic()
        with self.assertRaises(voice.VoicesStillLoading) as caught:
            svc.request_clone_wav("ob_imperial_m", "Greetings, citizen.")
        self.assertIn("still loading", str(caught.exception))
        self.assertEqual(calls, [])  # never queued behind the loading model
        self.assertLess(time.monotonic() - started, 5.0)

    def test_first_line_waits_for_the_managed_warmup_then_voices(self) -> None:
        http, calls = self._clone_server(posts_503=0, status="ok")
        svc = self.make_service(clone_url=f"http://127.0.0.1:{http.server_port}")
        svc._warming = True  # what run() sets at game launch
        threading.Timer(0.05, svc._clone_warm.set).start()
        self.assertTrue(svc.request_clone_wav("ob_imperial_m", "Greetings.").startswith(b"RIFF"))
        self.assertTrue(svc._clone_warm.is_set())
        self.assertEqual(len(calls), 1)  # the first real line; the server warms itself before reporting ready

    def test_whisper_500_is_retried_once(self) -> None:
        calls: list[int] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                calls.append(1)
                code, body = (500, b"{}") if len(calls) == 1 else (200, json.dumps({"text": " Hail, friend."}).encode())
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        http = serve(Handler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        svc = self.make_service(stt_url=f"http://127.0.0.1:{http.server_port}/inference")
        self.assertEqual(svc.transcribe_wav(make_sine_wav()), "Hail, friend.")
        self.assertEqual(len(calls), 2)

    def test_loudness_tracker_heals_corrupt_calibration_and_recovers(self) -> None:
        cal = self.root / "voice_calibration.json"
        cal.write_text('{"baseline_db": -47.06}', encoding="utf-8")
        tracker = voice.LoudnessTracker(cal, initial_baseline_db=-24.0)
        self.assertEqual(tracker.baseline_db, -24.0)
        self.assertEqual(json.loads(cal.read_text(encoding="utf-8"))["baseline_db"], -24.0)

        # Clamps within [-34.0, -12.0] and nudges baseline toward normal speech even if temporarily loud.
        label, _ = tracker.classify(-10.0)
        self.assertEqual(label, "shout")
        self.assertGreater(tracker.baseline_db, -24.0)
        tracker.baseline_db = -33.8
        tracker.classify(-45.0)
        self.assertGreaterEqual(tracker.baseline_db, voice.LoudnessTracker.MIN_BASELINE_DB)

    def test_speech_rms_db_ignores_trailing_silence_frames(self) -> None:
        speech = [0.06] * 480   # ~ -24.4 dBFS sine/square-like steady energy -> -24.44 dBFS
        silence = [0.0] * 480
        chunks = [speech] * 10 + [silence] * 25
        measured = voice.speech_rms_db(chunks)
        self.assertGreater(measured, -25.5)

    def test_empty_and_echo_transcripts_do_not_drift_loudness_baseline(self) -> None:
        class EmptyHandler(BaseHTTPRequestHandler):
            responses = ["", "Stop right there criminal scum"]

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                txt = EmptyHandler.responses.pop(0)
                body = json.dumps({"text": txt}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                return

        http = serve(EmptyHandler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)

        svc = self.make_service(stt_url=f"http://127.0.0.1:{http.server_port}/inference")
        svc.echo_filter.remember("Halt! Stop right there, criminal scum.")
        quiet_chunks = [[0.001] * 480] * 10
        svc.process_utterance(quiet_chunks)
        svc.process_utterance(quiet_chunks)
        self.assertEqual(svc.loudness.baseline_db, -24.0)


if __name__ == "__main__":
    unittest.main()
