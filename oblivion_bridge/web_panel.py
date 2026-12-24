"""Local stdlib-only Web Control Panel for OblivionAIChat (127.0.0.1:17814).

Provides 6 Morrowind-parity management tabs:
1. Status — Live world/whereabouts, Player telemetry, Nearby AI Actors, Model/Voice badges, Dialogue Feed
2. Saves & Timelines — Multi-world playthroughs, save-branched timelines, co-save checkpoints
3. NPCs, Memories & Bios — Met/Nearby/Generated-name NPCs merged seamlessly with all 2,482 canon NPCs
4. World & Quests — DM Game Director, World Knowledge override, Organic Quests, Quest Rumors, Chronicle & Legend
5. Settings & Hotkeys — INI settings with instant live hot-reload
6. Diagnostics — Log tails (`bridge.log`, `OblivionAIChat.log`, `voice-service.log`), error summary & DB stats
"""
from __future__ import annotations
import logging as _logging

import configparser
import json
import math
import socket
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; the "Ask the DM" page at /dm) ---
try:
    from . import npc_dm_web as _npc_dm_web
except Exception:  # without the engine the panel is exactly as before
    _npc_dm_web = None
# --- end npc-engine ---
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .capabilities import module_snapshot
from .cyrodiil_tracking import DEEP, SOME, expertise_levels, expertise_note
from .dm_director import role_agenda
from .game_assets import GameAssets
from .lore import DEFAULT_WORLD_KNOWLEDGE, get_faction_directory
from .models import Actor, voice_profile_for
from .scene import SceneEngine


def _probe_port(url: str, default_port: int) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or default_port
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def _read_tail(path: Path, max_chars: int = 4500) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-max_chars:]
    except OSError as _err:
        _logging.getLogger("oblivion_bridge").warning("[web_panel.py:57] failed: return path.read_text(encoding='utf-8', errors='replace')[-max_chars:]: %r", _err)
        return ""


_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Sentient Cyrodiil 2.0 — Control Panel</title>
<style>
  :root {
    --bg: #12100d; --panel: #1b1712; --card: #241f18; --border: #3d3325;
    --gold: #d4af5a; --gold-dim: #9a7c38; --text: #ede5d4; --muted: #a69982;
    --ok: #6cc070; --warn: #e0a54b; --err: #d96b6b; --info: #7ab0e0;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: "Segoe UI", system-ui, sans-serif; background: var(--bg); color: var(--text); }
  header { display: flex; align-items: center; justify-content: space-between; padding: 14px 20px; background: var(--panel); border-bottom: 1px solid var(--border); gap: 10px; flex-wrap: wrap; }
  header h1 { margin: 0; font-size: 18px; color: var(--gold); letter-spacing: .5px; }
  .pill { display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px; border: 1px solid var(--border); background: var(--card); color: var(--muted); }
  .pill.ok { color: var(--ok); border-color: #2f5a33; }
  .pill.warn { color: var(--warn); border-color: #6b4f21; }
  .pill.err { color: var(--err); border-color: #7d3636; }
  .pill.info { color: var(--info); border-color: #345270; }
  nav { display: flex; gap: 6px; padding: 10px 20px; background: var(--panel); border-bottom: 1px solid var(--border); flex-wrap: wrap; }
  nav button { background: transparent; border: 1px solid transparent; color: var(--muted); padding: 7px 14px; border-radius: 6px; cursor: pointer; font-size: 13px; }
  nav button.active, nav button:hover { background: var(--card); border-color: var(--gold-dim); color: var(--gold); }
  main { max-width: 1240px; margin: 18px auto; padding: 0 20px 44px; }
  .tab { display: none; }
  .tab.active { display: block; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px; margin-bottom: 16px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px 16px; margin-bottom: 14px; }
  .card h2, .card h3 { margin: 0 0 10px; font-size: 15px; color: var(--gold); }
  label { display: block; font-size: 12px; color: var(--muted); margin: 8px 0 4px; }
  input, textarea, select { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 5px; padding: 7px 9px; font-family: inherit; font-size: 13px; }
  textarea { min-height: 100px; resize: vertical; }
  button.btn { background: #302618; border: 1px solid var(--gold-dim); color: var(--gold); padding: 6px 12px; border-radius: 5px; cursor: pointer; font-size: 12px; }
  button.btn:hover { background: #3f311d; }
  button.btn.active { background: #4d3b21; border-color: var(--gold); }
  button.btn.danger { border-color: #7d3636; color: var(--err); }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .split { display: grid; grid-template-columns: 360px 1fr; gap: 14px; }
  @media (max-width: 860px) { .split { grid-template-columns: 1fr; } }
  .list { max-height: 540px; overflow-y: auto; border: 1px solid var(--border); border-radius: 6px; background: var(--bg); }
  .list-item { padding: 9px 11px; border-bottom: 1px solid #241f18; cursor: pointer; font-size: 13px; }
  .list-item:hover, .list-item.active { background: #2a2319; color: var(--gold); }
  .muted { color: var(--muted); font-size: 12px; }
  .stat-line { margin: 4px 0; font-size: 13px; }
  .bar-wrap { height: 6px; background: #14110e; border-radius: 99px; overflow: hidden; margin-top: 3px; }
  .bar-fill { height: 100%; background: var(--ok); }
  .bar-fill.mp { background: #5a8fd4; }
  .bar-fill.fp { background: #c79a44; }
  pre, .feed-box { background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 10px; overflow: auto; font-size: 12px; max-height: 310px; }
  .feed-row { padding: 5px 0; border-bottom: 1px solid #221d16; font-size: 13px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--gold); font-weight: 600; }

  /* Oblivion archive skin: black iron, Imperial gold, and Oblivion-crimson accents. */
  :root { --bg: #090a0e; --panel: #11151c; --card: #171d26; --border: #35404e;
    --gold: #e0b85b; --gold-dim: #8f6d2c; --text: #e8edf2; --muted: #9aa7b5;
    --ok: #73c98b; --warn: #e5a94c; --err: #e26c68; --info: #79b6e6; --crimson: #842f3b; --blue: #2b6592; }
  body { min-height: 100vh; font-family: "Palatino Linotype", "Book Antiqua", Georgia, serif;
    background: radial-gradient(ellipse at 58% -14%, rgba(121,35,48,.4), transparent 48%),
      radial-gradient(ellipse at 8% 40%, rgba(36,85,125,.18), transparent 42%),
      repeating-linear-gradient(135deg, rgba(255,255,255,.012) 0 2px, transparent 2px 7px), var(--bg); }
  body::before { content: ""; position: fixed; inset: 0; pointer-events: none; opacity: .24;
    background: radial-gradient(circle at 50% 30%, transparent 0 38%, rgba(0,0,0,.7) 100%); z-index: -1; }
  header { padding: 18px 28px; background: linear-gradient(110deg, rgba(24,29,38,.98), rgba(47,20,28,.92));
    border-bottom: 2px solid #050609; box-shadow: 0 4px 18px rgba(0,0,0,.6); }
  header h1 { font-size: 25px; letter-spacing: 2px; color: #f0d88e; text-shadow: 0 2px 0 #000, 0 0 18px rgba(224,184,91,.22); }
  .brand-lockup { display: flex; align-items: center; gap: 14px; }
  .brand-sigil { width: 45px; height: 45px; display: grid; place-items: center; color: #f0d88e; font-size: 31px;
    border: 1px solid var(--gold-dim); background: radial-gradient(circle, #5e2732, #151820 70%); box-shadow: 0 0 0 2px #090b10, 0 0 18px rgba(132,47,59,.55); }
  .brand-version { display: inline-block; padding: 3px 8px; margin-left: 6px; color: #17110a; background: linear-gradient(#f7dc95, #b37e2b); font-size: 11px; letter-spacing: 1px; vertical-align: 4px; }
  .brand-subtitle { margin-top: 4px; color: var(--muted); font-size: 12px; letter-spacing: 2px; text-transform: uppercase; }
  .panel-layout { display: grid; grid-template-columns: 232px minmax(0, 1fr); min-height: calc(100vh - 93px); }
  .side-nav { display: flex; flex-direction: column; gap: 5px; padding: 18px 11px; background: linear-gradient(#10151d, #0b0e14); border-right: 2px solid #050609; box-shadow: 4px 0 16px rgba(0,0,0,.32); }
  .nav-caption { margin: 2px 7px 10px; color: var(--gold); font-size: 11px; letter-spacing: 2px; }
  .side-nav button { display: flex; align-items: center; gap: 11px; width: 100%; margin: 0; padding: 9px 10px; background: transparent; border: 1px solid transparent; border-radius: 2px; color: var(--text); font-family: inherit; text-align: left; cursor: pointer; font-size: 14px; }
  .side-nav button:hover { background: rgba(132,47,59,.18); border-color: #55313a; }
  .side-nav button.active { color: #f4dc9a; background: linear-gradient(90deg, rgba(132,47,59,.5), rgba(39,48,63,.45)); border-color: var(--gold-dim); box-shadow: inset 3px 0 0 var(--gold), 0 0 14px rgba(132,47,59,.18); }
  .nav-glyph { width: 22px; text-align: center; color: var(--gold); font-size: 17px; }
  .nav-divider { height: 1px; background: linear-gradient(90deg, transparent, var(--border), transparent); margin: 10px 2px 4px; }
  .nav-note { margin: auto 7px 2px; padding-top: 12px; border-top: 1px solid #26303c; color: var(--muted); font-size: 11px; line-height: 1.6; }
  main { max-width: 1400px; width: 100%; margin: 0; padding: 24px 30px 55px; }
  .tab-banner { display: flex; align-items: center; gap: 13px; margin-bottom: 16px; padding: 14px 16px; background: linear-gradient(110deg, rgba(132,47,59,.32), rgba(22,31,43,.78)); border: 1px solid #5d3d42; box-shadow: inset 0 0 0 1px rgba(224,184,91,.08), 0 4px 14px rgba(0,0,0,.22); }
  .tab-banner h2 { margin: 0 0 3px; color: #f0d88e; font-size: 25px; font-weight: normal; letter-spacing: 1px; }
  .tab-banner p { margin: 0; color: var(--muted); font-size: 13px; }
  .banner-mark { width: 42px; height: 42px; display: grid; place-items: center; color: #f0d88e; font-size: 27px; border: 1px solid var(--gold-dim); background: rgba(9,11,16,.58); }
  .card { background: linear-gradient(180deg, rgba(24,31,41,.96), rgba(15,20,28,.96)); border: 1px solid #35404e; border-radius: 2px; box-shadow: inset 0 0 0 1px rgba(224,184,91,.035), 0 5px 18px rgba(0,0,0,.26); }
  .card h2, .card h3 { color: #e5c878; letter-spacing: .7px; }
  .card h3 { border-bottom: 1px solid #2d3947; padding-bottom: 7px; }
  input, textarea, select { background: #090c12; border-color: #3f4d5d; }
  button.btn { background: linear-gradient(#4a3431, #2b2024); border-color: #9a7834; }
  button.btn:hover { background: linear-gradient(#68433d, #38252a); }
  .list { background: #090c12; border-color: #3b4858; }
  .list-item { border-bottom-color: #202a35; }
  .list-item:hover, .list-item.active { background: rgba(132,47,59,.28); color: #f0d88e; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .skill-row { display: grid; grid-template-columns: 150px 1fr 45px; align-items: center; gap: 9px; padding: 5px 0; border-bottom: 1px dotted #34404d; font-size: 13px; }
  .skill-row .value { text-align: right; color: #f0d88e; }
  .skill-meter { height: 7px; background: #090c12; border: 1px solid #2f3b49; overflow: hidden; }
  .skill-meter i { display: block; height: 100%; background: linear-gradient(90deg, #842f3b, #e0b85b); }
  .ledger-row { display: flex; justify-content: space-between; gap: 14px; padding: 7px 0; border-bottom: 1px dotted #34404d; }
  .ledger-row:last-child { border-bottom: 0; }
  .notice-note { margin-top: 10px; padding: 9px 11px; border-left: 3px solid var(--warn); background: rgba(132,94,34,.13); color: var(--muted); font-size: 12px; }
  @media (max-width: 880px) { .panel-layout { grid-template-columns: 1fr; } .side-nav { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); position: static; border-right: 0; border-bottom: 2px solid #050609; } .nav-caption, .nav-divider, .nav-note { grid-column: 1 / -1; } .nav-note { margin-top: 8px; } .grid-2 { grid-template-columns: 1fr; } main { padding: 18px 14px 40px; } }

  /* Oblivion game-art skin: leather binding, Celtic frame and paper grain read live from the player's own
     BSAs through /game-art (nothing shipped). body.no-art falls back to plain colours if the art cannot be read. */
  :root {
    color-scheme: dark;
    --bg: #151210; --panel: #201917; --card: #2b221e; --border: #624b38;
    --gold: #e8c884; --gold-dim: #92734e; --text: #f0e5d2; --muted: #c8b89e;
    --ok: #a4dc90; --warn: #edc47b; --err: #ffa49b; --info: #a0cfea;
    --ink: var(--text); --ink-soft: var(--muted); --accent: #efa491; --rule: var(--border);
    --inset: #1b1614; --button: #352923; --button-hover: #473528; --active: #592c2b;
    --art-leather: url('/game-art?p=menus/shared/main_background&crop=30,50,680,700');
    --art-parch: url('/game-art?p=menus/genericbackground/center_background');
    --art-tl: url('/game-art?p=menus/genericbackground/top_left_corner&crop=0,0,45,45');
    --art-tr: url('/game-art?p=menus/genericbackground/top_right_corner&crop=0,0,45,45');
    --art-bl: url('/game-art?p=menus/genericbackground/bottom_left_corner&crop=0,0,45,46');
    --art-br: url('/game-art?p=menus/genericbackground/bottom_right_corner&crop=0,0,45,46');
    --art-et: url('/game-art?p=menus/genericbackground/edge_top&crop=0,0,1024,45');
    --art-eb: url('/game-art?p=menus/genericbackground/edge_bottom&crop=0,0,1024,46');
    --art-el: url('/game-art?p=menus/genericbackground/edge_left&crop=0,0,45,1024');
    --art-er: url('/game-art?p=menus/genericbackground/edge_right&crop=0,0,45,1024');
    --art-tabs: url('/game-art?p=menus/shared/all_tabs_icons');
    --art-red: url('/game-art?p=menus/hud/hud_ribbon_health_full&crop=0,0,163,11');
    --art-blue: url('/game-art?p=menus/hud/hud_ribbon_magic_full&crop=0,0,163,11');
    --art-green: url('/game-art?p=menus/hud/hud_ribbon_fatigue_full&crop=0,0,163,11');
  }
  body { background: linear-gradient(#110e0bb0, #110e0bb0) fixed, var(--art-leather) center / cover no-repeat fixed, var(--bg); }
  header { background: rgba(20,12,6,.35); border-bottom: 0; position: relative; padding-bottom: 24px; }
  header::after { content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 16px; background: var(--art-et) left top / auto 16px repeat-x; }
  header h1 { color: #f0dfb4; }
  header .pill { background: rgba(20,12,6,.55); color: #e7d3a6; border-color: rgba(217,184,113,.45); }
  .brand-sigil { width: 46px; height: 64px; font-size: 0; border: 0; box-shadow: none; background: url('/game-art?p=menus/loading/loading_symbol&crop=0,0,306,436') center / contain no-repeat; }
  .brand-version { background: linear-gradient(#8e2418, #5a120b); color: #f3dcb0; border: 1px solid #c79a52; }
  .side-nav { background: rgba(18,10,4,.45); border-right: 0; }
  .side-nav button { color: #ead7ab; text-shadow: 0 1px 2px #000; min-height: 40px; }
  .side-nav button:hover { background: rgba(236,220,183,.12); border-color: transparent; }
  .side-nav button.active { color: var(--text); border-color: var(--gold-dim); background: linear-gradient(90deg, var(--active), var(--button)); box-shadow: inset 3px 0 0 var(--gold); }
  .nav-glyph { width: 30px; height: 30px; flex: none; font-size: 0; background: var(--art-tabs) no-repeat; background-size: 240px 120px; }
  [data-tab="status"] .nav-glyph { background-position: 0 -30px; }
  [data-tab="character"] .nav-glyph { background-position: -60px -30px; }
  [data-tab="magic"] .nav-glyph { background-position: -30px -30px; }
  [data-tab="inventory"] .nav-glyph { background-position: 0 0; }
  [data-tab="world"] .nav-glyph { background-position: -30px -90px; }
  [data-tab="legend"] .nav-glyph { background-position: -60px 0; }
  [data-tab="chronicle"] .nav-glyph { background-position: 0 -90px; }
  [data-tab="npcs"] .nav-glyph { background-position: -30px -60px; }
  [data-tab="timelines"] .nav-glyph { background-position: -90px -60px; }
  [data-tab="health"] .nav-glyph { background-position: -90px 0; }
  [data-tab="settings"] .nav-glyph { background-position: -120px 0; }
  [data-tab="diagnostics"] .nav-glyph { background-position: -120px -60px; }
  .nav-divider { height: 10px; background: var(--art-et) center / auto 10px repeat-x; }
  .nav-caption, .nav-note { color: #d9b871; text-shadow: 0 1px 2px #000; }
  main { margin: 14px 18px 18px 6px; padding: 38px 42px 60px; color: var(--ink); box-shadow: 0 10px 30px rgba(0,0,0,.65);
    background: var(--art-tl) left top / 20px 20px no-repeat, var(--art-tr) right top / 20px 20px no-repeat,
      var(--art-bl) left bottom / 20px 20px no-repeat, var(--art-br) right bottom / 20px 20px no-repeat,
      var(--art-et) left top / auto 20px repeat-x, var(--art-eb) left bottom / auto 20px repeat-x,
      var(--art-el) left top / 20px auto repeat-y, var(--art-er) right top / 20px auto repeat-y,
      linear-gradient(rgba(24,19,18,.94), rgba(24,19,18,.97)),
      var(--art-parch) center / 100% 100% no-repeat, var(--bg); }
  main b { color: var(--text); }
  main .muted { color: var(--ink-soft); }
  main .card { background: var(--card); border: 1px solid var(--rule); box-shadow: 0 5px 18px rgba(0,0,0,.24); }
  main .card h2, main .card h3, main th { color: var(--gold); font-weight: normal; font-variant: small-caps; letter-spacing: 1px; }
  main .card h3 { border-bottom-color: var(--rule); }
  main .tab-banner { background: transparent; border: 0; border-bottom: 1px solid var(--rule); box-shadow: none; padding: 0 0 14px; }
  main .tab-banner h2 { color: var(--accent); font-variant: small-caps; font-size: 30px; }
  main .tab-banner p { color: var(--ink-soft); font-style: italic; }
  .banner-mark { width: 220px; height: 110px; font-size: 0; border: 0; background: url('/game-art?p=menus/loading/load_in_game_default&crop=213,92,598,300') center / 100% 100% no-repeat; }
  #tab-character .banner-mark { background-image: url('/game-art?p=menus/loading/load_imperial_guard&crop=213,92,598,300'); }
  #tab-magic .banner-mark { background-image: url('/game-art?p=menus/loading/load_lich_frost&crop=213,92,598,300'); }
  #tab-inventory .banner-mark { background-image: url('/game-art?p=menus/loading/load_elven_armor&crop=213,92,598,300'); }
  #tab-legend .banner-mark { background-image: url('/game-art?p=menus/loading/load_kvatch_fire&crop=213,92,598,300'); }
  #tab-chronicle .banner-mark { background-image: url('/game-art?p=menus/loading/load_bookstore&crop=213,92,598,300'); }
  #tab-health .banner-mark { background-image: url('/game-art?p=menus/loading/load_forest_priory&crop=213,92,598,300'); }
  main input, main textarea, main select { background: var(--inset); color: var(--ink); border: 1px solid var(--gold-dim); accent-color: var(--gold); }
  main button.btn { background: var(--button); border: 1px solid var(--gold-dim); color: var(--text); padding: 6px 15px; font-family: inherit; font-size: 13px; }
  main button.btn:hover { background: var(--button-hover); }
  main button.btn.active { background: var(--active); border-color: var(--gold); }
  main button.btn.danger { color: var(--err); }
  main .pill { background: var(--inset); border-color: var(--rule); color: var(--ink-soft); }
  main .pill.ok { color: var(--ok); } main .pill.warn { color: var(--warn); } main .pill.err { color: var(--err); } main .pill.info { color: var(--info); }
  main .list, main pre, main .feed-box { background: var(--inset); border-color: var(--rule); color: var(--ink); }
  main .list-item, main .feed-row, main td, main .ledger-row, main .skill-row { border-bottom: 1px dotted var(--rule); }
  main .list-item:hover, main .list-item.active { background: var(--button-hover); color: var(--gold); }
  main .skill-row .value { color: var(--accent); font-weight: bold; }
  main .skill-meter, main .bar-wrap { height: 9px; background: var(--inset); border: 1px solid var(--rule); border-radius: 5px; }
  main .skill-meter i, main .bar-fill { background: var(--art-red) left center / 100% 100% no-repeat, #8e2a1a; }
  main .bar-fill.mp { background: var(--art-blue) left center / 100% 100% no-repeat, #2a4f8e; }
  main .bar-fill.fp { background: var(--art-green) left center / 100% 100% no-repeat, #3e7a2a; }
  .ob-icon { width: 26px; height: 26px; vertical-align: middle; margin-right: 8px; object-fit: contain; }
  body.no-art, body.no-art main { background: var(--bg); }
  body.no-art .nav-glyph, body.no-art .banner-mark, body.no-art .brand-sigil, body.no-art .ob-icon { display: none; }

  /* Browser upgrade: keyboard-visible focus, resilient connection state, and a
     compact navigation surface for narrow windows and mobile browsers. */
  html { scroll-behavior: smooth; }
  button:focus-visible, input:focus-visible, textarea:focus-visible, select:focus-visible {
    outline: 3px solid #d4af5a; outline-offset: 2px;
  }
  .mobile-bar { display: none; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 14px; background: rgba(18,10,4,.82); border-bottom: 1px solid rgba(217,184,113,.35); }
  .refresh-state { color: #d9b871; font-size: 12px; }
  #connection-banner { display: none; margin: 12px 0 -2px; padding: 10px 12px; border: 1px solid var(--err); background: var(--active); color: var(--err); }
  #connection-banner.show { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  #connection-banner .connection-detail { font-size: 12px; color: var(--ink-soft); }
  @media (max-width: 880px) {
    .mobile-bar { display: flex; }
    .panel-layout { display: block; min-height: 0; }
    .side-nav { display: none; grid-template-columns: repeat(2, minmax(0, 1fr)); position: static; border-right: 0; border-bottom: 2px solid #050609; }
    .side-nav.open { display: grid; }
    .side-nav button { min-height: 44px; }
    main { margin: 0; padding: 18px 14px 40px; }
    .tab-banner .banner-mark { display: none; }
  }
  @media (max-width: 520px) {
    .side-nav { grid-template-columns: 1fr; }
    .mobile-bar .btn { padding: 7px 10px; }
    header { padding: 14px 16px 22px; }
    header h1 { font-size: 19px; letter-spacing: 1px; }
    header .row { width: 100%; }
    header .row .pill { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  }
  @media (prefers-reduced-motion: reduce) {
    html { scroll-behavior: auto; }
    *, *::before, *::after { animation-duration: .01ms !important; animation-iteration-count: 1 !important; transition-duration: .01ms !important; }
  }

  /* Each ledger opens on its own Oblivion loading-screen painting. The images
     are served from the player's installed BSAs and lazy-loaded with the page. */
  main .tab-banner {
    position: relative; display: flex; align-items: flex-end; gap: 16px;
    min-height: 172px; margin-bottom: 18px; padding: 22px 24px;
    overflow: hidden; border: 1px solid rgba(217,184,113,.58);
    background: linear-gradient(110deg, #191720, #2f2020);
    box-shadow: inset 0 0 0 1px rgba(250,228,174,.12), 0 9px 24px rgba(0,0,0,.26);
  }
  main .tab-banner .page-art {
    position: absolute; inset: 0; z-index: 0; width: 100%; height: 100%;
    object-fit: cover; object-position: center 42%; filter: brightness(.48) saturate(.78);
  }
  main .tab-banner::after {
    content: ""; position: absolute; inset: 0; z-index: 0; pointer-events: none;
    background: linear-gradient(90deg, rgba(18,13,13,.91) 0%, rgba(25,17,16,.73) 47%, rgba(20,16,17,.24) 100%),
      linear-gradient(0deg, rgba(10,9,10,.34), transparent 62%);
  }
  main .tab-banner > * { position: relative; z-index: 1; }
  main .tab-banner > div { max-width: 680px; }
  main .tab-banner h2 { color: #f2e3bd; font-size: clamp(23px, 2.5vw, 31px); text-shadow: 0 2px 8px #000; }
  main .tab-banner p { color: #eee0c5; text-shadow: 0 1px 5px #000; }
  main .tab-banner .banner-mark {
    flex: 0 0 194px; width: 194px; height: 98px; margin-left: auto;
    border: 1px solid rgba(242,220,167,.78); box-shadow: 0 6px 18px rgba(0,0,0,.52);
  }
  #status-unavailable {
    display: none; align-items: center; gap: 18px; margin: 0 0 16px; padding: 18px 20px;
    border-left: 4px solid var(--gold-dim); background: var(--card);
  }
  body.bridge-offline #status-unavailable { display: flex; }
  #status-unavailable .offline-sigil { flex: 0 0 auto; color: var(--gold); font-size: 30px; }
  #status-unavailable h2 { margin: 0 0 5px; color: var(--gold); font-size: 19px; }
  #status-unavailable p { margin: 0; line-height: 1.55; }
  @media (max-width: 880px) {
    main .tab-banner { min-height: 156px; padding: 18px; }
    main .tab-banner .banner-mark { flex-basis: 150px; width: 150px; height: 78px; }
  }
  @media (max-width: 520px) {
    main .tab-banner { min-height: 148px; padding: 16px; }
    main .tab-banner h2 { font-size: 22px; line-height: 1.15; }
    main .tab-banner p { font-size: 12px; line-height: 1.45; }
    main .tab-banner .banner-mark { display: none; }
    #status-unavailable { align-items: flex-start; gap: 10px; padding: 14px; }
    #status-unavailable .offline-sigil { font-size: 23px; }
    /* Keep the framed paper and masthead inside a phone viewport. These rules
       follow the archive skin so its desktop margins cannot widen the page. */
    main { width: auto; min-width: 0; margin: 10px 0; padding: 18px 14px 40px; }
    main .card, main .tab-banner, #status-unavailable { min-width: 0; }
    .brand-lockup { width: 100%; min-width: 0; align-items: flex-start; gap: 10px; }
    .brand-lockup > div:last-child { min-width: 0; flex: 1 1 auto; }
    header h1 { font-size: clamp(16px, 5vw, 19px); line-height: 1.25; letter-spacing: .6px; }
    .brand-version { padding: 2px 5px; margin-left: 2px; font-size: 9px; letter-spacing: .4px; }
    .brand-subtitle { font-size: 10px; line-height: 1.4; letter-spacing: .8px; overflow-wrap: anywhere; }
    #connection-banner.show { align-items: flex-start; }
    #connection-banner > span, #status-unavailable > div, main .tab-banner > div { min-width: 0; }
    #connection-banner .connection-detail, #status-unavailable p { overflow-wrap: anywhere; }
    main table { display: block; max-width: 100%; overflow-x: auto; }
    main pre, main .feed-box { max-width: 100%; }
  }

  /* ---- Living Archive art (2026-12-03). Every image is read live from the player's own BSAs through /game-art;
     nothing is shipped. Each page opens on its loading screen with the title set in the frame's caption box, the way
     the game prints its loading text; maps, class plates, attribute medallions, skill cards, guild emblems and book
     art fill the pages below. ---- */
  main .tab-banner { display: block; min-height: 0; margin: -12px -14px 22px; padding: 0; border: 0; background: none; box-shadow: none; overflow: visible; }
  main .tab-banner::after { display: none; }
  main .tab-banner .banner-mark { display: none; }
  main .tab-banner .page-art { position: relative; inset: auto; z-index: 0; display: block; width: 100%; height: auto; aspect-ratio: 1024 / 400;
    object-fit: cover; object-position: 50% 46%; filter: sepia(.08) contrast(1.05) saturate(1.05);
    -webkit-mask-image: radial-gradient(ellipse 58% 64% at 50% 50%, #000 72%, transparent 100%);
    mask-image: radial-gradient(ellipse 58% 64% at 50% 50%, #000 72%, transparent 100%); }
  main .tab-banner > div { position: relative; z-index: 1; max-width: none; text-align: center; }
  main .tab-banner h2 { display: block; height: 42px; line-height: 42px; margin: calc(-12.26% - 21px) 26% 0; overflow: hidden; white-space: nowrap;
    text-overflow: ellipsis; color: #5c1609; font-size: clamp(18px, 2.15vw, 30px); font-variant: small-caps; letter-spacing: 1.5px;
    text-shadow: 0 1px 0 rgba(255,244,214,.85); }
  main .tab-banner p { max-width: 800px; margin: calc(12.26% - 7px) auto 0; padding: 0 12px; color: var(--ink-soft); font-size: 14px; line-height: 1.55; font-style: italic; text-shadow: none; }
  main .tab-banner p::before, main .tab-banner p::after { content: " \2767 "; color: #8a5a2a; font-style: normal; }
  main .tab-banner:not(:has(.page-art)) h2, body.no-art main .tab-banner h2 { height: auto; line-height: 1.2; margin: 0; white-space: normal; }
  main .tab-banner:not(:has(.page-art)) p, body.no-art main .tab-banner p { margin-top: 4px; }

  .ob-atlas { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(270px, 1fr); gap: 16px; margin-bottom: 16px; }
  .ob-atlas > .card { margin: 0; }
  .ob-map { position: relative; margin: 4px 3px 0; border: 1px solid #8d6b3b; outline: 3px double rgba(110,75,35,.55); outline-offset: 3px; box-shadow: 0 6px 18px rgba(60,35,10,.28); overflow: hidden; }
  .ob-map > img { display: block; width: 100%; height: auto; aspect-ratio: 1024 / 835; filter: sepia(.1) contrast(1.03); }
  .ob-map2d { height: 440px; background: #cdb88c; }
  .ob-map2d::after { content: ""; position: absolute; inset: 0; pointer-events: none; box-shadow: inset 0 0 40px rgba(70, 44, 14, .4); }
  #ov-map2d { position: absolute; inset: 0; width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  #ov-map2d.dragging { cursor: grabbing; }
  .m2-bar { position: absolute; top: 10px; right: 10px; z-index: 3; display: flex; gap: 4px; }
  .m2-bar button { padding: 3px 9px; border: 1px solid #8d6b3b; background: rgba(246, 234, 204, .9); color: #3a2612; font: 13px "Palatino Linotype", "Book Antiqua", Georgia, serif; font-variant: small-caps; letter-spacing: 1px; cursor: pointer; }
  .m2-bar button[data-m2="in"], .m2-bar button[data-m2="out"] { min-width: 30px; padding: 0 8px; font: bold 18px/1 Georgia, serif; font-variant: normal; }
  .m2-bar button:hover { background: #fff6dc; }
  .m2-bar button.on { background: #5c1609; color: #f6eacc; border-color: #3a0e05; }
  .ob-pin { position: absolute; width: 0; height: 0; z-index: 2; }
  .ob-pin[hidden] { display: none; }
  .ob-pin i { position: absolute; left: -17px; top: -17px; width: 34px; height: 34px; border-radius: 50%; border: 2px solid #9b1c10; animation: obPing 2.4s ease-out infinite; }
  .ob-pin b { position: absolute; left: -7px; top: -7px; width: 14px; height: 14px; border-radius: 50%; background: radial-gradient(circle at 35% 35%, #ffd27a, #a3200f 65%, #4a0b05); box-shadow: 0 0 0 2px rgba(255,240,205,.85), 0 2px 6px rgba(0,0,0,.6); }
  .ob-pin span { position: absolute; left: 15px; top: -13px; padding: 1px 8px; white-space: nowrap; background: rgba(250,238,208,.94); border: 1px solid #8d6b3b; color: #5c1609; font-size: 13px; font-variant: small-caps; letter-spacing: 1px; box-shadow: 0 2px 6px rgba(0,0,0,.25); }
  @keyframes obPing { 0% { transform: scale(.45); opacity: .95; } 100% { transform: scale(1.9); opacity: 0; } }
  .ob-map-cap { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 4px 14px; margin-top: 12px; }
  .ob-map-cap b { color: var(--oxblood); font-variant: small-caps; font-size: 18px; letter-spacing: 1px; font-weight: normal; }

  .ob-sheet .ob-class { position: relative; height: 220px; margin: 0 -6px 6px; background: radial-gradient(ellipse at 50% 58%, rgba(255,250,235,.6), transparent 68%); }
  .ob-sheet .ob-class.tall { height: 300px; }
  .ob-sheet .ob-class img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; mix-blend-mode: multiply; }
  .ob-hero-name { text-align: center; color: var(--oxblood); font-size: 22px; font-variant: small-caps; letter-spacing: 1.5px; }
  .ob-hero-line { text-align: center; color: var(--ink-soft); font-style: italic; margin: 2px 0 10px; }
  .ob-vital { display: grid; grid-template-columns: 70px minmax(0, 1fr) 76px; align-items: center; gap: 8px; margin: 7px 0; font-size: 13px; }
  .ob-vital .bar-wrap { margin: 0; }
  .ob-vital b { text-align: right; font-weight: normal; }
  .ob-coins { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; margin-top: 12px; text-align: center; }
  .ob-coins div { padding: 6px 4px; border: 1px solid var(--rule); background: rgba(255,250,235,.35); }
  .ob-coins b { display: block; color: var(--oxblood); font-size: 18px; }
  .ob-coins span { font-size: 10px; color: var(--ink-soft); letter-spacing: 1.5px; text-transform: uppercase; }

  .ob-hero-row { display: grid; grid-template-columns: 290px minmax(0, 1fr); gap: 16px; align-items: start; margin-bottom: 14px; }
  .ob-hero-row > .card { margin: 0; }
  .ob-hero-side > #character-cards { grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); margin: 0 0 14px; }
  .ob-hero-side > #character-cards > .card { margin: 0; }
  .ob-hero-side > .card { margin: 0; }
  .ob-attrs { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .ob-attr { text-align: center; padding: 10px 6px 12px; border: 1px solid var(--rule); background: radial-gradient(circle at 50% 36%, rgba(255,250,235,.75), rgba(236,220,183,.2) 70%); }
  .ob-attr img { display: block; width: 92px; height: 92px; margin: 0 auto 4px; object-fit: contain; mix-blend-mode: multiply; }
  .ob-attr b { display: block; font-size: 26px; line-height: 1.05; color: var(--oxblood); }
  .ob-attr span { font-variant: small-caps; letter-spacing: 1px; color: var(--ink-soft); }
  .ob-spec { margin: 2px 0 16px; }
  .ob-spec h4 { margin: 0 0 10px; padding-bottom: 4px; color: var(--oxblood); font-variant: small-caps; letter-spacing: 1.5px; font-weight: normal; font-size: 17px; border-bottom: 1px dotted var(--rule); }
  .ob-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 14px 12px; }
  .ob-skill { text-align: center; }
  .ob-skill-art { position: relative; }
  .ob-skill-art img { display: block; width: 100%; height: auto; aspect-ratio: 242 / 345; object-fit: contain; filter: drop-shadow(0 3px 5px rgba(60,35,10,.35)); }
  .ob-skill-val { position: absolute; left: 50%; bottom: 8px; transform: translateX(-50%); min-width: 42px; padding: 1px 8px; background: rgba(255,248,228,.94); border: 1px solid #8d6b3b; color: var(--oxblood); font-weight: bold; font-size: 16px; }
  .ob-skill-name { display: block; margin-top: 5px; font-variant: small-caps; letter-spacing: .8px; font-size: 14px; }
  .ob-skill .skill-meter { display: block; margin: 3px 8px 0; height: 7px; }

  .ob-guilds { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 10px; }
  .ob-guild { display: flex; align-items: center; gap: 12px; padding: 8px 10px; border: 1px solid var(--rule); background: rgba(255,250,235,.35); }
  .ob-guild img { width: 64px; height: 64px; object-fit: contain; flex: none; }
  .ob-guild b { display: block; color: var(--oxblood); font-variant: small-caps; letter-spacing: .8px; font-weight: normal; font-size: 16px; }
  .ob-guild.off { opacity: .55; }
  .ob-guild.off img { filter: grayscale(1) sepia(.35); }
  .ob-guild-wall { grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); }
  .ob-guild-wall .ob-guild { flex-direction: column; text-align: center; gap: 6px; padding: 12px 8px; }
  .ob-guild-wall .ob-guild img { width: 88px; height: 88px; }

  .ob-legend-top { display: grid; grid-template-columns: 270px minmax(0, 1fr); gap: 16px; align-items: start; }
  .ob-legend-top > .card { margin: 0 0 14px; }
  .ob-wanted { text-align: center; }
  .ob-wanted img { display: block; width: 100%; max-width: 220px; margin: 2px auto 8px; mix-blend-mode: multiply; filter: sepia(.4) contrast(1.05); }
  .ob-wanted.clear img { opacity: .45; filter: grayscale(1) sepia(.5); }
  .ob-bounty { font-size: 21px; color: var(--oxblood); font-variant: small-caps; letter-spacing: 1px; margin-bottom: 8px; }
  .ob-fame { display: grid; grid-template-columns: 58px minmax(0, 1fr) 34px; gap: 8px; align-items: center; font-size: 13px; margin: 6px 0; text-align: left; }
  .ob-fame .bar-wrap { margin: 0; }
  main .bar-fill.infamy { background: linear-gradient(90deg, #3a0d08, #8e1d12); }
  .ob-deed { display: flow-root; padding: 10px 2px 12px; border-bottom: 1px dotted var(--rule); line-height: 1.65; font-size: 15px; }
  .ob-deed:last-child { border-bottom: 0; }
  .ob-initial { float: left; height: 46px; width: auto; margin: 3px 8px 0 0; }

  .ob-courier { padding: 22px 28px 26px; background: rgba(252,246,228,.62); }
  .ob-courier .courier-mast { display: block; width: min(520px, 92%); height: auto; margin: 0 auto; mix-blend-mode: multiply; }
  .courier-rule { margin: 10px 0 18px; padding: 5px 0; border-top: 3px double #3b2814; border-bottom: 3px double #3b2814; text-align: center; font-size: 12px; letter-spacing: 3px; text-transform: uppercase; color: #3b2814; }
  .courier-cols { column-count: 3; column-gap: 28px; column-rule: 1px solid rgba(59,40,20,.35); }
  .courier-story { display: inline-block; width: 100%; margin: 0 0 18px; break-inside: avoid; }
  .courier-story h4 { margin: 0 0 3px; font-size: 18px; line-height: 1.2; color: #1e1307; text-transform: uppercase; letter-spacing: .5px; }
  .courier-story .dateline { margin-bottom: 6px; font-size: 11px; letter-spacing: 2px; text-transform: uppercase; color: var(--ink-soft); }
  .courier-story p { margin: 0; text-align: justify; line-height: 1.55; font-size: 14px; }
  main .courier-story .btn { margin-top: 6px; padding: 3px 12px; font-size: 11px; }

  .ob-schools { display: grid; grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 12px; }
  .ob-school { text-align: center; padding: 12px 8px; border: 1px solid var(--rule); background: radial-gradient(circle at 50% 30%, rgba(255,250,235,.75), rgba(236,220,183,.15) 70%); }
  .ob-school img { display: block; width: 58px; height: 58px; margin: 0 auto 6px; object-fit: contain; }
  .ob-school b { display: block; font-size: 24px; line-height: 1.1; color: var(--oxblood); }
  .ob-school span { font-variant: small-caps; letter-spacing: 1px; }
  .spell-group h4 { color: var(--oxblood); font-variant: small-caps; letter-spacing: 1px; font-weight: normal; font-size: 16px; }
  .spell-group h4 img { width: 26px; height: 26px; vertical-align: middle; margin-right: 6px; }

  .ob-kit { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 10px; }
  .ob-kit-item { display: flex; align-items: center; gap: 10px; padding: 8px 10px; border: 1px solid var(--rule); background: rgba(255,250,235,.35); }
  .ob-kit-item img { width: 46px; height: 46px; object-fit: contain; flex: none; }
  .ob-kit-item b { display: block; font-weight: normal; color: #1e1307; }
  .ob-purse > img { float: right; width: 54px; height: 54px; object-fit: contain; margin: -2px -2px 0 10px; }

  .ob-spec h4 img { width: 28px; height: 28px; object-fit: contain; vertical-align: middle; margin-right: 6px; }
  .ob-qty { color: var(--oxblood); font-weight: bold; }
  .ob-kit-item.worn { border-color: #8d6b3b; background: rgba(255,244,214,.62); box-shadow: inset 3px 0 0 #8e1d12; }
  #pack-filter { max-width: 280px; }
  @media (max-width: 1100px) { .courier-cols { column-count: 2; } }
  @media (max-width: 980px) { .ob-atlas, .ob-hero-row, .ob-legend-top { grid-template-columns: 1fr; } .ob-attrs { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 880px) { main .tab-banner { margin: 0 0 18px; } }
  @media (max-width: 640px) { .courier-cols { column-count: 1; } }
  @media (max-width: 560px) {
    main .tab-banner h2 { height: auto; line-height: 1.2; margin: 10px 0 0; white-space: normal; font-size: 22px; }
    main .tab-banner p { margin-top: 4px; font-size: 12.5px; }
    .ob-cards { grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px 8px; }
  }
  body.no-art .ob-map:not(.ob-map2d), body.no-art .ob-class, body.no-art .ob-initial, body.no-art .courier-mast { display: none; }
  /* ---------- Live map (world + local, from the player's load order) ---------- */
  .map-head { display: flex; flex-wrap: wrap; align-items: flex-end; justify-content: space-between; gap: 12px; margin: 4px 0 12px; }
  .map-head h2 { margin: 2px 0; color: var(--oxblood); font-variant: small-caps; font-size: 28px; letter-spacing: 1px; font-weight: normal; }
  .map-head .eyebrow { color: var(--ink-soft); font-size: 12px; letter-spacing: .22em; text-transform: uppercase; }
  .map-tools { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .map-tools button { padding: 6px 14px; border: 1px solid #8d6b3b; background: rgba(250, 238, 210, .55); color: var(--ink); font-family: inherit; font-size: 13px; cursor: pointer; border-radius: 2px; }
  .map-tools button:hover { background: rgba(250, 238, 210, .9); }
  .map-tools button.on { background: var(--oxblood); border-color: var(--oxblood); color: #f3e6c8; }
  .map-tools .sep { width: 10px; }
  .map-wrap { display: grid; grid-template-columns: minmax(0, 1fr) 300px; gap: 14px; align-items: start; }
  .map-screen { position: relative; height: calc(100vh - 300px); min-height: 460px; border: 1px solid #8d6b3b; outline: 3px double rgba(110, 75, 35, .55); outline-offset: 3px; background: #cdb88c; box-shadow: 0 6px 18px rgba(60, 35, 10, .28); overflow: hidden; }
  .map-screen canvas { width: 100%; height: 100%; display: block; cursor: grab; touch-action: none; }
  .map-screen::after { content: ""; position: absolute; inset: 0; pointer-events: none; background: radial-gradient(ellipse at center, transparent 55%, rgba(90, 55, 20, .38)); }
  .map-coords { position: absolute; left: 14px; top: 10px; z-index: 2; color: var(--ink-soft); font-size: 12px; text-shadow: 0 0 4px #efe0bd; pointer-events: none; }
  .map-side { box-sizing: border-box; max-height: max(460px, calc(100vh - 300px)); overflow-y: auto; padding: 0 6px 12px 0; }
  .map-side .card { margin-bottom: 12px; }
  .map-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 2px; }
  .map-list li { display: flex; align-items: center; gap: 8px; padding: 5px 2px; border-bottom: 1px solid var(--rule); font-size: 14px; }
  .map-list li[data-mx] { cursor: pointer; } .map-list li[data-mx]:hover { background: rgba(120, 88, 44, .12); }
  .map-list img { width: 22px; height: 22px; object-fit: contain; }
  .map-list .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ink); flex: none; }
  .map-list .dot.crit { background: #2a5d7a; } .map-list .dot.hostile { background: #8e1d12; } .map-list .dot.dead { background: #9a8a70; }
  .map-list .grow { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  [data-tab="map"] .nav-glyph { background-position: 0 -90px; }
  #tab-map .tab-banner { width: min(560px, 60%); margin: -12px auto 6px; }  /* the map is the page: a smaller plate keeps it in view */
  #tab-map .tab-banner h2 { font-size: 19px; height: 30px; line-height: 30px; margin-top: calc(-12.26% - 15px); margin-bottom: calc(12.26% - 15px); }
  #tab-map .tab-banner p { display: none; }
  @media (max-width: 1100px) { .map-wrap { grid-template-columns: 1fr; } .map-screen { height: 62vh; } .map-side { max-height: none; overflow: visible; padding-right: 0; } }
  #map-canvas:focus-visible { outline: 2px solid var(--gold); outline-offset: -3px; }
  .map-screen > canvas.map-gl, .mapcard > canvas.map-gl { position: absolute; inset: 0; width: 100%; height: 100%; display: block; pointer-events: none; z-index: 0; }
  #map-canvas, #mini-map { position: relative; z-index: 1; background: transparent !important; }
  #mini-map { position: absolute; }
  .map-tools .map-floor { display: inline-flex; align-items: center; gap: 7px; color: var(--muted); }
  .map-tools .map-floor[hidden] { display: none; }
  .map-floor select { padding: 6px 9px; background: var(--stone, #171411); color: var(--bone); border: 1px solid var(--line); font: 12px var(--display); }
  .map-help { margin: 0 0 12px; color: var(--muted); font-size: 12px; }
  .map-side, .map-list li { min-width: 0; }
  .map-list { grid-template-columns: minmax(0, 1fr); }
  .map-list img { flex: none; }
  .map-list li > .small { flex: none; white-space: nowrap; }

  /* ==== Daedric black (2026-12-03, user: "dark mode, black and colour, no tan"). Last in the sheet, so it wins over
     every parchment/leather rule above: black base, Oblivion-gate fire, magicka blue, soul-gem violet. ==== */
  :root {
    color-scheme: dark;
    --bg: #050407; --panel: #0b080e; --card: #110c14; --border: #3b1a24;
    --gold: #ffbf5e; --gold-dim: #a8482c; --text: #f4eef2; --muted: #ab9fb8;
    --ok: #5be38f; --warn: #ffc35a; --err: #ff5f6d; --info: #6cc4ff;
    --ink: var(--text); --ink-soft: #b8acc6; --accent: #ff6a3d; --oxblood: #ff7a4a; --rule: rgba(255,96,60,.24);
    --inset: #07050a; --button: #1a0c14; --button-hover: #2d1020; --active: #50101f;
    --fire: #ff5a1f; --magicka: #4aa8ff; --soul: #b46cff;
    --stone: #07050a; --bone: #f4eef2; --line: rgba(255,96,60,.35); --display: "Palatino Linotype", "Book Antiqua", Georgia, serif;
    --glowline: linear-gradient(90deg, transparent, #ff5a1f 18%, #b46cff 52%, #4aa8ff 82%, transparent);
  }
  body { background: #050407; }
  body::before { opacity: .5; background: radial-gradient(circle at 50% 30%, transparent 0 45%, rgba(0,0,0,.75) 100%); }
  header { background: linear-gradient(110deg, rgba(10,6,12,.96), rgba(36,6,14,.94) 60%, rgba(10,8,22,.96)); box-shadow: 0 4px 24px rgba(0,0,0,.8); }
  header::after { height: 2px; background: var(--glowline); }
  header h1 { color: #ffd38a; text-shadow: 0 2px 0 #000; }
  header .pill { background: rgba(10,6,12,.8); color: #e8dcf0; border-color: rgba(180,108,255,.45); }
  .brand-sigil { filter: none; }
  .brand-version { background: linear-gradient(#c3261a, #5a0b12); color: #ffe9c4; border-color: #ff7a4a; box-shadow: none; }
  .side-nav { background: linear-gradient(#0b070d, #060408); border-right: 1px solid #2a1220; box-shadow: 4px 0 24px rgba(0,0,0,.7); }
  .side-nav button { color: #e6dcea; text-shadow: none; }
  .side-nav button:hover { background: rgba(255,90,31,.1); border-color: rgba(255,90,31,.25); }
  .side-nav button.active { color: #fff1dc; border-color: rgba(255,106,61,.7);
    background: linear-gradient(90deg, rgba(200,30,30,.55), rgba(110,40,190,.38)); box-shadow: inset 3px 0 0 var(--fire); }
  .nav-glyph { filter: none; }
  .nav-divider { height: 1px; margin: 12px 4px 8px; background: var(--glowline); }
  .nav-caption, .nav-note { color: #ff9e6a; text-shadow: none; }
  .nav-note { border-top-color: #241420; }
  .mobile-bar { background: rgba(8,5,10,.95); border-bottom-color: rgba(255,90,31,.35); }
  .refresh-state { color: #ff9e6a; }
  main { background: linear-gradient(180deg, rgba(12,8,15,.92), rgba(6,4,8,.96)); border: 1px solid #2a1220;
    box-shadow: 0 0 0 1px #000, 0 12px 40px rgba(0,0,0,.7), inset 0 1px 0 rgba(255,90,31,.25); }
  main .card { background: linear-gradient(180deg, #120c16, #09070c); border: 1px solid #2c1624;
    box-shadow: inset 0 1px 0 rgba(255,106,61,.18), 0 6px 20px rgba(0,0,0,.45); }
  main .card h2, main .card h3, main th { color: var(--gold); text-shadow: none; }
  main .card h3 { border-bottom-color: rgba(180,108,255,.25); }
  main input, main textarea, main select { background: #07050a; border-color: #4a2030; color: var(--text); }
  main input:focus, main textarea:focus, main select:focus { border-color: var(--magicka); box-shadow: 0 0 0 2px rgba(74,168,255,.2); outline: none; }
  main button.btn { background: linear-gradient(#22101a, #140a10); border-color: #6a2a2a; color: #ffe3c6; }
  main button.btn:hover { background: linear-gradient(#3a1422, #200c16); border-color: var(--fire); }
  main button.btn.active { background: linear-gradient(#7a1420, #3e0a18); border-color: #ff7a4a; }
  main .pill { background: #0a070d; }
  main .pill.ok { border-color: rgba(91,227,143,.45); } main .pill.warn { border-color: rgba(255,195,90,.45); }
  main .pill.err { border-color: rgba(255,95,109,.5); } main .pill.info { border-color: rgba(108,196,255,.45); }
  main .list-item:hover, main .list-item.active { background: rgba(255,90,31,.12); color: #ffd38a; }
  main .skill-meter i, main .bar-fill { background: linear-gradient(90deg, #8a0f1a, #ff3b2f); }
  main .bar-fill.mp { background: linear-gradient(90deg, #12358a, #4aa8ff); }
  main .bar-fill.fp { background: linear-gradient(90deg, #1d6a2c, #5be38f); }
  main .bar-fill.infamy { background: linear-gradient(90deg, #4a0a3a, #c03aff); }
  #connection-banner { background: rgba(120,10,24,.35); }
  .notice-note { background: rgba(255,195,90,.07); }
  /* The game's own art is shown exactly as the game draws it (user, 2026-12-03: "use the actual graphic"). */
  main .tab-banner .page-art { filter: none; }
  main .tab-banner h2 { color: #5c1609; text-shadow: 0 1px 0 rgba(255,244,214,.85); }  /* set in the art's own caption box */
  main .tab-banner:not(:has(.page-art)) h2, body.no-art main .tab-banner h2 { color: #ffd38a; text-shadow: none; }
  main .tab-banner p { color: var(--ink-soft); }
  main .tab-banner p::before, main .tab-banner p::after { color: var(--fire); }
  /* Class plates, medallions, skill cards, wanted poster, Courier masthead: the real art, untouched (multiply would
     turn it black on a dark page). */
  .ob-sheet .ob-class img, .ob-attr img, .ob-wanted img, .ob-courier .courier-mast, .ob-skill-art img {
    mix-blend-mode: normal; filter: none; }
  .ob-wanted.clear img { opacity: .4; }
  .ob-sheet .ob-class { background: none; }
  .ob-coins div, .ob-guild, .ob-kit-item, .ob-attr, .ob-school { background: linear-gradient(180deg, rgba(255,255,255,.035), rgba(255,255,255,.01)); border-color: #2c1624; }
    .ob-kit-item.worn { background: rgba(255,90,31,.1); border-color: rgba(255,106,61,.55); box-shadow: inset 3px 0 0 var(--fire); }
  .ob-kit-item b, .courier-story h4 { color: var(--text); }
  .ob-skill-val { background: #12080e; border-color: var(--fire); color: #ffd38a; }
  .ob-guild.off img { filter: grayscale(1) brightness(.7); }
  .ob-courier { background: linear-gradient(180deg, #0e0a12, #08060a); border: 1px solid #2c1624; }
  .courier-rule { border-color: var(--fire); color: #ff9e6a; }
  .courier-cols { column-rule-color: rgba(255,96,60,.25); }
  /* Live map frames: black, thin red rim. */
  .map-screen, .ob-map { background: #050407; border: 1px solid #4a1a22; outline: 1px solid rgba(180,108,255,.25); outline-offset: 3px;
    box-shadow: 0 0 0 1px #000, 0 10px 30px rgba(0,0,0,.6); }
  .ob-map2d { background: #050407; }
  .ob-map2d::after { box-shadow: inset 0 0 50px rgba(0,0,0,.75); }
  .map-screen::after { background: radial-gradient(ellipse at center, transparent 58%, rgba(0,0,0,.55)); }
  .map-coords { color: #d8cce4; text-shadow: 0 0 4px #000, 0 0 2px #000; }
  .map-tools button, .m2-bar button { background: rgba(16,9,14,.92); border: 1px solid #5a2430; color: #ffe3c6; }
  .map-tools button:hover, .m2-bar button:hover { background: #2a1020; border-color: var(--fire); }
  .map-tools button.on, .m2-bar button.on { background: linear-gradient(#b0201c, #5a0b14); border-color: #ff7a4a; color: #fff1dc; }
  .ob-pin i { border-color: var(--fire); }
  .ob-pin b { box-shadow: 0 0 0 2px rgba(255,140,60,.8), 0 2px 6px rgba(0,0,0,.6); }
  .ob-pin span { background: rgba(10,6,12,.92); border-color: #ff7a4a; color: #ffd38a; }
  .map-list li[data-mx]:hover { background: rgba(255,90,31,.12); }
  .map-list .dot { background: var(--gold); }
  .map-list .dot.crit { background: var(--magicka); } .map-list .dot.hostile { background: var(--err); } .map-list .dot.dead { background: #6c6472; }
</style>
</head>
<body>
<header>
  <div class="brand-lockup"><div class="brand-sigil">✦</div><div><h1>SENTIENT CYRODIIL <span class="brand-version">2.0</span></h1><div class="brand-subtitle">The Cyrodiil Living Archive · Memory · Voice · Consequence</div></div></div>
  <div class="row">
    <span id="hdr-model" class="pill">Loading…</span>
    <span id="hdr-world" class="pill">World: default</span>
    <span id="hdr-timeline" class="pill">Timeline: main</span>
  </div>
</header>
<div class="mobile-bar">
  <button class="btn" id="mobile-menu-toggle" type="button" aria-expanded="false" aria-controls="side-nav">☰ Archive Menu</button>
  <span id="refresh-state" class="refresh-state" role="status" aria-live="polite">Connecting…</span>
</div>
<div id="connection-banner" role="alert" aria-live="polite"><span><b>Bridge connection problem.</b> <span class="connection-detail" id="connection-detail">The panel will retry automatically.</span></span><button class="btn" id="connection-retry" type="button">Retry</button></div>
<div class="panel-layout">
<nav class="side-nav" id="side-nav" aria-label="Cyrodiil Archive sections">
  <a href="/journal" style="color:inherit;padding:.5rem">Memory Journal</a>
  <div class="nav-caption">CYRODIIL ARCHIVE</div>
  <button data-tab="status" class="active" onclick="openTab('status', this)"><span class="nav-glyph">◈</span>Overview</button>
  <button data-tab="character" onclick="openTab('character', this)"><span class="nav-glyph">♜</span>Character</button>
  <button data-tab="magic" onclick="openTab('magic', this)"><span class="nav-glyph">✦</span>Magic</button>
  <button data-tab="inventory" onclick="openTab('inventory', this)"><span class="nav-glyph">◉</span>Inventory</button>
  <button data-tab="world" onclick="openTab('world', this)"><span class="nav-glyph">⌖</span>Quests &amp; World</button>
  <button data-tab="map" onclick="openTab('map', this)"><span class="nav-glyph">⌖</span>Map</button>
  <button data-tab="legend" onclick="openTab('legend', this)"><span class="nav-glyph">★</span>Player Legend</button>
  <button data-tab="chronicle" onclick="openTab('chronicle', this)"><span class="nav-glyph">✎</span>Chronicle</button>
  <button data-tab="npcs" onclick="openTab('npcs', this)"><span class="nav-glyph">♙</span>People &amp; Memories</button>
  <button data-tab="timelines" onclick="openTab('timelines', this)"><span class="nav-glyph">⌛</span>Saves &amp; Timelines</button>
  <div class="nav-divider"></div>
  <button data-tab="health" onclick="openTab('health', this)"><span class="nav-glyph">✓</span>Health Check</button>
  <button data-tab="settings" onclick="openTab('settings', this)"><span class="nav-glyph">⚙</span>Settings</button>
  <button data-tab="diagnostics" onclick="openTab('diagnostics', this)"><span class="nav-glyph">⚠</span>System</button>
  <div class="nav-note">Oblivion 1.2.0416<br>OBSE / xOBSE bridge</div>
</nav>
<main>
  <section id="tab-status" class="tab active">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_chorrol_statue" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">◈</span><div><h2>Cyrodiil, in the present</h2><p>Current player telemetry, nearby actors, the active scene and recent bridge activity. Live details appear when Oblivion is connected.</p></div></div>
    <div class="card" id="status-unavailable" role="status" aria-live="polite"><span class="offline-sigil" aria-hidden="true">◈</span><div><h2>The local archive is waiting</h2><p>Start Oblivion through OBSE and load a save. This panel will reconnect on its own and fill in from the game's next snapshot.</p></div></div>
    <div class="ob-atlas">
      <div class="card ob-map-card"><h3>Province of Cyrodiil</h3>
        <div class="ob-map ob-map2d"><canvas id="ov-map2d" aria-label="Live map of where you stand, drawn from your load order"></canvas><div class="m2-bar" id="ov-map2d-bar"><button type="button" data-m2="local" class="on">Local</button><button type="button" data-m2="world">World</button><button type="button" data-m2="out" title="Zoom out">&minus;</button><button type="button" data-m2="in" title="Zoom in">+</button><button type="button" data-m2="follow" class="on" title="Keep the map on you (or double-click the map)">Follow</button></div></div>
        <div class="ob-map-cap"><b id="ob-map-place">Somewhere in Cyrodiil</b><span class="muted" id="ob-map-note">Load a save to place your marker.</span></div>
      </div>
      <div class="card ob-sheet" id="ob-sheet"><h3>The Hero at a Glance</h3><div class="muted">Waiting for a live player snapshot…</div></div>
    </div>
    <div class="grid" id="status-cards"></div>
    <div class="card">
      <h2>Nearby AI Actors (<span id="nearby-count">0</span>)</h2>
      <div id="nearby-actors-wrap"><div class="muted">Waiting for Oblivion world snapshot…</div></div>
    </div>
    <div class="card">
      <h2>Live Bridge Activity Feed</h2>
      <div class="feed-box" id="status-events">Waiting for snapshots…</div>
    </div>
  </section>

  <section id="tab-map" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_chorrolstreet" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">⌖</span><div><h2>The Map of Cyrodiil</h2><p>Where you stand, drawn live from your own load order: the province, the town around you, and the halls you walk in.</p></div></div>
    <div class="map-head">
      <div><div class="eyebrow">Local map &middot; World map</div><h2 id="map-place">Somewhere in Cyrodiil</h2><div class="muted" id="map-sub"></div></div>
      <div class="map-tools">
        <button id="map-view-local" class="on">Local map</button><button id="map-view-world">World map</button><span class="sep"></span>
        <button id="map-zoom-out" title="Zoom out">&minus;</button><button id="map-zoom-in" title="Zoom in">+</button>
          <button id="map-orbit-left" title="Rotate left" aria-label="Rotate left">⟲</button>
          <button id="map-orbit-right" title="Rotate right" aria-label="Rotate right">⟳</button>
          <label id="map-floor-label" class="map-floor" hidden><span>Floor</span><select id="map-floor"></select></label>

        <button id="map-follow" class="on" title="Keep the map centred on you (double-click the map)">Follow</button>
        <button id="map-all" title="Show every location in your load order, including ones you have not found yet">All locations</button>
      </div>
    </div>
      <p class="map-help" id="map-help">Drag to pan · Shift-drag to rotate and tilt · Scroll to zoom</p>
    <div class="map-wrap">
      <div class="map-screen"><canvas id="map-canvas" tabindex="0" aria-label="Live 3D map" aria-describedby="map-help"></canvas><div class="map-coords" id="map-coords"></div></div>
      <div class="map-side">
        <div class="card"><h3>Around You</h3><ul id="map-actors" class="map-list"><li class="muted">Waiting for the game…</li></ul></div>
        <div class="card"><h3>Doors</h3><ul id="map-doors" class="map-list"><li class="muted">Waiting for the game…</li></ul></div>
        <div class="card"><h3>Nearest Places</h3><ul id="map-places" class="map-list"><li class="muted">Waiting for the game…</li></ul></div>
      </div>
    </div>
    <p class="muted small" id="map-status">Reading your load order…</p>
  </section>
  <section id="tab-character" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_cheydinhal_bridge" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">♜</span><div><h2>Character Ledger</h2><p>What the bridge can read from the Hero of Kvatch right now.</p></div></div>
    <div class="ob-hero-row">
      <div class="card ob-sheet" id="character-plate"><h3>Class</h3><div class="muted">Waiting for a live player snapshot…</div></div>
      <div class="ob-hero-side">
        <div class="grid" id="character-cards"><div class="muted">Waiting for a live player snapshot…</div></div>
        <div class="card"><h3>Guilds, Orders &amp; Ranks</h3><div id="character-factions"><div class="muted">No faction snapshot yet.</div></div></div>
      </div>
    </div>
    <div class="card"><h3>The Eight Attributes</h3><div class="ob-attrs" id="character-attrs"></div></div>
    <div class="card"><h3>Skills of the Three Specializations</h3><div id="character-skills"><div class="muted">No skill snapshot yet.</div></div></div>
  </section>

  <section id="tab-magic" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_lich_frost" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">✦</span><div><h2>Arcane Ledger</h2><p>Magicka, magical skill knowledge, and the spells the AI can recognize in Cyrodiil.</p></div></div>
    <div class="card"><h3>The Six Schools of Magic</h3><div class="ob-schools" id="magic-schools"></div></div>
    <div class="grid" id="magic-cards"><div class="muted">Waiting for a live player snapshot…</div></div>
    <div class="card"><h3>Tracked Magical Skills</h3><div id="magic-skills"><div class="muted">No skill snapshot yet.</div></div></div>
    <div class="card"><h3>Spell Knowledge</h3><div id="spellbook"><div class="muted">Waiting for a live player snapshot…</div></div></div>
  </section>

  <section id="tab-inventory" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_elven_armor" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">◉</span><div><h2>Arms, Armor &amp; Possessions</h2><p>Equipped kit and player-facing values currently visible to Sentient.</p></div></div>
    <div class="grid" id="inventory-cards"><div class="muted">Waiting for a live player snapshot…</div></div>
    <div class="card"><h3>Equipped Kit</h3><div id="inventory-list"><div class="muted">No equipment snapshot yet.</div></div></div>
    <div class="card"><div class="row" style="justify-content:space-between;align-items:baseline"><h3 style="margin:0;border:0">Pack &amp; Possessions <span class="muted" id="pack-count"></span></h3><input id="pack-filter" type="search" placeholder="Search your pack…" oninput="renderPack()" aria-label="Search your pack" /></div><div id="pack-list" style="margin-top:12px"><div class="muted">Waiting for a live player snapshot…</div></div></div>
  </section>

  <section id="tab-legend" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_kvatch_fire" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">★</span><div><h2>Player Legend</h2><p>Deeds and reputations that have become part of the local story.</p></div></div>
    <div class="ob-legend-top">
      <div class="card ob-wanted" id="legend-wanted"></div>
      <div class="card"><h3>Guild Halls &amp; Orders of Cyrodiil</h3><div class="ob-guilds ob-guild-wall" id="legend-guilds"></div></div>
    </div>
    <div class="card"><h3>Deeds Sung in the Taverns</h3><div id="legend-panel"><div class="muted">Loading the legend…</div></div></div>
  </section>

  <section id="tab-chronicle" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_bookstore" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">✎</span><div><h2>Chronicle of Cyrodiil</h2><p>Recent world events recorded by the AI layer, separate from Oblivion's vanilla journal.</p></div></div>
    <div class="card ob-courier"><img class="courier-mast" src="/game-art?p=menus/book/broadsheetheader01" alt="The Black Horse Courier" loading="lazy" onerror="this.remove()"><div class="courier-rule" id="courier-date">Printed in the Imperial City</div><div id="chronicle-panel"><div class="muted">Loading the chronicle…</div></div></div>
  </section>

  <section id="tab-timelines" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_weynon_priory" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">⌛</span><div><h2>Worlds &amp; Timelines</h2><p>Review playthrough worlds, branch a timeline, or inspect saved co-save checkpoints.</p></div></div>
    <div class="card">
      <h2>Playthrough Worlds &amp; Active Context</h2>
      <div id="worlds-list" class="row"></div>
    </div>
    <div class="card">
      <h2>Save-Branched Timelines</h2>
      <div class="row" style="margin-bottom:10px">
        <input id="new-tl-label" placeholder="New branch label (e.g., Skingrad Run)" style="max-width:300px" />
        <button class="btn" onclick="createTimeline()">Branch Active Timeline</button>
      </div>
      <div id="timelines-list"></div>
    </div>
    <div class="card">
      <h2>Co-Save Checkpoints</h2>
      <div id="checkpoints-list"></div>
    </div>
  </section>

  <section id="tab-npcs" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_bravil_argonian" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">♙</span><div><h2>People of Cyrodiil</h2><p>Search canon residents and people you have met; inspect their remembered conversations, bios, relationships and permanent memories.</p></div></div>
    <div class="split">
      <div class="card">
        <h3>Cyrodiil NPCs (<span id="npc-total">0</span>)</h3>
        <div class="row" style="margin-bottom:8px">
          <button class="btn active" id="flt-all" onclick="setNpcFilter('all', this)">All</button>
          <button class="btn" id="flt-met" onclick="setNpcFilter('met', this)">Met in Game</button>
          <button class="btn" id="flt-nearby" onclick="setNpcFilter('nearby', this)">Nearby</button>
          <button class="btn" id="flt-bio" onclick="setNpcFilter('bio', this)">Notable &amp; Custom Bios</button>
        </div>
        <input id="npc-search" placeholder="Search name, town, faction, class, FormID…" oninput="searchNpcs(true)" />
        <div class="list" id="npc-list" style="margin-top:8px"></div>
        <div class="row" id="npc-pager" style="justify-content:space-between;margin-top:8px"></div>
      </div>
      <div class="card" id="npc-detail">
        <h2>Select an NPC</h2>
        <p class="muted">Select a met NPC, nearby local, or any canon character from your load order to view conversations, edit sticky bios, adjust disposition, or manage permanent memories.</p>
      </div>
    </div>
  </section>

  <section id="tab-world" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_dungeon_roots" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">⌖</span><div><h2>Quests &amp; World</h2><p>Steer the AI campaign, manage its quests and world knowledge, and review Cyrodiil's factions and recorded events.</p></div></div>
    <div class="grid">
      <div class="card">
        <h2>DM Game Director</h2>
        <label>DM Archetype</label>
        <select id="dm-archetype">
          <option value="balanced">Balanced Cyrodiil RP</option>
          <option value="intrigue">Imperial Intrigue &amp; Politics</option>
          <option value="mythic">Mythic Daedric Crisis</option>
          <option value="gritty">Gritty Realism &amp; Scarcity</option>
          <option value="tavern">Lighthearted Tavern &amp; Road Tales</option>
        </select>
        <label>Campaign Mood</label>
        <select id="dm-mood">
          <option value="immersive">Immersive</option>
          <option value="tense">Tense / Urgent</option>
          <option value="mysterious">Mysterious</option>
          <option value="heroic">Heroic</option>
          <option value="relaxed">Relaxed</option>
        </select>
        <label>Active Campaign Notes &amp; Story Threads (Injected into AI scenes)</label>
        <textarea id="dm-notes" placeholder="e.g., Imperial Watch is watching the Waterfront closely; Kvatch refugees need escort..."></textarea>
        <div class="row" style="margin-top:8px">
          <button class="btn" onclick="saveDmConfig()">Save DM Direction</button>
          <span id="dm-status" class="muted"></span>
        </div>
      </div>
      <div class="card">
        <h2>World Knowledge Override (<code>world_knowledge.txt</code>)</h2>
        <p class="muted">Start with <code>[on, add]</code>, <code>[on, replace]</code>, or <code>[off]</code>. Live-reloads immediately without restarting Oblivion.</p>
        <textarea id="wk-text" style="min-height:190px"></textarea>
        <div class="row" style="margin-top:8px">
          <button class="btn" onclick="saveWorldKnowledge()">Save World Knowledge</button>
          <span id="wk-status" class="muted"></span>
        </div>
      </div>
    </div>
    <div class="grid">
      <div class="card">
        <h2>Organic Quests</h2>
        <div class="row" style="margin-bottom:8px">
          <input id="nq-title" placeholder="Quest title…" style="flex:1" />
          <input id="nq-obj" placeholder="Objective…" style="flex:2" />
          <button class="btn" onclick="createQuest()">Add</button>
        </div>
        <div id="quests-list"></div>
      </div>
      <div class="card">
        <h2>Active Quest Rumors (<code>quest_events.toml</code>)</h2>
        <div id="rumors-list"><div class="muted">Waiting for live quest stages…</div></div>
      </div>
    </div>
    <div class="card">
      <h2>World Chronicle &amp; Player Legend</h2>
      <div class="row" style="margin-bottom:8px">
        <input id="new-leg-text" placeholder="Record new Player Legend deed…" style="flex:2" />
        <button class="btn" onclick="addLegend()">Add Deed</button>
      </div>
      <div class="row" style="margin-bottom:10px">
        <input id="new-chr-text" placeholder="Record new World Chronicle event…" style="flex:2" />
        <input id="new-chr-loc" placeholder="Location (e.g., Chorrol)" style="flex:1" />
        <button class="btn" onclick="addChronicle()">Add Chronicle</button>
      </div>
      <div id="chronicle-list"></div>
    </div>
    <div class="card">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <h2 style="margin:0">Cyrodiil Factions Directory (<span id="factions-count">0</span>)</h2>
        <label class="row" style="margin:0;cursor:pointer;gap:6px">
          <input type="checkbox" id="faction-all-toggle" style="width:auto" onchange="loadWorld()" />
          <span>Show all ESM factions</span>
        </label>
      </div>
      <input id="faction-search" placeholder="Filter factions by name, rank, or EditorID…" oninput="renderFactions()" style="margin-bottom:8px" />
      <div id="factions-list" style="max-height:300px;overflow-y:auto"></div>
    </div>
  </section>

  <section id="tab-settings" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_in_game_default" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">⚙</span><div><h2>Bridge &amp; Voice Settings</h2><p>Review local services, microphone and voice options, scene behavior and hotkeys. Changes apply through the existing bridge settings.</p></div></div>
    <div class="card">
      <h2>Bridge, Voice, Scene &amp; Hotkey Settings</h2>
      <div id="settings-form"></div>
      <div class="row" style="margin-top:12px">
        <button class="btn" onclick="saveSettings()">Save &amp; Apply Live</button>
        <span id="settings-status" class="muted"></span>
      </div>
    </div>
  </section>

  <section id="tab-diagnostics" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_skeleton_fort" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">⚠</span><div><h2>System &amp; Diagnostics</h2><p>Inspect recent bridge, plugin and voice logs when troubleshooting. These details stay on this computer.</p></div></div>
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <h2>Bridge, Plugin &amp; Voice Diagnostics</h2>
        <button class="btn" onclick="loadDiagnostics()">Refresh Diagnostics</button>
      </div>
      <div id="diag-summary" class="grid" style="margin-top:10px"></div>
      <h3>Recent Warnings &amp; Errors</h3>
      <pre id="diag-errors">Click Refresh Diagnostics to inspect.</pre>
      <h3>Bridge Log (<code>bridge.log</code>)</h3>
      <pre id="diag-bridge"></pre>
      <h3>xOBSE Plugin Log (<code>OblivionAIChat.log</code>)</h3>
      <pre id="diag-plugin"></pre>
      <h3>Voice &amp; Lip-Sync Log (<code>voice-service.log</code>)</h3>
      <pre id="diag-voice"></pre>
    </div>
  </section>

  <section id="tab-health" class="tab">
    <div class="tab-banner"><img class="page-art" src="/game-art?p=menus/loading/load_forest_priory" alt="" aria-hidden="true" loading="lazy" onerror="this.remove()"><span class="banner-mark">✓</span><div><h2>Archive Health Check</h2><p>Read-only checks for the Cyrodiil panel, memory ledger, model route, and voice services.</p></div></div>
    <div class="card"><button class="btn" onclick="loadHealth(true)">Run health check</button><div id="health-content" style="margin-top:12px"><div class="muted">No check run yet.</div></div></div>
  </section>
</main>
</div>
<script>
let lastStatusHash = '';
let lastStatus = null;
let npcFilter = 'all';
let selectedNpc = '';
let npcOffset = 0;
let npcItems = [];
let npcTotal = 0;
let npcSearchSeq = 0;
let worldFactions = [];
{ const probe = new Image(); probe.onerror = () => document.body.classList.add('no-art'); probe.src = '/game-art?p=menus/shared/shared_button_long_on&crop=0,0,170,37'; }
const SKILL_ART = s => 'menus/class/attributes/load_image_' + String(s).toLowerCase().replace(/ (?!to )/g, '_').replace('hand_to_hand', 'hand to hand') + '_small';
const OB_ART = (p, crop) => '/game-art?p=' + encodeURIComponent(p) + (crop ? '&crop=' + crop : '');
// City marker positions on menus50/map/world/cyrodiil_resized (cropped to 1024x835), in percent.
const OB_CITIES = [
  ['Imperial City', 55.7, 33.2, /imperial city|market district|talos plaza|elven gardens|waterfront|arboretum|arena district|temple district|palace|green emperor way|prison district/i],
  ['Bruma', 54.7, 12.0, /bruma|cloud ruler/i], ['Chorrol', 36.3, 25.4, /chorrol|weynon/i], ['Cheydinhal', 74.4, 26.3, /cheydinhal/i],
  ['Skingrad', 36.1, 48.4, /skingrad/i], ['Kvatch', 19.8, 51.7, /kvatch/i], ['Anvil', 10.3, 58.4, /anvil/i],
  ['Bravil', 63.0, 58.9, /bravil/i], ['Leyawiin', 68.8, 85.7, /leyawiin/i]];
const OB_ATTRS = ['Strength', 'Intelligence', 'Willpower', 'Agility', 'Speed', 'Endurance', 'Personality', 'Luck'];
const OB_SPECS = [['Combat', ['Armorer', 'Athletics', 'Blade', 'Block', 'Blunt', 'Hand to Hand', 'Heavy Armor']],
  ['Magic', ['Alchemy', 'Alteration', 'Conjuration', 'Destruction', 'Illusion', 'Mysticism', 'Restoration']],
  ['Stealth', ['Acrobatics', 'Light Armor', 'Marksman', 'Mercantile', 'Security', 'Sneak', 'Speechcraft']]];
const OB_SCHOOLS = [['Alteration', 'alteration_icons/shield_alteration'], ['Conjuration', 'conjuration_icons/dremora_conjuration'],
  ['Destruction', 'destruction_icons/fire_damage'], ['Illusion', 'illusion_icons/invisibility_illusion'],
  ['Mysticism', 'mysticism_icons/soul_trap_mysticism'], ['Restoration', 'restoration_icons/restore_restoration']];
const OB_CLASSES = new Set(['acrobat', 'agent', 'archer', 'assassin', 'barbarian', 'bard', 'battlemage', 'crusader', 'healer', 'knight', 'mage',
  'monk', 'nightblade', 'pilgrim', 'rogue', 'scout', 'sorcerer', 'spellsword', 'thief', 'warrior', 'witchhunter']);
const OB_GUILDS = [
  { name: 'Fighters Guild', re: /fighters guild/i, dir: 'fighters_guild_ranks_icons', pre: 'guild_fighters_', top: 'master',
    ranks: ['associate', 'apprentice', 'journeyman', 'swordsman', 'protector', 'defender', 'warder', 'guardian', 'champion', 'master'] },
  { name: 'Mages Guild', re: /mages guild/i, dir: 'mages_guild_ranks_icons', pre: 'guild_mages_', top: 'arch_mage',
    ranks: ['associate', 'apprentice', 'journeyman', 'evoker', 'conjurer', 'magician', 'warlock', 'wizard', 'master_wizard', 'arch_mage'] },
  { name: 'Thieves Guild', re: /thieves guild/i, dir: 'thieves_guild_ranks_icons', pre: 'guild_thieves_', top: 'gray_fox',
    ranks: ['pickpocket', 'footpad', 'bandit', 'prowler', 'cat_burglar', 'cat_shadowfoot', 'cat_master_thief', 'gray_fox'] },
  { name: 'Dark Brotherhood', re: /dark brotherhood/i, dir: 'dark_brotherhood_ranks_icons', pre: 'guild_dark_brotherhood_', top: 'listener',
    ranks: ['murderer', 'slayer', 'executioner', 'eliminator', 'assassin', 'silencer', 'speaker', 'listener'] },
  { name: 'The Arena', re: /arena/i, dir: 'arena_guild_ranks_icons', pre: 'guild_arena_', top: 'grand_champion',
    ranks: ['pit_dog', 'brawler', 'bloodletter', 'myrmidon', 'warrior', 'gladiator', 'hero', 'champion', 'grand_champion'] },
  { name: 'The Blades', re: /blades/i, misc: 'blades' },
  { name: 'Blackwood Company', re: /blackwood/i, misc: 'blackwood_company' },
  { name: 'Knights of the Thorn', re: /knights of the thorn/i, misc: 'knights_thorn' },
  { name: 'Knights of the White Stallion', re: /white stallion/i, misc: 'knights_white_stallion' },
  { name: 'Order of the Virtuous Blood', re: /virtuous blood/i, misc: 'order_virtuous_blood' },
  { name: 'Mythic Dawn', re: /mythic dawn/i, misc: 'mythic_dawn' },
  { name: 'Champion of Cyrodiil', re: /champion of cyrodiil/i, misc: 'champion_cyrodiil' }];
const OB_INITIALS = { a: '70x61', b: '60x61', c: '59x61', d: '80x61', e: '78x61', f: '59x61', g: '68x61', h: '62x62', i: '51x61', j: '60x61',
  k: '61x61', l: '61x61', m: '65x62', n: '63x62', o: '69x62', p: '59x62', q: '67x62', r: '73x62', s: '61x62', t: '52x61', u: '66x62',
  v: '63x62', w: '69x62', x: '69x62', y: '62x62', z: '66x62' };
const OB_KIT = { weapon: 'menus/icons/icon_inv_weapon_1', armor: 'menus/icons/icon_inv_armor_1', clothing: 'menus/icons/clothes/robemage/robemage',
  jewelry: 'menus/icons/clothes/amulet/amuletgold', light: 'menus/icons/lights/icontorch02', ammo: 'menus/icons/weapons/arrow' };

function obImg(p, crop, alt) { return `<img src="${OB_ART(p, crop)}" alt="${esc(alt || '')}" loading="lazy" onerror="this.remove()">`; }
function obNum(v) { return v == null || v === '' || isNaN(Number(v)) ? '—' : Math.round(Number(v)); }
function obPick(obj, name) {
  if (!obj) return undefined;
  if (name in obj) return obj[name];
  const k = Object.keys(obj).find(x => x.toLowerCase() === name.toLowerCase());
  return k ? obj[k] : undefined;
}
function obSet(id, html) {
  const el = document.getElementById(id);
  if (el && el._obHtml !== html) { el._obHtml = html; el.innerHTML = html; }
}
function obClassArt(cls) {
  const slug = String(cls || '').toLowerCase().replace(/[^a-z]/g, '');
  return OB_CLASSES.has(slug) ? ['menus/level_up/class_creation/class_creation_' + slug, '16,30,336,436'] : ['menus/loading/loading_symbol', '0,0,306,436'];
}
function obHeroSheet(p) {
  const has = !!(p.name || p.class_name || p.race);
  const art = obClassArt(p.class_name);
  const bar = (lbl, cur, base, cls) => `<div class="ob-vital"><span>${lbl}</span><div class="bar-wrap"><div class="bar-fill ${cls}" style="width:${has ? pct(Number(cur) || 0, Number(base) || 0) : 0}%"></div></div><b>${obNum(cur)} / ${obNum(base)}</b></div>`;
  return `<h3>The Hero at a Glance</h3><div class="ob-class">${obImg(art[0], art[1], p.class_name || '')}</div>
    <div class="ob-hero-name">${esc(p.name || 'The Traveler')}</div>
    <div class="ob-hero-line">${has ? `Level ${esc(obNum(p.level))} ${esc(p.race || '')} ${esc(p.class_name || '')}` : 'Load a save to read your hero'}</div>
    ${bar('Health', p.hp, p.base_hp, '')}${bar('Magicka', p.mp, p.base_mp, 'mp')}${bar('Fatigue', p.fp, p.base_fp, 'fp')}
    <div class="ob-coins"><div><b>${obNum(p.gold)}</b><span>Gold</span></div><div><b>${obNum(p.bounty)}</b><span>Bounty</span></div><div><b>${obNum(p.fame)}/${obNum(p.infamy)}</b><span>Fame / Infamy</span></div></div>`;
}
function obClassPlate(p) {
  const art = obClassArt(p.class_name);
  return `<h3>${esc(p.class_name || 'Class')}</h3><div class="ob-class tall">${obImg(art[0], art[1], p.class_name || '')}</div>
    <div class="ob-hero-name">${esc(p.name || 'The Traveler')}</div>
    <div class="ob-hero-line">${p.race ? `Level ${esc(obNum(p.level))} · ${esc(p.race)}${p.sex ? ' · ' + esc(p.sex) : ''}` : 'Waiting for a live player snapshot'}</div>`;
}
function attrMedallions(attrs) {
  return OB_ATTRS.map(a => `<div class="ob-attr">${obImg('menus/stats/stat_icon_large_' + a.toLowerCase(), '', a)}<b>${obNum(obPick(attrs, a))}</b><span>${a}</span></div>`).join('');
}
function skillCard(name, value) {
  const slug = name.toLowerCase() === 'hand to hand' ? 'hand to hand' : name.toLowerCase().replace(/ /g, '_');
  const v = Math.max(0, Math.min(100, Number(value) || 0));
  return `<div class="ob-skill"><div class="ob-skill-art">${obImg('menus/class/attributes/load_image_' + slug, '0,0,242,345', name)}<span class="ob-skill-val">${obNum(value)}</span></div>
    <span class="ob-skill-name">${esc(name)}</span><span class="skill-meter"><i style="width:${v}%"></i></span></div>`;
}
function skillCards(skills, only) {
  const specs = only ? [['', only]] : OB_SPECS;
  return specs.map(([spec, list]) => `<div class="ob-spec">${spec ? `<h4>${spec}</h4>` : ''}<div class="ob-cards">${list.map(n => skillCard(n, obPick(skills, n))).join('')}</div></div>`).join('');
}
function obGuildIcon(g, rankTitle, rankNo) {
  if (!g) return 'menus/stats/stat_fact_icon_nobility_1';
  if (g.misc) return 'menus/stats/misc_faction_icons/guild_miscellaneous_' + g.misc;
  const s = String(rankTitle || '').toLowerCase().replace(/[^a-z]+/g, '_').replace(/^_|_$/g, '');
  let r = s ? g.ranks.find(x => x === s || x.endsWith('_' + s)) : null;
  if (!r && rankNo != null && !isNaN(Number(rankNo))) r = g.ranks[Math.max(0, Math.min(g.ranks.length - 1, Number(rankNo)))];
  return `menus/stats/${g.dir}/${g.pre}${r || g.ranks[0]}`;
}
function obFactions(list) { return (list || []).map(f => typeof f === 'string' ? { name: f } : f); }
function guildRows(factions) {
  const list = obFactions(factions);
  if (!list.length) return '<div class="muted">No faction membership was reported.</div>';
  return `<div class="ob-guilds">${list.map(f => {
    const g = OB_GUILDS.find(x => x.re.test(f.name || ''));
    return `<div class="ob-guild">${obImg(obGuildIcon(g, f.rank_title, f.rank), '', f.name)}<div><b>${esc(f.name)}</b><span class="muted">${esc(f.rank_title || ('Rank ' + (f.rank ?? 0)))}</span></div></div>`;
  }).join('')}</div>`;
}
function guildWall(factions) {
  const list = obFactions(factions);
  return OB_GUILDS.map(g => {
    const m = list.find(f => g.re.test(f.name || ''));
    const icon = m ? obGuildIcon(g, m.rank_title, m.rank) : (g.misc ? obGuildIcon(g) : `menus/stats/${g.dir}/${g.pre}${g.top}`);
    return `<div class="ob-guild${m ? '' : ' off'}">${obImg(icon, '', g.name)}<div><b>${esc(g.name)}</b><span class="muted">${m ? esc(m.rank_title || 'Member') : 'Not yet joined'}</span></div></div>`;
  }).join('');
}
function wantedHtml(p) {
  const b = obNum(p.bounty);
  const meter = (lbl, v, cls) => `<div class="ob-fame"><span>${lbl}</span><div class="bar-wrap"><div class="bar-fill ${cls}" style="width:${Math.max(0, Math.min(100, Number(v) || 0))}%"></div></div><b>${obNum(v)}</b></div>`;
  return `<h3>${b ? 'Wanted by the Watch' : 'The Imperial Watch'}</h3>${obImg('menus/book/wantedposter', '0,0,512,690', 'Wanted poster')}
    <div class="ob-bounty">${b === '—' ? 'Bounty unknown' : b ? esc(b) + ' septims' : 'No price on your head'}</div>${meter('Fame', p.fame, 'fp')}${meter('Infamy', p.infamy, 'infamy')}`;
}
function obInitial(text) {
  const t = String(text || '').trim();
  const k = t.charAt(0).toLowerCase();
  const size = OB_INITIALS[k];
  if (!size) return esc(t);
  const [w, h] = size.split('x');
  return `<img class="ob-initial" src="${OB_ART('menus/book/fancy_font/' + k + '_' + size, '0,0,' + w + ',' + h)}" alt="${esc(t.charAt(0))}" onerror="this.replaceWith(document.createTextNode(this.alt))">${esc(t.slice(1))}`;
}
function deedsHtml(legend) {
  if (!legend.length) return '<div class="muted">No deeds recorded yet. The legend grows as Cyrodiil remembers what you do.</div>';
  return legend.map(l => `<div class="ob-deed">${obInitial(l.summary)}</div>`).join('');
}
function courierHtml(chronicle, legend) {
  const head = s => String(s || 'News').replace(/_/g, ' ');
  const stories = chronicle.map(c => `<div class="courier-story"><h4>${esc(head(c.event_type))}</h4><div class="dateline">${esc(c.location || 'Cyrodiil')}</div><p>${obInitial(c.summary)}</p><button class="btn danger" onclick="delChronicle(${Number(c.id)})">Strike from the record</button></div>`);
  const deeds = chronicle.length ? [] : legend.map(l => `<div class="courier-story"><h4>The Hero's Deeds</h4><div class="dateline">Heard in the taverns</div><p>${obInitial(l.summary)}</p></div>`);
  const all = stories.concat(deeds);
  return all.length ? `<div class="courier-cols">${all.join('')}</div>` : '<div class="muted" style="text-align:center">Quiet across Cyrodiil so far. The Courier has nothing to print.</div>';
}
function schoolsHtml(skills, spells) {
  const list = Array.isArray(spells) ? spells : [];
  return OB_SCHOOLS.map(([name, icon]) => {
    const n = list.filter(sp => sp.school === name).length;
    return `<div class="ob-school">${obImg('menus/icons/magic/' + icon, '', name)}<b>${obNum(obPick(skills, name))}</b><span>${name}</span><div class="muted">${n} spell${n === 1 ? '' : 's'} known</div></div>`;
  }).join('');
}
function schoolIcon(k) { const s = OB_SCHOOLS.find(x => x[0] === k); return s ? obImg('menus/icons/magic/' + s[1], '', '') : ''; }
function kitHtml(gear) {
  if (!gear.length) return '<div class="muted">No equipped items were reported.</div>';
  return `<div class="ob-kit">${gear.map(g => {
    const name = typeof g === 'string' ? g : g.name;
    const kind = typeof g === 'string' ? '' : String(g.kind || '');
    const slot = /ring|amulet|necklace/i.test(name) ? 'jewelry' : /torch/i.test(name) ? 'light' : /arrow/i.test(name) ? 'ammo'
      : OB_KIT[kind] ? kind : (/sword|axe|mace|bow|dagger|staff|hammer|blade|claymore|katana/i.test(name) ? 'weapon' : 'armor');
    const own = Array.isArray(packItems) ? packItems.find(i => i.name === name && i.icon) : null;
    return `<div class="ob-kit-item">${own ? packIcon(own, OB_KIT[slot]) : obImg(OB_KIT[slot], '', '')}<div><b>${esc(name)}</b><span class="muted">${esc(kind)}</span></div></div>`;
  }).join('')}</div>`;
}
const OB_PACK_GROUPS = [
  ['weapon', 'Weapons', 'menus/icons/icon_inv_weapon_1'], ['armor', 'Armor', 'menus/icons/icon_inv_armor_1'],
  ['clothing', 'Clothing', 'menus/icons/clothes/robemage/robemage'], ['jewelry', 'Rings & Amulets', 'menus/icons/clothes/amulet/amuletgold'],
  ['arrows', 'Arrows', 'menus/icons/weapons/arrow'], ['potion', 'Potions & Poisons', 'menus/icons/clutter/potions/iconpotion01'],
  ['ingredient', 'Ingredients', 'menus/icons/clutter/iconnirnroot'], ['book', 'Books & Scrolls', 'menus/icons/clutter/iconbook10'],
  ['soul gem', 'Soul Gems', 'menus/icons/clutter/soulgems/soulgem01'], ['sigil stone', 'Sigil Stones', 'menus/icons/clutter/iconsigilstone'],
  ['apparatus', 'Alchemy Apparatus', 'menus/icons/clutter/iconmortarpestle'], ['key', 'Keys', 'menus/icons/clutter/key/lockpick'],
  ['torch', 'Torches', 'menus/icons/lights/icontorch02'], ['misc', 'Miscellaneous', 'menus/icons/clutter/iconrepairhammer']];
let packItems = null;
let packMissing = false;
function packIcon(i, fallback) {
  const own = String(i.icon || '').replace(/\\/g, '/').replace(/\.dds$/i, '');
  if (!own) return obImg(fallback, '', '');
  return `<img src="${OB_ART('menus/icons/' + own)}" alt="" loading="lazy" data-fb="${OB_ART(fallback)}" onerror="if(this.dataset.fb){this.src=this.dataset.fb;this.dataset.fb='';}else{this.remove();}">`;
}
function renderPack() {
  const cnt = document.getElementById('pack-count');
  if (!Array.isArray(packItems) || packMissing) {
    if (cnt) cnt.textContent = '';
    obSet('pack-list', `<div class="muted">${packMissing ? 'Equipment was reported without pack entries. Carrying totals are unavailable.' : 'Waiting for a live player snapshot…'}</div>`);
    return;
  }
  const q = (document.getElementById('pack-filter')?.value || '').trim().toLowerCase();
  const items = packItems.filter(i => !q || String(i.name).toLowerCase().includes(q));
  const total = packItems.reduce((n, i) => n + (Number(i.count) || 0), 0);
  if (cnt) cnt.textContent = `(${packItems.length} kinds · ${total} reported items${packItems.length >= 250 ? ' · possibly partial' : ''})`;
  const known = new Set(OB_PACK_GROUPS.map(g => g[0]));
  const html = OB_PACK_GROUPS.map(([key, label, fallback]) => {
    const list = items.filter(i => (known.has(i.group) ? i.group : 'misc') === key)
      .sort((a, b) => (Number(!!b.equipped) - Number(!!a.equipped)) || String(a.name).localeCompare(String(b.name)));
    if (!list.length) return '';
    const worth = list.reduce((n, i) => n + (Number(i.value) || 0) * (Number(i.count) || 0), 0);
    return `<div class="ob-spec"><h4>${obImg(fallback, '', '')}${esc(label)} <span class="muted">(${list.length}${worth ? ' · ' + worth + ' gold' : ''})</span></h4><div class="ob-kit">${list.map(i => {
      const kind = i.kind && i.kind !== i.group ? i.kind : '';
      const meta = [kind, i.value ? Number(i.value) + ' gold' : '', i.equipped ? 'equipped' : ''].filter(Boolean).join(' · ');
      return `<div class="ob-kit-item${i.equipped ? ' worn' : ''}">${packIcon(i, fallback)}<div><b>${esc(i.name)}${Number(i.count) > 1 ? ` <span class="ob-qty">×${Number(i.count)}</span>` : ''}</b><span class="muted">${esc(meta)}</span></div></div>`;
    }).join('')}</div></div>`;
  }).join('');
  obSet('pack-list', html || `<div class="muted">${q ? 'Nothing in your pack matches that search.' : 'Your pack is empty.'}</div>`);
}
function renderArt(p) {
  p = p || {};
  const city = OB_CITIES.find(c => c[3].test(`${p.whereabouts || ''} ${p.cell || ''}`));
  const pin = document.getElementById('ob-pin');
  if (pin) {
    pin.hidden = !city;
    if (city) { pin.style.left = city[1] + '%'; pin.style.top = city[2] + '%'; document.getElementById('ob-pin-label').textContent = city[0]; }
  }
  const place = document.getElementById('ob-map-place');
  if (place) place.textContent = p.whereabouts || p.cell || 'Somewhere in Cyrodiil';
  const note = document.getElementById('ob-map-note');
  if (note) note.textContent = city ? 'Nearest walled city: ' + city[0] : (p.cell ? 'Out in the wilds, away from the walled cities' : 'Load a save to place your marker.');
  obSet('ob-sheet', obHeroSheet(p));
  obSet('character-plate', obClassPlate(p));
  obSet('character-attrs', attrMedallions(p.attributes || {}));
  obSet('magic-schools', schoolsHtml(p.skills || {}, p.spells));
  obSet('legend-wanted', wantedHtml(p));
  obSet('legend-guilds', guildWall(p.factions_detailed || p.factions || []));
  const d = document.getElementById('courier-date');
  if (d) d.textContent = 'Printed in the Imperial City' + (p.date_label ? ' · ' + p.date_label : '');
}
function artIcon(p) { return `<img class="ob-icon" src="/game-art?p=${encodeURIComponent(p)}" alt="" onerror="this.remove()" />`; }

function setConnectionState(ok, detail = '') {
  const banner = document.getElementById('connection-banner');
  const state = document.getElementById('refresh-state');
  document.body.classList.toggle('bridge-offline', !ok);
  if (ok) {
    if (banner) banner.classList.remove('show');
    if (state) state.textContent = 'Live • updated ' + new Date().toLocaleTimeString();
    return;
  }
  if (banner) banner.classList.add('show');
  const detailEl = document.getElementById('connection-detail');
  if (detailEl) detailEl.textContent = detail || 'The panel will retry automatically.';
  if (state) state.textContent = 'Offline • retrying';
}
function showConnectionError(err) {
  const msg = err && err.message ? err.message : 'Unable to reach the local bridge.';
  setConnectionState(false, msg);
}
async function api(path, opts = {}) {
  try {
    const res = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts });
    const raw = await res.text();
    let payload = {};
    try { payload = raw ? JSON.parse(raw) : {}; } catch (_) { throw new Error('The bridge returned invalid JSON.'); }
    if (!res.ok) throw new Error(payload.error || ('HTTP ' + res.status));
    setConnectionState(true);
    return payload;
  } catch (err) {
    showConnectionError(err);
    throw err;
  }
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function pct(cur, base) {
  if (!base || base <= 0) return 100;
  return Math.max(0, Math.min(100, Math.round((cur / base) * 100)));
}
/* ---------- Live map settings for Oblivion (true land colours on black, fire-gold ink) ---------- */
const MAPCFG = {
  tab: () => { const id = (document.querySelector('.tab.active') || {}).id; return id === 'tab-map' ? 'map' : id === 'tab-status' ? 'overview' : ''; }, open: null,
  cellSize: 4096, unitsPerMeter: 70, unitScale: 1, localSpan: 10500,
  markerIcon: t => '/game-art?p=' + encodeURIComponent('menus50/map/world/world_map_icon_' + (t || 'door')),
  doorIcon: '/game-art?p=' + encodeURIComponent('menus50/map/local/local_map_icon_door_inactive'),
  tintIcons: false, worldRelief: 1.0, font: '"Palatino Linotype", "Book Antiqua", Georgia, serif', tree: [70, 150, 62],
  tint: [214, 84, 52], hi: [255, 210, 142], soft: [236, 120, 76], edge: [246, 142, 70], ink: [8, 5, 9], rock: [138, 128, 122],
  ramp: [[30, 22, 30], [122, 96, 92], [226, 200, 176]], water: [18, 52, 78], void: [7, 5, 10],
  bg: '#07050a', dim: '#a99db4', neon: '#6cc4ff', bad: '#ff5f6d', label: '#ffe2b8', door: '#ffb27a',
  overviewCell: null, overviewSub: null, notInGame: 'Load a save in Oblivion',
  /* Sentient Map Engine theme: Cyrodiil's own texture colours at full strength on a black field (no paper mix). */
  magic: true, vivid: { k: 2.4, sat: 1.42 }, buildSat: 1.38,
  waterDeep: [8, 42, 86], waterShallow: [28, 138, 162], waterGlow: [130, 214, 255],
  /* No spell-light: no aura or drifting motes around the player, just a plain dark vignette. */
  fx: { blend: 'source-over', aura: ['rgba(0, 0, 0, 0)', 'rgba(0, 0, 0, 0)', 'rgba(0, 0, 0, 0)'],
    ring: 'rgba(255, 120, 60, 0.45)', rune: 'rgba(0, 0, 0, 0)', motes: ['0, 0, 0'],
    moteAlpha: 0, vignette: '6, 3, 8', vignetteAlpha: .45 },
};
/* ---------- Live map: world + local, drawn from the player's own load order ----------
   Data: /api/map (pose, actors, place, world view), /api/map/local (cell objects, doors, terrain),
   /api/map/terrain (world relief). The game sends the pose once a second; everything else is read from the
   active plugins, so modded lands, markers and interiors appear on their own. Per-game look: MAPCFG. */
const MAPV = { data:null, terrain:{}, terrainBusy:{}, local:null, localKey:'', fetchBusy:false, view:'local', follow:true, showAll:false,
  zoom:{world:0, local:1}, center:{world:null}, pin:null, from:null, at:0, icons:{}, raf:0, drag:null, hover:null,
  shapes:{}, shapeBusy:false, shapeAsk:-Infinity, localGen:0, shapeGen:0,
  azimuth:-.32, tilt:.74, floor:'current', localFit:0 };
const MAP_RGBA = (c, a) => 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + a + ')';
const MAP_ICON = t => MAPCFG.markerIcon(t);
const DOOR_ICON = MAPCFG.doorIcon;
const $m = id => document.getElementById(id);
const mapEsc = v => String(v == null ? '' : v).replace(/[&<>"']/g, c => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[c]));

const MAP_WATER_PARAM = -1.25;
const M2 = { view:'local', follow:true, zoom:{ world:1, local:1 }, center:{ world:null, local:null, space:'' },
  drag:null, img:null, imgKey:'', land:null, landKey:'', list:null, listKey:'', timer:0, bound:false, scale:1 };
const M2_GRADE = new Map();
function mapIcon(src) {
  if (!src) return { ready:false };
  if (MAPV.icons[src]) return MAPV.icons[src];
  const entry = { ready:false, canvas:null };
  MAPV.icons[src] = entry;
  const img = new Image();
  img.onload = () => {
    const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
    const g = c.getContext('2d'); g.drawImage(img, 0, 0);
    if (MAPCFG.tintIcons !== false) { g.globalCompositeOperation = 'source-in'; g.fillStyle = MAP_RGBA(MAPCFG.hi, 1); g.fillRect(0, 0, c.width, c.height); }
    entry.canvas = c; entry.ready = true; mapKick();
  };
  img.src = src;
  return entry;
}
function mapBearing(dx, dy) { const a = (Math.atan2(dx, dy) * 180 / Math.PI + 360) % 360; return ['N','NE','E','SE','S','SW','W','NW'][Math.round(a / 45) % 8]; }
function mapDist(d) {
  const m = d / MAPCFG.unitsPerMeter;
  return m >= 1000 ? (m / 1000).toFixed(1) + ' km' : Math.round(m) + ' m';
}

const MAP_API = '/api/map';
async function mapGet(url, binary) {  // quiet on purpose: the map page shows its own status line, not the panel-wide notice
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error('map ' + r.status);
  return binary ? r.arrayBuffer() : r.json();
}

async function mapFetch() {
  if (MAPV.fetchBusy) return;
  MAPV.fetchBusy = true;
  try {
    const data = await mapGet(MAP_API);
    MAPV.data = data;
    const p = data.pose;
    if (p && p.x != null) {
      const key = mapPoseKey(p), space = mapPoseSpace(key), before = MAPV.pin;
      if (!before || key !== before.key || p.x !== before.x || p.y !== before.y || (p.z || 0) !== before.z || (p.heading || 0) !== before.heading) {
        MAPV.from = before && space === mapPoseSpace(before.key) ? mapPinNow() : null;
        MAPV.pin = { x:p.x, y:p.y, z:p.z || 0, heading:p.heading || 0, key, interior:!!p.interior };
        MAPV.at = performance.now();
      }
      if (key !== MAPV.localKey && data.status?.state === 'ready') {
        const local = await mapGet(MAP_API + '/local');
        if (space !== MAPV.localSpace) {
          MAPV.floor = 'current';
          if ($m('map-floor')) $m('map-floor').dataset.floors = '';
        }
        MAPV.local = local; MAPV.localKey = key; MAPV.localSpace = space;
        MAPV.localGen++; MAPV.shapeAsk = -Infinity;
      }
    } else {
      MAPV.pin = MAPV.from = null;
      MAPV.local = null; MAPV.localKey = MAPV.localSpace = '';
    }
    mapShapesFetch();
    const w = data.world;
    if (w && w.world && !MAPV.terrain[w.world] && !MAPV.terrainBusy[w.world]) {
      MAPV.terrainBusy[w.world] = true;
      mapTerrain(w.world, w.terrain).catch(() => {}).finally(() => {
        MAPV.terrainBusy[w.world] = false; mapKick();
      });
    }
    mapPanels(); mapKick();
  } finally {
    MAPV.fetchBusy = false;
  }
}

async function mapShapesFetch(force = false) {
  const l = MAPV.local;
  if (!l || !l.objects || MAPV.shapeBusy || (!force && performance.now() - MAPV.shapeAsk < 900)) return;
  const want = [...new Set(l.objects.map(o => o[12]).filter(id => id != null && id >= 0 && !(id in MAPV.shapes)))];
  if (!want.length) return;
  MAPV.shapeBusy = true; MAPV.shapeAsk = performance.now();
  let pending = 0;
  try {
    for (let i = 0; i < want.length; i += 300) {
      const r = await mapGet(MAP_API + '/shapes?ids=' + want.slice(i, i + 300).join(','));
      pending = Math.max(pending, r.pending || 0);
      let changed = false;
      for (const [id, sh] of Object.entries(r.shapes || {})) {
        MAPV.shapes[id] = sh && sh.b && !(sh.m && sh.m.fx) ? mapShapeDecode(sh) : null;  /* fx: only light/fog/glow, never drawn */
        changed = true;
      }
      if (changed) MAPV.shapeGen++;
    }
    mapKick();
  } catch (e) { /* the boxes stay until the next try */ }
  finally {
    MAPV.shapeBusy = false;
    if (pending > 0 && MAPCFG.tab()) setTimeout(() => mapShapesFetch(true), 220);
  }
}

function mapPoseKey(p) {
  const size = MAPCFG.cellSize;
  return JSON.stringify(p.interior ? ['i', p.cell_id || p.cell_name || ''] :
    ['e', p.world_id || p.world_name || '', Math.floor(p.x / size), Math.floor(p.y / size)]);
}

function mapPoseSpace(key) { return JSON.stringify(JSON.parse(key).slice(0, 2)); }

function mapPinNow() {
  const a = MAPV.from, b = MAPV.pin;
  if (!b) return null;
  if (!a) return b;
  const t = Math.min(1, (performance.now() - MAPV.at) / 460);
  let dh = (b.heading - a.heading) % (Math.PI * 2);
  if (dh > Math.PI) dh -= Math.PI * 2;
  if (dh < -Math.PI) dh += Math.PI * 2;
  return { x:a.x + (b.x - a.x) * t, y:a.y + (b.y - a.y) * t, z:b.z,
    heading:a.heading + dh * t, interior:b.interior, moving:t < 1 };
}

async function mapTerrain(id, url) {
  const buffer = await mapGet(url || (MAP_API + '/terrain?w=' + encodeURIComponent(id)), true);
  const length = new DataView(buffer).getUint32(0, true);
  const hdr = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, 4, length)));
  const heightBytes = 2 * hdr.width * hdr.height;
  const entry = { hdr, heights:new Int16Array(buffer.slice(4 + length, 4 + length + heightBytes)) };
  const cg = hdr.color;
  if (cg && buffer.byteLength >= 4 + length + heightBytes + cg.width * cg.height * 3) {
    entry.colors = new Uint8Array(buffer, 4 + length + heightBytes, cg.width * cg.height * 3);
  }
  MAPV.terrain[id] = entry;
}

function mapKick() { if (!MAPV.raf) MAPV.raf = requestAnimationFrame(mapFrame); }

function mapFrame() {
  MAPV.raf = 0;
  if (MAPCFG.tab() === 'overview' && $m('ov-map2d')) return map2dFrame();
  const tab = MAPCFG.tab(), mini = tab === 'overview';
  const cv = $m(mini ? 'mini-map' : 'map-canvas');
  if ((!mini && tab !== 'map') || !cv || !cv.offsetParent) return;
  const { W, H, dpr } = mapSize(cv), g = cv.getContext('2d'), pin = mapPinNow();
  const ctx = mapEnsureGL(cv, W, H);
  const inside = (mini || MAPV.view !== 'world') && pin?.interior;
  const bg = inside ? mapInteriorBg() : MAPCFG.bg;
  if (ctx) {
    mapBeginGL(ctx, W, H, bg);
    g.clearRect(0, 0, W, H);
  } else {
    g.fillStyle = bg;
    g.fillRect(0, 0, W, H);
  }
  const status = MAPV.data?.status;
  if (status?.state !== 'ready') {
    mapMessage(g, W, H, dpr, status?.state === 'error' ? 'Map unavailable: ' + status.error : 'Reading your load order…');
    return;
  }
  if (!mini && MAPV.view === 'world') {
    if ($m('map-floor-label')) $m('map-floor-label').hidden = true;
    if ($m('map-noroofs')) $m('map-noroofs').hidden = true;
    mapDrawWorld3D(cv, ctx, g, W, H, dpr, pin);
  } else mapDrawLocal(cv, ctx, g, W, H, dpr, pin, mini);
  if (false && MAPCFG.magic && !mini && !inside) {
    if (!document.hidden) {
      g.save(); g.globalCompositeOperation = 'destination-over'; mapMotes(g, W, H, dpr); g.restore();
      clearTimeout(MAPV.magicTimer);
      MAPV.magicTimer = setTimeout(mapKick, 40);
    }
  }
  if (pin?.moving) mapKick();
}

function mapSize(canvas) {
  const rect = canvas.getBoundingClientRect();
  const cssW = Math.max(50, rect.width), cssH = Math.max(50, rect.height);
  const long = Math.max(cssW, cssH);
  let dpr = Math.max(window.devicePixelRatio || 1, 2);
  if (long > 240) dpr = Math.min(4, Math.max(dpr, 3840 / long));
  const W = Math.max(50, Math.round(cssW * dpr)), H = Math.max(50, Math.round(cssH * dpr));
  if (canvas.width !== W || canvas.height !== H) { canvas.width = W; canvas.height = H; }
  return { W, H, dpr };
}
function mapMessage(g, W, H, dpr, text) {
  g.fillStyle = MAPCFG.dim; g.font = (13 * dpr) + 'px ' + (MAPCFG.font || 'Consolas, monospace'); g.textAlign = 'center'; g.fillText(text, W / 2, H / 2); g.textAlign = 'left';
}

function mapArrow(g, x, y, heading, s, color, interior = false) {
  s *= 1.45;
  if (MAPCFG.magic && !interior) mapPlayerAura(g, x, y, s);
  g.save(); g.translate(x, y); g.rotate(heading);
  g.shadowColor = interior ? '#121212' : color; g.shadowBlur = (interior ? 3 : 14) * s;
  g.fillStyle = color; g.strokeStyle = MAP_RGBA(MAPCFG.ink, .95); g.lineWidth = 2.2 * s; g.lineJoin = 'round';
  g.beginPath(); g.moveTo(0, -12 * s); g.lineTo(8 * s, 9 * s); g.lineTo(0, 4.5 * s); g.lineTo(-8 * s, 9 * s); g.closePath(); g.stroke(); g.fill();
  g.restore();
  if (interior) return;
  const pulse = (performance.now() % 1600) / 1600;
  g.strokeStyle = MAP_RGBA(MAPCFG.hi, (0.55 * (1 - pulse)).toFixed(3)); g.lineWidth = 2 * s / 1.45;
  g.beginPath(); g.arc(x, y, (10 + 16 * pulse) * s / 1.2, 0, Math.PI * 2); g.stroke();
}

function mapLabel(g, text, x, y, dpr, color, size) {
  g.font = (size || 11) * dpr + 'px ' + (MAPCFG.font || 'Consolas, monospace');
  g.lineWidth = 3 * dpr; g.strokeStyle = MAP_RGBA(MAPCFG.ink, .9); g.strokeText(text, x, y);
  g.fillStyle = color || MAP_RGBA(MAPCFG.hi, 1); g.fillText(text, x, y);
}

function mapScale(g, W, H, dpr, unitsPerPx) {
  const steps = [5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000];
  const want = 120 * dpr * unitsPerPx / MAPCFG.unitsPerMeter;
  const m = steps.reduce((a, b) => Math.abs(b - want) < Math.abs(a - want) ? b : a, steps[0]);
  const px = m * MAPCFG.unitsPerMeter / unitsPerPx, x = 18 * dpr, y = H - 18 * dpr;
  g.strokeStyle = MAP_RGBA(MAPCFG.hi, 1); g.lineWidth = 2 * dpr; g.beginPath(); g.moveTo(x, y - 5 * dpr); g.lineTo(x, y); g.lineTo(x + px, y); g.lineTo(x + px, y - 5 * dpr); g.stroke();
  mapLabel(g, m >= 1000 ? (m / 1000) + ' km' : m + ' m', x + 4 * dpr, y - 8 * dpr, dpr, MAP_RGBA(MAPCFG.hi, 1), 10);
}

/* Hardware-accelerated WebGL2 3D renderer shared by World and Local maps. */
function mapColorNorm(c) {
  return [c[0] / 255, c[1] / 255, c[2] / 255];
}

function mapParseBg(hex) {
  const s = String(hex || '#111111').replace('#', '');
  const full = s.length === 3 ? s.replace(/./g, c => c + c) : s.padEnd(6, '0');
  const n = parseInt(full.slice(0, 6), 16) || 0;
  return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

function mapEnsureGL(hudCanvas, W, H) {
  let glCanvas = hudCanvas._glCanvas;
  if (!glCanvas || !glCanvas.isConnected) {
    glCanvas = document.createElement('canvas');
    glCanvas.className = 'map-gl';
    glCanvas.setAttribute('aria-hidden', 'true');
    hudCanvas.parentElement.insertBefore(glCanvas, hudCanvas);
    if (getComputedStyle(glCanvas).position === 'static') {
      glCanvas.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block;pointer-events:none;';
    }
    glCanvas.addEventListener('webglcontextlost', ev => {
      ev.preventDefault();
      if (hudCanvas._gl) hudCanvas._gl.lost = true;
      hudCanvas._gl = null;
    });
    hudCanvas._glCanvas = glCanvas;
    hudCanvas._gl = null;
  }
  if (glCanvas.width !== W || glCanvas.height !== H) {
    glCanvas.width = W;
    glCanvas.height = H;
  }
  let ctx = hudCanvas._gl;
  if (ctx) return ctx;

  const opts = { antialias:true, alpha:false, depth:true, preserveDrawingBuffer:true, powerPreference:'high-performance' };
  let gl = glCanvas.getContext('webgl2', opts), isGL2 = Boolean(gl);
  if (!gl) gl = glCanvas.getContext('webgl', opts) || glCanvas.getContext('experimental-webgl', opts);
  if (!gl) return null;

  const extDeriv = isGL2 || gl.getExtension('OES_standard_derivatives');
  const extUint = isGL2 || gl.getExtension('OES_element_index_uint');

  const vMesh = isGL2 ? `#version 300 es
    in vec3 aPos;
    in vec3 aNorm;
    in vec4 aCol;
    in float aParam;
    in vec2 aUV;
    uniform mat4 uMVP;
    uniform vec3 uOrigin;
    uniform mat4 uShadowMVP;
    uniform vec3 uShadowOrigin;
    uniform float uShadowPush;
    out vec3 vNorm;
    out vec4 vCol;
    out float vParam;
    out vec2 vWorldXY;
    out vec3 vWorld;
    out vec4 vShadow;
    out vec2 vUV;
    void main() {
      vShadow = uShadowMVP * vec4(aPos + aNorm * uShadowPush - uShadowOrigin, 1.0);
      vNorm = aNorm;
      vCol = aCol;
      vParam = aParam;
      vUV = aUV;
      vWorld = aPos;
      vWorldXY = aPos.xy;
      gl_Position = uMVP * vec4(aPos - uOrigin, 1.0);
    }` : `
    attribute vec3 aPos;
    attribute vec3 aNorm;
    attribute vec4 aCol;
    attribute float aParam;
    attribute vec2 aUV;
    uniform mat4 uMVP;
    uniform vec3 uOrigin;
    uniform mat4 uShadowMVP;
    uniform vec3 uShadowOrigin;
    uniform float uShadowPush;
    varying vec3 vNorm;
    varying vec4 vCol;
    varying float vParam;
    varying vec2 vWorldXY;
    varying vec3 vWorld;
    varying vec4 vShadow;
    varying vec2 vUV;
    void main() {
      vShadow = uShadowMVP * vec4(aPos + aNorm * uShadowPush - uShadowOrigin, 1.0);
      vNorm = aNorm;
      vCol = aCol;
      vParam = aParam;
      vUV = aUV;
      vWorld = aPos;
      vWorldXY = aPos.xy;
      gl_Position = uMVP * vec4(aPos - uOrigin, 1.0);
    }`;

  const derivFn = extDeriv ? `
    float contourAmt(float val, float stepSize) {
      float s = val / stepSize;
      float d = abs(fract(s - 0.5) - 0.5) / max(fwidth(s), 1e-4);
      return 1.0 - smoothstep(0.0, 1.3, d);
    }
    float gridAmt(vec2 xy, float stepSize) {
      vec2 g = xy / stepSize;
      vec2 d = abs(fract(g - 0.5) - 0.5) / max(fwidth(g), vec2(1e-4));
      return 1.0 - smoothstep(0.0, 1.25, min(d.x, d.y));
    }` : `
    float contourAmt(float val, float stepSize) { return 0.0; }
    float gridAmt(vec2 xy, float stepSize) { return 0.0; }`;

  const normalFn = extDeriv ? `
    vec3 shadeNormal(vec3 n, vec2 uv) {
      if (uNormalOn < 0.5) return n;
      vec3 dp1 = dFdx(vWorld);
      vec3 dp2 = dFdy(vWorld);
      vec2 duv1 = dFdx(uv);
      vec2 duv2 = dFdy(uv);
      float det = duv1.x * duv2.y - duv1.y * duv2.x;
      if (abs(det) < 1e-10) return n;
      vec3 tangent = (dp1 * duv2.y - dp2 * duv1.y) * sign(det);
      tangent -= n * dot(n, tangent);
      float tangentLength = length(tangent);
      if (tangentLength < 1e-5) return n;
      tangent /= tangentLength;
      vec3 alongV = (dp2 * duv1.x - dp1 * duv2.x) * sign(det);
      vec3 bitangent = cross(n, tangent);
      bitangent *= dot(bitangent, alongV) < 0.0 ? -1.0 : 1.0;
      vec3 ts = ${isGL2 ? 'texture' : 'texture2D'}(uNormal, uv).xyz * 2.0 - 1.0;
      return normalize(tangent * ts.x + bitangent * ts.y + n * ts.z);
    }` : `
    vec3 shadeNormal(vec3 n, vec2 uv) { return n; }`;

  const fMesh = (isGL2 ? `#version 300 es
    precision highp float;
    in vec3 vNorm;
    in vec4 vCol;
    in float vParam;
    in vec2 vWorldXY;
    in vec3 vWorld;
    in vec4 vShadow;
    in vec2 vUV;
    out vec4 fragColor;` : `${extDeriv ? '#extension GL_OES_standard_derivatives : enable\n' : ''}
    precision highp float;
    varying vec3 vNorm;
    varying vec4 vCol;
    varying float vParam;
    varying vec2 vWorldXY;
    varying vec3 vWorld;
    varying vec4 vShadow;
    varying vec2 vUV;`) + `
    uniform sampler2D uShadow;
    uniform float uShadowOn;
    uniform float uShadowTexel;
    uniform float uShadowBias;
    float shadowDepth(vec2 p) {
      return dot(${isGL2 ? 'texture' : 'texture2D'}(uShadow, p), vec4(1.0, 1.0 / 255.0, 1.0 / 65025.0, 1.0 / 16581375.0));
    }
    float shadowLit() {
      if (uShadowOn < 0.5) return 1.0;
      vec3 s = vShadow.xyz / vShadow.w * 0.5 + 0.5;
      if (s.x <= 0.0 || s.x >= 1.0 || s.y <= 0.0 || s.y >= 1.0 || s.z >= 1.0) return 1.0;
      float d = s.z - uShadowBias, t = uShadowTexel;
      float lit = step(d, shadowDepth(s.xy + vec2(-0.5, -0.5) * t)) + step(d, shadowDepth(s.xy + vec2(0.5, -0.5) * t))
                + step(d, shadowDepth(s.xy + vec2(-0.5, 0.5) * t)) + step(d, shadowDepth(s.xy + vec2(0.5, 0.5) * t));
      return lit * 0.25;
    }
    uniform vec2 uFadeCenter;
    uniform vec2 uFadeHalf;
    uniform vec3 uBg;
    uniform float uContourStep;
    uniform vec4 uContourCol;
    uniform float uGridStep;
    uniform vec4 uGridCol;
    uniform float uAlphaMul;
    uniform float uTime;
    uniform float uMagic;
    uniform float uInterior;
    uniform float uWaveScale;
    uniform sampler2D uAlbedo;
    uniform float uAlbedoOn;
    uniform sampler2D uNormal;
    uniform float uNormalOn;
    uniform sampler2D uGround;
    uniform float uGroundOn;
    uniform vec2 uGroundOrigin;
    uniform vec2 uGroundSpan;
    uniform sampler2D uGroundDetail;
    uniform float uGroundDetailOn;
    uniform vec2 uGroundDetailOrigin;
    uniform vec2 uGroundDetailSpan;
    uniform vec3 uSunCol;
    uniform vec3 uSkyCol;
    uniform vec3 uFillCol;
    ${derivFn}
    ${normalFn}
    void main() {
      vec3 n = normalize(vNorm);
      vec2 tuv = vUV;
      vec3 albedo = vCol.rgb;
      if (uAlbedoOn > 0.5) {
        vec4 surf = ${isGL2 ? 'texture' : 'texture2D'}(uAlbedo, tuv);
        if (surf.a < 1.0 / 255.0) discard;
        albedo = surf.rgb * vCol.a;
      }
      n = shadeNormal(n, tuv);
      float nd = dot(n, normalize(vec3(0.54, 0.44, 0.72)));
      float ndl = clamp(nd, 0.0, 1.0);
      float shade = mix(0.62, 1.0, shadowLit());
      float groundMapped = 0.0;
      bool groundSurface = abs(vParam + 1.0) > 0.0001 && abs(vParam + 1.25) > 0.0001;
      if (groundSurface) {
        if (uGroundOn > 0.5) {
          vec2 uv = (vWorldXY - uGroundOrigin) / uGroundSpan;
          albedo = ${isGL2 ? 'texture' : 'texture2D'}(uGround, uv).rgb;
          groundMapped = 1.0;
        }
        if (uGroundDetailOn > 0.5) {
          vec2 uv = (vWorldXY - uGroundDetailOrigin) / uGroundDetailSpan;
          if (all(greaterThanEqual(uv, vec2(0.0))) && all(lessThan(uv, vec2(1.0)))) {
            vec4 detail = ${isGL2 ? 'texture' : 'texture2D'}(uGroundDetail, uv);
            albedo = albedo * (1.0 - detail.a) + detail.rgb;
            groundMapped = max(groundMapped, detail.a);
          }
        }
      }
      vec3 lit = albedo * (0.72 + 0.5 * ndl * shade);
      vec3 rgb = lit;
      if (uInterior > 0.5) {
        rgb = albedo * (0.8 + 0.42 * ndl * shade);
      } else {
        float wet = 1.0 - smoothstep(0.0, 0.1, abs(vParam + 1.25));
        if (wet > 0.0) {
          vec2 p = vWorldXY * uWaveScale;
          float t = uTime;
          float w1 = sin(p.x * 0.23 + t * 0.9) * sin(p.y * 0.19 - t * 0.7);
          float glint = smoothstep(0.55, 1.0, w1);
          rgb = mix(rgb, albedo * (0.75 + 0.35 * ndl * shade) + vec3(0.45, 0.55, 0.62) * glint * 0.35, wet);
        }
      }
      if (uContourStep > 0.0 && vParam >= 0.0 && groundMapped < 1.0) {
        rgb = mix(rgb, uContourCol.rgb, contourAmt(vParam, uContourStep) * uContourCol.a * (1.0 - groundMapped));
      }
      if (uGridStep > 0.0 && vParam < -1.5) {
        rgb = mix(rgb, uGridCol.rgb, gridAmt(vWorldXY, uGridStep) * uGridCol.a);
      }
      if (uFadeHalf.x > 0.0) {
        vec2 q = abs(vWorldXY - uFadeCenter) / uFadeHalf;
        float edge = max(q.x, q.y);
        rgb = mix(rgb, uBg, smoothstep(0.68, 0.98, edge));
      }
      vec4 outCol = vec4(rgb, (uAlbedoOn > 0.5 ? 1.0 : vCol.a) * uAlphaMul);
      ${isGL2 ? 'fragColor = outCol;' : 'gl_FragColor = outCol;'}
    }`;

  const vLine = isGL2 ? `#version 300 es
    in vec3 aPos;
    in vec4 aCol;
    uniform mat4 uMVP;
    uniform vec3 uOrigin;
    uniform float uDepthBias;
    out vec4 vCol;
    out vec2 vWorldXY;
    void main() {
      vCol = aCol;
      vWorldXY = aPos.xy;
      vec4 p = uMVP * vec4(aPos - uOrigin, 1.0);
      p.z -= uDepthBias * p.w;
      gl_Position = p;
    }` : `
    attribute vec3 aPos;
    attribute vec4 aCol;
    uniform mat4 uMVP;
    uniform vec3 uOrigin;
    uniform float uDepthBias;
    varying vec4 vCol;
    varying vec2 vWorldXY;
    void main() {
      vCol = aCol;
      vWorldXY = aPos.xy;
      vec4 p = uMVP * vec4(aPos - uOrigin, 1.0);
      p.z -= uDepthBias * p.w;
      gl_Position = p;
    }`;

  const fLine = (isGL2 ? `#version 300 es
    precision highp float;
    in vec4 vCol;
    in vec2 vWorldXY;
    out vec4 fragColor;` : `
    precision highp float;
    varying vec4 vCol;
    varying vec2 vWorldXY;`) + `
    uniform vec2 uFadeCenter;
    uniform vec2 uFadeHalf;
    uniform vec3 uBg;
    uniform float uAlphaMul;
    void main() {
      float a = vCol.a * uAlphaMul;
      if (uFadeHalf.x > 0.0) {
        vec2 q = abs(vWorldXY - uFadeCenter) / uFadeHalf;
        a *= 1.0 - smoothstep(0.68, 0.98, max(q.x, q.y));
      }
      vec4 outCol = vec4(vCol.rgb, a);
      ${isGL2 ? 'fragColor = outCol;' : 'gl_FragColor = outCol;'}
    }`;

  const compile = (type, src) => {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(sh) || 'shader error');
    return sh;
  };
  const link = (vs, fs, attribs, uniforms) => {
    const p = gl.createProgram();
    gl.attachShader(p, compile(gl.VERTEX_SHADER, vs));
    gl.attachShader(p, compile(gl.FRAGMENT_SHADER, fs));
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p) || 'program error');
    const a = {}, u = {};
    for (const k of attribs) a[k] = gl.getAttribLocation(p, k);
    for (const k of uniforms) u[k] = gl.getUniformLocation(p, k);
    return { p, a, u };
  };

  ctx = {
    gl, isGL2, extUint,
    mesh: link(vMesh, fMesh, ['aPos', 'aNorm', 'aCol', 'aParam', 'aUV'],
      ['uMVP', 'uOrigin', 'uFadeCenter', 'uFadeHalf', 'uBg', 'uContourStep', 'uContourCol', 'uGridStep', 'uGridCol', 'uAlphaMul', 'uTime', 'uMagic', 'uInterior', 'uWaveScale', 'uSunCol', 'uSkyCol', 'uFillCol',
       'uShadowMVP', 'uShadowOrigin', 'uShadowPush', 'uShadow', 'uShadowOn', 'uShadowTexel', 'uShadowBias',
       'uGround', 'uGroundOn', 'uGroundOrigin', 'uGroundSpan', 'uGroundDetail', 'uGroundDetailOn', 'uGroundDetailOrigin', 'uGroundDetailSpan',
       'uAlbedo', 'uAlbedoOn', 'uNormal', 'uNormalOn']),
    line: link(vLine, fLine, ['aPos', 'aCol'],
      ['uMVP', 'uOrigin', 'uDepthBias', 'uFadeCenter', 'uFadeHalf', 'uBg', 'uAlphaMul']),
  };
  try {
    ctx.shadow = link(`attribute vec3 aPos;
      attribute vec2 aUV;
      uniform mat4 uMVP;
      uniform vec3 uOrigin;
      varying vec2 vUV;
      void main() {
        vUV = aUV;
        gl_Position = uMVP * vec4(aPos - uOrigin, 1.0);
      }`, `precision highp float;
      varying vec2 vUV;
      uniform sampler2D uAlbedo;
      uniform float uAlbedoOn;
      void main() {
        if (uAlbedoOn > 0.5 && texture2D(uAlbedo, vUV).a < 1.0 / 255.0) discard;
        vec4 e = fract(gl_FragCoord.z * vec4(1.0, 255.0, 65025.0, 16581375.0));
        gl_FragColor = e - e.yzww * vec4(1.0 / 255.0, 1.0 / 255.0, 1.0 / 255.0, 0.0);
      }`, ['aPos', 'aUV'], ['uMVP', 'uOrigin', 'uAlbedo', 'uAlbedoOn']);
  } catch (e) {
    ctx.shadow = null;                                   /* no shadows on this GPU: the map still draws, unshadowed */
  }
  hudCanvas._gl = ctx;
  return ctx;
}

function mapGLMeshBuilder() {
  const verts = [], idx = [];
  let vCount = 0;
  const addVert = (x, y, z, nx, ny, nz, r, g, b, a, param, u = 0, v = 0) => {
    verts.push(x, y, z, nx, ny, nz, r, g, b, a, param, u, v);
    return vCount++;
  };
  const addTri = (p0, p1, p2, nx, ny, nz, col, a, param) => {
    if (nx == null) {
      const ux = p1[0] - p0[0], uy = p1[1] - p0[1], uz = p1[2] - p0[2];
      const vx = p2[0] - p0[0], vy = p2[1] - p0[1], vz = p2[2] - p0[2];
      nx = uy * vz - uz * vy; ny = uz * vx - ux * vz; nz = ux * vy - uy * vx;
      const len = Math.hypot(nx, ny, nz) || 1;
      nx /= len; ny /= len; nz /= len;
    }
    const i0 = addVert(p0[0], p0[1], p0[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    const i1 = addVert(p1[0], p1[1], p1[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    const i2 = addVert(p2[0], p2[1], p2[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    idx.push(i0, i1, i2);
  };
  const addQuad = (p0, p1, p2, p3, nx, ny, nz, col, a, param) => {
    if (nx == null) {
      const ux = p1[0] - p0[0], uy = p1[1] - p0[1], uz = p1[2] - p0[2];
      const vx = p2[0] - p0[0], vy = p2[1] - p0[1], vz = p2[2] - p0[2];
      nx = uy * vz - uz * vy; ny = uz * vx - ux * vz; nz = ux * vy - uy * vx;
      const len = Math.hypot(nx, ny, nz) || 1;
      nx /= len; ny /= len; nz /= len;
    }
    const i0 = addVert(p0[0], p0[1], p0[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    const i1 = addVert(p1[0], p1[1], p1[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    const i2 = addVert(p2[0], p2[1], p2[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    const i3 = addVert(p3[0], p3[1], p3[2], nx, ny, nz, col[0], col[1], col[2], a, param);
    idx.push(i0, i1, i2, i0, i2, i3);
  };
  const upload = ctx => {
    if (!idx.length) return null;
    const gl = ctx.gl;
    const stride = 13 * Float32Array.BYTES_PER_ELEMENT;
    const vbo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    const useUint = ctx.isGL2 || ctx.extUint;
    if (!useUint && vCount > 65536) {
      // WebGL 1 without 32-bit indices can still draw the full mesh as a triangle stream.
      const stream = new Float32Array(idx.length * 13);
      for (let i = 0; i < idx.length; i++) {
        const from = idx[i] * 13;
        for (let j = 0; j < 13; j++) stream[i * 13 + j] = verts[from + j];
      }
      gl.bufferData(gl.ARRAY_BUFFER, stream, gl.STATIC_DRAW);
      return { vbo, ibo:null, count:idx.length, stride };
    }
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(verts), gl.STATIC_DRAW);
    const ibo = gl.createBuffer();
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ibo);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, useUint ? new Uint32Array(idx) : new Uint16Array(idx), gl.STATIC_DRAW);
    return { vbo, ibo, count: idx.length, idxType: useUint ? gl.UNSIGNED_INT : gl.UNSIGNED_SHORT, stride };
  };
  return { verts, idx, addVert, addTri, addQuad, upload };
}

function mapGLLineBuilder() {
  const verts = [];
  const addSeg = (p0, p1, col, a) => {
    verts.push(p0[0], p0[1], p0[2], col[0], col[1], col[2], a, p1[0], p1[1], p1[2], col[0], col[1], col[2], a);
  };
  const addRect = (p0, p1, p2, p3, col, a) => {
    addSeg(p0, p1, col, a); addSeg(p1, p2, col, a); addSeg(p2, p3, col, a); addSeg(p3, p0, col, a);
  };
  const upload = ctx => {
    if (!verts.length) return null;
    const gl = ctx.gl;
    const vbo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(verts), gl.STATIC_DRAW);
    return { vbo, count: verts.length / 7 };
  };
  return { verts, addSeg, addRect, upload };
}

function mapGLDispose(ctx, gpu) {
  if (!ctx || !gpu) return;
  const gl = ctx.gl;
  if (ctx._shadowOwner === gpu) ctx._shadowOwner = null;
  const dispose = item => {
    if (!item) return;
    if (item.vbo) gl.deleteBuffer(item.vbo);
    if (item.ibo) gl.deleteBuffer(item.ibo);
    if (item.tex && !Array.isArray(item.tex)) gl.deleteTexture(item.tex);
  };
  for (const item of Object.values(gpu)) {
    if (Array.isArray(item)) item.forEach(dispose);
    else dispose(item);
  }
}

function mapGLBindMesh(ctx, buf, cam, opts = {}) {
  if (!buf) return;
  const gl = ctx.gl, { p, a, u } = ctx.mesh;
  gl.useProgram(p);
  gl.bindBuffer(gl.ARRAY_BUFFER, buf.vbo);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, buf.ibo);
  const { stride } = buf;
  gl.enableVertexAttribArray(a.aPos); gl.vertexAttribPointer(a.aPos, 3, gl.FLOAT, false, stride, 0);
  gl.enableVertexAttribArray(a.aNorm); gl.vertexAttribPointer(a.aNorm, 3, gl.FLOAT, false, stride, 12);
  gl.enableVertexAttribArray(a.aCol); gl.vertexAttribPointer(a.aCol, 4, gl.FLOAT, false, stride, 24);
  gl.enableVertexAttribArray(a.aParam); gl.vertexAttribPointer(a.aParam, 1, gl.FLOAT, false, stride, 40);
  if (a.aUV >= 0) { gl.enableVertexAttribArray(a.aUV); gl.vertexAttribPointer(a.aUV, 2, gl.FLOAT, false, stride, 44); }
  gl.uniformMatrix4fv(u.uMVP, false, cam.mvp);
  gl.uniform3fv(u.uOrigin, cam.origin);
  gl.uniform2fv(u.uFadeCenter, opts.fadeCenter || [0, 0]);
  gl.uniform2fv(u.uFadeHalf, opts.fadeHalf || [0, 0]);
  gl.uniform3fv(u.uBg, opts.bg || [0, 0, 0]);
  gl.uniform1f(u.uContourStep, opts.contourStep || 0);
  gl.uniform4fv(u.uContourCol, opts.contourCol || [0, 0, 0, 0]);
  gl.uniform1f(u.uGridStep, opts.gridStep || 0);
  gl.uniform4fv(u.uGridCol, opts.gridCol || [0, 0, 0, 0]);
  gl.uniform1f(u.uAlphaMul, opts.alphaMul ?? 1.0);
  gl.uniform1f(u.uTime, (performance.now() / 1000) % 3600);
  gl.uniform1f(u.uMagic, MAPCFG.magic ? 1 : 0);
  gl.uniform1f(u.uInterior, opts.interior ? 1 : 0);
  gl.uniform1f(u.uWaveScale, opts.waveScale || 1);
  const light = mapLight();
  gl.uniform3fv(u.uSunCol, light.sun);
  gl.uniform3fv(u.uSkyCol, light.sky);
  gl.uniform3fv(u.uFillCol, light.fill);
  const sh = opts.shadow;
  gl.uniform1f(u.uShadowOn, sh && ctx._shadowTex ? 1 : 0);
  if (sh && ctx._shadowTex) {
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, ctx._shadowTex);
    gl.uniform1i(u.uShadow, 1);
    gl.activeTexture(gl.TEXTURE0);
    gl.uniformMatrix4fv(u.uShadowMVP, false, sh.mvp);
    gl.uniform3fv(u.uShadowOrigin, sh.origin);
    gl.uniform1f(u.uShadowPush, sh.push);
    gl.uniform1f(u.uShadowTexel, sh.texel);
    gl.uniform1f(u.uShadowBias, sh.bias);
  } else {
    gl.uniformMatrix4fv(u.uShadowMVP, false, MAPV._noShadow ||= new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]));
    gl.uniform3fv(u.uShadowOrigin, [0, 0, 0]);
    gl.uniform1f(u.uShadowPush, 0);
  }
  const ground = opts.ground;
  gl.uniform1f(u.uGroundOn, ground ? 1 : 0);
  gl.uniform2fv(u.uGroundOrigin, ground ? ground.origin : [0, 0]);
  gl.uniform2fv(u.uGroundSpan, ground ? ground.span : [1, 1]);
  if (ground) {
    gl.activeTexture(gl.TEXTURE2);
    gl.bindTexture(gl.TEXTURE_2D, ground.tex);
    gl.uniform1i(u.uGround, 2);
    gl.activeTexture(gl.TEXTURE0);
  }
  const groundDetail = opts.groundDetail;
  gl.uniform1f(u.uGroundDetailOn, groundDetail ? 1 : 0);
  if (groundDetail) {
    gl.uniform2fv(u.uGroundDetailOrigin, groundDetail.origin);
    gl.uniform2fv(u.uGroundDetailSpan, groundDetail.span);
    gl.activeTexture(gl.TEXTURE5);
    gl.bindTexture(gl.TEXTURE_2D, groundDetail.tex);
    gl.uniform1i(u.uGroundDetail, 5);
    gl.activeTexture(gl.TEXTURE0);
  }
  const albedo = opts.albedo;
  gl.uniform1f(u.uAlbedoOn, albedo ? 1 : 0);
  if (albedo) {
    gl.activeTexture(gl.TEXTURE3);
    gl.bindTexture(gl.TEXTURE_2D, albedo);
    gl.uniform1i(u.uAlbedo, 3);
    gl.activeTexture(gl.TEXTURE0);
  }
  const normal = opts.normal;
  gl.uniform1f(u.uNormalOn, normal ? 1 : 0);
  if (normal) {
    gl.activeTexture(gl.TEXTURE4);
    gl.bindTexture(gl.TEXTURE_2D, normal);
    gl.uniform1i(u.uNormal, 4);
    gl.activeTexture(gl.TEXTURE0);
  }
  if (buf.ibo) gl.drawElements(gl.TRIANGLES, buf.count, buf.idxType, 0);
  else gl.drawArrays(gl.TRIANGLES, 0, buf.count);
}

function mapGLBindLines(ctx, buf, cam, opts = {}) {
  if (!buf) return;
  const gl = ctx.gl, { p, a, u } = ctx.line;
  gl.useProgram(p);
  gl.bindBuffer(gl.ARRAY_BUFFER, buf.vbo);
  const stride = 28;
  gl.enableVertexAttribArray(a.aPos); gl.vertexAttribPointer(a.aPos, 3, gl.FLOAT, false, stride, 0);
  gl.enableVertexAttribArray(a.aCol); gl.vertexAttribPointer(a.aCol, 4, gl.FLOAT, false, stride, 12);
  gl.uniformMatrix4fv(u.uMVP, false, cam.mvp);
  gl.uniform3fv(u.uOrigin, cam.origin);
  gl.uniform1f(u.uDepthBias, opts.depthBias ?? 0.00018);
  gl.uniform2fv(u.uFadeCenter, opts.fadeCenter || [0, 0]);
  gl.uniform2fv(u.uFadeHalf, opts.fadeHalf || [0, 0]);
  gl.uniform3fv(u.uBg, opts.bg || [0, 0, 0]);
  gl.uniform1f(u.uAlphaMul, opts.alphaMul ?? 1.0);
  gl.drawArrays(gl.LINES, 0, buf.count);
}

function mapBeginGL(ctx, W, H, bgHex) {
  const gl = ctx.gl, bg = mapParseBg(bgHex);
  gl.viewport(0, 0, W, H);
  gl.clearColor(bg[0], bg[1], bg[2], 1.0);
  gl.depthMask(true);
  gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
  gl.enable(gl.DEPTH_TEST);
  gl.depthFunc(gl.LEQUAL);
  gl.disable(gl.CULL_FACE);
  return bg;
}

function mapPillLabel(g, text, x, y, dpr, color, size = 11, border = null) {
  const sz = size * dpr, font = (MAPCFG.font || 'Consolas, monospace');
  g.font = sz + 'px ' + font;
  const tw = g.measureText(text).width;
  const px = 5 * dpr, py = 2.5 * dpr;
  const rx = x - px, ry = y - sz * 0.85 - py, rw = tw + px * 2, rh = sz + py * 2, r = 3.5 * dpr;
  g.beginPath();
  g.moveTo(rx + r, ry);
  g.arcTo(rx + rw, ry, rx + rw, ry + rh, r);
  g.arcTo(rx + rw, ry + rh, rx, ry + rh, r);
  g.arcTo(rx, ry + rh, rx, ry, r);
  g.arcTo(rx, ry, rx + rw, ry, r);
  g.closePath();
  g.fillStyle = MAP_RGBA(MAPCFG.ink, .82);
  g.fill();
  g.strokeStyle = border || MAP_RGBA(MAPCFG.tint, .32);
  g.lineWidth = Math.max(1, 0.8 * dpr);
  g.stroke();
  g.fillStyle = color || MAP_RGBA(MAPCFG.hi, 1);
  g.fillText(text, x, y);
}



function mapShapeDecode(shape) {
  const [x0, y0, step, width, height, z0 = 0, dz = 1] = shape.b;

  function decodeMask(mask, bins, planeZ) {
    const bits = atob(mask || ''), heights = atob(bins || '');
    const heightByte = i => i < heights.length ? heights.charCodeAt(i) : 15;
    const rectangles = [];
    const cells = [];
    let previous = new Map(), n = 0;
    for (let r = 0; r < height; r++) {
      const current = new Map();
      for (let c = 0; c < width;) {
        const i = r * width + c;
        if (!((bits.charCodeAt(i >> 3) >> (i & 7)) & 1)) { c++; continue; }
        const h = heightByte(n++);
        const lo = planeZ ?? z0 + (h >> 4) * dz;
        const hi = planeZ ?? z0 + (h & 15) * dz;
        const start = c++;
        cells.push(start, r, lo, hi);
        while (c < width && ((bits.charCodeAt((r * width + c) >> 3) >> ((r * width + c) & 7)) & 1)
          && heightByte(n) === h) {
          cells.push(c, r, lo, hi);
          c++; n++;
        }
        const key = start + ':' + c + ':' + h;
        const rect = previous.get(key) || [x0 + start * step, y0 + r * step, x0 + c * step, 0, lo, hi];
        rect[3] = y0 + (r + 1) * step;
        if (!previous.has(key)) rectangles.push(rect);
        current.set(key, rect);
      }
      previous = current;
    }
    return { rectangles, cells };
  }

  function buildExteriorShell(fCells, wCells) {
    const ds = Math.max(1, Math.ceil(Math.max(width, height) / 26));
    const ew = Math.ceil(width / ds), eh = Math.ceil(height / ds);
    const n = ew * eh;
    const top = new Float32Array(n).fill(-Infinity);
    const bot = new Float32Array(n).fill(Infinity);
    const addCells = cells => {
      for (let i = 0; i < cells.length; i += 4) {
        const ec = (cells[i] / ds) | 0, er = (cells[i + 1] / ds) | 0;
        const ei = er * ew + ec;
        if (cells[i + 3] > top[ei]) top[ei] = cells[i + 3];
        if (cells[i + 2] < bot[ei]) bot[ei] = cells[i + 2];
      }
    };
    addCells(fCells);
    addCells(wCells);

    const spanZ = Math.max(1, 15 * dz);
    const qStep = Math.max(14, spanZ / 8);
    const qTop = new Int32Array(n).fill(-999999);
    const qBot = new Int32Array(n).fill(0);
    for (let i = 0; i < n; i++) {
      if (Number.isFinite(top[i])) {
        qTop[i] = Math.round(top[i] / qStep);
        qBot[i] = Math.round(bot[i] / qStep);
      }
    }

    const roofs = [], walls = [], edges = [];
    const eStep = step * ds;
    const done = new Uint8Array(n);
    for (let r = 0; r < eh; r++) {
      for (let c = 0; c < ew; c++) {
        const i = r * ew + c, qt = qTop[i];
        if (qt === -999999 || done[i]) continue;
        let c2 = c + 1;
        while (c2 < ew && !done[r * ew + c2] && qTop[r * ew + c2] === qt) c2++;
        let r2 = r + 1;
        outer: while (r2 < eh) {
          for (let k = c; k < c2; k++) {
            const j = r2 * ew + k;
            if (done[j] || qTop[j] !== qt) break outer;
          }
          r2++;
        }
        let sumH = 0, cnt = 0;
        for (let rr = r; rr < r2; rr++) for (let cc = c; cc < c2; cc++) {
          const j = rr * ew + cc;
          done[j] = 1;
          sumH += top[j];
          cnt++;
        }
        roofs.push([x0 + c * eStep, y0 + r * eStep, x0 + c2 * eStep, y0 + r2 * eStep, sumH / cnt]);
      }
    }

    const at = (c, r) => (c >= 0 && c < ew && r >= 0 && r < eh) ? qTop[r * ew + c] : -999999;
    const topAt = (c, r) => (c >= 0 && c < ew && r >= 0 && r < eh) ? top[r * ew + c] : -Infinity;
    for (let r = 0; r < eh; r++) {
      for (let c = 0; c < ew; c++) {
        const i = r * ew + c;
        if (qTop[i] === -999999) continue;
        const x1 = x0 + c * eStep, x2 = x1 + eStep, y1 = y0 + r * eStep, y2 = y1 + eStep;
        const hi = top[i], lo = bot[i];
        for (const [dc, dr, p0x, p0y, p1x, p1y, nx, ny] of [
          [0, -1, x1, y1, x2, y1, 0, -1],
          [0, 1, x2, y2, x1, y2, 0, 1],
          [-1, 0, x1, y2, x1, y1, -1, 0],
          [1, 0, x2, y1, x2, y2, 1, 0],
        ]) {
          const nqt = at(c + dc, r + dr);
          if (nqt !== qTop[i]) edges.push([p0x, p0y, hi, p1x, p1y, hi]);
          const nTop = topAt(c + dc, r + dr);
          const wLo = Number.isFinite(nTop) ? Math.max(lo, nTop) : lo;
          if (hi - wLo > 8) walls.push([p0x, p0y, p1x, p1y, wLo, hi, nx, ny]);
        }
      }
    }
    return { roofs, walls, edges };
  }

  const fRes = decodeMask(shape.f, shape.fz);
  const wRes = decodeMask(shape.w, shape.wz);
  const rawFloors = (shape.floors || []).map(([heightVal, mask]) => {
    const bits = atob(mask || '');
    let area = 0;
    for (let i = 0; i < bits.length; i++) {
      let b = bits.charCodeAt(i);
      while (b) { area += b & 1; b >>= 1; }
    }
    return { heightVal, mask, area };
  });

  const spanZ = 15 * dz;
  let keepFloors = rawFloors;
  if (spanZ >= 160 && rawFloors.length) {
    const lower = rawFloors.filter(l => l.heightVal <= z0 + spanZ * 0.45 && l.area >= 24);
    if (lower.length) {
      const maxLower = Math.max(...lower.map(l => l.area));
      const cutoff = z0 + spanZ * 0.68;
      keepFloors = rawFloors.filter(l => l.heightVal <= cutoff || (spanZ >= 260 && l.area >= maxLower * 0.55));
    }
  }
  const planes = keepFloors.flatMap(l => decodeMask(l.mask, '', l.heightVal).rectangles);

  return {
    f: fRes.rectangles,
    w: wRes.rectangles,
    bounds: [x0, y0, x0 + width * step, y0 + height * step, z0, z0 + 15 * dz],
    planes,
    ext: buildExteriorShell(fRes.cells, wRes.cells),
    rgb: Array.isArray(shape.rgb) ? shape.rgb : null,
    roof: Array.isArray(shape.roof) ? shape.roof : null,
    m: shape.m && shape.m.v ? shape.m : null,
  };
}

function mapNearestFloor(floors, z) {
  let i = 0;
  const tolerance = 36 * MAPCFG.unitScale;
  for (let j = 1; j < floors.length && floors[j] <= z + tolerance; j++) i = j;
  return i;
}

function mapFloorScale() { return 340 * MAPCFG.unitScale; }

function mapFloorElevations(local, pinZ) {
  const us = MAPCFG.unitScale;
  if (!local._floorEvidence || local._floorEvidence.generation !== MAPV.shapeGen) {
    const buckets = new Map(), surfaces = new Map(), step = 50 * us;
    const add = (z, weight) => {
      const bin = Math.round(z / step);
      const b = buckets.get(bin) || { sum:0, weight:0 };
      b.sum += z * weight; b.weight += weight; buckets.set(bin, b);
    };
    for (const o of local.objects || []) {
      const shape = MAPV.shapes[o[12]];
      if (!shape || !['build', 'rock', 'road'].includes(o[11])) continue;
      mapMeshLevels(shape, o[2], o[4], step, surfaces);
      const spanZ = (shape.bounds[5] - shape.bounds[4]) * o[4];
      const usePlanes = shape.planes.length > 0;
      const rects = usePlanes ? shape.planes : shape.f;
      const cutoff = o[2] + (shape.bounds[4] + (shape.bounds[5] - shape.bounds[4]) * 0.68) * o[4];
      for (const [x1, y1, x2, y2, lo] of rects) {
        const edge = Math.min(x2 - x1, y2 - y1) * o[4];
        if (edge < 12 * us) continue;
        const wz = o[2] + lo * o[4];
        if (!usePlanes && spanZ >= 160 * us && wz > cutoff) continue;
        add(wz, (x2 - x1) * (y2 - y1) * o[4] ** 2 / us ** 2);
      }
    }
    if (!buckets.size) {
      for (const door of local.doors || []) add(door.z || 0, 22000);
    }
    const occupiedZ = [pinZ];
    for (const door of local.doors || []) if (Number.isFinite(door.z)) occupiedZ.push(door.z);
    for (const marker of local.markers || []) if (Number.isFinite(marker.z)) occupiedZ.push(marker.z);
    for (const actor of (MAPV.data?.actors || [])) if (Number.isFinite(actor.z)) occupiedZ.push(actor.z);
    for (const o of local.objects || []) {
      if ((o[11] === 'prop' || o[11] === 'door') && Number.isFinite(o[2])) occupiedZ.push(o[2]);
    }
    const hasLifeNear = z => occupiedZ.some(oz => z >= oz - 120 * us && z <= oz + 85 * us);
    const walkable = [...surfaces.values()].filter(s => s.up >= s.area * .32 && s.up >= 45000 * us ** 2);
    const isCeiling = z => {
      if (!hasLifeNear(z) && occupiedZ.length >= 3 && z > Math.max(...occupiedZ) + 95 * us) return true;
      if (!walkable.length) return false;
      const bin = Math.round(z / step);
      let area = 0, up = 0;
      for (let i = bin - 1; i <= bin + 1; i++) {
        const s = surfaces.get(i);
        if (s) { area += s.area; up += s.up; }
      }
      return area >= 45000 * us ** 2 && up < area * .15;
    };
    const bins = [...buckets.values()].filter(b => !isCeiling(b.sum / b.weight)).sort((a, b) => b.weight - a.weight);
    const floorHeights = [];
    // A strong level more than a band's reach (100) below a floor is never inside that floor's slice, so it gets its own.
    const addFloor = z => {
      if (floorHeights.length < 12 && floorHeights.every(h => z - h > 195 * us || h - z > 100 * us)) floorHeights.push(z);
    };
    walkable.sort((a, b) => b.up - a.up);
    for (const { sum, weight } of bins) {
      if (weight < Math.max(16000, bins[0].weight * .06)) break;
      const h = sum / weight, surface = walkable.find(s => Math.abs(s.sum / s.up - h) < step * .65);
      addFloor(surface ? surface.sum / surface.up : h);
    }
    for (const { sum, up } of walkable) {
      if (up < walkable[0].up * .11) break;
      addFloor(sum / up);
    }
    local._floorEvidence = { generation:MAPV.shapeGen, heights:floorHeights.sort((a, b) => a - b) };
  }
  const floors = local._floorEvidence.heights;
  return floors.length ? floors : [local._floorAnchor ??= pinZ];
}

function mapFloorView(local, pinZ, mini = false) {
  const selector = mini ? null : $m('map-floor'), floors = mapFloorElevations(local, pinZ);
  const current = mapNearestFloor(floors, pinZ);
  const key = floors.map(Math.round).join(':') + '/' + current;
  if (selector && selector.dataset.floors !== key) {
    selector.dataset.floors = key;
    selector.replaceChildren(
      new Option('Current floor', 'current'),
      new Option('All floors (no roofs)', 'all'),
      new Option('All floors (with roofs)', 'all_roofs'),
      ...floors.map((z, i) => new Option('Floor ' + (i + 1) + (i === current ? ' · You' : ''), String(i))),
    );
    if (!Array.from(selector.options).some(option => option.value === MAPV.floor)) MAPV.floor = 'current';
    selector.value = MAPV.floor;
  }
  const all = !mini && (MAPV.floor === 'all' || MAPV.floor === 'all_roofs');
  const noRoofs = MAPV.floor === 'all_roofs' ? false : (MAPV.floor === 'all' ? true : mapNoRoofs());
  const nrBtn = mini ? null : $m('map-noroofs');
  if (nrBtn) {
    nrBtn.classList.toggle('on', noRoofs);
    nrBtn.setAttribute('aria-pressed', String(noRoofs));
  }
  const picked = mini || MAPV.floor === 'current' || all ? current : Number(MAPV.floor);
  const selected = floors[picked] == null ? current : picked;
  const view = { floors, current, selected, all, noRoofs, indices: all ? floors.map((_, i) => i) : [selected], gap: all ? mapFloorScale() : 0 };
  view.bands = mapFloorBands(view);
  return view;
}

function mapLocalBuildGPU(ctx, local, view, refZ = 0) {
  const us = MAPCFG.unitScale;
  const inside = Boolean(view);
  const opaque = mapGLMeshBuilder();
  const trans = mapGLMeshBuilder();
  const lines = mapGLLineBuilder();
  const texBuckets = new Map();
  let fadeCenter = [0, 0], fadeHalf = [0, 0];

  if (!inside && local.lands?.length) {
    const size = local.cell_size || MAPCFG.cellSize, G = (local.grid || 33) - 1;
    const [cgx, cgy] = local.cell, R = local.radius || 1;
    let N = (2 * R + 1) * G + 1;
    let cellOffset = size / G;
    const xOrigin = (cgx - R) * size, yOrigin = (cgy - R) * size;
    let hts = new Float32Array(N * N).fill(NaN);
    let wat = new Float32Array(N * N).fill(NaN);
    let tint = MAPCFG.magic ? new Float32Array(N * N * 3).fill(-1) : null;
    const centerLand = local.lands.find(l => l.gx === cgx && l.gy === cgy) || local.lands[0];
    const midSample = centerLand.h[G >> 1]?.[G >> 1] ?? refZ;
    const baseZ = Number.isFinite(midSample) ? midSample : refZ;
    for (const land of local.lands) {
      const sampleZ = land.h[G >> 1]?.[G >> 1] ?? baseZ;
      if (Math.abs(sampleZ - baseZ) > 6500 * us) continue;
      const ox = (land.gx - (cgx - R)) * G, oy = (land.gy - (cgy - R)) * G;
      if (tint && land.rgb && !land._rgb) land._rgb = Uint8Array.from(atob(land.rgb), ch => ch.charCodeAt(0));
      for (let r = 0; r <= G; r++) for (let c = 0; c <= G; c++) {
        const idx = (oy + r) * N + (ox + c);
        hts[idx] = land.h[r][c];
        if (tint && land._rgb) {
          const o = (r * (G + 1) + c) * 3, rgb = mapGradeRGB(land._rgb[o], land._rgb[o + 1], land._rgb[o + 2]);
          tint[idx * 3] = rgb[0]; tint[idx * 3 + 1] = rgb[1]; tint[idx * 3 + 2] = rgb[2];
        }
        if (land.water != null && Math.abs(land.water) < 100000) wat[idx] = land.water;
      }
    }
    const [low, mid, high] = MAPCFG.ramp.map(mapColorNorm);
    const waterCol = mapColorNorm(MAPCFG.water);
    const softCol = mapColorNorm(MAPCFG.soft);
    const bedCol = [
      waterCol[0] * 0.52 + low[0] * 0.48,
      waterCol[1] * 0.52 + low[1] * 0.48,
      waterCol[2] * 0.52 + low[2] * 0.48,
    ];
    let minH = Infinity, maxH = -Infinity;
    for (let i = 0; i < hts.length; i++) {
      if (isNaN(hts[i])) continue;
      if (hts[i] < minH) minH = hts[i];
      if (hts[i] > maxH) maxH = hts[i];
    }
    const spanH = Math.max(400, maxH - minH);
    const cells = N - 1;
    const refine = cells * 4 + 1 <= 420 ? 4 : cells * 2 + 1 <= 420 ? 2 : 1;
    if (refine > 1) {
      hts = mapRefineSamples(hts, N, refine, 1);
      wat = mapRefineSamples(wat, N, refine, 1);
      if (tint) tint = mapRefineSamples(tint, N, refine, 3);
      cellOffset /= refine;
      N = (N - 1) * refine + 1;
    }
    const vIdx = new Int32Array(N * N).fill(-1);
    const span2 = cellOffset * 2;
    for (let r = 0; r < N; r++) {
      for (let c = 0; c < N; c++) {
        const i = r * N + c;
        const h = hts[i];
        if (isNaN(h)) continue;
        const w = isNaN(wat[i]) ? -Infinity : wat[i];
        const l = isNaN(hts[r * N + Math.max(0, c - 1)]) ? h : hts[r * N + Math.max(0, c - 1)];
        const rt = isNaN(hts[r * N + Math.min(N - 1, c + 1)]) ? h : hts[r * N + Math.min(N - 1, c + 1)];
        const dn = isNaN(hts[Math.max(0, r - 1) * N + c]) ? h : hts[Math.max(0, r - 1) * N + c];
        const up = isNaN(hts[Math.min(N - 1, r + 1) * N + c]) ? h : hts[Math.min(N - 1, r + 1) * N + c];
        const dzdx = (rt - l) / span2, dzdy = (up - dn) / span2;
        const nLen = Math.hypot(dzdx, dzdy, 1);
        let col, param = -1;
        const own = tint && tint[i * 3] >= 0 ? [tint[i * 3], tint[i * 3 + 1], tint[i * 3 + 2]] : null;
        if (h < w) {
          col = own ? (() => { const wc = mapWaterRGB(w - h); return [own[0] * .45 + wc[0] * .55, own[1] * .45 + wc[1] * .55, own[2] * .45 + wc[2] * .55]; })() : bedCol;
          param = 0;
        } else if (own) {
          col = own;
          param = h - (Number.isFinite(w) ? w : 0);
        } else {
          const t = Math.max(0, Math.min(1, (h - Math.max(minH, w)) / Math.max(600, spanH * 0.85)));
          const a = t < .55 ? low : mid, b = t < .55 ? mid : high;
          const f = t < .55 ? t / .55 : (t - .55) / .45;
          col = [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
          param = h - (Number.isFinite(w) ? w : 0);
        }
        vIdx[i] = opaque.addVert(
          xOrigin + c * cellOffset, yOrigin + r * cellOffset, h,
          -dzdx / nLen, -dzdy / nLen, 1 / nLen,
          col[0], col[1], col[2], 1, param
        );
      }
    }
    for (let r = 1; r < N; r++) {
      for (let c = 1; c < N; c++) {
        const a = (r - 1) * N + (c - 1), b = a + 1, d = r * N + (c - 1), e = d + 1;
        const ia = vIdx[a], ib = vIdx[b], id = vIdx[d], ie = vIdx[e];
        if (ia >= 0 && ib >= 0 && id >= 0 && ie >= 0) {
          opaque.idx.push(ia, ib, ie, ia, ie, id);
          const w = isNaN(wat[a]) ? -Infinity : wat[a];
          if (Number.isFinite(w) && (hts[a] < w || hts[b] < w || hts[d] < w || hts[e] < w)) {
            const p0 = [xOrigin + (c - 1) * cellOffset, yOrigin + (r - 1) * cellOffset, w];
            const p1 = [xOrigin + c * cellOffset, yOrigin + (r - 1) * cellOffset, w];
            const p2 = [xOrigin + c * cellOffset, yOrigin + r * cellOffset, w];
            const p3 = [xOrigin + (c - 1) * cellOffset, yOrigin + r * cellOffset, w];
            if (MAPCFG.magic) {
              const wc = mapWaterRGB(w - Math.min(hts[a], hts[b], hts[d], hts[e]));
              trans.addQuad(p0, p1, p2, p3, 0, 0, 1, wc, 0.62, MAP_WATER_PARAM);
            } else trans.addQuad(p0, p1, p2, p3, 0, 0, 1, waterCol, 0.72, -1);
            if (hts[a] >= w || hts[b] >= w || hts[d] >= w || hts[e] >= w) {
              if ((hts[a] < w) !== (hts[b] < w)) lines.addSeg(p0, p1, [0.25, 0.28, 0.30], 0.35);
              if ((hts[a] < w) !== (hts[d] < w)) lines.addSeg(p0, p3, [0.25, 0.28, 0.30], 0.35);
            }
          }
        }
      }
    }
    fadeCenter = [(cgx + 0.5) * size, (cgy + 0.5) * size];
    fadeHalf = [(R + 0.5) * size, (R + 0.5) * size];
  }

  const tintC = mapColorNorm(MAPCFG.tint);
  const hiC = mapColorNorm(MAPCFG.hi);
  const edgeC = mapColorNorm(MAPCFG.edge);
  const rockC = mapColorNorm(MAPCFG.rock);
  const treeC = mapColorNorm(MAPCFG.tree || MAPCFG.tint);
  const floorMidC = mapColorNorm(MAPCFG.ramp[1]);
  const district = MAPCFG.magic && !inside ? mapDistrictPlan(local) : null;

  for (const o of local.objects || []) {
    const [x, y, z, rotation, scale, x1, y1, z1, x2, y2, z2, kind, id] = o;
    if (kind === 'water') continue;
    const source = MAPV.shapes[id];
    if (kind === 'road' && !source) continue;
    if (source === null && kind !== 'door' && kind !== 'pole') continue;
    if (local.no_bounds && id >= 0 && source === undefined && kind !== 'door') continue;
    const bounds = source ? source.bounds : [x1, y1, x2, y2, z1, z2];
    const bw = (bounds[2] - bounds[0]) * scale, bd = (bounds[3] - bounds[1]) * scale, bh = (bounds[5] - bounds[4]) * scale;
    if (Math.max(bw, bd) < 6 * us && bh < 6 * us) continue;

    const cs = Math.cos(rotation) * scale, sn = Math.sin(rotation) * scale;
    const isDoor = kind === 'door', isProp = kind === 'prop', isRock = kind === 'rock', isTree = kind === 'tree', isRoad = kind === 'road';
    const structure = !isDoor && !isProp && !isRock && !isTree && !isRoad;
    if (inside) {
      mapInteriorObject(opaque, lines, source, o, view.bands, cs, sn, structure, texBuckets);
      continue;
    }
    const sat = structure ? MAPCFG.buildSat : undefined;
    const own = MAPCFG.magic && source?.rgb ? mapGradeRGB(source.rgb[0], source.rgb[1], source.rgb[2], sat) : null;
    let ownWall = own && [own[0] * .9, own[1] * .9, own[2] * .9];
    let ownRoof = own && source.roof ? mapGradeRGB(source.roof[0], source.roof[1], source.roof[2], sat) : own;
    if (district && structure && source) {
      const b = source.bounds, cx0 = (b[0] + b[2]) * .5, cy0 = (b[1] + b[3]) * .5;
      const c0 = Math.cos(rotation) * scale, s0 = Math.sin(rotation) * scale;
      const kind = district.kindAt(x + cx0 * c0 + cy0 * s0, y - cx0 * s0 + cy0 * c0, z + b[4] * scale);
      const tag = kind && MAPCFG.districts[kind];
      if (tag) {
        district.used.add(kind);
        const k = mapColorNorm(tag.rgb), base = ownRoof || floorMidC, wall = ownWall || tintC;
        ownRoof = [k[0] * .8 + base[0] * .2, k[1] * .8 + base[1] * .2, k[2] * .8 + base[2] * .2];
        ownWall = [wall[0] * .72 + k[0] * .28, wall[1] * .72 + k[1] * .28, wall[2] * .72 + k[2] * .28];
      }
    }

    if (!inside) {
      const P = (a, b, h) => [x + a * cs + b * sn, y - a * sn + b * cs, h];
      const mesh = !isDoor ? mapMeshOf(source) : null;
      if (mesh) {
        const sat = isRoad ? undefined : MAPCFG.buildSat;
        const cols = mesh.cols.map(c => MAPCFG.magic ? mapGradeRGB(c[0], c[1], c[2], sat) : (structure ? floorMidC : tintC));
        const { pos, tri, part, uv } = mesh, fallback = cols[0] || floorMidC;
        const Q = i => [x + pos[i * 3] * cs + pos[i * 3 + 1] * sn, y - pos[i * 3] * sn + pos[i * 3 + 1] * cs, z + pos[i * 3 + 2] * scale];
        for (let t = 0; t < part.length; t++) {
          const i0 = tri[t * 3], i1 = tri[t * 3 + 1], i2 = tri[t * 3 + 2];
          const p0 = Q(i0), p1 = Q(i1), p2 = Q(i2);
          const ux = p1[0] - p0[0], uy = p1[1] - p0[1], uz = p1[2] - p0[2];
          const vx = p2[0] - p0[0], vy = p2[1] - p0[1], vz = p2[2] - p0[2];
          let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
          const len = Math.hypot(nx, ny, nz);
          if (len < 1e-6) continue;
          nx /= len; ny /= len; nz /= len;
          const material = part[t], col = cols[material] || fallback;
          const path = uv && mesh.tp[material];
          const dest = path ? mapTexBuilder(texBuckets, path, mesh.np[material]) : opaque;
          const put = (p, i) => dest.addVert(p[0], p[1], p[2], nx, ny, nz,
            col[0], col[1], col[2], 1, -1, uv?.[i * 2] ?? 0, uv?.[i * 2 + 1] ?? 0);
          dest.idx.push(put(p0, i0), put(p1, i1), put(p2, i2));
        }
        continue;
      }
      if (!source?.ext) continue;
      const target = isProp ? trans : opaque;
      const alpha = isDoor ? 0.90 : isProp ? 0.42 : 0.95;
      const roofCol = isDoor ? edgeC : ownRoof ? ownRoof : isProp ? tintC : floorMidC;
      const wallCol = isDoor ? tintC : ownWall ? ownWall : tintC;

      for (const [a, b, c, d, hi] of source.ext.roofs) {
        const wz = z + hi * scale;
        target.addQuad(P(a, b, wz), P(c, b, wz), P(c, d, wz), P(a, d, wz), 0, 0, 1, roofCol, alpha, -1);
      }
      if (!isRoad) for (const [ax, ay, bx, by, lo, hi, nx, ny] of source.ext.walls) {
        const wLo = z + lo * scale, wHi = z + hi * scale;
        const rnx = nx * cs + ny * sn, rny = -nx * sn + ny * cs;
        const nLen = Math.hypot(rnx, rny) || 1;
        target.addQuad(P(ax, ay, wLo), P(bx, by, wLo), P(bx, by, wHi), P(ax, ay, wHi), rnx / nLen, rny / nLen, 0, wallCol, alpha, -1);
      }
      if (!isProp && !isRoad) for (const [ax, ay, az, bx, by, bz] of source.ext.edges) {
        lines.addSeg(P(ax, ay, z + az * scale), P(bx, by, z + bz * scale), edgeC, isDoor ? 0.62 : 0.48);
      }
      continue;
    }

  }

  let bounds = mapVertBounds(opaque.verts);
  const tex = [];
  for (const { path, normalPath, mesh } of texBuckets.values()) {
    const buf = mesh.upload(ctx);
    if (!buf) continue;
    bounds = mapVertBounds(mesh.verts, bounds);
    tex.push(Object.assign(buf, { path, normalPath }));
  }
  return {
    ctx,
    bounds,
    opaque: opaque.upload(ctx),
    trans: trans.upload(ctx),
    lines: lines.upload(ctx),
    interior: inside,
    fadeCenter,
    fadeHalf,
    districts: district ? [...district.used] : [],
    ground: inside ? null : mapGroundAtlas(ctx, local),
    tex,
  };
}

function mapLocalSpriteFloor(view, z) {
  if (!view) return z;
  const i = mapNearestFloor(view.floors, z);
  return view.indices.includes(i) ? z + i * view.gap : null;
}

function mapDrawLocal(cv, ctx, g, W, H, dpr, pin, mini = false) {
  const local = MAPV.local, control = $m('map-floor-label'), HI = MAPCFG.hi;
  const inside = local && local.mode === 'interior';
  const showFloorCtl = Boolean(inside && pin && local.known && MAPV.localSpace === mapPoseSpace(MAPV.pin.key));
  if (!mini && control) control.hidden = !showFloorCtl;
  if (!mini && $m('map-noroofs')) $m('map-noroofs').hidden = !showFloorCtl;
  if (!pin) return mapMessage(g, W, H, dpr, 'Waiting for your position from the game…');
  const space = mapPoseSpace(MAPV.pin.key);
  if (!local || MAPV.localSpace !== space) {
    return mapMessage(g, W, H, dpr, 'Reading the cells around you…');
  }
  if (inside && !local.known) return mapMessage(g, W, H, dpr, 'No plan for this interior in your load order.');

  const pz = pin.z || 0;
  const view = inside ? mapFloorView(local, pz, mini) : null;
  const us = MAPCFG.unitScale;
  const gpu = mapLocalScene(local, mini ? '_miniGPU' : '_mainGPU', ctx, view, pz);
  const tilt = mapLocalTilt(inside);
  const fit = inside && gpu?.bounds ? mapInteriorFit(gpu.bounds, W, H, tilt) : null;
  const zoom = mini ? 1 : MAPV.zoom.local;
  const focus = fit && (zoom <= 1.05 || view.selected !== view.current) ? fit : pin;
  const k = (fit?.k || Math.min(W, H) / (inside ? 2800 * us : MAPCFG.localSpan)) * zoom;
  if (!mini) MAPV._localK = k;
  if (!mini && (MAPV.follow || !MAPV.center.local || MAPV.center.space !== space)) {
    MAPV.center.local = [focus.x, focus.y]; MAPV.center.space = space;
  }
  const center = mini ? [focus.x, focus.y] : MAPV.center.local;
  const targetZ = fit?.z ?? (view ? view.floors[view.selected] : pz);
  const cam = mapCamera3D(W, H, center[0], center[1], targetZ, k, tilt);

  if (gpu) {
    const gl = ctx.gl;
    // A display stack should not cast shadows from one storey onto another.
    const shadow = view?.indices.length > 1 ? null : mapGLShadow(ctx, gpu);
    if (shadow) gl.viewport(0, 0, W, H);
    const bg = mapParseBg(inside ? mapInteriorBg() : MAPCFG.bg);
    const edgeC = mapColorNorm(MAPCFG.edge);
    const inkC = mapColorNorm(MAPCFG.ink);
    if (!inside) gpu.groundDetail = mapGroundDetail(ctx, local, gpu.groundDetail);
    const meshOpts = {
      fadeCenter: gpu.fadeCenter,
      fadeHalf: gpu.fadeHalf,
      bg,
      contourStep: inside ? 0 : 180 * us,
      contourCol: [inkC[0], inkC[1], inkC[2], MAPCFG.magic ? 0.10 : 0.16],
      interior: inside,
      gridCol: [edgeC[0], edgeC[1], edgeC[2], 0.14],
      waveScale: 1 / (256 * us),
      shadow,
      ground: gpu.ground,
      groundDetail: gpu.groundDetail,
    };
    gl.disable(gl.BLEND);
    gl.depthMask(true);
    mapGLBindMesh(ctx, gpu.opaque, cam, meshOpts);
    mapDrawAlbedo(ctx, gpu, cam, meshOpts);

    if (gpu.lines) {
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      gl.depthMask(false);
      mapGLBindLines(ctx, gpu.lines, cam, { depthBias: inside ? 0.00002 : 0.00022, fadeCenter: gpu.fadeCenter, fadeHalf: gpu.fadeHalf, bg });
    }
    if (gpu.trans) {
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      gl.depthMask(false);
      mapGLBindMesh(ctx, gpu.trans, cam, meshOpts);
    }
    gl.depthMask(true);
    gl.disable(gl.BLEND);
  }

  const placedLabels = mini ? [] : [
    [0, 0, 430 * dpr, 38 * dpr],
    [W - 64 * dpr, 0, W, 68 * dpr],
    [0, H - 46 * dpr, 165 * dpr, H],
  ];
  const pinZ = mapLocalSpriteFloor(view, pz);
  let pinArrow = null;
  if (pinZ !== null) {
    const [ax, ay, , ok] = cam.project(pin.x, pin.y, pinZ + 42 * us);
    const [tx, ty] = cam.project(pin.x + Math.sin(pin.heading) * 100, pin.y + Math.cos(pin.heading) * 100, pinZ + 42 * us);
    if (ok) {
      pinArrow = { x: ax, y: ay, angle: Math.atan2(tx - ax, ay - ty) };
      if (!mini) placedLabels.push([ax - 18 * dpr, ay - 18 * dpr, ax + 18 * dpr, ay + 18 * dpr]);
    }
  }
  const claimLabel = (lx, ly, text, sizePx = 10.5) => {
    g.font = (sizePx * dpr) + 'px ' + (MAPCFG.font || 'Consolas, monospace');
    const tw = g.measureText(text).width + 12 * dpr;
    const box = [lx - 6 * dpr, ly - sizePx * dpr - 3 * dpr, lx + tw, ly + 5 * dpr];
    if (box[0] < 4 || box[2] > W - 4 || box[1] < 4 || box[3] > H - 4) return false;
    if (placedLabels.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) return false;
    placedLabels.push(box);
    return true;
  };

  const icon = mapIcon(DOOR_ICON), size = 16 * dpr;
  const placeName = String(MAPV.data?.place || '');
  const shortDoor = name => (placeName && name.startsWith(placeName + ', ')) ? name.slice(placeName.length + 2) : name;
  const labelled = (local.markers || []).map(m => ({ to: m.name, x: m.x, y: m.y }));
  const doorLabels = [];
  if (!mini) MAPV._hits = [];
  const doors = [...(local.doors || [])].sort((a, b) => Math.hypot(a.x - pin.x, a.y - pin.y) - Math.hypot(b.x - pin.x, b.y - pin.y));
  for (const door of doors) {
    const z = mapLocalSpriteFloor(view, door.z || 0);
    if (z === null) continue;
    const [x, y, , ok] = cam.project(door.x, door.y, z + 28 * us);
    if (!ok || x < -60 || y < -30 || x > W + 60 || y > H + 30) continue;
    if (icon.ready) g.drawImage(icon.canvas, x - size / 2, y - size / 2, size, size);
    else { g.fillStyle = MAP_RGBA(HI, 1); g.fillRect(x - 3, y - 3, 6, 6); }
    const did = 'd:' + Math.round(door.x) + ':' + Math.round(door.y);
    if (!mini) MAPV._hits.push({ x, y, r: size * 0.75, m: { id: did, name: door.to } });
    const hovered = MAPV.hover?.m?.id === did;
    if (!mini && door.to && (hovered || !labelled.some(o => o.to === door.to && Math.hypot(o.x - door.x, o.y - door.y) < 1200 * us))) {
      if (!hovered) labelled.push(door);
      doorLabels.push({ x: x + size / 2 + 4 * dpr, y: y + 4 * dpr, to: hovered ? door.to : shortDoor(door.to), hovered });
    }
  }

  for (const m of local.markers || []) {
    const z = mapLocalSpriteFloor(view, m.z ?? pz);
    if (z === null) continue;
    const [x, y, , ok] = cam.project(m.x, m.y, z + 38 * us);
    if (!ok || x < -40 || y < -40 || x > W + 40 || y > H + 40) continue;
    const ico = mapIcon(MAP_ICON(m.type));
    if (ico.ready) g.drawImage(ico.canvas, x - 9 * dpr, y - 9 * dpr, 18 * dpr, 18 * dpr);
    const lx = x + 12 * dpr, ly = y + 4 * dpr;
    if (!mini && m.name && claimLabel(lx, ly, m.name, 11.5)) {
      mapPillLabel(g, m.name, lx, ly, dpr, MAP_RGBA(HI, 1), 11.5, MAP_RGBA(HI, .55));
    }
  }

  let hoveredActor = null;
  for (const a of MAPV.data.actors || []) {
    const z = mapLocalSpriteFloor(view, a.z || 0);
    if (z === null) continue;
    const [x, y, , ok] = cam.project(a.x, a.y, z + 30 * us);
    if (!ok || x < -20 || y < -20 || x > W + 20 || y > H + 20) continue;
    const hostile = a.hostile || (a.disposition != null && a.disposition <= 0);
    const color = a.dead ? MAPCFG.dim : hostile ? MAPCFG.bad : a.creature ? MAPCFG.neon : MAP_RGBA(HI, 1);
    if (a.dead) mapLabel(g, '×', x - 5 * dpr, y + 5 * dpr, dpr, color, 16);
    else { g.fillStyle = color; g.beginPath(); g.arc(x, y, 4.2 * dpr, 0, Math.PI * 2); g.fill(); }
    const lx = x + 8 * dpr, ly = y - 4 * dpr;
    const id = 'actor:' + a.id;
    if (!mini && a.id && a.name) MAPV._hits.push({ x, y, r: 10 * dpr, m: { id, name: a.name } });
    if (!mini && a.id && a.name && MAPV.hover?.m?.id === id) {
      hoveredActor = { name: a.name, x: lx, y: ly, color };
    } else if (!mini && !a.creature && a.name && claimLabel(lx, ly, a.name, 10.5)) {
      mapPillLabel(g, a.name, lx, ly, dpr, color, 10.5);
    }
  }

  if (!mini) {
    const maxDoors = inside ? 16 : Math.round(7 + Math.max(0, MAPV.zoom.local - 1) * 8);
    let shown = 0;
    for (const item of doorLabels) {
      if (!item.hovered && shown >= maxDoors) continue;
      if (item.hovered || claimLabel(item.x, item.y, item.to, 10)) {
        mapPillLabel(g, item.to, item.x, item.y, dpr, item.hovered ? MAP_RGBA(HI, 1) : MAPCFG.door, 10,
          item.hovered ? MAP_RGBA(HI, .75) : MAP_RGBA(MAPCFG.tint, .28));
        if (!item.hovered) shown++;
      }
    }
  }

  if (hoveredActor) mapPillLabel(g, hoveredActor.name, hoveredActor.x, hoveredActor.y, dpr, hoveredActor.color, 10.5);
  if (pinArrow) mapArrow(g, pinArrow.x, pinArrow.y, pinArrow.angle, (mini || inside ? 0.85 : 1.1) * dpr, MAP_RGBA(HI, 1), inside);
  if (!mini) mapScale(g, W, H, dpr, 1 / k);
  if (!mini && MAPCFG.magic && ctx) mapDistrictKey(g, W, H, dpr, local._mainGPU?.districts);
  mapCompass(g, W, dpr, Math.atan2(Math.sin(MAPV.azimuth), Math.cos(MAPV.azimuth) * Math.sin(tilt)));
}


/* Hardware WebGL2 world terrain mesh (built once per worldspace) + crisp 2D cartographic overlay. */
function mapWorldBuildGPU(ctx, terrain, unit, relief, seaLevel, toR) {
  const { hdr, heights } = terrain;
  const W0 = hdr.width, H0 = hdr.height;
  const step = Math.max(1, Math.ceil(Math.max(W0, H0) / 1800));
  const cols = Math.floor((W0 - 1) / step) + 1;
  const rows = Math.floor((H0 - 1) / step) + 1;
  const n = cols * rows;
  const elev = new Float32Array(n);
  const smooth = new Float32Array(n);
  const wet = new Uint8Array(n);
  const depth = new Float32Array(n);

  for (let r = 0; r < rows; r++) {
    const gy = Math.min(H0 - 1, r * step);
    const wyCell = Math.floor(gy / hdr.per_cell) * hdr.water_cols;
    for (let c = 0; c < cols; c++) {
      const gx = Math.min(W0 - 1, c * step);
      const i = r * cols + c;
      const raw = heights[gy * W0 + gx];
      if (raw === -32768) {
        elev[i] = seaLevel;
        continue;
      }
      const floor = raw * hdr.scale;
      const cellWater = hdr.water?.[wyCell + Math.floor(gx / hdr.per_cell)];
      const level = Number.isFinite(cellWater) && cellWater > -99990 ? cellWater : seaLevel;
      if (Number.isFinite(level) && floor < level) {
        wet[i] = 1;
        elev[i] = level;
        depth[i] = level - floor;
      } else {
        elev[i] = floor;
      }
    }
  }

  smooth.set(elev);

  const [low, middle, high] = MAPCFG.ramp.map(mapColorNorm);
  const water = mapColorNorm(MAPCFG.water);
  const tints = MAPCFG.magic && terrain.colors ? terrain.colors : null;
  const cgrid = hdr.color, cRatio = cgrid ? cgrid.per_cell / hdr.per_cell : 0;
  const shoreCol = [
    water[0] * 0.65 + middle[0] * 0.35,
    water[1] * 0.65 + middle[1] * 0.35,
    water[2] * 0.65 + middle[2] * 0.35,
  ];
  const mb = mapGLMeshBuilder();
  const span2 = step * 2;
  for (let r = 0; r < rows; r++) {
    const py = -r * step;
    for (let c = 0; c < cols; c++) {
      const i = r * cols + c;
      const px = c * step;
      const h = smooth[i];
      if (wet[i]) {
        if (MAPCFG.magic) {
          const col = mapWaterRGB(depth[i]);
          mb.addVert(px, py, h * relief, 0, 0, 1, col[0], col[1], col[2], 1, MAP_WATER_PARAM);
          continue;
        }
        const coast = Math.max(0, 1 - depth[i] / 360);
        const col = [
          water[0] + (shoreCol[0] - water[0]) * coast,
          water[1] + (shoreCol[1] - water[1]) * coast,
          water[2] + (shoreCol[2] - water[2]) * coast,
        ];
        mb.addVert(px, py, h * relief, 0, 0, 1, col[0], col[1], col[2], 1, -1);
      } else {
        const l = smooth[r * cols + Math.max(0, c - 1)];
        const rt = smooth[r * cols + Math.min(cols - 1, c + 1)];
        const up = smooth[Math.max(0, r - 1) * cols + c];
        const dn = smooth[Math.min(rows - 1, r + 1) * cols + c];
        const dzdx = (rt - l) * relief / span2;
        const dzdy = (up - dn) * relief / span2;
        const nLen = Math.hypot(dzdx, dzdy, 1);
        const above = Math.max(0, h - seaLevel);
        const tone = Math.max(0, Math.min(1, Math.pow(above / 9500, 0.72)));
        const a = tone < .55 ? low : middle, b = tone < .55 ? middle : high;
        const f = tone < .55 ? tone / .55 : (tone - .55) / .45;
        let col = [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
        if (tints) {
          const cc = Math.min(cgrid.width - 1, Math.floor(Math.min(W0 - 1, c * step) * cRatio));
          const cr = Math.min(cgrid.height - 1, Math.floor(Math.min(H0 - 1, r * step) * cRatio));
          const o = (cr * cgrid.width + cc) * 3;
          if (tints[o] || tints[o + 1] || tints[o + 2]) col = [tints[o] / 255, tints[o + 1] / 255, tints[o + 2] / 255];
        }
        mb.addVert(
          px, py, h * relief,
          -dzdx / nLen, -dzdy / nLen, 1 / nLen,
          col[0], col[1], col[2], 1, above
        );
      }
    }
  }
  for (let r = 1; r < rows; r++) {
    for (let c = 1; c < cols; c++) {
      const a = (r - 1) * cols + (c - 1), b = a + 1, d = r * cols + (c - 1), e = d + 1;
      mb.idx.push(a, d, b, b, d, e);
    }
  }

  const sampleAt = (rx, ry) => {
    const c = Math.max(0, Math.min(cols - 1, Math.round(rx / step)));
    const r = Math.max(0, Math.min(rows - 1, Math.round(ry / step)));
    return smooth[r * cols + c];
  };
  const lb = mapGLLineBuilder();
  const roadCol = [0.34, 0.30, 0.24];
  for (const [x, y, angle, width, length] of hdr.roads || []) {
    const [rx, ry] = toR(x, y);
    const across = width > length;
    const dir = angle + (across ? Math.PI / 2 : 0);
    const extent = Math.max(width, length) / (2 * unit);
    const dx = Math.sin(dir) * extent, dy = -Math.cos(dir) * extent;
    const ax = rx - dx, ay = ry - dy, bx = rx + dx, by = ry + dy;
    lb.addSeg([ax, -ay, sampleAt(ax, ay) * relief + 0.35], [bx, -by, sampleAt(bx, by) * relief + 0.35], roadCol, 0.56);
  }

  return {
    ctx,
    mesh: mb.upload(ctx),
    lines: lb.upload(ctx),
    sampleAt,
    fadeCenter: [W0 * 0.5, -H0 * 0.5],
    fadeHalf: [W0 * 0.51, H0 * 0.51],
  };
}

function mapDrawWorld3D(cv, ctx, g, W, H, dpr, pin) {
  const world = MAPV.data.world;
  if (!world) return mapMessage(g, W, H, dpr, 'No world terrain available.');
  const terrain = MAPV.terrain[world.world];
  if (!terrain) return mapMessage(g, W, H, dpr, 'Drawing ' + (world.name || 'the world') + '…');

  const { hdr } = terrain;
  const { z: zoom, c: center, wp, live, toR, fit } = mapWorldCamera(world, terrain, W, H, pin);
  const unit = hdr.cell / hdr.per_cell;
  const relief = (MAPCFG.worldRelief || 1.0) / unit;
  const seaLevel = Number.isFinite(hdr.default_water) ? hdr.default_water : 0;

  if (ctx && (!terrain.gpu || terrain.gpu.ctx !== ctx)) {
    if (terrain.gpu) mapGLDispose(terrain.gpu.ctx, terrain.gpu);
    terrain.gpu = mapWorldBuildGPU(ctx, terrain, unit, relief, seaLevel, toR);
  }
  const gpu = terrain.gpu;
  const cam = mapCamera3D(W, H, center[0], -center[1], seaLevel * relief, zoom);
  const point = (x, y, h) => cam.project(x, -y, h * relief);
  const sampleH = gpu ? gpu.sampleAt : () => seaLevel;

  if (ctx && gpu) {
    const gl = ctx.gl;
    const bg = mapParseBg(MAPCFG.bg);
    const ink = mapColorNorm(MAPCFG.ink);
    gl.disable(gl.BLEND);
    gl.depthMask(true);
    mapGLBindMesh(ctx, gpu.mesh, cam, {
      fadeCenter: gpu.fadeCenter,
      fadeHalf: [0, 0],
      bg,
      contourStep: 520,
      contourCol: [ink[0], ink[1], ink[2], MAPCFG.magic ? 0.09 : 0.16],
      waveScale: 1,
    });
    if (gpu.lines) {
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      gl.depthMask(false);
      mapGLBindLines(ctx, gpu.lines, cam, {
        depthBias: 0.00045,
        fadeCenter: gpu.fadeCenter,
        fadeHalf: gpu.fadeHalf,
        bg,
      });
      gl.depthMask(true);
      gl.disable(gl.BLEND);
    }
  }

  const near = MAPV.data.place;
  const iconSize = dpr * Math.max(15, Math.min(24, 9.5 * zoom / dpr));
  const markers = [];
  MAPV._hits = [];
  for (const marker of world.markers || []) {
    if (!MAPV.showAll && !marker.visible && !marker.seen && marker.name !== near) continue;
    const [rx, ry] = toR(marker.x, marker.y);
    const [x, y, depth, ok] = point(rx, ry, sampleH(rx, ry));
    if (ok && x >= -40 && y >= -40 && x <= W + 40 && y <= H + 40) markers.push({ x, y, depth, marker });
  }
  markers.sort((a, b) => b.depth - a.depth);
  const labelCandidates = [];
  for (const { x, y, depth, marker } of markers) {
    const highlighted = marker.name === near || MAPV.hover?.m?.id === marker.id;
    const icon = mapIcon(MAP_ICON(marker.type));
    const iy = y - iconSize * .58;
    g.fillStyle = MAP_RGBA(MAPCFG.ink, .88);
    g.beginPath();
    g.arc(x, iy, iconSize * .48, 0, Math.PI * 2);
    g.fill();
    g.strokeStyle = MAP_RGBA(MAPCFG.hi, highlighted ? .92 : .42);
    g.lineWidth = dpr;
    g.stroke();
    if (icon.ready) g.drawImage(icon.canvas, x - iconSize * .35, iy - iconSize * .35, iconSize * .7, iconSize * .7);
    MAPV._hits.push({ x, y: iy, r: iconSize * .62, m: marker });
    if (highlighted || (!MAPV.showAll && marker.visible) || zoom > fit * 2.3) {
      labelCandidates.push({
        marker, highlighted, depth,
        lx: x + iconSize * .66, ly: iy + 4 * dpr,
      });
    }
  }

  const placedLabels = [
    [0, 0, 430 * dpr, 38 * dpr],
    [W - 64 * dpr, 0, W, 68 * dpr],
    [0, H - 46 * dpr, 165 * dpr, H],
  ];
  const claimLabel = (lx, ly, text, sizePx = 11, force = false) => {
    g.font = (sizePx * dpr) + 'px ' + (MAPCFG.font || 'Consolas, monospace');
    const tw = g.measureText(text).width + 12 * dpr;
    const box = [lx - 6 * dpr, ly - sizePx * dpr - 3 * dpr, lx + tw, ly + 5 * dpr];
    if (!force) {
      if (box[0] < 4 || box[2] > W - 4 || box[1] < 4 || box[3] > H - 4) return false;
      if (placedLabels.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) return false;
    }
    placedLabels.push(box);
    return true;
  };

  let arrow = null;
  if (wp) {
    const src = live ? pin : wp;
    const [x, y] = toR(src.x, src.y);
    const h = sampleH(x, y);
    const [sx, sy, , ok] = point(x, y, h);
    const heading = src.heading || 0;
    const tip = point(x + Math.sin(heading), y - Math.cos(heading), h);
    if (ok) {
      arrow = { sx, sy, angle: Math.atan2(tip[0] - sx, sy - tip[1]), stale: wp.stale };
      placedLabels.push([sx - 16 * dpr, sy - 16 * dpr, sx + 16 * dpr, sy + 16 * dpr]);
    }
  }

  labelCandidates.sort((a, b) =>
    Number(b.highlighted) - Number(a.highlighted)
    || Number(Boolean(b.marker.visible)) - Number(Boolean(a.marker.visible))
    || a.depth - b.depth);
  for (const { marker, highlighted, lx, ly } of labelCandidates) {
    if (claimLabel(lx, ly, marker.name, 10.5, highlighted)) {
      mapPillLabel(g, marker.name, lx, ly, dpr,
        highlighted ? MAP_RGBA(MAPCFG.hi, 1) : MAPCFG.label, 10.5,
        highlighted ? MAP_RGBA(MAPCFG.hi, .65) : MAP_RGBA(MAPCFG.tint, .32));
    }
  }
  if (arrow) {
    mapArrow(g, arrow.sx, arrow.sy, arrow.angle, dpr * 1.18,
      arrow.stale ? MAPCFG.dim : MAP_RGBA(MAPCFG.hi, 1));
  }
  mapScale(g, W, H, dpr, unit / zoom);
  const [ox, oy] = cam.project(center[0], -center[1], seaLevel * relief);
  const [nx, ny] = cam.project(center[0], -center[1] + 1, seaLevel * relief);
  mapCompass(g, W, dpr, Math.atan2(nx - ox, oy - ny));
}


function mapCamera3D(W, H, cx, cy, cz, k, tilt = MAPV.tilt) {
  const a = Math.cos(MAPV.azimuth), b = Math.sin(MAPV.azimuth);
  const s = Math.sin(tilt), t = Math.cos(tilt);
  const rx0 = a, rx1 = b;
  const ux0 = -b * s, ux1 = a * s, ux2 = t;
  const bx0 = b * t, bx1 = -a * t, bx2 = s;
  const camDist = Math.max(220, (H * 0.5) / (Math.max(1e-4, k) * 0.25));
  const near = camDist * 0.08, far = camDist * 9.0;
  const sx = (2 * k * camDist) / W, sy = (2 * k * camDist) / H;
  const A = (far + near) / (far - near), C = (-2 * far * near) / (far - near);
  const mvp = new Float32Array([
    sx * rx0, sy * ux0, -A * bx0, -bx0,
    sx * rx1, sy * ux1, -A * bx1, -bx1,
    0,        sy * ux2, -A * bx2, -bx2,
    0,        0,        A * camDist + C, camDist,
  ]);
  const project = (x, y, z = 0) => {
    const dx = x - cx, dy = y - cy, dz = z - cz;
    const rx = dx * rx0 + dy * rx1;
    const uy = dx * ux0 + dy * ux1 + dz * ux2;
    const bz = dx * bx0 + dy * bx1 + dz * bx2;
    const w = camDist - bz;
    if (w <= near * 0.5) return [W * 0.5, H * 0.5, 1e9, false];
    const sc = (camDist / w) * k;
    return [W * 0.5 + rx * sc, H * 0.5 - uy * sc, w, true];
  };
  return { mvp, origin: new Float32Array([cx, cy, cz]), project };
}

function mapWorldCamera(w, t, W, H, pin) {
  const h = t.hdr, per = h.per_cell, [minx, , , maxy] = h.bounds;
  const toR = (x, y) => [(x / h.cell - minx) * per, (maxy + 1 - y / h.cell) * per];
  const fit = Math.min(W / h.width, H / h.height);
  if (!MAPV.zoom.world) MAPV.zoom.world = fit * 1.15;
  const z = Math.max(fit * .45, MAPV.zoom.world);
  const wp = w.pin, live = wp && pin && !pin.interior && w.world === w.in_world;
  let c = MAPV.center.world;
  if (MAPV.follow || !c || MAPV.center.wworld !== w.world) {
    const src = live ? pin : wp;
    c = src ? toR(src.x, src.y) : [h.width / 2, h.height / 2];
    MAPV.center.world = c; MAPV.center.wworld = w.world;
  }
  MAPV._worldZ = z;
  return { z, c, wp, live, toR, fit };
}

/* True land colour: the land texture's average colour times the LAND vertex colour, lifted to read on screen. */
function mapGradeRGB(r, g, b, sat, neutral = false) {
  const v = MAPCFG.vivid || { k:2.2, sat:1.1 };
  const R = r / 255, G = g / 255, B = b / 255, L = .299 * R + .587 * G + .114 * B, S = sat || v.sat;
  const f = x => 1 - Math.exp(-v.k * Math.max(0, L + (x - L) * S));
  if (neutral || !v.paper) return [f(R), f(G), f(B)];
  const a = v.paperMix ?? .2, P = v.paper;  /* hand-tinted look for parchment themes */
  return [f(R) * (1 - a) + P[0] / 255 * a, f(G) * (1 - a) + P[1] / 255 * a, f(B) * (1 - a) + P[2] / 255 * a];
}

/* What a building is, read from the door it is entered by (the door's destination name). */
function mapDoorKind(to) {
  const t = String(to || '').toLowerCase();
  if (!t || !MAPCFG.districts) return '';
  if (!MAPV._districtRe) {
    MAPV._districtRe = Object.entries(MAPCFG.districts).filter(([, d]) => d.match).map(([k, d]) => [k, new RegExp(d.match, 'i')]);
  }
  const hit = MAPV._districtRe.find(([, re]) => re.test(t));
  return hit ? hit[0] : '';
}

function mapDistrictPlan(local) {
  const doors = (local.doors || []).filter(d => d.to).map(d => ({ x:d.x, y:d.y, z:d.z || 0, kind:mapDoorKind(d.to) }));
  const reach = 900 * MAPCFG.unitScale;
  return {
    used:new Set(),
    kindAt(x, y, z) {
      let best = null, bestD = reach;
      for (const d of doors) {
        if (Math.abs(d.z - z) > 1600 * MAPCFG.unitScale) continue;
        const dist = Math.hypot(d.x - x, d.y - y);
        if (dist < bestD) { bestD = dist; best = d; }
      }
      return best ? best.kind : '';
    },
  };
}

function mapWaterRGB(depth) {
  const deep = mapColorNorm(MAPCFG.waterDeep || MAPCFG.water), shallow = mapColorNorm(MAPCFG.waterShallow || MAPCFG.water);
  const t = Math.exp(-Math.max(0, depth) / 520);
  return [deep[0] + (shallow[0] - deep[0]) * t, deep[1] + (shallow[1] - deep[1]) * t, deep[2] + (shallow[2] - deep[2]) * t];
}

/* Magical touches: a magicka aura with a turning rune ring under the player, drifting motes over the land. */
function mapPlayerAura(g, x, y, s) {
  const t = performance.now() / 1000, R = 30 * s;
  g.save();
  const fx = mapFx();
  g.globalCompositeOperation = fx.blend;
  const glow = g.createRadialGradient(x, y, 0, x, y, R);
  glow.addColorStop(0, fx.aura[0]);
  glow.addColorStop(0.45, fx.aura[1]);
  glow.addColorStop(1, fx.aura[2]);
  g.fillStyle = glow;
  g.beginPath(); g.arc(x, y, R, 0, Math.PI * 2); g.fill();
  g.translate(x, y); g.rotate(t * 0.6);
  g.strokeStyle = fx.ring; g.lineWidth = 1.1 * s / 1.45;
  const r = 19 * s / 1.2;
  for (let k = 0; k < 6; k++) {
    g.beginPath(); g.arc(0, 0, r, k * Math.PI / 3 + 0.18, (k + 1) * Math.PI / 3 - 0.18); g.stroke();
    const a = k * Math.PI / 3;
    g.fillStyle = fx.rune;
    g.beginPath(); g.arc(Math.cos(a) * r, Math.sin(a) * r, 1.4 * s / 1.45, 0, Math.PI * 2); g.fill();
  }
  g.restore();
}

function mapMotes(g, W, H, dpr) {
  const now = performance.now() / 1000;
  if (!MAPV.motes || MAPV.motes.W !== W || MAPV.motes.H !== H) {
    const list = [];
    for (let i = 0; i < 46; i++) {
      list.push({ x:Math.random() * W, y:Math.random() * H, r:(0.8 + Math.random() * 1.8) * dpr,
        vx:(Math.random() - .5) * 6 * dpr, vy:-(4 + Math.random() * 10) * dpr,
        ph:Math.random() * 6.28, hue:Math.random() < .62 ? 0 : 1 });
    }
    MAPV.motes = { W, H, list, t:now };
  }
  const dt = Math.min(0.1, now - MAPV.motes.t);
  MAPV.motes.t = now;
  const fx = mapFx();
  g.save();
  g.globalCompositeOperation = fx.blend;
  for (const m of MAPV.motes.list) {
    m.x += (m.vx + Math.sin(now * .7 + m.ph) * 5 * dpr) * dt;
    m.y += m.vy * dt;
    if (m.y < -10) { m.y = H + 10; m.x = Math.random() * W; }
    if (m.x < -10) m.x = W + 10; else if (m.x > W + 10) m.x = -10;
    const tw = 0.35 + 0.65 * Math.max(0, Math.sin(now * 1.7 + m.ph));
    const rgb = fx.motes[m.hue ? 1 : 0];
    const halo = g.createRadialGradient(m.x, m.y, 0, m.x, m.y, m.r * 5);
    halo.addColorStop(0, `rgba(${rgb}, ${(fx.moteAlpha * tw).toFixed(3)})`);
    halo.addColorStop(1, `rgba(${rgb}, 0)`);
    g.fillStyle = halo;
    g.beginPath(); g.arc(m.x, m.y, m.r * 5, 0, Math.PI * 2); g.fill();
  }
  g.restore();
  const vig = g.createRadialGradient(W / 2, H / 2, Math.min(W, H) * .42, W / 2, H / 2, Math.hypot(W, H) * .55);
  vig.addColorStop(0, 'rgba(' + fx.vignette + ', 0)');
  vig.addColorStop(1, 'rgba(' + fx.vignette + ', ' + fx.vignetteAlpha + ')');
  g.fillStyle = vig;
  g.fillRect(0, 0, W, H);
}

function mapDistrictKey(g, W, H, dpr, kinds) {
  if (!kinds || !kinds.length) return;
  const order = Object.keys(MAPCFG.districts).filter(k => kinds.includes(k));
  g.save();
  g.font = (10.5 * dpr) + 'px ' + (MAPCFG.font || 'Georgia, serif');
  const rowH = 16 * dpr, padX = 9 * dpr;
  const width = Math.max(...order.map(k => g.measureText(MAPCFG.districts[k].label).width)) + 32 * dpr;
  const x = W - width - 14 * dpr, y = H - order.length * rowH - 22 * dpr;
  g.fillStyle = MAP_RGBA(MAPCFG.ink, .72);
  g.strokeStyle = MAP_RGBA(MAPCFG.tint, .35);
  g.lineWidth = dpr;
  g.beginPath(); g.rect(x, y, width, order.length * rowH + 12 * dpr); g.fill(); g.stroke();
  order.forEach((k, i) => {
    const cy = y + 6 * dpr + rowH * i + rowH / 2;
    const [r, gg, b] = MAPCFG.districts[k].rgb;
    g.fillStyle = `rgb(${r}, ${gg}, ${b})`;
    g.shadowColor = `rgba(${r}, ${gg}, ${b}, .8)`; g.shadowBlur = 6 * dpr;
    g.fillRect(x + padX, cy - 4.5 * dpr, 9 * dpr, 9 * dpr);
    g.shadowBlur = 0;
    g.fillStyle = MAPCFG.label;
    g.fillText(MAPCFG.districts[k].label, x + padX + 16 * dpr, cy + 3.5 * dpr);
  });
  g.restore();
}

function map2dGrade(r, g, b, sat) {
  const key = (r << 16 | g << 8 | b) + ':' + (sat || 0);
  let v = M2_GRADE.get(key);
  if (!v) { v = mapGradeRGB(r, g, b, sat); if (M2_GRADE.size < 200000) M2_GRADE.set(key, v); }
  return v;
}

function map2dRGB(c, a = 1) {
  return 'rgba(' + Math.round(Math.min(1, c[0]) * 255) + ',' + Math.round(Math.min(1, c[1]) * 255) + ',' + Math.round(Math.min(1, c[2]) * 255) + ',' + a + ')';
}

function map2dRamp(t) {
  const [low, mid, high] = MAPCFG.ramp.map(mapColorNorm);
  const a = t < .55 ? low : mid, b = t < .55 ? mid : high, f = t < .55 ? t / .55 : (t - .55) / .45;
  return [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
}

/* One pixel of shaded relief: colour × hillshade (light from the north-west), water by depth, inked coastline. */
function map2dPaint(d, o, h, water, col, dhx, dhy, coast) {
  let rgb;
  if (h < water) {
    rgb = mapWaterRGB(water - h);
    if (coast) rgb = [rgb[0] * .55 + .05, rgb[1] * .55 + .04, rgb[2] * .55 + .03];
  } else {
    const nx = -dhx * 2.4, ny = -dhy * 2.4, nl = Math.hypot(nx, ny, 1);
    const shade = Math.max(0, (nx * -0.6 + ny * -0.6 + 1.1) / (nl * 1.42));
    const k = 0.42 + 0.78 * shade;
    rgb = [col[0] * k, col[1] * k, col[2] * k];
  }
  d[o] = Math.max(0, Math.min(255, rgb[0] * 255)); d[o + 1] = Math.max(0, Math.min(255, rgb[1] * 255));
  d[o + 2] = Math.max(0, Math.min(255, rgb[2] * 255)); d[o + 3] = 255;
}

function map2dWorldImage(terrain) {
  const { hdr, heights, colors } = terrain, cg = hdr.color, per = hdr.per_cell;
  const cpc = cg ? cg.per_cell : Math.min(per, 16), ratio = per / cpc;
  const iw = cg ? cg.width : Math.floor(hdr.width / ratio), ih = cg ? cg.height : Math.floor(hdr.height / ratio);
  const unit = hdr.cell / cpc, sea = Number.isFinite(hdr.default_water) ? hdr.default_water : 0;
  const hs = new Float32Array(iw * ih);
  for (let y = 0; y < ih; y++) for (let x = 0; x < iw; x++) {
    const gx = Math.min(hdr.width - 1, Math.round(x * ratio)), gy = Math.min(hdr.height - 1, Math.round(y * ratio));
    const raw = heights[gy * hdr.width + gx];
    hs[y * iw + x] = raw === -32768 ? sea - 2048 : raw * hdr.scale;
  }
  const cv = document.createElement('canvas'); cv.width = iw; cv.height = ih;
  const g = cv.getContext('2d'), im = g.createImageData(iw, ih), d = im.data;
  const at = (x, y) => hs[Math.max(0, Math.min(ih - 1, y)) * iw + Math.max(0, Math.min(iw - 1, x))];
  for (let y = 0; y < ih; y++) for (let x = 0; x < iw; x++) {
    const i = y * iw + x, h = hs[i];
    let col = null;
    if (h >= sea) {
      if (colors && MAPCFG.magic) {
        const c = i * 3;
        if (colors[c] || colors[c + 1] || colors[c + 2]) col = map2dGrade(colors[c], colors[c + 1], colors[c + 2]);
      }
      if (!col) col = map2dRamp(Math.max(0, Math.min(1, Math.pow(Math.max(0, h - sea) / 9500, 0.72))));
    }
    const coast = h < sea && (at(x - 1, y) >= sea || at(x + 1, y) >= sea || at(x, y - 1) >= sea || at(x, y + 1) >= sea);
    map2dPaint(d, i * 4, h, sea, col, (at(x + 1, y) - at(x - 1, y)) / (2 * unit), (at(x, y + 1) - at(x, y - 1)) / (2 * unit), coast);
  }
  g.putImageData(im, 0, 0);
  return { canvas:cv, cpc, bounds:hdr.bounds, cell:hdr.cell };
}

function map2dLocalLand(local) {
  if (!local.lands?.length) return null;
  const size = local.cell_size || MAPCFG.cellSize, G = (local.grid || 33) - 1, [cgx, cgy] = local.cell, R = local.radius || 1;
  const N = (2 * R + 1) * G + 1, off = size / G;
  const hts = new Float32Array(N * N).fill(NaN), wat = new Float32Array(N * N).fill(-1e9), tint = new Float32Array(N * N * 3).fill(-1);
  let minH = Infinity, maxH = -Infinity;
  for (const land of local.lands) {
    const ox = (land.gx - (cgx - R)) * G, oy = (land.gy - (cgy - R)) * G;
    if (land.rgb && !land._rgb) land._rgb = Uint8Array.from(atob(land.rgb), ch => ch.charCodeAt(0));
    for (let r = 0; r <= G; r++) for (let c = 0; c <= G; c++) {
      const idx = (oy + r) * N + (ox + c), h = land.h[r][c];
      hts[idx] = h; minH = Math.min(minH, h); maxH = Math.max(maxH, h);
      if (land.water != null && Math.abs(land.water) < 100000) wat[idx] = land.water;
      if (land._rgb && MAPCFG.magic) {
        const o = (r * (G + 1) + c) * 3, v = map2dGrade(land._rgb[o], land._rgb[o + 1], land._rgb[o + 2]);
        tint[idx * 3] = v[0]; tint[idx * 3 + 1] = v[1]; tint[idx * 3 + 2] = v[2];
      }
    }
  }
  const cv = document.createElement('canvas'); cv.width = N; cv.height = N;
  const g = cv.getContext('2d'), im = g.createImageData(N, N), d = im.data;
  const at = (c, r) => { const v = hts[Math.max(0, Math.min(N - 1, r)) * N + Math.max(0, Math.min(N - 1, c))]; return isNaN(v) ? minH : v; };
  const span = Math.max(600, maxH - minH);
  for (let r = 0; r < N; r++) for (let c = 0; c < N; c++) {
    const i = r * N + c, o = ((N - 1 - r) * N + c) * 4;
    if (isNaN(hts[i])) { d[o + 3] = 0; continue; }
    const h = hts[i], w = wat[i];
    const col = tint[i * 3] >= 0 ? [tint[i * 3], tint[i * 3 + 1], tint[i * 3 + 2]] : map2dRamp(Math.max(0, Math.min(1, (h - minH) / span)));
    const coast = h < w && (at(c - 1, r) >= w || at(c + 1, r) >= w || at(c, r - 1) >= w || at(c, r + 1) >= w);
    map2dPaint(d, o, h, w, col, (at(c + 1, r) - at(c - 1, r)) / (2 * off), -(at(c, r + 1) - at(c, r - 1)) / (2 * off), coast);
  }
  g.putImageData(im, 0, 0);
  return { canvas:cv, x0:(cgx - R) * size - off / 2, y1:(cgy - R) * size + (N - 1) * off + off / 2, w:N * off };
}

/* The drawable pieces of the local area, built once per data change: roofs/footprints outdoors, floor plans inside. */
function map2dLocalList(local, pz) {
  const us = MAPCFG.unitScale, inside = local.mode === 'interior', items = [];
  const district = MAPCFG.magic && MAPCFG.districts && !inside ? mapDistrictPlan(local) : null;
  const tintC = mapColorNorm(MAPCFG.tint), floorMidC = mapColorNorm(MAPCFG.ramp[1]);
  const treeC = mapColorNorm(MAPCFG.tree || MAPCFG.tint), rockC = mapColorNorm(MAPCFG.rock), hiC = mapColorNorm(MAPCFG.hi);
  for (const o of local.objects || []) {
    const [x, y, z, rotation, scale, x1, y1, z1, x2, y2, z2, kind, id] = o;
    if (kind === 'water' || kind === 'door' || kind === 'pole') continue;
    const source = MAPV.shapes[id];
    if (source === null || (kind === 'road' && !source)) continue;
    if (local.no_bounds && id >= 0 && source === undefined) continue;
    const isProp = kind === 'prop', isTree = kind === 'tree', isRock = kind === 'rock', isRoad = kind === 'road';
    if (isProp && !inside) continue;
    const b = source ? source.bounds : [x1, y1, x2, y2, z1, z2];
    const cs = Math.cos(rotation) * scale, sn = Math.sin(rotation) * scale;
    const P = (u, v) => [x + u * cs + v * sn, y - u * sn + v * cs];
    const rect = (r, fill, stroke, top, alpha = 1) => items.push({ pts:[P(r[0], r[1]), P(r[2], r[1]), P(r[2], r[3]), P(r[0], r[3])], fill, stroke, top, alpha });
    const structure = !isProp && !isTree && !isRock && !isRoad;
    const own = MAPCFG.magic && source?.rgb ? map2dGrade(source.rgb[0], source.rgb[1], source.rgb[2], structure ? MAPCFG.buildSat : undefined) : null;
    let roof = own && source.roof ? map2dGrade(source.roof[0], source.roof[1], source.roof[2], MAPCFG.buildSat) : own;
    if (inside) {
      const band = r => z + r[5] * scale >= pz - 140 * us && z + r[4] * scale <= pz + 230 * us;
      const rgb = source?.rgb || [106, 106, 106];
      const floor = mapGradeRGB(rgb[0], rgb[1], rgb[2], undefined, true);
      for (const r of source?.f || []) if (band(r)) rect(r, floor, null, z + r[4] * scale, isProp ? .55 : 1);
      for (const r of source?.w || []) if (band(r)) rect(r, isProp ? floor : [.13, .13, .13], null, z + r[5] * scale + 1, isProp ? .6 : 1);
      continue;
    }
    if (isTree) {
      const cx0 = (b[0] + b[2]) / 2, cy0 = (b[1] + b[3]) / 2, [px, py] = P(cx0, cy0);
      const rad = Math.min(110 * us, Math.max(14 * us, Math.max(Math.abs(b[2] - b[0]), Math.abs(b[3] - b[1])) * .3 * scale));
      const leaf = own ? [own[0] * .55, own[1] * .75, own[2] * .5] : treeC;
      items.push({ circle:[px, py, rad], fill:leaf, stroke:[leaf[0] * .5, leaf[1] * .5, leaf[2] * .5], top:z + b[5] * scale, alpha:.9 });
      continue;
    }
    if (isRock) {
      const fill = own ? [own[0] * .58, own[1] * .56, own[2] * .54] : rockC, stroke = [fill[0] * .6, fill[1] * .6, fill[2] * .6];
      const roofs = source?.ext?.roofs;
      if (roofs?.length) for (const r of roofs) rect(r, fill, null, z + r[4] * scale, .6);
      else rect(b, fill, stroke, z + b[5] * scale, .6);
      continue;
    }
    if (district && structure && source) {
      const cx0 = (b[0] + b[2]) * .5, cy0 = (b[1] + b[3]) * .5, [px, py] = P(cx0, cy0);
      const kind = district.kindAt(px, py, z + b[4] * scale), tag = MAPCFG.districts[kind];
      if (tag) {
        district.used.add(kind);
        const k = mapColorNorm(tag.rgb), base = roof || floorMidC;
        roof = [k[0] * .8 + base[0] * .2, k[1] * .8 + base[1] * .2, k[2] * .8 + base[2] * .2];
      }
    }
    const fill = isRoad ? hiC : roof || floorMidC;
    const stroke = isRoad ? null : [fill[0] * .45, fill[1] * .4, fill[2] * .35];
    const roofs = source?.ext?.roofs;
    if (roofs?.length) for (const r of roofs) rect(r, fill, stroke, z + r[4] * scale, isRoad ? .32 : 1);
    else rect(b, fill, stroke, z + b[5] * scale, isRoad ? .32 : 1);
  }
  items.sort((a, b) => a.top - b.top);
  return { items, districts:district ? [...district.used] : [] };
}

function map2dMessage(g, W, H, dpr, text) { mapMessage(g, W, H, dpr, text); }

function map2dLabels(W, H, dpr) {
  const boxes = [[W - 250 * dpr, 0, W, 44 * dpr], [0, H - 70 * dpr, W, H]];
  return (g, x, y, text, size, color, force = false) => {
    g.font = (size * dpr) + 'px ' + (MAPCFG.font || 'Georgia, serif');
    const tw = g.measureText(text).width + 12 * dpr, box = [x - 6 * dpr, y - size * dpr - 3 * dpr, x + tw, y + 5 * dpr];
    if (!force && (box[0] < 2 || box[2] > W - 2 || box[1] < 2 || boxes.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1]))) return false;
    boxes.push(box);
    mapPillLabel(g, text, x, y, dpr, color, size);
    return true;
  };
}

function map2dDrawWorld(g, W, H, dpr) {
  const world = MAPV.data?.world, terrain = world && MAPV.terrain[world.world];
  if (!world) return map2dMessage(g, W, H, dpr, 'No world map for this place.');
  if (!terrain) return map2dMessage(g, W, H, dpr, 'Drawing ' + (world.name || 'the world') + '…');
  const key = world.world + '|' + Boolean(terrain.colors) + '|' + MAPCFG.magic;
  if (M2.imgKey !== key) { M2.img = map2dWorldImage(terrain); M2.imgKey = key; }
  const img = M2.img, [minx, , , maxy] = img.bounds;
  const toI = (x, y) => [(x / img.cell - minx) * img.cpc, ((maxy + 1) * img.cell - y) / img.cell * img.cpc];
  const fit = Math.min(W / img.canvas.width, H / img.canvas.height) * .96, s = fit * M2.zoom.world;
  const live = MAPV.pin && !MAPV.pin.interior ? mapPinNow() : null, wp = live || world.pin;
  if (M2.follow && wp && M2.zoom.world > 1.05) M2.center.world = toI(wp.x, wp.y);
  if (!M2.center.world || (M2.follow && M2.zoom.world <= 1.05)) M2.center.world = [img.canvas.width / 2, img.canvas.height / 2];
  const [cx, cy] = M2.center.world;
  M2.scale = s;
  const T = (x, y) => { const [ix, iy] = toI(x, y); return [W / 2 + (ix - cx) * s, H / 2 + (iy - cy) * s]; };
  g.imageSmoothingEnabled = true;
  g.drawImage(img.canvas, W / 2 - cx * s, H / 2 - cy * s, img.canvas.width * s, img.canvas.height * s);
  const label = map2dLabels(W, H, dpr), near = MAPV.data.place, iconSize = Math.max(13, Math.min(22, 7 * Math.sqrt(M2.zoom.world))) * dpr;
  const shown = [];
  for (const m of world.markers || []) {
    const important = m.visible || m.seen || m.name === near;
    if (!important && M2.zoom.world < 3) continue;
    const [x, y] = T(m.x, m.y);
    if (x < -20 || y < -20 || x > W + 20 || y > H + 20) continue;
    shown.push({ m, x, y, hot:m.name === near });
  }
  shown.sort((a, b) => Number(b.hot) - Number(a.hot) || Number(Boolean(b.m.visible)) - Number(Boolean(a.m.visible)));
  for (const { m, x, y } of shown) {
    const icon = mapIcon(MAP_ICON(m.type));
    g.fillStyle = MAP_RGBA(MAPCFG.ink, .85); g.beginPath(); g.arc(x, y, iconSize * .48, 0, Math.PI * 2); g.fill();
    g.strokeStyle = MAP_RGBA(MAPCFG.hi, m.name === near ? .95 : .45); g.lineWidth = dpr; g.stroke();
    if (icon.ready) g.drawImage(icon.canvas, x - iconSize * .34, y - iconSize * .34, iconSize * .68, iconSize * .68);
  }
  for (const { m, x, y, hot } of shown) {
    if (hot || m.visible || M2.zoom.world > 2.2) label(g, x + iconSize * .62, y + 4 * dpr, m.name, 10.5, hot ? MAP_RGBA(MAPCFG.hi, 1) : MAPCFG.label, hot);
  }
  if (wp) { const [x, y] = T(wp.x, wp.y); mapArrow(g, x, y, wp.heading || 0, dpr * 1.15, wp.stale ? MAPCFG.dim : MAP_RGBA(MAPCFG.hi, 1)); }
  mapScale(g, W, 40 * dpr, dpr, img.cell / img.cpc / s);
  map2dNorth(g, dpr);
}

function map2dDrawLocal(g, W, H, dpr) {
  const local = MAPV.local, pin = mapPinNow();
  const fill = () => { g.fillStyle = map2dRGB(M2.back || mapParseBg(MAPCFG.bg)); g.fillRect(0, 0, W, H); };
  if (!pin) { fill(); return map2dMessage(g, W, H, dpr, 'Waiting for your position from the game…'); }
  if (!local || MAPV.localSpace !== mapPoseSpace(MAPV.pin.key)) { fill(); return map2dMessage(g, W, H, dpr, 'Reading the cells around you…'); }
  const inside = local.mode === 'interior', us = MAPCFG.unitScale;
  if (inside && !local.known) { fill(); return map2dMessage(g, W, H, dpr, 'No plan for this interior in your load order.'); }
  const view = inside ? mapFloorView(local, pin.z || 0, true) : null;
  const ctx = mapEnsureGL(g.canvas, W, H), gpu = mapLocalScene(local, '_ovGPU', ctx, view, pin.z || 0);
  const fit = inside && gpu?.bounds ? mapInteriorFit(gpu.bounds, W, H) : null;
  const k = (fit?.k || Math.min(W, H) / ((inside ? 3000 : 7200) * us)) * M2.zoom.local;
  M2.scale = k;
  if (M2.follow || !M2.center.local || M2.center.space !== MAPV.localSpace) {
    M2.center.local = fit && M2.zoom.local <= 1.05
      ? [fit.x, fit.y - Math.min(22 * dpr, H * .06) / k] : [pin.x, pin.y];
    M2.center.space = MAPV.localSpace;
  }
  const [cx, cy] = M2.center.local, T = (x, y) => [W / 2 + (x - cx) * k, H / 2 - (y - cy) * k];
  /* Draw the same scene as the 3D map with a north-up orthographic camera. */
  if (gpu) {
    const gl = ctx.gl, inkC = mapColorNorm(MAPCFG.ink);
    const shadow = mapGLShadow(ctx, gpu);
    const bg = mapBeginGL(ctx, W, H, map2dHex(M2.back || mapParseBg(MAPCFG.bg)));
    const cam = map2dCamera(W, H, cx, cy, view ? view.floors[view.current] : pin.z || 0, k);
    if (!inside) gpu.groundDetail = mapGroundDetail(ctx, local, gpu.groundDetail);
    const opts = { fadeCenter: gpu.fadeCenter, fadeHalf: gpu.fadeHalf, bg, contourStep: inside ? 0 : 180 * us,
      contourCol: [inkC[0], inkC[1], inkC[2], .1], interior: inside,
      waveScale: 1 / (256 * us), shadow, ground: gpu.ground, groundDetail: gpu.groundDetail };
    gl.disable(gl.BLEND); gl.depthMask(true);
    mapGLBindMesh(ctx, gpu.opaque, cam, opts);
    mapDrawAlbedo(ctx, gpu, cam, opts);
    if (inside && gpu.lines) {
      gl.enable(gl.BLEND); gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA); gl.depthMask(false);
      mapGLBindLines(ctx, gpu.lines, cam, { depthBias: 0.00002, fadeCenter: gpu.fadeCenter, fadeHalf: gpu.fadeHalf, bg });
    }
    if (gpu.trans) {
      gl.enable(gl.BLEND); gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA); gl.depthMask(false);
      mapGLBindMesh(ctx, gpu.trans, cam, opts);
    }
    gl.depthMask(true); gl.disable(gl.BLEND);
  } else fill();
  if (!inside && !ctx) {
    const landKey = MAPV.localGen + '|' + MAPCFG.magic;
    if (M2.landKey !== landKey) { M2.land = map2dLocalLand(local); M2.landKey = landKey; }
    if (M2.land) {
      const [lx, ly] = T(M2.land.x0, M2.land.y1);
      g.imageSmoothingEnabled = true;
      g.drawImage(M2.land.canvas, lx, ly, M2.land.w * k, M2.land.w * k);
    }
  }
  if (!ctx) {
    const listKey = mapLocalGPUKey(view) + '|' + MAPCFG.magic;
    if (M2.listKey !== listKey) { M2.list = map2dLocalList(local, view ? view.floors[view.current] : pin.z || 0); M2.listKey = listKey; }
  }
  g.lineJoin = 'round';
  for (const it of ctx ? [] : M2.list.items) {
    g.globalAlpha = it.alpha;
    g.fillStyle = map2dRGB(it.fill);
    g.beginPath();
    if (it.circle) { const [x, y] = T(it.circle[0], it.circle[1]); g.arc(x, y, Math.max(1.5 * dpr, it.circle[2] * k), 0, Math.PI * 2); }
    else it.pts.forEach((p, i) => { const [x, y] = T(p[0], p[1]); i ? g.lineTo(x, y) : g.moveTo(x, y); });
    g.closePath(); g.fill();
    if (it.stroke) { g.strokeStyle = map2dRGB(it.stroke, .9); g.lineWidth = Math.max(.6, Math.min(1.6, k * 18)) * dpr; g.stroke(); }
  }
  g.globalAlpha = 1;
  const label = map2dLabels(W, H, dpr), HI = MAPCFG.hi;
  const doors = [...(local.doors || [])].filter(d => d.to).sort((a, b) => Math.hypot(a.x - pin.x, a.y - pin.y) - Math.hypot(b.x - pin.x, b.y - pin.y));
  const maxDoors = Math.round(6 + Math.max(0, M2.zoom.local - 1) * 6), named = new Set();
  doors.forEach((d, i) => {
    if (view && mapLocalSpriteFloor(view, d.z || 0) === null) return;
    const [x, y] = T(d.x, d.y);
    if (x < 0 || y < 0 || x > W || y > H) return;
    g.fillStyle = MAPCFG.door; g.strokeStyle = MAP_RGBA(MAPCFG.ink, .9); g.lineWidth = dpr;
    g.fillRect(x - 3.5 * dpr, y - 3.5 * dpr, 7 * dpr, 7 * dpr); g.strokeRect(x - 3.5 * dpr, y - 3.5 * dpr, 7 * dpr, 7 * dpr);
    const text = String(d.to).replace(/^[^,]+,\s*/, '');
    if (i < maxDoors && !named.has(text)) { named.add(text); label(g, x + 8 * dpr, y + 4 * dpr, text, 10, MAPCFG.door); }
  });
  for (const a of MAPV.data?.actors || []) {
    if (view && mapLocalSpriteFloor(view, a.z || 0) === null) continue;
    const [x, y] = T(a.x, a.y);
    if (x < 0 || y < 0 || x > W || y > H) continue;
    const hostile = a.hostile || (a.disposition != null && a.disposition <= 0);
    const color = a.dead ? MAPCFG.dim : hostile ? MAPCFG.bad : a.creature ? MAPCFG.neon : MAP_RGBA(HI, 1);
    g.fillStyle = color; g.strokeStyle = MAP_RGBA(MAPCFG.ink, .9); g.lineWidth = dpr;
    g.beginPath(); g.arc(x, y, 5.2 * dpr, 0, Math.PI * 2); g.fill(); g.stroke();
    if (!a.creature && a.name && M2.zoom.local >= 1.4) label(g, x + 7 * dpr, y - 3 * dpr, a.name, 10, color);
  }
  const [px, py] = T(pin.x, pin.y);
  mapArrow(g, px, py, pin.heading || 0, dpr * (inside ? .95 : 1.15), MAP_RGBA(HI, 1), inside);
  if (MAPCFG.magic && !inside) mapDistrictKey(g, W, H - 50 * dpr, dpr, (gpu || M2.list)?.districts);
  mapScale(g, W, 40 * dpr, dpr, 1 / k);
  map2dNorth(g, dpr);
}

function map2dFrame() {
  clearTimeout(M2.timer);
  const cv = document.getElementById('ov-map2d');
  if (!cv || !cv.offsetParent || MAPCFG.tab() !== 'overview') return;
  map2dBind(cv);
  const { W, H, dpr } = mapSize(cv), g = cv.getContext('2d');
  g.setTransform(1, 0, 0, 1, 0, 0);
  /* Where no LAND exists: open sea where the water really lies over the land around you (coasts, lakes), the
     theme's void elsewhere (a town worldspace whose surroundings the game draws from its parent's distant land;
     every LAND carries a water level, often far below it, so only water above some of a cell's ground counts). */
  const local = M2.view === 'local' ? MAPV.local : null, lands = local?.lands || [];
  if (local && local._seaFor !== lands) {
    local._seaFor = lands;
    local._sea = lands.filter(l => l.water != null && Array.isArray(l.h) && l.h.some(row => row.some(h => h < l.water))).length * 4 >= lands.length;
  }
  const inside = M2.view === 'local' && (MAPV.pin?.interior || local?.mode === 'interior');
  const sea = !lands.length || local._sea;
  M2.back = inside ? mapParseBg(mapInteriorBg()) : MAPCFG.magic
    ? mapColorNorm(sea ? (MAPCFG.waterDeep || MAPCFG.water) : MAPCFG.void) : mapParseBg(MAPCFG.bg);
  const status = MAPV.data?.status;
  g.clearRect(0, 0, W, H);
  if (M2.view !== 'local' || status?.state !== 'ready') { g.fillStyle = map2dRGB(M2.back); g.fillRect(0, 0, W, H); }
  if (status?.state !== 'ready') {
    map2dMessage(g, W, H, dpr, status?.state === 'error' ? 'Map unavailable: ' + status.error : 'Reading your load order…');
  } else if (M2.view === 'world') map2dDrawWorld(g, W, H, dpr);
  else map2dDrawLocal(g, W, H, dpr);
  if (!inside) {
    const vig = g.createRadialGradient(W / 2, H / 2, Math.min(W, H) * .4, W / 2, H / 2, Math.hypot(W, H) * .56);
    const fx = mapFx();
    vig.addColorStop(0, 'rgba(' + fx.vignette + ', 0)'); vig.addColorStop(1, 'rgba(' + fx.vignette + ', ' + Math.min(.5, fx.vignetteAlpha + .08) + ')');
    g.fillStyle = vig; g.fillRect(0, 0, W, H);
  }
  map2dButtons();
  if (!document.hidden) M2.timer = setTimeout(mapKick, MAPCFG.magic && !inside ? 90 : 1000);
}

function map2dButtons() {
  document.querySelectorAll('#ov-map2d-bar [data-m2]').forEach(b => {
    const k = b.dataset.m2;
    b.classList.toggle('on', k === M2.view || (k === 'follow' && M2.follow));
  });
}

function map2dZoom(factor, mx, my) {
  const v = M2.view, cv = document.getElementById('ov-map2d');
  const lim = v === 'world' ? [1, 40] : [0.3, 9];
  const before = M2.zoom[v], after = Math.max(lim[0], Math.min(lim[1], before * factor));
  if (after === before) return;
  if (mx != null && cv && M2.center[v]) {
    const { W, H } = mapSize(cv), s0 = M2.scale, s1 = s0 * after / before;
    const dx = mx - W / 2, dy = my - H / 2;
    if (v === 'world') M2.center.world = [M2.center.world[0] + dx / s0 - dx / s1, M2.center.world[1] + dy / s0 - dy / s1];
    else M2.center.local = [M2.center.local[0] + dx / s0 - dx / s1, M2.center.local[1] - dy / s0 + dy / s1];
    M2.follow = false;
  }
  M2.zoom[v] = after;
  mapKick();
}

function map2dBind(cv) {
  if (M2.bound) return;
  M2.bound = true;
  const dprOf = () => Math.min(3, window.devicePixelRatio || 1);
  cv.addEventListener('pointerdown', e => {
    const c = M2.center[M2.view];
    M2.drag = { x:e.clientX, y:e.clientY, c:c ? [...c] : null, moved:false };
    cv.setPointerCapture(e.pointerId); cv.classList.add('dragging');
  });
  cv.addEventListener('pointermove', e => {
    const d = M2.drag;
    if (!d || !d.c) return;
    const dpr = dprOf(), dx = (e.clientX - d.x) * dpr, dy = (e.clientY - d.y) * dpr;
    if (!d.moved && Math.hypot(dx, dy) < 4) return;
    d.moved = true; M2.follow = false;
    const s = M2.scale || 1;
    M2.center[M2.view] = M2.view === 'world' ? [d.c[0] - dx / s, d.c[1] - dy / s] : [d.c[0] - dx / s, d.c[1] + dy / s];
    mapKick();
  });
  const end = () => { M2.drag = null; cv.classList.remove('dragging'); };
  cv.addEventListener('pointerup', end); cv.addEventListener('pointercancel', end);
  cv.addEventListener('wheel', e => {
    e.preventDefault();
    const r = cv.getBoundingClientRect(), dpr = dprOf();
    map2dZoom(Math.exp(-e.deltaY * 0.0016), (e.clientX - r.left) * dpr, (e.clientY - r.top) * dpr);
  }, { passive:false });
  cv.addEventListener('dblclick', () => { M2.follow = true; mapKick(); });
  document.getElementById('ov-map2d-bar')?.addEventListener('click', e => {
    const b = e.target.closest('[data-m2]');
    if (!b) return;
    const k = b.dataset.m2;
    if (k === 'world' || k === 'local') M2.view = k;
    else if (k === 'in') map2dZoom(1.4);
    else if (k === 'out') map2dZoom(1 / 1.4);
    else if (k === 'follow') { M2.follow = !M2.follow; }
    map2dButtons(); mapKick();
  });
}

/* The magic layer's look: glowing light on dark themes, gold leaf and ink on parchment themes (MAPCFG.fx). */
function mapFx() {
  return MAPV._fx ||= Object.assign({
    blend:'lighter', aura:['rgba(120, 170, 255, 0.34)', 'rgba(110, 90, 230, 0.16)', 'rgba(90, 60, 200, 0)'],
    ring:'rgba(160, 200, 255, 0.55)', rune:'rgba(200, 225, 255, 0.85)', motes:['255, 208, 130', '150, 205, 255'],
    moteAlpha:.55, vignette:'8, 12, 20', vignetteAlpha:.42,
  }, MAPCFG.fx || {});
}

function mapLight() {
  return MAPV._light ||= Object.assign({ sun:[1.06, 1.01, 0.93], sky:[0.50, 0.52, 0.56], fill:[0.10, 0.10, 0.10] }, MAPCFG.light || {});
}

/* The model's quantized positions, corner indices, UVs and per-triangle materials. */
function mapMeshOf(source) {
  if (!source || !source.m) return null;
  if (source._mesh !== undefined) return source._mesh;
  const m = source.m, [x0, y0, z0, x1, y1, z1] = m.bb;
  const vb = atob(m.v), ib = atob(m.i), pb = atob(m.p);
  const u16 = (str, o) => str.charCodeAt(o) | (str.charCodeAt(o + 1) << 8);
  const nv = (vb.length / 6) | 0, pos = new Float32Array(nv * 3);
  const sx = (x1 - x0) / 65535, sy = (y1 - y0) / 65535, sz = (z1 - z0) / 65535;
  for (let i = 0; i < nv; i++) {
    pos[i * 3] = x0 + u16(vb, i * 6) * sx;
    pos[i * 3 + 1] = y0 + u16(vb, i * 6 + 2) * sy;
    pos[i * 3 + 2] = z0 + u16(vb, i * 6 + 4) * sz;
  }
  const nt = Math.min((ib.length / 6) | 0, pb.length), tri = new Uint16Array(nt * 3), part = new Uint8Array(nt);
  for (let i = 0; i < nt * 3; i++) tri[i] = u16(ib, i * 2);
  for (let i = 0; i < nt; i++) part[i] = pb.charCodeAt(i);
  let uv = null;
  if (m.uv) {
    const s = atob(m.uv), bytes = new Uint8Array(s.length);
    for (let i = 0; i < s.length; i++) bytes[i] = s.charCodeAt(i);
    if (bytes.length >= nv * 8) uv = new Float32Array(bytes.buffer, bytes.byteOffset, nv * 2);
  }
  return (source._mesh = nt ? { pos, tri, part, cols: m.c || [], uv, tp: m.tp || [], np: m.np || [] } : null);
}

/* The 2D map's camera: straight down, no perspective, north up; k = pixels per game unit. */
function map2dCamera(W, H, cx, cy, cz, k) {
  const mvp = new Float32Array([2 * k / W, 0, 0, 0, 0, 2 * k / H, 0, 0, 0, 0, -1 / 60000, 0, 0, 0, 0, 1]);
  return { mvp, origin: new Float32Array([cx, cy, cz]), project: (x, y) => [W / 2 + (x - cx) * k, H / 2 - (y - cy) * k, 0, true] };
}

function map2dHex(c) {
  return '#' + c.slice(0, 3).map(v => Math.round(Math.max(0, Math.min(1, v)) * 255).toString(16).padStart(2, '0')).join('');
}

/* Draw sun shadows once per scene rebuild over the cutaway or the faded exterior area. */
function mapGLShadow(ctx, gpu) {
  if (!ctx || !ctx.shadow || !gpu?.bounds || (!gpu.interior && !gpu.fadeHalf?.[0])) return null;
  const albedoGen = ctx._albedoGen || 0;
  if (gpu._shadow?.albedoGen === albedoGen && ctx._shadowOwner === gpu) return gpu._shadow;
  const gl = ctx.gl, N = 2048;                       /* 2048²: about 10 cm a texel over a town */
  if (!ctx._shadowFbo) {
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, N, N, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.bindTexture(gl.TEXTURE_2D, null);
    const rb = gl.createRenderbuffer();
    gl.bindRenderbuffer(gl.RENDERBUFFER, rb);
    gl.renderbufferStorage(gl.RENDERBUFFER, gl.DEPTH_COMPONENT16, N, N);
    const fbo = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
    gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.RENDERBUFFER, rb);
    const ok = gl.checkFramebufferStatus(gl.FRAMEBUFFER) === gl.FRAMEBUFFER_COMPLETE;
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    if (!ok) { ctx.shadow = null; return null; }
    Object.assign(ctx, { _shadowTex: tex, _shadowFbo: fbo });
  }
  /* light space: x/y across the sun's view, z along its rays; an orthographic box around the local area */
  const Lr = [0.54, 0.44, 0.72], Ll = Math.hypot(...Lr), f = Lr.map(v => -v / Ll);
  let r = [f[1], -f[0], 0];                              /* f x up */
  const rl = Math.hypot(...r); r = r.map(v => v / rl);
  const u = [r[1] * f[2] - r[2] * f[1], r[2] * f[0] - r[0] * f[2], r[0] * f[1] - r[1] * f[0]];
  const b = gpu.bounds, [fcx, fcy] = gpu.fadeCenter, [fhx, fhy] = gpu.fadeHalf;
  const x0 = gpu.interior ? b[0] : Math.max(b[0], fcx - fhx), x1 = gpu.interior ? b[3] : Math.min(b[3], fcx + fhx);
  const y0 = gpu.interior ? b[1] : Math.max(b[1], fcy - fhy), y1 = gpu.interior ? b[4] : Math.min(b[4], fcy + fhy);
  if (!(x1 > x0 && y1 > y0)) return null;
  const o = [(x0 + x1) / 2, (y0 + y1) / 2, (b[2] + b[5]) / 2];
  let hw = 1, hh = 1, hd = 1;
  for (const X of [x0, x1]) for (const Y of [y0, y1]) for (const Z of [b[2], b[5]]) {
    const p = [X - o[0], Y - o[1], Z - o[2]];
    hw = Math.max(hw, Math.abs(p[0] * r[0] + p[1] * r[1] + p[2] * r[2]));
    hh = Math.max(hh, Math.abs(p[0] * u[0] + p[1] * u[1] + p[2] * u[2]));
    hd = Math.max(hd, Math.abs(p[0] * f[0] + p[1] * f[1] + p[2] * f[2]));
  }
  hd *= 1.02;
  const mvp = new Float32Array([r[0] / hw, u[0] / hh, f[0] / hd, 0, r[1] / hw, u[1] / hh, f[1] / hd, 0,
    r[2] / hw, u[2] / hh, f[2] / hd, 0, 0, 0, 0, 1]);
  const { p, a, u: U } = ctx.shadow;
  gl.bindFramebuffer(gl.FRAMEBUFFER, ctx._shadowFbo);
  gl.viewport(0, 0, N, N);
  gl.clearColor(1, 1, 1, 1);
  gl.depthMask(true);
  gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
  gl.enable(gl.DEPTH_TEST);
  gl.depthFunc(gl.LESS);
  gl.disable(gl.BLEND);
  gl.useProgram(p);
  gl.uniformMatrix4fv(U.uMVP, false, mvp);
  gl.uniform3fv(U.uOrigin, o);
  gl.uniform1i(U.uAlbedo, 3);
  gl.activeTexture(gl.TEXTURE3);
  for (let i = 0, n = gl.getParameter(gl.MAX_VERTEX_ATTRIBS); i < n; i++) {
    if (i !== a.aPos && i !== a.aUV) gl.disableVertexAttribArray(i);
  }
  for (const buf of [gpu.opaque, ...(gpu.tex || [])]) {
    if (!buf) continue;
    const albedo = buf.path && ctx._textures?.get(buf.path)?.tex;
    if (!albedo && mapIsTreeBillboard(buf.path)) continue;
    gl.bindTexture(gl.TEXTURE_2D, albedo || null);
    gl.uniform1f(U.uAlbedoOn, albedo ? 1 : 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, buf.vbo);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, buf.ibo);
    gl.enableVertexAttribArray(a.aPos);
    gl.vertexAttribPointer(a.aPos, 3, gl.FLOAT, false, buf.stride, 0);
    gl.enableVertexAttribArray(a.aUV);
    gl.vertexAttribPointer(a.aUV, 2, gl.FLOAT, false, buf.stride, 44);
    if (buf.ibo) gl.drawElements(gl.TRIANGLES, buf.count, buf.idxType, 0);
    else gl.drawArrays(gl.TRIANGLES, 0, buf.count);
  }
  gl.activeTexture(gl.TEXTURE0);
  gl.bindFramebuffer(gl.FRAMEBUFFER, null);
  gl.depthFunc(gl.LEQUAL);
  const texel = 2 * hw / N;                              /* world units per shadow-map texel */
  ctx._shadowOwner = gpu;
  gpu._shadow = { mvp, origin: o, texel: 1 / N, bias: (texel * 1.5) / (2 * hd), push: texel * 1.2, albedoGen };
  return gpu._shadow;
}

/* The scene's extent [x0, y0, z0, x1, y1, z1] from a mesh builder's vertices. */
function mapVertBounds(verts, b = null) {
  if (!verts.length) return b;
  b ||= [Infinity, Infinity, Infinity, -Infinity, -Infinity, -Infinity];
  for (let i = 0; i < verts.length; i += 13) {
    const x = verts[i], y = verts[i + 1], z = verts[i + 2];
    if (x < b[0]) b[0] = x; if (x > b[3]) b[3] = x;
    if (y < b[1]) b[1] = y; if (y > b[4]) b[4] = y;
    if (z < b[2]) b[2] = z; if (z > b[5]) b[5] = z;
  }
  return b;
}

function mapInteriorBg() { return '#101113'; }

/* Where a floor's doll's-house slice runs: just above a standing head, and below the next floor up. */
function mapCutZ(floors, i, us, noRoofs = true) {
  if (!noRoofs && i + 1 >= floors.length) return Infinity;
  return Math.min(floors[i] + (noRoofs ? 185 : 340) * us, (floors[i + 1] ?? Infinity) - 18 * us);
}

function mapFloorBands(view) {
  const us = MAPCFG.unitScale, { floors, current, all, indices, gap, noRoofs } = view;
  return indices.map(i => ({
    level: floors[i], lift: i * gap, top: mapCutZ(floors, i, us, noRoofs),
    bottom: i > 0 ? mapCutZ(floors, i - 1, us, noRoofs) : -Infinity,
    nextLevel: floors[i + 1] ?? Infinity,
    noRoofs,
    light: all && i !== current ? 0.88 : 1,
  }));
}

function mapLocalGPUKey(view) {
  const region = MAPV.localGen + '|' + MAPV.shapeGen;
  if (!view) return region + '|ext';
  return region + '|' + (view.noRoofs ? 'nr1' : 'nr0') + '|' + view.gap + '|' +
    view.bands.map(b => [b.level, b.bottom, b.top, b.light].join(',')).join(';');
}

/* A triangle kept between bot <= z <= top: the clipped polygon and, where it crossed the top, the slice segment. */
function mapClipZ(pts, top, bot) {
  let cut = null;
  const clip = (poly, keep, plane, trace) => {
    const out = [], hits = [];
    for (let i = 0; i < poly.length; i++) {
      const a = poly[i], b = poly[(i + 1) % poly.length], ia = keep(a[2]), ib = keep(b[2]);
      if (ia) out.push(a);
      if (ia !== ib && a[2] !== plane && b[2] !== plane) {
        const t = (plane - a[2]) / (b[2] - a[2]);
        const p = a.map((v, i) => i === 2 ? plane : v + (b[i] - v) * t);
        out.push(p);
        if (trace) hits.push(p);
      }
      if (trace && a[2] === plane) hits.push(a);
    }
    if (trace && hits.length === 2) cut = hits;
    return out;
  };
  let poly = clip(pts, z => z <= top, top, true);
  if (Number.isFinite(bot) && poly.length) poly = clip(poly, z => z >= bot, bot, false);
  return { pts: poly, cut };
}

function mapInteriorRim(target, a, b, width, us, color) {
  const dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy);
  if (len < 0.01) return;
  const nx = -dy / len * width / 2, ny = dx / len * width / 2, z = a[2] + 0.5 * us;
  target.addQuad([a[0] + nx, a[1] + ny, z], [b[0] + nx, b[1] + ny, z],
    [b[0] - nx, b[1] - ny, z], [a[0] - nx, a[1] - ny, z], 0, 0, 1, color, 1, -3);
}

function mapInteriorObject(target, lines, source, object, bands, cs, sn, structure, texBuckets) {
  if (!source) return;
  const [x, y, z, , scale] = object, us = MAPCFG.unitScale;
  const grade = c => mapGradeRGB(c[0], c[1], c[2], structure ? MAPCFG.buildSat : undefined, true);
  const shade = (c, light) => light === 1 ? c : c.map(v => v * light);
  const fallback = grade(source.rgb || [106, 106, 106]);
  const mesh = mapMeshOf(source);
  if (!mesh) {
    // Older caches and models without drawable triangles can still supply a structural footprint.
    if (!structure) return;
    const flats = source.planes.length ? source.planes : source.f;
    for (const { level, lift, top, bottom, light } of bands) {
      const col = shade(fallback, light);
      const at = (u, v, h) => [x + u * cs + v * sn, y - u * sn + v * cs, h + lift];
      for (const [a, b, c, d, lo] of flats) {
        const h = z + lo * scale;
        if (h < bottom || h > Math.min(top, level + 75 * us)) continue;
        target.addQuad(at(a, b, h), at(c, b, h), at(c, d, h), at(a, d, h), 0, 0, 1, col, 1, -1);
      }
      for (const [a, b, c, d, lo, hi] of source.w) {
        if (z + lo * scale > level + 36 * us || z + hi * scale < level + 24 * us) continue;
        const h = Math.min(top, level + 52 * us, z + hi * scale);
        const wall = col.map(v => v * .55);
        target.addQuad(at(a, b, h), at(c, b, h), at(c, d, h), at(a, d, h), 0, 0, 1, wall, 1, -1);
      }
    }
    return;
  }
  const { pos, tri, part, uv } = mesh, cols = mesh.cols.map(grade);
  const modelBottom = z + source.m.bb[2] * scale, modelTop = z + source.m.bb[5] * scale;
  const modelSpanZ = modelTop - modelBottom;
  const visibleBands = bands.filter(({ bottom, top }) => modelTop >= bottom && modelBottom <= top);
  if (!visibleBands.length) return;
  const points = Array.from({ length: pos.length / 3 }, (_, j) => {
    const a = pos[j * 3], b = pos[j * 3 + 1];
    return [x + a * cs + b * sn, y - a * sn + b * cs, z + pos[j * 3 + 2] * scale, uv?.[j * 2] ?? 0, uv?.[j * 2 + 1] ?? 0];
  });
  const rim = [0.095, 0.095, 0.095];
  for (const { level, lift, top, bottom, nextLevel, noRoofs, light } of visibleBands) {
    const roofCutZ = level + 118 * us;
    const palette = cols.map(c => shade(c, light)), defaultColor = shade(fallback, light);
    const ink = shade(rim, light);
    const raised = p => lift ? [p[0], p[1], p[2] + lift] : p;
    for (let t = 0; t < part.length; t++) {
      const p0 = points[tri[t * 3]], p1 = points[tri[t * 3 + 1]], p2 = points[tri[t * 3 + 2]];
      const zMin = Math.min(p0[2], p1[2], p2[2]), zMax = Math.max(p0[2], p1[2], p2[2]);
      if (zMin > top || zMax < bottom || (zMin === top && zMax === top)) continue;
      const ux = p1[0] - p0[0], uy = p1[1] - p0[1], uz = p1[2] - p0[2];
      const vx = p2[0] - p0[0], vy = p2[1] - p0[1], vz = p2[2] - p0[2];
      const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      const len = Math.hypot(nx, ny, nz);
      if (len < 1e-6) continue;
      const nzUnit = nz / len;
      if (noRoofs && structure) {
        const zMid = (p0[2] + p1[2] + p2[2]) / 3;
        const nearNextWalkable = Number.isFinite(nextLevel) && Math.abs(zMid - nextLevel) <= 36 * us && nzUnit > 0.45;
        if (!nearNextWalkable) {
          if (nzUnit < -0.45 && zMid > level + 72 * us) continue;
          if (Math.abs(nzUnit) > 0.65 && zMid > roofCutZ && (zMax - zMin) < 42 * us) continue;
          if (Math.abs(nzUnit) > 0.65 && modelSpanZ < 48 * us && modelBottom > roofCutZ) continue;
        }
      }
      const material = part[t], col = palette[material] || defaultColor;
      const norm = (nz < 0 ? -1 : 1) / len;
      const path = uv && mesh.tp[material];
      const dest = path ? mapTexBuilder(texBuckets, path, mesh.np[material]) : target;
      const corners = [p0, p1, p2];
      const { pts, cut } = zMax <= top && zMin >= bottom ? { pts: corners } : mapClipZ(corners, top, bottom);
      if (pts.length >= 3) {
        const indices = pts.map(([px, py, pz, u, v]) => dest.addVert(px, py, pz + lift,
          nx * norm, ny * norm, nz * norm, col[0], col[1], col[2], path ? light : 1, -1, u, v));
        for (let k = 1; k + 1 < indices.length; k++) dest.idx.push(indices[0], indices[k], indices[k + 1]);
      }
      if (cut) {
        const a = raised(cut[0]), b = raised(cut[1]);
        mapInteriorRim(target, a, b, (structure ? 7 : 3) * us, us, ink);
        lines.addSeg(a, b, ink, 1);
      }
    }
  }
}

function mapLocalScene(local, slot, ctx, view, refZ) {
  if (!ctx) return null;
  const key = mapLocalGPUKey(view);
  if (local[slot]?.key !== key || local[slot]?.ctx !== ctx) {
    if (local[slot]) mapGLDispose(local[slot].ctx, local[slot]);
    local[slot] = Object.assign({ key }, mapLocalBuildGPU(ctx, local, view, refZ));
  }
  return local[slot];
}

/* Use large horizontal surfaces in the actual mesh to distinguish floors from their downward-facing ceilings. */
function mapMeshLevels(source, z, scale, step, surfaces) {
  const mesh = mapMeshOf(source);
  if (!mesh) return;
  const { pos, tri } = mesh;
  for (let i = 0; i < tri.length; i += 3) {
    const a = tri[i] * 3, b = tri[i + 1] * 3, c = tri[i + 2] * 3;
    const za = pos[a + 2], zb = pos[b + 2], zc = pos[c + 2];
    if ((Math.max(za, zb, zc) - Math.min(za, zb, zc)) * scale > step * .4) continue;
    const signed = ((pos[b] - pos[a]) * (pos[c + 1] - pos[a + 1]) - (pos[b + 1] - pos[a + 1]) * (pos[c] - pos[a])) * scale ** 2 / 2;
    if (!signed) continue;
    const h = z + (za + zb + zc) * scale / 3, bin = Math.round(h / step);
    const entry = surfaces.get(bin) || { area:0, up:0, sum:0 };
    entry.area += Math.abs(signed);
    if (signed > 0) { entry.up += signed; entry.sum += signed * h; }
    surfaces.set(bin, entry);
  }
}

function mapInteriorFit(bounds, W, H, tilt = null) {
  const [x0, y0, z0, x1, y1, z1] = bounds;
  const width = x1 - x0, length = y1 - y0, height = z1 - z0;
  const topDown = tilt === null;
  const cos = Math.abs(Math.cos(MAPV.azimuth)), sin = Math.abs(Math.sin(MAPV.azimuth));
  const horizontal = topDown ? width : width * cos + length * sin;
  const vertical = topDown ? length : (width * sin + length * cos) * Math.sin(tilt) + height * Math.cos(tilt);
  const k = Math.min(W * .82 / Math.max(1, horizontal), H * .73 / Math.max(1, vertical), Math.min(W, H) / (700 * MAPCFG.unitScale));
  return { x: (x0 + x1) / 2, y: (y0 + y1) / 2, z: (z0 + z1) / 2, k };
}

function mapLocalTilt(inside) {
  return inside ? Math.min(1.5, MAPV.tilt + .14) : MAPV.tilt;
}

function mapIsFin(p0, p1, p2) {
  const xs = [p0[0], p1[0], p2[0]], ys = [p0[1], p1[1], p2[1]], zs = [p0[2], p1[2], p2[2]];
  const w = Math.hypot(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys));
  const h = Math.max(...zs) - Math.min(...zs);
  return h > 500 && w < 220;
}

function mapRefineSamples(src, N, factor, channels) {
  const M = (N - 1) * factor + 1, dst = new Float32Array(M * M * channels);
  const sample = (r, c, k) => src[(r * N + c) * channels + k];
  for (let r = 0; r < M; r++) {
    const rf = r / factor, r0 = Math.min(N - 2, Math.floor(rf)), ty = rf - r0, r1 = r0 + 1;
    for (let c = 0; c < M; c++) {
      const cf = c / factor, c0 = Math.min(N - 2, Math.floor(cf)), tx = cf - c0, c1 = c0 + 1;
      for (let k = 0; k < channels; k++) {
        const a = sample(r0, c0, k), b = sample(r0, c1, k), d = sample(r1, c0, k), e = sample(r1, c1, k);
        dst[(r * M + c) * channels + k] = [a, b, d, e].some(v => Number.isNaN(v))
          ? NaN : a * (1 - tx) * (1 - ty) + b * tx * (1 - ty) + d * (1 - tx) * ty + e * tx * ty;
      }
    }
  }
  return dst;
}

function mapGroundAtlas(ctx, local) {
  const lands = (local.lands || []).filter(l => l.tex && l.tex_n);
  if (!lands.length || !ctx) return null;
  const nTex = lands[0].tex_n | 0;
  const R = local.radius || 2, cells = 2 * R + 1, [cgx, cgy] = local.cell;
  const size = local.cell_size || 4096, atlasN = cells * nTex;
  const rgba = new Uint8Array(atlasN * atlasN * 4);
  for (let i = 0; i < rgba.length; i += 4) { rgba[i] = 118; rgba[i + 1] = 108; rgba[i + 2] = 90; rgba[i + 3] = 255; }
  for (const land of lands) {
    let raw;
    try { raw = Uint8Array.from(atob(land.tex), ch => ch.charCodeAt(0)); } catch (e) { continue; }
    const ox = (land.gx - (cgx - R)) * nTex, oy = (land.gy - (cgy - R)) * nTex;
    if (ox < 0 || oy < 0 || ox + nTex > atlasN || oy + nTex > atlasN || raw.length < nTex * nTex * 3) continue;
    for (let r = 0; r < nTex; r++) {
      for (let c = 0; c < nTex; c++) {
        const s = (r * nTex + c) * 3, d = ((oy + r) * atlasN + ox + c) * 4;
        rgba[d] = raw[s]; rgba[d + 1] = raw[s + 1]; rgba[d + 2] = raw[s + 2]; rgba[d + 3] = 255;
      }
    }
  }
  const gl = ctx.gl, tex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, tex);
  gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, atlasN, atlasN, 0, gl.RGBA, gl.UNSIGNED_BYTE, rgba);
  gl.bindTexture(gl.TEXTURE_2D, null);
  return { tex, origin: [(cgx - R) * size, (cgy - R) * size], span: [cells * size, cells * size] };
}

function map2dNorth(g, dpr) {
  const x = 30 * dpr, y = 38 * dpr;
  g.strokeStyle = MAP_RGBA(MAPCFG.tint, .75); g.lineWidth = 1.5 * dpr;
  g.beginPath(); g.arc(x, y, 14 * dpr, 0, Math.PI * 2); g.stroke();
  g.fillStyle = MAP_RGBA(MAPCFG.hi, 1);
  g.beginPath(); g.moveTo(x, y - 10 * dpr); g.lineTo(x + 4.5 * dpr, y + 5 * dpr); g.lineTo(x, y + 2 * dpr); g.lineTo(x - 4.5 * dpr, y + 5 * dpr); g.closePath(); g.fill();
  mapLabel(g, 'N', x - 4 * dpr, y - 18 * dpr, dpr, MAP_RGBA(MAPCFG.hi, 1), 10);
}

function mapAlbedoTex(ctx, path, castsShadow = true) {
  if (!ctx || !path) return null;
  const cache = ctx._textures ||= new Map();
  const hit = cache.get(path);
  if (hit) {
    hit.castsShadow ||= castsShadow;
    return hit.tex;
  }
  const entry = { tex: null, castsShadow };
  cache.set(path, entry);
  const url = '/asset/raw/' + path.split(/[\\/]/).map(encodeURIComponent).join('/');
  const upload = image => {
    let tex;
    const gl = ctx.gl;
    try {
      if (ctx.lost || gl.isContextLost()) return;
      const maxSize = gl.getParameter(gl.MAX_TEXTURE_SIZE);
      const fit = size => {
        const limited = Math.min(maxSize, size);
        return ctx.isGL2 ? limited : 2 ** Math.floor(Math.log2(limited));
      };
      const w = fit(image.width), h = fit(image.height);
      let source = image;
      if (w !== image.width || h !== image.height) {
        source = document.createElement('canvas');
        source.width = w;
        source.height = h;
        source.getContext('2d').drawImage(image, 0, 0, w, h);
      }
      tex = gl.createTexture();
      if (!tex) return;
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, source);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.REPEAT);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.REPEAT);
      const aniso = gl.getExtension('EXT_texture_filter_anisotropic');
      if (aniso) gl.texParameterf(gl.TEXTURE_2D, aniso.TEXTURE_MAX_ANISOTROPY_EXT,
        Math.min(8, gl.getParameter(aniso.MAX_TEXTURE_MAX_ANISOTROPY_EXT)));
      gl.generateMipmap(gl.TEXTURE_2D);
      entry.tex = tex;
      if (entry.castsShadow) ctx._albedoGen = (ctx._albedoGen || 0) + 1;
      mapKick();
    } catch (e) {
      if (tex) gl.deleteTexture(tex);
    } finally {
      gl.bindTexture(gl.TEXTURE_2D, null);
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.BROWSER_DEFAULT_WEBGL);
      if (image.close) image.close();
    }
  };
  if (typeof createImageBitmap === 'function') {
    fetch(url).then(response => {
      if (!response.ok) return null;
      return response.blob();
    }).then(blob => blob && createImageBitmap(blob, { premultiplyAlpha: 'none', colorSpaceConversion: 'none' }))
      .then(image => { if (image) upload(image); }).catch(() => {});
  } else {
    const image = new Image();
    image.onload = () => upload(image);
    image.src = url;
  }
  return null;
}

function mapTexBuilder(buckets, path, normalPath) {
  const key = path + '|' + (normalPath || '');
  let b = buckets.get(key);
  if (!b) {
    b = { path, normalPath, mesh: mapGLMeshBuilder() };
    buckets.set(key, b);
  }
  return b.mesh;
}

function mapNormalPath(path) {
  return path.replace(/(\.[a-z0-9]+)$/i, '_n$1');
}

function mapNormalTex(ctx, path, normalPath) {
  return mapAlbedoTex(ctx, normalPath || mapNormalPath(path), false);
}

function mapDrawAlbedo(ctx, gpu, cam, opts) {
  if (!gpu?.tex) return;
  for (const d of gpu.tex) {
    const billboard = mapIsTreeBillboard(d.path), albedo = mapAlbedoTex(ctx, d.path);
    if (billboard && !albedo) continue;
    mapGLBindMesh(ctx, d, cam, Object.assign({}, opts, {
      albedo, normal: billboard ? null : mapNormalTex(ctx, d.path, d.normalPath), groundDetail: null,
    }));
  }
}

function mapGroundDetail(ctx, local, detail) {
  const n = local.ground_detail_n;
  if (!Number.isFinite(n) || n < 128 || !local.lands?.length || !local.cell) return null;
  const [cx, cy] = local.cell, gl = ctx.gl;
  let queue = local._groundDetailQueue;
  if (!queue) {
    const tiles = local.lands
      .filter(({ gx, gy }) => Math.abs(gx - cx) <= 1 && Math.abs(gy - cy) <= 1)
      .map(({ gx, gy }) => ({ gx, gy, distance: (gx - cx) ** 2 + (gy - cy) ** 2 }));
    tiles.sort((a, b) => a.distance - b.distance);
    queue = local._groundDetailQueue = { tiles };
  }
  MAPV._groundLoads ||= 0;
  const now = performance.now();
  for (const tile of queue.tiles) {
    if (MAPV._groundLoads >= 2) break;
    if (tile.rgba || tile.loading || (tile.nextTry && tile.nextTry > now)) continue;
    tile.loading = true;
    const params = new URLSearchParams({ w: local.world || '', x: tile.gx, y: tile.gy });
    MAPV._groundLoads++;
    mapGet(MAP_API + '/ground?' + params, true).then(buffer => {
      if (MAPV.local !== local || buffer.byteLength !== n * n * 3) throw new Error('ground tile unavailable');
      const rgb = new Uint8Array(buffer), rgba = new Uint8Array(n * n * 4);
      for (let src = 0, dst = 0; src < rgb.length; src += 3, dst += 4) {
        rgba[dst] = rgb[src]; rgba[dst + 1] = rgb[src + 1]; rgba[dst + 2] = rgb[src + 2]; rgba[dst + 3] = 255;
      }
      tile.rgba = rgba;
    }).catch(() => {
      tile.nextTry = performance.now() + 1500;
    }).finally(() => {
      tile.loading = false;
      MAPV._groundLoads--;
      mapKick();
    });
  }
  const arrived = queue.tiles.filter(tile => tile.rgba && !detail?.uploaded.has(tile));
  if (!arrived.length) return detail;
  if (!detail) {
    const tex = gl.createTexture(), size = local.cell_size || MAPCFG.cellSize;
    if (!tex) return null;
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, n * 3, n * 3, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    detail = { tex, origin: [(cx - 1) * size, (cy - 1) * size], span: [3 * size, 3 * size], uploaded: new Set() };
  } else gl.bindTexture(gl.TEXTURE_2D, detail.tex);
  for (const tile of arrived) {
    gl.texSubImage2D(gl.TEXTURE_2D, 0, (tile.gx - cx + 1) * n, (tile.gy - cy + 1) * n, n, n, gl.RGBA, gl.UNSIGNED_BYTE, tile.rgba);
    detail.uploaded.add(tile);
  }
  gl.bindTexture(gl.TEXTURE_2D, null);
  return detail;
}

function mapIsTreeBillboard(path) {
  return typeof path === 'string' && path.toLowerCase().startsWith('textures\\trees\\billboards\\');
}

function mapNoRoofs() {
  if (MAPV.noRoofs === undefined) {
    try { MAPV.noRoofs = localStorage.getItem('sentient_map_noroofs') !== '0'; }
    catch (e) { MAPV.noRoofs = true; }
  }
  return Boolean(MAPV.noRoofs);
}

function mapCompass(g, W, dpr, north = Math.atan2(Math.sin(MAPV.azimuth), Math.cos(MAPV.azimuth) * Math.sin(MAPV.tilt))) {
  const x = W - 28 * dpr, y = 31 * dpr;
  g.strokeStyle = MAP_RGBA(MAPCFG.tint, .55); g.lineWidth = 1.5 * dpr;
  g.beginPath(); g.arc(x, y, 15 * dpr, 0, Math.PI * 2); g.stroke();
  g.save(); g.translate(x, y); g.rotate(north);
  g.fillStyle = MAP_RGBA(MAPCFG.hi, 1);
  g.beginPath(); g.moveTo(0, -11 * dpr); g.lineTo(4 * dpr, 5 * dpr); g.lineTo(0, 2 * dpr); g.lineTo(-4 * dpr, 5 * dpr); g.closePath(); g.fill();
  g.restore();
  mapLabel(g, 'N', x + Math.sin(north) * 20 * dpr - 3 * dpr, y - Math.cos(north) * 20 * dpr + 4 * dpr, dpr, MAP_RGBA(MAPCFG.hi, 1), 9);
}

function mapZoom(factor) {
  const key = MAPV.view, value = (MAPV.zoom[key] || 1) * factor;
  MAPV.zoom[key] = key === 'world' ? Math.max(.05, Math.min(40, value)) : Math.max(.2, Math.min(10, value));
  mapKick();
}

function mapPan(view, start, dx, dy) {
  const k = view === 'world' ? MAPV._worldZ : MAPV._localK;
  const tilt = mapLocalTilt(view === 'local' && MAPV.pin?.interior);
  const across = -dx / k, along = dy / (k * Math.sin(tilt));
  const a = Math.cos(MAPV.azimuth), b = Math.sin(MAPV.azimuth);
  const move = [across * a - along * b, across * b + along * a];
  MAPV.center[view] = [start[0] + move[0], start[1] + (view === 'world' ? -move[1] : move[1])];
  MAPV.follow = false;
  mapPanels(); mapKick();
}

function mapOrbit(azimuth, tilt) {
  MAPV.azimuth = azimuth % (Math.PI * 2);
  MAPV.tilt = Math.min(1.46, Math.max(.36, tilt));
  mapKick();
}

function mapSetView(view) {
  MAPV.view = view;
  MAPV.hover = null; MAPV._hits = [];
  if (view === 'world') {
    if ($m('map-floor-label')) $m('map-floor-label').hidden = true;
    if ($m('map-noroofs')) $m('map-noroofs').hidden = true;
  }
  mapPanels(); mapKick();
}

function mapWire() {
  const cv = $m('map-canvas');
  if (!cv || cv._wired) return;
  cv._wired = true;
  cv.addEventListener('wheel', ev => { ev.preventDefault(); mapZoom(ev.deltaY < 0 ? 1.2 : 1 / 1.2); }, { passive:false });
  cv.addEventListener('contextmenu', ev => ev.preventDefault());
  cv.addEventListener('pointerdown', ev => {
    if (ev.button !== 0 && ev.button !== 2) return;
    const c = MAPV.center[MAPV.view];
    if (!c) return;
    MAPV.drag = { x:ev.clientX, y:ev.clientY, c:c.slice(), view:MAPV.view, azimuth:MAPV.azimuth, tilt:MAPV.tilt, orbit:ev.shiftKey || ev.button === 2 };
    cv.setPointerCapture(ev.pointerId);
  });
  cv.addEventListener('pointermove', ev => {
    const dpr = Math.min(3, window.devicePixelRatio || 1), dr = MAPV.drag;
    if (dr && dr.view === MAPV.view) {
      const dx = ev.clientX - dr.x, dy = ev.clientY - dr.y;
      if (!dr.moved && Math.hypot(dx, dy) < 4) return;
      dr.moved = true;
      if (dr.orbit) mapOrbit(dr.azimuth + dx * .009, dr.tilt - dy * .007);
      else mapPan(dr.view, dr.c, dx * dpr, dy * dpr);
      cv.style.cursor = 'grabbing';
      return;
    }
    const r = cv.getBoundingClientRect(), x = (ev.clientX - r.left) * dpr, y = (ev.clientY - r.top) * dpr;
    const hit = (MAPV._hits || []).findLast(h => Math.hypot(h.x - x, h.y - y) < h.r);
    if (hit?.m?.id !== MAPV.hover?.m?.id) { MAPV.hover = hit || null; mapKick(); }
  });
  const endDrag = () => { MAPV.drag = null; cv.style.cursor = ''; };
  cv.addEventListener('pointerup', endDrag);
  cv.addEventListener('pointercancel', endDrag);
  cv.addEventListener('lostpointercapture', endDrag);
  cv.addEventListener('pointerleave', () => { MAPV.hover = null; mapKick(); });
  cv.addEventListener('dblclick', () => { MAPV.follow = true; mapPanels(); mapKick(); });
  cv.addEventListener('keydown', ev => {
    if (ev.key === '+' || ev.key === '=') mapZoom(1.2);
    else if (ev.key === '-') mapZoom(1 / 1.2);
    else {
      const delta = { ArrowLeft:[-1, 0], ArrowRight:[1, 0], ArrowUp:[0, -1], ArrowDown:[0, 1] }[ev.key];
      const center = MAPV.center[MAPV.view];
      if (!delta || !center) return;
      if (ev.shiftKey) mapOrbit(MAPV.azimuth + delta[0] * .17, MAPV.tilt - delta[1] * .14);
      else mapPan(MAPV.view, center, delta[0] * 34, delta[1] * 34);
    }
    ev.preventDefault();
  });
  $m('map-zoom-in').onclick = () => mapZoom(1.4);
  $m('map-zoom-out').onclick = () => mapZoom(1 / 1.4);
  $m('map-view-world').onclick = () => mapSetView('world');
  $m('map-view-local').onclick = () => mapSetView('local');
  $m('map-orbit-left').onclick = () => mapOrbit(MAPV.azimuth - Math.PI / 8, MAPV.tilt);
  $m('map-orbit-right').onclick = () => mapOrbit(MAPV.azimuth + Math.PI / 8, MAPV.tilt);
  $m('map-follow').onclick = () => { MAPV.follow = !MAPV.follow; mapPanels(); mapKick(); };
  $m('map-all').onclick = () => { MAPV.showAll = !MAPV.showAll; mapPanels(); mapKick(); };
  $m('map-floor').onchange = e => {
    MAPV.floor = e.target.value;
    if (MAPV.floor === 'all') MAPV.noRoofs = true;
    else if (MAPV.floor === 'all_roofs') MAPV.noRoofs = false;
    mapKick();
  };
  const floorLabel = $m('map-floor-label') || $m('map-floor')?.parentElement;
  if (floorLabel && !$m('map-noroofs')) {
    const sampleBtn = $m('map-follow') || $m('map-all');
    const nrBtn = document.createElement('button');
    nrBtn.id = 'map-noroofs';
    nrBtn.type = 'button';
    if (sampleBtn?.className) nrBtn.className = sampleBtn.className.replace(/\bon\b/g, '').trim();
    nrBtn.textContent = 'NO ROOFS';
    nrBtn.title = 'Hide interior roofs and ceilings so all floors stay unobscured';
    nrBtn.hidden = Boolean(floorLabel.hidden);
    nrBtn.classList.toggle('on', mapNoRoofs());
    nrBtn.setAttribute('aria-pressed', String(mapNoRoofs()));
    nrBtn.onclick = () => {
      MAPV.noRoofs = !mapNoRoofs();
      try { localStorage.setItem('sentient_map_noroofs', MAPV.noRoofs ? '1' : '0'); } catch (e) {}
      if (MAPV.floor === 'all_roofs' && MAPV.noRoofs) {
        MAPV.floor = 'all';
        if ($m('map-floor')) $m('map-floor').value = 'all';
      } else if (MAPV.floor === 'all' && !MAPV.noRoofs) {
        MAPV.floor = 'all_roofs';
        if ($m('map-floor')) $m('map-floor').value = 'all_roofs';
      }
      nrBtn.classList.toggle('on', MAPV.noRoofs);
      nrBtn.setAttribute('aria-pressed', String(MAPV.noRoofs));
      mapPanels();
      mapKick();
    };
    floorLabel.insertAdjacentElement('afterend', nrBtn);
  }
  $m('map-places').addEventListener('click', ev => {
    const li = ev.target.closest('li[data-mx]'), w = MAPV.data && MAPV.data.world, t = w && MAPV.terrain[w.world];
    if (!li || !t) return;
    const h = t.hdr, per = h.per_cell, [minx, , , maxy] = h.bounds;
    MAPV.follow = false; MAPV.center.wworld = w.world;
    MAPV.center.world = [(+li.dataset.mx / h.cell - minx) * per, (maxy + 1 - +li.dataset.my / h.cell) * per];
    MAPV.zoom.world = Math.max(MAPV.zoom.world || 1, 3);
    mapSetView('world');
  });
  window.addEventListener('resize', mapKick);
}


function mapPanels() {
  const d = MAPV.data || {}, p = d.pose || null, w = d.world || null;
  const l = p && MAPV.localSpace === mapPoseSpace(mapPoseKey(p)) ? MAPV.local || {} : {};
  const place = d.place || (p && (p.interior ? p.cell_name : (p.cell_name || p.world_name))) || 'Unknown location';
  const where = p ? (p.interior ? (l.name || p.cell_name || 'Interior') : place) : 'Not in game';
  const sub = p ? (p.interior ? 'Interior' + (w && w.in_name ? ' · last outside: ' + w.in_name : '') : (p.world_name || (w && w.name) || '')) : MAPCFG.notInGame;
  if ($m('map-place')) { $m('map-place').textContent = where; $m('map-sub').textContent = sub; }
  const cs = MAPCFG.cellSize;
  if ($m('map-coords')) $m('map-coords').textContent = p ? ('X ' + Math.round(p.x) + '  Y ' + Math.round(p.y) + '  Z ' + Math.round(p.z || 0) + (p.interior ? '' : '  ·  cell ' + Math.floor(p.x / cs) + ', ' + Math.floor(p.y / cs)) + '  ·  facing ' + mapBearing(Math.sin(p.heading || 0), Math.cos(p.heading || 0))) : '';
  if (MAPCFG.overviewCell && $m(MAPCFG.overviewCell) && p) $m(MAPCFG.overviewCell).textContent = where;
  if (MAPCFG.overviewSub && $m(MAPCFG.overviewSub) && p) $m(MAPCFG.overviewSub).textContent = sub;
  const st = d.status || {};
  if ($m('map-status')) $m('map-status').textContent = st.state === 'ready' ? st.plugins + ' plugins · ' + (st.load_order_source || '') + (d.age != null ? ' · position ' + (d.age < 3 ? 'live' : Math.round(d.age) + ' s old') : ' · no live position yet') : st.state === 'error' ? 'Map error: ' + st.error : 'Reading your load order…';
  if (!$m('map-actors')) return;
  const px = p ? p.x : 0, py = p ? p.y : 0;
  const actors = (d.actors || []).map(a => Object.assign({ dist:Math.hypot(a.x - px, a.y - py) }, a)).sort((a, b) => a.dist - b.dist);
  const phases = {
    gathering: 'Gathering NPCs', preparing: 'Preparing dialogue', speaking: 'NPCs talking',
    between_lines: 'Conversation in progress', player_conversation: 'Player conversation',
    waiting: 'Waiting for a nearby conversation', listen_off: 'Listen-in off',
  };
  const _stEl = $m('map-actor-status');
  if (_stEl) _stEl.textContent = !p || d.age == null ? 'Waiting for the game…' :
    d.age > 5 ? 'Last seen: ' + actors.length + ' actors · feed paused' :
    actors.length + ' tracked · ' + (phases[d.scene_phase] || 'Live');
  $m('map-actors').innerHTML = actors.length ? actors.map(a => '<li><span class="dot ' + (a.dead ? 'dead' : (a.hostile || (a.disposition != null && a.disposition <= 0)) ? 'hostile' : a.creature ? 'crit' : '') + '"></span><span class="grow">' + mapEsc(a.name || 'Unknown') + (a.dead ? ' <span class="muted small">(dead)</span>' : '') + '</span><span class="muted small">' + mapDist(a.dist) + ' ' + mapBearing(a.x - px, a.y - py) + '</span></li>').join('') : '<li class="muted">No one nearby.</li>';
  const doors = (l.doors || []).filter(x => x.to).map(x => Object.assign({ dist:Math.hypot(x.x - px, x.y - py) }, x)).sort((a, b) => a.dist - b.dist);
  const seen = new Set();
  $m('map-doors').innerHTML = doors.filter(x => !seen.has(x.to) && seen.add(x.to)).slice(0, 10).map(x => '<li>' + (DOOR_ICON ? '<img src="' + DOOR_ICON + '" alt="">' : '') + '<span class="grow">' + mapEsc(x.to) + '</span><span class="muted small">' + mapDist(x.dist) + ' ' + mapBearing(x.x - px, x.y - py) + '</span></li>').join('') || '<li class="muted">No doors close by.</li>';
  const wx = w && w.pin ? w.pin.x : px, wy = w && w.pin ? w.pin.y : py;
  const ms = ((w && w.markers) || []).filter(m => MAPV.showAll || m.visible || m.seen).map(m => Object.assign({ dist:Math.hypot(m.x - wx, m.y - wy) }, m)).sort((a, b) => a.dist - b.dist).slice(0, 10);
  $m('map-places').innerHTML = ms.length ? ms.map(m => '<li data-mx="' + m.x + '" data-my="' + m.y + '">' + (MAP_ICON(m.type) ? '<img src="' + MAP_ICON(m.type) + '" alt="">' : '') + '<span class="grow">' + mapEsc(m.name) + '</span><span class="muted small">' + mapDist(m.dist) + ' ' + mapBearing(m.x - wx, m.y - wy) + '</span></li>').join('') : '<li class="muted">No places found yet.</li>';
  for (const [id, pressed] of [['map-view-world', MAPV.view === 'world'], ['map-view-local', MAPV.view === 'local'],
    ['map-follow', MAPV.follow], ['map-all', MAPV.showAll]]) {
    const button = $m(id); button.classList.toggle('on', pressed); button.setAttribute('aria-pressed', String(pressed));
  }
}

async function loadMap() { mapWire(); try { await mapFetch(); } catch (e) { if ($m('map-status')) $m('map-status').textContent = 'Map error: ' + (e.message || e); } }

document.addEventListener('click', ev => { const o = ev.target.closest('[data-open-tab]'); if (o && MAPCFG.open) { ev.preventDefault(); MAPCFG.open(o.dataset.openTab); } });
setInterval(() => { const t = MAPCFG.tab(); if (!document.hidden && (t === 'map' || t === 'overview')) mapFetch().catch(() => {}); }, 1000);

const VALID_TABS = new Set(['status', 'character', 'magic', 'inventory', 'world', 'map', 'legend', 'chronicle', 'npcs', 'timelines', 'health', 'settings', 'diagnostics']);
function openTab(name, btn, options = {}) {
  if (/^map-(world|local)$/.test(name || '')) { MAPV.view = name.slice(4); name = 'map'; }
  if (!VALID_TABS.has(name)) name = 'status';
  document.querySelectorAll('.tab').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.side-nav button').forEach(el => el.classList.remove('active'));
  const tab = document.getElementById('tab-' + name);
  if (tab) tab.classList.add('active');
  const activeBtn = btn || document.querySelector('.side-nav button[data-tab="' + name + '"]');
  if (activeBtn) {
    activeBtn.classList.add('active');
    document.querySelectorAll('.side-nav button').forEach(el => el.removeAttribute('aria-current'));
    activeBtn.setAttribute('aria-current', 'page');
  }
  if (!options.restore) {
    try { localStorage.setItem('oblivion.activeTab', name); } catch (_) {}
    if (location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
  }
  const nav = document.getElementById('side-nav');
  const menu = document.getElementById('mobile-menu-toggle');
  if (nav && menu) { nav.classList.remove('open'); menu.setAttribute('aria-expanded', 'false'); }
  if (name === 'status') loadStatus();
  if (['character', 'magic', 'inventory'].includes(name)) loadStatus();
  if (name === 'timelines') loadTimelines();
  if (name === 'npcs') searchNpcs(true);
  if (name === 'world') loadWorld();
  if (name === 'map') loadMap();
  if (name === 'legend' || name === 'chronicle') loadWorld();
  if (name === 'health') loadHealth(true);
  if (name === 'settings') loadSettings();
  if (name === 'diagnostics') loadDiagnostics();
}
function inspectNpcFromStatus(fid) {
  const navBtn = document.querySelector('.side-nav button[data-tab="npcs"]');
  openTab('npcs', navBtn);
  selectNpc(fid);
}
function formatEvent(ev) {
  const ts = ev.t ? new Date(ev.t * 1000).toLocaleTimeString() : '';
  if (ev.dir === 'out' && ev.msg) {
    const m = ev.msg;
    if (m.type === 'say') return `<div class="feed-row"><span class="pill ok">NPC</span> <b>${esc(m.speaker_name)}</b>: ${esc(m.text)} <span class="muted">${esc(ts)}</span></div>`;
    if (m.type === 'notice') return `<div class="feed-row"><span class="pill info">NOTICE</span> ${esc(m.text)} <span class="muted">${esc(ts)}</span></div>`;
    if (m.type === 'action') return `<div class="feed-row"><span class="pill warn">ACTION</span> ${esc(m.action_type)}: ${esc(m.summary || JSON.stringify(m.args))} <span class="muted">${esc(ts)}</span></div>`;
    if (m.type === 'stage') return `<div class="feed-row"><span class="pill">STAGE</span> ${esc(m.action)} ${esc(m.speaker)} → ${esc(m.target || '')} <span class="muted">${esc(ts)}</span></div>`;
    return `<div class="feed-row"><span class="pill">OUT</span> ${esc(m.type)} <span class="muted">${esc(ts)}</span></div>`;
  }
  return `<div class="feed-row"><span class="pill">IN</span> ${esc(ev.type || 'event')} <span class="muted">${esc(ts)}</span></div>`;
}
async function loadStatus() {
  const s = await api('/api/status');
  lastStatus = s;
  document.getElementById('hdr-model').textContent = s.backend + ': ' + s.model;
  document.getElementById('hdr-model').className = 'pill ' + (s.backend_problem ? 'err' : 'ok');
  document.getElementById('hdr-world').textContent = 'World: ' + (s.world_id || 'default');
  document.getElementById('hdr-timeline').textContent = 'Timeline: ' + (s.timeline_id || 'main');

  const p = s.player || {};
  const sv = s.services || {};
  const dm = s.dm_config || {};
  const worldFeed = s.world_update_count ? (s.world_update_count + ' updates' + (s.world_age_seconds == null ? '' : '; ' + s.world_age_seconds + 's ago')) : 'none received';
  const pipeline = (s.pipeline_blockers || []).join(', ') || 'ready';
  const badge = (ok, lbl) => `<span class="pill ${ok ? 'ok' : 'err'}">${lbl}: ${ok ? 'Online' : 'Offline'}</span>`;
  const weaponState = p.weapon_out ? `<span class="pill warn">Weapon drawn: ${esc(p.equipped_weapon || 'Armed')}</span>`
    : (p.fists_out ? '<span class="pill warn">Fists raised</span>' : '<span class="pill ok">Unarmed / Sheathed</span>');
  const gearText = (p.equipment_detailed || []).map(g => `${g.name} (${g.kind})`).join(', ') || (p.equipment || []).join(', ') || 'None detected yet';
  const facText = (p.factions_detailed || []).map(f => f.rank_title ? `${f.name} (${f.rank_title})` : f.name).join(', ') || 'None';

  document.getElementById('status-cards').innerHTML = `
    <div class="card"><h3>World &amp; Whereabouts</h3>
      <div class="stat-line"><b>${esc(p.cell || 'Waiting for Oblivion snapshot')}</b> ${p.interior ? '<span class="pill">Interior</span>' : (p.in_town ? '<span class="pill info">Walled City</span>' : '<span class="pill">Outdoors</span>')}</div>
      <div class="muted">${esc(p.whereabouts || '')}</div>
      <div class="stat-line">${esc(p.date_label ? p.date_label + ' • ' : '')}Day ${(p.game_days || 0).toFixed(2)} • Hour ${(p.game_hour || 12).toFixed(1)} • ${esc(p.weather || 'Unknown')}</div>
    </div>
    <div class="card"><h3>Live Player Telemetry</h3>
      <div class="stat-line"><b>${esc(p.name || 'Traveler')}</b> <span class="muted">Lvl ${obNum(p.level)} ${esc(p.race || '')} ${esc(p.class_name || '')}</span></div>
      <div class="muted">HP ${Math.round(p.hp ?? 100)}/${Math.round(p.base_hp ?? 100)} • MP ${Math.round(p.mp ?? 100)}/${Math.round(p.base_mp ?? 100)} • FP ${Math.round(p.fp ?? 100)}/${Math.round(p.base_fp ?? 100)}</div>
      <div class="bar-wrap"><div class="bar-fill" style="width:${pct(p.hp ?? 100, p.base_hp ?? 100)}%"></div></div>
      <div class="stat-line" style="margin-top:6px">Gold: <b>${obNum(p.gold)}</b> • Bounty: <b>${obNum(p.bounty)}</b> • Fame/Infamy: <b>${obNum(p.fame)}/${obNum(p.infamy)}</b></div>
      <div class="row" style="margin-top:4px">${weaponState} ${p.sneaking ? '<span class="pill warn">Sneaking</span>' : ''} ${p.in_combat ? '<span class="pill err">Combat</span>' : ''}</div>
      <div class="muted" style="margin-top:6px">Gear: ${esc(gearText)}</div>
      <div class="muted">Factions: ${esc(facText)}</div>
    </div>
    <div class="card"><h3>Services &amp; Scene</h3>
      <div class="stat-line">Active scene: <b>${s.active_scene ? esc(s.active_scene.kind + ' #' + s.active_scene.scene_id) : 'Idle'}</b> • Mic: <b>${s.mic_active ? 'ON' : 'OFF'}</b></div>
      <div class="muted">Model slot: ${s.worker_busy ? esc(s.worker_kind) : 'idle'} • Capturing: ${s.capturing ? 'speaking' : 'waiting'} • Actions: ${s.actions_enabled ? 'Enabled' : 'Disabled'}</div>
      <div class="muted">Session: ${esc(s.session_state || 'unknown')}${s.session_end_reason ? ' (' + esc(s.session_end_reason) + ')' : ''} • Listen In: ${s.listen_in ? 'ON' : 'OFF'}</div>
      <div class="muted">World feed: ${esc(worldFeed)} • Pipeline: ${esc(pipeline)}</div>
      <div class="row" style="margin-top:8px">${badge(sv.llm, 'LLM')}${badge(sv.stt, 'Whisper STT')}${badge(sv.voice_clone, 'Voice Clone')}</div>
      <div class="muted" style="margin-top:8px">Indexed: ${s.canon_npc_count || 0} NPCs • ${s.map_marker_count || 0} Markers • ${s.book_count || 0} Books</div>
    </div>
    <div class="card"><h3>DM Game Director</h3>
      <div class="stat-line">Archetype: <b>${esc(dm.archetype || 'balanced')}</b> • Mood: <b>${esc(dm.mood || 'immersive')}</b></div>
      <div class="muted">${esc(dm.notes || 'No active custom DM thread notes set (edit in World & Quests).')}</div>
    </div>`;

  const actors = s.nearby_actors || [];
  document.getElementById('nearby-count').textContent = actors.length;
  document.getElementById('nearby-actors-wrap').innerHTML = actors.length ? `
    <table><thead><tr><th>Name</th><th>Role</th><th>Dist</th><th>Disp</th><th>Activity</th><th>Gear</th><th></th></tr></thead><tbody>
    ${actors.map(a => `<tr>
      <td><b>${esc(a.hud_name || a.name)}</b><div class="muted">${esc(a.race)} ${esc(a.sex)}</div></td>
      <td>${esc(a.canon_name || a.class_name || 'Local')}<div class="muted">${esc(a.ref)}</div></td>
      <td>${Math.round(a.distance)}</td>
      <td>${a.disposition}${a.sees_player ? ' <span class="pill ok">Sees you</span>' : ''}</td>
      <td>${esc(a.activity)}</td>
      <td class="muted">${esc((a.equipment || []).map(g => g.name).join(', ') || 'None')}</td>
      <td><button class="btn" onclick="inspectNpcFromStatus('${esc(a.ref)}')">Inspect</button></td>
    </tr>`).join('')}
    </tbody></table>` : '<div class="muted">No living actors detected nearby (launch Oblivion &amp; load a save).</div>';

  const feedHtml = (s.recent_events || []).slice().reverse().map(formatEvent).join('') || '<div class="muted">No events recorded yet in this session.</div>';
  const feedEl = document.getElementById('status-events');
  if (feedHashChanged(feedHtml)) {
    const prevTop = feedEl.scrollTop;
    feedEl.innerHTML = feedHtml;
    feedEl.scrollTop = prevTop;
  }
  renderPlayerViews(s);
}
function feedHashChanged(next) {
  if (next === lastStatusHash) return false;
  lastStatusHash = next;
  return true;
}

function ledgerRow(label, value) {
  return `<div class="ledger-row"><span class="muted">${esc(label)}</span><b>${esc(value)}</b></div>`;
}
function skillRows(skills, filter = null) {
  const rows = Object.entries(skills || {}).filter(([name]) => !filter || filter.some(x => name.toLowerCase().includes(x))).sort((a, b) => a[0].localeCompare(b[0]));
  return rows.map(([name, value]) => `<div class="skill-row"><span>${artIcon(SKILL_ART(name))}${esc(name)}</span><span class="skill-meter"><i style="width:${Math.max(0, Math.min(100, Number(value) || 0))}%"></i></span><span class="value">${Math.round(Number(value) || 0)}</span></div>`).join('') || '<div class="muted">No skill snapshot available yet.</div>';
}
function spellbookHtml(spells) {
  const list = Array.isArray(spells) ? spells : [];
  if (!list.length) return '<div class="muted">No spells known yet (or no live player snapshot).</div>';
  const groups = {};
  for (const sp of list) {
    const key = sp.type === 'Spell' ? (sp.school || 'Other') : (sp.type === 'Lesser Power' ? 'Lesser Powers' : sp.type + 's');
    (groups[key] = groups[key] || []).push(sp);
  }
  const order = ['Alteration', 'Conjuration', 'Destruction', 'Illusion', 'Mysticism', 'Restoration', 'Other', 'Powers', 'Lesser Powers', 'Abilitys', 'Diseases'];
  const label = k => k === 'Abilitys' ? 'Abilities' : k;
  return Object.keys(groups).sort((a, b) => (order.indexOf(a) + 99) % 99 - (order.indexOf(b) + 99) % 99).map(k => `
    <div class="spell-group"><h4>${schoolIcon(k)}${esc(label(k))} <span class="muted">(${groups[k].length})</span></h4>
    ${groups[k].sort((a, b) => a.name.localeCompare(b.name)).map(sp => `<div class="skill-row"><span>${esc(sp.name)}</span><span class="muted">${sp.cost != null && sp.type !== 'Ability' ? esc(sp.cost) + ' magicka' : ''}</span></div>`).join('')}
    </div>`).join('');
}
function renderPlayerViews(s) {
  const p = s.player || {};
  const skills = p.skills || {};
  const attributes = p.attributes || {};
  const stats = p.stats || {};
  const hp = `${obNum(p.hp)} / ${obNum(p.base_hp)}`;
  const mp = `${obNum(p.mp)} / ${obNum(p.base_mp)}`;
  const fp = `${obNum(p.fp)} / ${obNum(p.base_fp)}`;
  const location = p.whereabouts || p.cell || 'Cyrodiil';
  const gear = p.equipment_detailed || p.equipment || [];
  const factions = p.factions_detailed || p.factions || [];
  const factionRows = factions.map(f => {
    const name = typeof f === 'string' ? f : f.name;
    const rank = typeof f === 'string' ? '' : (f.rank_title || ('Rank ' + (f.rank ?? 0)));
    return `<div class="ledger-row"><span>${esc(name)}</span><span class="muted">${esc(rank)}</span></div>`;
  }).join('') || '<div class="muted">No faction membership was reported.</div>';
  const gearRows = gear.map(g => {
    const name = typeof g === 'string' ? g : g.name;
    const kind = typeof g === 'string' ? '' : g.kind;
    return `<div class="ledger-row"><span>${esc(name)}</span><span class="muted">${esc(kind)}</span></div>`;
  }).join('') || '<div class="muted">No equipped items were reported.</div>';

  document.getElementById('character-cards').innerHTML = `
    <div class="card">${ledgerRow('Identity', p.name || 'Traveler')}${ledgerRow('Race / sex', `${p.race || 'Unknown'} / ${p.sex || 'Unknown'}`)}${ledgerRow('Class / level', `${p.class_name || 'Unknown'} / ${obNum(p.level)}`)}</div>
    <div class="card">${ledgerRow('Whereabouts', location)}${ledgerRow('Date', p.date_label || 'Waiting for calendar')}${ledgerRow('Weather', p.weather || 'Unknown')}${ledgerRow('World state', p.in_combat == null ? 'Unknown' : p.in_combat ? 'Combat' : p.sneaking == null ? 'Out of combat' : (p.sneaking ? 'Sneaking' : 'At ease'))}</div>
    <div class="card">${ledgerRow('Health', hp)}${ledgerRow('Magicka', mp)}${ledgerRow('Fatigue', fp)}${ledgerRow('Armor rating', p.armor_rating ?? 'Unavailable')}</div>`;
  const attributeRows = Object.entries(attributes).sort((a,b) => a[0].localeCompare(b[0])).map(([name,value]) => ledgerRow(name, value)).join('') || '<div class="muted">No attribute snapshot available yet.</div>';
  const statLabels = {
    encumbrance:'Encumbrance', spell_absorb_chance:'Spell absorb chance', spell_reflect_chance:'Spell reflect chance',
    swim_speed_multiplier:'Swim speed', detect_life_range:'Detect life range', resist_fire:'Resist fire',
    resist_frost:'Resist frost', resist_disease:'Resist disease', resist_magic:'Resist magic',
    resist_normal_weapons:'Resist normal weapons', resist_paralysis:'Resist paralysis',
    resist_poison:'Resist poison', resist_shock:'Resist shock'
  };
  const statRows = Object.entries(stats).filter(([key]) => statLabels[key]).sort((a,b) => statLabels[a[0]].localeCompare(statLabels[b[0]])).map(([key,value]) => ledgerRow(statLabels[key], Math.round(Number(value)||0))).join('');
  void attributeRows; void factionRows;
  obSet('character-skills', skillCards(skills) + (statRows ? `<div class="ob-spec"><h4>Combat &amp; Resistance</h4>${statRows}</div>` : ''));
  obSet('character-factions', guildRows(factions));

  document.getElementById('magic-cards').innerHTML = `
    <div class="card">${ledgerRow('Current magicka', mp)}${ledgerRow('Magicka reserve', p.base_mp || 0)}${ledgerRow('Weapon state', p.weapon_out ? (p.equipped_weapon || 'Weapon drawn') : 'Sheathed')}</div>
    <div class="card">${ledgerRow('Mysticism', skills.Mysticism ?? 0)}${ledgerRow('Alteration', skills.Alteration ?? 0)}${ledgerRow('Conjuration', skills.Conjuration ?? 0)}${ledgerRow('Destruction', skills.Destruction ?? 0)}</div>`;
  obSet('magic-skills', skillCards(skills, OB_SPECS[1][1]));
  document.getElementById('spellbook').innerHTML = spellbookHtml(p.spells);

  document.getElementById('inventory-cards').innerHTML = `
    <div class="card ob-purse">${obImg('menus/icons/clutter/icongold', '', 'Gold')}${ledgerRow('World update', s.world_age_seconds == null ? 'Time unknown' : s.world_age_seconds + 's ago')}${ledgerRow('Gold', obNum(p.gold))}${ledgerRow('Armor rating', p.armor_rating ?? 'Unavailable')}${ledgerRow('Clothing value', obNum(p.clothing_value))}</div>
    <div class="card">${ledgerRow('Equipped weapon', p.equipped_weapon || 'None reported')}${ledgerRow('Combat state', p.in_combat == null ? 'Unknown' : p.in_combat ? 'In combat' : 'Not in combat')}${ledgerRow('Fists', p.fists_out == null ? 'Unknown' : p.fists_out ? 'Raised' : 'Lowered')}</div>`;
  void gearRows;
  packItems = Array.isArray(p.inventory) ? p.inventory : null;
  packMissing = !!packItems && !packItems.length && gear.length > 0;
  obSet('inventory-list', kitHtml(gear));
  renderPack();
  renderArt(p);
}

async function loadTimelines() {
  const data = await api('/api/timelines');
  const worlds = data.worlds || [];
  document.getElementById('worlds-list').innerHTML = worlds.map(w => `
    <span class="pill ${w.active ? 'ok' : ''}" style="padding:6px 12px">
      <b>${esc(w.world_id)}</b> (${w.event_count} events, ${w.checkpoint_count} saves)
      ${w.active ? ' • Active' : ` <button class="btn" style="margin-left:6px" onclick="switchWorld('${esc(w.world_id)}')">Load World</button>`}
    </span>`).join('') || '<span class="muted">No saves/worlds recorded yet.</span>';

  const tls = data.timelines || [];
  document.getElementById('timelines-list').innerHTML = tls.length ? `<table><thead><tr><th>Timeline</th><th>Stats</th><th>Action</th></tr></thead><tbody>
    ${tls.map(t => `<tr>
      <td><b>${esc(t.label)}</b><div class="muted">${esc(t.world_id)} / ${esc(t.timeline_id)} ${t.parent_id ? '← ' + esc(t.parent_id) : ''}</div></td>
      <td>${t.event_count} events • ${t.memory_count || 0} memories • ${t.named_npc_count || 0} named NPCs</td>
      <td>${t.active ? '<span class="pill ok">Active</span>' : `<button class="btn" onclick="switchTimeline('${esc(t.timeline_id)}','${esc(t.world_id)}')">Switch</button> <button class="btn danger" onclick="deleteTimeline('${esc(t.timeline_id)}','${esc(t.world_id)}')">Delete</button>`}</td>
    </tr>`).join('')}
  </tbody></table>` : '<div class="muted">No timelines found.</div>';

  const cps = [];
  for (const t of tls) {
    for (const c of (t.checkpoints || [])) cps.push({ ...c, timeline_id: t.timeline_id, timeline_label: t.label });
  }
  document.getElementById('checkpoints-list').innerHTML = cps.length ? `<table><thead><tr><th>Checkpoint ID</th><th>Timeline</th><th>Game Day</th><th>Saved</th><th>Action</th></tr></thead><tbody>
    ${cps.map(c => `<tr>
      <td><b>${esc(c.checkpoint_id)}</b><div class="muted">${esc(c.label || c.save_slot || 'Co-save')}</div></td>
      <td>${esc(c.timeline_label)} (${esc(c.timeline_id)})</td>
      <td>Day ${Number(c.game_days || 0).toFixed(2)}</td>
      <td class="muted">${new Date((c.created_at || 0) * 1000).toLocaleString()}</td>
      <td><button class="btn" onclick="branchCheckpoint('${esc(c.checkpoint_id)}')">Branch Here</button></td>
    </tr>`).join('')}
  </tbody></table>` : '<div class="muted">No co-save checkpoints recorded yet (save in Oblivion to create one).</div>';
}
async function createTimeline() {
  const label = document.getElementById('new-tl-label').value.trim() || 'New Timeline';
  await api('/api/timelines', { method: 'POST', body: JSON.stringify({ action: 'create', label }) });
  document.getElementById('new-tl-label').value = '';
  loadTimelines(); loadStatus();
}
async function switchWorld(world_id) {
  await api('/api/timelines', { method: 'POST', body: JSON.stringify({ action: 'switch_world', world_id, timeline_id: 'main' }) });
  loadTimelines(); loadStatus();
}
async function switchTimeline(id, world_id) {
  await api('/api/timelines', { method: 'POST', body: JSON.stringify({ action: 'switch', timeline_id: id, world_id }) });
  loadTimelines(); loadStatus();
}
async function branchCheckpoint(checkpoint_id) {
  await api('/api/timelines', { method: 'POST', body: JSON.stringify({ action: 'branch_checkpoint', checkpoint_id }) });
  loadTimelines(); loadStatus();
}
async function deleteTimeline(id, world_id) {
  await api('/api/timelines', { method: 'POST', body: JSON.stringify({ action: 'delete', timeline_id: id, world_id }) });
  loadTimelines();
}

function setNpcFilter(f, btn) {
  npcFilter = f;
  ['all','met','nearby','bio'].forEach(k => document.getElementById('flt-' + k).classList.remove('active'));
  if (btn) btn.classList.add('active');
  searchNpcs(true);
}
function searchFactionNpcs(facName) {
  const clean = String(facName || '').replace(/\s*\([^)]*\)$/, '').trim();
  npcFilter = 'all';
  ['all','met','nearby','bio'].forEach(k => document.getElementById('flt-' + k).classList.remove('active'));
  document.getElementById('flt-all').classList.add('active');
  document.getElementById('npc-search').value = clean;
  openTab('npcs', document.querySelector('.side-nav button[data-tab="npcs"]'));
}
function bioBadge(src) {
  if (src === 'custom') return '<span class="pill ok">Custom Bio</span>';
  if (src === 'modded-evolving') return '<span class="pill warn">Living Bio · Modded</span>';
  if (src === 'evolving') return '<span class="pill warn">Living Bio</span>';
  if (src === 'curated') return '<span class="pill info">Curated UESP Bio</span>';
  if (src === 'generated') return '<span class="pill warn">AI Generated Bio</span>';
  if (src === 'canon') return '<span class="pill">Oblivion.esm Canon Bio</span>';
  return '';
}
function renderNpcItems() {
  document.getElementById('npc-total').textContent = npcTotal;
  document.getElementById('npc-list').innerHTML = npcItems.map(n => `
    <div class="list-item ${n.form_id === selectedNpc ? 'active' : ''}" data-fid="${esc(n.form_id)}" onclick="selectNpc(this.dataset.fid)">
      <div><b>${esc(n.hud_name || n.name)}</b> <span class="muted">${esc(n.form_id)}</span>
        ${n.nearby ? '<span class="pill ok">Nearby</span>' : ''}
        ${n.turns > 0 ? `<span class="pill info">${n.turns} turns</span>` : ''}
        ${bioBadge(n.bio_source)}
      </div>
      <div class="muted">${esc(n.subtitle || '')}</div>
    </div>`).join('') || '<div class="muted" style="padding:10px">No matching NPCs found.</div>';
  document.getElementById('npc-pager').innerHTML = `
    <span class="muted">Showing ${npcItems.length} of ${npcTotal}</span>
    ${npcItems.length < npcTotal ? '<button class="btn" onclick="loadMoreNpcs()">Load 100 More</button>' : ''}`;
}
async function searchNpcs(reset = true) {
  const seq = ++npcSearchSeq;
  if (reset) {
    npcOffset = 0;
    npcItems = [];
  }
  const q = document.getElementById('npc-search').value.trim();
  const data = await api('/api/npcs?q=' + encodeURIComponent(q) + '&filter=' + encodeURIComponent(npcFilter) + '&limit=100&offset=' + npcOffset);
  if (seq !== npcSearchSeq) return;
  npcTotal = data.total || 0;
  const page = data.items || [];
  npcItems = reset ? page : npcItems.concat(page);
  npcOffset = npcItems.length;
  renderNpcItems();
}
function loadMoreNpcs() {
  searchNpcs(false);
}
async function selectNpc(fid) {
  selectedNpc = fid;
  document.querySelectorAll('#npc-list .list-item').forEach(el => {
    el.classList.toggle('active', el.dataset.fid === fid);
  });
  const d = await api('/api/npc/' + encodeURIComponent(fid));
  const c = d.canon || {};
  const meta = d.meta || {};
  const rel = d.relationship || {};
  const perms = (d.permanent_memories || []).map(m => `
    <div class="row" style="justify-content:space-between;padding:5px 0;border-bottom:1px solid #2b241b">
      <span><span class="pill">imp ${m.importance}</span> ${esc(m.summary)}</span>
      <button class="btn danger" onclick="delPerm(${m.id})">×</button>
    </div>`).join('') || '<div class="muted">No permanent memories yet.</div>';
  const recent = (d.recent_memories || []).map(r => `
    <div class="feed-row"><span class="pill">${esc(r.kind)}</span> <b>${esc(r.speaker)}:</b> ${esc(r.text || '(muffled voices)')} <span class="muted">Day ${Number(r.game_days || 0).toFixed(2)}</span></div>
  `).join('') || '<div class="muted">No conversations recorded yet.</div>';
  const facsHtml = (c.factions || []).length
    ? (c.factions || []).map(f => `<button class="pill" style="cursor:pointer" data-fac="${esc(f)}" onclick="searchFactionNpcs(this.dataset.fac)">${esc(f)}</button>`).join(' ')
    : '<span class="muted">None</span>';
  const linesHtml = (d.canon_lines || []).length
    ? `<div class="muted" style="margin:6px 0"><b>Bethesda Canon Dialogue:</b> ${d.canon_lines.map(l => '"' + esc(l) + '"').join(' / ')}</div>`
    : '';
  document.getElementById('npc-detail').innerHTML = `
    <div class="row" style="justify-content:space-between">
      <h2 style="margin:0">${esc(d.hud_name || d.display_name || c.name || fid)} <span class="muted">${esc(fid)}</span></h2>
      ${bioBadge(d.bio_source)}
    </div>
    <div class="muted" style="margin-top:4px">${esc(meta.base_name && meta.base_name !== d.display_name ? 'Base NPC: ' + meta.base_name + ' (' + meta.base_id + ') • ' : '')}${esc(meta.race || c.race || '')} ${esc(meta.sex || c.sex || '')} • ${esc(c.class_name || 'Resident')} • Voice: ${esc(d.voice_profile || c.voice_profile || '')}</div>
    <div class="row" style="margin:6px 0;gap:5px"><span class="muted">Factions:</span> ${facsHtml}</div>
    <div class="muted" style="margin:6px 0"><b>Known locations:</b> ${esc((c.locations || []).join(', ') || 'Unknown')}</div>
    ${(d.services || []).length ? `<div class="muted" style="margin:6px 0"><b>Services:</b> ${esc(d.services.join(', '))}</div>` : ''}
    ${(d.packages || []).length ? `<div class="muted" style="margin:6px 0"><b>Daily Schedule:</b> ${esc(d.packages.join(', '))}</div>` : ''}
    ${d.agenda ? `<div class="muted" style="margin:6px 0"><b>Role Agenda:</b> ${esc(d.agenda)}</div>` : ''}
    ${d.expertise_note ? `<div class="muted" style="margin:6px 0"><b>Expertise Bounds:</b> ${esc(d.expertise_note)}</div>` : ''}
    ${d.canon_bio ? `<div class="muted" style="margin:6px 0"><b>True Oblivion Canon Bio:</b> ${esc(d.canon_bio)}</div>` : ''}
    ${d.notable_bio ? `<div class="muted" style="margin:6px 0"><b>Curated Notable Bio:</b> ${esc(d.notable_bio)}</div>` : ''}
    ${d.evolving_bio ? `<div class="card" style="margin:8px 0"><b>Living Bio</b> <span class="muted">evolution ${Number(d.evolving_bio.evolution_count || 0)}</span><div class="muted" style="margin-top:5px">${esc(d.evolving_bio.rendered_bio || '')}</div>${d.evolving_bio.profile && d.evolving_bio.profile.arc ? `<div class="muted" style="margin-top:5px"><b>Arc:</b> ${esc(d.evolving_bio.profile.arc)}</div>` : ''}</div>` : ''}
    ${linesHtml}
    <label>Active Sticky Bio (Pre-populated with True Bio; Edit to Override)</label>
    <textarea id="npc-bio-text">${esc(d.effective_bio || '')}</textarea>
    <div class="row" style="margin-top:6px">
      <button class="btn" onclick="saveBio('${esc(fid)}')">Save Custom Bio</button>
      ${d.has_custom_bio ? `<button class="btn danger" onclick="resetBio('${esc(fid)}')">Reset to Canon Bio</button>` : ''}
    </div>
    <div class="row" style="margin-top:12px">
      <div style="width:140px"><label>Disposition Delta</label><input id="rel-delta" type="number" value="${rel.disposition_delta || 0}" /></div>
      <div style="flex:1"><label>Relationship Notes</label><input id="rel-notes" value="${esc(rel.notes || '')}" placeholder="Trust note…" /></div>
      <button class="btn" style="margin-top:20px" onclick="saveRel('${esc(fid)}')">Update Trust</button>
    </div>
    <h3 style="margin-top:14px">Permanent Memories</h3>
    ${perms}
    <div class="row" style="margin-top:8px">
      <input id="new-perm-text" placeholder="Add permanent memory…" style="flex:1" />
      <button class="btn" onclick="addPerm('${esc(fid)}')">Add</button>
    </div>
    <div class="row" style="justify-content:space-between;margin-top:14px">
      <h3 style="margin:0">Conversation History (${(d.recent_memories || []).length})</h3>
      <button class="btn danger" onclick="clearRecent('${esc(fid)}')">Clear Transcript</button>
    </div>
    <div style="max-height:240px;overflow-y:auto;margin-top:6px">${recent}</div>`;
}
async function saveBio(fid) {
  const bio_text = document.getElementById('npc-bio-text').value;
  await api('/api/npc/' + encodeURIComponent(fid) + '/bio', { method: 'POST', body: JSON.stringify({ bio_text }) });
  selectNpc(fid); searchNpcs(true);
}
async function resetBio(fid) {
  await api('/api/npc/' + encodeURIComponent(fid) + '/bio', { method: 'DELETE', body: '{}' });
  selectNpc(fid); searchNpcs(true);
}
async function saveRel(fid) {
  const disposition_delta = parseInt(document.getElementById('rel-delta').value || '0', 10);
  const notes = document.getElementById('rel-notes').value;
  await api('/api/npc/' + encodeURIComponent(fid) + '/relationship', { method: 'POST', body: JSON.stringify({ disposition_delta, notes }) });
  selectNpc(fid);
}
async function addPerm(fid) {
  const summary = document.getElementById('new-perm-text').value.trim();
  if (!summary) return;
  await api('/api/npc/' + encodeURIComponent(fid) + '/memories', { method: 'POST', body: JSON.stringify({ summary, importance: 7 }) });
  selectNpc(fid);
}
async function delPerm(id) {
  await api('/api/npc/' + encodeURIComponent(selectedNpc) + '/memories', { method: 'DELETE', body: JSON.stringify({ id }) });
  selectNpc(selectedNpc);
}
async function clearRecent(fid) {
  await api('/api/npc/' + encodeURIComponent(fid) + '/recent', { method: 'DELETE', body: '{}' });
  selectNpc(fid); searchNpcs();
}

async function loadWorld() {
  const showAll = document.getElementById('faction-all-toggle')?.checked ? '1' : '0';
  const [wk, w] = await Promise.all([api('/api/world_knowledge'), api('/api/world?all_factions=' + showAll)]);
  document.getElementById('wk-text').value = wk.raw || '';
  const dm = w.dm_config || {};
  document.getElementById('dm-archetype').value = dm.archetype || 'balanced';
  document.getElementById('dm-mood').value = dm.mood || 'immersive';
  document.getElementById('dm-notes').value = dm.notes || '';
  document.getElementById('quests-list').innerHTML = (w.quests || []).map(q => `
    <div style="padding:7px 0;border-bottom:1px solid var(--border)">
      <div class="row" style="justify-content:space-between">
        <span><b>${esc(q.title)}</b> <span class="pill ${q.status === 'active' ? 'info' : 'ok'}">${esc(q.status)}</span></span>
        <span>
          ${q.status === 'active' ? `<button class="btn" onclick="setQuest(${q.id},'completed')">Complete</button>` : `<button class="btn" onclick="setQuest(${q.id},'active')">Reactivate</button>`}
          <button class="btn danger" onclick="delQuest(${q.id})">×</button>
        </span>
      </div>
      <div class="muted">${esc(q.giver_name ? 'From ' + q.giver_name + ': ' : '')}${esc(q.objective)}</div>
    </div>`).join('') || '<div class="muted">No organic quests active.</div>';
  document.getElementById('rumors-list').innerHTML = (w.active_rumors || []).map(r => `
    <div style="padding:6px 0;border-bottom:1px solid var(--border)">
      <div><b>${esc(r.id)}</b> <span class="pill">${r.ago_days >= 3 ? 'Known across Cyrodiil' : 'Spreading locally'}</span></div>
      <div class="muted">${esc(r.fact)}</div>
    </div>`).join('') || '<div class="muted">No quest-stage rumors active in current save state yet.</div>';
  const chr = (w.chronicle || []).map(c => `
    <div class="row" style="justify-content:space-between;padding:4px 0;border-bottom:1px solid #2b241b">
      <span>• <b>${esc(c.event_type)}</b>: ${esc(c.summary)} <span class="muted">(${esc(c.location || 'Cyrodiil')})</span></span>
      <button class="btn danger" onclick="delChronicle(${c.id})">×</button>
    </div>`).join('');
  const leg = (w.legend || []).map(l => `<div>★ ${esc(l.summary)}</div>`).join('');
  document.getElementById('chronicle-list').innerHTML = (leg ? '<h3>Player Legend</h3>' + leg : '') + '<h3 style="margin-top:8px">Chronicle</h3>' + (chr || '<div class="muted">Quiet across Cyrodiil so far.</div>');
  // The Player Legend and Chronicle tabs have their own panels; they stayed on "Loading…" because only the World
  // tab's list was ever filled.
  const legendPanel = document.getElementById('legend-panel');
  if (legendPanel) legendPanel.innerHTML = deedsHtml(w.legend || []);
  const chroniclePanel = document.getElementById('chronicle-panel');
  if (chroniclePanel) chroniclePanel.innerHTML = courierHtml(w.chronicle || [], w.legend || []);
  worldFactions = w.factions || [];
  const majCnt = w.major_factions_count ?? worldFactions.length;
  const totCnt = w.total_esm_factions ?? worldFactions.length;
  document.getElementById('factions-count').textContent = `${majCnt} major / ${totCnt} total ESM`;
  renderFactions();
}
function renderFactions() {
  const q = (document.getElementById('faction-search')?.value || '').trim().toLowerCase();
  const rows = worldFactions.filter(f => {
    if (!q) return true;
    const hay = [f.name, f.editor_id, f.form_id, ...(f.ranks || [])].join(' ').toLowerCase();
    return hay.includes(q);
  });
  document.getElementById('factions-list').innerHTML = rows.map(f => `
    <div style="padding:7px 4px;border-bottom:1px solid #2b241b">
      <div class="row" style="justify-content:space-between">
        <span><b>${esc(f.name)}</b> <span class="pill info">${f.member_count || 0} NPCs</span> <span class="muted">${esc(f.editor_id || '')} (${esc(f.form_id || '')})</span></span>
        <button class="btn" data-fac="${esc(f.name)}" onclick="searchFactionNpcs(this.dataset.fac)">View NPCs</button>
      </div>
      ${(f.ranks && f.ranks.length) ? `<div class="muted" style="margin-top:3px">Ranks: ${f.ranks.map(esc).join(' → ')}</div>` : ''}
    </div>`).join('') || '<div class="muted">No matching factions found.</div>';
}
async function addLegend() {
  const summary = document.getElementById('new-leg-text').value.trim();
  if (!summary) return;
  await api('/api/legend', { method: 'POST', body: JSON.stringify({ summary }) });
  document.getElementById('new-leg-text').value = '';
  loadWorld();
}
async function addChronicle() {
  const summary = document.getElementById('new-chr-text').value.trim();
  const location = document.getElementById('new-chr-loc').value.trim();
  if (!summary) return;
  await api('/api/chronicle', { method: 'POST', body: JSON.stringify({ summary, location }) });
  document.getElementById('new-chr-text').value = '';
  document.getElementById('new-chr-loc').value = '';
  loadWorld();
}
async function delChronicle(id) {
  await api('/api/chronicle', { method: 'DELETE', body: JSON.stringify({ id }) });
  loadWorld();
}
async function saveDmConfig() {
  const archetype = document.getElementById('dm-archetype').value;
  const mood = document.getElementById('dm-mood').value;
  const notes = document.getElementById('dm-notes').value;
  const res = await api('/api/dm', { method: 'POST', body: JSON.stringify({ archetype, mood, notes }) });
  document.getElementById('dm-status').textContent = res.ok ? 'Saved & active immediately.' : 'Error saving.';
}
async function saveWorldKnowledge() {
  const raw = document.getElementById('wk-text').value;
  const res = await api('/api/world_knowledge', { method: 'POST', body: JSON.stringify({ raw }) });
  document.getElementById('wk-status').textContent = res.ok ? `Saved (${res.enabled ? res.mode : 'disabled'})` : 'Save failed';
}
async function createQuest() {
  const title = document.getElementById('nq-title').value.trim();
  const objective = document.getElementById('nq-obj').value.trim();
  if (!title || !objective) return;
  await api('/api/quests', { method: 'POST', body: JSON.stringify({ action: 'create', title, objective }) });
  document.getElementById('nq-title').value = '';
  document.getElementById('nq-obj').value = '';
  loadWorld();
}
async function setQuest(id, status) {
  await api('/api/quests', { method: 'POST', body: JSON.stringify({ id, status }) });
  loadWorld();
}
async function delQuest(id) {
  await api('/api/quests', { method: 'DELETE', body: JSON.stringify({ id }) });
  loadWorld();
}

async function loadSettings() {
  const d = await api('/api/settings');
  const s = d.settings || {};
  const field = (k, lbl) => `<label>${lbl}</label><input id="set-${k}" value="${esc(s[k] ?? '')}" />`;
  document.getElementById('settings-form').innerHTML = `
    <div class="notice-note"><b>Voice-only control:</b> this panel has no typed Quick Chat. The bridge keeps your configured keys. F7 also toggles the microphone and F8 toggles listening independently.</div>
    <div class="grid">
      <div>${field('backend','Model Backend (local / gemini)')}${field('model','Local Model Name')}${field('openai_base_url','Local OpenAI Base URL')}${field('actions_enabled','Enable Gameplay Actions (1/0)')}${field('auto_open_browser','Auto-Open Browser Panel (1/0)')}${field('show_console','Show Live Python Console Window (1/0)')}</div>
      <div>${field('clone_server_url','Voice Clone Server URL')}${field('stt_url','Whisper STT URL')}${field('radiant','Radiant NPC Talks (1/0)')}${field('ambient_barks','Ambient Barks (1/0)')}</div>
      <div>${field('hotkey_talk','Talk / Greet NPC Hotkey (default K)')}${field('hotkey_mic','Mic Toggle Hotkey (default V)')}${field('hotkey_listen','Listen In Hotkey (default L)')}${field('hotkey_describe','Speak to NPCs Hotkey (default O)')}${field('hotkey_accept','Accept Item (Y)')}${field('hotkey_decline','Decline Item (N)')}</div>
    </div>
    <label style="display:flex;gap:8px;align-items:center;margin-top:10px"><input type="checkbox" id="set-male_npcs_flirt" style="width:auto" ${s.male_npcs_flirt === '1' ? 'checked' : ''} /> Male NPCs flirt with the player (off: only women and allowed female creatures do; applies on the next line)</label>
    <div class="muted">Target INI: ${esc(d.ini_path || '')}</div>`;
}
async function saveSettings() {
  const keys = ['backend','model','openai_base_url','actions_enabled','auto_open_browser','show_console','clone_server_url','stt_url','radiant','ambient_barks','hotkey_talk','hotkey_mic','hotkey_listen','hotkey_describe','hotkey_accept','hotkey_decline'];
  const body = {};
  for (const k of keys) body[k] = document.getElementById('set-' + k).value;
  body.male_npcs_flirt = document.getElementById('set-male_npcs_flirt').checked ? '1' : '0';
  const res = await api('/api/settings', { method: 'POST', body: JSON.stringify(body) });
  document.getElementById('settings-status').textContent = res.ok ? 'Saved to INI & applied live in bridge.' : (res.error || 'Error');
  loadStatus();
}

async function loadDiagnostics() {
  const d = await api('/api/diagnostics');
  document.getElementById('diag-summary').innerHTML = `
    <div class="card"><h3>Knowledge &amp; ESM Index</h3>
      <div>Canon NPCs: <b>${d.canon_count}</b></div>
      <div>Map Markers: <b>${d.map_marker_count}</b> • Books: <b>${d.book_count}</b></div>
      <div>Curated Lore: <b>${d.curated_lore_count}</b> • Notable Bios: <b>${d.notable_bio_count}</b></div>
    </div>
    <div class="card"><h3>Database &amp; Runtime</h3>
      <div class="muted">${esc(d.db_path)}</div>
      <div>Events: <b>${d.db_stats?.events || 0}</b> • Named NPCs: <b>${d.db_stats?.named_npcs || 0}</b></div>
      <div>Checkpoints: <b>${d.db_stats?.checkpoints || 0}</b> • Permanent Memories: <b>${d.db_stats?.memories || 0}</b></div>
    </div>`;
  document.getElementById('diag-errors').textContent = (d.errors || []).join('\n') || 'No warnings or errors detected in recent logs.';
  document.getElementById('diag-bridge').textContent = d.bridge_log_tail || '(empty)';
  document.getElementById('diag-plugin').textContent = d.plugin_log_tail || '(empty)';
  document.getElementById('diag-voice').textContent = (d.voice_log_tail || '') + (d.voice_stderr_tail ? '\n--- STDERR ---\n' + d.voice_stderr_tail : '') || '(empty)';
}

async function loadHealth(probe) {
  const d = await api('/api/health' + (probe ? '?probe=1' : ''));
  const checks = (d.checks || []).map(c => `<p><span class="pill ${c.ok ? 'ok' : 'warn'}">${c.ok ? 'OK' : 'CHECK'}</span> <b>${esc(c.name)}</b> — ${esc(c.detail)}</p>`).join('');
  const t = d.totals || {};
  document.getElementById('health-content').innerHTML = `<p><b>${d.ok ? 'Ready for use' : 'Needs attention'}</b> · Worlds: ${esc(t.worlds || 0)} · Events: ${esc(t.events || 0)} · Memories: ${esc(t.memories || 0)}</p>${checks}`;
}
async function refreshStatusSafely() {
  if (document.hidden) return;
  try { await loadStatus(); } catch (_) { /* api() updates the connection banner */ }
}
function restoreTabFromBrowser() {
  let name = location.hash.slice(1).toLowerCase();
  if (/^map-(world|local)$/.test(name)) { MAPV.view = name.slice(4); name = 'map'; }
  if (!VALID_TABS.has(name)) {
    try { name = localStorage.getItem('oblivion.activeTab') || 'status'; } catch (_) { name = 'status'; }
  }
  openTab(name, null, { restore: true });
}
const menuToggle = document.getElementById('mobile-menu-toggle');
if (menuToggle) menuToggle.addEventListener('click', () => {
  const nav = document.getElementById('side-nav');
  const open = nav && nav.classList.toggle('open');
  menuToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
});
const retryButton = document.getElementById('connection-retry');
if (retryButton) retryButton.addEventListener('click', refreshStatusSafely);
window.addEventListener('hashchange', restoreTabFromBrowser);
window.addEventListener('unhandledrejection', event => { showConnectionError(event.reason); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshStatusSafely(); });
restoreTabFromBrowser();
renderArt({});
obSet('character-skills', skillCards({}));
obSet('magic-skills', skillCards({}, OB_SPECS[1][1]));
refreshStatusSafely();
setInterval(refreshStatusSafely, 3000);
</script>
</body>
</html>
"""


# ---- live map (world + local) from the player's load order; the pose is the 500 ms world snapshot ----
def _map_service(engine: SceneEngine):
    from . import live_map
    root = Path(engine.config.root)
    return live_map.service(root, root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat" / "map_cache")


def _map_pose(engine: SceneEngine) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """(pose, actors, last outdoor spot) from the latest snapshot; headings in radians, clockwise from north."""
    world = engine.world
    if world is None:
        return {}, [], {}
    c, pl = world.cell, world.player
    pose = {"x": pl.pos[0], "y": pl.pos[1], "z": pl.pos[2], "heading": math.radians(pl.heading or 0.0),
            "cell_id": c.id, "cell_name": c.name, "interior": bool(c.interior),
            "world_id": "" if c.interior else c.worldspace, "world_name": "" if c.interior else c.worldspace_name}
    actors = []
    for a in world.actors:
        if not a.pos:
            continue
        actors.append({"id": a.ref, "name": a.name, "x": a.pos[0], "y": a.pos[1], "z": a.pos[2],
                       "heading": math.radians(a.heading or 0.0), "creature": bool(a.creature), "dead": bool(a.dead),
                       "disposition": a.disposition, "hostile": bool(a.in_combat and a.combat_target_is_player)})
    last = {}
    if c.interior and c.last_outdoor_worldspace:
        last = {"x": c.last_outdoor_pos[0], "y": c.last_outdoor_pos[1], "heading": 0.0, "interior": False,
                "world_id": c.last_outdoor_worldspace, "world_name": c.last_outdoor_worldspace_name}
    return pose, actors, last


def _map_payload(engine: SceneEngine) -> dict[str, Any]:
    from . import live_map
    lm = _map_service(engine)
    pose, actors, last = _map_pose(engine)
    out: dict[str, Any] = {"status": lm.status(), "pose": pose or None, "actors": actors, "age": 0 if pose else None}
    if lm.ready():
        if last and lm._last_exterior is None:  # started indoors: the world map still knows where you came in
            lm._last_exterior = last
        world_id = engine.world.world_id if engine.world is not None else "default"
        who = live_map.character_key(world_id)
        seen = Path(engine.config.memory_dir or (Path(engine.config.root) / "Data" / "OBSE" / "Plugins" / "OblivionAIChat")) / "map_seen.json"
        if pose:
            lm.note_pose(pose, who, seen)
        else:
            lm.load_seen(seen)
        place = None
        if engine.world is not None:
            try:
                place = engine.map_markers.describe_location(engine.world.cell, engine.world.player.pos)
            except Exception:
                place = None
        out["place"] = place or (lm.place_name(pose) if pose else None)
        out["world"] = lm.world_view(pose, who)
    return out


class WebPanelServer:
    """Thread-safe loopback HTTP server serving the Cyrodiil Control Panel."""

    def __init__(self, engine: SceneEngine, host: str = "127.0.0.1", port: int = 17814) -> None:
        self.engine = engine
        self.host = host
        self.port = int(port)
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        try:
            _map_service(self.engine)  # index the load order in the background so the map is ready when opened
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[web_panel.py:4972] failed: _map_service(self.engine): %r", _err)
            pass
        engine = self.engine
        art = GameAssets(engine.config.root)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_common_headers(self, content_type: str, *, cache_control: str = "no-store") -> None:
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", cache_control)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'self'",
                )

            def _send_bytes(
                self,
                body: bytes,
                content_type: str,
                status: int = HTTPStatus.OK,
                *,
                cache_control: str = "no-store",
            ) -> None:
                self.send_response(status)
                self._send_common_headers(content_type, cache_control=cache_control)
                self.send_header("Content-Length", str(len(body)))
                try:
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    # The browser can close a request while the panel is replying.
                    self.close_connection = True

            def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(body, "application/json; charset=utf-8", status)

            def _send_json_gz(self, payload: dict[str, Any]) -> None:
                """Big map payloads (cell objects, mesh outlines): gzip when the browser takes it."""
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if "gzip" not in (self.headers.get("Accept-Encoding") or "").lower():
                    self._send_bytes(body, "application/json; charset=utf-8")
                    return
                import gzip
                body = gzip.compress(body, compresslevel=5)
                self.send_response(HTTPStatus.OK)
                self._send_common_headers("application/json; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    self.close_connection = True

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(min(length, 512 * 1024)) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    return data if isinstance(data, dict) else {}
                except ValueError:
                    return {}

            def _resolve_npc_profile(self, fid: str) -> dict[str, Any]:
                live_actor = engine.world.actor(fid) if engine.world else None
                gen_rec = engine.memory.get_generated_name_record(fid)
                bio_row = engine.memory.get_bio(fid)
                base_id = (
                    (live_actor.base if live_actor else "")
                    or (gen_rec["base_id"] if gen_rec else "")
                    or (bio_row["base_id"] if bio_row else "")
                    or fid
                )
                canon = engine.canon.lookup(base_id=base_id) or engine.canon.lookup(base_id=fid)
                display_name = (
                    (live_actor.name if live_actor else "")
                    or (gen_rec["assigned_name"] if gen_rec else "")
                    or (bio_row["display_name"] if bio_row else "")
                    or (canon["name"] if canon else "")
                    or fid
                )
                race = (live_actor.race if live_actor else "") or (gen_rec["race"] if gen_rec else "") or (canon.get("race", "") if canon else "")
                sex = (live_actor.sex if live_actor else "") or (gen_rec["sex"] if gen_rec else "") or (canon.get("sex", "") if canon else "")
                sticky_bio = bio_row or (engine.memory.get_bio(base_id) if base_id and base_id != fid else None)
                notable = engine.notable_bios.lookup(display_name) or (
                    engine.notable_bios.lookup(canon["name"]) if canon else ""
                )
                canon_bio = engine.canon.format_bio(canon) if canon else ""
                sticky_text = str(sticky_bio.get("bio_text") or "").strip() if sticky_bio else ""
                evolving = engine.memory.get_evolving_bio_state(fid) or (
                    engine.memory.get_evolving_bio_state(base_id) if base_id and base_id != fid else None
                )
                evolving_text = str((evolving or {}).get("rendered_bio") or "").strip()
                # Explicit player edits remain authoritative.  The living
                # profile otherwise outranks one-time generated/canon prose.
                if sticky_text and sticky_bio.get("source") == "user":
                    effective_bio = sticky_text
                    bio_source = "custom" if sticky_bio.get("source") == "user" else "generated"
                elif evolving_text:
                    effective_bio = evolving_text
                    bio_source = str(evolving.get("source") or "evolving")
                elif sticky_text:
                    effective_bio = sticky_text
                    bio_source = "generated"
                elif notable:
                    effective_bio = notable
                    bio_source = "curated"
                elif canon_bio:
                    effective_bio = canon_bio
                    bio_source = "canon"
                else:
                    effective_bio = ""
                    bio_source = ""
                voice_prof = live_actor.voice_profile if live_actor else voice_profile_for(race, sex, npc_name=display_name)
                actor_for_meta = live_actor or Actor(
                    ref=fid,
                    name=display_name,
                    base=base_id,
                    race=race,
                    sex=sex,
                    class_name=str((canon or {}).get("class_name") or ""),
                    factions=tuple((canon or {}).get("factions") or ()),
                )
                agenda = role_agenda(actor_for_meta, canon)
                exp_note = expertise_note(actor_for_meta, engine.setting_profile.expertise, canon)
                base_name = (canon or {}).get("name", "")
                hud_name = (
                    f"{base_name} - {display_name}"
                    if (base_name and base_name.lower() != display_name.lower())
                    else display_name
                )
                return {
                    "form_id": fid,
                    "display_name": display_name,
                    "hud_name": hud_name,
                    "voice_profile": voice_prof,
                    "meta": {
                        "base_id": base_id if base_id != fid else "",
                        "base_name": (canon or {}).get("name", ""),
                        "race": race,
                        "sex": sex,
                    },
                    "canon": canon,
                    "canon_card": engine.canon.format_card(canon or {}) if canon else "",
                    "canon_bio": canon_bio,
                    "effective_bio": effective_bio,
                    "bio_source": bio_source,
                    "has_custom_bio": bool(sticky_text and sticky_bio.get("source") == "user"),
                    "evolving_bio": evolving,
                    "canon_lines": list((canon or {}).get("canon_lines") or []),
                    "services": list((canon or {}).get("services") or []),
                    "packages": list((canon or {}).get("packages") or []),
                    "agenda": agenda,
                    "expertise_note": exp_note,
                    "notable_bio": notable,
                    "bio": sticky_bio,
                    "relationship": engine.memory.get_relationship(fid),
                    "permanent_memories": engine.memory.get_permanent_memories(fid, limit=30),
                    "recent_memories": engine.memory.recent(fid, 40),
                }

            def _build_npc_list(self, q: str, flt: str, limit: int, offset: int) -> tuple[int, list[dict[str, Any]]]:
                ql = q.strip().lower()
                tokens = [t for t in ql.split() if t]
                live_actors = {a.ref: a for a in (engine.world.actors if engine.world else ()) if not a.dead}
                met_rows = {m["npc_key"]: m for m in engine.memory.list_met_npcs()}
                bios_map = {b["npc_key"]: b for b in engine.memory.list_bios(limit=5000)}
                evolving_map = {b["npc_key"]: b for b in engine.memory.list_evolving_bio_states(limit=5000)}

                priority_items: list[dict[str, Any]] = []
                seen_keys: set[str] = set()

                for key in set(live_actors) | set(met_rows) | set(evolving_map):
                    seen_keys.add(key)
                    act = live_actors.get(key)
                    met = met_rows.get(key, {})
                    evolving = evolving_map.get(key, {})
                    base_id = (act.base if act else "") or met.get("base_id", "") or evolving.get("base_id", "")
                    canon = engine.canon.lookup(base_id=base_id or key)
                    name = (
                        (act.name if act else "")
                        or met.get("assigned_name")
                        or evolving.get("display_name")
                        or (canon.get("name") if canon else "")
                        or key
                    )
                    race = (act.race if act else "") or met.get("race") or (canon.get("race", "") if canon else "")
                    cls_name = (act.class_name if act else "") or (canon.get("class_name", "") if canon else "")
                    turns = int(met.get("turns") or 0)
                    is_nearby = act is not None
                    bio_row = bios_map.get(key) or (bios_map.get(base_id) if base_id else None)
                    evolving_row = evolving_map.get(key) or (evolving_map.get(base_id) if base_id else None)
                    base_label = canon.get("name", "") if canon else ""
                    if base_id and base_label and name.strip().lower() == base_label.strip().lower():
                        seen_keys.add(base_id)
                    notable_txt = engine.notable_bios.lookup(name) or (
                        engine.notable_bios.lookup(base_label) if base_label else ""
                    )
                    if bio_row and bio_row.get("source") == "user" and str(bio_row.get("bio_text") or "").strip():
                        bio_source = "custom"
                    elif evolving_row and str(evolving_row.get("rendered_bio") or "").strip():
                        bio_source = str(evolving_row.get("source") or "evolving")
                    elif bio_row and str(bio_row.get("bio_text") or "").strip():
                        bio_source = "generated"
                    elif notable_txt:
                        bio_source = "curated"
                    elif canon:
                        bio_source = "canon"
                    else:
                        bio_source = ""
                    has_bio = bio_source in {"custom", "generated", "evolving", "modded-evolving", "curated"}

                    if flt == "nearby" and not is_nearby:
                        continue
                    if flt == "met" and turns == 0 and not met.get("assigned_name"):
                        continue
                    if flt == "bio" and not has_bio:
                        continue

                    subtitle_parts = [x for x in (race, cls_name, f"Base: {base_label}" if base_label and base_label != name else "") if x]
                    hay = " ".join(
                        [
                            name,
                            key,
                            base_id,
                            base_label,
                            race,
                            cls_name,
                            " ".join((canon or {}).get("factions") or []),
                            " ".join((canon or {}).get("services") or []),
                            " ".join((canon or {}).get("locations") or []),
                            notable_txt,
                        ]
                    ).lower()
                    if tokens and not all(tok in hay for tok in tokens):
                        continue
                    priority_items.append(
                        {
                            "form_id": key,
                            "name": name,
                            "hud_name": f"{base_label} - {name}" if (base_label and base_label.lower() != name.lower()) else name,
                            "race": race,
                            "class_name": cls_name,
                            "subtitle": " • ".join(subtitle_parts),
                            "nearby": is_nearby,
                            "turns": turns,
                            "has_bio": has_bio,
                            "bio_source": bio_source,
                            "_sort": (1 if is_nearby else 0, turns, met.get("last_t", 0.0)),
                        }
                    )
                priority_items.sort(key=lambda item: item["_sort"], reverse=True)
                for item in priority_items:
                    item.pop("_sort", None)

                if flt in {"met", "nearby"}:
                    return len(priority_items), priority_items[offset : offset + limit]

                # Merge ALL remaining Canon NPCs matching query (true total, never artificially capped).
                _, canon_matches = engine.canon.search(q, limit=5000, offset=0, notable_bios=engine.notable_bios)
                canon_items: list[dict[str, Any]] = []
                for r in canon_matches:
                    fid = r["form_id"]
                    if fid in seen_keys:
                        continue
                    bio_row = bios_map.get(fid)
                    evolving_row = evolving_map.get(fid)
                    notable_txt = engine.notable_bios.lookup(r.get("name", ""))
                    if bio_row and bio_row.get("source") == "user" and str(bio_row.get("bio_text") or "").strip():
                        bio_source = "custom"
                    elif evolving_row and str(evolving_row.get("rendered_bio") or "").strip():
                        bio_source = str(evolving_row.get("source") or "evolving")
                    elif bio_row and str(bio_row.get("bio_text") or "").strip():
                        bio_source = "generated"
                    elif notable_txt:
                        bio_source = "curated"
                    else:
                        bio_source = "canon"
                    has_bio = bio_source in {"custom", "generated", "evolving", "modded-evolving", "curated"}
                    if flt == "bio" and not has_bio:
                        continue
                    canon_items.append(
                        {
                            "form_id": fid,
                            "name": r["name"],
                            "hud_name": r["name"],
                            "race": r.get("race", ""),
                            "class_name": r.get("class_name", ""),
                            "subtitle": " • ".join(x for x in (r.get("race", ""), r.get("class_name", ""), ", ".join((r.get("locations") or [])[:1])) if x),
                            "nearby": False,
                            "turns": 0,
                            "has_bio": has_bio,
                            "bio_source": bio_source,
                        }
                    )
                combined = priority_items + canon_items
                return len(combined), combined[offset : offset + limit]

            def do_GET(self) -> None:  # noqa: N802
                if _npc_dm_web is not None and _npc_dm_web.handle(self, "GET"):  # npc-engine: the DM page
                    return
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                if path.lower().startswith("/asset/raw/textures/"):
                    asset_key = unquote(path[len("/asset/"):]).strip("/")
                    texture = _map_service(engine)._texture_colors()
                    png = art.png(asset_key, read_texture=texture.read if texture else None)
                    if not png:
                        self._send_bytes(b"", "image/png", HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(png, "image/png", cache_control="public, max-age=86400")
                    return
                if path == "/game-art":
                    png = art.png((query.get("p") or [""])[0], GameAssets.parse_crop((query.get("crop") or [""])[0]))
                    if not png:
                        self._send_bytes(b"", "image/png", HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(png, "image/png", cache_control="public, max-age=86400")
                    return
                if path in {"/", "/index.html"}:
                    self._send_bytes(_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                if path == "/api/map":
                    self._send_json(_map_payload(engine))
                    return
                if path == "/api/map/local":
                    lm = _map_service(engine)
                    pose = _map_pose(engine)[0]
                    self._send_json_gz((lm.local_view(pose) or {"mode": "none"}) if lm.ready() else {"status": lm.status()})
                    return
                if path == "/api/map/shapes":  # mesh outlines the map is still missing
                    ids = [int(v) for v in (query.get("ids") or [""])[0].split(",") if v.strip().isdigit()][:2000]
                    lm = _map_service(engine)
                    self._send_json_gz(lm.shapes(ids) if lm.ready() else {"shapes": {}, "pending": len(ids)})
                    return
                if path == "/api/map/ground":
                    try:
                        gx = int((query.get("x") or [""])[0])
                        gy = int((query.get("y") or [""])[0])
                    except ValueError:
                        blob = None
                    else:
                        blob = _map_service(engine).ground((query.get("w") or [""])[0], gx, gy)
                    if blob is None:
                        self._send_json({"error": "Ground tile not found"}, HTTPStatus.NOT_FOUND)
                    else:
                        self._send_bytes(blob, "application/octet-stream")
                    return
                if path == "/api/map/terrain":
                    lm = _map_service(engine)
                    blob = lm.terrain((query.get("w") or [""])[0]) if lm.ready() else None
                    if blob is None:
                        self._send_json({"error": "Map not ready"}, HTTPStatus.NOT_FOUND)
                    else:
                        self._send_bytes(blob, "application/octet-stream", cache_control="public, max-age=86400")
                    return
                if path == "/api/status":
                    snap = engine.status_snapshot()
                    cfg = engine.config
                    snap["services"] = {
                        "llm": _probe_port(cfg.openai_base_url, 1234) if cfg.backend == "local" else True,
                        "stt": _probe_port(cfg.stt_url, 8080),
                        "voice_clone": _probe_port(cfg.clone_server_url, 8021),
                    }
                    self._send_json(snap)
                    return
                if path == "/api/timelines":
                    self._send_json(
                        {
                            "worlds": engine.memory.list_worlds(),
                            "timelines": engine.memory.list_timelines(),
                        }
                    )
                    return
                if path == "/api/npcs":
                    q = (query.get("q") or [""])[0]
                    flt = (query.get("filter") or ["all"])[0]
                    limit = max(1, min(200, int((query.get("limit") or ["100"])[0])))
                    offset = max(0, int((query.get("offset") or ["0"])[0]))
                    total, items = self._build_npc_list(q, flt, limit, offset)
                    self._send_json({"total": total, "items": items})
                    return
                if path.startswith("/api/npc/"):
                    fid = unquote(path[len("/api/npc/") :]).strip("/")
                    self._send_json(self._resolve_npc_profile(fid))
                    return
                if path == "/api/world":
                    seen = engine.memory.get_dm_state("quest_events_seen")
                    w = engine.world
                    active_rumors: list[dict[str, Any]] = []
                    if w is not None and w.world_state:
                        evs, _, _ = engine.world_events.evaluate(
                            w.world_state, w.game_days, seen if isinstance(seen, dict) else None
                        )
                        active_rumors = [{"id": e.id, "fact": e.fact, "ago_days": round(ago, 2)} for e, ago in evs]
                    all_factions = (query.get("all_factions") or ["0"])[0] in {"1", "true", "yes"}
                    fdir = get_faction_directory(engine.config.root)
                    self._send_json(
                        {
                            "dm_config": engine.get_dm_config(),
                            "quests": engine.memory.list_custom_quests(),
                            "active_rumors": active_rumors,
                            "chronicle": engine.memory.recent_chronicle(limit=25),
                            "legend": engine.memory.get_legend(limit=15),
                            "factions": fdir.list_factions(include_all=all_factions),
                            "total_esm_factions": fdir.total_count,
                            "major_factions_count": fdir.major_count,
                        }
                    )
                    return
                if path == "/api/feed":
                    snap = engine.status_snapshot()
                    items: list[dict[str, Any]] = []
                    for event in snap.get("recent_events") or []:
                        if isinstance(event, dict):
                            msg = event.get("msg") if isinstance(event.get("msg"), dict) else {}
                            items.append({
                                "kind": "session",
                                "scope": "session",
                                "text": str(msg.get("text") or msg.get("type") or event.get("type") or "event"),
                                "at": event.get("t", ""),
                            })
                    for entry in engine.memory.recent_chronicle(limit=25):
                        if isinstance(entry, dict):
                            items.append({
                                "kind": "chronicle",
                                "scope": str(entry.get("location") or "Cyrodiil"),
                                "text": str(entry.get("summary") or entry.get("event_text") or ""),
                                "at": entry.get("created_at", ""),
                            })
                    self._send_json({"world_id": engine.memory.active_world_id, "items": items[-50:]})
                    return
                if path == "/api/health":
                    snap = engine.status_snapshot()
                    timelines = engine.memory.list_timelines()
                    services = snap.get("services") or {
                        "llm": _probe_port(engine.config.openai_base_url, 1234) if engine.config.backend == "local" else True,
                        "stt": _probe_port(engine.config.stt_url, 8080),
                        "voice_clone": _probe_port(engine.config.clone_server_url, 8021),
                    }
                    checks = [
                        {"name": "control_panel", "ok": True, "detail": "localhost panel is serving"},
                        {"name": "world_snapshot", "ok": bool(snap.get("world_id")), "detail": str(snap.get("world_id") or "no active world")},
                        {"name": "model", "ok": bool(services.get("llm")), "detail": "model route reachable" if services.get("llm") else "model route unavailable"},
                        {"name": "speech", "ok": bool(services.get("stt") or services.get("voice_clone")), "detail": "at least one speech service reachable" if (services.get("stt") or services.get("voice_clone")) else "speech services unavailable"},
                    ]
                    self._send_json({
                        "ok": all(bool(c["ok"]) for c in checks),
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                        "checks": checks,
                        "totals": {
                            "worlds": len(engine.memory.list_worlds()),
                            "events": sum(int(t.get("event_count") or 0) for t in timelines),
                            "memories": sum(int(t.get("memory_count") or 0) for t in timelines),
                        },
                    })
                    return
                if path == "/api/world_knowledge":
                    wk = engine.world_knowledge.load()
                    raw = wk.raw if wk.raw else DEFAULT_WORLD_KNOWLEDGE
                    self._send_json({"enabled": wk.enabled, "mode": wk.mode, "raw": raw})
                    return
                if path == "/api/settings":
                    cfg = engine.config
                    ini_path = _resolve_ini_write_path(cfg.root)
                    self._send_json(
                        {
                            "ini_path": str(ini_path),
                            "settings": {
                                "backend": cfg.backend,
                                "model": cfg.model,
                                "openai_base_url": cfg.openai_base_url,
                                "actions_enabled": "1" if cfg.actions_enabled else "0",
                                "male_npcs_flirt": _ini_value(cfg.root, "Romance", "MaleNpcsFlirt", "0"),
                                "auto_open_browser": "1" if cfg.auto_open_browser else "0",
                                "show_console": "1" if cfg.show_console else "0",
                                "clone_server_url": cfg.clone_server_url,
                                "stt_url": cfg.stt_url,
                                "radiant": "1" if cfg.scene.radiant else "0",
                                "ambient_barks": "1" if cfg.scene.ambient_barks else "0",
                                "hotkey_talk": cfg.hotkeys.talk,
                                "hotkey_mic": cfg.hotkeys.mic,
                                "hotkey_listen": cfg.hotkeys.listen,
                                "hotkey_describe": cfg.hotkeys.describe,
                                "hotkey_accept": cfg.hotkeys.accept,
                                "hotkey_decline": cfg.hotkeys.decline,
                            },
                        }
                    )
                    return
                if path == "/api/diagnostics":
                    rt_dir = engine.config.root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat"
                    bridge_tail = _read_tail(engine.config.log_path or (rt_dir / "bridge.log"))
                    plugin_tail = _read_tail(engine.config.root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat.log")
                    voice_tail = _read_tail(rt_dir / "voice-service.log")
                    voice_err = _read_tail(rt_dir / "voice-service-stderr.log")
                    err_lines = [
                        line
                        for src in (bridge_tail, plugin_tail, voice_tail, voice_err)
                        for line in src.splitlines()
                        if any(tok in line.lower() for tok in ("error", "warning", "exception", "traceback", "failed"))
                    ][-30:]
                    self._send_json(
                        {
                            "capabilities": module_snapshot(engine.config.root),
                            "canon_count": engine.canon.count,
                            "map_marker_count": engine.map_markers.count,
                            "book_count": engine.book_library.count,
                            "curated_lore_count": engine.curated_lore.count,
                            "notable_bio_count": engine.notable_bios.count,
                            "db_path": str(engine.memory.db_path),
                            "db_stats": {
                                "events": sum(t["event_count"] for t in engine.memory.list_timelines()),
                                "named_npcs": len(engine.memory.list_generated_names()),
                                "checkpoints": sum(len(t["checkpoints"]) for t in engine.memory.list_timelines()),
                                "memories": sum(t.get("memory_count", 0) for t in engine.memory.list_timelines()),
                            },
                            "errors": err_lines,
                            "bridge_log_tail": bridge_tail,
                            "plugin_log_tail": plugin_tail,
                            "voice_log_tail": voice_tail,
                            "voice_stderr_tail": voice_err,
                        }
                    )
                    return
                self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:  # noqa: N802
                if _npc_dm_web is not None and _npc_dm_web.handle(self, "POST"):  # npc-engine: the DM page
                    return
                path = urlsplit(self.path).path
                body = self._read_json()
                if path == "/api/timelines":
                    action = str(body.get("action") or "")
                    if action == "create":
                        created = engine.memory.create_timeline(str(body.get("label") or "New Timeline"))
                        self._send_json({"ok": True, **created})
                        return
                    if action == "switch_world":
                        wid = str(body.get("world_id") or "default")
                        tid = str(body.get("timeline_id") or "main")
                        engine.memory.set_context(wid, tid)
                        self._send_json({"ok": True, "world_id": wid, "timeline_id": tid})
                        return
                    if action == "switch":
                        tid = str(body.get("timeline_id") or "main")
                        wid = str(body.get("world_id") or engine.memory.active_world_id)
                        engine.memory.set_context(wid, tid)
                        self._send_json({"ok": True, "world_id": wid, "timeline_id": tid})
                        return
                    if action == "branch_checkpoint":
                        cp_id = str(body.get("checkpoint_id") or "")
                        res = engine.memory.branch_from_checkpoint(cp_id, label=str(body.get("label") or ""))
                        self._send_json({"ok": res is not None, **(res or {})})
                        return
                    if action == "delete":
                        ok = engine.memory.delete_timeline(
                            str(body.get("timeline_id") or ""),
                            world_id=str(body.get("world_id") or engine.memory.active_world_id),
                        )
                        self._send_json({"ok": ok})
                        return
                    self._send_json({"ok": False, "error": "unknown action"}, HTTPStatus.BAD_REQUEST)
                    return
                if path.startswith("/api/npc/") and path.endswith("/bio"):
                    fid = unquote(path[len("/api/npc/") : -len("/bio")]).strip("/")
                    prof = self._resolve_npc_profile(fid)
                    saved = engine.memory.set_bio(
                        fid,
                        str(body.get("bio_text") or ""),
                        base_id=prof["meta"]["base_id"] or fid,
                        display_name=prof["display_name"],
                        source="user",
                    )
                    self._send_json({"ok": True, "bio": saved})
                    return
                if path.startswith("/api/npc/") and path.endswith("/relationship"):
                    fid = unquote(path[len("/api/npc/") : -len("/relationship")]).strip("/")
                    cur = engine.memory.get_relationship(fid)
                    target = int(body.get("disposition_delta") or 0)
                    delta = target - int(cur.get("disposition_delta") or 0)
                    rel = engine.memory.adjust_relationship(fid, delta, note=str(body.get("notes") or ""))
                    self._send_json({"ok": True, "relationship": rel})
                    return
                if path.startswith("/api/npc/") and path.endswith("/memories"):
                    fid = unquote(path[len("/api/npc/") : -len("/memories")]).strip("/")
                    mid = engine.memory.add_permanent_memory(
                        fid,
                        str(body.get("summary") or ""),
                        importance=int(body.get("importance") or 6),
                        game_days=engine.world.game_days if engine.world else 0.0,
                    )
                    self._send_json({"ok": bool(mid), "id": mid})
                    return
                if path == "/api/dm":
                    cfg = {
                        "archetype": str(body.get("archetype") or "balanced")[:40],
                        "mood": str(body.get("mood") or "immersive")[:40],
                        "notes": str(body.get("notes") or "")[:500],
                    }
                    engine.memory.set_dm_state("dm_config", cfg)
                    self._send_json({"ok": True, **cfg})
                    return
                if path == "/api/world_knowledge":
                    state = engine.world_knowledge.save(str(body.get("raw") or ""))
                    self._send_json({"ok": True, "enabled": state.enabled, "mode": state.mode})
                    return
                if path == "/api/quests":
                    if str(body.get("action") or "") == "create":
                        q = engine.memory.add_custom_quest(
                            str(body.get("title") or "Custom Task"),
                            str(body.get("objective") or ""),
                            giver_name="DM Director",
                            game_days=engine.world.game_days if engine.world else 0.0,
                        )
                        self._send_json({"ok": True, "quest": q})
                        return
                    ok = engine.memory.update_custom_quest(
                        body.get("id") or str(body.get("title") or ""),
                        status=str(body.get("status") or "completed"),
                    )
                    self._send_json({"ok": ok})
                    return
                if path == "/api/legend":
                    summary = str(body.get("summary") or "").strip()
                    if summary:
                        engine.memory.set_legend(
                            f"manual_{int(engine.memory._stamp())}",
                            summary,
                            game_days=engine.world.game_days if engine.world else 0.0,
                        )
                    self._send_json({"ok": bool(summary)})
                    return
                if path == "/api/chronicle":
                    summary = str(body.get("summary") or "").strip()
                    cid = engine.memory.add_chronicle(
                        str(body.get("event_type") or "rumor"),
                        summary,
                        location=str(body.get("location") or "Cyrodiil"),
                        game_days=engine.world.game_days if engine.world else 0.0,
                    )
                    self._send_json({"ok": bool(cid), "id": cid})
                    return
                if path == "/api/settings":
                    ok, err = _write_ini_settings(engine.config.root, body)
                    if ok:
                        engine.hot_reload_config()
                    self._send_json({"ok": ok, "error": err})
                    return
                self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

            def do_DELETE(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                body = self._read_json()
                if path.startswith("/api/npc/") and path.endswith("/bio"):
                    fid = unquote(path[len("/api/npc/") : -len("/bio")]).strip("/")
                    prof = self._resolve_npc_profile(fid)
                    ok = engine.memory.delete_bio(fid)
                    base_id = str(prof.get("meta", {}).get("base_id") or "")
                    base_name = str(prof.get("meta", {}).get("base_name") or "")
                    disp_name = str(prof.get("display_name") or "")
                    if base_id and (not ok or disp_name.strip().lower() == base_name.strip().lower()):
                        ok = engine.memory.delete_bio(base_id) or ok
                    self._send_json({"ok": ok})
                    return
                if path.startswith("/api/npc/") and path.endswith("/memories"):
                    ok = engine.memory.delete_permanent_memory(int(body.get("id") or 0))
                    self._send_json({"ok": ok})
                    return
                if path.startswith("/api/npc/") and path.endswith("/recent"):
                    fid = unquote(path[len("/api/npc/") : -len("/recent")]).strip("/")
                    cnt = engine.memory.clear_recent_events(fid)
                    self._send_json({"ok": True, "deleted": cnt})
                    return
                if path == "/api/quests":
                    ok = engine.memory.delete_custom_quest(int(body.get("id") or 0))
                    self._send_json({"ok": ok})
                    return
                if path == "/api/chronicle":
                    ok = engine.memory.delete_chronicle(int(body.get("id") or 0))
                    self._send_json({"ok": ok})
                    return
                self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        actual_port = int(self._httpd.server_address[1])
        self.port = actual_port
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="web-panel", daemon=True)
        self._thread.start()
        return actual_port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def _resolve_ini_write_path(root: Path) -> Path:
    installed = root / "Data" / "OBSE" / "Plugins" / "OblivionAIChat.ini"
    if installed.is_file():
        return installed
    return root / "plugin" / "build" / "OblivionAIChat.ini"


def _ini_value(root: Path, section: str, key: str, default: str) -> str:
    parser = configparser.ConfigParser(interpolation=None)
    path = _resolve_ini_write_path(root)
    if path.is_file():
        parser.read(path, encoding="utf-8")
    return parser.get(section, key, fallback=default).strip() or default


def _write_ini_settings(root: Path, values: dict[str, Any]) -> tuple[bool, str]:
    path = _resolve_ini_write_path(root)
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # preserve case
    if path.is_file():
        parser.read(path, encoding="utf-8")

    mapping = {
        "backend": ("Model", "Backend"),
        "model": ("Model", "Model"),
        "openai_base_url": ("Model", "OpenAIBaseURL"),
        "actions_enabled": ("Actions", "Enabled"),
        "auto_open_browser": ("Bridge", "AutoOpenBrowser"),
        "show_console": ("Bridge", "ShowConsole"),
        "clone_server_url": ("Voice", "CloneServerURL"),
        "stt_url": ("Voice", "STTURL"),
        "radiant": ("Scene", "Radiant"),
        "ambient_barks": ("Scene", "AmbientBarks"),
        "hotkey_talk": ("Hotkeys", "Talk"),
        "hotkey_mic": ("Voice", "Hotkey"),
        "hotkey_listen": ("Hotkeys", "Listen"),
        "hotkey_describe": ("Hotkeys", "Describe"),
        "hotkey_accept": ("Hotkeys", "Accept"),
        "hotkey_decline": ("Hotkeys", "Decline"),
        "male_npcs_flirt": ("Romance", "MaleNpcsFlirt"),
    }
    try:
        for field, (section, key) in mapping.items():
            if field in values and str(values[field]).strip() != "":
                if not parser.has_section(section):
                    parser.add_section(section)
                parser.set(section, key, str(values[field]).strip())
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as stream:
            parser.write(stream)
        return True, ""
    except OSError as err:
        return False, str(err)
