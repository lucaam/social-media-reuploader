"""Admin GUI of social-media-reuploader (``uvicorn src.gui:app``).

The GUI runs as a separate process (its own pod) and shares state with the
bot ONLY through the SQLite database:

* everything shown is read from the DB (:mod:`src.gui_queries`), including the
  worker's liveness, running jobs and effective limits, which the worker
  publishes as a heartbeat row (``db.get_worker_status()``);
* every admin action is a DB write (``db.cancel_queued``,
  ``db.requeue_requests``, ``db.reset_chat_limit``, ``db.prune``, ...);
* live updates come from one background task that tails the DB event log and
  broadcasts each event once to the WebSocket clients (:mod:`src.ws_broadcast`).

Authentication (:mod:`src.gui_auth`): ``ADMIN_TOKEN`` (bearer header or
``POST /login``) and/or OAuth/OIDC. Admin rights are re-derived on every
request. Unsafe cookie-authenticated requests must be same-origin (CSRF).

DB-bound handlers are plain ``def`` (FastAPI runs them in its threadpool), so
the event loop serving WebSockets and ``/health`` is never blocked.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import hashlib
import html
import io
import json
import logging
import re
import sqlite3
import string
import threading
import time
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Annotated, Any
from urllib.parse import parse_qs

import anyio
import fastapi
import httpx
from authlib.common.errors import AuthlibBaseError
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from joserfc.errors import JoseError
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from . import __version__, access, config, db, gui_auth, gui_queries, ws_broadcast
from .gui_auth import AuthError, AuthMethod, AuthSettings, Principal

logger = logging.getLogger(__name__)

# authlib warns at every start that its httpx integration is deprecated (a
# notice for authlib's own maintainers: the console only uses its Starlette
# client). authlib.deprecate turns its warnings "always" on when imported, so
# this filter is added after it, in front of that one.
with contextlib.suppress(ImportError):
    import authlib.deprecate  # noqa: F401
warnings.filterwarnings(
    "ignore", message=r"The httpx module is deprecated", category=DeprecationWarning
)

SRC_DIR = Path(__file__).resolve().parent
STATIC_DIR = SRC_DIR / "static"
TEMPLATES_DIR = SRC_DIR / "templates"


# Every asset is self-hosted (src/static/vendor/): the policy allows only the
# console's own origin, and Trusted Types block string-to-DOM sinks.
_CSP_DIRECTIVES = (
    "default-src 'none'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "require-trusted-types-for 'script'",
    "trusted-types 'none'",
)
CONTENT_SECURITY_POLICY = "; ".join(_CSP_DIRECTIVES)
PERMISSIONS_POLICY = ", ".join(
    f"{feature}=()"
    for feature in (
        "camera",
        "microphone",
        "geolocation",
        "payment",
        "usb",
        "serial",
        "hid",
        "midi",
        "display-capture",
        "sync-xhr",
    )
)
SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Embedder-Policy": "require-corp",
    "Origin-Agent-Cluster": "?1",
    "Permissions-Policy": PERMISSIONS_POLICY,
}
HSTS = "max-age=31536000"
CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
ASSET_VERSION_PLACEHOLDER = "__ASSET_VERSION__"
VIEW_MODULES_PLACEHOLDER = "__VIEW_MODULES__"
_VIEW_STEM_RE = re.compile(r"^[a-z0-9-]+$")

MAX_PAGE_SIZE = 200
MAX_LOGIN_BODY = 4096
MAX_REQUEUE_IDS = 1000
FILTER_REQUEUE_LIMIT = 500
DEFAULT_REQUEUE_MAX_AGE = 86400.0
WS_RECHECK_SECONDS = 30.0
WS_CLOSE_GOING_AWAY = 1001
WS_CLOSE_POLICY = 1008
WS_CLOSE_INTERNAL = 1011
WS_CLOSE_TRY_AGAIN = 1013
EXPORT_MAX_ROWS = 10000
EXPORT_CHUNK_ROWS = 100  # rows per streamed chunk of an export
MAX_LIST_ITEMS = 12
MAX_EVENT_TYPES = 16
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
_STATUS_RE = re.compile(r"^[a-z_]{1,32}$")
_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_EVENT_TYPE_RE = re.compile(r"^[a-z_]{1,64}$")
_CHAT_QUERY_RE = re.compile(r"^-?\d{1,19}$")
# a version as stored ("0.13.0", "0.0.0-dev", "1.2.0rc1+abc"); "none" = NULL
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")
_TIME_ZONE_PARAM_MAX = 64
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MEDIA_TYPES = frozenset({"video", "audio", "photo", "album", "image", "none"})
CHAT_TYPES = frozenset({"private", "group", "supergroup", "channel"})
_CSV_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


# ---------------------------------------------------------------------------
# Application state
# ---------------------------------------------------------------------------
@dataclass
class GuiState:
    settings: AuthSettings
    oauth: Any  # authlib OAuth registry (or a test double)
    hub: ws_broadcast.Hub
    tailer: ws_broadcast.EventTailer
    limiter: gui_auth.FailureLimiter
    index_html: str
    asset_version: str
    ws_recheck_seconds: float
    requeue_max_age: float
    startup_error: str | None = None  # set when the lifespan cannot start

    @property
    def oauth_client(self) -> Any | None:
        return gui_auth.get_oauth_client(self.oauth)


def _state(conn: HTTPConnection) -> GuiState:
    return conn.app.state.gui


def _resolve(conn: HTTPConnection) -> Principal:
    """The admin check (raises ``AuthError``); sync, may query the DB."""
    state = _state(conn)
    principal = gui_auth.resolve_principal(
        conn,
        state.settings,
        oauth_enabled=state.oauth_client is not None,
        limiter=state.limiter,
    )
    if not principal.authenticated:
        _drop_stale_session(conn)
    return principal


def _drop_stale_session(conn: HTTPConnection) -> None:
    """Forget an invalid/expired identity (ours or the old GUI's) in the cookie.

    authlib's in-flight OAuth state (``_state_*`` keys) is kept.
    """
    session = conn.scope.get("session")
    if not isinstance(session, dict):
        return
    if not any(key in session for key in ("v", "is_admin", "user")):
        return
    for key in [key for key in session if not key.startswith("_state_")]:
        session.pop(key, None)


def current_principal(request: Request) -> Principal:
    """FastAPI dependency (threadpool): the caller, possibly anonymous."""
    try:
        return _resolve(request)
    except AuthError as exc:
        raise HTTPException(exc.status_code, exc.detail, headers=exc.headers) from exc


async def require_admin(
    principal: Annotated[Principal, Depends(current_principal)],
) -> Principal:
    if not principal.authenticated:
        raise HTTPException(
            401, "Autenticazione richiesta", headers={"WWW-Authenticate": "Bearer"}
        )
    if not principal.is_admin:
        raise HTTPException(403, "Privilegi di amministratore richiesti")
    return principal


AdminPrincipal = Annotated[Principal, Depends(require_admin)]


def not_cross_site(request: Request) -> None:
    """GET routes with side effects (audit event, heavy query): refuse a
    request another site made the browser send (a link or a redirect carries
    the SameSite=Lax cookie). ``Sec-Fetch-Site`` is set by browsers and cannot
    be forged by a page; scripts send none, and the console's own download
    link is ``same-origin`` (``none`` when the URL is typed or bookmarked)."""
    fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site in ("cross-site", "same-site"):
        raise HTTPException(403, "Richiesta da un altro sito non consentita")


# ---------------------------------------------------------------------------
# HTML pages (no Jinja: tiny string templates, every value escaped)
# ---------------------------------------------------------------------------
@lru_cache(maxsize=8)
def _template(name: str) -> string.Template:
    return string.Template((TEMPLATES_DIR / name).read_text(encoding="utf-8"))


def _page(state: GuiState, name: str, status_code: int, **values: str) -> HTMLResponse:
    common = {"asset_version": state.asset_version}
    body = _template(name).substitute(common | values)
    return HTMLResponse(body, status_code=status_code)


def error_page(
    conn: HTTPConnection, status_code: int, title: str, message: str
) -> HTMLResponse:
    state = _state(conn)
    token_login = ""
    if state.settings.token_enabled:
        token_login = (
            '<a class="btn btn-outline-primary" href="login?method=token">'
            "Accedi con il token</a>"
        )
    return _page(
        state,
        "error.html",
        status_code,
        title=html.escape(title),
        message=html.escape(message),
        token_login=token_login,
    )


def login_form(
    conn: HTTPConnection, *, error: str | None = None, status_code: int = 200
) -> HTMLResponse:
    block = ""
    if error:
        block = (
            f'<div class="alert alert-danger" role="alert">{html.escape(error)}</div>'
        )
    return _page(_state(conn), "login.html", status_code, error_block=block)


def _wants_json(request: Request) -> bool:
    content_type = request.headers.get("content-type", "").lower()
    accept = request.headers.get("accept", "").lower()
    return "application/json" in content_type or (
        "application/json" in accept and "text/html" not in accept
    )


# ---------------------------------------------------------------------------
# Public routes: shell, health, auth
# ---------------------------------------------------------------------------
public = APIRouter()


@public.get("/", include_in_schema=False)
async def index(request: Request) -> HTMLResponse:
    return HTMLResponse(_state(request).index_html)


@public.get("/health")
def health(request: Request) -> JSONResponse:
    """Readiness: the DB answers. Also reports the worker heartbeat state."""
    state = _state(request)
    try:
        gui_queries.ping()
        worker = gui_queries.load_worker()
    except sqlite3.Error as exc:
        logger.warning("Health check failed: database error: %s", exc)
        return JSONResponse({"ok": False, "db": "error"}, status_code=503)
    body: dict[str, Any] = {"ok": True, "db": "ok", "worker": worker["state"]}
    if getattr(config, "HEALTH_DEBUG", False):
        body.update(
            {
                "version": __version__,
                "worker_age_seconds": worker["age_seconds"],
                "ws_clients": state.hub.client_count,
                "last_event_id": state.tailer.last_id,
                "tailer_running": state.tailer.running,
            }
        )
    return JSONResponse(body)


@public.get("/config")
async def public_config(request: Request) -> dict[str, Any]:
    """Login methods, needed by the browser before authenticating."""
    state = _state(request)
    return {
        "oauth_configured": state.oauth_client is not None,
        "admin_token_set": state.settings.token_enabled,
    }


@public.get("/api/me")
def api_me(
    principal: Annotated[Principal, Depends(current_principal)],
) -> dict[str, Any]:
    return principal.public()


def _oauth_timeout(state: GuiState) -> float:
    oauth = state.settings.oauth
    return oauth.timeout if oauth else gui_auth.DEFAULT_OAUTH_TIMEOUT


def callback_url(conn: HTTPConnection, settings: AuthSettings) -> str:
    if settings.oauth and settings.oauth.redirect_uri:
        return settings.oauth.redirect_uri
    return gui_auth.external_base_url(conn) + "/auth"


@public.get("/login", include_in_schema=False)
async def login_page(
    request: Request, method: Annotated[str | None, Query(max_length=16)] = None
) -> Response:
    """Start the OAuth flow, or show the admin-token form.

    ``?method=token`` shows the token form even when OAuth is configured (no
    JavaScript, or the identity provider is down).
    """
    state = _state(request)
    if method == "token":
        if state.settings.token_enabled:
            return login_form(request)
        return error_page(
            request,
            400,
            "Accesso con token non disponibile",
            "ADMIN_TOKEN non è configurato: accedi con il provider di identità.",
        )
    client = state.oauth_client
    if client is not None:
        try:
            async with asyncio.timeout(_oauth_timeout(state) * 2):
                return await client.authorize_redirect(
                    request, callback_url(request, state.settings)
                )
        except (
            AuthlibBaseError,
            httpx.HTTPError,
            TimeoutError,
            RuntimeError,
            ValueError,
        ) as exc:
            logger.warning("Cannot start the OAuth login: %r", exc)
            alternative = (
                " o accedi con il token amministratore"
                if state.settings.token_enabled
                else ""
            )
            return error_page(
                request,
                502,
                "Accesso non disponibile",
                "Il provider di identità non risponde o è configurato male."
                f" Riprova più tardi{alternative}.",
            )
    if state.settings.token_enabled:
        return login_form(request)
    raise HTTPException(400, "Nessun metodo di accesso configurato")


async def _read_login_token(request: Request) -> str | None:
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_LOGIN_BODY:
            raise HTTPException(413, "Richiesta troppo grande")
        chunks.append(chunk)
    body = b"".join(chunks)
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    content_type = content_type.strip().lower()
    token: Any = None
    if content_type == "application/json":
        try:
            data = json.loads(body or b"null")
        except ValueError:
            return None
        token = data.get("token") if isinstance(data, dict) else None
    elif content_type in ("application/x-www-form-urlencoded", ""):
        values = parse_qs(body.decode("utf-8", "replace")).get("token")
        token = values[0] if values else None
    return token.strip() if isinstance(token, str) else None


def _login_failure(
    request: Request,
    status_code: int,
    detail: str,
    *,
    as_json: bool,
    headers: Mapping[str, str] | None = None,
) -> Response:
    if as_json:
        return JSONResponse(
            {"detail": detail}, status_code=status_code, headers=headers
        )
    response = login_form(request, error=detail, status_code=status_code)
    if headers:
        response.headers.update(headers)
    return response


@public.post("/login", include_in_schema=False)
async def login_submit(request: Request) -> Response:
    """Admin-token login: creates a session (JSON for fetch, redirect for forms)."""
    state = _state(request)
    as_json = _wants_json(request)
    if not state.settings.token_enabled:
        return _login_failure(
            request, 400, "Accesso con token non configurato", as_json=as_json
        )
    key = gui_auth.client_key(request)
    token = await _read_login_token(request)
    try:
        gui_auth.check_admin_token(
            token, state.settings, key, state.limiter, what="admin-token login"
        )
    except AuthError as exc:
        if exc.status_code == 429:
            seconds = max(1, int((exc.retry_after or 0) + 0.999))
            return _login_failure(
                request,
                429,
                f"Troppi tentativi falliti: riprova tra {seconds} secondi",
                as_json=as_json,
                headers={"Retry-After": str(seconds)},
            )
        return _login_failure(request, 401, "Token non valido", as_json=as_json)
    session_id = await db.aio(
        gui_auth.start_token_session,
        request.session,
        state.settings,
        client=key,
        user_agent=request.headers.get("user-agent"),
    )
    logger.info("Admin-token login from %s (session %s)", key, session_id)
    plain_http = gui_auth.external_base_url(request).startswith("http://")
    if state.settings.cookie_secure is True and plain_http:
        logger.warning(
            "Admin-token login from %s over plain HTTP with SESSION_COOKIE_SECURE=true:"
            " the browser will not store the session cookie (serve the GUI over HTTPS"
            " or check X-Forwarded-Proto behind a proxy)",
            key,
        )
    if as_json:
        # the same answer as api/me, session metadata included
        principal = await db.aio(
            gui_auth.session_principal,
            request.session,
            state.settings,
            oauth_enabled=state.oauth_client is not None,
            record_activity=False,
        )
        if not principal.authenticated:  # the row cannot be read back: the basics
            principal = Principal(
                method=AuthMethod.TOKEN, is_admin=True, session_id=session_id
            )
        return JSONResponse({"ok": True, "me": principal.public()})
    return RedirectResponse("./", status_code=303)


@public.post("/logout", include_in_schema=False)
async def logout(request: Request) -> Response:
    """End the session for good: the server-side record is revoked, so even
    a copy of the cookie stops working."""
    try:
        principal = await db.aio(_resolve, request)
    except AuthError:
        principal = gui_auth.ANONYMOUS
    await db.aio(gui_auth.end_session, request.session, actor=principal.actor)
    if _wants_json(request):
        return JSONResponse({"ok": True})
    return RedirectResponse("./", status_code=303)


class LoginFailure(Exception):
    """An OAuth callback problem shown to the user as an error page."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


async def _has_userinfo_endpoint(client: Any) -> bool:
    load = getattr(client, "load_server_metadata", None)
    if load is None:
        return False
    metadata = await load()
    return bool(isinstance(metadata, Mapping) and metadata.get("userinfo_endpoint"))


async def _oauth_claims(
    client: Any, token: Mapping[str, Any], settings: AuthSettings
) -> dict[str, Any]:
    """Identity claims: verified ID-token claims, completed by userinfo.

    Userinfo is fetched through the provider client (timeout, status check)
    when OAUTH_USERINFO_URL is set or when there is no ID token; its ``sub``
    must match the ID token's.
    """
    claims = dict(token.get("userinfo") or {})
    wants_userinfo = bool(settings.oauth and settings.oauth.userinfo_url)
    if not wants_userinfo and not claims:
        wants_userinfo = await _has_userinfo_endpoint(client)
    if wants_userinfo and hasattr(client, "userinfo"):
        raw = await client.userinfo(token=token)
        if not isinstance(raw, Mapping):
            raise LoginFailure(502, "Il provider ha restituito un profilo non valido.")
        info = dict(raw)
        sub, info_sub = claims.get("sub"), info.get("sub")
        if sub is not None and info_sub is not None and str(sub) != str(info_sub):
            raise LoginFailure(
                400, "Il profilo restituito dal provider non corrisponde all'ID token."
            )
        info.update(claims)  # ID-token claims win
        claims = info
    if not claims:
        legacy = token.get("user") or token.get("id_token_claims")
        claims = dict(legacy) if isinstance(legacy, Mapping) else {}
    return claims


@public.get("/auth", include_in_schema=False)
async def oauth_callback(request: Request) -> Response:
    """OAuth/OIDC redirect target: verify, then start a fresh session."""
    state = _state(request)
    client = state.oauth_client
    if client is None:
        return error_page(
            request, 400, "Accesso non disponibile", "OAuth non è configurato."
        )
    try:
        async with asyncio.timeout(_oauth_timeout(state) * 2):
            token = await client.authorize_access_token(request)
            claims = await _oauth_claims(client, token, state.settings)
    except LoginFailure as exc:
        return error_page(request, exc.status_code, "Accesso non riuscito", exc.message)
    except (AuthlibBaseError, JoseError) as exc:
        logger.warning("OAuth callback refused: %r", exc)
        return error_page(
            request,
            400,
            "Accesso non riuscito",
            "Il provider ha rifiutato l'accesso o la risposta non è valida"
            " (sessione scaduta?). Riprova.",
        )
    except TimeoutError:
        logger.warning("OAuth callback timed out")
        return error_page(
            request,
            504,
            "Accesso non riuscito",
            "Il provider non ha risposto in tempo.",
        )
    except httpx.HTTPError as exc:
        logger.warning("OAuth provider request failed: %r", exc)
        return error_page(
            request,
            502,
            "Accesso non riuscito",
            "Impossibile contattare il provider di identità o risposta di errore.",
        )
    except RuntimeError as exc:  # e.g. 'Missing "jwks_uri" in metadata'
        logger.error("OAuth/OIDC is misconfigured: %s", exc)
        return error_page(
            request,
            500,
            "Configurazione OAuth incompleta",
            "Impossibile verificare l'ID token: imposta OAUTH_JWKS_URI oppure"
            " OAUTH_SERVER_METADATA_URL.",
        )
    except ValueError as exc:
        logger.warning("Invalid OAuth provider response: %r", exc)
        return error_page(
            request, 502, "Accesso non riuscito", "Risposta del provider non valida."
        )
    identity = gui_auth.OAuthIdentity.from_claims(claims)
    if identity is None:
        return error_page(
            request,
            400,
            "Accesso non riuscito",
            "Il provider non ha restituito un'identità utilizzabile.",
        )
    session_id = await db.aio(
        gui_auth.start_oauth_session,
        request.session,
        identity,
        state.settings,
        client=gui_auth.client_key(request),
        user_agent=request.headers.get("user-agent"),
    )
    logger.info(
        "OAuth login: %s (session %s)",
        identity.email or identity.username or identity.subject,
        session_id,
    )
    _warn_unusable_email(identity, state.settings)
    return RedirectResponse("./", status_code=302)


def _warn_unusable_email(
    identity: gui_auth.OAuthIdentity, settings: AuthSettings
) -> None:
    """Tell the operator why an OAuth e-mail will not map to its DB role."""
    if not identity.email or settings.email_trusted(identity.email_verified):
        return
    if identity.email_verified is False:
        logger.warning(
            "OAuth login %s: the provider marks the e-mail as unverified,"
            " so it does not map to a DB user role",
            identity.email,
        )
        return
    logger.warning(
        "OAuth login %s: the provider sent no email_verified claim, so the e-mail"
        " does not map to a DB user role; set OAUTH_ASSUME_EMAIL_VERIFIED=true if"
        " the provider only returns verified addresses (e.g. GitHub)",
        identity.email,
    )


# ---------------------------------------------------------------------------
# WebSocket: live updates
# ---------------------------------------------------------------------------
@public.websocket("/ws/updates")
async def ws_updates(websocket: WebSocket) -> None:
    """Authenticated (before accept) stream of event-log batches."""
    state = _state(websocket)
    principal = await _ws_principal(websocket)
    if principal is None or not principal.is_admin:
        await websocket.close(code=WS_CLOSE_POLICY)
        return
    if principal.method is not AuthMethod.BEARER and not gui_auth.origin_allowed(
        websocket.headers, state.settings
    ):
        logger.warning(
            "Refused a cross-origin WebSocket (Origin=%r)",
            websocket.headers.get("origin"),
        )
        await websocket.close(code=WS_CLOSE_POLICY)
        return
    await websocket.accept()
    subscription = state.hub.subscribe()
    try:
        await websocket.send_json(
            {
                "kind": "hello",
                "last_event_id": state.tailer.last_id,
                "server_time": db.now_iso(),
                "version": __version__,
                "asset_version": state.asset_version,
            }
        )
        code = await _serve_ws(websocket, subscription, state)
    finally:
        state.hub.unsubscribe(subscription)
    await _close_ws(websocket, code)


async def _ws_principal(websocket: WebSocket) -> Principal | None:
    try:
        return await db.aio(_resolve, websocket)
    except AuthError:
        return None
    except sqlite3.Error as exc:
        logger.warning("WebSocket auth failed: database error: %s", exc)
        return None


async def _ws_receive(websocket: WebSocket) -> None:
    """Read (and ignore) client frames so a disconnect is noticed at once."""
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return


async def _ws_send(
    websocket: WebSocket, subscription: ws_broadcast.Subscription
) -> None:
    while True:
        message = await subscription.get()
        if message is None:
            return
        await websocket.send_json(message)


async def _ws_watch(websocket: WebSocket, state: GuiState) -> None:
    """Re-check authorization periodically; return when it is gone."""
    while True:
        await asyncio.sleep(state.ws_recheck_seconds)
        try:
            principal = await db.aio(_resolve, websocket)
        except AuthError:
            return
        except sqlite3.Error as exc:
            logger.warning("WebSocket re-authorization skipped: %s", exc)
            continue
        if not principal.is_admin:
            return


async def _serve_ws(
    websocket: WebSocket, subscription: ws_broadcast.Subscription, state: GuiState
) -> int | None:
    """Run receiver, sender and watcher until one ends; the close code to send.

    An anyio task group (not bare asyncio tasks) so that cancellation from the
    server (shutdown) or the client propagates through the cancel scopes.
    """
    finished: list[str] = []
    async with anyio.create_task_group() as group:

        async def run(
            name: str, job: Callable[..., Awaitable[None]], *args: Any
        ) -> None:
            try:
                await job(*args)
            except (WebSocketDisconnect, OSError, RuntimeError):
                name = "gone"  # the client went away while we were talking to it
            except Exception:  # connection boundary: log it and close with 1011
                logger.exception("Live-update connection failed")
                name = "error"
            finished.append(name)
            group.cancel_scope.cancel()

        group.start_soon(run, "receiver", _ws_receive, websocket)
        group.start_soon(run, "sender", _ws_send, websocket, subscription)
        group.start_soon(run, "watcher", _ws_watch, websocket, state)
    reason = finished[0] if finished else "gone"
    if reason == "sender":
        return WS_CLOSE_TRY_AGAIN if subscription.dropped else WS_CLOSE_GOING_AWAY
    return {"watcher": WS_CLOSE_POLICY, "error": WS_CLOSE_INTERNAL}.get(reason)


async def _close_ws(websocket: WebSocket, code: int | None) -> None:
    if code is None:
        return
    if (
        websocket.application_state is WebSocketState.CONNECTED
        and websocket.client_state is WebSocketState.CONNECTED
    ):
        with contextlib.suppress(RuntimeError, OSError):
            await websocket.close(code=code)


# ---------------------------------------------------------------------------
# Admin API (every route requires an administrator)
# ---------------------------------------------------------------------------
api = APIRouter(dependencies=[Depends(require_admin)])


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


# SQLite integers are 64-bit: binding a larger id raises OverflowError (a 500),
# so every id, chat id and offset that reaches SQL is range-checked (422).
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
DbInt = Annotated[int, Field(ge=INT64_MIN, le=INT64_MAX)]
DbIntQuery = Annotated[int | None, Query(ge=INT64_MIN, le=INT64_MAX)]
DbIdPath = Annotated[int, fastapi.Path(ge=INT64_MIN, le=INT64_MAX)]
OffsetQuery = Annotated[int, Query(ge=0, le=INT64_MAX)]


class RequeueBody(_Body):
    ids: list[DbInt] | None = Field(default=None, max_length=MAX_REQUEUE_IDS)
    status: str | None = Field(default=None, max_length=32)
    q: str | None = Field(default=None, max_length=200)
    chat_id: DbInt | None = None
    provider: str | None = Field(default=None, max_length=800)
    site: str | None = Field(default=None, max_length=800)
    media_type: str | None = Field(default=None, max_length=200)
    error_code: str | None = Field(default=None, max_length=800)
    chat_type: str | None = Field(default=None, max_length=200)
    processed_version: str | None = Field(default=None, max_length=800)
    backend: str | None = Field(default=None, max_length=800)
    outdated: bool | None = None
    created_from: str | None = Field(default=None, max_length=40)
    created_to: str | None = Field(default=None, max_length=40)


class CancelBody(_Body):
    chat_id: DbInt | None = None


class CancelIdsBody(_Body):
    ids: list[DbInt] = Field(min_length=1, max_length=MAX_REQUEUE_IDS)


class UnlimitBody(_Body):
    chat_id: DbInt
    requeue: bool = False


class UnlimitAllBody(_Body):
    requeue: bool = False


class UserCreateBody(_Body):
    email: str = Field(max_length=320)
    username: str | None = Field(default=None, max_length=128)
    role: str = Field(default="user", max_length=16)


class UserRoleBody(_Body):
    role: str = Field(max_length=16)


def _statuses(raw: str | None) -> list[str] | None:
    """``status`` query value (comma-separated) -> list, or None for all."""
    if raw is None:
        return None
    values = [item.strip().lower() for item in raw.split(",") if item.strip()]
    if not values or "all" in values:
        return None
    if len(values) > 12 or not all(_STATUS_RE.match(item) for item in values):
        raise HTTPException(400, "Filtro di stato non valido")
    return values


def _query_text(raw: str | None) -> str | None:
    text = (raw or "").strip()
    return text or None


def _list_param(
    raw: str | None,
    pattern: re.Pattern[str],
    error: str,
    *,
    allowed: frozenset[str] | None = None,
    max_items: int = MAX_LIST_ITEMS,
) -> list[str] | None:
    """A comma-separated query value -> list (None when absent or empty)."""
    if raw is None:
        return None
    values = list(
        dict.fromkeys(item.strip().lower() for item in raw.split(",") if item.strip())
    )
    if not values:
        return None
    if len(values) > max_items or not all(
        (item in allowed) if allowed is not None else bool(pattern.match(item))
        for item in values
    ):
        raise HTTPException(400, error)
    return values


def _providers(raw: str | None) -> list[str] | None:
    return _list_param(raw, _PROVIDER_RE, "Filtro sito non valido")


def _sites(raw: str | None) -> list[str] | None:
    """``site`` filter: canonical sites ("tiktok", "example.com"); "none"
    is the requests whose site was not recognised."""
    return _list_param(raw, _PROVIDER_RE, "Filtro sito non valido")


def _media_types(raw: str | None) -> list[str] | None:
    return _list_param(raw, _PROVIDER_RE, "Filtro tipo non valido", allowed=MEDIA_TYPES)


def _error_codes(raw: str | None) -> list[str] | None:
    return _list_param(raw, _ERROR_CODE_RE, "Filtro errore non valido")


def _chat_types(raw: str | None) -> list[str] | None:
    return _list_param(
        raw, _PROVIDER_RE, "Filtro tipo di chat non valido", allowed=CHAT_TYPES
    )


def _versions(raw: str | None) -> list[str] | None:
    """``processed_version`` filter: versions as stored (case kept); "none"
    is the requests without one (never processed, or by an older version)."""
    if raw is None:
        return None
    values = list(
        dict.fromkeys(item.strip() for item in raw.split(",") if item.strip())
    )
    if not values:
        return None
    values = ["none" if item.lower() == "none" else item for item in values]
    if len(values) > MAX_LIST_ITEMS or not all(_VERSION_RE.match(v) for v in values):
        raise HTTPException(400, "Filtro versione non valido")
    return values


def _backends(raw: str | None) -> list[str] | None:
    """``backend`` filter ("yt-dlp", "tiktok_player", ...; "none": not recorded)."""
    return _list_param(raw, _PROVIDER_RE, "Filtro metodo non valido")


def parse_date(raw: str | None) -> str | None:
    """``YYYY-MM-DD`` (UTC midnight) or an ISO datetime with an offset ->
    canonical UTC ISO string; 400 otherwise."""
    text = _query_text(raw)
    if text is None:
        return None
    try:
        if _DATE_ONLY_RE.match(text):
            parsed = datetime.fromisoformat(text).replace(tzinfo=UTC)
        else:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                raise ValueError("no offset")
        return gui_queries.iso(parsed.astimezone(UTC).isoformat())
    except (ValueError, OverflowError) as exc:
        # OverflowError: a valid value near year 1 or 9999 whose UTC time
        # falls outside the datetime range
        raise HTTPException(400, "Data non valida") from exc


def _date_range(
    created_from: str | None, created_to: str | None
) -> tuple[str | None, str | None]:
    start, end = parse_date(created_from), parse_date(created_to)
    if start is not None and end is not None and start > end:
        raise HTTPException(400, "Intervallo di date non valido")
    return start, end


def _sort(sort: str | None, order: str | None) -> tuple[str, str]:
    key = (sort or "id").strip().lower()
    direction = (order or "desc").strip().lower()
    if key not in db.REQUEST_SORT_COLUMNS:
        raise HTTPException(400, "Ordinamento non valido")
    if direction not in ("asc", "desc"):
        raise HTTPException(400, "Ordine non valido: usa asc oppure desc")
    return key, direction


def request_filters(
    status: Annotated[str | None, Query(max_length=400)] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    chat_id: DbIntQuery = None,
    provider: Annotated[str | None, Query(max_length=800)] = None,
    site: Annotated[str | None, Query(max_length=800)] = None,
    media_type: Annotated[str | None, Query(max_length=200)] = None,
    error_code: Annotated[str | None, Query(max_length=800)] = None,
    chat_type: Annotated[str | None, Query(max_length=200)] = None,
    processed_version: Annotated[str | None, Query(max_length=800)] = None,
    backend: Annotated[str | None, Query(max_length=800)] = None,
    outdated: bool | None = None,
    user_id: DbIntQuery = None,
    created_from: Annotated[str | None, Query(max_length=40)] = None,
    created_to: Annotated[str | None, Query(max_length=40)] = None,
) -> dict[str, Any]:
    """FastAPI dependency: the request filters shared by list and export
    (keyword arguments of ``db.list_requests``, plus ``outdated``: the
    failures of another version, see ``gui_queries.is_outdated``).
    """
    start, end = _date_range(created_from, created_to)
    filters: dict[str, Any] = {
        "status": _statuses(status),
        "q": _query_text(q),
        "chat_id": chat_id,
        "provider": _providers(provider),
        "site": _sites(site),
        "media_type": _media_types(media_type),
        "error_code": _error_codes(error_code),
        "chat_type": _chat_types(chat_type),
        "processed_version": _versions(processed_version),
        "backend": _backends(backend),
        "user_id": user_id,
        "created_from": start,
        "created_to": end,
    }
    if outdated is not None:
        filters["outdated"] = outdated
    return filters


RequestFilters = Annotated[dict[str, Any], Depends(request_filters)]
SortQuery = Annotated[str | None, Query(max_length=32)]


@api.get("/api/requests")
@api.get("/requests", include_in_schema=False)
def list_requests(
    filters: RequestFilters,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    offset: OffsetQuery = 0,
    sort: SortQuery = None,
    order: SortQuery = None,
) -> dict[str, Any]:
    """Requests, newest first; ``q`` searches URL, description and chat id."""
    key, direction = _sort(sort, order)
    return gui_queries.requests_page(
        limit=limit, offset=offset, sort=key, order=direction, **filters
    )


@api.get("/api/requests/facets")
def request_facets() -> dict[str, Any]:
    """All-time counts of the filterable values (filter menus)."""
    return gui_queries.facets()


def _csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_START):
        return "'" + value  # never a formula in a spreadsheet
    return value


def _consume(rows: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    """``rows`` in chunks of EXPORT_CHUNK_ROWS, in order, emptying the list
    as it goes: a row streamed to the client is no longer held."""
    rows.reverse()
    while rows:
        chunk = [rows.pop() for _ in range(min(EXPORT_CHUNK_ROWS, len(rows)))]
        yield chunk


def _export_csv(
    rows: list[dict[str, Any]], columns: tuple[str, ...]
) -> Iterator[bytes]:
    # The body is streamed chunk by chunk: building it whole (StringIO, then
    # BOM + text as one str, then its bytes) took 7-8 times its size.
    yield "\ufeff".encode()
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(columns)
    for chunk in _consume(rows):
        for row in chunk:
            writer.writerow([_csv_cell(row.get(column)) for column in columns])
        yield buffer.getvalue().encode("utf-8")
        buffer.seek(0)
        buffer.truncate()
    tail = buffer.getvalue()
    if tail:  # no rows: the header line only
        yield tail.encode("utf-8")


def _export_json(meta: dict[str, Any], rows: list[dict[str, Any]]) -> Iterator[bytes]:
    """``{**meta, "items": rows}`` as JSON, streamed like the CSV."""
    head = json.dumps(meta, ensure_ascii=False)
    yield (head[:-1] + (", " if meta else "") + '"items": [').encode("utf-8")
    first = True
    for chunk in _consume(rows):
        text = ", ".join(json.dumps(item, ensure_ascii=False) for item in chunk)
        yield (text if first else ", " + text).encode("utf-8")
        first = False
    yield b"]}"


@api.get("/api/requests/export", dependencies=[Depends(not_cross_site)])
def export_requests(
    filters: RequestFilters,
    principal: AdminPrincipal,
    sort: SortQuery = None,
    order: SortQuery = None,
    export_format: Annotated[str, Query(alias="format", max_length=8)] = "csv",
    include_text: bool = False,
) -> Response:
    """The filtered requests as CSV or JSON (at most EXPORT_MAX_ROWS rows)."""
    fmt = export_format.strip().lower()
    if fmt not in ("csv", "json"):
        raise HTTPException(400, "Formato non valido: usa csv oppure json")
    key, direction = _sort(sort, order)
    rows = gui_queries.export_rows(
        EXPORT_MAX_ROWS + 1,
        include_text=include_text,
        sort=key,
        order=direction,
        **filters,
    )
    truncated = len(rows) > EXPORT_MAX_ROWS
    rows = rows[:EXPORT_MAX_ROWS]
    columns = gui_queries.EXPORT_COLUMNS + (
        gui_queries.EXPORT_TEXT_COLUMNS if include_text else ()
    )
    echoed = {name: value for name, value in filters.items() if value is not None}
    echoed.update({"sort": key, "order": direction})
    now = datetime.now(UTC)
    count = len(rows)
    body: Iterator[bytes]
    if fmt == "csv":
        body = _export_csv(rows, columns)
        media_type = "text/csv; charset=utf-8"
    else:
        meta = {
            "generated_at": gui_queries.iso(now.isoformat()),
            "filters": echoed,
            "truncated": truncated,
            "count": count,
        }
        body = _export_json(meta, rows)
        media_type = "application/json"
    db.add_event(
        db.EventType.GUI_EXPORT,
        actor=principal.actor,
        rows=count,
        format=fmt,
        truncated=truncated,
        include_text=include_text,
        filters=echoed,
    )
    logger.info(
        "%s exported %d request(s) as %s%s",
        principal.actor,
        count,
        fmt,
        " (truncated)" if truncated else "",
    )
    filename = f"richieste-{now.strftime('%Y%m%d-%H%M%S')}.{fmt}"
    return StreamingResponse(
        body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Rows": str(count),
            "X-Export-Truncated": "true" if truncated else "false",
        },
    )


@api.post("/api/requests/cancel")
def cancel_requests(body: CancelIdsBody, principal: AdminPrincipal) -> dict[str, Any]:
    """Cancel the selected queued requests (the others are skipped)."""
    ids = list(dict.fromkeys(body.ids))
    cancelled = db.cancel_requests(ids, actor=principal.actor)
    done = set(cancelled)
    logger.info(
        "%s cancelled %d of %d selected request(s)",
        principal.actor,
        len(done),
        len(ids),
    )
    return {
        "ok": True,
        "requested": len(ids),
        "cancelled": cancelled,
        "skipped": [request_id for request_id in ids if request_id not in done],
    }


@api.get("/api/requests/{request_id}")
@api.get("/requests/{request_id}", include_in_schema=False)
def request_detail(request_id: DbIdPath) -> dict[str, Any]:
    detail = gui_queries.request_detail(request_id)
    if detail is None:
        raise HTTPException(404, "Richiesta non trovata")
    return detail


@api.get("/api/requests/{request_id}/timeline")
def request_timeline(request_id: DbIdPath) -> dict[str, Any]:
    """History rows and event-log rows of the request, merged, oldest first."""
    timeline = gui_queries.timeline(request_id)
    if timeline is None:
        raise HTTPException(404, "Richiesta non trovata")
    return timeline


@api.post("/api/requests/requeue")
def requeue_requests(body: RequeueBody, principal: AdminPrincipal) -> dict[str, Any]:
    """Requeue failed/refused/cancelled requests by id, or by filter."""
    if body.ids:
        ids = list(dict.fromkeys(body.ids))
    elif body.status:
        status = body.status.strip().lower()
        if status not in db.REQUEUEABLE_STATUSES:
            raise HTTPException(400, "Questo stato non può essere rimesso in coda")
        start, end = _date_range(body.created_from, body.created_to)
        _total, rows = gui_queries.filtered_requests(
            FILTER_REQUEUE_LIMIT,
            0,
            status=status,
            chat_id=body.chat_id,
            q=_query_text(body.q),
            provider=_providers(body.provider),
            site=_sites(body.site),
            media_type=_media_types(body.media_type),
            error_code=_error_codes(body.error_code),
            chat_type=_chat_types(body.chat_type),
            processed_version=_versions(body.processed_version),
            backend=_backends(body.backend),
            outdated=body.outdated,
            created_from=start,
            created_to=end,
        )
        ids = [int(row["id"]) for row in rows]
    else:
        raise HTTPException(400, "Indica gli id oppure un filtro di stato")
    requeued = db.requeue_requests(ids, actor=principal.actor) if ids else []
    done = set(requeued)
    logger.info("%s requeued %d of %d request(s)", principal.actor, len(done), len(ids))
    return {
        "ok": True,
        "requested": len(ids),
        "requeued": requeued,
        "skipped": [request_id for request_id in ids if request_id not in done],
    }


@api.get("/api/queue")
def queue(limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50) -> dict[str, Any]:
    return gui_queries.queue_view(limit)


@api.post("/api/queue/cancel")
def cancel_queue(
    principal: AdminPrincipal, body: CancelBody | None = None
) -> dict[str, Any]:
    """Cancel every queued (and deferred) request, or those of one chat."""
    chat_id = body.chat_id if body else None
    ids = db.cancel_queued(chat_id=chat_id, actor=principal.actor)
    logger.info(
        "%s cancelled %d queued request(s) (chat %s)",
        principal.actor,
        len(ids),
        chat_id,
    )
    return {"ok": True, "chat_id": chat_id, "cancelled": len(ids), "ids": ids}


@api.get("/api/worker")
def worker_status() -> dict[str, Any]:
    return gui_queries.load_worker()


@api.get("/api/chats")
def list_chats(
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    offset: OffsetQuery = 0,
    q: Annotated[str | None, Query(max_length=20)] = None,
    blocked: bool | None = None,
    sort: SortQuery = None,
    order: SortQuery = None,
) -> dict[str, Any]:
    """Every chat with requests or a rate-limit row."""
    text = _query_text(q)
    if text is not None and not _CHAT_QUERY_RE.match(text):
        raise HTTPException(400, "Ricerca chat non valida")
    key = (sort or "last_activity").strip().lower()
    direction = (order or "desc").strip().lower()
    if key not in gui_queries.CHAT_SORT_COLUMNS:
        raise HTTPException(400, "Ordinamento non valido")
    if direction not in ("asc", "desc"):
        raise HTTPException(400, "Ordine non valido: usa asc oppure desc")
    return gui_queries.chats_page(
        limit=limit, offset=offset, q=text, blocked=blocked, sort=key, order=direction
    )


@api.get("/api/chats/{chat_id}")
def chat_detail(chat_id: DbIdPath) -> dict[str, Any]:
    detail = gui_queries.chat_detail(chat_id)
    if detail is None:
        raise HTTPException(404, "Chat non trovata")
    return detail


@api.get("/api/dashboard")
def dashboard(
    hours: Annotated[int, Query(ge=1, le=720)] = 24,
    top: Annotated[int, Query(ge=1, le=50)] = 10,
    tz: Annotated[str | None, Query(max_length=_TIME_ZONE_PARAM_MAX)] = None,
) -> dict[str, Any]:
    """The Panoramica data for the last ``hours`` hours (and the window before).

    ``tz`` is the browser's IANA time zone ("Europe/Rome"): the daily buckets
    of the longer windows are its days. Unknown zones fall back to UTC.
    """
    return gui_queries.dashboard(hours=hours, top=top, zone=gui_queries.time_zone(tz))


@api.get("/api/rate_limits")
def rate_limits(request: Request) -> dict[str, Any]:
    view = gui_queries.rate_limit_view()
    # How old a refusal may be for "Sblocca e rimetti in coda" to requeue it.
    view["requeue_max_age_seconds"] = _state(request).requeue_max_age
    return view


def _requeue_refused(state: GuiState, *, chat_id: int | None, actor: str) -> list[int]:
    """Requeue the latest refused request per link (recent ones only)."""
    since = gui_queries.iso(time.time() - state.requeue_max_age) or db.now_iso()
    ids = gui_queries.latest_refused_per_link(since_iso=since, chat_id=chat_id)
    return db.requeue_requests(ids, actor=actor) if ids else []


@api.post("/api/rate_limits/unlimit")
def unlimit_chat(
    body: UnlimitBody, request: Request, principal: AdminPrincipal
) -> dict[str, Any]:
    """Reset the chat's rate-limit window; optionally requeue its refusals."""
    db.reset_chat_limit(body.chat_id, actor=principal.actor)
    requeued = []
    if body.requeue:
        requeued = _requeue_refused(
            _state(request), chat_id=body.chat_id, actor=principal.actor
        )
    logger.info(
        "%s unlimited chat %s (requeued %d)",
        principal.actor,
        body.chat_id,
        len(requeued),
    )
    return {"ok": True, "chat_id": body.chat_id, "requeued": requeued}


@api.post("/api/rate_limits/unlimit_all")
def unlimit_all(
    request: Request, principal: AdminPrincipal, body: UnlimitAllBody | None = None
) -> dict[str, Any]:
    """Reset the limits of every chat; ``unblocked`` counts the chats that
    were blocked (``chats`` every chat whose window was reset)."""
    unblocked = len(db.list_chat_limits(only_blocked=True))
    count = db.reset_all_chat_limits(actor=principal.actor)
    requeued = []
    if body is not None and body.requeue:
        requeued = _requeue_refused(
            _state(request), chat_id=None, actor=principal.actor
        )
    logger.info(
        "%s unblocked %d chat(s) and reset the limits of %d (requeued %d)",
        principal.actor,
        unblocked,
        count,
        len(requeued),
    )
    return {"ok": True, "chats": count, "unblocked": unblocked, "requeued": requeued}


@api.get("/api/stats")
@api.get("/stats", include_in_schema=False)
def stats() -> dict[str, Any]:
    return gui_queries.request_stats()


@api.get("/api/aggregates")
def aggregates(
    hours: Annotated[int, Query(ge=1, le=168)] = 24,
    top: Annotated[int, Query(ge=1, le=50)] = 10,
) -> dict[str, Any]:
    return gui_queries.aggregates(hours=hours, top=top)


@api.get("/api/events")
def events(
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    offset: OffsetQuery = 0,
    event_type: Annotated[str | None, Query(alias="type", max_length=1100)] = None,
    chat_id: DbIntQuery = None,
    request_id: DbIntQuery = None,
    actor: Annotated[str | None, Query(max_length=120)] = None,
    admin_only: bool = False,
    before_id: DbIntQuery = None,
    after_id: DbIntQuery = None,
    created_from: Annotated[str | None, Query(max_length=40)] = None,
    created_to: Annotated[str | None, Query(max_length=40)] = None,
) -> dict[str, Any]:
    """The event log (newest first); ``before_id`` pages with a cursor."""
    types = _list_param(
        event_type,
        _EVENT_TYPE_RE,
        "Filtro tipo di evento non valido",
        max_items=MAX_EVENT_TYPES,
    )
    start, end = _date_range(created_from, created_to)
    return gui_queries.list_events(
        limit=limit,
        offset=offset,
        event_type=types,
        chat_id=chat_id,
        request_id=request_id,
        actor=_query_text(actor),
        admin_only=admin_only,
        before_id=before_id,
        after_id=after_id,
        created_from=start,
        created_to=end,
    )


def _whole(seconds: float) -> float | int:
    """7200.0 -> 7200 in JSON."""
    return int(seconds) if float(seconds).is_integer() else seconds


@api.get("/api/config")
def runtime_config(request: Request) -> dict[str, Any]:
    """GUI settings, effective limits, and the bot settings and warnings
    (published by the bot, else this process's: ``settings_source``)."""
    state = _state(request)
    settings = state.settings
    status = db.get_worker_status()
    worker = gui_queries.worker_summary(status)
    limits = gui_queries.effective_limits(worker)
    bot_settings, warning_items = _bot_settings_and_warnings(state, status, worker)
    return {
        "version": __version__,
        "auth": {
            "token": settings.token_enabled,
            "oauth": state.oauth_client is not None,
            "oauth_admin_groups": sorted(settings.admin_groups),
            "oauth_assume_email_verified": settings.assume_email_verified,
            "oauth_redirect_uri": (
                settings.oauth.redirect_uri if settings.oauth else None
            ),
            "session_cookie_secure": (
                "auto" if settings.cookie_secure is None else settings.cookie_secure
            ),
            "session_max_age_seconds": settings.session_max_age,
            "session_idle_timeout_seconds": _whole(settings.session_idle_timeout),
            "secret_key_ephemeral": settings.secret_key_ephemeral,
            "trusted_origins": sorted(settings.trusted_origins),
        },
        "gui": {
            "asset_version": state.asset_version,
            "db_poll_seconds": state.tailer.poll_interval,
            "requeue_max_age_seconds": state.requeue_max_age,
            "history_keep_seconds": gui_queries.history_keep_seconds(limits),
            # every request created this recently survives a clear (duplicate
            # detection and edits of those messages need it)
            "history_recent_seconds": float(
                getattr(config, "DUPLICATE_WINDOW_SECONDS", 5400) or 0
            ),
            "ws_clients": state.hub.client_count,
            "last_event_id": state.tailer.last_id,
        },
        "worker": worker,
        "limits": limits,
        "settings": bot_settings["values"],
        "settings_source": bot_settings["source"],
        "bot": worker.get("bot"),
        "warnings": [item["text"] for item in warning_items],
        "warning_items": warning_items,
    }


PRIVACY_WARNING = (
    "Modalità privacy attiva: nei gruppi il bot vede i link solo dove è"
    " amministratore (disattivala con /setprivacy in @BotFather)."
)


def _bot_settings_and_warnings(
    state: GuiState, status: Mapping[str, Any] | None, worker: Mapping[str, Any]
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The bot settings and the warnings of Sistema.

    The bot publishes its own ``config.summary()`` and warnings in the
    heartbeat (``bot``): the GUI runs in another container, often without the
    bot's cookies, proxy or webhook variables, so its own values would be
    wrong. Without them (no heartbeat yet, an older bot) the GUI's values
    are shown, marked as such. The GUI's own warnings (session secret,
    OAuth) are always listed.
    """
    items = [
        {"text": text, "source": "gui", "kind": "gui"}
        for text in state.settings.warnings
    ]
    published = gui_queries.bot_config(status)
    if published is not None:
        values, bot_warnings = published
        source = "bot"
    else:
        summary = getattr(config, "summary", None)
        validate = getattr(config, "validate", None)
        values = summary() if callable(summary) else {}
        bot_warnings = list(validate() if callable(validate) else [])
        source = "gui"
    items.extend(
        {"text": str(text), "source": source, "kind": "config"} for text in bot_warnings
    )
    bot = worker.get("bot") or {}
    if bot.get("can_read_all_group_messages") is False:
        items.append({"text": PRIVACY_WARNING, "source": "bot", "kind": "privacy"})
    return {"values": values, "source": source}, items


@api.post("/api/history/clear")
def clear_history(principal: AdminPrincipal) -> dict[str, Any]:
    """Delete finished requests and the event log.

    Active requests are kept, and so are the accepted ones (done, failed)
    still inside the worker's largest rate-limit or duplicate window: the rate
    limiter and the duplicate check read them, so deleting them would reset
    every chat's quota. ``db.clear_history`` applies that protection in one
    transaction; the window comes from the worker's heartbeat when available.
    """
    keep = gui_queries.history_keep_seconds(
        gui_queries.effective_limits(gui_queries.load_worker())
    )
    counts = db.clear_history(actor=principal.actor, keep_accepted_seconds=keep)
    logger.warning(
        "%s cleared the history (accepted requests of the last %.0f s kept): %s",
        principal.actor,
        keep,
        counts,
    )
    return {"ok": True, "deleted": counts, "kept_seconds": keep}


# Users -----------------------------------------------------------------------
def _valid_role(raw: str) -> str:
    role = raw.strip().lower()
    if role not in db.ROLES:
        raise HTTPException(400, "Ruolo non valido: usa 'admin' oppure 'user'")
    return role


class LastAdminError(Exception):
    """The change would leave no DB user with role admin."""


def _write_user_keeping_an_admin(user_id: int, role: str | None) -> bool:
    """Set the user's ``role`` (None = delete), never removing the last admin.

    False when there is no such user; :class:`LastAdminError` when the user
    is the only admin. The check and the change run in one ``BEGIN
    IMMEDIATE`` transaction, so two concurrent demotions cannot both pass the
    check (``db.set_user_role`` / ``db.delete_user`` have no guarded form).
    """
    with db.write() as conn:
        row = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            return False
        if row["role"] == "admin" and role != "admin":
            (others,) = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND id <> ?",
                (user_id,),
            ).fetchone()
            if not others:
                raise LastAdminError
        if role is None:
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        else:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    return True


def _change_user(state: GuiState, user_id: int, role: str | None) -> None:
    """Set the role of (None: delete) a user; 404 if missing, 409 if last admin.

    Without ADMIN_TOKEN and OAUTH_ADMIN_GROUPS only DB admins can administer
    the GUI, so the last one is never demoted or deleted.
    """
    if state.settings.token_enabled or state.settings.admin_groups:
        found = (
            db.delete_user(user_id) if role is None else db.set_user_role(user_id, role)
        )
    else:
        try:
            found = _write_user_keeping_an_admin(user_id, role)
        except LastAdminError as exc:
            raise HTTPException(
                409,
                "È l'ultimo amministratore: aggiungine un altro prima di rimuoverlo"
                " (oppure configura ADMIN_TOKEN o OAUTH_ADMIN_GROUPS)",
            ) from exc
    if not found:
        raise HTTPException(404, "Utente non trovato")


# Sessions ----------------------------------------------------------------------
@api.get("/api/sessions")
def list_sessions(
    principal: AdminPrincipal,
    include_ended: bool = False,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
    offset: OffsetQuery = 0,
) -> dict[str, Any]:
    """Admin GUI sessions, newest first (the caller's is marked ``current``);
    ``include_ended`` adds the revoked and expired ones still kept."""
    rows = db.list_gui_sessions(
        active_only=not include_ended, limit=limit, offset=offset
    )
    now_iso = db.now_iso()
    return {
        "items": [
            gui_queries.session_view(
                row, current_id=principal.session_id, now_iso=now_iso
            )
            for row in rows
        ],
        "current_session_id": principal.session_id,
        "total": db.count_gui_sessions(active_only=not include_ended),
    }


@api.post("/api/sessions/{session_id}/revoke")
def revoke_session(session_id: DbIdPath, principal: AdminPrincipal) -> dict[str, Any]:
    """End one session (it is logged out at its next request)."""
    revoked = db.revoke_gui_sessions(session_ids=[session_id], actor=principal.actor)
    if not revoked:
        raise HTTPException(404, "Sessione non trovata o già terminata")
    logger.warning("%s revoked GUI session %s", principal.actor, session_id)
    return {
        "ok": True,
        "revoked": revoked,
        "current": session_id == principal.session_id,
    }


@api.post("/api/sessions/revoke_others")
def revoke_other_sessions(principal: AdminPrincipal) -> dict[str, Any]:
    """End every session but the caller's (all of them for a bearer token)."""
    revoked = db.revoke_gui_sessions(
        all_except=principal.session_id or 0, actor=principal.actor
    )
    logger.warning("%s revoked %d other GUI session(s)", principal.actor, len(revoked))
    return {"ok": True, "revoked": revoked}


def _self_email(state: GuiState, principal: Principal) -> str | None:
    """The caller's e-mail when it is trusted for a DB role (OAuth only)."""
    if principal.method is not AuthMethod.OAUTH or not principal.email:
        return None
    email, verified = gui_queries.session_identity(principal.session_id)
    if email is None or not state.settings.email_trusted(verified):
        return None
    return email


@api.get("/api/users")
def list_users(
    request: Request,
    principal: AdminPrincipal,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 100,
    offset: OffsetQuery = 0,
    q: Annotated[str | None, Query(max_length=128)] = None,
) -> dict[str, Any]:
    """DB users; ``q`` searches e-mail and username (``total`` counts them)."""
    text = _query_text(q)
    rows = gui_queries.list_users(q=text, limit=limit, offset=offset)
    self_email = _self_email(_state(request), principal)
    return {
        "items": [gui_queries.user_view(row, self_email=self_email) for row in rows],
        "total": gui_queries.count_users(text),
        "admins": gui_queries.count_admins(),
        "offset": offset,
        "limit": limit,
    }


@api.post("/api/users", status_code=201)
def create_user(body: UserCreateBody, principal: AdminPrincipal) -> dict[str, Any]:
    email = body.email.strip()
    if not _EMAIL_RE.match(email):
        raise HTTPException(400, "Indirizzo e-mail non valido")
    role = _valid_role(body.role)
    username = _query_text(body.username)
    if db.get_user_by_email(email) is not None:
        raise HTTPException(409, "Esiste già un utente con questa e-mail")
    try:
        user_id = db.add_user(username=username, email=email, role=role)
    except ValueError as exc:  # the role is valid: a concurrent duplicate
        raise HTTPException(409, "Esiste già un utente con questa e-mail") from exc
    logger.info("%s created user %s with role %s", principal.actor, email, role)
    user = gui_queries.get_user(user_id)
    if user is None:  # deleted in the meantime
        raise HTTPException(404, "Utente non trovato")
    return user


@api.put("/api/users/{user_id}/role")
def set_user_role(
    user_id: DbIdPath, body: UserRoleBody, request: Request, principal: AdminPrincipal
) -> dict[str, Any]:
    role = _valid_role(body.role)
    _change_user(_state(request), user_id, role)
    logger.info("%s set the role of user %s to %s", principal.actor, user_id, role)
    user = gui_queries.get_user(user_id)
    if user is None:  # deleted in the meantime
        raise HTTPException(404, "Utente non trovato")
    return user


@api.delete("/api/users/{user_id}")
def delete_user(
    user_id: DbIdPath, request: Request, principal: AdminPrincipal
) -> dict[str, Any]:
    _change_user(_state(request), user_id, None)
    logger.info("%s deleted user %s", principal.actor, user_id)
    return {"ok": True, "id": user_id}


# Access control of the bot (src/access.py) -----------------------------------
# Telegram ids: users are positive, groups and channels negative; both stay
# within the 53 bits Telegram guarantees (JSON numbers in the browser).
TG_ID_MAX = 2**53 - 1
TgUserId = Annotated[int, Field(ge=1, le=TG_ID_MAX)]
TgChatId = Annotated[int, Field(ge=-TG_ID_MAX, le=-1)]
TgUserPath = Annotated[int, fastapi.Path(ge=1, le=TG_ID_MAX)]
TgChatPath = Annotated[int, fastapi.Path(ge=-TG_ID_MAX, le=-1)]
AccessStatusQuery = Annotated[str | None, Query(max_length=16)]
DecisionField = Annotated[str, Field(max_length=16)]


class AccessDecisionBody(_Body):
    decision: DecisionField


class AccessUserBody(_Body):
    user_id: TgUserId
    decision: DecisionField = "allow"


class AccessChatBody(_Body):
    chat_id: TgChatId
    decision: DecisionField = "allow"


class AccessAdminBody(_Body):
    user_id: TgUserId
    auto_approve_groups: bool = False


class AccessAdminUpdateBody(_Body):
    auto_approve_groups: bool


class AccessPoliciesBody(_Body):
    private: str | None = Field(default=None, max_length=16)
    groups: str | None = Field(default=None, max_length=16)
    pending_groups: str | None = Field(default=None, max_length=16)


@contextlib.contextmanager
def _access_errors() -> Iterator[None]:
    """``access.AccessError`` -> 400 with its (Italian) text."""
    try:
        yield
    except access.AccessError as exc:
        raise HTTPException(400, str(exc)) from exc


def _empty(value: str | None) -> str | None:
    text = (value or "").strip().lower()
    return text or None


@api.get("/api/access")
def access_overview() -> dict[str, Any]:
    """Policies, counts by status, the pairing code state (never the code)."""
    return {
        "policies": access.policies(),
        "counts": access.counts(),
        "pairing": access.pairing_status(),
        "limits": {
            "request_cooldown_seconds": access.REQUEST_COOLDOWN_SECONDS,
            "notify_limit_per_hour": access.NOTIFY_LIMIT_PER_HOUR,
            "pairing_ttl_seconds": access.PAIRING_TTL_SECONDS,
        },
    }


@api.get("/api/access/requests")
def access_requests() -> dict[str, Any]:
    """The users and the groups waiting for a decision."""
    return access.pending()


@api.get("/api/access/users")
def access_users(
    status: AccessStatusQuery = None,
    admins: bool | None = None,
    q: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=access.MAX_PAGE_SIZE)] = 50,
    offset: OffsetQuery = 0,
) -> dict[str, Any]:
    with _access_errors():
        return access.list_users(
            status=_empty(status), admins=admins, q=q, limit=limit, offset=offset
        )


@api.get("/api/access/chats")
def access_chats(
    status: AccessStatusQuery = None,
    q: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=access.MAX_PAGE_SIZE)] = 50,
    offset: OffsetQuery = 0,
) -> dict[str, Any]:
    with _access_errors():
        return access.list_chats(status=_empty(status), q=q, limit=limit, offset=offset)


@api.post("/api/access/users")
def access_add_user(body: AccessUserBody, principal: AdminPrincipal) -> dict[str, Any]:
    """Authorise (or refuse/block) a user by Telegram id, known or not."""
    with _access_errors():
        result = access.decide_user(body.user_id, body.decision, actor=principal.actor)
    return {"ok": True, **result}


@api.post("/api/access/users/{user_id}/decision")
def access_decide_user(
    user_id: TgUserPath, body: AccessDecisionBody, principal: AdminPrincipal
) -> dict[str, Any]:
    if access.get_user(user_id) is None:
        raise HTTPException(404, "Utente Telegram non trovato")
    with _access_errors():
        result = access.decide_user(user_id, body.decision, actor=principal.actor)
    return {"ok": True, **result}


@api.post("/api/access/chats")
def access_add_chat(body: AccessChatBody, principal: AdminPrincipal) -> dict[str, Any]:
    """Approve (or refuse/block) a group by id, also before the bot is in it."""
    with _access_errors():
        result = access.decide_chat(body.chat_id, body.decision, actor=principal.actor)
    return {"ok": True, **result}


@api.post("/api/access/chats/{chat_id}/decision")
def access_decide_chat(
    chat_id: TgChatPath, body: AccessDecisionBody, principal: AdminPrincipal
) -> dict[str, Any]:
    if access.get_chat(chat_id) is None:
        raise HTTPException(404, "Gruppo non trovato")
    with _access_errors():
        result = access.decide_chat(chat_id, body.decision, actor=principal.actor)
    return {"ok": True, **result}


@api.post("/api/access/admins")
def access_add_admin(
    body: AccessAdminBody, principal: AdminPrincipal
) -> dict[str, Any]:
    """Make a Telegram user an administrator of the bot."""
    with _access_errors():
        user = access.add_admin(
            body.user_id,
            actor=principal.actor,
            source="gui",
            auto_approve_groups=body.auto_approve_groups,
        )
    return {"ok": True, "user": user}


@api.post("/api/access/admins/{user_id}")
def access_update_admin(
    user_id: TgUserPath, body: AccessAdminUpdateBody, principal: AdminPrincipal
) -> dict[str, Any]:
    """Whether the groups this admin adds the bot to need a confirmation."""
    with _access_errors():
        user = access.set_auto_approve(
            user_id, body.auto_approve_groups, actor=principal.actor
        )
    return {"ok": True, "user": user}


@api.post("/api/access/admins/{user_id}/remove")
def access_remove_admin(
    user_id: TgUserPath, principal: AdminPrincipal
) -> dict[str, Any]:
    with _access_errors():
        user = access.remove_admin(user_id, actor=principal.actor)
    return {"ok": True, "user": user}


@api.post("/api/access/policies")
def access_set_policies(
    body: AccessPoliciesBody, principal: AdminPrincipal
) -> dict[str, Any]:
    """Change the policies (``"default"``: back to the configured value)."""
    with _access_errors():
        policies = access.set_policies(
            private=_empty(body.private),
            groups=_empty(body.groups),
            pending_groups=_empty(body.pending_groups),
            actor=principal.actor,
        )
    return {"ok": True, "policies": policies}


@api.post("/api/access/pairing")
def access_create_pairing(principal: AdminPrincipal) -> dict[str, Any]:
    """A one-time code: ``/abbina <code>`` to the bot makes an administrator.

    The code is in this answer only (the database keeps its hash).
    """
    pairing = access.create_pairing(actor=principal.actor)
    return {"ok": True, **pairing, "ttl_seconds": access.PAIRING_TTL_SECONDS}


@api.post("/api/access/pairing/cancel")
def access_cancel_pairing(principal: AdminPrincipal) -> dict[str, Any]:
    return {"ok": True, "cancelled": access.cancel_pairing(actor=principal.actor)}


# ---------------------------------------------------------------------------
# Middleware, errors, lifespan
# ---------------------------------------------------------------------------
class SecurityHeadersMiddleware:
    """CSP and hardening headers on every HTTP response (500s included).

    Cache-Control: ``no-store`` for everything but ``/static/``; static files
    requested with ``?v=<asset version>`` are immutable, the others are
    revalidated (``no-cache``, ETag). HSTS only on HTTPS requests.
    """

    def __init__(self, app: ASGIApp, *, asset_version: str) -> None:
        self.app = app
        self.asset_version = asset_version

    def _cache_control(self, scope: Scope) -> str | None:
        if not str(scope.get("path", "")).startswith("/static/"):
            return "no-store"
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if query.get("v") == [self.asset_version]:
            return CACHE_IMMUTABLE
        return "no-cache"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cache_control = self._cache_control(scope)
        https = scope.get("scheme") == "https"
        static = cache_control != "no-store"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if https:
                    headers.setdefault("Strict-Transport-Security", HSTS)
                if static:
                    headers["Cache-Control"] = cache_control
                else:
                    headers.setdefault("Cache-Control", cache_control)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class GuiApp(FastAPI):
    """FastAPI with :class:`SecurityHeadersMiddleware` outside everything,
    Starlette's ``ServerErrorMiddleware`` included (unhandled 500s get the
    headers too)."""

    def build_middleware_stack(self) -> ASGIApp:
        return StartupErrorMiddleware(
            SecurityHeadersMiddleware(
                super().build_middleware_stack(),
                asset_version=self.state.gui.asset_version,
            ),
            state=self.state.gui,
        )


class GuiStaticFiles(StaticFiles):
    """``/static``: no index.html (the shell is served by ``/``), no dotfiles
    and no source maps."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        parts = PurePosixPath(path.replace("\\", "/")).parts
        if (
            not parts
            or parts[-1] == "index.html"
            or any(part.startswith(".") for part in parts)
            or parts[-1].endswith(".map")
        ):
            raise StarletteHTTPException(status_code=404)
        return await super().get_response(path, scope)


async def _database_error(request: Request, exc: Exception) -> JSONResponse:
    busy = isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()
    logger.warning("Database error on %s %s: %s", request.method, request.url.path, exc)
    detail = "Database occupato: riprova tra poco" if busy else "Errore del database"
    return JSONResponse(
        {"detail": detail}, status_code=503, headers={"Retry-After": "2"}
    )


_TOKEN_QUERY_RE = re.compile(r"(?i)(token=)[^&\s\"']*")


def _redact_tokens(value: Any) -> Any:
    if isinstance(value, str) and "token=" in value.lower():
        return _TOKEN_QUERY_RE.sub(r"\1[REDACTED]", value)
    return value


class _UvicornLogFilter(logging.Filter):
    """Redact ``token=`` query values (old bookmarks and scripts) in every
    string argument; optionally hide the /health probe lines.

    ``uvicorn.access`` logs ``(client, method, path, ...)``; ``uvicorn.error``
    logs WebSocket handshakes as ``'%s - "WebSocket %s" 403'`` with
    ``(client, path)``.
    """

    def __init__(self, *, hide_health: bool) -> None:
        super().__init__()
        self.hide_health = hide_health

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, Mapping):
            record.args = {key: _redact_tokens(value) for key, value in args.items()}
        elif args:
            path = args[2] if len(args) >= 3 else None
            if (
                self.hide_health
                and isinstance(path, str)
                and path.split("?", 1)[0] == "/health"
            ):
                return False
            record.args = tuple(_redact_tokens(arg) for arg in args)
        elif isinstance(record.msg, str):  # no arguments: the text is final
            record.msg = _redact_tokens(record.msg)
        return True


_LOG_FILTERS = {
    "uvicorn.access": _UvicornLogFilter(
        hide_health=not getattr(config, "HEALTH_DEBUG", False)
    ),
    "uvicorn.error": _UvicornLogFilter(hide_health=False),
}


UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def _configure_logging() -> None:
    """Our filters on uvicorn's loggers, and LOG_LEVEL above INFO for them
    too (uvicorn sets them to INFO itself, whatever the root level): with
    LOG_LEVEL=WARNING no access line is written for successful requests."""
    for name, log_filter in _LOG_FILTERS.items():
        uvicorn_logger = logging.getLogger(name)
        if log_filter not in uvicorn_logger.filters:
            uvicorn_logger.addFilter(log_filter)
    level = logging.getLevelNamesMapping().get(
        str(getattr(config, "LOG_LEVEL", "INFO")).upper(), logging.INFO
    )
    if level > logging.INFO:
        for name in UVICORN_LOGGERS:
            target = logging.getLogger(name)
            if target.level < level:
                target.setLevel(level)
    root = logging.getLogger()
    if not root.handlers:  # plain uvicorn: give our loggers a handler
        logging.basicConfig(
            level=getattr(config, "LOG_LEVEL", "INFO"),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )


BACKFILL_STOP_SECONDS = 10.0


def backfill_sites(stop: threading.Event | None = None) -> int:
    """Fill the site of the requests that have none (blocking; run in a thread).

    Requests recorded before schema version 6 have ``site`` NULL; this
    classifies them with ``providers.site_of``. Failures are logged, never
    raised: the backfill is retried at the next start.
    """
    try:
        from . import providers  # yt-dlp's extractor list: loaded only here

        count = db.backfill_sites(
            providers.site_of, should_stop=stop.is_set if stop else None
        )
    except Exception:
        logger.warning("Cannot backfill the site of the requests", exc_info=True)
        return 0
    if count:
        logger.info("Backfilled the site of %d requests", count)
    return count


class GuiStartupError(RuntimeError):
    """The console cannot start; the message says why and what to check.

    Logged as one ERROR line, without a traceback (see
    :class:`StartupErrorMiddleware`)."""


DB_PERMISSION_HINT = (
    "la directory deve essere scrivibile dall'utente uid 1000 (controlla il"
    " volume / fsGroup; su NFS imposta SQLITE_JOURNAL_MODE=delete)"
)
DB_LOCKED_HINT = (
    "un altro processo tiene bloccato il database (un aggiornamento dello schema"
    " ancora in corso?): riavvia la console tra poco"
)


def _database_startup_error(exc: sqlite3.Error | OSError) -> GuiStartupError:
    path = db._db_path()
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        busy = code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    else:  # the message may quote the path, which may contain "locked"
        busy = "locked" in str(exc).replace(path, "").lower()
    hint = DB_LOCKED_HINT if busy else DB_PERMISSION_HINT
    return GuiStartupError(
        f"Impossibile aprire il database REQUESTS_DB={path} ({exc}): {hint}"
    )


def _fail_startup(state: GuiState, error: GuiStartupError) -> GuiStartupError:
    logger.error("%s", error)
    state.startup_error = str(error)
    return error


class StartupErrorMiddleware:
    """A :class:`GuiStartupError` ends the startup with one ERROR line.

    Starlette reports any lifespan error to the server with its traceback,
    which uvicorn logs (three chained tracebacks for a database that cannot
    be opened). Our own startup errors are already logged as one line
    (:func:`_fail_startup`): the server gets an empty message instead, and
    still exits with an error.
    """

    def __init__(self, app: ASGIApp, *, state: GuiState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)
            return

        async def quiet_send(message: Message) -> None:
            if (
                message["type"] == "lifespan.startup.failed"
                and self.state.startup_error is not None
            ):
                message = {"type": message["type"], "message": ""}
            await send(message)

        await self.app(scope, receive, quiet_send)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    state: GuiState = app.state.gui
    state.startup_error = None
    _configure_logging()
    for warning in state.settings.warnings:
        logger.warning("GUI configuration: %s", warning)
    if not state.settings.token_enabled and state.oauth_client is None:
        raise _fail_startup(
            state,
            GuiStartupError(
                "The admin GUI needs ADMIN_TOKEN or a complete OAuth configuration"
                " (OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET and OAUTH_SERVER_METADATA_URL"
                " or OAUTH_AUTHORIZE_URL + OAUTH_TOKEN_URL)"
            ),
        )
    try:
        await db.aio(db.init_db)
    except (sqlite3.OperationalError, OSError) as exc:  # OSError: makedirs
        raise _fail_startup(state, _database_startup_error(exc)) from None
    await state.tailer.start()
    # The site of requests recorded by older versions, in the background:
    # the console is usable meanwhile (their site shows as unknown).
    backfill_stop = threading.Event()
    backfill = asyncio.create_task(asyncio.to_thread(backfill_sites, backfill_stop))
    logger.info(
        "Admin GUI v%s started (token login: %s, OAuth: %s)",
        __version__,
        state.settings.token_enabled,
        state.oauth_client is not None,
    )
    try:
        yield
    finally:
        backfill_stop.set()  # checked between batches
        await asyncio.wait({backfill}, timeout=BACKFILL_STOP_SECONDS)
        await state.tailer.stop()
        state.hub.close_all()


def _asset_version(static_dir: Path | None = None) -> str:
    """Hash of every file under ``static_dir`` (paths and bytes), 12 hex chars."""
    root = static_dir or STATIC_DIR
    digest = hashlib.sha256()
    files = sorted(
        (path.relative_to(root).as_posix(), path)
        for path in root.rglob("*")
        if path.is_file()
    )
    for relative, path in files:
        digest.update(relative.encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:12]


def _view_modules(views_dir: Path | None = None) -> str:
    """Comma-separated stems of ``static/views/*.js`` (the lazily loaded views)."""
    root = views_dir or STATIC_DIR / "views"
    if not root.is_dir():
        return ""
    stems = sorted(path.stem for path in root.glob("*.js") if path.is_file())
    for stem in stems:
        assert _VIEW_STEM_RE.match(stem), f"invalid view module name {stem!r}"
    return ",".join(stems)


def render_index(asset_version: str, views: str) -> str:
    text = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return text.replace(ASSET_VERSION_PLACEHOLDER, asset_version).replace(
        VIEW_MODULES_PLACEHOLDER, views
    )


def create_app(
    settings: AuthSettings | None = None,
    *,
    oauth_registry: Any = None,
    poll_interval: float | None = None,
    ws_recheck_seconds: float = WS_RECHECK_SECONDS,
) -> GuiApp:
    """Build the GUI application (settings default to the environment)."""
    settings = settings or AuthSettings.from_env()
    registry = (
        oauth_registry
        if oauth_registry is not None
        else gui_auth.build_oauth_registry(settings)
    )
    heartbeat = float(getattr(config, "WORKER_HEARTBEAT_SECONDS", 5.0))
    hub = ws_broadcast.Hub()
    tailer = ws_broadcast.EventTailer(
        hub,
        poll_interval=(
            poll_interval
            if poll_interval is not None
            else float(getattr(config, "GUI_DB_POLL_SECONDS", 1.0))
        ),
        status_interval=max(1.0, min(5.0, heartbeat)),
        status_source=gui_queries.load_worker,
        shape_event=gui_queries.event_view,
    )
    asset_version = _asset_version()
    state = GuiState(
        settings=settings,
        oauth=registry,
        hub=hub,
        tailer=tailer,
        limiter=gui_auth.FailureLimiter(),
        index_html=render_index(asset_version, _view_modules()),
        asset_version=asset_version,
        ws_recheck_seconds=ws_recheck_seconds,
        requeue_max_age=float(
            getattr(config, "GUI_REQUEUE_MAX_AGE_SECONDS", DEFAULT_REQUEUE_MAX_AGE)
        ),
    )
    # SecurityHeadersMiddleware wraps the whole stack (GuiApp).
    middleware = [Middleware(gui_auth.CSRFMiddleware, settings=settings)]
    if settings.cookie_secure is None:  # auto: Secure on HTTPS requests
        middleware.append(Middleware(gui_auth.SecureCookieMiddleware))
    middleware.append(
        Middleware(
            SessionMiddleware,
            secret_key=settings.secret_key,
            session_cookie=gui_auth.SESSION_COOKIE_NAME,
            max_age=settings.session_max_age,
            same_site="lax",
            https_only=settings.cookie_secure is True,
        )
    )
    application = GuiApp(
        title="Social media reuploader - Admin GUI",
        version=__version__,
        lifespan=_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        middleware=middleware,
    )
    application.state.gui = state
    application.add_exception_handler(sqlite3.Error, _database_error)
    application.include_router(public)
    application.include_router(api)
    application.mount("/static", GuiStaticFiles(directory=STATIC_DIR), name="static")
    return application


app = create_app()
# The OAuth registry of ``app`` (tests may inject a provider client on it).
oauth = app.state.gui.oauth
