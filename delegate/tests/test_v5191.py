"""v5.19.1: the summary is told what the user answered (V346, V347).

A real run showed the gap. A task asked who a guide was for, the user answered, and the
task wrote the guide for that reader. The Synthesizer was given the goal ("ask me first")
and the finished result, but not the answer, so its report called the choice an assumption
and asked the question again, under a "用户决定" section that already held the answer.
"""
import json

from delegate import delegate_prompts as prompts
from delegate.tests.helpers import frozen, make, report, set_rule, task, url
from delegate.tests.test_v515 import ASK, asking, decide


def synthesis_prompt(e, did):
    inv = e.app.store.conn.execute(
        "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='synthesize' "
        "ORDER BY started_at DESC", (did,)).fetchone()[0]
    return json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())


# ---------------------------------------------------------------- M5191-001 (V346)
def test_the_summary_gets_the_answers_the_accepted_result_was_written_with():
    e, did, snap = asking({"ask": [ASK]})
    try:
        status, out = decide(e, did, snap, option=1, note="the old clients are gone")
        assert status == 200, out
        done = e.wait(did, ["done"])
        sent = synthesis_prompt(e, did)
        by_task = {r["task_id"]: r for r in sent["results"]}
        answered = [dict(ASK, answer="Remove it now", note="the old clients are gone")]
        assert by_task["T02"]["decisions"] == answered             # the same entries the re-run task was given
        assert by_task["T02"]["attempt"] == 2
        assert "decisions" not in by_task["T01"] and "decisions" not in by_task["T03"]
        assert sent["decisions_hint"] == prompts.SYNTHESIS_DECIDED_HINT
        assert frozen(e, did)["T02"]["decisions"] == answered      # frozen with the rest of the summary's input
        text = report(e, done)                                     # Arena's own section is unchanged
        assert "## 用户决定" in text and "Remove it now" in text
    finally:
        e.close()


def test_two_answers_reach_the_summary_in_the_order_they_were_given():
    second = {"question": "Announce the removal?", "options": ["Yes", "No"]}
    e, did, snap = asking({"ask": [ASK, second]}, call_limit=9)
    try:
        assert decide(e, did, snap, option=0)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T02")["attempt"] == 2
        assert decide(e, did, snap, option=1)[0] == 200
        e.wait(did, ["done"])
        got = {r["task_id"]: r for r in synthesis_prompt(e, did)["results"]}["T02"]
        assert got["attempt"] == 3
        assert got["decisions"] == [dict(ASK, answer="Keep it for one release"), dict(second, answer="No")]
    finally:
        e.close()


# ---------------------------------------------------------------- M5191-001 (V347)
def test_a_question_nobody_answered_is_not_passed_on_and_plain_runs_are_unchanged():
    e, did, snap = asking({"ask": [ASK]})
    try:
        set_rule(e, "T02", {})                                     # the retry skips the question
        status, out = e.post(url(did, "/task/T02/retry"), {"expected_revision": snap["revision"], "attempt": 1})
        assert status == 200, out
        done = e.wait(did, ["done"])
        sent = synthesis_prompt(e, did)
        assert all("decisions" not in r for r in sent["results"]) and "decisions_hint" not in sent
        assert ASK["question"] not in json.dumps(sent)             # the model's question goes nowhere unanswered
        assert "未作答" in report(e, done)
    finally:
        e.close()
    e = make()
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        e.wait(did, ["done"])
        sent = synthesis_prompt(e, did)
        assert set(sent) == {"purpose", "rules", "goal", "success_criteria", "results", "gaps", "reply"}
    finally:
        e.close()
