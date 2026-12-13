"""Autorizzazioni (views/authorization.js): the access control of the bot.

``bot_access`` seeds it through :mod:`src.access`, as the bot does:

* administrators: Carla (``CONFIG_ADMIN``, from BOT_ADMIN_IDS) and Bruno
  (``GUI_ADMIN``, named from the console, groups without confirmation);
* users: Anna (authorised from the console), Troll (blocked by Carla on
  Telegram), Mario, Giulia and @spam_bot_fan waiting, and the private chat of
  the browser seed (111) authorised by the upgrade ("preexisting");
* groups: "Amici del calcetto" (supergroup added by Mario) and the channel
  "<b>Notizie</b>" (added by Giulia) waiting, "Famiglia" approved because
  Bruno added it, and the seed's group -1001 authorised by the upgrade.

Request ``bot_access`` before the console fixture (it seeds before the
login, so the nav badge has it at the start).
"""

from __future__ import annotations

import json
import re

import pytest
from playwright.sync_api import expect

from src import access, db
from tests.browser.conftest import SCREENSHOT_DIR

CONFIG_ADMIN = 1001
GUI_ADMIN = 1002
ANNA = 3001
TROLL = 4001
MARIO = 2001
GIULIA = 2002
SPAM = 2003
PREEXISTING_USER = 111
CALCETTO = -1001234567890
NEWS = -1009
FAMIGLIA = -1005
PREEXISTING_CHAT = -1001
# groups of the pairing alphabet joined by dashes (length and grouping are
# the server's: the console shows the code as returned)
CODE = re.compile(r"^[A-HJ-NP-Z2-9]+(-[A-HJ-NP-Z2-9]+)+$")
NO_OVERFLOW = "() => document.documentElement.scrollWidth <= innerWidth + 1"

MARIO_P = access.Person(MARIO, "mario", "Mario", "Rossi")
GIULIA_P = access.Person(GIULIA, None, "Giulia", None)


def seed_bot_access() -> None:
    access.check_private(access.Person(CONFIG_ADMIN, "carla", "Carla", "Capo"))
    access.sync_config_admins([CONFIG_ADMIN])
    access.check_private(access.Person(GUI_ADMIN, "bruno", "Bruno", None))
    access.add_admin(
        GUI_ADMIN, actor="gui:token", source="gui", auto_approve_groups=True
    )
    access.check_private(access.Person(ANNA, "anna", "Anna", "Bianchi"))
    access.decide_user(ANNA, "allow", actor="gui:token")
    access.check_private(access.Person(TROLL, "troll", "Troll", None))
    access.decide_user(TROLL, "block", actor=f"telegram:{CONFIG_ADMIN}")
    access.check_private(MARIO_P)
    access.check_private(GIULIA_P)
    access.check_private(access.Person(SPAM, "spam_bot_fan", None, None))
    access.on_bot_added(
        access.ChatInfo(CALCETTO, "supergroup", "Amici del calcetto"), MARIO_P
    )
    access.on_bot_added(
        access.ChatInfo(NEWS, "channel", "<b>Notizie</b>", "notizie"), GIULIA_P
    )
    access.on_bot_added(
        access.ChatInfo(FAMIGLIA, "group", "Famiglia"),
        access.Person(GUI_ADMIN, "bruno", "Bruno", None),
    )
    # what the upgrade writes (db._migration_8_access_control)
    now = db.now_iso()
    with db.write() as conn:
        conn.execute(
            "INSERT INTO tg_users (user_id, status, source, decided_at, decided_by,"
            " created_at, updated_at) VALUES (?, 'allowed', 'preexisting', ?,"
            " 'migration', ?, ?)",
            (PREEXISTING_USER, now, now, now),
        )
        conn.execute(
            "INSERT INTO tg_chats (chat_id, chat_type, status, is_member, source,"
            " decided_at, decided_by, created_at, updated_at) VALUES (?, 'group',"
            " 'allowed', 1, 'preexisting', ?, 'migration', ?, ?)",
            (PREEXISTING_CHAT, now, now, now),
        )


@pytest.fixture(autouse=True)
def _real_access_defaults(monkeypatch):
    """tests/conftest.py opens the access policies for the other tests: here
    the defaults of the configuration apply."""
    from src import config

    monkeypatch.setattr(config, "ACCESS_PRIVATE_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_GROUP_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_PENDING_GROUPS", "stay")


@pytest.fixture
def bot_access(gui_server):
    seed_bot_access()


def view(page):
    return page.locator("#view-authorization")


def dialog(page):
    return page.locator("dialog.smr-dialog")


def toast(page, text, tone="success"):
    return page.locator(f"#toasts .smr-toast.tone-{tone}", has_text=text)


def nav_badge(page):
    return page.locator(
        "#navList .smr-nav-link[data-view=authorization] .smr-nav-badge"
    )


def kpi(page, key):
    return view(page).locator(f"[data-kpi={key}]")


def pending_users(page):
    return view(page).locator(".smr-authz-pending-users tbody tr")


def pending_chats(page):
    return view(page).locator(".smr-authz-pending-chats tbody tr")


def admins(page):
    return view(page).locator(".smr-authz-admins tbody tr")


def users(page):
    return view(page).locator(".smr-authz-users tbody tr")


def chats(page):
    return view(page).locator(".smr-authz-chats tbody tr")


def open_view(console):
    console.open("#/authorization", "authorization")


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------
def test_authorization_renders_every_section(bot_access, themed_console):
    console = themed_console
    page = console.page
    open_view(console)
    v = view(page)
    assert page.title() == "Autorizzazioni · Console SMR"
    link = page.locator("#navList .smr-nav-link[data-view=authorization]")
    expect(link).to_have_attribute("href", "#/authorization")
    expect(link.locator(".bi-shield-lock")).to_have_count(1)
    expect(nav_badge(page)).to_have_text("5")
    # summary
    expect(kpi(page, "pending").locator(".smr-kpi-value")).to_have_text("5")
    expect(kpi(page, "pending")).to_contain_text("Da gestire")
    expect(kpi(page, "pending")).to_contain_text("3 utenti · 2 gruppi")
    expect(kpi(page, "admins").locator(".smr-kpi-value")).to_have_text("2")
    expect(kpi(page, "users").locator(".smr-kpi-value")).to_have_text("4")
    expect(kpi(page, "users")).to_contain_text("1 bloccato")
    expect(kpi(page, "chats").locator(".smr-kpi-value")).to_have_text("2")
    expect(v.locator(".smr-authz-no-admin")).to_be_hidden()
    # waiting requests
    expect(pending_users(page)).to_have_count(3)
    mario = pending_users(page).filter(has_text="Mario Rossi")
    expect(mario).to_contain_text("@mario")
    expect(mario).to_contain_text("ID 2001")
    for name in ("Autorizza", "Rifiuta", "Blocca…"):
        expect(mario.get_by_role("button", name=re.compile("^" + name))).to_be_visible()
    expect(
        mario.get_by_role("button", name="Autorizza Mario Rossi (@mario)")
    ).to_be_visible()
    expect(pending_users(page).filter(has_text="@spam_bot_fan")).to_contain_text(
        "ID 2003"
    )
    expect(pending_chats(page)).to_have_count(2)
    calcetto = pending_chats(page).filter(has_text="Amici del calcetto")
    expect(calcetto).to_contain_text("Supergruppo")
    expect(calcetto).to_contain_text("ID -1001234567890")
    expect(calcetto).to_contain_text("Mario Rossi @mario (ID 2001)")
    expect(calcetto.locator("td[data-col=member]")).to_have_text("Sì")
    news = pending_chats(page).filter(has_text="Notizie")
    expect(news).to_contain_text("<b>Notizie</b>")  # Telegram input stays text
    expect(news).to_contain_text("Canale · @notizie")
    expect(v.locator(".smr-authz-pending-chats b")).to_have_count(0)
    # bot administrators
    expect(admins(page)).to_have_count(2)
    carla = admins(page).filter(has_text="Carla Capo")
    expect(carla.locator(".smr-badge")).to_have_text("BOT_ADMIN_IDS")
    expect(carla.get_by_role("button", name=re.compile("^Rimuovi"))).to_be_disabled()
    expect(carla).to_contain_text("È in BOT_ADMIN_IDS: si toglie dalla configurazione")
    expect(carla.get_by_role("switch")).not_to_be_checked()
    bruno = admins(page).filter(has_text="Bruno")
    expect(bruno.locator(".smr-badge")).to_have_text("Console")
    expect(bruno.get_by_role("switch")).to_be_checked()
    expect(bruno.get_by_role("button", name=re.compile("^Rimuovi"))).to_be_enabled()
    # users
    expect(users(page)).to_have_count(8)
    expect(v.locator(".smr-authz-users-summary")).to_have_text("8 utenti")
    old = users(page).filter(has_text="ID 111")
    expect(old.locator(".smr-authz-preexisting")).to_contain_text("Preesistente")
    expect(old.locator(".smr-authz-preexisting")).to_have_attribute(
        "title", re.compile("Autorizzato automaticamente dall'aggiornamento")
    )
    expect(old.locator("td[data-col=decision]")).to_contain_text("Aggiornamento")
    troll = users(page).filter(has_text="Troll")
    expect(troll.locator(".smr-badge[data-status=blocked]")).to_have_text("Bloccato")
    expect(troll.locator("td[data-col=decision]")).to_contain_text(
        "Admin Telegram 1001"
    )
    anna = users(page).filter(has_text="Anna Bianchi")
    expect(anna.locator(".smr-badge[data-status=allowed]")).to_have_text("Autorizzato")
    expect(anna.locator("td[data-col=decision]")).to_contain_text("gui:token")
    carla_user = users(page).filter(has_text="Carla Capo")
    expect(carla_user).to_contain_text("Amministratore del bot")
    expect(carla_user.get_by_role("button")).to_have_count(0)
    # groups and channels
    expect(chats(page)).to_have_count(4)
    expect(v.locator(".smr-authz-chats-summary")).to_have_text("4 gruppi")
    famiglia = chats(page).filter(has_text="Famiglia")
    expect(famiglia.locator(".smr-badge[data-status=allowed]")).to_have_text(
        "Approvato"
    )
    expect(famiglia.locator("td[data-col=decision]")).to_contain_text(
        "Admin Telegram 1002"
    )
    expect(famiglia.locator("td[data-col=added_by]")).to_contain_text("Bruno @bruno")
    seed_group = chats(page).filter(has_text="Gruppo senza titolo")
    expect(seed_group).to_contain_text("ID -1001")
    expect(seed_group.locator(".smr-authz-preexisting")).to_be_visible()
    # policies
    form = v.locator(".smr-authz-policies")
    private = form.get_by_label("Uso in privato")
    expect(private).to_have_value("default")
    expect(private.locator("option").first).to_have_text("Predefinito (Approvazione)")
    expect(form.locator("[data-policy=private] .smr-authz-policy-source")).to_have_text(
        "In uso: Approvazione · predefinito della configurazione"
        " (ACCESS_PRIVATE_POLICY)"
    )
    expect(form.get_by_label("Gruppi e canali")).to_have_value("default")
    expect(form.get_by_label("Gruppi in attesa di approvazione")).to_have_value(
        "default"
    )
    expect(v.locator(".smr-authz-limits")).to_contain_text(
        "Chi viene rifiutato può chiedere di nuovo dopo 1 giorno."
    )
    # names, usernames and titles are personal data (privacy mode)
    expect(mario.locator(".smr-pii").first).to_have_text("Mario Rossi")
    expect(news.locator(".smr-pii").first).to_have_text("<b>Notizie</b>")
    console.screenshot("authorization")
    for selector in (
        "#view-authorization [data-kpi=pending] .smr-kpi-value",
        "#view-authorization [data-kpi=pending] .smr-kpi-label",
        "#view-authorization [data-kpi=pending] .smr-kpi-sub > span:last-child",
        "#view-authorization .smr-badge.tone-warning",
        "#view-authorization .smr-badge.tone-success",
        "#view-authorization .smr-badge.tone-danger",
        "#view-authorization .smr-badge.tone-info",
        "#view-authorization .smr-badge.tone-primary",
        "#view-authorization .smr-badge.tone-secondary",
        "#view-authorization .smr-authz-hint",
        "#view-authorization .smr-authz-pending-users .small.text-body-secondary",
        "#view-authorization .smr-authz-config-admin .small",
        "#view-authorization .smr-authz-policy-hint",
        "#view-authorization .smr-authz-policy-source",
        "#view-authorization .smr-authz-users-summary",
        "#view-authorization .smr-authz-pairing .small",
        "#view-authorization .smr-page-description",
        "#view-authorization .smr-authz-policy-help summary",
        "#navList .smr-nav-link[data-view=authorization] .smr-nav-badge",
    ):
        console.assert_contrast(selector)


def test_without_bot_admins_or_data(themed_console):
    console = themed_console
    page = console.page
    open_view(console)
    v = view(page)
    alert = v.locator(".smr-authz-no-admin")
    expect(alert).to_be_visible()
    expect(alert).to_contain_text(
        "le richieste di accesso si possono gestire solo da qui"
    )
    expect(alert).to_contain_text("BOT_ADMIN_IDS")
    expect(alert).to_contain_text("codice di abbinamento")
    expect(kpi(page, "pending").locator(".smr-kpi-value")).to_have_text("0")
    expect(kpi(page, "pending")).not_to_contain_text("Da gestire")
    expect(v.locator(".smr-authz-requests-empty .smr-empty-title")).to_have_text(
        "Nessuna richiesta in attesa"
    )
    expect(v.locator(".smr-authz-admins .smr-empty-title")).to_have_text(
        "Nessun amministratore del bot"
    )
    expect(v.locator(".smr-authz-users .smr-empty-title")).to_have_text("Nessun utente")
    expect(v.locator(".smr-authz-chats .smr-empty-title")).to_have_text("Nessun gruppo")
    expect(nav_badge(page)).to_be_hidden()
    console.assert_contrast("#view-authorization .smr-authz-no-admin p")
    console.screenshot("authorization-empty")


# ---------------------------------------------------------------------------
# Waiting requests
# ---------------------------------------------------------------------------
def test_pending_requests_are_authorised_refused_and_blocked(bot_access, console):
    page = console.page
    open_view(console)
    v = view(page)
    mario = pending_users(page).filter(has_text="Mario Rossi")
    mario.get_by_role("button", name=re.compile("^Autorizza")).click()
    expect(toast(page, "Autorizzato: Mario Rossi (@mario)")).to_be_visible()
    expect(mario).to_have_count(0)
    row = access.get_user(MARIO)
    assert row["status"] == "allowed" and row["decided_by"] == "gui:token"
    # the focus stays in the list
    expect(view(page).locator(".smr-authz-pending-users button:focus")).to_have_count(1)
    giulia = pending_users(page).filter(has_text="Giulia")
    giulia.get_by_role("button", name=re.compile("^Rifiuta")).click()
    expect(toast(page, "Rifiutato: Giulia")).to_be_visible()
    expect(giulia).to_have_count(0)
    assert access.get_user(GIULIA)["status"] == "refused"
    # Blocca asks first; the safe button has the focus
    spam = pending_users(page).filter(has_text="@spam_bot_fan")
    spam.get_by_role("button", name=re.compile("^Blocca")).click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text("Bloccare @spam_bot_fan?")
    footer = box.locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Annulla", "Blocca"])
    expect(footer.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(box).to_have_count(0)
    assert access.get_user(SPAM)["status"] == "pending"
    spam.get_by_role("button", name=re.compile("^Blocca")).click()
    dialog(page).locator(".smr-dialog-footer > button").last.click()
    expect(toast(page, "Bloccato: @spam_bot_fan")).to_be_visible()
    assert access.get_user(SPAM)["status"] == "blocked"
    expect(v.locator(".smr-authz-pending-users-box")).to_be_hidden()
    # groups: approve one, block the channel
    calcetto = pending_chats(page).filter(has_text="Amici del calcetto")
    calcetto.get_by_role("button", name=re.compile("^Approva")).click()
    expect(toast(page, "Approvato: «Amici del calcetto»")).to_be_visible()
    assert access.get_chat(CALCETTO)["status"] == "allowed"
    news = pending_chats(page).filter(has_text="Notizie")
    news.get_by_role("button", name=re.compile("^Blocca")).click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text("Bloccare «<b>Notizie</b>»?")
    expect(box).to_contain_text("Il bot esce dal gruppo")
    box.locator(".smr-dialog-footer > button").last.click()
    expect(toast(page, "Bloccato: «<b>Notizie</b>»")).to_be_visible()
    assert access.get_chat(NEWS)["status"] == "blocked"
    expect(v.locator(".smr-authz-requests-empty .smr-empty-title")).to_have_text(
        "Nessuna richiesta in attesa"
    )
    expect(kpi(page, "pending").locator(".smr-kpi-value")).to_have_text("0")
    expect(nav_badge(page)).to_be_hidden()


def test_requests_and_the_nav_badge_follow_the_bot_live(bot_access, console):
    page = console.page
    console.open("#/overview", "overview")
    expect(nav_badge(page)).to_have_text("5")
    access.check_private(access.Person(7001, "nuova", "Nuova", None))
    expect(nav_badge(page)).to_have_text("6", timeout=10000)
    open_view(console)
    expect(pending_users(page).filter(has_text="Nuova")).to_have_count(1)
    access.check_private(access.Person(7002, "altra", "Altra", None))
    expect(pending_users(page).filter(has_text="Altra")).to_have_count(1, timeout=10000)
    expect(kpi(page, "pending").locator(".smr-kpi-value")).to_have_text("7")
    expect(nav_badge(page)).to_have_text("7")
    # an administrator decides on Telegram
    access.decide_user(7001, "allow", actor=f"telegram:{CONFIG_ADMIN}")
    expect(pending_users(page).filter(has_text="Nuova")).to_have_count(0, timeout=10000)
    nuova = users(page).filter(has_text="Nuova")
    expect(nuova.locator("td[data-col=decision]")).to_contain_text(
        "Admin Telegram 1001"
    )
    expect(nav_badge(page)).to_have_text("6")


def test_error_state_and_retry(bot_access, console):
    page = console.page
    pattern = re.compile(r".*/api/access/requests$")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500,
                content_type="application/json",
                body='{"detail":"richieste rotte"}',
            ),
        )
        console.goto("#/authorization")
        expect(view(page)).to_have_attribute("data-state", "error")
        expect(
            view(page).locator(".smr-authz-requests .smr-error-state")
        ).to_contain_text("richieste rotte")
        page.unroute(pattern)
    view(page).locator(".smr-authz-requests").get_by_role(
        "button", name="Riprova"
    ).click()
    expect(view(page)).to_have_attribute("data-state", "ready")
    expect(pending_users(page)).to_have_count(3)


# ---------------------------------------------------------------------------
# Bot administrators and the pairing code
# ---------------------------------------------------------------------------
def test_admins_switch_and_removal(bot_access, console):
    page = console.page
    open_view(console)
    bruno = admins(page).filter(has_text="Bruno")
    switch = bruno.get_by_role("switch")
    expect(switch).to_have_accessible_name(
        "Aggiunge il bot ai gruppi senza conferma (Bruno (@bruno))"
    )
    switch.uncheck()
    expect(
        toast(page, "Bruno (@bruno): i gruppi che aggiunge vanno confermati")
    ).to_be_visible()
    expect(switch).not_to_be_checked()
    assert access.get_user(GUI_ADMIN)["auto_approve_groups"] is False
    expect(switch).to_be_focused()
    switch.check()
    expect(
        toast(
            page, "Bruno (@bruno): i gruppi che aggiunge sono approvati senza conferma"
        )
    ).to_be_visible()
    assert access.get_user(GUI_ADMIN)["auto_approve_groups"] is True
    # the BOT_ADMIN_IDS admin keeps its switch, not its removal
    carla = admins(page).filter(has_text="Carla Capo")
    remove = carla.get_by_role("button", name=re.compile("^Rimuovi"))
    expect(remove).to_be_disabled()
    expect(remove).to_have_accessible_description(
        "È in BOT_ADMIN_IDS: si toglie dalla configurazione"
    )
    carla.get_by_role("switch").check()
    expect(
        toast(page, "Carla Capo (@carla): i gruppi che aggiunge sono approvati")
    ).to_be_visible()
    assert access.get_user(CONFIG_ADMIN)["auto_approve_groups"] is True
    # removing Bruno is confirmed
    bruno.get_by_role("button", name=re.compile("^Rimuovi")).click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Rimuovere Bruno (@bruno) dagli amministratori del bot?"
    )
    footer = box.locator(".smr-dialog-footer > button")
    expect(footer).to_have_text(["Annulla", "Rimuovi"])
    expect(footer.first).to_be_focused()
    footer.last.click()
    expect(
        toast(page, "Rimosso dagli amministratori del bot: Bruno (@bruno)")
    ).to_be_visible()
    expect(bruno).to_have_count(0)
    row = access.get_user(GUI_ADMIN)
    assert row["is_admin"] is False and row["status"] == "allowed"
    expect(kpi(page, "admins").locator(".smr-kpi-value")).to_have_text("1")
    # Bruno is now an ordinary user, with the actions of his status
    expect(
        users(page)
        .filter(has_text="Bruno")
        .get_by_role("button", name=re.compile("^Nomina amministratore"))
    ).to_be_visible()


def test_add_an_admin_by_telegram_id(bot_access, console):
    page = console.page
    open_view(console)
    view(page).get_by_role("button", name="Aggiungi amministratore…").click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Aggiungi amministratore del bot"
    )
    field = box.get_by_label("ID Telegram")
    expect(field).to_be_focused()
    submit = box.get_by_role("button", name="Aggiungi")
    submit.click()
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(box.locator(".invalid-feedback")).to_have_text("Inserisci l'ID Telegram")
    field.fill("-5")
    submit.click()
    expect(box.locator(".invalid-feedback")).to_have_text(
        "ID non valido: è un numero positivo, senza spazi né segni"
    )
    field.fill("9999999999999999")  # beyond 53 bits
    submit.click()
    expect(box.locator(".smr-dialog-error")).to_have_text(
        "ID non valido: è troppo lungo"
    )
    field.fill(" 5555 ")
    auto = box.get_by_role("switch", name="Aggiunge il bot ai gruppi senza conferma")
    expect(auto).to_have_accessible_description(re.compile("^Spento: i gruppi"))
    auto.check()
    console.screenshot("authorization-add-admin")
    submit.click()
    expect(box).to_have_count(0)
    expect(toast(page, "Amministratore del bot: ID 5555")).to_be_visible()
    row = access.get_user(5555)
    assert row["is_admin"] is True and row["auto_approve_groups"] is True
    assert row["admin_source"] == "gui" and row["status"] == "allowed"
    new = admins(page).filter(has_text="ID 5555")
    expect(new.locator(".smr-badge")).to_have_text("Console")
    expect(new.get_by_role("switch")).to_be_checked()


def test_the_pairing_code_is_shown_once(bot_access, console):
    page = console.page
    console.context.grant_permissions(["clipboard-read", "clipboard-write"])
    open_view(console)
    box = view(page).locator(".smr-authz-pairing")
    box.get_by_role("button", name="Genera codice di abbinamento").click()
    code_el = box.locator(".smr-authz-code")
    expect(code_el).to_have_text(CODE)
    expect(code_el).to_be_focused()
    code = code_el.inner_text()
    expect(box.locator(".smr-authz-instruction")).to_have_text(
        f"Invia /abbina {code} al bot in una chat privata entro 10 minuti:"
        " diventi amministratore del bot"
    )
    countdown = box.locator(".smr-authz-countdown")
    expect(countdown).to_have_text(
        re.compile(r"^Scade tra (10:00|9:\d\d) \(alle \d\d:\d\d\)$")
    )
    first = countdown.inner_text()
    expect(countdown).not_to_have_text(first, timeout=3000)
    assert access.pairing_status()["active"] is True
    box.get_by_role("button", name="Copia il comando /abbina").click()
    expect(toast(page, "Copiato")).to_be_visible()
    assert page.evaluate("() => navigator.clipboard.readText()") == f"/abbina {code}"
    # never stored nor in the URL
    stored = page.evaluate(
        "() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])"
    )
    assert code not in stored and code.replace("-", "") not in stored
    assert code not in page.url
    console.assert_contrast("#view-authorization .smr-authz-code")
    console.assert_contrast("#view-authorization .smr-authz-countdown")
    console.screenshot("authorization-pairing")
    # after a reload only its state is known
    page.reload()
    console.wait_view("authorization")
    box = view(page).locator(".smr-authz-pairing")
    expect(box.locator(".smr-authz-active")).to_have_text(
        re.compile(r"^Codice attivo fino alle \d\d:\d\d$")
    )
    expect(box.locator(".smr-authz-code")).to_have_count(0)
    assert code not in page.content()
    box.get_by_role("button", name="Annulla il codice").click()
    expect(toast(page, "Codice di abbinamento annullato")).to_be_visible()
    assert access.pairing_status()["active"] is False
    generate = box.get_by_role("button", name="Genera codice di abbinamento")
    expect(generate).to_be_focused()
    # used from the bot: the code goes away live, the new admin is listed
    generate.click()
    expect(box.locator(".smr-authz-code")).to_have_text(CODE)
    second = box.locator(".smr-authz-code").inner_text()
    assert access.claim_pairing(access.Person(6001, "nuovo", "Nuovo", "Admin"), second)
    expect(box.locator(".smr-authz-code")).to_have_count(0, timeout=10000)
    expect(toast(page, "non è più valido", tone="info")).to_be_visible()
    expect(
        box.get_by_role("button", name="Genera codice di abbinamento")
    ).to_be_visible()
    new = admins(page).filter(has_text="Nuovo Admin")
    expect(new.locator(".smr-badge")).to_have_text(
        "Codice di abbinamento", timeout=10000
    )


def test_the_countdown_ends_with_the_code(bot_access, console):
    page = console.page

    def short_code(route):
        """The code made by the server, expiring in 2 seconds (also in the database)."""
        response = route.fetch()
        data = response.json()
        data["expires_at"] = db.iso_from_ts(db.ts_from_iso(db.now_iso()) + 2)
        with db.write() as conn:
            (raw,) = conn.execute(
                "SELECT value FROM access_settings WHERE key = 'pairing'"
            ).fetchone()
            stored = json.loads(raw)
            stored["expires_at"] = data["expires_at"]
            conn.execute(
                "UPDATE access_settings SET value = ? WHERE key = 'pairing'",
                (json.dumps(stored),),
            )
        route.fulfill(response=response, json=data)

    page.route(re.compile(r".*/api/access/pairing$"), short_code)
    open_view(console)
    box = view(page).locator(".smr-authz-pairing")
    box.get_by_role("button", name="Genera codice di abbinamento").click()
    expect(box.locator(".smr-authz-code")).to_have_text(CODE)
    expect(box.locator(".smr-authz-code")).to_have_count(0, timeout=6000)
    expect(page.locator("#announcer")).to_have_text(
        "Il codice di abbinamento è scaduto"
    )


def test_a_longer_code_is_shown_as_returned(bot_access, mobile_console):
    console = mobile_console
    page = console.page
    longer = "ABCDE-FGHJK"

    def answer(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "code": longer})

    page.route(re.compile(r".*/api/access/pairing$"), answer)
    open_view(console)
    box = view(page).locator(".smr-authz-pairing")
    box.get_by_role("button", name="Genera codice di abbinamento").click()
    expect(box.locator(".smr-authz-code")).to_have_text(longer)
    expect(box.locator(".smr-authz-instruction")).to_contain_text(
        f"Invia /abbina {longer} al bot"
    )
    assert page.evaluate(NO_OVERFLOW)
    view(page).locator(".smr-authz-admins-card").screenshot(
        path=str(
            SCREENSHOT_DIR / f"authorization-pairing-long-{console.theme}-390.png"
        ),
        animations="disabled",
    )


def test_cancelled_links_are_counted_in_the_toast(bot_access, console):
    page = console.page

    def answer(route):
        response = route.fetch()
        route.fulfill(
            response=response, json={**response.json(), "cancelled": [41, 42]}
        )

    page.route(re.compile(r".*/api/access/(users|chats)/-?\d+/decision$"), answer)
    open_view(console)
    giulia = pending_users(page).filter(has_text="Giulia")
    giulia.get_by_role("button", name=re.compile("^Rifiuta")).click()
    expect(toast(page, "Rifiutato: Giulia · 2 link in coda annullati")).to_be_visible()


# ---------------------------------------------------------------------------
# Users and groups
# ---------------------------------------------------------------------------
def test_users_filters_and_actions(bot_access, console):
    page = console.page
    open_view(console)
    card = view(page).locator(".smr-authz-users-card")
    summary = card.locator(".smr-authz-users-summary")
    card.get_by_label("Stato").select_option("blocked")
    expect(users(page)).to_have_count(1)
    expect(users(page).first).to_contain_text("Troll")
    expect(summary).to_have_text("1 utente trovato")
    troll = users(page).first
    expect(troll.get_by_role("button")).to_have_text(
        [re.compile(r"^\s*Autorizza"), re.compile(r"^\s*Rifiuta")]
    )
    card.get_by_label("Stato").select_option("")
    expect(users(page)).to_have_count(8)
    search = card.get_by_label("Cerca un utente")
    search.fill("anna")
    search.press("Enter")
    expect(users(page)).to_have_count(1)
    expect(users(page).first).to_contain_text("Anna Bianchi")
    search.fill(str(GIULIA))  # the exact id
    search.press("Enter")
    expect(users(page)).to_have_count(1)
    expect(users(page).first).to_contain_text("Giulia")
    search.fill("nessuno-xyz")
    search.press("Enter")
    expect(card.locator(".smr-empty-title")).to_have_text(
        "Nessun utente corrisponde ai filtri"
    )
    search.fill("")
    search.press("Enter")
    expect(users(page)).to_have_count(8)
    # name an administrator from the list
    anna = users(page).filter(has_text="Anna Bianchi")
    anna.get_by_role("button", name=re.compile("^Nomina amministratore")).click()
    box = dialog(page)
    expect(box.locator(".smr-dialog-title")).to_have_text(
        "Nominare Anna Bianchi (@anna) amministratore del bot?"
    )
    box.get_by_role("switch").check()
    box.get_by_role("button", name="Nomina amministratore").click()
    expect(toast(page, "Amministratore del bot: Anna Bianchi (@anna)")).to_be_visible()
    row = access.get_user(ANNA)
    assert row["is_admin"] is True and row["auto_approve_groups"] is True
    expect(admins(page).filter(has_text="Anna Bianchi")).to_have_count(1)
    expect(anna).to_contain_text("Amministratore del bot")
    expect(anna.get_by_role("button")).to_have_count(0)
    # authorise someone who never wrote to the bot
    card.get_by_role("button", name="Autorizza un utente per ID…").click()
    box = dialog(page)
    field = box.get_by_label("ID Telegram")
    field.fill("abc")
    box.get_by_role("button", name="Autorizza").click()
    expect(field).to_have_attribute("aria-invalid", "true")
    field.fill("777")
    box.get_by_role("button", name="Autorizza").click()
    expect(box).to_have_count(0)
    expect(toast(page, "Autorizzato: ID 777")).to_be_visible()
    row = access.get_user(777)
    assert row["status"] == "allowed" and row["decided_by"] == "gui:token"
    new = users(page).filter(has_text="ID 777")
    expect(new.locator(".smr-badge[data-status=allowed]")).to_be_visible()


def test_users_pages(bot_access, console):
    for n in range(30):
        access.decide_user(90000 + n, "allow", actor="gui:token")
    page = console.page
    open_view(console)
    card = view(page).locator(".smr-authz-users-card")
    expect(users(page)).to_have_count(25)
    expect(card.locator(".smr-authz-users-summary")).to_have_text("38 utenti")
    pages = card.get_by_role("navigation", name="Pagine degli utenti")
    expect(pages.locator(".smr-pager-range")).to_have_text("1–25 di 38")
    pages.get_by_role("button", name="Pagina successiva").click()
    expect(users(page)).to_have_count(13)
    expect(pages.locator(".smr-pager-range")).to_have_text("26–38 di 38")
    # a filter starts again from the first page
    card.get_by_label("Stato").select_option("pending")
    expect(users(page)).to_have_count(3)
    expect(pages).to_be_hidden()


def test_chats_filters_and_approve_by_id(bot_access, console):
    page = console.page
    open_view(console)
    card = view(page).locator(".smr-authz-chats-card")
    card.get_by_label("Stato").select_option("allowed")
    expect(chats(page)).to_have_count(2)
    expect(card.locator(".smr-authz-chats-summary")).to_have_text("2 gruppi trovati")
    card.get_by_label("Stato").select_option("")
    search = card.get_by_label("Cerca un gruppo")
    search.fill("calcetto")
    search.press("Enter")
    expect(chats(page)).to_have_count(1)
    expect(chats(page).first).to_contain_text("Amici del calcetto")
    search.fill(str(FAMIGLIA))
    search.press("Enter")
    expect(chats(page)).to_have_count(1)
    famiglia = chats(page).first
    expect(famiglia).to_contain_text("Famiglia")
    # refusing a group the bot is in makes it leave
    famiglia.get_by_role("button", name=re.compile("^Rifiuta")).click()
    expect(
        toast(page, "Rifiutato: «Famiglia» (il bot esce dal gruppo)")
    ).to_be_visible()
    assert access.get_chat(FAMIGLIA)["status"] == "refused"
    expect(famiglia.locator(".smr-badge[data-status=refused]")).to_have_text(
        "Rifiutato"
    )
    search.fill("")
    search.press("Enter")
    expect(chats(page)).to_have_count(4)
    # approve a group in advance, by id
    card.get_by_role("button", name="Approva un gruppo per ID…").click()
    box = dialog(page)
    expect(box).to_contain_text("appena qualcuno aggiunge il bot")
    field = box.get_by_label("ID del gruppo o del canale")
    field.fill("12345")
    box.get_by_role("button", name="Approva").click()
    expect(box.locator(".invalid-feedback")).to_have_text(
        "ID non valido: è un numero negativo, es. -1001234567890"
    )
    field.fill("-100777")
    box.get_by_role("button", name="Approva").click()
    expect(box).to_have_count(0)
    expect(toast(page, "Approvato: Gruppo ID -100777")).to_be_visible()
    row = access.get_chat(-100777)
    assert row["status"] == "allowed" and row["is_member"] is False
    new = chats(page).filter(has_text="ID -100777")
    expect(new.locator(".smr-badge[data-status=allowed]")).to_have_text("Approvato")
    expect(new.locator("td[data-col=member]")).to_have_text("No")


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------
def test_policies_save_and_back_to_the_default(bot_access, console):
    page = console.page
    open_view(console)
    form = view(page).locator(".smr-authz-policies")
    private = form.get_by_label("Uso in privato")
    hint = form.locator("[data-policy=private] .smr-authz-policy-hint")
    source = form.locator("[data-policy=private] .smr-authz-policy-source")
    expect(hint).to_have_text(
        "Predefinito: Approvazione. Chi scrive al bot la prima volta chiede"
        " l'accesso agli amministratori."
    )
    expect(private).to_have_accessible_description(
        re.compile("^Predefinito: Approvazione")
    )
    private.select_option("closed")
    expect(hint).to_have_text(
        "Solo utenti autorizzati; gli altri ricevono il loro ID da comunicare a un"
        " amministratore."
    )
    form.get_by_label("Gruppi e canali").select_option("admins")
    form.get_by_role("button", name="Salva").click()
    expect(toast(page, "Criteri di accesso salvati")).to_be_visible()
    saved = access.policies()
    assert saved["private"] == "closed" and saved["groups"] == "admins"
    assert saved["sources"]["private"] == "database"
    assert saved["updated"]["private"]["by"] == "gui:token"
    assert saved["sources"]["pending_groups"] == "config"  # not sent
    expect(source).to_have_text(
        re.compile(r"^In uso: Chiuso · impostato da gui:token il ")
    )
    expect(private).to_have_value("closed")
    form.get_by_role("button", name="Salva").click()
    expect(toast(page, "Nessuna modifica da salvare", tone="info")).to_be_visible()
    # back to the configuration
    private.select_option("default")
    form.get_by_role("button", name="Salva").click()
    expect(source).to_have_text(
        "In uso: Approvazione · predefinito della configurazione (ACCESS_PRIVATE_POLICY)"
    )
    assert access.policies()["sources"]["private"] == "config"
    # changed from the bot: live
    access.set_policies(pending_groups="leave", actor=f"telegram:{CONFIG_ADMIN}")
    pending = form.get_by_label("Gruppi in attesa di approvazione")
    expect(pending).to_have_value("leave", timeout=10000)
    expect(
        form.locator("[data-policy=pending_groups] .smr-authz-policy-source")
    ).to_contain_text("impostato da Admin Telegram 1001")
    # every option with its meaning
    help_box = form.locator("details.smr-authz-policy-help")
    help_box.locator("summary").click()
    expect(help_box).to_contain_text("Solo amministratori")
    expect(help_box).to_contain_text("Se lo aggiunge qualcun altro il bot esce subito.")
    expect(help_box).to_contain_text("Resta in attesa")
    console.assert_contrast("#view-authorization .smr-authz-policy-help dd")


# ---------------------------------------------------------------------------
# Phone, CSP
# ---------------------------------------------------------------------------
def test_authorization_on_a_phone(bot_access, mobile_console):
    console = mobile_console
    page = console.page
    open_view(console)
    expect(pending_users(page).filter(has_text="Mario Rossi")).to_be_visible()
    assert page.evaluate(NO_OVERFLOW)
    console.screenshot("authorization-mobile")
    view(page).locator(".smr-authz-pairing").get_by_role(
        "button", name="Genera codice di abbinamento"
    ).click()
    expect(view(page).locator(".smr-authz-code")).to_have_text(CODE)
    assert page.evaluate(NO_OVERFLOW)
    console.screenshot("authorization-mobile-pairing")
    for card in ("requests", "admins-card", "users-card"):
        view(page).locator(f".smr-authz-{card}").screenshot(
            path=str(
                SCREENSHOT_DIR / f"authorization-mobile-{card}-{console.theme}.png"
            ),
            animations="disabled",
        )
    pending_users(page).filter(has_text="Mario Rossi").get_by_role(
        "button", name=re.compile("^Blocca")
    ).click()
    expect(dialog(page)).to_be_visible()
    assert page.evaluate(NO_OVERFLOW)
    page.keyboard.press("Escape")
    for selector in (
        "#view-authorization .smr-authz-pending-users td[data-col=user]",
        "#view-authorization .smr-badge.tone-warning",
        "#view-authorization .smr-authz-code",
    ):
        console.assert_contrast(selector)


def test_no_csp_or_trusted_types_violations(bot_access, themed_console):
    console = themed_console
    page = console.page
    messages: list[str] = []
    page.on("console", lambda message: messages.append(message.text))
    open_view(console)
    v = view(page)
    v.get_by_role("button", name="Aggiungi amministratore…").click()
    expect(dialog(page)).to_be_visible()
    page.keyboard.press("Escape")
    v.locator(".smr-authz-pairing").get_by_role(
        "button", name="Genera codice di abbinamento"
    ).click()
    expect(v.locator(".smr-authz-code")).to_have_text(CODE)
    v.locator(".smr-authz-policy-help summary").click()
    page.wait_for_timeout(300)
    bad = [
        text
        for text in messages
        if re.search(
            "Content Security Policy|TrustedHTML|TrustedScript|CSP violation", text
        )
    ]
    assert bad == []
    assert console.blocked == []
