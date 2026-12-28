"""v5.18: P2 acceptance, second slice (V317-V322): cancel one task or one review, explicit
skip, edge waivers and where a review requirement comes from, what a pass may cite, and the
second schema segment. Reviews are on for each instance here; only the stand-in CLI runs.
"""
import json

from delegate.tests.helpers import make, report, task, url, wait_for
from delegate.tests.test_v517 import act, envelopes, reviewing, run, started, verify_plan


def ledger(e, did):
    used, reserved, _, open_rows = e.ledger(did)
    return used, reserved, open_rows


def test_v317_canceling_a_review_keeps_the_execution():
    e = make({"reviews": {"T01": {"sleep": 6}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=14)
        e.approve(e.wait(did, ["awaiting_approval"]))
        reviewing(e, did, "T01")
        assert "cancel_review" in task(e.get(url(did))[1], "T01")["allowed_actions"]
        assert act(e, did, "T01", "cancel", scope="neither")[0] == 422
        status, out = act(e, did, "T01", "cancel", scope="review", reason="taking too long")
        assert status == 200, out
        snap = wait_for(lambda: (lambda s: s if task(s, "T01")["status"] == "done" else None)(e.get(url(did))[1]), 10)
        t01 = task(snap, "T01")
        assert (t01["verdict"], t01["reason"], t01["attempt"]) == ("unverified", "review_canceled", 1)
        assert len(started(e, "execute", "T01")) == 1 and "cancel_pending" not in t01
        assert act(e, did, "T01", "cancel", scope="review")[0] == 409       # nothing of it is being reviewed now
        e.wait(did, ["needs_attention"])
        assert act(e, did, "T01", "review-again")[0] == 200                 # the same result, judged after all
        snap = wait_for(lambda: (lambda s: s if task(s, "T01")["status"] == "reviewing" else None)(e.get(url(did))[1]), 10)
        assert e.post(url(did, "/cancel"), {"expected_revision": snap["revision"]})[0] in (200, 202)
        e.wait(did, ["canceled"])
        assert ledger(e, did)[1:] == (0, 0)
    finally:
        e.close()


def test_v318_canceling_a_task_ends_it_and_it_can_be_run_again():
    e = make({"tasks": {"T01": {"sleep": 6}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=16)
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_for(lambda: started(e, "execute", "T01"), 10)
        wait_for(lambda: task(e.get(url(did))[1], "T02")["verdict"] == "passed", 10)
        assert ledger(e, did)[1] == 1                           # T01 runs, and the review held for it is still reserved
        status, out = act(e, did, "T01", "cancel", scope="task")
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        t01, t03 = task(snap, "T01"), task(snap, "T03")
        assert (t01["status"], t01["reason"], t01["attempt"]) == ("canceled", "user_cancel", 1)
        assert t01["allowed_actions"] == ["retry", "skip"]
        assert t03["status"] == "blocked" and t03["blockers"] == [{"task": "T01", "cause": "canceled"}]
        assert ledger(e, did)[1:] == (0, 0)                     # the held review went back with it
        state = e.app.store.conn.execute("SELECT state FROM delegate_attempts WHERE delegation_id=? AND "
                                         "task_id='T01' AND attempt=1", (did,)).fetchone()[0]
        assert state == "canceled" and not started(e, "review", "T01")
        # a task whose result was released is not canceled; one that has not started is, at once
        assert act(e, did, "T02", "cancel", scope="task")[0] == 409
        assert act(e, did, "T03", "cancel", scope="task")[0] == 200
        snap = e.get(url(did))[1]
        assert task(snap, "T03")["status"] == "canceled" and task(snap, "T03")["attempt"] == 0

        e2 = json.loads((e.tmp / "scenario.json").read_text())
        e2["tasks"]["T01"]["sleep"] = 0
        (e.tmp / "scenario.json").write_text(json.dumps(e2))
        assert act(e, did, "T03", "retry")[0] == 200            # canceled, not finished: both can run again
        assert act(e, did, "T01", "retry")[0] == 200
        snap = e.wait(did, ["done"])
        assert [(t["verdict"], t["attempt"]) for t in snap["tasks"]] == [("passed", 2), ("passed", 1), ("passed", 1)]
        assert "完整交付 · 已验收" in report(e, snap)
    finally:
        e.close()


def test_v318_single_task_commands_do_not_exist_without_reviews():
    e = make({"tasks": {"T01": {"sleep": 3}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_for(lambda: started(e, "execute", "T01"), 10)
        snap = e.get(url(did))[1]
        for action, body in (("cancel", {"scope": "task"}), ("skip", {"confirm": True}), ("waive-edge", {"parent": "T01"})):
            assert e.post(url(did, "/task/T01/" + action), dict(body, expected_revision=snap["revision"], attempt=1))[0] == 404
        assert "waivers" not in snap and task(snap, "T01")["allowed_actions"] == []
        snap = e.wait(did, ["done"])
        assert "完整交付 · 未经验收" in report(e, snap)
        assert e.app.store.versions() == [(1, "readonly")]     # the second schema segment was not installed
    finally:
        e.close()


def test_v319_skipping_gives_a_task_up_and_says_so_in_the_report():
    e = make({"reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14)
        assert task(snap, "T02")["verdict"] == "unapproved"
        assert act(e, did, "T02", "skip")[0] == 422                         # it has to be confirmed
        assert act(e, did, "T01", "skip", confirm=True)[0] == 409           # a released result is not skipped
        status, out = act(e, did, "T02", "skip", confirm=True)
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        t02, t03 = task(snap, "T02"), task(snap, "T03")
        assert (t02["status"], t02["verdict"], t02["allowed_actions"]) == ("skipped", None, [])
        assert t03["blockers"] == [{"task": "T02", "cause": "skipped"}] and t03["waivable"] == []
        # the refusal it was given is still on record
        assert t02["review"]["decision"] == "reject"
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        snap = e.wait(did, ["done"])
        assert snap["outcome"] == "partial" and "部分交付" in report(e, snap)
    finally:
        e.close()


def edit(e, did, change):
    """Submit the plan again as the user edited it."""
    snap = e.wait(did, ["awaiting_approval"])
    plan = snap["plan"]["body"]
    change(plan)
    status, snap = e.post("/api/delegate/%s/plan/preview" % did, {"expected_revision": snap["revision"], "plan": plan})
    assert status == 200, snap
    return snap


def test_v320_an_edge_can_be_waived_when_the_review_was_only_suggested():
    e = make({"plans": [verify_plan("T02")], "reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], review_mode="writes_only", call_limit=10)
        t03 = task(snap, "T03")
        assert task(snap, "T02")["verdict"] == "unapproved" and t03["waivable"] == ["T02"]
        spec = json.loads(e.app.store.conn.execute(
            "SELECT spec_json FROM delegate_tasks WHERE delegation_id=? AND id='T02'", (did,)).fetchone()[0])
        assert spec["review_source"] == ["plan"]
        body = {"parent": "T02", "parent_attempt": 1, "acknowledge": True, "impact": "T03 goes on\nwithout the data check"}
        assert act(e, did, "T03", "waive-edge", **dict(body, acknowledge=False))[0] == 422
        assert act(e, did, "T03", "waive-edge", **dict(body, parent_attempt=4))[0] == 409
        status, out = act(e, did, "T03", "waive-edge", **dict(body, parent="T01"))
        assert status == 422 and out["error"]["code"] == "WAIVER_NOT_ALLOWED", out      # T01 is not missing
        status, out = act(e, did, "T03", "waive-edge", **body)
        assert status == 200 and out["waiver_id"], out
        wait_for(lambda: task(e.get(url(did))[1], "T03")["status"] == "done", 10)
        # T03 ran, but T02 is still a refused result: nothing is summed up until the user says so
        snap = e.wait(did, ["needs_attention"])
        assert snap["reason"] == "review" and task(snap, "T03")["verdict"] == "not_reviewed"
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        snap = e.wait(did, ["done"])
        w = snap["waivers"][0]
        assert (w["id"], w["state"], w["consumed_attempt"], w["parent_state"]) == (out["waiver_id"], "consumed", 1, "done+unapproved")
        assert w["missing_reason"] == "review_rejected" and w["impact"] == "T03 goes on without the data check"
        sent = envelopes(e, did, "execute", "T03")[0]
        got = {i["task_id"]: i for i in sent["inputs"]}
        assert got["T01"]["summary"] and "summary" not in got["T02"]           # nothing of the refused result
        assert got["T02"]["waived"] is True and got["T02"]["waiver_id"] == w["id"]
        assert "review_source" not in envelopes(e, did, "execute", "T02")[0]["task"]
        # the gap is permanent: the delegation finished, and it is still not a complete delivery
        assert snap["outcome"] == "partial" and task(snap, "T02")["verdict"] == "unapproved"
        frozen = json.loads(e.app.store.conn.execute(
            "SELECT frozen_inputs_json FROM delegations WHERE id=?", (did,)).fetchone()[0])
        assert [g["status"] for g in frozen["gaps"]] == ["done", "waived_input"]
    finally:
        e.close()


def test_v320_forced_reviews_cannot_be_waived():
    # the user marked T02 for review while editing the plan
    e = make({"reviews": {"T02": {"verdicts": ["reject"]}, "T01": {"verdicts": ["reject"]}}}, review=True)
    try:
        did = e.create(review_mode="writes_only", call_limit=10)
        snap = edit(e, did, lambda plan: plan["tasks"][1].update(verify=True))
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        spec = json.loads(e.app.store.conn.execute(
            "SELECT spec_json FROM delegate_tasks WHERE delegation_id=? AND id='T02'", (did,)).fetchone()[0])
        assert spec["review_source"] == ["user"] and task(snap, "T03")["waivable"] == []
        status, out = act(e, did, "T03", "waive-edge", parent="T02", parent_attempt=1, acknowledge=True)
        assert status == 422 and out["error"]["code"] == "WAIVER_NOT_ALLOWED" and out["error"]["details"]["reason"] == "forced_review", out
    finally:
        e.close()
    e = make({"reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], review_mode="strict", call_limit=10)
        status, out = act(e, did, "T03", "waive-edge", parent="T02", parent_attempt=1, acknowledge=True)
        assert status == 422 and out["error"]["details"]["reason"] == "strict_policy", out
        assert snap["waivers"] == []
    finally:
        e.close()


def test_v320_a_waiver_not_yet_used_is_void_once_the_parent_is_released():
    e = make({"plans": [verify_plan("T02")], "tasks": {"T01": {"sleep": 5}}, "reviews": {"T02": {"fail": [0]}}},
             review=True)
    try:
        did = e.create(review_mode="writes_only", call_limit=10)
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_for(lambda: task(e.get(url(did))[1], "T02")["verdict"] == "unverified", 10)
        status, out = act(e, did, "T03", "waive-edge", parent="T02", parent_attempt=1, acknowledge=True)
        assert status == 200, out                               # T03 still waits for T01, so the waiver is unused
        assert act(e, did, "T02", "review-again")[0] == 200
        snap = e.wait(did, ["done"])
        assert snap["waivers"][0]["state"] == "voided" and snap["outcome"] == "complete"
        got = {i["task_id"]: i for i in envelopes(e, did, "execute", "T03")[0]["inputs"]}
        assert got["T02"]["summary"] and "waived" not in got["T02"]            # it got the real, released result
    finally:
        e.close()


def test_v321_a_pass_must_cite_what_the_coordinator_was_given():
    pass_citing = lambda ref: {"decision": "pass", "feedback": "", "escalate": None, "criteria": [
        {"index": 0, "passed": True, "evidence": [ref], "reason": "shown in the summary"}]}
    e = make({"reviews": {"T01": {"verdicts": [pass_citing("the summary"), pass_citing("A000000000000")]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14)
        t01 = task(snap, "T01")
        assert (t01["verdict"], t01["reason"]) == ("unverified", "review_invalid")
        assert act(e, did, "T01", "review-again")[0] == 200     # an id that is not an artifact of this delegation
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T01")["reason"] == "review_invalid" and len(started(e, "review", "T01")) == 2
        given = envelopes(e, did, "review", "T01")[0]
        assert given["reply"]["criteria"][0]["evidence"] == [given["result"]["artifact_id"]]
    finally:
        e.close()


def test_v321_a_result_too_large_to_send_whole_is_not_reviewed():
    big = [{"locator": "x" * 4000} for _ in range(70)]          # about 280 KiB of evidence
    e = make({"tasks": {"T01": {"evidence": big}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14)
        t01 = task(snap, "T01")
        assert (t01["status"], t01["verdict"], t01["reason"]) == ("done", "unverified", "review_input_too_large")
        assert not started(e, "review", "T01") and ledger(e, did)[1:] == (0, 0)
        assert task(snap, "T02")["verdict"] == "passed"
    finally:
        e.close()


def test_v322_the_second_schema_segment_comes_with_reviews_and_p1_reads_it():
    e = make(review=True)
    try:
        assert e.app.store.versions() == [(1, "readonly"), (2, "collaboration")]
        did, snap = run(e, ["done"], call_limit=8)
        e.review = False                                        # the same data root, opened by a P1 service
        e.restart()
        assert e.app.store.versions() == [(1, "readonly"), (2, "collaboration")]
        again = e.get(url(did))[1]
        assert again["status"] == "done" and [t["verdict"] for t in again["tasks"]] == ["passed"] * 3
        other = e.create()                                      # and it still runs P1 work on that database
        e.approve(e.wait(other, ["awaiting_approval"]))
        assert all(t["verdict"] == "not_reviewed" for t in e.wait(other, ["done"])["tasks"])
    finally:
        e.close()
