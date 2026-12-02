"""Coda (views/queue.js) in a real browser.

Seed (tests/browser/seed.py): ``processing`` runs at stage ``downloading``
(worker heartbeat), ``sending`` is being sent, ``queued_private`` and
``queued_channel`` are due, ``deferred`` waits 20 minutes; 18 failed and 5
rate-limited rows feed "Da riprovare" (the newest 20).
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from src import db

NO_OVERFLOW = "() => document.documentElement.scrollWidth <= innerWidth + 1"
# JavaScript values that must never reach the page as text (texts are glued
# together without spaces; "(?<!n)" skips "annullata" and friends)
LEAKED_VALUES = re.compile(r"(?<!n)null|undefined|NaN")


def open_queue(console):
    console.open("#/queue", "queue")
    return console.page.locator("#view-queue")


def section(view, key: str):
    return view.locator(f"[data-section={key}]")


def row(view, key: str, request_id: int):
    return section(view, key).locator(f"tbody tr[data-key='{request_id}']")


def status_of(api, request_id: int) -> str:
    return api.get(f"/api/requests/{request_id}").json()["status"]


def dialog(page):
    return page.locator("dialog.smr-dialog")


def toast(page):
    """The newest toast."""
    return page.locator("#toasts .smr-toast-body").last


# ERROR codes whose action is 'none' (labels.js): a retry cannot fix them,
# so "Rimetti in coda queste N" leaves them out (CONSOLE-13)
HOPELESS_CODES = frozenset(
    {
        "unsupported",
        "unavailable",
        "no_media",
        "forbidden",
        "invalid_request",
        "duplicate",
    }
)


def worth_retrying(rows) -> list[int]:
    """The ids "Rimetti in coda queste N" sends (views/queue.js retryWorth)."""
    return [
        row["id"]
        for row in rows
        if row["requeueable"]
        and (row["error_code"] not in HOPELESS_CODES or row["outdated"])
    ]


def worker_with_stage(seed, stage: str) -> dict:
    payload = dict(seed.worker)
    payload["running"] = [dict(item, stage=stage) for item in seed.worker["running"]]
    return payload


# ---------------------------------------------------------------------------
# Render (both themes)
# ---------------------------------------------------------------------------
def test_queue_renders_the_seed(themed_console, api):
    console = themed_console
    page = console.page
    seed = console.server.seed
    view = open_queue(console)
    expect(view.locator("h1#view-queue-title")).to_have_text("Coda")
    assert page.title() == "Coda · Console SMR"

    # worker card
    worker = section(view, "worker")
    expect(worker.locator("[data-field=state]")).to_contain_text("Worker attivo")
    expect(worker.locator("[data-field=pid]")).to_have_text("4242")
    expect(worker.locator("[data-field=mode]")).to_have_text("polling")
    expect(worker.locator("[data-field=workers]")).to_have_text("2")
    expect(worker.locator("[data-field=reported]")).to_have_text("in esecuzione")
    expect(worker.locator("[data-field=started]")).to_have_text("1 ora fa")

    # running jobs: the heartbeat stage, highlighted with aria-current=step
    running = section(view, "running")
    expect(running.locator(".smr-running-item")).to_have_count(2)
    processing = running.locator(f"li[data-key='{seed.requests['processing']}']")
    current = processing.locator(".smr-stepper > li[aria-current=step]")
    expect(current).to_have_count(1)
    expect(current).to_contain_text("Download")
    expect(processing.locator(".smr-stepper > li.done")).to_have_text(
        ["Analisi (completata)"]
    )
    expect(processing.locator(".smr-stale")).to_be_hidden()
    expect(processing).to_contain_text("instagram.com/reel/processing")
    sending = running.locator(f"li[data-key='{seed.requests['sending']}']")
    expect(sending.locator(".smr-stepper > li[aria-current=step]")).to_contain_text(
        "Invio"
    )

    # queued: position 1..n, oldest first; deferred with its start
    queued = section(view, "queued").locator("tbody tr[data-key]")
    expect(queued).to_have_count(2)
    expect(queued.nth(0)).to_have_attribute(
        "data-key", str(seed.requests["queued_private"])
    )
    expect(queued.nth(1)).to_have_attribute(
        "data-key", str(seed.requests["queued_channel"])
    )
    expect(queued.nth(0).locator("[data-col=position]")).to_have_text("1")
    expect(queued.nth(1).locator("[data-col=position]")).to_have_text("2")
    expect(queued.nth(0).locator("[data-col=created]")).to_have_text("5 minuti fa")
    deferred = row(view, "deferred", seed.requests["deferred"])
    expect(deferred.locator("[data-col=not_before]")).to_have_text(
        re.compile(r"^tra (19|20) minuti$")
    )
    expect(section(view, "queued").locator(".smr-count")).to_have_text("2")
    expect(section(view, "deferred").locator(".smr-count")).to_have_text("1")

    # retryable: the newest 20 failed or rate-limited rows, an honest button
    # (the failures a retry cannot fix are left out)
    retry = section(view, "retryable")
    expect(retry.locator("tbody tr[data-key]")).to_have_count(20)
    worth = worth_retrying(api.get("/api/queue").json()["retryable"])
    assert 0 < len(worth) < 20
    expect(retry.locator("[data-action=requeue-shown]")).to_have_text(
        f"Rimetti in coda queste {len(worth)}…"
    )
    expect(retry.get_by_role("link", name="Vedi tutte le fallite")).to_have_attribute(
        "href", "#/requests?status=failed"
    )
    too_large = row(view, "retryable", seed.requests["failed_too_large"])
    expect(too_large.locator("[data-col=status]")).to_have_text("Fallita")
    expect(too_large.locator("[data-col=error]")).to_have_text("File troppo grande")
    expect(view.locator("[data-action=cancel-all]")).to_be_enabled()
    expect(view).not_to_contain_text(LEAKED_VALUES)

    for selector in (
        "#view-queue .smr-page-description",
        "#view-queue .smr-card-description",
        "#view-queue .smr-worker-dl dt",
        "#view-queue [data-section=retryable] .smr-badge",
        "#view-queue [data-section=retryable] [data-col=error] .smr-badge",
        "#view-queue [data-section=queued] .smr-count",
        "#view-queue .smr-running-item .smr-badge",
        "#view-queue .smr-running-time",
        "#view-queue .smr-stepper > li[aria-current=step]",
        "#view-queue .smr-stepper > li:not(.done):not([aria-current])",
        "#view-queue [data-section=queued] thead th",
        "#view-queue [data-section=queued] [data-col=chat] .smr-chat-type",
        "#view-queue [data-action=cancel-all] span",
        "#view-queue [data-action=requeue-shown] span",
    ):
        console.assert_contrast(selector)
    console.screenshot("queue")


def test_queue_stage_and_elapsed_time_update_without_a_reload(console):
    page = console.page
    seed = console.server.seed
    view = open_queue(console)
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    processing = section(view, "running").locator(
        f"li[data-key='{seed.requests['processing']}']"
    )
    steps = processing.locator(".smr-stepper > li")
    expect(steps.nth(1)).to_have_attribute("aria-current", "step")
    # the same nodes must be updated in place (no reload, no re-render)
    processing.evaluate("(node) => { node.dataset.testMarker = 'same' }")
    fetched: list[str] = []
    page.on(
        "request",
        lambda request: (
            fetched.append(request.url) if "/api/queue" in request.url else None
        ),
    )

    elapsed = processing.locator(".smr-elapsed")
    before = elapsed.inner_text()
    expect(elapsed).not_to_have_text(before, timeout=3000)  # ticks every second

    db.set_worker_status(worker_with_stage(seed, "converting"))
    expect(steps.nth(2)).to_have_attribute("aria-current", "step", timeout=10000)
    expect(steps.nth(2)).to_contain_text("Conversione")
    expect(processing.locator(".smr-stepper > li.done")).to_have_count(2)
    expect(processing.locator(".smr-stage-text")).to_have_text("conversione")

    db.set_worker_status(worker_with_stage(seed, "server_fetch"))
    expect(steps.nth(1)).to_have_attribute("aria-current", "step", timeout=10000)
    expect(steps.nth(1)).to_contain_text("Download da Telegram")
    assert processing.get_attribute("data-test-marker") == "same"
    assert fetched == []


def test_queue_stale_worker_badge(console):
    page = console.page
    seed = console.server.seed
    view = open_queue(console)
    processing = section(view, "running").locator(
        f"li[data-key='{seed.requests['processing']}']"
    )
    expect(processing.locator(".smr-stale")).to_be_hidden()
    payload = dict(seed.worker, state="stopped")
    db.set_worker_status(payload)
    expect(processing.locator(".smr-stale")).to_be_visible(timeout=10000)
    expect(processing.locator(".smr-stale")).to_have_text("worker non attivo")
    expect(section(view, "worker").locator("[data-field=state]")).to_contain_text(
        "Worker fermo"
    )
    expect(page.locator("#workerPill")).to_contain_text("Worker fermo")


def test_queue_live_reload_and_details(console):
    page = console.page
    seed = console.server.seed
    view = open_queue(console)
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    page.evaluate(
        "() => { document.documentElement.dataset.testMarker = 'still-here' }"
    )
    new_id = db.create_request(
        seed.chats["private"], "https://example.com/live-queue", chat_type="private"
    )
    added = row(view, "queued", new_id)
    expect(added).to_have_count(1, timeout=10000)
    expect(added.locator("[data-col=position]")).to_have_text("3")
    expect(section(view, "queued").locator(".smr-count")).to_have_text("3")
    assert (
        page.evaluate("() => document.documentElement.dataset.testMarker")
        == "still-here"
    )
    # "Dettagli" opens the request overlay on top of the queue
    added.get_by_role("button", name=f"Dettagli della richiesta #{new_id}").click()
    expect(page).to_have_url(re.compile(rf"#/queue\?request={new_id}$"))
    console.wait_overlay("request")
    page.keyboard.press("Escape")
    expect(page.locator("#overlay-request")).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/queue$"))


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def test_the_focus_stays_in_the_table_after_a_cancel(console):
    # the row (and its button) goes away: the focus moved to <body> and the
    # next Tab restarted from the skip link
    page = console.page
    seed = console.server.seed
    first, second = seed.requests["queued_private"], seed.requests["queued_channel"]
    view = open_queue(console)
    ids = [
        int(key)
        for key in section(view, "queued")
        .locator("tbody tr[data-key]")
        .evaluate_all("(rows) => rows.map((r) => r.dataset.key)")
    ]
    target, other = (
        (first, second) if ids.index(first) < ids.index(second) else (second, first)
    )
    button = row(view, "queued", target).get_by_role(
        "button", name=f"Annulla la richiesta #{target}"
    )
    button.focus()
    page.keyboard.press("Enter")
    dialog(page).get_by_role("button", name="Annulla la richiesta").focus()
    page.keyboard.press("Enter")
    expect(toast(page)).to_have_text("Annullata 1 richiesta")
    expect(row(view, "queued", target)).to_have_count(0)
    # the row now in its place, same column
    expect(
        row(view, "queued", other).get_by_role(
            "button", name=f"Annulla la richiesta #{other}"
        )
    ).to_be_focused()
    assert active(page)["label"] == f"Annulla la richiesta #{other}"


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


def test_cancel_one_request(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["queued_private"]
    view = open_queue(console)
    cancel = row(view, "queued", target).get_by_role(
        "button", name=f"Annulla la richiesta #{target}"
    )

    # the destructive confirm focuses "Annulla" (cancel); Escape changes nothing
    cancel.click()
    expect(dialog(page)).to_be_visible()
    expect(dialog(page).locator(".smr-dialog-title")).to_have_text(
        f"Annullare la richiesta #{target}?"
    )
    footer = dialog(page).locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Indietro", "Annulla la richiesta"])
    expect(footer.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog(page)).to_have_count(0)
    expect(cancel).to_be_focused()
    assert status_of(api, target) == "queued"
    # the cancel button of the dialog changes nothing either
    cancel.click()
    dialog(page).get_by_role("button", name="Indietro", exact=True).click()
    expect(dialog(page)).to_have_count(0)
    assert status_of(api, target) == "queued"

    cancel.click()
    dialog(page).get_by_role("button", name="Annulla la richiesta").click()
    expect(toast(page)).to_have_text("Annullata 1 richiesta")
    expect(row(view, "queued", target)).to_have_count(0)
    assert status_of(api, target) == "cancelled"
    # only that one
    assert status_of(api, seed.requests["queued_channel"]) == "queued"
    assert status_of(api, seed.requests["deferred"]) == "queued"
    expect(section(view, "queued").locator(".smr-count")).to_have_text("1")


def test_bulk_cancel_of_two_selected_rows(console, api):
    page = console.page
    seed = console.server.seed
    channel, deferred = seed.requests["queued_channel"], seed.requests["deferred"]
    view = open_queue(console)
    bulkbar = view.locator(".smr-bulkbar")
    expect(bulkbar).to_be_hidden()
    view.get_by_label(f"Seleziona la riga {channel}").check()
    expect(bulkbar).to_be_visible()
    expect(bulkbar).to_contain_text("1 richiesta selezionata")
    view.get_by_label(f"Seleziona la riga {deferred}").check()
    action = bulkbar.locator("[data-action=cancel-selected]")
    expect(action).to_have_text("Annulla selezionate (2)")
    expect(row(view, "queued", channel)).to_have_class(re.compile(r"\btable-active\b"))

    action.click()
    expect(dialog(page).locator(".smr-dialog-title")).to_have_text(
        "Annullare le richieste selezionate?"
    )
    expect(dialog(page)).to_contain_text("2 richieste in coda verranno annullate.")
    expect(dialog(page).locator(".smr-dialog-footer > button").first).to_be_focused()
    page.keyboard.press("Escape")
    assert status_of(api, channel) == status_of(api, deferred) == "queued"

    action.click()
    dialog(page).get_by_role("button", name="Annulla le richieste").click()
    expect(toast(page)).to_have_text("Annullate 2 richieste")
    expect(bulkbar).to_be_hidden()
    assert status_of(api, channel) == "cancelled"
    assert status_of(api, deferred) == "cancelled"
    assert status_of(api, seed.requests["queued_private"]) == "queued"
    expect(section(view, "deferred")).to_contain_text("Nessuna richiesta differita")
    # "Deseleziona" empties the selection
    view.get_by_label(f"Seleziona la riga {seed.requests['queued_private']}").check()
    expect(bulkbar).to_be_visible()
    bulkbar.get_by_role("button", name="Deseleziona").click()
    expect(bulkbar).to_be_hidden()


def test_cancel_the_queue_of_one_chat(console, api):
    page = console.page
    seed = console.server.seed
    channel = seed.requests["queued_channel"]
    view = open_queue(console)
    menu = row(view, "queued", channel).get_by_role(
        "button", name=f"Altre azioni per la richiesta #{channel}"
    )
    menu.click()
    item = page.get_by_role("menuitem", name="Annulla la coda della chat…")
    expect(item).to_be_focused()
    item.click()
    expect(dialog(page).locator(".smr-dialog-title")).to_have_text(
        "Annullare la coda della chat?"
    )
    expect(dialog(page)).to_contain_text(str(seed.chats["channel"]))
    expect(dialog(page).locator(".smr-dialog-footer > button").first).to_be_focused()
    dialog(page).get_by_role("button", name="Annulla la coda della chat").click()
    expect(toast(page)).to_have_text("Annullata 1 richiesta")
    assert status_of(api, channel) == "cancelled"
    assert status_of(api, seed.requests["queued_private"]) == "queued"
    assert status_of(api, seed.requests["deferred"]) == "queued"


def test_cancel_the_whole_queue_then_the_empty_states(console, api):
    page = console.page
    seed = console.server.seed
    view = open_queue(console)
    button = view.locator("[data-action=cancel-all]")
    expect(button).to_have_text("Annulla tutta la coda…")
    button.click()
    expect(dialog(page).locator(".smr-dialog-title")).to_have_text(
        "Annullare tutta la coda?"
    )
    expect(dialog(page).locator(".smr-dialog-body")).to_have_text(
        "3 richieste in coda o differite verranno annullate."
    )
    footer = dialog(page).locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Indietro", "Annulla la coda"])
    expect(footer.first).to_be_focused()
    page.keyboard.press("Escape")
    for role in ("queued_private", "queued_channel", "deferred"):
        assert status_of(api, seed.requests[role]) == "queued"

    button.click()
    footer.last.click()
    expect(toast(page)).to_have_text("Annullate 3 richieste")
    for role in ("queued_private", "queued_channel", "deferred"):
        assert status_of(api, seed.requests[role]) == "cancelled"
    expect(section(view, "queued")).to_contain_text("La coda è vuota")
    expect(section(view, "deferred")).to_contain_text("Nessuna richiesta differita")
    expect(button).to_be_disabled()
    # running jobs are not touched
    expect(section(view, "running").locator(".smr-running-item")).to_have_count(2)
    console.assert_contrast("#view-queue [data-section=queued] .smr-empty-title")


def test_requeue_one_row_and_the_rows_shown(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_too_large"]
    view = open_queue(console)
    retry = section(view, "retryable")
    row(view, "retryable", target).get_by_role(
        "button", name=f"Rimetti in coda la richiesta #{target}"
    ).click()
    expect(toast(page)).to_have_text("1 richiesta rimessa in coda")
    assert status_of(api, target) == "queued"
    expect(row(view, "retryable", target)).to_have_count(0)
    expect(row(view, "queued", target)).to_have_count(1)
    # 22 retryable rows are left: the newest 20 are shown, the button counts
    # the ones worth retrying
    header = retry.locator("[data-action=requeue-shown]")
    shown = [
        int(key)
        for key in retry.locator("tbody tr[data-key]").evaluate_all(
            "(rows) => rows.map((row) => row.dataset.key)"
        )
    ]
    assert len(shown) == 20
    rows = api.get("/api/queue").json()["retryable"]
    assert [row["id"] for row in rows] == shown
    worth = worth_retrying(rows)
    expect(header).to_have_text(f"Rimetti in coda queste {len(worth)}…")

    header.click()
    expect(dialog(page).locator(".smr-dialog-title")).to_have_text(
        f"Rimettere in coda queste {len(worth)} richieste?"
    )
    footer = dialog(page).locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Annulla", "Rimetti in coda"])
    footer.first.click()
    assert all(status_of(api, request_id) != "queued" for request_id in shown)

    header.click()
    footer.last.click()
    expect(toast(page)).to_have_text(f"{len(worth)} richieste rimesse in coda")
    assert all(status_of(api, request_id) == "queued" for request_id in worth)
    left = [request_id for request_id in shown if request_id not in worth]
    assert all(status_of(api, request_id) != "queued" for request_id in left)
    # the ones left out, and the two oldest failures, are still there
    expect(retry.locator("tbody tr[data-key]")).to_have_count(len(left) + 2)


@pytest.mark.parametrize("gui_server_options", [{"seed": False}], indirect=True)
def test_queue_empty_states(themed_console):
    console = themed_console
    view = open_queue(console)
    expect(section(view, "running")).to_contain_text("Nessun job in esecuzione")
    expect(section(view, "queued")).to_contain_text("La coda è vuota")
    expect(section(view, "deferred")).to_contain_text("Nessuna richiesta differita")
    expect(section(view, "retryable")).to_contain_text("Niente da riprovare")
    expect(view.locator("[data-action=cancel-all]")).to_be_disabled()
    expect(view.locator("[data-action=requeue-shown]")).to_be_hidden()
    expect(section(view, "worker").locator("[data-field=state]")).to_contain_text(
        "Worker mai visto"
    )
    expect(view).not_to_contain_text(LEAKED_VALUES)
    console.assert_contrast("#view-queue [data-section=running] .smr-empty-title")
    console.screenshot("queue-empty")


def test_xss_rows_render_as_text(console):
    page = console.page
    seed = console.server.seed
    view = open_queue(console)
    target = seed.requests["failed_invalid_request"]
    cell = row(view, "retryable", target).locator("[data-col=url]")
    expect(cell).to_have_text("javascript:alert(1)")
    expect(cell.locator("a")).to_have_count(0)
    expect(page.locator("a[href^='javascript']")).to_have_count(0)
    expect(page.locator("img[src=x]")).to_have_count(0)
    console.open("#/overview", "overview")
    expect(page.locator("img[src=x]")).to_have_count(0)


def test_queue_error_state_and_retry(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    console.login()
    pattern = re.compile(r".*/api/queue\?limit=100$")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"rotto"}'
            ),
        )
        console.goto("#/queue")
        view = page.locator("#view-queue")
        expect(view).to_have_attribute("data-state", "error")
        expect(view.locator(".smr-queue-error .smr-error-state")).to_contain_text(
            "Impossibile caricare i dati: rotto"
        )
        expect(view.locator(".smr-queue-body")).to_be_hidden()
        page.unroute(pattern)
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    expect(view.locator(".smr-queue-error")).to_be_hidden()
    expect(section(view, "queued").locator("tbody tr[data-key]")).to_have_count(2)


def test_queue_mobile_layout(mobile_console):
    console = mobile_console
    page = console.page
    view = open_queue(console)
    expect(section(view, "retryable").locator("tbody tr[data-key]")).to_have_count(20)
    assert page.evaluate(NO_OVERFLOW)
    # stacked rows: every row is a card, the header row is visually hidden
    first = section(view, "queued").locator("tbody tr[data-key]").first
    assert first.evaluate("(row) => getComputedStyle(row).display") == "block"
    label = first.locator("[data-col=position]").evaluate(
        "(cell) => getComputedStyle(cell, '::before').content"
    )
    assert label == '"Posizione"'
    # the stepper is vertical
    steps = section(view, "running").locator(".smr-stepper").first.locator("> li")
    assert steps.nth(1).bounding_box()["y"] > steps.nth(0).bounding_box()["y"]
    console.screenshot("queue-mobile")
