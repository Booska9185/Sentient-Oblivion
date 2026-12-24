"""NPC watch: what every nearby NPC is doing, for troubleshooting.

Writes npc_watch.log next to bridge.log. Each world update (about twice a second) it writes a line for every
NPC whose state changed: AI package, position, distance to the player, speed, talking/sitting/combat, and the
NPC's role in the current Sentient scene. A full table of everyone is written every 10 seconds.
"""
from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

_HEADER_EVERY = 10.0
_MOVE_UNITS = 40.0


class NpcWatch:
    def __init__(self, log_path: Path) -> None:
        self.path = Path(log_path).with_name("npc_watch.log")
        self._last: dict[str, tuple] = {}
        self._last_pos: dict[str, tuple[float, tuple[float, float, float]]] = {}
        self._last_table = 0.0
        self.path.write_text(f"=== NPC watch started {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n", encoding="utf-8")

    def _write(self, lines: list[str]) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def observe(self, world: Any, scene: Any, now: float) -> None:
        stamp = time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}"
        roles: dict[str, str] = {}
        if scene is not None:
            for ref in scene.participants:
                roles[ref] = f"scene {scene.scene_id} {scene.kind}/{getattr(scene, 'phase', '')}"
            anchor = getattr(scene, "anchor", "")
            if anchor:
                roles[anchor] = roles.get(anchor, f"scene {scene.scene_id}") + " ANCHOR"
        rows: list[str] = []
        changed: list[str] = []
        for a in world.actors:
            gap = math.dist(a.pos, world.player.pos)
            prev = self._last_pos.get(a.ref)
            speed = 0.0
            if prev is not None and now > prev[0]:
                speed = math.dist(a.pos, prev[1]) / (now - prev[0])
            self._last_pos[a.ref] = (now, a.pos)
            flags = [f for f, on in (("talking", a.talking), ("sitting", a.sitting), ("sleeping", a.sleeping),
                                     ("combat", a.in_combat), ("dead", a.dead), ("creature", a.creature)) if on]
            role = roles.get(a.ref, "-")
            row = (f"{a.name:<22} [{a.ref}] pkg={a.package or '?':<12} dist={gap:6.0f} speed={speed:5.0f}/s "
                   f"pos=({a.pos[0]:.0f},{a.pos[1]:.0f},{a.pos[2]:.0f}) {','.join(flags) or 'idle'} | {role}")
            rows.append(row)
            key = (a.package, a.talking, a.sitting, a.in_combat, a.dead, role)
            old = self._last.get(a.ref)
            moved = old is not None and old[1] is not None and math.dist(a.pos, old[1]) >= _MOVE_UNITS
            if old is None or old[0] != key or moved:
                changed.append(row)
                self._last[a.ref] = (key, a.pos)
        lines: list[str] = []
        if now - self._last_table >= _HEADER_EVERY:
            self._last_table = now
            lines.append(f"--- {stamp} everyone nearby ({world.cell.name or 'Cyrodiil'}), player at "
                         f"({world.player.pos[0]:.0f},{world.player.pos[1]:.0f},{world.player.pos[2]:.0f}) ---")
            lines += ["    " + r for r in rows]
        lines += [f"{stamp} {r}" for r in changed]
        if lines:
            self._write(lines)
