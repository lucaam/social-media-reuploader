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


@pytest.fixture(autouse=True)
def _open_access_policies(monkeypatch):
    """Most tests are about links, not about who may send them: the access
    policies default to "open" here. The access-control tests
    (tests/test_access*.py) set the real defaults themselves."""
    from src import config

    monkeypatch.setattr(config, "ACCESS_PRIVATE_POLICY", "open")
    monkeypatch.setattr(config, "ACCESS_GROUP_POLICY", "open")
    monkeypatch.setattr(config, "ACCESS_PENDING_GROUPS", "stay")
    monkeypatch.setattr(config, "BOT_ADMIN_IDS", ())
