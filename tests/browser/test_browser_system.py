"""Sistema (views/system.js) in a real browser."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from src import __version__, db, gui_queries
from src.gui_auth import AuthSettings

TOKEN = "admin-token-0123456789abcdef"  # the token of the gui_server fixture
EPHEMERAL = "SECRET_KEY non impostata: le sessioni non sopravvivono a un riavvio"
CLEARED = re.compile(
    r"^Storico eliminato: (\d+) richiest[ae], (\d+) event[oi]\. (\d+) richiest[ae] conservat[ae]\.$"
)


def fact(page, key):
    return page.locator(f"#view-system [data-fact={key}] dd")


def setting(page, key):
    return page.locator(f"#view-system tr[data-key={key}]")


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------
def test_system_shows_state_access_limits_and_settings(themed_console):
    console = themed_console
    page = console.page
    console.open("#/system", "system")
    view = page.locator("#view-system")
    assert page.title() == "Sistema · Console SMR"
    # Stato
    expect(fact(page, "db")).to_have_text("raggiungibile")
    expect(fact(page, "worker")).to_contain_text("Worker attivo")
    expect(fact(page, "version")).to_have_text(__version__)
    expect(fact(page, "worker-version")).to_have_text(__version__)
    expect(fact(page, "worker-version")).not_to_contain_text("versione diversa")
    asset = page.locator("html").get_attribute("data-asset-version")
    expect(fact(page, "asset-version")).to_have_text(asset)
    expect(fact(page, "ws-clients")).to_have_text(re.compile(r"^\d+$"))
    # Avvisi
    expect(view.locator("section", has_text="Avvisi")).to_contain_text("Nessun avviso")
    # Accesso
    expect(fact(page, "token")).to_have_text("sì")
    expect(fact(page, "oauth")).to_have_text("no")
    expect(fact(page, "cookie-secure")).to_have_text("automatico (solo su HTTPS)")
    expect(fact(page, "session-max-age")).to_have_text("12 ore")
    expect(fact(page, "session-idle-timeout")).to_have_text("dopo 2 ore senza attività")
    expect(fact(page, "trusted-origins")).to_have_text("nessuna")
    expect(fact(page, "admin-groups")).to_have_text("nessuno")
    expect(fact(page, "requeue-max-age")).to_have_text("1 giorno")
    # Limiti effettivi (the worker's heartbeat)
    limits = view.locator(".smr-system-limits")
    expect(limits).to_contain_text("Al massimo 5 link ogni 10 minuti per chat")
    expect(limits).to_contain_text("Al massimo 20 link ogni giorno per chat")
    expect(limits).to_contain_text("Al massimo 10 richieste in attesa per chat")
    expect(limits).to_contain_text("Duplicati rifiutati per 90 minuti")
    expect(limits).to_contain_text("Ritardo massimo 1 ora")
    expect(view.locator(".smr-system-source")).to_contain_text("riportati dal worker")
    # Impostazioni del bot: Italian label, raw key, value with its unit
    size = setting(page, "max_download_bytes")
    expect(size).to_contain_text("Dimensione massima del download")
    expect(size.locator(".smr-system-setting-key")).to_have_text("max_download_bytes")
    expect(size.locator("td")).to_have_text(re.compile(r"^\d+(,\d)? (KiB|MiB|GiB)$"))
    expect(setting(page, "rate_limits").locator(".smr-badge").first).to_have_text(
        re.compile(r"^\d+ link ogni ")
    )
    expect(setting(page, "duplicate_window_seconds").locator("td")).to_have_text(
        re.compile(r"^\d+ (secondi|minuti|ore|giorni|secondo|minuto|ora|giorno)$")
    )
    expect(setting(page, "allowed_providers").locator("td")).to_have_text("nessuno")
    expect(setting(page, "webhook_configured").locator("td")).to_have_text(
        re.compile(r"^(sì|no)$")
    )
    expect(setting(page, "unsupported_link_reply").locator("td")).not_to_have_text(
        re.compile(r"^(sì|no)$")
    )
    # Manutenzione and Preferenze
    expect(view.get_by_role("button", name="Pulisci lo storico…")).to_be_visible()
    expect(view.get_by_label("Righe per pagina")).to_have_value("25")
    console.screenshot("system")
    for selector in (
        "#view-system [data-fact=db] .smr-badge",
        "#view-system .smr-system-source .smr-badge",
        "#view-system .smr-system-chips .smr-badge",
        "#view-system .smr-system-fact dt",
        "#view-system .smr-system-setting-key",
        "#view-system .smr-system-note",
        "#view-system .smr-system-danger .smr-card-title",
        "#view-system .smr-system-inline time",
        "#view-system .btn-check:checked + label",
        "#view-system .btn-check:not(:checked) + label",
        "#view-system .smr-empty-title",
    ):
        console.assert_contrast(selector)


def test_a_different_worker_version_is_flagged(console):
    page = console.page
    seed = console.server.seed
    console.open("#/system", "system")
    expect(fact(page, "worker-version")).to_have_text(__version__)
    db.set_worker_status({**seed.worker, "version": "9.9.9"})
    page.click("#refreshBtn")
    expect(fact(page, "worker-version")).to_contain_text("9.9.9")
    expect(fact(page, "worker-version").locator(".smr-badge")).to_have_text(
        "versione diversa"
    )
    console.assert_contrast("#view-system [data-fact=worker-version] .smr-badge")


@pytest.mark.parametrize(
    "gui_server_options",
    [
        {
            "settings": AuthSettings(
                secret_key="k" * 40, secret_key_ephemeral=True, admin_token=TOKEN
            )
        },
        {"settings": AuthSettings.from_env({"ADMIN_TOKEN": TOKEN})},
    ],
    ids=["flag", "from-env"],
    indirect=True,
)
def test_an_ephemeral_secret_key_is_a_warning(console):
    page = console.page
    console.open("#/system", "system")
    warnings = page.locator("#view-system .smr-system-warnings > li")
    expect(warnings.last.locator(".smr-system-warning-text")).to_have_text(EPHEMERAL)
    # a warning about the console itself, not about the bot
    expect(warnings.last).to_have_attribute("data-kind", "gui")
    expect(warnings.last.locator(".smr-badge")).to_have_text("console")
    server = page.evaluate(
        "() => fetch('api/config').then((r) => r.json()).then((c) => c.warnings.length)"
    )
    expect(warnings).to_have_count(server + 1)
    console.assert_contrast("#view-system .smr-system-warnings > li")
    console.screenshot("system-warnings")


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------
def test_the_theme_preference_applies_and_persists(console):
    page = console.page
    html = page.locator("html")
    console.open("#/system", "system")
    view = page.locator("#view-system")
    expect(view.get_by_label("Automatico (sistema)")).to_be_checked()
    view.locator("label", has_text="Scuro").click()
    expect(html).to_have_attribute("data-bs-theme", "dark")
    expect(html).to_have_attribute("data-theme-pref", "dark")
    expect(page.locator("#themeMenu [data-theme-value=dark]")).to_have_attribute(
        "aria-checked", "true"
    )
    page.reload()
    console.wait_view("system")
    expect(html).to_have_attribute("data-bs-theme", "dark")
    expect(view.get_by_label("Scuro")).to_be_checked()
    # the header menu and the card stay in sync
    page.click("#themeMenuBtn")
    page.locator("#themeMenu [data-theme-value=light]").click()
    expect(html).to_have_attribute("data-bs-theme", "light")
    expect(view.get_by_label("Chiaro")).to_be_checked()
    view.locator("label", has_text="Automatico (sistema)").click()
    expect(html).to_have_attribute("data-theme-pref", "auto")
    expect(html).to_have_attribute("data-bs-theme", "light")  # the context is light
    assert page.evaluate("() => localStorage.getItem('smr-theme')") is None


def test_the_privacy_switch_and_the_page_size(console):
    page = console.page
    html = page.locator("html")
    console.open("#/system", "system")
    view = page.locator("#view-system")
    switch = view.get_by_role("switch", name="Modalità riservata")
    expect(switch).not_to_be_checked()
    switch.check()
    expect(html).to_have_attribute("data-privacy", "on")
    expect(page.locator("#privacyToggle")).to_have_attribute("aria-pressed", "true")
    page.click("#privacyToggle")
    expect(html).not_to_have_attribute("data-privacy", "on")
    expect(switch).not_to_be_checked()
    view.get_by_label("Righe per pagina").select_option("50")
    assert page.evaluate("() => localStorage.getItem('smr-pref:page-size')") == "50"
    page.reload()
    console.wait_view("system")
    expect(view.get_by_label("Righe per pagina")).to_have_value("50")


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------
def test_clear_history_needs_the_typed_word(console, api):
    page = console.page
    seed = console.server.seed
    # default settings: the worker reports no limits, the console's config applies
    db.set_worker_status({k: v for k, v in seed.worker.items() if k != "rate_limits"})
    keep = gui_queries.history_keep_seconds(
        gui_queries.effective_limits(gui_queries.load_worker())
    )
    assert keep == 30 * 86400
    console.open("#/system", "system")
    view = page.locator("#view-system")
    expect(view.locator(".smr-system-source")).to_contain_text(
        "configurazione della console"
    )
    button = view.get_by_role("button", name="Pulisci lo storico…")
    button.click()
    box = page.locator("dialog.smr-dialog")
    expect(box.locator(".smr-dialog-title")).to_have_text("Pulire lo storico?")
    for text in (
        "tutte quelle degli ultimi 90 minuti",
        "duplicati e le modifiche ai messaggi",
        "le completate o fallite degli ultimi 30 giorni",
        "limiti di frequenza",
    ):
        expect(box).to_contain_text(text)
    confirm = box.locator(".smr-dialog-footer > button").last
    expect(confirm).to_have_text("Elimina lo storico")
    expect(confirm).to_be_disabled()
    typed = box.get_by_label("Per confermare scrivi")
    expect(typed).to_be_focused()
    typed.fill("elimina")
    expect(confirm).to_be_disabled()
    console.screenshot("system-clear-history")
    # cancel: nothing deleted
    requests_before = api.get("/api/requests", params={"limit": 1}).json()["total"]
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    expect(button).to_be_focused()
    assert (
        api.get("/api/requests", params={"limit": 1}).json()["total"] == requests_before
    )
    events_before = api.get("/api/events", params={"limit": 1}).json()["total"]
    button.click()
    page.locator("dialog.smr-dialog").get_by_label("Per confermare scrivi").fill(
        "ELIMINA"
    )
    page.locator("dialog.smr-dialog .smr-dialog-footer > button").last.click()
    toast = page.locator("#toasts .smr-toast.tone-success")
    expect(toast).to_have_text(CLEARED)
    deleted, events, kept = (int(n) for n in CLEARED.match(toast.inner_text()).groups())
    requests_after = api.get("/api/requests", params={"limit": 1}).json()["total"]
    assert deleted > 0
    assert requests_before - requests_after == deleted
    active = sum(
        seed.counts.get(status, 0) for status in ("queued", "processing", "sending")
    )
    assert kept == requests_after - active
    assert events == events_before
    log = api.get("/api/events").json()["items"]
    assert log[-1]["type"] == "history_cleared"
    assert log[-1]["actor"] == "gui:token"


# ---------------------------------------------------------------------------
# Error state and phone layout
# ---------------------------------------------------------------------------
def test_error_state_and_retry(console):
    page = console.page
    pattern = re.compile(r".*/api/config$")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail":"configurazione rotta"}',
            ),
        )
        console.goto("#/system")
        view = page.locator("#view-system")
        expect(view).to_have_attribute("data-state", "error")
        expect(view.locator(".smr-error-state")).to_contain_text("configurazione rotta")
        page.unroute(pattern)
    view.get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    expect(fact(page, "version")).to_have_text(__version__)


def test_system_on_a_phone(mobile_console):
    console = mobile_console
    page = console.page
    console.open("#/system", "system")
    expect(fact(page, "cookie-secure")).to_have_text("automatico (solo su HTTPS)")
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    console.screenshot("system-mobile")
    console.assert_contrast("#view-system .smr-system-setting-key")
