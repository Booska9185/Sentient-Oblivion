"""Start the local Oblivion AI bridge (NDJSON :17813 + Web Control Panel :17814).

Opens a clean, color-coded live console window (with QuickEdit disabled so
clicking never pauses it), auto-starts or reuses the local Vulkan LLM (:1234),
Whisper GPU STT (:8080), and unified Voice Clone (:8021) services, and
automatically opens the Web Control Panel in the user's browser.
"""
from __future__ import annotations

import argparse
import atexit
import configparser
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

from oblivion_bridge import console
from oblivion_bridge.config import BridgeConfig
from oblivion_bridge.http_local import is_loopback_url, urlopen_local
from oblivion_bridge.server import BridgeServer

CREATE_NO_WINDOW = 0x08000000
_MANAGED_PROCS: list[subprocess.Popen[bytes]] = []
_LOCAL_MODEL_PROCS: list[subprocess.Popen[bytes]] = []
_LOCAL_MODEL_STOP = threading.Event()


def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _local_model_ready(config: BridgeConfig) -> bool:
    """Check the actual OpenAI-compatible model endpoint, not just its TCP port."""
    try:
        models_url = f"{config.openai_base_url.rstrip('/')}/models"
        with urlopen_local(models_url, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        ids = {str(item.get("id", "")) for item in data.get("data", []) if isinstance(item, dict)}
        return config.model in ids or bool(ids)
    except (OSError, ValueError):
        return False


def _read_ini(root: Path) -> configparser.ConfigParser:
    ini = configparser.ConfigParser(interpolation=None)
    for cand in BridgeConfig.ini_candidates(root):
        if cand.is_file():
            ini.read(cand, encoding="utf-8")
            break
    return ini


def _clear_stale_bridge(host: str, port: int) -> None:
    """If an older OblivionAIChat bridge is still holding the bridge port, stop it cleanly."""
    if os.name != "nt":
        return
    my_pid = os.getpid()
    suffix = f":{int(port)}"
    for _attempt in range(5):
        if not _port_open(host, port):
            return
        # Confirm via health probe that the listener really is an OblivionAIChat bridge before stopping it.
        is_oai_bridge = False
        try:
            with socket.create_connection((host, int(port)), timeout=1.5) as probe:
                probe.settimeout(1.5)
                probe.sendall(b'{"health":"OblivionAIChat"}\n')
                reply = json.loads(probe.recv(4096).decode("utf-8", errors="replace").splitlines()[0])
                is_oai_bridge = isinstance(reply, dict) and reply.get("service") == "OblivionAIChat"
        except (OSError, ValueError, IndexError):
            is_oai_bridge = False
        if not is_oai_bridge:
            console.feed(f"Port {host}:{port} is already in use by another program.", "error")
            return

        pids: set[int] = set()
        try:
            res = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 4 and parts[0].upper().startswith("TCP") and parts[1].endswith(suffix):
                    if parts[-1].isdigit():
                        pid = int(parts[-1])
                        if pid != my_pid and pid > 0:
                            pids.add(pid)
        except (OSError, subprocess.SubprocessError):
            pass

        if not pids:
            return
        for pid in sorted(pids):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
        pid_list = ", ".join(str(p) for p in sorted(pids))
        logging.info("Stopped stale OblivionAIChat bridge PID(s): %s", pid_list)
        console.feed(f"Replaced stale OblivionAIChat bridge (PID {pid_list}).", "warn")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _port_open(host, port):
            time.sleep(0.15)


def _stop_managed_procs() -> None:
    _LOCAL_MODEL_STOP.set()
    for proc in list(_MANAGED_PROCS):
        if proc.poll() is not None:
            continue
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                check=False,
            )
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
    _MANAGED_PROCS.clear()
    _LOCAL_MODEL_PROCS.clear()


def _ensure_local_model(
    config: BridgeConfig,
    ini: configparser.ConfigParser,
) -> bool:
    if config.backend != "local" or not is_loopback_url(config.openai_base_url):
        console.feed(f"Model backend: {config.backend} ({config.gemini_model if config.backend == 'gemini' else config.model})", "quiet")
        return True
    endpoint = urlsplit(config.openai_base_url.rstrip("/"))
    port = endpoint.port or 1234
    if _local_model_ready(config):
        logging.info("Reusing running local model server at %s", config.openai_base_url)
        console.feed(f"Local LLM ready: {config.model} (reusing 127.0.0.1:{port})", "quiet")
        return True
    if not ini.getboolean("LocalModel", "AutoStart", fallback=False):
        console.feed(f"Local LLM not answering at 127.0.0.1:{port} (AutoStart disabled).", "warn")
        return False
    # A previous launch may still be loading a large model before it binds the
    # port.  Never start a second copy while that owned process is alive.
    _LOCAL_MODEL_PROCS[:] = [proc for proc in _LOCAL_MODEL_PROCS if proc.poll() is None]
    proc = _LOCAL_MODEL_PROCS[-1] if _LOCAL_MODEL_PROCS else None
    if proc is not None:
        console.feed("Local LLM is still starting; the game bridge remains online.", "quiet")
        deadline = time.monotonic() + 90.0
    elif _port_open("127.0.0.1", port):
        # The port may belong to LM Studio or another model host that is still
        # warming up.  Wait briefly for its API, but do not race it with a
        # second llama-server process.
        logging.warning("Local model port %d is occupied but its API is not ready; waiting without launching a duplicate.", port)
        console.feed(f"Local LLM port {port} is occupied but not ready; the game bridge remains online.", "warn")
        deadline = time.monotonic() + 10.0
    else:
        exe = Path(ini.get("LocalModel", "Executable", fallback="").strip())
        model_gguf = Path(ini.get("LocalModel", "Model", fallback="").strip())
        device = ini.get("LocalModel", "Device", fallback="Vulkan0").strip() or "Vulkan0"
        if not exe.is_file() or not model_gguf.is_file():
            logging.warning("LocalModel AutoStart skipped: missing executable or GGUF model.")
            console.feed("Local LLM auto-start skipped: executable or GGUF model path missing.", "warn")
            return False
        log_file = (config.log_path.parent if config.log_path else config.root) / "local-model.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        args = [
            str(exe), "-m", str(model_gguf), "-dev", device, "-ngl", "all",
            "-c", "32768", "-fa", "on", "-np", "1", "--cache-ram", "2048",
            "-rea", "off", "--alias", config.model, "--host", "127.0.0.1", "--port", str(port),
        ]
        console.feed(f"Starting local Vulkan LLM ({config.model}) on 127.0.0.1:{port}...", "quiet")
        try:
            with log_file.open("a", encoding="utf-8") as sink:
                proc = subprocess.Popen(
                    args, cwd=str(exe.parent), stdin=subprocess.DEVNULL,
                    stdout=sink, stderr=subprocess.STDOUT, creationflags=CREATE_NO_WINDOW,
                )
        except OSError as err:
            logging.exception("Local model server could not be started.")
            console.feed(f"Local LLM could not start ({err}); the game bridge remains online and will retry.", "warn")
            return False
        _MANAGED_PROCS.append(proc)
        _LOCAL_MODEL_PROCS.append(proc)
        logging.info("Started local llama-server for %s on port %d", config.model, port)
        console.feed("Local LLM is loading in the background; the game bridge remains online.", "quiet")
        deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        if _LOCAL_MODEL_STOP.is_set():
            return False
        if _local_model_ready(config):
            logging.info("Local model ready: %s", config.model)
            console.feed(f"Local LLM ready: {config.model} (127.0.0.1:{port})", "quiet")
            return True
        if proc is not None and proc.poll() is not None:
            _LOCAL_MODEL_PROCS[:] = [owned for owned in _LOCAL_MODEL_PROCS if owned is not proc]
            logging.error("Local model server exited during startup (exit=%s); see local-model.log.", proc.returncode)
            console.feed("Local LLM startup failed; bridge stays online and will retry. See local-model.log.", "warn")
            return False
        if _LOCAL_MODEL_STOP.wait(0.5):
            return False
    if not _LOCAL_MODEL_STOP.is_set():
        logging.warning("Local model server did not become ready before the startup check expired.")
        console.feed("Local LLM is still unavailable; the game bridge remains online and will retry.", "warn")
    return False


def _watch_local_model(config: BridgeConfig, ini: configparser.ConfigParser) -> None:
    """Start and recover a local model without blocking the game bridge."""
    if config.backend != "local" or not is_loopback_url(config.openai_base_url):
        return
    if not ini.getboolean("LocalModel", "AutoStart", fallback=False):
        return
    retry_delay = 5.0
    while not _LOCAL_MODEL_STOP.is_set():
        if _local_model_ready(config):
            retry_delay = 5.0
            if _LOCAL_MODEL_STOP.wait(5.0):
                return
            continue
        logging.warning("Local model server is unavailable; attempting background startup or recovery.")
        if _ensure_local_model(config, ini):
            retry_delay = 5.0
        elif _LOCAL_MODEL_STOP.wait(retry_delay):
            return
        else:
            retry_delay = min(60.0, retry_delay * 2.0)


def _ensure_voice_servers(config: BridgeConfig, ini: configparser.ConfigParser) -> None:
    """Reuse or auto-start Whisper GPU STT (:8080) and Unified Voice Clone (:8021) in background."""
    if not config.voice_enabled or os.name != "nt":
        return

    # 1. Whisper GPU STT server (127.0.0.1:8080)
    stt_parts = urlsplit(config.stt_url)
    stt_port = stt_parts.port or 8080
    if _port_open("127.0.0.1", stt_port):
        console.feed(f"Whisper GPU STT ready (reusing 127.0.0.1:{stt_port})", "quiet")
    else:
        stt_server = Path(ini.get("Voice", "STTServer", fallback="").strip())
        if not stt_server.is_file():
            stt_server = next((base / "tools/whisper-gpu/start-whisper-gpu.bat" for base in (config.root, config.root.parent)
                               if (base / "tools/whisper-gpu/start-whisper-gpu.bat").is_file()), stt_server)
        if stt_server.is_file():
            try:
                cmd = ["cmd.exe", "/d", "/c", str(stt_server)] if stt_server.suffix.lower() in {".bat", ".cmd"} else [str(stt_server)]
                proc = subprocess.Popen(
                    cmd, cwd=str(stt_server.parent), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
                )
                _MANAGED_PROCS.append(proc)
                logging.info("Auto-started Whisper GPU STT server (%s)", stt_server)
                console.feed(f"Starting Whisper GPU STT on 127.0.0.1:{stt_port}...", "quiet")
            except OSError as err:
                logging.warning("Whisper STT auto-start failed: %s", err)
                console.feed(f"Whisper STT auto-start failed: {err}", "warn")

    # 2. Unified Voice Clone server (127.0.0.1:8021)
    clone_parts = urlsplit(config.clone_server_url)
    clone_port = clone_parts.port or 8021
    if _port_open("127.0.0.1", clone_port):
        console.feed(f"Voice clone server ready (reusing 127.0.0.1:{clone_port})", "quiet")
    else:
        clone_script = Path(ini.get("Voice", "CloneServerScript", fallback="").strip())
        tts_py = Path(ini.get("Voice", "TTSExecutable", fallback="").strip())
        if not (clone_script.is_file() and tts_py.is_file()):
            for base in (config.root, config.root.parent):
                folder = base / "tools/voice-clone"
                candidate = folder / "venv/Scripts/python.exe"
                if candidate.is_file() and (folder / "clone_server.py").is_file():
                    clone_script, tts_py = folder / "clone_server.py", candidate
                    break
        if clone_script.is_file() and tts_py.is_file():
            try:
                proc = subprocess.Popen(
                    [str(tts_py), "-B", str(clone_script)],
                    cwd=str(clone_script.parent), stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
                )
                _MANAGED_PROCS.append(proc)
                logging.info("Auto-started unified voice clone server (%s)", clone_script)
                console.feed(f"Starting voice clone server on 127.0.0.1:{clone_port}...", "quiet")
            except OSError as err:
                logging.warning("Voice clone auto-start failed: %s", err)
                console.feed(f"Voice clone auto-start failed: {err}", "warn")


def _configure_logging(config: BridgeConfig) -> None:
    handlers: list[logging.Handler] = []
    if config.log_path:
        try:
            config.log_path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(config.log_path, encoding="utf-8"))
        except OSError:
            pass
    if not handlers:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.DEBUG if config.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Oblivion AI Chat Bridge Server")
    parser.add_argument("--game-root", type=Path, help="Oblivion installation root from the OBSE plugin")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the Web Control Panel in browser")
    args = parser.parse_args()

    game_root = (args.game_root or Path(__file__).resolve().parent.parent).resolve()
    os.environ["SENTIENT_GAME_ROOT"] = str(game_root)
    os.environ["OBLIVION_ROOT"] = str(game_root)
    os.environ["SENTIENT_GAME"] = "oblivion"
    config = BridgeConfig.from_root(game_root)
    _configure_logging(config)
    console.init_windows_terminal("Sentient Cyrodiil 2.0")
    console.attach(sys.stdout)
    log_hint = str(config.log_path) if config.log_path else "bridge.log"
    console.banner(
        "Sentient Cyrodiil 2.0",
        f"Live in-game activity appears here. Full details: {log_hint}",
    )

    atexit.register(_stop_managed_procs)
    _clear_stale_bridge(config.host, config.port)
    ini = _read_ini(config.root)
    if os.name == "nt":
        if config.backend == "local" and is_loopback_url(config.openai_base_url) and ini.getboolean("LocalModel", "AutoStart", fallback=False):
            console.feed("Checking the local model in the background; opening the game bridge now.", "quiet")
            threading.Thread(
                target=_watch_local_model,
                args=(config, ini),
                name="local-model-watchdog",
                daemon=True,
            ).start()
        else:
            _ensure_local_model(config, ini)
        threading.Thread(target=_ensure_voice_servers, args=(config, ini), name="voice-warmup", daemon=True).start()

    server = BridgeServer(config)

    def _handle_signal(_sig: int, _frame: object) -> None:
        console.feed("Shutting down Sentient Cyrodiil...", "quiet")
        server.stop()
        _stop_managed_procs()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    hk = config.hotkeys
    panel_url = f"http://{config.host}:{config.web_panel_port}" if config.web_panel_enabled else ""
    console.feed(f"Bridge listening on {config.host}:{config.port} (waiting for Oblivion...)", "quiet")
    if panel_url:
        console.feed(f"Control panel: {panel_url}", "info")
    console.feed(
        f"Hotkeys: [{hk.talk}] Talk   [{hk.mic}] Mic Toggle   [{hk.listen}] Listen   [{hk.describe}] Speak to NPCs   [{hk.accept}/{hk.decline}] Accept/Decline",
        "quiet",
    )

    if panel_url and config.auto_open_browser and not args.no_browser:
        def _open_panel() -> None:
            time.sleep(0.4)
            try:
                webbrowser.open(panel_url, new=2)
            except Exception as err:
                logging.warning("Could not open browser for Web Control Panel: %s", err)

        threading.Thread(target=_open_panel, name="open-browser", daemon=True).start()

    try:
        server.serve_forever()
    finally:
        _stop_managed_procs()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
