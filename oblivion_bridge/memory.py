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
        self._last_t = 0.0
        self.active_world_id = "default"
        self.active_timeline_id = "main"
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate_timelines_locked()
            self._discover_worlds_locked()
            self._ensure_timeline_locked(self.active_world_id, self.active_timeline_id, "Main Timeline")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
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

    def _lineage_locked(self, timeline_id: str, world_id: str | None = None) -> list[tuple[str, float | None]]:
        """Return [(timeline_id, max_game_days_or_None), ...] from root ancestor to timeline_id."""
        wid = world_id or self.active_world_id
        chain: list[tuple[str, float | None]] = []
        visited: set[str] = set()
        current = timeline_id
        child_branch_day: float | None = None
        while current and current not in visited:
            visited.add(current)
            row = self._conn.execute(
                "SELECT timeline_id, parent_id, branch_game_days FROM timelines WHERE world_id = ? AND timeline_id = ?",
                (wid, current),
            ).fetchone()
            chain.append((current, child_branch_day))
            if row is None or not row["parent_id"]:
                break
            child_branch_day = float(row["branch_game_days"])
            current = str(row["parent_id"])
        chain.reverse()
        return chain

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

    def record_checkpoint(
        self,
        checkpoint_id: str,
        *,
        game_days: float,
        world_id: str | None = None,
        save_slot: str = "",
        label: str = "",
    ) -> dict[str, Any]:
        """Bind a co-save checkpoint ID to the active timeline (called on save)."""
        with self._lock:
            wid = world_id or self.active_world_id
            tid = self.active_timeline_id
            self._ensure_timeline_locked(wid, tid)
            cid = checkpoint_id.strip() or f"cp_{uuid.uuid4().hex[:12]}"
            now = self._stamp()
            self._conn.execute(
                """INSERT OR REPLACE INTO checkpoints
                   (checkpoint_id, world_id, timeline_id, save_slot, label, game_days, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (cid, wid, tid, save_slot[:64], label[:120], round(game_days, 4), now),
            )
            self._conn.commit()
            return {"checkpoint_id": cid, "world_id": wid, "timeline_id": tid, "game_days": round(game_days, 4)}

    def sync_checkpoint_load(
        self,
        checkpoint_id: str,
        *,
        game_days: float,
        world_id: str | None = None,
        label: str = "",
    ) -> dict[str, Any]:
        """Switch to or branch from a loaded co-save checkpoint."""
        with self._lock:
            wid = world_id or self.active_world_id
            row = self._conn.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id.strip(),),
            ).fetchone()
            if row is None:
                self.cut(game_days, world_id=wid)
                return {
                    "branched": False,
                    "world_id": wid,
                    "timeline_id": self.active_timeline_id,
                    "game_days": round(game_days, 4),
                }
            parent_tid = str(row["timeline_id"])
            cp_days = float(row["game_days"])
            # Check if parent timeline already progressed past this checkpoint.
            later = self._conn.execute(
                """SELECT 1 FROM npc_events
                   WHERE world_id = ? AND timeline_id = ? AND game_days > ? LIMIT 1""",
                (str(row["world_id"]), parent_tid, cp_days + 1e-4),
            ).fetchone()
            if later is None:
                self.set_context(str(row["world_id"]), parent_tid)
                return {
                    "branched": False,
                    "world_id": self.active_world_id,
                    "timeline_id": self.active_timeline_id,
                    "game_days": cp_days,
                }
            new_tid = f"tl_{uuid.uuid4().hex[:8]}"
            branch_label = label.strip() or f"Branch Day {cp_days:.1f}"
            self._ensure_timeline_locked(
                str(row["world_id"]),
                new_tid,
                label=branch_label,
                parent_id=parent_tid,
                branch_game_days=cp_days,
            )
            self.set_context(str(row["world_id"]), new_tid)
            return {
                "branched": True,
                "parent_timeline_id": parent_tid,
                "world_id": self.active_world_id,
                "timeline_id": new_tid,
                "game_days": cp_days,
            }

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
            row = self._conn.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id.strip(),),
            ).fetchone()
            if row is None:
                return None
            wid = str(row["world_id"])
            parent_tid = str(row["timeline_id"])
            cp_days = float(row["game_days"])
            new_tid = f"tl_{uuid.uuid4().hex[:8]}"
            branch_label = label.strip()[:80] or f"Branch from {checkpoint_id} (Day {cp_days:.1f})"
            self._ensure_timeline_locked(
                wid,
                new_tid,
                label=branch_label,
                parent_id=parent_tid,
                branch_game_days=cp_days,
            )
            self.set_context(wid, new_tid)
            return {"world_id": wid, "timeline_id": new_tid, "parent_id": parent_tid, "label": branch_label}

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
            self._conn.execute(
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
            self._conn.commit()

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

    def recent(
        self,
        form_id: str,
        limit: int,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """The last ``limit`` visible rows for one NPC, oldest first."""
        if limit <= 0:
            return []
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = self._lineage_locked(tid)
            tids = [t for t, _ in lineage]
            cuts = self._cuts_locked(wid, tids)
            visible: list[dict[str, Any]] = []
            for anc_tid, max_day in lineage:
                rows = self._conn.execute(
                    """SELECT t, game_days, scene, kind, speaker, speaker_ref, text
                       FROM npc_events
                       WHERE world_id = ? AND timeline_id = ? AND npc_key = ?
                       ORDER BY t ASC, id ASC""",
                    (wid, anc_tid, key),
                ).fetchall()
                for r in rows:
                    rt = float(r["t"])
                    rd = float(r["game_days"])
                    if max_day is not None and rd > max_day:
                        continue
                    if self._is_cut(rt, rd, cuts):
                        continue
                    visible.append(
                        {
                            "t": rt,
                            "game_days": rd,
                            "scene": int(r["scene"]),
                            "kind": str(r["kind"]),
                            "speaker": str(r["speaker"]),
                            "speaker_ref": str(r["speaker_ref"]),
                            "text": r["text"],
                        }
                    )
            return visible[-limit:]

    def list_remembered_npcs(self, *, world_id: str | None = None, timeline_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = [t for t, _ in self._lineage_locked(tid)]
            marks = ",".join("?" for _ in lineage)
            rows = self._conn.execute(
                f"""SELECT npc_key, COUNT(*) AS turns, MAX(game_days) AS last_day, MAX(t) AS last_t
                    FROM npc_events WHERE world_id = ? AND timeline_id IN ({marks})
                    GROUP BY npc_key ORDER BY last_t DESC""",
                (wid, *lineage),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                key = str(r["npc_key"])
                bio = self.get_bio(key)
                perm_count = len(self.get_permanent_memories(key, world_id=wid, timeline_id=tid))
                out.append(
                    {
                        "npc_key": key,
                        "turns": int(r["turns"]),
                        "last_day": float(r["last_day"] or 0.0),
                        "permanent_count": perm_count,
                        "has_bio": bool(bio),
                        "display_name": bio.get("display_name", "") if bio else "",
                    }
                )
            return out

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

    def get_permanent_memories(
        self,
        form_id: str,
        *,
        limit: int = 12,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = self._lineage_locked(tid)
            cuts = self._cuts_locked(wid, [t for t, _ in lineage])
            items: list[dict[str, Any]] = []
            for anc_tid, max_day in lineage:
                rows = self._conn.execute(
                    """SELECT id, summary, importance, game_days, t
                       FROM permanent_memories
                       WHERE world_id = ? AND timeline_id = ? AND npc_key = ?
                       ORDER BY importance DESC, t DESC""",
                    (wid, anc_tid, key),
                ).fetchall()
                for r in rows:
                    rt, rd = float(r["t"]), float(r["game_days"])
                    if max_day is not None and rd > max_day:
                        continue
                    if self._is_cut(rt, rd, cuts):
                        continue
                    items.append(dict(r))
            items.sort(key=lambda item: (-int(item["importance"]), -float(item["t"])))
            return items[:limit]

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

    def get_evolving_bio_state(
        self,
        form_id: str,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the newest profile on the active timeline, including ancestors.

        A child timeline inherits its parent's last profile until it writes a new
        one.  This keeps save/load branches coherent without copying rows into
        every new timeline.
        """
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            for anc_tid, _ in reversed(self._lineage_locked(tid, wid)):
                row = self._conn.execute(
                    "SELECT * FROM npc_bio_states WHERE world_id = ? AND timeline_id = ? AND npc_key = ?",
                    (wid, anc_tid, key),
                ).fetchone()
                if row is None:
                    continue
                result = dict(row)
                try:
                    profile = json.loads(str(result.get("profile_json") or "{}"))
                except (TypeError, ValueError):
                    profile = {}
                result["profile"] = profile if isinstance(profile, dict) else {}
                return result
            return None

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

    def list_evolving_bio_states(
        self,
        limit: int = 500,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List effective profiles for the active timeline, deduplicated by NPC."""
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = [t for t, _ in reversed(self._lineage_locked(tid, wid))]
            result: list[dict[str, Any]] = []
            seen: set[str] = set()
            for anc_tid in lineage:
                rows = self._conn.execute(
                    "SELECT * FROM npc_bio_states WHERE world_id = ? AND timeline_id = ? ORDER BY updated_at DESC",
                    (wid, anc_tid),
                ).fetchall()
                for row in rows:
                    key = str(row["npc_key"])
                    if key in seen:
                        continue
                    seen.add(key)
                    item = dict(row)
                    try:
                        profile = json.loads(str(item.get("profile_json") or "{}"))
                    except (TypeError, ValueError):
                        profile = {}
                    item["profile"] = profile if isinstance(profile, dict) else {}
                    result.append(item)
                    if len(result) >= max(1, int(limit)):
                        return result
            return result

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

    def get_generated_name_record(
        self,
        ref_id: str,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> dict[str, Any] | None:
        key = safe_key(ref_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            for anc_tid, _ in reversed(self._lineage_locked(tid, wid)):
                row = self._conn.execute(
                    "SELECT * FROM generated_names WHERE world_id = ? AND timeline_id = ? AND ref_id = ?",
                    (wid, anc_tid, key),
                ).fetchone()
                if row is not None:
                    return dict(row)
            any_row = self._conn.execute(
                "SELECT * FROM generated_names WHERE ref_id = ? ORDER BY created_at DESC LIMIT 1",
                (key,),
            ).fetchone()
            return dict(any_row) if any_row is not None else None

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

    def list_met_npcs(
        self,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """All reference or canon NPCs encountered, named, or remembered in this playthrough."""
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = [t for t, _ in self._lineage_locked(tid, wid)]
            marks = ",".join("?" for _ in lineage)
            ev_rows = self._conn.execute(
                f"""SELECT npc_key, COUNT(*) AS turns, MAX(game_days) AS last_day, MAX(t) AS last_t
                    FROM npc_events WHERE world_id = ? AND timeline_id IN ({marks})
                    GROUP BY npc_key""",
                (wid, *lineage),
            ).fetchall()
            ev_map = {str(r["npc_key"]): dict(r) for r in ev_rows}

            gen_rows = self._conn.execute(
                f"SELECT * FROM generated_names WHERE world_id = ? AND timeline_id IN ({marks}) ORDER BY created_at DESC",
                (wid, *lineage),
            ).fetchall()
            gen_map: dict[str, dict[str, Any]] = {}
            for r in gen_rows:
                gen_map.setdefault(str(r["ref_id"]), dict(r))

            perm_rows = self._conn.execute(
                f"SELECT npc_key, COUNT(*) AS cnt FROM permanent_memories WHERE world_id = ? AND timeline_id IN ({marks}) GROUP BY npc_key",
                (wid, *lineage),
            ).fetchall()
            perm_map = {str(r["npc_key"]): int(r["cnt"]) for r in perm_rows}

            rel_rows = self._conn.execute(
                f"SELECT npc_key, disposition_delta, trust_level FROM relationships WHERE world_id = ? AND timeline_id IN ({marks})",
                (wid, *lineage),
            ).fetchall()
            rel_map = {str(r["npc_key"]): dict(r) for r in rel_rows}

            keys = sorted(set(ev_map) | set(gen_map) | set(perm_map) | set(rel_map))
            out: list[dict[str, Any]] = []
            for key in keys:
                ev = ev_map.get(key, {})
                gen = gen_map.get(key, {})
                rel = rel_map.get(key, {})
                bio = self.get_bio(key)
                out.append(
                    {
                        "npc_key": key,
                        "base_id": str(gen.get("base_id") or (bio.get("base_id") if bio else "") or ""),
                        "assigned_name": str(gen.get("assigned_name") or (bio.get("display_name") if bio else "") or ""),
                        "race": str(gen.get("race") or ""),
                        "sex": str(gen.get("sex") or ""),
                        "turns": int(ev.get("turns") or 0),
                        "last_day": float(ev.get("last_day") or 0.0),
                        "last_t": float(ev.get("last_t") or gen.get("created_at") or 0.0),
                        "permanent_count": perm_map.get(key, 0),
                        "disposition_delta": int(rel.get("disposition_delta") or 0),
                        "trust_level": str(rel.get("trust_level") or "neutral"),
                        "has_bio": bool(bio),
                    }
                )
            out.sort(key=lambda item: (item["turns"] > 0, item["last_t"]), reverse=True)
            return out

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

    def list_generated_names(self, *, world_id: str | None = None, timeline_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            tids = [t for t, _ in self._lineage_locked(tid)]
            marks = ",".join("?" for _ in tids)
            rows = self._conn.execute(
                f"SELECT * FROM generated_names WHERE world_id = ? AND timeline_id IN ({marks}) ORDER BY created_at DESC",
                (wid, *tids),
            ).fetchall()
            return [dict(r) for r in rows]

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

    def get_relationship(self, form_id: str, *, world_id: str | None = None, timeline_id: str | None = None) -> dict[str, Any]:
        key = safe_key(form_id)
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            for anc_tid, _ in reversed(self._lineage_locked(tid)):
                row = self._conn.execute(
                    "SELECT * FROM relationships WHERE world_id = ? AND timeline_id = ? AND npc_key = ?",
                    (wid, anc_tid, key),
                ).fetchone()
                if row is not None:
                    return dict(row)
            return {"npc_key": key, "disposition_delta": 0, "trust_level": "neutral", "notes": ""}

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

    def recent_chronicle(
        self,
        limit: int = 10,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = self._lineage_locked(tid)
            cuts = self._cuts_locked(wid, [t for t, _ in lineage])
            items: list[dict[str, Any]] = []
            for anc_tid, max_day in lineage:
                rows = self._conn.execute(
                    "SELECT * FROM world_chronicle WHERE world_id = ? AND timeline_id = ? ORDER BY t DESC LIMIT ?",
                    (wid, anc_tid, limit * 2),
                ).fetchall()
                for r in rows:
                    rt, rd = float(r["t"]), float(r["game_days"])
                    if max_day is not None and rd > max_day:
                        continue
                    if self._is_cut(rt, rd, cuts):
                        continue
                    entry = dict(r)
                    try:
                        entry["actors"] = json.loads(entry.pop("actors_json", "[]"))
                    except ValueError:
                        entry["actors"] = []
                    items.append(entry)
            items.sort(key=lambda item: float(item["t"]), reverse=True)
            return items[:limit]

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

    def get_legend(self, *, limit: int = 8, world_id: str | None = None, timeline_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = self._lineage_locked(tid)
            seen: dict[str, dict[str, Any]] = {}
            for anc_tid, max_day in lineage:
                rows = self._conn.execute(
                    "SELECT * FROM player_legend WHERE world_id = ? AND timeline_id = ? ORDER BY updated_at DESC",
                    (wid, anc_tid),
                ).fetchall()
                for r in rows:
                    if max_day is not None and float(r["game_days"]) > max_day:
                        continue
                    seen[str(r["legend_key"])] = dict(r)
            out = sorted(seen.values(), key=lambda item: float(item["updated_at"]), reverse=True)
            return out[:limit]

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
                    "UPDATE custom_quests SET status = ?, progress_note = ?, updated_at = ? WHERE id = ?",
                    (status[:24], progress_note[:240], now, int(title_or_id)),
                )
            else:
                cur = self._conn.execute(
                    """UPDATE custom_quests SET status = ?, progress_note = ?, updated_at = ?
                       WHERE world_id = ? AND timeline_id = ? AND lower(title) = lower(?)""",
                    (status[:24], progress_note[:240], now, wid, tid, str(title_or_id).strip()),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def list_custom_quests(
        self,
        *,
        status: str | None = None,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            lineage = self._lineage_locked(tid)
            cuts = self._cuts_locked(wid, [t for t, _ in lineage])
            by_title: dict[str, dict[str, Any]] = {}
            for anc_tid, max_day in lineage:
                rows = self._conn.execute(
                    "SELECT * FROM custom_quests WHERE world_id = ? AND timeline_id = ? ORDER BY updated_at ASC",
                    (wid, anc_tid),
                ).fetchall()
                for r in rows:
                    rd = float(r["game_days"])
                    rt = float(r["updated_at"])
                    if max_day is not None and rd > max_day:
                        continue
                    if self._is_cut(rt, rd, cuts):
                        continue
                    by_title[str(r["title"]).lower()] = dict(r)
            quests = sorted(by_title.values(), key=lambda q: float(q["updated_at"]), reverse=True)
            if status:
                quests = [q for q in quests if q.get("status") == status]
            return quests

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

    def get_dm_state(
        self,
        state_key: str,
        default: Any = None,
        *,
        world_id: str | None = None,
        timeline_id: str | None = None,
    ) -> Any:
        with self._lock:
            wid = world_id or self.active_world_id
            tid = timeline_id or self.active_timeline_id
            for anc_tid, _ in reversed(self._lineage_locked(tid, wid)):
                row = self._conn.execute(
                    "SELECT value_json FROM dm_state WHERE world_id = ? AND timeline_id = ? AND state_key = ?",
                    (wid, anc_tid, state_key[:64]),
                ).fetchone()
                if row is not None:
                    try:
                        return json.loads(str(row["value_json"]))
                    except ValueError:
                        return default
            return default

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
