"""Panoramica (views/overview.js) in a real browser.

The numbers come from the seed (tests/browser/seed.py), counted again here
straight from the database and cross-checked with GET api/dashboard.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect

from src import db

KPI_TOTALS = ("total", "done", "failed", "refused")
# delivered requests only; "Non registrato" = done without a stored type
MEDIA_LABELS = ("Video", "Audio", "Foto", "Album", "Non registrato")
NO_OVERFLOW = "() => document.documentElement.scrollWidth <= innerWidth + 1"
# JavaScript values that must never reach the page as text (texts are glued
# together without spaces; "(?<!n)" skips "annullata" and friends)
LEAKED_VALUES = re.compile(r"(?<!n)null|undefined|NaN")


def assert_route(locator, view: str, start: str, **query: str) -> None:
    """The link goes to ``#/<view>?<query>&from=<start>``; ``from`` is the page's
    own window start, a few seconds away from the one the test read."""
    link = locator.get_attribute("href") or ""
    match = re.fullmatch(rf"#/{view}\?(.*)", link)
    assert match, link
    params = {key: values[0] for key, values in parse_qs(match.group(1)).items()}
    moment = params.pop("from")
    assert params == query, link
    delta = datetime.fromisoformat(moment) - datetime.fromisoformat(start)
    assert abs(delta.total_seconds()) < 30, (moment, start)


def click_bar(page, selector: str) -> None:
    """Click the middle of the first bar of a Chart.js canvas."""
    canvas = page.locator(selector)
    canvas.scroll_into_view_if_needed()
    point = canvas.evaluate("""(canvas) => {
          const bar = window.Chart.getChart(canvas).getDatasetMeta(0).data[0]
          return { x: (bar.x + bar.base) / 2, y: bar.y }
        }""")
    canvas.click(position=point)


def window_counts(seed, hours: int) -> Counter:
    """Statuses of the requests created in the last ``hours`` hours (from the DB)."""
    since = (seed.now - timedelta(hours=hours)).isoformat(timespec="microseconds")
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM requests WHERE created_at >= ?"
            " GROUP BY status",
            (since,),
        ).fetchall()
    counts = Counter({row["status"]: int(row["n"]) for row in rows})
    counts["total"] = sum(int(row["n"]) for row in rows)
    counts["refused"] = counts["rate_limited"] + counts["duplicate"]
    return counts


def kpi_value(view, key: str):
    return view.locator(f"[data-kpi={key}] .smr-kpi-value")


def assert_kpis(view, data) -> None:
    totals = data["totals"]
    for key in KPI_TOTALS:
        expect(kpi_value(view, key)).to_have_text(str(totals[key]))


# ---------------------------------------------------------------------------
# Render (both themes)
# ---------------------------------------------------------------------------
def test_overview_renders_the_seed(themed_console, api):
    console = themed_console
    page = console.page
    seed = console.server.seed
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    expect(view.locator("h1#view-overview-title")).to_have_text("Panoramica")
    assert page.title() == "Panoramica · Console SMR"

    data = api.get("/api/dashboard", params={"hours": 24, "top": 10}).json()
    expected = window_counts(seed, 24)
    for key in KPI_TOTALS:
        assert data["totals"][key] == expected[key], key
    assert data["totals"]["done"] == 10  # done_0 .. done_9 are in the last 24 hours
    assert_kpis(view, data)
    pressed = view.locator(".smr-window button[aria-pressed=true]")
    expect(pressed).to_have_text("24 ore")

    # deltas: an arrow, the text and the hidden "rispetto al periodo precedente"
    delta = view.locator("[data-kpi=done] .smr-delta")
    expect(delta.locator(".visually-hidden")).to_have_text(
        " rispetto al periodo precedente"
    )
    expect(delta.locator("i.bi")).to_have_count(1)
    rate = data["success_rate"]
    expect(view.locator("[data-kpi=done] .smr-kpi-sub")).to_contain_text("successo ")
    assert rate is not None
    # the refusal reasons: the rate limit, the pending cap and the duplicates
    reasons = {item["reason"]: item["count"] for item in data["refusal_reasons"]}
    pending = reasons.get("pending_cap", 0)
    assert pending == 1  # rate_limited_4
    expect(view.locator("[data-kpi=refused] .smr-kpi-sub")).to_have_text(
        f"limite {data['totals']['rate_limited'] - pending}"
        f" · troppe in attesa {pending}"
        f" · duplicati {data['totals']['duplicate']}"
    )
    expect(view.locator("[data-kpi=duration] .smr-kpi-sub")).to_contain_text("p95 ")
    expect(view.locator("[data-kpi=bytes] .smr-kpi-sub")).to_contain_text("inviati ")

    # service strip
    worker = view.locator("[data-strip=worker]")
    expect(worker).to_contain_text("Worker attivo")
    expect(worker).to_contain_text("ultimo segnale")
    expect(worker.locator("[data-field=jobs]")).to_have_text("1/2 job in esecuzione")
    current = data["current"]
    queue = view.locator("[data-strip=queue]")
    expect(queue.locator("[data-field=queued]")).to_have_text(
        f"{current['queued']} in coda"
    )
    expect(queue.locator("[data-field=running]")).to_have_text(
        f"{current['running']} in esecuzione"
    )
    expect(queue.locator("a")).to_have_attribute("href", "#/queue")
    chats = view.locator("[data-strip=chats]")
    expect(chats.locator("[data-field=limited]")).to_have_text("1")
    expect(chats.locator("a")).to_have_attribute("href", "#/chats?blocked=1")
    expect(view.locator("[data-strip=live]")).to_contain_text("In tempo reale")
    expect(view).not_to_contain_text(LEAKED_VALUES)
    # the chats nav badge comes from current.limited_chats
    expect(page.locator("#navList [data-badge-for=chats]")).to_have_text("1")

    # the attention list: failures of the period, top error codes, blocked chats
    start = data["window"]["start"]
    failed = view.locator("[data-attention=failed] a")
    expect(failed).to_have_text(
        f"{data['totals']['failed']} richieste fallite nel periodo"
    )
    assert_route(failed, "requests", start, status="failed")
    errors = view.locator("[data-attention^='error:']")
    expect(errors).to_have_count(min(5, len(data["error_codes"])))
    top = data["error_codes"][0]
    assert_route(
        view.locator(f"[data-attention='error:{top['error_code']}'] a"),
        "requests",
        start,
        error_code=top["error_code"],
    )
    expect(view.locator("[data-attention=chats] a")).to_have_text(
        "1 chat bloccata dal limite"
    )
    expect(view.locator(".smr-attention-empty")).to_be_hidden()

    # charts: canvas labels and the accessible tables
    canvases = view.locator(".smr-chart canvas[role=img]")
    expect(canvases).to_have_count(6)
    expect(view.locator("[data-chart=trend] canvas")).to_have_attribute(
        "aria-label", f"Andamento: {data['totals']['total']} richieste nel periodo"
    )
    summaries = view.locator("details.smr-chart-data > summary")
    expect(summaries).to_have_count(6)
    expect(summaries.first).to_have_text("Mostra i dati")
    sites = view.locator("[data-chart=providers] details table")
    for name in ("Instagram", "TikTok", "YouTube", "Reddit", "Sito non riconosciuto"):
        expect(sites).to_contain_text(name)
    # one row per site, whatever extractor keys it was recorded with
    expect(sites.locator("tbody tr")).to_have_count(len(data["sites"]))
    expect(sites.locator("tbody tr", has_text="TikTok")).to_have_count(1)
    expect(sites.locator("tbody tr", has_text="YouTube")).to_have_count(1)
    by_site = {item["site"]: item for item in data["sites"]}
    keys = Counter(
        item["provider"]
        for item in api.get(
            "/api/requests",
            params={"site": "tiktok", "created_from": data["window"]["start"]},
        ).json()["items"]
    )
    assert {"TikTok", "TikTokVM"} <= set(keys)
    assert by_site["tiktok"]["total"] == sum(keys.values())
    assert sum(item["total"] for item in data["sites"]) == data["totals"]["total"]
    expect(view.locator("[data-chart=providers] canvas")).to_have_attribute(
        "aria-label", re.compile(rf"^Siti: {len(data['sites'])} siti, il primo è ")
    )
    media = view.locator("[data-chart=media] details table")
    for label in MEDIA_LABELS:
        expect(media).to_contain_text(label)
    expect(media.locator("thead")).to_contain_text("Consegnate")
    expect(view.locator("[data-chart-card=media]")).to_contain_text(
        "Consegnate per tipo di contenuto"
    )
    media_rows = {item["media_type"] for item in data["media_types"]}
    assert {"photo", "album", "historical"} <= media_rows
    assert sum(item["total"] for item in data["media_types"]) == data["totals"]["done"]
    trend_rows = view.locator("[data-chart=trend] details table tbody tr")
    expect(trend_rows).to_have_count(len(data["timeseries"]["points"]))
    outcomes = view.locator("[data-chart=outcomes] details table")
    expect(outcomes).to_contain_text("Completate")
    expect(outcomes.locator("tbody tr").first).to_contain_text(
        str(data["totals"]["done"])
    )
    # site and error charts: the click targets are links as well
    expect(view.locator("[data-chart-card=providers] .smr-chart-link")).to_have_count(
        len(data["sites"])
    )

    # the "Mostra i dati" table opens
    view.locator("[data-chart=media] details > summary").click()
    expect(view.locator("[data-chart=media] details table")).to_be_visible()

    # contrast (WCAG AA) of labels, numbers, badges and muted text
    for selector in (
        "#view-overview [data-kpi=total] .smr-kpi-label",
        "#view-overview [data-kpi=total] .smr-kpi-value",
        "#view-overview [data-kpi=done] .smr-kpi-sub",
        "#view-overview [data-kpi=done] .smr-delta-text",
        "#view-overview [data-kpi=failed] .smr-delta-text",
        "#view-overview .smr-page-description",
        "#view-overview [data-strip=worker] .smr-pill-text",
        "#view-overview [data-strip=worker] .smr-strip-sub",
        "#view-overview .smr-strip-title",
        "#view-overview .smr-attention-text",
        "#view-overview .smr-kpi-period",
        "#view-overview details.smr-chart-data > summary",
        "#view-overview .smr-chart-link span",
        "#view-overview .smr-chart-links-label",
        "#view-overview .smr-window button[aria-pressed=true]",
        "#view-overview .smr-window button[aria-pressed=false]",
    ):
        console.assert_contrast(selector)
    view.locator("[data-chart=media] details > summary").click()
    page.evaluate("() => window.scrollTo(0, 0)")  # the sticky top bar stays on top
    console.screenshot("overview")


def test_overview_window_switch(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    view.get_by_role("button", name="7 giorni").click()
    expect(page).to_have_url(re.compile(r"#/overview\?w=7d$"))
    expect(view.locator(".smr-window button[aria-pressed=true]")).to_have_text(
        "7 giorni"
    )
    week = api.get("/api/dashboard", params={"hours": 168, "top": 10}).json()
    expected = window_counts(seed, 168)
    for key in KPI_TOTALS:
        assert week["totals"][key] == expected[key], key
    day = api.get("/api/dashboard", params={"hours": 24, "top": 10}).json()
    assert week["totals"]["total"] > day["totals"]["total"]
    assert_kpis(view, week)
    expect(view.locator(".smr-kpi-period")).to_contain_text("Ultimi 7 giorni")
    # daily buckets: the trend table has one row per day
    expect(view.locator("[data-chart=trend] details table thead")).to_contain_text(
        "Giorno"
    )
    expect(view.locator("[data-chart=trend] details table tbody tr")).to_have_count(
        len(week["timeseries"]["points"])
    )
    assert (
        page.evaluate("() => localStorage.getItem('smr-pref:overview-window')") == "7d"
    )

    # the preference survives a reload without ?w=
    console.open("#/overview", "overview")
    page.reload()
    console.wait_view("overview")
    expect(view.locator(".smr-window button[aria-pressed=true]")).to_have_text(
        "7 giorni"
    )
    assert_kpis(view, week)

    # a deep link wins over the preference
    console.goto("#/overview?w=30d")
    expect(view.locator(".smr-window button[aria-pressed=true]")).to_have_text(
        "30 giorni"
    )
    month = api.get("/api/dashboard", params={"hours": 720, "top": 10}).json()
    assert_kpis(view, month)
    view.get_by_role("button", name="24 ore").click()
    expect(page).to_have_url(re.compile(r"#/overview\?w=24h$"))
    assert_kpis(view, day)


def test_overview_attention_and_chart_links(console, api):
    page = console.page
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    data = api.get("/api/dashboard", params={"hours": 24, "top": 10}).json()
    start = data["window"]["start"]
    instagram = next(item for item in data["sites"] if item["site"] == "instagram")
    link = view.locator(
        "[data-chart-card=providers] .smr-chart-link", has_text="Instagram"
    )
    assert_route(link, "requests", start, site="instagram")
    assert instagram["total"] > 0
    unknown = view.locator(
        "[data-chart-card=providers] .smr-chart-link", has_text="Sito non riconosciuto"
    )
    assert_route(unknown, "requests", start, site="none")
    # clicking a bar of the site chart opens the filtered requests: the same
    # rows as the chart counted
    first = data["sites"][0]
    click_bar(page, "#view-overview [data-chart=providers] canvas")
    expect(page).to_have_url(
        re.compile(rf"#/requests\?site={first['site'] or 'none'}&from=")
    )
    expect(page.locator("#view-requests .smr-pager-range")).to_have_text(
        re.compile(rf" di {first['total']}$")
    )
    expect(page.locator("#requestFilters").get_by_label("Sito")).to_have_value(
        first["site"] or "none"
    )
    page.go_back()
    console.wait_view("overview")
    top = data["error_codes"][0]["error_code"]
    click_bar(page, "#view-overview [data-chart=errors] canvas")
    expect(page).to_have_url(re.compile(rf"#/requests\?error_code={top}&from="))
    page.go_back()
    console.wait_view("overview")

    view.locator("[data-attention=failed] a").click()
    expect(page).to_have_url(re.compile(r"#/requests\?status=failed&from="))
    expect(page.locator("#view-requests")).to_be_visible()
    page.go_back()
    console.wait_view("overview")
    view.locator("[data-attention=chats] a").click()
    expect(page).to_have_url(re.compile(r"#/chats\?blocked=1$"))


@pytest.mark.parametrize("gui_server_options", [{"seed": False}], indirect=True)
def test_overview_empty_database(themed_console):
    console = themed_console
    page = console.page
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    attention = view.locator(".smr-attention")
    expect(attention).to_contain_text("Tutto in ordine")
    expect(attention.locator(".bi-check2-circle")).to_have_count(1)
    expect(view.locator("[data-attention]")).to_have_count(0)
    for key in KPI_TOTALS:
        expect(kpi_value(view, key)).to_have_text("0")
    expect(view.locator("[data-kpi=done] .smr-kpi-sub")).to_have_text(
        "nessuna conclusa"
    )
    expect(view.locator("[data-kpi=duration] .smr-kpi-sub")).to_have_text(
        "nessuna richiesta completata"
    )
    empties = view.locator(".smr-chart-empty:visible")
    expect(empties).to_have_count(6)
    expect(empties.first).to_have_text("Nessun dato nel periodo")
    expect(view.locator(".smr-chart:visible")).to_have_count(0)
    expect(view.locator("[data-strip=worker]")).to_contain_text("Worker mai visto")
    expect(view).not_to_contain_text(LEAKED_VALUES)
    expect(page.locator("#navList [data-badge-for=chats]")).to_be_hidden()
    console.assert_contrast("#view-overview .smr-attention .smr-empty-title")
    console.assert_contrast("#view-overview .smr-chart-empty")
    console.screenshot("overview-empty")


def test_overview_live_updates(console):
    page = console.page
    seed = console.server.seed
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    total = int(kpi_value(view, "total").inner_text())
    page.evaluate(
        "() => { document.documentElement.dataset.testMarker = 'still-here' }"
    )

    db.create_request(seed.chats["private"], "https://example.com/live-overview")
    # coalesced, at most one reload every 5 s
    expect(kpi_value(view, "total")).to_have_text(str(total + 1), timeout=15000)

    payload = dict(seed.worker)
    payload.update(workers=3, version="9.9.9-test")
    db.set_worker_status(payload)
    worker = view.locator("[data-strip=worker]")
    expect(worker.locator("[data-field=jobs]")).to_have_text(
        "1/3 job in esecuzione", timeout=10000
    )
    expect(worker.locator("[data-field=version]")).to_have_text("versione 9.9.9-test")
    # no page reload happened
    assert (
        page.evaluate("() => document.documentElement.dataset.testMarker")
        == "still-here"
    )


def test_overview_connection_card_without_a_client_count(console_factory):
    """api/config is a snapshot taken at startup: 0 (or no) live clients are
    simply not shown (never as "null" or "0 client")."""
    console = console_factory("light", login=False)
    page = console.page

    def zero_clients(route):
        response = route.fetch()
        body = response.json()
        body["gui"]["ws_clients"] = 0
        route.fulfill(response=response, json=body)

    page.route(re.compile(r".*/api/config$"), zero_clients)
    console.login()
    console.wait_view("overview")
    live = page.locator("#view-overview [data-strip=live]")
    expect(live).to_contain_text("In tempo reale", timeout=10000)
    expect(live.locator("[data-field=clients]")).to_have_count(0)
    stray = live.locator(".smr-strip-body").evaluate(
        "(body) => [...body.childNodes].filter((node) => node.nodeType === 3).length"
    )
    assert stray == 0
    expect(page.locator("#view-overview")).not_to_contain_text(LEAKED_VALUES)


def test_overview_error_state_and_retry(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    pattern = re.compile(r".*/api/dashboard\?.*")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"guasto"}'
            ),
        )
        console.login()
        view = page.locator("#view-overview")
        expect(view).to_have_attribute("data-state", "error")
        error = view.locator(".smr-overview-error .smr-error-state")
        expect(error).to_contain_text("Impossibile caricare i dati: guasto")
        expect(view.locator(".smr-overview-body")).to_be_hidden()
        console.screenshot("overview-error")
        page.unroute(pattern)
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    expect(view.locator(".smr-overview-error")).to_be_hidden()
    expect(view.locator(".smr-overview-body")).to_be_visible()
    expect(view.locator("[data-kpi=total] .smr-kpi-value")).to_have_text(
        re.compile(r"^\d+$")
    )


def test_focus_stays_in_a_menu_opened_while_the_view_loads(console_factory):
    """The view module loads after the login: a menu opened meanwhile keeps
    the focus (core/views.js focuses the h1 after show()); navigating still
    moves the focus to the new view's title."""
    console = console_factory("light")
    page = console.page
    page.click("#themeMenuBtn")
    menu = page.locator("#themeMenu")
    checked = menu.locator("[aria-checked=true]")
    expect(checked).to_be_focused()
    console.wait_view("overview")
    page.wait_for_timeout(300)
    expect(checked).to_be_focused()
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    expect(page.locator("#themeMenuBtn")).to_be_focused()

    page.locator("#navList .smr-nav-link[data-view=queue]").click()
    console.wait_view("queue")
    expect(page.locator("#view-queue-title")).to_be_focused()
    page.locator("#navList .smr-nav-link[data-view=overview]").click()
    expect(page.locator("#view-overview-title")).to_be_focused()


def test_overview_startup_fetches_the_dashboard_once(console):
    page = console.page
    seen: list[str] = []
    page.on("request", lambda request: seen.append(request.url))
    page.reload()
    console.wait_view("overview")
    page.wait_for_timeout(700)
    dashboards = [url for url in seen if "/api/dashboard" in url]
    assert len(dashboards) == 1, dashboards
    # with the browser's time zone (the daily buckets of 7 and 30 days)
    assert dashboards[0].endswith("api/dashboard?hours=24&top=10&tz=Europe%2FRome")
    assert not [url for url in seen if url.split("?")[0].endswith("/api/config")][1:]


def test_overview_mobile_layout(mobile_console):
    console = mobile_console
    page = console.page
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    expect(view.locator(".smr-chart canvas")).to_have_count(6)
    assert page.evaluate(NO_OVERFLOW)
    # 2x2 service strip and one KPI per row
    strip = view.locator("[data-strip]")
    first, second, third = (strip.nth(i).bounding_box() for i in range(3))
    assert abs(first["y"] - second["y"]) < 2 and third["y"] > first["y"]
    kpis = view.locator("[data-kpi]")
    assert kpis.nth(1).bounding_box()["y"] > kpis.nth(0).bounding_box()["y"]
    expect(view.locator("[data-strip=worker] .smr-pill-text")).to_be_visible()
    # the status word of the cards' pills is not cut ("Worker atti...")
    cut = page.evaluate(
        "() => [...document.querySelectorAll('#view-overview [data-strip] .smr-pill-text')]"
        ".filter((el) => el.scrollWidth > el.clientWidth + 1).map((el) => el.textContent)"
    )
    assert cut == []
    console.screenshot("overview-mobile")


_SERIES_CONTRAST_JS = """
(names) => {
  const probe = document.createElement('span')
  document.body.append(probe)
  const rgb = (value) => {
    probe.style.color = value
    return getComputedStyle(probe).color.match(/\\d+(\\.\\d+)?/g).slice(0, 3).map(Number)
  }
  const lum = (c) => {
    const ch = c.map((v) => {
      const s = v / 255
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4)
    })
    return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
  }
  const root = getComputedStyle(document.documentElement)
  const surface = lum(rgb(root.getPropertyValue('--smr-surface').trim()))
  const out = {}
  for (const name of names) {
    const l = lum(rgb(root.getPropertyValue(name).trim()))
    out[name] = (Math.max(l, surface) + 0.05) / (Math.min(l, surface) + 0.05)
  }
  probe.remove()
  return out
}
"""
SERIES = [
    "--smr-series-done",
    "--smr-series-failed",
    "--smr-series-refused",
    "--smr-series-active",
    "--smr-cat-1",
    "--smr-cat-2",
    "--smr-cat-7",
]


def test_chart_series_have_3_to_1_on_the_card(themed_console):
    # the refused series and "Duplicati" were 2.57:1 and 2.15:1 in light
    console = themed_console
    console.open("#/overview", "overview")
    ratios = console.page.evaluate(_SERIES_CONTRAST_JS, SERIES)
    low = {name: round(ratio, 2) for name, ratio in ratios.items() if ratio < 3.0}
    assert low == {}, low


def test_overview_landmarks_are_the_sections_only(console):
    # every KPI and status card was a named region: 26 landmarks, most of
    # them a single number
    page = console.page
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    expect(view.locator("[data-kpi]").first).to_be_visible()
    for card in ("[data-kpi]", "[data-strip]"):
        cards = view.locator(card)
        assert cards.count() >= 4
        roles = cards.evaluate_all(
            "(els) => els.map((el) => [el.tagName, el.getAttribute('role')])"
        )
        assert all(role == ["DIV", "group"] for role in roles), roles
        # still named by their heading
        expect(cards.first).to_have_attribute("aria-labelledby", re.compile(r".+"))
    regions = page.get_by_role("region")
    names = regions.evaluate_all(
        "(els) => els.map((el) => el.getAttribute('aria-label') || el.getAttribute('aria-labelledby'))"
    )
    assert len(names) <= 12, names
