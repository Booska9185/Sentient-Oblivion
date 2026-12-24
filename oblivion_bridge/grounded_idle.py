"""Game-observed grounding for the configured cloud dialogue paths."""
from __future__ import annotations
import json
import re
import sqlite3
from typing import Any
from difflib import SequenceMatcher
from contextlib import closing

def enabled(config):
    return config.model == "nvidia/nemotron-3.5-super-vl:free"

def _own_authored_rows(actor):
    """Only dialogue attached to the attested exact base record; never name-match."""
    if not actor.base:return []
    from . import lore_check,npc_mind
    try:
        path,token=lore_check._current()
        mind=npc_mind.mind()
        if mind is None:return []
        keys=mind._key_for(actor.base)
        if not keys:return []
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro",uri=True)) as con:
            rows=con.execute("select d.topic,d.body,d.place from docs d join links l on l.doc=d.id where l.kind='speaker' AND l.key=?",(keys[0],)).fetchall()
        return rows if lore_check.current_generation()==token else []
    except (ValueError,sqlite3.Error,OSError,AttributeError):
        return []

def authored_service_evidence(actor):
    """Exact attested own dialogue permits a service, not a temporary stock claim."""
    lines=" ".join(str(body) for _,body,_ in _own_authored_rows(actor)).lower()
    out=[]
    if re.search(r"\brent\b.{0,25}\broom\b|\broom\b.{0,30}\brent\b",lines):
        out.append("Authored service: lodging/room rental; current free-room inventory and exact price are unconfirmed.")
        if "head up the stairs" in lines or "upstairs" in lines:
            out.append("Authored rental directions: upstairs; only after an accepted rental, no completed transaction is implied.")
    return out

def authored_dialogue_affordances(world, actor):
    """Positive speaking topics grounded in the NPC's own authored, context-scoped records."""
    rows=_own_authored_rows(actor)
    out=[]
    for topic,body,place in rows:
        low=str(body).casefold()
        if str(topic).casefold()=="greeting" and place and str(place).casefold()==world.cell.name.casefold():
            if "seneschal" in low and "royalty" in low:
                out.append("Same-place authored greeting voice: courtly, gracious seneschal; express hospitality in fresh words, not a claim of nobility.")
            elif "lady-in-waiting" in low and "royalty" in low:
                out.append("Same-place authored greeting voice: courtly, gracious lady-in-waiting; welcome or advise, not authority to rent rooms.")
        if str(topic).casefold()=="imperialcitytopic" and "tiber septim hotel" in low and "luther broad's boarding house" in low:
            out.append("Own authored lodging advice: can recommend Tiber Septim Hotel in Talos Plaza or Luther Broad's Boarding House in Elven Gardens if relevant; hearsay, no current availability.")
    return list(dict.fromkeys(out))

def recent_unique(lines):
    out=[];seen=set()
    for line in lines:
        text=" ".join(str(line or "").split())
        key=text.casefold()
        if text and key not in seen:
            seen.add(key);out.append(text)
    return out

def auto_direction(world, actors):
    """Six distinct role beats, positive choices, no invented prior action."""
    return ("Continue the conversation, no repeated greeting or introduction. "
            "P1: new goal; A1: perspective, question or authored referral; B1: evidence-based answer; "
            "P2: distinct follow-up; A2: different consideration; B2: conditional next choice. "
            "Advance every turn; do not copy earlier words or invent current stock, prior activity, or completed transactions.")

def auto_prompt_addendum(world, actors):
    # This section adds fresh, role-specific routes, rather than repeating the previous lines.
    roles=[]
    for role,actor in zip(("A","B"),actors):
        facts=authored_dialogue_affordances(world,actor)
        if facts: roles.append(f"{role} can use: "+" ".join(facts))
    return ("\nConversation craft: don't copy any seven-word span from earlier remarks or repeat a greeting that already occurred. "
            "Choose a fresh opening, answer the other person, and leave an unresolved choice, not a repeated question. "
            "A character with no verified service authority may refer, ask, disagree, or offer a perspective; only the service owner can discuss its terms. "
            "Never transform a welcome, recorded schedule, or previous dialogue into evidence of completed chores, current inventory, or a recent rush. "
            +"\n"+"\n".join(roles))


def facts(world, actors):
    period=("morning" if 5<=world.game_hour<12 else "afternoon" if 12<=world.game_hour<17 else "evening" if 17<=world.game_hour<22 else "night")
    rows=[f"Location: {world.cell.name}",f"Observed time of day: {period}"]
    if not world.cell.interior and world.weather:
        rows.append(f"Observed outdoor weather: {world.weather}")
    for a in actors:
        rows.append(f"{a.name}: {a.race}; recorded occupation/class: {a.class_name}; factions: {', '.join(a.factions)}.")
        activity=[x for x,v in (("sitting",a.sitting),("sleeping",a.sleeping),("reading",a.reading),("in combat",a.in_combat)) if v]
        if activity: rows.append(f"{a.name} observed activity: {', '.join(activity)}")
        rows.extend(f"{a.name}: {fact}" for fact in authored_service_evidence(a))
        rows.extend(f"{a.name}: {fact}" for fact in authored_dialogue_affordances(world,a))
    return "\n".join(rows)

RULES = ("Use only the supplied observed facts as established reality. Use role-specific positive choices: invite a question, clarify what someone wants, suggest an attested option, or offer conditional terms. Never invent stock, prices, available rooms, meals, "
         "debts, leaks, chores, dinner rushes, recent incidents, weather indoors, travel, guest behavior or ongoing tasks. "
         "Characters can express intentions, wishes, ask questions, make conditional proposals, disagree or express values. "
         "Do not assert past actions, completed transactions or invented problems. Natural dialogue, no narration, no game metadata, no military-clock or hour-number speech. Service evidence permits discussing a service, not claiming confirmed current stock or a completed transaction.")

# A bounded additional gate for known unverified factual claim families, not a general semantic proof.
UNOBSERVED = re.compile(r"\b(?:leak(?:ing|ed|s)?|wet floor|soaked|wiping|mopping|clearing up|clearing away|cleaning up|dinner rush|lunch rush|(?:finished|done) (?:the )?(?:cleaning|serving|washing)|(?:\d+|ten|five|twenty) septims|(?:room|rooms) (?:available|free)|on tap|house tab|cover(?:ing|ed) the cost|(?:patrons?|guests?) (?:will|won't|are) (?:leave|staying|drinking)|rain(?:ing)?|(?:last week|this morning|all evening) I (?:checked|saw|heard))\b", re.I)
def _unsupported_first_person_tavern_claim(text, evidence):
    """Reject the reproduced self-role/authority errors only with one exact grounded speaker.

    A room referral is not rental authority, and a recorded occupation is not property ownership.
    The combined idle-parser evidence may have several speakers; the final per-speaker gate checks each.
    """
    roles = re.findall(r"recorded occupation/class:\s*([^;\n]+);", evidence, re.I)
    if len(roles) != 1:
        return False
    role = roles[0].strip().casefold()
    if re.search(r"\bI\s*(?:am|['’]m)\s+(?:the|an?)\s+(?:publican|innkeeper|tavernkeeper)\b", text, re.I):
        if role not in ("publican", "innkeeper", "tavernkeeper"):
            return True
    if re.search(r"\bI\s+own\s+(?:this|the|our)\s+(?:tavern|inn|hotel)\b", text, re.I):
        if "Authored ownership:" not in evidence:
            return True
    if re.search(r"\bI\s+(?:(?:can|could|would|will)\s+)?rent\s+(?:(?:you|him|her|them)\s+)?(?:(?:the|a|our)\s+)?rooms?\b", text, re.I):
        if "Authored service: lodging/room rental;" not in evidence:
            return True
    return False


def unsupported(text, evidence):
    if _unsupported_first_person_tavern_claim(text, evidence):
        return True
    # Conditional inquiry/offer and subjective intent are not established world facts.
    conditional=bool(re.search(r"\b(?:if|would|could|might|perhaps|whether)\b",text,re.I) or text.rstrip().endswith("?"))
    if re.search(r"\b(?:[a-z]+teen|twenty(?:-one|-two|-three)?|[0-9]{1,2}) hundred hours\b|\b[0-9]{2}:[0-9]{2}\b",text,re.I):
        return True
    if re.search(r"\b(?:behind|at) the bar\b",text,re.I) and not conditional:
        if not re.search(r"observed (?:position|activity):[^.]*bar",evidence,re.I):return True
    if re.search(r"\bupstairs\b|\bup the stairs\b",text,re.I) and not conditional and "Authored rental directions: upstairs" not in evidence:
        return True
    if not conditional and re.search(r"\b(?:room|rooms) (?:available|free|vacant|open)\b|\brooms? (?:are|is) (?:available|free|vacant)\b",text,re.I):
        return True
    return bool(any(not re.search(re.escape(m.group(0)), evidence, re.I) for m in UNOBSERVED.finditer(text)
                    if not (conditional and re.search(r"room|septims",m.group(0),re.I))))

def schema(keys):
    return {"type":"object","properties":{k:{"type":"string"} for k in keys},"required":list(keys),"additionalProperties":False}

_LODGING_TOPIC = re.compile(r"\b(?:rooms|lodging|rent(?:al|ing)?|upstairs|boarding house|hotel|nightly rate|price per night|cost per night)\b|\b(?:a|the|our|your|their|this|that)\s+room\b(?!\s+for\b)",re.I)

def recent_lodging_topic(recent):
    """Known service-thread overlap; the idle hotkey supplies no player request to continue it."""
    return sum(bool(_LODGING_TOPIC.search(str(line))) for line in recent_unique(recent)) >= 2

def listen_direction(world, actors, recent=()):
    """A fresh NPC-to-NPC exchange, never an unsolicited player-service pitch."""
    avoid=recent_lodging_topic(recent)
    courtly=sum(any("courtly" in line for line in authored_dialogue_affordances(world,a)) for a in actors)>=2
    core=("Two present NPCs are speaking TO EACH OTHER, not the player; no player-directed questions, service pitch, or invented personal need. "
          "Give distinct perspectives, a counterpoint, and a practical opinion or modest compromise. Six turns progress one topic; do not invent a shared past.")
    if avoid and courtly:
        return core+" Previous player topic was lodging. Switch to a fresh local choice: courtly formality versus plainspoken courtesy in welcoming people generally. One NPC values gracious ceremony, the other may prefer direct warmth. Discuss the trade-off as opinions, not a report of actual guests. Do not discuss rental rooms, prices, upstairs, lodging recommendations, or any service transaction."
    if avoid:
        return core+" Previous player topic was lodging. Change to a different practical value or choice grounded in the recorded roles and factions, such as courtesy, obligations, or cooperation. Do not discuss rental rooms, prices, upstairs, lodging recommendations, or any service transaction."
    return core+" Choose a concrete question of values or cooperation grounded in the different observed roles or authored voice at this place. No fabricated event or offstage duty."

def prompt(world, actors, turns, bark=False, recent=()):
    keys=tuple(f"T{i+1}" for i in range(len(turns)))
    evidence=facts(world,actors)
    speaker_map="\n".join(f"{k} = {turns[i].name}" for i,k in enumerate(keys))
    direction=("One short passing remark on your observed role or current time of day, expressing a fresh opinion or wish. Avoid repeating the tavern name or greeting just used. If nobody is addressed, speak to yourself without claiming someone is listening."
               if bark else listen_direction(world,actors,recent))
    system=RULES+" Return one strict JSON object of short spoken lines using the exact supplied turn keys, one sentence each."
    prior=recent_unique(recent)[:8]
    avoid_lodging=not bark and recent_lodging_topic(prior)
    prompt_evidence=evidence
    if avoid_lodging:
        # Keep facts for validation, but do not prime a new NPC-only conversation with service offers or copied referrals.
        prompt_evidence="\n".join(line.replace("not authority to rent rooms","not making service commitments")
          for line in evidence.splitlines() if not any(x in line for x in ("Authored service:","Authored rental directions:","Own authored lodging advice:")))
    user=prompt_evidence+"\n"+speaker_map+"\n"+direction+"\nReturn only the object; no additional keys or speaker labels inside values."
    if prior:
        if avoid_lodging:
            user+="\nRecent conversation topic: lodging arrangements and referrals. It is already covered; do NOT restate the wording, destination, prices, or questions. Choose the new NPC-only subject above."
        else:user+="\nRecent words FOR AVOIDANCE ONLY, not facts. Do not repeat a seven-word span or the same opening:\n"+"\n".join(prior)
    return system,user,keys,evidence

def parse(raw,keys,evidence,recent=(),avoid_lodging=False):
    def unique(items):
        out={}
        for k,v in items:
            if k in out: raise ValueError("duplicate role key")
            out[k]=v
        return out
    obj=json.loads(raw,object_pairs_hook=unique)
    if not isinstance(obj,dict) or set(obj)!=set(keys): raise ValueError("incorrect role keys")
    rows=[]
    prior=recent_unique(recent)
    for k in keys:
        v=obj[k]
        if not isinstance(v,str) or not v.strip() or len(v)>260 or any(c in v for c in "[]{}\r\n") or unsupported(v,evidence):
            raise ValueError("unattested or malformed speech")
        if avoid_lodging and _LODGING_TOPIC.search(v):raise ValueError("reopened prior player lodging topic")
        words=tuple(re.findall(r"[\w'-]+",v.casefold()))
        for old in rows+prior:
            ow=tuple(re.findall(r"[\w'-]+",old.casefold()))
            if words==ow:raise ValueError("repeated line")
            if len(words)>=7 and len(ow)>=7:
                if SequenceMatcher(None," ".join(words)," ".join(ow),autojunk=False).ratio()>.84:raise ValueError("near duplicate")
                if set(zip(*(words[j:] for j in range(7))))&set(zip(*(ow[j:] for j in range(7)))):raise ValueError("copied phrase")
        rows.append(v.strip())
    return rows
