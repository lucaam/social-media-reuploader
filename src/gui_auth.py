"""Authentication and authorization for the admin GUI.

There is exactly one authorization function, :func:`resolve_principal`, used
by every HTTP route, by the WebSocket handshake and by ``/api/me``:

* ``Authorization: Bearer <ADMIN_TOKEN>`` (API clients). Compared in constant
  time; a wrong token is an error (401), never a fallback to the cookie.
  Tokens in query strings are never accepted.
* A server-side session created by ``POST /login`` (admin token) or by the
  OAuth/OIDC callback. The signed cookie only carries a random session id;
  the ``gui_sessions`` table keeps its SHA-256, the identity and the
  lifetime, so logout and revocation (``/api/sessions``) end a session for
  good, even if its cookie was copied. Admin rights are re-derived on every
  request:

  - token sessions store an HMAC fingerprint of the token they were created
    with, so rotating ``ADMIN_TOKEN`` invalidates them;
  - OAuth sessions are admin when one of their (stored) groups is in
    ``OAUTH_ADMIN_GROUPS`` or when their verified e-mail maps to a DB user
    with role ``admin`` (looked up on every request, so demotion works).
    The groups are the ones the provider sent at login: the IdP is not asked
    again, so a group change applies from the next login (or revoke the
    session).
    Verified means ``email_verified`` (or Discord's ``verified``) is true;
    an e-mail without any such claim counts only with
    ``OAUTH_ASSUME_EMAIL_VERIFIED=true`` (providers like GitHub that only
    return verified addresses), one marked unverified never does.

  A session also ends after ``SESSION_IDLE_TIMEOUT_SECONDS`` without
  activity: every HTTP request of the session counts (``last_seen_at``,
  written at most once a minute), the re-checks of an open WebSocket do not,
  so a console left in a background tab is logged out too. The idle session
  is revoked (actor ``gui:idle``) the first time it is seen.

:class:`CSRFMiddleware` checks every HTTP request before routing: the origin
of cookie-authenticated unsafe requests (403), throttling
(:class:`RequestRateLimiter`, 429) and the size of request bodies
(``MAX_REQUEST_BODY``, 413).

Settings are read from the environment by :meth:`AuthSettings.from_env`
(``SECRET_KEY``, ``ADMIN_TOKEN``, ``SESSION_COOKIE_SECURE``,
``SESSION_MAX_AGE_SECONDS``, ``SESSION_IDLE_TIMEOUT_SECONDS``,
``GUI_TRUSTED_ORIGINS`` and the ``OAUTH_*`` variables). Without a usable
``SECRET_KEY`` a random per-process key is used: cookies are never signed
with a public default.

Everything here is synchronous (except the middlewares):
:func:`resolve_principal` and the session functions query the DB, so async
callers run them in a worker thread.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import db

logger = logging.getLogger(__name__)

# The public fallback key of the old GUI: treated exactly like "unset".
LEGACY_DEFAULT_SECRET = "dev-secret-change-me"
MIN_SECRET_KEY_LENGTH = 32
MIN_ADMIN_TOKEN_LENGTH = 16
SESSION_COOKIE_NAME = "smr_session"
# 2: the cookie carries a random id of a server-side session (gui_sessions).
SESSION_VERSION = 2
SESSION_ID_BYTES = 32
DEFAULT_SESSION_MAX_AGE = 12 * 3600
MIN_SESSION_MAX_AGE = 300
MAX_SESSION_MAX_AGE = 7 * 86400
# SESSION_IDLE_TIMEOUT_SECONDS: 0 disables it, otherwise 300..session max age.
DEFAULT_SESSION_IDLE_TIMEOUT = 2 * 3600
MIN_SESSION_IDLE_TIMEOUT = 300
IDLE_ACTOR = "gui:idle"  # revoked_by of the sessions ended for inactivity
# Unsafe requests: bodies above this size are refused (413) before routing.
MAX_REQUEST_BODY = 65536
# Throttling per client address (sliding window): unsafe requests without the
# admin bearer token, and the pages that start / finish an OAuth login.
REQUEST_RATE_WINDOW_SECONDS = 60.0
MAX_UNSAFE_REQUESTS = 120
MAX_LOGIN_PAGE_REQUESTS = 30
# ... and from all addresses together: with a proxy trusted for any address
# ("*"), the client chooses the address the per-address limit sees, and each
# GET /login or /auth may cost a round-trip to the identity provider.
MAX_TOTAL_LOGIN_PAGE_REQUESTS = 300
THROTTLED_PAGES = frozenset({"/login", "/auth"})
OAUTH_REDIRECT_WARNING = (
    "OAUTH_REDIRECT_URI non impostato: l'indirizzo di ritorno è ricavato dagli"
    " header della richiesta; impostalo quando la console è dietro un proxy"
)
DEFAULT_OAUTH_SCOPE = "openid profile email"
DEFAULT_OAUTH_TIMEOUT = 10.0
OAUTH_CLIENT_NAME = "provider"
# Failed admin-token attempts allowed per client address and window.
LOGIN_MAX_FAILURES = 10
LOGIN_FAILURE_WINDOW_SECONDS = 300.0
# ... and from all addresses together: behind a proxy that appends to
# X-Forwarded-For, the client chooses the address the per-address limit sees.
LOGIN_MAX_TOTAL_FAILURES = 100
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Sent by the console on the requests it makes by itself (timer, live-event
# and resync reloads): they are not activity for the idle timeout.
BACKGROUND_HEADER = "X-SMR-Background"

_GROUP_CLAIMS = ("groups", "memberOf", "member_of")
_MAX_CLAIM_LENGTH = 256
_MAX_GROUPS = 200
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-\[\]:]{1,255}$")
_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~\-]+)+$")
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


class AuthMethod(StrEnum):
    BEARER = "bearer"  # Authorization header with ADMIN_TOKEN
    TOKEN = "token"  # session created by POST /login
    OAUTH = "oauth"  # session created by the OAuth/OIDC callback


class AuthError(Exception):
    """Invalid explicit credentials (HTTP 401) or too many attempts (429)."""

    def __init__(
        self, status_code: int, detail: str, *, retry_after: float | None = None
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.retry_after = retry_after

    @property
    def headers(self) -> dict[str, str]:
        if self.retry_after is not None:
            return {"Retry-After": str(max(1, int(self.retry_after + 0.999)))}
        return {"WWW-Authenticate": "Bearer"}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OAuthSettings:
    client_id: str
    client_secret: str
    authorize_url: str | None = None
    token_url: str | None = None
    userinfo_url: str | None = None
    server_metadata_url: str | None = None
    jwks_uri: str | None = None
    issuer: str | None = None
    scope: str = DEFAULT_OAUTH_SCOPE
    redirect_uri: str | None = None
    timeout: float = DEFAULT_OAUTH_TIMEOUT

    def register_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``authlib`` ``OAuth.register``."""
        kwargs: dict[str, Any] = {
            "name": OAUTH_CLIENT_NAME,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            # PKCE (RFC 7636) on top of the client secret: an intercepted
            # authorization code is useless without the session's verifier.
            "client_kwargs": {
                "scope": self.scope,
                "timeout": self.timeout,
                "code_challenge_method": "S256",
            },
        }
        if self.server_metadata_url:
            kwargs["server_metadata_url"] = self.server_metadata_url
        if self.authorize_url:
            kwargs["authorize_url"] = self.authorize_url
        if self.token_url:
            kwargs["access_token_url"] = self.token_url
        # Extra keywords become (initial) server metadata in authlib: they let
        # ID tokens be verified and userinfo be fetched without discovery.
        if self.jwks_uri:
            kwargs["jwks_uri"] = self.jwks_uri
        if self.userinfo_url:
            kwargs["userinfo_endpoint"] = self.userinfo_url
        if self.issuer:
            kwargs["issuer"] = self.issuer
        return kwargs


@dataclass(frozen=True)
class AuthSettings:
    secret_key: str
    secret_key_ephemeral: bool = False
    admin_token: str | None = None
    admin_groups: frozenset[str] = frozenset()  # casefolded
    oauth: OAuthSettings | None = None
    # True/False: always/never mark the session cookie Secure; None ("auto",
    # the default): Secure when the request arrived over HTTPS (behind a
    # proxy, as reported by uvicorn's trusted proxy headers).
    cookie_secure: bool | None = None
    session_max_age: int = DEFAULT_SESSION_MAX_AGE
    # Seconds without activity after which a session ends (0: never).
    session_idle_timeout: float = float(DEFAULT_SESSION_IDLE_TIMEOUT)
    trusted_origins: frozenset[str] = frozenset()  # normalized origins
    # Use OAuth e-mails that come without any verification claim for the DB
    # role (GitHub's /user only returns verified addresses but says nothing).
    assume_email_verified: bool = False
    warnings: tuple[str, ...] = field(default=(), compare=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> AuthSettings:
        env = os.environ if environ is None else environ
        warnings: list[str] = []
        secret, ephemeral = _secret_key(env, warnings)
        admin_token = _env(env, "ADMIN_TOKEN")
        if admin_token and len(admin_token) < MIN_ADMIN_TOKEN_LENGTH:
            warnings.append(
                f"ADMIN_TOKEN is shorter than {MIN_ADMIN_TOKEN_LENGTH} characters;"
                " use a long random value"
            )
        oauth = _oauth_settings(env, warnings)
        if oauth is not None and not oauth.redirect_uri:
            warnings.append(OAUTH_REDIRECT_WARNING)
        max_age = _env_int(
            env,
            "SESSION_MAX_AGE_SECONDS",
            DEFAULT_SESSION_MAX_AGE,
            MIN_SESSION_MAX_AGE,
            MAX_SESSION_MAX_AGE,
            warnings,
        )
        idle_timeout = _idle_timeout(
            _env(env, "SESSION_IDLE_TIMEOUT_SECONDS"), max_age, warnings
        )
        trusted = set(parse_origins(_env(env, "GUI_TRUSTED_ORIGINS"), warnings))
        if oauth and oauth.redirect_uri:
            redirect_origin = origin_of(oauth.redirect_uri)
            if redirect_origin:
                trusted.add(redirect_origin)
        groups = (_env(env, "OAUTH_ADMIN_GROUPS") or "").split(",")
        return cls(
            secret_key=secret,
            secret_key_ephemeral=ephemeral,
            admin_token=admin_token,
            admin_groups=frozenset(g.strip().casefold() for g in groups if g.strip()),
            oauth=oauth,
            cookie_secure=_cookie_secure(env, warnings),
            session_max_age=max_age,
            session_idle_timeout=idle_timeout,
            trusted_origins=frozenset(trusted),
            assume_email_verified=_env_bool(
                env, "OAUTH_ASSUME_EMAIL_VERIFIED", False, warnings
            ),
            warnings=tuple(warnings),
        )

    @property
    def token_enabled(self) -> bool:
        return bool(self.admin_token)

    def email_trusted(self, verified: bool | None) -> bool:
        """May an OAuth e-mail with this verification flag get its DB role?"""
        return verified is True or (verified is None and self.assume_email_verified)


def _env(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _env_bool(
    env: Mapping[str, str], name: str, default: bool, warnings: list[str]
) -> bool:
    value = _env(env, name)
    if value is None:
        return default
    low = value.lower()
    if low in _TRUE_WORDS:
        return True
    if low in _FALSE_WORDS:
        return False
    warnings.append(f"{name}={value!r} is not a boolean; using {default}")
    return default


def _cookie_secure(env: Mapping[str, str], warnings: list[str]) -> bool | None:
    """``SESSION_COOKIE_SECURE``: true, false or auto (default, None)."""
    value = _env(env, "SESSION_COOKIE_SECURE")
    if value is None or value.lower() == "auto":
        return None
    return _env_bool(env, "SESSION_COOKIE_SECURE", False, warnings)


def _env_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
    warnings: list[str],
) -> int:
    value = _env(env, name)
    if value is None:
        return default
    try:
        parsed = int(float(value))
    except ValueError:
        warnings.append(f"{name}={value!r} is not a number; using {default}")
        return default
    clamped = min(max(parsed, minimum), maximum)
    if clamped != parsed:
        warnings.append(
            f"{name}={parsed} is outside {minimum}..{maximum}; using {clamped}"
        )
    return clamped


def _idle_timeout(value: str | None, max_age: int, warnings: list[str]) -> float:
    """``SESSION_IDLE_TIMEOUT_SECONDS``: 0 disables it, other values are
    clamped to ``MIN_SESSION_IDLE_TIMEOUT..max_age``.

    The default (2 h) is silently capped to a shorter session lifetime: an
    idle timeout longer than the session could never apply.
    """
    name = "SESSION_IDLE_TIMEOUT_SECONDS"
    default = min(DEFAULT_SESSION_IDLE_TIMEOUT, max_age)
    if value is None:
        return float(default)
    try:
        seconds = float(value)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds):
        warnings.append(f"{name}={value!r} is not a number; using {default}")
        return float(default)
    if seconds == 0:
        return 0.0
    bounded = min(max(seconds, MIN_SESSION_IDLE_TIMEOUT), max_age)
    clamped = int(bounded)
    if bounded != seconds:
        warnings.append(
            f"{name}={value} is outside {MIN_SESSION_IDLE_TIMEOUT}..{max_age}"
            f" (0 disables it); using {clamped}"
        )
    return float(clamped)


def _secret_key(env: Mapping[str, str], warnings: list[str]) -> tuple[str, bool]:
    secret = _env(env, "SECRET_KEY")
    if secret is None or secret == LEGACY_DEFAULT_SECRET:
        warnings.append(
            "SECRET_KEY is not set (or is the old public default): using a random"
            " per-process key. Sessions do not survive restarts and are not shared"
            " between GUI replicas; set SECRET_KEY to a long random value"
        )
        return secrets.token_urlsafe(48), True
    if len(secret) < MIN_SECRET_KEY_LENGTH:
        warnings.append(
            f"SECRET_KEY is shorter than {MIN_SECRET_KEY_LENGTH} characters;"
            " use a long random value (e.g. `openssl rand -hex 32`)"
        )
    return secret, False


def _oauth_settings(
    env: Mapping[str, str], warnings: list[str]
) -> OAuthSettings | None:
    client_id = _env(env, "OAUTH_CLIENT_ID")
    client_secret = _env(env, "OAUTH_CLIENT_SECRET")
    authorize_url = _env(env, "OAUTH_AUTHORIZE_URL")
    token_url = _env(env, "OAUTH_TOKEN_URL")
    metadata_url = _env(env, "OAUTH_SERVER_METADATA_URL")
    if not any((client_id, client_secret, authorize_url, token_url, metadata_url)):
        return None
    problems = []
    if not (client_id and client_secret):
        problems.append("OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET are both required")
    if not metadata_url and not (authorize_url and token_url):
        problems.append(
            "set OAUTH_SERVER_METADATA_URL, or both OAUTH_AUTHORIZE_URL and"
            " OAUTH_TOKEN_URL"
        )
    if problems or client_id is None or client_secret is None:
        warnings.append("OAuth is disabled: " + "; ".join(problems))
        return None
    redirect_uri = _env(env, "OAUTH_REDIRECT_URI")
    if redirect_uri and origin_of(redirect_uri) is None:
        warnings.append(
            f"OAUTH_REDIRECT_URI={redirect_uri!r} is not an absolute http(s) URL;"
            " ignoring it"
        )
        redirect_uri = None
    scope = _env(env, "OAUTH_SCOPE") or DEFAULT_OAUTH_SCOPE
    jwks_uri = _env(env, "OAUTH_JWKS_URI")
    if "openid" in scope.split() and not metadata_url and not jwks_uri:
        warnings.append(
            "OAUTH_SCOPE contains 'openid' but neither OAUTH_SERVER_METADATA_URL nor"
            " OAUTH_JWKS_URI is set: ID tokens returned by the provider cannot be"
            " verified and such logins will fail"
        )
    timeout_value = _env(env, "OAUTH_TIMEOUT_SECONDS")
    timeout = DEFAULT_OAUTH_TIMEOUT
    if timeout_value is not None:
        try:
            timeout = min(max(float(timeout_value), 1.0), 60.0)
        except ValueError:
            warnings.append(
                f"OAUTH_TIMEOUT_SECONDS={timeout_value!r} is not a number;"
                f" using {DEFAULT_OAUTH_TIMEOUT}"
            )
    return OAuthSettings(
        client_id=client_id,
        client_secret=client_secret,
        authorize_url=authorize_url,
        token_url=token_url,
        userinfo_url=_env(env, "OAUTH_USERINFO_URL"),
        server_metadata_url=metadata_url,
        jwks_uri=jwks_uri,
        issuer=_env(env, "OAUTH_ISSUER"),
        scope=scope,
        redirect_uri=redirect_uri,
        timeout=timeout,
    )


def build_oauth_registry(settings: AuthSettings) -> Any:
    """An authlib ``OAuth`` registry with the provider registered (if any)."""
    from authlib.integrations.starlette_client import OAuth

    registry = OAuth()
    if settings.oauth is not None:
        registry.register(**settings.oauth.register_kwargs())
    return registry


def get_oauth_client(registry: Any) -> Any | None:
    """The registered (or test-injected) OAuth client, or None."""
    client = getattr(registry, OAUTH_CLIENT_NAME, None)
    return client or None


# ---------------------------------------------------------------------------
# Principal
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SessionInfo:
    """The lifetime of a cookie session, as ``/api/me`` reports it."""

    id: int
    created_at: str | None = None
    expires_at: str | None = None
    last_seen_at: str | None = None
    idle_timeout: float = 0.0  # seconds; 0: no idle timeout

    @property
    def idle_expires_at(self) -> str | None:
        """When the session ends unless it is used again (None: never)."""
        deadline = idle_deadline(
            {"last_seen_at": self.last_seen_at, "created_at": self.created_at},
            self.idle_timeout,
        )
        return None if deadline is None else db.iso_from_ts(deadline)

    def public(self) -> dict[str, Any]:
        timeout = self.idle_timeout
        return {
            "id": self.id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "last_seen_at": self.last_seen_at,
            "idle_timeout_seconds": int(timeout) if timeout.is_integer() else timeout,
            "idle_expires_at": self.idle_expires_at,
        }


@dataclass(frozen=True)
class Principal:
    """Who is calling and whether they are an administrator."""

    method: AuthMethod | None = None
    is_admin: bool = False
    subject: str | None = None
    email: str | None = None
    name: str | None = None
    username: str | None = None
    groups: tuple[str, ...] = ()
    role: str | None = None
    session_id: int | None = None  # gui_sessions.id (None: bearer or anonymous)
    session: SessionInfo | None = None  # cookie sessions only

    @property
    def authenticated(self) -> bool:
        return self.method is not None

    @property
    def actor(self) -> str:
        """Short audit label stored with admin actions."""
        if self.method is None:
            return "gui:anonymous"
        if self.method is not AuthMethod.OAUTH:
            return f"gui:{self.method.value}"
        who = self.email or self.username or self.subject or "?"
        return f"gui:oauth:{who}"[:120]

    def public(self) -> dict[str, Any]:
        """JSON for ``/api/me``.

        ``session`` describes the cookie session (null for bearer and
        anonymous callers); ``server_time`` lets the browser correct its clock
        when it shows when the session ends.
        """
        user: dict[str, Any] | None = None
        if self.method is AuthMethod.OAUTH:
            user = {
                "sub": self.subject,
                "email": self.email,
                "name": self.name,
                "username": self.username,
                "groups": list(self.groups),
            }
        elif self.method is not None:
            user = {"name": "Amministratore (token)"}
        cookie_session = self.method in (AuthMethod.TOKEN, AuthMethod.OAUTH)
        return {
            "authenticated": self.authenticated,
            "is_admin": self.is_admin,
            "auth": self.method.value if self.method else None,
            "role": self.role,
            "user": user,
            "session_id": self.session_id,
            "session": (
                self.session.public()
                if cookie_session and self.session is not None
                else None
            ),
            "server_time": db.now_iso(),
        }


ANONYMOUS = Principal()
UserLookup = Callable[[str], Mapping[str, Any] | None]
SessionLookup = Callable[[str], Mapping[str, Any] | None]
SessionTouch = Callable[[int], None]
SessionRevoke = Callable[[int], Any]


def bearer_token(headers: Headers) -> str | None:
    """The token of an ``Authorization: Bearer`` header ("" if empty), else None.

    Other schemes (e.g. Basic added by a proxy) are ignored.
    """
    value = headers.get("authorization")
    if not value:
        return None
    scheme, _, credentials = value.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return credentials.strip()


def uses_bearer(headers: Headers, settings: AuthSettings) -> bool:
    """True when the request authenticates with the admin token header."""
    return settings.token_enabled and bearer_token(headers) is not None


def tokens_match(candidate: str, expected: str) -> bool:
    """Constant-time comparison (any str, even with lone surrogates from JSON).

    Digests of equal length are compared, so the time taken does not depend
    on (or reveal) the length of the expected value either.
    """
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode("utf-8", "surrogatepass")).digest(),
        hashlib.sha256(expected.encode("utf-8", "surrogatepass")).digest(),
    )


def token_fingerprint(settings: AuthSettings) -> str | None:
    """HMAC of the current admin token, stored in token sessions."""
    if not settings.admin_token:
        return None
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        b"smr-admin-token\x00" + settings.admin_token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def client_key(conn: HTTPConnection) -> str:
    return conn.client.host if conn.client else "unknown"


def resolve_principal(
    conn: HTTPConnection,
    settings: AuthSettings,
    *,
    oauth_enabled: bool,
    limiter: FailureLimiter | None = None,
    lookup_user: UserLookup | None = None,
    lookup_session: SessionLookup | None = None,
    touch_session: SessionTouch | None = None,
    revoke_session: SessionRevoke | None = None,
) -> Principal:
    """The one admin check (HTTP routes, WebSocket and ``/api/me``).

    Raises :class:`AuthError` for a wrong/throttled bearer token and lets DB
    errors propagate (they are not "not admin"). Only HTTP requests count as
    session activity, and not those marked :data:`BACKGROUND_HEADER` (the
    console's own automatic reloads): neither they nor the periodic re-checks
    of an open WebSocket may keep an unattended console logged in.
    """
    if settings.token_enabled:
        token = bearer_token(conn.headers)
        if token is not None:
            return _bearer_principal(token, settings, client_key(conn), limiter)
    session = conn.scope.get("session")
    if not isinstance(session, Mapping):
        return ANONYMOUS
    return session_principal(
        session,
        settings,
        oauth_enabled=oauth_enabled,
        lookup_user=lookup_user,
        lookup_session=lookup_session,
        touch_session=touch_session,
        revoke_session=revoke_session,
        record_activity=conn.scope.get("type") == "http"
        and not is_background(conn.headers),
    )


def is_background(headers: Headers) -> bool:
    """A request the console made by itself (see :data:`BACKGROUND_HEADER`)."""
    return (headers.get(BACKGROUND_HEADER) or "").strip() == "1"


def _bearer_principal(
    token: str, settings: AuthSettings, key: str, limiter: FailureLimiter | None
) -> Principal:
    check_admin_token(token, settings, key, limiter, what="admin bearer token")
    return Principal(method=AuthMethod.BEARER, is_admin=True, subject="admin-token")


def check_admin_token(
    token: str | None,
    settings: AuthSettings,
    key: str,
    limiter: FailureLimiter | None,
    *,
    what: str = "admin token",
) -> None:
    """Accept ``token`` or raise :class:`AuthError` (401 wrong, 429 throttled).

    Failed attempts are throttled. A long ``ADMIN_TOKEN`` (at least
    ``MIN_ADMIN_TOKEN_LENGTH`` characters) cannot be guessed, so its owner is
    never locked out by other clients' failures (behind NAT or a Docker bridge
    every client shares one address); a short one keeps "throttled before
    compared", which is what slows down guessing it.
    """
    expected = settings.admin_token or ""
    valid = bool(token) and tokens_match(token or "", expected)
    if valid and len(expected) >= MIN_ADMIN_TOKEN_LENGTH:
        return
    if limiter is not None:
        retry = limiter.retry_after(key)
        if retry is not None:
            raise AuthError(
                429, "Troppi tentativi falliti: riprova più tardi", retry_after=retry
            )
    if not valid:
        if limiter is not None:
            limiter.record_failure(key)
        logger.warning("Rejected an invalid %s from %s", what, key)
        raise AuthError(401, "Token non valido")


def session_principal(
    session: Mapping[str, Any],
    settings: AuthSettings,
    *,
    oauth_enabled: bool,
    lookup_user: UserLookup | None = None,
    lookup_session: SessionLookup | None = None,
    touch_session: SessionTouch | None = None,
    revoke_session: SessionRevoke | None = None,
    record_activity: bool = True,
) -> Principal:
    """Principal of a session cookie: anonymous unless it names an active
    server-side session (not revoked, not expired, not idle for longer than
    ``settings.session_idle_timeout``).

    An idle session is revoked (actor :data:`IDLE_ACTOR`). Otherwise, with
    ``record_activity``, the activity (``last_seen_at``) is written at most
    once a minute.
    """
    record = session_record(session, lookup_session)
    if record is None:
        return ANONYMOUS
    session_id = int(record["id"])
    now = time.time()
    deadline = idle_deadline(record, settings.session_idle_timeout)
    if deadline is not None and now >= deadline:
        _end_idle_session(session_id, settings, revoke_session)
        return ANONYMOUS
    kind = record.get("auth")
    principal = ANONYMOUS
    if kind == AuthMethod.TOKEN.value:
        expected = token_fingerprint(settings)
        stored = record.get("token_fp")
        if expected and isinstance(stored, str) and tokens_match(stored, expected):
            principal = Principal(
                method=AuthMethod.TOKEN,
                is_admin=True,
                subject="admin-token",
                session_id=session_id,
            )
    elif kind == AuthMethod.OAUTH.value and oauth_enabled:
        principal = _oauth_principal(
            record, settings, lookup_user or db.get_user_by_email, session_id
        )
    if not principal.authenticated:
        return principal
    last_seen = _text_or_none(record.get("last_seen_at"))
    if record_activity and _seen_long_ago(last_seen, now):
        # Only then a write: a write transaction per request would compete
        # with the bot for the database lock.
        seen_now = db.iso_from_ts(now)
        if touch_session is None:
            db.touch_gui_session(session_id, now_iso=seen_now)
        else:
            touch_session(session_id)
        last_seen = seen_now
    info = SessionInfo(
        id=session_id,
        created_at=_text_or_none(record.get("created_at")),
        expires_at=_text_or_none(record.get("expires_at")),
        last_seen_at=last_seen,
        idle_timeout=max(0.0, float(settings.session_idle_timeout)),
    )
    return dataclasses.replace(principal, session=info)


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return db.ts_from_iso(value)
    except (ValueError, OverflowError):
        return None


def _seen_long_ago(last_seen: Any, now: float | None = None) -> bool:
    seen = _timestamp(last_seen)
    if seen is None:
        return True
    current = time.time() if now is None else now
    return current - seen >= db.GUI_SESSION_TOUCH_SECONDS


def idle_deadline(record: Mapping[str, Any], idle_timeout: float) -> float | None:
    """Epoch seconds at which a session ends for inactivity (None: never).

    Measured from ``last_seen_at``, or ``created_at`` when it is unset. A row
    with neither (never written by this code) counts as idle already.
    """
    if idle_timeout <= 0:
        return None
    for key in ("last_seen_at", "created_at"):
        seen = _timestamp(record.get(key))
        if seen is not None:
            return seen + idle_timeout
    return 0.0


def _end_idle_session(
    session_id: int, settings: AuthSettings, revoke: SessionRevoke | None
) -> None:
    """Revoke a session found idle; a DB error leaves it for the next request
    (the caller is anonymous either way)."""
    try:
        if revoke is None:
            db.revoke_gui_sessions(session_ids=[session_id], actor=IDLE_ACTOR)
        else:
            revoke(session_id)
    except sqlite3.Error as exc:
        logger.warning("Could not revoke idle GUI session %s: %s", session_id, exc)
        return
    logger.info(
        "GUI session %s ended after %.0f s without activity",
        session_id,
        settings.session_idle_timeout,
    )


def session_record(
    session: Mapping[str, Any], lookup_session: SessionLookup | None = None
) -> Mapping[str, Any] | None:
    """The active server-side session the cookie names, or None."""
    if session.get("v") != SESSION_VERSION:
        return None
    sid = session.get("sid")
    if not isinstance(sid, str) or not sid:
        return None
    return (lookup_session or db.get_gui_session)(session_hash(sid))


def session_hash(sid: str) -> str:
    """What the DB stores for a session id (a leaked DB holds no usable ids)."""
    return hashlib.sha256(sid.encode("utf-8", "surrogatepass")).hexdigest()


def _oauth_principal(
    record: Mapping[str, Any],
    settings: AuthSettings,
    lookup_user: UserLookup,
    session_id: int,
) -> Principal:
    groups = tuple(
        group for group in record.get("groups") or () if isinstance(group, str)
    )
    email = _text(record.get("email"))
    by_group = any(group.casefold() in settings.admin_groups for group in groups)
    role: str | None = None
    verified = record.get("email_verified")
    if not by_group and email and settings.email_trusted(verified):
        user = lookup_user(email)
        role = str(user["role"]) if user and user.get("role") else None
    return Principal(
        method=AuthMethod.OAUTH,
        is_admin=by_group or role == "admin",
        subject=_text(record.get("subject")),
        email=email,
        name=_text(record.get("name")),
        username=_text(record.get("username")),
        groups=groups,
        role=role,
        session_id=session_id,
    )


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def _expires_at(settings: AuthSettings) -> str:
    return db.iso_from_ts(time.time() + settings.session_max_age)


def _set_cookie_session(session: MutableMapping[str, Any], sid: str) -> None:
    """Replace the cookie content (incl. any OAuth state) with the session id."""
    session.clear()
    session.update({"v": SESSION_VERSION, "sid": sid})


def start_token_session(
    session: MutableMapping[str, Any],
    settings: AuthSettings,
    *,
    client: str | None = None,
    user_agent: str | None = None,
) -> int:
    """Create a server-side admin-token session; its id (blocking, DB write)."""
    sid = secrets.token_urlsafe(SESSION_ID_BYTES)
    session_id = db.create_gui_session(
        session_hash(sid),
        auth=AuthMethod.TOKEN.value,
        expires_at=_expires_at(settings),
        subject="admin-token",
        token_fp=token_fingerprint(settings),
        client=client,
        user_agent=user_agent,
    )
    _set_cookie_session(session, sid)
    return session_id


def end_session(session: MutableMapping[str, Any], *, actor: str | None) -> bool:
    """Logout: revoke the server-side session and empty the cookie (blocking).

    True when an active session was revoked.
    """
    sid = session.get("sid") if session.get("v") == SESSION_VERSION else None
    revoked: list[int] = []
    if isinstance(sid, str) and sid:
        revoked = db.revoke_gui_sessions(
            token_hash=session_hash(sid), actor=actor, reason="logout"
        )
    session.clear()
    return bool(revoked)


@dataclass(frozen=True)
class OAuthIdentity:
    subject: str | None
    issuer: str | None
    email: str | None
    email_verified: bool | None
    name: str | None
    username: str | None
    groups: tuple[str, ...]

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any]) -> OAuthIdentity | None:
        """Identity from ID-token/userinfo claims; None without any identifier.

        ``sub`` falls back to ``id`` (GitHub). ``email_verified`` falls back to
        ``verified`` (Discord's userinfo); see
        :meth:`AuthSettings.email_trusted` for when the e-mail gives a DB role.
        """
        subject = _text(claims.get("sub")) or _text(claims.get("id"))
        email = _text(claims.get("email"))
        username = (
            _text(claims.get("preferred_username"))
            or _text(claims.get("login"))
            or _text(claims.get("nickname"))
        )
        if not (subject or email or username):
            return None
        verified = claims.get("email_verified")
        if verified is None:
            verified = claims.get("verified")
        return cls(
            subject=subject,
            issuer=_text(claims.get("iss")),
            email=email,
            email_verified=parse_verified(verified),
            name=_text(claims.get("name")),
            username=username,
            groups=tuple(claim_groups(claims)),
        )

    def admin_groups(self, settings: AuthSettings) -> list[str]:
        """The groups that grant admin (only those are stored)."""
        matched = [g for g in self.groups if g.casefold() in settings.admin_groups]
        return matched[:20]


def start_oauth_session(
    session: MutableMapping[str, Any],
    identity: OAuthIdentity,
    settings: AuthSettings,
    *,
    client: str | None = None,
    user_agent: str | None = None,
) -> int:
    """Create a server-side OAuth session for ``identity``; its id (blocking)."""
    sid = secrets.token_urlsafe(SESSION_ID_BYTES)
    session_id = db.create_gui_session(
        session_hash(sid),
        auth=AuthMethod.OAUTH.value,
        expires_at=_expires_at(settings),
        subject=identity.subject,
        issuer=identity.issuer,
        email=identity.email,
        email_verified=identity.email_verified,
        name=identity.name,
        username=identity.username,
        groups=identity.admin_groups(settings),
        client=client,
        user_agent=user_agent,
    )
    _set_cookie_session(session, sid)
    return session_id


def parse_verified(value: Any) -> bool | None:
    """``email_verified`` claim -> True / False / None (absent)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_WORDS
    return False


def claim_groups(claims: Mapping[str, Any]) -> list[str]:
    raw: Any = None
    for name in _GROUP_CLAIMS:
        raw = claims.get(name)
        if raw:
            break
    if isinstance(raw, str):
        items: Iterable[Any] = raw.split(",")
    elif isinstance(raw, list | tuple):
        items = raw
    else:
        return []
    groups = [str(item).strip() for item in items if isinstance(item, str | int)]
    return [group[:_MAX_CLAIM_LENGTH] for group in groups if group][:_MAX_GROUPS]


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:_MAX_CLAIM_LENGTH] or None


# ---------------------------------------------------------------------------
# Failed-attempt throttling
# ---------------------------------------------------------------------------
class FailureLimiter:
    """Sliding-window counter of failed token attempts per client address,
    plus a budget shared by all addresses (``max_total_failures``).

    The client address can be chosen by the client (proxy headers), so the
    shared budget is what bounds a guessing attack from rotating addresses.
    When it is spent, token logins pause for everyone until the window moves.
    """

    def __init__(
        self,
        *,
        max_failures: int = LOGIN_MAX_FAILURES,
        window_seconds: float = LOGIN_FAILURE_WINDOW_SECONDS,
        max_keys: int = 4096,
        max_total_failures: int = LOGIN_MAX_TOTAL_FAILURES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.max_total_failures = max_total_failures
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()
        self._all_failures: deque[float] = deque()

    def retry_after(self, key: str) -> float | None:
        """Seconds until ``key`` may try again, or None when allowed now."""
        now = self._clock()
        with self._lock:
            waits: list[float] = []
            attempts = self._prune(key, now)
            if attempts is not None and len(attempts) >= self.max_failures:
                waits.append(attempts[0] + self.window_seconds - now)
            spent = self._prune_all(now)
            if spent >= self.max_total_failures:
                oldest_to_expire = self._all_failures[spent - self.max_total_failures]
                waits.append(oldest_to_expire + self.window_seconds - now)
            return max(0.0, *waits) if waits else None

    def record_failure(self, key: str) -> None:
        now = self._clock()
        with self._lock:
            attempts = self._prune(key, now)
            if attempts is None:
                attempts = self._failures[key] = deque()
            attempts.append(now)
            self._failures.move_to_end(key)
            while len(self._failures) > self.max_keys:
                self._failures.popitem(last=False)
            self._prune_all(now)
            self._all_failures.append(now)
            if len(self._all_failures) == self.max_total_failures:
                logger.warning(
                    "%d failed admin-token attempts in %.0f s from all client"
                    " addresses: token logins are paused for everyone (spoofed"
                    " X-Forwarded-For addresses?)",
                    self.max_total_failures,
                    self.window_seconds,
                )

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def _prune(self, key: str, now: float) -> deque[float] | None:
        attempts = self._failures.get(key)
        if attempts is None:
            return None
        while attempts and attempts[0] <= now - self.window_seconds:
            attempts.popleft()
        if not attempts:
            del self._failures[key]
            return None
        return attempts

    def _prune_all(self, now: float) -> int:
        """Drop expired entries of the shared budget; how many remain."""
        while self._all_failures and self._all_failures[0] <= now - self.window_seconds:
            self._all_failures.popleft()
        return len(self._all_failures)


class RequestRateLimiter:
    """Sliding-window limit of requests per client address (in-process).

    Only accepted requests are counted, so a client over the limit may go on
    as soon as its oldest request leaves the window. At most ``max_keys``
    addresses are remembered (least recently seen dropped first), each with
    at most ``max_requests`` timestamps: memory stays bounded whatever the
    clients send.

    ``max_total_requests`` (optional) is a budget shared by all addresses,
    for the pages where a client rotating spoofed addresses must not get an
    unbounded rate; it is left out for the authenticated requests, where one
    noisy client must not lock the others out.
    """

    def __init__(
        self,
        *,
        max_requests: int,
        window_seconds: float = REQUEST_RATE_WINDOW_SECONDS,
        max_keys: int = 4096,
        max_total_requests: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = float(window_seconds)
        self.max_keys = max(1, int(max_keys))
        self.max_total_requests = (
            None if max_total_requests is None else max(1, int(max_total_requests))
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._requests: OrderedDict[str, deque[float]] = OrderedDict()
        self._all: deque[float] = deque()

    def hit(self, key: str) -> float | None:
        """Count a request from ``key``; when it is over the limit (its own
        or the shared one), the seconds until it may try again (the request
        is then not counted)."""
        now = self._clock()
        with self._lock:
            stamps = self._requests.get(key)
            if stamps is None:
                stamps = self._requests[key] = deque(maxlen=self.max_requests)
            while stamps and stamps[0] <= now - self.window_seconds:
                stamps.popleft()
            self._requests.move_to_end(key)
            if len(stamps) >= self.max_requests:
                return max(0.0, stamps[0] + self.window_seconds - now)
            if self.max_total_requests is not None:
                while self._all and self._all[0] <= now - self.window_seconds:
                    self._all.popleft()
                if len(self._all) >= self.max_total_requests:
                    if not stamps:
                        del self._requests[key]
                    return max(0.0, self._all[0] + self.window_seconds - now)
                self._all.append(now)
            stamps.append(now)
            while len(self._requests) > self.max_keys:
                self._requests.popitem(last=False)
            return None

    def shared_budget_spent(self) -> bool:
        """True when the budget shared by all addresses is used up now."""
        if self.max_total_requests is None:
            return False
        now = self._clock()
        with self._lock:
            while self._all and self._all[0] <= now - self.window_seconds:
                self._all.popleft()
            return len(self._all) >= self.max_total_requests

    def __len__(self) -> int:
        """How many client addresses are remembered."""
        with self._lock:
            return len(self._requests)


# ---------------------------------------------------------------------------
# Origins, CSRF and external URLs
# ---------------------------------------------------------------------------
def origin_of(url: str | None) -> str | None:
    """Normalized ``scheme://host[:port]`` of an absolute http(s) URL."""
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS[parts.scheme]:
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{port}"


def parse_origins(raw: str | None, warnings: list[str]) -> list[str]:
    origins: list[str] = []
    for item in (raw or "").split(","):
        if not item.strip():
            continue
        origin = origin_of(item)
        if origin is None:
            warnings.append(
                f"GUI_TRUSTED_ORIGINS entry {item.strip()!r} is not an origin"
            )
        else:
            origins.append(origin)
    return origins


def _host_port(origin: str) -> str:
    return origin.split("://", 1)[1]


def _strip_default_port(netloc: str, scheme: str) -> str:
    netloc = netloc.strip().lower()
    default = _DEFAULT_PORTS.get(scheme)
    suffix = f":{default}"
    if default is not None and netloc.endswith(suffix):
        return netloc[: -len(suffix)]
    return netloc


def _first(value: str | None) -> str | None:
    if not value:
        return None
    first = value.split(",", 1)[0].strip()
    return first or None


def request_hosts(headers: Headers) -> list[str]:
    """Host names the client may legitimately use for this server."""
    hosts = []
    for name in ("host", "x-forwarded-host"):
        value = headers.get(name)
        if value:
            hosts.extend(
                item.strip().lower() for item in value.split(",") if item.strip()
            )
    return hosts


def origin_allowed(headers: Headers, settings: AuthSettings) -> bool:
    """True when a browser request comes from this GUI's own origin.

    ``Sec-Fetch-Site`` is authoritative when present (browsers set it and pages
    cannot forge it); otherwise the ``Origin`` header (or the ``Referer``'s
    origin) must name this host (``Host`` / ``X-Forwarded-Host``) or a
    configured trusted origin. Requests without any of them are refused.
    """
    fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()
    if fetch_site == "same-origin":
        return True
    if fetch_site in ("cross-site", "same-site"):
        return False
    raw_origin = headers.get("origin")
    if raw_origin is None:
        origin = origin_of(headers.get("referer"))
    else:
        origin = origin_of(raw_origin)  # "null" (opaque origin) -> None
    if origin is None:
        return False
    if origin in settings.trusted_origins:
        return True
    scheme = origin.split("://", 1)[0]
    candidate = _host_port(origin)
    return any(
        _strip_default_port(host, scheme) == candidate
        for host in request_hosts(headers)
    )


def route_path(scope: Scope) -> str:
    """The request path without the ASGI ``root_path`` (as Starlette routes it)."""
    path: str = scope.get("path") or ""
    root = scope.get("root_path") or ""
    if root and path.startswith(root):
        if path == root:
            return "/"
        if path[len(root)] == "/":
            return path[len(root) :]
    return path


class CSRFMiddleware:
    """The checks every HTTP request goes through before routing.

    In this order:

    1. Cookie-authenticated unsafe requests that are not same-origin are
       refused (403). Requests authenticated with the admin bearer token are
       exempt: browsers cannot add that header to a cross-site request without
       a CORS preflight, and CORS is not enabled.
    2. Throttling per client address (429 with ``Retry-After``): at most
       ``max_unsafe_requests`` unsafe requests without the bearer token, and
       ``max_page_requests`` ``GET /login`` / ``GET /auth`` (each one may start
       or finish an OAuth login, i.e. call the identity provider), per
       ``window_seconds``. Bearer requests are not limited (scripts), and a
       wrong token is already throttled by :class:`FailureLimiter`; the login
       pages are limited for every caller, a bearer header gives nothing
       there.
    3. The body of an unsafe request (bearer included) may not exceed
       ``max_body`` bytes (413): a larger ``Content-Length`` is refused at
       once, otherwise the body is read up to the cap and replayed to the
       application, so FastAPI never parses an oversized JSON document.

    One instance per application, so the limiters are per application too.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        settings: AuthSettings,
        max_body: int | None = None,
        max_unsafe_requests: int | None = None,
        max_page_requests: int | None = None,
        max_total_page_requests: int | None = None,
        window_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.settings = settings
        self.max_body = MAX_REQUEST_BODY if max_body is None else int(max_body)
        window = (
            REQUEST_RATE_WINDOW_SECONDS
            if window_seconds is None
            else float(window_seconds)
        )
        self.unsafe_limiter = RequestRateLimiter(
            max_requests=(
                MAX_UNSAFE_REQUESTS
                if max_unsafe_requests is None
                else max_unsafe_requests
            ),
            window_seconds=window,
            clock=clock,
        )
        self.page_limiter = RequestRateLimiter(
            max_requests=(
                MAX_LOGIN_PAGE_REQUESTS
                if max_page_requests is None
                else max_page_requests
            ),
            window_seconds=window,
            max_total_requests=(
                MAX_TOTAL_LOGIN_PAGE_REQUESTS
                if max_total_page_requests is None
                else max_total_page_requests
            ),
            clock=clock,
        )
        self._clock = clock
        self._warned_at: dict[str, float] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope["method"]
        if method in SAFE_METHODS:
            login_page = method in ("GET", "HEAD") and (
                route_path(scope) in THROTTLED_PAGES
            )
            if login_page and await self._throttled(
                self.page_limiter, scope, receive, send
            ):
                return
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        bearer = uses_bearer(headers, self.settings)
        if not bearer and not origin_allowed(headers, self.settings):
            logger.warning(
                "Refused a cross-origin %s %s (Origin=%r)",
                method,
                scope.get("path"),
                headers.get("origin"),
            )
            response = JSONResponse(
                {"detail": "Richiesta rifiutata: origine non consentita (CSRF)"},
                status_code=403,
            )
            await response(scope, receive, send)
            return
        if not bearer and await self._throttled(
            self.unsafe_limiter, scope, receive, send
        ):
            return
        replay = await self._read_body(scope, receive, send, headers)
        if replay is not None:
            await self.app(scope, replay, send)

    async def _throttled(
        self,
        limiter: RequestRateLimiter,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> bool:
        """Count the request; answer 429 (and return True) when over the limit."""
        key = client_key(HTTPConnection(scope))
        retry = limiter.hit(key)
        if retry is None:
            return False
        seconds = max(1, math.ceil(retry))
        if limiter.shared_budget_spent():
            self._warn_once(
                "throttle-all",
                "Throttled %s %s: more than %d requests in %.0f s from all client"
                " addresses (spoofed X-Forwarded-For addresses?)",
                scope["method"],
                scope.get("path"),
                limiter.max_total_requests,
                limiter.window_seconds,
            )
        else:
            self._warn_once(
                "throttle",
                "Throttled %s %s from %s: more than %d requests in %.0f s",
                scope["method"],
                scope.get("path"),
                key,
                limiter.max_requests,
                limiter.window_seconds,
            )
        response = JSONResponse(
            {"detail": f"Troppe richieste: riprova tra {seconds} secondi"},
            status_code=429,
            headers={"Retry-After": str(seconds)},
        )
        await response(scope, receive, send)
        return True

    async def _read_body(
        self, scope: Scope, receive: Receive, send: Send, headers: Headers
    ) -> Receive | None:
        """Buffer the body up to the cap; a ``receive`` replaying it, or None
        when the request was answered (413) or the client went away."""
        declared = (headers.get("content-length") or "").strip()
        if declared.isdigit() and int(declared) > self.max_body:
            await self._too_large(scope, receive, send)
            return None
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            if message["type"] != "http.request":
                continue
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
                await self._too_large(scope, receive, send)
                return None
            if chunk:
                chunks.append(chunk)
            if not message.get("more_body", False):
                break
        pending: list[Message] = [
            {"type": "http.request", "body": b"".join(chunks), "more_body": False}
        ]

        async def replay() -> Message:
            if pending:
                return pending.pop()
            return await receive()  # after the body: http.disconnect

        return replay

    async def _too_large(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._warn_once(
            "body",
            "Refused a %s %s from %s: body larger than %d bytes",
            scope["method"],
            scope.get("path"),
            client_key(HTTPConnection(scope)),
            self.max_body,
        )
        response = JSONResponse({"detail": "Richiesta troppo grande"}, status_code=413)
        await response(scope, receive, send)

    def _warn_once(self, kind: str, message: str, *args: Any) -> None:
        """Log a refusal, at most once per window per kind (no log flood)."""
        now = self._clock()
        last = self._warned_at.get(kind)
        if last is not None and now - last < self.unsafe_limiter.window_seconds:
            logger.debug(message, *args)
            return
        self._warned_at[kind] = now
        logger.warning(message, *args)


class SecureCookieMiddleware:
    """``SESSION_COOKIE_SECURE=auto``: mark the session cookie ``Secure`` on
    responses to HTTPS requests.

    ``scope["scheme"]`` is ``https`` for direct TLS and, behind a reverse
    proxy, when uvicorn trusts its ``X-Forwarded-Proto`` (``--proxy-headers``
    with ``--forwarded-allow-ips``): a client cannot fake it.
    """

    def __init__(self, app: ASGIApp, *, cookie_name: str = SESSION_COOKIE_NAME):
        self.app = app
        self.prefix = f"{cookie_name}=".encode("latin-1")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("scheme") != "https":
            await self.app(scope, receive, send)
            return

        async def send_secure(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if (
                        name.lower() == b"set-cookie"
                        and value.startswith(self.prefix)
                        and b"; secure" not in value.lower()
                    ):
                        value = value + b"; secure"
                    headers.append((name, value))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_secure)


def external_base_url(conn: HTTPConnection) -> str:
    """Public base URL of the GUI, honouring reverse-proxy headers.

    Uses ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` / ``X-Forwarded-Prefix``
    (or RFC 7239 ``Forwarded``) when present and well-formed, else the request
    URL. A spoofed value only produces a redirect URI the IdP refuses.
    """
    headers = conn.headers
    forwarded = _parse_forwarded(headers.get("forwarded"))
    scheme = (
        _first(headers.get("x-forwarded-proto")) or forwarded.get("proto") or ""
    ).lower()
    if scheme not in ("http", "https"):
        scheme = conn.url.scheme if conn.url.scheme in ("http", "https") else "http"
    host = (
        _first(headers.get("x-forwarded-host"))
        or forwarded.get("host")
        or headers.get("host")
        or conn.url.netloc
    )
    if not host or not _HOST_RE.match(host):
        host = conn.url.netloc
    host = _strip_default_port(host, scheme)
    prefix = _first(headers.get("x-forwarded-prefix")) or ""
    prefix = prefix.rstrip("/")
    if prefix and not _PREFIX_RE.match(prefix):
        prefix = ""
    return f"{scheme}://{host}{prefix}"


def _parse_forwarded(value: str | None) -> dict[str, str]:
    first = _first(value)
    if not first:
        return {}
    result: dict[str, str] = {}
    for part in first.split(";"):
        key, sep, item = part.partition("=")
        if sep:
            result[key.strip().lower()] = item.strip().strip('"')
    return result
