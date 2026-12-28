"""v5.15.7: remaining provider quota in the page header (V256-V259).
Scripted stand-in CLI and canned outputs only; no account is read and no model is called.
"""
from delegate import delegate_usage as usage
from delegate.tests.helpers import call, make

CLAUDE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 96% used · resets Dec 21 at 6:40pm (Asia/Tokyo)
Current week (all models): 55% used · resets Dec 24 at 3am (Asia/Tokyo)
Current week (Fable): 66% used · resets Dec 24 at 3am (Asia/Tokyo)
"""
CLAUDE_TEXT_2 = """Current session: 50% used · 52m of 5h · resets Dec 22 at 12:50am (Asia/Tokyo)
Current week (all models): 62% used · day 5 of 7 · resets Dec 24 at 3am (Asia/Tokyo)
Current week (Fable): 79% used · resets Dec 24 at 3am (Asia/Tokyo)
"""
CODEX_ANSWER = {"result": {"rateLimits": {
    "primary": {"usedPercent": 3, "windowDurationMins": 300, "resetsAt": 1797853158},
    "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1798336366}}}}
AGY_GROUPS = [
    {"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.5521, "reset_time": "2026-12-27T01:57:57Z"},
        {"window": "5h", "remaining_fraction": 0.7581, "reset_time": "2026-12-21T10:09:46Z"}]},
    {"name": "Claude and GPT models", "buckets": [
        {"window": "weekly", "remaining_fraction": 1}, {"window": "5h", "remaining_fraction": 1}]}]


def shape(windows):
    return [(w["key"], w["left"], w["main"]) for w in windows]


# ---------------------------------------------------------------- M5157-001 (V256)
def test_each_tool_output_becomes_remaining_percentages():
    claude = usage.parse_claude(CLAUDE_TEXT)
    assert shape(claude) == [("5h", 4, True), ("week", 45, True), ("week", 34, False)]
    assert claude[2]["name"] == "Fable" and claude[0]["resets"] == "Dec 21 at 6:40pm (Asia/Tokyo)"
    assert usage.parse_claude("Not logged in") == []
    newer = usage.parse_claude(CLAUDE_TEXT_2)                    # extra segments between "% used" and "resets"
    assert shape(newer) == [("5h", 50, True), ("week", 38, True), ("week", 21, False)]
    assert newer[0]["resets"] == "Dec 22 at 12:50am (Asia/Tokyo)"
    assert usage.parse_claude("Current session: 10% used")[0] == {"key": "5h", "left": 90, "main": True}

    assert usage.parse_codex(CODEX_ANSWER) == [{"key": "5h", "left": 97, "main": True, "resets_at": 1797853158},
                                               {"key": "week", "left": 60, "main": True, "resets_at": 1798336366}]
    assert usage.parse_codex({"error": {"code": -32601}}) == [] and usage.parse_codex(None) == []

    agy = usage.parse_groups(AGY_GROUPS)                       # 5-hour first; only the first group is main
    assert shape(agy) == [("5h", 76, True), ("week", 55, True), ("5h", 100, False), ("week", 100, False)]
    assert agy[0]["resets_at"] == 1797847786 and "resets_at" not in agy[2]
    assert usage.parse_groups([{"name": "x", "buckets": [{"id": "5h", "remaining_fraction": True}]}]) == []


# ---------------------------------------------------------------- M5157-001 (V257)
def test_readings_are_cached_and_a_failed_one_keeps_the_last_good_windows():
    calls, state = [], {"codex": [{"key": "week", "left": 60, "main": True}]}

    def codex():
        calls.append("codex")
        if isinstance(state["codex"], Exception):
            raise state["codex"]
        return state["codex"]

    h = usage.HeaderUsage({}, readers={"claude": lambda: [{"key": "5h", "left": 4, "main": True}], "codex": codex})
    first = h.read()["tools"]
    assert first["claude"]["windows"][0]["left"] == 4 and first["codex"]["windows"][0]["left"] == 60
    h.read(); h.read(force=True)                                # younger than MIN_GAP: still the cached reading
    assert calls == ["codex"]
    h.at -= usage.MIN_GAP + 1
    h.read(force=True)
    assert calls == ["codex", "codex"]

    state["codex"] = RuntimeError("boom")
    h.at = 0.0
    after = h.read()["tools"]
    assert after["codex"]["stale"] is True and after["codex"]["error"] == "RuntimeError"
    assert after["codex"]["windows"][0]["left"] == 60 and "stale" not in after["claude"]

    empty = usage.HeaderUsage({}, readers={"codex": lambda: []}).read()["tools"]
    assert empty == {"codex": {"error": "unreadable"}}           # a first failure has no windows to show


# ---------------------------------------------------------------- M5157-002 (V258)
def test_the_route_needs_a_session_and_answers_without_the_quota_switch():
    e = make()
    try:
        assert call(e.app, "GET", "/api/delegate/usage")[0] == 401
        caps = e.get("/api/delegate/capabilities")[1]
        assert all(t["quota"]["enabled"] is False for t in caps["tools"])       # D6 switches stay off
        status, out = e.get("/api/delegate/usage")
        assert status == 200 and sorted(out["tools"]) == ["antigravity", "claude", "codex"]
        assert shape(out["tools"]["codex"]["windows"]) == [("5h", 90, True), ("week", 6, True), ("week", 100, False)]
    finally:
        e.close()


# ---------------------------------------------------------------- M5157-002 (V259)
def test_header_readings_leave_no_trace_in_the_quota_records():
    e = make()
    try:
        e.get("/api/delegate/usage?refresh=1")
        conn = e.app.engine.store.conn if hasattr(e.app.engine, "store") else e.app.engine.conn
        assert conn.execute("SELECT COUNT(*) FROM delegate_quota_snapshots").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM delegate_quota_reads").fetchone()[0] == 0
        caps = e.get("/api/delegate/capabilities")[1]
        assert all(t["quota"]["state"] == "unknown" or not t["quota"]["enabled"] for t in caps["tools"])
        assert not (e.app.root.path / "quota").exists() or not any((e.app.root.path / "quota").iterdir())
    finally:
        e.close()
