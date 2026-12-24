"""One model slot shared by player turns, radiant talks, ambient barks, and idle bio pre-gen.

The worker runs one request at a time with strict priority:
``PLAYER`` > ``RADIANT`` > ``BACKGROUND``.
A player job never waits: submitting it cancels any radiant or background
generation by closing its HTTP stream, immediately freeing llama-server's slot.
"""
from __future__ import annotations

import itertools
import logging
import random
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .backends import BackendError, ModelStream, last_model_end
from .config import SceneSettings
from .hearing import distance, player_hears_npc
from .models import Actor, World

log = logging.getLogger("oblivion_bridge")

PLAYER = "player"
RADIANT = "radiant"
BACKGROUND = "background"

_PRIORITY = {PLAYER: 0, RADIANT: 1, BACKGROUND: 2}
# Background work (evolving bios) starts only after the model has been quiet this long, so the GPU gets
# room for the game between conversations instead of running bios back to back.
BACKGROUND_QUIET_S = 8.0


@dataclass(eq=False)
class Job:
    kind: str
    system: str
    user: str
    max_tokens: int
    first_token_timeout: float
    total_timeout: float
    on_text: Callable[["Job", str], bool]
    on_end: Callable[["Job", str], None]
    messages: list[dict[str, str]] | None = None
    cancelled: bool = False
    stream: ModelStream | None = None
    started_at: float | None = None
    ended_at: float | None = None
    first_text_at: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class ModelWorker:
    def __init__(self, backend: Callable[[], Any]) -> None:
        self._backend = backend
        self._cond = threading.Condition()
        self._queue: deque[Job] = deque()
        self._current: Job | None = None
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="model-worker", daemon=True)
        self._thread.start()

    @property
    def busy(self) -> bool:
        with self._cond:
            return self._current is not None or bool(self._queue)

    @property
    def current_kind(self) -> str:
        with self._cond:
            return self._current.kind if self._current is not None else ""

    def submit(self, job: Job) -> bool:
        to_cancel: list[Job] = []
        prio = _PRIORITY.get(job.kind, 2)
        with self._cond:
            if job.kind == PLAYER:
                to_cancel = [queued for queued in self._queue if queued.kind != PLAYER]
                if self._current is not None and self._current.kind != PLAYER:
                    to_cancel.append(self._current)
                position = sum(1 for queued in self._queue if queued.kind == PLAYER)
                self._queue.insert(position, job)
            elif job.kind == RADIANT:
                to_cancel = [queued for queued in self._queue if queued.kind == BACKGROUND]
                if self._current is not None and self._current.kind == BACKGROUND:
                    to_cancel.append(self._current)
                position = sum(1 for queued in self._queue if _PRIORITY.get(queued.kind, 2) <= prio)
                self._queue.insert(position, job)
            else:
                if self._current is not None or self._queue:
                    job.cancelled = True
                    return False
                self._queue.append(job)
            self._cond.notify_all()
        for other in to_cancel:
            self.cancel(other)
        return True

    def cancel_lower(self, max_kind: str = RADIANT) -> None:
        """Cancel all active/queued jobs at or below ``max_kind`` (e.g., on ``speech_start``)."""
        threshold = _PRIORITY.get(max_kind, 1)
        targets: list[Job] = []
        with self._cond:
            targets = [j for j in self._queue if _PRIORITY.get(j.kind, 2) >= threshold]
            if self._current is not None and _PRIORITY.get(self._current.kind, 2) >= threshold:
                targets.append(self._current)
        for job in targets:
            self.cancel(job)

    def cancel(self, job: Job) -> None:
        with self._cond:
            if not job.cancelled:
                log.info("Model job cancelled: %s", getattr(job, "kind", "?"))
            job.cancelled = True
            if job in self._queue:
                self._queue.remove(job)
            stream = job.stream
        if stream is not None:
            stream.close()

    def wait_idle(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._current is not None or self._queue:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            jobs = list(self._queue) + ([self._current] if self._current else [])
            self._queue.clear()
            self._cond.notify_all()
        for job in jobs:
            self.cancel(job)

    def _attach(self, job: Job, stream: ModelStream) -> None:
        with self._cond:
            job.stream = stream
            cancelled = job.cancelled
        if cancelled:
            stream.close()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    return
                if self._queue[0].kind == BACKGROUND:
                    quiet = time.monotonic() - last_model_end()
                    if quiet < BACKGROUND_QUIET_S:
                        self._cond.wait(BACKGROUND_QUIET_S - quiet)  # a player or radiant job may arrive first
                        continue
                job = self._current = self._queue.popleft()
            try:
                self._execute(job)
            finally:
                with self._cond:
                    self._current = None
                    self._cond.notify_all()

    def _execute(self, job: Job) -> None:
        error = ""
        job.started_at = time.monotonic()
        pieces = None
        try:
            # Background work may explicitly use a lower-priority backend
            # (the evolving-bio writer is pinned to the configured local
            # LM Studio model).  Player and radiant jobs keep the normal path.
            prepare = job.extra.get("prepare")
            if prepare is not None:
                prepare(job, lambda stream: self._attach(job, stream))
                if job.cancelled:
                    return
            backend_factory = job.extra.get("backend_factory")
            backend = backend_factory() if callable(backend_factory) else self._backend()
            kwargs: dict[str, Any] = {
                "max_tokens": job.max_tokens,
                "first_token_timeout": job.first_token_timeout,
                "total_timeout": job.total_timeout,
                "opened": lambda stream: self._attach(job, stream),
            }
            if job.messages:
                kwargs["messages"] = job.messages
            if job.extra.get("response_schema") is not None:
                kwargs["response_schema"] = job.extra["response_schema"]
            pieces = backend.stream(job.system, job.user, **kwargs)
            for piece in pieces:
                if job.first_text_at is None:
                    job.first_text_at = time.monotonic()
                if job.cancelled or not job.on_text(job, piece):
                    break
        except BackendError as failure:
            error = "" if job.cancelled else str(failure)
            if error:
                log.error("Model job failed (%s): %s", job.kind, error)
        except Exception:  # a bug must not kill the only model slot
            log.exception("The model worker failed while reading a reply.")
            error = "" if job.cancelled else "The bridge failed while reading the model's reply; details are in bridge.log."
        finally:
            if pieces is not None:
                pieces.close()
            job.ended_at = time.monotonic()
        try:
            job.on_end(job, error)
        except Exception:
            log.exception("The bridge failed while finishing a reply.")


class RadiantScheduler:
    """Schedules nearby audible NPC-to-NPC talks and ambient barks with cooldowns."""

    def __init__(self, settings: SceneSettings, rng: random.Random) -> None:
        self.settings = settings
        self.rng = rng
        self.next_at = 0.0
        self.next_bark_at = 0.0
        self.last_rejections: list[str] = []
        self._npc_until: dict[str, float] = {}
        self._pair_until: dict[frozenset[str], float] = {}
        self._bark_until: dict[str, float] = {}

    def reset(self, now: float) -> None:
        self._npc_until.clear()
        self._pair_until.clear()
        self._bark_until.clear()
        self.last_rejections.clear()
        self.reschedule(now)
        self.reschedule_bark(now)

    def reschedule(self, now: float) -> None:
        self.next_at = now + self.rng.uniform(self.settings.radiant_min_seconds, self.settings.radiant_max_seconds)

    def reschedule_bark(self, now: float) -> None:
        self.next_bark_at = now + self.rng.uniform(self.settings.bark_min_seconds, self.settings.bark_max_seconds)

    def back_off(self, now: float) -> None:
        """A failed talk waits twice the longest interval before the next try."""
        self.next_at = now + 2 * self.settings.radiant_max_seconds

    def due(self, now: float) -> bool:
        return now >= self.next_at

    def bark_due(self, now: float) -> bool:
        return self.settings.ambient_barks and now >= self.next_bark_at

    def _recruitment_reasons(
        self,
        actor: Actor,
        world: World,
        busy: set[str],
        now: float,
        *,
        ignore_cooldown: bool = False,
        allow_travelling: bool = False,
        allow_combat: bool = False,
    ) -> list[str]:
        """Return the concrete reasons an actor cannot join a radiant scene."""
        reasons: list[str] = []
        if not world.present(actor):
            reasons.append("not-present")
        if actor.creature:
            reasons.append("creature")
        if actor.in_combat and not allow_combat:
            reasons.append("combat")
        if actor.sleeping:
            reasons.append("sleeping")
        if world.cell.interior and actor.room_los is False and not actor.in_combat:
            reasons.append("separate-room")
        if not allow_travelling and actor.package in {"ambush", "fleenotcombat", "accompany"}:
            reasons.append(f"package:{actor.package}")
        if actor.ref in busy:
            reasons.append("scene-busy")
        if not ignore_cooldown:
            remaining = self._npc_until.get(actor.ref, 0.0) - now
            if remaining > 0.0:
                reasons.append(f"cooldown:{remaining:.0f}s")
        return reasons

    def _eligibility_reasons(
        self,
        actor: Actor,
        world: World,
        busy: set[str],
        now: float,
        *,
        ignore_cooldown: bool = False,
        allow_travelling: bool = False,
        allow_combat: bool = False,
    ) -> list[str]:
        reasons = self._recruitment_reasons(
            actor, world, busy, now, ignore_cooldown=ignore_cooldown,
            allow_travelling=allow_travelling, allow_combat=allow_combat,
        )
        if not reasons:
            hearing = player_hears_npc(world, actor, self.settings)
            # A blocked or stale LOS sample downgrades nearby speech to the voices band. Do not make that
            # detection result a hard veto for NPC scenes or barks; subtitles and proximity still provide context.
            if hearing is None:
                reasons.append(f"earshot:{hearing or 'none'}")
        return reasons

    def _recruitable(
        self, actor: Actor, world: World, busy: set[str], now: float, *,
        ignore_cooldown: bool = False, allow_travelling: bool = False, allow_combat: bool = False,
    ) -> bool:
        """Available to join a scene and walk over; earshot is not required."""
        return not self._recruitment_reasons(
            actor, world, busy, now, ignore_cooldown=ignore_cooldown,
            allow_travelling=allow_travelling, allow_combat=allow_combat,
        )

    def _free(
        self, actor: Actor, world: World, busy: set[str], now: float, *,
        ignore_cooldown: bool = False, allow_travelling: bool = False, allow_combat: bool = False,
    ) -> bool:
        return not self._eligibility_reasons(
            actor, world, busy, now, ignore_cooldown=ignore_cooldown,
            allow_travelling=allow_travelling, allow_combat=allow_combat,
        )

    def _fits(
        self,
        a: Actor,
        b: Actor,
        now: float,
        *,
        ignore_cooldown: bool = False,
        max_distance: float | None = None,
    ) -> bool:
        # Oblivion's HighProcess detection list is player/AI-state dependent and
        # commonly contains no NPC-to-NPC entries while two idle actors are
        # standing next to each other.  Both actors have already passed _free(),
        # which requires them to be present, available, and within hearing range, so
        # using that sparse list as a hard gate made radiant conversations
        # impossible in ordinary market crowds.  Proximity plus those _free()
        # checks are the reliable eligibility gates.
        return (
            distance(a.pos, b.pos) <= (max_distance or self.settings.radiant_units)
            and abs(a.pos[2] - b.pos[2]) <= 180.0
            and (ignore_cooldown or now >= self._pair_until.get(frozenset((a.ref, b.ref)), 0.0))
        )

    def pick(
        self, world: World, busy: set[str], now: float, *, force: bool = False, size: int | None = None
    ) -> list[Actor]:
        """Pick 2 to ``radiant_max_actors`` available NPCs, with a wider rendezvous fallback.

        With *size* (the DM's cast size) the group is filled with the nearest free NPCs within the rendezvous range
        of the first speaker; they walk over before the talk starts (scene.py gathering phase)."""
        self.last_rejections = []
        # Leave travel and quest packages to the game.
        free = [
            actor for actor in world.actors
            if self._free(
                actor, world, busy, now, ignore_cooldown=force,
                allow_travelling=False, allow_combat=True,
            )
        ]
        if len(free) < 2:
            free_refs = {actor.ref for actor in free}
            for actor in world.actors:
                if actor.ref in free_refs:
                    continue
                reasons = self._eligibility_reasons(
                    actor, world, busy, now, ignore_cooldown=force,
                    allow_travelling=False, allow_combat=True,
                )
                if not reasons:
                    reasons = ["not-pairable"]
                self.last_rejections.append(
                    f"{actor.name}[{actor.ref}] distance={distance(actor.pos, world.player.pos):.0f} "
                    f"reason={','.join(reasons)}"
                )
            if self.last_rejections:
                log.info("Radiant blocked actors: %s", "; ".join(self.last_rejections))
        pair_limit = self.settings.radiant_separation_units if force else self.settings.radiant_units
        pairs = [
            (a, b)
            for a, b in itertools.combinations(free, 2)
            if self._fits(a, b, now, ignore_cooldown=force, max_distance=pair_limit)
        ]
        rendezvous = False
        if not pairs and not force and self.settings.radiant_separation_units > self.settings.radiant_units:
            pair_limit = self.settings.radiant_separation_units
            pairs = [
                (a, b)
                for a, b in itertools.combinations(free, 2)
                if self._fits(a, b, now, ignore_cooldown=force, max_distance=pair_limit)
            ]
            rendezvous = bool(pairs)
        if not pairs and not force and free:
            # Only NPCs within the player's earshot count as free, which in a live market left one candidate and
            # no pair (bridge.log 2026-11-30 23:49: 15 actors, 1 free). The first speaker stays within earshot so
            # the player overhears; the others can be recruited from farther away and walk over (scene gathering).
            recruits = [
                r for r in world.actors
                if self._recruitable(r, world, busy, now, allow_travelling=False, allow_combat=True)
            ]
            pair_limit = self.settings.radiant_recruit_units
            pairs = [
                (a, r)
                for a in free
                for r in recruits
                if r.ref != a.ref
                and (not r.in_combat or distance(a.pos, r.pos) <= self.settings.radiant_units)
                and self._fits(a, r, now, max_distance=pair_limit)
            ]
            rendezvous = bool(pairs)
        log.info(
            "Radiant scheduler: actors=%d free=%d eligible_pairs=%d within=%0.0f busy=%d force=%s rendezvous=%s",
            len(world.actors),
            len(free),
            len(pairs),
            pair_limit,
            len(busy),
            force,
            rendezvous,
        )
        if not pairs:
            if free:
                details = []
                for a, b in itertools.combinations(free, 2):
                    a_to_b = a.sees.get(b.ref)
                    b_to_a = b.sees.get(a.ref)
                    details.append(
                        f"{a.name}/{b.name} distance={distance(a.pos, b.pos):.0f} "
                        f"detection={a_to_b.state if a_to_b else 0}/{int(a_to_b.los) if a_to_b else 0},"
                        f"{b_to_a.state if b_to_a else 0}/{int(b_to_a.los) if b_to_a else 0}"
                    )
                log.info(
                    "Radiant idle candidates: %s; pair checks: %s",
                    ", ".join(f"{actor.name}[{actor.ref}]" for actor in free),
                    "; ".join(details) if details else "no candidate pairs",
                )
            return []
        a, b = self.rng.choice(pairs)
        group = [a, b]
        max_n = max(2, min(5, int(self.settings.radiant_max_actors)))
        if size is not None:
            want = max(2, min(max_n, int(size)))
            reach = max(pair_limit, self.settings.radiant_recruit_units)
            pool = [
                c for c in world.actors
                if self._recruitable(
                    c, world, busy, now, ignore_cooldown=force,
                    allow_travelling=False, allow_combat=True,
                )
                and (not c.in_combat or distance(c.pos, a.pos) <= self.settings.radiant_units)
            ]
            nearest = sorted(
                (c for c in pool if c.ref not in {a.ref, b.ref} and distance(c.pos, a.pos) <= reach
                 and abs(c.pos[2] - a.pos[2]) <= 180.0
                 and (force or now >= self._pair_until.get(frozenset((a.ref, c.ref)), 0.0))),
                key=lambda c: distance(c.pos, a.pos),
            )
            return group + nearest[: want - 2]
        candidates = [c for c in free if c.ref not in {a.ref, b.ref}]
        self.rng.shuffle(candidates)
        for cand in candidates:
            if len(group) >= max_n:
                break
            if all(
                self._fits(member, cand, now, ignore_cooldown=force, max_distance=pair_limit)
                for member in group
            ):
                if len(group) == 2 or self.rng.random() < 0.45:
                    group.append(cand)
        return group

    def rejection_summary(self, limit: int = 3) -> str:
        """Short diagnostic suitable for the in-game console notice."""
        if not self.last_rejections:
            return ""
        shown = self.last_rejections[:max(1, limit)]
        suffix = "; ..." if len(self.last_rejections) > len(shown) else ""
        return "; ".join(shown) + suffix

    def pick_bark(self, world: World, busy: set[str], now: float) -> Actor | None:
        """Pick one nearby idle NPC for a brief passing remark."""
        candidates = [
            actor
            for actor in world.actors
            if self._free(actor, world, busy, now, allow_travelling=False, allow_combat=True)
            and now >= self._bark_until.get(actor.ref, 0.0)
        ]
        log.info(
            "Ambient bark scheduler: actors=%d eligible=%d",
            len(world.actors),
            len(candidates),
        )
        if not candidates:
            return None
        candidates.sort(key=lambda a: distance(a.pos, world.player.pos))
        return self.rng.choice(candidates[: min(3, len(candidates))])

    def record(self, group: list[Actor], now: float) -> None:
        for actor in group:
            self._npc_until[actor.ref] = now + self.settings.npc_cooldown_seconds
        for a, b in itertools.combinations(group, 2):
            self._pair_until[frozenset((a.ref, b.ref))] = now + self.settings.pair_cooldown_seconds

    def record_bark(self, actor: Actor, now: float) -> None:
        self._bark_until[actor.ref] = now + max(180.0, self.settings.npc_cooldown_seconds)
