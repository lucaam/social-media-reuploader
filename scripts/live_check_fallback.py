#!/usr/bin/env python3
"""Manual live check of the cookie-less fallback (src.fallback). NOT run by CI.

Asks TikTok's player API and Instagram's post and embed pages for the public
test posts of the research (or the URLs given on the command line) and
checks what each backend returns. With ``--fetch`` it also requests the
first KiB of every media URL (with the dict's headers, and the chosen video
URL without headers, as Telegram would).

usage (from the repository root):
    python scripts/live_check_fallback.py [--fetch] [--json] [URL ...]

Exit code 0 when every expectation holds, 1 otherwise. Network required;
the requests are the ones the bot would make (no cookies, the configured
YTDLP_PROXY / YTDLP_USER_AGENT apply).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import downloader, fallback, http_client
from src.fallback import _net, instagram, tiktok


@dataclass(frozen=True)
class Case:
    url: str
    platform: str
    kinds: tuple[str, ...] | None  # expected item kinds; None: anything
    unavailable: bool = False


T = "https://www.tiktok.com/@/{}/{}"
I = "https://www.instagram.com/{}/{}/"
CASES = (
    Case(T.format("video", "6742501081818877190"), "tiktok", ("video",)),
    Case(T.format("video", "7059698374567611694"), "tiktok", ("video",)),
    Case(
        T.format("photo", "7240568259186019630"),
        "tiktok",
        ("image",) * 16 + ("audio",),
    ),
    Case(
        T.format("photo", "7553302113757990166"), "tiktok", ("image", "image", "audio")
    ),
    Case(T.format("video", "7000000000000000001"), "tiktok", None, unavailable=True),
    Case(I.format("p", "DgQWHpclwoG"), "instagram", ("image",)),
    Case(I.format("reel", "DgXP8n6oG3b"), "instagram", ("video",)),
    Case(I.format("p", "BQ0eAlwhDrw"), "instagram", ("video",) * 3),
)


def kinds_of(info: dict[str, Any]) -> tuple[str, ...]:
    entries = info["entries"] if info.get("_type") == "playlist" else [info]
    out = []
    for entry in entries:
        if entry.get("format_id") == downloader.IMAGE_FORMAT_ID:
            out.append("image")
        elif entry.get("vcodec") == "none":
            out.append("audio")
        else:
            out.append("video")
    return tuple(out)


def entries_of(info: dict[str, Any]) -> list[dict[str, Any]]:
    return info["entries"] if info.get("_type") == "playlist" else [info]


async def fetch_head(url: str, headers: dict[str, str]) -> str:
    session = await http_client.get_session()
    try:
        async with session.get(
            url,
            headers={**headers, "Range": "bytes=0-1023"},
            allow_redirects=True,
            timeout=http_client.request_timeout(20),
        ) as resp:
            await resp.content.read(1024)
            return f"{resp.status} {resp.headers.get('Content-Type', '?')}"
    except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        return f"error {type(exc).__name__}"


async def run_backend(name: str, runner, case: Case) -> tuple[str, Any]:
    fetcher = _net.Fetcher(
        case.platform,
        _net.Budget(),
        deadline=time.monotonic() + 20,
        proxy_url=_net.proxy()[1],
    )
    try:
        return "ok", await runner(fetcher, case.url)
    except downloader.ContentUnavailable as exc:
        return "unavailable", exc.detail
    except _net.Failure as failure:
        return failure.code, failure.detail


async def check(case: Case, fetch: bool) -> tuple[bool, dict[str, Any]]:
    report: dict[str, Any] = {"url": case.url}
    ok = True
    backends = (
        [("tiktok_player", tiktok.extract)]
        if case.platform == "tiktok"
        else [
            ("instagram_page", instagram.extract_page),
            ("instagram_embed", instagram.extract_embed),
        ]
    )
    for name, runner in backends:
        started = time.monotonic()
        outcome, value = await run_backend(name, runner, case)
        entry: dict[str, Any] = {
            "outcome": outcome,
            "seconds": round(time.monotonic() - started, 2),
        }
        if outcome == "ok":
            kinds = kinds_of(value)
            entry["kinds"] = list(kinds)
            first = entries_of(value)[0]
            entry["first"] = {
                key: first.get(key)
                for key in (
                    "format_id",
                    "vcodec",
                    "acodec",
                    "width",
                    "height",
                    "filesize",
                )
            }
            entry["hosts"] = sorted(
                {urlsplit(e["url"]).hostname for e in entries_of(value)}
            )
            if case.kinds is not None and kinds != case.kinds:
                ok = False
                entry["expected"] = list(case.kinds)
            if fetch:
                entry["fetch"] = [
                    await fetch_head(e["url"], e.get("http_headers") or {})
                    for e in entries_of(value)
                ]
                if any(not r.startswith(("200", "206")) for r in entry["fetch"]):
                    ok = False
                if case.platform == "tiktok" and kinds == ("video",):
                    entry["fetch_without_headers"] = await fetch_head(value["url"], {})
        elif not (case.unavailable and outcome == "unavailable"):
            ok = False
        report[name] = entry
    # the public entry point too (policy, budget, metrics, log line)
    try:
        info = await fallback.extract(case.url, case.platform, "/tmp", timeout=20)
        report["extract"] = "none" if info is None else info.get("_smr_backend")
    except downloader.ContentUnavailable:
        report["extract"] = "unavailable"
    if case.unavailable and report["extract"] != "unavailable":
        ok = False
    if not case.unavailable and report["extract"] in ("none", "unavailable"):
        ok = False
    report["result"] = "OK" if ok else "FAIL"
    return ok, report


async def main_async(args: argparse.Namespace) -> int:
    cases = list(CASES)
    if args.urls:
        cases = []
        for url in args.urls:
            platform = fallback.platform_of(None, url)
            if platform is None:
                print(f"not a TikTok/Instagram link: {url}", file=sys.stderr)
                return 2
            cases.append(Case(url, platform, None))
    failures = 0
    try:
        for case in cases:
            ok, report = await check(case, args.fetch)
            failures += not ok
            if args.json:
                print(json.dumps(report, ensure_ascii=False))
            else:
                print(f"[{report['result']}] {case.url}")
                for key, value in report.items():
                    if key not in ("url", "result"):
                        print(f"    {key}: {value}")
    finally:
        await http_client.close_session()
    print(f"{len(cases) - failures}/{len(cases)} OK", file=sys.stderr)
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fetch", action="store_true", help="request the media too")
    parser.add_argument("--json", action="store_true", help="one JSON line per link")
    parser.add_argument(
        "urls", nargs="*", help="links to check instead of the test posts"
    )
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
