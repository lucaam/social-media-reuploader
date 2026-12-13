"""The console shell in a real browser (foundation scenarios 1-11 and 13).

The view modules (src/static/views/) belong to other packages: where one is
missing, the router shows the placeholder. ``test_view_contract`` runs a
copy of src/static with small test views, to exercise the view contract,
the core widgets and Chart.js under the real CSP.
"""

from __future__ import annotations

import re
import shutil
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from src import db, gui
from src.gui_auth import AuthSettings

TOKEN = "admin-token-0123456789abcdef"  # the token of the gui_server fixture

UNAVAILABLE = "Questa sezione non è disponibile in questa versione"
VIEWS = [
    ("overview", "Panoramica"),
    ("queue", "Coda"),
    ("requests", "Richieste"),
    ("chats", "Chat e limiti"),
    ("activity", "Attività"),
    ("authorization", "Autorizzazioni"),
    ("access", "Accessi"),
    ("system", "Sistema"),
]
PAGE_BG = {"light": "rgb(244, 245, 247)", "dark": "rgb(15, 18, 22)"}


def available_views(page) -> set[str]:
    raw = page.locator("html").get_attribute("data-views") or ""
    return {item for item in raw.split(",") if item}


def hash_of(page) -> str:
    return "#" + page.url.split("#", 1)[1] if "#" in page.url else ""


# ---------------------------------------------------------------------------
# 1-2. Login and logout
# ---------------------------------------------------------------------------
def test_token_login(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    console.goto("#/overview")
    expect(page.locator("#tokenForm")).to_be_visible()
    expect(page.locator("#oauthLoginBtn")).to_be_hidden()
    expect(page.locator("#app")).to_be_hidden()
    console.screenshot("spa-login")
    page.click("#tokenToggle")
    expect(page.locator("#tokenInput")).to_have_attribute("type", "text")
    expect(page.locator("#tokenToggle")).to_have_attribute("aria-pressed", "true")
    page.click("#tokenToggle")
    with console.allow_console("status of 401"):
        page.fill("#tokenInput", "wrong-token")
        page.click("#tokenSubmit")
        expect(page.locator("#tokenError")).to_have_text("Token non valido")
    page.fill("#tokenInput", TOKEN)
    page.click("#tokenSubmit")
    expect(page.locator("#app")).to_be_visible()
    expect(page.locator("#loginScreen")).to_be_hidden()
    expect(page.locator("#userName")).to_have_text("Amministratore (token)")
    expect(page.locator("#userAuth")).to_have_text("Accesso con token")
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    expect(page.locator("#workerPill")).to_contain_text("Worker attivo")


def test_spa_login_screen_in_dark_mode(console_factory):
    console = console_factory("dark", login=False)
    console.goto("#/overview")
    expect(console.page.locator("#tokenForm")).to_be_visible()
    expect(console.page.locator("html")).to_have_attribute("data-bs-theme", "dark")
    console.assert_contrast("label[for=tokenInput]")
    console.screenshot("spa-login")
    # the theme menu in the corner of the login screen
    corner = console.page.locator("#loginScreen [data-theme-menu-button]")
    corner.click()
    menu = console.page.locator("#authThemeMenu")
    expect(menu).to_be_visible()
    menu.get_by_role("menuitemradio", name="Chiaro").click()
    expect(console.page.locator("html")).to_have_attribute("data-bs-theme", "light")
    expect(menu).to_be_hidden()
    expect(corner).to_be_focused()


def test_logout_then_a_revoked_session_returns_to_the_login(console, api):
    page = console.page
    page.click("#userMenuBtn")
    expect(page.locator("#userMenu")).to_be_visible()
    page.click("#logoutBtn")
    expect(page.locator("#loginScreen")).to_be_visible()
    expect(page.locator("#app")).to_be_hidden()
    console.login()
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    revoked = api.post("/api/sessions/revoke_others").json()["revoked"]
    assert revoked
    # the WebSocket re-authorises every second: it closes with 1008 and the
    # page re-checks api/me
    expect(page.locator("#loginScreen")).to_be_visible(timeout=10000)
    expect(page.locator("#loginMessage")).to_contain_text("accedi di nuovo")


def test_nothing_is_requested_while_the_logout_is_on_the_way(console_factory):
    """The overview module arrives after the server has ended the session but
    before the page has the logout answer: the view sends nothing (it would
    be answered 401, a console error)."""
    console = console_factory("light", login=False)
    page = console.page
    module: list = []
    logout: list = []
    page.route(
        re.compile(r".*/static/views/overview\.js$"),
        lambda route: module.append(route),
    )
    page.route(
        re.compile(r".*/logout$"), lambda route: logout.append((route, route.fetch()))
    )
    console.login()
    for _ in range(100):
        if module:
            break
        page.wait_for_timeout(50)
    assert module, "the overview module was never requested"
    sent: list[str] = []
    page.on("request", lambda request: sent.append(request.url))
    page.click("#userMenuBtn")
    page.click("#logoutBtn")
    for _ in range(100):
        if logout:
            break
        page.wait_for_timeout(50)
    assert logout, "no logout request"
    module[0].continue_()  # the server has already ended the session
    page.wait_for_timeout(500)
    route, answer = logout[0]
    route.fulfill(response=answer)
    expect(page.locator("#loginScreen")).to_be_visible()
    page.wait_for_timeout(300)
    assert [url for url in sent if "/api/" in url] == []


def _patch_session(page, **minutes):
    """api/me answers with a session whose deadlines are ``minutes`` from now."""
    now = datetime.now(UTC)

    def iso(delta: float) -> str:
        return (now + timedelta(minutes=delta)).isoformat().replace("+00:00", "Z")

    session = {
        "id": 99,
        "created_at": iso(-180),
        "expires_at": iso(minutes["expires"]),
        "last_seen_at": iso(minutes["idle"] - minutes["timeout"]),
        "idle_timeout_seconds": int(minutes["timeout"] * 60),
        "idle_expires_at": iso(minutes["idle"]),
    }

    def handler(route):
        response = route.fetch()
        data = response.json()
        if data.get("authenticated"):
            data["session"] = session
        route.fulfill(response=response, json=data)

    page.route(re.compile(r".*/api/me$"), handler)


@pytest.mark.parametrize(
    ("minutes", "warned"),
    [
        # api/me's idle deadline is 5 min away, but this tab has just been
        # answered: the server moved it to about 2 h from now
        ({"expires": 540, "idle": 5, "timeout": 120}, False),
        # a short idle timeout: the deadline is near even right after a request
        ({"expires": 540, "idle": 5, "timeout": 5}, True),
        # the maximum lifetime caps it
        ({"expires": 3, "idle": 120, "timeout": 120}, True),
    ],
    ids=["active-tab", "short-idle-timeout", "max-age"],
)
def test_the_session_banner_follows_this_tabs_activity(
    console_factory, minutes, warned
):
    console = console_factory("light", login=False)
    page = console.page
    seen: list[str] = []
    page.on("request", lambda request: seen.append(request.url))
    _patch_session(page, **minutes)
    console.login()
    console.wait_view("overview")
    banner = page.locator("#banner-session")
    if warned:
        expect(banner).to_contain_text("La sessione scade tra")
    else:
        page.wait_for_timeout(300)
        expect(banner).to_have_count(0)
        expect(page.locator("#sessionInfo")).to_contain_text("La sessione scade tra")
    # computed in the page: api/me is asked at the boot and after the login,
    # never polled
    assert sum(url.endswith("/api/me") for url in seen) <= 2


def test_startup_fetches_each_resource_once(console):
    page = console.page
    seen: list[str] = []
    page.on(
        "request",
        lambda request: seen.append(request.url.removeprefix(console.base_url)),
    )
    page.reload()
    console.wait_view("overview")
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    expect(page.locator("#workerPill")).to_contain_text("Worker attivo")
    page.wait_for_timeout(500)
    calls = Counter(
        url.split("?", 1)[0]
        for url in seen
        if not url.startswith("static/") and not url.startswith("#")
    )
    for path in ("config", "api/me", "api/worker", "api/config"):
        assert calls[path] == 1, (path, calls)


# ---------------------------------------------------------------------------
# 4-5. Navigation and router
# ---------------------------------------------------------------------------
def test_sidebar_lists_every_view_and_missing_modules_show_a_placeholder(console):
    page = console.page
    links = page.locator("#navList .smr-nav-link")
    expect(links).to_have_count(len(VIEWS))
    for index, (view, title) in enumerate(VIEWS):
        link = links.nth(index)
        expect(link).to_have_attribute("href", f"#/{view}")
        expect(link.locator(".smr-nav-label")).to_have_text(title)
    groups = page.locator("#navList .smr-nav-heading")
    expect(groups).to_have_text(["Monitoraggio", "Richieste", "Amministrazione"])
    present = available_views(page)
    for index, (view, title) in enumerate(VIEWS):
        links.nth(index).click()
        expect(page.locator(f"#view-{view}")).to_be_visible()
        expect(links.nth(index)).to_have_attribute("aria-current", "page")
        expect(page.locator(".smr-nav-link[aria-current=page]")).to_have_count(2)
        assert hash_of(page) == f"#/{view}"
        assert page.title() == f"{title} · Console SMR"
        if view not in present:
            console.wait_view(view)
            expect(page.locator(f"#view-{view}")).to_contain_text(UNAVAILABLE)
            if index:  # a new view: the focus moves to its title
                expect(page.locator(f"#view-{view}-title")).to_be_focused()
    console.goto("#/overview")
    console.wait_view("overview")
    if "overview" not in present:
        console.screenshot("placeholder")


def test_placeholder_in_dark_mode(themed_console):
    console = themed_console
    console.open("#/system", "system")
    if "system" not in available_views(console.page):
        expect(console.page.locator("#view-system")).to_contain_text(UNAVAILABLE)
        console.assert_contrast("#view-system .smr-empty-title")
    console.assert_contrast("#view-system-title")
    console.assert_contrast("#navList .smr-nav-link[aria-current=page]")
    console.assert_contrast("#navList .smr-nav-heading")
    console.screenshot("shell")


def test_legacy_and_unknown_hashes_are_replaced(console):
    page = console.page
    console.goto("#limits")
    expect(page.locator("#view-chats")).to_be_visible()
    assert hash_of(page) == "#/chats"
    console.goto("#events")
    expect(page.locator("#view-activity")).to_be_visible()
    assert hash_of(page) == "#/activity"
    console.goto("#/does-not-exist?x=1")
    expect(page.locator("#view-overview")).to_be_visible()
    assert hash_of(page) == "#/overview"
    console.goto("#nonsense")
    expect(page.locator("#view-overview")).to_be_visible()
    assert hash_of(page) == "#/overview"
    # the old hash was replaced, not kept in the history
    page.go_back()
    expect(page).to_have_url(re.compile(r"#/does-not-exist\?x=1$|#/overview$"))
    page.go_back()
    expect(page).to_have_url(re.compile(r"#/activity$"))


def test_skip_link_focuses_the_main_area(console):
    page = console.page
    console.open("#/queue", "queue")
    skip = page.locator(".smr-skip")
    skip.focus()
    expect(skip).to_be_visible()
    page.keyboard.press("Enter")
    expect(page.locator("#main")).to_be_focused()
    expect(page).to_have_url(re.compile(r"#/queue$"))
    expect(page.locator("#view-queue")).to_be_visible()


# ---------------------------------------------------------------------------
# 6-7. Theme and privacy
# ---------------------------------------------------------------------------
def test_the_os_dark_theme_is_applied_before_app_js(console_factory):
    console = console_factory("dark", login=False)
    page = console.page
    console.goto("#/overview", wait_until="commit")
    page.wait_for_load_state("domcontentloaded")
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "dark")
    expect(page.locator("html")).to_have_attribute("data-theme-pref", "auto")
    # without app.js at all: only static/theme.js can have done it
    with console.allow_console(r"ERR_FAILED|Failed to load|app\.js"):
        page.route(re.compile(r".*/static/app\.js.*"), lambda route: route.abort())
        page.reload(wait_until="domcontentloaded")
        expect(page.locator("html")).to_have_attribute("data-bs-theme", "dark")
        expect(page.locator("#boot")).to_be_visible()
        page.unroute(re.compile(r".*/static/app\.js.*"))


def test_theme_menu_persists_and_auto_follows_the_os(console_factory):
    console = console_factory("dark")
    page = console.page
    html = page.locator("html")
    expect(html).to_have_attribute("data-bs-theme", "dark")
    page.click("#themeMenuBtn")
    menu = page.locator("#themeMenu")
    expect(menu).to_be_visible()
    expect(menu.locator("[role=menuitemradio]")).to_have_count(3)
    expect(menu.locator("[data-theme-value=auto]")).to_have_attribute(
        "aria-checked", "true"
    )
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    expect(page.locator("#themeMenuBtn")).to_be_focused()
    page.click("#themeMenuBtn")
    menu.get_by_role("menuitemradio", name="Chiaro").click()
    expect(html).to_have_attribute("data-bs-theme", "light")
    expect(html).to_have_attribute("data-theme-pref", "light")
    expect(menu).to_be_hidden()
    page.reload()
    expect(page.locator("#app")).to_be_visible()
    expect(html).to_have_attribute("data-bs-theme", "light")
    expect(html).to_have_attribute("data-theme-pref", "light")
    page.click("#themeMenuBtn")
    expect(menu.locator("[data-theme-value=light]")).to_have_attribute(
        "aria-checked", "true"
    )
    menu.get_by_role("menuitemradio", name="Automatico (sistema)").click()
    expect(html).to_have_attribute("data-bs-theme", "dark")
    expect(html).to_have_attribute("data-theme-pref", "auto")
    page.emulate_media(color_scheme="light")
    expect(html).to_have_attribute("data-bs-theme", "light")
    page.emulate_media(color_scheme="dark")
    expect(html).to_have_attribute("data-bs-theme", "dark")


def test_the_page_background_is_the_theme_token(themed_console):
    console = themed_console
    page = console.page
    expect(page.locator("html")).to_have_attribute("data-bs-theme", console.theme)
    background = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
    assert background == PAGE_BG[console.theme]
    token = page.evaluate(
        "() => getComputedStyle(document.documentElement).getPropertyValue('--smr-page-bg').trim()"
    )
    assert token == {"light": "#f4f5f7", "dark": "#0f1216"}[console.theme]
    for selector in ("#userMenuBtn", "#livePill", "#workerPill", ".smr-brand"):
        console.assert_contrast(selector)


def test_privacy_toggle_persists(console):
    page = console.page
    html = page.locator("html")
    toggle = page.locator("#privacyToggle")
    expect(toggle).to_have_attribute("aria-pressed", "false")
    toggle.click()
    expect(html).to_have_attribute("data-privacy", "on")
    expect(toggle).to_have_attribute("aria-pressed", "true")
    page.reload()
    expect(page.locator("#app")).to_be_visible()
    expect(html).to_have_attribute("data-privacy", "on")
    expect(toggle).to_have_attribute("aria-pressed", "true")
    toggle.click()
    expect(html).not_to_have_attribute("data-privacy", "on")


_PII_TITLES_JS = """
() => [...document.querySelectorAll('.smr-pii[title], .smr-pii [title]')]
  .map((el) => el.getAttribute('title'))
"""


def test_privacy_mode_hides_the_tooltips_of_personal_data(console):
    # hovering a blurred link or description showed it in the native tooltip
    page = console.page
    toggle = page.locator("#privacyToggle")
    console.open("#/requests", "requests")
    titled = page.evaluate(_PII_TITLES_JS)
    assert any(text.startswith("https://") for text in titled), titled
    toggle.click()
    expect(page.locator("html")).to_have_attribute("data-privacy", "on")
    assert page.evaluate(_PII_TITLES_JS) == []
    # rows rendered while the mode is on (a reload, another view, a drawer)
    page.click("#refreshBtn")
    console.wait_view("requests")
    page.wait_for_timeout(300)
    assert page.evaluate(_PII_TITLES_JS) == []
    for route, view_id in (("#/chats", "chats"), ("#/access", "access")):
        console.open(route, view_id)
        assert page.evaluate(_PII_TITLES_JS) == [], route
    console.open("#/requests", "requests")
    link = page.locator("#view-requests .smr-pii.smr-external").first
    link.hover()
    assert link.get_attribute("title") is None
    # off again: the tooltips are back
    toggle.click()
    expect(page.locator("html")).not_to_have_attribute("data-privacy", "on")
    assert link.get_attribute("title", timeout=2000).startswith("https://")
    assert page.locator("[data-pii-title]").count() == 0


# ---------------------------------------------------------------------------
# 8. Global search
# ---------------------------------------------------------------------------
def test_global_search(console):
    page = console.page
    console.open("#/queue", "queue")
    search = page.locator("#globalSearchInput")
    search.fill("#12")
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"#/queue\?request=12$"))
    drawer = page.locator("#overlay-request")
    expect(drawer).to_be_visible()
    console.wait_overlay("request")
    if "request-detail" not in available_views(page):
        expect(drawer).to_contain_text(UNAVAILABLE)
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/queue$"))
    search.fill("chat: -1001")
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"#/queue\?chat=-1001$"))
    expect(page.locator("#overlay-chat")).to_be_visible()
    page.locator("#overlay-chat .smr-drawer-close").click()
    expect(page.locator("#overlay-chat")).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/queue$"))
    page.locator("#view-queue-title").focus()
    page.keyboard.press("/")
    expect(search).to_be_focused()
    expect(search).to_have_value("")
    search.fill("foo bar")
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"#/requests\?q=foo\+bar$"))
    expect(page.locator("#view-requests")).to_be_visible()


# ---------------------------------------------------------------------------
# 9. Phone layout
# ---------------------------------------------------------------------------
_OVERFLOW_JS = """
() => {
  const width = document.documentElement.clientWidth
  const out = []
  for (const el of document.querySelectorAll('.smr-topbar *')) {
    const r = el.getBoundingClientRect()
    if (r.width && r.right > width + 1) out.push(el.tagName + '#' + el.id + '.' + el.className + ' ' + Math.round(r.right))
  }
  return { scroll: document.documentElement.scrollWidth, width, out }
}
"""


@pytest.mark.parametrize("width", [768, 800, 834, 900, 992, 1024])
def test_no_page_overflow_at_tablet_widths(console_factory, width):
    # between md and lg the top bar kept every text and the user menu was
    # cut off (scrollWidth 831 at 768 px)
    console = console_factory(viewport={"width": width, "height": 800})
    page = console.page
    page.evaluate(
        "() => { document.getElementById('userMenuName').textContent = 'Amministratore (token di accesso)' }"
    )
    for route, view_id in (
        ("#/overview", "overview"),
        ("#/requests", "requests"),
        ("#/chats", "chats"),
    ):
        console.open(route, view_id)
        result = page.evaluate(_OVERFLOW_JS)
        assert result["scroll"] <= result["width"] + 1, (route, result)
        assert result["out"] == [], (route, result)
        # the status words of the pills are not cut either
        cut = page.evaluate(
            "() => [...document.querySelectorAll('.smr-topbar .smr-pill-text')]"
            ".filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => el.textContent)"
        )
        assert cut == [], (route, cut)
    if width == 768:
        console.screenshot("topbar-tablet")


def test_mobile_nav_drawer(mobile_console):
    console = mobile_console
    page = console.page
    console.wait_view("overview")
    toggle = page.locator("#navToggle")
    expect(toggle).to_be_visible()
    expect(page.locator("#sidebar")).to_be_hidden()
    expect(page.locator("#globalSearch")).to_be_hidden()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    console.screenshot("shell-mobile")
    toggle.click()
    drawer = page.locator("#navDrawer")
    expect(drawer).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(drawer.locator(".smr-nav-link")).to_have_count(len(VIEWS))
    expect(drawer.locator("#drawerSearchInput")).to_be_visible()
    console.screenshot("nav-drawer-mobile")
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    expect(toggle).to_be_focused()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    drawer.get_by_role("link", name=re.compile("^Sistema")).click()
    expect(drawer).to_be_hidden()
    expect(page.locator("#view-system")).to_be_visible()


# ---------------------------------------------------------------------------
# 10. Banners
# ---------------------------------------------------------------------------
def test_worker_banner_appears_when_the_heartbeat_disappears(console):
    page = console.page
    expect(page.locator("#workerPill")).to_contain_text("Worker attivo")
    expect(page.locator("#banner-worker")).to_have_count(0)
    with db.write() as conn:
        conn.execute("DELETE FROM worker_status")
    page.click("#refreshBtn")
    banner = page.locator("#banner-worker")
    expect(banner).to_contain_text("Nessun heartbeat", timeout=10000)
    expect(page.locator("#workerPill")).to_contain_text("Worker mai visto")
    console.assert_contrast("#banner-worker .smr-banner-text")


@pytest.mark.parametrize(
    "gui_server_options",
    [{"settings": AuthSettings.from_env({"ADMIN_TOKEN": TOKEN})}],
    indirect=True,
)
def test_config_warnings_banner(themed_console):
    console = themed_console
    page = console.page
    banner = page.locator("#banner-config")
    expect(banner).to_contain_text("avvis", timeout=10000)
    expect(banner.get_by_role("link", name="Vedi Sistema")).to_have_attribute(
        "href", "#/system"
    )
    expect(
        page.locator("#navList .smr-nav-link[data-view=system] .smr-nav-badge")
    ).to_be_visible()
    console.assert_contrast("#banner-config .smr-banner-text")
    console.screenshot("shell-banners")


# ---------------------------------------------------------------------------
# 11 and 13. CSP, Trusted Types, no external requests
# ---------------------------------------------------------------------------
def test_trusted_types_are_enforced(console):
    page = console.page
    # Chromium's own message, and the one of core/dom.js's listener
    with console.allow_console("TrustedHTML|Trusted Type|CSP violation"):
        result = page.evaluate(
            "() => { try { document.createElement('div').innerHTML = '<b>x</b>';"
            " return 'allowed' } catch (e) { return e.name } }"
        )
    assert result == "TypeError"


def test_no_csp_or_trusted_types_violations(themed_console):
    console = themed_console
    page = console.page
    messages: list[str] = []
    page.on("console", lambda message: messages.append(message.text))
    for view, _title in VIEWS:
        console.open(f"#/{view}", view)
    console.goto("#/requests?request=1")
    console.wait_overlay("request")
    page.keyboard.press("Escape")
    console.goto("#/chats?chat=-1001")
    console.wait_overlay("chat")
    page.keyboard.press("Escape")
    page.wait_for_timeout(200)
    bad = [
        text
        for text in messages
        if re.search(
            "Content Security Policy|TrustedHTML|TrustedScript|CSP violation", text
        )
    ]
    assert bad == []
    assert console.blocked == []


def test_no_external_requests(console):
    page = console.page
    for view, _title in VIEWS:
        console.open(f"#/{view}", view)
    page.click("#themeMenuBtn")
    page.locator("#themeMenu [data-theme-value=dark]").click()
    page.wait_for_timeout(200)
    assert console.blocked == []


def test_toast_on_a_failed_logout(console):
    page = console.page
    with console.allow_console("status of 500"):
        page.route(
            re.compile(r".*/logout$"),
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"guasto"}'
            ),
        )
        page.click("#userMenuBtn")
        page.click("#logoutBtn")
        toast = page.locator("#toasts .smr-toast")
        expect(toast).to_have_text("Uscita non riuscita: guasto")
        expect(toast).to_have_attribute("role", "alert")
        page.unroute(re.compile(r".*/logout$"))
    expect(page.locator("#app")).to_be_visible()
    toast.locator(".btn-close").click()
    expect(toast).to_have_count(0)


# ---------------------------------------------------------------------------
# The view contract, with test views in a copy of src/static
# ---------------------------------------------------------------------------
TEST_VIEW = """
import { get, post } from '../core/api.js'
import { runAction } from '../core/actions.js'
import { statusBadge, requestLink } from '../core/badges.js'
import { createChart } from '../core/charts.js'
import { confirmDialog, formDialog } from '../core/dialog.js'
import { h } from '../core/dom.js'
import { dataTable } from '../core/table.js'
import { toast } from '../core/toast.js'

export default function createView (ctx) {
  const confirmBtn = h('button', { type: 'button', class: 'btn btn-outline-danger', id: 'testConfirm' }, 'Annulla tutto…')
  const formBtn = h('button', { type: 'button', class: 'btn btn-primary', id: 'testForm' }, 'Modulo…')
  ctx.header({ title: 'Panoramica', description: 'Vista di prova', actions: [confirmBtn, formBtn] })
  const table = dataTable({
    caption: 'Richieste di prova',
    columns: [
      { key: 'id', label: 'ID', sort: 'id', render: (row) => requestLink(row.id) },
      { key: 'status', label: 'Stato', render: (row) => statusBadge(row.status, { deferred: row.deferred }) },
      { key: 'url', label: 'Link', render: (row) => row.url }
    ],
    rowKey: (row) => row.id,
    selectable: true,
    sort: { key: 'id', order: 'desc' },
    onSort: () => {}
  })
  const chartHost = h('div', { id: 'testChart' })
  ctx.root.append(h('div', { class: 'card smr-card' }, h('div', { class: 'card-body' }, table.el, chartHost)))
  let chart = null
  const data = ctx.resource((signal) => get('api/requests', { limit: 5 }, { signal }), {
    primary: true,
    reloadOn: ['request_created', 'request_status'],
    onLoading: (busy) => { if (busy) table.setLoading() },
    onData: (page) => {
      table.setRows(page.items)
      const build = () => ({
        type: 'bar',
        data: { labels: page.items.map((item) => '#' + item.id), datasets: [{ label: 'Tentativi', data: page.items.map((item) => item.attempts || 1) }] }
      })
      if (!chart) {
        chart = createChart(chartHost, {
          label: () => 'Prova: ' + page.items.length + ' richieste',
          build,
          table: () => ({ columns: ['ID', 'Tentativi'], rows: page.items.map((item) => ['#' + item.id, item.attempts || 1]) })
        })
      } else {
        chart.update()
      }
    },
    onError: (err) => table.setError(err, () => data.load({ force: true }))
  })
  confirmBtn.addEventListener('click', async () => {
    const ok = await confirmDialog({ title: 'Annullare tutto?', message: 'Prova.', confirmLabel: 'Annulla tutto', tone: 'danger' })
    if (ok) await runAction(confirmBtn, async () => ({ done: true }), { success: () => 'Fatto' })
  })
  formBtn.addEventListener('click', () => {
    const input = h('input', { id: 'testFormInput', class: 'form-control', name: 'email', attrs: { required: true } })
    formDialog({
      title: 'Aggiungi',
      body: h('div', null, h('label', { class: 'form-label', for: 'testFormInput', text: 'E-mail' }), input),
      submitLabel: 'Aggiungi',
      onSubmit: async (form) => (form.email.value === 'ok' ? true : 'Valore rifiutato')
    }).then((saved) => { if (saved) toast('Salvato', { tone: 'success' }) })
  })
  return {
    show () {},
    dispose () { if (chart) chart.destroy() }
  }
}
"""

TEST_OVERLAY = """
import { get } from '../core/api.js'
import { h } from '../core/dom.js'

export default function createOverlay (ctx) {
  let current = null
  const detail = ctx.resource((signal) => get('api/requests/' + current, null, { signal }), {
    primary: true,
    onData: (item) => {
      ctx.drawer.setTitle('Richiesta #' + item.id)
      ctx.drawer.setBody(h('p', { id: 'testOverlayUrl', text: item.url }))
      ctx.drawer.setFooter(h('button', { type: 'button', class: 'btn btn-outline-secondary', on: { click: () => ctx.close() } }, 'Chiudi pannello'))
    }
  })
  return {
    open (id) {
      current = id
      detail.load({ force: true })
    },
    close () {}
  }
}
"""


@pytest.fixture
def static_copy(tmp_path: Path) -> Path:
    target = tmp_path / "static"
    shutil.copytree(gui.STATIC_DIR, target)
    views = target / "views"
    # Only the test views: the real ones would join the registry under test.
    shutil.rmtree(views, ignore_errors=True)
    views.mkdir()
    (views / "overview.js").write_text(TEST_VIEW, encoding="utf-8")
    (views / "request-detail.js").write_text(TEST_OVERLAY, encoding="utf-8")
    return target


@pytest.fixture
def gui_server_options(request, static_copy):
    options = dict(getattr(request, "param", None) or {})
    if request.node.name.startswith("test_view_contract"):
        options["static_dir"] = str(static_copy)
    return options


def test_view_contract(themed_console):
    console = themed_console
    page = console.page
    seed = console.server.seed
    assert available_views(page) == {"overview", "request-detail"}
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    expect(view).to_have_attribute("aria-busy", "false")
    expect(view.locator("h1#view-overview-title")).to_have_text("Panoramica")
    rows = view.locator("table.smr-table tbody tr")
    expect(rows).to_have_count(5)
    expect(view.locator("th[aria-sort=descending]")).to_have_count(1)
    expect(view.locator("canvas[role=img]")).to_have_attribute(
        "aria-label", "Prova: 5 richieste"
    )
    expect(view.locator("details.smr-chart-data table tbody tr")).to_have_count(5)
    console.assert_contrast("#view-overview .smr-badge")
    console.assert_contrast("#view-overview .smr-page-description")
    console.screenshot("view-contract")

    # selection
    page.get_by_label("Seleziona tutte").check()
    expect(view.locator("table.smr-table tbody tr.table-active")).to_have_count(5)

    # destructive confirm: the cancel button has the focus; Escape cancels
    page.click("#testConfirm")
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog).to_be_visible()
    footer = dialog.locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Indietro", "Annulla tutto"])
    expect(footer.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    expect(page.locator("#testConfirm")).to_be_focused()
    page.click("#testConfirm")
    page.locator("dialog.smr-dialog .smr-dialog-footer > button").last.click()
    expect(page.locator("#toasts .smr-toast")).to_have_text("Fatto")

    # form dialog: native validation, inline error, success
    page.click("#testForm")
    form = page.locator("dialog.smr-dialog")
    expect(page.locator("#testFormInput")).to_be_focused()
    page.fill("#testFormInput", "no")
    form.get_by_role("button", name="Aggiungi").click()
    expect(form.locator(".smr-dialog-error")).to_have_text("Valore rifiutato")
    page.fill("#testFormInput", "ok")
    form.get_by_role("button", name="Aggiungi").click()
    expect(form).to_have_count(0)
    expect(page.locator("#toasts")).to_contain_text("Salvato")

    # live update: a new request reloads the primary resource
    new_id = db.create_request(seed.chats["private"], "https://example.com/live-new")
    expect(view.locator(f"tbody tr[data-key='{new_id}']")).to_have_count(
        1, timeout=10000
    )

    # overlay: deep link, readiness, Escape closes and restores the URL
    first = view.locator("table.smr-table tbody tr").first.locator("a").first
    first.click()
    expect(page).to_have_url(re.compile(rf"#/overview\?request={new_id}$"))
    console.wait_overlay("request")
    expect(page.locator("#overlay-request-title")).to_have_text(f"Richiesta #{new_id}")
    expect(page.locator("#testOverlayUrl")).to_have_text("https://example.com/live-new")
    console.screenshot("view-contract-overlay")
    page.keyboard.press("Escape")
    expect(page.locator("#overlay-request")).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/overview$"))
    expect(first).to_be_focused()

    # theme change rebuilds the chart without errors
    page.click("#themeMenuBtn")
    other = "dark" if console.theme == "light" else "light"
    page.locator(f"#themeMenu [data-theme-value={other}]").click()
    expect(page.locator("html")).to_have_attribute("data-bs-theme", other)
    expect(view.locator("canvas[role=img]")).to_have_count(1)


def test_view_contract_error_state(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    with console.allow_console("status of 500"):
        page.route(
            re.compile(r".*/api/requests\?limit=5$"),
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"rotto"}'
            ),
        )
        console.login()
        view = page.locator("#view-overview")
        expect(view).to_have_attribute("data-state", "error")
        expect(view.locator(".smr-error-state")).to_contain_text("rotto")
        page.unroute(re.compile(r".*/api/requests\?limit=5$"))
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    expect(view.locator("table.smr-table tbody tr")).to_have_count(5)


# ---------------------------------------------------------------------------
# Idle timeout: the console's own reloads are not activity
# ---------------------------------------------------------------------------
_SET_VISIBILITY_JS = """
(state) => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => state === 'hidden' })
  document.dispatchEvent(new Event('visibilitychange'))
}
"""
DASHBOARD_REQUEST = re.compile(r"/api/dashboard\?")


def _last_seen() -> str | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT last_seen_at FROM gui_sessions WHERE revoked_at IS NULL"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return row["last_seen_at"] if row else None


def _set_last_seen(value: str) -> None:
    with db.write() as conn:
        conn.execute("UPDATE gui_sessions SET last_seen_at = ?", (value,))


def test_automatic_reloads_do_not_keep_the_session_alive(console):
    # SESSION_IDLE_TIMEOUT_SECONDS must end a console left open (even in a
    # background tab): live-event, timer and visibility reloads carry the
    # background header, and the server does not touch last_seen_at for them
    page = console.page
    seed = console.server.seed
    console.open("#/overview", "overview")
    dashboards: list[str | None] = []

    def on_request(request):
        if DASHBOARD_REQUEST.search(request.url):
            dashboards.append(request.headers.get("x-smr-background"))

    page.on("request", on_request)
    seen = db.iso_from_ts(datetime.now(UTC).timestamp() - 300)
    _set_last_seen(seen)

    # a live event on a visible tab: reloaded in the background
    with page.expect_request(DASHBOARD_REQUEST, timeout=15000):
        db.create_request(seed.chats["private"], "https://example.com/idle-1")
    page.wait_for_timeout(300)
    assert dashboards and set(dashboards) == {"1"}, dashboards
    assert _last_seen() == seen

    # a hidden tab only marks the dashboard dirty
    page.evaluate(_SET_VISIBILITY_JS, "hidden")
    dashboards.clear()
    page.wait_for_timeout(5500)  # past the overview's minIntervalMs
    for n in range(2):
        db.create_request(seed.chats["private"], f"https://example.com/idle-h{n}")
        page.wait_for_timeout(3000)
    assert dashboards == []
    assert _last_seen() == seen

    # shown again: one reload of what changed, still not activity
    with page.expect_request(DASHBOARD_REQUEST, timeout=10000):
        page.evaluate(_SET_VISIBILITY_JS, "visible")
    page.wait_for_timeout(300)
    assert dashboards == ["1"], dashboards
    assert _last_seen() == seen

    # a user request is activity
    dashboards.clear()
    with page.expect_request(DASHBOARD_REQUEST, timeout=10000):
        page.click("#refreshBtn")
    expect(page.locator("#view-overview")).to_have_attribute("data-state", "ready")
    page.wait_for_timeout(300)
    assert dashboards[0] is None, dashboards
    assert _last_seen() != seen


# ---------------------------------------------------------------------------
# Control boundaries have 3:1 contrast (WCAG 1.4.11)
# ---------------------------------------------------------------------------
_BORDER_CONTRAST_JS = """
(selector) => {
  const parse = (value) => {
    const m = /rgba?\\(([^)]+)\\)/.exec(value || '')
    if (!m) return null
    const p = m[1].split(/[\\s,\\/]+/).filter(Boolean).map(Number)
    return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }
  }
  const lum = (c) => {
    const ch = [c.r, c.g, c.b].map((v) => {
      const s = v / 255
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4)
    })
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
  }
  const ratio = (a, b) => {
    const x = lum(a)
    const y = lum(b)
    return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05)
  }
  const background = (node) => {
    for (; node && node.nodeType === 1; node = node.parentElement) {
      const bg = parse(getComputedStyle(node).backgroundColor)
      if (bg && bg.a >= 1) return bg
    }
    return { r: 255, g: 255, b: 255, a: 1 }
  }
  const out = []
  for (const el of document.querySelectorAll(selector)) {
    const r = el.getBoundingClientRect()
    if (!r.width || !r.height) continue
    const border = parse(getComputedStyle(el).borderTopColor)
    const outside = background(el.parentElement)
    out.push({ el: el.outerHTML.slice(0, 80), ratio: ratio(border, outside) })
  }
  return out
}
"""
# (disabled controls are exempt)
CONTROLS = (
    "input.form-control:enabled, select.form-select:enabled,"
    " input.form-check-input:enabled:not(:checked),"
    " .smr-chip[aria-pressed=false]:enabled, .page-link:enabled"
)


@pytest.mark.parametrize("route", ["#/requests", "#/chats", "#/activity"])
def test_form_controls_have_visible_boundaries(themed_console, route):
    console = themed_console
    console.open(route, route[2:])
    results = console.page.evaluate(_BORDER_CONTRAST_JS, CONTROLS)
    assert results, "no control found"
    low = [item for item in results if item["ratio"] < 3.0]
    assert low == [], low


# ---------------------------------------------------------------------------
# Keyboard focus is visible on every button (WCAG 2.4.7)
# ---------------------------------------------------------------------------
_FOCUS_RING_JS = """
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect()
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'
  }
  const missing = []
  for (const el of document.querySelectorAll('button.btn, a.btn')) {
    if (!visible(el) || el.disabled) continue
    el.focus()
    if (document.activeElement !== el) continue
    const style = getComputedStyle(el)
    const outline = style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) >= 1
    const shadow = style.boxShadow && style.boxShadow !== 'none'
    if (!el.matches(':focus-visible') || !(outline || shadow)) {
      missing.push((el.id ? '#' + el.id : el.className) + ' ' + (el.getAttribute('aria-label') || el.textContent.trim()).slice(0, 30))
    }
  }
  document.activeElement.blur()
  return missing
}
"""


def test_every_button_shows_the_keyboard_focus(themed_console):
    console = themed_console
    page = console.page
    console.open("#/overview", "overview")
    page.locator("#globalSearchInput").focus()
    page.keyboard.press("Tab")  # keyboard modality: focus() is focus-visible
    for selector in ("#refreshBtn", "#userMenuBtn", "#sidebarCollapse"):
        page.locator(selector).focus()
        style = page.locator(selector).evaluate(
            "(el) => [getComputedStyle(el).outlineStyle, getComputedStyle(el).outlineWidth]"
        )
        assert style == ["solid", "2px"], (selector, style)
    assert page.evaluate(_FOCUS_RING_JS) == []
    # the drawers' close button
    request_id = next(iter(console.server.seed.requests.values()))
    console.goto(f"#/overview?request={request_id}")
    console.wait_overlay("request")
    page.keyboard.press("Tab")
    assert page.evaluate(_FOCUS_RING_JS) == []
    page.keyboard.press("Escape")
    # phones: the menu drawer
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#navToggle").click()
    expect(page.locator("#navDrawerClose")).to_be_visible()
    page.keyboard.press("Tab")
    assert page.evaluate(_FOCUS_RING_JS) == []
