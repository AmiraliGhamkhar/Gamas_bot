"""Shared HTML security helpers.

Both the offline interactive learning page (:mod:`gamas_bot.learning_html`) and
the offline interactive review sheet (:mod:`gamas_bot.review_sheet_html`) render
a single self-contained file that must work with **zero** network requests and
must never execute model-authored markup.

The rules they share live here so neither feature module has to import
implementation details from the other:

* :func:`digest` / :func:`script_hash` -- the SHA-256 CSP source expression
  that pins one inline script block,
* :func:`content_security_policy` -- the strict offline policy
  (``default-src 'none'``, inline styles, data fonts, no network),
* :func:`escape_html` -- the single HTML-escaping primitive,
* :func:`safe_json_for_script` -- JSON that cannot break out of a
  ``<script>``/``application/json`` block.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
from typing import Any

__all__ = [
    "content_security_policy",
    "digest",
    "escape_html",
    "safe_json_for_script",
    "script_hash",
]


def digest(text: str) -> str:
    """The bare SHA-256 digest of ``text`` in CSP form (``sha256-<base64>``)."""
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


def script_hash(script_body: str) -> str:
    """The CSP source expression for an inline script block."""
    return "'" + digest(script_body) + "'"


def content_security_policy(script_body: str) -> str:
    """The strict offline CSP: one pinned script, inline styles, data fonts only.

    ``default-src 'none'`` blocks every network request. The one inline style
    is allowed inline because the templates set section colours with ``style=``
    attributes.
    """
    return (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        f"script-src {script_hash(script_body)}; "
        "font-src data:; img-src data:; "
        "base-uri 'none'; form-action 'none'; object-src 'none'; frame-ancestors 'none'"
    )


def escape_html(value: object) -> str:
    """Escape ``value`` for use in HTML text or a quoted attribute."""
    return html.escape(str(value), quote=True)


def safe_json_for_script(payload: dict[str, Any]) -> str:
    """Serialize JSON safely for embedding inside a ``<script>`` tag.

    ``<``, ``>``, ``&`` and the two Unicode line separators are escaped so the
    payload can never terminate the surrounding element or start a new tag.
    """
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
