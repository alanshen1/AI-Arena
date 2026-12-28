"""Two things a real handoff showed on 2026-12-27 (trial delegation D0fad87540110).

The Orchestrator suggested the next step as a task with only the fields it could see in the
envelope (id, title, depends_on, slot_id); Arena refused it for a missing field, the round
failed, and the delegation went straight on to a report marked complete after the first step."""
import json

from delegate import delegate_policy as policy
from delegate.tests.helpers import make, task, url
from delegate.tests.test_v517 import started
from delegate.tests.test_v519 import batches, envelope, one, rounds
from delegate.tests.test_v520 import add
from delegate.tests.test_v521 import start

# what the real Orchestrator wrote, shortened
AS_SEEN = {"kind": "append", "task": {"id": "T02", "title": "Rewrite it in plain speech",
                                      "depends_on": ["T01"], "slot_id": "slot-2"}}


def stalled(e, pattern="handoff"):
    did, snap = start(e, pattern=pattern)
    assert e.approve(snap)[0] == 200
    snap = e.wait(did, ["needs_attention"])
    return did, snap


def test_the_round_shows_the_orchestrator_what_a_task_to_append_looks_like():
    e = make({"coordinate": [{"actions": [AS_SEEN]}]}, coordination=True)
    try:
        did, _ = stalled(e)
        given = envelope(e, did)
        example = given["append_task"]
        assert set(policy.REQUIRED_TASK_FIELDS) <= set(example), example
        assert "append_task" in given["coordinate_hint"]
        # the example itself, filled in, is a task Arena takes
        filled = dict(example, id="T02", title="Next", brief="Do it", depends_on=["T01"], slot_id="slot-2",
                      acceptance_criteria=["Done"], deliverable="Text")
        assert set(filled) <= policy.TASK_FIELDS
    finally:
        e.close()


def test_a_handoff_whose_round_failed_waits_for_the_user_instead_of_reporting():
    e = make({"coordinate": [{"actions": [AS_SEEN]}]}, coordination=True)
    try:
        did, snap = stalled(e)
        last = batches(e, did)[-1]
        assert (last["state"], last["reason"]) == ("failed", "nothing_applicable")
        assert snap["reason"] == "coordination_failed" and not started(e, "synthesize")
        assert "synthesize" in snap["allowed_actions"] and "resume" not in snap["allowed_actions"]
        status, out = e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})
        assert status == 409, out                                   # there is nothing to carry on with
        status, out = e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})
        assert status == 200, out                                   # the report is the user's call
        e.wait(did, ["done"])
        assert len(started(e, "synthesize")) == 1 and rounds(e) == 1      # plan, step, round, report: 4 calls
        assert e.app.store.conn.execute("SELECT used FROM delegations WHERE id=?", (did,)).fetchone()[0] == 4
    finally:
        e.close()


def test_the_user_can_add_the_next_step_by_hand_and_the_relay_goes_on():
    e = make({"coordinate": [{"actions": [AS_SEEN]}]}, coordination=True)
    try:
        did, snap = stalled(e)
        status, draft = add(e, did, one("M01", deps=["T01"], slot="slot-2"))
        assert status == 200, draft
        assert e.approve(draft)[0] == 200
        done = e.wait(did, ["done"])
        assert task(done, "M01")["status"] == "done" and len(started(e, "synthesize")) == 1
    finally:
        e.close()


def test_a_failed_call_stalls_a_magentic_plan_too_but_not_a_pipeline():
    e = make({"coordinate": [{"fail": True}]}, coordination=True)
    try:
        did, snap = start(e, pattern="magentic")
        marks = {"enabled": True, "max_rounds": 2, "triggers": list(policy.COORDINATION_TRIGGERS),
                 "checkpoint_task_ids": ["T01"]}
        plan = {"schema_version": 3, "tasks": snap["plan"]["body"]["tasks"], "coordination": marks}
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200, snap
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert snap["reason"] == "coordination_failed" and rounds(e) == 1 and not started(e, "synthesize")
        assert all(t["status"] == "done" for t in snap["tasks"])        # the plan itself was carried out
    finally:
        e.close()
    e = make({"coordinate": [{"fail": True}]}, coordination=True)
    try:
        did, snap = start(e, pattern="pipeline")
        plan = {"schema_version": 3, "tasks": snap["plan"]["body"]["tasks"], "coordination": marks}
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200, snap
        assert e.approve(snap)[0] == 200
        e.wait(did, ["done"])                                            # its plan was whole from the start
        assert rounds(e) == 1
    finally:
        e.close()
