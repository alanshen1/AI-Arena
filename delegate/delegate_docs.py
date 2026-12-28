"""Local documentation the console links to.

The help site (HELP/), the pattern templates page and the design documents they link to sit next
to the `delegate` package in a development checkout.  They are served read-only under /docs/ so
the console can link to them: a page served over http cannot link to file://.

These pages are documents, not part of the application.  They need no session (a link opened in a
new tab cannot carry one) and they get a policy of their own instead of the console's: inline
scripts, styles and handlers are allowed only by the hash of the text found in the file, and
`connect-src 'none'` keeps any script in them from calling the Delegate API.

Where the files are absent (the packaged app does not carry them) the list is empty and the
console shows no link.
"""
import base64
import hashlib
import html
import os
import re
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(os.environ.get("DELEGATE_DOCS", Path(__file__).resolve().parent.parent))

# key, label in the console header, tooltip, entry page
ENTRIES = (
    ("help", "帮助", "AI Arena Delegate 设计故事", "HELP/index.html"),
    ("templates", "模板", "编排模式模板", "orchestration-templates.html"),
)

TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".md": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

_SCRIPT = re.compile(r"<script(?![^>]*\ssrc=)[^>]*>(.*?)</script>", re.S | re.I)
_STYLE = re.compile(r"<style[^>]*>(.*?)</style>", re.S | re.I)
_STYLE_ATTR = re.compile(r"""\sstyle=(?:"([^"]*)"|'([^']*)')""", re.I)
_HANDLER = re.compile(r"""\son[a-z]+=(?:"([^"]*)"|'([^']*)')""", re.I)


def _allowed(parts):
    """Which paths under ROOT may be served.  Everything else is 404."""
    if not parts or any(p in ("", ".", "..") or p.startswith((".", "_")) for p in parts):
        return False
    if parts == ("orchestration-templates.html",):
        return True
    if parts[0] == "HELP":
        return len(parts) > 1
    if parts[0] == "DELEGATE_DESIGN":
        # the documents the help site links to: the spec and its reviews, and the prototype folder
        if len(parts) == 2:
            return parts[1].startswith("DELEGATE_DESIGN.")
        return parts[1] == "delegate-v3"
    return False


def resolve(rel, root=None):
    """The file for /docs/<rel> and its content type, or None."""
    root = Path(root or ROOT)
    parts = tuple(unquote(rel).split("/"))
    if not _allowed(parts):
        return None
    kind = TYPES.get(Path(parts[-1]).suffix.lower())
    if kind is None:
        return None
    target = root.joinpath(*parts)
    try:
        real = target.resolve(strict=True)
        real.relative_to((root / parts[0]).resolve(strict=True))    # a link must not lead outside
    except (OSError, ValueError):
        return None
    if not real.is_file():
        return None
    return real, kind


def index(root=None):
    """Entries whose page exists, for GET /api/docs."""
    out = []
    for key, label, title, rel in ENTRIES:
        if resolve(rel, root):
            out.append({"key": key, "label": label, "title": title, "href": "/docs/" + rel})
    return out


def _hashes(texts):
    seen = []
    for text in texts:
        token = "'sha256-%s'" % base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()
        if token not in seen:
            seen.append(token)
    return seen


def policy(body=None):
    """The Content-Security-Policy for one document.  `body` is the bytes of an HTML page."""
    scripts, styles, attrs = [], [], False
    if body is not None:
        text = body.decode("utf-8", "replace")
        handlers = [html.unescape(a or b) for a, b in _HANDLER.findall(text)]
        style_attrs = [html.unescape(a or b) for a, b in _STYLE_ATTR.findall(text)]
        scripts = _hashes(_SCRIPT.findall(text) + handlers)
        styles = _hashes(_STYLE.findall(text) + style_attrs)
        if handlers:
            scripts.append("'unsafe-hashes'")
        if style_attrs:
            styles.append("'unsafe-hashes'")
    return ("default-src 'none'; script-src 'self' %s; style-src 'self' %s; img-src 'self' data:; "
            "font-src 'self' data:; connect-src 'none'; object-src 'none'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"
            % (" ".join(scripts), " ".join(styles))).replace("  ", " ").replace(" ;", ";")
