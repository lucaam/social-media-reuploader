"""Attività (views/activity.js): the audit log in a real browser.

The seeded event log holds every request transition, the cancel and the
requeue done by ``gui:token``, the two OAuth logins, the revoked session and
the browser's own token login (see ``tests/browser/seed.py``).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from playwright.sync_api import expect

from src import db

WEEKDAY = re.compile(
    r"^(lunedì|martedì|mercoledì|giovedì|venerdì|sabato|domenica) ", re.IGNORECASE
)
PAGE = 50


def items(page):
    return page.locator("#view-activity .smr-activity-item")


def shown_ids(page) -> list[int]:
    return [
        int(value)
        for value in items(page).evaluate_all("(els) => els.map((el) => el.dataset.id)")
    ]


def api_ids(api, **params) -> list[int]:
    found: list[int] = []
    before = None
    while True:
        query = {"limit": 200, **params}
        if before is not None:
            query["before_id"] = before
        page = api.get("/api/events", params=query).json()
        found += [item["id"] for item in page["items"]]
        if not page["has_more"]:
            return found
        before = page["next_before_id"]


def hash_of(page) -> str:
    return "#" + page.url.split("#", 1)[1] if "#" in page.url else ""


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def spread_over_days() -> None:
    """Keep the newest 10 events today, move 15 to yesterday, the rest to 3 days ago."""
    now = datetime.now(UTC)
    with db.write() as conn:
        ids = [
            row[0] for row in conn.execute("SELECT id FROM updates ORDER BY id DESC")
        ]
        for index, event_id in enumerate(ids):
            if index < 10:
                continue
            moment = now - timedelta(days=1 if index < 25 else 3)
            conn.execute(
                "UPDATE updates SET created_at = ? WHERE id = ?",
                (_iso(moment), event_id),
            )


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------
def test_activity_renders_day_groups(themed_console, api):
    console = themed_console
    page = console.page
    spread_over_days()
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")
    titles = view.locator(".smr-activity-day-title")
    expect(titles.first).to_have_text("Oggi")
    expect(titles.nth(1)).to_have_text("Ieri")
    expect(titles.nth(2)).to_have_text(WEEKDAY)
    expect(items(page)).to_have_count(PAGE)
    total = api.get("/api/events").json()["total"]
    expect(view.locator(".smr-activity-total")).to_have_text(f"{total} eventi")
    expect(view.locator("#view-activity-title")).to_have_text("Attività")
    assert page.title() == "Attività · Console SMR"
    # every row: time, type badge, sentence and the "Dettagli" toggle
    first = items(page).first
    expect(first.locator("time.smr-activity-time")).to_have_text(
        re.compile(r"^\d{2}:\d{2}:\d{2}$")
    )
    expect(first.locator(".smr-badge")).to_be_visible()
    expect(first.get_by_role("button", name="Dettagli")).to_have_attribute(
        "aria-expanded", "false"
    )
    # the presets: "Tutto" is pressed
    expect(view.get_by_role("button", name="Tutto", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    # seeded values that look like markup stay text
    expect(view).to_contain_text("javascript:alert(1)")
    expect(view.locator("a[href^='javascript']")).to_have_count(0)
    expect(page.locator("img[src=x]")).to_have_count(0)
    console.screenshot("activity")
    console.assert_contrast("#view-activity .smr-activity-item .smr-badge")
    console.assert_contrast("#view-activity .smr-activity-time")
    console.assert_contrast("#view-activity .smr-activity-day-title")
    console.assert_contrast("#view-activity .smr-activity-extra")
    console.assert_contrast("#view-activity .smr-activity-total")
    console.assert_contrast("#view-activity .smr-chip[aria-pressed=true]")
    console.assert_contrast("#view-activity .smr-chip[aria-pressed=false]")
    console.assert_contrast("#view-activity .smr-activity-toggle")


def test_admin_preset_shows_admin_actions_only(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")
    view.get_by_role("button", name="Azioni amministrative").click()
    expect(page).to_have_url(re.compile(r"#/activity\?admin_only=1$"))
    expect(view.get_by_role("button", name="Azioni amministrative")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(view.get_by_role("button", name="Tutto", exact=True)).to_have_attribute(
        "aria-pressed", "false"
    )
    expected = api.get("/api/events", params={"admin_only": 1}).json()
    expect(items(page)).to_have_count(expected["total"])
    assert shown_ids(page) == [item["id"] for item in expected["items"]]
    requeued = seed.requests["requeued_then_failed"]
    for text in (
        f"gui:token ha rimesso in coda la richiesta #{requeued}",
        f"gui:token ha annullato la richiesta #{seed.requests['cancelled_a']}",
        f"gui:token ha annullato la richiesta #{seed.requests['cancelled_b']}",
        "gui:token ha annullato 2 richieste selezionate",
        f"gui:token ha terminato la sessione {seed.sessions['revoked']}",
        "Accesso con OAuth di anna@example.com da 10.0.0.5",
        "Accesso con token da 127.0.0.1",
    ):
        expect(view.locator(".smr-activity-sentence", has_text=text)).to_have_count(1)
    # no worker-only event: request rows all carry the admin actor
    expect(view.locator(".smr-activity-item[data-type=request_created]")).to_have_count(
        0
    )
    status_rows = view.locator(".smr-activity-item[data-type=request_status]")
    expect(status_rows).to_have_count(3)
    for index in range(status_rows.count()):
        expect(status_rows.nth(index)).to_contain_text("gui:token")
    expect(view).not_to_contain_text("è in elaborazione")
    expect(view.locator(".smr-activity-total")).to_have_text(
        f"{expected['total']} eventi"
    )
    # back: the previous preset (a pushed history entry)
    page.go_back()
    expect(page).to_have_url(re.compile(r"#/activity$"))
    expect(view.get_by_role("button", name="Tutto", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(items(page)).to_have_count(PAGE)


def test_actor_filter(console, api):
    page = console.page
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")
    actor = view.get_by_label("Autore")
    expect(view.locator(".form-text", has_text="Corrispondenza esatta")).to_be_visible()
    actor.fill("gui:token")
    actor.press("Enter")
    expect(page).to_have_url(re.compile(r"#/activity\?actor=gui%3Atoken$"))
    expected = api.get("/api/events", params={"actor": "gui:token"}).json()
    assert expected["total"] >= 5
    expect(items(page)).to_have_count(expected["total"])
    for index in range(expected["total"]):
        expect(items(page).nth(index)).to_contain_text("gui:token")
    expect(view.get_by_role("button", name="Azzera filtri")).to_be_enabled()
    # exact match: a prefix finds nothing
    actor.fill("gui:tok")
    actor.press("Enter")
    expect(view.locator(".smr-empty-title")).to_have_text(
        "Nessun evento corrisponde ai filtri"
    )
    view.locator(".smr-empty").get_by_role("button", name="Azzera filtri").click()
    expect(page).to_have_url(re.compile(r"#/activity$"))
    expect(actor).to_have_value("")
    expect(items(page)).to_have_count(PAGE)


def test_type_multi_filter(console, api):
    page = console.page
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")
    summary = view.locator(".smr-activity-types-summary")
    expect(summary).to_have_text("Tutti")
    summary.click()
    panel = view.locator(".smr-activity-types-panel")
    expect(panel).to_be_visible()
    # every EVENT label is listed (20 types, 5 of the access control of the bot)
    expect(panel.locator("input[type=checkbox]")).to_have_count(20)
    panel.get_by_label("Accesso alla console").check()
    expect(page).to_have_url(re.compile(r"#/activity\?type=gui_login$"))
    panel.get_by_label("Sessioni terminate").check()
    expect(page).to_have_url(
        re.compile(r"#/activity\?type=gui_login%2Cgui_sessions_revoked$")
    )
    expect(summary).to_have_text("2 tipi selezionati")
    expected = api.get(
        "/api/events", params={"type": "gui_login,gui_sessions_revoked"}
    ).json()
    expect(items(page)).to_have_count(expected["total"])
    types = set(items(page).evaluate_all("(els) => els.map((el) => el.dataset.type)"))
    assert types == {"gui_login", "gui_sessions_revoked"}
    # a custom set is not a preset
    expect(view.locator(".smr-chip[aria-pressed=true]")).to_have_count(0)
    # Escape closes the dropdown and gives the focus back
    panel.get_by_label("Sessioni terminate").focus()
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(summary).to_be_focused()
    # the "Accessi" preset sets the three access types
    view.get_by_role("button", name="Accessi", exact=True).click()
    expect(page).to_have_url(
        re.compile(r"#/activity\?type=gui_login%2Cgui_logout%2Cgui_sessions_revoked$")
    )
    expect(view.get_by_role("button", name="Accessi", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    summary.click()
    expect(panel.get_by_label("Uscita dalla console")).to_be_checked()
    expect(panel.get_by_label("Richiesta creata")).not_to_be_checked()


def test_chat_and_request_filters_are_validated(console, api):
    page = console.page
    seed = console.server.seed
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")
    chat = view.get_by_label("ID chat")
    chat.fill("abc")
    chat.press("Enter")
    expect(chat).to_have_class(re.compile(r"\bis-invalid\b"))
    expect(
        view.locator(".invalid-feedback", has_text="ID chat non valido")
    ).to_be_visible()
    assert "chat_id" not in page.url
    request_id = seed.requests["requeued_then_failed"]
    field = view.get_by_label("ID richiesta")
    field.fill(str(request_id))
    field.press("Enter")
    expect(page).to_have_url(re.compile(rf"#/activity\?request_id={request_id}$"))
    expected = api.get("/api/events", params={"request_id": request_id}).json()
    expect(items(page)).to_have_count(expected["total"])
    for index in range(expected["total"]):
        expect(items(page).nth(index)).to_contain_text(f"#{request_id}")


def test_every_event_type_has_a_sentence(console):
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    request_id = seed.requests["done_0"]
    created = db.create_request(seed.chats["private"], "https://example.com/new-one")
    db.add_event(
        "request_updated",
        request_id=request_id,
        chat_id=group,
        final_size=10,
        compressed=True,
    )
    db.add_event(
        "request_event",
        request_id=request_id,
        chat_id=group,
        event_type="requeued",
        duration_seconds=4.2,
    )
    db.add_event(
        "queue_cleared", chat_id=group, count=3, ids=[1, 2, 3], actor="gui:token"
    )
    db.add_event("rate_limit_changed", chat_id=group, blocked_until=None)
    db.reset_chat_limit(group, actor="gui:oauth:anna@example.com")
    db.reset_all_chat_limits(actor="gui:token")
    db.add_event(
        "history_cleared",
        actor="gui:token",
        requests=12,
        updates=40,
        request_events=30,
        requests_kept=3,
    )
    db.add_event(
        "history_pruned", requests=5, updates=9, request_events=0, gui_sessions=1
    )
    db.add_event("gui_logout", session_ids=[3], actor="gui:token", reason="logout")
    db.add_event(
        "gui_sessions_revoked", session_ids=[4], actor="gui:idle", reason="revoked"
    )
    db.add_event(
        "gui_export",
        actor="gui:token",
        rows=12,
        format="csv",
        truncated=False,
        include_text=True,
        filters={"status": ["failed"], "sort": "id", "order": "desc"},
    )
    with db.write() as conn:
        conn.execute(
            "INSERT INTO updates (raw, created_at) VALUES (?, ?)",
            ("riga libera <b>non html</b>", db.now_iso()),
        )
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")

    def sentence(event_type, text):
        row = view.locator(
            f".smr-activity-item[data-type={event_type}]", has_text=text
        ).first
        expect(row).to_be_visible()
        return row

    sentence(
        "request_created",
        f"Nuova richiesta #{created} nella chat {seed.chats['private']}",
    )
    sentence("request_status", "è in elaborazione")
    sentence(
        "request_updated",
        f"Richiesta #{request_id} aggiornata: dimensione finale, compressione",
    )
    sentence("request_event", f"Richiesta #{request_id}: Rimessa in coda (4,2 s)")
    sentence(
        "queue_cleared", f"Coda della chat {group} annullata: 3 richieste (gui:token)"
    )
    sentence("rate_limit_changed", f"Limite della chat {group} rimosso")
    anna = sentence(
        "chat_unlimited", f"gui:oauth:anna@example.com ha sbloccato la chat {group}"
    )
    expect(anna.locator(".smr-activity-actor")).to_have_class(
        re.compile(r"\bsmr-pii\b")
    )
    sentence("chat_unlimited_all", "gui:token ha sbloccato tutte le chat (")
    cleared = sentence(
        "history_cleared", "gui:token ha eliminato lo storico: 12 richieste, 40 eventi"
    )
    expect(cleared).to_contain_text("3 richieste conservate")
    sentence(
        "history_pruned",
        "Pulizia automatica, elementi eliminati: 5 richieste, 9 eventi, 1 sessione",
    )
    sentence("gui_login", "Accesso con token da 127.0.0.1")
    sentence("gui_logout", "Uscita dalla console: gui:token")
    sentence("gui_sessions_revoked", "1 sessione terminata per inattività")
    exported = sentence("gui_export", "gui:token ha esportato 12 richieste in CSV")
    expect(exported).to_contain_text(
        "Filtri: status=failed · con il testo dei messaggi"
    )
    raw = sentence("update_created", "Riga non strutturata del registro")
    expect(raw).to_contain_text("riga libera <b>non html</b>")
    expect(view.locator(".smr-activity-item b")).to_have_count(0)
    # every type of labels.EVENT has its row (and its badge label)
    types = set(items(page).evaluate_all("(els) => els.map((el) => el.dataset.type)"))
    assert len(types) == 15, types


def test_load_more_appends_without_duplicates(console, api):
    page = console.page
    console.open("#/activity", "activity")
    view = page.locator("#view-activity")
    expect(items(page)).to_have_count(PAGE)
    first_page = shown_ids(page)
    more = view.get_by_role("button", name="Carica altri")
    expected = api_ids(api)
    while len(shown_ids(page)) < len(expected):
        count = items(page).count()
        more.click()
        expect(items(page)).to_have_count(min(count + PAGE, len(expected)))
    ids = shown_ids(page)
    assert ids[:PAGE] == first_page
    assert len(ids) == len(set(ids))
    assert ids == sorted(ids, reverse=True)
    assert ids == expected
    expect(more).to_be_hidden()
    expect(view.locator(".smr-activity-more")).to_contain_text(
        f"Mostrati {len(expected)} di {len(expected)}"
    )


def test_live_events_show_the_pill_or_are_prepended(console):
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    # filtered: the new event is not inserted, the pill offers it
    console.open("#/activity?type=chat_unlimited", "activity")
    view = page.locator("#view-activity")
    expect(view.locator(".smr-empty-title")).to_have_text(
        "Nessun evento corrisponde ai filtri"
    )
    db.reset_chat_limit(group, actor="gui:test")
    pill = view.locator(".smr-activity-pill")
    expect(pill).to_have_text(re.compile(r"1 nuovo evento · Mostra"), timeout=10000)
    expect(items(page)).to_have_count(0)
    pill.click()
    expect(items(page)).to_have_count(1)
    expect(items(page).first).to_contain_text(f"gui:test ha sbloccato la chat {group}")
    expect(pill).to_be_hidden()
    expect(view.locator(".smr-activity-list")).to_be_focused()

    # "Tutto" without filters, at the top: prepended, at most 50 rows kept
    console.goto("#/activity")
    expect(view.get_by_role("button", name="Tutto", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(items(page)).to_have_count(PAGE)
    newest = shown_ids(page)[0]
    total = int(view.locator(".smr-activity-total").inner_text().split()[0])
    db.reset_chat_limit(group, actor="gui:live")
    expect(items(page).first).to_contain_text(
        "gui:live ha sbloccato la chat", timeout=10000
    )
    assert shown_ids(page)[0] > newest
    expect(items(page)).to_have_count(PAGE)
    expect(pill).to_be_hidden()
    expect(view.locator(".smr-activity-total")).to_have_text(f"{total + 1} eventi")
    expect(view.get_by_role("button", name="Carica altri")).to_be_visible()

    # scrolled down: the pill again, rows do not move
    view.get_by_role("button", name="Carica altri").scroll_into_view_if_needed()
    page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
    before = shown_ids(page)
    db.reset_chat_limit(group, actor="gui:later")
    expect(pill).to_have_text(re.compile(r"1 nuovo evento · Mostra"), timeout=10000)
    expect(pill).to_be_in_viewport()
    assert shown_ids(page) == before
    console.assert_contrast("#view-activity .smr-activity-pill")
    console.screenshot("activity-pill")
    pill.click()
    expect(items(page).first).to_contain_text("gui:later ha sbloccato la chat")
    expect(pill).to_be_hidden()


def test_request_and_chat_links_open_the_overlays(console):
    page = console.page
    seed = console.server.seed
    request_id = seed.requests["requeued_then_failed"]
    console.open("#/activity?admin_only=1", "activity")
    view = page.locator("#view-activity")
    row = view.locator(".smr-activity-item", has_text="ha rimesso in coda la richiesta")
    row.get_by_role("link", name=f"#{request_id}").click()
    expect(page).to_have_url(
        re.compile(rf"#/activity\?admin_only=1&request={request_id}$")
    )
    expect(page.locator("#overlay-request")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#overlay-request")).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/activity\?admin_only=1$"))
    chat = str(seed.chats["private"])
    row.locator(".smr-activity-chat").get_by_role("link", name=chat).click()
    expect(page).to_have_url(re.compile(rf"#/activity\?admin_only=1&chat={chat}$"))
    expect(page.locator("#overlay-chat")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page).to_have_url(re.compile(r"#/activity\?admin_only=1$"))


def test_raw_json_toggle(console):
    page = console.page
    console.open("#/activity?type=queue_cleared", "activity")
    row = items(page).first
    toggle = row.get_by_role("button", name="Dettagli")
    panel = row.locator(".smr-activity-details")
    expect(panel).to_be_hidden()
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(panel).to_be_visible()
    pre = panel.locator("pre.smr-pre")
    expect(pre).to_contain_text('"type": "queue_cleared"')
    expect(pre).to_contain_text('"selection": true')
    expect(pre).to_have_class(re.compile(r"\bsmr-pii\b"))
    expect(panel).to_contain_text(
        re.compile(r"Data: \d{2}/\d{2}/\d{2}, \d{2}:\d{2}:\d{2}")
    )
    expect(panel.get_by_role("button", name="Copia JSON")).to_be_visible()
    console.assert_contrast("#view-activity .smr-activity-details-meta")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(panel).to_be_hidden()


def test_error_state_and_retry(console):
    page = console.page
    pattern = re.compile(r".*/api/events\?.*")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail":"registro rotto"}',
            ),
        )
        console.goto("#/activity")
        view = page.locator("#view-activity")
        expect(view).to_have_attribute("data-state", "error")
        expect(view.locator(".smr-error-state")).to_contain_text("registro rotto")
        page.unroute(pattern)
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    expect(items(page)).to_have_count(PAGE)


def test_activity_on_a_phone(mobile_console):
    console = mobile_console
    page = console.page
    console.open("#/activity", "activity")
    expect(items(page).first).to_be_visible()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    console.screenshot("activity-mobile")
    # the filters fold behind a button on phones
    form = page.locator("#view-activity form.smr-activity-filters")
    expect(form).to_be_hidden()
    toggle = page.locator("#view-activity").get_by_role(
        "button", name="Filtri", exact=True
    )
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(form).to_be_visible()
    page.locator("#view-activity .smr-activity-types-summary").click()
    expect(page.locator("#view-activity .smr-activity-types-panel")).to_be_visible()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    items(page).first.get_by_role("button", name="Dettagli").click()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    console.assert_contrast("#view-activity .smr-activity-item .smr-badge")
