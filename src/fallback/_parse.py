"""Type-checked access to untrusted JSON (``json.loads`` output only)."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from typing import Any

from . import _net

_FORMAT_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")
TITLE_MAX_CHARS = 500
DESCRIPTION_MAX_CHARS = 2000


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in as_list(value) if isinstance(item, dict)]


def as_str(value: Any, limit: int | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if limit is not None and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def as_int(value: Any) -> int | None:
    """A non-negative integer (ints, integral floats, digit strings)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        return int(value)
    if isinstance(value, str) and value.isdigit() and len(value) <= 20:
        return int(value)
    return None


def as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    return None


def loads(text: str | bytes) -> Any:
    """``json.loads`` or None (never raises)."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def first_media_url(platform: str, urls: Iterable[Any]) -> str | None:
    """The first URL of ``urls`` on the platform's CDN allowlist."""
    for url in urls:
        if _net.media_url_allowed(platform, url):
            return str(url)
    return None


def format_id(value: Any, default: str) -> str:
    text = _FORMAT_ID_RE.sub("_", value).strip("_") if isinstance(value, str) else ""
    return text[:40] or default
