"""Save-local relationships, public rumors, and the player's memory journal."""

from __future__ import annotations

from hashlib import sha256
import re
import time

if __package__:
    from .fieldcraft import clean
else:
    from fieldcraft import clean

SCHEMA = """
CREATE TABLE IF NOT EXISTS social_bonds(
    npc TEXT PRIMARY KEY, score INTEGER NOT NULL, spoken REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS social_rumors(
    id TEXT PRIMARY KEY, carrier TEXT, source TEXT, origin TEXT, fact TEXT, learned REAL
);
CREATE TABLE IF NOT EXISTS social_routes(
    rumor TEXT, town TEXT, arrived REAL, PRIMARY KEY(rumor, town)
);
CREATE TABLE IF NOT EXISTS social_barks(
    npc TEXT, topic TEXT, spoken REAL, PRIMARY KEY(npc, topic)
);
CREATE TABLE IF NOT EXISTS memory_journal(
    id INTEGER PRIMARY KEY, kind TEXT, npc TEXT, place TEXT, text TEXT, created REAL,
    UNIQUE(kind, npc, place, text)
);
"""
TABLES = ("social_bonds", "social_rumors", "social_routes", "social_barks", "memory_journal")
_WITNESS = re.compile(r"^\[(Witnessed|Overheard) ([^\r\n\]]+) in ([^\r\n\]]+)\]:", re.I)
_PUBLIC = re.compile(r"\b(?:attack(?:ed|s)?|killed|defeated|arrested|fled|fought|brawl|assault|stole|trading|trade)\b", re.I)
_PRIVATE = re.compile(r"\b(?:secret|private|whisper\w*|password|hideout)\b", re.I)
_KINDNESS = re.compile(r"^(?:thank you|thanks|i appreciate (?:it|your help)|i am sorry|i apologize)[ .!?]*$", re.I)


def town(place):
    key = re.split(r"[,:(]|\s+-\s+", clean(place).casefold(), 1)[0].strip()
    return "" if key in {"unknown", "the area", "unknown cell", "wilderness"} else key


def relationship(con, npc, disposition=None):
    row = con.execute("SELECT score FROM social_bonds WHERE npc=?", (npc,)).fetchone()
    try:
        base = int(disposition) if disposition is not None else 50
    except (TypeError, ValueError, OverflowError):
        base = 50
    # Fallout and Creation Engine can report a relationship rank instead of a 0–100 disposition.
    if -4 <= base <= 4:
        base = 50 + base * 10
    return max(0, min(100, base + (row[0] if row else 0)))


def remember_behavior(con, npc, text, hostile):
    change = -12 if hostile else (7 if _KINDNESS.fullmatch(clean(text)) else 0)
    if not change or not npc:
        return
    now = time.time()
    con.execute("""
        INSERT INTO social_bonds VALUES (?, ?, ?)
        ON CONFLICT(npc) DO UPDATE SET
            score=max(-50, min(40, social_bonds.score + excluded.score)), spoken=excluded.spoken
        WHERE excluded.spoken - social_bonds.spoken >= 45
    """, (npc, change, now))


def observe(con, npc, name, place, memory=(), evidence=(), day=None):
    """A rumor reaches a new town only when a recorded carrier is seen there."""
    here = town(place)
    if not npc or not name or not here:
        return
    now = time.time()
    # Game-day coordinates keep travel and expiry tied to the save when the engine reports a clock.
    if isinstance(day, (int, float)) and 0 < day < 1000000:
        now = day * 86400
    for row in list(memory)[-20:]:
        if not isinstance(row, dict) or row.get("role") != "user":
            continue
        match = _WITNESS.match(str(row.get("text") or ""))
        if match and match[1].lower() == "witnessed" and _PUBLIC.search(match[2]):
            evidence = (*evidence, (f"{match[2]} in {match[3]}.", match[3]))
    for fact, origin in evidence:
        fact = clean(fact).split('"', 1)[0][:180].rstrip(" :")
        if not fact or town(origin) != here or _PRIVATE.search(fact) or not _PUBLIC.search(fact):
            continue
        key = sha256(f"{here}\0{fact.casefold()}".encode()).hexdigest()[:24]
        con.execute("INSERT OR IGNORE INTO social_rumors VALUES (?, ?, ?, ?, ?, ?)", (key, npc, name, here, fact, now))
    con.execute("""
        INSERT OR IGNORE INTO social_routes
        SELECT id, ?, ? FROM social_rumors WHERE carrier=? AND learned <= ?
    """, (here, now, npc, now - 300))
    con.execute("DELETE FROM social_rumors WHERE id IN (SELECT id FROM social_rumors ORDER BY rowid DESC LIMIT -1 OFFSET 120)")
    con.execute("DELETE FROM social_routes WHERE rumor NOT IN (SELECT id FROM social_rumors)")


def news(con, npc, place, day=None):
    here = town(place)
    if not here:
        return []
    now = day * 86400 if isinstance(day, (int, float)) and 0 < day < 1000000 else time.time()
    return con.execute("""
        SELECT r.id, r.source, r.fact FROM social_rumors r
        LEFT JOIN social_routes a ON a.rumor=r.id AND a.town=?
        WHERE r.carrier<>? AND r.learned BETWEEN ? AND ?
          AND (r.origin=? OR a.arrived <= ?)
        ORDER BY r.learned DESC LIMIT 3
    """, (here, npc, now - 5 * 86400, now - 180, here, now - 180)).fetchall()


def opener(con, npc, place, disposition=None, quest=None, day=None):
    now = time.time()
    score = relationship(con, npc, disposition)
    if score < 45 or con.execute("SELECT 1 FROM social_barks WHERE npc=? AND spoken>? LIMIT 1", (npc, now - 300)).fetchone():
        return None
    candidates = []
    if quest and clean(quest.get("title")):
        title = clean(quest["title"])[:100]
        topic = clean(quest.get("id") or quest.get("quest_id") or title)[:100]
        candidates.append(("quest:" + topic, f"How is '{title}' coming along?"))
    if score >= 60:
        candidates.extend(("rumor:" + key, f"{source} told me this: {fact}") for key, source, fact in news(con, npc, place, day))
    spoken = {row[0] for row in con.execute("SELECT topic FROM social_barks WHERE npc=?", (npc,))}
    return next((beat for beat in candidates if beat[0] not in spoken), None)


def mark_opener(con, npc, topic):
    con.execute("INSERT OR IGNORE INTO social_barks VALUES (?, ?, ?)", (npc, topic, time.time()))
    con.execute("DELETE FROM social_barks WHERE rowid IN (SELECT rowid FROM social_barks ORDER BY rowid DESC LIMIT -1 OFFSET 600)")


def add_note(con, kind, npc, place, text):
    text = clean(text)[:500]
    if text:
        con.execute("INSERT OR IGNORE INTO memory_journal(kind, npc, place, text, created) VALUES (?, ?, ?, ?, ?)",
                    (kind, clean(npc)[:100], clean(place)[:100], text, time.time()))


def journal(con):
    rows = con.execute("SELECT kind, npc, place, text FROM memory_journal ORDER BY id DESC LIMIT 250")
    return [dict(zip(("kind", "npc", "place", "text"), row)) for row in rows]
