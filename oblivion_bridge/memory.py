"""Event-sourced SQLite WAL memory, save-branched timelines, bios, and world state.

Never edits ESM/master files. Stores all runtime state inside ``oblivion_ai.db``
under the configured memory directory:

- Per-NPC conversation events (``said``, ``heard``, ``heard-unseen``,
  ``overheard``, ``vanilla_dialog``, ``event``) with both save-branched
  parent/child timelines (co-save checkpoints) and ``game_days`` timeline cuts.
- Deterministic unique names for generic NPCs (per ``refID``, never mutating
  shared base ``TESNPC`` forms).
- Sticky NPC bios (canon-seeded, opportunistically LLM-generated, or edited in
  the Web Control Panel).
- Instant permanent memories, relationship disposition deltas, world chronicle,
  player legend, and organic custom quests.
"""
from __future__ import annotations
import logging as _logging
import os

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

KINDS = {"said", "heard", "heard-unseen", "overheard", "vanilla_dialog", "event"}
DB_FILENAME = "oblivion_ai.db"

_SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS timelines (
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT 'Main Timeline',
    branch_game_days REAL NOT NULL DEFAULT 0.0,
    created_at REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (world_id, timeline_id)
);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    save_slot TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    game_days REAL NOT NULL DEFAULT 0.0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS native_sessions (
    session_id TEXT PRIMARY KEY,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    loaded_checkpoint TEXT NOT NULL DEFAULT '',
    known_checkpoint INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS timeline_cuts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    cut_t REAL NOT NULL,
    game_days REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS npc_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    npc_key TEXT NOT NULL,
    t REAL NOT NULL,
    game_days REAL NOT NULL,
    scene INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    speaker TEXT NOT NULL DEFAULT '',
    speaker_ref TEXT NOT NULL DEFAULT '',
    text TEXT
);
CREATE INDEX IF NOT EXISTS idx_npc_events_lookup
    ON npc_events (world_id, timeline_id, npc_key, id);

CREATE TABLE IF NOT EXISTS permanent_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    npc_key TEXT NOT NULL,
    summary TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 5,
    game_days REAL NOT NULL DEFAULT 0.0,
    t REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_perm_mem_lookup
    ON permanent_memories (world_id, timeline_id, npc_key);

CREATE TABLE IF NOT EXISTS npc_bios (
    npc_key TEXT PRIMARY KEY,
    base_id TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    bio_text TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'generated',
    updated_at REAL NOT NULL
);

-- Unlike npc_bios, these profiles are save/timeline scoped and structured.
-- They hold the NPC's current character state, not just a one-time biography.
CREATE TABLE IF NOT EXISTS npc_bio_states (
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    npc_key TEXT NOT NULL,
    base_id TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    profile_json TEXT NOT NULL DEFAULT '{}',
    rendered_bio TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'evolving',
    evolution_count INTEGER NOT NULL DEFAULT 0,
    last_game_days REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (world_id, timeline_id, npc_key)
);
CREATE INDEX IF NOT EXISTS idx_npc_bio_states_lookup
    ON npc_bio_states (world_id, timeline_id, npc_key);

CREATE TABLE IF NOT EXISTS generated_names (
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    base_id TEXT NOT NULL DEFAULT '',
    assigned_name TEXT NOT NULL,
    race TEXT NOT NULL DEFAULT '',
    sex TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (world_id, timeline_id, ref_id)
);

CREATE TABLE IF NOT EXISTS relationships (
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    npc_key TEXT NOT NULL,
    disposition_delta INTEGER NOT NULL DEFAULT 0,
    trust_level TEXT NOT NULL DEFAULT 'neutral',
    notes TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (world_id, timeline_id, npc_key)
);

CREATE TABLE IF NOT EXISTS world_chronicle (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    actors_json TEXT NOT NULL DEFAULT '[]',
    game_days REAL NOT NULL DEFAULT 0.0,
    t REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS player_legend (
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    legend_key TEXT NOT NULL,
    summary TEXT NOT NULL,
    game_days REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (world_id, timeline_id, legend_key)
);

CREATE TABLE IF NOT EXISTS custom_quests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    title TEXT NOT NULL,
    giver_ref TEXT NOT NULL DEFAULT '',
    giver_name TEXT NOT NULL DEFAULT '',
    objective TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    progress_note TEXT NOT NULL DEFAULT '',
    game_days REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS dm_state (
    world_id TEXT NOT NULL,
    timeline_id TEXT NOT NULL,
    state_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (world_id, timeline_id, state_key)
);
"""


def safe_key(form_id: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", str(form_id or "")).upper().zfill(8)[:8] or "00000000"


class MemoryStore:
    """Thread-safe SQLite WAL store for NPC memory, save timelines, bios, and world state."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / DB_FILENAME
        self._lock = threading.RLock()
        self._closing = threading.Event()
        self._closed = False
        self._last_t = 0.0
        self.active_world_id = "default"
        self.active_timeline_id = "main"
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._known_names: dict[str, str] = {}
        self._dirty = False
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Permanent verbatim memory (2026-12-14): full-text index + name tags over npc_events.
            self._conn.executescript(
                "CREATE VIRTUAL TABLE IF NOT EXISTS npc_event_fts USING fts5(text, speaker, "
                "content='npc_events', content_rowid='id');"
                "CREATE TABLE IF NOT EXISTS npc_event_tags (event_id INTEGER, tag TEXT, "
                "PRIMARY KEY (tag, event_id)) WITHOUT ROWID;"
            )
            # The index reads its text from npc_events, so "SELECT FROM npc_event_fts" always has rows and never
            # showed a missing index: count what is really indexed (docsize) against the saved lines instead. An
            # index made on an existing database held 19 of 2248 lines (2026-12-15), so recall missed old memories
            # and the cleanup's FTS 'delete' of never-indexed rows failed as "database disk image is malformed".
            indexed = self._conn.execute("SELECT COUNT(*) FROM npc_event_fts_docsize").fetchone()[0]
            saved = self._conn.execute("SELECT COUNT(*) FROM npc_events").fetchone()[0]
            if indexed != saved:
                print(f"[MEMORY] search index holds {indexed} of {saved} saved lines; rebuilding it")
                self._conn.execute("INSERT INTO npc_event_fts(npc_event_fts) VALUES('rebuild')")
                self._conn.commit()
            self._migrate_timelines_locked()
            for table, column, declaration in (
                ("timelines", "branch_cut_t", "REAL NOT NULL DEFAULT 0.0"),
                ("timelines", "state_complete", "INTEGER NOT NULL DEFAULT 0"),
                ("checkpoints", "state_json", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in {str(c["name"]) for c in self._conn.execute(f"PRAGMA table_info({table})")}:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            self._conn.commit()
            self._discover_worlds_locked()
            self._ensure_timeline_locked(self.active_world_id, self.active_timeline_id, "Main Timeline")

    def set_known_names(self, names) -> None:
        for n in names or ():
            n = str(n or "").strip()
            if len(n) >= 3:
                self._known_names[n.lower()] = n
        with self._lock:
            if self._closing.is_set():
                return
            if not getattr(self, "_committer", None):
                self._committer = threading.Thread(target=self._commit_loop, name="MemoryCommitter", daemon=True)
                self._committer.start()
                threading.Thread(target=self.cleanup_all, name="MemoryCleanup", daemon=True).start()

    SAVE_DIRS = (os.path.join(os.environ.get("LOCALAPPDATA", ""), "ModOrganizer", "Oblivion", "profiles"),
                 os.path.join(os.path.expanduser("~"), "Documents", "My Games", "Oblivion", "Saves"))

    def cleanup_all(self) -> None:
        if self._closing.is_set():
            return
        self.prune_deleted_saves()
        if not self._closing.is_set():
            self.prune_dead_timelines()

    def prune_deleted_saves(self, days: float = 1.0) -> int:
        """Delete checkpoints whose save file is gone (no .obse names its cp_ id), older than `days`.
        Skipped (logged) when no co-save exists or ANY co-save has no checkpoint id: that save's memories
        cannot be tied to a checkpoint, so none is provably unused. prune_dead_timelines then removes
        the timelines no checkpoint reaches any more."""
        import re
        pat = re.compile(rb"cp_[0-9a-f]+")
        ids, cosaves = set(), 0
        for d in self.SAVE_DIRS:
            if self._closing.is_set():
                return 0
            if not os.path.isdir(d):
                continue
            for base, _dirs, files in os.walk(d):
                for f in files:
                    if self._closing.is_set():
                        return 0
                    if not f.lower().endswith(".obse"):
                        continue
                    try:
                        with open(os.path.join(base, f), "rb") as fh:
                            found = pat.findall(fh.read())
                    except OSError as exc:
                        print(f"[MEMORY CLEANUP ERROR] reading save {f} failed: {exc}; deleted-save check skipped")
                        return 0
                    cosaves += 1
                    if not found:
                        print(f"[MEMORY CLEANUP] co-save {f} has no Sentient checkpoint id; deleted-save check skipped")
                        return 0
                    ids.update(x.decode("ascii") for x in found)
        if not cosaves:
            print("[MEMORY CLEANUP] no Oblivion co-save found; deleted-save check skipped")
            return 0
        cutoff = time.time() - days * 86400
        with self._lock:
            if self._closing.is_set():
                return 0
            try:
                rows = self._conn.execute("SELECT checkpoint_id FROM checkpoints WHERE created_at < ?", (cutoff,)).fetchall()
                gone = [r["checkpoint_id"] for r in rows if r["checkpoint_id"] not in ids]
                for cp in gone:
                    self._conn.execute("DELETE FROM checkpoints WHERE checkpoint_id = ?", (cp,))
                self._conn.commit()
            except sqlite3.Error as exc:
                print(f"[MEMORY CLEANUP ERROR] deleting checkpoints of deleted saves failed: {exc}")
                self._conn.rollback()
                return 0
        if gone:
            print(f"[MEMORY CLEANUP] deleted {len(gone)} checkpoint(s) whose save file is gone")
        return len(gone)

    def prune_dead_timelines(self, days: float = 7.0) -> int:
        """Delete timelines no save can reach: not active, no checkpoint, no child timeline, nothing written
        for `days`. Lines on any reachable timeline are never touched."""
        cutoff = time.time() - days * 86400
        removed = 0
        with self._lock:
            if self._closing.is_set():
                return 0
            try:
                rows = self._conn.execute(
                    """SELECT t.world_id, t.timeline_id FROM timelines t
                       WHERE t.active = 0 AND t.timeline_id <> 'main'
                         AND NOT EXISTS (SELECT 1 FROM checkpoints c WHERE c.world_id = t.world_id AND c.timeline_id = t.timeline_id)
                         AND NOT EXISTS (SELECT 1 FROM timelines k WHERE k.world_id = t.world_id AND k.parent_id = t.timeline_id)
                         AND COALESCE((SELECT MAX(e.t) FROM npc_events e WHERE e.world_id = t.world_id AND e.timeline_id = t.timeline_id), t.created_at) < ?""",
                    (cutoff,)).fetchall()
                for wid, tid in ((r["world_id"], r["timeline_id"]) for r in rows):
                    if (wid, tid) == (self.active_world_id, self.active_timeline_id):
                        continue
                    ev = self._conn.execute("SELECT id, text, speaker FROM npc_events WHERE world_id = ? AND timeline_id = ?",
                                            (wid, tid)).fetchall()
                    for e in ev:
                        if e["text"]:
                            self._conn.execute("INSERT INTO npc_event_fts(npc_event_fts, rowid, text, speaker) VALUES('delete', ?, ?, ?)",
                                               (e["id"], e["text"], e["speaker"]))
                        self._conn.execute("DELETE FROM npc_event_tags WHERE event_id = ?", (e["id"],))
                    self._conn.execute("DELETE FROM npc_events WHERE world_id = ? AND timeline_id = ?", (wid, tid))
                    self._conn.execute("DELETE FROM timeline_cuts WHERE world_id = ? AND timeline_id = ?", (wid, tid))
                    self._conn.execute("DELETE FROM timelines WHERE world_id = ? AND timeline_id = ?", (wid, tid))
                    removed += 1
                self._conn.commit()
            except sqlite3.Error as exc:
                print(f"[MEMORY CLEANUP ERROR] pruning dead timelines failed: {exc}")
                self._conn.rollback()
                return 0
        if removed:
            print(f"[MEMORY CLEANUP] deleted {removed} dead timeline(s) no save can load")
        return removed

    def _commit_loop(self) -> None:
        while not self._closing.wait(2.0):
            self.commit_pending()

    def commit_pending(self) -> None:
        with self._lock:
            if self._closed or not self._dirty:
                return
            try:
                self._conn.commit()
                self._dirty = False
            except sqlite3.Error as exc:
                print(f"[MEMORY ERROR] grouped commit failed: {exc}")

    def _tags(self, speaker: str, text: str) -> list[str]:
        out = {"speaker:" + speaker.lower()} if speaker else set()
        words = re.findall(r"[A-Za-z'\-]+", text or "")
        for n in (1, 2, 3):
            for i in range(len(words) - n + 1):
                span = " ".join(words[i:i + n]).lower()
                if span in self._known_names:
                    out.add("name:" + span)
        return sorted(out)

    _STOP = set("the a an and or but if of to in on at for with you your i me my we our is are was were be it "
                "that this what who how why when where not no do does did have has had will would can could "
                "just so as they them their he she his her him".split())

    def recall(self, form_id: str, *, names=(), text: str = "", exclude=(), limit: int = 3,
               world_id: str | None = None, timeline_id: str | None = None) -> list[dict[str, Any]]:
        """The best few remembered lines for this moment, verbatim, visible on this save's timeline."""
        key = safe_key(form_id)
        skip = {str(x) for x in exclude or () if x}
        tags = [("name:" + n.lower()) for n in names if n] + [("speaker:" + n.lower()) for n in names if n]
        words = [w for w in re.findall(r"[A-Za-z']{3,}", (text or "").lower()) if w not in self._STOP][:12]
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            bounds = self._lineage_bounds_locked(tid, wid)
            days = {t: d for t, d, _ in bounds}; stamps = {t: stamp for t, _, stamp in bounds}
            cuts = self._cuts_locked(wid, list(days))
            # Constrain the SQL candidates before top-N ranking so abandoned newer rows cannot crowd out valid history.
            clauses=[]; bound_args=[]
            for anc, max_day, max_t in bounds:
                cond=["e.timeline_id=?"]; av=[anc]
                if max_day is not None:cond.append("e.game_days"+ ("<?" if max_t==0 else "<=?"));av.append(max_day)
                if max_t not in (None,0):cond.append("e.t<=?");av.append(max_t)
                clauses.append("("+" AND ".join(cond)+")");bound_args.extend(av)
            where="("+" OR ".join(clauses)+")"
            rows = []
            try:
                if tags:
                    q = ",".join("?" * len(tags))
                    rows += self._conn.execute(
                        f"SELECT e.* FROM npc_events e JOIN npc_event_tags g ON g.event_id = e.id "
                        f"WHERE e.world_id = ? AND e.npc_key = ? AND {where} AND g.tag IN ({q}) "
                        f"GROUP BY e.id ORDER BY count(*) DESC, e.id DESC LIMIT ?",
                        (wid, key, *bound_args, *tags, limit * 4)).fetchall()
                if words:
                    match = " OR ".join('"' + w + '"' for w in words)
                    rows += self._conn.execute(
                        f"SELECT e.* FROM npc_event_fts f JOIN npc_events e ON e.id = f.rowid "
                        f"WHERE e.world_id = ? AND e.npc_key = ? AND {where} AND npc_event_fts MATCH ? "
                        f"ORDER BY bm25(npc_event_fts) LIMIT ?", (wid, key, *bound_args, match, limit * 4)).fetchall()
            except sqlite3.Error as exc:
                print(f"[MEMORY ERROR] recall for {key} failed: {exc}")
                return []
            out, seen = [], set()
            for r in rows:
                rd, rt = float(r["game_days"]), float(r["t"])
                max_day = days.get(r["timeline_id"])
                if not self._within_checkpoint(rt, rd, max_day, stamps.get(r["timeline_id"])) or self._is_cut(rt, rd, cuts):
                    continue
                if not r["text"] or r["text"] in skip or r["id"] in seen:
                    continue
                seen.add(r["id"])
                out.append({"summary": f"Heard {r['speaker'] or 'someone'} say: \"{r['text']}\"", "game_days": rd})
                if len(out) >= limit:
                    break
            return out

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closing.set()
            self.commit_pending()
            self._closed = True
            try:
                self._conn.close()
            except sqlite3.Error as _err:
                _logging.getLogger("oblivion_bridge").warning("[memory.py:413] failed: self._conn.close(): %r", _err)
                pass

    def _stamp(self) -> float:
        # Strictly monotonic timestamp so rows written after a timeline cut sort strictly after it.
        self._last_t = max(time.time(), self._last_t + 1e-6)
        return self._last_t

    def _migrate_timelines_locked(self) -> None:
        """Upgrade legacy single-column PK(timeline_id) tables to PK(world_id, timeline_id)."""
        cols = self._conn.execute("PRAGMA table_info(timelines)").fetchall()
        pk_cols = [str(c["name"]) for c in cols if int(c["pk"] or 0) > 0]
        if pk_cols == ["timeline_id"]:
            self._conn.executescript(
                """
                CREATE TABLE timelines_v2 (
                    world_id TEXT NOT NULL,
                    timeline_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT 'Main Timeline',
                    branch_game_days REAL NOT NULL DEFAULT 0.0,
                    created_at REAL NOT NULL,
                    active INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (world_id, timeline_id)
                );
                INSERT OR IGNORE INTO timelines_v2
                    (world_id, timeline_id, parent_id, label, branch_game_days, created_at, active)
                SELECT world_id, timeline_id, parent_id, label, branch_game_days, created_at, active
                FROM timelines;
                DROP TABLE timelines;
                ALTER TABLE timelines_v2 RENAME TO timelines;
                """
            )

    def _discover_worlds_locked(self) -> None:
        """Backfill timeline rows for existing worlds/saves and select latest playthrough."""
        pairs = self._conn.execute(
            """
            SELECT world_id, timeline_id FROM npc_events
            UNION SELECT world_id, timeline_id FROM checkpoints
            UNION SELECT world_id, timeline_id FROM generated_names
            UNION SELECT world_id, timeline_id FROM npc_bio_states
            UNION SELECT world_id, timeline_id FROM permanent_memories
            UNION SELECT world_id, timeline_id FROM relationships
            UNION SELECT world_id, timeline_id FROM world_chronicle
            UNION SELECT world_id, timeline_id FROM custom_quests
            """
        ).fetchall()
        for row in pairs:
            wid = str(row["world_id"] or "default")
            tid = str(row["timeline_id"] or "main")
            self._ensure_timeline_locked(wid, tid, "Main Timeline" if tid == "main" else tid)

        # Remove empty placeholder default row if real playthroughs already exist.
        latest = self._conn.execute(
            """
            SELECT world_id, MAX(last_t) AS ts FROM (
                SELECT world_id, MAX(t) AS last_t FROM npc_events WHERE world_id != 'default' GROUP BY world_id
                UNION ALL
                SELECT world_id, MAX(created_at) AS last_t FROM checkpoints WHERE world_id != 'default' GROUP BY world_id
                UNION ALL
                SELECT world_id, MAX(created_at) AS last_t FROM generated_names WHERE world_id != 'default' GROUP BY world_id
            )
            GROUP BY world_id ORDER BY ts DESC LIMIT 1
            """
        ).fetchone()
        if latest and latest["world_id"]:
            self.active_world_id = str(latest["world_id"])
            act_tl = self._conn.execute(
                "SELECT timeline_id FROM timelines WHERE world_id = ? ORDER BY active DESC, created_at ASC LIMIT 1",
                (self.active_world_id,),
            ).fetchone()
            if act_tl:
                self.active_timeline_id = str(act_tl["timeline_id"])

    def _ensure_timeline_locked(
        self,
        world_id: str,
        timeline_id: str,
        label: str = "Main Timeline",
        parent_id: str = "",
        branch_game_days: float = 0.0,
    ) -> None:
        row = self._conn.execute(
            "SELECT timeline_id FROM timelines WHERE world_id = ? AND timeline_id = ?",
            (world_id, timeline_id),
        ).fetchone()
        if row is None:
            self._conn.execute(
                """INSERT INTO timelines (world_id, timeline_id, parent_id, label, branch_game_days, created_at, active)
                   VALUES (?, ?, ?, ?, ?, ?, 1)""",
                (world_id, timeline_id, parent_id, label, round(branch_game_days, 4), self._stamp()),
            )
            self._conn.commit()

    def _lineage_bounds_locked(self, timeline_id: str, world_id: str) -> list[tuple[str, float | None, float | None]]:
        """Exact ancestor day and monotonic checkpoint-time bounds, cumulative over nested branches.

        Zero timestamp denotes a legacy branch without sufficient checkpoint provenance. For it,
        only strictly earlier game-day immutable history is recoverable; mutable state is withheld.
        """
        chain = []
        visited: set[str] = set()
        current, max_day, max_t = timeline_id, None, None
        while current and current not in visited:
            visited.add(current)
            row = self._conn.execute(
                "SELECT parent_id, branch_game_days, branch_cut_t FROM timelines WHERE world_id=? AND timeline_id=?",
                (world_id, current),
            ).fetchone()
            chain.append((current, max_day, max_t))
            if row is None or not row["parent_id"]:
                break
            day, stamp = float(row["branch_game_days"]), float(row["branch_cut_t"] or 0)
            max_day = day if max_day is None else min(day, max_day)
            max_t = stamp if max_t is None else min(stamp, max_t)
            current = str(row["parent_id"])
        return list(reversed(chain))

    def _lineage_locked(self, timeline_id: str, world_id: str | None = None) -> list[tuple[str, float | None]]:
        return [(t, d) for t, d, _ in self._lineage_bounds_locked(timeline_id, world_id or self.active_world_id)]

    _IMMUTABLE_TABLES = {
        "npc_events": ("t", "game_days"),
        "permanent_memories": ("t", "game_days"),
        "world_chronicle": ("t", "game_days"),
    }
    _STATE_TABLES = {
        "npc_bio_states": ("npc_key", "updated_at", "last_game_days"),
        "generated_names": ("ref_id", "created_at", None),
        "relationships": ("npc_key", "updated_at", None),
        "player_legend": ("legend_key", "updated_at", "game_days"),
        "custom_quests": ("title", "updated_at", "game_days"),
        "dm_state": ("state_key", "updated_at", None),
    }

    @staticmethod
    def _within_checkpoint(row_t: float, row_day: float | None, max_day: float | None, max_t: float | None, *, mutable: bool = False) -> bool:
        if max_day is not None and row_day is not None and row_day > max_day:
            return False
        if max_t == 0:
            return not mutable and row_day is not None and max_day is not None and row_day < max_day
        return max_t is None or row_t <= max_t

    def _immutable_rows_locked(self, table: str, wid: str, tid: str, *, npc_key: str | None = None) -> list[dict[str, Any]]:
        stamp, day_col = self._IMMUTABLE_TABLES[table]
        bounds = self._lineage_bounds_locked(tid, wid)
        cuts = self._cuts_locked(wid, [t for t, _, _ in bounds])
        out: list[dict[str, Any]] = []
        for anc, max_day, max_t in bounds:
            clause = " AND npc_key=?" if npc_key is not None else ""
            args = (wid, anc, npc_key) if npc_key is not None else (wid, anc)
            for row in self._conn.execute(f"SELECT * FROM {table} WHERE world_id=? AND timeline_id=?" + clause, args):
                rt, rd = float(row[stamp]), float(row[day_col])
                if self._within_checkpoint(rt, rd, max_day, max_t) and not self._is_cut(rt, rd, cuts):
                    out.append(dict(row))
        return out

    def _state_rows_locked(self, table: str, wid: str, tid: str, *, key: str | None = None) -> list[dict[str, Any]]:
        """Effective mutable state. A restored checkpoint snapshot is complete (absence is also state).

        Legacy ancestors retain only rows with provable clock bounds; no future state is guessed
        where the old schema overwrote a previous value.
        """
        key_col, stamp, day_col = self._STATE_TABLES[table]
        bounds = self._lineage_bounds_locked(tid, wid)
        cuts = self._cuts_locked(wid, [t for t, _, _ in bounds])
        out: dict[str, dict[str, Any]] = {}
        for anc, max_day, max_t in reversed(bounds):
            clause = f" AND {key_col}=?" if key is not None else ""
            args = (wid, anc, key) if key is not None else (wid, anc)
            for row in self._conn.execute(f"SELECT * FROM {table} WHERE world_id=? AND timeline_id=?" + clause + f" ORDER BY {stamp} DESC", args):
                rt = float(row[stamp]); rd = float(row[day_col]) if day_col else None
                if not self._within_checkpoint(rt, rd, max_day, max_t, mutable=True):
                    continue
                if rd is not None and self._is_cut(rt, rd, cuts):
                    continue
                k = str(row[key_col]); k = k.casefold() if table == "custom_quests" else k
                out.setdefault(k, dict(row))
            node = self._conn.execute("SELECT state_complete FROM timelines WHERE world_id=? AND timeline_id=?", (wid, anc)).fetchone()
            if node and node["state_complete"]:
                break
        return list(out.values())

    def _checkpoint_snapshot_locked(self, wid: str, tid: str) -> dict[str, list[dict[str, Any]]]:
        return {table: self._state_rows_locked(table, wid, tid) for table in self._STATE_TABLES}

    def _new_checkpoint_branch_locked(self, row: sqlite3.Row, label: str) -> dict[str, Any]:
        wid, parent = str(row["world_id"]), str(row["timeline_id"])
        cp_day, cp_stamp = float(row["game_days"]), float(row["created_at"])
        tid = f"tl_{uuid.uuid4().hex[:12]}"
        self._ensure_timeline_locked(wid, tid, label=label, parent_id=parent, branch_game_days=cp_day)
        self._conn.execute("UPDATE timelines SET branch_cut_t=? WHERE world_id=? AND timeline_id=?", (cp_stamp, wid, tid))
        snapshot = None
        try:
            candidate = json.loads(str(row["state_json"] or ""))
            if isinstance(candidate, dict) and candidate.get("version") == 1 and set(candidate.get("state", {})) == set(self._STATE_TABLES):
                snapshot = candidate["state"]
        except (ValueError, TypeError):
            pass
        if snapshot is None:
            # Older co-saves did not freeze mutable state. Preserve only rows whose bound is demonstrable.
            snapshot = self._checkpoint_snapshot_locked(wid, tid)
        for table, rows in snapshot.items():
            expected = {str(c["name"]) for c in self._conn.execute(f"PRAGMA table_info({table})")} - ({"id"} if table == "custom_quests" else set())
            for item in rows:
                data = {k:v for k,v in item.items() if k != "id" or table != "custom_quests"}
                if set(data) != expected:
                    raise ValueError(f"Invalid checkpoint state schema: {table}")
                data.update(world_id=wid, timeline_id=tid)
                cols = sorted(expected); marks = ",".join("?" for _ in cols)
                self._conn.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({marks})", [data[k] for k in cols])
        self._conn.execute("UPDATE timelines SET state_complete=1 WHERE world_id=? AND timeline_id=?", (wid,tid))
        self.set_context(wid, tid)
        return {"branched":True,"known_checkpoint":True,"parent_timeline_id":parent,"world_id":wid,"timeline_id":tid,"game_days":cp_day}

    def _cuts_locked(self, world_id: str, timeline_ids: list[str]) -> list[tuple[float, float]]:
        if not timeline_ids:
            return []
        marks = ",".join("?" for _ in timeline_ids)
        rows = self._conn.execute(
            f"SELECT cut_t, game_days FROM timeline_cuts WHERE world_id = ? AND timeline_id IN ({marks})",
            (world_id, *timeline_ids),
        ).fetchall()
        return [(float(r["cut_t"]), float(r["game_days"])) for r in rows]

    @staticmethod
    def _is_cut(row_t: float, row_days: float, cuts: list[tuple[float, float]]) -> bool:
        return any(row_t < cut_t and row_days > cut_days for cut_t, cut_days in cuts)

    # --- Context / Timeline / Co-save Management ------------------------------

    def set_context(self, world_id: str = "default", timeline_id: str = "main") -> None:
        with self._lock:
            self.active_world_id = (world_id or "default")[:80]
            self.active_timeline_id = (timeline_id or "main")[:80]
            self._ensure_timeline_locked(self.active_world_id, self.active_timeline_id)
            self._conn.execute(
                "UPDATE timelines SET active = CASE WHEN timeline_id = ? THEN 1 ELSE 0 END WHERE world_id = ?",
                (self.active_timeline_id, self.active_world_id),
            )
            self._conn.commit()

    def record_checkpoint(self, checkpoint_id: str, *, game_days: float, world_id: str | None = None, save_slot: str = "", label: str = "") -> dict[str, Any]:
        """Bind immutable event time and exact mutable state to a native co-save checkpoint."""
        with self._lock:
            wid = world_id or self.active_world_id
            if wid != self.active_world_id:
                raise ValueError("Checkpoint world differs from active native world")
            tid = self.active_timeline_id; self._ensure_timeline_locked(wid, tid)
            cid = checkpoint_id.strip() or f"cp_{uuid.uuid4().hex[:12]}"; now = self._stamp()
            snapshot = json.dumps({"version":1,"state":self._checkpoint_snapshot_locked(wid, tid)}, ensure_ascii=False, separators=(",",":"))
            existing = self._conn.execute("SELECT world_id FROM checkpoints WHERE checkpoint_id=?",(cid,)).fetchone()
            if existing is not None and existing["world_id"] != wid:
                raise ValueError("Checkpoint identity collision across worlds")
            self._conn.execute("""INSERT OR REPLACE INTO checkpoints (checkpoint_id,world_id,timeline_id,save_slot,label,game_days,created_at,state_json) VALUES (?,?,?,?,?,?,?,?)""",(cid,wid,tid,save_slot[:64],label[:120],round(game_days,4),now,snapshot))
            self._conn.commit()
            return {"checkpoint_id":cid,"world_id":wid,"timeline_id":tid,"game_days":round(game_days,4)}

    def sync_checkpoint_load(self, checkpoint_id: str, *, game_days: float, world_id: str | None = None, label: str = "") -> dict[str, Any]:
        """Every load is an independent fork. Unknown or cross-world checkpoint has no parent."""
        with self._lock:
            wid=world_id or self.active_world_id
            row=self._conn.execute("SELECT * FROM checkpoints WHERE checkpoint_id=? AND world_id=?",(checkpoint_id.strip(),wid)).fetchone() if checkpoint_id.strip() else None
            if row is not None:
                return self._new_checkpoint_branch_locked(row,label.strip() or f"Branch Day {float(row['game_days']):.1f}")
            tid=f"tl_{uuid.uuid4().hex[:12]}"
            self._ensure_timeline_locked(wid,tid,label=label.strip() or "Unattested save (isolated)")
            self._conn.execute("UPDATE timelines SET state_complete=1 WHERE world_id=? AND timeline_id=?",(wid,tid)); self.set_context(wid,tid)
            return {"branched":True,"known_checkpoint":False,"world_id":wid,"timeline_id":tid,"game_days":round(game_days,4)}

    def open_native_session(self, session_id: str, *, world_id: str, checkpoint_id: str = "", game_days: float = 0.0) -> dict[str, Any]:
        """Native session identity persists across bridge reconnects; loading rotates it in the extender."""
        session, wid, cp = session_id.strip()[:80], world_id.strip()[:80], checkpoint_id.strip()[:80]
        if not session or not wid:
            return self.sync_checkpoint_load(cp, world_id=wid or self.active_world_id, game_days=game_days)
        with self._lock:
            row=self._conn.execute("SELECT * FROM native_sessions WHERE session_id=?",(session,)).fetchone()
            if row is not None:
                target=str(row["timeline_id"])
                valid=row["world_id"]==wid and row["loaded_checkpoint"]==cp and self._conn.execute("SELECT 1 FROM timelines WHERE world_id=? AND timeline_id=?",(wid,target)).fetchone() is not None
                if valid:
                    self.set_context(wid,target)
                    return {"world_id":wid,"timeline_id":target,"known_checkpoint":bool(row["known_checkpoint"]),"branched":False,"game_days":round(game_days,4)}
                raise ValueError("Native session identity reused for unrelated save provenance")
            result=self.sync_checkpoint_load(cp,world_id=wid,game_days=game_days)
            self._conn.execute("INSERT INTO native_sessions(session_id,world_id,timeline_id,loaded_checkpoint,known_checkpoint,created_at) VALUES(?,?,?,?,?,?)",(session,wid,result["timeline_id"],cp,int(bool(result["known_checkpoint"])),self._stamp()))
            self._conn.commit();return result

    def list_worlds(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT world_id FROM timelines ORDER BY CASE WHEN world_id = ? THEN 0 ELSE 1 END, created_at DESC",
                (self.active_world_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                wid = str(r["world_id"])
                ev_cnt = self._conn.execute("SELECT COUNT(*) FROM npc_events WHERE world_id = ?", (wid,)).fetchone()[0]
                cp_cnt = self._conn.execute("SELECT COUNT(*) FROM checkpoints WHERE world_id = ?", (wid,)).fetchone()[0]
                if wid == "default" and ev_cnt == 0 and cp_cnt == 0 and wid != self.active_world_id:
                    continue
                out.append(
                    {
                        "world_id": wid,
                        "active": wid == self.active_world_id,
                        "event_count": int(ev_cnt),
                        "checkpoint_count": int(cp_cnt),
                    }
                )
            return out

    def list_timelines(self, world_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            wid = world_id or self.active_world_id
            self._ensure_timeline_locked(wid, self.active_timeline_id if wid == self.active_world_id else "main")
            rows = self._conn.execute(
                "SELECT * FROM timelines WHERE world_id = ? ORDER BY created_at ASC",
                (wid,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                tid = str(r["timeline_id"])
                ev_count = self._conn.execute(
                    "SELECT COUNT(*) FROM npc_events WHERE world_id = ? AND timeline_id = ?",
                    (wid, tid),
                ).fetchone()[0]
                mem_count = self._conn.execute(
                    "SELECT COUNT(*) FROM permanent_memories WHERE world_id = ? AND timeline_id = ?",
                    (wid, tid),
                ).fetchone()[0]
                named_count = self._conn.execute(
                    "SELECT COUNT(*) FROM generated_names WHERE world_id = ? AND timeline_id = ?",
                    (wid, tid),
                ).fetchone()[0]
                cps = self._conn.execute(
                    "SELECT checkpoint_id, save_slot, label, game_days, created_at FROM checkpoints "
                    "WHERE world_id = ? AND timeline_id = ? ORDER BY created_at DESC LIMIT 25",
                    (wid, tid),
                ).fetchall()
                out.append(
                    {
                        "timeline_id": tid,
                        "world_id": wid,
                        "parent_id": str(r["parent_id"]),
                        "label": str(r["label"]),
                        "branch_game_days": float(r["branch_game_days"]),
                        "created_at": float(r["created_at"]),
                        "active": wid == self.active_world_id and tid == self.active_timeline_id,
                        "event_count": int(ev_count),
                        "memory_count": int(mem_count),
                        "named_npc_count": int(named_count),
                        "checkpoints": [dict(cp) for cp in cps],
                    }
                )
            return out

    def branch_from_checkpoint(self, checkpoint_id: str, *, label: str = "") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM checkpoints WHERE checkpoint_id=?",(checkpoint_id.strip(),)).fetchone()
            if row is None:
                return None
            branch_label=label.strip()[:80] or f"Branch from {checkpoint_id} (Day {float(row['game_days']):.1f})"
            result=self._new_checkpoint_branch_locked(row,branch_label)
            return {**result,"parent_id":result["parent_timeline_id"],"label":branch_label}

    def create_timeline(self, label: str, *, branch_game_days: float = 0.0, parent_id: str = "") -> dict[str, Any]:
        with self._lock:
            tid = f"tl_{uuid.uuid4().hex[:8]}"
            parent = parent_id or self.active_timeline_id
            self._ensure_timeline_locked(
                self.active_world_id,
                tid,
                label=label.strip()[:80] or "New Timeline",
                parent_id=parent,
                branch_game_days=branch_game_days,
            )
            self._conn.execute("UPDATE timelines SET branch_cut_t=? WHERE world_id=? AND timeline_id=?", (self._stamp(), self.active_world_id, tid))
            self.set_context(self.active_world_id, tid)
            return {"timeline_id": tid, "parent_id": parent, "label": label.strip()[:80] or "New Timeline"}

    def delete_timeline(self, timeline_id: str, *, world_id: str | None = None) -> bool:
        with self._lock:
            wid = world_id or self.active_world_id
            if timeline_id == "main" or (wid == self.active_world_id and timeline_id == self.active_timeline_id):
                return False
            for table in (
                "npc_events",
                "permanent_memories",
                "generated_names",
                "npc_bio_states",
                "relationships",
                "world_chronicle",
                "player_legend",
                "custom_quests",
                "dm_state",
                "checkpoints",
                "timeline_cuts",
                "native_sessions",
                "timelines",
            ):
                self._conn.execute(f"DELETE FROM {table} WHERE world_id = ? AND timeline_id = ?", (wid, timeline_id))
            self._conn.commit()
            return True

    # --- Per-NPC Conversation Memory & Timeline Cuts --------------------------

    def append(
        self,
        form_id: str,
        *,
        kind: str,
        speaker: str,
        speaker_ref: str,
        text: str | None,
        scene: int,
        game_days: float,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown memory kind {kind!r}")
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            cur = self._conn.execute(
                """INSERT INTO npc_events
                   (world_id, timeline_id, npc_key, t, game_days, scene, kind, speaker, speaker_ref, text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    wid,
                    tid,
                    safe_key(form_id),
                    self._stamp(),
                    round(game_days, 4),
                    int(scene),
                    kind,
                    speaker[:120],
                    safe_key(speaker_ref) if speaker_ref else "",
                    text,
                ),
            )
            if text:
                eid = cur.lastrowid
                self._conn.execute("INSERT INTO npc_event_fts (rowid, text, speaker) VALUES (?, ?, ?)",
                                   (eid, text, speaker[:120]))
                self._conn.executemany("INSERT OR IGNORE INTO npc_event_tags (event_id, tag) VALUES (?, ?)",
                                       [(eid, t) for t in self._tags(speaker, text)])
            # Grouped commit: the background committer saves every 2 s; this connection already sees the row.
            self._dirty = True

    def cut(self, game_days: float, *, world_id: str | None = None, timeline_id: str | None = None) -> None:
        """Hide every row written so far whose game day is later than ``game_days``."""
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            self._conn.execute(
                "INSERT INTO timeline_cuts (world_id, timeline_id, cut_t, game_days) VALUES (?, ?, ?, ?)",
                (wid, tid, self._stamp(), round(game_days, 4)),
            )
            self._conn.commit()

    def recent(self, form_id: str, limit: int, *, world_id: str | None = None, timeline_id: str | None = None) -> list[dict[str, Any]]:
        if limit<=0:return []
        with self._lock:
            wid=world_id or self.active_world_id; tid=timeline_id or self.active_timeline_id
            rows=self._immutable_rows_locked("npc_events",wid,tid,npc_key=safe_key(form_id));rows.sort(key=lambda r:(r["t"],r["id"]))
            return [{k:r[k] for k in ("t","game_days","scene","kind","speaker","speaker_ref","text")} for r in rows[-limit:]]

    def list_remembered_npcs(self, *, world_id: str | None = None, timeline_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows=self.list_met_npcs(world_id=world_id,timeline_id=timeline_id)
            return [{"npc_key":r["npc_key"],"turns":r["turns"],"last_day":r["last_day"],"permanent_count":r["permanent_count"],"has_bio":r["has_bio"],"display_name":r["assigned_name"]} for r in rows if r["turns"]]

    # --- Permanent Memories ---------------------------------------------------

    def add_permanent_memory(
        self,
        form_id: str,
        summary: str,
        *,
        importance: int = 5,
        game_days: float = 0.0,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> int:
        clean = " ".join(str(summary or "").split()).strip()[:300]
        if not clean:
            return 0
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            existing = self._conn.execute(
                """SELECT id FROM permanent_memories
                   WHERE world_id = ? AND timeline_id = ? AND npc_key = ? AND lower(summary) = lower(?)""",
                (wid, tid, key, clean),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            cur = self._conn.execute(
                """INSERT INTO permanent_memories (world_id, timeline_id, npc_key, summary, importance, game_days, t)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (wid, tid, key, clean, max(1, min(10, int(importance))), round(game_days, 4), self._stamp()),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def get_permanent_memories(self, form_id: str, *, limit: int=12, world_id: str | None=None, timeline_id: str | None=None) -> list[dict[str, Any]]:
        with self._lock:
            rows=self._immutable_rows_locked("permanent_memories",world_id or self.active_world_id,timeline_id or self.active_timeline_id,npc_key=safe_key(form_id))
            rows.sort(key=lambda r:(-int(r["importance"]),-float(r["t"])))
            return [{k:r[k] for k in ("id","summary","importance","game_days","t")} for r in rows[:limit]]

    def delete_permanent_memory(self, memory_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM permanent_memories WHERE id = ?", (int(memory_id),))
            self._conn.commit()
            return cur.rowcount > 0

    # --- Sticky NPC Bios ------------------------------------------------------

    def get_bio(self, form_id: str) -> dict[str, Any] | None:
        key = safe_key(form_id)
        with self._lock:
            row = self._conn.execute("SELECT * FROM npc_bios WHERE npc_key = ?", (key,)).fetchone()
            return dict(row) if row is not None else None

    def set_bio(
        self,
        form_id: str,
        bio_text: str,
        *,
        base_id: str = "",
        display_name: str = "",
        source: str = "generated",
    ) -> dict[str, Any]:
        key = safe_key(form_id)
        clean = " ".join(str(bio_text or "").split()).strip()[:900]
        now = self._stamp()
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO npc_bios (npc_key, base_id, display_name, bio_text, source, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (key, safe_key(base_id) if base_id else "", display_name[:120], clean, source[:32], now),
            )
            self._conn.commit()
        return {
            "npc_key": key,
            "base_id": safe_key(base_id) if base_id else "",
            "display_name": display_name[:120],
            "bio_text": clean,
            "source": source[:32],
            "updated_at": now,
        }

    def list_bios(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM npc_bios ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_bio(self, form_id: str) -> bool:
        key = safe_key(form_id)
        with self._lock:
            cur = self._conn.execute("DELETE FROM npc_bios WHERE npc_key = ?", (key,))
            self._conn.commit()
            return cur.rowcount > 0

    # --- Evolving NPC Bio State ----------------------------------------------

    def get_evolving_bio_state(self, form_id: str, *, world_id: str | None=None, timeline_id: str | None=None) -> dict[str,Any] | None:
        with self._lock:
            rows=self._state_rows_locked("npc_bio_states",world_id or self.active_world_id,timeline_id or self.active_timeline_id,key=safe_key(form_id))
            if not rows:return None
            result=rows[0]
            try:profile=json.loads(str(result.get("profile_json") or "{}"))
            except (ValueError,TypeError):profile={}
            result["profile"]=profile if isinstance(profile,dict) else {}; return result

    def set_evolving_bio_state(
        self,
        form_id: str,
        profile: dict[str, Any],
        rendered_bio: str,
        *,
        base_id: str = "",
        display_name: str = "",
        source: str = "evolving",
        game_days: float = 0.0,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> dict[str, Any]:
        """Write one bounded, structured profile to the current save timeline."""
        key = safe_key(form_id)
        clean_bio = " ".join(str(rendered_bio or "").split()).strip()[:1200]
        safe_profile = profile if isinstance(profile, dict) else {}
        try:
            profile_json = json.dumps(safe_profile, ensure_ascii=False, sort_keys=True, default=str)[:12000]
        except (TypeError, ValueError):
            profile_json = "{}"
        now = self._stamp()
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            old = self._conn.execute(
                "SELECT evolution_count FROM npc_bio_states WHERE world_id = ? AND timeline_id = ? AND npc_key = ?",
                (wid, tid, key),
            ).fetchone()
            count = int(old["evolution_count"] or 0) + 1 if old is not None else 1
            self._conn.execute(
                """INSERT OR REPLACE INTO npc_bio_states
                   (world_id, timeline_id, npc_key, base_id, display_name, profile_json,
                    rendered_bio, source, evolution_count, last_game_days, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    wid,
                    tid,
                    key,
                    safe_key(base_id) if base_id else "",
                    str(display_name or "")[:120],
                    profile_json,
                    clean_bio,
                    str(source or "evolving")[:40],
                    count,
                    round(float(game_days or 0.0), 4),
                    now,
                ),
            )
            self._conn.commit()
        return {
            "world_id": wid,
            "timeline_id": tid,
            "npc_key": key,
            "base_id": safe_key(base_id) if base_id else "",
            "display_name": str(display_name or "")[:120],
            "profile": safe_profile,
            "rendered_bio": clean_bio,
            "source": str(source or "evolving")[:40],
            "evolution_count": count,
            "last_game_days": round(float(game_days or 0.0), 4),
            "updated_at": now,
        }

    def list_evolving_bio_states(self, limit: int=500, *, world_id: str | None=None, timeline_id: str | None=None) -> list[dict[str,Any]]:
        with self._lock:
            rows=self._state_rows_locked("npc_bio_states",world_id or self.active_world_id,timeline_id or self.active_timeline_id)
            rows.sort(key=lambda r:float(r["updated_at"]),reverse=True)
            for r in rows:
                try:profile=json.loads(str(r.get("profile_json") or "{}"))
                except (TypeError,ValueError):profile={}
                r["profile"]=profile if isinstance(profile,dict) else {}
            return rows[:max(1,int(limit))]

    def delete_evolving_bio_state(
        self,
        form_id: str,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> bool:
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            cur = self._conn.execute(
                "DELETE FROM npc_bio_states WHERE world_id = ? AND timeline_id = ? AND npc_key = ?",
                (wid, tid, key),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --- Deterministic Generic NPC Names (per refID) --------------------------

    def get_generated_name_record(self, ref_id: str, *, world_id: str | None=None, timeline_id: str | None=None) -> dict[str,Any] | None:
        with self._lock:
            rows=self._state_rows_locked("generated_names",world_id or self.active_world_id,timeline_id or self.active_timeline_id,key=safe_key(ref_id));return rows[0] if rows else None

    def get_generated_name(
        self,
        ref_id: str,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> str | None:
        rec = self.get_generated_name_record(ref_id, world_id=world_id, timeline_id=timeline_id)
        return str(rec["assigned_name"]) if rec else None

    def clear_recent_events(
        self,
        form_id: str,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> int:
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            cur = self._conn.execute(
                "DELETE FROM npc_events WHERE world_id = ? AND timeline_id = ? AND npc_key = ?",
                (wid, tid, key),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def list_met_npcs(self, *, world_id: str | None=None, timeline_id: str | None=None) -> list[dict[str, Any]]:
        with self._lock:
            wid=world_id or self.active_world_id;tid=timeline_id or self.active_timeline_id
            ev_map:dict[str,dict[str,Any]]={};perm_map:dict[str,int]={}
            for r in self._immutable_rows_locked("npc_events",wid,tid):
                k=str(r["npc_key"]); e=ev_map.setdefault(k,{"turns":0,"last_day":0.0,"last_t":0.0});e["turns"]+=1;e["last_day"]=max(e["last_day"],float(r["game_days"]));e["last_t"]=max(e["last_t"],float(r["t"]))
            for r in self._immutable_rows_locked("permanent_memories",wid,tid):
                k=str(r["npc_key"]);perm_map[k]=perm_map.get(k,0)+1
            gen_map={str(r["ref_id"]):r for r in self._state_rows_locked("generated_names",wid,tid)}
            rel_map={str(r["npc_key"]):r for r in self._state_rows_locked("relationships",wid,tid)}
            out=[]
            for key in sorted(set(ev_map)|set(perm_map)|set(gen_map)|set(rel_map)):
                ev=ev_map.get(key,{});gen=gen_map.get(key,{});rel=rel_map.get(key,{});bio=self.get_bio(key)
                out.append({"npc_key":key,"base_id":str(gen.get("base_id") or (bio.get("base_id") if bio else "") or ""),"assigned_name":str(gen.get("assigned_name") or (bio.get("display_name") if bio else "") or ""),"race":str(gen.get("race") or ""),"sex":str(gen.get("sex") or ""),"turns":int(ev.get("turns") or 0),"last_day":float(ev.get("last_day") or 0),"last_t":float(ev.get("last_t") or gen.get("created_at") or 0),"permanent_count":perm_map.get(key,0),"disposition_delta":int(rel.get("disposition_delta") or 0),"trust_level":str(rel.get("trust_level") or "neutral"),"has_bio":bool(bio)})
            return sorted(out,key=lambda r:(r["turns"]>0,r["last_t"]),reverse=True)

    def set_generated_name(
        self,
        ref_id: str,
        assigned_name: str,
        *,
        base_id: str = "",
        race: str = "",
        sex: str = "",
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> None:
        key = safe_key(ref_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            self._conn.execute(
                """INSERT OR REPLACE INTO generated_names
                   (world_id, timeline_id, ref_id, base_id, assigned_name, race, sex, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (wid, tid, key, safe_key(base_id) if base_id else "", assigned_name[:80], race[:40], sex[:10], self._stamp()),
            )
            self._conn.commit()

    def generated_name_claims(self) -> list[dict[str, Any]]:
        """Every generated name in every save, in the order they keep their name when two collide: NPCs the player
        has talked with most first, then the earliest named."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT g.ref_id, g.assigned_name, MIN(g.created_at) AS first_at,
                          (SELECT COUNT(*) FROM npc_events e WHERE e.npc_key = g.ref_id) AS turns
                   FROM generated_names g
                   GROUP BY g.ref_id, g.assigned_name
                   ORDER BY turns DESC, first_at ASC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def list_generated_names(self, *, world_id: str | None=None,timeline_id: str | None=None) -> list[dict[str,Any]]:
        with self._lock:return sorted(self._state_rows_locked("generated_names",world_id or self.active_world_id,timeline_id or self.active_timeline_id),key=lambda r:float(r["created_at"]),reverse=True)

    # --- Relationships / Chronicle / Legend / Organic Quests ------------------

    def adjust_relationship(
        self,
        form_id: str,
        delta: int,
        *,
        note: str = "",
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> dict[str, Any]:
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            row = self._conn.execute(
                "SELECT disposition_delta, notes FROM relationships WHERE world_id = ? AND timeline_id = ? AND npc_key = ?",
                (wid, tid, key),
            ).fetchone()
            total = max(-100, min(100, (int(row["disposition_delta"]) if row else 0) + int(delta)))
            notes = note.strip()[:240] or (str(row["notes"]) if row else "")
            trust = (
                "devoted" if total >= 30 else
                "friendly" if total >= 10 else
                "hostile" if total <= -25 else
                "wary" if total <= -10 else
                "neutral"
            )
            self._conn.execute(
                """INSERT OR REPLACE INTO relationships
                   (world_id, timeline_id, npc_key, disposition_delta, trust_level, notes, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (wid, tid, key, total, trust, notes, self._stamp()),
            )
            self._conn.commit()
            return {"npc_key": key, "disposition_delta": total, "trust_level": trust, "notes": notes}

    def get_relationship(self, form_id: str, *, world_id: str | None=None,timeline_id: str | None=None) -> dict[str,Any]:
        key=safe_key(form_id)
        with self._lock:
            rows=self._state_rows_locked("relationships",world_id or self.active_world_id,timeline_id or self.active_timeline_id,key=key)
            return rows[0] if rows else {"npc_key":key,"disposition_delta":0,"trust_level":"neutral","notes":""}

    def add_chronicle(
        self,
        event_type: str,
        summary: str,
        *,
        location: str = "",
        actors: list[str] | None = None,
        game_days: float = 0.0,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> int:
        clean = " ".join(str(summary or "").split()).strip()[:320]
        if not clean:
            return 0
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            cur = self._conn.execute(
                """INSERT INTO world_chronicle
                   (world_id, timeline_id, event_type, summary, location, actors_json, game_days, t)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (wid, tid, event_type[:40], clean, location[:120], json.dumps(actors or []), round(game_days, 4), self._stamp()),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def recent_chronicle(self, limit: int=10, *, world_id: str | None=None,timeline_id: str | None=None) -> list[dict[str,Any]]:
        with self._lock:
            rows=self._immutable_rows_locked("world_chronicle",world_id or self.active_world_id,timeline_id or self.active_timeline_id);rows.sort(key=lambda r:float(r["t"]),reverse=True)
            for r in rows:
                try:r["actors"]=json.loads(r.pop("actors_json","[]"))
                except ValueError:r["actors"]=[]
            return rows[:limit]

    def set_legend(
        self,
        legend_key: str,
        summary: str,
        *,
        game_days: float = 0.0,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> None:
        clean = " ".join(str(summary or "").split()).strip()[:260]
        if not clean:
            return
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            self._conn.execute(
                """INSERT OR REPLACE INTO player_legend (world_id, timeline_id, legend_key, summary, game_days, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (wid, tid, legend_key[:64], clean, round(game_days, 4), self._stamp()),
            )
            self._conn.commit()

    def get_legend(self, *, limit: int=8,world_id: str | None=None,timeline_id: str | None=None) -> list[dict[str,Any]]:
        with self._lock:return sorted(self._state_rows_locked("player_legend",world_id or self.active_world_id,timeline_id or self.active_timeline_id),key=lambda r:float(r["updated_at"]),reverse=True)[:limit]

    def add_custom_quest(
        self,
        title: str,
        objective: str,
        *,
        giver_ref: str = "",
        giver_name: str = "",
        game_days: float = 0.0,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> dict[str, Any]:
        clean_title = " ".join(str(title or "").split()).strip()[:80]
        clean_obj = " ".join(str(objective or "").split()).strip()[:300]
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            existing = self._conn.execute(
                """SELECT * FROM custom_quests
                   WHERE world_id = ? AND timeline_id = ? AND lower(title) = lower(?) AND status = 'active'""",
                (wid, tid, clean_title),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            now = self._stamp()
            cur = self._conn.execute(
                """INSERT INTO custom_quests
                   (world_id, timeline_id, title, giver_ref, giver_name, objective, status, progress_note, game_days, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'active', '', ?, ?)""",
                (wid, tid, clean_title, safe_key(giver_ref) if giver_ref else "", giver_name[:100], clean_obj, round(game_days, 4), now),
            )
            self._conn.commit()
            return {
                "id": int(cur.lastrowid or 0),
                "title": clean_title,
                "giver_ref": safe_key(giver_ref) if giver_ref else "",
                "giver_name": giver_name[:100],
                "objective": clean_obj,
                "status": "active",
                "game_days": round(game_days, 4),
            }

    def update_custom_quest(
        self,
        title_or_id: str | int,
        *,
        status: str = "completed",
        progress_note: str = "",
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> bool:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            now = self._stamp()
            if isinstance(title_or_id, int) or str(title_or_id).isdigit():
                cur = self._conn.execute(
                    "UPDATE custom_quests SET status = ?, progress_note = ?, updated_at = ? WHERE id = ? AND world_id = ? AND timeline_id = ?",
                    (status[:24], progress_note[:240], now, int(title_or_id), wid, tid),
                )
            else:
                cur = self._conn.execute(
                    """UPDATE custom_quests SET status = ?, progress_note = ?, updated_at = ?
                       WHERE world_id = ? AND timeline_id = ? AND lower(title) = lower(?)""",
                    (status[:24], progress_note[:240], now, wid, tid, str(title_or_id).strip()),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def list_custom_quests(self, *, status: str | None=None,world_id: str | None=None,timeline_id: str | None=None) -> list[dict[str,Any]]:
        with self._lock:
            rows=self._state_rows_locked("custom_quests",world_id or self.active_world_id,timeline_id or self.active_timeline_id);rows.sort(key=lambda r:float(r["updated_at"]),reverse=True)
            return [r for r in rows if status is None or r.get("status")==status]

    def delete_custom_quest(self, quest_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM custom_quests WHERE id = ?", (int(quest_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def delete_chronicle(self, chronicle_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM world_chronicle WHERE id = ?", (int(chronicle_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def get_dm_state(self, state_key: str, default: Any=None, *, world_id: str | None=None,timeline_id: str | None=None) -> Any:
        with self._lock:
            rows=self._state_rows_locked("dm_state",world_id or self.active_world_id,timeline_id or self.active_timeline_id,key=state_key[:64])
            if not rows:return default
            try:return json.loads(str(rows[0]["value_json"]))
            except ValueError:return default

    def set_dm_state(
        self,
        state_key: str,
        value: Any,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> None:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            self._conn.execute(
                """INSERT OR REPLACE INTO dm_state (world_id, timeline_id, state_key, value_json, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (wid, tid, state_key[:64], json.dumps(value, ensure_ascii=False), self._stamp()),
            )
            self._conn.commit()
