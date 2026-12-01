#!/usr/bin/env python3
"""Self-hosted third-party assets of the admin GUI (src/static/vendor/).

The files under ``src/static/vendor/<name>/`` are byte-exact copies of files
published on npm. ``manifest.json`` (next to them) lists, per package, the
version, the license and every file copied (``from`` = path inside the npm
package, ``to`` = path under vendor/) with its sha384 (base64, the SRI
format).

Commands (standard library only; nothing runs at image build time):

``check``
    Offline. Every ``to`` file exists and matches its sha384, and no file
    other than the listed ones, ``manifest.json`` and ``README.md`` exists
    under vendor/. Exit status 1 lists the problems.
``update [--package NAME] [--version X] [--latest]``
    Downloads the npm tarball of each package (or of NAME only) from
    registry.npmjs.org, verifies its sha512 integrity, extracts only the
    listed files (``tarfile`` with ``filter="data"``; absolute paths, ``..``
    and links are refused), writes them, and rewrites the manifest with the
    new version and hashes. ``--latest`` picks the newest release with the
    same major.minor (bootstrap) or major (the others) as the manifest.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import posixpath
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = ROOT / "src" / "static" / "vendor"
MANIFEST_NAME = "manifest.json"
EXTRA_FILES = frozenset({MANIFEST_NAME, "README.md"})
REGISTRY = "https://registry.npmjs.org"
TIMEOUT_SECONDS = 60
MAX_TARBALL_BYTES = 50 * 1024 * 1024
# Packages that keep their minor version on --latest (the others keep only
# the major): Bootstrap 5.3 is the version the console is designed for.
SAME_MINOR = frozenset({"bootstrap"})
_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,213}$")


class VendorError(Exception):
    """A problem that stops an update (bad metadata, hash mismatch, ...)."""


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
def sha384(data: bytes) -> str:
    return base64.b64encode(hashlib.sha384(data).digest()).decode("ascii")


def load_manifest(vendor_dir: Path = VENDOR_DIR) -> dict[str, Any]:
    return json.loads((vendor_dir / MANIFEST_NAME).read_text(encoding="utf-8"))


def write_manifest(manifest: Mapping[str, Any], vendor_dir: Path = VENDOR_DIR) -> None:
    text = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False)
    (vendor_dir / MANIFEST_NAME).write_text(text + "\n", encoding="utf-8")


def safe_relative(path: str) -> PurePosixPath:
    """A relative POSIX path without ``..``, or ``VendorError``."""
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        raise VendorError(f"invalid path {path!r}")
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in ("..", "") for part in pure.parts):
        raise VendorError(f"unsafe path {path!r}")
    if posixpath.normpath(path) != path:
        raise VendorError(f"path is not normalized: {path!r}")
    return pure


def _files(package: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    files = package.get("files")
    return list(files) if isinstance(files, list) else []


def check(vendor_dir: Path = VENDOR_DIR) -> list[str]:
    """Problems of the vendored files (empty list when everything matches)."""
    problems: list[str] = []
    try:
        manifest = load_manifest(vendor_dir)
    except (OSError, ValueError) as exc:
        return [f"cannot read {MANIFEST_NAME}: {exc}"]
    listed: set[str] = set()
    packages = manifest.get("packages")
    if not isinstance(packages, list) or not packages:
        return [f"{MANIFEST_NAME} has no packages"]
    for package in packages:
        name = package.get("name", "?")
        for key in ("name", "version", "license", "source"):
            if not package.get(key):
                problems.append(f"{name}: missing {key!r}")
        if not _files(package):
            problems.append(f"{name}: no files")
        for item in _files(package):
            target = item.get("to")
            try:
                safe_relative(item.get("from"))
                relative = safe_relative(target)
            except VendorError as exc:
                problems.append(f"{name}: {exc}")
                continue
            listed.add(str(relative))
            path = vendor_dir / relative
            if not path.is_file() or path.is_symlink():
                problems.append(f"{name}: missing file {relative}")
                continue
            actual = sha384(path.read_bytes())
            if actual != item.get("sha384"):
                problems.append(
                    f"{name}: sha384 mismatch for {relative}"
                    f" (manifest {item.get('sha384')!r}, file {actual!r})"
                )
    for path in sorted(vendor_dir.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            continue
        relative = path.relative_to(vendor_dir).as_posix()
        if relative not in listed and relative not in EXTRA_FILES:
            problems.append(f"unlisted file {relative}")
    return problems


# ---------------------------------------------------------------------------
# npm registry
# ---------------------------------------------------------------------------
def _get(url: str, *, limit: int = MAX_TARBALL_BYTES) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "registry.npmjs.org":
        raise VendorError(f"refusing to download from {url!r}")
    request = urllib.request.Request(
        url, headers={"Accept": "application/json, application/octet-stream"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise VendorError(f"{url} is larger than {limit} bytes")
    return data


def _get_json(url: str) -> dict[str, Any]:
    data = json.loads(_get(url, limit=MAX_TARBALL_BYTES))
    if not isinstance(data, dict):
        raise VendorError(f"unexpected answer from {url}")
    return data


def _release(version: str) -> tuple[int, int, int] | None:
    match = _RELEASE.match(version)
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def newest_matching(name: str, current: str, versions: Iterable[str]) -> str:
    """Newest stable release with the same major (and minor for SAME_MINOR)."""
    base = _release(current)
    if base is None:
        raise VendorError(f"{name}: the manifest version {current!r} is not X.Y.Z")
    width = 2 if name in SAME_MINOR else 1
    candidates = [
        release
        for release in (_release(version) for version in versions)
        if release is not None and release[:width] == base[:width]
    ]
    if not candidates:
        raise VendorError(f"{name}: no release matches {current}")
    return ".".join(str(part) for part in max(candidates))


def resolve_latest(name: str, current: str) -> str:
    metadata = _get_json(f"{REGISTRY}/{urllib.parse.quote(name, safe='')}")
    return newest_matching(name, current, (metadata.get("versions") or {}).keys())


def verify_integrity(data: bytes, integrity: str) -> None:
    """Check a sha512 SRI string (``sha512-<base64>``) against ``data``."""
    for token in (integrity or "").split():
        algorithm, _, expected = token.partition("-")
        if algorithm == "sha512":
            actual = base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")
            if actual != expected:
                raise VendorError("the tarball does not match its sha512 integrity")
            return
    raise VendorError(f"no sha512 integrity in {integrity!r}")


def extract_files(
    tarball: Path, members: Iterable[str], destination: Path
) -> dict[str, Path]:
    """Extract ``package/<member>`` regular files only; ``{member: path}``."""
    wanted = {f"package/{safe_relative(member)}": member for member in members}
    found: dict[str, Path] = {}
    with tarfile.open(tarball, mode="r:gz") as archive:
        for info in archive.getmembers():
            member = wanted.get(info.name)
            if member is None:
                continue
            if not info.isfile() or info.issym() or info.islnk():
                raise VendorError(f"{info.name} is not a regular file")
            archive.extract(info, path=destination, filter="data")
            found[member] = destination / info.name
    missing = sorted(set(wanted.values()) - set(found))
    if missing:
        raise VendorError(f"not in the tarball: {', '.join(missing)}")
    return found


def update_package(
    package: dict[str, Any], version: str, vendor_dir: Path = VENDOR_DIR
) -> None:
    """Download ``version`` of the package and replace its vendored files."""
    name = str(package["name"])
    if not _NAME.match(name):
        raise VendorError(f"invalid package name {name!r}")
    if not _release(version):
        raise VendorError(f"{name}: invalid version {version!r}")
    metadata = _get_json(
        f"{REGISTRY}/{urllib.parse.quote(name, safe='')}/{urllib.parse.quote(version)}"
    )
    dist = metadata.get("dist") or {}
    tarball_url, integrity = dist.get("tarball"), dist.get("integrity")
    if not isinstance(tarball_url, str) or not isinstance(integrity, str):
        raise VendorError(f"{name}@{version}: no tarball or integrity in the metadata")
    files = _files(package)
    targets = {str(item["from"]): safe_relative(item["to"]) for item in files}
    with tempfile.TemporaryDirectory(prefix="smr-vendor-") as tmp:
        work = Path(tmp)
        archive = work / "package.tgz"
        data = _get(tarball_url)
        verify_integrity(data, integrity)
        archive.write_bytes(data)
        extracted = extract_files(archive, targets, work / "out")
        for item in files:
            source = extracted[str(item["from"])]
            target = vendor_dir / targets[str(item["from"])]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            item["sha384"] = sha384(target.read_bytes())
    package["version"] = version
    package["source"] = "npm"
    if isinstance(metadata.get("license"), str):
        package["license"] = metadata["license"]


def update(
    *,
    package_name: str | None = None,
    version: str | None = None,
    latest: bool = False,
    vendor_dir: Path = VENDOR_DIR,
) -> list[str]:
    """Update the vendored packages; returns ``name@version`` lines."""
    manifest = load_manifest(vendor_dir)
    packages = [
        package
        for package in manifest.get("packages", [])
        if package_name is None or package.get("name") == package_name
    ]
    if not packages:
        raise VendorError(f"no package {package_name!r} in the manifest")
    if version is not None and package_name is None:
        raise VendorError("--version needs --package")
    done = []
    for package in packages:
        target = version or (
            resolve_latest(package["name"], package["version"])
            if latest
            else package["version"]
        )
        update_package(package, target, vendor_dir)
        done.append(f"{package['name']}@{target}")
    write_manifest(manifest, vendor_dir)
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="verify the vendored files (offline)")
    upd = commands.add_parser("update", help="download and verify from npm")
    upd.add_argument("--package", help="only this package (manifest name)")
    upd.add_argument("--version", help="exact version (needs --package)")
    upd.add_argument("--latest", action="store_true", help="newest compatible release")
    args = parser.parse_args(argv)
    if args.command == "check":
        problems = check()
        for problem in problems:
            print(f"error: {problem}")
        if not problems:
            print("vendored assets: OK")
        return 1 if problems else 0
    try:
        for line in update(
            package_name=args.package, version=args.version, latest=args.latest
        ):
            print(f"updated {line}")
    except (VendorError, OSError, ValueError, tarfile.TarError) as exc:
        print(f"error: {exc}")
        return 1
    problems = check()
    for problem in problems:
        print(f"error: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
