"""Runtime configuration read from environment variables.

Every setting is parsed exactly once, at import time, with *tolerant* parsing:
an invalid value never crashes the process (e.g. Helm rendering an integer as
``5.24288e+07``); it falls back to the default and the problem is recorded in
:data:`CONFIG_WARNINGS`, which the entrypoints log at startup.

This module has no side effects (it does not create directories or touch the
filesystem). Tests can override any setting with ``monkeypatch.setattr``.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os

logger = logging.getLogger(__name__)

# Problems found while parsing the environment. Logged by the entrypoints.
CONFIG_WARNINGS: list[str] = []

_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f", ""}

MIB = 1024 * 1024


def _raw(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    return value.strip()


def env_str(name: str, default: str | None = None) -> str | None:
    """Return the stripped value of ``name``; empty strings become ``default``."""
    value = _raw(name)
    if value is None or value == "":
        return default
    return value


def env_bool(name: str, default: bool) -> bool:
    value = _raw(name)
    if value is None or value == "":
        return default
    low = value.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    CONFIG_WARNINGS.append(f"{name}={value!r} is not a boolean; using {default}")
    return default


def env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """Parse an integer, accepting float notation such as ``5.24288e+07``."""
    value = _raw(name)
    if value is None or value == "":
        return default
    try:
        parsed = int(value)
    except ValueError:
        try:
            as_float = float(value)
        except ValueError:
            CONFIG_WARNINGS.append(f"{name}={value!r} is not a number; using {default}")
            return default
        if not math.isfinite(as_float):
            CONFIG_WARNINGS.append(f"{name}={value!r} is not finite; using {default}")
            return default
        parsed = int(as_float)
    if minimum is not None and parsed < minimum:
        CONFIG_WARNINGS.append(f"{name}={parsed} is below {minimum}; using {minimum}")
        parsed = minimum
    if maximum is not None and parsed > maximum:
        CONFIG_WARNINGS.append(f"{name}={parsed} is above {maximum}; using {maximum}")
        parsed = maximum
    return parsed


def env_float(
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    value = _raw(name)
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except ValueError:
        CONFIG_WARNINGS.append(f"{name}={value!r} is not a number; using {default}")
        return default
    if not math.isfinite(parsed):
        CONFIG_WARNINGS.append(f"{name}={value!r} is not finite; using {default}")
        return default
    if minimum is not None and parsed < minimum:
        CONFIG_WARNINGS.append(f"{name}={parsed} is below {minimum}; using {minimum}")
        parsed = minimum
    if maximum is not None and parsed > maximum:
        CONFIG_WARNINGS.append(f"{name}={parsed} is above {maximum}; using {maximum}")
        parsed = maximum
    return parsed


def env_list(name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Comma-separated list; blanks are dropped, order and case preserved."""
    value = _raw(name)
    if value is None or value == "":
        return default
    return tuple(part.strip() for part in value.split(",") if part.strip())


def env_id_list(name: str) -> tuple[int, ...]:
    """Comma-separated positive integer ids (Telegram user ids), deduplicated.

    Invalid entries are dropped with a warning (the others are kept).
    """
    ids: list[int] = []
    for part in env_list(name):
        try:
            value = int(part)
        except ValueError:
            value = 0
        if value <= 0 or value >= 2**53:
            CONFIG_WARNINGS.append(
                f"{name}: {part!r} is not a Telegram user id (a positive number);"
                " ignored"
            )
            continue
        if value not in ids:
            ids.append(value)
    return tuple(ids)


def env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    """One of ``choices`` (case-insensitive); anything else gives ``default``."""
    value = (env_str(name, default) or default).lower()
    if value not in choices:
        CONFIG_WARNINGS.append(
            f"{name}={value!r} is invalid (use {', '.join(choices)}); using {default!r}"
        )
        return default
    return value


def parse_rate_limits(raw: str | None, default: tuple[tuple[int, int], ...]):
    """Parse ``"1/10,3/60,5/3600"`` into ``((1, 10), (3, 60), (5, 3600))``.

    Each entry is ``<max requests>/<window seconds>``. Suffixes ``s``, ``m``,
    ``h`` and ``d`` are accepted on the window (``20/30d``). An empty string
    disables rate limiting; an invalid string keeps the default.
    """
    if raw is None:
        return default
    raw = raw.strip()
    if raw == "":
        return ()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    limits: list[tuple[int, int]] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            count_s, window_s = part.split("/", 1)
            window_s = window_s.strip().lower()
            mult = 1
            if window_s and window_s[-1] in units:
                mult = units[window_s[-1]]
                window_s = window_s[:-1]
            count = int(count_s.strip())
            window = int(float(window_s) * mult)
            if count < 1 or window < 1:
                raise ValueError(part)
            limits.append((count, window))
        except ValueError:
            CONFIG_WARNINGS.append(
                f"RATE_LIMITS entry {part!r} is invalid (expected N/SECONDS); "
                "keeping the default limits"
            )
            return default
    return tuple(sorted(limits, key=lambda item: item[1]))


def parse_headers(raw: str | None) -> dict[str, str]:
    """Parse ``'Header: Value|Other: Value'`` into a dict."""
    headers: dict[str, str] = {}
    if not raw:
        return headers
    for part in raw.split("|"):
        if ":" not in part:
            if part.strip():
                CONFIG_WARNINGS.append(f"YTDLP_HEADERS entry {part!r} has no ':'")
            continue
        key, value = part.split(":", 1)
        if key.strip():
            headers[key.strip()] = value.strip()
    return headers


# ---------------------------------------------------------------------------
# Core / Telegram
# ---------------------------------------------------------------------------
BOT_TOKEN: str | None = env_str("BOT_TOKEN")

# "polling" (default) or "webhook". Webhook mode additionally needs WEBHOOK_URL;
# without it the bot falls back to polling (and logs a warning).
MODE: str = (env_str("MODE", "polling") or "polling").lower()
if MODE not in ("polling", "webhook"):
    CONFIG_WARNINGS.append(
        f"MODE={MODE!r} is not 'polling' or 'webhook'; using polling"
    )
    MODE = "polling"

# Public HTTPS URL Telegram should POST updates to (webhook mode). Legacy
# values containing "{token}" or the token itself are still accepted.
WEBHOOK_URL: str | None = env_str("WEBHOOK_URL")
# Path served by the bot for webhook updates (the public URL must route here).
WEBHOOK_PATH: str = env_str("WEBHOOK_PATH", "/webhook") or "/webhook"
# Secret sent by Telegram in X-Telegram-Bot-Api-Secret-Token. When unset it is
# derived deterministically from BOT_TOKEN (stable across restarts/replicas).
WEBHOOK_SECRET: str | None = env_str("WEBHOOK_SECRET")


def webhook_secret() -> str | None:
    """Return the webhook secret token (1-256 chars of [A-Za-z0-9_-])."""
    if WEBHOOK_SECRET:
        return WEBHOOK_SECRET
    if not BOT_TOKEN:
        return None
    return hashlib.sha256(f"webhook:{BOT_TOKEN}".encode()).hexdigest()[:48]


HOST: str = env_str("HOST", "0.0.0.0") or "0.0.0.0"
PORT: int = env_int("PORT", 8080, minimum=1, maximum=65535)
WORKERS: int = env_int("WORKERS", 2, minimum=1, maximum=32)

# Bot API cloud limit for uploads is 50 MB (raise it only with a local Bot API server).
TELEGRAM_MAX_FILE_SIZE: int = env_int("TELEGRAM_MAX_FILE_SIZE", 50 * MIB, minimum=MIB)
# Telegram servers fetch media by URL only up to 20 MB (photos 5 MB).
TELEGRAM_URL_FETCH_MAX_SIZE: int = env_int(
    "TELEGRAM_URL_FETCH_MAX_SIZE", 20 * MIB, minimum=0
)
# Try letting Telegram fetch small progressive files server-side before
# downloading them locally (saves bandwidth/CPU when it works).
TELEGRAM_SERVER_FETCH: bool = env_bool("TELEGRAM_SERVER_FETCH", True)
TELEGRAM_API_TIMEOUT: float = env_float("TELEGRAM_API_TIMEOUT", 60.0, minimum=1.0)
TELEGRAM_UPLOAD_TIMEOUT: float = env_float(
    "TELEGRAM_UPLOAD_TIMEOUT", 300.0, minimum=1.0
)
# Max automatic retries on Telegram 429 (flood wait) / transient network errors.
TELEGRAM_MAX_RETRIES: int = env_int("TELEGRAM_MAX_RETRIES", 3, minimum=0, maximum=10)
# Seconds reactions stay disabled for a chat after Telegram refuses them.
REACTION_DISABLE_SECONDS: int = env_int("REACTION_DISABLE_SECONDS", 300, minimum=0)
# Base URL of the Bot API (set it to a local Bot API server to upload up to 2 GB).
TELEGRAM_API_BASE: str | None = env_str("TELEGRAM_API_BASE")

# ---------------------------------------------------------------------------
# Access control (src/access.py)
# ---------------------------------------------------------------------------
# Telegram user ids that are always administrators of the bot (comma
# separated): they approve groups and users. The GUI and the bot's admin
# commands add more; these cannot be removed there.
BOT_ADMIN_IDS: tuple[int, ...] = env_id_list("BOT_ADMIN_IDS")
# Defaults of the access policies, used until an administrator changes them
# from the GUI or with /criteri (the choice is stored in the database).
# Private chats: "open" (anyone), "approval" (unknown users ask the admins),
# "closed" (only users an admin authorised).
ACCESS_PRIVATE_POLICY: str = env_choice(
    "ACCESS_PRIVATE_POLICY", "approval", ("open", "approval", "closed")
)
# Groups and channels: "open" (anyone can add the bot), "approval" (an admin
# approves every group), "admins" (only bot admins can add it, others make it
# leave at once).
ACCESS_GROUP_POLICY: str = env_choice(
    "ACCESS_GROUP_POLICY", "approval", ("open", "approval", "admins")
)
# A group waiting for approval: "stay" (the bot stays and ignores its
# messages) or "leave" (it leaves; once approved it can be added again).
ACCESS_PENDING_GROUPS: str = env_choice(
    "ACCESS_PENDING_GROUPS", "stay", ("stay", "leave")
)

# ---------------------------------------------------------------------------
# Logging / health
# ---------------------------------------------------------------------------
# A level name (DEBUG, INFO, WARNING, ...): both processes pass it to logging,
# which raises on unknown names (the GUI would not start).
LOG_LEVEL: str = (env_str("LOG_LEVEL", "INFO") or "INFO").upper()
if LOG_LEVEL not in logging.getLevelNamesMapping():
    CONFIG_WARNINGS.append(
        f"LOG_LEVEL={LOG_LEVEL!r} is not a log level "
        "(DEBUG, INFO, WARNING, ERROR, CRITICAL); using INFO"
    )
    LOG_LEVEL = "INFO"
LOG_TO_FILE: bool = env_bool("LOG_TO_FILE", False)
LOG_FILE: str = env_str("LOG_FILE", os.path.join("data", "telegram_downloader.log"))
LOG_MAX_BYTES: int = env_int("LOG_MAX_BYTES", 5 * MIB, minimum=1024)
LOG_BACKUP_COUNT: int = env_int("LOG_BACKUP_COUNT", 5, minimum=0)
# Expose diagnostic details on /health (keep false in production).
HEALTH_DEBUG: bool = env_bool("HEALTH_DEBUG", False)

# ---------------------------------------------------------------------------
# Download (yt-dlp)
# ---------------------------------------------------------------------------
TMP_DIR: str = (
    env_str("TMP_DIR", "/tmp/telegram_downloader") or "/tmp/telegram_downloader"
)
KEEP_DOWNLOADED_FILES: bool = env_bool("KEEP_DOWNLOADED_FILES", False)
# Only run a plain yt-dlp download and upload its output verbatim (no remux,
# no transcode). Useful for debugging.
SIMPLE_YTDLP_ONLY: bool = env_bool("SIMPLE_YTDLP_ONLY", False)

EXTRACT_TIMEOUT: int = env_int("EXTRACT_TIMEOUT", 60, minimum=5)
DOWNLOAD_TIMEOUT: int = env_int("DOWNLOAD_TIMEOUT", 300, minimum=10)
# Hard cap for a raw download (before compression to TELEGRAM_MAX_FILE_SIZE).
MAX_DOWNLOAD_BYTES: int = env_int("MAX_DOWNLOAD_BYTES", 500 * MIB, minimum=MIB)
# Refuse media longer than this many seconds (0 = no limit).
MAX_DURATION_SECONDS: int = env_int("MAX_DURATION_SECONDS", 3600, minimum=0)
# Max media items delivered for a multi-item post (carousel, multi-video post).
MAX_ITEMS_PER_LINK: int = env_int("MAX_ITEMS_PER_LINK", 10, minimum=1, maximum=10)

# yt-dlp format selection. Defaults prefer Telegram-friendly H.264/AAC MP4 that
# fits the upload limit, falling back to the best available streams (which the
# worker then converts/compresses).
YTDLP_FORMAT: str | None = env_str("YTDLP_FORMAT")
YTDLP_FORMAT_SORT: str | None = env_str("YTDLP_FORMAT_SORT")
YTDLP_USER_AGENT: str | None = env_str("YTDLP_USER_AGENT")
YTDLP_COOKIES_PATH: str | None = env_str("YTDLP_COOKIES_PATH") or env_str(
    "YTDLP_COOKIES"
)
YTDLP_COOKIES = YTDLP_COOKIES_PATH  # backwards-compatible alias
YTDLP_COOKIES_FROM_BROWSER: str | None = env_str("YTDLP_COOKIES_FROM_BROWSER")
# Extra HTTP headers for yt-dlp, format 'Header: Value|Other: Value'.
YTDLP_HEADERS: str | None = env_str("YTDLP_HEADERS")
YTDLP_HEADERS_DICT: dict[str, str] = parse_headers(YTDLP_HEADERS)
# Optional impersonation target passed to --impersonate (e.g. "chrome").
YTDLP_IMPERSONATE: str | None = env_str("YTDLP_IMPERSONATE")
# Optional proxy for yt-dlp (e.g. "socks5://host:1080").
YTDLP_PROXY: str | None = env_str("YTDLP_PROXY")

# ---------------------------------------------------------------------------
# Cookie-less fallback (src/fallback) for TikTok and Instagram
# ---------------------------------------------------------------------------
# Use TikTok's player API when yt-dlp cannot serve a link without cookies
# (login wall, no media), and for photo slideshows, which yt-dlp cannot do.
TIKTOK_FALLBACK: bool = env_bool("TIKTOK_FALLBACK", True)
# Use Instagram's post page, then its embed page, when yt-dlp without cookies
# fails (login wall, rate limit, no media).
INSTAGRAM_FALLBACK: bool = env_bool("INSTAGRAM_FALLBACK", True)
# Also try the fallback when cookies are configured and yt-dlp fails (the
# fallback never sends cookies). TikTok slideshows always use it.
FALLBACK_WITH_COOKIES: bool = env_bool("FALLBACK_WITH_COOKIES", False)
# Total seconds the fallback may spend on one link (each HTTP request <= 10 s).
FALLBACK_TIMEOUT: float = env_float("FALLBACK_TIMEOUT", 20.0, minimum=5.0)
# Fallback requests allowed per platform per minute (in memory, per process).
FALLBACK_RATE_LIMIT: int = env_int("FALLBACK_RATE_LIMIT", 30, minimum=1)

# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
# Restrict accepted providers (yt-dlp extractor names such as "youtube",
# "twitter", "reddit", or site domains such as "vimeo.com"). Empty = every
# provider supported by yt-dlp (the generic extractor is never used).
ALLOWED_PROVIDERS: tuple[str, ...] = env_list("ALLOWED_PROVIDERS")
BLOCKED_PROVIDERS: tuple[str, ...] = env_list("BLOCKED_PROVIDERS")
# Accept profile/channel/playlist/album links (the first MAX_ITEMS_PER_LINK
# items are posted). Off by default: one link = one post.
ALLOW_COLLECTION_LINKS: bool = env_bool("ALLOW_COLLECTION_LINKS", False)
# When to answer links the bot cannot handle: "private" (default), "always",
# "never".
UNSUPPORTED_LINK_REPLY: str = (
    env_str("UNSUPPORTED_LINK_REPLY", "private") or "private"
).lower()
if UNSUPPORTED_LINK_REPLY not in ("private", "always", "never"):
    CONFIG_WARNINGS.append(
        f"UNSUPPORTED_LINK_REPLY={UNSUPPORTED_LINK_REPLY!r} is invalid; using 'private'"
    )
    UNSUPPORTED_LINK_REPLY = "private"
# At most this many links of a single message are checked and submitted.
MAX_LINKS_PER_MESSAGE: int = env_int("MAX_LINKS_PER_MESSAGE", 10, minimum=1, maximum=50)

# ---------------------------------------------------------------------------
# Media processing (ffmpeg)
# ---------------------------------------------------------------------------
WORKER_GENERATE_THUMBNAIL: bool = env_bool("WORKER_GENERATE_THUMBNAIL", True)
# libx264 presets (ffmpeg -preset): any other value makes every re-encode fail.
X264_PRESETS = (
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
    "placebo",
)
TRANSCODE_PRESET: str = (env_str("TRANSCODE_PRESET", "veryfast") or "veryfast").lower()
if TRANSCODE_PRESET not in X264_PRESETS:
    CONFIG_WARNINGS.append(
        f"TRANSCODE_PRESET={TRANSCODE_PRESET!r} is not an x264 preset "
        f"({', '.join(X264_PRESETS)}); using veryfast"
    )
    TRANSCODE_PRESET = "veryfast"
TRANSCODE_TIMEOUT: int = env_int("TRANSCODE_TIMEOUT", 900, minimum=30)
# Max concurrent ffmpeg transcodes (CPU heavy).
TRANSCODE_CONCURRENCY: int = env_int("TRANSCODE_CONCURRENCY", 1, minimum=1, maximum=8)
# Threads of each conversion; 0 = auto: the container's CPU budget (CPU limit
# included) split across TRANSCODE_CONCURRENCY, at most 16.
TRANSCODE_THREADS: int = env_int("TRANSCODE_THREADS", 0, minimum=0, maximum=64)
# Longest side (pixels) used when a size-targeted re-encode needs downscaling.
TRANSCODE_MAX_SIDE: int = env_int("TRANSCODE_MAX_SIDE", 1280, minimum=240)

# ---------------------------------------------------------------------------
# Queue, rate limits, duplicates
# ---------------------------------------------------------------------------
# Max queued + running requests per chat; further links are refused (only
# the new link — the chat is not blocked).
MAX_PENDING_PER_CHAT: int = env_int("MAX_PENDING_PER_CHAT", 3, minimum=1)
# Sliding windows per chat, "<max>/<seconds>" comma-separated. Empty disables.
_DEFAULT_RATE_LIMITS = ((1, 10), (3, 60), (5, 3600), (20, 30 * 86400))
RATE_LIMITS: tuple[tuple[int, int], ...] = parse_rate_limits(
    _raw("RATE_LIMITS"), _DEFAULT_RATE_LIMITS
)
# If the next free slot is at most this far away the link is accepted and
# processed automatically later; otherwise it is refused with a retry hint.
RATE_LIMIT_MAX_DEFER_SECONDS: int = env_int(
    "RATE_LIMIT_MAX_DEFER_SECONDS", 120, minimum=0
)
# Same chat + same (normalized) URL within this window is a duplicate.
DUPLICATE_WINDOW_SECONDS: int = env_int("DUPLICATE_WINDOW_SECONDS", 90 * 60, minimum=0)
DUPLICATE_DEFAULT = 90 * 60  # backwards-compatible name
# Minimum seconds between two rate-limit / duplicate notices to the same chat.
NOTIFY_RATE_THROTTLE_SECONDS: int = env_int(
    "NOTIFY_RATE_THROTTLE_SECONDS", 60, minimum=0
)
NOTIFY_DUPLICATE_THROTTLE_SECONDS: int = env_int(
    "NOTIFY_DUPLICATE_THROTTLE_SECONDS", 10 * 60, minimum=0
)

# On startup, keep processing requests persisted as 'queued' (true) or mark
# them 'aborted' (false).
WORKER_REHYDRATE_ON_START: bool = env_bool("WORKER_REHYDRATE_ON_START", True)
# How often the worker polls the DB queue for work queued by other processes
# (e.g. "requeue" from the admin GUI). Legacy name: WORKER_PERIODIC_REHYDRATE_SECONDS.
WORKER_POLL_SECONDS: float = env_float(
    "WORKER_POLL_SECONDS",
    env_float("WORKER_PERIODIC_REHYDRATE_SECONDS", 2.0, minimum=0.2),
    minimum=0.2,
)
WORKER_PERIODIC_REHYDRATE_SECONDS = WORKER_POLL_SECONDS  # backwards-compatible
# How often the worker publishes its heartbeat/status row for the GUI.
WORKER_HEARTBEAT_SECONDS: float = env_float(
    "WORKER_HEARTBEAT_SECONDS", 5.0, minimum=1.0
)
# Seconds to wait for running jobs on shutdown before cancelling them.
WORKER_SHUTDOWN_TIMEOUT: int = env_int("WORKER_SHUTDOWN_TIMEOUT", 30, minimum=0)
# Max attempts of a request: every claim counts (also a run cut short by a
# shutdown). Temporary errors are retried, and runs cut short by a crash
# resumed, only while fewer attempts were made.
WORKER_MAX_ATTEMPTS: int = env_int("WORKER_MAX_ATTEMPTS", 3, minimum=1)
# Base of the exponential backoff for retryable failures (30, 60, 120 s ...,
# capped at 15 minutes and never shorter than Telegram's retry_after).
WORKER_RETRY_BACKOFF_SECONDS: float = env_float(
    "WORKER_RETRY_BACKOFF_SECONDS", 30.0, minimum=1.0
)

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
# Journal mode of the SQLite database (REQUESTS_DB). "wal" (default) needs a
# local filesystem: its shared-memory index is not safe on network
# filesystems. "delete" or "truncate" (rollback journal, synchronous=FULL)
# for a database on NFS/SMB; a database already in WAL is switched back as
# soon as no other connection to it is open.
SQLITE_JOURNAL_MODES: tuple[str, ...] = ("wal", "delete", "truncate")
SQLITE_JOURNAL_MODE: str = (env_str("SQLITE_JOURNAL_MODE", "wal") or "wal").lower()
if SQLITE_JOURNAL_MODE not in SQLITE_JOURNAL_MODES:
    CONFIG_WARNINGS.append(
        f"SQLITE_JOURNAL_MODE={SQLITE_JOURNAL_MODE!r} is not one of "
        f"{', '.join(SQLITE_JOURNAL_MODES)}; using 'wal'"
    )
    SQLITE_JOURNAL_MODE = "wal"

# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------
# Delete event-log rows (table `updates`) older than this many days (0 = keep).
UPDATES_RETENTION_DAYS: int = env_int("UPDATES_RETENTION_DAYS", 14, minimum=0)
# Delete finished requests and their events older than this (0 = keep).
REQUESTS_RETENTION_DAYS: int = env_int("REQUESTS_RETENTION_DAYS", 0, minimum=0)
# With KEEP_DOWNLOADED_FILES, work directories older than this are still
# removed by the periodic TMP_DIR sweep (orphans are otherwise removed after 1 h).
TMP_RETENTION_HOURS: float = env_float("TMP_RETENTION_HOURS", 24.0, minimum=0.0)

# ---------------------------------------------------------------------------
# Admin GUI
# ---------------------------------------------------------------------------
# Poll interval used by the GUI to tail the DB event log.
GUI_DB_POLL_SECONDS: float = env_float("GUI_DB_POLL_SECONDS", 1.0, minimum=0.2)
# "Unlimit + requeue" in the GUI only requeues refusals younger than this.
GUI_REQUEUE_MAX_AGE_SECONDS: int = env_int(
    "GUI_REQUEUE_MAX_AGE_SECONDS", 86400, minimum=0
)


def validate() -> list[str]:
    """Return human-readable problems with the effective configuration."""
    problems = list(CONFIG_WARNINGS)
    if MODE == "webhook" and not WEBHOOK_URL:
        problems.append(
            "MODE=webhook but WEBHOOK_URL is not set: falling back to polling"
        )
    if YTDLP_COOKIES_FROM_BROWSER:
        problems.append(
            "YTDLP_COOKIES_FROM_BROWSER needs a browser profile inside the container; "
            "prefer YTDLP_COOKIES_PATH with an exported cookies.txt"
        )
    if YTDLP_COOKIES_PATH and not os.path.isfile(YTDLP_COOKIES_PATH):
        problems.append(f"YTDLP_COOKIES_PATH={YTDLP_COOKIES_PATH!r} does not exist")
    if TELEGRAM_MAX_FILE_SIZE > 50 * MIB and not TELEGRAM_API_BASE:
        problems.append(
            "TELEGRAM_MAX_FILE_SIZE is above 50 MB: this only works with a local "
            "Bot API server"
        )
    if TELEGRAM_MAX_FILE_SIZE > MAX_DOWNLOAD_BYTES:
        problems.append(
            "TELEGRAM_MAX_FILE_SIZE is above MAX_DOWNLOAD_BYTES: files larger than "
            "MAX_DOWNLOAD_BYTES are never downloaded, raise both together"
        )
    return problems


def summary() -> dict:
    """Non-secret settings, for startup logs and the admin GUI."""
    return {
        "mode": MODE,
        "webhook_configured": bool(WEBHOOK_URL),
        "workers": WORKERS,
        "telegram_max_file_size": TELEGRAM_MAX_FILE_SIZE,
        "telegram_server_fetch": TELEGRAM_SERVER_FETCH,
        "max_download_bytes": MAX_DOWNLOAD_BYTES,
        "max_duration_seconds": MAX_DURATION_SECONDS,
        "max_items_per_link": MAX_ITEMS_PER_LINK,
        "max_pending_per_chat": MAX_PENDING_PER_CHAT,
        "rate_limits": [list(item) for item in RATE_LIMITS],
        "rate_limit_max_defer_seconds": RATE_LIMIT_MAX_DEFER_SECONDS,
        "duplicate_window_seconds": DUPLICATE_WINDOW_SECONDS,
        "allowed_providers": list(ALLOWED_PROVIDERS),
        "blocked_providers": list(BLOCKED_PROVIDERS),
        "allow_collection_links": ALLOW_COLLECTION_LINKS,
        "local_bot_api": bool(TELEGRAM_API_BASE),
        "unsupported_link_reply": UNSUPPORTED_LINK_REPLY,
        "generate_thumbnail": WORKER_GENERATE_THUMBNAIL,
        "simple_ytdlp_only": SIMPLE_YTDLP_ONLY,
        "keep_downloaded_files": KEEP_DOWNLOADED_FILES,
        "transcode_concurrency": TRANSCODE_CONCURRENCY,
        "transcode_threads": TRANSCODE_THREADS or "auto",
        "worker_poll_seconds": WORKER_POLL_SECONDS,
        "sqlite_journal_mode": SQLITE_JOURNAL_MODE,
        "cookies_configured": bool(YTDLP_COOKIES_PATH or YTDLP_COOKIES_FROM_BROWSER),
        "proxy_configured": bool(YTDLP_PROXY),
        "tiktok_fallback": TIKTOK_FALLBACK,
        "instagram_fallback": INSTAGRAM_FALLBACK,
        "fallback_with_cookies": FALLBACK_WITH_COOKIES,
        "fallback_timeout": FALLBACK_TIMEOUT,
        "fallback_rate_limit": FALLBACK_RATE_LIMIT,
        "bot_admins_configured": len(BOT_ADMIN_IDS),
        "access_private_policy_default": ACCESS_PRIVATE_POLICY,
        "access_group_policy_default": ACCESS_GROUP_POLICY,
        "access_pending_groups_default": ACCESS_PENDING_GROUPS,
    }
