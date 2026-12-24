"""Plain-language, ANSI-colored live console feed for OblivionAIChat.

Shows what is happening in Cyrodiil at a glance (startup services, plugin
connection, player speech, NPC replies, actions, hotkeys, and any warnings or
errors) while full technical logs stay in ``bridge.log``.
"""
from __future__ import annotations
import logging as _logging

import os
import sys
import threading
import time
from typing import TextIO

STYLES: dict[str, str] = {
    "info": "",
    "player": "\033[96m",   # bright cyan — what the player says
    "npc": "\033[93m",      # bright yellow — what NPCs say
    "action": "\033[92m",   # bright green — actions, quests, offers
    "quiet": "\033[90m",    # grey — lifecycle & background work
    "warn": "\033[33m",     # amber
    "error": "\033[91m",    # red
    "bold": "\033[1m",
}
RESET = "\033[0m"

_stream: TextIO | None = None
_lock = threading.Lock()


def init_windows_terminal(title: str = "Sentient Cyrodiil 2.0") -> None:
    """Disable Windows QuickEdit (prevents click-freeze) and enable ANSI colors."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        try:
            kernel32.SetConsoleTitleW(title)
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[console.py:41] failed: kernel32.SetConsoleTitleW(title): %r", _err)
            pass
        # Clear ENABLE_QUICK_EDIT_MODE (0x0040) and set ENABLE_EXTENDED_FLAGS (0x0080).
        h_stdin = kernel32.GetStdHandle(-10)
        mode = ctypes.c_ulong()
        if h_stdin and kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
            new_mode = (mode.value & ~0x0040) | 0x0080
            kernel32.SetConsoleMode(h_stdin, new_mode)
        # Enable ENABLE_VIRTUAL_TERMINAL_PROCESSING (0x0004) for ANSI colors.
        h_stdout = kernel32.GetStdHandle(-11)
        out_mode = ctypes.c_ulong()
        if h_stdout and kernel32.GetConsoleMode(h_stdout, ctypes.byref(out_mode)):
            kernel32.SetConsoleMode(h_stdout, out_mode.value | 0x0004)
    except Exception as _err:
        _logging.getLogger("oblivion_bridge").warning("[console.py:54] failed: import ctypes: %r", _err)
        pass


def attach(stream: TextIO | None) -> None:
    """Attach the output stream (usually original stdout) for the live console feed."""
    global _stream
    with _lock:
        _stream = stream


def banner(title: str, subtitle: str) -> None:
    """Print the startup header once when the visible bridge console starts."""
    with _lock:
        out = _stream
        if out is None:
            return
        try:
            out.write(f"{STYLES['bold']}{title}{RESET}\n")
            out.write(f"{STYLES['quiet']}{subtitle}{RESET}\n\n")
            out.flush()
        except (OSError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[console.py:75] failed: out.write(f'{STYLES['bold']}{title}{RESET}/n'): %r", _err)
            pass


def feed(text: str, style: str = "info") -> None:
    """Write one timestamped, colored plain-language line to the live console window."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        return
    line = f"{time.strftime('%H:%M:%S')}  {clean}"
    with _lock:
        out = _stream
        if out is None:
            return
        color = STYLES.get(style, "")
        try:
            out.write(f"{color}{line}{RESET}\n" if color else f"{line}\n")
            out.flush()
        except (OSError, ValueError) as _err:
            _logging.getLogger("oblivion_bridge").warning("[console.py:93] failed: out.write(f'{color}{line}{RESET}/n' if color else f'{line}/n'): %r", _err)
            pass
