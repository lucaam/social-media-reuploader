"""Chat e limiti (#/chats) and the chat drawer (?chat=<id>) in a real
browser: the limits, the chats table with its filters, unblocking (one chat
and all), the recent refusals, the drawer, error, themes and phones."""

from __future__ import annotations

import os
import re
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from src import db, gui

VIEW = "#view-chats"
CHAT_ROWS = f"{VIEW} .smr-chats-table tbody tr[data-key]"
REFUSAL_ROWS = f"{VIEW} .smr-refusals-table tbody tr[data-key]"
NAV_BADGE = "#navList a[href='#/chats'] .smr-nav-badge"


def drawer_screenshot(console, name: str) -> Path:
    """Like ``Console.screenshot`` but of the viewport only: a drawer is in
    the top layer, a full-page capture of a long page would hide it."""
    directory = Path(
        os.environ.get("SMR_SCREENSHOTS_DIR")
        or Path(tempfile.gettempdir()) / "smr-gui-screenshots"
    )
    directory.mkdir(parents=True, exist_ok=True)
    size = console.page.viewport_size or console.viewport
    path = directory / f"{name}-{console.theme}-{size['width']}x{size['height']}.png"
    console.page.evaluate("window.scrollTo(0, 0)")
    console.page.screenshot(path=str(path), animations="disabled")
    return path


def keys(page, selector: str) -> list[str]:
    return page.locator(selector).evaluate_all(
        "rows => rows.map((row) => row.dataset.key)"
    )


def assert_keys(page, selector: str, expected: list, timeout: float = 10.0) -> None:
    wanted = [str(item) for item in expected]
    deadline = time.monotonic() + timeout
    while True:
        found = keys(page, selector)
        if found == wanted:
            return
        if time.monotonic() > deadline:
            assert found == wanted
        page.wait_for_timeout(100)


def chat_ids(api, **params) -> list[int]:
    return [
        item["chat_id"] for item in api.get("/api/chats", params=params).json()["items"]
    ]


def blocked(api, chat_id: int) -> bool:
    return api.get(f"/api/chats/{chat_id}").json()["chat"]["blocked"]


def block(chat_id: int, minutes: int = 30) -> None:
    until = datetime.now(UTC) + timedelta(minutes=minutes)
    db.set_chat_blocked_until(chat_id, until.isoformat(timespec="microseconds"))


@pytest.fixture
def no_requeue_age(monkeypatch):
    """GUI_REQUEUE_MAX_AGE_SECONDS = 0 (request it before ``console``)."""
    monkeypatch.setattr(gui.config, "GUI_REQUEUE_MAX_AGE_SECONDS", 0, raising=False)


def test_chats_render(themed_console, api):
    console = themed_console
    page = console.page
    seed = console.server.seed
    console.open("#/chats", "chats")
    assert page.title() == "Chat e limiti · Console SMR"
    assert_keys(page, CHAT_ROWS, chat_ids(api))
    assert set(keys(page, CHAT_ROWS)) == {str(chat) for chat in seed.chats.values()}
    group = page.locator(f"{CHAT_ROWS}[data-key='{seed.chats['group']}']")
    expect(group.locator("td[data-col=limit]")).to_contain_text("Bloccata fino a")
    expect(group.locator("td[data-col=chat]")).to_contain_text("gruppo")
    expect(
        group.get_by_role("button", name=f"Sblocca la chat {seed.chats['group']}")
    ).to_be_visible()
    for name in ("private", "channel"):
        row = page.locator(f"{CHAT_ROWS}[data-key='{seed.chats[name]}']")
        expect(row.locator("td[data-col=limit]")).to_have_text("Libera")
        expect(row.get_by_role("button", name=re.compile("Sblocca"))).to_have_count(0)
    limits = page.locator(f"{VIEW} .smr-limits-list")
    expect(limits).to_contain_text("Al massimo 5 link ogni 10 minuti per chat")
    expect(limits).to_contain_text("Al massimo 20 link ogni giorno per chat")
    expect(limits).to_contain_text("Al massimo 10 richieste in attesa per chat")
    expect(limits).to_contain_text("Duplicati rifiutati per 90 minuti")
    expect(limits).to_contain_text("Ritardo massimo 1 ora")
    expect(page.locator(f"{VIEW} .smr-limits-source")).to_have_text(
        "Fonte: riportati dal worker"
    )
    expect(page.locator(NAV_BADGE)).to_have_text("1")
    expect(page.locator("#unlimitAllBtn")).to_be_enabled()
    refused = seed.counts["rate_limited"] + seed.counts["duplicate"]
    assert_keys(
        page,
        REFUSAL_ROWS,
        [
            item["id"]
            for item in api.get(
                "/api/requests",
                params={"status": "rate_limited,duplicate", "limit": 25},
            ).json()["items"]
        ],
    )
    assert len(keys(page, REFUSAL_ROWS)) == refused
    console.screenshot("chats")
    console.assert_contrast(f"{VIEW} .smr-page-description")
    console.assert_contrast(f"{VIEW} td[data-col=limit] .smr-badge span")
    console.assert_contrast(f"{VIEW} .smr-limits-source .smr-badge span")
    console.assert_contrast(f"{VIEW} .smr-limits-list li span")
    console.assert_contrast(f"{VIEW} .smr-card-description")
    console.assert_contrast(f"{VIEW} .smr-refusals-table [data-error-code] span")
    console.assert_contrast(NAV_BADGE)


def test_filters_and_sort(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/chats", "chats")
    page.get_by_label("Solo bloccate").check()
    expect(page).to_have_url(re.compile(r"#/chats\?blocked=1$"))
    assert_keys(page, CHAT_ROWS, [seed.chats["group"]])
    page.get_by_label("Solo bloccate").uncheck()
    assert_keys(page, CHAT_ROWS, chat_ids(api))

    search = page.get_by_label("Cerca una chat")
    search.fill("100")
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"q=100"))
    assert_keys(page, CHAT_ROWS, chat_ids(api, q="100"))
    search.fill("-")
    search.press("Enter")
    expect(search).to_have_class(re.compile(r"\bis-invalid\b"))
    expect(page.locator(VIEW).get_by_text("ID chat non valido")).to_be_visible()
    expect(page).to_have_url(re.compile(r"q=100"))
    search.fill("")
    search.press("Enter")
    assert_keys(page, CHAT_ROWS, chat_ids(api))

    page.get_by_label("Ordina per").select_option("total")
    expect(page).to_have_url(re.compile(r"sort=total"))
    assert_keys(page, CHAT_ROWS, chat_ids(api, sort="total", order="desc"))
    header = page.locator(f"{VIEW} .smr-chats-table th", has_text="Richieste")
    expect(header).to_have_attribute("aria-sort", "descending")
    header.get_by_role("button").click()
    expect(header).to_have_attribute("aria-sort", "ascending")
    assert_keys(page, CHAT_ROWS, chat_ids(api, sort="total", order="asc"))
    page.go_back()
    assert_keys(page, CHAT_ROWS, chat_ids(api, sort="total", order="desc"))


def test_unblock_one_chat_then_requeue_its_refusals(console, api):
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    console.open("#/chats", "chats")
    row = page.locator(f"{CHAT_ROWS}[data-key='{group}']")
    unlimit = row.get_by_role("button", name=f"Sblocca la chat {group}")

    unlimit.click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog.locator("h2")).to_have_text("Sbloccare la chat?")
    expect(dialog).to_contain_text(
        "le richieste rifiutate dai limiti della chat, una per link: la più recente,"
        " se non è più vecchia di 1 giorno"
    )
    buttons = dialog.locator(".smr-dialog-footer > button")
    expect(buttons).to_have_text(
        ["Annulla", "Solo sblocca", "Sblocca e rimetti in coda"]
    )
    expect(buttons.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    assert blocked(api, group) is True

    # "Solo sblocca"
    unlimit.click()
    dialog.get_by_role("button", name="Solo sblocca").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text("Chat sbloccata")
    assert blocked(api, group) is False
    expect(row.locator("td[data-col=limit]")).to_have_text("Libera")
    expect(page.locator("#unlimitAllBtn")).to_be_disabled()
    expect(page.locator(NAV_BADGE)).to_be_hidden()
    assert (
        api.get(f"/api/requests/{seed.requests['rate_limited_0']}").json()["status"]
        == "rate_limited"
    )

    # blocked again by the rate limiter (live), then "Sblocca e rimetti in coda"
    block(group)
    expect(row.locator("td[data-col=limit]")).to_contain_text(
        "Bloccata fino a", timeout=10000
    )
    expect(page.locator("#unlimitAllBtn")).to_be_enabled()
    expect(page.locator(NAV_BADGE)).to_have_text("1")
    row.get_by_role("button", name=f"Sblocca la chat {group}").click()
    dialog.get_by_role("button", name="Sblocca e rimetti in coda").click()
    toast = page.locator("#toasts .smr-toast").filter(has_text="rimess")
    expect(toast).to_have_text(
        re.compile(
            r"^Chat sbloccata · (1 richiesta rimessa|[2-9]\d* richieste rimesse) in coda$"
        )
    )
    assert blocked(api, group) is False
    assert (
        api.get(f"/api/requests/{seed.requests['rate_limited_0']}").json()["status"]
        == "queued"
    )
    expect(page.locator("#unlimitAllBtn")).to_be_disabled()


def test_the_focus_stays_on_the_row_after_an_unblock(console):
    # the "Sblocca" button of the row goes away once the chat is free
    page = console.page
    group = console.server.seed.chats["group"]
    console.open("#/chats", "chats")
    chat_row = page.locator(f"{CHAT_ROWS}[data-key='{group}']")
    chat_row.get_by_role("button", name=f"Sblocca la chat {group}").focus()
    page.keyboard.press("Enter")
    page.locator("dialog.smr-dialog").get_by_role("button", name="Solo sblocca").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#toasts .smr-toast")).to_have_text("Chat sbloccata")
    expect(chat_row.locator("td[data-col=limit]")).to_have_text("Libera")
    expect(chat_row.locator(":focus")).to_have_count(1)
    assert active(page) is not None


ACTIVE_JS = """
() => {
  const a = document.activeElement
  if (!a || a === document.body) return null
  return { label: a.getAttribute('aria-label') || a.textContent.trim(), tag: a.tagName }
}
"""


def active(page):
    """The focused element (aria-label or text), None when it is <body>."""
    return page.evaluate(ACTIVE_JS)


def test_unblock_every_chat(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/chats", "chats")
    button = page.locator("#unlimitAllBtn")
    button.click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog.locator("h2")).to_have_text("Sbloccare tutte le chat?")
    expect(dialog).to_contain_text(
        "le richieste rifiutate dai limiti di ogni chat, una per link: la più recente,"
        " se non è più vecchia di 1 giorno"
    )
    expect(dialog.locator(".smr-dialog-footer > button").first).to_be_focused()
    page.keyboard.press("Escape")
    assert blocked(api, seed.chats["group"]) is True
    button.click()
    dialog.get_by_role("button", name="Solo sblocca").click()
    # one chat was blocked (CONSOLE-8): the limits of all three were reset
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        "1 chat sbloccata, limiti azzerati per 3"
    )
    assert blocked(api, seed.chats["group"]) is False
    expect(button).to_be_disabled()


def test_the_requeue_option_is_off_when_the_max_age_is_zero(
    no_requeue_age, console, api
):
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    console.open("#/chats", "chats")
    page.get_by_role("button", name=f"Sblocca la chat {group}").click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog).to_contain_text("disattivato (GUI_REQUEUE_MAX_AGE_SECONDS = 0)")
    expect(dialog.locator(".smr-dialog-footer > button")).to_have_text(
        ["Annulla", "Solo sblocca"]
    )
    page.keyboard.press("Escape")
    # the same rule in the request drawer
    console.goto(f"#/chats?request={seed.requests['rate_limited_1']}")
    console.wait_overlay("request")
    page.locator("#overlay-request").get_by_role(
        "button", name="Sblocca la chat…"
    ).click()
    expect(dialog).to_contain_text("disattivato (GUI_REQUEUE_MAX_AGE_SECONDS = 0)")
    expect(
        dialog.get_by_role("button", name="Sblocca e rimetti in coda")
    ).to_have_count(0)
    page.keyboard.press("Escape")
    assert blocked(api, group) is True


def test_request_events_refresh_the_chats_counters_sparingly(console):
    # GET api/chats aggregates every request of every chat: a busy bot must
    # not make each request event reload it; a limit change still does
    page = console.page
    seed = console.server.seed
    console.open("#/chats", "chats")
    page.wait_for_timeout(1500)  # the first loads are over
    loads: list[str] = []
    page.on(
        "request",
        lambda request: (
            loads.append(request.url) if "/api/chats?" in request.url else None
        ),
    )
    for n in range(3):
        db.create_request(seed.chats["private"], f"https://example.com/burst{n}")
        page.wait_for_timeout(1000)
    page.wait_for_timeout(2000)
    assert loads == []
    with page.expect_request(re.compile(r"/api/chats\?"), timeout=10000):
        block(seed.chats["private"])
    # the counters caught up with that load
    private = page.locator(f"{CHAT_ROWS}[data-key='{seed.chats['private']}']")
    expect(private.locator("td[data-col=limit]")).to_contain_text("Bloccata fino a")


def test_recent_refusals_have_their_own_pager(console, api):
    page = console.page
    seed = console.server.seed
    for n in range(20):
        db.create_request(
            seed.chats["private"],
            f"https://www.youtube.com/watch?v=extra{n}",
            status="rate_limited",
            provider="Youtube",
            site="youtube",
            chat_type="private",
            error_code="rate_limited",
        )
    params = {"status": "rate_limited,duplicate", "limit": 25}
    total = api.get("/api/requests", params=params).json()["total"]
    assert total > 25
    console.open("#/chats", "chats")
    pager = page.get_by_role("navigation", name="Pagine dei rifiuti recenti")
    expect(pager.locator(".smr-pager-range")).to_have_text(f"1–25 di {total}")
    first_page = [
        item["id"] for item in api.get("/api/requests", params=params).json()["items"]
    ]
    assert_keys(page, REFUSAL_ROWS, first_page)
    pager.get_by_role("button", name="Pagina successiva").click()
    expect(pager.locator(".smr-pager-range")).to_have_text(f"26–{total} di {total}")
    second = api.get("/api/requests", params={**params, "offset": 25}).json()["items"]
    assert_keys(page, REFUSAL_ROWS, [item["id"] for item in second])
    assert "page" not in page.url  # the chats pager owns the URL
    # requeue from the list
    target = second[0]["id"]
    page.get_by_role(
        "button", name=f"Rimetti in coda la richiesta {target}", exact=True
    ).click()
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        "1 richiesta rimessa in coda"
    )
    assert api.get(f"/api/requests/{target}").json()["status"] == "queued"


def test_the_chat_drawer(themed_console, api):
    console = themed_console
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    detail = api.get(f"/api/chats/{group}").json()
    console.goto(f"#/chats?chat={group}")
    console.wait_overlay("chat")
    drawer = page.locator("#overlay-chat")
    expect(page.locator("#overlay-chat-title")).to_contain_text(f"Chat {group}")
    expect(page.locator("#overlay-chat-title")).to_contain_text("gruppo")
    expect(drawer.locator(".smr-cd-limit")).to_contain_text("Bloccata fino a")
    expect(drawer.locator(".smr-cd-countdown")).to_have_text(
        re.compile(r"^Ancora \d+ min")
    )
    stats = drawer.locator(".smr-cd-stat")
    expect(stats.filter(has_text="Richieste").locator("dd")).to_have_text(
        str(detail["chat"]["total"])
    )
    expect(stats.filter(has_text="Fallite").locator("dd")).to_have_text(
        str(detail["chat"]["failed"])
    )
    expect(drawer.locator(".smr-cd-breakdown", has_text="Siti")).to_contain_text(
        "YouTube"
    )
    recent = drawer.locator(".smr-cd-recent > li")
    expect(recent).to_have_count(len(detail["recent"]))
    expect(
        drawer.locator(".smr-drawer-footer").get_by_role("button", name="Sblocca…")
    ).to_be_visible()
    drawer_screenshot(console, "chat-detail")
    console.assert_contrast("#overlay-chat .smr-cd-stat > dt")
    console.assert_contrast("#overlay-chat .smr-cd-limit-text")
    console.assert_contrast("#overlay-chat .smr-cd-recent [data-status] span")

    # a recent request opens the request drawer (one drawer at a time)
    first = detail["recent"][0]["id"]
    recent.first.get_by_role("link", name=f"#{first}", exact=True).click()
    expect(page).to_have_url(re.compile(rf"#/chats\?request={first}$"))
    console.wait_overlay("request")
    expect(drawer).to_be_hidden()

    # "Vedi tutte" shows the chat's requests
    console.goto(f"#/chats?chat={group}")
    console.wait_overlay("chat")
    drawer.get_by_role("link", name=re.compile("^Vedi tutte")).click()
    expect(page).to_have_url(re.compile(rf"#/requests\?chat_id={group}$"))
    console.wait_view("requests")
    expect(drawer).to_be_hidden()
    expect(page.locator("#requestFilters").get_by_label("ID chat")).to_have_value(
        str(group)
    )

    # a breakdown link filters the requests too
    console.goto(f"#/requests?chat={group}")
    console.wait_overlay("chat")
    drawer.locator(".smr-cd-breakdown", has_text="Siti").get_by_role(
        "link", name="YouTube"
    ).click()
    expect(page).to_have_url(re.compile(rf"#/requests\?chat_id={group}&site=youtube$"))
    # every request of the site, whatever extractor key it was recorded with
    console.wait_view("requests")
    youtube = api.get(
        "/api/requests", params={"chat_id": group, "site": "youtube", "limit": 100}
    ).json()["items"]
    assert {item["provider"] for item in youtube} >= {"Youtube", "YoutubeClip"}
    assert {item["site_name"] for item in youtube} == {"YouTube"}


def test_unblock_and_cancel_the_queue_from_the_chat_drawer(console, api):
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    console.goto(f"#/chats?chat={group}")
    console.wait_overlay("chat")
    drawer = page.locator("#overlay-chat")
    drawer.get_by_role("button", name="Sblocca…").click()
    page.locator("dialog.smr-dialog").get_by_role("button", name="Solo sblocca").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text("Chat sbloccata")
    expect(drawer.locator(".smr-cd-limit")).to_contain_text("Nessun limite attivo")
    expect(drawer.get_by_role("button", name="Sblocca…")).to_have_count(0)
    assert blocked(api, group) is False

    drawer.get_by_role("button", name="Annulla la coda della chat…").click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog.locator(".smr-dialog-footer > button").first).to_be_focused()
    dialog.get_by_role("button", name="Annulla la coda della chat").click()
    expect(page.locator("#toasts .smr-toast").last).to_have_text(
        "Annullata 1 richiesta"
    )
    assert (
        api.get(f"/api/requests/{seed.requests['deferred']}").json()["status"]
        == "cancelled"
    )


def test_a_chat_that_does_not_exist(console):
    page = console.page
    with console.allow_console("status of 404"):
        console.goto("#/chats?chat=-424242")
        console.wait_overlay("chat")
        expect(page.locator("#overlay-chat")).to_contain_text(
            "Nessuna richiesta o limite per questa chat."
        )


def test_error_state_and_retry(console, api):
    page = console.page
    pattern = re.compile(r".*/api/chats\?.*")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"rotto"}'
            ),
        )
        console.goto("#/chats")
        view = page.locator(VIEW)
        expect(view).to_have_attribute("data-state", "error", timeout=10000)
        expect(view.locator(".smr-error-state")).to_contain_text("rotto")
        page.unroute(pattern)
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    assert_keys(page, CHAT_ROWS, chat_ids(api))


def test_chats_on_phones(mobile_console, api):
    console = mobile_console
    page = console.page
    seed = console.server.seed
    console.open("#/chats", "chats")
    assert_keys(page, CHAT_ROWS, chat_ids(api))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    row = page.locator(CHAT_ROWS).first
    assert row.evaluate("(tr) => getComputedStyle(tr).display") == "block"
    console.screenshot("chats-mobile")
    console.goto(f"#/chats?chat={seed.chats['group']}")
    console.wait_overlay("chat")
    box = page.locator("#overlay-chat").bounding_box()
    assert abs(box["width"] - 390) <= 1
    assert page.locator("#overlay-chat .smr-drawer-body").evaluate(
        "(el) => el.scrollWidth <= el.clientWidth + 1"
    )
    drawer_screenshot(console, "chat-detail-mobile")
