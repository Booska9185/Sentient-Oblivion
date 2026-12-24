"""The script runs the scene. The model only speaks the words.

One copy for every game. A rumor moves only when two people share a place.
A speaker's subject is the last line said to them, then a fact they have not
just used, then the work they are doing right now.
"""
from __future__ import annotations

LAW = (
    "Name only people and places given here. Deaths, attacks, arrivals, prices, debts and quest outcomes "
    "only if they are written in this prompt. Do not invent them. "
    "Speak in one to three short sentences, in this world's own voice. "
    "Do not repeat a sentence anyone just said, including your own. Never say your own name, and never start the words with someone else's name and a colon. "
    "Answer the line just spoken to you. Do not recite another person's earlier line. "
    "The person who was spoken to answers first. Anyone else here may answer only after that."
)

# (world, name) -> facts they can pass on
_KNOWN: dict[tuple[str, str], list[str]] = {}
_RECENT: dict[tuple[str, str], str] = {}


def scene_lines(world: str, names: list[str], where: str, roles: list[str]) -> list[str]:
    """Record who is together, spread what they already know, and name each speaker's subject."""
    key = str(world or where or "here")
    place = str(where or "here")
    people = []
    for name, role in zip(names, roles):
        who = str(name or "").strip()
        if not who:
            continue
        doing = str(role or "").strip()
        people.append((who, doing))
    if not people:
        return []
    _spread(key, people, place)
    lines = [
        "SCRIPT: you are speaking a scene the game already decided. "
        "Subject order for each person: answer the line just said to you; otherwise one fact listed for you "
        "that you have not just said; otherwise the work you are doing right now. Then stop.",
        "A listed fact may be used. An unlisted death, price, debt, name or place may not.",
    ]
    for who, doing in people:
        known = _KNOWN.get((key, who), [])
        recent = _RECENT.get((key, who), "")
        fresh = [fact for fact in known if fact != recent and not str(fact).startswith("Seen at ")]
        subject = fresh[0] if fresh else (f"You are {doing} right now." if doing else f"You are here at {place}.")
        _RECENT[(key, who)] = subject
        heard = "; ".join(fresh[1:4])
        line = f"- {who} speaks about: {subject}"
        if heard:
            line += f" Also known here: {heard}."
        if doing:
            line += f" Faction and work: {doing}."
        lines.append(line)
    if len(people) > 1:
        first = people[0][0]
        rest = ", ".join(who for who, _doing in people[1:])
        lines.append(f"{first} answers first. In earshot after that: {rest}.")
    return lines


def _spread(world: str, people: list[tuple[str, str]], place: str) -> None:
    """Everyone in this place learns the facts the others already carry."""
    carried: list[str] = []
    for who, doing in people:
        bucket = _KNOWN.setdefault((world, who), [])
        seed = f"Seen at {place}: {who}" + (f" is {doing}." if doing else ".")
        if seed not in bucket:
            bucket.append(seed)
        carried.extend(bucket)
    for who, _doing in people:
        bucket = _KNOWN.setdefault((world, who), [])
        for fact in carried:
            if fact not in bucket:
                bucket.append(fact)
        del bucket[:-12]
