"""v5.24.10: the planner is told how a question to the user works (V378, V379).

A real run showed the gap. The goal said "ask me who the reader is before you write". The
Orchestrator planned one task whose whole job was to ask, with "a question for the user" as
its deliverable and "do not write the guide" in its brief. The task asked, the user answered,
the same task ran again with the answer and, as briefed, wrote nothing. The delegation ended
complete without the guide. Nothing in the planning envelope said that the asking task runs
again with the answer and has to finish the work then.
"""
import json

from delegate import delegate_prompts as prompts
from delegate.tests.helpers import make
from delegate.tests.test_step2 import BAD


def plan_prompt_sent(e, did):
    inv = e.app.store.conn.execute(
        "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='plan'", (did,)).fetchone()[0]
    return json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())


# ---------------------------------------------------------------- M52410-001 (V378)
def test_the_planner_is_told_that_the_asking_task_finishes_the_work():
    e = make()
    try:
        did = e.create()
        e.wait(did, ["awaiting_approval"])
        sent = plan_prompt_sent(e, did)
        assert sent["questions_hint"] == prompts.PLAN_QUESTIONS_HINT
    finally:
        e.close()
    hint = prompts.PLAN_QUESTIONS_HINT
    for needed in ("runs again with the answer", "only job is to ask", "deliverable"):
        assert needed in hint, needed
    assert str(prompts.DECISION_ROUNDS_MAX) in hint                # the limit the engine enforces


# ---------------------------------------------------------------- M52410-001 (V379)
def test_with_questions_off_the_planner_is_told_tasks_cannot_ask():
    e = make()
    try:
        did = e.create(allow_questions=False)
        e.wait(did, ["awaiting_approval"])
        sent = plan_prompt_sent(e, did)
        assert sent["questions_hint"] == prompts.PLAN_QUESTIONS_OFF_HINT
        assert "cannot put questions" in prompts.PLAN_QUESTIONS_OFF_HINT
    finally:
        e.close()


def test_a_repair_call_carries_the_same_hint():
    e = make({"plans": [BAD]})                     # the first plan is refused, the repair gets the default one
    try:
        did = e.create()
        e.wait(did, ["awaiting_approval"])
        rows = e.app.store.conn.execute(
            "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose IN ('plan','repair') "
            "ORDER BY started_at", (did,)).fetchall()
        assert len(rows) == 2
        for (inv,) in rows:
            sent = json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())
            assert sent["questions_hint"] == prompts.PLAN_QUESTIONS_HINT
    finally:
        e.close()
