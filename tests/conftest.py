"""Shared fixtures of the whole test suite."""

from __future__ import annotations

import pytest

# Proxies of the developer's shell: yt-dlp, the fallback and the share-link
# resolver honour them (src.http_client.ytdlp_proxy), the tests must not.
_PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


@pytest.fixture(autouse=True)
def _no_environment_proxy(monkeypatch):
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
