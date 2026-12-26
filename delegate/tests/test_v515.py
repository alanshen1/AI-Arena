"""v5.15: a task may ask the user one structured question (V239-V243).
Scripted stand-in CLI only; no model is called.
"""
import json

import pytest

from delegate import delegate_prompts as prompts
from delegate.delegate_policy import PolicyError
from delegate.tests.helpers import make, prompt_of, report, set_rule, task, url

ASK = {"question": "Keep the old endpoint during migration?", "options": ["Keep it for one release", "Remove it now"]}


def reply(**extra):
    return json.dumps(dict({"summary": "s", "evidence": [], "unresolved": [], "checks": []}, **extra))


def decide(e, did, snap, tid="T02", **body):
    return e.post(url(did, "/task/%s/decide" % tid),
                  dict({"expected_revision": snap["revision"], "attempt": task(snap, tid)["attempt"]}, **body))


def asking(rule, **create):
    e = make({"tasks": {"T02": rule}})
    did = e.create(**create)
    e.approve(e.wait(did, ["awaiting_approval"]))
    return e, did, e.wait(did, ["needs_attention"])


# ---------------------------------------------------------------- M515-001 (V239)
def test_a_reply_may_carry_one_well_formed_question_and_nothing_looser():
    assert "decision" not in prompts.parse_result(reply())
    assert "decision" not in prompts.parse_result(reply(decision=None))
    assert prompts.parse_result(reply(decision=ASK))["decision"] == ASK
    for bad in ("yes?", {"question": "q"}, {"question": "", "options": ["a", "b"]},
                {"question": "q", "options": ["only one"]}, {"question": "q", "options": ["a", "b", "c", "d", "e"]},
                {"question": "q", "options": ["same", "same "]}, {"question": "q", "options": ["a", 2]},
                {"question": "q", "options": ["a", "b"], "approve": True},
                {"question": "q" * 3000, "options": ["a", "b"]}, {"question": "q", "options": ["a", "b" * 300]}):
        with pytest.raises(PolicyError):
            prompts.parse_result(reply(decision=bad))


# ---------------------------------------------------------------- M515-002 (V240)
def test_a_question_stops_the_task_and_the_answer_runs_it_again_as_a_new_call():
    e, did, snap = asking({"ask": [ASK]})
    try:
        t2 = task(snap, "T02")
        assert (t2["status"], t2["reason"], t2["attempt"]) == ("failed", "needs_decision", 1)
        assert t2["decision"] == dict(ASK, attempt=1, summary="T02 needs a decision")
        assert t2["allowed_actions"] == ["decide", "retry"]
        assert task(snap, "T01").get("decision") is None
        # nothing of the question was accepted or handed on
        row = e.app.store.conn.execute("SELECT accepted_attempt, verdict FROM delegate_tasks WHERE delegation_id=? "
                                       "AND id='T02'", (did,)).fetchone()
        assert tuple(row) == (None, None)
        used = snap["budget"]["used"]
        status, out = decide(e, did, snap, option=1, note="  the old clients are gone  ")
        assert status == 200, out
        done = e.wait(did, ["done"])
        t2 = task(done, "T02")
        assert (t2["status"], t2["attempt"], t2.get("decision")) == ("done", 2, None)
        assert done["budget"]["used"] > used                       # the answer paid for a new call
        sent = prompt_of(e, did, "T02")
        assert sent["decisions"] == [dict(ASK, answer="Remove it now", note="the old clients are gone")]
        assert sent["decisions_hint"] == prompts.DECIDED_HINT and sent["decision_hint"] == prompts.DECISION_HINT
        assert "decisions" not in prompt_of(e, did, "T01") and "decisions" not in prompt_of(e, did, "T03")
        text = report(e, done)
        assert "## 用户决定" in text and "Remove it now" in text and "the old clients are gone" in text
        events = [json.loads(r[0]) for r in e.app.store.conn.execute(
            "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='task_status'", (did,))]
        assert {"question": ASK["question"], "options": ASK["options"]} in [p.get("decision") for p in events]
        assert {"attempt": 1, "option": 1} in [p.get("decision") for p in events]
    finally:
        e.close()


# ---------------------------------------------------------------- M515-003 (V241)
def test_an_answer_is_checked_and_a_refused_one_leaves_the_question_open():
    e, did, snap = asking({"ask": [ASK]})
    try:
        for body in ({}, {"option": 2}, {"option": -1}, {"option": True}, {"option": "1"},
                     {"option": 0, "note": "n" * 2000}, {"option": 0, "note": 5}):
            status, out = decide(e, did, snap, **body)
            assert status == 422, (body, out)
        status, out = decide(e, did, snap, tid="T01", option=0)
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        status, out = e.post(url(did, "/task/T02/decide"), {"expected_revision": snap["revision"], "attempt": 7,
                                                            "option": 0})
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT"
        now = e.get(url(did))[1]
        assert task(now, "T02")["decision"]["question"] == ASK["question"] and now["revision"] == snap["revision"]
    finally:
        e.close()


def test_an_answer_the_budget_cannot_pay_for_is_not_recorded():
    e = make({"tasks": {"T02": {"ask": [ASK]}}})
    try:
        did = e.create(call_limit=5)
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        plan["tasks"][2]["depends_on"] = ["T01"]                   # T03 runs without T02: 4 of 5 calls used
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        e.approve(snap)
        snap = e.wait(did, ["needs_attention"])
        status, out = decide(e, did, snap, option=0)
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT", out
        scope = json.loads(e.app.store.conn.execute("SELECT scope_json FROM delegations WHERE id=?",
                                                    (did,)).fetchone()[0])
        assert scope["decisions"]["T02"][0]["answer"] is None
        assert task(e.get(url(did))[1], "T02")["allowed_actions"] == ["decide", "retry"]
    finally:
        e.close()


# ---------------------------------------------------------------- M515-004 (V242)
def test_a_task_asks_at_most_twice_and_is_told_when_it_may_not():
    e, did, snap = asking({"ask_always": ASK})
    try:
        assert decide(e, did, snap, option=0)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T02")["decision"]["attempt"] == 2
        assert decide(e, did, snap, option=1)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        t2 = task(snap, "T02")                                     # the third question is refused, not shown
        assert (t2["reason"], t2["attempt"], t2.get("decision"), t2["allowed_actions"]) == (
            "decision_limit", 3, None, ["retry"])
        sent = prompt_of(e, did, "T02")
        assert sent["decision_hint"] == prompts.NO_MORE_DECISIONS_HINT
        assert [d["answer"] for d in sent["decisions"]] == ASK["options"]
    finally:
        e.close()


# ---------------------------------------------------------------- M515-005 (V243)
def test_a_plain_retry_leaves_the_question_unanswered_and_out_of_the_next_prompt():
    e, did, snap = asking({"ask": [ASK]})
    try:
        set_rule(e, "T02", {})
        status, out = e.post(url(did, "/task/T02/retry"), {"expected_revision": snap["revision"], "attempt": 1})
        assert status == 200, out
        done = e.wait(did, ["done"])
        assert "decisions" not in prompt_of(e, did, "T02")
        assert "未作答" in report(e, done)
    finally:
        e.close()
