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

from .config import BridgeConfig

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
            except OSError:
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
            return [str(part.get("text") or "") for part in parts if isinstance(part, dict)]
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
    ) -> tuple[str, str, str, dict[str, Any], dict[str, str], bool]:
        if self.kind == "gemini":
            path = f"/v1beta/models/{self.model}:streamGenerateContent?alt=sse&key={self.config.gemini_api_key}"
            if messages:
                contents = [
                    {
                        "role": "model" if item.get("role") == "assistant" else "user",
                        "parts": [{"text": str(item.get("content", ""))}],
                    }
                    for item in messages
                    if item.get("role") != "system" and item.get("content")
                ]
            else:
                contents = [{"role": "user", "parts": [{"text": user}]}]
            payload: dict[str, Any] = {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": contents or [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": 0.7, "maxOutputTokens": max_tokens},
            }
            return "The Gemini service", GEMINI_HOST, path, payload, {}, True
        parts = urlsplit(self.config.openai_base_url.rstrip("/"))
        headers = {"Authorization": f"Bearer {self.config.openai_api_key}"} if self.config.openai_api_key else {}
        if messages:
            wire_messages = [{"role": "system", "content": system}] + [
                {"role": str(item.get("role", "user")), "content": str(item.get("content", ""))}
                for item in messages
                if item.get("role") != "system" and item.get("content")
            ]
        else:
            wire_messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        payload = {
            "model": self.model,
            "stream": True,
            "temperature": 0.7,
            "max_tokens": max_tokens,
            "messages": wire_messages,
        }
        if parts.hostname in ("127.0.0.1", "localhost"):
            # LM Studio thinks by default; hidden reasoning can return empty dialogue.
            payload["reasoning_effort"] = "none"
        label = f"The local model at {self.config.openai_base_url.rstrip('/')}"
        return label, parts.netloc, f"{parts.path}/chat/completions", payload, headers, parts.scheme == "https"

    def stream(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int,
        first_token_timeout: float,
        total_timeout: float,
        opened: Callable[[ModelStream], None] | None = None,
        messages: list[dict[str, str]] | None = None,
    ) -> Iterator[str]:
        """Yield reply text. opened(stream) receives the ModelStream so another thread can cancel it."""
        label, netloc, path, payload, headers, secure = self._target(system, user, max_tokens, messages=messages)
        hint = "Check the network connection." if self.kind == "gemini" else "Start it, or change the Backend setting."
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
