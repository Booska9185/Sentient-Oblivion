"""Wiki lore lookups for the AI DM (user's decision 2026-12-15: the DM may read the wiki, only names go out).

The opening of a wiki page (UESP for The Elder Scrolls, the Fallout Wiki for Fallout) for each NPC in a scene and for
the place, as plain text, cached on disk forever (wiki lore does not change during play). Only the page title (an NPC
or place name and the game) is sent; nothing about the player or the save. A failed lookup is logged as an error and
the DM brief has no wiki line for that name; a page that does not exist is cached as "no page".
"""
from __future__ import annotations

import json
import os
import logging
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

log = logging.getLogger("sentient.wiki")

# game -> (api url, page title prefix)
_WIKIS = {
    "oblivion": ("https://en.uesp.net/w/api.php", "Oblivion:"),
    "skyrim": ("https://en.uesp.net/w/api.php", "Skyrim:"),
    "skyrimse": ("https://en.uesp.net/w/api.php", "Skyrim:"),
    "skyrimle": ("https://en.uesp.net/w/api.php", "Skyrim:"),
    "morrowind": ("https://en.uesp.net/w/api.php", "Morrowind:"),
    "fallout3": ("https://fallout.fandom.com/api.php", ""),
    "newvegas": ("https://fallout.fandom.com/api.php", ""),
    "falloutnv": ("https://fallout.fandom.com/api.php", ""),
    "fallout4": ("https://fallout.fandom.com/api.php", ""),
}
_AGENT = "SentientWikiLore/1.0 (game mod lore lookup)"
_TIMEOUT = 6.0
_MAX_CHARS = 420

_lock = threading.Lock()
_cache: dict[str, dict[str, str]] = {}
_cache_path: Optional[Path] = None


def configure(cache_dir: Path) -> None:
    """Where the on-disk cache lives (each game's own data folder)."""
    global _cache_path
    path = Path(cache_dir) / "wiki_lore_cache.json"
    with _lock:
        _cache_path = path
        if path.is_file():
            try:
                _cache.update(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                log.error("[WIKI ERROR] could not read the wiki cache %s: %s", path, exc)


def _save() -> None:
    if _cache_path is None:
        return
    try:
        _cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = _cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(_cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_cache_path)
    except OSError as exc:
        log.error("[WIKI ERROR] could not write the wiki cache %s: %s", _cache_path, exc)


def _strip_templates(text: str) -> str:
    out, depth, i = [], 0, 0
    while i < len(text):
        two = text[i:i + 2]
        if two == "{{" or two == "{|":
            depth += 1
            i += 2
            continue
        if depth and (two == "}}" or two == "|}"):
            depth -= 1
            i += 2
            continue
        if not depth:
            out.append(text[i])
        i += 1
    return "".join(out)


def plain_text(wikitext: str) -> str:
    """The first prose of a page's wikitext, as plain sentences."""
    t = _strip_templates(wikitext)
    t = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = re.sub(r"\[\[(?:File|Image|Category|[a-z]{2}):[^\]]*\]\]", "", t, flags=re.I)
    t = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[https?://\S+ ([^\]]*)\]", r"\1", t)
    t = re.sub(r"'{2,}", "", t)
    t = re.sub(r"^[=*#:;].*$", "", t, flags=re.M)
    t = " ".join(t.split())
    if len(t) > _MAX_CHARS:
        cut = t.rfind(". ", 0, _MAX_CHARS)
        t = t[: cut + 1] if cut > 80 else t[:_MAX_CHARS]
    return t.strip()


def lookup(game: str, name: str) -> str:
    """Plain-text wiki opening for `name` in `game`, or "" when the wiki has no page. Network failures are logged."""
    name = " ".join(str(name or "").split())
    wiki = _WIKIS.get(str(game or "").lower())
    if not name or wiki is None:
        if wiki is None:
            log.error("[WIKI ERROR] no wiki is set up for game %r", game)
        return ""
    key = f"{game.lower()}|{name.lower()}"
    if _cache_path is None:
        configure(Path(__file__).resolve().parent)
    with _lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit.get("text", "")
    api, prefix = wiki
    params = {"action": "parse", "page": prefix + name.replace(" ", "_"), "prop": "wikitext",
              "section": "0", "format": "json", "redirects": "1"}
    url = api + "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _AGENT})
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.error("[WIKI ERROR] lookup of %r for %s failed: %s", name, game, exc)
        return ""
    if "error" in data:
        code = str((data.get("error") or {}).get("code") or "")
        if code != "missingtitle":
            log.error("[WIKI ERROR] the wiki refused %r for %s: %s", name, game, data["error"])
            return ""
        text = ""
    else:
        text = plain_text(str(((data.get("parse") or {}).get("wikitext") or {}).get("*") or ""))
    with _lock:
        _cache[key] = {"text": text}
        _save()
    log.info("[WIKI] %s: %s", name, (text[:90] + "...") if text else "no wiki page")
    return text


def _lore_db() -> Optional[Path]:
    """This game's lore library (built from the whole load order, mods included): npc_mind_data/lore_<game>.sqlite."""
    here = Path(__file__).resolve().parent
    folders = [here, *here.parents[:3]]
    _game_root = os.environ.get("SENTIENT_GAME_ROOT")
    if _game_root:
        folders.insert(0, Path(_game_root))
    found = [f for folder in folders for f in (folder / "npc_mind_data").glob("lore_*.sqlite")]
    # The newest is the one the NPC engine keeps rebuilding (Oblivion had a stale Data\npc_mind_data copy too).
    return max(found, key=lambda f: f.stat().st_mtime) if found else None


def mod_origin(name: str) -> str:
    """The mod plugin that adds this NPC, or "" when the base game or official DLC defines one by this name (or the
    name is not an NPC). Mod NPCs are not on the wiki; a same-named wiki page is someone else, so they get none and
    the DM uses what the lore library read from the mod itself."""
    db = _lore_db()
    if db is None:
        log.error("[WIKI ERROR] no lore library found near %s; cannot tell mod NPCs from base-game ones", __file__)
        return ""
    game = db.stem[len("lore_"):]
    try:
        try:
            from . import lore_index  # type: ignore
        except ImportError:
            import lore_index  # type: ignore
        import sqlite3
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            plugins = [r[0] for r in con.execute("SELECT plugin FROM npcs WHERE name = ? COLLATE NOCASE", (name,))]
        finally:
            con.close()
    except Exception as exc:
        log.error("[WIKI ERROR] could not check where %r comes from in %s: %s", name, db, exc)
        return ""
    if not plugins or any(lore_index.is_base_plugin(game, p) for p in plugins):
        return ""
    return plugins[0]


def brief_lines(game: str, names: list[str], place: str = "") -> list[str]:
    """Lines for the AI DM's brief: what the wiki says about each person here and the place. People added by mods
    are skipped (the wiki does not know them); their mod's own records reach the DM through the lore library."""
    lines = []
    for n in list(dict.fromkeys([*names, place])):
        if not n:
            continue
        if n != place:
            mod = mod_origin(n)
            if mod:
                log.info("[WIKI] %s comes from the mod %s: no wiki lookup, the mod's own data is used", n, mod)
                continue
        text = lookup(game, n)
        if text:
            lines.append(f"Wiki on {n}: {text}")
    if lines:
        lines.insert(0, "From the game's wiki (canon background; use it, never quote it):")
    return lines
