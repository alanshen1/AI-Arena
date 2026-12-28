"""v5.24.13 (D87): Claude and Codex header readings ask the provider directly first; the CLI stays the fallback."""
import base64
import json
import time
import urllib.request

import pytest

from delegate import delegate_usage as usage

CLAUDE_ANSWER = {
    "five_hour": {"utilization": 8.0, "resets_at": "2026-12-24T09:40:00+00:00"},
    "seven_day": {"utilization": 13.0, "resets_at": "2026-12-30T18:00:00+00:00"},
    "seven_day_opus": None,
    "limits": [{"kind": "session", "percent": 8},
               {"kind": "weekly_scoped", "percent": 14, "scope": {"model": {"display_name": "Fable"}}}],
}
CODEX_ANSWER = {"rate_limit": {
    "primary_window": {"used_percent": 0, "limit_window_seconds": 18000, "reset_at": 1798108037},
    "secondary_window": {"used_percent": 91, "limit_window_seconds": 604800, "reset_at": 1798336365}}}


def jwt(exp):
    return "h." + base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=") + ".s"


def test_claude_answer_becomes_windows():
    got = usage.parse_claude_api(CLAUDE_ANSWER)
    assert [(w["key"], w["left"], w["main"], w.get("name")) for w in got] == [
        ("5h", 92, True, None), ("week", 87, True, None), ("week", 86, False, "Fable")]
    assert got[0]["resets_at"] == 1798105200
    old = usage.parse_claude_api({"seven_day": {"utilization": 10}, "seven_day_opus": {"utilization": 30}})
    assert [(w["left"], w.get("name")) for w in old] == [(90, None), (70, "Opus")]


def test_values_that_are_not_readings_are_left_out():
    assert usage.parse_claude_api({"five_hour": {"utilization": True}, "seven_day": {"utilization": 140}}) == []
    assert usage.parse_claude_api(None) == [] and usage.parse_codex_api({"rate_limit": None}) == []
    odd = {"rate_limit": {"primary_window": {"used_percent": 5, "limit_window_seconds": 86400}}}
    assert usage.parse_codex_api(odd) == []      # a window of unknown length is not called 5-hour or weekly


def test_codex_answer_becomes_windows():
    got = usage.parse_codex_api(CODEX_ANSWER)
    assert [(w["key"], w["left"], w["resets_at"]) for w in got] == [("5h", 100, 1798108037), ("week", 9, 1798336365)]


def test_direct_reading_first_and_the_cli_only_when_it_gives_nothing():
    asked = []
    cli = lambda exe: asked.append(exe) or [{"key": "5h", "left": 1, "main": True}]
    good = [{"key": "5h", "left": 90, "main": True}]
    assert usage.direct_first(lambda: good, cli)("x") == good and asked == []
    assert usage.direct_first(lambda: [], cli)("x")[0]["left"] == 1
    assert usage.direct_first(lambda: (_ for _ in ()).throw(OSError("offline")), cli)("x")[0]["left"] == 1
    assert asked == ["x", "x"]


def test_what_a_failure_means_is_still_decided_by_the_cli_path():
    def cli(_exe):
        raise usage.NotLoggedIn("claude")
    reader = usage.direct_first(lambda: [], cli)
    got = usage.HeaderUsage({}, readers={"claude": lambda: reader("x")}).read()
    assert got["tools"]["claude"] == {"error": "not_logged_in"}


def test_claude_token_only_from_a_login_that_is_present_and_not_expiring(monkeypatch):
    now = time.time()
    texts = []
    monkeypatch.setattr(usage, "_claude_login_texts", lambda: iter(texts))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert usage.claude_token() is None
    texts[:] = [json.dumps({"claudeAiOauth": {"accessToken": "", "loginEnded": True}}), "not json",
                json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": (now - 5) * 1000}}),
                json.dumps({"claudeAiOauth": {"accessToken": "soon", "expiresAt": (now + 10) * 1000}}),
                json.dumps({"claudeAiOauth": {"accessToken": "noexpiry"}})]
    assert usage.claude_token() is None
    texts.append(json.dumps({"claudeAiOauth": {"accessToken": "good", "expiresAt": (now + 3600) * 1000}}))
    assert usage.claude_token() == "good"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
    assert usage.claude_token() is None


def test_codex_token_only_from_a_live_chatgpt_login(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    auth = tmp_path / "auth.json"
    assert usage.codex_token() is None
    auth.write_text(json.dumps({"tokens": {"access_token": jwt(now + 3600), "account_id": "acct"}}))
    assert usage.codex_token() == (jwt(now + 3600), "acct") or usage.codex_token()[1] == "acct"
    auth.write_text(json.dumps({"tokens": {"access_token": jwt(now - 5)}}))
    assert usage.codex_token() is None
    auth.write_text(json.dumps({"tokens": {"access_token": "opaque"}}))
    assert usage.codex_token() is None
    auth.write_text(json.dumps({"OPENAI_API_KEY": "k", "tokens": {"access_token": jwt(now + 3600)}}))
    assert usage.codex_token() is None


def test_requests_go_to_the_issuer_under_our_own_name(monkeypatch):
    seen = []
    monkeypatch.setattr(usage, "_get_json", lambda url, headers: seen.append((url, headers)) or CLAUDE_ANSWER)
    monkeypatch.setattr(usage, "claude_token", lambda: "tok")
    assert len(usage.claude_api_windows()) == 3
    monkeypatch.setattr(usage, "_get_json", lambda url, headers: seen.append((url, headers)) or CODEX_ANSWER)
    monkeypatch.setattr(usage, "codex_token", lambda: ("tok2", "acct"))
    assert len(usage.codex_api_windows()) == 2
    (url1, h1), (url2, h2) = seen
    assert url1.startswith("https://api.anthropic.com/") and url2.startswith("https://chatgpt.com/")
    assert h1["Authorization"] == "Bearer tok" and h2["ChatGPT-Account-Id"] == "acct"
    assert h1["User-Agent"] == h2["User-Agent"] == "AI-Arena"


def test_no_token_means_no_request(monkeypatch):
    monkeypatch.setattr(usage, "_get_json", lambda *_a: pytest.fail("requested without a token"))
    monkeypatch.setattr(usage, "claude_token", lambda: None)
    monkeypatch.setattr(usage, "codex_token", lambda: None)
    assert usage.claude_api_windows() == [] and usage.codex_api_windows() == []


def test_a_redirect_is_refused_so_the_token_cannot_follow_it():
    handler = usage._NoRedirect()
    request = urllib.request.Request("https://api.anthropic.com/api/oauth/usage")
    assert handler.redirect_request(request, None, 302, "Found", {}, "https://elsewhere.example/") is None


def test_the_real_readers_are_wired_direct_first_and_antigravity_is_unchanged():
    assert usage.CLI_READERS["antigravity"] is usage.read_antigravity
    assert usage.CLI_READERS["claude"] is not usage.read_claude and usage.CLI_READERS["codex"] is not usage.read_codex
