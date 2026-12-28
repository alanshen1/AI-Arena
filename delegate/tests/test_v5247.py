"""v5.24.7: a tool whose CLI has no login shows "未登录" in the header quota bar instead of vanishing."""
import stat
import sys
from pathlib import Path

import pytest

from delegate import delegate_usage as usage

STATIC = Path(__file__).resolve().parents[1] / "static"
COST_ONLY = "Estimated cost:        $0.0000\\nTotal duration (API):  0s\\nUsage:                 0 input, 0 output"


def fake_claude(tmp_path, logged_in, result=COST_ONLY, auth_text=None):
    """A stand-in `claude`: `-p /usage` exits 0 with `result`; `auth status` answers like the real CLI
    (exit 1 when logged out)."""
    exe = tmp_path / "claude"
    auth = auth_text if auth_text is not None else '{"loggedIn": %s, "authMethod": "none"}' % ("true" if logged_in else "false")
    exe.write_text(
        "#!%s -B\n"
        "import json, sys\n"
        "if sys.argv[1:3] == ['auth', 'status']:\n"
        "    print(%r)\n"
        "    sys.exit(%d)\n"
        "print(json.dumps({'is_error': False, 'result': '%s'}))\n" % (sys.executable, auth, 0 if logged_in else 1, result),
        encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return str(exe)


def test_logged_out_claude_is_reported_as_such(tmp_path):
    exe = fake_claude(tmp_path, logged_in=False)
    assert usage.claude_logged_out(exe) is True
    with pytest.raises(usage.NotLoggedIn):
        usage.read_claude(exe)
    got = usage.HeaderUsage({}, readers={"claude": lambda: usage.read_claude(exe)}).read()
    assert got["tools"]["claude"] == {"error": "not_logged_in"}


def test_logged_in_but_unparseable_stays_unreadable(tmp_path):
    exe = fake_claude(tmp_path, logged_in=True)
    assert usage.claude_logged_out(exe) is False
    assert usage.read_claude(exe) == []
    got = usage.HeaderUsage({}, readers={"claude": lambda: usage.read_claude(exe)}).read()
    assert got["tools"]["claude"] == {"error": "unreadable"}


def test_a_good_reading_never_asks_about_login(tmp_path, monkeypatch):
    exe = fake_claude(tmp_path, logged_in=False, result="Current session: 40% used · resets 3pm")
    monkeypatch.setattr(usage, "claude_logged_out", lambda _exe: pytest.fail("login asked for a good reading"))
    windows = usage.read_claude(exe)
    assert [(w["key"], w["left"]) for w in windows] == [("5h", 60)]


def test_unclear_login_answer_is_not_called_logged_out(tmp_path, monkeypatch):
    exe = fake_claude(tmp_path, logged_in=False, auth_text="something else")
    assert usage.claude_logged_out(exe) is False
    assert usage.read_claude(exe) == []
    monkeypatch.setattr(usage, "claude_logged_out", lambda _exe: (_ for _ in ()).throw(OSError("gone")))
    assert usage.read_claude(exe) == []


def test_logged_out_replaces_an_older_reading_instead_of_marking_it_stale(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(usage.time, "time", lambda: clock[0])
    state = {"out": False}

    def reader():
        if state["out"]:
            raise usage.NotLoggedIn("claude")
        return [{"key": "5h", "left": 70, "main": True}]

    hu = usage.HeaderUsage({}, readers={"claude": reader})
    assert hu.read()["tools"]["claude"]["windows"][0]["left"] == 70
    state["out"] = True
    clock[0] += usage.TTL + 1
    assert hu.read()["tools"]["claude"] == {"error": "not_logged_in"}


def test_page_draws_the_logged_out_chip():
    js = (STATIC / "delegate.js").read_text(encoding="utf-8")
    css = (STATIC / "delegate.css").read_text(encoding="utf-8")
    assert "u.error === 'not_logged_in'" in js and "'未登录'" in js and "claude auth login" in js
    assert "capOut(usage[t]) || capLeft(usage[t]) != null" in js
    assert ".cap.out b" in css
