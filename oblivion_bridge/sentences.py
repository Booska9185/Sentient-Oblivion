"""Turn a streamed model reply into one "Name: text" sentence at a time.

The model writes lines such as "Lex: Halt. Who goes there? [DISP:-5]". Each
finished sentence is handed out as soon as it is complete, at most
``sentence_chars`` long, so the plugin can voice the first one while the model
is still writing. Single-pass trailing micro-tags (and legacy ``Action: {...}``
lines) are parsed and validated without ever being spoken aloud. A line in the
player's name stops the reply; lines from anyone who is not a listed speaker
are dropped.
"""
from __future__ import annotations
import logging as _logging

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Union

from .actions import parse_micro_tags, validate_action

# Labels accept real instance IDs as well as Unicode display names. No ASCII-only
# loophole that can turn a localized/unknown speaker into unlabeled speech.
_LABEL_BODY = r"(?:[0-9A-Fa-f]{8}|[^\W\d_][\w'’ .\-]{0,95}?)"
_LABEL = re.compile(r"^[\s*_#>\-]*\[?(" + _LABEL_BODY + r")\]?\s*(?:\([^\n)]{0,40}\))?\s*[*_]*\s*:[*_]*[ \t]*")
# A sentence ends at . ! ? or an ellipsis followed by whitespace, unless the next word starts in lower case: "my
# particular... inventory." is one sentence (live 2026-11-30, the pause was split off and voiced as its own line).
# While streaming, the end is only confirmed once the next word's first letter has arrived; finish() flushes the rest.
_SENTENCE_END = re.compile(r"[.!?…]+[*\"')\]”’]*(?=\s+[^\sa-z])")
_ASCII = str.maketrans({
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "—": " - ",
    "–": "-",
    "…": "...",
    "\xa0": " ",
})
_PLAYER_WORDS = {"player", "the player", "you", "me", "stranger"}
_LABEL_WAIT = 150
_TAG_WAIT = 240

_BODY_LANGUAGE = re.compile(
    r"\b(ears?|tail|brows?|whiskers|gaze|claws?|"
    r"flick(s|ed)?|curl(s|ed)?|twitch(es|ed)?|narrows?|shrugs?|nods?|smiles?|grins?|sighs?|glances?|purrs?|"
    r"chuckles?|leans?|tilts?|gestures?|frowns?|snorts?|sidelong|flatten(s|ed)?|"
    r"looks? (down|up|back|away)|looks? at (her|his) own)\b",
    re.IGNORECASE,
)
_AT_YOU = re.compile(r"\b(at|to|toward|towards|on|over|past|with|from) (you|yours)\b", re.IGNORECASE)
_SPOKEN = re.compile(r"\b(you|your|yours|ye|i|i'm|i've|i'd|me|my|mine|we|us|our|this one)\b", re.IGNORECASE)
_PLAYER_AS_THEM = re.compile(r"\bthe (traveller|traveler|stranger)\b", re.IGNORECASE)


def is_narration(sentence: str, npc_name: str = "") -> bool:
    """Detect un-asterisked third-person stage-direction sentences before TTS/subtitles."""
    s = sentence.strip()
    if not _BODY_LANGUAGE.search(s) or _SPOKEN.search(_AT_YOU.sub(" ", s)):
        return False
    if re.match(r"[a-z]", s) and _BODY_LANGUAGE.match(s):
        return True
    names = [npc_name, npc_name.split()[0]] if npc_name else []
    if any(re.match(rf"{re.escape(n)}('s)?\b", s, re.IGNORECASE) for n in names):
        return True
    return bool(re.match(r"(she|he|her|his)\b", s, re.IGNORECASE)) and bool(_PLAYER_AS_THEM.search(s))


@dataclass(frozen=True)
class Spoken:
    speaker: str
    name: str
    text: str


@dataclass(frozen=True)
class ActionRequest:
    speaker: str
    action_type: str
    args: dict
    summary: str


Event = Union[Spoken, ActionRequest]


def clean_sentence(raw: str) -> str:
    """Spoken words only: no emotes, stage directions, markdown, tags, or fancy punctuation."""
    text = raw.translate(_ASCII)
    text = re.sub(r"\*[^*]*\*", " ", text)
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
    text = re.sub(r"[*_#`]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip("\"' ")
    text = "".join(ch for ch in text if 32 <= ord(ch) < 127)
    return text if re.search(r"[A-Za-z]", text) else ""


def _cut(text: str, limit: int) -> int:
    """Index of the most natural break at or before limit."""
    window = text[: limit + 1]
    cut = max(window.rfind(mark) for mark in (", ", "; ", ": ", " - "))
    if cut > limit // 3:
        return cut + 1
    cut = window.rfind(" ")
    return cut if cut > 0 else limit


def split_long(text: str, limit: int) -> list[str]:
    """Cut text into pieces of at most limit characters."""
    pieces: list[str] = []
    while len(text) > limit:
        cut = _cut(text, limit)
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return pieces


def _label_key(label: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(label or "")).casefold().replace("’", "'").split())


_INLINE_ACTION = re.compile(r"^\s*\**\s*action\s*\**\s*:\s*(.*)$", re.IGNORECASE | re.DOTALL)


class SpeakerParser:
    """Incremental parser for one streamed model reply."""

    def __init__(
        self,
        speakers: dict[str, str],
        player_name: str,
        *,
        default_speaker: str = "",
        max_sentences: int = 4,
        max_speakers: int = 2,
        sentence_chars: int = 130,
        bystanders: Iterable[str] = (),
    ) -> None:
        self.speakers = dict(speakers)
        self.player_name = player_name
        self.default_speaker = default_speaker if default_speaker in self.speakers else ""
        self.max_sentences = max_sentences
        self.max_speakers = max_speakers
        self.sentence_chars = sentence_chars
        self.bystanders = set(bystanders)
        self.stopped = False
        self.stop_reason = ""
        self.sentences = 0
        self.used: list[str] = []
        self._buffer = ""
        self.whole_turns = False
        self._line_start = True
        self._current = ""
        self._action = False
        self._dropping = False

    def feed(self, text: str) -> list[Event]:
        if self.stopped:
            return []
        self._buffer += text
        return self._drain(final=False)

    def finish(self) -> list[Event]:
        """Flush any remaining sentence and trailing micro-tags when the reply ends."""
        if self.stopped:
            return []
        return self._drain(final=True)

    def _stop(self, reason: str) -> None:
        self.stopped = True
        self.stop_reason = reason
        self._buffer = ""

    def _resolve(self, label: str) -> None:
        clean = _label_key(label.strip(" .-'"))
        if clean == "action":
            self._action = True
            return
        # Full names and explicit live references are authoritative; a short
        # name is an alias only when it uniquely resolves in this scene.
        # A tie is never resolved by iteration order or fuzzy guessing.
        player_exact = clean in _PLAYER_WORDS or clean == _label_key(self.player_name) or clean == "00000014"
        exact = [ref for ref, name in self.speakers.items()
                 if clean in {_label_key(ref), _label_key(name)}]
        first = [ref for ref, name in self.speakers.items()
                 if name.strip() and clean == _label_key(name).split()[0]]
        player_first = bool(self.player_name.strip()) and clean == _label_key(self.player_name).split()[0]
        matches = exact or first
        if player_exact or (player_first and not exact):
            self._stop("spoke-as-player")
        elif len(matches) == 1:
            self._current, self._dropping = matches[0], False
        else:
            self._current, self._dropping = "", True
            _logging.getLogger("oblivion_bridge").warning(
                "SENTIENT_REJECT_SPEAKER: %s label %r", "ambiguous" if matches else "off-roster", label)

    def _start_line(self, final: bool) -> bool:
        self._buffer = self._buffer.lstrip()
        if not self._buffer:
            return False
        if self._buffer.startswith("["):
            # Bracketed speaker labels [Name]: are not micro tags [TAG:value].
            close = self._buffer.find("]")
            colon = self._buffer.find(":")
            if close >= 0 and (colon < 0 or close < colon):
                if colon >= 0:
                    bracketed = _LABEL.match(self._buffer)
                    if bracketed:
                        self._buffer = self._buffer[bracketed.end():]
                        self._line_start = False
                        self._resolve(bracketed.group(1))
                        return not self.stopped
                elif not final and len(self._buffer) < _LABEL_WAIT:
                    return False
            elif close < 0 and colon < 0 and not final and len(self._buffer) < _LABEL_WAIT:
                return False
            # Pure trailing micro-tag line belonging to the last active speaker.
            self._line_start = False
            if not self._current and not self._dropping:
                self._current = self.used[-1] if self.used else self.default_speaker
                self._dropping = not self._current
            return True
        match = _LABEL.match(self._buffer)
        if match:
            self._buffer = self._buffer[match.end() :]
            self._line_start = False
            self._resolve(match.group(1))
            return not self.stopped
        undecided = (
            ":" not in self._buffer[:_LABEL_WAIT]
            and "\n" not in self._buffer
            and len(self._buffer) < _LABEL_WAIT
            and not _SENTENCE_END.search(self._buffer)
        )
        if undecided and not final:
            return False
        self._line_start = False
        if not self._current and not self._dropping:
            self._current = self.default_speaker
            self._dropping = not self._current
        return True

    def _inline_label(self) -> "re.Pattern[str]":
        pat = getattr(self, "_inline_re", None)
        if pat is None:
            # Contracted group turns are labeled. Catch *all* explicit labels,
            # not only roster names; otherwise "Unknown: ..." is spoken by the
            # preceding actor when the model compresses several turns inline.
            pat = re.compile(r"[.!?\u2026][*\"')\]\u201d\u2019]*\s+(\[?" + _LABEL_BODY +
                             r"\]?\s*(?:\([^)\n]{0,40}\))?\s*[*_]*\s*:)")
            self._inline_re = pat
        return pat

    def _has_open_tag(self, segment: str) -> bool:
        last_open = segment.rfind("[")
        if last_open < 0:
            return False
        last_close = segment.rfind("]")
        return last_open > last_close and (len(segment) - last_open) < _TAG_WAIT

    def _drain(self, final: bool) -> list[Event]:
        events: list[Event] = []
        while not self.stopped:
            if self._line_start and not self._start_line(final):
                break
            if self.stopped:
                break
            newline = self._buffer.find("\n")
            segment = self._buffer if newline < 0 else self._buffer[:newline]
            if self._action:
                if newline < 0 and not final:
                    break
                self._take_action(segment, events)
                self._buffer = "" if newline < 0 else self._buffer[newline + 1 :]
                self._action, self._line_start = False, True
                continue
            if self.whole_turns:
                # The director budgets labelled turns, not punctuation marks. The model sometimes runs every turn
                # into one line ("...silver. Boldon: My back's fine... Batul gra-Sharob: So you're..."; 2026-12-15
                # 16:59 one 36 s line for Batul, nobody else spoke). A cast name + ":" after a sentence end starts
                # a new turn, exactly like a newline.
                inline = self._inline_label().search(segment)
                if inline:
                    cut = inline.start(1)
                    self._buffer = self._buffer[:cut].rstrip() + "\n" + self._buffer[cut:]
                    newline = self._buffer.find("\n")
                    segment = self._buffer[:newline]
                if newline < 0 and not final:
                    break
                self._emit(segment, events)
                self._buffer = "" if newline < 0 else self._buffer[newline + 1:]
                self._line_start = True
                continue
            if not final and newline < 0 and self._has_open_tag(segment):
                # Emit any completed sentence cleanly before the opening '[' if present.
                prefix = segment[: segment.rfind("[")]
                end = _SENTENCE_END.search(prefix)
                if end:
                    self._emit(prefix[: end.end()], events)
                    self._buffer = self._buffer[end.end() :]
                    self._line_start = True
                    continue
                break
            end = _SENTENCE_END.search(segment)
            if end:
                # If an immediate trailing [TAG:...] sits right after the punctuation, wait/consume on newline or final.
                after = segment[end.end() :].lstrip()
                if after.startswith("[") and not final and newline < 0 and self._has_open_tag(segment):
                    self._emit(segment[: end.end()], events)
                    self._buffer = self._buffer[end.end() :]
                    self._line_start = True
                    continue
                self._emit(segment[: end.end()], events)
                self._buffer = self._buffer[end.end() :]
                self._line_start = True
                continue
            if newline >= 0:
                self._emit(segment, events)
                self._buffer = self._buffer[newline + 1 :]
                self._line_start = True
                continue
            if len(segment) > self.sentence_chars and "[" not in segment[: self.sentence_chars]:
                cut = _cut(segment, self.sentence_chars)
                self._emit(segment[:cut], events)
                self._buffer = self._buffer[cut:]
                continue
            if final:
                self._emit(segment, events)
                self._buffer = ""
            break
        return events

    def _take_action(self, segment: str, events: list[Event]) -> None:
        # A malformed/off-roster line cannot hand its action to a prior NPC.
        speaker = self._current or (self.default_speaker if not self.used else "")
        if self._dropping or speaker not in self.speakers:
            return
        start, end = segment.find("{"), segment.rfind("}")
        if not speaker or start < 0 or end <= start:
            return
        try:
            raw = json.loads(segment[start : end + 1])
        except json.JSONDecodeError as _err:
            _logging.getLogger("oblivion_bridge").warning("[sentences.py:303] failed: raw = json.loads(segment[start:end + 1]): %r", _err)
            return
        action_type, args, summary = validate_action(raw)
        if action_type != "None":
            events.append(ActionRequest(speaker, action_type, args, summary))

    def _emit_micro_actions(
        self,
        speaker: str,
        micro_actions: list[dict],
        requested: list[dict],
        offered: list[dict],
        events: list[Event],
    ) -> None:
        for act in micro_actions:
            action_type, args, summary = validate_action(act)
            if action_type != "None":
                events.append(ActionRequest(speaker, action_type, args, summary))
        for item in requested:
            events.append(
                ActionRequest(
                    speaker,
                    "RequestItemOffer",
                    {"item": item["item"], "count": item["count"]},
                    f"Requests {item['count']}x {item['item']}",
                )
            )
        for item in offered:
            events.append(
                ActionRequest(
                    speaker,
                    "GiveItemOffer",
                    {"item": item["item"], "count": item["count"]},
                    f"Offers {item['count']}x {item['item']}",
                )
            )

    def _emit(self, raw: str, events: list[Event]) -> None:
        if self._dropping or not self._current:
            return
        cleaned_tags, micro_actions, requested, offered = parse_micro_tags(raw)
        speaker = self._current
        inline_action = _INLINE_ACTION.match(cleaned_tags)
        if inline_action:
            # "Action: ..." written after a sentence on the same line: an action, never speech.
            body = inline_action.group(1).strip()
            print(f"[ACTION LINE] {self.speakers.get(speaker, speaker)}: model wrote {cleaned_tags.strip()!r} mid-line; not spoken")
            if body.startswith("{"):
                self._take_action(body, events)
            return
        text = clean_sentence(cleaned_tags)

        if text and is_narration(text, self.speakers.get(speaker, "")):
            text = ""
        if text:
            if speaker not in self.used:
                other_bystander = speaker in self.bystanders and any(ref in self.bystanders for ref in self.used)
                if len(self.used) >= self.max_speakers or other_bystander:
                    self._dropping = True
                    return
                self.used.append(speaker)
            limit_hit = False
            for piece in ([text] if self.whole_turns else split_long(text, self.sentence_chars)):
                events.append(Spoken(speaker, self.speakers[speaker], piece))
                self.sentences += 1
                if self.sentences >= self.max_sentences:
                    limit_hit = True
                    break
            self._emit_micro_actions(speaker, micro_actions, requested, offered, events)
            if limit_hit:
                self._stop("limit")
                return
        elif micro_actions or requested or offered:
            # The resolved current live actor owns the tags, never the
            # preceding speaker simply because its line had audible words.
            self._emit_micro_actions(speaker, micro_actions, requested, offered, events)
