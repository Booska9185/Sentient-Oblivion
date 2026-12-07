"""Short, optional roleplay exercises with NPCs who know a relevant trade."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Lesson:
    topic: str
    expertise: re.Pattern[str]
    question: str
    first: str
    second: str
    correct: str
    reason: str


LESSONS = (
    Lesson(
        "hunting",
        re.compile(r"\b(?:hunt\w*|scout\w*|trapp\w*|rang(?:er|ers))\b"),
        "An animal is just past the brush. Which way do you approach?",
        "With the wind in your face",
        "With the wind at your back",
        "first",
        "Wind in your face carries your scent away from the animal ahead of you.",
    ),
    Lesson(
        "repair",
        re.compile(r"\b(?:smith\w*|armor(?:er|ers)|repair\w*|mechanic\w*|armorer\w*)\b"),
        "A traveler brings you a damaged tool. What do we do first?",
        "Polish it until it looks good",
        "Inspect it for cracks and loose parts",
        "second",
        "The tool has to hold together before we can put it back to work.",
    ),
    Lesson(
        "healing",
        re.compile(r"\b(?:doctor\w*|heal(?:er|ers|ing)|medic\w*|physician\w*|apothecar\w*)\b"),
        "A wounded traveler has reached cover. What matters before using a healing supply?",
        "Find out what hurt them and what supplies are on hand",
        "Hand over whichever remedy is closest",
        "first",
        "You need to know what you are treating and what is available before you choose a remedy.",
    ),
)

_START = re.compile(
    r"(?:can you |could you |please )?(?:give me a lesson|teach me something|teach me|"
    r"teach me (?:how )?to (?:hunt|track|smith|repair|heal)|"
    r"teach me (?:hunting|smithing|repair|healing)|give me a (?:hunting|smithing|repair|healing) lesson)"
)
_ANSWERS = {
    "first": "first", "the first": "first", "first one": "first", "the first one": "first",
    "one": "first", "option one": "first", "option 1": "first", "1": "first",
    "second": "second", "the second": "second", "second one": "second", "the second one": "second",
    "two": "second", "option two": "second", "option 2": "second", "2": "second",
}
_CANCEL = {"cancel the lesson", "stop the lesson", "never mind the lesson", "never mind", "let s stop"}
_TOPICS = {"hunt": "hunting", "hunting": "hunting", "track": "hunting", "smith": "repair",
           "smithing": "repair", "repair": "repair", "heal": "healing", "healing": "healing"}
_ACTIVE: dict[tuple[str, ...], tuple[Lesson, float]] = {}
_LOCK = threading.Lock()


def clear_lessons() -> None:
    with _LOCK:
        _ACTIVE.clear()


def lesson_turn(
    key: tuple[str, ...], text: str, role: str, *, available: bool = True,
) -> str:
    """Advance the exercise before generating this turn's spoken delivery."""
    words = " ".join(re.findall(r"[\w]+", str(text).casefold()))
    if not key or not key[-1]:
        return ""
    now = time.monotonic()
    with _LOCK:
        existing = _ACTIVE.get(key)
        if not available:
            _ACTIVE.pop(key, None)
            return "The lesson has to wait until it is safe." if existing or _START.fullmatch(words) else ""
        if existing and existing[1] <= now:
            _ACTIVE.pop(key, None)
            existing = None
        if _START.fullmatch(words):
            topic = next((_TOPICS[word] for word in words.split() if word in _TOPICS), None)
            lesson = next((entry for entry in LESSONS if (not topic or entry.topic == topic)
                           and entry.expertise.search(role.casefold())), None)
            if lesson is None:
                return "The player asked for a hands-on lesson. You have no matching exercise; say so briefly in character."
            if len(_ACTIVE) >= 32 and key not in _ACTIVE:
                _ACTIVE.pop(min(_ACTIVE, key=lambda item: _ACTIVE[item][1]))
            _ACTIVE[key] = lesson, now + 180.0
            return (
                f"Start a spoken lesson. Ask: {lesson.question} First: {lesson.first}. Second: {lesson.second}. "
                "Let the player choose first or second. Keep the solution for the next turn. "
                "Use spoken dialogue only, with no action tags."
            )
        if not existing:
            return ""
        if words in _CANCEL:
            _ACTIVE.pop(key)
            return "The player ended this lesson. Acknowledge it briefly in character with no action tags."
        choice = _ANSWERS.get(words)
        if not choice:
            return ""
        _ACTIVE.pop(key)
        lesson, _ = existing
        outcome = "correct" if choice == lesson.correct else "incorrect"
        return (
            f"The player's answer was {outcome}. The correct choice was {lesson.correct}. {lesson.reason} "
            "Give brief feedback in character. This was a spoken exercise. Use no action tags or skill rewards."
        )
