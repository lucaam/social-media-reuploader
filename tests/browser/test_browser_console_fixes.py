"""The console fixes of round two in a real browser: the drawer header, the
duplicates that cannot be requeued, the deferred quick filter, the global
search of private chats, the bot's privacy mode and settings, the bulk
requeue of Coda, the crash hint, failures vs refusals on Panoramica, the
browser's time zone, the partial comparison, the legacy statuses and the
legacy timeline, the versions and the backends."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

import src
from src import config, db
from tests.browser.test_browser_request_detail import drawer_screenshot

REQUEST = "#overlay-request"
CHAT = "#overlay-chat"
PRIVACY_TEXT = (
    "Modalità privacy attiva: nei gruppi il bot vede i link solo dove è"
    " amministratore (disattivala con /setprivacy in @BotFather)."
)
LEAKED = re.compile(r"(?<!n)null|undefined|NaN")


def open_request(console, request_id: int, route: str = "#/requests") -> None:
    console.goto(f"{route}?request={request_id}")
    console.wait_overlay("request")
    expect(console.page.locator("#overlay-request-title")).to_contain_text(
        f"Richiesta #{request_id}"
    )


def dialog(page):
    return page.locator("dialog.smr-dialog")


def toast(page):
    return page.locator("#toasts .smr-toast-body").last


def set_columns(request_id: int, **columns) -> None:
    sets = ", ".join(f"{name} = ?" for name in columns)
    with db.write() as conn:
        conn.execute(
            f"UPDATE requests SET {sets} WHERE id = ?", (*columns.values(), request_id)
        )


def bot_heartbeat(seed, **bot) -> None:
    payload = dict(seed.worker)
    payload["bot"] = {
        "username": "smr_test_bot",
        "settings": {**config.summary(), "cookies_configured": True},
        "warnings": ["RATE_LIMITS: un avviso del bot"],
        **bot,
    }
    db.set_worker_status(payload)


# ---------------------------------------------------------------------------
# CONSOLE-1: no "null" in the header of a request never updated
# ---------------------------------------------------------------------------
def test_the_header_of_a_refusal_has_no_null(console):
    page = console.page
    seed = console.server.seed
    open_request(console, seed.requests["duplicate_1"])
    meta = page.locator(f"{REQUEST} .smr-rd-meta")
    # "creata 23 ore fa" / "creata ieri": nothing after the creation time
    expect(meta).to_have_text(re.compile(r"^creata (\d+ ore fa|ieri)$"))
    # (the "Dati tecnici" JSON has its nulls: the header and the summary none)
    expect(page.locator("#overlay-request-title")).not_to_contain_text(LEAKED)
    expect(page.locator(f"{REQUEST} .smr-rd-summary")).not_to_contain_text(LEAKED)
    # a request updated later says so
    open_request(console, seed.requests["failed_too_large"])
    expect(meta).to_contain_text(" · aggiornata ")
    expect(meta).not_to_contain_text("null")


# ---------------------------------------------------------------------------
# CONSOLE-4: a duplicate of a delivered link has no requeue button
# ---------------------------------------------------------------------------
def test_a_duplicate_of_a_delivered_link_links_the_original(console, api):
    page = console.page
    seed = console.server.seed
    url = "https://www.instagram.com/p/console-dup/"
    original = db.create_request(seed.chats["group"], url, normalized_url=url)
    assert db.claim_request(original) and db.mark_done(original)
    duplicate = db.create_request(
        seed.chats["group"],
        url,
        normalized_url=url,
        status="duplicate",
        error_code="duplicate",
        error_message=f"same link as request {original}",
        chat_type="group",
    )
    assert api.get(f"/api/requests/{duplicate}").json()["requeueable"] is False
    open_request(console, duplicate)
    overlay = page.locator(REQUEST)
    expect(
        overlay.get_by_role("button", name=re.compile("Rimetti in coda"))
    ).to_have_count(0)
    expect(overlay.get_by_role("button", name="Riprova")).to_have_count(0)
    callout = overlay.locator(".smr-rd-callout")
    expect(callout).to_contain_text("Il link è già stato consegnato in questa chat")
    link = callout.locator("#requestDuplicateOf a")
    expect(callout.locator("#requestDuplicateOf")).to_have_text(
        f"Già inviato: #{original}"
    )
    link.click()
    expect(page.locator("#overlay-request-title")).to_contain_text(
        f"Richiesta #{original}"
    )
    # the refusals list of Chat e limiti has no button for it either
    console.goto("#/chats")
    console.wait_view("chats")
    expect(
        page.get_by_role(
            "button", name=f"Rimetti in coda la richiesta {duplicate}", exact=True
        )
    ).to_have_count(0)


# ---------------------------------------------------------------------------
# CONSOLE-9: "Differite" asks for the deferred pseudo-status
# ---------------------------------------------------------------------------
def test_the_deferred_quick_filter_sends_the_pseudo_status(console):
    page = console.page
    console.open("#/requests", "requests")
    calls = []
    page.on(
        "request",
        lambda request: (
            calls.append(request.url) if "/api/requests?" in request.url else None
        ),
    )
    page.locator("[data-quick=deferred]").click()
    expect(page).to_have_url(re.compile(r"status=deferred"))
    expect(page.locator("[data-quick=deferred]")).to_have_attribute(
        "aria-pressed", "true"
    )
    console.wait_view("requests")
    expect(page.locator("#view-requests .smr-requests-table")).to_be_visible()
    page.wait_for_timeout(300)
    queries = [parse_qs(urlsplit(url).query) for url in calls]
    assert any(
        query.get("status") == ["deferred"] and query.get("sort") == ["not_before"]
        for query in queries
    ), calls


# ---------------------------------------------------------------------------
# CONSOLE-11: a bare number opens what exists
# ---------------------------------------------------------------------------
def test_a_private_chat_id_opens_the_chat(console):
    # a bare number is looked up as a request and as a chat: the one that does
    # not exist answers 404 (logged by the browser), as expected
    with console.allow_console("status of 404"):
        page = console.page
        seed = console.server.seed
        console.open("#/queue", "queue")
        search = page.locator("#globalSearchInput")
        expect(search).to_have_attribute("placeholder", re.compile(r"chat:<id>"))
        private = seed.chats["private"]  # 111: no request has that id
        search.fill(str(private))
        search.press("Enter")
        expect(page).to_have_url(re.compile(rf"#/queue\?chat={private}$"))
        expect(page.locator(CHAT)).to_be_visible()
        page.locator(f"{CHAT} .smr-drawer-close").click()
        # a request id that is not a chat: the request
        target = seed.requests["failed_too_large"]
        search.fill(str(target))
        search.press("Enter")
        expect(page).to_have_url(re.compile(rf"#/queue\?request={target}$"))
        page.keyboard.press("Escape")
        # both exist: the chooser
        both = seed.requests["done_0"]
        db.create_request(
            both, "https://example.com/chat-and-request", chat_type="private"
        )
        search.fill(str(both))
        search.press("Enter")
        expect(dialog(page).locator("h2")).to_have_text("Cosa vuoi aprire?")
        dialog(page).get_by_role("button", name=f"Chat {both}").click()
        expect(page).to_have_url(re.compile(rf"#/queue\?chat={both}$"))
        page.locator(f"{CHAT} .smr-drawer-close").click()
        # neither: the requests search
        search.fill("987654321")
        search.press("Enter")
        expect(page).to_have_url(re.compile(r"#/requests\?q=987654321$"))


# ---------------------------------------------------------------------------
# OPS-2 + INTAKE-7: the bot's settings, warnings and privacy mode
# ---------------------------------------------------------------------------
def test_sistema_shows_the_bot_settings_and_the_privacy_warning(console):
    page = console.page
    seed = console.server.seed
    bot_heartbeat(seed, can_read_all_group_messages=False)
    console.open("#/system", "system")
    view = page.locator("#view-system")
    note = view.locator("[data-field=settings-source]")
    expect(note).to_have_attribute("data-source", "bot")
    expect(note).to_contain_text("Dal bot")
    expect(note).to_contain_text("@smr_test_bot")
    cookies = view.locator("tr[data-key=cookies_configured] td")
    expect(cookies).to_have_text("sì")  # the bot's value, not the console's
    warnings = view.locator(".smr-system-warnings > li")
    privacy = warnings.filter(has_text="Modalità privacy attiva")
    expect(privacy).to_have_attribute("data-kind", "privacy")
    expect(privacy.locator(".smr-system-warning-text")).to_have_text(PRIVACY_TEXT)
    expect(warnings.filter(has_text="un avviso del bot")).to_contain_text("dal bot")
    console.assert_contrast("#view-system .smr-system-warnings .smr-badge span")
    console.screenshot("system-bot")

    # Panoramica: the warning is a "Da controllare" item of its own
    console.open("#/overview", "overview")
    item = page.locator("#view-overview [data-attention=privacy] a")
    expect(item).to_contain_text(PRIVACY_TEXT)
    expect(item).to_have_attribute("href", "#/system")
    expect(page.locator("#view-overview [data-attention=config] a")).to_have_text(
        "1 avviso di configurazione"
    )

    # the chat drawer of a group says the bot may not see its links
    console.goto(f"#/chats?chat={seed.chats['group']}")
    console.wait_overlay("chat")
    expect(page.locator(f"{CHAT} [data-note=privacy]")).to_contain_text(
        "Il bot potrebbe non vedere i link di questa chat"
    )
    console.goto(f"#/chats?chat={seed.chats['private']}")
    console.wait_overlay("chat")
    expect(page.locator(f"{CHAT} [data-note=privacy]")).to_have_count(0)


def test_without_the_bot_object_the_settings_are_the_console_s(console):
    page = console.page
    console.open("#/system", "system")
    note = page.locator("#view-system [data-field=settings-source]")
    expect(note).to_have_attribute("data-source", "gui")
    expect(note).to_contain_text("il bot non ha ancora pubblicato i suoi")
    expect(page.locator("#view-overview [data-attention=privacy]")).to_have_count(0)


# ---------------------------------------------------------------------------
# CONSOLE-13: the bulk requeue of Coda leaves out what cannot succeed
# ---------------------------------------------------------------------------
def test_the_bulk_requeue_leaves_out_the_failures_a_retry_cannot_fix(console, api):
    page = console.page
    queue = api.get("/api/queue").json()
    rows = [row for row in queue["retryable"] if row["requeueable"]]
    hopeless = {
        "unsupported",
        "forbidden",
        "invalid_request",
        "no_media",
        "unavailable",
    }
    worth = [row["id"] for row in rows if row["error_code"] not in hopeless]
    skipped = [row["id"] for row in rows if row["error_code"] in hopeless]
    limited = [row for row in rows if row["status"] == "rate_limited"]
    assert skipped and limited
    console.open("#/queue", "queue")
    button = page.locator("[data-action=requeue-shown]")
    expect(button).to_have_text(f"Rimetti in coda queste {len(worth)}…")
    button.click()
    body = dialog(page).locator(".smr-dialog-body")
    expect(body).to_contain_text(
        f"{len(worth)} riprovabili, {len(skipped)}"
        + (" non riprovabile" if len(skipped) == 1 else " non riprovabili")
    )
    expect(body).to_contain_text("senza controllare di nuovo i limiti della chat")
    dialog(page).get_by_role("button", name="Rimetti in coda").click()
    expect(toast(page)).to_contain_text("rimess")
    for request_id in skipped:
        assert api.get(f"/api/requests/{request_id}").json()["status"] == "failed"
    statuses = {api.get(f"/api/requests/{i}").json()["status"] for i in worth}
    assert statuses == {"queued"}


# ---------------------------------------------------------------------------
# QUEUE-3: interrupted at every attempt
# ---------------------------------------------------------------------------
def test_an_interrupted_request_at_max_attempts_warns_about_a_crash(console):
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_interrupted"]
    set_columns(target, attempts=seed.worker["max_attempts"])
    open_request(console, target)
    hint = page.locator(f"{REQUEST} .smr-rd-callout .smr-rd-hint").first
    expect(hint).to_contain_text("probabilmente è stato il contenuto a bloccarlo")
    expect(hint).to_contain_text("memoria o tempo di elaborazione")
    set_columns(target, attempts=1)
    open_request(console, seed.requests["failed_too_large"])
    open_request(console, target)
    expect(hint).to_have_text(
        "Il worker si è riavviato durante l'elaborazione: rimettila in coda."
    )


# ---------------------------------------------------------------------------
# CONSOLE-2 / CONSOLE-3 / CONSOLE-12 / CONSOLE-7: Panoramica
# ---------------------------------------------------------------------------
def test_overview_counts_failures_apart_from_refusals(console, api):
    page = console.page
    calls = []
    page.on(
        "request",
        lambda request: (
            calls.append(request.url) if "/api/dashboard" in request.url else None
        ),
    )
    console.open("#/overview", "overview")
    view = page.locator("#view-overview")
    data = api.get("/api/dashboard", params={"hours": 24}).json()
    refusals = {"rate_limited", "pending_cap", "duplicate"}
    errors = view.locator("[data-attention^='error:']")
    expect(errors.first).to_be_visible()
    keys = errors.evaluate_all("(items) => items.map((item) => item.dataset.attention)")
    assert keys and not {key.split(":", 1)[1] for key in keys} & refusals
    limited = sum(
        item["count"]
        for item in data["refusal_reasons"]
        if item["reason"] in ("rate_limited", "pending_cap")
    )
    expect(view.locator("[data-attention=refused] a")).to_have_text(
        f"{limited} richieste rifiutate dai limiti nel periodo"
    )
    # the error chart: failures only, as many as "Fallite"
    table = view.locator("[data-chart=errors] details table")
    total = sum(
        int(cell)
        for cell in table.locator("tbody tr td:nth-child(2)").all_text_contents()
    )
    assert total == data["totals"]["failed"]
    expect(table).not_to_contain_text("Link già inviato di recente")
    # the browser sent its time zone
    zones = [parse_qs(urlsplit(url).query).get("tz") for url in calls]
    assert ["Europe/Rome"] in zones, calls


def test_the_7_day_window_marks_the_comparison_as_partial(console):
    page = console.page
    console.open("#/overview?w=7d", "overview")
    view = page.locator("#view-overview")
    # the seed starts 10 days ago: the previous 7 days are covered in part
    partial = view.locator("[data-kpi=total] .smr-delta")
    expect(partial).to_have_attribute("data-direction", "partial")
    expect(partial).to_have_text("confronto parziale")
    expect(view.locator(".smr-kpi-period")).to_contain_text("confronto parziale")
    console.assert_contrast("#view-overview [data-kpi=total] .smr-delta-text")


def test_esiti_adds_up_with_the_legacy_statuses(console, api):
    page = console.page
    console.open("#/overview?w=30d", "overview")
    view = page.locator("#view-overview")
    data = api.get("/api/dashboard", params={"hours": 720}).json()
    assert data["totals"]["legacy"] == 1  # the seed's pending row
    table = view.locator("[data-chart=outcomes] details table")
    expect(table).to_contain_text("Stato legacy")
    counts = [
        int(cell)
        for cell in table.locator("tbody tr td:nth-child(2)").all_text_contents()
    ]
    assert sum(counts) == data["totals"]["total"]
    # the legacy chips of Richieste, shown because the seed has a pending row
    console.open("#/requests", "requests")
    group = page.locator("#requestFilters [data-group=legacy]")
    expect(group).to_be_visible()
    group.get_by_role("button", name="In attesa (stato legacy)").click()
    expect(page).to_have_url(re.compile(r"status=pending"))


def test_the_backends_card_lists_the_methods(console, api):
    page = console.page
    console.open("#/overview?w=7d", "overview")
    card = page.locator("#view-overview [data-card=backends]")
    expect(card).to_be_visible()
    expect(card.locator("h2")).to_have_text("Per backend")
    expect(card).to_contain_text("API del player TikTok (senza cookie)")
    row = card.locator("tr[data-backend=tiktok_player]")
    link = row.get_by_role("link")
    expect(link).to_have_attribute(
        "href", re.compile(r"^#/requests\?backend=tiktok_player&from=")
    )
    console.assert_contrast("#view-overview [data-card=backends] tbody th a")


# ---------------------------------------------------------------------------
# CONSOLE-5 / CONSOLE-6: the timeline of a request of v0.8.1
# ---------------------------------------------------------------------------
def test_a_legacy_timeline_shows_each_step_once_in_italian(console):
    page = console.page
    seed = console.server.seed
    target = seed.requests["done_1"]
    row = db.get_request(target)
    # v0.8.1: the event names the request as "id"; its history row was
    # written by another clock a few microseconds before
    with db.write() as conn:
        conn.execute(
            "INSERT INTO request_events (request_id, event_type, details, created_at)"
            " VALUES (?, 'compress', 'ok', ?)",
            (target, row["created_at"].replace("+00:00", "")[:-6] + "100000+00:00"),
        )
        conn.execute(
            "INSERT INTO updates (raw, created_at) VALUES (?, ?)",
            (
                json.dumps(
                    {
                        "type": "request_event",
                        "id": 999,
                        "request_id": target,
                        "event_type": "compress",
                    }
                ),
                row["created_at"].replace("+00:00", "")[:-6] + "100312+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO updates (raw, created_at) VALUES (?, ?)",
            (
                json.dumps({"type": "request_status", "id": target, "status": "done"}),
                row["updated_at"],
            ),
        )
    open_request(console, target)
    timeline = page.locator(f"{REQUEST} .smr-rd-timeline")
    expect(timeline.locator(".smr-tl-item", has_text="Compressione")).to_have_count(1)
    expect(timeline).not_to_contain_text("compress")
    expect(timeline).not_to_contain_text("Evento della richiesta")
    # Attività names the request of the legacy event
    console.open(f"#/activity?request_id={target}", "activity")
    sentences = page.locator("#view-activity .smr-activity-sentence")
    expect(sentences.filter(has_text="Compressione")).to_have_count(1)
    expect(page.locator("#view-activity")).not_to_contain_text("sconosciuta")


# ---------------------------------------------------------------------------
# Versions and backends in the request drawer and in Richieste
# ---------------------------------------------------------------------------
def test_an_outdated_failure_says_so_and_offers_to_retry(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_no_media"]
    set_columns(target, processed_version="0.11.0", created_version="0.11.0")
    version = src.__version__
    current = "v" + version if version[:1].isdigit() else version
    open_request(console, target)
    notice = page.locator(f"{REQUEST} #requestOutdated")
    expect(notice).to_contain_text(f"Elaborata con la versione v0.11.0 (ora {current})")
    expect(notice).to_contain_text(
        "Le versioni più recenti supportano più contenuti: riprova."
    )
    summary = page.locator(f"{REQUEST} .smr-rd-summary")
    expect(summary.locator(".smr-rd-row", has_text="Elaborata con")).to_contain_text(
        "v0.11.0"
    )
    expect(summary.locator(".smr-rd-row", has_text="Ricevuta con")).to_contain_text(
        "v0.11.0"
    )
    drawer_screenshot(console, "request-detail-outdated")
    # a legacy row has no version
    legacy = seed.requests["failed_unsupported"]
    set_columns(legacy, processed_version=None, created_version=None)
    open_request(console, legacy)
    expect(page.locator(f"{REQUEST} #requestOutdated")).to_contain_text(
        "Elaborata prima che la versione venisse registrata"
    )
    expect(summary.locator(".smr-rd-row", has_text="Elaborata con")).to_contain_text(
        "versione non registrata"
    )
    # Riprova requeues it
    page.locator(f"{REQUEST} #requestOutdated").get_by_role(
        "button", name="Riprova"
    ).click()
    expect(toast(page)).to_have_text("1 richiesta rimessa in coda")
    assert api.get(f"/api/requests/{legacy}").json()["status"] == "queued"

    # Richieste: a version chip and the quick filter
    console.open("#/requests", "requests")
    page.locator("[data-quick=outdated]").click()
    expect(page).to_have_url(re.compile(r"status=failed&outdated=true|outdated=true"))
    rows = page.locator("#view-requests tbody tr[data-key]")
    expect(rows).to_have_count(1)
    expect(rows.first.locator(".smr-version-chip")).to_have_text("v0.11.0")
    console.assert_contrast("#view-requests .smr-version-chip span")


def test_refusals_of_an_older_version_are_not_outdated(console, api):
    # F1: a duplicate or a rate-limit refusal of v0.8.1 (no version recorded)
    # says nothing about what a version supports: no "riprova" notice, no chip
    page = console.page
    seed = console.server.seed
    refusals = (seed.requests["duplicate_1"], seed.requests["rate_limited_1"])
    for request_id in refusals:
        set_columns(request_id, processed_version=None, created_version=None)
        assert api.get(f"/api/requests/{request_id}").json()["outdated"] is False
        open_request(console, request_id)
        expect(page.locator(f"{REQUEST} .smr-rd-callout")).to_be_visible()
        expect(page.locator(f"{REQUEST} #requestOutdated")).to_have_count(0)
        expect(page.locator(REQUEST)).not_to_contain_text("supportano più contenuti")
    console.open("#/requests?status=duplicate", "requests")
    rows = page.locator("#view-requests tbody tr[data-key]")
    expect(rows.first).to_be_visible()
    expect(page.locator("#view-requests .smr-version-chip")).to_have_count(0)


def test_the_drawer_says_which_backend_served_the_request(console):
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_geo_blocked"]
    open_request(console, target)
    summary = page.locator(f"{REQUEST} .smr-rd-summary")
    expect(summary.locator(".smr-rd-row", has_text="Servita da")).to_contain_text(
        "Pagina embed Instagram (senza cookie)"
    )
    # and the filter of Richieste
    console.open("#/requests?backend=instagram_embed", "requests")
    expect(page.locator("#view-requests tbody tr[data-key]")).to_have_count(1)
    expect(page.locator("#requestFilters").get_by_label("Servita da")).to_have_value(
        "instagram_embed"
    )
