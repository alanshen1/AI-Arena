"""``D/resume`` also releases work that waits on a capability inside the acceptance path: a
result whose review cannot be sent because the Coordinator lost its capability, and a rework
whose slot did (§5.1, §9). Only the stand-in CLI runs.
"""
import json

from delegate.tests.helpers import make, set_rule, task, url, wait_for
from delegate.tests.test_v517 import started, verify_plan

COORDINATOR = ("claude", "text_only", "opus")


def restore(e, tool, access, model):
    """Verified again, the way a probe would record it."""
    with e.app.engine.lock:
        e.app.store.conn.execute("UPDATE delegate_capabilities SET state='verified' WHERE tool=? AND access=? "
                                 "AND state='stale'", (tool, access))
        e.app.store.conn.commit()
    e.app.engine.clear_stale_capability(tool, access, model)


def resume(e, did):
    return e.post(url(did, "/resume"), {"expected_revision": e.get(url(did))[1]["revision"]})


def facts(e, did):
    s = e.get(url(did))[1]
    return s["status"], s["revision"], s["epoch"], s["budget"], [(t["status"], t["wait"], t["attempt"]) for t in s["tasks"]]


def begin(e, **create):
    did = e.create(review_mode="strict", call_limit=20, **create)
    assert e.approve(e.wait(did, ["awaiting_approval"]))[0] == 200
    return did


def parked(e):
    """T01 and T02 ran; neither can be reviewed because the Coordinator lost its capability."""
    did = e.create(review_mode="strict", call_limit=20)
    snap = e.wait(did, ["awaiting_approval"])
    e.app.engine.mark_capability_stale(*COORDINATOR)
    assert e.approve(snap)[0] == 200
    snap = e.wait(did, ["needs_attention"])
    assert snap["reason"] == "capability"
    assert [(t["status"], t["wait"]) for t in snap["tasks"][:2]] == [("awaiting_review", "capability")] * 2
    return did, snap


def test_resume_sends_the_waiting_reviews_once_the_coordinator_is_verified_again():
    e = make(review=True)
    try:
        did, snap = parked(e)
        assert "resume" in snap["allowed_actions"]
        before = facts(e, did)
        status, out = resume(e, did)                        # still not verified: refused, and nothing moved
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED"
        assert facts(e, did) == before and not started(e, "review")
        restore(e, *COORDINATOR)
        status, out = resume(e, did)
        assert status == 200 and out["epoch"] == snap["epoch"], out
        done = e.wait(did, ["done"])
        assert [t["verdict"] for t in done["tasks"]] == ["passed"] * 3
        for tid in ("T01", "T02"):                          # the same result, judged once; nothing ran again
            assert len(started(e, "execute", tid)) == len(started(e, "review", tid)) == 1
        assert e.ledger(did) == (8, 0, 8, 0)
    finally:
        e.close()


def test_a_review_whose_reservation_was_given_back_is_claimed_anew():
    e = make(review=True)
    try:
        did, snap = parked(e)
        conn = e.app.store.conn
        with e.app.engine.tx():
            for r in conn.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? AND state='reserved'",
                                  (did,)).fetchall():
                e.app.engine._release(r["id"])
        assert e.ledger(did)[1] == 0
        restore(e, *COORDINATOR)
        assert resume(e, did)[0] == 200
        e.wait(did, ["done"])
        assert e.ledger(did) == (8, 0, 8, 0) and len(started(e, "review")) == 3
    finally:
        e.close()


def test_one_item_that_can_go_on_is_enough():
    e = make(review=True)
    try:
        roles = e.roles()
        roles["Subagents"][1].update(tool="codex", model="gpt-x")
        did = e.create(review_mode="strict", call_limit=20, roles=roles)
        snap = e.wait(did, ["awaiting_approval"])
        e.app.engine.mark_capability_stale(*COORDINATOR)
        e.app.engine.mark_capability_stale("codex", "read_files", "gpt-x")
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert [(t["status"], t["wait"]) for t in snap["tasks"][:2]] == [("awaiting_review", "capability"),
                                                                       ("pending", "capability")]
        restore(e, "codex", "read_files", "gpt-x")          # the slot is back, the Coordinator is not
        assert resume(e, did)[0] == 200
        snap = wait_for(lambda: (lambda s: s if s["status"] == "needs_attention" and task(s, "T02")["attempt"] else None)(
            e.get(url(did))[1]))
        assert task(snap, "T02")["status"] == "awaiting_review" and not started(e, "review")
        assert "resume" in snap["allowed_actions"]
    finally:
        e.close()


def test_a_rework_that_waits_for_its_slot_is_resumed_too():
    e = make({"reviews": {"T01": {"verdicts": ["redo"], "sleep": 1.0}}}, review=True)
    try:
        did = begin(e)
        wait_for(lambda: started(e, "review", "T01") and task(e.get(url(did))[1], "T02")["verdict"] == "passed")
        e.app.engine.mark_capability_stale("claude", "read_files", "opus")
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T01")["status"], task(snap, "T01")["wait"]) == ("redo", "capability")
        assert "resume" in snap["allowed_actions"] and resume(e, did)[0] == 422
        restore(e, "claude", "read_files", "opus")
        assert resume(e, did)[0] == 200
        done = e.wait(did, ["done"])
        assert (task(done, "T01")["attempt"], task(done, "T01")["verdict"]) == (2, "passed")
    finally:
        e.close()


def test_a_result_that_was_reviewed_without_a_verdict_is_still_not_resumed():
    e = make({"reviews": {"T01": {"fail": [0]}}}, review=True)
    try:
        did = begin(e)
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T01")["verdict"] == "unverified" and "resume" not in snap["allowed_actions"]
        assert resume(e, did)[0] == 409 and len(started(e, "review", "T01")) == 1
    finally:
        e.close()


def test_an_interrupted_delegation_with_only_such_a_review_left_stays_interrupted():
    e = make({"tasks": {"T02": {"sleep": 30}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=20)
        snap = e.wait(did, ["awaiting_approval"])
        e.app.engine.mark_capability_stale(*COORDINATOR)
        assert e.approve(snap)[0] == 200
        wait_for(lambda: started(e, "execute", "T02") and task(e.get(url(did))[1], "T01")["status"] == "awaiting_review")
        assert e.post(url(did, "/interrupt"), {})[0] == 200
        snap = e.wait(did, ["interrupted"])
        assert e.post(url(did, "/task/T02/cancel"), {"expected_revision": snap["revision"], "attempt": 1,
                                                     "scope": "task"})[0] == 200
        before = facts(e, did)
        status, out = resume(e, did)
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED"
        assert facts(e, did) == before and before[0] == "interrupted"
        restore(e, *COORDINATOR)
        status, out = resume(e, did)
        assert status == 200 and out["epoch"] == before[2] + 1
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T01")["verdict"] == "passed" and len(started(e, "execute", "T01")) == 1
    finally:
        e.close()


def waived_child(e, **roles):
    """T02 was refused and its edge waived; T03 ran without it and waits for the Coordinator."""
    did = e.create(review_mode="writes_only", call_limit=20, **roles)
    assert e.approve(e.wait(did, ["awaiting_approval"]))[0] == 200
    snap = e.wait(did, ["needs_attention"])
    assert task(snap, "T02")["verdict"] == "unapproved" and task(snap, "T03")["waivable"] == ["T02"]
    e.app.engine.mark_capability_stale(*COORDINATOR)
    return did


def waive(e, did):
    snap = e.get(url(did))[1]
    status, out = e.post(url(did, "/task/T03/waive-edge"), {
        "expected_revision": snap["revision"], "attempt": 0, "parent": "T02", "parent_attempt": 1, "acknowledge": True})
    assert status == 200, out


def test_a_review_behind_a_waived_edge_is_judged_like_any_other():
    e = make({"plans": [verify_plan("T02", "T03")], "reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        did = waived_child(e)
        waive(e, did)
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T03")["status"], task(snap, "T03")["wait"]) == ("awaiting_review", "capability")
        before = facts(e, did)
        assert resume(e, did)[0] == 422 and facts(e, did) == before
        restore(e, *COORDINATOR)
        assert resume(e, did)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T03")["verdict"] == "passed" and len(started(e, "review", "T03")) == 1
    finally:
        e.close()


def test_a_task_behind_a_waived_edge_that_waits_for_its_slot_is_judged_too():
    e = make({"plans": [verify_plan("T02", "T03")], "reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        did = waived_child(e)
        restore(e, *COORDINATOR)
        e.app.engine.mark_capability_stale("claude", "read_files", "opus")
        waive(e, did)
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T03")["status"], task(snap, "T03")["wait"]) == ("pending", "capability")
        before = facts(e, did)
        assert resume(e, did)[0] == 422 and facts(e, did) == before
        restore(e, "claude", "read_files", "opus")
        assert resume(e, did)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T03")["verdict"] == "passed"
    finally:
        e.close()


def test_a_review_that_can_go_on_is_not_refused_for_a_slot_that_cannot():
    def one(tid, deps, slot):
        t = dict(verify_plan("T02", "T03")["tasks"][0], id=tid, depends_on=deps, slot_id=slot, verify=tid != "T04")
        return t
    plan = {"schema_version": 3, "tasks": [one("T01", [], "slot-1"), one("T02", [], "slot-1"),
                                           one("T03", ["T01", "T02"], "slot-1"), one("T04", ["T01"], "slot-2")]}
    e = make({"plans": [plan], "reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        roles = e.roles()
        roles["Subagents"][1].update(tool="codex", model="gpt-x")
        e.app.engine.refresh_fingerprints()
        did = e.create(review_mode="writes_only", call_limit=20, roles=roles)
        snap = e.wait(did, ["awaiting_approval"])
        e.app.engine.mark_capability_stale("codex", "read_files", "gpt-x")
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T04")["wait"] == "capability" and task(snap, "T02")["verdict"] == "unapproved"
        e.app.engine.mark_capability_stale(*COORDINATOR)
        waive(e, did)
        e.wait(did, ["needs_attention"])
        restore(e, *COORDINATOR)                            # T04's slot stays out
        status, out = resume(e, did)
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T03")["verdict"] == "passed" and task(snap, "T04")["attempt"] == 0
    finally:
        e.close()
