"""Local documents served under /docs/ for the console's header links (delegate_docs)."""
import base64
import hashlib
import os
import urllib.error
import urllib.request

import pytest

from delegate import delegate_docs as docs
from delegate.tests.helpers import call, make

PAGE = ('<!doctype html><html><head><style>b{color:red}</style><script>var a = 1;</script>'
        '<script src="assets/js/site.js" defer></script></head>'
        '<body><p style="--w:50%">x</p><button onclick="go()">y</button></body></html>')


def _sha(text):
    return "'sha256-%s'" % base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


@pytest.fixture
def tree(tmp_path, monkeypatch):
    (tmp_path / "HELP" / "assets" / "js").mkdir(parents=True)
    (tmp_path / "HELP" / "_src").mkdir()
    (tmp_path / "HELP" / "index.html").write_text(PAGE, encoding="utf-8")
    (tmp_path / "HELP" / "assets" / "js" / "site.js").write_text("1;", encoding="utf-8")
    (tmp_path / "HELP" / "_src" / "build.py").write_text("x = 1", encoding="utf-8")
    (tmp_path / "HELP" / "notes.py").write_text("x = 1", encoding="utf-8")
    (tmp_path / "orchestration-templates.html").write_text("<p>t</p>", encoding="utf-8")
    design = tmp_path / "DELEGATE_DESIGN"
    (design / "delegate-v3").mkdir(parents=True)
    (design / "private-notes").mkdir()
    (design / "DELEGATE_DESIGN.v9.md").write_text("# spec", encoding="utf-8")
    (design / "OTHER.md").write_text("no", encoding="utf-8")
    (design / "delegate-v3" / "Delegate.html").write_text("<p>proto</p>", encoding="utf-8")
    (design / "private-notes" / "a.md").write_text("no", encoding="utf-8")
    (tmp_path / "secret.md").write_text("no", encoding="utf-8")
    os.symlink(tmp_path / "secret.md", tmp_path / "HELP" / "leak.md")
    monkeypatch.setattr(docs, "ROOT", tmp_path)
    return tmp_path


def _get(e, path):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (e.app.port, path))
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def test_index_lists_only_the_documents_that_exist(tree):
    assert [d["key"] for d in docs.index()] == ["help", "templates"]
    assert docs.index()[0]["href"] == "/docs/HELP/index.html"
    (tree / "orchestration-templates.html").unlink()
    assert [d["key"] for d in docs.index()] == ["help"]
    assert docs.index(tree / "nowhere") == []


def test_only_the_listed_places_are_served(tree):
    ok = ["HELP/index.html", "HELP/assets/js/site.js", "orchestration-templates.html",
          "DELEGATE_DESIGN/DELEGATE_DESIGN.v9.md", "DELEGATE_DESIGN/delegate-v3/Delegate.html"]
    for rel in ok:
        assert docs.resolve(rel), rel
    no = ["", "HELP", "HELP/", "HELP/_src/build.py", "HELP/notes.py", "HELP/../secret.md", "HELP/%2e%2e/secret.md",
          "secret.md", "HELP/leak.md", "DELEGATE_DESIGN/OTHER.md", "DELEGATE_DESIGN/private-notes/a.md",
          "delegate/delegate_server.py", "HELP/.hidden.html", "HELP/missing.html"]
    for rel in no:
        assert docs.resolve(rel) is None, rel


def test_policy_allows_inline_text_only_by_its_hash():
    csp = docs.policy(PAGE.encode())
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert "default-src 'none'" in csp and "connect-src 'none'" in csp and "frame-ancestors 'none'" in csp
    script, style = [part for part in csp.split("; ") if part.startswith(("script-src", "style-src"))]
    assert _sha("var a = 1;") in script and _sha("go()") in script and "'unsafe-hashes'" in script
    assert _sha("b{color:red}") in style and _sha("--w:50%") in style and "'unsafe-hashes'" in style
    plain = docs.policy(b"<p>nothing inline</p>")
    assert "sha256" not in plain and "unsafe-hashes" not in plain
    assert "sha256" not in docs.policy(None)


def test_documents_need_no_session_and_carry_their_own_policy(tree):
    e = make()
    try:
        status, out, _ = call(e.app, "GET", "/api/docs", origin=None)
        assert status == 200 and [d["key"] for d in out["docs"]] == ["help", "templates"]

        status, body, headers = _get(e, "/docs/HELP/index.html")
        assert status == 200 and body.decode() == PAGE
        assert headers["Content-Type"].startswith("text/html")
        csp = headers["Content-Security-Policy"]
        assert "connect-src 'none'" in csp and _sha("var a = 1;") in csp and "unsafe-inline" not in csp
        assert headers["X-Frame-Options"] == "DENY" and headers["X-Content-Type-Options"] == "nosniff"

        status, _, headers = _get(e, "/docs/DELEGATE_DESIGN/DELEGATE_DESIGN.v9.md")
        assert status == 200 and headers["Content-Type"].startswith("text/plain")
        assert "sha256" not in headers["Content-Security-Policy"]

        for path in ("/docs/HELP/_src/build.py", "/docs/secret.md", "/docs/HELP/leak.md", "/docs/"):
            assert _get(e, path)[0] == 404, path

        # the console itself keeps its strict policy
        assert "script-src 'self';" in _get(e, "/")[2]["Content-Security-Policy"]
        assert call(e.app, "POST", "/docs/HELP/index.html", body={})[0] in (401, 403, 404, 405)
    finally:
        e.close()


def test_the_packaged_layout_has_no_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(docs, "ROOT", tmp_path)
    e = make()
    try:
        assert call(e.app, "GET", "/api/docs", origin=None)[1] == {"docs": []}
        assert _get(e, "/docs/HELP/index.html")[0] == 404
    finally:
        e.close()
