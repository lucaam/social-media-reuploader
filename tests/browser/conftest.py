"""Browser tests of the admin GUI (Playwright for Python, Chromium).

Every test here is marked ``browser``. They run against a real uvicorn
server (a thread, a free port) on a seeded temporary database
(``tests/browser/seed.py``), with every non-local request aborted.

* Playwright missing or Chromium not installed: the tests are skipped, or
  fail when ``SMR_BROWSER_TESTS=required`` (CI). ``SMR_BROWSER_TESTS=0``
  skips them all.
* Screenshots go to ``$SMR_SCREENSHOTS_DIR`` (default
  ``<tmp>/smr-gui-screenshots``).
* Never use ``page.wait_for_function``: it needs ``unsafe-eval``, which the
  CSP blocks. Wait with ``expect(locator)...``.

Fixtures: ``browser`` (session), ``gui_server`` (+ the indirect
``gui_server_options``: ``settings``, ``seed=False``, ``static_dir``,
``ws_recheck_seconds``), ``api`` (httpx client with the bearer token),
``console`` (light, 1280x900), ``themed_console`` (light and dark),
``mobile_console`` (390x844, touch, both themes), ``console_factory``
(more consoles, e.g. logged out).
"""

from __future__ import annotations

import contextlib
import os
import re
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from src import db, gui
from src.gui_auth import AuthSettings
from tests.browser.seed import Seed, seed_database

try:
    from playwright.sync_api import Error as PWError
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover - depends on the environment
    sync_playwright = None
    expect = None
    PWError = Exception

TOKEN = "admin-token-0123456789abcdef"
BROWSER_DIR = Path(__file__).resolve().parent
SCREENSHOT_DIR = Path(
    os.environ.get("SMR_SCREENSHOTS_DIR")
    or Path(tempfile.gettempdir()) / "smr-gui-screenshots"
)
_MODE = os.environ.get("SMR_BROWSER_TESTS", "").strip().lower()
REQUIRED = _MODE == "required"
DISABLED = _MODE in ("0", "false", "no", "off")
DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}
THEMES = ["light", "dark"]
SERVER_START_SECONDS = 10.0

SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)

# Without Playwright the test modules (which import it) are not even
# collected, unless the tests are required (then the import error fails).
collect_ignore_glob = ["test_*.py"] if sync_playwright is None and not REQUIRED else []


def _unavailable(reason: str) -> None:
    if REQUIRED:
        pytest.fail(f"{reason} (SMR_BROWSER_TESTS=required)")
    pytest.skip(reason)


def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    """Mark the browser tests and run them last.

    The sync Playwright API keeps an asyncio loop running in the main thread
    until the session-scoped ``browser`` stops, so tests that call
    ``asyncio.run()`` must not come after the first browser test.
    """
    browser_items, other_items = [], []
    for item in items:
        path = Path(str(item.fspath)).resolve()
        if BROWSER_DIR not in path.parents:
            other_items.append(item)
            continue
        item.add_marker(pytest.mark.browser)
        if DISABLED:
            item.add_marker(pytest.mark.skip(reason="SMR_BROWSER_TESTS=0"))
        browser_items.append(item)
    items[:] = other_items + browser_items


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if any(SCREENSHOT_DIR.glob("*.png")):
        terminalreporter.write_line(f"GUI screenshots: {SCREENSHOT_DIR}")


# ---------------------------------------------------------------------------
# Browser and server
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def browser() -> Iterator[Any]:
    if DISABLED:
        pytest.skip("SMR_BROWSER_TESTS=0")
    if sync_playwright is None:
        _unavailable("Playwright non installato")
    try:
        playwright = sync_playwright().start()
    except Exception as exc:  # noqa: BLE001 - any start failure means "no browser"
        _unavailable(f"Playwright non avviabile: {exc}")
    try:
        chromium = playwright.chromium.launch()
    except PWError as exc:
        playwright.stop()
        _unavailable(f"Chromium non disponibile: {exc}")
    yield chromium
    chromium.close()
    playwright.stop()


@dataclass
class GuiServer:
    url: str
    seed: Seed | None
    db_path: Path
    app: Any = None


@pytest.fixture
def gui_server_options(request: Any) -> dict[str, Any]:
    """Options of ``gui_server`` (parametrize it with ``indirect=True``)."""
    return dict(getattr(request, "param", None) or {})


def _free_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    return sock


@pytest.fixture
def gui_server(
    gui_server_options: dict[str, Any], tmp_path: Path, monkeypatch: Any
) -> Iterator[GuiServer]:
    import uvicorn

    options = gui_server_options
    db_path = tmp_path / "requests.db"
    monkeypatch.setenv("REQUESTS_DB", str(db_path))
    if options.get("static_dir"):
        monkeypatch.setattr(gui, "STATIC_DIR", Path(options["static_dir"]))
    db.init_db()
    seed = seed_database() if options.get("seed", True) else None
    settings = options.get("settings") or AuthSettings(
        secret_key="k" * 40, admin_token=TOKEN
    )
    app = gui.create_app(
        settings,
        poll_interval=0.1,
        ws_recheck_seconds=float(options.get("ws_recheck_seconds", 1.0)),
    )
    sock = _free_socket()
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, lifespan="on", log_level="warning", access_log=False)
    )
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    deadline = time.monotonic() + SERVER_START_SECONDS
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            server.should_exit = True
            sock.close()
            pytest.fail("the GUI server did not start")
        time.sleep(0.02)
    try:
        yield GuiServer(
            url=f"http://127.0.0.1:{port}", seed=seed, db_path=db_path, app=app
        )
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


@pytest.fixture
def api(gui_server: GuiServer) -> Iterator[httpx.Client]:
    with httpx.Client(
        base_url=gui_server.url,
        headers={"Authorization": f"Bearer {TOKEN}"},
        timeout=10.0,
    ) as client:
        yield client


# ---------------------------------------------------------------------------
# Console (a logged-in page)
# ---------------------------------------------------------------------------
_CONTRAST_JS = """
(selector) => {
  const el = document.querySelector(selector)
  if (!el) return { error: 'no element matches ' + selector }
  const parse = (value) => {
    const m = /rgba?\\(([^)]+)\\)/.exec(value || '')
    if (!m) return null
    const p = m[1].split(/[\\s,\\/]+/).filter(Boolean).map(Number)
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }
  }
  const over = (top, bottom) => ({
    r: top.r * top.a + bottom.r * (1 - top.a),
    g: top.g * top.a + bottom.g * (1 - top.a),
    b: top.b * top.a + bottom.b * (1 - top.a),
    a: 1
  })
  const layers = []
  for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
    const bg = parse(getComputedStyle(node).backgroundColor)
    if (bg && bg.a > 0) {
      layers.push(bg)
      if (bg.a >= 1) break
    }
  }
  let bg = { r: 255, g: 255, b: 255, a: 1 }
  for (const layer of layers.reverse()) bg = over(layer, bg)
  const fg = over(parse(getComputedStyle(el).color) || { r: 0, g: 0, b: 0, a: 1 }, bg)
  const lum = (c) => {
    const ch = [c.r, c.g, c.b].map((v) => {
      const s = v / 255
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4)
    })
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
  }
  const a = lum(fg)
  const b = lum(bg)
  return { ratio: (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05), fg, bg }
}
"""


class Console:
    """A page of the console (logged in by the fixtures)."""

    def __init__(
        self,
        page: Any,
        context: Any,
        theme: str,
        server: GuiServer,
        viewport: dict[str, int],
        blocked: list[str],
    ) -> None:
        self.page = page
        self.context = context
        self.theme = theme
        self.server = server
        self.base_url = server.url + "/"
        self.viewport = viewport
        self.blocked = blocked  # aborted non-local requests
        self.errors: list[str] = []
        self._allowed: list[re.Pattern[str]] = []
        page.on("console", self._on_console)
        page.on("pageerror", lambda exc: self.errors.append(f"pageerror: {exc}"))

    def _on_console(self, message: Any) -> None:
        if message.type != "error":
            return
        text = message.text
        if any(pattern.search(text) for pattern in self._allowed):
            return
        self.errors.append(text)

    def goto(self, route: str = "#/overview", **kwargs: Any) -> Any:
        return self.page.goto(self.base_url + route, **kwargs)

    def wait_view(self, view_id: str) -> None:
        expect(self.page.locator(f"#view-{view_id}")).to_have_attribute(
            "data-state", "ready", timeout=10000
        )

    def open(self, route: str, view_id: str) -> None:
        self.goto(route)
        self.wait_view(view_id)

    def wait_overlay(self, kind: str) -> None:
        expect(self.page.locator(f"#overlay-{kind}")).to_have_attribute(
            "data-state", "ready", timeout=10000
        )

    def screenshot(self, name: str) -> Path:
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        size = self.page.viewport_size or self.viewport
        path = (
            SCREENSHOT_DIR / f"{name}-{self.theme}-{size['width']}x{size['height']}.png"
        )
        self.page.screenshot(path=str(path), full_page=True, animations="disabled")
        return path

    @contextlib.contextmanager
    def allow_console(self, pattern: str) -> Iterator[None]:
        """Console errors matching ``pattern`` (a regex) are expected inside."""
        compiled = re.compile(pattern)
        self._allowed.append(compiled)
        try:
            yield
        finally:
            # let the browser deliver the pending console messages first
            self.page.wait_for_timeout(150)
            self._allowed.remove(compiled)

    def contrast(self, selector: str) -> float:
        result = self.page.evaluate(_CONTRAST_JS, selector)
        assert "error" not in result, result["error"]
        return float(result["ratio"])

    def assert_contrast(self, selector: str, minimum: float = 4.5) -> float:
        result = self.page.evaluate(_CONTRAST_JS, selector)
        assert "error" not in result, result["error"]
        ratio = float(result["ratio"])
        assert ratio >= minimum, (
            f"contrast of {selector} is {ratio:.2f} < {minimum}"
            f" ({self.theme}: {result['fg']} on {result['bg']})"
        )
        return ratio

    def login(self) -> None:
        self.goto("#/overview")
        expect(self.page.locator("#tokenForm")).to_be_visible(timeout=10000)
        self.page.fill("#tokenInput", TOKEN)
        self.page.click("#tokenSubmit")
        expect(self.page.locator("#app")).to_be_visible(timeout=10000)
        # the shell has loaded the worker summary (stable screenshots)
        expect(self.page.locator("#workerPill[data-state]")).to_have_count(
            1, timeout=10000
        )


def new_console(
    browser: Any,
    server: GuiServer,
    theme: str,
    *,
    viewport: dict[str, int] | None = None,
    mobile: bool = False,
    login: bool = True,
) -> Console:
    """A fresh context + page (network-isolated), logged in by default."""
    size = viewport or DESKTOP
    context = browser.new_context(
        viewport=size,
        locale="it-IT",
        timezone_id="Europe/Rome",
        color_scheme=theme,
        is_mobile=mobile,
        has_touch=mobile,
    )
    blocked: list[str] = []

    def isolate(route: Any) -> None:
        if route.request.url.startswith(server.url):
            route.continue_()
        else:
            blocked.append(route.request.url)
            route.abort()

    context.route("**/*", isolate)
    page = context.new_page()
    console = Console(page, context, theme, server, size, blocked)
    if login:
        console.login()
    return console


def _finish(console: Console) -> None:
    try:
        console.page.wait_for_timeout(100)
    finally:
        console.context.close()
    assert console.errors == [], f"console errors: {console.errors}"
    assert console.blocked == [], f"external requests: {console.blocked}"


@pytest.fixture
def console(browser: Any, gui_server: GuiServer) -> Iterator[Console]:
    item = new_console(browser, gui_server, "light")
    yield item
    _finish(item)


@pytest.fixture
def console_factory(browser: Any, gui_server: GuiServer) -> Iterator[Any]:
    """``make(theme="light", viewport=None, mobile=False, login=True)``: more
    consoles (e.g. a logged-out page); each is checked like ``console``."""
    made: list[Console] = []

    def make(theme: str = "light", **kwargs: Any) -> Console:
        item = new_console(browser, gui_server, theme, **kwargs)
        made.append(item)
        return item

    yield make
    for item in made:
        _finish(item)


@pytest.fixture(params=THEMES, ids=THEMES)
def themed_console(
    request: Any, browser: Any, gui_server: GuiServer
) -> Iterator[Console]:
    item = new_console(browser, gui_server, request.param)
    yield item
    _finish(item)


@pytest.fixture(params=THEMES, ids=THEMES)
def mobile_console(
    request: Any, browser: Any, gui_server: GuiServer
) -> Iterator[Console]:
    item = new_console(browser, gui_server, request.param, viewport=PHONE, mobile=True)
    yield item
    _finish(item)
