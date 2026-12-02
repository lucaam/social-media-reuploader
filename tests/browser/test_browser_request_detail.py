"""The request detail drawer (?request=<id>) in a real browser: deep links,
the failure explanation, the timeline (live appends), related requests, the
footer actions, the unlimit dialog, 404, themes and phones."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from playwright.sync_api import expect

from src import db

DRAWER = "#overlay-request"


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


def drawer(page):
    return page.locator(DRAWER)


def open_request(console, request_id: int, route: str = "#/requests") -> None:
    sep = "&" if "?" in route else "?"
    console.goto(f"{route}{sep}request={request_id}")
    console.wait_overlay("request")
    expect(page_title(console.page)).to_contain_text(f"Richiesta #{request_id}")


def page_title(page):
    return page.locator("#overlay-request-title")


def status_of(api, request_id: int) -> str:
    return api.get(f"/api/requests/{request_id}").json()["status"]


def test_open_from_the_table_and_by_deep_link(themed_console, api):
    console = themed_console
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_too_large"]
    console.open("#/requests?status=failed", "requests")
    page.get_by_role(
        "link", name=f"Dettagli della richiesta {target}", exact=True
    ).click()
    expect(page).to_have_url(
        re.compile(rf"#/requests\?status=failed&request={target}$")
    )
    console.wait_overlay("request")
    expect(page_title(page)).to_contain_text(f"Richiesta #{target}")
    expect(page_title(page).locator("[data-status=failed]")).to_have_text("Fallita")
    box = drawer(page).bounding_box()
    assert 560 <= box["width"] <= 700  # a side drawer on desktop
    drawer_screenshot(console, "request-detail")
    console.assert_contrast(f"{DRAWER} .smr-rd-callout .smr-rd-hint")
    console.assert_contrast(f"{DRAWER} .smr-rd-row > dt")
    console.assert_contrast(f"{DRAWER} .smr-rd-meta")
    console.assert_contrast(f"{DRAWER} .smr-tl-head time")
    console.assert_contrast(f"{DRAWER} .smr-drawer-title [data-status] span")
    console.assert_contrast(f"{DRAWER} .smr-rd-details > summary")

    # deep link on another view
    xss = seed.requests["done_xss"]
    console.goto(f"#/chats?request={xss}")
    console.wait_overlay("request")
    expect(page_title(page)).to_contain_text(f"Richiesta #{xss}")
    expect(drawer(page).locator(".smr-rd-text")).to_have_text(
        "<img src=x onerror=alert(1)>"
    )
    expect(page.locator("img[src=x]")).to_have_count(0)
    drawer_screenshot(console, "request-detail-done")


def test_a_failed_request_explains_why(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_too_large"]
    detail = api.get(f"/api/requests/{target}").json()
    open_request(console, target)
    callout = drawer(page).locator(".smr-rd-callout")
    expect(callout.locator("h3")).to_have_text("Perché non è andata a buon fine")
    expect(callout.locator(".smr-rd-reason")).to_have_text("File troppo grande")
    expect(callout).to_contain_text(
        "Il file supera MAX_DOWNLOAD_BYTES o il limite di Telegram."
    )
    expect(callout.locator("pre.smr-pre")).to_have_text(detail["error_message"])
    expect(callout.locator("pre.smr-pre")).to_have_class(re.compile(r"\bsmr-pii\b"))
    expect(
        callout.get_by_role("button", name="Copia il messaggio di errore")
    ).to_be_visible()
    system = callout.get_by_role("link", name="Vedi Sistema")
    expect(system).to_have_attribute("href", "#/system")
    # the summary
    summary = drawer(page).locator(".smr-rd-summary")
    expect(summary).to_contain_text("example.net/f/too_large")
    expect(summary.locator(".smr-rd-row", has_text="Tentativi")).to_contain_text("1")
    expect(summary.locator(".smr-rd-row", has_text="Utente Telegram")).to_contain_text(
        str(detail["user_id"])
    )
    tech = drawer(page).locator("details.smr-rd-details")
    tech.locator("summary").click()
    expect(tech.locator("pre")).to_contain_text(f'"id": {target}')
    expect(tech.get_by_role("button", name="Copia JSON")).to_be_visible()
    # the javascript: link of another request is plain text
    open_request(console, seed.requests["failed_invalid_request"])
    expect(drawer(page).locator(".smr-rd-link")).to_contain_text("javascript:alert(1)")
    expect(drawer(page).locator("a[href^='javascript']")).to_have_count(0)
    summary = drawer(page).locator(".smr-rd-summary")
    expect(summary.locator(".smr-rd-row", has_text="Sito")).to_contain_text(
        "Sito non riconosciuto"
    )


def test_the_drawer_shows_the_site_and_the_extractor(console, api):
    page = console.page
    target = console.server.seed.requests["done_7"]  # a YoutubeClip row
    detail = api.get(f"/api/requests/{target}").json()
    assert (detail["provider"], detail["site"]) == ("YoutubeClip", "youtube")
    assert detail["site_name"] == "YouTube"
    open_request(console, target)
    summary = drawer(page).locator(".smr-rd-summary")
    expect(summary.locator(".smr-rd-row", has_text="Sito")).to_contain_text("YouTube")
    expect(summary.locator(".smr-rd-row", has_text="Estrattore")).to_contain_text(
        "YouTube (YoutubeClip)"
    )


def test_a_rate_limited_request_offers_to_unblock_the_chat(console, api):
    page = console.page
    seed = console.server.seed
    group = seed.chats["group"]
    open_request(console, seed.requests["rate_limited_0"])
    callout = drawer(page).locator(".smr-rd-callout")
    expect(callout).to_contain_text("Troppi link in poco tempo")
    expect(callout).to_contain_text("Bloccata fino a")
    unlimit = callout.get_by_role("button", name="Sblocca la chat…")

    unlimit.click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog.locator("h2")).to_have_text("Sbloccare la chat?")
    expect(dialog).to_contain_text(f"La chat {group} riparte da zero")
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
    assert api.get(f"/api/chats/{group}").json()["chat"]["blocked"] is True

    unlimit.click()
    dialog.get_by_role("button", name="Solo sblocca").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text("Chat sbloccata")
    assert api.get(f"/api/chats/{group}").json()["chat"]["blocked"] is False
    expect(callout).not_to_contain_text("Bloccata fino a")
    assert status_of(api, seed.requests["rate_limited_0"]) == "rate_limited"


def test_a_long_message_text_is_collapsed(console):
    page = console.page
    seed = console.server.seed
    text = "\n".join(f"riga {n}" for n in range(1, 11))
    target = db.create_request(
        seed.chats["private"], "https://example.com/long-text", description=text
    )
    open_request(console, target)
    body = drawer(page).locator(".smr-rd-text")
    expect(body).to_have_class(re.compile(r"\bsmr-collapsed-text\b"))
    expect(body).to_have_class(re.compile(r"\bsmr-pii\b"))
    more = drawer(page).get_by_role("button", name="Mostra tutto")
    expect(more).to_have_attribute("aria-expanded", "false")
    collapsed = body.evaluate("(el) => el.clientHeight")
    more.click()
    expect(drawer(page).get_by_role("button", name="Mostra meno")).to_have_attribute(
        "aria-expanded", "true"
    )
    expect(body).not_to_have_class(re.compile(r"\bsmr-collapsed-text\b"))
    assert body.evaluate("(el) => el.clientHeight") > collapsed
    expect(body).to_have_text(text)


def test_the_timeline_is_oldest_first_with_the_actor(console):
    page = console.page
    seed = console.server.seed
    open_request(console, seed.requests["requeued_then_failed"])
    items = drawer(page).locator(".smr-rd-timeline > li")
    expect(items.first.locator(".smr-tl-label")).to_have_text("Richiesta creata")
    expect(items.last.locator(".smr-tl-label")).to_have_text(
        "In elaborazione → Fallita"
    )
    times = items.locator("time").evaluate_all(
        "nodes => nodes.map((n) => n.getAttribute('datetime'))"
    )
    assert times == sorted(times) and len(times) >= 5
    requeued = items.filter(has_text="Rimessa in coda")
    expect(requeued).to_have_count(1)
    expect(requeued.locator(".smr-tl-actor")).to_have_text("da gui:token")
    expect(requeued).to_contain_text("Fallita → In coda")
    expect(items.filter(has_text="tentativo 1")).to_have_count(2)


def test_related_requests_link_to_each_other(console):
    page = console.page
    seed = console.server.seed
    first, second = seed.requests["related_a"], seed.requests["related_b"]
    open_request(console, first)
    related = drawer(page).locator(".smr-rd-related")
    expect(related.locator("li")).to_have_count(1)
    expect(related.locator("[data-status]")).to_have_text("Duplicato")
    related.get_by_role("link", name=f"#{second}", exact=True).click()
    expect(page).to_have_url(re.compile(rf"request={second}$"))
    console.wait_overlay("request")
    expect(page_title(page)).to_contain_text(f"Richiesta #{second}")
    expect(related.get_by_role("link", name=f"#{first}", exact=True)).to_be_visible()


def test_the_focus_stays_in_the_drawer_after_a_requeue(console):
    # "Rimetti in coda" disappears with the new status: the focus goes to the
    # new primary action of the footer, not to <body>
    page = console.page
    target = console.server.seed.requests["failed_live"]
    open_request(console, target)
    footer = drawer(page).locator(".smr-drawer-footer")
    footer.get_by_role("button", name="Rimetti in coda").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        "1 richiesta rimessa in coda"
    )
    expect(footer.get_by_role("button", name="Rimetti in coda")).to_have_count(0)
    # the drawer keeps it (its title, or the new primary action)
    expect(drawer(page).locator(":focus")).to_have_count(1)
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


def test_requeue_from_the_footer(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["failed_live"]
    open_request(console, target)
    footer = drawer(page).locator(".smr-drawer-footer")
    expect(footer.get_by_role("button", name="Annulla richiesta")).to_have_count(0)
    footer.get_by_role("button", name="Rimetti in coda").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text(
        "1 richiesta rimessa in coda"
    )
    assert status_of(api, target) == "queued"
    expect(page_title(page).locator("[data-status]")).to_have_text("In coda")
    expect(footer.get_by_role("button", name="Annulla richiesta")).to_be_visible()
    expect(drawer(page).locator(".smr-rd-callout")).to_have_count(0)
    expect(drawer(page).locator(".smr-rd-timeline > li").last).to_contain_text(
        "Rimessa in coda"
    )


def test_cancelling_a_queued_request_asks_first(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["queued_private"]
    open_request(console, target)
    cancel = (
        drawer(page)
        .locator(".smr-drawer-footer")
        .get_by_role("button", name="Annulla richiesta")
    )
    cancel.click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog.locator("h2")).to_have_text(f"Annullare la richiesta #{target}?")
    buttons = dialog.locator(".smr-dialog-footer > button")
    expect(buttons).to_have_text(["Indietro", "Annulla la richiesta"])
    expect(buttons.first).to_be_focused()
    page.keyboard.press("Enter")  # Enter on the focused cancel button: nothing happens
    expect(dialog).to_have_count(0)
    assert status_of(api, target) == "queued"
    expect(drawer(page)).to_be_visible()

    cancel.click()
    dialog.get_by_role("button", name="Annulla la richiesta").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text("Annullata 1 richiesta")
    assert status_of(api, target) == "cancelled"
    expect(drawer(page).locator(".smr-rd-callout")).to_contain_text("Annullata")


def test_cancel_the_queue_of_the_chat(console, api):
    page = console.page
    seed = console.server.seed
    target = seed.requests["queued_channel"]
    open_request(console, target)
    drawer(page).get_by_role("button", name="Annulla la coda della chat…").click()
    dialog = page.locator("dialog.smr-dialog")
    expect(dialog.locator("h2")).to_have_text(
        f"Annullare la coda della chat {seed.chats['channel']}?"
    )
    expect(dialog.locator(".smr-dialog-footer > button").first).to_be_focused()
    page.keyboard.press("Escape")
    assert status_of(api, target) == "queued"
    drawer(page).get_by_role("button", name="Annulla la coda della chat…").click()
    dialog.get_by_role("button", name="Annulla la coda della chat").click()
    expect(page.locator("#toasts .smr-toast")).to_have_text("Annullata 1 richiesta")
    assert status_of(api, target) == "cancelled"
    # and the link to the chat's requests
    drawer(page).get_by_role("link", name="Apri richieste della chat").click()
    expect(page).to_have_url(
        re.compile(rf"#/requests\?chat_id={seed.chats['channel']}$")
    )
    expect(drawer(page)).to_be_hidden()


def test_escape_and_chiudi_close_the_drawer(console):
    page = console.page
    seed = console.server.seed
    target = max(seed.by_status["done"])  # on the first page
    console.open("#/requests?status=done", "requests")
    link = page.get_by_role(
        "link", name=f"Dettagli della richiesta {target}", exact=True
    )
    link.click()
    console.wait_overlay("request")
    page.keyboard.press("Escape")
    expect(drawer(page)).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/requests\?status=done$"))
    expect(link).to_be_focused()
    link.click()
    console.wait_overlay("request")
    drawer(page).get_by_role("button", name="Chiudi").click()
    expect(drawer(page)).to_be_hidden()
    expect(page).to_have_url(re.compile(r"#/requests\?status=done$"))


def test_a_live_status_change_is_appended_without_losing_the_scroll(console):
    page = console.page
    seed = console.server.seed
    target = seed.requests["queued_private"]
    expect(page.locator("#livePill")).to_contain_text("In tempo reale", timeout=10000)
    open_request(console, target)
    items = drawer(page).locator(".smr-rd-timeline > li")
    count = items.count()
    assert count >= 1
    body = drawer(page).locator(".smr-drawer-body")
    top = body.evaluate(
        "(el) => { el.scrollTop = el.scrollHeight; return el.scrollTop }"
    )
    assert top > 0
    items.first.evaluate("(li) => { li.dataset.marker = 'kept' }")

    assert db.claim_request(target)
    expect(items).to_have_count(count + 1, timeout=10000)
    expect(items.last.locator(".smr-tl-label")).to_have_text(
        "In coda → In elaborazione"
    )
    expect(items.first).to_have_attribute("data-marker", "kept")  # not rebuilt
    after = body.evaluate("(el) => el.scrollTop")
    assert abs(after - top) <= 2
    expect(page_title(page).locator("[data-status]")).to_have_text("In elaborazione")


def test_a_missing_request(console):
    page = console.page
    with console.allow_console("status of 404"):
        console.goto("#/requests?request=999999")
        console.wait_overlay("request")
        expect(drawer(page)).to_contain_text(
            "Richiesta non trovata: potrebbe essere stata eliminata dallo storico."
        )
    expect(page_title(page)).to_have_text("Richiesta #999999")
    expect(drawer(page).locator(".smr-drawer-footer")).to_be_hidden()


def test_error_state_and_retry(console):
    page = console.page
    seed = console.server.seed
    target = seed.requests["done_1"]
    pattern = re.compile(rf".*/api/requests/{target}$")
    with console.allow_console("status of 500"):
        page.route(
            pattern,
            lambda route: route.fulfill(
                status=500, content_type="application/json", body='{"detail":"guasto"}'
            ),
        )
        console.goto(f"#/requests?request={target}")
        expect(drawer(page)).to_have_attribute("data-state", "error", timeout=10000)
        expect(drawer(page).locator(".smr-error-state")).to_contain_text("guasto")
        page.unroute(pattern)
    drawer(page).get_by_role("button", name="Riprova").click()
    console.wait_overlay("request")
    expect(page_title(page)).to_contain_text(f"Richiesta #{target}")


def test_the_drawer_is_full_screen_on_phones(mobile_console):
    console = mobile_console
    page = console.page
    seed = console.server.seed
    open_request(console, seed.requests["failed_too_large"])
    box = drawer(page).bounding_box()
    assert abs(box["width"] - 390) <= 1 and box["x"] <= 1
    assert drawer(page).evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
    body = drawer(page).locator(".smr-drawer-body")
    assert body.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
    drawer_screenshot(console, "request-detail-mobile")
    console.assert_contrast(f"{DRAWER} .smr-rd-row > dt")
