"""KV-cache-preserving multi-turn conversation sessions.

Keeps each active scene's system prompt byte-identical across turns and appends
only compact per-turn state deltas + new spoken exchanges, allowing llama-server
to reuse its prompt KV cache instead of re-prefilling static context every turn.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TurnSnapshot:
    cell_name: str = ""
    disposition: int = 50
    awareness: str = ""
    weather: str = ""
    weapon_out: bool = False
    in_combat: bool = False
    bounty: int = 0
    speaker_scope: tuple[tuple[str, str], ...] = ()
    lore_generation: int | None = None


@dataclass
class SessionState:
    session_key: str
    system_prompt: str
    messages: list[dict[str, str]] = field(default_factory=list)
    last_snapshot: TurnSnapshot | None = None
    recent_replies: list[str] = field(default_factory=list)
    turn_count: int = 0


class ConversationSessions:
    """Manages active multi-turn message lists keyed by scene/speaker."""

    def __init__(self, max_turns: int = 10) -> None:
        self.max_turns = max(2, int(max_turns))
        self._sessions: dict[str, SessionState] = {}

    def clear(self) -> None:
        self._sessions.clear()

    def drop(self, session_key: str) -> None:
        self._sessions.pop(session_key, None)

    def get(self, session_key: str) -> SessionState | None:
        return self._sessions.get(session_key)

    def open_or_continue(
        self,
        session_key: str,
        system_prompt: str,
        snapshot: TurnSnapshot,
    ) -> tuple[SessionState, bool, str]:
        """Return ``(session, is_first_turn, delta_block)`` without mutating an existing system prefix."""
        session = self._sessions.get(session_key)
        if session is None:
            session = SessionState(session_key=session_key, system_prompt=system_prompt, last_snapshot=snapshot)
            self._sessions[session_key] = session
            return session, True, ""

        deltas: list[str] = []
        prev = session.last_snapshot
        # Awareness downgrade or cast change invalidates retained evidence,
        # not just the latest turn. Do not send the earlier visible identity
        # or a departed participant's private memory in cached history.
        if prev is not None and (
                (prev.awareness and snapshot.awareness and prev.awareness != snapshot.awareness)
                or prev.speaker_scope != snapshot.speaker_scope or prev.lore_generation != snapshot.lore_generation):
            session = SessionState(session_key=session_key, system_prompt=system_prompt, last_snapshot=snapshot)
            self._sessions[session_key] = session
            return session, True, ""
        if prev is not None:
            if snapshot.cell_name and snapshot.cell_name != prev.cell_name:
                deltas.append(f"Location changed to {snapshot.cell_name}.")
            if abs(snapshot.disposition - prev.disposition) >= 5:
                deltas.append(f"Disposition is now {snapshot.disposition}/100.")
            if snapshot.awareness and snapshot.awareness != prev.awareness:
                deltas.append(f"Awareness of speaker is now: {snapshot.awareness}.")
            if snapshot.weather and snapshot.weather != prev.weather:
                deltas.append(f"Weather shifted to {snapshot.weather}.")
            if snapshot.weapon_out != prev.weapon_out:
                deltas.append("Player drew a weapon." if snapshot.weapon_out else "Player sheathed their weapon.")
            if snapshot.in_combat != prev.in_combat:
                deltas.append("Combat started!" if snapshot.in_combat else "Combat ended.")
            if snapshot.bounty != prev.bounty and snapshot.awareness == "sees":
                deltas.append(f"Player bounty is now {snapshot.bounty} gold.")
        session.last_snapshot = snapshot
        return session, False, " ".join(deltas)

    def build_messages(self, session: SessionState, user_turn: str) -> list[dict[str, str]]:
        """Assemble the non-system messages list for ``StreamingBackend.stream(..., messages=...)``."""
        history = session.messages[-(self.max_turns * 2) :]
        return [*history, {"role": "user", "content": user_turn}]

    def commit_turn(self, session_key: str, user_turn: str, assistant_reply: str) -> None:
        session = self._sessions.get(session_key)
        if session is None or not assistant_reply.strip():
            return
        session.messages.append({"role": "user", "content": user_turn})
        session.messages.append({"role": "assistant", "content": assistant_reply.strip()})
        max_msgs = self.max_turns * 2
        if len(session.messages) > max_msgs:
            # Drop the oldest pair cleanly so alternation remains user/assistant.
            session.messages = session.messages[-max_msgs:]
        session.turn_count += 1
        session.recent_replies.append(assistant_reply.strip())
        if len(session.recent_replies) > 4:
            session.recent_replies = session.recent_replies[-4:]

    def anti_repetition_hint(self, session_key: str) -> str:
        session = self._sessions.get(session_key)
        if session is None or not session.recent_replies:
            return ""
        last = session.recent_replies[-1]
        snippet = last[:120].replace("\n", " ").strip()
        return f'Do not repeat your last phrasing ("{snippet}"). Advance the exchange.'

    def stats(self) -> dict[str, Any]:
        return {
            "active_sessions": len(self._sessions),
            "sessions": [
                {"key": s.session_key, "turns": s.turn_count, "messages": len(s.messages)}
                for s in self._sessions.values()
            ],
        }
