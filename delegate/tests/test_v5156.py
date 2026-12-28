"""v5.15.6: a delegation can be created with questions to the user turned off (V253-V255).
Scripted stand-in CLI only; no model is called.
"""
from delegate import delegate_prompts as prompts
from delegate.tests.helpers import make, prompt_of, run_to, task, url

ASK = {"question": "用哪种方案？", "options": ["A", "B"]}


# ---------------------------------------------------------------- M5156-001 (V253)
def test_questions_are_on_unless_the_delegation_was_created_with_them_off():
    e = make({"tasks": {"T01": {"ask": [ASK]}}})
    try:
        status, pre = e.preflight()
        assert status == 200 and pre["allow_questions"] is True              # the default, as before
        assert e.preflight(allow_questions="no")[1]["error"]["details"]["field"] == "allow_questions"
        assert e.preflight(allow_questions=False)[1]["allow_questions"] is False
        did, snap = run_to(e, ["needs_attention"], pattern="routing")
        assert snap["allow_questions"] is True and task(snap, "T01")["decision"]["question"] == ASK["question"]
        assert prompt_of(e, did, "T01")["decision_hint"] == prompts.DECISION_HINT
        assert e.post(url(did, "/clone"), {})[1]["allow_questions"] is True
    finally:
        e.close()


# ---------------------------------------------------------------- M5156-002 (V254)
def test_with_questions_off_the_task_is_told_so_and_a_question_is_a_plain_failure():
    e = make({"tasks": {"T01": {"ask_always": ASK}}})
    try:
        did, snap = run_to(e, ["needs_attention"], pattern="routing", allow_questions=False)
        assert snap["allow_questions"] is False
        t = task(snap, "T01")
        assert (t["status"], t["reason"]) == ("failed", "decision_disabled")
        assert "decision" not in t and t["allowed_actions"] == ["retry"]     # nothing to answer, an ordinary retry
        told = prompt_of(e, did, "T01")
        assert told["decision_hint"] == prompts.QUESTIONS_OFF_HINT and "unresolved" in told["decision_hint"]
        scope = e.app.store.conn.execute("SELECT scope_json FROM delegations WHERE id=?", (did,)).fetchone()[0]
        assert '"decisions"' not in scope                                    # no round was recorded or counted
        status, out = e.post(url(did, "/task/T01/decide"), {"expected_revision": snap["revision"], "attempt": 1,
                                                            "option": 0})
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        assert e.post(url(did, "/clone"), {})[1]["allow_questions"] is False
    finally:
        e.close()


# ---------------------------------------------------------------- M5156-002 (V255)
def test_with_questions_off_a_task_that_does_not_ask_runs_as_usual_and_the_report_has_no_decisions():
    e = make()
    try:
        did, done = run_to(e, ["done"], allow_questions=False)
        assert done["outcome"] == "complete" and done["budget"]["used"] == 5
        text = e.get(url(did, "/artifacts/" + done["final_artifact_id"]))[1]["text"]
        assert "## 用户决定" not in text
        assert all(prompt_of(e, did, tid)["decision_hint"] == prompts.QUESTIONS_OFF_HINT for tid in ("T01", "T02", "T03"))
    finally:
        e.close()
