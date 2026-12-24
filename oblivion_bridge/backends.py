"""Streaming model backends: the local OpenAI-compatible server (default) and Gemini (opt-in).

A reply arrives as server-sent events and is handed out piece by piece. Closing
the stream drops the HTTP connection, which is how a generation is cancelled
(llama-server stops generating when its client disconnects). There is no canned
fallback: a failure raises BackendError with a plain sentence for the player.
"""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from .free_only import paid_reason
from .config import BridgeConfig

import logging as _logging

_log = _logging.getLogger("oblivion_bridge")
# One generation on the GPU at a time, for every caller (scheduler jobs, the AI DM, NPC-engine line fixes).
# Re-entrant: a line fix made from inside a streaming reply on the same thread must not deadlock.
_MODEL_LOCK = threading.RLock()
_last_end = 0.0


def last_model_end() -> float:
    """time.monotonic() when the last model generation finished (0 before the first)."""
    return _last_end

LOCAL_BACKENDS = {"local", "openai", "openai_compat"}
GEMINI_HOST = "generativelanguage.googleapis.com"


class BackendError(RuntimeError):
    """A model call failed; the message is written for the player."""


class ModelStream:
    """Text pieces of one streamed reply. close() from any thread cancels it."""

    def __init__(self, connection: http.client.HTTPConnection, kind: str, label: str,
                 first_token_timeout: float, total_timeout: float) -> None:
        self._connection = connection
        self._kind = kind
        self._label = label
        self._first_timeout = first_token_timeout
        self._total_timeout = total_timeout
        self._started = time.monotonic()
        self._closed = threading.Event()
        self.first_token_at: float | None = None

    @property
    def cancelled(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        sock = self._connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError as _err:
                _logging.getLogger("oblivion_bridge").warning("[backends.py:67] failed: sock.shutdown(socket.SHUT_RDWR): %r", _err)
                pass
        self._connection.close()

    def _deadline(self) -> tuple[float, float]:
        if self.first_token_at is None:
            limit = min(self._first_timeout, self._total_timeout)
        else:
            limit = self._total_timeout
        return limit, self._started + limit - time.monotonic()

    def _pieces(self, event: dict[str, Any]) -> list[str]:
        if "error" in event:
            detail = event.get("error")
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("detail") or detail.get("type")
            detail_text = " ".join(str(detail or "").split())[:300]
            suffix = f": {detail_text}" if detail_text else "."
            raise BackendError(f"{self._label} stopped with an error while answering{suffix}")
        if self._kind == "gemini":
            parts = ((event.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            return [str(part.get("text") or "") for part in parts if isinstance(part, dict) and not part.get("thought")]
        choices = event.get("choices") or []
        delta = (choices[0].get("delta") or {}) if choices else {}
        return [str(delta.get("content") or "")]

    def iter_text(self, response: http.client.HTTPResponse) -> Iterator[str]:
        while not self._closed.is_set():
            limit, remaining = self._deadline()
            if remaining <= 0:
                raise BackendError(f"{self._label} gave no reply within {limit:g} seconds.")
            try:
                if self._connection.sock is not None:
                    self._connection.sock.settimeout(remaining)
                raw = response.readline()
            except (TimeoutError, socket.timeout) as error:
                if self._closed.is_set():
                    return
                raise BackendError(f"{self._label} gave no reply within {limit:g} seconds.") from error
            except (OSError, ValueError, http.client.HTTPException) as error:
                if self._closed.is_set():
                    return
                raise BackendError(f"{self._label} dropped the connection while answering.") from error
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                event = json.loads(data)
            except json.JSONDecodeError as error:
                raise BackendError(f"{self._label} sent a reply the bridge could not read.") from error
            for piece in self._pieces(event if isinstance(event, dict) else {}):
                if piece:
                    if self.first_token_at is None:
                        self.first_token_at = time.monotonic()
                    yield piece


class StreamingBackend:
    def __init__(self, config: BridgeConfig, kind: str) -> None:
        self.config = config
        self.kind = kind

    @property
    def model(self) -> str:
        return self.config.gemini_model if self.kind == "gemini" else self.config.model

    def _target(
        self,
        system: str,
        user: str,
        max_tokens: int,
        messages: list[dict[str, str]] | None = None,
        json_object: bool = False,
        response_schema: dict[str, Any] | None = None,
    ) -> tuple[str, str, str, dict[str, Any], dict[str, str], bool]:
        dialogue = []
        for item in messages or ():
            if not isinstance(item, dict):
                continue
            role = str(item.get("role","user")).strip().lower()
            if role == "model":
                role = "assistant"
            content = str(item.get("content") or "").strip()
            if role in ("user","assistant") and content:
                dialogue.append({"role":role,"content":content})
        if not dialogue or dialogue[-1]["role"] != "user":
            dialogue.append({"role":"user","content":user.strip() or "Continue with the requested response."})
        if self.kind == "gemini":
            path = f"/v1beta/models/{self.model}:streamGenerateContent?alt=sse&key={self.config.gemini_api_key}"
            contents = []
            for item in dialogue:
                role = "model" if item["role"] == "assistant" else "user"
                if contents and contents[-1]["role"] == role:
                    contents[-1]["parts"].append({"text":item["content"]})
                else:
                    contents.append({"role":role,"parts":[{"text":item["content"]}]})
            if contents[0]["role"] == "model":
                contents.insert(0,{"role":"user","parts":[{"text":"Continue our conversation."}]})
            payload: dict[str, Any] = {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": contents or [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": 0.7, "maxOutputTokens": max_tokens},
            }
            if json_object:
                payload["generationConfig"]["responseMimeType"] = "application/json"
            return "The Gemini service", GEMINI_HOST, path, payload, {}, True
        parts = urlsplit(self.config.openai_base_url.rstrip("/"))
        headers = {"Authorization": f"Bearer {self.config.openai_api_key}"} if self.config.openai_api_key else {}
        wire_messages = [{"role":"system","content":system}] + dialogue
        payload = {
            "model": self.model,
            "stream": True,
            "temperature": 0.7,
            "max_tokens": max_tokens,
            "messages": wire_messages,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "sentient_turns", "strict": True, "schema": response_schema}}
        if parts.hostname == "openrouter.ai" and self.model.endswith(":free"):
            payload["provider"] = {"require_parameters": True, "max_price": {"prompt": 0, "completion": 0}}
            payload["reasoning"] = {"enabled": False}
        if json_object and response_schema is None:
            # The server's grammar keeps the reply valid JSON (no fences, no trailing commas).
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": "reply", "schema": {"type": "object"}}}
        if parts.hostname in ("127.0.0.1", "localhost"):
            # LM Studio thinks by default; hidden reasoning can return empty dialogue.
            payload["reasoning_effort"] = "none"
            if not json_object and self.model == "huihui-qwythos-9b-claude-mythos-5-1m-abliterated":
                if wire_messages and wire_messages[0]["role"] == "system":
                    instruction = wire_messages[0]["content"] or ""
                    if "Rated-M adult world & romance:" in instruction:
                        wire_messages[0]["content"] = instruction.replace(
                            "Rated-M adult world & romance:",
                            "Rated-M adult world & romance: When the scene calls for it, speak plainly about "
                            "fictional violence, wounds and gore without euphemisms. Explicit sexual dialogue "
                            "about intimacy is welcome only between clearly adult, consenting characters. "
                            "Respect refusal immediately. Stay in character and use spoken words only.",
                            1,
                        )
                payload.update(temperature=0.7, top_p=0.9, min_p=0.03, repeat_penalty=1.05)
            elif not json_object:
                # Spoken lines: cut low-odds junk tokens (min_p) and stop the small model looping on one phrase.
                payload.update(temperature=0.8, min_p=0.05, top_p=0.95, repeat_penalty=1.1)
        label = f"The local model at {self.config.openai_base_url.rstrip('/')}"
        return label, parts.netloc, f"{parts.path}/chat/completions", payload, headers, parts.scheme == "https"

    def stream(self, system: str, user: str, **kwargs: Any) -> Iterator[str]:
        """Yield reply text, waiting for any other generation to finish first (one GPU job at a time)."""
        global _last_end
        asked = time.monotonic()
        with _MODEL_LOCK:
            waited = time.monotonic() - asked
            if waited > 2.0:
                _log.info("[MODEL PACING] waited %.1f s for another generation to finish", waited)
            try:
                yield from self._stream_unlocked(system, user, **kwargs)
            finally:
                _last_end = time.monotonic()

    def _stream_unlocked(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int,
        first_token_timeout: float,
        total_timeout: float,
        opened: Callable[[ModelStream], None] | None = None,
        messages: list[dict[str, str]] | None = None,
        json_object: bool = False,
        response_schema: dict[str, Any] | None = None,
    ) -> Iterator[str]:
        """Yield reply text. opened(stream) receives the ModelStream so another thread can cancel it."""
        label, netloc, path, payload, headers, secure = self._target(system, user, max_tokens, messages=messages, json_object=json_object, response_schema=response_schema)
        hint = "Check the network connection." if self.kind == "gemini" else "Start it, or change the Backend setting."
        if refusal := paid_reason(f"{'https' if secure else 'http'}://{netloc}", self.model):
            raise BackendError(refusal)
        connection_type = http.client.HTTPSConnection if secure else http.client.HTTPConnection
        connection = connection_type(netloc, timeout=min(first_token_timeout, total_timeout))
        model_stream = ModelStream(connection, self.kind, label, first_token_timeout, total_timeout)
        if opened:
            opened(model_stream)
        # Messages never include the request URL: the Gemini URL carries the API key.
        try:
            try:
                connection.request("POST", path, body=json.dumps(payload).encode("utf-8"),
                                    headers={"Content-Type": "application/json", "Accept": "text/event-stream", **headers})
                response = connection.getresponse()
            except (TimeoutError, socket.timeout) as error:
                if model_stream.cancelled:
                    return
                raise BackendError(f"{label} gave no reply within {min(first_token_timeout, total_timeout):g} seconds.") from error
            except (OSError, http.client.HTTPException) as error:
                if model_stream.cancelled:
                    return
                reason = "nothing is listening there" if isinstance(error, ConnectionRefusedError) else "it cannot be reached"
                raise BackendError(f"{label} is not answering ({reason}). {hint}") from error
            if response.status != 200:
                try:
                    detail = response.read(4096).decode("utf-8", errors="replace").strip()
                except (OSError, http.client.HTTPException):
                    detail = ""
                detail = " ".join(detail.split())[:300]
                suffix = f" Detail: {detail}" if detail else ""
                raise BackendError(
                    f"{label} refused the request (HTTP {response.status}).{suffix} "
                    f"Check that {self.model} is available there."
                )
            yield from model_stream.iter_text(response)
        finally:
            model_stream.close()


def choose_backend(config: BridgeConfig) -> StreamingBackend:
    if config.backend in LOCAL_BACKENDS:
        return StreamingBackend(config, "openai")
    if config.backend == "gemini":
        if not config.gemini_api_key:
            raise ValueError("Backend gemini needs a GeminiAPIKey setting.")
        return StreamingBackend(config, "gemini")
    raise ValueError(f"The Backend setting '{config.backend}' is not supported. Use local (the default) or gemini.")
