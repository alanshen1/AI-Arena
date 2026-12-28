"""v5.15.11: findings of the independent review of v5.15.7 (V269-V276).
Scripted stand-in CLI and canned outputs only; no account is read and no model is called.
"""
import json

from delegate import delegate_policy as policy
from delegate import delegate_usage as usage
from delegate.tests.helpers import make, prompt_of, report, task, url, wait_for

ASK = {"question": "Which format?", "options": ["A", "B"]}


def cmd(e, did, snap, tail, **args):
    return e.post(url(did, tail), dict(expected_revision=snap["revision"], **args))


def approved(e, **create):
    did = e.create(**create)
    assert e.approve(e.wait(did, ["awaiting_approval"]))[0] == 200
    return did


def edited(e, did, change):
    """Preview the draft with ``change`` applied to its first task; returns (status, body)."""
    snap = e.wait(did, ["awaiting_approval"])
    plan = snap["plan"]["body"]
    change(plan["tasks"][0])
    return e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})


def frozen_early(e, did):
    """Early synthesis whose Synthesizer cannot be called: the inputs are frozen and nothing runs."""
    stuck = e.wait(did, ["needs_attention"])
    e.app.engine.mark_capability_stale("codex", "text_only", "gpt-x")
    assert cmd(e, did, stuck, "/synthesize")[0] == 200
    snap = e.wait(did, ["needs_attention"])
    assert (snap["phase"], snap["reason"]) == ("synthesis", "capability") and snap["frozen_inputs_digest"]
    return snap


def starts(e, purpose, tid=None):
    return [s["tool"] for s in e.starts() if s["event"] == "start" and s["purpose"] == purpose
            and (tid is None or s.get("task") == tid)]


def state(e, did):
    row = e.app.store.conn.execute("SELECT revision, scope_json, roles_json, frozen_inputs_json FROM delegations "
                                   "WHERE id=?", (did,)).fetchone()
    tasks = e.app.store.conn.execute("SELECT id, status, attempt, reason FROM delegate_tasks WHERE delegation_id=? "
                                     "ORDER BY idx", (did,)).fetchall()
    return tuple(row), [tuple(t) for t in tasks], e.ledger(did)


# ---------------------------------------------------------------- M51511-001 (V269)
def test_after_the_freeze_a_question_can_be_read_but_no_task_runs_again():
    e = make({"tasks": {"T02": {"ask": [ASK]}}})
    try:
        did = approved(e)
        snap = frozen_early(e, did)
        asked = task(snap, "T02")
        assert asked["decision"]["question"] == ASK["question"] and asked["allowed_actions"] == []
        assert all(t["allowed_actions"] == [] for t in snap["tasks"])
        assert "synthesize" not in snap["allowed_actions"]
        assert "resume" in snap["allowed_actions"] and "rebind" in snap["allowed_actions"]
        before = state(e, did)
        for tail, args in (("/task/T02/decide", {"attempt": 1, "option": 0}), ("/task/T02/retry", {"attempt": 1}),
                           ("/synthesize", {})):
            status, out = cmd(e, did, snap, tail, **args)
            assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED", (tail, out)
        assert state(e, did) == before and len(starts(e, "execute", "T02")) == 1
        # the one way on: the frozen inputs go to a Synthesizer that can be called
        status, out = cmd(e, did, snap, "/rebind", role="Synthesizer", binding={"tool": "claude", "model": "opus"})
        assert status == 200 and out["status"] == "synthesizing", out
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial" and done["frozen_inputs_digest"] == snap["frozen_inputs_digest"]
        assert starts(e, "synthesize") == ["claude"] and len(starts(e, "execute")) == 2
        assert "## 缺口" in report(e, done)
    finally:
        e.close()


# ---------------------------------------------------------------- M51511-002 (V270)
def test_a_partial_synthesis_continues_when_its_synthesizer_is_rebound():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        did = approved(e)
        snap = frozen_early(e, did)
        status, out = cmd(e, did, snap, "/rebind", role="Synthesizer", binding={"tool": "claude", "model": "opus"})
        assert status == 200 and out["status"] == "synthesizing" and out["reason"] is None, out
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial" and done["frozen_inputs_digest"] == snap["frozen_inputs_digest"]
        assert starts(e, "synthesize") == ["claude"] and len(starts(e, "execute")) == 2
        assert [t["attempt"] for t in done["tasks"]] == [1, 1, 0]
    finally:
        e.close()


def test_a_partial_synthesis_continues_when_the_budget_is_raised():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        eng = e.app.engine
        real, refuse = eng._can_claim, [True]
        eng._can_claim = lambda row, snapshot, purpose, cost: (
            "budget" if purpose == "synthesize" and refuse[0] else real(row, snapshot, purpose, cost))
        did = approved(e)
        stuck = e.wait(did, ["needs_attention"])
        assert cmd(e, did, stuck, "/synthesize")[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert (snap["phase"], snap["reason"]) == ("synthesis", "budget")
        assert "synthesize" not in snap["allowed_actions"] and "budget" in snap["allowed_actions"]
        refuse[0] = False
        status, out = cmd(e, did, snap, "/budget", call_limit=7)
        assert status == 200 and out["status"] == "synthesizing" and out["reason"] is None, out
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial" and done["frozen_inputs_digest"] == snap["frozen_inputs_digest"]
        assert len(starts(e, "synthesize")) == 1 and len(starts(e, "execute")) == 2
    finally:
        e.close()


# ---------------------------------------------------------------- M51511-003 (V271)
def test_an_answer_cannot_carry_a_change_of_tool():
    e = make({"tasks": {"T02": {"ask": [ASK]}}})
    try:
        did = approved(e)
        snap = e.wait(did, ["needs_attention"])
        before = state(e, did)
        for extra in ({"binding": {"tool": "antigravity", "model": "neon"}}, {"role": "Subagents"}):
            status, out = cmd(e, did, snap, "/task/T02/decide", attempt=1, option=0, note="sample", **extra)
            assert status == 422 and out["error"]["code"] == "PLAN_INVALID", out
            assert out["error"]["details"]["field"] == list(extra)[0]
        assert state(e, did) == before and len(starts(e, "execute", "T02")) == 1
        status, out = cmd(e, did, snap, "/task/T02/decide", attempt=1, option=0, note="sample")
        assert status == 200, out
        e.wait(did, ["done"])
        tools = starts(e, "execute", "T02")
        assert len(tools) == 2 and tools[0] == tools[1]                       # the same slot answered
        assert prompt_of(e, did, "T02")["decisions"][0]["answer"] == "A"
    finally:
        e.close()


# ---------------------------------------------------------------- M51511-004 (V272)
def text_only_task(e):
    """A one-task delegation handing out copies, whose task asked for extracted text only."""
    (e.work / "big.txt").write_bytes(b"a" * 300000)
    did = e.create(pattern="routing")
    status, snap = edited(e, did, lambda t: t.update(requested_access=["text_only"], material_paths=["big.txt"]))
    assert status == 200, snap
    return did, snap


def slot_binding(snap):
    return next(r for r in snap["roles"] if r["path"].startswith("Subagents"))


def test_a_task_starts_only_on_the_access_tier_it_is_really_launched_with():
    e = make()
    try:
        did, snap = text_only_task(e)
        assert snap["plan"]["materials"]["T01"]["not_full"] == 1              # text is cut even in a copy delegation
        slot, eng = slot_binding(snap), e.app.engine
        eng.mark_capability_stale(slot["tool"], "text_only", slot["model"])
        assert eng.has_access(e.adapters[slot["tool"]], "read_files", slot["model"])
        assert e.approve(snap)[0] == 200
        stuck = e.wait(did, ["needs_attention"])
        assert stuck["reason"] == "capability" and task(stuck, "T01")["wait"] == "capability"
        assert starts(e, "execute") == [] and e.ledger(did)[2] == 1          # the plan call only
        status, out = cmd(e, did, stuck, "/resume")
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED", out
        # verified again: the task gets the approved text, never a file view
        eng.clear_stale_capability(slot["tool"], "text_only", slot["model"])
        with eng.lock:
            eng.conn.execute("DELETE FROM delegate_capabilities WHERE state='stale'")
        assert eng.has_access(e.adapters[slot["tool"]], "text_only", slot["model"])
        assert cmd(e, did, stuck, "/resume")[0] == 200
        e.wait(did, ["done"])
        envelope = prompt_of(e, did, "T01")
        assert envelope.get("view") is None and [f["path"] for f in envelope["materials"]["files"]] == ["big.txt"]
    finally:
        e.close()


def test_a_slot_cannot_be_moved_to_a_tool_that_lacks_its_waiting_tasks_tier():
    e = make()
    try:
        did, snap = text_only_task(e)
        slot, eng = slot_binding(snap), e.app.engine
        other = next(t for t in ("claude", "codex", "antigravity") if t != slot["tool"])
        eng.mark_capability_stale(slot["tool"], "text_only", slot["model"])
        assert e.approve(snap)[0] == 200
        stuck = e.wait(did, ["needs_attention"])
        eng.mark_capability_stale(other, "text_only", "m-2")
        move = {"role": "Subagents", "slot_id": slot["slot_id"], "binding": {"tool": other, "model": "m-2"}}
        status, out = cmd(e, did, stuck, "/rebind", **move)
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED", out
        assert out["error"]["details"]["access"] == "text_only"
        move["binding"]["model"] = "m-3"                                      # both tiers verified there
        status, out = cmd(e, did, stuck, "/rebind", **move)
        assert status == 200, out
        e.wait(did, ["done"])
        assert starts(e, "execute") == [other]
    finally:
        e.close()


# ---------------------------------------------------------------- M51511-005 (V273)
def test_a_task_id_is_one_that_a_route_can_carry():
    for good in ("T01", "R1S1", "survey-api_2.b", "a" * 64):
        assert policy.TASK_ID.fullmatch(good), good
    for bad in ("survey/api", "a b", "任务1", "a?b", "a#b", "a%2Fb", ".", "..", "-a", "a" * 65, ""):
        assert not policy.TASK_ID.fullmatch(bad), bad
    e = make()
    try:
        did = e.create(pattern="routing")
        status, out = edited(e, did, lambda t: t.update(id="survey/api"))
        assert status == 422 and out["error"]["code"] == "PLAN_INVALID", out
        assert out["error"]["details"]["field"] == "tasks[0].id"
        status, out = edited(e, did, lambda t: t.update(id="survey-api"))
        assert status == 200, out
    finally:
        e.close()


def test_a_task_with_an_accepted_id_can_be_answered_and_retried_by_its_route():
    e = make({"tasks": {"survey-api_2.b": {"ask": [ASK]}}})
    try:
        did = e.create(pattern="routing")
        status, snap = edited(e, did, lambda t: t.update(id="survey-api_2.b"))
        assert status == 200 and e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "survey-api_2.b")["allowed_actions"] == ["decide", "retry"]
        assert cmd(e, did, snap, "/task/survey-api_2.b/decide", attempt=1, option=1)[0] == 200
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


# ---------------------------------------------------------------- M51511-006 (V274)
def test_a_task_title_cannot_add_lines_or_columns_to_the_report_head():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        plan["tasks"][0]["title"] = "Summary | alternative\n\n## Second section from title\n"
        plan["tasks"][1]["title"] = "Analyse | more\r\n# Top"
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200 and e.approve(snap)[0] == 200
        stuck = e.wait(did, ["needs_attention"])
        assert cmd(e, did, stuck, "/synthesize")[0] == 200
        head = report(e, e.wait(did, ["done"])).split("\n---\n")[0].split("\n")
        assert [l for l in head if l.startswith("#")][1:] == ["## 缺口", "## 证据索引", "## 尝试记录"]
        columns = lambda line: len(line.replace("\\|", "").split("|")) - 2
        gap = [l for l in head if l.startswith("| T02 Analyse")]
        evidence = [l for l in head if l.startswith("| T01 Summary")]
        assert len(gap) == 1 and columns(gap[0]) == 3 and "Analyse \\| more # Top" in gap[0]
        assert len(evidence) == 1 and columns(evidence[0]) == 4
        assert "Summary \\| alternative ## Second section from title" in evidence[0]
        stored = json.loads(e.app.store.conn.execute(
            "SELECT spec_json FROM delegate_tasks WHERE delegation_id=? AND id='T01'", (did,)).fetchone()[0])
        assert stored["title"] == plan["tasks"][0]["title"]                   # the plan keeps what was approved
    finally:
        e.close()


# ---------------------------------------------------------------- M51511-007 (V275)
def codex(**window):
    return usage.parse_codex({"result": {"rateLimits": {"primary": window}}})


def test_a_header_reading_that_cannot_be_trusted_is_left_out():
    assert codex(usedPercent=20, windowDurationMins=300) == [{"key": "5h", "left": 80, "main": True}]
    assert codex(usedPercent=20, windowDurationMins=10080) == [{"key": "week", "left": 80, "main": True}]
    for window in ({"usedPercent": True, "windowDurationMins": 300},            # not a number
                   {"usedPercent": 20, "windowDurationMins": 1440},             # neither of the two known windows
                   {"usedPercent": 20},
                   {"usedPercent": 20, "windowDurationMins": True},
                   {"usedPercent": 140, "windowDurationMins": 300},             # out of range
                   {"usedPercent": -1, "windowDurationMins": 300},
                   {"usedPercent": float("nan"), "windowDurationMins": 300}):
        assert codex(**window) == [], window
    both = usage.parse_codex({"result": {"rateLimits": {
        "primary": {"usedPercent": 140, "windowDurationMins": 300},
        "secondary": {"usedPercent": 40, "windowDurationMins": 10080}}}})
    assert both == [{"key": "week", "left": 60, "main": True}]                 # the sound window stays
    groups = lambda fraction: usage.parse_groups([{"name": "x", "buckets": [
        {"window": "5h", "remaining_fraction": fraction}]}])
    assert [w["left"] for w in groups(0.5)] == [50] and [w["left"] for w in groups(1)] == [100]
    for fraction in (1.2, -0.1, float("inf"), float("nan"), True):
        assert groups(fraction) == [], fraction


# ---------------------------------------------------------------- M51511-008 (V276)
def test_limits_are_integers_when_a_delegation_is_created_and_when_its_plan_is_approved():
    e = make()
    try:
        _, pre = e.preflight()
        body = {"preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
                "call_limit": 6, "scarce_limit": 0}
        for name, value in (("call_limit", 6.0), ("scarce_limit", 0.0), ("call_limit", True)):
            status, out = e.post("/api/delegate", dict(body, **{name: value}))
            assert status == 422 and out["error"]["details"]["field"] == name, out
        status, out = e.post("/api/delegate", body)
        assert status == 202
        snap = e.wait(out["id"], ["awaiting_approval"])
        for name, value in (("call_limit", 6.0), ("scarce_limit", 0.0)):
            status, out = e.approve(snap, **{name: value})
            assert status == 422 and out["error"]["details"]["field"] == name, out
        assert e.approve(snap)[0] == 200
    finally:
        e.close()
