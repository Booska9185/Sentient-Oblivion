"""Cyrodiil Game Master / Scene Director.

Provides zero-token role agendas, disposition posture mapping, radiant scene
beats, ambient bark cues, and deterministic instant permanent memory extraction
so NPCs feel alive and consistent without spending extra LLM round-trips.
"""
from __future__ import annotations

import random
import re
from typing import Any

from .models import Actor, World

_PROMISE_RE = re.compile(
    r"\b(i swear|i promise|you have my word|i will find|i'll bring|i owe you|debt|deal|bargain|agreed)\b",
    re.IGNORECASE,
)
_THREAT_RE = re.compile(
    r"\b(kill you|murder|rob you|cut your throat|arrest|guards!|thief|draw steel|die|surrender)\b",
    re.IGNORECASE,
)
_REVEAL_RE = re.compile(
    r"\b(my name is|call me|i am from|secret|confess|truth is|mythic dawn|oblivion gate|emperor|kvatch|blades)\b",
    re.IGNORECASE,
)


def disposition_tier(disposition: int) -> tuple[str, str]:
    """Return ``(tier_name, brief_behavioral_guidance)`` for Oblivion's 0-100 disposition."""
    score = max(0, min(100, int(disposition)))
    if score <= 25:
        return "hostile", "Deeply distrustful, curt, and unwilling to offer favors."
    if score <= 44:
        return "cold", "Guarded, terse, and skeptical of the speaker's motives."
    if score <= 64:
        return "neutral", "Civil, practical, and receptive to friendly banter or genuine charm."
    if score <= 84:
        return "friendly", "Warm, candid, flirtatiously receptive if unmarried, and willing to share local news or favors."
    return "devoted", "Deeply fond, passionate or fiercely loyal; treats the speaker as a trusted partner or close confidant."


def role_agenda(actor: Actor, canon: dict[str, Any] | None = None) -> str:
    """Derive a grounded Cyrodiil role agenda from class, factions, services, and actor flags."""
    cls = (actor.class_name or (canon or {}).get("class_name") or "").lower()
    factions = " ".join(list(actor.factions) + list((canon or {}).get("factions") or [])).lower()
    services = set((canon or {}).get("services") or [])

    if actor.follower:
        return "Stay alert beside your companion, watch the flank, and give honest counsel."
    if actor.guard or "watch" in factions or "legion" in factions or "guard" in cls:
        return "Maintain the Emperor's peace, watch for troublemakers, and uphold Cyrodiil law."
    if "dark brotherhood" in factions or "assassin" in cls:
        return "Stay understated, guard secrets closely, and test whether strangers can be trusted."
    if "thieves guild" in factions or "beggar" in cls or "thief" in cls:
        return "Keep ears open for rumors, stay nimble around the Watch, and trade information carefully."
    if "mages guild" in factions or "arcane" in factions or any(k in cls for k in ("mage", "sorcerer", "healer", "enchanter")):
        return "Value arcane discipline, local research, and rumors of Daedric disturbances."
    if "fighters guild" in factions or any(k in cls for k in ("warrior", "knight", "mercenary", "blade")):
        return "Respect martial competence, contracts, and practical preparation for the road."
    if "chapel" in factions or "priest" in cls or "monk" in cls or "healer" in cls:
        return "Offer counsel in the name of the Nine Divines and tend to troubled souls."
    if "publican" in cls or "innkeeper" in cls or "tavern" in cls:
        return "Keep patrons fed and talking, collect road gossip, and prevent brawls."
    if services or "merchant" in cls or "smith" in cls or "trader" in cls or "alchemist" in cls:
        return "Mind the shop, know what goods are scarce on the roads, and strike fair bargains."
    if "noble" in cls or "count" in actor.name.lower() or "countess" in actor.name.lower():
        return "Protect local prestige, weigh court gossip, and expect proper manners."
    if "bandit" in cls or "marauder" in cls or "necromancer" in cls:
        return "Protect your turf, size up marks, and never show weakness."
    return "Go about daily Cyrodiil life with practical concerns about work, travel, and local rumors."


def time_of_day_label(game_hour: float) -> str:
    h = float(game_hour) % 24.0
    if 5.0 <= h < 9.0:
        return "early morning"
    if 9.0 <= h < 12.0:
        return "late morning"
    if 12.0 <= h < 17.0:
        return "afternoon"
    if 17.0 <= h < 20.0:
        return "dusk"
    if 20.0 <= h < 23.0:
        return "evening"
    return "late night"


class DMDirector:
    """Stateless-plus-cooldown coordinator for radiant beats, ambient barks, and instant memories."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()

    def pick_radiant_beat(
        self,
        world: World,
        group: list[Actor],
        recent_chronicle: list[dict[str, Any]],
    ) -> str:
        """Select a grounded Cyrodiil conversation beat for a 2-5 actor radiant scene."""
        loc = world.cell.name or "the road"
        tod = time_of_day_label(world.game_hour)
        weather = world.weather.lower()
        candidates: list[str] = []

        if recent_chronicle:
            latest = recent_chronicle[0].get("summary", "")
            if latest:
                candidates.append(f"React briefly to recent local talk: {latest[:140]}")

        if any(a.guard for a in group):
            candidates.append(f"Brief shift chatter in {loc} about patrols, travelers, or the city watch.")
        if "rain" in weather or "storm" in weather or "snow" in weather:
            candidates.append(f"Grumble or comment on the {weather} during {tod} in {loc} and how it slows travel.")
        if any(k in loc.lower() for k in ("inn", "tavern", "ale", "tap", "hotel", "lodge")):
            candidates.append(f"Relaxed {tod} tavern talk in {loc} over ale, prices, or travelers from other cities.")
        elif any(k in loc.lower() for k in ("chapel", "temple", "priory")):
            candidates.append(f"Quiet {tod} reflection in {loc} on faith, charity, or troubled times in Cyrodiil.")
        elif any(k in loc.lower() for k in ("guild", "arcane", "hall")):
            candidates.append(f"Shop talk in {loc} about contracts, training, studies, or guild leadership.")

        candidates.extend(
            [
                f"Everyday {tod} banter in {loc} about work, coin, or news from neighboring counties.",
                f"Share a quick local observation about {loc} and ask the others what they heard today.",
                f"Mention rumors on the Imperial roads, trade caravans, or strange omens without lecturing.",
            ]
        )
        return self.rng.choice(candidates)

    def pick_radiant_cast_size(
        self,
        world: World,
        recent_chronicle: list[dict[str, Any]],
        dm_config: dict[str, str] | None = None,
        *,
        max_actors: int = 5,
    ) -> int:
        """How many NPCs the DM gathers for the next radiant scene (2..max_actors).

        The DM sizes the cast to the story it wants: big news draws a crowd, taverns and markets hold small groups,
        late hours and foul weather keep it to a pair, and the DM archetype/mood/notes push it bigger or smaller.
        """
        cap = max(2, min(5, int(max_actors)))
        loc = (world.cell.name or "").lower()
        weather = world.weather.lower()
        hour = world.game_hour % 24.0
        size = 2.0
        if recent_chronicle:
            size += 1.5  # fresh news: people gather to hear it
        if any(k in loc for k in ("inn", "tavern", "ale", "tap", "lodge", "market", "plaza", "square", "district")):
            size += 1.0
        if hour >= 22.0 or hour < 5.0 or any(k in weather for k in ("rain", "storm", "snow")):
            size -= 1.0
        dm = dm_config or {}
        flavour = " ".join(str(dm.get(k) or "") for k in ("archetype", "mood", "notes")).lower()
        if any(k in flavour for k in ("dramatic", "chaotic", "epic", "lively", "festival", "crowd", "riot", "gossip")):
            size += 1.0
        if any(k in flavour for k in ("quiet", "calm", "intimate", "slow", "lonely", "grim")):
            size -= 1.0
        size += self.rng.choice((-1.0, -0.5, 0.0, 0.0, 0.5, 1.0))  # never the same crowd twice
        return max(2, min(cap, int(round(size))))

    def pick_ambient_bark_cue(self, world: World, actor: Actor, awareness: str) -> str:
        """Return a short situational trigger for a single ambient NPC remark."""
        tod = time_of_day_label(world.game_hour)
        weather = world.weather.lower()
        if awareness == "sees":
            if world.player.weapon_out and not world.player.in_combat:
                weapon = world.player.equipped_weapon or "weapon"
                return f"The nearby traveler has their {weapon} drawn in a peaceful area; mutter a cautious reaction."
            if world.player.fists_out and not world.player.in_combat:
                return "Someone nearby has their bare fists raised in a fighting stance; mutter a wary remark."
            if world.player.bounty > 0 and actor.guard:
                return f"You recognize a wanted person nearby (bounty {world.player.bounty} gold); make a sharp guard remark."
            if world.player.sneaking:
                return "Someone nearby is crouching suspiciously in plain sight; make a dry remark."
            if actor.follower:
                return f"Make one brief companion observation about {world.cell.name or 'this place'} during {tod}."
        if "storm" in weather or "rain" in weather:
            return f"Mutter one passing remark about the {weather} in {world.cell.name or 'Cyrodiil'}."
        if tod in {"late night", "early morning"}:
            return f"Make one brief passing remark suited to {tod} in {world.cell.name or 'Cyrodiil'}."
        return f"Make one brief, natural passing remark grounded in your work at {world.cell.name or 'this place'}."

    @staticmethod
    def extract_instant_memories(
        *,
        speaker_name: str,
        listener_name: str,
        player_text: str = "",
        npc_text: str = "",
        actions: list[dict[str, Any]] | None = None,
    ) -> list[tuple[str, int]]:
        """Deterministic 0-token permanent memory extractor returning ``[(summary, importance), ...]``."""
        found: list[tuple[str, int]] = []
        for act in actions or []:
            atype = str(act.get("action_type", ""))
            args = act.get("args") or {}
            if atype == "OrganicQuest":
                found.append((f"Asked {listener_name} to handle task '{args.get('title', '')}': {args.get('objective', '')}", 8))
            elif atype == "CompleteQuest":
                found.append((f"Marked task '{args.get('title', '')}' completed with {listener_name}.", 8))
            elif atype == "AddSpell":
                found.append((f"Taught {listener_name} the spell {args.get('spell', '')}.", 7))
            elif atype == "SetFactionRank":
                mode = args.get("mode", "join")
                verb = "Promoted" if mode == "promote" else "Inducted"
                found.append((f"{verb} {listener_name} in {args.get('faction', 'the faction')}.", 9))
            elif atype == "ModCrimeGold":
                found.append((f"Reported {listener_name} to the Watch (+{args.get('amount', 0)} bounty).", 8))
            elif atype == "AIFollow":
                found.append((f"Agreed to travel alongside {listener_name}.", 7))
            elif atype == "StartCombat":
                found.append((f"Entered combat against {listener_name}.", 9))
            elif atype == "CreateNote":
                found.append((f"Wrote a note titled '{args.get('title', '')}' for {listener_name}.", 6))

        combined_player = player_text.strip()
        if combined_player:
            if _THREAT_RE.search(combined_player):
                found.append((f'{listener_name} threatened or accused {speaker_name}: "{combined_player[:120]}"', 7))
            elif _PROMISE_RE.search(combined_player):
                found.append((f'{listener_name} made a promise or bargain: "{combined_player[:120]}"', 6))
            elif _REVEAL_RE.search(combined_player):
                found.append((f'{listener_name} shared something notable: "{combined_player[:120]}"', 5))

        combined_npc = npc_text.strip()
        if combined_npc and _PROMISE_RE.search(combined_npc):
            found.append((f'{speaker_name} gave their word to {listener_name}: "{combined_npc[:120]}"', 6))

        # Deduplicate while preserving order.
        unique: list[tuple[str, int]] = []
        seen: set[str] = set()
        for summary, imp in found:
            low = summary.lower()
            if low not in seen:
                seen.add(low)
                unique.append((summary[:280], imp))
        return unique[:4]
