"""v5.6, from the first real run on per-task material (D17c873edea9a): code
locations survive consolidation, the handed-on detail budget is a shared pool,
and an Antigravity sign-in failure has its own reason. Scripted stand-in CLI only.
"""
import json

from delegate import delegate_prompts as prompts
from delegate.arena_delegate import DETAIL_BUDGET, DETAIL_POOL, detail_budget
from delegate.tests.helpers import frozen, inputs, make, prompt_of, run_to
from delegate.tests.test_adapters import J, agy


def test_detail_budget_splits_one_pool_and_keeps_a_floor():
    assert detail_budget(1) == DETAIL_POOL == 256 * 1024
    assert detail_budget(4) == 64 * 1024 and detail_budget(5) == DETAIL_POOL // 5 and detail_budget(8) == 32 * 1024
    assert detail_budget(16) == detail_budget(100) == DETAIL_BUDGET == 16 * 1024
    assert detail_budget(0) == DETAIL_POOL


def test_results_the_size_of_the_real_run_arrive_whole():                            # V158
    items = [{"id": "H%02d" % i, "location": ["arena_delegate.py::Engine._schedule"], "finding": "x" * 1250}
             for i in range(24)]                                                  # about 32 KiB, above the old 16 KiB cap
    e = make({"tasks": {"T01": {"evidence": items}}})
    try:
        did, done = run_to(e, ["done"])
        for got in (inputs(e, did, "T03"), frozen(e, did)):
            assert got["T01"]["evidence"] == items and "detail_omitted" not in got["T01"]
    finally:
        e.close()


def test_consolidating_roles_are_told_to_keep_code_locations():                      # V159
    e = make()
    try:
        did, done = run_to(e, ["done"])
        first, last = prompt_of(e, did, "T01"), prompt_of(e, did, "T03")
        assert "inputs_hint" not in first                                         # nothing to carry yet
        assert last["inputs_hint"] == prompts.INPUTS_HINT and "source locations" in last["inputs_hint"]
        for p in (first, last):
            assert "Naming the source files and functions" in p["rules"] and "output paths" not in p["rules"]
        inv = e.app.store.conn.execute(
            "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='synthesize'", (did,)).fetchone()[0]
        asked = json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())
        assert asked["reply"] == prompts.SYNTHESIS_REPLY and "source locations" in asked["reply"]
    finally:
        e.close()


def test_antigravity_sign_in_failure_is_its_own_reason():                            # V160
    failed = lambda msg: J({"event": "result", "result": {
        "conversation_id": "", "status": "ERROR", "response": "", "error": msg, "num_turns": 0,
        "finished_reason": "error"}})
    assert agy().parse(failed("authentication failed or timed out"), 1)["error"] == "auth_failed"   # as recorded
    assert agy().parse(failed("Authentication required"), 1)["error"] == "auth_failed"
    assert agy().parse(failed("model overloaded"), 1)["error"] == "tool_error"
    assert agy().parse(b"", 1)["error"] == "tool_error"


def test_a_refused_reply_is_listed_as_a_failed_attempt():                            # V161 (v5.6.1)
    """When a call ends cleanly but its reply is refused as result_invalid, the report
    lists the failed attempt and trace overview exposes the rejection reason."""
    from delegate.tests.test_step3 import set_rule, task, url
    from delegate.tests.test_v54 import report
    bad = 'not a JSON object at all'
    e = make({"tasks": {"T02": {"raw": bad}}})
    try:
        did, snap = run_to(e, ["needs_attention"], call_limit=8)
        assert task(snap, "T02")["status"] == "failed" and task(snap, "T02")["reason"] == "result_invalid"
        states = [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_invocations WHERE delegation_id=? AND task_id='T02'", (did,))]
        assert states == ["succeeded"]                                            # the call itself was fine
        trace_calls = [c for c in e.get(url(did, "/trace"))[1]["calls"] if c["task_id"] == "T02"]
        assert len(trace_calls) == 1 and trace_calls[0]["error"] == "result_invalid"
        set_rule(e, "T02", {})
        assert e.post(url(did, "/task/T02/retry"), {"expected_revision": snap["revision"], "attempt": 1})[0] == 200
        done = e.wait(did, ["done"])
        text = report(e, done)
        assert "## 尝试记录" in text and "| failed | result_invalid |" in text
        assert [l for l in text.splitlines() if l.startswith("| T02 | 2 |")][0].endswith("| succeeded |  |")
        assert "| T01 | 1 |" not in text
        assert frozen(e, did)["T02"]["earlier_attempts"] == [
            {"attempt": 1, "outcome": "failed", "reason": "result_invalid"}]
    finally:
        e.close()


def test_unescaped_quotes_and_newlines_in_json_reply_are_repaired():
    """Real run Dacb8bdc00a2d: Gemini Neon quoted a phrase with unescaped ASCII quotes
    inside the summary string; deterministic repair recovers it without relaxing validation."""
    from delegate import delegate_policy as policy
    real_like = (
        '{\n'
        ' "summary": "例如 `## Common Rationalizations`（`"The agent should figure out the conventions"`）面向人类",\n'
        ' "evidence": ["the file says "use short rules" twice", "He said "a", "b" ok"],\n'
        ' "unresolved": [],\n'
        ' "checks": ["ok"]\n'
        '}'
    )
    got = prompts.parse_result(real_like)
    assert '`"The agent should figure out the conventions"`' in got["summary"]
    assert got["evidence"] == ['the file says "use short rules" twice', 'He said "a", "b" ok']

    # Inline JSON snippet inside summary string must not split into extra keys
    nested = '{"summary": "schema is {"status": "ok", "next": "go"} end", "evidence": ["first", "second "q" item"]}'
    got2 = prompts.parse_result(nested)
    assert got2["summary"] == 'schema is {"status": "ok", "next": "go"} end'
    assert got2["evidence"] == ["first", 'second "q" item']

    # Raw newline, invalid backslash escape, trailing comma, and odd quote inside a string
    messy = '{"summary": "line1\nline2\\sregex", "evidence": ["5" screen",],}'
    got3 = prompts.parse_result(messy)
    assert got3["summary"] == "line1\nline2\\sregex" and got3["evidence"] == ['5" screen']

    # Plan JSON with unescaped quotes in brief is also recovered; duplicate keys still rejected
    plan_raw = '{"schema_version": 3, "tasks": [{"id": "T01", "brief": "check "alpha" flag"}]}'
    assert policy.parse_plan_text(plan_raw)["tasks"][0]["brief"] == 'check "alpha" flag'
    try:
        policy.parse_plan_text('{"schema_version": 3, "schema_version": 3, "tasks": []}')
        raise AssertionError("duplicate keys must still fail")
    except policy.PolicyError:
        pass

    # Truly invalid replies remain rejected
    for bad in ("not json", '{"summary": "cut off', '{"summary": ""}', '{"evidence": []}'):
        try:
            prompts.parse_result(bad)
            raise AssertionError("expected failure for: " + bad)
        except policy.PolicyError:
            pass
