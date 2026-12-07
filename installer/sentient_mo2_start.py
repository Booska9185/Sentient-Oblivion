"""Manage the Sentient services for one MO2 game session."""

from __future__ import annotations

import argparse
from contextlib import suppress
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from urllib.parse import urlsplit

import sentient_oneclick as setup


def log(message: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def process_running(pid: int) -> bool:
    if pid <= 0:
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0x102
    finally:
        kernel.CloseHandle(handle)


def daemon_panel(root: Path, pid: int | None = None) -> str:
    try:
        state = json.loads((root / "daemon_ready.json").read_text(encoding="utf-8"))
        marker_pid = int(state["pid"])
        panel = str(state.get("web_panel_url") or "")
        if pid is not None and marker_pid != pid:
            return ""
        if urlsplit(panel).hostname in {"127.0.0.1", "localhost", "::1"} and process_running(marker_pid):
            return panel
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ""


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def start_model(root: Path, ini: Path | None) -> bool:
    try:
        setup.ensure_ai_running(root, log, oblivion_ini=ini)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        log(f"LM Studio startup failed: {exc}")
        return False
    return True


def stop_daemon(daemon: subprocess.Popen) -> None:
    if daemon.poll() is not None:
        return
    request = b'{"command":"shutdown"}'
    try:
        with socket.create_connection(("127.0.0.1", 50007), timeout=0.5) as conn:
            conn.sendall(f"{len(request)}\n".encode("ascii") + request)
        daemon.wait(timeout=8)
    except (OSError, subprocess.TimeoutExpired):
        daemon.terminate()
        with suppress(subprocess.TimeoutExpired):
            daemon.wait(timeout=3)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("game")
    parser.add_argument("stop_file", type=Path)
    parser.add_argument("mo2_pid", type=int)
    parser.add_argument("--oblivion-ini", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    daemon = None
    panel = ""

    def playing() -> bool:
        return not args.stop_file.exists() and process_running(args.mo2_pid)

    try:
        if not playing():
            return
        log(f"MO2 is starting Sentient for {args.game}.")
        if args.game != "oblivion":
            if daemon_panel(root):
                log("Sentient is already running for this game.")
                return
            if port_open(50007):
                log("Port 50007 is in use. Close the other Sentient game session and start this one again.")
                return
            env = dict(os.environ, SENTIENT_GAME_ID=args.game, SENTIENT_MANAGE_LM_STUDIO="1")
            daemon = subprocess.Popen([sys.executable, "-E", "-s", "-B", str(root / "main.py")], cwd=root,
                                      env=env, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        # xOBSE owns its bridge, panel and voice capture inside MO2's virtual filesystem.
        ini = args.oblivion_ini or (root / "Data/OBSE/Plugins/OblivionAIChat.ini" if args.game == "oblivion" else None)
        model = threading.Thread(target=start_model, args=(root, ini), daemon=True)
        model.start()

        started = time.monotonic()
        while playing():
            if daemon is not None:
                if daemon.poll() is not None:
                    log(f"The Sentient daemon exited with code {daemon.returncode}. See daemon_debug.log.")
                    return
                if not panel:
                    panel = daemon_panel(root, daemon.pid)
                    if panel:
                        webbrowser.open(panel)
                        log(f"Opened the control panel at {panel}.")
                    elif time.monotonic() - started > 75:
                        log("The daemon did not report readiness. See daemon_debug.log.")
                        return
            elif not model.is_alive():
                return
            time.sleep(0.5)
    finally:
        if daemon is not None:
            if daemon_panel(root, daemon.pid):
                stop_daemon(daemon)
            elif daemon.poll() is None:
                daemon.terminate()
        args.stop_file.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--prepare-model"]:
        raise SystemExit(0 if start_model(Path(__file__).resolve().parent, None) else 1)
    main()
