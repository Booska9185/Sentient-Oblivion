"""Ported from Skyrim SE skyrim_lore.py. Concrete lore and world-state validation on finished speech.
Uses this game's own lore_*.sqlite; Skyrim-only checks (civil war, holds, inland harbours) run only for Skyrim."""
from __future__ import annotations
import logging as _logging

import json
import os
import re
import sqlite3
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from contextlib import closing
from . import lore_index
# world_adapter is imported where it is used: importing it here ran during package init and failed as a
# circular import, which left save events out of the evidence.

_DB = lore_index.authoritative_path(Path(os.environ["SENTIENT_GAME_ROOT"])) if os.environ.get("SENTIENT_GAME_ROOT") else None
_SKYRIM = False  # this private bridge targets native Oblivion only


def configure(game_root: Path) -> None:
    """Use precisely the library attested by Mind, ignoring duplicate backend data."""
    global _DB
    _DB = lore_index.authoritative_path(game_root)
    _library_cached.cache_clear()
    _fts_cached.cache_clear()


def current_generation() -> int | None:
    return lore_index.attestation_token(_DB) if _DB is not None else None


def _current() -> tuple[Path, int]:
    path = _DB
    token = lore_index.attestation_token(path) if path is not None else None
    if token is None:
        raise ValueError("Oblivion lore evidence is not currently attested")
    return path, token


_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

_ALLOWED_CAPS = set("""
i i'm i'll i've i'd mister mr mrs ms miss sir ma'am madam god gods ok okay yes no hey oh ah well
listen look hah huh hmm see now then sure aye nay thanks thank sorry please what who where when why how
but and so if the a an my your our their his her its this that these those it we you they he she there
here just still maybe north south east west northern southern eastern western
sundas morndas tirdas middas turdas fredas loredas
morning star sun's dawn first seed rain's hand second seed midyear sun's height last seed hearthfire
frostfall sun's dusk evening star
jarl thane legate captain commander general steward housecarl guard guards soldier soldiers watch
divines eight nine talos ysmir shor kyne mara dibella arkay stendarr julianos zenithar akatosh auriel
daedra aedra oblivion sovngarde tamriel skyrim cyrodiil morrowind hammerfell high rock summerset valenwood
elsweyr black marsh atmora solstheim empire imperial imperials stormcloak stormcloaks nord nords breton
bretons redguard redguards dunmer altmer bosmer orsimer orc orcs khajiit argonian argonians dragonborn
companions college thieves guild dark brotherhood greybeards blades forsworn vigilant vigilants dawnguard
you're you've you'll you'd we're we've we'll they're they've it's that's name's he's she's there's here's
what's who's let's don't can't won't didn't isn't ain't
""".split())

_HOLD_CAPITALS = {
    "haafingar": "solitude",
    "eastmarch": "windhelm",
    "the rift": "riften",
    "rift": "riften",
    "the reach": "markarth",
    "reach": "markarth",
    "the pale": "dawnstar",
    "pale": "dawnstar",
    "hjaalmarch": "morthal",
    "whiterun": "whiterun",
    "whiterun hold": "whiterun",
    "falkreath": "falkreath",
    "falkreath hold": "falkreath",
    "winterhold": "winterhold",
}
_CAPITAL_TO_HOLD = {
    "solitude": "Haafingar",
    "haafingar": "Haafingar",
    "windhelm": "Eastmarch",
    "eastmarch": "Eastmarch",
    "riften": "The Rift",
    "the rift": "The Rift",
    "markarth": "The Reach",
    "the reach": "The Reach",
    "dawnstar": "The Pale",
    "the pale": "The Pale",
    "morthal": "Hjaalmarch",
    "hjaalmarch": "Hjaalmarch",
    "whiterun": "Whiterun",
    "whiterun hold": "Whiterun",
    "falkreath": "Falkreath",
    "falkreath hold": "Falkreath",
    "winterhold": "Winterhold",
}

_RACES = {
    "nord", "imperial", "breton", "redguard", "dark elf", "dunmer", "high elf", "altmer",
    "wood elf", "bosmer", "orc", "orsimer", "khajiit", "argonian",
}
_RACE_ALIASES = {
    "dark elf": {"dark elf", "dunmer"},
    "dunmer": {"dark elf", "dunmer"},
    "high elf": {"high elf", "altmer"},
    "altmer": {"high elf", "altmer"},
    "wood elf": {"wood elf", "bosmer"},
    "bosmer": {"wood elf", "bosmer"},
    "orc": {"orc", "orsimer"},
    "orsimer": {"orc", "orsimer"},
}

_HYPOTHETICAL = re.compile(
    r"\b(?:if|what if|suppose|imagine|in case|unless|whether|lest|before any|against any|when a|when the|"
    r"should a|should any|could|would|might|worry about|worried about|afraid of|fear|guard against|"
    r"watch for|keep .* from|prevent|prepared for|ready for|train for|teach .* to|no sign of|never)\b"
)

_INCIDENT_CLAIM = re.compile(
    r"\b(?:was|were|got|has been|have been|just)\s+"
    r"(?:murdered|assassinated|slaughtered|massacred|raided|sacked|burned down|destroyed|kidnapped|abducted|executed)\b"
    r"|\b(?:there was|there's been|we had|they had)\s+(?:a |an )?"
    r"(?:murder|assassination|massacre|raid|siege|uprising|ambush|break-in|prison break|dragon attack)\b"
)


def norm(s: object) -> str:
    return " ".join(re.findall(r"[\w']+", str(s or "").casefold().replace("’", "'").replace("‘", "'"))).strip("'")


def base_actor_name(label: object) -> str:
    return str(label or "").split(" (", 1)[0].split("#", 1)[0].strip()


def forms(name: object) -> set[str]:
    n = norm(name)
    return {n, n.removeprefix("the ")} - {""}


def library():
    path, token = _current()
    result = _library_cached(path, token)
    if _current() != (path, token):
        raise ValueError("Oblivion lore generation changed during evidence read")
    return result


@lru_cache(maxsize=1)
def _library_cached(path: Path, token: int):
    actors = defaultdict(list)
    places = defaultdict(set)
    towns = set()
    relatives = defaultdict(list)
    known_names = set()
    vocab = set()
    names_by_key = {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        has_relations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relations'").fetchone() is not None
        for key, name, race, role, groups, home, town in db.execute(
            "SELECT key,name,race,class,factions,home,town FROM npcs WHERE name<>''"
        ):
            n_norm = norm(name)
            names_by_key[key] = n_norm
            row = (
                key,
                norm(race),
                norm(role),
                [norm(g) for g in json.loads(groups or "[]") if g],
                norm(home),
                norm(town),
            )
            actors[n_norm].append(row)
            known_names.update(forms(name))
            for part in n_norm.split():
                if len(part) >= 3:
                    vocab.add(part)
        for town, name in db.execute("SELECT town,name FROM places"):
            t_norm = norm(town)
            if t_norm:
                towns.add(t_norm)
                known_names.update(forms(town))
            for alias in forms(name):
                places[alias].add(t_norm)
                known_names.add(alias)
        for a, b, kind in (db.execute("SELECT a,b,kind FROM relations WHERE kind<>''") if has_relations else ()):
            if a in names_by_key and b in names_by_key:
                relatives[a].append((kind, names_by_key[b]))
                relatives[b].append((kind, names_by_key[a]))
        for (lname,) in db.execute("SELECT lname FROM names"):
            if lname:
                known_names.update(forms(lname))
        has_keynames = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='keynames'").fetchone()
        for (kname,) in (db.execute("SELECT name FROM keynames WHERE name<>''") if has_keynames else ()):
            known_names.update(forms(kname))   # the game's own items, factions, quests: real names, not inventions
        for (word,) in db.execute("SELECT word FROM vocab"):
            if word:
                vocab.add(str(word).casefold())
    return actors, places, towns, relatives, known_names, vocab, has_relations


def named_race(name: object) -> str:
    """An exact, unique NPC match only. Generic and modded actors keep their normal fallback."""
    key = norm(base_actor_name(name))
    if not key:
        return ""
    try:
        records = library()[0].get(key, ())
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError) as _err:
        _logging.getLogger("oblivion_bridge").warning("[lore_check.py:181] failed: records = library()[0].get(key, ()): %r", _err)
        return ""
    return records[0][1].title() if len(records) == 1 else ""


def _fts_has_phrase(phrase: str) -> bool:
    path, token = _current()
    result = _fts_cached(path, token, phrase)
    if _current() != (path, token):
        raise ValueError("Oblivion lore generation changed during phrase read")
    return result


@lru_cache(maxsize=4096)
def _fts_cached(path: Path, token: int, phrase: str) -> bool:
    clean = re.sub(r"[^\w\s']", " ", phrase.casefold()).strip()
    if not clean:
        return True
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT 1 FROM docs_fts WHERE docs_fts MATCH ? LIMIT 1", (f'"{clean}"',)).fetchone()
            return row is not None
    except sqlite3.Error as exc:
        # Not a fallback answer: the check could not run, so it is an error the caller sees.
        _logging.getLogger("oblivion_bridge").error("[lore_check] lore search failed for %r: %s", clean, exc)
        raise


def _known_proper_name(phrase: str, dynamic_vocab: set[str], known_names: set[str], vocab: set[str]) -> bool:
    low = norm(phrase)
    if not low or low in _ALLOWED_CAPS or low in dynamic_vocab or low in known_names:
        return True
    words = low.split()
    if all(w in _ALLOWED_CAPS or w in dynamic_vocab or w in vocab for w in words):
        if len(words) == 1:
            return True
        # Two+ capitalized words whose tokens all exist in Skyrim vocab: verify phrase or sub-name if it looks like a proper title.
        if any(w in known_names or w in dynamic_vocab for w in words):
            return True
    if len(words) == 1:
        return low in vocab
    return _fts_has_phrase(low)


def _invented_proper_nouns(raw: str, dynamic_vocab: set[str], known_names: set[str], vocab: set[str]) -> list[str]:
    invented = []
    for m in re.finditer(
        r"(?<![\w'\-])((?:[A-Z][\w'\-]*)(?:\s+(?:of|the|in|at|on|de|of the)?\s*(?:[a-z]{1,3}-)?[A-Z][\w'\-]*)*)",
        raw,
    ):
        phrase = m.group(1).strip()
        start = m.start(1)
        before = raw[:start].rstrip()
        sentence_start = not before or before[-1] in ".!?\"'“”"
        parts = phrase.split()
        if sentence_start and len(parts) == 1:
            continue
        while parts and parts[0].casefold().rstrip("'s") in _ALLOWED_CAPS:
            parts = parts[1:]
        if not parts or not parts[0][0].isupper():
            continue
        cleaned = re.sub(r"(?:'s|’s)$", "", " ".join(parts)).strip()
        if len(cleaned) < 3:
            continue
        if not _known_proper_name(cleaned, dynamic_vocab, known_names, vocab):
            if sentence_start and len(parts) > 1:
                rest = re.sub(r"(?:'s|’s)$", "", " ".join(parts[1:])).strip()
                if rest and _known_proper_name(rest, dynamic_vocab, known_names, vocab):
                    continue
            invented.append(cleaned)
    return invented


def same_actor(label: object, name: object) -> bool:
    return norm(label) == norm(name) or norm(base_actor_name(label)) == norm(base_actor_name(name))


def proof(world_id: str, request: dict, speaker: str, place: str):
    actors, places, towns, relatives, known_names, vocab, has_relations = library()
    player = request.get("player_data") if isinstance(request.get("player_data"), dict) else {}
    cell = str(request.get("active_cell") or player.get("cell") or place or "").split(",")[0].split(" (")[0].strip()

    dynamic_vocab: set[str] = set()
    for item_name in (speaker, base_actor_name(speaker), cell, player.get("name") or request.get("player_name") or ""):
        for f in forms(item_name):
            dynamic_vocab.add(f)
            dynamic_vocab.update(f.split())

    hold_owners: dict[str, str] = {}
    raw_holds = request.get("hold_ownership") or player.get("hold_ownership") or {}
    if isinstance(raw_holds, dict):
        for h, side in raw_holds.items():
            if side in ("Imperial", "Stormcloak"):
                hold_owners[str(h)] = side

    cw_over = False
    cw_winner = str(request.get("civil_war_side") or player.get("civil_war_side") or "")
    quest_states: dict[str, str] = {}
    raw_quests = request.get("quest_progress") or player.get("quest_progress") or ()
    if isinstance(raw_quests, list):
        for q in raw_quests:
            if not isinstance(q, dict):
                continue
            qname = norm(q.get("name"))
            status = str(q.get("status") or "").lower()
            if qname and status:
                quest_states[qname] = status
                dynamic_vocab.add(qname)
            if str(q.get("editor_id") or "").casefold() == "cwobj" and (status == "completed" or q.get("stage") == 255):
                cw_over = True

    living: dict[str, bool] = {}
    live_actor: dict = {}
    entities = list(request.get("nearby_entities") or [])
    if isinstance(request.get("target_data"), dict):
        entities.append(request["target_data"])
    if isinstance(request.get("participants"), list):
        entities.extend(p for p in request["participants"] if isinstance(p, dict))
    if isinstance(request.get("candidate_groups"), list):  # nearby scenes name their cast here, not in participants
        for group in request["candidate_groups"]:
            if isinstance(group, list):
                entities.extend(p for p in group if isinstance(p, dict))
    for e in entities:
        if not isinstance(e, dict):
            continue
        raw_ename = e.get("name") or ""
        for candidate in {norm(raw_ename), norm(base_actor_name(raw_ename))} - {""}:
            dynamic_vocab.add(candidate)
            dynamic_vocab.update(candidate.split())
            dead = e.get("dead", e.get("is_dead", e.get("isDead")))
            if isinstance(dead, (bool, int)):
                living[candidate] = not bool(dead)
        if same_actor(speaker, raw_ename):
            live_actor = e

    event_deaths: set[str] = set()
    event_kinds: set[str] = set()
    event_actors: set[str] = set()
    from . import world_adapter
    engine = None
    try:
        engine = world_adapter.engine()
    except world_adapter.we.WorldEngineError as exc:
        print(f"[LORE CHECK ERROR] World Engine unavailable, save events not used for this line: {exc}")
    if engine:
        with engine._lock:
            current = engine._worlds.get(world_id)
            events = tuple(current.facts.values()) if current else ()
        for f in events:
            a, b = norm(base_actor_name(f.who)), norm(base_actor_name(f.whom))
            if f.kind:
                event_kinds.add(str(f.kind).lower())
            for person in (a, b):
                if person:
                    event_actors.add(person)
                    dynamic_vocab.add(person)
            if f.kind in ("death", "killed") and a and living.get(a) is not True:
                event_deaths.add(a)

    who = norm(base_actor_name(speaker))
    rows = actors.get(who, ())
    speaker_record = rows[0] if len(rows) == 1 else None
    speaker_race = norm(live_actor.get("race")) or (speaker_record[1] if speaker_record else "")
    speaker_role = norm(live_actor.get("class") or live_actor.get("role")) or (speaker_record[2] if speaker_record else "")

    return {
        "actors": actors,
        "places": places,
        "towns": towns,
        "relatives": relatives,
        "has_relations": has_relations,
        "known_names": known_names,
        "vocab": vocab,
        "dynamic_vocab": dynamic_vocab,
        "hold_owners": hold_owners,
        "cw_over": cw_over,
        "cw_winner": cw_winner,
        "quest_states": quest_states,
        "living": living,
        "event_deaths": event_deaths,
        "event_kinds": event_kinds,
        "event_actors": event_actors,
        "speaker_record": speaker_record,
        "speaker_race": speaker_race,
        "speaker_role": speaker_role,
        "who": who,
    }


def _race_matches(claimed: str, actual: str) -> bool:
    if not actual:
        return True
    allowed = _RACE_ALIASES.get(actual, {actual})
    return claimed in allowed


def verdict(raw: str, speaker: str, ev: dict) -> str:
    s = norm(raw)
    if not s:
        return "empty"

    # 1. Invented proper nouns (fake landmarks, fake NPC names, fake factions/orders not in Skyrim or live scene).
    bad_names = _invented_proper_nouns(raw, ev["dynamic_vocab"], ev["known_names"], ev["vocab"])
    if bad_names:
        return f"invented proper name ({bad_names[0]})"

    # 2. Explicit landmark-to-town misplacement ("Dragonsreach is in Riften", "The Blue Palace stands in Whiterun").
    loc = re.search(
        r"\b(?:the )?([a-z0-9' ]{4,35}?) (?:is|lies|stands|sits|can be found|is located) (?:in|inside|at) (?:the )?([a-z0-9' ]{3,30})\b",
        s,
    )
    if loc:
        site, area = loc.group(1).strip(), loc.group(2).strip()
        if site in ev["places"] and area in ev["towns"]:
            owners = ev["places"][site]
            if owners and area not in owners:
                return f"wrong location ({site} is not in {area})"

    # 3. Civil War & Hold ownership contradictions against live save state (Skyrim only).
    if not _SKYRIM:
        pass
    elif re.search(r"\bcivil war (?:is over|has ended|ended)\b|\bwon the civil war\b", s) and not ev["cw_over"]:
        return "civil war is not over in save"
    winner_m = _SKYRIM and re.search(r"\b(imperial|stormcloak)s? won the (?:civil )?war\b", s)
    if winner_m:
        claimed_side = winner_m.group(1).capitalize()
        if not ev["cw_over"] or (ev["cw_winner"] in ("Imperial", "Stormcloak") and ev["cw_winner"] != claimed_side):
            return "civil war victor mismatch"

    hold_m = re.search(
        r"\b(?:the )?(imperial|stormcloak)s? (?:now )?(?:control|hold|rule|took|captured|conquered) ([a-z' ]{4,20})\b"
        r"|\b([a-z' ]{4,20}) (?:is under|fell to|belongs to) (?:the )?(imperial|stormcloak)\b",
        s,
    )
    if _SKYRIM and hold_m and ev["hold_owners"]:
        side_raw = (hold_m.group(1) or hold_m.group(4) or "").capitalize()
        area_raw = (hold_m.group(2) or hold_m.group(3) or "").strip()
        for area_key, hold_name in _CAPITAL_TO_HOLD.items():
            if area_raw == area_key or area_raw.startswith(area_key + " "):
                actual_owner = ev["hold_owners"].get(hold_name)
                if actual_owner and actual_owner != side_raw:
                    return f"hold ownership mismatch ({hold_name} is {actual_owner})"
                break

    # 4. Live NPC alive/dead contradictions and unverified named-NPC death claims.
    dead_m = re.search(
        r"\b([a-z][a-z'\-]+(?: [a-z][a-z'\-]+){0,2}) (?:is dead|died|was killed|was murdered|was slain|has died|fell in battle)\b",
        s,
    )
    if dead_m and not _HYPOTHETICAL.search(s):
        subj = dead_m.group(1).strip()
        if subj not in {"he", "she", "it", "they", "someone", "nobody", "no one", "everyone", "who", "that", "this"}:
            if ev["living"].get(subj) is True:
                return f"live actor {subj} is alive"
            if subj in ev["actors"] and subj not in ev["event_deaths"] and ev["living"].get(subj) is not False:
                return f"unverified death of known NPC ({subj})"

    alive_m = re.search(r"\b([a-z][a-z'\-]+(?: [a-z][a-z'\-]+){0,2}) is (?:still )?alive\b", s)
    if alive_m and not _HYPOTHETICAL.search(s):
        subj = alive_m.group(1).strip()
        if ev["living"].get(subj) is False or subj in ev["event_deaths"]:
            return f"actor {subj} is dead in save"

    # 5. Speaker identity & family relationship contradictions against NPC record.
    race_m = re.search(r"\bi(?:'m| am) (?:a |an )?(nord|imperial|breton|redguard|dark elf|dunmer|high elf|altmer|wood elf|bosmer|orc|orsimer|khajiit|argonian)\b", s)
    if race_m and ev["speaker_race"]:
        if not _race_matches(race_m.group(1), ev["speaker_race"]):
            return f"speaker race mismatch ({race_m.group(1)} vs {ev['speaker_race']})"

    rec = ev["speaker_record"]
    if rec and ev.get("has_relations"):
        key, _race, _role, _groups, home, base_town = rec
        known_rels = ev["relatives"].get(key, ())
        rel_names_by_bucket: dict[str, set[str]] = defaultdict(set)
        for kind, other in known_rels:
            if kind == "spouse":
                rel_names_by_bucket["spouse"].add(other)
            elif kind == "siblings":
                rel_names_by_bucket["sibling"].add(other)
            elif kind == "parent child":
                rel_names_by_bucket["parent_child"].add(other)
            elif kind == "cousins":
                rel_names_by_bucket["cousin"].add(other)

        # Named family claim: "My wife Ysolda", "Sven is my son", "My brother Ulfberth"
        named_rel = re.search(
            r"\bmy (wife|husband|spouse|brother|sister|sibling|son|daughter|child|mother|father|parent|cousin) ([a-z][a-z'\-]+(?: [a-z][a-z'\-]+)?)\b"
            r"|\b([a-z][a-z'\-]+(?: [a-z][a-z'\-]+)?) is my (wife|husband|spouse|brother|sister|sibling|son|daughter|child|mother|father|parent|cousin)\b",
            s,
        )
        if named_rel:
            term = named_rel.group(1) or named_rel.group(4)
            other_raw = (named_rel.group(2) or named_rel.group(3) or "").strip()
            bucket = (
                "spouse" if term in ("wife", "husband", "spouse")
                else "sibling" if term in ("brother", "sister", "sibling")
                else "cousin" if term == "cousin"
                else "parent_child"
            )
            allowed_rel = rel_names_by_bucket.get(bucket, set())
            if other_raw in ev["actors"] or not allowed_rel:
                if not any(other_raw == r or other_raw in r.split() for r in allowed_rel):
                    return f"unverified family relation ({term}: {other_raw})"

        # Unnamed spouse/child claim by a unique named NPC who has no spouse/child record in Skyrim.
        if re.search(r"\bmy (?:wife|husband|spouse)\b", s) and not rel_names_by_bucket.get("spouse"):
            return "speaker has no spouse record"
        if re.search(r"\bmy (?:son|daughter|children)\b", s) and not rel_names_by_bucket.get("parent_child"):
            return "speaker has no child record"

        # Wrong home town claim for a unique named NPC ("I live in Riften" when base_town is Whiterun).
        home_m = re.search(r"\bi (?:live|reside) in ([a-z' ]{4,25})\b|\b([a-z' ]{4,25}) is my home\b", s)
        if home_m and (base_town or home):
            claimed_home = (home_m.group(1) or home_m.group(2) or "").strip()
            if claimed_home in ev["towns"] and base_town and claimed_home != base_town:
                return f"speaker home town mismatch ({claimed_home} vs {base_town})"

    # 6. Invented concrete disasters/attacks/murders presented as accomplished local facts without save events.
    if _INCIDENT_CLAIM.search(s) and not _HYPOTHETICAL.search(s) and not raw.rstrip().endswith("?"):
        if not ({"killed", "death", "fight", "monster", "arrest", "theft"} & ev["event_kinds"]):
            return "invented major incident not in save events"

    return ""


def validate(text: str, speaker: str, world_id: str, request: dict | None, place: str = "") -> str:
    if not text:
        return ""
    request = request or {}
    cell = request.get("active_cell") or (request.get("player_data") or {}).get("cell") or place
    try:
        evidence = proof(world_id, request, speaker, str(cell or ""))
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
        print(f"[DM LORE ERROR] fact check could not read its evidence: {exc!r}; the line is not spoken")
        raise RuntimeError(f"Sentient fact check failed: {exc}") from exc
    result = []
    for raw in _SPLIT.split(text.strip()):
        raw = raw.strip()
        if not raw:
            continue
        reason = verdict(raw, speaker, evidence)
        if reason:
            print(f"[DM LORE] {speaker}: {reason}: {raw[:160]!r}")
        else:
            result.append(raw)
    return " ".join(result)
