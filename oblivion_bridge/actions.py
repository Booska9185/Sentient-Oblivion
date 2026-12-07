"""Bounded Oblivion action vocabulary & single-pass micro-tag parser.

All model-proposed gameplay actions travel in the same streamed reply (no
second LLM tool-call pass, preserving llama-server's KV prefix cache) and are
strictly validated against an explicit allowlist before reaching the gated C++
dispatcher. ``RunScriptLine`` is always rejected. Item actions are additionally
protected in C++ via native ``TESForm::IsQuestItem()``.
"""
from __future__ import annotations

import math
import re
from typing import Any

ALLOWED_ACTIONS = {
    "None",
    # Core Oblivion v1/v2 controls
    "ModActorValue",
    "AddItem",
    "RemoveItem",
    "Enable",
    "Disable",
    "StartCombat",
    "StopCombat",
    "SetEssential",
    # Extended RPG actions (all proven in Oblivion/xOBSE)
    "ModDisposition",
    "ModCrimeGold",
    "AIFollow",
    "AIStopFollow",
    "ForceFlee",
    "AddSpell",
    "SetFactionRank",
    "CreateNote",
    "OrganicQuest",
    "CompleteQuest",
    "GiveItemOffer",
    "RequestItemOffer",
}

_FORM_ID = re.compile(r"^(?:0x)?[0-9A-Fa-f]{1,8}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_'\- ]{1,64}$")

_GIVE_TAG_PATTERN = r"GIVE_ITEM|GIVE|OFFER_ITEM"
_REQUEST_TAG_PATTERN = r"REQUEST_ITEM|REQUEST|TAKE_ITEM|DEMAND_ITEM"
_GIVE_TAG_RE = re.compile(r"\[\s*(?:" + _GIVE_TAG_PATTERN + r")\s*:\s*([^\]]+?)\s*\]", re.IGNORECASE)
_REQUEST_TAG_RE = re.compile(r"\[\s*(?:" + _REQUEST_TAG_PATTERN + r")\s*:\s*([^\]]+?)\s*\]", re.IGNORECASE)

_ENGINE_TAG_RE = re.compile(
    r"\[\s*(DISP(?:OSITION)?|AI|ACT|CRIME|BOUNTY|(?:WRITE_)?NOTE|(?:TEACH_)?SPELL|"
    r"FACTION_(?:JOIN|PROMOTE)|QUEST(?:_NOTE|_COMPLETE)?|COMPLETE_QUEST)\s*:\s*([^\]]+?)\s*\]",
    re.IGNORECASE,
)

ALL_MICRO_TAGS_RE = re.compile(
    r"\[\s*(?:(?:GIVE|REQUEST|OFFER|TAKE|DEMAND)(?:_ITEM)?|DISP(?:OSITION)?|AI|ACT|CRIME|BOUNTY|"
    r"(?:WRITE_)?NOTE|(?:TEACH_)?SPELL|FACTION_(?:JOIN|PROMOTE)|QUEST(?:_NOTE|_COMPLETE)?|COMPLETE_QUEST)"
    r"\s*:[^\]]*\]",
    re.IGNORECASE,
)


def _reject(reason: str) -> tuple[str, dict[str, Any], str]:
    return "None", {}, reason


def _int_value(value: Any, minimum: int, maximum: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value), 0)
    except (TypeError, ValueError):
        return None
    return number if minimum <= number <= maximum else None


def _number_token(value: Any, minimum: float, maximum: float) -> str | None:
    if isinstance(value, bool):
        return None
    token = str(value).strip()
    try:
        number = float(token)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or not minimum <= number <= maximum:
        return None
    return token


def _normalize_item_token(item_token: str) -> str:
    clean = str(item_token).strip().strip("\"'")
    low = clean.lower()
    if low in {"gold", "septim", "septims", "coin", "coins", "drake", "drakes", "gold_001", "gold001"}:
        return "0000000F"  # Oblivion.esm Gold001 FormID
    return clean


def _parse_item_tags(pattern: re.Pattern[str], text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in pattern.finditer(text):
        arg = match.group(1).strip()
        if not arg:
            continue
        m_count_first = re.match(r"^(\d+)[\s,:]+(.+)$", arg)
        if m_count_first:
            count = int(m_count_first.group(1))
            item_raw = m_count_first.group(2)
        else:
            m_item_first = re.match(r"^(.+?)(?:\s*[,:]\s*|\s+)(\d+)$", arg)
            if m_item_first:
                item_raw = m_item_first.group(1)
                count = int(m_item_first.group(2))
            else:
                item_raw = arg
                count = 1
        item_id = _normalize_item_token(item_raw)
        count = max(1, min(100000, count))
        key = item_id.lower()
        if item_id and key not in seen:
            seen.add(key)
            items.append({"item": item_id, "count": count})
    return items


def parse_micro_tags(text: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract single-pass trailing micro-tags from *text*.

    Returns ``(cleaned_text, actions, requested_items, offered_items)``.
    Each action dict is validated as ``{"action_type": ..., "args": ..., "summary": ...}``.
    """
    if not text:
        return "", [], [], []
    offered = _parse_item_tags(_GIVE_TAG_RE, text)
    requested = _parse_item_tags(_REQUEST_TAG_RE, text)
    # Tag mutual exclusivity: if NPC requests an item, do not also auto-give on the same turn.
    if requested and offered:
        offered = []

    actions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for match in _ENGINE_TAG_RE.finditer(text):
        kind = match.group(1).strip().upper()
        arg = match.group(2).strip()
        action_type = ""
        args: dict[str, Any] = {}
        summary = ""
        if kind.startswith("DISP"):
            m = re.search(r"([+-]?\d+)", arg)
            if m:
                delta = max(-50, min(50, int(m.group(1))))
                if delta != 0:
                    action_type, args, summary = "ModDisposition", {"delta": delta}, f"Disposition {delta:+d}"
        elif kind in {"CRIME", "BOUNTY"}:
            m = re.search(r"(\d+)", arg)
            bounty = max(5, min(5000, int(m.group(1)))) if m else 25
            action_type, args, summary = "ModCrimeGold", {"amount": bounty}, f"Crime reported (+{bounty} bounty)"
        elif kind in {"AI", "ACT"}:
            verb = re.sub(r"[^A-Z_]", "", arg.upper())
            if verb in {"FOLLOW", "JOIN", "ESCORT"}:
                action_type, summary = "AIFollow", "NPC begins following player"
            elif verb in {"STOP_FOLLOW", "STOPFOLLOW", "WAIT", "STAY", "WANDER", "DISMISS"}:
                action_type, summary = "AIStopFollow", "NPC stops following player"
            elif verb in {"FLEE", "RUN", "RETREAT"}:
                action_type, summary = "ForceFlee", "NPC flees"
            elif verb in {"COMBAT", "ATTACK", "FIGHT"}:
                action_type, summary = "StartCombat", "NPC initiates combat"
            elif verb in {"STOP_COMBAT", "YIELD", "PEACE"}:
                action_type, summary = "StopCombat", "NPC stops combat"
        elif kind in {"NOTE", "WRITE_NOTE"}:
            title, sep, body = arg.partition("|")
            title = title.strip().strip("\"'") or "Written Note"
            body = (body.strip() if sep else title).strip("\"'")
            if body:
                action_type = "CreateNote"
                args = {"title": title[:64], "text": body[:600]}
                summary = f"Created note: {title[:64]}"
        elif kind in {"SPELL", "TEACH_SPELL"}:
            spell_id = arg.strip().strip("\"'")
            if spell_id and _SAFE_ID.fullmatch(spell_id):
                action_type = "AddSpell"
                args = {"spell": spell_id}
                summary = f"Taught spell: {spell_id}"
        elif kind == "FACTION_JOIN":
            fac = arg.strip().strip("\"'")
            if fac and _SAFE_ID.fullmatch(fac):
                action_type = "SetFactionRank"
                args = {"faction": fac, "mode": "join", "delta": 0}
                summary = f"Joined faction: {fac}"
        elif kind == "FACTION_PROMOTE":
            fac = arg.strip().strip("\"'")
            if fac and _SAFE_ID.fullmatch(fac):
                action_type = "SetFactionRank"
                args = {"faction": fac, "mode": "promote", "delta": 1}
                summary = f"Promoted in faction: {fac}"
        elif kind in {"QUEST", "QUEST_NOTE"}:
            title, sep, obj = arg.partition("|")
            title = title.strip().strip("\"'") or "Local Task"
            obj = (obj.strip() if sep else title).strip("\"'")
            if obj:
                action_type = "OrganicQuest"
                args = {"title": title[:80], "objective": obj[:300]}
                summary = f"Organic quest: {title[:80]}"
        elif kind in {"QUEST_COMPLETE", "COMPLETE_QUEST"}:
            title = arg.strip().strip("\"'")
            if title:
                action_type = "CompleteQuest"
                args = {"title": title[:80]}
                summary = f"Completed quest: {title[:80]}"
        if action_type:
            dedupe = (action_type, repr(sorted(args.items())))
            if dedupe not in seen:
                seen.add(dedupe)
                actions.append({"action_type": action_type, "args": args, "summary": summary})

    cleaned = ALL_MICRO_TAGS_RE.sub("", text)
    cleaned = "\n".join(" ".join(line.split()) for line in cleaned.splitlines() if line.strip()) if "\n" in cleaned else " ".join(cleaned.split())
    return cleaned.strip(), actions, requested, offered


def strip_micro_tags(text: str) -> str:
    """Remove any completed micro-tags from *text* before TTS or subtitle display."""
    return ALL_MICRO_TAGS_RE.sub("", text)


def validate_action(raw: Any) -> tuple[str, dict[str, Any], str]:
    if not isinstance(raw, dict):
        return "None", {}, ""
    action_type = str(raw.get("action_type", raw.get("type", "None")))
    if action_type not in ALLOWED_ACTIONS:
        return _reject("Rejected unknown or unsafe action")
    args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
    summary = str(raw.get("summary", ""))[:300]

    if action_type == "None":
        return "None", {}, summary
    if action_type in {"StartCombat", "StopCombat", "Enable", "Disable", "AIFollow", "AIStopFollow", "ForceFlee"}:
        return action_type, {}, summary
    if action_type == "SetEssential":
        enabled = args.get("enabled", raw.get("enabled"))
        if isinstance(enabled, bool):
            return action_type, {"enabled": enabled}, summary
        if str(enabled).strip() in {"0", "1"}:
            return action_type, {"enabled": str(enabled).strip() == "1"}, summary
        return _reject("Rejected SetEssential with invalid enabled value")
    if action_type == "ModActorValue":
        actor_value = _int_value(args.get("actor_value", raw.get("actor_value")), 0, 255)
        amount = _number_token(args.get("amount", raw.get("amount")), -10000.0, 10000.0)
        if actor_value is None or amount is None:
            return _reject("Rejected ModActorValue with invalid bounds")
        return action_type, {"actor_value": actor_value, "amount": amount}, summary
    if action_type == "ModDisposition":
        delta = _int_value(args.get("delta", raw.get("delta", raw.get("value"))), -50, 50)
        if delta is None or delta == 0:
            return _reject("Rejected ModDisposition with invalid delta")
        return action_type, {"delta": delta}, summary
    if action_type == "ModCrimeGold":
        amount = _int_value(args.get("amount", raw.get("amount", raw.get("value"))), 1, 5000)
        if amount is None:
            return _reject("Rejected ModCrimeGold with invalid amount")
        return action_type, {"amount": amount}, summary
    if action_type in {"AddItem", "RemoveItem"}:
        form_id = str(args.get("form_id", raw.get("form_id", ""))).strip()
        count = _int_value(args.get("count", raw.get("count")), 1, 100000)
        if not _FORM_ID.fullmatch(form_id) or count is None:
            return _reject("Rejected inventory action with invalid form ID or count")
        return action_type, {"form_id": form_id, "count": count}, summary
    if action_type == "AddSpell":
        spell = str(args.get("spell", raw.get("spell", ""))).strip()
        if not spell or not (_FORM_ID.fullmatch(spell) or _SAFE_ID.fullmatch(spell)):
            return _reject("Rejected AddSpell with invalid spell identifier")
        return action_type, {"spell": spell}, summary
    if action_type == "SetFactionRank":
        faction = str(args.get("faction", raw.get("faction", ""))).strip()
        mode = str(args.get("mode", "join")).strip().lower()
        if not faction or not (_FORM_ID.fullmatch(faction) or _SAFE_ID.fullmatch(faction)) or mode not in {"join", "promote"}:
            return _reject("Rejected SetFactionRank with invalid arguments")
        return action_type, {"faction": faction, "mode": mode, "delta": 1 if mode == "promote" else 0}, summary
    if action_type == "CreateNote":
        title = str(args.get("title", raw.get("title", ""))).strip()[:64]
        body = str(args.get("text", raw.get("text", ""))).strip()[:600]
        if not title or not body:
            return _reject("Rejected CreateNote with blank title or text")
        return action_type, {"title": title, "text": body}, summary
    if action_type in {"OrganicQuest", "CompleteQuest"}:
        title = str(args.get("title", raw.get("title", ""))).strip()[:80]
        if not title:
            return _reject("Rejected quest action without title")
        cleaned = {"title": title}
        if action_type == "OrganicQuest":
            cleaned["objective"] = str(args.get("objective", raw.get("objective", title))).strip()[:300]
        return action_type, cleaned, summary
    return action_type, args, summary
