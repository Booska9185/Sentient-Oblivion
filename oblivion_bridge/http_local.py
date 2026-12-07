"""HTTP helper that never routes loopback traffic through an environment proxy.

Ensures local ``127.0.0.1`` requests to llama-server, whisper-server, and the
voice clone server never fail with proxy HTTP 400 errors.
"""
from __future__ import annotations

import urllib.request
from urllib.parse import urlsplit

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_loopback_url(req_or_url: object) -> bool:
    url = getattr(req_or_url, "full_url", req_or_url)
    host = (urlsplit(str(url)).hostname or "").strip().lower()
    return host in _LOOPBACK_HOSTS


def urlopen_local(req_or_url: object, *, timeout: float = 30.0):
    """Open ``req_or_url``, bypassing any system/env proxy for loopback hosts."""
    if is_loopback_url(req_or_url):
        return _NO_PROXY_OPENER.open(req_or_url, timeout=timeout)
    return urllib.request.urlopen(req_or_url, timeout=timeout)
