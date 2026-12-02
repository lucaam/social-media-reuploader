"""Read model of the admin GUI: read-only queries and JSON shaping.

Everything the GUI displays comes from the shared SQLite database: the public
:mod:`src.db` functions plus the read-only SQL below (always through
``with db.connect() as conn``). Nothing here writes. All functions are
synchronous; the GUI calls them from FastAPI's threadpool.

Every timestamp returned is ISO 8601 with an explicit UTC offset (see
:func:`iso`), so browsers parse it correctly in any time zone.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

from . import config, db

logger = logging.getLogger(__name__)

REFUSED_STATUSES: tuple[str, ...] = (db.Status.RATE_LIMITED, db.Status.DUPLICATE)
RETRYABLE_STATUSES: tuple[str, ...] = (db.Status.FAILED, db.Status.RATE_LIMITED)
ONLINE_FACTOR = 3.0  # heartbeat older than ~3 intervals = worker offline
MIN_STALE_SECONDS = 10.0
MAX_TEXT = 300
MAX_RAW = 2000
_DURATION_BUCKETS: tuple[tuple[float | None, str], ...] = (
    (5, "< 5 s"),
    (15, "5-15 s"),
    (30, "15-30 s"),
    (60, "30-60 s"),
    (120, "1-2 min"),
    (300, "2-5 min"),
    (None, "≥ 5 min"),
)


# ---------------------------------------------------------------------------
# Shaping helpers
# ---------------------------------------------------------------------------
def iso(value: Any) -> str | None:
    """Canonical UTC ISO 8601 string (``+00:00``) for a timestamp value.

    Accepts ISO strings (naive = UTC, ``Z`` or any offset) and epoch seconds.
    Unparseable strings are returned unchanged; anything else gives None.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        if not math.isfinite(value):
            return None
        try:
            return db.iso_from_ts(float(value))
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")
    except OverflowError:  # an offset that moves it out of the datetime range
        return value


def _iso_from_dt(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _clip(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[: limit - 1] + "…"
    return value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _int(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


@lru_cache(maxsize=512)
def provider_name(key: str | None) -> str | None:
    """Display name of a provider key ("Youtube" -> "YouTube")."""
    if not key:
        return None
    try:
        from . import providers

        return providers.provider_display_name(key) or key
    except Exception:  # display only: never break a page for a name
        logger.warning("Cannot resolve the display name of %r", key, exc_info=True)
        return key


@lru_cache(maxsize=512)
def site_name(site: str | None) -> str | None:
    """Display name of a site ("tiktok" -> "TikTok"); None when unknown."""
    if not site:
        return None
    try:
        from . import providers

        return providers.site_display_name(site) or site
    except Exception:  # display only: never break a page for a name
        logger.warning("Cannot resolve the display name of %r", site, exc_info=True)
        return site


def request_view(
    row: Mapping[str, Any], *, now_iso: str | None = None, detail: bool = False
) -> dict[str, Any]:
    """JSON shape of one ``requests`` row."""
    status = row.get("status")
    not_before = iso(row.get("not_before"))
    compressed = row.get("compressed")
    limit = 20000 if detail else MAX_TEXT
    return {
        "id": row.get("id"),
        "chat_id": row.get("chat_id"),
        "chat_type": row.get("chat_type"),
        "user_id": row.get("user_id"),
        "url": row.get("url"),
        "normalized_url": row.get("normalized_url"),
        "provider": row.get("provider"),
        "provider_name": provider_name(row.get("provider")),
        "site": row.get("site"),
        "site_name": site_name(row.get("site")),
        "status": status,
        "deferred": bool(
            status == db.Status.QUEUED
            and not_before
            and now_iso is not None
            and not_before > now_iso
        ),
        "created_at": iso(row.get("created_at")),
        "updated_at": iso(row.get("updated_at")),
        "not_before": not_before,
        "attempts": row.get("attempts"),
        "error_code": row.get("error_code"),
        "error_message": _clip(row.get("error_message"), limit),
        "original_message_id": row.get("original_message_id"),
        "sent_message_id": row.get("sent_message_id"),
        "media_type": row.get("media_type"),
        "original_size": row.get("original_size"),
        "final_size": row.get("final_size"),
        "compressed": None if compressed is None else bool(compressed),
        "processing_started_at": iso(row.get("processing_started_at")),
        "processing_finished_at": iso(row.get("processing_finished_at")),
        "processing_duration_seconds": row.get("processing_duration_seconds"),
        "description": _clip(row.get("description"), limit),
        "requeueable": status in db.REQUEUEABLE_STATUSES,
        "cancellable": status == db.Status.QUEUED,
    }


def request_event_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """JSON shape of one ``request_events`` row."""
    return {
        "id": row.get("id"),
        "type": row.get("event_type"),
        "details": row.get("details"),
        "duration_seconds": row.get("duration_seconds"),
        "created_at": iso(row.get("created_at")),
    }


def user_view(
    row: Mapping[str, Any], *, self_email: str | None = None
) -> dict[str, Any]:
    """A ``users`` row; ``self_email`` (the caller's trusted e-mail) sets
    ``is_self``."""
    email = row.get("email")
    return {
        "id": row.get("id"),
        "username": row.get("username"),
        "email": email,
        "role": row.get("role"),
        "created_at": iso(row.get("created_at")),
        "is_self": bool(
            self_email
            and isinstance(email, str)
            and email.casefold() == self_email.casefold()
        ),
    }


def session_view(
    row: Mapping[str, Any],
    *,
    current_id: int | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """An admin GUI session (``db.list_gui_sessions`` row) for the browser."""
    who = row.get("email") or row.get("username") or row.get("subject")
    if row.get("auth") == "token":
        who = "Token amministratore"
    return {
        "id": row.get("id"),
        "auth": row.get("auth"),
        "who": who,
        "name": row.get("name"),
        "groups": list(row.get("groups") or ()),
        "client": row.get("client"),
        "user_agent": row.get("user_agent"),
        "created_at": iso(row.get("created_at")),
        "last_seen_at": iso(row.get("last_seen_at")),
        "expires_at": iso(row.get("expires_at")),
        "current": current_id is not None and row.get("id") == current_id,
        "revoked_at": iso(row.get("revoked_at")),
        "revoked_by": row.get("revoked_by"),
        "ended": _session_ended(row, now_iso or db.now_iso()),
    }


def _session_ended(row: Mapping[str, Any], now_iso: str) -> bool:
    if row.get("revoked_at"):
        return True
    expires = iso(row.get("expires_at"))
    return bool(expires) and expires <= now_iso


def event_view(event: Mapping[str, Any]) -> dict[str, Any]:
    """An event-log item (as from ``db.list_events_after``) for the browser."""
    view = {key: _clip(value, MAX_RAW) for key, value in event.items()}
    view["created_at"] = iso(event.get("created_at"))
    return view


def decode_event_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """``updates`` row -> ``{"id", "created_at", "type", ...payload}``.

    Same shape as ``db.list_events_after``: ``id``/``created_at`` are the
    row's own; rows that are not JSON events are ``update_created`` + raw.
    """
    raw = row["raw"]
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("type"), str):
        event: dict[str, Any] = {
            "id": row["id"],
            "created_at": row["created_at"],
            "type": payload["type"],
        }
        event.update(
            (key, value)
            for key, value in payload.items()
            if key not in ("id", "created_at", "type")
        )
    else:
        event = {
            "id": row["id"],
            "created_at": row["created_at"],
            "type": db.EventType.UPDATE_CREATED.value,
            "raw": raw,
        }
    return event_view(event)


# ---------------------------------------------------------------------------
# Worker heartbeat
# ---------------------------------------------------------------------------
def heartbeat_interval(status: Mapping[str, Any] | None) -> float:
    reported = _number(status.get("heartbeat_seconds")) if status else None
    if reported and reported > 0:
        return reported
    return float(getattr(config, "WORKER_HEARTBEAT_SECONDS", 5.0))


def _rate_limits(value: Any) -> list[dict[str, int]] | None:
    if not isinstance(value, list | tuple):
        return None
    limits = []
    for item in value:
        if isinstance(item, Mapping):
            count = _int(item.get("count"))
            seconds = _int(item.get("seconds", item.get("window")))
        elif isinstance(item, list | tuple) and len(item) == 2:
            count, seconds = _int(item[0]), _int(item[1])
        else:
            continue
        if count and seconds:
            limits.append({"count": count, "seconds": seconds})
    return limits


def _running_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, Mapping):
        return None
    return {
        "request_id": _int(item.get("request_id")),
        "chat_id": _int(item.get("chat_id")),
        "url": item.get("url") if isinstance(item.get("url"), str) else None,
        "stage": item.get("stage") if isinstance(item.get("stage"), str) else None,
        "started_at": iso(item.get("started_at")),
    }


def worker_summary(status: Mapping[str, Any] | None) -> dict[str, Any]:
    """Worker liveness from ``db.get_worker_status()``.

    ``state`` is ``unknown`` (never seen: is the DB shared with the bot?),
    ``online``, ``offline`` (heartbeat older than ~3 intervals) or
    ``stopped`` (the worker said so).
    """
    stale_after = max(ONLINE_FACTOR * heartbeat_interval(status), MIN_STALE_SECONDS)
    if status is None:
        return {
            "state": "unknown",
            "online": False,
            "heartbeat_at": None,
            "age_seconds": None,
            "stale_after_seconds": stale_after,
            "running": [],
            "limits": None,
            "reported_state": None,
            "max_attempts": None,
            "poll_seconds": None,
        }
    age = _number(status.get("age_seconds"))
    reported = str(status.get("state") or "").lower()
    online = age is not None and age <= stale_after and reported not in ("stopped",)
    state = "online" if online else ("stopped" if reported == "stopped" else "offline")
    running = [
        view
        for view in map(_running_item, status.get("running") or ())
        if view is not None
    ]
    limits = None
    rate_limits = _rate_limits(status.get("rate_limits"))
    if rate_limits is not None:
        limits = {
            "rate_limits": rate_limits,
            "max_pending_per_chat": _int(status.get("max_pending_per_chat")),
            "duplicate_window_seconds": _int(status.get("duplicate_window_seconds")),
            "max_defer_seconds": _int(status.get("rate_limit_max_defer_seconds")),
        }
    return {
        "state": state,
        "online": online,
        "heartbeat_at": iso(status.get("heartbeat_at")),
        "age_seconds": None if age is None else round(age, 1),
        "stale_after_seconds": stale_after,
        "pid": _int(status.get("pid")),
        "version": _clip(status.get("version"), 64),
        "started_at": iso(status.get("started_at")),
        "mode": _clip(status.get("mode"), 32),
        "workers": _int(status.get("workers")),
        "queued": _int(status.get("queued")),
        "deferred": _int(status.get("deferred")),
        "running": running,
        "limits": limits,
        # what the worker itself says ("running", "stopping", "stopped")
        "reported_state": (
            _clip(status.get("state"), 32)
            if isinstance(status.get("state"), str)
            else None
        ),
        "max_attempts": _int(status.get("max_attempts")),
        "poll_seconds": _number(status.get("poll_seconds")),
    }


def effective_limits(worker: Mapping[str, Any]) -> dict[str, Any]:
    """Limits reported by the worker (last heartbeat), else this process's config."""
    if worker.get("limits"):
        limits = dict(worker["limits"])
        limits["source"] = "worker" if worker.get("online") else "worker_last_seen"
        return limits
    return {
        "rate_limits": [
            {"count": count, "seconds": seconds}
            for count, seconds in getattr(config, "RATE_LIMITS", ())
        ],
        "max_pending_per_chat": getattr(config, "MAX_PENDING_PER_CHAT", None),
        "duplicate_window_seconds": getattr(config, "DUPLICATE_WINDOW_SECONDS", None),
        "max_defer_seconds": getattr(config, "RATE_LIMIT_MAX_DEFER_SECONDS", None),
        "source": "gui_config",
    }


def history_keep_seconds(limits: Mapping[str, Any]) -> float:
    """How long accepted requests must survive a history clear.

    The largest rate-limit window or the duplicate window of ``limits`` (see
    :func:`effective_limits`), whichever is longer: the rate limiter
    (``db.accepted_times``) and the duplicate check
    (``db.find_recent_duplicate``) read those rows.
    """
    windows = [
        _number(item.get("seconds")) or 0.0
        for item in limits.get("rate_limits") or ()
        if isinstance(item, Mapping)
    ]
    windows.append(_number(limits.get("duplicate_window_seconds")) or 0.0)
    return max(0.0, *windows)


def load_worker() -> dict[str, Any]:
    return worker_summary(db.get_worker_status())


# ---------------------------------------------------------------------------
# Read-only SQL
# ---------------------------------------------------------------------------
def _marks(count: int) -> str:
    return ", ".join("?" * count)


def ping() -> None:
    """Raise ``sqlite3.Error`` when the database cannot be read."""
    with db.connect() as conn:
        conn.execute("SELECT 1 FROM requests LIMIT 1").fetchall()


def request_stats(now: datetime | None = None) -> dict[str, Any]:
    """Dashboard totals in one pass over ``requests``."""
    current = now or datetime.now(UTC)
    now_iso = _iso_from_dt(current)
    since = _iso_from_dt(current - timedelta(hours=24))
    refused = _marks(len(REFUSED_STATUSES))
    active = _marks(len(db.ACTIVE_STATUSES))
    sql = f"""SELECT
        COUNT(*) AS total,
        COALESCE(SUM(status = ?), 0) AS done,
        COALESCE(SUM(status = ?), 0) AS failed,
        COALESCE(SUM(status IN ({active})), 0) AS active,
        COALESCE(SUM(status = ? AND (not_before IS NULL OR not_before <= ?)), 0)
            AS queued,
        COALESCE(SUM(status = ? AND not_before > ?), 0) AS deferred,
        COALESCE(SUM(status IN (?, ?)), 0) AS running,
        COALESCE(SUM(status = ?), 0) AS rate_limited,
        COALESCE(SUM(status = ?), 0) AS duplicate,
        COALESCE(SUM(status = ?), 0) AS cancelled,
        COALESCE(SUM(status = ?), 0) AS aborted,
        COALESCE(SUM(created_at >= ?), 0) AS day_total,
        COALESCE(SUM(created_at >= ? AND status = ?), 0) AS day_done,
        COALESCE(SUM(created_at >= ? AND status = ?), 0) AS day_failed,
        COALESCE(SUM(created_at >= ? AND status IN ({refused})), 0) AS day_refused,
        COALESCE(SUM(original_size), 0) AS downloaded_bytes,
        COALESCE(SUM(CASE WHEN status = ? THEN final_size END), 0) AS uploaded_bytes,
        COALESCE(SUM(status = ? AND compressed = 1), 0) AS compressed,
        AVG(CASE WHEN status = ? THEN processing_duration_seconds END) AS avg_seconds,
        AVG(CASE WHEN status = ? THEN original_size END) AS avg_original,
        AVG(CASE WHEN status = ? THEN final_size END) AS avg_final
        FROM requests"""
    S = db.Status
    params = (
        S.DONE,
        S.FAILED,
        *db.ACTIVE_STATUSES,
        S.QUEUED,
        now_iso,
        S.QUEUED,
        now_iso,
        S.PROCESSING,
        S.SENDING,
        S.RATE_LIMITED,
        S.DUPLICATE,
        S.CANCELLED,
        S.ABORTED,
        since,
        since,
        S.DONE,
        since,
        S.FAILED,
        since,
        *REFUSED_STATUSES,
        S.DONE,
        S.DONE,
        S.DONE,
        S.DONE,
        S.DONE,
    )
    with db.connect() as conn:
        row = conn.execute(sql, params).fetchone()
        limited = conn.execute(
            "SELECT COUNT(*) FROM chat_limits WHERE blocked_until > ?", (now_iso,)
        ).fetchone()[0]
    finished = row["done"] + row["failed"]
    return {
        "generated_at": now_iso,
        "totals": {
            key: int(row[key])
            for key in (
                "total",
                "done",
                "failed",
                "active",
                "queued",
                "deferred",
                "running",
                "rate_limited",
                "duplicate",
                "cancelled",
                "aborted",
            )
        },
        "last_24h": {
            "total": int(row["day_total"]),
            "done": int(row["day_done"]),
            "failed": int(row["day_failed"]),
            "refused": int(row["day_refused"]),
        },
        "bytes": {
            "downloaded": int(row["downloaded_bytes"]),
            "uploaded": int(row["uploaded_bytes"]),
        },
        "averages": {
            "processing_seconds": _number(row["avg_seconds"]),
            "original_size": _number(row["avg_original"]),
            "final_size": _number(row["avg_final"]),
        },
        "compressed": int(row["compressed"]),
        "success_rate": (row["done"] / finished) if finished else None,
        "limited_chats": int(limited),
    }


def status_counts() -> dict[str, int]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM requests GROUP BY status"
            " ORDER BY n DESC, status"
        ).fetchall()
    return {(row["status"] or "unknown"): int(row["n"]) for row in rows}


def top_chats(limit: int = 10) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT chat_id, COUNT(*) AS n, MAX(chat_type) AS chat_type
               FROM requests WHERE chat_id IS NOT NULL
               GROUP BY chat_id ORDER BY n DESC, chat_id LIMIT ?""",
            (limit,),
        ).fetchall()
    return [
        {
            "chat_id": row["chat_id"],
            "count": int(row["n"]),
            "chat_type": row["chat_type"],
        }
        for row in rows
    ]


def provider_counts(limit: int = 10) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT provider, COUNT(*) AS n FROM requests
               GROUP BY provider ORDER BY n DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [
        {
            "provider": row["provider"],
            "name": provider_name(row["provider"]),
            "count": int(row["n"]),
        }
        for row in rows
    ]


def duration_histogram(
    *, since_iso: str | None = None, until_iso: str | None = None
) -> dict[str, list[Any]]:
    """Processing time of completed requests, in fixed buckets.

    ``since_iso`` / ``until_iso`` restrict it to requests created in
    ``[since, until]``.
    """
    cases = " ".join(
        f"WHEN d < {float(bound)} THEN {index}"
        for index, (bound, _label) in enumerate(_DURATION_BUCKETS)
        if bound is not None
    )
    window = ""
    params: list[Any] = [db.Status.DONE]
    if since_iso is not None:
        window += " AND created_at >= ?"
        params.append(since_iso)
    if until_iso is not None:
        window += " AND created_at <= ?"
        params.append(until_iso)
    # With a window, "+status" keeps the planner off the status index: the
    # created_at index reads the window only, not every completed request.
    status = "+status" if window else "status"
    with db.connect() as conn:
        rows = conn.execute(
            f"""SELECT CASE {cases} ELSE {len(_DURATION_BUCKETS) - 1} END AS bucket,
                       COUNT(*) AS n
                FROM (SELECT processing_duration_seconds AS d FROM requests
                      WHERE {status} = ? AND processing_duration_seconds IS NOT NULL
                      {window})
                GROUP BY bucket""",
            params,
        ).fetchall()
    counts = [0] * len(_DURATION_BUCKETS)
    for row in rows:
        counts[int(row["bucket"])] = int(row["n"])
    return {"labels": [label for _bound, label in _DURATION_BUCKETS], "counts": counts}


def hourly_series(hours: int = 24, *, now: datetime | None = None) -> dict[str, Any]:
    """Requests per hour (UTC buckets) with their outcome, oldest first."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    end = current.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=hours - 1)
    refused = _marks(len(REFUSED_STATUSES))
    with db.connect() as conn:
        rows = conn.execute(
            f"""SELECT substr(created_at, 1, 13) AS bucket, COUNT(*) AS total,
                       COALESCE(SUM(status = ?), 0) AS done,
                       COALESCE(SUM(status = ?), 0) AS failed,
                       COALESCE(SUM(status IN ({refused})), 0) AS refused
                FROM requests WHERE created_at >= ? GROUP BY bucket""",
            (db.Status.DONE, db.Status.FAILED, *REFUSED_STATUSES, _iso_from_dt(start)),
        ).fetchall()
    by_bucket = {row["bucket"]: row for row in rows}
    points = []
    for offset in range(hours):
        moment = start + timedelta(hours=offset)
        row = by_bucket.get(moment.strftime("%Y-%m-%dT%H"))
        points.append(
            {
                "t": _iso_from_dt(moment),
                "total": int(row["total"]) if row else 0,
                "done": int(row["done"]) if row else 0,
                "failed": int(row["failed"]) if row else 0,
                "refused": int(row["refused"]) if row else 0,
            }
        )
    return {"bucket_seconds": 3600, "start": _iso_from_dt(start), "points": points}


def recent_refused(limit: int = 50) -> list[dict[str, Any]]:
    now_iso = db.now_iso()
    with db.connect() as conn:
        rows = conn.execute(
            f"""SELECT * FROM requests WHERE status IN ({_marks(len(REFUSED_STATUSES))})
                ORDER BY id DESC LIMIT ?""",
            (*REFUSED_STATUSES, limit),
        ).fetchall()
    return [request_view(dict(row), now_iso=now_iso) for row in rows]


def refused_summary(
    chat_ids: Sequence[int], since_iso: str
) -> dict[int, dict[str, Any]]:
    """Per chat: rate-limited refusals since ``since_iso`` and the latest one."""
    ids = list(dict.fromkeys(chat_ids))[:500]
    if not ids:
        return {}
    with db.connect() as conn:
        counts = conn.execute(
            f"""SELECT chat_id, COUNT(*) AS n, MAX(id) AS latest_id FROM requests
                WHERE status = ? AND created_at >= ? AND chat_id IN ({_marks(len(ids))})
                GROUP BY chat_id""",
            (db.Status.RATE_LIMITED, since_iso, *ids),
        ).fetchall()
        latest_ids = [row["latest_id"] for row in counts]
        latest = {}
        if latest_ids:
            for row in conn.execute(
                f"""SELECT id, url, created_at, error_code FROM requests
                    WHERE id IN ({_marks(len(latest_ids))})""",
                latest_ids,
            ):
                latest[row["id"]] = {
                    "id": row["id"],
                    "url": row["url"],
                    "created_at": iso(row["created_at"]),
                    "error_code": row["error_code"],
                }
    return {
        row["chat_id"]: {
            "refused": int(row["n"]),
            "latest": latest.get(row["latest_id"]),
        }
        for row in counts
    }


def latest_refused_per_link(
    *, since_iso: str, chat_id: int | None = None, limit: int = 500
) -> list[int]:
    """Ids of rate-limited requests that are still the latest row for their link.

    Per (chat, link) only the newest row counts, and only when it is a
    ``rate_limited`` refusal created since ``since_iso``: a link the user sent
    again later (whatever happened to it) is never requeued.
    """
    sql = """SELECT r.id FROM requests r
             WHERE r.status = ? AND r.created_at >= ?"""
    params: list[Any] = [db.Status.RATE_LIMITED, since_iso]
    if chat_id is not None:
        sql += " AND r.chat_id = ?"
        params.append(chat_id)
    sql += """ AND NOT EXISTS (
                 SELECT 1 FROM requests n
                 WHERE n.chat_id = r.chat_id AND n.id > r.id
                   AND COALESCE(n.normalized_url, n.url) = COALESCE(r.normalized_url, r.url))
             ORDER BY r.id LIMIT ?"""
    params.append(limit)
    with db.connect() as conn:
        return [int(row[0]) for row in conn.execute(sql, params)]


_EVENT_TYPE_SQL = "CASE WHEN json_valid(raw) THEN json_extract(raw, '$.type') END"
_LEGACY_EVENT_SQL = (
    "COALESCE(CASE WHEN json_valid(raw) THEN json_type(raw, '$.type') END, '')"
    " != 'text'"
)
# Event types that are admin actions whatever their actor (Attività view).
ADMIN_EVENT_TYPES: tuple[str, ...] = (
    db.EventType.GUI_LOGIN,
    db.EventType.GUI_LOGOUT,
    db.EventType.GUI_SESSIONS_REVOKED,
    db.EventType.GUI_EXPORT,
    db.EventType.HISTORY_CLEARED,
)


def _json_field(key: str) -> str:
    # key is one of ours ("chat_id", "request_id", "actor"), never the caller's
    return f"CASE WHEN json_valid(raw) THEN json_extract(raw, '$.{key}') END"


def _event_filters(
    event_type: str | Sequence[str] | None,
    chat_id: int | None,
    request_id: int | None,
    *,
    actor: str | None = None,
    admin_only: bool = False,
    created_from: str | None = None,
    created_to: str | None = None,
    before_id: int | None = None,
    after_id: int | None = None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    types = [event_type] if isinstance(event_type, str) else list(event_type or ())
    types = [item for item in types if item]
    if types:
        alternatives: list[str] = []
        named = [item for item in types if item != db.EventType.UPDATE_CREATED]
        if len(named) != len(types):
            alternatives.append(_LEGACY_EVENT_SQL)
        if named:
            alternatives.append(f"{_EVENT_TYPE_SQL} IN ({_marks(len(named))})")
            params.extend(named)
        clauses.append("(" + " OR ".join(alternatives) + ")")
    for key, value in (("chat_id", chat_id), ("request_id", request_id)):
        if value is not None:
            clauses.append(f"{_json_field(key)} = ?")
            params.append(value)
    if actor is not None:
        clauses.append(f"{_json_field('actor')} = ?")
        params.append(actor)
    if admin_only:
        clauses.append(
            f"({_json_field('actor')} LIKE 'gui:%'"
            f" OR {_EVENT_TYPE_SQL} IN ({_marks(len(ADMIN_EVENT_TYPES))}))"
        )
        params.extend(str(item) for item in ADMIN_EVENT_TYPES)
    if created_from is not None:
        clauses.append("created_at >= ?")
        params.append(created_from)
    if created_to is not None:
        clauses.append("created_at < ?")
        params.append(created_to)
    if before_id is not None:
        clauses.append("id < ?")
        params.append(before_id)
    if after_id is not None:
        clauses.append("id > ?")
        params.append(after_id)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def list_events(
    *,
    limit: int = 50,
    offset: int = 0,
    event_type: str | Sequence[str] | None = None,
    chat_id: int | None = None,
    request_id: int | None = None,
    actor: str | None = None,
    admin_only: bool = False,
    created_from: str | None = None,
    created_to: str | None = None,
    before_id: int | None = None,
    after_id: int | None = None,
) -> dict[str, Any]:
    """The event log, newest first, with optional filters.

    ``total`` counts every row matching the filters except the
    ``before_id`` / ``after_id`` cursor; ``next_before_id`` continues the
    listing when ``has_more``.
    """
    filters = {
        "actor": actor,
        "admin_only": admin_only,
        "created_from": created_from,
        "created_to": created_to,
    }
    where, params = _event_filters(event_type, chat_id, request_id, **filters)
    page_where, page_params = _event_filters(
        event_type,
        chat_id,
        request_id,
        **filters,
        before_id=before_id,
        after_id=after_id,
    )
    with db.connect() as conn, db._read_snapshot(conn):
        total = conn.execute(f"SELECT COUNT(*) FROM updates{where}", params).fetchone()[
            0
        ]
        rows = conn.execute(
            f"SELECT id, raw, created_at FROM updates{page_where}"
            " ORDER BY id DESC LIMIT ? OFFSET ?",
            (*page_params, limit + 1, offset),
        ).fetchall()
    has_more = len(rows) > limit
    items = [decode_event_row(row) for row in rows[:limit]]
    return {
        "total": int(total),
        "offset": offset,
        "limit": limit,
        "items": items,
        "has_more": has_more,
        "next_before_id": items[-1]["id"] if has_more and items else None,
    }


def _users_where(q: str | None) -> tuple[str, list[Any]]:
    if not q:
        return "", []
    pattern = f"%{db._escape_like(q)}%"
    return (
        " WHERE (email LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\')",
        [pattern, pattern],
    )


def count_users(q: str | None = None) -> int:
    where, params = _users_where(q)
    with db.connect() as conn:
        return int(
            conn.execute(f"SELECT COUNT(*) FROM users{where}", params).fetchone()[0]
        )


def list_users(
    *, q: str | None = None, limit: int = 100, offset: int = 0
) -> list[dict[str, Any]]:
    """``users`` rows (oldest first, as ``db.list_users``), optionally searched
    by e-mail or username (case-insensitive substring)."""
    if not q:
        return db.list_users(limit=limit, offset=offset)
    where, params = _users_where(q)
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT id, username, email, role, created_at FROM users{where}"
            " ORDER BY id LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return [dict(row) for row in rows]


def session_identity(session_id: int | None) -> tuple[str | None, bool | None]:
    """``(email, email_verified)`` stored with an admin GUI session."""
    if session_id is None:
        return None, None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT email, email_verified FROM gui_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
    if row is None:
        return None, None
    verified = row["email_verified"]
    return row["email"], None if verified is None else bool(verified)


def count_admins() -> int:
    with db.connect() as conn:
        return int(
            conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[
                0
            ]
        )


def get_user(user_id: int) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, username, email, role, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    return None if row is None else user_view(dict(row))


# ---------------------------------------------------------------------------
# Composite views
# ---------------------------------------------------------------------------
def requests_page(
    *,
    limit: int,
    offset: int,
    status: str | Sequence[str] | None = None,
    q: str | None = None,
    chat_id: int | None = None,
    sort: str = "id",
    order: str = "desc",
    **filters: Any,
) -> dict[str, Any]:
    """A page of requests; ``filters`` are the other keyword arguments of
    ``db.list_requests`` (provider, media_type, error_code, ...)."""
    total = db.count_requests(status=status, chat_id=chat_id, q=q, **filters)
    rows = db.list_requests(
        limit,
        offset,
        status=status,
        chat_id=chat_id,
        q=q,
        sort=sort,
        order=order,
        **filters,
    )
    now_iso = db.now_iso()
    items = [request_view(row, now_iso=now_iso) for row in rows]
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": items,
        "has_more": offset + len(items) < total,
        "sort": sort,
        "order": order,
    }


def related_requests(row: Mapping[str, Any], limit: int = 10) -> list[dict[str, Any]]:
    """Other requests of the same chat for the same link, newest first."""
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT id, status, created_at FROM requests
               WHERE chat_id IS ? AND COALESCE(normalized_url, url) = ? AND id <> ?
               ORDER BY id DESC LIMIT ?""",
            (
                row.get("chat_id"),
                row.get("normalized_url") or row.get("url"),
                row.get("id"),
                limit,
            ),
        ).fetchall()
    return [
        {
            "id": item["id"],
            "status": item["status"],
            "created_at": iso(item["created_at"]),
        }
        for item in rows
    ]


def chat_limit_view(
    chat_id: int | None, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """``{"blocked", "blocked_until", "remaining_seconds"}`` of a chat, or None
    when it has no ``chat_limits`` row."""
    if chat_id is None:
        return None
    row = db.get_chat_limit(chat_id)
    if row is None:
        return None
    current = now or datetime.now(UTC)
    until = iso(row.get("blocked_until"))
    blocked = bool(until) and until > _iso_from_dt(current)
    remaining = None
    if blocked:
        remaining = round(max(0.0, db.ts_from_iso(until) - current.timestamp()), 1)
    return {"blocked": blocked, "blocked_until": until, "remaining_seconds": remaining}


def request_detail(
    request_id: int, *, events_limit: int = 200
) -> dict[str, Any] | None:
    row = db.get_request(request_id)
    if row is None:
        return None
    view = request_view(row, now_iso=db.now_iso(), detail=True)
    view["events"] = [
        request_event_view(event)
        for event in db.get_request_events(request_id, limit=events_limit)
    ]
    view["related"] = related_requests(row)
    view["chat_limit"] = chat_limit_view(row.get("chat_id"))
    return view


def _views(rows: Iterable[Mapping[str, Any]], now_iso: str) -> list[dict[str, Any]]:
    return [request_view(row, now_iso=now_iso) for row in rows]


def queue_view(limit: int = 50) -> dict[str, Any]:
    """Queued / deferred / running requests plus the worker's own view."""
    snapshot = db.queue_snapshot(limit)
    worker = load_worker()
    now_iso = snapshot["generated_at"]
    stages = {
        item["request_id"]: item for item in worker["running"] if item["request_id"]
    }
    running = []
    for row in snapshot["running"]:
        view = request_view(row, now_iso=now_iso)
        info = stages.get(row["id"])
        view["stage"] = info["stage"] if info else None
        view["stale"] = not worker["online"]
        running.append(view)
    retryable = db.list_requests(20, 0, status=list(RETRYABLE_STATUSES))
    return {
        "generated_at": iso(now_iso),
        "counts": snapshot["counts"],
        "queued": _views(snapshot["queued"], now_iso),
        "deferred": _views(snapshot["deferred"], now_iso),
        "running": running,
        "retryable": _views(retryable, now_iso),
        "worker": worker,
    }


def rate_limit_view(*, recent_limit: int = 50) -> dict[str, Any]:
    """Currently limited chats (``chat_limits.blocked_until`` in the future)."""
    now = datetime.now(UTC)
    now_iso = _iso_from_dt(now)
    worker = load_worker()
    limited = db.list_chat_limits(only_blocked=True, now_iso=now_iso)
    summary = refused_summary(
        [row["chat_id"] for row in limited], _iso_from_dt(now - timedelta(hours=24))
    )
    items = []
    for row in limited[:500]:
        info = summary.get(row["chat_id"], {})
        items.append(
            {
                "chat_id": row["chat_id"],
                "blocked_until": iso(row.get("blocked_until")),
                "remaining_seconds": round(float(row.get("remaining_seconds") or 0), 1),
                "reset_at": iso(row.get("reset_at")),
                "last_rate_notice_at": iso(row.get("last_rate_notice_at")),
                "refused_24h": info.get("refused", 0),
                "latest_refused": info.get("latest"),
            }
        )
    return {
        "generated_at": now_iso,
        "limits": effective_limits(worker),
        "limited": items,
        "recent_refused": recent_refused(recent_limit),
        "worker": worker,
    }


def aggregates(*, hours: int = 24, top: int = 10) -> dict[str, Any]:
    return {
        "status_counts": status_counts(),
        "top_chats": top_chats(top),
        "providers": provider_counts(top),
        "duration_histogram": duration_histogram(),
        "timeseries": hourly_series(hours),
    }


# ---------------------------------------------------------------------------
# Dashboard (windowed), facets, export, timeline, chats
# ---------------------------------------------------------------------------
HOURLY_MAX_HOURS = 72
TIMELINE_MAX_ITEMS = 500
EXPORT_COLUMNS: tuple[str, ...] = (
    "id",
    "created_at",
    "updated_at",
    "status",
    "chat_id",
    "chat_type",
    "user_id",
    "url",
    "provider",
    "site",
    "media_type",
    "attempts",
    "error_code",
    "original_size",
    "final_size",
    "compressed",
    "processing_duration_seconds",
    "not_before",
    "sent_message_id",
)
EXPORT_TEXT_COLUMNS: tuple[str, ...] = ("error_message", "description")
_EXPORT_TIMESTAMPS = frozenset({"created_at", "updated_at", "not_before"})
_ACTOR_IN_DETAILS = re.compile(r"(?:^|\s)by (gui:\S+)$")
_STATUS_VALUES = frozenset(status.value for status in db.Status)
_LOG_META_KEYS = frozenset(
    {"id", "request_id", "chat_id", "type", "created_at", "actor"}
)


def _bucket_start(moment: datetime, bucket_seconds: int) -> datetime:
    moment = moment.astimezone(UTC)
    if bucket_seconds >= 86400:
        return moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return moment.replace(minute=0, second=0, microsecond=0)


def _window_totals(
    conn: Any, since_iso: str, until_iso: str, *, end_inclusive: bool
) -> dict[str, Any]:
    refused = _marks(len(REFUSED_STATUSES))
    active = _marks(len(db.ACTIVE_STATUSES))
    S = db.Status
    upper = "<=" if end_inclusive else "<"
    row = conn.execute(
        f"""SELECT COUNT(*) AS total,
               COALESCE(SUM(status = ?), 0) AS done,
               COALESCE(SUM(status = ?), 0) AS failed,
               COALESCE(SUM(status IN ({refused})), 0) AS refused,
               COALESCE(SUM(status = ?), 0) AS rate_limited,
               COALESCE(SUM(status = ?), 0) AS duplicate,
               COALESCE(SUM(status = ?), 0) AS cancelled,
               COALESCE(SUM(status = ?), 0) AS aborted,
               COALESCE(SUM(status IN ({active})), 0) AS active,
               COALESCE(SUM(original_size), 0) AS downloaded,
               COALESCE(SUM(CASE WHEN status = ? THEN final_size END), 0) AS uploaded
            FROM requests WHERE created_at >= ? AND created_at {upper} ?""",
        (
            S.DONE,
            S.FAILED,
            *REFUSED_STATUSES,
            S.RATE_LIMITED,
            S.DUPLICATE,
            S.CANCELLED,
            S.ABORTED,
            *db.ACTIVE_STATUSES,
            S.DONE,
            since_iso,
            until_iso,
        ),
    ).fetchone()
    return {key: int(row[key]) for key in row.keys()}  # noqa: SIM118


def _durations(conn: Any, since_iso: str, until_iso: str) -> dict[str, Any]:
    # "+status": the window is read through the created_at index (see
    # duration_histogram), not every completed request through the status one
    base = """FROM requests WHERE +status = ? AND processing_duration_seconds IS NOT NULL
              AND created_at >= ? AND created_at <= ?"""
    params = (db.Status.DONE, since_iso, until_iso)
    row = conn.execute(
        f"""SELECT COUNT(*) AS n, AVG(processing_duration_seconds) AS avg,
                   MAX(processing_duration_seconds) AS max {base}""",
        params,
    ).fetchone()
    count = int(row["n"])
    ranks = {q: max(1, math.ceil(q * count)) for q in (0.5, 0.95)}
    found: dict[int, Any] = {}
    if count:
        # both percentiles from one sort of the window (was one sort each)
        found = {
            int(item["rn"]): item["d"]
            for item in conn.execute(
                f"""SELECT rn, d FROM (
                        SELECT processing_duration_seconds AS d,
                               ROW_NUMBER() OVER (
                                   ORDER BY processing_duration_seconds) AS rn
                        {base})
                    WHERE rn IN (?, ?)""",
                (*params, *ranks.values()),
            )
        }

    def percentile(q: float) -> float | None:
        return _number(found.get(ranks[q])) if count else None

    return {
        "count": count,
        "avg": _number(row["avg"]),
        "p50": percentile(0.5),
        "p95": percentile(0.95),
        "max": _number(row["max"]),
    }


def _current_snapshot(conn: Any, now_iso: str) -> dict[str, int]:
    S = db.Status
    row = conn.execute(
        """SELECT
             COALESCE(SUM(status = ? AND (not_before IS NULL OR not_before <= ?)), 0)
                 AS queued,
             COALESCE(SUM(status = ? AND not_before > ?), 0) AS deferred,
             COALESCE(SUM(status IN (?, ?)), 0) AS running
           FROM requests WHERE status IN (?, ?, ?)""",
        (
            S.QUEUED,
            now_iso,
            S.QUEUED,
            now_iso,
            S.PROCESSING,
            S.SENDING,
            *db.ACTIVE_STATUSES,
        ),
    ).fetchone()
    limited = conn.execute(
        "SELECT COUNT(*) FROM chat_limits WHERE blocked_until > ?", (now_iso,)
    ).fetchone()[0]
    return {
        "queued": int(row["queued"]),
        "deferred": int(row["deferred"]),
        "running": int(row["running"]),
        "limited_chats": int(limited),
    }


def _timeseries(
    conn: Any, start: datetime, end: datetime, bucket_seconds: int
) -> dict[str, Any]:
    width = 10 if bucket_seconds >= 86400 else 13
    fmt = "%Y-%m-%d" if width == 10 else "%Y-%m-%dT%H"
    refused = _marks(len(REFUSED_STATUSES))
    rows = conn.execute(
        f"""SELECT substr(created_at, 1, {width}) AS bucket, COUNT(*) AS total,
                   COALESCE(SUM(status = ?), 0) AS done,
                   COALESCE(SUM(status = ?), 0) AS failed,
                   COALESCE(SUM(status IN ({refused})), 0) AS refused
            FROM requests WHERE created_at >= ? AND created_at <= ?
            GROUP BY bucket""",
        (
            db.Status.DONE,
            db.Status.FAILED,
            *REFUSED_STATUSES,
            _iso_from_dt(start),
            _iso_from_dt(end),
        ),
    ).fetchall()
    by_bucket = {row["bucket"]: row for row in rows}
    points = []
    moment = _bucket_start(start, bucket_seconds)
    last = _bucket_start(end, bucket_seconds)
    step = timedelta(seconds=bucket_seconds)
    while moment <= last:
        row = by_bucket.get(moment.strftime(fmt))
        total = int(row["total"]) if row else 0
        done = int(row["done"]) if row else 0
        failed = int(row["failed"]) if row else 0
        refused_count = int(row["refused"]) if row else 0
        points.append(
            {
                "t": _iso_from_dt(moment),
                "total": total,
                "done": done,
                "failed": failed,
                "refused": refused_count,
                "other": total - done - failed - refused_count,
            }
        )
        moment += step
    return {"bucket_seconds": bucket_seconds, "points": points}


def dashboard(
    hours: int = 24, top: int = 10, *, now: datetime | None = None
) -> dict[str, Any]:
    """Everything the Panoramica view shows for the last ``hours`` hours.

    Totals cover the requests created in ``[now - hours, now]``; ``previous``
    the window before it; ``current`` is a snapshot of the queue.

    ``sites`` groups the requests by canonical site (``requests.site``, see
    ``providers.site_of``; ``site`` None = not recognised); ``providers``
    (by yt-dlp extractor key) is kept for compatibility. ``media_types``
    counts the *delivered* requests only (status done: the others have no
    media), so its ``total`` equals ``done`` and ``failed`` is 0; the done
    requests without a media type (recorded before it was stored) are the
    ``"historical"`` bucket.
    """
    end = (now or datetime.now(UTC)).astimezone(UTC)
    start = end - timedelta(hours=hours)
    previous_start = start - timedelta(hours=hours)
    bucket_seconds = 3600 if hours <= HOURLY_MAX_HOURS else 86400
    start_iso, end_iso = _iso_from_dt(start), _iso_from_dt(end)
    refused = _marks(len(REFUSED_STATUSES))
    window = "created_at >= ? AND created_at <= ?"
    S = db.Status
    with db.connect() as conn, db._read_snapshot(conn):
        totals = _window_totals(conn, start_iso, end_iso, end_inclusive=True)
        previous = _window_totals(
            conn, _iso_from_dt(previous_start), start_iso, end_inclusive=False
        )
        durations = _durations(conn, start_iso, end_iso)
        current = _current_snapshot(conn, end_iso)
        series = _timeseries(conn, start, end, bucket_seconds)
        providers = conn.execute(
            f"""SELECT provider, COUNT(*) AS total,
                       COALESCE(SUM(status = ?), 0) AS done,
                       COALESCE(SUM(status = ?), 0) AS failed,
                       COALESCE(SUM(status IN ({refused})), 0) AS refused
                FROM requests WHERE {window}
                GROUP BY provider ORDER BY total DESC, provider IS NULL, provider
                LIMIT ?""",
            (S.DONE, S.FAILED, *REFUSED_STATUSES, start_iso, end_iso, top),
        ).fetchall()
        sites = conn.execute(
            f"""SELECT NULLIF(site, '') AS site_key, COUNT(*) AS total,
                       COALESCE(SUM(status = ?), 0) AS done,
                       COALESCE(SUM(status = ?), 0) AS failed,
                       COALESCE(SUM(status IN ({refused})), 0) AS refused
                FROM requests WHERE {window}
                GROUP BY site_key
                ORDER BY total DESC, site_key IS NULL, site_key LIMIT ?""",
            (S.DONE, S.FAILED, *REFUSED_STATUSES, start_iso, end_iso, top),
        ).fetchall()
        media = conn.execute(
            f"""SELECT media_type, COUNT(*) AS total
                FROM requests WHERE {window} AND status = ?
                GROUP BY media_type
                ORDER BY total DESC, media_type IS NULL, media_type LIMIT ?""",
            (start_iso, end_iso, S.DONE, top),
        ).fetchall()
        errors = conn.execute(
            f"""SELECT error_code, COUNT(*) AS n, MAX(created_at) AS last_at
                FROM requests WHERE {window} AND error_code IS NOT NULL
                GROUP BY error_code ORDER BY n DESC, error_code LIMIT ?""",
            (start_iso, end_iso, top),
        ).fetchall()
        chats = conn.execute(
            f"""SELECT chat_id, MAX(chat_type) AS chat_type, COUNT(*) AS total,
                       COALESCE(SUM(status = ?), 0) AS failed,
                       COALESCE(SUM(status IN ({refused})), 0) AS refused
                FROM requests WHERE {window} AND chat_id IS NOT NULL
                GROUP BY chat_id ORDER BY total DESC, chat_id LIMIT ?""",
            (S.FAILED, *REFUSED_STATUSES, start_iso, end_iso, top),
        ).fetchall()
    finished = totals["done"] + totals["failed"]
    return {
        "generated_at": end_iso,
        "window": {
            "hours": hours,
            "start": start_iso,
            "end": end_iso,
            "bucket_seconds": bucket_seconds,
        },
        "totals": {
            key: totals[key]
            for key in (
                "total",
                "done",
                "failed",
                "refused",
                "rate_limited",
                "duplicate",
                "cancelled",
                "aborted",
                "active",
            )
        },
        "previous": {
            key: previous[key] for key in ("total", "done", "failed", "refused")
        },
        "success_rate": (totals["done"] / finished) if finished else None,
        "bytes": {"downloaded": totals["downloaded"], "uploaded": totals["uploaded"]},
        "durations": durations,
        "current": current,
        "timeseries": series,
        "providers": [
            {
                "provider": row["provider"],
                "name": provider_name(row["provider"]),
                "total": int(row["total"]),
                "done": int(row["done"]),
                "failed": int(row["failed"]),
                "refused": int(row["refused"]),
            }
            for row in providers
        ],
        "sites": [
            {
                "site": row["site_key"],
                "name": site_name(row["site_key"]),
                "total": int(row["total"]),
                "done": int(row["done"]),
                "failed": int(row["failed"]),
                "refused": int(row["refused"]),
            }
            for row in sites
        ],
        "media_types": [
            {
                "media_type": row["media_type"] or HISTORICAL_MEDIA,
                "total": int(row["total"]),
                "done": int(row["total"]),
                "failed": 0,
            }
            for row in media
        ],
        "error_codes": [
            {
                "error_code": row["error_code"],
                "count": int(row["n"]),
                "last_at": iso(row["last_at"]),
            }
            for row in errors
        ],
        "top_chats": [
            {
                "chat_id": row["chat_id"],
                "chat_type": row["chat_type"],
                "total": int(row["total"]),
                "failed": int(row["failed"]),
                "refused": int(row["refused"]),
            }
            for row in chats
        ],
        "duration_histogram": duration_histogram(
            since_iso=start_iso, until_iso=end_iso
        ),
    }


FACETS_LIMIT = 50
# media_type of the delivered requests recorded without one (older versions).
HISTORICAL_MEDIA = "historical"


def facets(*, limit: int = FACETS_LIMIT) -> dict[str, Any]:
    """All-time counts of the filterable values of ``requests``."""

    def counts(conn: Any, column: str, *, with_null: bool) -> list[Any]:
        # column is one of ours (or the site expression), never the caller's
        where = "" if with_null else f" WHERE {column} IS NOT NULL"
        return conn.execute(
            f"""SELECT {column} AS value, COUNT(*) AS n FROM requests{where}
                GROUP BY {column} ORDER BY n DESC, value IS NULL, value LIMIT ?""",
            (limit,),
        ).fetchall()

    with db.connect() as conn, db._read_snapshot(conn):
        statuses = counts(conn, "status", with_null=False)
        providers = counts(conn, "provider", with_null=True)
        sites = counts(conn, "NULLIF(site, '')", with_null=True)
        media = counts(conn, "media_type", with_null=True)
        errors = counts(conn, "error_code", with_null=False)
        chat_types = counts(conn, "chat_type", with_null=False)

    def simple(rows: Iterable[Any]) -> list[dict[str, Any]]:
        return [{"value": row["value"], "count": int(row["n"])} for row in rows]

    return {
        "generated_at": db.now_iso(),
        "statuses": simple(statuses),
        "providers": [
            {
                "value": row["value"],
                "name": provider_name(row["value"]),
                "count": int(row["n"]),
            }
            for row in providers
        ],
        "sites": [
            {
                "site": row["value"],
                "name": site_name(row["value"]),
                "count": int(row["n"]),
            }
            for row in sites
        ],
        "media_types": simple(media),
        "error_codes": simple(errors),
        "chat_types": simple(chat_types),
    }


def export_rows(
    limit: int,
    *,
    include_text: bool = False,
    status: str | Sequence[str] | None = None,
    chat_id: int | None = None,
    q: str | None = None,
    sort: str = "id",
    order: str = "desc",
    **filters: Any,
) -> list[dict[str, Any]]:
    """Up to ``limit`` requests matching the ``db.list_requests`` filters,
    with the :data:`EXPORT_COLUMNS` (plus the text columns) only."""
    where, params = db._request_filters(status, chat_id, q, **filters)
    order_by = db._request_order(sort, order)
    columns = EXPORT_COLUMNS + (EXPORT_TEXT_COLUMNS if include_text else ())
    # The long texts are clipped by SQLite (as _clip does), so the full ones
    # never reach Python; the rows are read one at a time, not fetchall()ed
    # next to the items built from them.
    selected = [
        _sql_clip(column, MAX_RAW) if column in EXPORT_TEXT_COLUMNS else column
        for column in columns
    ]
    items = []
    with db.connect() as conn:
        cursor = conn.execute(
            f"SELECT {', '.join(selected)} FROM requests{where}"
            f" ORDER BY {order_by} LIMIT ?",
            (*params, max(0, int(limit))),
        )
        for row in cursor:
            items.append(_export_item(row, columns))
    return items


def _sql_clip(column: str, limit: int) -> str:
    """SQL for ``_clip(column, limit)`` (column is one of ours)."""
    return (
        f"CASE WHEN length({column}) > {int(limit)}"
        f" THEN substr({column}, 1, {int(limit) - 1}) || '…'"
        f" ELSE {column} END AS {column}"
    )


def _export_item(row: Any, columns: tuple[str, ...]) -> dict[str, Any]:
    item = {column: row[column] for column in columns}
    for column in _EXPORT_TIMESTAMPS:
        item[column] = iso(item[column])
    if item["compressed"] is not None:
        item["compressed"] = bool(item["compressed"])
    for column in EXPORT_TEXT_COLUMNS:
        if column in item:
            item[column] = _clip(item[column], MAX_RAW)
    return item


def _actor_of(details: Any) -> str | None:
    if not isinstance(details, str):
        return None
    match = _ACTOR_IN_DETAILS.search(details)
    return match.group(1)[:120] if match else None


def timeline(request_id: int) -> dict[str, Any] | None:
    """The request's history and event-log rows merged, oldest first."""
    cap = TIMELINE_MAX_ITEMS
    with db.connect() as conn, db._read_snapshot(conn):
        exists = conn.execute(
            "SELECT 1 FROM requests WHERE id = ?", (request_id,)
        ).fetchone()
        if exists is None:
            return None
        history = conn.execute(
            """SELECT id, event_type, details, duration_seconds, created_at
               FROM request_events WHERE request_id = ?
               ORDER BY id DESC LIMIT ?""",
            (request_id, cap),
        ).fetchall()
        log = conn.execute(
            f"""SELECT id, raw, created_at FROM updates
                WHERE {_json_field("request_id")} = ? ORDER BY id DESC LIMIT ?""",
            (request_id, cap),
        ).fetchall()
    items: list[dict[str, Any]] = []
    for row in history:
        kind = row["event_type"]
        items.append(
            {
                "at": iso(row["created_at"]),
                "source": "history",
                "kind": kind,
                "status": kind if kind in _STATUS_VALUES else None,
                "previous": None,
                "details": _clip(row["details"], MAX_RAW),
                "duration_seconds": _number(row["duration_seconds"]),
                "actor": _actor_of(row["details"]),
                "error_code": None,
                "fields": None,
                "id": row["id"],
            }
        )
    for row in log:
        event = decode_event_row(row)
        kind = event.get("type")
        fields = None
        if kind == db.EventType.REQUEST_UPDATED:
            fields = sorted(key for key in event if key not in _LOG_META_KEYS)
        details = event.get("details")
        if details is None and kind == db.EventType.REQUEST_EVENT:
            details = event.get("event_type")
        actor = event.get("actor")
        items.append(
            {
                "at": event.get("created_at"),
                "source": "log",
                "kind": kind,
                "status": (
                    event.get("status")
                    if isinstance(event.get("status"), str)
                    else None
                ),
                "previous": (
                    event.get("previous")
                    if isinstance(event.get("previous"), str)
                    else None
                ),
                "details": (
                    _clip(details, MAX_RAW) if isinstance(details, str) else None
                ),
                "duration_seconds": _number(event.get("duration_seconds")),
                "actor": _clip(actor, 120) if isinstance(actor, str) else None,
                "error_code": (
                    event.get("error_code")
                    if isinstance(event.get("error_code"), str)
                    else None
                ),
                "fields": fields,
                "id": event.get("id"),
            }
        )
    items.sort(key=lambda item: (item["at"] or "", item["source"] == "log", item["id"]))
    return {
        "request_id": request_id,
        "truncated": len(history) >= cap or len(log) >= cap,
        "items": items,
    }


CHAT_SORT_COLUMNS: dict[str, str] = {
    "last_activity": "last_request_at",
    "total": "total",
    "failed": "failed",
    "refused_24h": "refused_24h",
    "chat_id": "chat_id",
}
_ORDERS = {"asc": "ASC", "desc": "DESC"}


def _chats_sql(where: str, order_by: str = "", *, one_chat: bool = False) -> str:
    """The per-chat counters (parameters: :func:`_chats_params`).

    ``one_chat``: only the chat given as the extra parameter is aggregated
    (one range of the ``chat_id`` index, not the whole requests table).
    """
    return f"{_chats_ctes(one_chat=one_chat)}\n        SELECT * FROM chats{where}{order_by}"


def _chats_ctes(*, one_chat: bool = False) -> str:
    """``WITH agg ..., ids ..., chats ...`` of :func:`_chats_sql`."""
    refused = _marks(len(REFUSED_STATUSES))
    active = _marks(len(db.ACTIVE_STATUSES))
    scope = " AND chat_id = ?" if one_chat else ""
    return f"""
        WITH agg AS (
            SELECT chat_id, MAX(chat_type) AS chat_type, COUNT(*) AS total,
                   COALESCE(SUM(status = ?), 0) AS done,
                   COALESCE(SUM(status = ?), 0) AS failed,
                   COALESCE(SUM(status IN ({refused})), 0) AS refused,
                   COALESCE(SUM(status IN ({refused}) AND created_at >= ?), 0)
                       AS refused_24h,
                   COALESCE(SUM(status IN ({active})), 0) AS active,
                   MIN(created_at) AS first_request_at,
                   MAX(created_at) AS last_request_at
            FROM requests WHERE chat_id IS NOT NULL{scope} GROUP BY chat_id
        ),
        ids AS (
            SELECT chat_id FROM agg
            UNION SELECT chat_id FROM chat_limits WHERE chat_id IS NOT NULL{scope}
        ),
        chats AS MATERIALIZED (
            SELECT ids.chat_id AS chat_id, agg.chat_type AS chat_type,
                   COALESCE(agg.total, 0) AS total, COALESCE(agg.done, 0) AS done,
                   COALESCE(agg.failed, 0) AS failed,
                   COALESCE(agg.refused, 0) AS refused,
                   COALESCE(agg.refused_24h, 0) AS refused_24h,
                   COALESCE(agg.active, 0) AS active,
                   agg.first_request_at AS first_request_at,
                   agg.last_request_at AS last_request_at,
                   l.blocked_until AS blocked_until, l.reset_at AS reset_at,
                   COALESCE(l.blocked_until > ?, 0) AS blocked
            FROM ids
            LEFT JOIN agg ON agg.chat_id = ids.chat_id
            LEFT JOIN chat_limits l ON l.chat_id = ids.chat_id
        )"""


def _chats_params(
    now_iso: str, since_iso: str, chat_id: int | None = None
) -> list[Any]:
    """Parameters of :func:`_chats_sql` (``chat_id`` with ``one_chat``)."""
    scope = [] if chat_id is None else [chat_id]
    return [
        db.Status.DONE,
        db.Status.FAILED,
        *REFUSED_STATUSES,
        *REFUSED_STATUSES,
        since_iso,
        *db.ACTIVE_STATUSES,
        *scope,
        *scope,
        now_iso,
    ]


def _chat_item(row: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    blocked = bool(row["blocked"])
    until = iso(row["blocked_until"])
    remaining = None
    if blocked and until:
        remaining = round(max(0.0, db.ts_from_iso(until) - now.timestamp()), 1)
    return {
        "chat_id": row["chat_id"],
        "chat_type": row["chat_type"],
        "total": int(row["total"]),
        "done": int(row["done"]),
        "failed": int(row["failed"]),
        "refused": int(row["refused"]),
        "refused_24h": int(row["refused_24h"]),
        "active": int(row["active"]),
        "first_request_at": iso(row["first_request_at"]),
        "last_request_at": iso(row["last_request_at"]),
        "blocked": blocked,
        "blocked_until": until,
        "remaining_seconds": remaining,
        "reset_at": iso(row["reset_at"]),
    }


def chats_page(
    *,
    limit: int = 50,
    offset: int = 0,
    q: str | None = None,
    blocked: bool | None = None,
    sort: str = "last_activity",
    order: str = "desc",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Every chat with requests or a rate-limit row, with its counters.

    ``q`` is a substring of the chat id; ``sort`` a key of
    :data:`CHAT_SORT_COLUMNS` (``ValueError`` otherwise); NULLs last.
    """
    column = CHAT_SORT_COLUMNS.get(sort)
    direction = _ORDERS.get(order)
    if column is None or direction is None:
        raise ValueError(f"invalid sort {sort!r} {order!r}")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    now_iso = _iso_from_dt(current)
    since = _iso_from_dt(current - timedelta(hours=24))
    clauses: list[str] = []
    params: list[Any] = []
    if q:
        clauses.append("CAST(chat_id AS TEXT) LIKE ? ESCAPE '\\'")
        params.append(f"%{db._escape_like(q)}%")
    if blocked is not None:
        clauses.append("blocked = ?")
        params.append(1 if blocked else 0)
    matches = " AND ".join(clauses) if clauses else "1"
    order_by = f" ORDER BY {column} IS NULL, {column} {direction}, chat_id {direction}"
    # One statement, one aggregation of the requests table (the chats CTE is
    # materialized): the page and both totals. The LEFT JOIN keeps the totals
    # row when the page is empty (offset past the end).
    sql = _chats_ctes() + f""",
        totals AS (
            SELECT COALESCE(SUM({matches}), 0) AS _total,
                   COALESCE(SUM(blocked = 1), 0) AS _blocked_total
            FROM chats
        ),
        page AS (SELECT * FROM chats WHERE {matches}{order_by} LIMIT ? OFFSET ?)
        SELECT totals.*, page.* FROM totals LEFT JOIN page ON 1{order_by}"""
    base = _chats_params(now_iso, since)
    with db.connect() as conn, db._read_snapshot(conn):
        rows = conn.execute(sql, (*base, *params, *params, limit, offset)).fetchall()
    total = int(rows[0]["_total"]) if rows else 0
    blocked_total = int(rows[0]["_blocked_total"]) if rows else 0
    rows = [row for row in rows if row["chat_id"] is not None]
    return {
        "generated_at": now_iso,
        "total": int(total),
        "blocked_total": int(blocked_total),
        "offset": offset,
        "limit": limit,
        "items": [_chat_item(row, current) for row in rows],
    }


def chat_detail(
    chat_id: int, *, recent_limit: int = 10, now: datetime | None = None
) -> dict[str, Any] | None:
    """One chat: its counters, breakdowns and latest requests (None: unknown).

    ``sites`` and ``providers`` count every request of the chat,
    ``media_types`` the delivered ones only (as in :func:`dashboard`).
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    now_iso = _iso_from_dt(current)
    since = _iso_from_dt(current - timedelta(hours=24))
    with db.connect() as conn, db._read_snapshot(conn):
        row = conn.execute(
            _chats_sql("", one_chat=True), _chats_params(now_iso, since, chat_id)
        ).fetchone()
        if row is None:
            return None

        def breakdown(column: str, where: str = "", *params: Any) -> list[Any]:
            # column and where are ours, never the caller's
            return conn.execute(
                f"""SELECT {column} AS value, COUNT(*) AS n FROM requests
                    WHERE chat_id = ?{where} GROUP BY {column}
                    ORDER BY n DESC, value IS NULL, value LIMIT 20""",
                (chat_id, *params),
            ).fetchall()

        providers = breakdown("provider")
        sites = breakdown("NULLIF(site, '')")
        errors = [item for item in breakdown("error_code") if item["value"] is not None]
        media = breakdown("media_type", " AND status = ?", db.Status.DONE)
        recent = conn.execute(
            "SELECT * FROM requests WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, recent_limit),
        ).fetchall()
    return {
        "chat": _chat_item(row, current),
        "providers": [
            {
                "provider": item["value"],
                "name": provider_name(item["value"]),
                "count": int(item["n"]),
            }
            for item in providers
        ],
        "sites": [
            {
                "site": item["value"],
                "name": site_name(item["value"]),
                "count": int(item["n"]),
            }
            for item in sites
        ],
        "error_codes": [
            {"error_code": item["value"], "count": int(item["n"])} for item in errors
        ],
        # Delivered requests only (see dashboard()).
        "media_types": [
            {"media_type": item["value"] or HISTORICAL_MEDIA, "count": int(item["n"])}
            for item in media
        ],
        "recent": [request_view(dict(item), now_iso=now_iso) for item in recent],
    }
