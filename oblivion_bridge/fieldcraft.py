"""Player requests that depend on the current game scene."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Mapping
from typing import Any


_INVITE = re.compile(
    r"(?:ask (?P<ask>.+?) what (?:they|he|she) thinks?|"
    r"(?:let|invite|bring) (?P<invite>.+?) (?:join (?:us|the conversation)|into (?:this|the conversation)|weigh in)|"
    r"(?P<direct>[^,]+),\s*what do you think)[.?!]*$", re.I,
)
_GUIDE = re.compile(r"(?:please )?(?:show me the way to|lead me to|guide me to|take me to)\s+(.+?)[.?!]*$", re.I)
_NOTE = re.compile(r"(?:remember this|add (?:this )?to (?:my |the )?journal|make a note)\s*[:,-]\s*(.+)", re.I)
_TRUCE = re.compile(
    r"(?:i surrender|i yield|can we call a truce|let'?s call a truce|can we talk this out|"
    r"let'?s talk this out|i mean no harm|i don'?t want to fight|let me pass|can i pass|"
    r"i(?:'m| am) expected(?: inside| here)?|i have permission to pass)[.?!]*$", re.I,
)
_TOLL = re.compile(r"(?:i(?:'ll| will| can) pay|can i pay|would you take) (\d{1,4}) (?:gold|caps|septims)(?: to pass| to let me pass| for safe passage)[.?!]*$", re.I)
_BLUFF = re.compile(r"i(?:'m| am) expected|i have permission", re.I)


class DialogueTurns:
    """A newer player turn supersedes in-flight generation for the same save."""

    def __init__(self):
        self._active = {}
        self._lock = threading.Lock()
        self._request = threading.local()

    def begin(self, world):
        turn = threading.Event()
        with self._lock:
            old = self._active.get(world)
            if old is not None:
                old.set()
            self._active[world] = turn
        self._request.turn = turn
        return world, turn

    def stopped(self):
        turn = getattr(self._request, "turn", None)
        return turn is not None and turn.is_set()

    def finish(self, ticket):
        if ticket is None:
            return
        world, turn = ticket
        with self._lock:
            if self._active.get(world) is turn:
                del self._active[world]
        self._request.turn = None


def clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def name_key(value: Any) -> str:
    return clean(value).casefold()


def invitation(text: str) -> str | None:
    match = _INVITE.fullmatch(clean(text))
    return next((value.strip() for value in match.groups() if value), None) if match else None


def guide_destination(text: str) -> str | None:
    if clean(text).casefold().rstrip(".?!") == "show me the way":
        return ""
    match = _GUIDE.fullmatch(clean(text))
    return match.group(1).strip() if match else None


def journal_note(text: str) -> str | None:
    match = _NOTE.fullmatch(clean(text))
    return match[1][:500] if match else None


def truce_request(text: str) -> tuple[bool, int | None]:
    words = clean(text).replace("’", "'")
    match = _TOLL.fullmatch(words)
    if match and 0 < int(match.group(1)) <= 999:
        return True, int(match.group(1))
    return _TRUCE.fullmatch(words) is not None, None


def commits_toll(text: str) -> bool:
    return clean(text).casefold().replace("’", "'").startswith(("i'll pay ", "i will pay "))


def accepts_truce(text: str, disposition: int, weapon_out: bool) -> bool:
    if weapon_out:
        return False
    if _BLUFF.match(clean(text)):
        return disposition >= 65
    return disposition >= 30


def relationship_cue(score: int) -> str:
    if score < 40:
        return "You distrust the player. Keep the exchange brief and withhold favors and personal news."
    if score >= 65:
        return "You trust the player. Offer practical help or relevant local news when you can."
    return "Be civil and reserve private confidences for people you trust."


def actor_ref(record: Mapping[str, Any]) -> str:
    return clean(record.get("instance_id") or record.get("instanceId") or record.get("refId") or record.get("ref_id") or record.get("ref"))


def distance_to_player(record: Mapping[str, Any]) -> float:
    try:
        distance = float(record.get("distance_to_player", record.get("distance")))
    except (TypeError, ValueError):
        return math.inf
    return distance if 0 <= distance < math.inf else math.inf


def invited_actor(text: str, request: Mapping[str, Any], current_ref: str, current_name: str) -> dict[str, Any] | None:
    invited = invitation(text)
    if invited is None:
        return None
    wanted = name_key(invited)
    wants_follower = wanted in {"my companion", "our companion", "my follower", "my teammate"}
    player = request.get("player_data") or request.get("player") or {}
    companions = player.get("companions", ()) if isinstance(player, Mapping) else ()
    follower_refs = {name_key(actor_ref(row)) for row in companions if isinstance(row, Mapping)} - {""}
    follower_names = {name_key(row.get("name")) for row in companions if isinstance(row, Mapping)} - {""}
    result = []
    for row in request.get("nearby_entities") or ():
        if not isinstance(row, dict) or not (row.get("id") or row.get("npc_id")):
            continue
        name = name_key(row.get("name"))
        ref = name_key(actor_ref(row))
        kind = name_key(row.get("entity_type") or row.get("entityType") or row.get("type") or row.get("kind"))
        if not name or name == name_key(current_name) or (ref and ref == name_key(current_ref)):
            continue
        if not ref or kind not in {"npc", "actor", "creature"} or any(row.get(k) is True for k in (
            "hostile", "in_combat", "inCombat", "isDead", "is_dead", "dead", "sleeping",
        )):
            continue
        if row.get("alive") is False or row.get("los_to_player") is False:
            continue
        if row.get("detected_player") is False or row.get("can_hear") is False:
            continue
        detection = row.get("detection") or {}
        line_of_sight = row.get("line_of_sight") or {}
        if isinstance(detection, Mapping) and detection.get("detected") is False:
            continue
        if isinstance(line_of_sight, Mapping) and line_of_sight.get("visible") is False:
            continue
        if distance_to_player(row) > 650:
            continue
        follower = ref in follower_refs or name in follower_names or any(
            row.get(key) is True for key in ("isTeammate", "teammate", "is_teammate", "follower", "is_follower")
        )
        if follower if wants_follower else name == wanted:
            result.append(row)
    return result[0] if len(result) == 1 else None


def bearing(origin: tuple[float, float, float], destination: tuple[float, float, float]) -> str:
    dx, dy = destination[0] - origin[0], destination[1] - origin[1]
    if math.hypot(dx, dy) < 100:
        return "right here"
    directions = ("east", "northeast", "north", "northwest", "west", "southwest", "south", "southeast")
    return directions[round(math.degrees(math.atan2(dy, dx)) / 45) % 8]


def position(value: Any) -> tuple[float, float, float] | None:
    if not isinstance(value, Mapping) or any(axis not in value for axis in ("x", "y", "z")):
        return None
    try:
        x, y, z = (float(value[axis]) for axis in ("x", "y", "z"))
    except (TypeError, ValueError):
        return None
    return (x, y, z) if all(math.isfinite(axis) for axis in (x, y, z)) else None


def local_guide(destination: str, observation: Mapping[str, Any]) -> str:
    """Resolve a unique named object in the current scene; never guess a marker or a path."""
    if not destination:
        return "Ask where the player wants to go."
    player = observation.get("player") or {}
    here = clean((observation.get("location") or {}).get("cell") or player.get("cell"))
    origin = position(player.get("position"))
    if here and name_key(here) == name_key(destination):
        return f"You are already at {here}. Tell the player briefly."
    points = set()
    if origin:
        for entity in observation.get("nearby_entities") or ():
            if not isinstance(entity, Mapping) or entity.get("kind") not in {"object", "npc"}:
                continue
            if name_key(entity.get("name")) != name_key(destination):
                continue
            if entity.get("cell") and name_key(entity.get("cell")) != name_key(here):
                continue
            dest = position(entity.get("position"))
            if dest is not None and math.dist(origin, dest) <= 900:
                points.add(dest)
    if len(points) != 1 or origin is None:
        return "The destination has no verified location in this scene. Ask for a nearby landmark or a more specific name. Do not promise to escort the player."
    dest = points.pop()
    return f"Point the player {bearing(origin, dest)} toward {destination} in the current area. Do not invent a road or shortcut."
