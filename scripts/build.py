#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build the single-file dashboard.

    python3 scripts/build.py            # -> dist/rivanna.html

The published page is one file because it lives in a shared web space next to
one JSON file, and every extra asset is another thing to chmod 644 after every
upload (see docs/DEPLOY.md for why that trap keeps biting). Inlining also means
the page has no partially-deployed state: either the new HTML is live or the
old one is.

Standard library only, and Python 3.6-compatible, because this also has to run
on the cluster when you rebuild there.
"""

from __future__ import print_function

import base64
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WEB = os.path.join(ROOT, "web")
DIST = os.path.join(ROOT, "dist")

# NO .htaccess IS EMITTED, and that is a finding rather than an omission.
#
# The plan was `Header set X-Robots-Tag "noindex"` so the JSON would be kept out
# of search indexes too: the page carries a <meta name="robots"> tag, but the
# JSON is a separate fetchable document with nowhere to put one.
#
# Tested against portal.cs.virginia.edu (Apache/2.4.52 Ubuntu) on 2026-08-02:
# that server's AllowOverride grants AuthConfig but NOT FileInfo, so any
# `Header` directive is rejected at parse time and Apache returns **500 for
# every file in the directory**, not just the one the directive targeted. In a
# shared `public_html` that takes down every other page the user has there.
#
# Two details that make it worse than it sounds, both observed:
#   * the failure is delayed. Requests kept returning 200 for a minute or so
#     after the file landed, so "I pushed it and checked, it was fine" is not
#     evidence of anything. Re-check a minute later.
#   * `<IfModule mod_headers.c>` does not help. The module IS loaded; the
#     rejection is the AllowOverride policy, which IfModule cannot test.
#
# So the HTML's <meta name="robots"> is the whole protection. The JSON is never
# hyperlinked, only fetched by script, which makes it unlikely to be indexed as
# a document. If that is not good enough, rename it to something unguessable
# via SNAP_PUBLISH_JSON rather than reaching for .htaccess again.


def read(path):
    with open(path, "rb") as fh:
        return fh.read().decode("utf-8")


def strip_module_syntax(js, drop_imports=True):
    """Turn an ES module into something that runs concatenated in one scope.

    Only `export` prefixes and relative imports are touched. The result still
    goes into `<script type="module">`, so top-level `await` and the module
    scope both survive: this is a bundler only in the loosest sense, and it is
    enough because there are exactly two files with one edge between them.
    """
    if drop_imports:
        js = re.sub(r"^\s*import\s+.*?from\s+['\"]\./.*?['\"];\s*$", "", js,
                    flags=re.MULTILINE)
    js = re.sub(r"^export\s+(?=(const|let|var|function|class|async)\b)", "", js,
                flags=re.MULTILINE)
    if re.search(r"^\s*(export|import)\s", js, flags=re.MULTILINE):
        raise SystemExit("build: unhandled import/export survived inlining")
    return js


def inline_fonts(css):
    """Rewrite `url(./fonts/x.woff2)` into a base64 data URI.

    The fonts are self-hosted rather than pulled from fonts.googleapis.com,
    which was handing every visitor's IP to Google from a University web space.
    They are embedded rather than shipped as five more files because the publish
    key on the web host is restricted to exactly two filenames, so anything that
    is not rivanna.html or rivanna.json cannot be pushed by the collector at
    all: a font that lives outside the page would have to be uploaded by hand
    and would silently 404 if anyone forgot.

    ~63 KB of woff2 becomes ~83 KB of base64, which is the price of the page
    staying one self-contained file.
    """
    def sub(m):
        path = os.path.join(WEB, m.group(1))
        if not os.path.exists(path):
            raise SystemExit("build: missing font %s" % path)
        with open(path, "rb") as fh:
            b64 = base64.b64encode(fh.read()).decode("ascii")
        return "url(data:font/woff2;base64,%s)" % b64

    css, n = re.subn(r"url\(\./(fonts/[\w.-]+\.woff2)\)", sub, css)
    if not n:
        raise SystemExit("build: no font url() found to inline")
    return css, n


def main():
    html = read(os.path.join(WEB, "index.html"))
    fonts, nfonts = inline_fonts(read(os.path.join(WEB, "fonts.css")))
    css = read(os.path.join(WEB, "styles.css"))
    catalog = strip_module_syntax(read(os.path.join(WEB, "catalog.js")))
    app = strip_module_syntax(read(os.path.join(WEB, "app.js")))

    # catalog first: app.js referenced it by import, and that edge becomes
    # source order once both live in one scope.
    bundle = catalog.rstrip() + "\n\n" + app.lstrip()

    with open(os.path.join(WEB, "favicon.svg"), "rb") as fh:
        favicon = "data:image/svg+xml;base64," + base64.b64encode(fh.read()).decode("ascii")

    subs = [
        (r'<link rel="stylesheet" href="\./fonts\.css">',
         "<style>\n" + fonts.strip() + "\n</style>"),
        (r'<link rel="stylesheet" href="\./styles\.css">',
         "<style>\n" + css.strip() + "\n</style>"),
        (r'<script type="module" src="\./app\.js"></script>',
         '<script type="module">\n' + bundle.strip() + "\n</script>"),
        (r'<link rel="icon" href="\./favicon\.svg" type="image/svg\+xml">',
         '<link rel="icon" href="%s" type="image/svg+xml">' % favicon),
    ]
    for pattern, replacement in subs:
        html, n = re.subn(pattern, lambda _m, r=replacement: r, html, count=1)
        if n != 1:
            raise SystemExit("build: could not find %s in index.html" % pattern)

    if not os.path.isdir(DIST):
        os.makedirs(DIST)
    out = os.path.join(DIST, "rivanna.html")
    with open(out, "wb") as fh:
        fh.write(html.encode("utf-8"))
    print("built %s (%.1f KB, %d fonts inlined)"
          % (out, len(html.encode("utf-8")) / 1024.0, nfonts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
