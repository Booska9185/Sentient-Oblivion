"""Who hears whom, how aware each NPC is of the player, and who the player addresses.

Pure functions over world snapshots (notes/OPEN_MIC_DESIGN.md, "Hearing", "Who the
player is talking to", "Awareness of the player"). Headings are degrees with 0 =
north (+Y), clockwise, as the game's Z angle.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .config import SceneSettings
from .models import Actor, Detection, Player, World

WORDS = "words"
VOICES = "voices"

SEES = "sees"
RECENT = "recently-detected"
UNSEEN = "heard-unseen"
VOICES_ONLY = "voices-only"
UNAWARE = "unaware"

MATCH = 0.8
GROUP_PHRASES = ("everyone", "everybody", "all of you", "you all", "y'all", "you lot",
                 "both of you", "you both", "you two", "you three")
PAIR_PHRASES = ("both of you", "you both", "you two")
GUARD_TITLES = ("guard", "guardsman", "watchman", "soldier", "legionnaire")
RACE_TITLES = {
    "argonian": "argonian", "breton": "breton", "dunmer": "dark elf", "dark elf": "dark elf",
    "altmer": "high elf", "high elf": "high elf", "bosmer": "wood elf", "wood elf": "wood elf",
    "imperial": "imperial", "khajiit": "khajiit", "nord": "nord", "orc": "orc", "orsimer": "orc",
    "redguard": "redguard",
}
_NAME_STOP = {"the", "of", "and"}
_THIRD_PERSON_PREFIXES = {
    "the", "a", "an", "any", "some", "that", "this", "those", "these",
    "my", "his", "her", "their", "our", "of", "about", "like", "with", "for", "from",
}


def distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return math.dist(a, b)


def voice_radius(settings: SceneSettings, loudness: str, interior: bool) -> float:
    radius = settings.radius(loudness)
    return radius if interior else radius * settings.outdoor_multiplier


def band(gap: float, radius: float, los: bool, settings: SceneSettings) -> str | None:
    """Words within R (halved without line of sight), voices only up to 1.5R, else nothing."""
    reach = radius if los else radius * settings.no_sight_multiplier
    if gap <= reach:
        return WORDS
    if gap <= reach * settings.voices_band:
        return VOICES
    return None


def facing_offset(player: Player, pos: tuple[float, float, float]) -> float:
    """Degrees between the player's view direction and the bearing to pos (0-180)."""
    bearing = math.degrees(math.atan2(pos[0] - player.pos[0], pos[1] - player.pos[1]))
    return abs((bearing - player.heading + 180.0) % 360.0 - 180.0)


class AwarenessTracker:
    """Times "recently detected" and "wary" from snapshots; the game keeps no timestamps."""

    def __init__(self, settings: SceneSettings) -> None:
        self.settings = settings
        self._detected: dict[str, float] = {}
        self._wary_until: dict[str, float] = {}

    def clear(self) -> None:
        self._detected.clear()
        self._wary_until.clear()

    def observe(self, world: World, now: float) -> None:
        for actor in world.actors:
            if actor.player_detection.state >= 2:
                self._detected[actor.ref] = now

    @staticmethod
    def _effective_los(actor: Actor, player: Player) -> bool:
        if actor.room_los is False:
            return False
        if actor.room_los is True:
            return True
        if actor.player_detection.los:
            return True
        if player.crosshair == actor.ref and not player.invisible and player.chameleon < 80.0:
            return distance(actor.pos, player.pos) <= 450.0 and abs(actor.pos[2] - player.pos[2]) <= 180.0
        return False

    @staticmethod
    def sees(actor: Actor, player: Player) -> bool:
        if player.invisible or player.chameleon >= 80.0:
            return False
        if actor.room_los is False:
            return False
        if actor.player_detection.sees:
            return True
        if player.sneaking:
            return False
        if actor.player_detection.state >= 2 and actor.player_detection.los:
            return True
        gap = distance(actor.pos, player.pos)
        dz = abs(actor.pos[2] - player.pos[2])
        if actor.room_los is True and gap <= 420.0 and dz <= 160.0 and (gap <= 220.0 or facing_offset(player, actor.pos) <= 75.0):
            return True
        if player.crosshair == actor.ref and gap <= 450.0 and dz <= 180.0:
            return True
        return gap <= 180.0 and dz <= 120.0 and (actor.player_detection.los or facing_offset(player, actor.pos) <= 45.0)

    def state(self, actor: Actor, heard: str | None, player: Player, now: float) -> str:
        if heard is None or actor.sleeping or actor.dead:
            return UNAWARE
        if heard == VOICES:
            return VOICES_ONLY
        if self.sees(actor, player):
            return SEES
        if now - self._detected.get(actor.ref, -math.inf) <= self.settings.recently_detected_seconds:
            if (
                actor.room_los is not False
                and not player.invisible
                and player.chameleon < 80.0
                and not player.sneaking
                and distance(actor.pos, player.pos) <= 320.0
                and abs(actor.pos[2] - player.pos[2]) <= 140.0
            ):
                return SEES
            return RECENT
        return UNSEEN

    def mark_unseen(self, ref: str, now: float) -> None:
        self._wary_until[ref] = now + self.settings.wary_seconds

    def wary(self, ref: str, now: float) -> bool:
        return now < self._wary_until.get(ref, -math.inf)


@dataclass(frozen=True)
class Hearer:
    actor: Actor
    distance: float
    band: str
    awareness: str


def player_hearers(world: World, loudness: str, settings: SceneSettings,
                   tracker: AwarenessTracker, now: float) -> list[Hearer]:
    """Everyone who hears the player's words or voice, nearest first."""
    if world.player.menu_open:
        return []
    radius = voice_radius(settings, loudness, world.cell.interior)
    hearers: list[Hearer] = []
    for actor in world.actors:
        if not world.present(actor) or actor.sleeping:
            continue
        gap = distance(actor.pos, world.player.pos)
        heard = band(gap, radius, AwarenessTracker._effective_los(actor, world.player), settings)
        if heard:
            hearers.append(Hearer(actor, gap, heard, tracker.state(actor, heard, world.player, now)))
    hearers.sort(key=lambda hearer: hearer.distance)
    return hearers


def npc_line_hearers(world: World, speaker: Actor, settings: SceneSettings) -> list[tuple[Actor, str]]:
    """NPCs who hear a line spoken by speaker at normal loudness, with their band."""
    radius = voice_radius(settings, "normal", world.cell.interior)
    result: list[tuple[Actor, str]] = []
    for actor in world.actors:
        if actor.ref == speaker.ref or not world.present(actor) or actor.sleeping:
            continue
        sight = actor.sees.get(speaker.ref, Detection())
        heard = band(distance(actor.pos, speaker.pos), radius, sight.los, settings)
        if heard:
            result.append((actor, heard))
    return result


def player_hears_npc(world: World, actor: Actor, settings: SceneSettings, loudness: str = "normal") -> str | None:
    """Return the player's current hearing band for an NPC at ``loudness``.

    Player conversations must use the same loudness that admitted the latest
    utterance.  Otherwise a raised or shouted utterance can start a scene at
    its wider radius and the scene watchdog can immediately end it using the
    normal speaking radius.
    """
    radius = voice_radius(settings, loudness, world.cell.interior)
    return band(distance(actor.pos, world.player.pos), radius, AwarenessTracker._effective_los(actor, world.player), settings)


# --- addressee resolution -------------------------------------------------

def spoken_words(text: str) -> list[str]:
    words = []
    for word in re.findall(r"[a-z']+", text.lower().replace("’", "'")):
        word = word.strip("'")
        words.append(word[:-2] if word.endswith("'s") else word)
    return [word for word in words if word]


def similar(a: str, b: str) -> float:
    if a == b:
        return 1.0
    # Short names must match exactly: "Ida" is not "idea".
    if min(len(a), len(b)) < 5:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _phrase_score(words: list[str], phrase: str) -> float:
    target = spoken_words(phrase)
    if not target:
        return 0.0
    size = len(target)
    joined = " ".join(target)
    best = 0.0
    for start in range(len(words) - size + 1):
        best = max(best, similar(" ".join(words[start:start + size]), joined))
    return best


def name_score(words: list[str], name: str) -> float:
    """Best fuzzy match of the full name or any name part against the spoken words."""
    best = _phrase_score(words, name)
    for part in spoken_words(name):
        if len(part) >= 3 and part not in _NAME_STOP:
            best = max(best, _phrase_score(words, part))
    return best


def _has_phrase(text: str, phrases: tuple[str, ...]) -> bool:
    spoken = " " + " ".join(spoken_words(text)) + " "
    return any(f" {phrase} " in spoken for phrase in phrases)


def _exact_title_addressed(words: list[str], title: str) -> bool:
    """True when *title* appears as an exact token/phrase and not behind a third-person determiner/preposition."""
    target = spoken_words(title)
    if not target:
        return False
    size = len(target)
    for idx in range(len(words) - size + 1):
        if words[idx : idx + size] == target:
            if idx == 0 or words[idx - 1] not in _THIRD_PERSON_PREFIXES:
                return True
    return False


def _title_match(words: list[str], actor: Actor) -> bool:
    if actor.guard and any(_exact_title_addressed(words, title) for title in GUARD_TITLES):
        return True
    race = actor.race.lower()
    return any(race == canonical and _exact_title_addressed(words, title) for title, canonical in RACE_TITLES.items())


@dataclass(frozen=True)
class Addressing:
    addressed: tuple[Hearer, ...]
    reason: str
    exact_name: bool = False

    @property
    def direct(self) -> bool:
        return self.reason in {"name", "title", "crosshair"}


def resolve_addressees(text: str, hearers: list[Hearer], player: Player, last_speaker: str,
                       settings: SceneSettings) -> Addressing | None:
    """Pick who the player is talking to among those who hear the words.

    Order: names (fuzzy, incl. titles), group words, crosshair, the NPC who last
    spoke to the player, the one nearest the centre of view within the cone, the
    nearest. Enemies answer only when addressed directly.
    """
    listening = [hearer for hearer in hearers if hearer.band == WORDS]
    if not listening:
        return None
    words = spoken_words(text)
    # Exact full-name address has precedence over fuzzy shared surname hits.
    exact = [h for h in listening if _phrase_score(words, h.actor.name) == 1.0]
    if exact:
        return Addressing(tuple(exact), "name", exact_name=True)
    named = sorted(((name_score(words, hearer.actor.name), hearer) for hearer in listening),
                   key=lambda item: (-item[0], item[1].distance))
    named = [item for item in named if item[0] >= MATCH]
    if named:
        return Addressing(tuple(hearer for _, hearer in named), "name")

    def best_in_view(candidates: list[Hearer]) -> Hearer | None:
        in_view = [(facing_offset(player, hearer.actor.pos), hearer) for hearer in candidates]
        in_view = [item for item in in_view if item[0] <= settings.facing_degrees]
        return min(in_view, key=lambda item: (item[0], item[1].distance))[1] if in_view else None

    peaceful = [hearer for hearer in listening if not hearer.actor.enemy]
    titled = [hearer for hearer in listening if _title_match(words, hearer.actor)]
    if titled:
        visible_titled = [hearer for hearer in titled if hearer.awareness != UNSEEN]
        if visible_titled:
            return Addressing((best_in_view(visible_titled) or visible_titled[0],), "title")
        has_crosshair = any(hearer.actor.ref == player.crosshair for hearer in listening)
        has_last_speaker = any(hearer.actor.ref == last_speaker for hearer in peaceful)
        has_visible_peaceful = any(hearer.awareness != UNSEEN for hearer in peaceful)
        if not (has_crosshair or has_last_speaker or has_visible_peaceful):
            return Addressing((best_in_view(titled) or titled[0],), "title")
    if peaceful and _has_phrase(text, GROUP_PHRASES):
        return Addressing(tuple(peaceful[:2] if _has_phrase(text, PAIR_PHRASES) else peaceful), "group")
    for hearer in listening:
        if hearer.actor.ref == player.crosshair:
            return Addressing((hearer,), "crosshair")
    if not peaceful:
        return None
    viewed = best_in_view(peaceful)
    last_hearer = next((hearer for hearer in peaceful if hearer.actor.ref == last_speaker), None)
    if last_hearer is not None:
        if (
            viewed is None
            or viewed.actor.ref == last_hearer.actor.ref
            or (
                facing_offset(player, last_hearer.actor.pos) <= 60.0
                and last_hearer.distance <= viewed.distance / 0.65
            )
        ):
            return Addressing((last_hearer,), "last-speaker")
    if viewed:
        return Addressing((viewed,), "facing")
    return Addressing((peaceful[0],), "nearest")
