"""Situation-gated Cyrodiil prompt builders with strict token/character budgets.

Keeps one stable shared system-prompt prefix for llama-server KV-cache reuse,
never leaks hidden player identity when awareness is ``heard-unseen`` or
``recently-detected``, and gates RPG action micro-tags strictly on scene state.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from .cyrodiil_tracking import (
    SettingProfile,
    compare_armour,
    describe_actor_activity,
    describe_actor_gear,
    describe_ago,
    describe_date_note,
    describe_player_seen,
    describe_standing,
    expertise_note,
)
from .dm_director import disposition_tier, role_agenda, time_of_day_label
from .hearing import Hearer, RECENT, SEES, UNSEEN
from .lore import CanonIndex, WorldKnowledgeState, setting_descriptor
from .models import Actor, World

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; see npc_mind.py) ---
try:
    from . import npc_mind as _npc_mind
except Exception:  # without the engine the prompt is built exactly as before
    _npc_mind = None


def _npc_mind_npc(actor: Actor, world: World):
    m = _npc_mind.mind() if _npc_mind else None
    if m is None:
        return None, None
    target = {"race": actor.race, "class": actor.class_name, "factions": list(actor.factions),
              "disposition": actor.disposition, "gender": actor.sex}
    env = {"game_hour": world.game_hour, "weather": world.weather}
    npc = _npc_mind.safe(m.resolve, actor.base or actor.ref, actor.name, target, world.cell.name, actor.creature, env)
    return (m, npc) if npc is not None else (None, None)


def _npc_mind_system(sections: list[str], primary: Hearer, world: World, chronicle: list[dict[str, Any]]) -> list[str]:
    """The standard after the shared prefix; sheet, voice, day, knowledge, news and 'already said' after the scene."""
    m, npc = _npc_mind_npc(primary.actor, world)
    if m is None:
        return sections

    def build() -> list[str]:
        m.sync_events_placed((str(c.get("summary") or ""), str(c.get("location") or world.cell.name)) for c in chronicle or [])
        sec = m.prompt_sections(npc, {})
        out = [sections[0], "\n".join(sec["standard"])] + list(sections[1:])
        if sec.get("gossip"):
            out = [s for s in out if not s.startswith("Recent local happenings:")]
        for key in ("identity", "knowledge", "gossip", "avoid"):
            if sec.get(key):
                out.append("\n".join(sec[key]))
        m.begin(npc, "\n\n".join(out))
        return out

    return _npc_mind.safe(build, default=sections)


def _npc_mind_turn(primary: Hearer, world: World, text: str) -> list[str]:
    m, npc = _npc_mind_npc(primary.actor, world)
    if m is None:
        return []
    facts = _npc_mind.safe(m.turn_knowledge, npc, text, default=[]) or []
    return [f.lstrip("- ").strip() for f in facts]
# --- end npc-engine ---

DEFAULT_SYSTEM_PREFIX = (
    "You voice living NPCs in Cyrodiil during The Elder Scrolls IV: Oblivion (3E 433). "
    "Stay completely in character using grounded Tamrielic speech, short natural spoken sentences, "
    "and zero meta commentary. Never mention AI, prompts, models, FormIDs, game menus, files, or rules. "
    "Never use stage directions, asterisks, parentheses, or markdown. "
    "Never write lines spoken by the player. Prefix every spoken line with 'Name: '."
)

DIALOGUE_GROUNDING = (
    "Let each speaker's trade, loyalties, and temperament shape their words. Use observations, memories, and lore "
    "the speaker could know. If a route, item, or quest detail is uncertain, say so in character. Treat rumor as rumor."
)

MICRO_TAG_GUIDE = (
    "Optional trailing engine tags (append at most one or two at the very end of your spoken line ONLY when "
    "genuinely earned by the conversation; never narrate tags aloud): "
    "[DISP:+5] or [DISP:-10] (disposition shift -50..+50), "
    "[GIVE:item_or_gold count] (offer an item or septims to the player), "
    "[REQUEST:item_or_gold count] (ask the player to hand over an item or septims), "
    "[AI:FOLLOW] / [AI:STOP_FOLLOW] / [AI:FLEE] / [AI:COMBAT] / [AI:STOP_COMBAT], "
    "[CRIME:40] (guards/witnesses reporting a clear crime), "
    "[NOTE:Title|Short note text], [SPELL:SpellName], "
    "[FACTION_JOIN:FactionName], [FACTION_PROMOTE:FactionName], "
    "[QUEST:Short Title|Clear objective], [QUEST_COMPLETE:Short Title]."
)


def _with_setting_context(text: str) -> str:
    """Keep direct prompt-builder callers anchored to Oblivion/Cyrodiil."""
    clean = str(text or "").strip()
    descriptor = setting_descriptor()
    if descriptor in clean:
        return clean
    return f"{descriptor}\n\n{clean}" if clean else descriptor


def load_system_prefix(prompt_path: Path | None, world_knowledge: WorldKnowledgeState | None = None) -> str:
    """Build the stable shared system prompt prefix, applying world_knowledge.txt rules."""
    base = DEFAULT_SYSTEM_PREFIX
    if prompt_path and prompt_path.is_file():
        try:
            custom = prompt_path.read_text(encoding="utf-8", errors="replace").strip()
            if custom:
                base = custom
        except OSError:
            pass
    if world_knowledge and world_knowledge.enabled and world_knowledge.text:
        if world_knowledge.mode == "replace":
            base = f"{DEFAULT_SYSTEM_PREFIX}\n\nWorld Truth:\n{world_knowledge.text[:1400]}"
        else:
            base = f"{base}\n\nWorld Truth:\n{world_knowledge.text[:1200]}"
    return _with_setting_context(base)


def _format_memories(
    recent_rows: list[dict[str, Any]],
    permanent_rows: list[dict[str, Any]],
    *,
    now_days: float | None = None,
    budget: int = 700,
) -> str:
    parts: list[str] = []
    if permanent_rows:
        perm_items: list[str] = []
        for r in permanent_rows[:4]:
            summ = str(r.get("summary", ""))[:140]
            if not summ:
                continue
            ago = describe_ago(now_days, float(r["game_days"])) if r.get("game_days") else ""
            perm_items.append(f"({ago}) {summ}" if ago else summ)
        if perm_items:
            parts.append("Key memories: " + "; ".join(perm_items))
    if recent_rows:
        lines: list[str] = []
        for row in recent_rows[-5:]:
            kind = row.get("kind", "")
            speaker = row.get("speaker", "Someone")
            txt = row.get("text")
            ago = ""
            if now_days is not None and row.get("game_days"):
                raw_ago = describe_ago(now_days, float(row["game_days"]))
                if raw_ago and raw_ago != "just a little while ago":
                    ago = f" [{raw_ago}]"
            if kind == "overheard" and not txt:
                lines.append("(heard muffled voices nearby)")
            elif txt:
                tag = " (unseen)" if kind == "heard-unseen" else ""
                lines.append(f"{speaker}{tag}{ago}: {str(txt)[:110]}")
        if lines:
            parts.append("Recent exchange: " + " | ".join(lines))
        vanilla_recent = [r for r in recent_rows[-5:] if r.get("kind") == "vanilla_dialog" and r.get("text")]
        if vanilla_recent:
            parts.append(
                "Note on your recent dialogue-window words: You said those lines yourself and meant them "
                "firsthand; follow on from them naturally if asked."
            )
    out = "\n".join(parts)
    return out[:budget]


def format_evolving_bio(state: dict[str, Any] | None, *, max_chars: int = 760) -> str:
    """Turn a structured NPC profile into compact dialogue context."""
    if not state:
        return ""
    profile = state.get("profile") if isinstance(state.get("profile"), dict) else {}
    parts: list[str] = []
    rendered = str(state.get("rendered_bio") or "").strip()
    if rendered:
        parts.append(rendered)
    labels = (
        ("Temperament", "temperament"),
        ("Values", "values"),
        ("Current goals", "current_goals"),
        ("Pressure", "current_pressure"),
        ("Fears", "fears"),
        ("Voice", "voice"),
        ("Arc", "arc"),
    )
    for label, key in labels:
        value = profile.get(key)
        if isinstance(value, list):
            value = ", ".join(str(item).strip() for item in value[:4] if str(item).strip())
        value = str(value or "").strip()
        if value:
            parts.append(f"{label}: {value}")
    return " ".join(parts)[:max_chars]


def _awareness_instruction(hearer: Hearer, world: World, wary: bool) -> str:
    if hearer.awareness == SEES:
        details: list[str] = [f"You clearly see {world.player.name}"]
        if world.player.race or world.player.sex:
            ident = " ".join(x for x in (world.player.race, world.player.sex) if x)
            details.append(f"({ident})")
        if world.player.sneaking:
            details.append("crouching nearby")
        if world.player.weapon_out and not world.player.in_combat:
            w = world.player.equipped_weapon or "weapon"
            details.append(f"with their {w} drawn")
        elif world.player.fists_out and not world.player.in_combat:
            details.append("with bare fists raised (no weapon)")
        if world.player.bounty > 0 and hearer.actor.guard:
            details.append(f"who has a {world.player.bounty}-gold bounty")
        return " ".join(details) + "."
    if hearer.awareness == RECENT:
        return (
            "You noticed someone nearby moments ago, but they have stepped out of sight or into cover. "
            "Be cautious, address them only as 'you' or 'stranger', and do not describe their appearance or bounty."
        )
    if hearer.awareness == UNSEEN:
        extra = " You are already on edge." if wary else ""
        guard_note = " Challenge them to step into the open." if hearer.actor.guard else ""
        return (
            "You hear a disembodied voice nearby, but CANNOT SEE who spoke! "
            "NEVER name the speaker, NEVER describe their face, gear, race, or bounty; react with surprise or suspicion."
            + guard_note
            + extra
        )
    return "You only caught muffled voices."


def _actor_dossier(
    actor: Actor,
    *,
    canon: dict[str, Any] | None,
    bio_text: str = "",
    relationship_delta: int = 0,
    permanent_memories: list[dict[str, Any]] | None = None,
    recent_memories: list[dict[str, Any]] | None = None,
    setting_profile: SettingProfile | None = None,
    now_days: float | None = None,
    game_hour: float | None = None,
    include_activity: bool = True,
) -> str:
    effective_disp = max(0, min(100, actor.disposition + relationship_delta))
    tier, tier_hint = disposition_tier(effective_disp)
    agenda = role_agenda(actor, canon)
    lines = [f"NPC: {actor.name} ({actor.race or 'Imperial'} {actor.sex or 'person'})"]
    if canon:
        card = CanonIndex.format_card(canon, max_chars=260)
        if card:
            lines.append(f"Canon: {card}")
    if bio_text:
        lines.append(f"Bio: {bio_text[:280]}")
    if setting_profile is not None:
        rnote = setting_profile.race_note(actor.race)
        if rnote:
            lines.append(f"Voice/speech manner: {rnote[:220]}")
        enote = expertise_note(actor, setting_profile.expertise, canon)
        if enote:
            lines.append(f"Knowledge bounds: {enote[:280]}")
    lines.append(f"Disposition: {effective_disp}/100 ({tier} - {tier_hint})")
    lines.append(f"Agenda: {agenda}")
    if include_activity:
        act_line = describe_actor_activity(actor, game_hour=game_hour)
        if act_line:
            lines.append(act_line)
    gear_line = describe_actor_gear(actor)
    if gear_line:
        lines.append(gear_line)
    elif actor.equipment:
        lines.append("Wearing/carrying: " + ", ".join(actor.equipment[:6]))
    if actor.follower:
        lines.append("Status: Traveling companion of the player.")
    if actor.in_combat:
        lines.append("Status: Currently in combat! Reply in ONE urgent sentence.")
    mem = _format_memories(recent_memories or [], permanent_memories or [], now_days=now_days, budget=480)
    if mem:
        lines.append(mem)
    return "\n".join(lines)


def build_player_system(
    *,
    base_prefix: str,
    actions_enabled: bool,
    primary: Hearer,
    secondary: list[Hearer],
    world: World,
    canon_map: dict[str, dict[str, Any] | None],
    bio_map: dict[str, str],
    rel_map: dict[str, int],
    perm_map: dict[str, list[dict[str, Any]]],
    recent_map: dict[str, list[dict[str, Any]]],
    active_quests: list[dict[str, Any]],
    chronicle: list[dict[str, Any]],
    legend: list[dict[str, Any]],
    setting_profile: SettingProfile | None = None,
    location_desc: str = "",
    world_facts: list[str] | None = None,
    world_event_facts: list[str] | None = None,
    dm_note: str = "",
) -> str:
    """Build the immutable per-scene system prompt so llama-server reuses the KV cache."""
    sections = [_with_setting_context(base_prefix), DIALOGUE_GROUNDING]
    if actions_enabled:
        sections.append(MICRO_TAG_GUIDE)
    tod = time_of_day_label(world.game_hour)
    loc = world.cell.name or "Cyrodiil"
    weather_bit = f", weather: {world.weather}" if world.weather and not world.cell.interior else ""
    date_note = describe_date_note(world, setting_profile) if setting_profile else ""
    where_line = location_desc or f"{loc} ({'interior' if world.cell.interior else 'outdoors'})"
    scene_bits = f"Scene: {where_line} Time: {tod}{weather_bit}."
    if date_note:
        scene_bits += f" {date_note}"
    sections.append(scene_bits)
    if dm_note:
        sections.append(f"DM Scene Direction: {dm_note[:320]}")
    if primary.awareness == SEES:
        seen_bits = describe_player_seen(world.player)
        if world.player.factions:
            seen_bits.append("Known affiliations: " + ", ".join(world.player.factions[:4]))
        if setting_profile is not None:
            standing = describe_standing(
                primary.actor, world, setting_profile, canon_map.get(primary.actor.ref)
            )
            seen_bits.extend(standing)
        armour_note = compare_armour(primary.actor, world.player)
        if armour_note:
            seen_bits.append(armour_note)
        if seen_bits:
            sections.append(f"What you observe about {world.player.name}: " + " ".join(seen_bits))

    sections.append(
        _actor_dossier(
            primary.actor,
            canon=canon_map.get(primary.actor.ref),
            bio_text=bio_map.get(primary.actor.ref, ""),
            relationship_delta=rel_map.get(primary.actor.ref, 0),
            permanent_memories=perm_map.get(primary.actor.ref),
            recent_memories=recent_map.get(primary.actor.ref),
            setting_profile=setting_profile,
            now_days=world.game_days,
            game_hour=world.game_hour,
            include_activity=True,
        )
    )
    for other in secondary[:2]:
        sections.append(
            _actor_dossier(
                other.actor,
                canon=canon_map.get(other.actor.ref),
                bio_text=bio_map.get(other.actor.ref, ""),
                relationship_delta=rel_map.get(other.actor.ref, 0),
                permanent_memories=(perm_map.get(other.actor.ref) or [])[:2],
                recent_memories=(recent_map.get(other.actor.ref) or [])[-2:],
                setting_profile=None,
                now_days=world.game_days,
                include_activity=False,
            )
        )
    if world_facts:
        sections.append("What everyone in Cyrodiil knows right now: " + " ".join(world_facts[:5]))
    if world_event_facts:
        sections.append("Recent Cyrodiil news & events you know: " + " ".join(world_event_facts[:4]))
    if active_quests or world.player.active_quests:
        q_items = [f"{q['title']} ({q['objective'][:80]})" for q in active_quests[:3]]
        q_items.extend(list(world.player.active_quests[:3]))
        sections.append("Active quests/tasks: " + "; ".join(q_items[:4]))
    if legend and primary.awareness == SEES:
        leg = "; ".join(str(x.get("summary", ""))[:100] for x in legend[:2])
        if leg:
            sections.append(f"Local reputation: {leg}")
    if chronicle:
        chr_lines = "; ".join(str(x.get("summary", ""))[:100] for x in chronicle[:3])
        if chr_lines:
            sections.append(f"Recent local happenings: {chr_lines}")
    sections = _npc_mind_system(sections, primary, world, chronicle)  # npc-engine
    return "\n\n".join(sections)[:9000]


def _bodies_note(world: World) -> str:
    """One plain sentence about corpses lying near the player ('' when there are none)."""
    bodies = world.bodies_near()
    if not bodies:
        return ""
    names = [f"{b.name} ({'right here' if math.dist(b.pos, world.player.pos) <= 400.0 else 'a short way off'})"
             for b in bodies[:3]]
    more = f" and {len(bodies) - 3} more" if len(bodies) > 3 else ""
    return f"In plain view, lying dead on the ground: {', '.join(names)}{more}. The dead cannot speak."


def build_player_turn(
    *,
    text: str,
    loudness: str,
    primary: Hearer,
    bystanders: list[Hearer],
    world: World,
    wary: bool,
    delta_block: str = "",
    anti_repeat: str = "",
    lore_notes: list[str] | None = None,
    book_note: str = "",
    activity_note: str = "",
    max_sentences: int = 3,
    combat: bool = False,
) -> str:
    """Build the compact per-turn user message appended to a KV-cached session."""
    lines: list[str] = [setting_descriptor()]
    lore_notes = list(lore_notes or []) + _npc_mind_turn(primary, world, text)  # npc-engine
    if delta_block:
        lines.append(f"[Scene update: {delta_block}]")
    bodies_note = _bodies_note(world)
    if bodies_note:
        lines.append(f"[{bodies_note}]")
    if book_note:
        lines.append(book_note)
    if lore_notes:
        lines.append("Relevant Cyrodiil knowledge: " + " | ".join(note[:220] for note in lore_notes[:5]))
    if activity_note:
        lines.append(activity_note)
    lines.append(f"Awareness: {_awareness_instruction(primary, world, wary)}")
    allowed_names = [primary.actor.name] + [b.actor.name for b in bystanders[:1]]
    speaker_rule = (
        f"Reply in 1 urgent sentence as '{primary.actor.name}: ...'."
        if combat
        else f"Reply in 1-{max_sentences} natural spoken sentences. Allowed speaker(s): {', '.join(allowed_names)}."
    )
    lines.append(speaker_rule)
    lines.append("Answer the latest words or react to the current cue first. Carry the exchange forward without recapping earlier lines.")
    if anti_repeat:
        lines.append(anti_repeat)
    speaker_label = world.player.name if primary.awareness == SEES else "Unseen voice"
    loud_tag = f" ({loudness})" if loudness != "normal" else ""
    lines.append(f'{speaker_label}{loud_tag}: "{text.strip()}"')
    return "\n".join(lines)


def build_radiant_prompt(
    *,
    base_prefix: str,
    world: World,
    group: list[Actor],
    beat: str,
    canon_map: dict[str, dict[str, Any] | None],
    bio_map: dict[str, str],
    player_noticed: bool,
    presence_rule: str = "",  # npc-engine: smart presence radius
    lines_target: int = 5,
) -> tuple[str, str]:
    """Prompt for a 2-5 NPC spontaneous radiant conversation."""
    tod = time_of_day_label(world.game_hour)
    loc = world.cell.name or "Cyrodiil"
    system = (
        f"{_with_setting_context(base_prefix)}\n\n{DIALOGUE_GROUNDING}\n\n"
        "Write a spontaneous spoken conversation between Cyrodiil locals. No narration. "
        "Keep each speaker's role and occupation grounded: visitors, merchants, and patrons do not invite others in, offer stools, or act as hosts or innkeepers unless their own dossier says they run the place. "
        "Have each line react to what was just said and add a fresh detail, opinion, or question."
    )
    dossiers = []
    for actor in group:
        card = CanonIndex.format_card(canon_map.get(actor.ref) or {}, max_chars=180)
        bio = bio_map.get(actor.ref, "")[:140]
        bits = [b for b in (card, bio) if b]
        dossiers.append(f"- {actor.name} ({actor.race or 'Imperial'}): " + ("; ".join(bits) if bits else role_agenda(actor)))
    eavesdrop = (
        f"{world.player.name} is standing nearby in plain sight; one speaker may glance over or acknowledge them briefly."
        if player_noticed
        else "Nobody outside the group is listening; speak privately among yourselves."
    )
    if presence_rule:  # npc-engine: how present the player is decides how the group treats them
        eavesdrop = presence_rule
    names = ", ".join(a.name for a in group)
    user = (
        f"Location: {loc} ({tod}).\n"
        f"Participants:\n" + "\n".join(dossiers) + "\n"
        f"Topic beat: {beat}\n"
        f"{eavesdrop}\n"
        f"Write {max(3, min(6, lines_target))} short alternating lines prefixed with exact names ({names}). "
        "One short sentence per line."
    )
    return system, user


def build_ambient_bark_prompt(
    *,
    base_prefix: str,
    world: World,
    actor: Actor,
    cue: str,
    canon: dict[str, Any] | None,
    bio: str = "",
) -> tuple[str, str]:
    """Prompt for a single crisp ambient bark."""
    system = (
        f"{_with_setting_context(base_prefix)}\n\n{DIALOGUE_GROUNDING}\n\n"
        "Write ONE short in-character passing remark about the current cue. "
        "Keep the speaker's role and occupation grounded; visitors and patrons do not act like the innkeeper or host."
    )
    card = CanonIndex.format_card(canon or {}, max_chars=180)
    dossier = "; ".join(x for x in (card, bio[:140]) if x) or role_agenda(actor, canon)
    user = (
        f"Speaker: {actor.name} ({actor.race or 'Imperial'} {actor.sex or 'person'}).\n"
        f"Profile: {dossier}\n"
        f"Location: {world.cell.name or 'Cyrodiil'} ({time_of_day_label(world.game_hour)}).\n"
        f"Cue: {cue}\n"
        f"Output exactly one line: '{actor.name}: <one short spoken sentence>'."
    )
    return system, user


def build_describe_scene_prompt(
    *,
    base_prefix: str,
    world: World,
    nearby: list[Actor],
) -> tuple[str, str]:
    """Prompt for the O (Describe Scene) hotkey."""
    tod = time_of_day_label(world.game_hour)
    loc = world.cell.name or "the Cyrodiil wilds"
    weather = world.weather or "clear"
    who = ", ".join(
        f"{a.name} ({'fighting' if a.in_combat else 'sleeping' if a.sleeping else 'sitting' if a.sitting else 'nearby'})"
        for a in nearby[:6]
    ) or "no one else in sight"
    system = (
        f"{setting_descriptor()}\n\n"
        "You are an atmospheric Cyrodiil narrator for The Elder Scrolls IV: Oblivion. "
        "Write 2 concise, grounded second-person sentences describing what the traveler sees and hears right now. "
        "No stats, no FormIDs, no markdown, no speculation beyond the given scene."
    )
    posture_weapon = (
        f"{world.player.equipped_weapon or 'weapon'} drawn"
        if world.player.weapon_out
        else ("fists raised" if world.player.fists_out else "unarmed")
    )
    user = (
        f"Location: {loc} ({'interior' if world.cell.interior else 'outdoors'}).\n"
        f"Time: {tod}. Weather: {weather}.\n"
        f"People nearby: {who}.\n"
        + (f"{_bodies_note(world)}\n" if world.bodies_near() else "")
        + f"Player posture: {'sneaking' if world.player.sneaking else 'standing'}, {posture_weapon}."
    )
    return system, user


def build_speak_to_npcs_prompt(
    *,
    world: World,
    listener: Actor | None,
    gap: float = 0.0,
    history: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Prompt for the O (Speak to NPCs) hotkey: one line the player's character says aloud.

    With a listener the line is said TO them, so they can answer it; with nobody in earshot it is a remark aloud.
    """
    p = world.player
    who = " ".join(b for b in (p.race, p.class_name) if b) or "traveler"
    system = (
        f"{setting_descriptor()}\n\n"
        f"You write one line of speech for {p.name}, the player character in The Elder Scrolls IV: Oblivion. "
        "Output only the words they say aloud: 1 or 2 short sentences. "
        "No quotation marks, no name label, no actions or emotes, no markdown."
    )
    lines = [
        f"You are {p.name}, a level {p.level} {who}.",
        f"Location: {world.cell.name or 'the Cyrodiil wilds'} ({time_of_day_label(world.game_hour)}, {world.weather or 'clear'}).",
    ]
    if listener is not None:
        desc = ", ".join(b for b in (listener.race, listener.class_name) if b)
        lines.append(f"You are speaking TO {listener.name}" + (f" ({desc})" if desc else "")
                     + f", about {int(gap)} units away.")
        past = [r for r in (history or []) if r.get("text")][-6:]
        if past:
            lines.append("What passed between you lately (oldest first):")
            lines.extend(f"- {r.get('speaker') or 'Someone'}: {str(r['text'])[:160]}" for r in past)
        lines.append(
            f"Say something {listener.name} can answer: a question about them, their work or this place, "
            "a remark about something you both know, or a request. Use their name only if it feels natural. "
            "Do not muse to yourself, wonder aloud, or describe the scenery. Do not repeat anything you said before."
        )
    else:
        lines.append(
            "Nobody is close enough to answer. Say a short remark aloud about where you are or what you are doing, "
            "without speaking to an invented listener."
        )
    return system, "\n".join(lines)


def build_bio_batch_prompt(entries: list[dict[str, Any]]) -> tuple[str, str]:
    """Prompt for opportunistic idle-slot batched NPC bio pre-generation."""
    system = (
        f"{setting_descriptor()}\n\n"
        "You generate brief 2-sentence in-universe character bios for NPCs in The Elder Scrolls IV: Oblivion (Cyrodiil, 3E 433). "
        "Stay faithful to the provided canon metadata without inventing impossible lore. "
        "Respond strictly as a JSON object mapping each form_id key to its 2-sentence bio string."
    )
    rows = []
    for item in entries[:4]:
        card = CanonIndex.format_card(item, max_chars=240)
        rows.append(f'- "{item["form_id"]}": {item.get("name", "")} — {card}')
    user = "Generate JSON bios for these Cyrodiil NPCs:\n" + "\n".join(rows)
    return system, user


def build_evolving_bio_prompt(entry: dict[str, Any]) -> tuple[str, str]:
    """Build a high-quality local-model character-bible evolution request.

    Canon metadata is evidence, while memories and runtime observations are
    the only allowed source of change.  The model must return structured JSON
    so the bridge can preserve an arc instead of replacing a bio with prose.
    """
    system = (
        f"{setting_descriptor()}\n\n"
        "You are the high-quality local character-bible writer for a living NPC in The Elder Scrolls IV: Oblivion. "
        "Create or evolve one persistent NPC profile. Canon metadata is authoritative when supplied. "
        "Observed runtime facts and memories may change the character over time; do not reset the prior profile. "
        "For an unknown or modded NPC, infer only restrained, plausible traits from the supplied runtime facts and mark uncertainty. "
        "Never invent a quest, relationship, location, faction rank, secret, or past event as an established fact. "
        "Keep the profile useful for spoken dialogue: concrete motivations, pressures, values, fears, and a distinct voice. "
        "Return ONLY one valid JSON object with exactly these keys: "
        "bio (3-5 concise sentences), temperament (array of 2-4 strings), values (array of 1-4 strings), "
        "current_goals (array of 1-3 strings), current_pressure (string), fears (array of 0-3 strings), "
        "voice (string), arc (string describing what changed or is stable), confidence (canon, observed, or inferred)."
    )
    canon = entry.get("canon") if isinstance(entry.get("canon"), dict) else {}
    profile = entry.get("current_profile") if isinstance(entry.get("current_profile"), dict) else {}
    rows = [
        f"Identity: {entry.get('name', 'Unknown NPC')} | ref {entry.get('ref_id', '')} | base {entry.get('base_id', '')}",
        f"Race/sex/class: {entry.get('race', '')} / {entry.get('sex', '')} / {entry.get('class_name', '')}",
        f"Factions: {', '.join(str(x) for x in entry.get('factions', []) if str(x)) or 'none reported'}",
        f"Location/activity: {entry.get('location', 'Cyrodiil')} | {entry.get('activity', 'idle')}",
        f"Canon record: {CanonIndex.format_card(canon, max_chars=620) if canon else 'No canon record; this may be a modded or runtime-only NPC.'}",
        f"Existing static bio: {entry.get('static_bio', '') or 'none'}",
        f"Current evolving profile JSON: {profile or 'none; create a grounded first profile'}",
        f"Relationship to player: {entry.get('relationship', 0)} disposition delta",
        f"Key memories: {entry.get('permanent_memories') or 'none'}",
        f"Recent observations: {entry.get('recent_memories') or 'none'}",
    ]
    user = "Evolve the NPC profile from this evidence. Preserve what remains true and describe only supported change:\n" + "\n".join(rows)
    return system, user
