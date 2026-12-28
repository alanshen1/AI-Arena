"""v5.22: a failed Codex or Claude call says which kind of failure it was (§5.3 item 4;
V360, V361). Offline: the outputs below are written after each tool's source or
documentation, not recorded from real failures. Nothing is retried on these labels.
"""
import json

from delegate.delegate_adapters import ClaudeAdapter, CodexAdapter

J = lambda *events: "\n".join(json.dumps(e) for e in events).encode()


def codex(*messages, final=None, code=1):
    a = CodexAdapter(exe="/nonexistent/codex")
    events = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}]
    events += [{"type": "error", "message": m} for m in messages]
    if final is not None:
        events.append({"type": "turn.failed", "error": {"message": final}})
    return a.parse(J(*events), code)


def claude(result=None, *more, code=1):
    a = ClaudeAdapter(exe="/nonexistent/claude")
    events = [{"type": "system", "subtype": "init", "model": "claude-fable-5", "tools": [], "mcp_servers": []}, *more]
    if result is not None:
        events.append(dict({"type": "result", "subtype": "success", "is_error": True}, **result))
    return a.parse(J(*events), code)


def retry(error, status, **more):
    return dict({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10, "retry_delay_ms": 500,
                 "error": error, "error_status": status}, **more)


def test_v360_codex_tells_a_throttle_a_lost_connection_and_a_spent_limit_apart():
    throttle = "exceeded retry limit, last status: 429 Too Many Requests, request id: r1. Try again later. " \
               "If this keeps happening, check your provider's rate limits."
    assert codex("Reconnecting... 1/5", "Reconnecting... 5/5", throttle, final=throttle)["error"] == "rate_limited"
    assert codex(final="rate limit exceeded: slow down")["error"] == "rate_limited"
    for lost in ("stream disconnected before completion: error sending request", "Connection failed: dns error",
                 "Error while reading the server response: unexpected EOF", "request timed out"):
        assert codex("Reconnecting... 5/5", lost, final=lost)["error"] == "connection_lost", lost
    spent = "You\u2019ve hit your usage limit. Upgrade to Pro or try again at 11:27 PM."
    assert codex(spent, final=spent)["error"] == "quota_exhausted"
    # a spent limit that arrives worded as a 429 is still a spent limit: waiting does not help
    assert codex(final="exceeded retry limit, last status: 429 Too Many Requests. " + spent)["error"] == "quota_exhausted"
    assert codex(final="Quota exceeded. Check your plan and billing details.")["error"] == "quota_exhausted"
    # the notices on the way are not the verdict, and unknown wording stays what it was
    assert codex("Reconnecting... 1/5", final="something else broke")["error"] == "tool_error"
    assert codex(final="boom")["error"] == "tool_error"
    assert codex("stream disconnected before completion: reset")["error"] == "connection_lost"      # no turn.failed line
    ok = CodexAdapter(exe="/nonexistent/codex").parse(J(
        {"type": "error", "message": "Reconnecting... 1/5"},
        {"type": "item.completed", "item": {"id": "i", "type": "agent_message", "phase": "final_answer", "text": "FINAL"}},
        {"type": "turn.completed", "usage": {}}), 0)
    assert ok["ok"] and ok["text"] == "FINAL"                # it recovered by itself: a success is never reread


def test_v361_claude_tells_them_apart_by_its_fields_first_and_its_wording_second():
    assert claude({"result": "API Error: Server is temporarily limiting requests (not your usage limit)",
                   "api_error_status": 429})["error"] == "rate_limited"
    assert claude({"result": "", "api_error_status": 429})["error"] == "rate_limited"
    assert claude({"result": ""}, retry("rate_limit", 429))["error"] == "rate_limited"
    # both are HTTP 429 and both are ``rate_limit`` in the notices: the wording decides
    for spent in ("You've hit your session limit", "You\u2019ve hit your weekly limit", "You've hit your Opus limit"):
        assert claude({"result": spent, "api_error_status": 429}, retry("rate_limit", 429))["error"] == "quota_exhausted"
    assert claude({"result": ""}, retry("rate_limit", 429, usage_limit={"resets_at": 1, "rate_limit_type": "five_hour"})
                  )["error"] == "quota_exhausted"
    assert claude({"result": "API Error: Repeated 529 Overloaded errors", "api_error_status": 529})["error"] == "overloaded"
    assert claude({"result": ""}, retry("overloaded", 529))["error"] == "overloaded"
    for lost in ("Unable to connect to API", "Connection dropped", "Request timed out", "API Error: No response from API",
                 "API Error: Stream idle timeout - no chunks received"):
        assert claude({"result": lost})["error"] == "connection_lost", lost
    assert claude(None, retry("unknown", None, no_response=True))["error"] == "connection_lost"    # no result at all
    said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "API Error: Connection refused"}]}}
    assert claude({"result": ""}, said)["error"] == "connection_lost"
    # anything else stays a plain tool error, with or without a non-zero exit
    assert claude({"result": "API Error: 400 invalid request", "api_error_status": 400})["error"] == "tool_error"
    assert claude({"result": "it broke"}, code=0)["error"] == "tool_error"
    assert claude({"result": "API Error: Server is temporarily limiting requests", "api_error_status": 429},
                  code=0)["error"] == "rate_limited"
    assert claude(None, code=0)["error"] == "protocol_incomplete"
    done = ClaudeAdapter(exe="/nonexistent/claude").parse(J(
        {"type": "system", "subtype": "init", "model": "claude-fable-5", "tools": [], "mcp_servers": []},
        retry("rate_limit", 429), {"type": "result", "subtype": "success", "is_error": False, "result": "FINAL"}), 0)
    assert done["ok"] and done["text"] == "FINAL"            # retried and got through
