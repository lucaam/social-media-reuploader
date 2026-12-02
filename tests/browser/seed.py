"""A deterministic database for the browser tests of the admin GUI.

``seed_database()`` fills the database of ``REQUESTS_DB`` (already
initialised) through the public functions of :mod:`src.db`, plus direct
``UPDATE requests SET created_at = ... / processing_* = ...`` statements (in
``db.write()``) that spread the rows over the last 10 days.

What is in it (the view tests rely on this; use the ``Seed`` fields, never
hard-coded ids):

Chats (``Seed.chats``)
    ``private`` = 111 (private), ``group`` = -1001 (group, blocked by the rate
    limiter until now + 30 min), ``channel`` = -1002 (channel).

Requests (``Seed.requests``: role -> id; ``Seed.by_status``: status -> ids;
``Seed.counts``: status -> number). 66 rows:

* ``queued`` x3: ``queued_private`` and ``queued_channel`` are due (created
  5 and 3 minutes ago), ``deferred`` waits until now + 20 min (GROUP);
* ``processing`` x1 (``processing``, GROUP, instagram): the worker heartbeat
  reports it at stage ``downloading``;
* ``sending`` x1 (``sending``, PRIVATE, youtube);
* ``done`` x30 (``done_0`` .. ``done_29``, ``done_0`` the newest): sites
  cycle instagram, tiktok, youtube, reddit and a *legacy* row, each site with
  two extractor keys in turn (``SITE_KEYS``: Instagram / InstagramStory,
  TikTok / TikTokVM, Youtube / YoutubeClip, Reddit); the legacy rows
  (``done_4``, ``done_9``, ...) have provider and site NULL like the rows of
  versions before v0.9.0 and the URLs of ``LEGACY_URLS`` (a vm.tiktok.com
  link, a non-URL, youtu.be, an Instagram share link, example.org, fb.watch);
  media types cycle video, audio, photo, album, None (the legacy rows: done
  without a media type, the "historical" bucket); sizes and durations spread
  so that p50 != p95;
  ``done_0`` .. ``done_9`` were created in the last 24 hours, the others up to
  10 days ago. Special rows: ``done_csv`` (= ``done_3``) has the URL
  ``https://example.com/=cmd`` (CSV formula neutralisation), ``done_xss``
  (= ``done_4``) has the description ``<img src=x onerror=alert(1)>``,
  ``related_a`` (= ``done_5``) shares its normalized URL with
  ``related_b`` (a ``duplicate`` row), both in GROUP;
* ``failed`` x18 (sites as the done rows; ``failed_invalid_request`` has
  no provider): ``failed_<code>`` for each of the 18 error codes that are
  not refusals (failed, unsupported, blocked, auth_required, unavailable,
  geo_blocked, live, too_long, too_large, no_media, timeout,
  conversion_failed, conversion_timeout, interrupted,
  interrupted_while_sending, send_failed, forbidden, invalid_request), each
  with an ``error_message``; ``failed_invalid_request`` has the URL
  ``javascript:alert(1)`` (must render as text); ``failed_timeout`` was
  requeued by ``gui:token`` and failed again (``requeued_then_failed``);
* ``rate_limited`` x5 (``rate_limited_0`` .. ``_4``; GROUP; codes
  rate_limited x4 and pending_cap for ``rate_limited_4``), all in the last 24
  hours;
* ``duplicate`` x3 (``duplicate_0`` .. ``_2``, code duplicate;
  ``duplicate_0`` = ``related_b``);
* ``cancelled`` x2 (``cancelled_a``, ``cancelled_b``): cancelled together by
  ``gui:token`` with ``db.cancel_requests`` (one ``queue_cleared`` event with
  ``"selection": true``);
* ``aborted`` x1 (``aborted``, code interrupted); ``pending`` x1
  (``pending``, the legacy status); both without provider and site.

Every row with a provider gets the site the bot stores
(``providers.site_of``); the rows without one are left NULL and then filled
by ``db.backfill_sites`` (what the bot and the console do at startup), so
``done_9`` and ``failed_invalid_request`` are "not recognised" ("") and the
others get the site of their URL (``Seed.backfilled`` rows in total).

Backends (``db.set_backend``, the method that served the request): the done
rows with a provider get ``SITE_BACKENDS`` of their site in turn (TikTok
alternates tiktok_player / yt-dlp, Instagram yt-dlp / instagram_page, the
others yt-dlp), ``failed_geo_blocked`` (Instagram) instagram_embed; the legacy
rows and the other failures have none. Every request was created and
processed by this version (``created_version`` / ``processed_version``).

Every transition left its ``request_events`` history; ``done_0`` also has
an extra ``request_events`` row ``note``.

Worker (``Seed.worker``: the heartbeat payload): state ``running``, 2
workers, ``running`` = the processing request at stage ``downloading``,
rate limits ``[[5, 600], [20, 86400]]``, max 10 pending per chat, duplicate
window 5400 s, ``heartbeat_seconds`` 3600 (it stays online for the whole
test).

Users (``Seed.users``): ``admin`` = admin@example.com (role admin), ``user`` =
user@example.com (role user).

Sessions (``Seed.sessions``): ``anna`` = an active OAuth session of
anna@example.com (name "Anna Rossi", groups ["staff"], client 10.0.0.5, a
Firefox on Linux user agent); ``revoked`` = an OAuth session of
bob@example.com revoked by ``gui:token``. The browser's own token session is
created later by the login.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src import __version__, db, providers

PRIVATE = 111
GROUP = -1001
CHANNEL = -1002
CHAT_TYPES = {PRIVATE: "private", GROUP: "group", CHANNEL: "channel"}
# extractor keys of one site, used in turn; None = a legacy row (no provider)
SITE_KEYS: tuple[tuple[str, ...] | None, ...] = (
    ("Instagram", "InstagramStory"),
    ("TikTok", "TikTokVM"),
    ("Youtube", "YoutubeClip"),
    ("Reddit",),
    None,
)
LEGACY_URLS = (
    "https://vm.tiktok.com/ZMseed{n}/",
    "link-non-valido-{n}",
    "https://youtu.be/seedLegacy{n}",
    "https://www.instagram.com/share/reel/seed{n}/",
    "https://example.org/site/{n}",
    "https://fb.watch/seed{n}/",
)
MEDIA_TYPES = ("video", "audio", "photo", "album", None)
# backends of the done rows, by site, in turn (fallback contract)
SITE_BACKENDS: dict[str, tuple[str, ...]] = {
    "tiktok": ("tiktok_player", "yt-dlp"),
    "instagram": ("yt-dlp", "instagram_page"),
}
FAILED_CODES = (
    "failed",
    "unsupported",
    "blocked",
    "auth_required",
    "unavailable",
    "geo_blocked",
    "live",
    "too_long",
    "too_large",
    "no_media",
    "timeout",
    "conversion_failed",
    "conversion_timeout",
    "interrupted",
    "interrupted_while_sending",
    "send_failed",
    "forbidden",
    "invalid_request",
)
FIREFOX_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"
XSS_DESCRIPTION = "<img src=x onerror=alert(1)>"
JS_URL = "javascript:alert(1)"
CSV_URL = "https://example.com/=cmd"
RELATED_URL = "https://www.instagram.com/p/related-post/"


@dataclass(frozen=True)
class Seed:
    """Ids of everything :func:`seed_database` created, by role."""

    now: datetime
    chats: dict[str, int]
    requests: dict[str, int]
    by_status: dict[str, list[int]]
    counts: dict[str, int]
    users: dict[str, int]
    sessions: dict[str, int]
    worker: dict[str, Any] = field(default_factory=dict)
    backfilled: int = 0


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def _place(
    request_id: int,
    created: datetime,
    *,
    duration: float | None = None,
    started: datetime | None = None,
) -> None:
    """Move a row in time (created_at, updated_at and processing_*)."""
    values: dict[str, Any] = {"created_at": _iso(created), "updated_at": _iso(created)}
    if duration is not None:
        begin = started or created + timedelta(seconds=2)
        values.update(
            processing_started_at=_iso(begin),
            processing_finished_at=_iso(begin + timedelta(seconds=duration)),
            processing_duration_seconds=float(duration),
            updated_at=_iso(begin + timedelta(seconds=duration)),
        )
    elif started is not None:
        values["processing_started_at"] = _iso(started)
    sets = ", ".join(f"{column} = ?" for column in values)
    with db.write() as conn:
        conn.execute(
            f"UPDATE requests SET {sets} WHERE id = ?", (*values.values(), request_id)
        )


def _key(n: int) -> str | None:
    """Extractor key of the n-th done/failed row (None: a legacy row)."""
    keys = SITE_KEYS[n % len(SITE_KEYS)]
    return None if keys is None else keys[(n // len(SITE_KEYS)) % len(keys)]


def _site(provider: str | None, url: str) -> str | None:
    """The site the bot stores with a request (None for the legacy rows)."""
    return providers.site_of(provider, url) if provider else None


def seed_database(now: datetime | None = None) -> Seed:
    """Fill the (initialised, empty) database; see the module docstring."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    requests: dict[str, int] = {}
    by_status: dict[str, list[int]] = {}

    def remember(role: str, request_id: int, status: str) -> int:
        requests[role] = request_id
        by_status.setdefault(status, []).append(request_id)
        return request_id

    # cancelled x2 (first, so that cancelling them touches nothing else)
    cancelled = [
        db.create_request(
            CHANNEL,
            f"https://www.tiktok.com/@seed/video/{n}",
            provider="TikTok",
            site="tiktok",
            chat_type="channel",
            user_id=7001,
        )
        for n in (1, 2)
    ]
    assert db.cancel_requests(cancelled, actor="gui:token") == cancelled
    for role, request_id, hours in zip(
        ("cancelled_a", "cancelled_b"), cancelled, (30, 50), strict=True
    ):
        remember(role, request_id, "cancelled")
        _place(request_id, current - timedelta(hours=hours))

    # done x30
    for n in range(30):
        chat = (PRIVATE, GROUP, CHANNEL)[n % 3]
        provider = _key(n)
        if provider is None:
            url = LEGACY_URLS[(n // 5) % len(LEGACY_URLS)].format(n=n)
        else:
            url = f"https://example.org/{provider.lower()}/{n}"
        normalized = url
        description = f"Contenuto di prova {n}"
        if n == 3:
            url = normalized = CSV_URL
        if n == 4:
            description = XSS_DESCRIPTION
        if n == 5:
            chat, url, normalized, provider = (
                GROUP,
                RELATED_URL,
                RELATED_URL,
                "Instagram",
            )
        request_id = db.create_request(
            chat,
            url,
            normalized_url=normalized,
            provider=provider,
            site=_site(provider, url),
            chat_type=CHAT_TYPES[chat],
            user_id=5000 + n,
            description=description,
            original_message_id=100 + n,
        )
        assert db.claim_request(request_id)
        original = (n + 1) * 1_300_000
        final = original if n % 4 == 0 else int(original * 0.62)
        assert db.mark_done(
            request_id,
            sent_message_id=900 + n,
            media_type=None if provider is None else MEDIA_TYPES[n % 5],
            original_size=original,
            final_size=final,
            compressed=final < original,
        )
        if provider is not None:
            backends = SITE_BACKENDS.get(_site(provider, url) or "", ("yt-dlp",))
            assert db.set_backend(request_id, backends[(n // 5) % len(backends)])
        hours = 1 + n * 2 if n < 10 else 24 + (n - 9) * 10
        duration = (3, 6, 9, 14, 20, 28, 41, 65, 130, 420)[n % 10]
        _place(request_id, current - timedelta(hours=hours), duration=duration)
        remember(f"done_{n}", request_id, "done")
    requests["done_csv"] = requests["done_3"]
    requests["done_xss"] = requests["done_4"]
    requests["related_a"] = requests["done_5"]
    db.add_request_event(requests["done_0"], "note", "controllato a mano")

    # failed x18 (one per error code that is not a refusal)
    for n, code in enumerate(FAILED_CODES):
        chat = (GROUP, PRIVATE, CHANNEL)[n % 3]
        provider = None if code == "invalid_request" else _key(n)
        url = JS_URL if code == "invalid_request" else f"https://example.net/f/{code}"
        request_id = db.create_request(
            chat,
            url,
            normalized_url=None if code == "invalid_request" else url,
            provider=provider,
            site=_site(provider, url),
            chat_type=CHAT_TYPES[chat],
            user_id=6000 + n,
        )
        assert db.claim_request(request_id)
        assert db.mark_failed(
            request_id,
            error_code=code,
            error_message=f"ERROR: [{(provider or 'generic').lower()}] {code}: dettagli tecnici",
        )
        if code == "geo_blocked":  # an Instagram failure
            assert db.set_backend(request_id, "instagram_embed")
        if code == "timeout":  # requeued by an admin, then failed again
            assert db.requeue_requests([request_id], actor="gui:token") == [request_id]
            assert db.claim_request(request_id)
            assert db.mark_failed(
                request_id, error_code=code, error_message="Read timed out (again)"
            )
            requests["requeued_then_failed"] = request_id
        hours = 2 + n * 3 if n < 8 else 30 + n * 6
        _place(request_id, current - timedelta(hours=hours), duration=5 + n)
        remember(f"failed_{code}", request_id, "failed")

    # rate_limited x5 and duplicate x3 (refusals: no processing)
    for n in range(5):
        code = "pending_cap" if n == 4 else "rate_limited"
        url = f"https://www.youtube.com/watch?v=limited{n}"
        request_id = db.create_request(
            GROUP,
            url,
            status="rate_limited",
            normalized_url=url,
            provider="Youtube",
            site="youtube",
            chat_type="group",
            user_id=7100 + n,
            error_code=code,
            error_message="Troppi link in poco tempo",
        )
        _place(request_id, current - timedelta(minutes=20 + n * 90))
        remember(f"rate_limited_{n}", request_id, "rate_limited")
    for n in range(3):
        url = RELATED_URL if n == 0 else f"https://www.reddit.com/r/seed/{n}"
        chat = GROUP if n == 0 else PRIVATE
        request_id = db.create_request(
            chat,
            url,
            status="duplicate",
            normalized_url=url,
            provider="Instagram" if n == 0 else "Reddit",
            site="instagram" if n == 0 else "reddit",
            chat_type=CHAT_TYPES[chat],
            user_id=7200 + n,
            error_code="duplicate",
        )
        _place(request_id, current - timedelta(hours=3 + n * 20))
        remember(f"duplicate_{n}", request_id, "duplicate")
    requests["related_b"] = requests["duplicate_0"]

    # aborted and pending (legacy) rows
    request_id = db.create_request(
        PRIVATE,
        "https://example.com/aborted",
        status="aborted",
        chat_type="private",
        error_code="interrupted",
    )
    _place(request_id, current - timedelta(days=4))
    remember("aborted", request_id, "aborted")
    request_id = db.create_request(
        CHANNEL, "https://example.com/legacy", status="pending", chat_type="channel"
    )
    _place(request_id, current - timedelta(days=9))
    remember("pending", request_id, "pending")

    # active rows: processing, sending, queued x2, deferred
    processing = db.create_request(
        GROUP,
        "https://www.instagram.com/reel/processing/",
        provider="Instagram",
        site="instagram",
        chat_type="group",
        user_id=8001,
    )
    assert db.claim_request(processing)
    _place(
        processing,
        current - timedelta(minutes=2),
        started=current - timedelta(minutes=1),
    )
    remember("processing", processing, "processing")
    sending = db.create_request(
        PRIVATE,
        "https://youtu.be/sending",
        provider="Youtube",
        site="youtube",
        chat_type="private",
        user_id=8002,
    )
    assert db.claim_request(sending)
    assert db.mark_sending(sending)
    _place(
        sending, current - timedelta(minutes=4), started=current - timedelta(minutes=3)
    )
    remember("sending", sending, "sending")
    for role, chat, minutes in (
        ("queued_private", PRIVATE, 5),
        ("queued_channel", CHANNEL, 3),
    ):
        request_id = db.create_request(
            chat,
            f"https://www.tiktok.com/@seed/video/q{minutes}",
            provider="TikTokVM" if minutes == 5 else "TikTok",
            site="tiktok",
            chat_type=CHAT_TYPES[chat],
            user_id=8100 + minutes,
        )
        _place(request_id, current - timedelta(minutes=minutes))
        remember(role, request_id, "queued")
    deferred = db.create_request(
        GROUP,
        "https://www.youtube.com/watch?v=deferred",
        provider="Youtube",
        site="youtube",
        chat_type="group",
        user_id=8200,
        not_before=_iso(current + timedelta(minutes=20)),
    )
    _place(deferred, current - timedelta(minutes=1))
    remember("deferred", deferred, "queued")

    # the legacy rows get their site as at the startup of the bot / console
    backfilled = db.backfill_sites(providers.site_of)

    # the group is blocked by the rate limiter
    db.set_chat_blocked_until(GROUP, _iso(current + timedelta(minutes=30)))

    worker = {
        "pid": 4242,
        "version": __version__,
        "started_at": time.time() - 3600,
        "state": "running",
        "mode": "polling",
        "workers": 2,
        "running": [
            {
                "request_id": processing,
                "chat_id": GROUP,
                "url": "https://www.instagram.com/reel/processing/",
                "stage": "downloading",
                "started_at": time.time() - 60,
            }
        ],
        "queued": 2,
        "deferred": 1,
        "rate_limits": [[5, 600], [20, 86400]],
        "rate_limit_max_defer_seconds": 3600,
        "max_pending_per_chat": 10,
        "duplicate_window_seconds": 5400,
        "max_attempts": 3,
        "poll_seconds": 1.0,
        "heartbeat_seconds": 3600.0,
    }
    db.set_worker_status(worker)

    users = {
        "admin": db.add_user(username="admin", email="admin@example.com", role="admin"),
        "user": db.add_user(username="utente", email="user@example.com", role="user"),
    }

    expires = _iso(current + timedelta(days=1))
    sessions = {
        "anna": db.create_gui_session(
            hashlib.sha256(b"seed-session-anna").hexdigest(),
            auth="oauth",
            expires_at=expires,
            subject="anna",
            email="anna@example.com",
            email_verified=True,
            name="Anna Rossi",
            groups=["staff"],
            client="10.0.0.5",
            user_agent=FIREFOX_UA,
        ),
        "revoked": db.create_gui_session(
            hashlib.sha256(b"seed-session-bob").hexdigest(),
            auth="oauth",
            expires_at=expires,
            subject="bob",
            email="bob@example.com",
            email_verified=True,
            name="Bob",
            client="10.0.0.6",
            user_agent=FIREFOX_UA,
        ),
    }
    db.revoke_gui_sessions(session_ids=[sessions["revoked"]], actor="gui:token")

    counts = {status: len(ids) for status, ids in by_status.items()}
    return Seed(
        now=current,
        chats={"private": PRIVATE, "group": GROUP, "channel": CHANNEL},
        requests=requests,
        by_status=by_status,
        counts=counts,
        users=users,
        sessions=sessions,
        worker=worker,
        backfilled=backfilled,
    )
