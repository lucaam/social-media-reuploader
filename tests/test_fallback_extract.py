"""``fallback.extract`` against a fake site (local HTTP server, no network).

``_net.transport_url`` is pointed to a loopback aiohttp server: the fallback
still builds, checks and logs the real ``https://www.tiktok.com/...`` URLs
(allowlists, redirects), only the connection goes to the fake site, which
sees the logical host as the first path segment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from aiohttp import web

from src import config, downloader, fallback, http_client, metrics
from src.fallback import _net

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fallback"
VIDEO_ID = "6742501081818877190"
SLIDESHOW_ID = "7240568259186019630"
API_PATH = "/www.tiktok.com/player/api/v1/items"


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeSite:
    """Loopback server: ``routes[(host, path)] = handler(request)``."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], object] = {}
        self.requests: list[web.Request] = []
        self.headers: list[dict[str, str]] = []
        self.base = ""
        self._runner: web.AppRunner | None = None

    def route(self, host: str, path: str, handler) -> None:
        self.routes[(host, path)] = handler

    def json(self, host: str, path: str, data, *, status: int = 200) -> None:
        body = data if isinstance(data, str) else json.dumps(data)

        async def handler(_request):
            return web.Response(
                text=body, status=status, content_type="application/json"
            )

        self.route(host, path, handler)

    def html(self, host: str, path: str, text: str) -> None:
        async def handler(_request):
            return web.Response(
                text=text,
                content_type="text/html",
                headers={"Set-Cookie": "csrftoken=abc; Path=/; Secure"},
            )

        self.route(host, path, handler)

    def redirect(self, host: str, path: str, location: str, status: int = 302) -> None:
        async def handler(_request):
            return web.Response(status=status, headers={"Location": location})

        self.route(host, path, handler)

    def hosts(self) -> list[str]:
        return [r.path.split("/")[1] for r in self.requests]

    async def _handle(self, request: web.Request):
        self.requests.append(request)
        self.headers.append(dict(request.headers))
        _, host, rest = request.path.split("/", 2)
        handler = self.routes.get((host, "/" + rest))
        if handler is None:
            return web.Response(status=404, text="not found")
        return await handler(request)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def transport(self, url: str) -> str:
        parts = urlsplit(url)
        query = f"?{parts.query}" if parts.query else ""
        return f"{self.base}/{parts.hostname}{parts.path}{query}"


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True)
    monkeypatch.setattr(config, "INSTAGRAM_FALLBACK", True)
    monkeypatch.setattr(config, "FALLBACK_WITH_COOKIES", False)
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 30)
    monkeypatch.setattr(config, "FALLBACK_TIMEOUT", 20.0)
    monkeypatch.setattr(config, "YTDLP_PROXY", None)
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES_FROM_BROWSER", None)
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 50 * 1024 * 1024)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", 500 * 1024 * 1024)
    fallback._reset()
    yield
    fallback._reset()


@pytest.fixture
def site(monkeypatch):
    fake = FakeSite()
    monkeypatch.setattr(_net, "transport_url", fake.transport)
    return fake


def run(site: FakeSite, coro_factory):
    """Run ``coro_factory()`` with the fake site up (fresh loop and session)."""

    async def main():
        await site.start()
        try:
            return await coro_factory()
        finally:
            await http_client.close_session()
            await site.stop()

    return asyncio.run(main())


def extract(site, url, platform="tiktok", timeout=20.0):
    return run(
        site, lambda: fallback.extract(url, platform, "/unused", timeout=timeout)
    )


def timed_extract(site, url, timeout=20.0):
    """``(result, seconds spent in extract)`` (the server shutdown excluded)."""

    async def scenario():
        started = time.monotonic()
        result = await fallback.extract(url, "tiktok", "/unused", timeout=timeout)
        return result, time.monotonic() - started

    return run(site, scenario)


def counter(platform, backend, outcome) -> float:
    return metrics.FALLBACK_ATTEMPTS.labels(
        platform=platform, backend=backend, outcome=outcome
    )._value.get()


def serve_video(site: FakeSite) -> None:
    site.json(
        "www.tiktok.com", "/player/api/v1/items", fixture_text("tiktok_video.json")
    )


# ---------------------------------------------------------------------------
# TikTok
# ---------------------------------------------------------------------------
def test_tiktok_video(site):
    serve_video(site)
    before = counter("tiktok", "tiktok_player", "ok")
    info = extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}?is_from_webapp=1")
    assert info["_smr_backend"] == "tiktok_player"
    assert info["format_id"] == "normal_540_0"
    [request] = site.requests
    assert request.path == API_PATH
    assert request.query["item_ids"] == VIDEO_ID
    headers = site.headers[0]
    assert "Cookie" not in headers
    assert headers["User-Agent"] == _net.BROWSER_UA
    assert counter("tiktok", "tiktok_player", "ok") == before + 1


def test_tiktok_uses_the_configured_user_agent(site, monkeypatch):
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", "TestAgent/1.0")
    serve_video(site)
    info = extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}")
    assert site.headers[0]["User-Agent"] == "TestAgent/1.0"
    assert info["http_headers"]["User-Agent"] == "TestAgent/1.0"


def test_tiktok_slideshow_from_a_photo_link(site):
    site.json(
        "www.tiktok.com",
        "/player/api/v1/items",
        fixture_text("tiktok_slideshow_16.json"),
    )
    info = extract(site, f"https://www.tiktok.com/@a/photo/{SLIDESHOW_ID}")
    assert info["_type"] == "playlist"
    assert info["_smr_max_items"] == 17


def test_short_link_is_resolved_without_following(site):
    site.redirect(
        "vm.tiktok.com",
        "/ZMabc123/",
        f"https://www.tiktok.com/@/video/{VIDEO_ID}?_r=1&_t=x",
    )
    serve_video(site)
    info = extract(site, "https://vm.tiktok.com/ZMabc123/")
    assert info["id"] == VIDEO_ID
    assert site.hosts() == ["vm.tiktok.com", "www.tiktok.com"]
    assert site.requests[1].path == API_PATH


def test_short_link_chain_with_a_relative_location(site):
    site.redirect(
        "vt.tiktok.com", "/ZSabc123/", "https://www.tiktok.com/t/ZTdef456/", 301
    )
    site.redirect("www.tiktok.com", "/t/ZTdef456/", f"/@/photo/{SLIDESHOW_ID}")
    site.json(
        "www.tiktok.com",
        "/player/api/v1/items",
        fixture_text("tiktok_slideshow_16.json"),
    )
    info = extract(site, "https://vt.tiktok.com/ZSabc123/")
    assert info["id"] == SLIDESHOW_ID
    assert len(site.requests) == 3


@pytest.mark.parametrize(
    "location",
    [
        f"https://evil.test/@/video/{VIDEO_ID}",
        f"http://www.tiktok.com/@/video/{VIDEO_ID}",
        f"https://www.tiktok.com.evil.test/@/video/{VIDEO_ID}",
        "https://www.tiktok.com/?_r=1",  # a dead short link: the home page
        "https://[broken",
    ],
)
def test_short_link_redirects_outside_the_allowlist_are_refused(site, location):
    site.redirect("vm.tiktok.com", "/ZMabc123/", location)
    serve_video(site)
    assert extract(site, "https://vm.tiktok.com/ZMabc123/") is None
    assert site.hosts() == ["vm.tiktok.com"]  # nothing else was contacted


def test_short_link_with_too_many_redirects(site):
    site.redirect("vm.tiktok.com", "/ZM1abcd/", "https://vm.tiktok.com/ZM2abcd/")
    site.redirect("vm.tiktok.com", "/ZM2abcd/", "https://vm.tiktok.com/ZM3abcd/")
    site.redirect("vm.tiktok.com", "/ZM3abcd/", "https://vm.tiktok.com/ZM4abcd/")
    site.redirect(
        "vm.tiktok.com", "/ZM4abcd/", f"https://www.tiktok.com/@/video/{VIDEO_ID}"
    )
    serve_video(site)
    assert extract(site, "https://vm.tiktok.com/ZM1abcd/") is None
    assert len(site.requests) == 3


def test_short_link_without_redirect(site):
    site.html("vm.tiktok.com", "/ZMabc123/", "<html></html>")
    assert extract(site, "https://vm.tiktok.com/ZMabc123/") is None


def test_api_redirects_are_not_followed(site):
    site.redirect(
        "www.tiktok.com", "/player/api/v1/items", "https://www.tiktok.com/login"
    )
    assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None
    assert len(site.requests) == 1


@pytest.mark.parametrize("body", ["not json", "[1, 2]", '{"status_code": 5}', ""])
def test_broken_api_answers(site, body):
    site.json("www.tiktok.com", "/player/api/v1/items", body)
    before = counter("tiktok", "tiktok_player", "failed")
    assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None
    assert counter("tiktok", "tiktok_player", "failed") == before + 1


def test_api_http_error(site):
    site.json("www.tiktok.com", "/player/api/v1/items", "{}", status=503)
    assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None


def test_deleted_post_raises_content_unavailable(site):
    site.json(
        "www.tiktok.com",
        "/player/api/v1/items",
        fixture_text("tiktok_nil_core_data.json"),
    )
    before = counter("tiktok", "tiktok_player", "unavailable")
    with pytest.raises(downloader.ContentUnavailable):
        extract(site, "https://www.tiktok.com/@a/video/7000000000000000001")
    assert counter("tiktok", "tiktok_player", "unavailable") == before + 1


def test_oversized_response_is_cut_and_refused(site):
    big = '{"pad": "' + "x" * (_net.JSON_CAP + 10) + '"}'
    site.json("www.tiktok.com", "/player/api/v1/items", big)
    assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None


def test_oversized_streamed_response_is_cut_and_refused(site, monkeypatch):
    monkeypatch.setattr(_net, "JSON_CAP", 64 * 1024)
    sent = []

    async def endless(request):
        response = web.StreamResponse(headers={"Content-Type": "application/json"})
        response.enable_chunked_encoding()
        await response.prepare(request)
        try:
            for _ in range(10_000):  # 160 MB if nobody stops reading
                await response.write(b" " * 16384)
                sent.append(1)
        except (ConnectionResetError, RuntimeError):
            pass
        return response

    site.route("www.tiktok.com", "/player/api/v1/items", endless)
    assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None
    assert len(sent) < 1000  # the reader stopped at the cap


def test_total_timeout(site):
    async def slow(_request):
        await asyncio.sleep(2)
        return web.Response(text=fixture_text("tiktok_video.json"))

    site.route("www.tiktok.com", "/player/api/v1/items", slow)
    url = f"https://www.tiktok.com/@a/video/{VIDEO_ID}"
    result, elapsed = timed_extract(site, url, timeout=0.5)
    assert result is None
    assert elapsed < 1.5


def test_request_timeout(site, monkeypatch):
    monkeypatch.setattr(_net, "REQUEST_TIMEOUT", 0.3)

    async def slow(_request):
        await asyncio.sleep(2)
        return web.Response(text="{}")

    site.route("www.tiktok.com", "/player/api/v1/items", slow)
    result, elapsed = timed_extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}")
    assert result is None
    assert elapsed < 1.5


def test_cancellation_propagates(site):
    async def slow(_request):
        await asyncio.sleep(5)
        return web.Response(text="{}")

    site.route("www.tiktok.com", "/player/api/v1/items", slow)

    async def scenario():
        task = asyncio.ensure_future(
            fallback.extract(
                f"https://www.tiktok.com/@a/video/{VIDEO_ID}",
                "tiktok",
                "/x",
                timeout=10,
            )
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return True

    assert run(site, scenario) is True


def test_budget_exhausted_means_no_request(site, monkeypatch):
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 2)
    serve_video(site)
    url = f"https://www.tiktok.com/@a/video/{VIDEO_ID}"
    before = counter("tiktok", "tiktok_player", "budget")

    async def three():
        results = []
        for _ in range(3):
            results.append(await fallback.extract(url, "tiktok", "/x", timeout=10))
        return results

    results = run(site, three)
    assert [r is not None for r in results] == [True, True, False]
    assert len(site.requests) == 2  # the third one never reached the site
    assert counter("tiktok", "tiktok_player", "budget") == before + 1


def test_budget_exhausted_in_the_middle(site, monkeypatch):
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 1)
    site.redirect(
        "vm.tiktok.com", "/ZMabc123/", f"https://www.tiktok.com/@/video/{VIDEO_ID}"
    )
    serve_video(site)
    assert extract(site, "https://vm.tiktok.com/ZMabc123/") is None
    assert site.hosts() == ["vm.tiktok.com"]


def test_budgets_are_per_platform(site, monkeypatch):
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 1)
    serve_video(site)
    site.html(
        "www.instagram.com",
        "/p/DgQWHpclwoG/",
        fixture_text("instagram_page_photo.html"),
    )

    async def both():
        tiktok_info = await fallback.extract(
            f"https://www.tiktok.com/@a/video/{VIDEO_ID}", "tiktok", "/x", timeout=10
        )
        instagram_info = await fallback.extract(
            "https://www.instagram.com/p/DgQWHpclwoG/", "instagram", "/x", timeout=10
        )
        return tiktok_info, instagram_info

    tiktok_info, instagram_info = run(site, both)
    assert tiktok_info is not None and instagram_info is not None


def test_disabled_platform_makes_no_request(site, monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    serve_video(site)
    before = counter("tiktok", "tiktok_player", "disabled")
    assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None
    assert site.requests == []
    assert counter("tiktok", "tiktok_player", "disabled") == before + 1


def test_socks_proxy_makes_no_request(site, monkeypatch, caplog):
    monkeypatch.setattr(config, "YTDLP_PROXY", "socks5://127.0.0.1:9")
    serve_video(site)
    with caplog.at_level(logging.WARNING, logger="src.fallback"):
        assert extract(site, f"https://www.tiktok.com/@a/video/{VIDEO_ID}") is None
    assert site.requests == []
    assert "not an http(s) proxy" in caplog.text


@pytest.mark.parametrize(
    ("url", "platform"),
    [
        ("https://www.tiktok.com/@a", "tiktok"),
        ("https://www.instagram.com/example_user/", "instagram"),
        ("https://youtu.be/abc", "youtube"),
        ("", "tiktok"),
    ],
)
def test_links_without_a_post_make_no_request(site, url, platform):
    assert extract(site, url, platform) is None
    assert site.requests == []


def test_http_proxy_is_used(monkeypatch):
    """The request goes through YTDLP_PROXY (an http proxy) when it is set."""
    monkeypatch.setattr(config, "YTDLP_PROXY", "http://proxy.test:3128")
    seen = {}

    class FakeContent:
        def __init__(self) -> None:
            self.chunks = [fixture_text("tiktok_video.json").encode()]

        async def read(self, _size):
            return self.chunks.pop(0) if self.chunks else b""

    class FakeResponse:
        status = 200
        content_length = None

        def __init__(self) -> None:
            self.headers = {"Content-Type": "application/json"}
            self.content = FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeSession:
        def get(self, url, **kwargs):
            seen["url"] = url
            seen.update(kwargs)
            return FakeResponse()

    async def get_session():
        return FakeSession()

    monkeypatch.setattr(http_client, "get_session", get_session)
    info = asyncio.run(
        fallback.extract(
            f"https://www.tiktok.com/@a/video/{VIDEO_ID}", "tiktok", "/x", timeout=10
        )
    )
    assert info is not None
    assert seen["proxy"] == "http://proxy.test:3128"
    assert seen["allow_redirects"] is False
    assert seen["url"].startswith("https://www.tiktok.com/player/api/v1/items?")
    assert "Cookie" not in seen["headers"]


# ---------------------------------------------------------------------------
# Instagram
# ---------------------------------------------------------------------------
def test_instagram_page_first(site):
    site.html(
        "www.instagram.com",
        "/reel/DgXP8n6oG3b/",
        fixture_text("instagram_page_reel.html"),
    )
    info = extract(
        site, "https://www.instagram.com/reel/DgXP8n6oG3b/?igsh=abc", "instagram"
    )
    assert info["_smr_backend"] == "instagram_page"
    assert len(site.requests) == 1
    headers = site.headers[0]
    assert headers["Sec-Fetch-Dest"] == "document"
    assert headers["Sec-Fetch-Mode"] == "navigate"
    assert headers["Sec-Fetch-Site"] == "none"
    assert headers["Accept"].startswith("text/html")


def test_instagram_login_wall_then_embed(site):
    site.redirect(
        "www.instagram.com",
        "/p/BQ0eAlwhDrw/",
        "https://www.instagram.com/accounts/login/?next=%2Fp%2FBQ0eAlwhDrw%2F",
    )
    site.html(
        "www.instagram.com",
        "/p/BQ0eAlwhDrw/embed/captioned/",
        fixture_text("instagram_embed_carousel.html"),
    )
    before_failed = counter("instagram", "instagram_page", "failed")
    before_ok = counter("instagram", "instagram_embed", "ok")
    info = extract(site, "https://www.instagram.com/p/BQ0eAlwhDrw/", "instagram")
    assert info["_smr_backend"] == "instagram_embed"
    assert info["_type"] == "playlist"
    assert len(site.requests) == 2
    embed_headers = site.headers[1]
    assert embed_headers["Sec-Fetch-Dest"] == "iframe"
    assert embed_headers["Sec-Fetch-Site"] == "cross-site"
    assert "Cookie" not in embed_headers
    assert counter("instagram", "instagram_page", "failed") == before_failed + 1
    assert counter("instagram", "instagram_embed", "ok") == before_ok + 1


def test_instagram_cookies_are_never_sent_back(site):
    # the page answers with Set-Cookie but no post data: the embed request
    # that follows must not carry the cookie
    site.html("www.instagram.com", "/p/DgQWHpclwoG/", "<html>vuota</html>")
    site.html(
        "www.instagram.com",
        "/p/DgQWHpclwoG/embed/captioned/",
        fixture_text("instagram_embed_photo.html"),
    )
    info = extract(site, "https://www.instagram.com/p/DgQWHpclwoG/", "instagram")
    assert info["_smr_backend"] == "instagram_embed"
    assert all("Cookie" not in headers for headers in site.headers)


def test_instagram_both_backends_fail(site):
    assert (
        extract(site, "https://www.instagram.com/p/DgQWHpclwoG/", "instagram") is None
    )
    assert len(site.requests) == 2


def test_instagram_oversized_page(site, monkeypatch):
    monkeypatch.setattr(_net, "HTML_CAP", 1000)
    site.html(
        "www.instagram.com",
        "/p/DgQWHpclwoG/",
        fixture_text("instagram_page_photo.html"),
    )
    site.html(
        "www.instagram.com",
        "/p/DgQWHpclwoG/embed/captioned/",
        fixture_text("instagram_embed_photo.html"),
    )
    assert (
        extract(site, "https://www.instagram.com/p/DgQWHpclwoG/", "instagram") is None
    )


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def test_log_line_with_the_ytdlp_code(site, caplog):
    serve_video(site)
    url = f"https://www.tiktok.com/@a/video/{VIDEO_ID}?_t=secret"

    async def scenario():
        fallback.note_ytdlp_failure("tiktok", downloader.AuthRequired("login"))
        return await fallback.extract(url, "tiktok", "/x", timeout=10)

    with caplog.at_level(logging.INFO, logger="src.fallback"):
        assert run(site, scenario) is not None
    assert (
        f"Fallback for https://www.tiktok.com/@a/video/{VIDEO_ID}?…: "
        "yt-dlp=auth_required, backend=tiktok_player, outcome=ok"
    ) in caplog.text
    assert "secret" not in caplog.text


def test_log_line_when_ytdlp_was_skipped(site, caplog):
    site.redirect(
        "www.instagram.com",
        "/p/DgQWHpclwoG/",
        "https://www.instagram.com/accounts/login/",
    )
    with caplog.at_level(logging.INFO, logger="src.fallback"):
        extract(site, "https://www.instagram.com/p/DgQWHpclwoG/", "instagram")
    assert (
        "yt-dlp=skipped, backend=instagram_page, outcome=login_redirect" in caplog.text
    )
    assert "yt-dlp=skipped, backend=instagram_embed, outcome=http_404" in caplog.text
