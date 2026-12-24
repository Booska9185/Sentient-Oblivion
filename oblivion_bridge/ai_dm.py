"""Oblivion's own AI Dungeon Master: directs every overheard scene and solo remark in Cyrodiil.

The World Engine supplies what is true (scene_options / bark_options: topics, open storylines, a new-storyline
slot); the AI DM makes one short model call to choose what this scene or remark is about and how it moves.
Ported from Skyrim SE's director (2026-12-14) and written for Oblivion's bridge and setting: the Imperial City and
the counties of Cyrodiil, the guilds, the Elder Council, and the Oblivion Crisis as the game reports it.

Every failure returns {"error": reason} and is logged; the caller fails the scene visibly. There is no fallback
template.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

SETTING = "Cyrodiil, the Imperial heartland in The Elder Scrolls IV: Oblivion"

_TURNS = {"build": "build", "clash": "clash", "reveal": "reveal", "payoff": "payoff", "breather": "breather",
          "escalate": "build", "rising": "build", "conflict": "clash", "confrontation": "clash", "twist": "reveal",
          "resolve": "payoff", "resolution": "payoff", "rest": "breather", "calm": "breather"}
_STORY_KINDS = ("grudge", "debt", "rivalry", "romance", "friendship", "worry")
# Ordinary words a seed may use. Anything else has to already be in the brief (a name, a role, a faction, a house item).
_GLUE = frozenset("""
a an the of to and or but if in on at for from with by as is are was were be been being this that these those
it its he she they them him his her their we you i me my our your not no nor so than then just already still
while when where who whom which what how why about into over under again further once here there up down out
off own same other such only very can will would should could may might must have has had having do does did
doing say says said saying tell tells told ask asks asked owe owes owed owing insist insists insisted save
saved saving hide hid hidden sleep slept sleeping want wants wanted need needs needed give gives gave take
takes took make makes made keep keeps kept know knows knew think thinks thought see sees saw look looks
looked come comes came go goes went get gets got let lets left back away now today tomorrow yesterday
because until through before after between against during without within another each both few more most
some any every all too also even never always really right well much many one two
""".split())


def ungrounded_words(text: str, facts: str) -> list[str]:
    """Content words in *text* that the game facts do not contain."""
    known = set(re.findall(r"[a-z']+", str(facts or "").lower()))
    out: list[str] = []
    for word in re.findall(r"[a-z']+", str(text or "").lower()):
        if len(word) < 4 or word in _GLUE or word in known or word in out:
            continue
        out.append(word)
    return out
# What only the game may start: deaths, attacks, thefts, disappearances, and Oblivion gates or Daedra.
_BIG_EVENT = re.compile(r"\b(dead|died|dies|death|kill\w*|murder\w*|attack\w*|ambush\w*|stole|stolen|steal\w*|"
                        r"theft|thie(?:f|ves)|disappear\w*|vanish\w*|kidnap\w*|abduct\w*|gate|gates|daedra\w*)\b", re.I)


def _clip(text: Any, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[: max(1, limit - 3)].rstrip() + "..."


def _failed(reason: str) -> dict[str, Any]:
    log.error("[DM DIRECTOR ERROR] The AI DM could not direct this: %s", reason)
    return {"error": reason}


class Cancelled(Exception):
    """The scene this request was for was cancelled and its model stream closed; not a model failure."""


def _parse(raw: str) -> Optional[dict]:
    cleaned = re.sub(r"<(?:thought|think)>.*?</(?:thought|think)>", "", str(raw or ""), flags=re.S | re.I).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I).strip()
    first, last = cleaned.find("{"), cleaned.rfind("}")
    if first == -1 or last <= first:
        return None
    try:
        obj = json.loads(cleaned[first:last + 1])
    except json.JSONDecodeError as exc:
        log.error("[DM DIRECTOR ERROR] the model's JSON does not parse (%s): %r", exc, _clip(cleaned, 160))
        return None
    return obj if isinstance(obj, dict) else None


def _name_match(word: str, names: Sequence[str]) -> str:
    w = " ".join(str(word or "").split()).strip().lower()
    if not w:
        return ""
    exact = [n for n in names if n.casefold() == w.casefold()]
    if exact:
        return exact[0] if len(exact) == 1 else ""
    first = [n for n in names if n.split() and n.casefold().split()[0] == w.casefold()]
    return first[0] if len(first) == 1 else ""


def _person_line(actor: Mapping[str, Any]) -> str:
    nm = str(actor.get("name") or "someone")
    bits = [b for b in (str(actor.get("class") or "").strip(), str(actor.get("race") or "").strip(),
                        str(actor.get("faction") or "").strip()) if b and b.lower() != "none"]
    facs = [str(f).strip() for f in (actor.get("factions") or []) if str(f).strip()]
    goods = [str(g).strip() for g in (actor.get("house_goods") or []) if str(g).strip()]
    bio = _clip(actor.get("bio") or "", 140)
    line = f"- {nm}" + (f" ({', '.join(bits)})" if bits else "") + (f": {bio}" if bio else "")
    if facs:
        line += " Factions, from the game: " + "; ".join(facs) + "."
    if goods:
        line += " In the house, from the game: " + "; ".join(goods) + "."
    return line


def _presence_rule(presence: str, player_line: str) -> str:
    if player_line:
        return "The player just spoke to them: they answer the player directly."
    if presence in ("face", "near"):
        return ("The player is close enough to hear: the speakers talk to each other, and never talk about the player in "
                "the third person.")
    return "The player is out of sight: nobody mentions the player."


def _brief_head(place: str, weather: str, game_time: str, chronicle: Sequence[str]) -> list[str]:
    head = [f"Where (everyone is inside it right now; in the seed, stakes and beat call it 'here', never by name): {place or 'Cyrodiil'}" + (f" | Weather: {weather}" if weather else "")
            + (f" | Time: {game_time}" if game_time else "")]
    recent = [str(c) for c in chronicle if str(c).strip()][:3]
    if recent:
        head.append("Recent chronicle: " + " | ".join(_clip(c, 100) for c in recent))
    return head


def direct_scene(cast: Sequence[Mapping[str, Any]], options: Sequence[Mapping[str, Any]], *,
                 llm_call: Callable[[str, str], str], place: str = "", weather: str = "", game_time: str = "",
                 presence: str = "", player_line: str = "", recent_lines: Sequence[str] = (),
                 chronicle: Sequence[str] = ()) -> dict[str, Any]:
    """Direct one overheard scene. Returns {"choice", "direction", "story", "beat", "turn", "stakes", "pick",
    "kind"} or {"error"}."""
    if not options:
        return _failed("the World Engine gave the DM nothing to choose from")
    names = [str(a.get("name") or "").strip() for a in cast if str(a.get("name") or "").strip()]
    brief = _brief_head(place, weather, game_time, chronicle)
    from .prompts import _PLACE_SITUATIONS
    if str(place or "").lower() in _PLACE_SITUATIONS:
        brief.append(_PLACE_SITUATIONS[str(place).lower()])
    brief += ["Who is here:"] + [_person_line(a) for a in cast]
    # Game-data grounding is the default. Optional external wiki background must
    # be intentionally enabled; never block a scene on network lore by default.
    if os.environ.get("OBLIVION_WIKI_LORE_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
        from .wiki_lore import brief_lines as _wiki_brief
        brief += _wiki_brief("oblivion", names, place)
    if player_line:
        brief.append(f"The player just said to them: \"{_clip(player_line, 200)}\"")
    said = [ln for ln in recent_lines if str(ln).strip()][-6:]
    if said:
        brief.append("Said here recently (never repeat it):\n" + "\n".join(f"  {_clip(s, 140)}" for s in said))
    brief.append("What the world says they could talk about:")
    for i, opt in enumerate(options, 1):
        brief.append(f"{i}. [{opt.get('kind')}] {opt.get('premise')}" + (f" ({opt.get('note')})" if opt.get("note") else ""))
    story_n = next((i for i, o in enumerate(options, 1) if o.get("kind") == "new_story"), 0)
    rivals = options[story_n - 1].get("rivals", ()) if story_n else ()
    kinds = ", ".join(k for k in _STORY_KINDS if k != "rivalry" or rivals)
    story_rule = (f" Option {story_n} starts a NEW small, personal storyline: choose it only when no other option has "
                  "something real at stake. Use the speakers' listed roles, factions, ranks, and items under "
                  "In the house. Never invent a trade, a shared history, an object, a container, a coin, or a past "
                  f"event. Then fill story_kind ({kinds}), story_between (the two names) and story_seed (one sentence "
                  "using only words already written in this brief).") if story_n else ""
    system = (
        f"You are the AI Dungeon Master of a living {SETTING}. You direct the overheard scene below the way a great "
        "tabletop DM runs a table: every scene has a reason to happen and something at stake, and storylines build over "
        "several scenes to a payoff. This is a Rated-M Oblivion: mix everyday Cyrodiilic life (trade, guild dues, the "
        "Elder Council's taxes, temple and chapel, family and neighbours) with the game's dark side, as talk between "
        "adults: lust, affairs and who sleeps with whom; murder, the Dark Brotherhood and the Night Mother; "
        "necromancers and the dead raised; Daedra worship and shrines; skooma, debts and thieves; vampires; grief, "
        "jealousy and revenge. Let people gossip, confess, desire, fear and scheme about these frankly, with real "
        "stakes; let open storylines build (build, clash, "
        "reveal, payoff) and resolve; give a breather after a payoff. Never small talk about how someone's day went. "
        "Build on what these people already know about each other. Use a recorded connection when it matters. "
        "If they share a hardship, let them discuss one ordinary consequence without inventing a backstory. "
        "Keep the same roles and terms if a disagreement continues. A concern can remain unresolved. "
        "Choose a tone that fits the actual situation. Mutual attraction between consenting adults can lead to "
        "frank sexual conversation. Keep it separate from violence. Never sexualize threats, injury or fear. "
        "A witnessed horror can draw graphic recollections, furious accusations or wild gallows humor. "
        "Never invent an incident to intensify a scene. Never repeat what was said here recently.\n"
        f"Choose the option that makes the best scene right now, by its number.{story_rule}\n"
        "Give each person a different reason to care. Keep the chosen question specific. Never turn a landmark into "
        "evidence of trouble or use vague reports, disturbances or general unease as a plot. "
        "A story needs a tangible detail and a choice. A vague trade dispute or an unspecified favor is insufficient. "
        "Nobody has hired guards or solved the problem offstage. Keep story fields empty for existing topics. "
        "Never copy the brief, weather, time or cast list into a story. "
        "Then direct it: stakes (one sentence: what is at stake in this talk), wants (one line per speaker, "
        "\"Name: what they want from this talk\"), turn (build, clash, reveal, payoff or breather), beat (one sentence "
        "under 30 words describing a change in opinion, a question, a refusal or an agreement). "
        "This scene is spoken dialogue. A clash means a verbal disagreement. Keep the stakes proportional "
        "to the topic and relationship. Leave physical actions, injuries and item transfers to the game. "
        "Use indirect speech for wants. A commoner is a resident, not a profession.\n"
        "Use only the facts given. Small personal details are fine. Rumours, desires, fears and schemes are fine; "
        "never state as fact that a death, attack, theft, disappearance, Oblivion gate or quest outcome happened "
        "here unless the facts say so. Sexual content is only between consenting adults: never children, never rape or any sexual violence. " + _presence_rule(presence, player_line) + "\n"
        'Return ONLY JSON: {"pick": 1, "story_kind": "", "story_between": [], "story_seed": "", "stakes": "", '
        '"wants": ["Name: what they want"], "turn": "build", "beat": ""}'
    )
    try:
        raw = llm_call(system, "\n".join(brief))
    except Cancelled:
        raise
    except Exception as exc:
        return _failed(f"the model call failed: {exc or exc.__class__.__name__}")
    parsed = _parse(raw)
    if not parsed:
        return _failed(f"the model returned no usable JSON: {_clip(raw, 160)!r}")
    try:
        pick = int(parsed.get("pick"))
    except (TypeError, ValueError):
        return _failed(f"the model picked no option: {_clip(raw, 160)!r}")
    if not 1 <= pick <= len(options):
        return _failed(f"the model picked option {pick}, but there are {len(options)}")
    opt = options[pick - 1]
    stakes, beat = _clip(parsed.get("stakes") or "", 220), _clip(parsed.get("beat") or "", 240)
    if not stakes or not beat:
        return _failed(f"the model gave no stakes or no beat: {_clip(raw, 160)!r}")
    wants: list[str] = []
    for item in (parsed.get("wants") if isinstance(parsed.get("wants"), list) else []):
        if isinstance(item, Mapping):
            item = f"{item.get('who') or item.get('name') or ''}: {item.get('want') or ''}"
        who, sep, want = str(item).partition(":")
        match = _name_match(who, names)
        if match and sep and want.strip():
            wants.append(f"{match} wants: {_clip(want.strip(), 150)}")
        else:
            log.info("[DM DIRECTOR] left out a want that names nobody in this scene: %r", _clip(item, 100))
    turn_raw = str(parsed.get("turn") or "").strip().lower()
    turn = _TURNS.get(turn_raw, "")
    if turn_raw and not turn:
        log.info("[DM DIRECTOR] left out a turn the DM does not use: %r", turn_raw)
    story = None
    if opt.get("kind") == "new_story":
        kind = str(parsed.get("story_kind") or "").strip().lower()
        seed = _clip(parsed.get("story_seed") or "", 600)
        invented = ungrounded_words(seed, "\n".join(brief))
        # 22:56:16 the seed was a theft ("stole"), and failing the whole scene put
        # "Conversation ended: an error" on screen. Drop that story and keep talking.
        dropped = ""
        if kind not in _STORY_KINDS:
            dropped = f"the DM may not start a {kind!r} storyline"
        elif not seed:
            dropped = "the DM started a storyline without saying what starts it"
        elif _BIG_EVENT.search(seed) or _BIG_EVENT.search(stakes) or _BIG_EVENT.search(beat):
            dropped = f"the storyline seed is a big event, which only the game may start: {seed!r}"
        elif invented:
            dropped = "the storyline names things the game did not list: " + ", ".join(invented)
        between: list[str] = []
        if not dropped:
            if not isinstance(parsed.get("story_between") or [], list):
                dropped = "invalid story cast"
            else:
                between_raw = [str(x) for x in (parsed.get("story_between") or []) if str(x).strip()]
                if not between_raw and len(names) == 2:
                    between_raw = list(names)
                between = [_name_match(b, names) for b in between_raw[:2]]
                if len(between) != 2 or not all(between) or between[0] == between[1]:
                    dropped = f"the storyline must be between two people in this scene, not {between_raw!r}"
                elif kind == "rivalry" and not any({a, b} == set(between) for a, b, _ in rivals):
                    dropped = f"no eligible shared trade for a rivalry between {between!r}"
        if dropped:
            log.info("[DM DIRECTOR] dropped a story the game did not start: %s", dropped)
            fallback = next((o for o in options if o.get("kind") != "new_story"), None)
            if fallback is not None:
                opt = fallback
            else:
                opt = {"kind": "day", "premise": "Talk about what they are doing here."}
            stakes = str(opt.get("premise") or "Talk about what they are doing here.")
            beat = "Stay on that. Do not add an object, a theft, or a past event."
            wants = []
            turn = "build"
        else:
            story = {"kind": kind, "seed": seed, "between": between}
    direction = [f"Stakes: {stakes}"] + wants + ["How it moves" + (f" ({turn})" if turn else "") + f": {beat}"]
    if story or str(opt.get("kind", "")).startswith("thread"):
        # The story already records the participants and terms. Extra free-form
        # stage directions contradicted both the offer and the game state.
        stakes = story["seed"] if story else str(opt.get("premise") or "")
        thread = str(opt.get("kind") or "")
        thread = thread.split(":", 1)[-1] if thread.startswith("thread:") else (story["kind"] if story else "")
        # One clash line for every thread told a feud to argue about a proposal (22:20:01, heated steel
        # spoken as a bargain). The beat has to match the thread that is already on the table.
        beats = {
            "feud": {
                "clash": "Answer the accusation already stated. Do not turn it into a bargain or a new event.",
                "reveal": "Say why that accusation matters to the speaker, using only what the premise already says.",
                "payoff": "Give a clear answer to the accusation. Do not settle it unless the premise says it is settled.",
                "breather": "Answer more calmly, still about the same accusation.",
            },
            "grudge": {
                "clash": "Answer the accusation already stated. Do not turn it into a bargain or a new event.",
                "reveal": "Say why that accusation matters to the speaker, using only what the premise already says.",
                "payoff": "Give a clear answer to the accusation. Do not settle it unless the premise says it is settled.",
                "breather": "Answer more calmly, still about the same accusation.",
            },
            "worry": {
                "clash": "Disagree about the worry already stated. Do not invent a payment, a debt, or a rescue.",
                "reveal": "Say what part of that worry falls on the speaker.",
                "payoff": "Name one next step that is still in the future.",
                "breather": "Answer the worry without solving it.",
            },
            "debt": {
                "clash": "Disagree about the debt already stated. Keep the same amount, the same people, and who owes whom.",
                "reveal": "Say why that debt matters to the speaker.",
                "payoff": "Give a clear answer about that debt. Do not mark it paid unless the premise says it is paid.",
                "breather": "Acknowledge the other person's side of that debt.",
            },
        }.get(thread, {
            "clash": "Disagree about the matter already stated. Do not add a new event.",
            "reveal": "Say why that matter matters to the speaker.",
            "payoff": "Give a clear answer to the matter already stated.",
            "breather": "Acknowledge the other person's concern about that same matter.",
        })
        beat = beats.get(turn, "Stay on the matter already stated. Do not add a bargain, a price, or a new event.")
        direction = [beat]
    if opt.get("kind") == "day":
        # Keep everyday exchanges tied to the selected premise. Free-form staging previously
        # invented physical attacks and objects that never existed in the game.
        stakes = str(opt.get("premise") or "")
        beat = {
            "clash": "Disagree about the proposed solution and explain the cost of each choice.",
            "reveal": "Admit a personal reason for hesitating.",
            "payoff": "Agree on one practical next step.",
            "breather": "Offer reassurance or a little dry humor.",
        }.get(turn, "Ask for advice, then raise a practical objection to the suggestion.")
        direction = [beat]
    if opt.get("kind") == "weather":
        beat = {
            "clash": "Disagree about which time of day makes the work easiest and explain why.",
            "build": "Compare how the conditions affect the same everyday task.",
            "reveal": "Explain one practical reason for a preference about working at this hour.",
            "payoff": "Settle on a practical way to make the work easier.",
        }.get(turn, "Trade opinions about working at this hour and end on a dry observation.")
        stakes = "Comfort or convenience during ordinary work."
        direction = [beat]
    log.info("[DM DIRECTOR] scene: option %d of %d [%s]%s | %s | %s", pick, len(options), opt.get("kind"),
             f", new {story['kind']} storyline: {story['seed']}" if story else "", turn or "-", beat)
    return {"choice": opt.get("topic"), "direction": direction, "story": story, "beat": beat, "turn": turn,
            "stakes": stakes, "pick": pick, "kind": opt.get("kind")}


def direct_remark(speaker: Mapping[str, Any], options: Sequence[Mapping[str, Any]], *,
                  llm_call: Callable[[str, str], str], place: str = "", weather: str = "", game_time: str = "",
                  presence: str = "", recent_remarks: Sequence[str] = (), chronicle: Sequence[str] = ()) -> dict[str, Any]:
    """Direct one solo remark. Returns {"choice", "angle", "pick"} or {"error"}."""
    if not options:
        return _failed("the World Engine gave the DM nothing to choose from for this remark")
    name = str(speaker.get("name") or "someone")
    short = name.split()[0]
    brief = _brief_head(place, weather, game_time, chronicle)[:2] + ["Who speaks:", _person_line(speaker)]
    said = [r for r in recent_remarks if str(r).strip()][-3:]
    if said:
        brief.append("Their last remarks (never repeat them): " + " | ".join(_clip(r, 120) for r in said))
    brief.append("What the world says they could remark on:")
    for i, opt in enumerate(options, 1):
        brief.append(f"{i}. [{opt.get('kind')}] {short} {str(opt.get('instruction') or '').rstrip('.')}")
    system = (
        f"You are the AI Dungeon Master of a living {SETTING}. One person is about to say something aloud on their own. "
        "Choose a different subject from the recent remarks. Follow the selected option closely. Give a private opinion "
        "or a small dilemma, not a description of gestures. A person's job need not explain their tastes. Pick what it "
        "is about (an option number) and give the angle that makes it worth hearing: one sentence under 25 words, "
        "specific to this person and this moment. Use only the facts given; small personal details are fine; never "
        "invent deaths, attacks, thefts, Oblivion gates or quest outcomes. " + _presence_rule(presence, "") + "\n"
        'Return ONLY JSON: {"pick": 1, "angle": ""}'
    )
    try:
        raw = llm_call(system, "\n".join(brief))
    except Cancelled:
        raise
    except Exception as exc:
        return _failed(f"the model call for {name}'s remark failed: {exc or exc.__class__.__name__}")
    parsed = _parse(raw)
    if not parsed:
        return _failed(f"the model returned no usable JSON for {name}'s remark: {_clip(raw, 160)!r}")
    try:
        pick = int(parsed.get("pick"))
    except (TypeError, ValueError):
        return _failed(f"the model picked no option for {name}'s remark: {_clip(raw, 160)!r}")
    if not 1 <= pick <= len(options):
        return _failed(f"the model picked option {pick} for {name}'s remark, but there are {len(options)}")
    angle = _clip(parsed.get("angle") or "", 200)
    if not angle:
        return _failed(f"the model gave no angle for {name}'s remark: {_clip(raw, 160)!r}")
    log.info("[DM DIRECTOR] remark by %s: option %d of %d [%s] | %s", name, pick, len(options),
             options[pick - 1].get("kind"), angle)
    return {"choice": options[pick - 1], "angle": angle, "pick": pick}
