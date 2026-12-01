"""The vendored third-party assets (src/static/vendor) and scripts/vendor_assets.py."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import re
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "static"
VENDOR = STATIC / "vendor"
TEMPLATES = ROOT / "src" / "templates"


@pytest.fixture(scope="module")
def vendor_assets():
    spec = importlib.util.spec_from_file_location(
        "_vendor_assets_under_test", ROOT / "scripts" / "vendor_assets.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def manifest():
    return json.loads((VENDOR / "manifest.json").read_text(encoding="utf-8"))


def test_the_vendored_files_match_the_manifest(vendor_assets):
    assert vendor_assets.check() == []
    assert vendor_assets.main(["check"]) == 0


def test_every_package_has_a_version_and_a_license(manifest):
    names = {package["name"]: package for package in manifest["packages"]}
    assert set(names) == {"bootstrap", "bootstrap-icons", "chart.js"}
    for package in manifest["packages"]:
        assert package["license"] == "MIT"
        assert package["source"] == "npm"
        assert re.fullmatch(r"\d+\.\d+\.\d+", package["version"])
        assert any("LICENSE" in item["to"] for item in package["files"])
    assert names["bootstrap"]["version"].startswith("5.3.")
    assert names["bootstrap-icons"]["version"].startswith("1.")
    assert names["chart.js"]["version"].startswith("4.")
    # no version in the directory names: ?v=<asset version> busts caches
    for package in manifest["packages"]:
        for item in package["files"]:
            assert not re.search(r"\d+\.\d+", item["to"].split("/")[0])


def test_the_manifest_is_written_as_the_script_writes_it(manifest):
    text = (VENDOR / "manifest.json").read_text(encoding="utf-8")
    assert text == json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def test_manifest_files_are_used_by_the_pages(manifest):
    pages = (STATIC / "index.html").read_text(encoding="utf-8")
    pages += "".join(
        path.read_text(encoding="utf-8") for path in TEMPLATES.glob("*.html")
    )
    for package in manifest["packages"]:
        for item in package["files"]:
            target = item["to"]
            if "/fonts/" in target or "LICENSE" in target:
                continue
            assert f"static/vendor/{target}?v=" in pages, target


def test_index_references_exist_on_disk():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    references = re.findall(r'(?:href|src)="(static/[^"?]+)', index)
    assert len(references) >= 7
    for reference in references:
        assert (STATIC / reference.removeprefix("static/")).is_file(), reference


def test_the_icon_font_is_the_one_the_css_loads():
    css = (VENDOR / "bootstrap-icons" / "bootstrap-icons.min.css").read_text()
    assert "fonts/bootstrap-icons.woff2" in css
    assert (VENDOR / "bootstrap-icons" / "fonts" / "bootstrap-icons.woff2").is_file()


def test_no_bootstrap_javascript_and_chart_js_has_no_html_sinks():
    assert not list(VENDOR.rglob("bootstrap*.js"))
    chart = (VENDOR / "chart.js" / "chart.umd.min.js").read_text(encoding="utf-8")
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "new Function",
        "eval(",
    ):
        assert sink not in chart, sink


def test_check_reports_every_kind_of_problem(vendor_assets, tmp_path):
    work = tmp_path / "vendor"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "a.css").write_text("a")
    (work / "pkg" / "b.css").write_text("b")
    (work / "stray.js").write_text("x")
    manifest = {
        "packages": [
            {
                "name": "pkg",
                "version": "1.0.0",
                "license": "MIT",
                "source": "npm",
                "files": [
                    {
                        "from": "a.css",
                        "to": "pkg/a.css",
                        "sha384": vendor_assets.sha384(b"a"),
                    },
                    {"from": "b.css", "to": "pkg/b.css", "sha384": "wrong"},
                    {"from": "c.css", "to": "pkg/c.css", "sha384": "x"},
                    {"from": "../evil", "to": "../evil", "sha384": "x"},
                ],
            }
        ]
    }
    (work / "manifest.json").write_text(json.dumps(manifest))
    problems = vendor_assets.check(work)
    text = "\n".join(problems)
    assert "sha384 mismatch for pkg/b.css" in text
    assert "missing file pkg/c.css" in text
    assert "unsafe path '../evil'" in text
    assert "unlisted file stray.js" in text
    assert not any("pkg/a.css" in problem for problem in problems)


@pytest.mark.parametrize("path", ["/abs", "../up", "a/../b", "a//b", "a\\b", "", "./a"])
def test_unsafe_paths_are_refused(vendor_assets, path):
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets.safe_relative(path)


def test_integrity_is_checked(vendor_assets):
    data = b"tarball"
    good = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    vendor_assets.verify_integrity(data, good)
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets.verify_integrity(b"other", good)
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets.verify_integrity(data, "sha1-abc")


def make_tarball(
    path: Path, members: dict[str, bytes], links: dict[str, str] | None = None
):
    with tarfile.open(path, "w:gz") as archive:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            archive.addfile(info)


def test_only_listed_regular_files_are_extracted(vendor_assets, tmp_path):
    tarball = tmp_path / "pkg.tgz"
    make_tarball(
        tarball,
        {"package/dist/a.css": b"a", "package/other.txt": b"x"},
        links={"package/link.css": "/etc/passwd"},
    )
    out = tmp_path / "out"
    found = vendor_assets.extract_files(tarball, ["dist/a.css"], out)
    assert found["dist/a.css"].read_bytes() == b"a"
    assert not (out / "package" / "other.txt").exists()
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets.extract_files(tarball, ["link.css"], tmp_path / "out2")
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets.extract_files(tarball, ["missing.css"], tmp_path / "out3")


def test_latest_keeps_the_major_and_for_bootstrap_the_minor(vendor_assets):
    versions = ["5.3.1", "5.3.9", "5.4.0", "6.0.0-alpha.2", "4.6.2", "5.3.10-beta"]
    assert vendor_assets.newest_matching("bootstrap", "5.3.2", versions) == "5.3.9"
    assert (
        vendor_assets.newest_matching("chart.js", "4.4.0", ["4.4.1", "4.6.2", "5.0.0"])
        == "4.6.2"
    )
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets.newest_matching("chart.js", "4.4.0", ["5.0.0"])


def test_downloads_only_from_the_npm_registry(vendor_assets):
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets._get("https://example.com/package.tgz")
    with pytest.raises(vendor_assets.VendorError):
        vendor_assets._get("http://registry.npmjs.org/bootstrap")


def test_update_replaces_the_files_and_rewrites_the_manifest(
    vendor_assets, tmp_path, monkeypatch
):
    work = tmp_path / "vendor"
    work.mkdir()
    (work / "manifest.json").write_text(
        json.dumps(
            {
                "packages": [
                    {
                        "name": "pkg",
                        "version": "1.0.0",
                        "license": "MIT",
                        "source": "npm",
                        "files": [
                            {"from": "dist/a.css", "to": "pkg/a.css", "sha384": ""}
                        ],
                    }
                ]
            }
        )
    )
    tarball = tmp_path / "pkg.tgz"
    make_tarball(tarball, {"package/dist/a.css": b"new"})
    data = tarball.read_bytes()
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()

    def fake_get(url, *, limit=0):
        if url.endswith(".tgz"):
            return data
        assert url == "https://registry.npmjs.org/pkg/1.1.0"
        return json.dumps(
            {
                "dist": {
                    "tarball": "https://registry.npmjs.org/pkg/-/pkg-1.1.0.tgz",
                    "integrity": integrity,
                },
                "license": "MIT",
            }
        ).encode()

    monkeypatch.setattr(vendor_assets, "_get", fake_get)
    assert vendor_assets.update(
        package_name="pkg", version="1.1.0", vendor_dir=work
    ) == ["pkg@1.1.0"]
    assert (work / "pkg" / "a.css").read_bytes() == b"new"
    manifest = json.loads((work / "manifest.json").read_text())
    assert manifest["packages"][0]["version"] == "1.1.0"
    assert vendor_assets.check(work) == []
