"""The server-rendered pages (login.html, error.html) in both themes (scenario 12)."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

SURFACE = {"light": "rgb(255, 255, 255)", "dark": "rgb(23, 27, 33)"}
THEMES = ["light", "dark"]


def card_background(page) -> str:
    return page.evaluate(
        "() => getComputedStyle(document.querySelector('.smr-auth-card')).backgroundColor"
    )


@pytest.mark.parametrize("theme", THEMES)
def test_login_page_follows_the_theme(console_factory, theme):
    console = console_factory(theme, login=False)
    page = console.page
    console.goto("login?method=token")
    expect(page.locator("html")).to_have_attribute("data-bs-theme", theme)
    expect(page.locator("input[name=token]")).to_be_visible()
    assert card_background(page) == SURFACE[theme]
    console.assert_contrast("label[for=token]")
    console.assert_contrast(".smr-auth-subtitle")
    console.assert_contrast("main p.text-body-secondary")
    console.screenshot("login-page")
    with console.allow_console("status of 401"):
        page.fill("input[name=token]", "wrong")
        page.click("button[type=submit]")
        expect(page.locator(".alert-danger")).to_have_text("Token non valido")
    console.assert_contrast(".alert-danger")


@pytest.mark.parametrize("theme", THEMES)
def test_error_page_follows_the_theme(console_factory, theme):
    console = console_factory(theme, login=False)
    page = console.page
    with console.allow_console("status of 400"):
        console.goto("auth")  # OAuth is not configured: an error page
    expect(page.locator("html")).to_have_attribute("data-bs-theme", theme)
    expect(page.locator("h1")).to_have_text("Accesso non disponibile")
    expect(page.locator("main")).to_contain_text("OAuth non è configurato.")
    expect(page.locator("a[href='login?method=token']")).to_be_visible()
    assert card_background(page) == SURFACE[theme]
    console.assert_contrast("h1")
    console.assert_contrast(".smr-auth-error p")
    console.assert_contrast("a.btn-outline-secondary")
    console.screenshot("error-page")


def test_server_pages_follow_the_saved_preference(console_factory):
    console = console_factory("light", login=False)
    page = console.page
    console.goto("login?method=token")
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "light")
    page.evaluate("() => localStorage.setItem('smr-theme', 'dark')")
    page.reload()
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "dark")
    expect(page.locator("html")).to_have_attribute("data-theme-pref", "dark")
    assert card_background(page) == SURFACE["dark"]
    with console.allow_console("status of 400"):
        console.goto("auth")
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "dark")
