"""Richieste (#/requests) in a real browser: filters mirrored in the URL,
sorting, paging, bulk actions, export, live updates, error, mobile and the
XSS seed rows."""

from __future__ import annotations

import csv
import io
import json
import re
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import expect

from src import db

ROWS = "#view-requests table.smr-table tbody tr[data-key]"
EXPORT_COLUMNS = [
    "id",
    "created_at",
    "updated_at",
    "status",
    "chat_id",
    "chat_type",
    "user_id",
    "url",
    "provider",
    "site",
    "media_type",
    "attempts",
    "error_code",
    "original_size",
    "final_size",
    "compressed",
    "processing_duration_seconds",
    "not_before",
    "sent_message_id",
    "created_version",
    "processed_version",
    "backend",
]


def row_ids(page) -> list[int]:
    keys = page.locator(ROWS).evaluate_all("rows => rows.map((row) => row.dataset.key)")
    return [int(key) for key in keys]


def assert_rows(page, expected: list[int], timeout: float = 10.0) -> None:
    """The table shows exactly ``expected`` (ids, in order), eventually."""
    deadline = time.monotonic() + timeout
    while True:
        ids = row_ids(page)
        if ids == expected:
            return
        if time.monotonic() > deadline:
            assert ids == expected
        page.wait_for_timeout(100)


def api_page(api, **params) -> dict:
    params.setdefault("limit", 25)
    response = api.get("/api/requests", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def api_ids(api, **params) -> list[int]:
    return [item["id"] for item in api_page(api, **params)["items"]]


def route_query(page) -> dict[str, str]:
    fragment = urlsplit(page.url).fragment
    query = fragment.split("?", 1)[1] if "?" in fragment else ""
    return {key: values[0] for key, values in parse_qs(query).items()}


def status_of(api, request_id: int) -> str:
    return api.get(f"/api/requests/{request_id}").json()["status"]


def filters(page):
    return page.locator("#requestFilters")


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------
def test_requests_render(themed_console, api):
    console = themed_console
    page = console.page
    seed = console.server.seed
    console.open("#/requests", "requests")
    view = page.locator("#view-requests")
    expect(view.locator("h1#view-requests-title")).to_have_text("Richieste")
    assert page.title() == "Richieste · Console SMR"
    assert_rows(page, api_ids(api))
    expect(page.locator("#view-requests .smr-pager-range")).to_have_text(
        f"1–25 di {api_page(api)['total']}"
    )
    expect(view.locator("th[aria-sort=descending]")).to_have_text("ID")
    # the deferred row is labelled as such, with its error-free cells
    deferred = view.locator(f"tr[data-key='{seed.requests['deferred']}']")
    expect(deferred.locator("[data-col=status]")).to_contain_text("Differita")
    failed = view.locator(f"tr[data-key='{seed.requests['failed_too_large']}']")
    expect(failed.locator("[data-error-code=too_large]")).to_have_text(
        "File troppo grande"
    )
    console.screenshot("requests")
    console.assert_contrast("#view-requests .smr-page-description")
    console.assert_contrast(
        f"tr[data-key='{seed.requests['failed_too_large']}'] [data-status]"
    )
    console.assert_contrast(
        f"tr[data-key='{seed.requests['failed_too_large']}'] [data-error-code] span"
    )
    console.assert_contrast(
        f"tr[data-key='{seed.requests['deferred']}'] [data-status] span"
    )
    console.assert_contrast("#view-requests .smr-cell-sub")
    console.assert_contrast("#view-requests .smr-external-text")
    console.assert_contrast("#view-requests .smr-chip")
    console.assert_contrast("#view-requests .smr-table > thead th")
    console.assert_contrast("#view-requests .smr-pager-range")


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------
def test_each_filter_narrows_the_rows_like_the_api(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/requests", "requests")
    form = filters(page)
    all_ids = api_ids(api)

    # status: multi-select chips, a comma list in the URL
    form.get_by_role("button", name="Fallita", exact=True).click()
    expect(page).to_have_url(re.compile(r"status=failed$"))
    assert_rows(page, api_ids(api, status="failed"))
    form.get_by_role("button", name="Annullata", exact=True).click()
    assert route_query(page)["status"] == "failed,cancelled"
    assert_rows(page, api_ids(api, status="failed,cancelled"))
    expect(form.get_by_role("button", name="Annullata", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    form.get_by_role("button", name="Azzera filtri").click()
    assert route_query(page) == {}
    assert_rows(page, all_ids)

    # site (from the facets: one option per site, not per extractor key)
    site = form.get_by_label("Sito")
    expect(site.locator("option[value=tiktok]")).to_have_count(1)
    expect(site.locator("option[value=tiktok]")).to_contain_text("TikTok (")
    expect(site.locator("option", has_text="TikTok")).to_have_count(1)
    expect(site.locator("option[value=none]")).to_contain_text("Sito non riconosciuto")
    expect(site.locator("option[value=tiktokvm]")).to_have_count(0)
    site.select_option("tiktok")
    assert route_query(page) == {"site": "tiktok"}
    tiktok = api_page(api, site="tiktok", limit=100)["items"]
    assert {item["provider"] for item in tiktok} >= {"TikTok", "TikTokVM", None}
    assert_rows(page, [item["id"] for item in tiktok])
    expect(page.locator(ROWS).first).to_contain_text("TikTok")
    site.select_option("none")
    assert route_query(page) == {"site": "none"}
    unknown = api_ids(api, site="none")
    assert set(unknown) == {
        seed.requests["done_9"],
        seed.requests["failed_invalid_request"],
    }
    assert_rows(page, unknown)
    expect(page.locator(ROWS).first).to_contain_text("Sito non riconosciuto")
    site.select_option("")
    form.get_by_label("Tipo di contenuto").select_option("photo")
    assert route_query(page) == {"media_type": "photo"}
    photos = api_ids(api, media_type="photo")
    assert photos and len(photos) < len(all_ids)
    assert_rows(page, photos)
    form.get_by_label("Tipo di contenuto").select_option("")

    # error code, with its Italian label
    errors = form.get_by_label("Errore")
    expect(errors.locator("option[value=too_large]")).to_contain_text(
        "File troppo grande"
    )
    errors.select_option("too_large")
    assert_rows(page, [seed.requests["failed_too_large"]])
    errors.select_option("")
    assert_rows(page, all_ids)

    # chat id: an invalid value is marked and not applied
    chat = form.get_by_label("ID chat")
    chat.fill("abc")
    chat.press("Enter")
    expect(chat).to_have_class(re.compile(r"\bis-invalid\b"))
    expect(form.get_by_text("ID chat non valido")).to_be_visible()
    assert "chat_id" not in route_query(page)
    assert_rows(page, all_ids)
    chat.fill(str(seed.chats["group"]))
    chat.press("Enter")
    expect(chat).not_to_have_class(re.compile(r"\bis-invalid\b"))
    assert route_query(page) == {"chat_id": str(seed.chats["group"])}
    assert_rows(page, api_ids(api, chat_id=seed.chats["group"]))
    chat.fill("")
    chat.press("Enter")
    assert_rows(page, all_ids)

    # date range: local days, sent as ISO UTC instants
    today = seed.now.astimezone(ZoneInfo("Europe/Rome")).date()  # the browser's zone
    form.get_by_label("Dal", exact=True).fill(str(today - timedelta(days=2)))
    query = route_query(page)
    assert set(query) == {"from"}
    narrowed = api_ids(api, created_from=query["from"])
    assert narrowed and len(narrowed) < api_page(api)["total"]
    assert_rows(page, narrowed)
    form.get_by_label("Al", exact=True).fill(str(today))
    query = route_query(page)
    assert set(query) == {"from", "to"}
    assert_rows(page, api_ids(api, created_from=query["from"], created_to=query["to"]))
    # an inverted range is refused
    form.get_by_label("Dal", exact=True).fill("2099-01-02")
    expect(
        form.get_by_text("La data iniziale è successiva a quella finale")
    ).to_be_visible()
    assert route_query(page)["from"] == query["from"]


def test_an_exact_start_is_shown_next_to_the_days(console, api):
    # Panoramica links "last 24 h" with an exact instant: the "Dal" input
    # showed only the day, so the visible filter did not match the rows
    page = console.page
    seed = console.server.seed
    rome = ZoneInfo("Europe/Rome")  # the browser's zone
    start = (seed.now.astimezone(rome) - timedelta(days=1)).replace(
        hour=18, minute=36, second=19, microsecond=0
    )
    instant = start.astimezone(ZoneInfo("UTC")).isoformat()
    console.open(
        f"#/requests?status=failed&from={instant.replace('+', '%2B')}", "requests"
    )
    form = filters(page)
    expect(form.get_by_label("Dal", exact=True)).to_have_value(str(start.date()))
    note = form.locator(".smr-date-precise")
    day = start.strftime("%d/%m/%Y")
    expect(note).to_be_visible()
    expect(note).to_contain_text(f"Dalle 18:36 del {day}")
    # the date input is described by it
    described = form.get_by_label("Dal", exact=True).get_attribute("aria-describedby")
    assert note.get_attribute("id") in described.split()
    assert_rows(page, api_ids(api, status="failed", created_from=instant))
    # back to whole days: the start of that local day
    note.get_by_role("button", name="Usa i giorni interi").click()
    expect(note).to_be_hidden()
    query = route_query(page)
    whole = start.replace(hour=0, minute=0, second=0)
    assert query["from"].startswith(
        whole.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S")
    )
    assert_rows(page, api_ids(api, status="failed", created_from=query["from"]))
    # a whole-day range has no note
    console.open(f"#/requests?from={start.date()!s}", "requests")
    expect(filters(page).locator(".smr-date-precise")).to_be_hidden()


def test_quick_filters(console, api):
    page = console.page
    console.open("#/requests", "requests")
    quick = page.locator("#view-requests .smr-quick-filters")
    quick.get_by_role("button", name="Rifiutate").click()
    assert route_query(page) == {"status": "rate_limited,duplicate"}
    assert_rows(page, api_ids(api, status="rate_limited,duplicate"))
    expect(quick.get_by_role("button", name="Rifiutate")).to_have_attribute(
        "aria-pressed", "true"
    )
    # the pseudo-status "deferred": queued with a future not_before only
    quick.get_by_role("button", name="Differite").click()
    assert route_query(page) == {
        "status": "deferred",
        "sort": "not_before",
        "order": "asc",
    }
    assert_rows(page, api_ids(api, status="deferred", sort="not_before", order="asc"))
    quick.get_by_role("button", name="Differite").click()  # toggles off
    assert route_query(page) == {}
    quick.get_by_role("button", name="Fallite oggi").click()
    query = route_query(page)
    assert query["status"] == "failed" and "from" in query
    assert_rows(page, api_ids(api, status="failed", created_from=query["from"]))


def test_filters_live_in_the_url_and_survive_a_reload(console, api):
    page = console.page
    console.open("#/requests", "requests")
    form = filters(page)
    form.get_by_role("button", name="Fallita", exact=True).click()
    form.get_by_label("Sito").select_option("youtube")
    form.get_by_label("Cerca").fill("example")
    expect(page).to_have_url(re.compile(r"q=example"))
    query = route_query(page)
    assert query == {"status": "failed", "site": "youtube", "q": "example"}
    expected = api_ids(api, **query)
    assert expected
    assert_rows(page, expected)

    page.reload()
    console.wait_view("requests")
    form = filters(page)
    expect(form.get_by_role("button", name="Fallita", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(form.get_by_label("Sito")).to_have_value("youtube")
    expect(form.get_by_label("Cerca")).to_have_value("example")
    assert_rows(page, expected)


def test_a_legacy_provider_link_filters_by_site(console, api):
    """Links of older versions (?provider=youtube) open the site filter."""
    page = console.page
    console.open("#/requests?provider=youtube", "requests")
    form = filters(page)
    expect(form.get_by_label("Sito")).to_have_value("youtube")
    youtube = api_page(api, site="youtube", limit=100)["items"]
    assert {item["provider"] for item in youtube} >= {"Youtube", "YoutubeClip"}
    assert_rows(page, [item["id"] for item in youtube][:25])
    # the next change rewrites the legacy key
    form.get_by_role("button", name="Fallita", exact=True).click()
    expect(page).to_have_url(re.compile(r"status=failed"))
    assert route_query(page) == {"status": "failed", "site": "youtube"}
    assert_rows(page, api_ids(api, status="failed", site="youtube"))


def test_the_back_button_restores_the_previous_filters(console, api):
    page = console.page
    console.open("#/requests", "requests")
    form = filters(page)
    form.get_by_role("button", name="Fallita", exact=True).click()
    assert_rows(page, api_ids(api, status="failed"))
    form.get_by_label("Sito").select_option("youtube")
    assert_rows(page, api_ids(api, status="failed", site="youtube"))

    page.go_back()
    expect(page).to_have_url(re.compile(r"#/requests\?status=failed$"))
    expect(form.get_by_label("Sito")).to_have_value("")
    assert_rows(page, api_ids(api, status="failed"))
    page.go_back()
    expect(page).to_have_url(re.compile(r"#/requests$"))
    expect(form.get_by_role("button", name="Fallita", exact=True)).to_have_attribute(
        "aria-pressed", "false"
    )
    assert_rows(page, api_ids(api))


# ---------------------------------------------------------------------------
# Sorting and paging
# ---------------------------------------------------------------------------
def test_sorting_by_duration(console, api):
    page = console.page
    console.open("#/requests", "requests")
    header = page.locator("#view-requests th", has_text="Durata")
    header.get_by_role("button").click()
    expect(header).to_have_attribute("aria-sort", "descending")
    assert route_query(page) == {"sort": "duration"}
    assert_rows(page, api_ids(api, sort="duration", order="desc"))
    header.get_by_role("button").click()
    expect(header).to_have_attribute("aria-sort", "ascending")
    assert route_query(page) == {"sort": "duration", "order": "asc"}
    assert_rows(page, api_ids(api, sort="duration", order="asc"))
    expect(page.locator("#view-requests th[aria-sort]")).to_have_count(1)


def test_paging_and_page_size(console, api):
    page = console.page
    console.open("#/requests", "requests")
    total = api_page(api)["total"]
    pager = page.get_by_role("navigation", name="Pagine delle richieste")
    expect(pager.locator(".smr-pager-range")).to_have_text(f"1–25 di {total}")
    pager.get_by_role("button", name="Pagina successiva").click()
    assert route_query(page) == {"page": "2"}
    expect(pager.locator(".smr-pager-range")).to_have_text(f"26–50 di {total}")
    assert_rows(page, api_ids(api, offset=25))
    expect(pager.get_by_role("button", name="Pagina 2")).to_have_attribute(
        "aria-current", "page"
    )

    page.locator("#view-requests").get_by_label("Righe per pagina").select_option("50")
    assert route_query(page) == {}
    assert_rows(page, api_ids(api, limit=50))
    assert page.evaluate("localStorage.getItem('smr-pref:page-size')") == "50"
    page.reload()
    console.wait_view("requests")
    assert_rows(page, api_ids(api, limit=50))
    expect(
        page.locator("#view-requests").get_by_label("Righe per pagina")
    ).to_have_value("50")


# ---------------------------------------------------------------------------
# Bulk actions
# ---------------------------------------------------------------------------
def test_bulk_requeue_of_two_failed_rows(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/requests?status=failed", "requests")
    first, second = seed.requests["failed_too_large"], seed.requests["failed_live"]
    bulkbar = page.locator("#view-requests .smr-bulkbar")
    expect(bulkbar).to_be_hidden()
    page.get_by_label(f"Seleziona la riga {first}", exact=True).check()
    page.get_by_label(f"Seleziona la riga {second}", exact=True).check()
    expect(bulkbar).to_be_visible()
    expect(bulkbar).to_contain_text("2 selezionate")
    expect(bulkbar.get_by_role("button", name="Annulla (0)")).to_be_disabled()
    bulkbar.get_by_role("button", name="Rimetti in coda (2)").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        "2 richieste rimesse in coda"
    )
    assert status_of(api, first) == "queued"
    assert status_of(api, second) == "queued"
    expect(bulkbar).to_be_hidden()
    assert_rows(page, api_ids(api, status="failed"))


def test_bulk_cancel_of_queued_rows(console, api):
    page = console.page
    seed = console.server.seed
    queued = seed.by_status["queued"]
    console.open("#/requests?status=queued", "requests")
    assert_rows(page, sorted(queued, reverse=True))
    page.get_by_label("Seleziona tutte").check()
    bulkbar = page.locator("#view-requests .smr-bulkbar")
    expect(bulkbar).to_contain_text(f"{len(queued)} selezionate")
    cancel = bulkbar.get_by_role("button", name=f"Annulla ({len(queued)})")

    # the cancel path changes nothing; the cancel button has the focus
    cancel.click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog).to_contain_text(f"Annullare {len(queued)} richieste?")
    buttons = dialog.locator(".smr-dialog-footer > button")
    expect(buttons).to_have_text(["Indietro", "Annulla le richieste"])
    expect(buttons.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).to_have_count(0)
    assert all(status_of(api, item) == "queued" for item in queued)

    cancel.click()
    page.locator("dialog.smr-dialog .smr-dialog-footer > button").last.click()
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        f"Annullate {len(queued)} richieste"
    )
    assert all(status_of(api, item) == "cancelled" for item in queued)
    assert_rows(page, [])
    expect(page.locator("#view-requests")).to_contain_text(
        "Nessuna richiesta corrisponde ai filtri"
    )


def test_requeue_every_filtered_request(console, api):
    page = console.page
    seed = console.server.seed
    button = page.locator("#requeueFilteredBtn")
    # only with exactly one requeueable status
    console.open("#/requests?status=failed,cancelled", "requests")
    expect(button).to_be_hidden()
    console.open("#/requests?status=done", "requests")
    expect(button).to_be_hidden()
    console.open("#/requests?status=failed", "requests")
    expect(button).to_be_visible()
    expect(button).to_have_text("Rimetti in coda tutte quelle filtrate…")
    failed = seed.counts["failed"]

    button.click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog).to_contain_text("Fino a 500 richieste")
    expect(dialog).to_contain_text(f"(ora {failed})")
    page.keyboard.press("Escape")
    assert api_page(api, status="failed")["total"] == failed

    button.click()
    dialog.get_by_role("button", name="Rimetti in coda").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        f"{failed} richieste rimesse in coda"
    )
    assert api_page(api, status="failed")["total"] == 0
    expect(button).to_be_hidden()


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def test_export_csv_and_json(console, api):
    page = console.page
    seed = console.server.seed
    formula = db.create_request(
        seed.chats["group"],
        "=cmd|' /C calc'!A0",
        provider="Instagram",
        site="instagram",
        description="+1 SUM(A1)",
    )
    console.open("#/requests?q=cmd", "requests")
    assert_rows(page, [formula, seed.requests["done_csv"]])

    page.click("#requestsExportBtn")
    menu = page.get_by_role("menu", name="Esporta le richieste filtrate")
    expect(menu).to_be_visible()
    expect(menu).to_contain_text("massimo 10.000 righe")
    include = menu.get_by_role("menuitemcheckbox", name="Includi testo dei messaggi")
    include.click()
    expect(include).to_have_attribute("aria-checked", "true")
    with page.expect_download() as info:
        menu.get_by_role("menuitem", name="CSV").click()
    download = info.value
    assert re.fullmatch(r"richieste-\d{8}-\d{6}\.csv", download.suggested_filename)
    raw = Path(download.path()).read_bytes()
    assert raw.startswith("﻿".encode())
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[0] == [*EXPORT_COLUMNS, "error_message", "description"]
    by_id = {int(row[0]): dict(zip(rows[0], row, strict=True)) for row in rows[1:]}
    assert set(by_id) == {formula, seed.requests["done_csv"]}
    # formulas are neutralised; the seeded https://example.com/=cmd is not one
    assert by_id[formula]["url"] == "'=cmd|' /C calc'!A0"
    assert by_id[formula]["description"] == "'+1 SUM(A1)"
    assert by_id[formula]["chat_id"] == str(seed.chats["group"])  # a number
    assert by_id[seed.requests["done_csv"]]["url"] == "https://example.com/=cmd"
    assert by_id[formula]["site"] == "instagram"

    page.click("#requestsExportBtn")
    with page.expect_download() as info:
        menu.get_by_role("menuitem", name="JSON").click()
    download = info.value
    assert re.fullmatch(r"richieste-\d{8}-\d{6}\.json", download.suggested_filename)
    document = json.loads(Path(download.path()).read_text(encoding="utf-8"))
    assert document["count"] == 2 and document["truncated"] is False
    assert document["filters"]["q"] == "cmd"
    assert {item["id"] for item in document["items"]} == {
        formula,
        seed.requests["done_csv"],
    }
    assert "description" in document["items"][0]

    events = api.get("/api/events", params={"type": "gui_export"}).json()
    assert events["total"] == 2


def test_the_export_menu_works_with_the_keyboard(console):
    page = console.page
    console.open("#/requests?status=failed", "requests")
    button = page.locator("#requestsExportBtn")
    button.focus()
    page.keyboard.press("ArrowDown")
    menu = page.get_by_role("menu", name="Esporta le richieste filtrate")
    expect(menu).to_be_visible()
    expect(button).to_have_attribute("aria-expanded", "true")
    csv_item = menu.get_by_role("menuitem", name="CSV")
    expect(csv_item).to_be_focused()
    expect(csv_item).to_have_attribute(
        "href", re.compile(r"^api/requests/export\?format=csv&status=failed")
    )
    page.keyboard.press("ArrowDown")
    expect(menu.get_by_role("menuitem", name="JSON")).to_be_focused()
    page.keyboard.press("ArrowDown")
    include = menu.get_by_role("menuitemcheckbox", name="Includi testo dei messaggi")
    expect(include).to_be_focused()
    page.keyboard.press("Space")
    expect(include).to_have_attribute("aria-checked", "true")
    expect(menu).to_be_visible()  # a checkbox does not close the menu
    expect(csv_item).to_have_attribute("href", re.compile(r"include_text=1"))
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    expect(button).to_be_focused()


# ---------------------------------------------------------------------------
# Live updates
# ---------------------------------------------------------------------------
def test_new_requests_show_a_pill_on_page_2_and_refresh_page_1(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/requests?page=2", "requests")
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    before = api_ids(api, offset=25)
    assert_rows(page, before)
    pill = page.locator("#requestsLivePill")
    expect(pill).to_be_hidden()

    db.create_request(seed.chats["private"], "https://example.com/live-1")
    expect(pill).to_have_text("1 nuova richiesta · Aggiorna", timeout=10000)
    assert row_ids(page) == before  # rows never move under the user
    console.assert_contrast("#requestsLivePill")
    db.create_request(seed.chats["private"], "https://example.com/live-2")
    expect(pill).to_have_text("2 nuove richieste · Aggiorna", timeout=10000)
    pill.click()
    expect(pill).to_be_hidden()
    assert_rows(page, api_ids(api, offset=25))

    page.get_by_role("navigation", name="Pagine delle richieste").get_by_role(
        "button", name="Prima pagina"
    ).click()
    assert_rows(page, api_ids(api))
    fresh = db.create_request(seed.chats["channel"], "https://example.com/live-3")
    expect(page.locator(ROWS).first).to_have_attribute(
        "data-key", str(fresh), timeout=10000
    )
    expect(pill).to_be_hidden()


def test_status_changes_on_screen_keep_the_selection(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/requests?status=failed,queued,processing", "requests")
    target = seed.requests["queued_private"]
    kept = seed.requests["failed_too_large"]
    page.get_by_label(f"Seleziona la riga {kept}", exact=True).check()
    # not page-1-without-selection: only rows on screen refresh the page
    assert db.claim_request(target)
    row = page.locator(f"{ROWS}[data-key='{target}']")
    expect(row.locator("[data-status]")).to_have_text("In elaborazione", timeout=10000)
    expect(page.get_by_label(f"Seleziona la riga {kept}", exact=True)).to_be_checked()
    expect(page.locator("#view-requests .smr-bulkbar")).to_contain_text("1 selezionata")


# ---------------------------------------------------------------------------
# Error, mobile, XSS
# ---------------------------------------------------------------------------
def test_error_state_and_retry(console, api):
    page = console.page
    pattern = re.compile(r".*/api/requests\?.*")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"rotto"}'
            ),
        )
        console.goto("#/requests")
        view = page.locator("#view-requests")
        expect(view).to_have_attribute("data-state", "error", timeout=10000)
        expect(view.locator(".smr-error-state")).to_contain_text(
            "Impossibile caricare i dati: rotto"
        )
        page.unroute(pattern)
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    assert_rows(page, api_ids(api))


def test_mobile_rows_are_stacked_cards(mobile_console, api):
    console = mobile_console
    page = console.page
    console.open("#/requests", "requests")
    assert_rows(page, api_ids(api))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    first = page.locator(ROWS).first
    assert first.evaluate("(row) => getComputedStyle(row).display") == "block"
    label = first.locator("td[data-col=status]").evaluate(
        "(cell) => getComputedStyle(cell, '::before').content"
    )
    assert label == '"Stato"'
    # the action labels are visible on phones
    expect(first.locator(".smr-overlay-btn")).to_contain_text("Dettagli")
    console.screenshot("requests-mobile")
    console.assert_contrast("#view-requests td[data-col=status] .smr-badge span")


def test_xss_seed_rows_render_as_text(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/requests?q=alert", "requests")
    js_row = seed.requests["failed_invalid_request"]
    xss_row = seed.requests["done_xss"]
    assert_rows(page, api_ids(api, q="alert"))
    assert {js_row, xss_row} <= set(row_ids(page))
    link_cell = page.locator(f"{ROWS}[data-key='{js_row}'] td[data-col=url]")
    expect(link_cell).to_contain_text("javascript:alert(1)")
    expect(link_cell.locator("a")).to_have_count(0)
    expect(page.locator("a[href^='javascript']")).to_have_count(0)
    text = page.locator(f"{ROWS}[data-key='{xss_row}'] .smr-cell-text")
    expect(text).to_have_text("<img src=x onerror=alert(1)>")
    expect(page.locator("img[src=x]")).to_have_count(0)
    expect(page.locator("#view-requests img")).to_have_count(0)
