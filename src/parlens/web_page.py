"""The viewer's page: web/page.html with the styles and scripts from the same folder put into it.

The browser gets one page with one style and one script, not a file for each part. So only this
script can run (its nonce, see PAGE_CSP in viewer_http.py), and a viewer that is still running while
Parlens is updated can't mix its old page with new scripts: the files are read once, at the start.

The scripts share their names, as if they were one file. A `const` or `let` can be used while the
page loads only below its own line, so the order counts. In the styles, later rules win.
"""

from __future__ import annotations

from pathlib import Path

STYLES = ("base.css", "theme-plain.css", "theme-soft.css", "theme-chat.css", "narrow.css")
SCRIPTS = (
    "token.js", "texts.js", "core.js", "layout.js", "messages.js", "stream.js", "logs.js", "rooms.js",
    "conversations.js", "controls.js", "quota.js", "update.js", "files.js", "start.js",
)

_FOLDER = Path(__file__).resolve().parent / "web"


def _read(*names: str) -> str:
    # As text: a checkout on Windows can have other line ends.
    return "".join((_FOLDER / name).read_text(encoding="utf-8") for name in names)


def _build() -> str:
    page = _read("page.html")
    for place, names in (("__PARLENS_STYLES__\n", STYLES), ("__PARLENS_SCRIPTS__\n", SCRIPTS)):
        before, after = page.split(place)
        page = before + _read(*names) + after
    return page


# __PARLENS_TOKEN__ and __PARLENS_NONCE__ are filled in for each load.
HTML_PAGE = _build()
