"""Smart presence radius (all seven games): how present the player is to NPCs talking among themselves.

The bands, in Bethesda units (about 70 to the metre in every one of the seven games):

  face    the player stands right by the group: within FACE_UNITS of the nearest speaker (a little further
          outdoors) and not hiding. Every speaker knows it, whatever the detection telemetry says.
  near    within earshot (NEAR_UNITS) and not hiding: the speakers know someone may overhear.
  hidden  sneaking unnoticed, invisible, behind a wall (proven no line of sight), or too far: a private talk,
          which is what eavesdropping is for.

Missing telemetry (Skyrim, Fallout and MWSE send distance only) never hides a player who is face to face.
A proven wall or an unnoticed sneak does, except within TOUCH_UNITS, where nobody hides.
Before this, a player standing in a group's faces was "unseen" whenever detection data was missing, and the
speakers gossiped about "that traveler" in front of them (2026-12-05).
"""
from __future__ import annotations

from typing import Any, Mapping

FACE, NEAR, HIDDEN = "face", "near", "hidden"

FACE_UNITS = 300.0      # about 4 m: close enough to be part of the moment
NEAR_UNITS = 1000.0     # about 14 m: normal talk carries this far
TOUCH_UNITS = 120.0     # nobody hides this close, sneaking or not
OUTDOOR_SCALE = 1.3     # in the open people notice someone from a little further off


def band(distance: Any, *, los: bool | None = None, detected: bool | None = None, sneaking: bool = False,
         invisible: bool = False, interior: bool | None = None) -> str:
    """FACE, NEAR or HIDDEN. los/detected: True, False (proven) or None (the game does not report it)."""
    try:
        d = float(distance)
    except (TypeError, ValueError):
        return HIDDEN
    if d < 0 or d >= 9999:
        return HIDDEN
    scale = OUTDOOR_SCALE if interior is False else 1.0
    face, near = FACE_UNITS * scale, NEAR_UNITS * scale
    if detected is True:
        return FACE if d <= face else NEAR if d <= near else HIDDEN
    if d <= TOUCH_UNITS and not invisible:
        return FACE
    if sneaking or invisible or los is False:
        return HIDDEN
    return FACE if d <= face else NEAR if d <= near else HIDDEN


def rule(presence: str, player_name: str = "", distance: Any = 0) -> str:
    """The prompt rule for a band; empty for HIDDEN (the game's own privacy rules stay)."""
    who = str(player_name or "").strip() or "the player"
    try:
        d = int(float(distance))
    except (TypeError, ValueError):
        d = 0
    if presence == FACE:
        return (
            f"PLAYER FACE TO FACE: {who} (the player) is right here with you, about {d} units away. Every speaker "
            f"can see them and knows they hear every word. Speak in front of {who}, never about them as if they were "
            "absent: never call them 'that traveler', 'the stranger', 'the newcomer', 'him', 'her' or 'them'. Anything "
            f"said about {who} is said to them directly, as 'you' (use their name only if you already know them). If "
            f"nobody has acknowledged {who} yet in this scene, one speaker does it early: a word or a question to them, "
            "or a greeting. Then carry on or change the subject, and leave anything secret unsaid while they are here. "
            "Never comment on the player standing, waiting, staring or lingering."
        )
    if presence == NEAR:
        return (
            f"PLAYER NEARBY: {who} (the player) is about {d} units away and may overhear. The speakers know someone is "
            f"near: they never gossip about {who}, or any 'traveler', 'stranger' or 'newcomer', as if nobody could hear. "
            "If the player is mentioned at all, it is said to them, or as a quick hushed 'careful, we have company'. "
            "Keep anything secret low or unsaid."
        )
    return ""


def apply_listen(perception: Mapping[str, Any], participants: Any, request_data: Mapping[str, Any]) -> dict:
    """The six shared ports: adjust _evaluate_listen_player_perception's verdict by the presence band.

    face: the player is part of the moment (player_can_be_included) and the speakers talk in front of them.
    near: the speakers stay among themselves but never gossip about the player as if absent.
    hidden: the port's own eavesdrop/privacy verdict is kept as it was.
    """
    out = dict(perception)
    try:
        pd = request_data.get("player_data") if isinstance(request_data, Mapping) else None
        pd = pd if isinstance(pd, Mapping) else {}
        explicit = bool(out.get("explicit_perception", True))
        presence = band(
            out.get("min_distance"),
            los=bool(out.get("any_los")) if explicit else None,
            detected=True if out.get("any_detected") else (False if explicit else None),
            sneaking=pd.get("is_sneaking") is True,
            invisible=bool(pd.get("is_invisible") or pd.get("invisible")),
            interior=pd.get("is_interior") if isinstance(pd.get("is_interior"), bool) else None,
        )
        name = pd.get("name") or (request_data.get("player_name") if isinstance(request_data, Mapping) else "") or ""
        out["presence"] = presence
        if presence == FACE:
            out.update(player_can_be_included=True, recently_detected=False, recent_witnesses=[],
                       stealth_context=rule(FACE, name, out.get("min_distance")))
        elif presence == NEAR:
            out["stealth_context"] = rule(NEAR, name, out.get("min_distance"))
    except Exception as err:  # never lose a scene over the radius: keep the port's own verdict
        print(f"[PRESENCE ERROR] presence band failed: {err!r}; the port's own verdict is kept")
        out["presence"] = f"error: {err}"
    return out
