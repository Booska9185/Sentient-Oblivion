"""The owner's rule, for good: no program here ever spends money on an AI model (2026-12-19).

Allowed: models on this computer, OpenRouter models whose name ends in ":free", and Gemini,
because the owner confirmed on 2026-12-19 that the Gemini key used by these games is a free one.
Everything else is refused before anything is sent, because it can not be proven to be free."""
from __future__ import annotations

from urllib.parse import urlsplit

LOCAL = {"127.0.0.1", "localhost", "::1"}
GEMINI = "generativelanguage.googleapis.com"


def paid_reason(url: object, model: object) -> str:
    """Why this request must not be sent, or "" if it costs nothing. Never repeats the address: it may hold a key."""
    host = (urlsplit(str(url)).hostname or "").lower()
    name = str(model or "")
    if host in LOCAL or host == GEMINI:
        return ""
    if host == "openrouter.ai":
        return "" if name.endswith(":free") else f"FREE-ONLY LOCK: OpenRouter model '{name}' is not a free one (its name must end in ':free'). Nothing was sent."
    return f"FREE-ONLY LOCK: {host or 'an unknown address'} can charge money, so model '{name}' was not used. Nothing was sent."
