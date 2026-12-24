"""Persistent NDJSON loopback server + Web Control Panel host for OblivionAIChat.

Accepts both:
- A persistent NDJSON connection from ``OblivionAIChat.dll`` (``hello``,
  ``world``, ``speech_start``, ``heard``, ``said``, ``hotkey``,
  ``vanilla_dialog``, ``checkpoint``, ``menu``, ``reset``, ``session_end`` -> pushes ``say``,
  ``cancel``, ``notice``, ``action``, ``stage``, ``chatter_suppress``).
- One-shot JSON diagnostic queries (``health``, ``capabilities``, ``smoke_test``).
"""
from __future__ import annotations
import logging as _logging

import json
import logging
import socket
import threading
import time
from typing import Any, Callable

from . import console
from .capabilities import module_snapshot
from .config import BridgeConfig
from .scene import SceneEngine
from .web_panel import WebPanelServer

log = logging.getLogger("oblivion_bridge")


class BridgeServer:
    def __init__(
        self,
        config: BridgeConfig | None = None,
        *,
        backend_factory: Callable[[], Any] | None = None,
        start_web_panel: bool | None = None,
    ) -> None:
        self.config = config or BridgeConfig.from_root()
        self.capability_snapshot = module_snapshot(self.config.root)
        self._clients_lock = threading.Lock()
        self._plugin_clients: list[socket.socket] = []
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self.bound_port: int = self.config.port

        self.engine = SceneEngine(
            self.config,
            self._broadcast,
            backend_factory=backend_factory,
        )
        enable_web = self.config.web_panel_enabled if start_web_panel is None else start_web_panel
        self.web_panel: WebPanelServer | None = (
            WebPanelServer(self.engine, self.config.host, self.config.web_panel_port)
            if enable_web
            else None
        )

    def _broadcast(self, payload: dict[str, Any]) -> None:
        wire = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        dead: list[socket.socket] = []
        with self._clients_lock:
            targets = list(self._plugin_clients)
        for sock in targets:
            try:
                sock.sendall(wire)
            except OSError:
                dead.append(sock)
        if dead:
            with self._clients_lock:
                for sock in dead:
                    if sock in self._plugin_clients:
                        self._plugin_clients.remove(sock)

    def process_one_shot(self, raw: dict[str, Any]) -> dict[str, Any] | None:
        """Handle stateless diagnostic / smoke-test requests, or return None for plugin stream messages."""
        if raw.get("health") == "OblivionAIChat" or raw.get("service") == "OblivionAIChat":
            return {
                "service": "OblivionAIChat",
                "status": "ok",
                "version": 2,
                "web_panel_port": self.web_panel.port if self.web_panel else 0,
                "canon_npc_count": self.engine.canon.count,
            }
        if raw.get("capabilities") == "OblivionAIChat":
            return {
                "service": "OblivionAIChat",
                "status": "ok",
                "version": 2,
                "framework": "oblivion-native",
                **self.capability_snapshot,
            }
        if raw.get("smoke_test"):
            npc = str(raw.get("npc_name") or "Imperial Watch")
            msg = str(raw.get("player_message") or "Give me a brief greeting.")
            return self.engine.run_smoke_test(npc, msg)
        return None

    def start_background(self) -> tuple[int, int]:
        """Bind TCP listener (+ optional Web Control Panel) and serve on a daemon thread.

        Returns ``(bridge_port, web_panel_port)``.
        """
        self._bind_listener()
        web_port = self.web_panel.start() if self.web_panel is not None else 0
        thread = threading.Thread(target=self._accept_loop, name="bridge-accept", daemon=True)
        thread.start()
        return self.bound_port, web_port

    def _bind_listener(self) -> None:
        if self._listener is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # On Windows, SO_REUSEADDR allows silent double-binding behind a stale listener;
        # SO_EXCLUSIVEADDRUSE guarantees our bridge exclusively owns the port.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.config.host, self.config.port))
        sock.listen(16)
        sock.settimeout(0.5)
        self._listener = sock
        self.bound_port = int(sock.getsockname()[1])

    def serve_forever(self) -> None:
        self._bind_listener()
        if self.web_panel is not None:
            try:
                self.web_panel.start()
            except OSError:
                log.warning("Could not bind Web Control Panel on %s:%s", self.config.host, self.config.web_panel_port)
        self._accept_loop()

    def _accept_loop(self) -> None:
        assert self._listener is not None
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                raise
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    # The socket reader must never stop reading: Oblivion's plugin used to write from the game's main thread, and
    # while this thread ran scene logic the socket filled and the game froze for seconds (2026-12-15 15:28:02-06).
    # Messages are handled on their own thread; a newer world snapshot replaces one not yet handled.
    def _queue_message(self, msg: dict) -> None:
        import collections
        with self._msg_cond_lock():
            q = self._msg_queue
            if str(msg.get("type") or "") == "world":
                for i, old in enumerate(q):
                    if str(old.get("type") or "") == "world":
                        q[i] = msg
                        self._msg_cond.notify()
                        return
            q.append(msg)
            self._msg_cond.notify()

    def _msg_cond_lock(self):
        if not hasattr(self, "_msg_cond"):
            import collections
            self._msg_cond = threading.Condition()
            self._msg_queue = collections.deque()
            threading.Thread(target=self._message_worker, name="plugin-messages", daemon=True).start()
        return self._msg_cond

    def _message_worker(self) -> None:
        while not self._stop.is_set():
            with self._msg_cond:
                while not self._msg_queue and not self._stop.is_set():
                    self._msg_cond.wait(0.5)
                if not self._msg_queue:
                    continue
                msg = self._msg_queue.popleft()
            started = time.monotonic()
            try:
                self.engine.handle_message(msg)
            except Exception:
                log.exception("Unhandled error processing plugin message %r", msg.get("type"))
                console.feed(f"Error handling {msg.get('type', 'message')} (see bridge.log).", "error")
            took = time.monotonic() - started
            if took >= 1.0:
                log.warning("Handling plugin message %r took %.1f s (the game no longer waits on it)", msg.get("type"), took)

    def _handle_client(self, client: socket.socket) -> None:
        registered = False
        session_end_seen = False
        buffer = b""
        try:
            client.settimeout(30.0)
            while not self._stop.is_set():
                try:
                    chunk = client.recv(16384)
                except socket.timeout:
                    # The plugin connects at launch but sends nothing until a save is loaded, so dropping a quiet
                    # client every 30 s made it reconnect over and over at the main menu (OblivionAIChat.log).
                    continue
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        client.sendall(b'{"error":"invalid_json","detail":"Request is not valid JSON."}\n')
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if str(msg.get("type") or "").strip().lower() == "session_end":
                        session_end_seen = True
                    one_shot = self.process_one_shot(msg)
                    if one_shot is not None:
                        client.sendall((json.dumps(one_shot, ensure_ascii=False) + "\n").encode("utf-8"))
                        if not registered:
                            return
                        continue
                    if not registered:
                        registered = True
                        client.settimeout(5.0)
                        with self._clients_lock:
                            self._plugin_clients.append(client)
                        log.info("Plugin persistent NDJSON client connected.")
                        console.feed("Oblivion plugin connected.", "quiet")
                    self._queue_message(msg)
        except OSError as err:
            if registered and not self._stop.is_set():
                log.warning("Plugin NDJSON socket error: %s", err)
        except Exception:
            log.exception("Unexpected error in plugin client loop.")
            console.feed("Unexpected bridge client error (see bridge.log).", "error")
        finally:
            if registered:
                with self._clients_lock:
                    if client in self._plugin_clients:
                        self._plugin_clients.remove(client)
                if not session_end_seen and not self._stop.is_set():
                    self.engine.handle_message({"type": "session_end", "reason": "connection_lost"})
                log.info("Plugin persistent NDJSON client disconnected.")
                if not self._stop.is_set():
                    console.feed("Oblivion plugin disconnected; waiting for reconnect...", "warn")
            try:
                client.close()
            except OSError as _err:
                _logging.getLogger("oblivion_bridge").warning("[server.py:210] failed: client.close(): %r", _err)
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError as _err:
                _logging.getLogger("oblivion_bridge").warning("[server.py:218] failed: self._listener.close(): %r", _err)
                pass
            self._listener = None
        with self._clients_lock:
            clients = list(self._plugin_clients)
            self._plugin_clients.clear()
        for sock in clients:
            try:
                sock.close()
            except OSError as _err:
                _logging.getLogger("oblivion_bridge").warning("[server.py:227] failed: sock.close(): %r", _err)
                pass
        if self.web_panel is not None:
            self.web_panel.stop()
        self.engine.stop()
