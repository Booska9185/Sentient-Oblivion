"""Browser-facing contract tests for the local Oblivion control panel."""
from __future__ import annotations

import json
import re
from http.client import IncompleteRead, RemoteDisconnected
from socketserver import _SocketWriter
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

from oblivion_bridge import web_panel
from oblivion_bridge.web_panel import WebPanelServer


def test_panel_serves_browser_upgrade_contract(tmp_path) -> None:
    engine = SimpleNamespace(config=SimpleNamespace(root=tmp_path))
    server = WebPanelServer(engine, host="127.0.0.1", port=0)
    port = server.start()
    try:
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5.0) as response:
            html = response.read().decode("utf-8")
            headers = response.headers
    finally:
        server.stop()

    assert response.status == 200
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert 'name="viewport"' in html
    assert 'id="mobile-menu-toggle"' in html
    assert 'id="connection-banner"' in html
    assert "localStorage.getItem('oblivion.activeTab')" in html
    assert "window.addEventListener('hashchange'" in html
    assert "document.addEventListener('visibilitychange'" in html

    page_art = re.findall(r'class="page-art" src="/game-art\?p=([^" ]+)', html)
    assert len(page_art) == 13  # one unique banner per page, Map included
    assert len(set(page_art)) == 13
    assert 'id="status-unavailable"' in html
    assert 'no typed Quick Chat' in html


def test_status_poll_recovers_after_aborted_response(tmp_path, monkeypatch, capsys) -> None:
    snapshots = iter(({"location": "aborted poll"}, {"location": "Imperial City"}))

    def status_snapshot():
        # The third call simulates an error from the engine, before any response is written.
        snapshot = next(snapshots, None)
        if snapshot is None:
            raise ConnectionAbortedError("engine status failed")
        return snapshot

    engine = SimpleNamespace(
        config=SimpleNamespace(root=tmp_path, backend="local", openai_base_url="", stt_url="", clone_server_url=""),
        status_snapshot=status_snapshot,
    )
    write = _SocketWriter.write

    def abort_first_status_body(writer, data):
        if b"aborted poll" in data:
            raise ConnectionAbortedError("client stopped reading")
        return write(writer, data)

    monkeypatch.setattr(web_panel, "_probe_port", lambda *_: False)
    monkeypatch.setattr(_SocketWriter, "write", abort_first_status_body)
    server = WebPanelServer(engine, port=0)
    url = f"http://127.0.0.1:{server.start()}/api/status"
    try:
        with urlopen(url, timeout=5.0) as response:
            with pytest.raises(IncompleteRead):
                response.read()
        assert capsys.readouterr().err == ""

        with urlopen(url, timeout=5.0) as response:
            assert response.status == 200
            assert json.load(response)["location"] == "Imperial City"

        with pytest.raises(RemoteDisconnected):
            urlopen(url, timeout=5.0)
        assert "ConnectionAbortedError: engine status failed" in capsys.readouterr().err
    finally:
        server.stop()
