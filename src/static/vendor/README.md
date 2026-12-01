# Vendored assets of the admin console

Byte-exact copies of files published on npm, served by the GUI itself (no CDN at
runtime: the CSP allows `'self'` only). Do not edit them: `manifest.json` records the
version, the license and the sha384 of every file, and `scripts/vendor_assets.py check`
(also run by `tests/test_vendor_assets.py`) fails on any difference or on an unlisted
file.

| Directory | Package | Files |
|---|---|---|
| `bootstrap/` | [bootstrap](https://www.npmjs.com/package/bootstrap) 5.3.x (MIT) | `dist/css/bootstrap.min.css` (CSS only: no Bootstrap JavaScript is shipped), `LICENSE` |
| `bootstrap-icons/` | [bootstrap-icons](https://www.npmjs.com/package/bootstrap-icons) 1.x (MIT) | `font/bootstrap-icons.min.css`, `font/fonts/bootstrap-icons.woff2` (the `.woff` fallback is never fetched), `LICENSE` |
| `chart.js/` | [chart.js](https://www.npmjs.com/package/chart.js) 4.x (MIT) | `dist/chart.umd.min.js`, `LICENSE.md` |

The directory names carry no version: browsers refetch the files because every URL
ends with `?v=<asset version>`, a hash of every file under `src/static/`.

## Bumping a package

```bash
python scripts/vendor_assets.py update --latest          # newest 5.3.x / 1.x / 4.x
python scripts/vendor_assets.py update --package chart.js --version 4.6.2
python scripts/vendor_assets.py check
SMR_BROWSER_TESTS=required REQUESTS_DB=/tmp/smr-tests/requests.db \
  python -m pytest -q -m browser tests/browser
```

`update` downloads the tarball from `registry.npmjs.org` only, verifies its sha512
integrity, extracts the listed files (regular files only, no absolute paths, `..` or
links) and rewrites `manifest.json`. Commit the files and the manifest together, after
the browser tests pass in both themes.

## Trusted Types

The CSP enforces `require-trusted-types-for 'script'; trusted-types 'none'`, so any
string-to-HTML or string-to-script sink throws. Before committing a new Chart.js, check
that it uses none:

```bash
grep -c -E 'innerHTML|outerHTML|insertAdjacentHTML|document\.write|new Function|eval\(' \
  src/static/vendor/chart.js/chart.umd.min.js   # must print 0
```

Chart.js 4.6.2: 0 matches; the browser tests (`test_no_csp_or_trusted_types_violations`,
`test_view_contract`, which draws a chart) report no violation. If a future version
needs a sink, move the two Trusted Types directives to a separate
`Content-Security-Policy-Report-Only` header in `src/gui.py`, record the violating call
here, and keep the rest of the enforced policy unchanged.
