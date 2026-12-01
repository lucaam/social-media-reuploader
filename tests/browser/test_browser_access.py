"""Accessi (views/access.js): your session, the sessions and the users.

Seed: an active OAuth session of anna@example.com (Firefox on Linux, client
10.0.0.5), a revoked one of bob@example.com, the users admin@example.com
(admin) and user@example.com (user). The browser's own session comes from
the token login of the fixture.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta

from playwright.sync_api import expect

from src import db

LAST_ADMIN = (
    "È l'ultimo amministratore: aggiungine un altro prima di rimuoverlo"
    " (oppure configura ADMIN_TOKEN o OAUTH_ADMIN_GROUPS)"
)
SELF_WARNING = (
    "Perderai l'accesso alla console se non sei amministratore tramite gruppo o token"
)
DATE = re.compile(r"\d{2}/\d{2}/\d{2}, \d{2}:\d{2}:\d{2}")


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def sessions_table(page):
    return page.locator("#view-access .smr-access-sessions")


def users_table(page):
    return page.locator("#view-access .smr-access-users")


def dialog(page):
    return page.locator("dialog.smr-dialog")


def active_sessions(api) -> list[dict]:
    return api.get("/api/sessions").json()["items"]


def users(api) -> dict[str, dict]:
    return {item["email"]: item for item in api.get("/api/users").json()["items"]}


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------
def test_access_renders_sessions_and_users(themed_console):
    console = themed_console
    page = console.page
    console.open("#/access", "access")
    view = page.locator("#view-access")
    assert page.title() == "Accessi · Console SMR"
    # your session
    mine = view.locator(".smr-access-self")
    expect(mine).to_contain_text("Amministratore (token)")
    expect(mine).to_contain_text("Accesso con token")
    expect(mine.locator(".smr-access-fact", has_text="Scade")).to_contain_text(DATE)
    expect(view.get_by_role("button", name="Esci")).to_be_visible()
    # the sessions: this one, and Anna's OAuth session
    sessions = sessions_table(page)
    current = sessions.locator("tbody tr", has_text="Questa sessione")
    expect(current).to_have_count(1)
    expect(current).to_contain_text("Token amministratore")
    expect(current.get_by_role("button", name=re.compile("Termina"))).to_have_count(0)
    anna = sessions.locator("tbody tr", has_text="anna@example.com")
    expect(anna).to_contain_text("Anna Rossi")
    expect(anna).to_contain_text("gruppi: staff")
    expect(anna.locator(".smr-badge", has_text="OAuth")).to_be_visible()
    expect(anna.locator(".smr-access-client")).to_have_text("10.0.0.5")
    expect(anna.locator(".smr-access-client")).to_have_class(re.compile(r"\bsmr-pii\b"))
    summary = anna.locator(".smr-access-ua summary")
    expect(summary).to_have_text("Firefox su Linux")
    expect(anna.get_by_role("button", name="Termina…")).to_be_visible()
    expect(sessions).not_to_contain_text("bob@example.com")  # revoked
    expect(view.get_by_role("button", name="Termina tutte le altre…")).to_be_enabled()
    # the users
    table = users_table(page)
    expect(table.locator("tbody tr")).to_have_count(2)
    admin = table.locator("tbody tr", has_text="admin@example.com")
    expect(admin.locator(".smr-badge", has_text="Amministratore")).to_be_visible()
    expect(admin.get_by_role("button", name="Rendi utente")).to_be_visible()
    user = table.locator("tbody tr", has_text="user@example.com")
    expect(user.get_by_role("button", name="Rendi amministratore")).to_be_visible()
    expect(table.locator(".smr-badge", has_text="Tu")).to_have_count(0)  # token login
    expect(view.locator(".smr-access-summary").last).to_contain_text(
        "2 utenti · 1 amministratore in totale"
    )
    console.screenshot("access")
    for selector in (
        "#view-access .smr-access-sessions .smr-badge",
        "#view-access .smr-access-sessions tbody tr .smr-badge.tone-info",
        "#view-access .smr-access-sessions tbody tr .smr-badge.tone-success",
        "#view-access .smr-access-users .smr-badge.tone-primary",
        "#view-access .smr-access-sub",
        "#view-access .smr-access-summary",
        "#view-access .smr-access-hint",
        "#view-access .smr-access-fact dt",
        "#view-access .smr-access-ua summary",
        "#view-access .smr-page-description",
    ):
        console.assert_contrast(selector)
    # the full user agent is one tap away (touch devices have no tooltips)
    summary.click()
    expect(anna.locator(".smr-access-ua-full")).to_have_text(
        re.compile(r"Firefox/140\.0$")
    )
    # the roles help
    help_box = view.locator("details.smr-access-help")
    help_box.locator("summary").click()
    expect(help_box).to_contain_text("OAUTH_ADMIN_GROUPS")
    expect(help_box).to_contain_text("OAUTH_ASSUME_EMAIL_VERIFIED")


def test_a_new_login_appears_live(console):
    page = console.page
    console.open("#/access", "access")
    expect(sessions_table(page).locator("tbody tr")).to_have_count(2)
    db.create_gui_session(
        hashlib.sha256(b"live-session-carla").hexdigest(),
        auth="oauth",
        expires_at=_iso(datetime.now(UTC) + timedelta(hours=4)),
        subject="carla",
        email="carla@example.com",
        email_verified=True,
        name="Carla",
        client="10.0.0.7",
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
    )
    carla = sessions_table(page).locator("tbody tr", has_text="carla@example.com")
    expect(carla).to_have_count(1, timeout=10000)
    expect(carla.locator(".smr-access-ua summary")).to_have_text("Chrome su Windows")


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def test_terminate_one_session(console, api):
    page = console.page
    anna_id = console.server.seed.sessions["anna"]
    console.open("#/access", "access")
    anna = sessions_table(page).locator("tbody tr", has_text="anna@example.com")
    anna.get_by_role("button", name="Termina…").click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Terminare la sessione di anna@example.com?"
    )
    footer = box.locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Annulla", "Termina"])
    expect(footer.first).to_be_focused()  # destructive: Enter never confirms
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    assert anna_id in {item["id"] for item in active_sessions(api)}
    anna.get_by_role("button", name="Termina…").click()
    dialog(page).locator(".smr-dialog-footer > button").last.click()
    expect(page.locator("#toasts .smr-toast")).to_contain_text(
        "Sessione terminata: anna@example.com"
    )
    expect(anna).to_have_count(0)
    assert anna_id not in {item["id"] for item in active_sessions(api)}
    expect(
        page.locator("#view-access").get_by_role(
            "button", name="Termina tutte le altre…"
        )
    ).to_be_disabled()


def test_the_focus_stays_in_the_sessions_after_a_revoke(console):
    page = console.page
    console.open("#/access", "access")
    anna = sessions_table(page).locator("tbody tr", has_text="anna@example.com")
    anna.get_by_role("button", name="Termina…").focus()
    page.keyboard.press("Enter")
    dialog(page).locator(".smr-dialog-footer > button").last.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#toasts .smr-toast")).to_contain_text("Sessione terminata")
    expect(anna).to_have_count(0)
    # the only other session (this one) has no action: the card's title
    card = page.locator("#view-access .card", has=page.locator(".smr-access-sessions"))
    expect(card.locator(".smr-card-title, h2").first).to_be_focused()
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


def test_terminate_all_the_others_needs_the_typed_word(console, api):
    page = console.page
    console.open("#/access", "access")
    button = page.locator("#view-access").get_by_role(
        "button", name="Termina tutte le altre…"
    )
    button.click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Terminare tutte le altre sessioni?"
    )
    expect(box).to_contain_text("Un'altra sessione verrà terminata")
    confirm = box.locator(".smr-dialog-footer > button").last
    expect(confirm).to_have_text("Termina le altre sessioni")
    typed = box.get_by_label("Per confermare scrivi")
    expect(typed).to_be_focused()
    expect(confirm).to_be_disabled()
    typed.fill("termina")
    expect(confirm).to_be_disabled()
    typed.press("Enter")
    expect(box).to_be_visible()
    # cancel leaves every session open
    box.locator(".smr-dialog-footer > button").first.click()
    expect(box).to_have_count(0)
    assert len(active_sessions(api)) == 2
    button.click()
    typed = dialog(page).get_by_label("Per confermare scrivi")
    typed.fill("TERMINA")
    confirm = dialog(page).locator(".smr-dialog-footer > button").last
    expect(confirm).to_be_enabled()
    confirm.click()
    expect(page.locator("#toasts .smr-toast")).to_contain_text("Terminata 1 sessione")
    remaining = active_sessions(api)
    assert [item["who"] for item in remaining] == ["Token amministratore"]
    expect(button).to_be_disabled()
    expect(sessions_table(page).locator("tbody tr")).to_have_count(1)
    # this page's own session is still valid
    expect(page.locator("#app")).to_be_visible()
    console.open("#/system", "system")


def test_the_switch_shows_ended_sessions(console):
    page = console.page
    console.open("#/access", "access")
    table = sessions_table(page)
    expect(table).not_to_contain_text("bob@example.com")
    page.locator("#view-access").get_by_label(
        "Mostra anche le sessioni concluse"
    ).check()
    expect(page).to_have_url(re.compile(r"#/access\?include_ended=1$"))
    bob = table.locator("tbody tr", has_text="bob@example.com")
    expect(bob.locator(".smr-badge.tone-secondary")).to_have_text(
        re.compile(r"^Terminata .+ da gui:token$")
    )
    expect(bob.get_by_role("button", name="Termina…")).to_have_count(0)
    console.assert_contrast(
        "#view-access .smr-access-sessions tbody tr .smr-badge.tone-secondary"
    )
    # the button counts active sessions only
    expect(
        page.locator("#view-access").get_by_role(
            "button", name="Termina tutte le altre…"
        )
    ).to_be_enabled()
    page.locator("#view-access").get_by_label(
        "Mostra anche le sessioni concluse"
    ).uncheck()
    expect(page).to_have_url(re.compile(r"#/access$"))
    expect(bob).to_have_count(0)


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
def test_users_search(console):
    page = console.page
    console.open("#/access", "access")
    search = page.locator("#view-access").get_by_label("Cerca utenti")
    search.fill("user@")
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"#/access\?q=user%40$"))
    rows = users_table(page).locator("tbody tr")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("user@example.com")
    expect(page.locator("#view-access")).to_contain_text("1 utente trovato")
    search.fill("nessuno-xyz")
    search.press("Enter")
    expect(users_table(page).locator(".smr-empty-title")).to_have_text(
        "Nessun utente corrisponde alla ricerca"
    )
    search.fill("")
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"#/access$"))
    expect(rows).to_have_count(2)


def test_add_a_user(console, api):
    page = console.page
    console.open("#/access", "access")
    posts: list[str] = []
    page.on(
        "request",
        lambda request: (
            posts.append(request.url)
            if request.method == "POST" and request.url.endswith("/api/users")
            else None
        ),
    )
    page.locator("#view-access").get_by_role("button", name="Aggiungi utente").click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text("Aggiungi utente")
    email = box.get_by_label("E-mail")
    expect(email).to_be_focused()
    expect(email).to_have_attribute("maxlength", "320")
    expect(box.get_by_label("Utente", exact=True)).to_be_checked()
    expect(box).to_contain_text("Può accedere con OAuth ma non amministra la console.")
    # empty: our own feedback only, not the browser's bubble on top of it
    # (reportValidity() shows it; checkValidity() does not)
    page.evaluate("""() => {
          window.__bubbles = 0
          const native = HTMLFormElement.prototype.reportValidity
          HTMLFormElement.prototype.reportValidity = function () {
            window.__bubbles += 1
            return native.call(this)
          }
          for (const el of document.querySelectorAll('dialog.smr-dialog input')) {
            el.reportValidity = () => { window.__bubbles += 1; return el.checkValidity() }
          }
        }""")
    box.get_by_role("button", name="Aggiungi").click()
    expect(email).to_have_attribute("aria-invalid", "true")
    expect(box.locator(".invalid-feedback")).to_have_text("Inserisci l'e-mail")
    expect(email).to_be_focused()
    assert page.evaluate("() => window.__bubbles") == 0
    # invalid e-mail: inline validation, nothing sent
    email.fill("non-una-mail")
    box.get_by_role("button", name="Aggiungi").click()
    expect(email).to_have_class(re.compile(r"\bis-invalid\b"))
    expect(box.locator(".invalid-feedback")).to_have_text("Indirizzo e-mail non valido")
    assert posts == []
    # duplicate: the server's 409 inside the dialog
    with console.allow_console("status of 409"):
        email.fill("user@example.com")
        expect(email).not_to_have_class(re.compile(r"\bis-invalid\b"))
        box.get_by_role("button", name="Aggiungi").click()
        expect(box.locator(".smr-dialog-error")).to_have_text(
            "Esiste già un utente con questa e-mail"
        )
    expect(page.locator("#toasts .smr-toast.tone-danger")).to_have_count(0)
    console.assert_contrast("dialog.smr-dialog .smr-dialog-error")
    console.screenshot("access-add-user")
    # a valid one
    email.fill("nuova@example.com")
    box.get_by_label("Nome utente (facoltativo)").fill("nuova")
    box.get_by_label("Amministratore").check()
    box.get_by_role("button", name="Aggiungi").click()
    expect(box).to_have_count(0)
    expect(page.locator("#toasts .smr-toast.tone-success")).to_contain_text(
        "Utente aggiunto: nuova@example.com"
    )
    created = users(api)["nuova@example.com"]
    assert created["role"] == "admin" and created["username"] == "nuova"
    expect(
        users_table(page).locator("tbody tr", has_text="nuova@example.com")
    ).to_have_count(1)


def test_role_change_is_confirmed(console, api):
    page = console.page
    console.open("#/access", "access")
    row = users_table(page).locator("tbody tr", has_text="user@example.com")
    row.get_by_role("button", name="Rendi amministratore").click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Rendere user@example.com amministratore?"
    )
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    assert users(api)["user@example.com"]["role"] == "user"
    row.get_by_role("button", name="Rendi amministratore").click()
    dialog(page).get_by_role("button", name="Rendi amministratore").click()
    expect(page.locator("#toasts .smr-toast.tone-success")).to_contain_text(
        "Ruolo aggiornato: user@example.com ora è Amministratore"
    )
    assert users(api)["user@example.com"]["role"] == "admin"
    # demoting someone else: a destructive confirm (the cancel button has the focus)
    row.get_by_role("button", name="Rendi utente").click()
    footer = dialog(page).locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Annulla", "Rendi utente"])
    expect(footer.first).to_be_focused()
    expect(dialog(page).get_by_label("Per confermare scrivi")).to_have_count(0)
    footer.last.click()
    expect(dialog(page)).to_have_count(0)
    assert users(api)["user@example.com"]["role"] == "user"


def test_delete_a_user(console, api):
    page = console.page
    console.open("#/access", "access")
    row = users_table(page).locator("tbody tr", has_text="user@example.com")
    row.get_by_role("button", name=re.compile(r"^Elimina…")).click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Eliminare l'utente user@example.com?"
    )
    footer = box.locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Annulla", "Elimina"])
    expect(footer.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    assert "user@example.com" in users(api)
    row.get_by_role("button", name=re.compile(r"^Elimina…")).click()
    dialog(page).locator(".smr-dialog-footer > button").last.click()
    expect(page.locator("#toasts .smr-toast.tone-success")).to_contain_text(
        "Utente eliminato: user@example.com"
    )
    expect(row).to_have_count(0)
    assert "user@example.com" not in users(api)


def test_yourself_needs_the_typed_word_and_the_last_admin_error_is_inline(console, api):
    page = console.page
    admin_id = console.server.seed.users["admin"]

    def mark_self(route):
        if route.request.method != "GET":
            route.continue_()
            return
        response = route.fetch()
        data = response.json()
        for item in data["items"]:
            item["is_self"] = item["email"] == "admin@example.com"
        route.fulfill(response=response, json=data)

    page.route(re.compile(r".*/api/users\?.*"), mark_self)
    page.route(
        re.compile(r".*/api/users/\d+/role$"),
        lambda route: route.fulfill(
            status=409, content_type="application/json", json={"detail": LAST_ADMIN}
        ),
    )
    console.open("#/access", "access")
    row = users_table(page).locator("tbody tr", has_text="admin@example.com")
    expect(row.locator(".smr-badge", has_text="Tu")).to_be_visible()
    console.assert_contrast("#view-access .smr-access-users .smr-badge.tone-info")
    row.get_by_role("button", name="Rendi utente").click()
    box = dialog(page)
    expect(box).to_contain_text(SELF_WARNING)
    typed = box.get_by_label("Per confermare scrivi")
    expect(box.locator(".smr-dialog-typed")).to_contain_text(
        "Per confermare scrivi CONFERMO"
    )
    expect(typed).to_be_focused()
    confirm = box.get_by_role("button", name="Rendi utente")
    expect(confirm).to_be_disabled()
    typed.fill("confermo")
    expect(confirm).to_be_disabled()
    typed.fill("CONFERMO")
    expect(confirm).to_be_enabled()
    console.assert_contrast("dialog.smr-dialog .smr-access-warning")
    console.screenshot("access-self-demotion")
    with console.allow_console("status of 409"):
        confirm.click()
        expect(box.locator(".smr-dialog-error")).to_have_text(LAST_ADMIN)
    expect(box).to_be_visible()
    expect(page.locator("#toasts .smr-toast.tone-danger")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    assert users(api)["admin@example.com"]["role"] == "admin"
    # deleting yourself: the same typed confirmation
    row.get_by_role("button", name=re.compile(r"^Elimina…")).click()
    box = dialog(page)
    expect(box).to_contain_text(SELF_WARNING)
    expect(box.get_by_role("button", name="Elimina")).to_be_disabled()
    box.get_by_label("Per confermare scrivi").fill("CONFERMO")
    expect(box.get_by_role("button", name="Elimina")).to_be_enabled()
    box.locator(".smr-dialog-footer > button").first.click()
    expect(box).to_have_count(0)
    assert admin_id in {item["id"] for item in api.get("/api/users").json()["items"]}


# ---------------------------------------------------------------------------
# api/me with or without the session metadata (backend-security adds it)
# ---------------------------------------------------------------------------
def _patch_me(session):
    def handler(route):
        response = route.fetch()
        data = response.json()
        if session is None:
            data.pop("session", None)
        elif data.get("authenticated"):
            data["session"] = session
        route.fulfill(response=response, json=data)

    return handler


def test_your_session_without_the_session_metadata(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    page.route(re.compile(r".*/api/me$"), _patch_me(None))
    console.login()
    console.open("#/access", "access")
    mine = page.locator("#view-access .smr-access-self")
    # from the current row of api/sessions
    expect(mine.locator(".smr-access-fact", has_text="Iniziata")).not_to_contain_text(
        "—"
    )
    expect(mine.locator(".smr-access-fact", has_text="Scade")).to_contain_text(DATE)
    expect(mine).not_to_contain_text("Scadenza per inattività")


def test_your_session_with_the_session_metadata(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    now = datetime.now(UTC)
    session = {
        "id": 99,
        "created_at": _iso(now - timedelta(hours=3)),
        "expires_at": _iso(now + timedelta(hours=9)),
        "last_seen_at": _iso(now),
        "idle_timeout_seconds": 7200,
        "idle_expires_at": _iso(now + timedelta(hours=2)),
    }
    page.route(re.compile(r".*/api/me$"), _patch_me(session))
    console.login()
    console.open("#/access", "access")
    mine = page.locator("#view-access .smr-access-self")
    expect(mine.locator(".smr-access-fact", has_text="Iniziata")).to_contain_text(
        "3 ore fa"
    )
    expect(mine.locator(".smr-access-fact", has_text="Scade")).to_contain_text(DATE)
    expect(mine.locator(".smr-access-idle")).to_contain_text(
        "Scadenza per inattività: dopo 2 ore senza attività"
    )
    console.assert_contrast("#view-access .smr-access-idle")


# ---------------------------------------------------------------------------
# Error state and phone layout
# ---------------------------------------------------------------------------
def test_error_state_and_retry(console):
    page = console.page
    pattern = re.compile(r".*/api/sessions\?.*")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail":"sessioni rotte"}',
            ),
        )
        console.goto("#/access")
        view = page.locator("#view-access")
        expect(view).to_have_attribute("data-state", "error")
        expect(sessions_table(page).locator(".smr-error-state")).to_contain_text(
            "sessioni rotte"
        )
        page.unroute(pattern)
    sessions_table(page).get_by_role("button", name="Riprova").click()
    expect(view).to_have_attribute("data-state", "ready")
    expect(
        sessions_table(page).locator("tbody tr", has_text="anna@example.com")
    ).to_have_count(1)


def test_access_on_a_phone(mobile_console):
    console = mobile_console
    page = console.page
    console.open("#/access", "access")
    anna = sessions_table(page).locator("tbody tr", has_text="anna@example.com")
    expect(anna).to_be_visible()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    console.screenshot("access-mobile")
    anna.locator(".smr-access-ua summary").click()
    expect(anna.locator(".smr-access-ua-full")).to_be_visible()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth + 1")
    console.assert_contrast("#view-access .smr-access-sessions .smr-badge")
