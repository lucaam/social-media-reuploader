"""Network side of the fallback: allowlists, budget and capped HTTP requests.

Every request of the fallback goes through :class:`Fetcher`:

* HTTPS only, to the sites' own hosts (:data:`PAGE_HOSTS`), redirects never
  followed (the callers read ``Location`` and check it themselves);
* the shared aiohttp session (no cookie jar: nothing is ever sent or kept),
  yt-dlp's proxy (``YTDLP_PROXY`` or ``HTTPS_PROXY``/``ALL_PROXY``) when it
  is an http(s) proxy, ``YTDLP_USER_AGENT`` or a
  browser User-Agent;
* at most :data:`REQUEST_TIMEOUT` seconds each, within the deadline of the
  whole extraction, and one unit of the platform's budget
  (``FALLBACK_RATE_LIMIT`` requests per minute, in memory);
* bodies read in streaming and cut at a cap (:data:`HTML_CAP`,
  :data:`JSON_CAP`): a body over the cap is reported as truncated and never
  parsed.

The media URLs found in the responses must pass :func:`media_url_allowed`
(the platforms' CDN hosts) before they are returned to the downloader.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

from .. import config, http_client

#: Longest wait for one HTTP request (the contract's 10 s).
REQUEST_TIMEOUT = 10.0
#: Body caps: an HTML page, a JSON API response.
HTML_CAP = 3 * 1024 * 1024
JSON_CAP = 1024 * 1024
_CHUNK = 64 * 1024
#: Window of the request budget.
BUDGET_WINDOW = 60.0
_DEFAULT_RATE_LIMIT = 30

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

#: Hosts the fallback itself requests (exact names), per platform.
PAGE_HOSTS: dict[str, frozenset[str]] = {
    "tiktok": frozenset({"www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}),
    "instagram": frozenset({"www.instagram.com"}),
}

# CDN hosts of the media URLs, fixed from the URLs of the research responses
# (December 2026): TikTok's p16/p19-common-sign.tiktokcdn-eu.com and -us.com
# (photos, covers), v16-webapp.tiktokcdn-eu.com, v19.tiktokcdn-us.com,
# v45.tiktokcdn-eu.com, v16-ies-music / v16-notes.tiktokcdn-us.com (music),
# v16/v19-webapp-prime.tiktok.com (videos); Instagram's
# scontent-*.cdninstagram.com (and *.fbcdn.net outside Europe). The
# www.tiktok.com/aweme/v1/play/ URLs of the API are not media hosts (they
# need a session) and never pass. Only these registrable domains pass (a
# lookalike such as tiktokcdn-xyz.com is anyone's): add one only once it is
# seen in real responses.
_TIKTOK_CDN_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)+tiktokcdn(?:-eu|-us)?\.com$"
    r"|^v[0-9]{1,3}(?:-[a-z0-9]+)+\.tiktok\.com$"
)
_INSTAGRAM_CDN_RE = re.compile(r"^(?:[a-z0-9-]+\.)+(?:cdninstagram\.com|fbcdn\.net)$")
_CDN_RES: dict[str, re.Pattern[str]] = {
    "tiktok": _TIKTOK_CDN_RE,
    "instagram": _INSTAGRAM_CDN_RE,
}
_MAX_URL_LENGTH = 4096


class Failure(Exception):
    """The backend cannot serve the link; ``code`` names the reason (logs)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class OverBudget(Failure):
    """No request left in the platform's budget."""

    def __init__(self) -> None:
        super().__init__("budget")


def _https_host(url: object) -> str | None:
    """Lower-case host of an ``https://`` URL on the default port, else None."""
    if not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username is not None or "@" in parts.netloc:
        return None
    if port not in (None, 443):
        return None
    host = (parts.hostname or "").lower()
    return host or None


def page_url_allowed(platform: str, url: object) -> bool:
    """Whether the fallback may request ``url`` for ``platform``."""
    host = _https_host(url)
    return host is not None and host in PAGE_HOSTS.get(platform, frozenset())


def media_url_allowed(platform: str, url: object) -> bool:
    """Whether ``url`` is an HTTPS URL on one of ``platform``'s CDN hosts."""
    host = _https_host(url)
    pattern = _CDN_RES.get(platform)
    return host is not None and pattern is not None and bool(pattern.match(host))


def proxy() -> tuple[bool, str | None]:
    """``(usable, proxy)``: the proxy yt-dlp uses, when it is http(s).

    That is ``YTDLP_PROXY`` or, without it, the environment's ``HTTPS_PROXY``
    / ``ALL_PROXY`` (yt-dlp honours them too): see
    :func:`src.http_client.ytdlp_proxy`. Another kind of proxy (socks)
    cannot be used by aiohttp: the fallback then does not run at all, so that
    it never leaves from the real IP address while yt-dlp uses the proxy.
    """
    return http_client.aiohttp_proxy()


def user_agent() -> str:
    return str(getattr(config, "YTDLP_USER_AGENT", None) or BROWSER_UA)


def rate_limit() -> int:
    try:
        value = int(getattr(config, "FALLBACK_RATE_LIMIT", _DEFAULT_RATE_LIMIT))
    except (TypeError, ValueError):
        value = _DEFAULT_RATE_LIMIT
    return max(1, value)


class Budget:
    """Requests per platform in the last :data:`BUDGET_WINDOW` seconds."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._sent: dict[str, deque[float]] = {}

    def _purge(self, platform: str, now: float) -> deque[float]:
        sent = self._sent.setdefault(platform, deque())
        while sent and now - sent[0] >= BUDGET_WINDOW:
            sent.popleft()
        return sent

    def remaining(self, platform: str) -> int:
        with self._lock:
            sent = self._purge(platform, self._clock())
            return max(0, rate_limit() - len(sent))

    def take(self, platform: str) -> bool:
        """Spend one request of ``platform``; False when none is left."""
        with self._lock:
            now = self._clock()
            sent = self._purge(platform, now)
            if len(sent) >= rate_limit():
                return False
            sent.append(now)
            return True

    def clear(self) -> None:
        with self._lock:
            self._sent.clear()


@dataclass(frozen=True)
class Response:
    status: int
    location: str | None
    content_type: str
    body: bytes
    truncated: bool

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def transport_url(url: str) -> str:
    """URL actually connected to (identity; tests point it to a local server).

    Every check (allowlists, redirects) is made on the logical ``url``.
    """
    return url


async def _read_capped(resp: aiohttp.ClientResponse, cap: int) -> tuple[bytes, bool]:
    length = resp.content_length
    if length is not None and length > cap:
        return b"", True
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await resp.content.read(_CHUNK)
        if not chunk:
            return b"".join(chunks), False
        size += len(chunk)
        if size > cap:
            return b"", True
        chunks.append(chunk)


class Fetcher:
    """Capped, budgeted HTTP GETs of one extraction (one platform)."""

    def __init__(
        self,
        platform: str,
        budget: Budget,
        *,
        deadline: float,
        proxy_url: str | None,
        clock=time.monotonic,
    ) -> None:
        self.platform = platform
        self.budget = budget
        self.deadline = deadline
        self.proxy_url = proxy_url
        self.clock = clock
        self.requests = 0

    def time_left(self) -> float:
        return self.deadline - self.clock()

    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        cap: int,
        read_body: bool = True,
    ) -> Response:
        """GET ``url`` without following redirects.

        Raises :class:`Failure` (``"url"`` outside the allowlist,
        ``"timeout"``, ``"network"``) or :class:`OverBudget`; HTTP errors are
        returned as responses.
        """
        if not page_url_allowed(self.platform, url):
            raise Failure("url", "request outside the allowed hosts")
        left = min(REQUEST_TIMEOUT, self.time_left())
        if left <= 0:
            raise Failure("timeout", "no time left")
        if not self.budget.take(self.platform):
            raise OverBudget()
        self.requests += 1
        send = {str(k): str(v) for k, v in headers.items() if k.lower() != "cookie"}
        session = await http_client.get_session()
        try:
            async with asyncio.timeout(left):
                async with session.get(
                    transport_url(url),
                    headers=send,
                    allow_redirects=False,
                    proxy=self.proxy_url,
                    timeout=http_client.request_timeout(left),
                ) as resp:
                    location = resp.headers.get("Location")
                    content_type = resp.headers.get("Content-Type", "")
                    if read_body and resp.status == 200:
                        body, truncated = await _read_capped(resp, cap)
                    else:
                        body, truncated = b"", False
                    return Response(
                        status=resp.status,
                        location=location,
                        content_type=content_type.lower(),
                        body=body,
                        truncated=truncated,
                    )
        except TimeoutError as exc:
            raise Failure("timeout", "the request timed out") from exc
        except (aiohttp.ClientError, OSError, ValueError) as exc:
            raise Failure("network", type(exc).__name__) from exc
