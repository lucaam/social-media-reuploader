"""Admin GUI: security headers, static files, asset versioning and the
frontend rules that can be checked without a browser (spec §5.1, §7)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import db, gui
from src.gui_auth import AuthSettings

TOKEN = "admin-token-0123456789abcdef"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
STATIC = Path(gui.STATIC_DIR)
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:;"
    " font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self';"
    " frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types 'none'"
)
HARDENING = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "same-origin",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "cross-origin-embedder-policy": "require-corp",
    "origin-agent-cluster": "?1",
    "permissions-policy": (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=(), serial=(),"
        " hid=(), midi=(), display-capture=(), sync-xhr=()"
    ),
}
BODY_IDS = [
    "boot",
    "loginScreen",
    "tokenForm",
    "tokenInput",
    "tokenToggle",
    "tokenSubmit",
    "tokenError",
    "oauthLoginBtn",
    "noLoginMethod",
    "notAdminScreen",
    "recheckBtn",
    "notAdminLogoutBtn",
    "app",
    "navToggle",
    "globalSearch",
    "globalSearchInput",
    "workerPill",
    "livePill",
    "refreshBtn",
    "themeMenuBtn",
    "themeMenu",
    "privacyToggle",
    "userMenuBtn",
    "userMenu",
    "userName",
    "userAuth",
    "sessionInfo",
    "logoutBtn",
    "sidebar",
    "navList",
    "navDrawer",
    "main",
    "banners",
    "views",
    "overlays",
    "toasts",
    "announcer",
]
HIDDEN_AT_START = [
    "app",
    "loginScreen",
    "notAdminScreen",
    "tokenForm",
    "tokenError",
    "oauthLoginBtn",
    "noLoginMethod",
]
FORBIDDEN_JS = {
    "innerHTML": r"\.innerHTML\b",
    "outerHTML": r"\.outerHTML\b",
    "insertAdjacentHTML": r"insertAdjacentHTML",
    "document.write": r"document\.write",
    "eval": r"\beval\s*\(",
    "new Function": r"new\s+Function\b",
    "string timers": r"set(Timeout|Interval)\s*\(\s*['\"`]",
    "javascript: URLs": r"javascript:",
    "srcdoc": r"\.srcdoc\b",
    "createContextualFragment": r"createContextualFragment",
    "DOMParser": r"DOMParser",
    "on* attributes": r"\.setAttribute\(\s*['\"]on",
    "style.cssText": r"style\.cssText",
}


@pytest.fixture(autouse=True)
def db_file(tmp_path, monkeypatch):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    db.init_db()


def make_app(**overrides):
    values = {"secret_key": "k" * 40, "admin_token": TOKEN}
    values.update(overrides)
    return gui.create_app(AuthSettings(**values))


@pytest.fixture
def client():
    return TestClient(make_app(), headers=BEARER)


def strip_js_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"(?m)^\s*//.*$", "", text)


def own_js_files() -> list[Path]:
    return sorted(
        path
        for path in STATIC.rglob("*.js")
        if "vendor" not in path.relative_to(STATIC).parts
    )


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------
def assert_hardened(response, *, cache: str | None = "no-store"):
    headers = response.headers
    assert headers["content-security-policy"] == CSP
    for name, value in HARDENING.items():
        assert headers[name] == value, name
    assert "strict-transport-security" not in headers
    if cache is not None:
        assert headers["cache-control"] == cache


def test_the_csp_is_self_only_with_trusted_types():
    assert gui.CONTENT_SECURITY_POLICY == CSP
    for name in (
        "BOOTSTRAP_CSS_URL",
        "BOOTSTRAP_CSS_SRI",
        "CHART_JS_URL",
        "CHART_JS_SRI",
    ):
        assert not hasattr(gui, name)
    assert "unsafe" not in CSP and "https:" not in CSP and "http:" not in CSP


@pytest.mark.parametrize("path", ["/", "/api/me", "/login", "/health", "/no-such-page"])
def test_every_response_has_the_security_headers(client, path):
    response = client.get(path)
    assert_hardened(response)


def test_unhandled_errors_have_the_security_headers_too():
    app = make_app()

    def boom():
        raise RuntimeError("boom")

    app.add_api_route("/boom", boom)
    response = TestClient(app, raise_server_exceptions=False).get("/boom")
    assert response.status_code == 500
    assert_hardened(response)


def test_hsts_only_on_https(client):
    assert "strict-transport-security" not in client.get("/health").headers
    secure = TestClient(make_app(), base_url="https://testserver")
    for path in ("/health", "/", "/static/app.css"):
        assert secure.get(path).headers["strict-transport-security"] == (
            "max-age=31536000"
        )


def test_static_cache_rules(client):
    version = client.app.state.gui.asset_version
    versioned = client.get(f"/static/app.js?v={version}")
    assert versioned.status_code == 200
    assert versioned.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert versioned.headers["etag"]
    assert versioned.headers["last-modified"]
    assert_hardened(versioned, cache=None)
    for path in ("/static/app.js", "/static/core/dom.js", "/static/app.css?v=old"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path
    assert client.get("/static/missing.js").headers["cache-control"] == "no-cache"
    etag = client.get("/static/app.css").headers["etag"]
    assert (
        client.get("/static/app.css", headers={"If-None-Match": etag}).status_code
        == 304
    )


@pytest.mark.parametrize(
    "path",
    [
        "/static/index.html",
        "/static/x.map",
        "/static/vendor/bootstrap/bootstrap.min.css.map",
        "/static/.hidden",
        "/static/core/.secret.js",
        "/static/../gui.py",
    ],
)
def test_static_files_that_are_never_served(client, path):
    assert client.get(path).status_code == 404


def test_vendored_assets_are_served(client):
    for path, kind in (
        ("/static/vendor/bootstrap/bootstrap.min.css", "text/css"),
        ("/static/vendor/bootstrap-icons/bootstrap-icons.min.css", "text/css"),
        ("/static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff2", "font/woff2"),
        ("/static/vendor/chart.js/chart.umd.min.js", "javascript"),
        ("/static/favicon.svg", "image/svg+xml"),
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert kind in response.headers["content-type"], path


# ---------------------------------------------------------------------------
# index.html and the templates
# ---------------------------------------------------------------------------
def page_rules(page: str, name: str) -> None:
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page) is None, name
    assert re.search(r"\sstyle\s*=", page) is None, name
    assert re.search(r"<style", page, re.IGNORECASE) is None, name
    assert re.search(r"\son[a-z]+\s*=", page) is None, name
    assert "integrity=" not in page, name
    assert "crossorigin" not in page, name
    assert "https://" not in page and "http://" not in page, name
    assert re.search(r"""(?:href|src)=["']/""", page) is None, name


def test_markup_rules(client):
    pages = {
        "index.html (raw)": (STATIC / "index.html").read_text(encoding="utf-8"),
        "/": client.get("/").text,
        "/login": client.get("/login").text,
        "/auth (error page)": client.get("/auth").text,
    }
    for path in sorted(Path(gui.TEMPLATES_DIR).glob("*.html")):
        pages[path.name] = path.read_text(encoding="utf-8")
    for name, page in pages.items():
        page_rules(page, name)


def test_placeholders_are_replaced(client):
    index = client.get("/").text
    version = client.app.state.gui.asset_version
    assert re.fullmatch(r"[0-9a-f]{12}", version)
    assert gui.ASSET_VERSION_PLACEHOLDER not in index
    assert gui.VIEW_MODULES_PLACEHOLDER not in index
    assert f'data-asset-version="{version}"' in index
    for asset in (
        "static/theme.js",
        "static/app.js",
        "static/app.css",
        "static/favicon.svg",
        "static/vendor/bootstrap/bootstrap.min.css",
        "static/vendor/bootstrap-icons/bootstrap-icons.min.css",
        "static/vendor/chart.js/chart.umd.min.js",
    ):
        assert f"{asset}?v={version}" in index, asset
    for page in (client.get("/login").text, client.get("/auth").text):
        assert f"static/theme.js?v={version}" in page
        assert f"static/app.css?v={version}" in page
        assert f"static/vendor/bootstrap/bootstrap.min.css?v={version}" in page


def test_index_head_order_and_attributes():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    root = re.search(r"<html[^>]*>", index).group(0)
    assert 'lang="it"' in root
    assert 'data-bs-theme="light"' in root
    assert 'data-asset-version="__ASSET_VERSION__"' in root
    assert 'data-views="__VIEW_MODULES__"' in root
    head = index.split("</head>", 1)[0]
    order = [
        '<meta charset="utf-8">',
        'name="viewport"',
        '<meta name="color-scheme" content="light dark">',
        "<title>Console · Social media reuploader</title>",
        'href="static/favicon.svg?v=__ASSET_VERSION__"',
        '<script src="static/theme.js?v=__ASSET_VERSION__"></script>',
        'href="static/vendor/bootstrap/bootstrap.min.css?v=__ASSET_VERSION__"',
        'href="static/vendor/bootstrap-icons/bootstrap-icons.min.css?v=__ASSET_VERSION__"',
        'href="static/app.css?v=__ASSET_VERSION__"',
        '<script src="static/vendor/chart.js/chart.umd.min.js?v=__ASSET_VERSION__" defer></script>',
        '<script type="module" src="static/app.js?v=__ASSET_VERSION__"></script>',
    ]
    positions = [head.index(item) for item in order]
    assert positions == sorted(positions)
    noscript = index.split("<noscript>", 1)[1].split("</noscript>", 1)[0]
    assert 'href="login"' in noscript and 'href="login?method=token"' in noscript
    assert (
        '<a class="smr-skip visually-hidden-focusable" href="#main">Vai al contenuto</a>'
        in index
    )


def test_every_shell_id_exists_and_the_right_ones_start_hidden():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    tags = {
        match.group(1): match.group(0)
        for match in re.finditer(r'<[a-z]+[^>]*\sid="([A-Za-z]+)"[^>]*>', index)
    }
    for element_id in BODY_IDS:
        assert element_id in tags, element_id
    for element_id in HIDDEN_AT_START:
        assert re.search(r"\shidden(\s|>|$)", tags[element_id]), element_id
    assert 'tabindex="-1"' in tags["main"]
    assert 'aria-live="polite"' in tags["toasts"]
    assert 'aria-live="polite"' in tags["announcer"]
    assert "visually-hidden" in tags["announcer"]
    for item in ("light", "dark", "auto"):
        assert (
            f'role="menuitemradio" aria-checked="false" data-theme-value="{item}"'
            in index
        )
    assert 'name="username"' in index  # password managers keep working


def test_the_oauth_only_error_page_never_says_token():
    """tests/test_gui_auth.py checks the rendered page; keep the template safe."""
    for name in ("error.html",):
        template = (Path(gui.TEMPLATES_DIR) / name).read_text(encoding="utf-8")
        rendered = template.replace("$token_login", "")
        assert "token" not in rendered.lower()


# ---------------------------------------------------------------------------
# JavaScript and CSS rules
# ---------------------------------------------------------------------------
def test_no_forbidden_dom_sinks_in_the_console_scripts():
    files = own_js_files()
    assert {path.relative_to(STATIC).as_posix() for path in files} >= {
        "app.js",
        "theme.js",
        "core/views.js",
        "core/dom.js",
    }
    for path in files:
        text = strip_js_comments(path.read_text(encoding="utf-8"))
        for what, pattern in FORBIDDEN_JS.items():
            assert re.search(pattern, text) is None, f"{what} in {path}"
        relative = path.relative_to(STATIC).as_posix()
        for match in re.finditer(r"\bimport\s*\(", text):
            following = text[match.end() : match.end() + 12]
            assert relative == "core/views.js", f"dynamic import in {relative}"
            assert following.startswith("`../views/"), f"import( in {relative}"


def test_inner_modules_are_imported_without_a_version():
    for path in own_js_files():
        text = path.read_text(encoding="utf-8")
        for spec in re.findall(r"""from\s+['"]([^'"]+)['"]""", text):
            assert spec.startswith(("./", "../")), (path, spec)
            assert "?" not in spec, (path, spec)


def test_theme_js_is_tiny_and_classic():
    text = (STATIC / "theme.js").read_text(encoding="utf-8")
    assert len(text.strip().splitlines()) <= 30
    assert "import" not in text and "export" not in text
    for needle in ("smr-theme", "data-bs-theme", "data-theme-pref", "smr-privacy"):
        assert needle in text


def test_hidden_elements_stay_hidden_without_bootstrap():
    # author rules such as .smr-boot { display: flex } beat the browser's own
    # [hidden] rule: app.css must keep its !important rule
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    hidden = [
        body
        for selectors, body in re.findall(r"([^{}]+)\{([^}]*)\}", css)
        if "[hidden]" in {selector.strip() for selector in selectors.split(",")}
    ]
    assert any(re.search(r"display:\s*none\s*!important", body) for body in hidden)


def test_colour_literals_only_in_the_token_blocks():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    blocks = list(re.finditer(r"([^{}]+)\{([^}]*)\}", css))
    tokens = [
        m
        for m in blocks
        if m.group(1).strip()
        in (":root,\n[data-bs-theme=light]", "[data-bs-theme=dark]")
        and "--smr-page-bg" in m.group(2)
    ]
    assert len(tokens) == 2
    rest = css
    for match in tokens:
        rest = rest.replace(match.group(0), "")
    literal = re.compile(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgb|rgba|hsl|hsla|hwb|lab|lch)\(")
    assert literal.findall(rest) == []
    assert re.search(r"(?<![-\w])(white|black)(?![-\w])", rest) is None
    light, dark = (m.group(2) for m in tokens)
    for token, light_value, dark_value in (
        ("--smr-page-bg", "#f4f5f7", "#0f1216"),
        ("--smr-surface", "#ffffff", "#171b21"),
        ("--smr-text", "#1f2328", "#e6e8eb"),
        ("--smr-text-muted", "#59636e", "#9aa4af"),
        ("--smr-accent", "#0b5ed7", "#6ea8fe"),
    ):
        assert f"{token}: {light_value};" in light
        assert f"{token}: {dark_value};" in dark


def test_the_css_has_the_spec_components():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    for name in (
        "smr-shell",
        "smr-topbar",
        "smr-sidebar",
        "smr-nav-link",
        "smr-nav-badge",
        "smr-page-header",
        "smr-card",
        "smr-card-title",
        "smr-kpi",
        "smr-delta",
        "smr-pill",
        "smr-badge",
        "smr-table",
        "smr-bulkbar",
        "smr-chip",
        "smr-drawer",
        "smr-dialog",
        "smr-stepper",
        "smr-timeline",
        "smr-empty",
        "smr-skeleton",
        "smr-pre",
        "smr-pii",
        "smr-toasts",
        "smr-auth-card",
    ):
        assert f".{name}" in css, name
    assert "prefers-reduced-motion: reduce" in css
    assert "content: attr(data-label)" in css
    assert "[data-privacy=on] .smr-pii" in css


# ---------------------------------------------------------------------------
# Asset version and view modules
# ---------------------------------------------------------------------------
@pytest.fixture
def static_copy(tmp_path, monkeypatch):
    target = tmp_path / "static"
    shutil.copytree(STATIC, target)
    monkeypatch.setattr(gui, "STATIC_DIR", target)
    return target


def test_the_asset_version_hashes_every_static_file(static_copy):
    first = gui._asset_version()
    assert first == gui._asset_version()
    (static_copy / "vendor" / "chart.js" / "LICENSE.md").write_text("changed")
    second = gui._asset_version()
    assert second != first
    (static_copy / "core" / "new.js").write_text("export const x = 1\n")
    third = gui._asset_version()
    assert third != second
    (static_copy / "core" / "new.js").rename(static_copy / "core" / "renamed.js")
    assert gui._asset_version() != third  # paths count, not only the bytes


def test_view_modules_come_from_the_views_directory(static_copy):
    shutil.rmtree(static_copy / "views", ignore_errors=True)
    index = TestClient(make_app()).get("/").text
    assert 'data-views=""' in index
    views = static_copy / "views"
    views.mkdir()
    for name in ("queue.js", "overview.js", "request-detail.js", "overview.css"):
        (views / name).write_text(
            "export default function createView () { return { show () {} } }\n"
        )
    client = TestClient(make_app())
    index = client.get("/").text
    assert 'data-views="overview,queue,request-detail"' in index
    assert client.get("/static/views/queue.js").status_code == 200
    (views / "Bad_Name.js").write_text("")
    with pytest.raises(AssertionError):
        make_app()
