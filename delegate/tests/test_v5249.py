"""v5.24.9: Codex and Antigravity without a login show "未登录" in the header quota bar, like Claude (v5.24.7)."""
import json
import stat
import sys
from pathlib import Path

import pytest

from delegate import delegate_usage as usage

STATIC = Path(__file__).resolve().parents[1] / "static"
SIGN_IN = "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."


def script(tmp_path, name, body):
    exe = tmp_path / name
    exe.write_text("#!%s -B\nimport json, sys\n%s" % (sys.executable, body), encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return str(exe)


def fake_codex(tmp_path, status, rc):
    """A stand-in `codex` that only answers `login status`."""
    return script(tmp_path, "codex", "print(%r)\nsys.exit(%d)\n" % (status, rc))


def test_codex_without_a_login_is_reported_whether_the_read_fails_or_comes_back_empty(tmp_path, monkeypatch):
    exe = fake_codex(tmp_path, "Not logged in", 1)
    assert usage.codex_logged_out(exe) is True
    monkeypatch.setattr(usage, "_run", lambda _argv: (_ for _ in ()).throw(usage.CommandFailed("exited with 1", "")))
    with pytest.raises(usage.NotLoggedIn):
        usage.read_codex(exe)
    monkeypatch.setattr(usage, "_run", lambda _argv: json.dumps({"error": {"message": "no account"}}))
    with pytest.raises(usage.NotLoggedIn):
        usage.read_codex(exe)
    got = usage.HeaderUsage({}, readers={"codex": lambda: usage.read_codex(exe)}).read()
    assert got["tools"]["codex"] == {"error": "not_logged_in"}


def test_codex_with_a_login_keeps_the_original_failure(tmp_path, monkeypatch):
    exe = fake_codex(tmp_path, "Logged in using ChatGPT", 0)
    assert usage.codex_logged_out(exe) is False
    monkeypatch.setattr(usage, "_run", lambda _argv: (_ for _ in ()).throw(usage.CommandFailed("exited with 1", "")))
    with pytest.raises(usage.CommandFailed):
        usage.read_codex(exe)
    monkeypatch.setattr(usage, "_run", lambda _argv: json.dumps({"error": {"message": "busy"}}))
    assert usage.read_codex(exe) == []
    got = usage.HeaderUsage({}, readers={"codex": lambda: usage.read_codex(exe)}).read()
    assert got["tools"]["codex"] == {"error": "unreadable"}


def test_a_good_codex_reading_never_asks_about_login(monkeypatch):
    answer = {"result": {"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 300}}}}
    monkeypatch.setattr(usage, "_run", lambda _argv: json.dumps(answer))
    monkeypatch.setattr(usage, "codex_logged_out", lambda _exe: pytest.fail("login asked for a good reading"))
    assert [(w["key"], w["left"]) for w in usage.read_codex("/nonexistent/codex")] == [("5h", 75)]


def test_a_login_question_that_fails_is_not_called_logged_out(monkeypatch):
    monkeypatch.setattr(usage, "_run", lambda _argv: json.dumps({"error": {"message": "busy"}}))
    assert usage.read_codex("/nonexistent/codex") == []     # the status command cannot even start


def test_antigravity_sign_in_message_is_reported(tmp_path):
    exe = script(tmp_path, "agy", "print(%r, file=sys.stderr)\nsys.exit(1)\n" % SIGN_IN)
    with pytest.raises(usage.NotLoggedIn):
        usage.read_antigravity(exe)
    got = usage.HeaderUsage({}, readers={"antigravity": lambda: usage.read_antigravity(exe)}).read()
    assert got["tools"]["antigravity"] == {"error": "not_logged_in"}


def test_antigravity_other_failures_stay_failures(tmp_path):
    exe = script(tmp_path, "agy", "print('Error: network unreachable', file=sys.stderr)\nsys.exit(1)\n")
    with pytest.raises(usage.CommandFailed) as caught:
        usage.read_antigravity(exe)
    assert "network unreachable" in caught.value.stderr
    got = usage.HeaderUsage({}, readers={"antigravity": lambda: usage.read_antigravity(exe)}).read()
    assert got["tools"]["antigravity"] == {"error": "CommandFailed"}


def test_command_failure_is_still_a_runtime_error():
    assert issubclass(usage.CommandFailed, RuntimeError)


def test_page_names_the_login_command_of_each_tool():
    js = (STATIC / "delegate.js").read_text(encoding="utf-8")
    for command in ("claude auth login", "codex login", "agy login"):
        assert command in js
