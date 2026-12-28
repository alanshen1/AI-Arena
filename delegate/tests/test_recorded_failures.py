"""Failure labels checked against output recorded from the real CLIs on 2026-12-24.

The offline runs had every non-loopback connection refused by the OS sandbox, so no call
reached a model. Thread ids are replaced; nothing else is changed."""
import json

from delegate.delegate_adapters import ClaudeAdapter, CodexAdapter

ROUTING = "workspace routing discovery failed"


def lines(*events):
    return "".join(json.dumps(e) + "\n" for e in events).encode("utf-8")


def codex_offline():
    """`codex exec --json` (codex-cli 0.179.0) with no route out: exit 1 after about 19 s."""
    again = [{"type": "error", "message": "Reconnecting... %d/5 (%s)" % (i, ROUTING)} for i in range(1, 6)]
    return lines({"type": "thread.started", "thread_id": "00000000-0000-7000-8000-000000000000"},
                 {"type": "turn.started"}, *again[1:],
                 {"type": "item.completed", "item": {"id": "item_0", "type": "error", "severity": "warning",
                  "message": "Falling back from WebSockets to HTTPS transport. " + ROUTING}},
                 *again, {"type": "error", "message": ROUTING},
                 {"type": "turn.failed", "error": {"message": ROUTING}})


def test_codex_with_no_route_out_is_a_lost_connection():
    assert CodexAdapter().parse(codex_offline(), 1)["error"] == "connection_lost"


def test_codex_spent_limit_as_recorded_in_a_real_delegation():
    said = ("You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
            "https://chatgpt.com/settings/usage to purchase more credits or try again at 11:27 PM.")
    out = lines({"type": "thread.started", "thread_id": "00000000-0000-7000-8000-000000000000"},
                {"type": "turn.started"}, {"type": "error", "message": said},
                {"type": "turn.failed", "error": {"message": said}})
    assert CodexAdapter().parse(out, 1)["error"] == "quota_exhausted"


def test_claude_with_no_route_out_is_a_lost_connection():
    """`claude -p` (2.1.353): ten retries without any HTTP reply over about 200 s, then this result."""
    said = "API Error: Connection refused \u2014 a firewall or proxy may be blocking it (ECONNREFUSED)"
    retries = [{"type": "system", "subtype": "api_retry", "attempt": i, "max_retries": 10,
                "retry_delay_ms": 500, "error_status": None, "error": "unknown"} for i in range(1, 11)]
    out = lines({"type": "system", "subtype": "init", "model": "fable", "tools": []}, *retries,
                {"type": "assistant", "error": "server_error",
                 "message": {"role": "assistant", "content": [{"type": "text", "text": said}]}},
                {"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
                 "api_error_status": None, "num_turns": 1, "result": said})
    assert ClaudeAdapter().parse(out, 1)["error"] == "connection_lost"


def test_antigravity_says_the_same_thing_offline_as_when_its_login_is_refused():
    """Recorded twice: in delegation D17c873edea9a on 2026-12-21 (11 s), and on 2026-12-24 with no
    route out (0.5 s). The output is the same word for word, so the label cannot tell them apart."""
    from delegate.delegate_adapters import AntigravityAdapter
    out = lines({"event": "result", "result": {
        "conversation_id": "", "status": "ERROR", "response": "", "error": "authentication failed or timed out",
        "duration_seconds": 0, "num_turns": 0, "finished_reason": "error",
        "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0}}})
    assert AntigravityAdapter().parse(out, 1)["error"] == "auth_failed"


def test_the_page_does_not_call_it_a_login_failure_outright():
    from pathlib import Path
    static = Path(__file__).resolve().parents[1] / "static"
    page, history = ((static / n).read_text(encoding="utf-8") for n in ("delegate.js", "history.js"))
    assert "auth_failed:'登录或网络问题'" in history and "登录未通过'" not in history
    hint = page.split("t.reason === 'auth_failed' ? '", 1)[1].split("'", 1)[0]
    assert "网络" in hint and "重新登录" in hint and hint.index("网络") < hint.index("重新登录")


AGY_REFUSED = {"event": "result", "result": {
    "conversation_id": "", "status": "ERROR", "response": "", "error": "authentication failed or timed out",
    "duration_seconds": 0, "num_turns": 0, "finished_reason": "error"}}
# The CLI's own log from the offline run of 2026-12-24 (agy 1.6.4), addresses shortened.
AGY_LOG_OFFLINE = """\
I1224 23:34:50.259136       1 printmode.go:430] Print mode: not authenticated, trying silent auth
I1224 23:34:50.277947     391 keyring.go:60] keyringAuth: loaded token, expiry=2026-12-13 13:42:44 +0900 JST expired=true
W1224 23:34:50.289053     391 browser.go:402] token refresh failed due to network error: Post "https://oauth2.googleapis.com/token": dial tcp [::1]:443: connect: operation not permitted
W1224 23:34:50.289114     391 keyring.go:71] keyringAuth: token validation failed due to network error (token may still be valid): Post "https://oauth2.googleapis.com/token": dial tcp [::1]:443: connect: operation not permitted
I1224 23:34:50.289151       1 printmode.go:436] Print mode: silent auth failed
"""


def agy_error(tmp_path, log=None):
    from delegate.delegate_adapters import AntigravityAdapter
    (tmp_path / "tmp").mkdir()
    if log is not None:
        (tmp_path / "tmp" / AntigravityAdapter.LOG_NAME).write_text(log, encoding="utf-8")
    return AntigravityAdapter().parse(lines(AGY_REFUSED), 1, call_dir=str(tmp_path))["error"]


def test_antigravity_asks_for_its_own_log_inside_the_call_folder(tmp_path):
    from delegate.delegate_adapters import AntigravityAdapter
    argv = AntigravityAdapter(deny_tools=["x"]).argv(
        {"prompt": "hi", "model": "default", "call_dir": str(tmp_path)}, outer=False)
    assert argv[argv.index("--log-file") + 1] == str(tmp_path.resolve() / "tmp" / "agy.log")
    assert argv.index("--log-file") < argv.index("-p")          # an option, never read as the prompt


def test_antigravity_refused_login_is_a_lost_connection_when_its_log_says_so(tmp_path):
    assert agy_error(tmp_path, AGY_LOG_OFFLINE) == "connection_lost"


def test_antigravity_refused_login_stays_one_without_that_line(tmp_path):
    quiet = "\n".join(l for l in AGY_LOG_OFFLINE.splitlines() if "network error" not in l)
    assert agy_error(tmp_path, quiet) == "auth_failed"


def test_antigravity_refused_login_stays_one_without_a_log(tmp_path):
    assert agy_error(tmp_path) == "auth_failed"


# The CLI's own log when run signed out with the network up (agy 1.6.4, 2026-12-25).
AGY_LOG_SIGNED_OUT = """\
W1225 11:15:10.343829      98 cache.go:303] Cache(userInfo): Singleflight refresh failed: error getting token source: You are not logged into Antigravity.
E1225 11:15:10.359744      83 errorreport.go:271] error getting token source: You are not logged into Antigravity.
I1225 11:15:10.442099       1 printmode.go:430] Print mode: not authenticated, trying silent auth
I1225 11:15:10.460863       1 printmode.go:436] Print mode: silent auth failed
"""


def test_antigravity_signed_out_with_the_network_up_is_a_refused_login(tmp_path):
    """Same words on stdout as the offline run; the log has no line about the network."""
    assert agy_error(tmp_path, AGY_LOG_SIGNED_OUT) == "auth_failed"
