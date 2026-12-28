"""v5.17: P2 acceptance, first slice (V309-V316). Reviews run behind a switch that is off
by default; every test here turns it on for its own instance and uses the stand-in CLI.

The stand-in passes every review unless the scenario says otherwise:
    {"reviews": {"T02": {"verdicts": ["redo", "reject"], "fail": [0], "sleep": 1.5, "raw": "..."}}}
"""
import json
import time

from delegate.tests.helpers import make, task, url, wait_for


def started(e, purpose, tid=None):
    return [s for s in e.starts() if s["purpose"] == purpose and s["event"] == "start"
            and (tid is None or s["task"] == tid)]


def envelopes(e, did, purpose, tid):
    """The envelopes sent for one task and purpose, oldest call first."""
    rows = e.app.store.conn.execute(
        "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose=? AND task_id=? ORDER BY rowid",
        (did, purpose, tid)).fetchall()
    paths = [e.tmp / "root" / "runs" / did / "calls" / r["id"] / "prompt.txt" for r in rows]
    return [json.loads(p.read_text()) for p in paths if p.exists()]


def run(e, statuses, **create):
    create.setdefault("review_mode", "strict")
    create.setdefault("call_limit", 12)
    did = e.create(**create)
    status, out = e.approve(e.wait(did, ["awaiting_approval"]))
    assert status == 200, out
    return did, e.wait(did, statuses)


def act(e, did, tid, action, **body):
    snap = e.get(url(did))[1]
    body.setdefault("expected_revision", snap["revision"])
    body.setdefault("attempt", task(snap, tid)["attempt"])
    if action == "review-again":
        body.setdefault("artifact_sha256", task(snap, tid).get("artifact_sha256"))
    return e.post(url(did, "/task/%s/%s" % (tid, action)), body)


def verify_plan(*reviewed):
    """The default three tasks, with ``verify`` set on the named ones."""
    def one(tid, deps, slot):
        return {"id": tid, "title": tid, "brief": "Work", "depends_on": deps, "slot_id": slot,
                "requested_access": ["read_files"], "verify": tid in reviewed,
                "acceptance_criteria": ["Every claim cites a source location"], "deliverable": tid}
    return {"schema_version": 3, "tasks": [one("T01", [], "slot-1"), one("T02", [], "slot-2"),
                                           one("T03", ["T01", "T02"], "slot-1")]}


def test_v309_strict_reviews_every_result_before_it_is_released():
    e = make(review=True)
    try:
        did, snap = run(e, ["done"], call_limit=8)       # 1 plan + 3 executions + 3 reviews + 1 report
        assert [(t["status"], t["verdict"], t["must_review"]) for t in snap["tasks"]] == [("done", "passed", True)] * 3
        assert sorted(s["task"] for s in started(e, "review")) == ["T01", "T02", "T03"]
        ends = {s["task"]: s["t"] for s in e.starts() if s["purpose"] == "review" and s["event"] == "end"}
        t03 = started(e, "execute", "T03")[0]["t"]
        assert t03 >= max(ends["T01"], ends["T02"])      # nothing was handed on before its verdict
        assert task(snap, "T01")["review"]["decision"] == "pass"
        assert snap["plan"]["estimate"]["base"] == 8 and snap["plan"]["estimate"]["upper"] == 14
        pre = e.preflight(review_mode="strict", call_limit=8)[1]
        assert [f["purpose"] for f in pre["flows"]].count("review") == 1
        assert [f for f in pre["flows"] if f["purpose"] == "review"][0]["forms"] == ["task_results"]
        assert e.ledger(did)[:2] == (8, 0) and e.ledger(did)[3] == 0
        review = envelopes(e, did, "review", "T01")[0]
        assert review["purpose"] == "review" and review["result"]["summary"] and review["attempt"] == 1
        assert set(review["task"]) == {"id", "title", "brief", "deliverable", "acceptance_criteria"}
    finally:
        e.close()


def test_v309_reviews_stay_off_unless_the_service_was_started_with_them():
    e = make()
    try:
        status, pre = e.preflight(review_mode="strict", call_limit=8)
        assert status == 200 and {"reason": "review_needs_p2"} in pre["unmet"]
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        snap = e.wait(did, ["done"])
        assert all(t["verdict"] == "not_reviewed" and "must_review" not in t for t in snap["tasks"])
        assert not started(e, "review")
        assert e.post(url(did, "/task/T01/review-again"), {"expected_revision": snap["revision"], "attempt": 1})[0] == 404
    finally:
        e.close()


def test_v309_the_first_reviews_are_part_of_the_base_path():
    e = make(review=True)
    try:
        did = e.create(review_mode="strict", call_limit=7)
        status, out = e.approve(e.wait(did, ["awaiting_approval"]))
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT", out
        assert not started(e, "execute")
    finally:
        e.close()


def test_v310_writes_only_reviews_what_the_plan_marked():
    e = make({"plans": [verify_plan("T02")]}, review=True)
    try:
        did, snap = run(e, ["done"], review_mode="writes_only", call_limit=6)    # one review on the base path
        assert [t["verdict"] for t in snap["tasks"]] == ["not_reviewed", "passed", "not_reviewed"]
        assert [s["task"] for s in started(e, "review")] == ["T02"]
        assert e.ledger(did)[:2] == (6, 0)
    finally:
        e.close()


def test_v311_a_review_that_fails_leaves_the_result_unverified_and_can_be_repeated():
    e = make({"reviews": {"T02": {"fail": [0]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"])
        t02, t03 = task(snap, "T02"), task(snap, "T03")
        assert (t02["status"], t02["verdict"], t02["reason"], t02["attempt"]) == ("done", "unverified", "review_failed", 1)
        assert t02["allowed_actions"] == ["review_again", "retry", "skip"]
        assert t03["status"] == "blocked" and t03["blockers"] == [{"task": "T02", "cause": "unverified"}]
        assert snap["reason"] == "review" and not started(e, "execute", "T03")
        used = e.ledger(did)[0]

        status, out = act(e, did, "T02", "review-again", artifact_sha256="0" * 64)
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT", out      # not the result on record
        assert e.ledger(did)[:2] == (used, 0)
        status, out = act(e, did, "T02", "review-again")
        assert status == 200, out
        snap = e.wait(did, ["done"])
        t02 = task(snap, "T02")
        assert (t02["verdict"], t02["attempt"]) == ("passed", 1)            # the same attempt, judged again
        assert len(started(e, "review", "T02")) == 2 and len(started(e, "execute", "T02")) == 1
        assert e.ledger(did)[:2] == (used + 1 + 2 + 1, 0)       # the re-review, T03 and its review, the report
    finally:
        e.close()


def test_v312_one_automatic_rework_then_the_refusal_stands():
    e = make({"reviews": {"T02": {"verdicts": ["redo", "reject"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"])
        t02 = task(snap, "T02")
        assert (t02["status"], t02["verdict"], t02["reason"], t02["attempt"]) == ("done", "unapproved", "review_rejected", 2)
        assert t02["redo_used"] and t02["review"]["decision"] == "reject"
        assert t02["allowed_actions"] == ["retry", "skip"]      # the same result is not offered for review again
        assert len(started(e, "execute", "T02")) == 2 and len(started(e, "review", "T02")) == 2
        assert task(snap, "T03")["blockers"] == [{"task": "T02", "cause": "unapproved"}]
        assert act(e, did, "T02", "review-again")[0] == 409
        # the rework was told what the reviewer said; the first attempt was not
        mine = envelopes(e, did, "execute", "T02")
        assert "rework" not in mine[0] and mine[1]["rework"]["feedback"].startswith("Review 1 of T02")
        assert mine[1]["rework"]["attempt"] == 1

        status, out = act(e, did, "T02", "retry")
        assert status == 200, out
        snap = e.wait(did, ["done"])
        t02 = task(snap, "T02")
        assert (t02["verdict"], t02["attempt"]) == ("passed", 3)
        assert ["rework" in c for c in envelopes(e, did, "execute", "T02")] == [False, True, False]
    finally:
        e.close()


def test_v312_a_second_redo_is_not_a_second_rework():
    e = make({"reviews": {"T01": {"verdicts": ["redo", "redo"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"])
        t01 = task(snap, "T01")
        assert (t01["verdict"], t01["reason"], t01["attempt"]) == ("unapproved", "redo_exhausted", 2)
        assert len(started(e, "execute", "T01")) == 2
    finally:
        e.close()


def test_v313_a_reply_that_is_no_verdict_releases_nothing():
    one = {"index": 0, "passed": True, "evidence": ["summary"], "reason": ""}
    replies = {
        "T01": "looks good to me",
        "T02": json.dumps({"decision": "pass", "criteria": [dict(one, passed=False)], "feedback": "", "escalate": None}),
    }
    for tid, raw in replies.items():
        e = make({"reviews": {tid: {"raw": raw}}}, review=True)
        try:
            did, snap = run(e, ["needs_attention"])
            t = task(snap, tid)
            assert (t["status"], t["verdict"], t["reason"]) == ("done", "unverified", "review_invalid"), raw
            assert t["review"]["state"] == "succeeded" and "decision" not in t["review"]
            assert not started(e, "execute", "T03")
        finally:
            e.close()


def test_v313_what_counts_as_a_pass():
    from delegate.delegate_policy import PolicyError
    from delegate.delegate_prompts import parse_review
    ok = {"index": 0, "passed": True, "evidence": ["§2"], "reason": ""}

    def reply(**changes):
        return json.dumps(dict({"decision": "pass", "criteria": [ok], "feedback": "", "escalate": None}, **changes))

    assert parse_review(reply(), 1)["decision"] == "pass"
    assert parse_review(reply(decision="redo", criteria=[], feedback="cite it"), 1)["feedback"] == "cite it"
    assert parse_review(reply(escalate={"reason": "T01 and T02 overlap", "affected_task_ids": ["T01"]}), 1)["escalate"] == {
        "reason": "T01 and T02 overlap", "affected_task_ids": ["T01"], "evidence_ids": []}
    bad = [reply(criteria=[]), reply(criteria=[dict(ok, evidence=[])]), reply(criteria=[ok, ok]),
           reply(criteria=[dict(ok, index=1)]), reply(criteria=[dict(ok, passed="yes")]),
           reply(decision="approve"), reply(decision="redo", criteria=[]), reply(decision="reject", feedback="  "),
           reply(escalate={"reason": "x", "run": "rm -rf"}), reply(escalate="see above"),
           reply(feedback="x" * 9000, decision="redo"), "[]", "pass"]
    for text in bad:
        try:
            parse_review(text, 1)
        except PolicyError as exc:
            assert exc.code == "REVIEW_INVALID"
        else:
            raise AssertionError("accepted: " + text[:80])
    assert parse_review(reply(criteria=[]), 0)["decision"] == "pass"        # a task with no criteria to meet


def test_v314_a_reviewed_execution_needs_room_for_both_calls():
    e = make({"reviews": {"T01": {"verdicts": ["redo"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=9)
        # plan 1, T01 twice with two reviews 4, T02 with its review 2: 7 used. T03 needs 2 and the report 1.
        assert snap["reason"] == "budget" and e.ledger(did)[:2] == (7, 0)
        t03 = task(snap, "T03")
        assert (t03["status"], t03["wait"]) == ("pending", "budget") and not started(e, "execute", "T03")
        status, out = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 10})
        assert status == 200, out
        snap = e.wait(did, ["done"])
        assert e.ledger(did)[:2] == (10, 0) and task(snap, "T03")["verdict"] == "passed"
    finally:
        e.close()


ASK = {"question": "Which release line?", "options": ["stable", "next"]}


def decide(e, did, tid, option=0):
    snap = e.get(url(did))[1]
    return e.post(url(did, "/task/%s/decide" % tid), {
        "expected_revision": snap["revision"], "attempt": task(snap, tid)["attempt"], "option": option})


def test_v315_a_question_is_not_a_result_to_review():
    e = make({"tasks": {"T02": {"ask": [ASK]}}, "reviews": {"T01": {"verdicts": ["redo"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=8)
        t02 = task(snap, "T02")
        assert (t02["status"], t02["reason"], t02["attempt"]) == ("failed", "needs_decision", 1)
        assert not started(e, "review", "T02")                  # nothing to judge
        assert e.ledger(did)[:2] == (6, 0)                      # and the review held for it was given back
        status, out = decide(e, did, "T02")                     # 6 used + 2 + the report does not fit in 8
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT", out
        assert "decision" in task(e.get(url(did))[1], "T02")    # still open: the answer was not recorded
        snap = e.get(url(did))[1]
        assert e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 12})[0] == 200
        status, out = decide(e, did, "T02", option=1)
        assert status == 200, out
        snap = e.wait(did, ["done"])
        t02 = task(snap, "T02")
        assert (t02["verdict"], t02["attempt"]) == ("passed", 2) and len(started(e, "review", "T02")) == 1
        assert envelopes(e, did, "execute", "T02")[1]["decisions"][0]["answer"] == "next"
    finally:
        e.close()


def test_v315_a_question_during_the_rework_ends_the_rework():
    e = make({"tasks": {"T02": {"ask_on_rework": ASK}}, "reviews": {"T02": {"verdicts": ["redo", "redo"]}}},
             review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14)
        t02 = task(snap, "T02")
        assert (t02["status"], t02["reason"], t02["attempt"], t02["redo_used"]) == ("failed", "needs_decision", 2, True)
        assert len(started(e, "review", "T02")) == 1 and e.ledger(did)[1] == 0
        assert decide(e, did, "T02")[0] == 200
        snap = e.wait(did, ["needs_attention"])
        t02 = task(snap, "T02")
        # the answered attempt is judged like any other, and its redo finds the rework already used
        assert (t02["verdict"], t02["reason"], t02["attempt"]) == ("unapproved", "redo_exhausted", 3)
        sent = envelopes(e, did, "execute", "T02")
        assert ["rework" in c for c in sent] == [False, True, True]      # the attempt that answers still knows what to fix
        assert len(started(e, "execute", "T02")) == 3 and not started(e, "execute", "T03")
    finally:
        e.close()


def reviewing(e, did, tid):
    """Wait until the review call of ``tid`` has really started, not merely been handed out."""
    wait_for(lambda: task(e.get(url(did))[1], tid)["status"] == "reviewing", 10)
    return wait_for(lambda: started(e, "review", tid), 10)


def test_v316_stopping_during_a_review_keeps_the_result_and_spends_nothing_more():
    e = make({"reviews": {"T01": {"sleep": 4}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=12)
        e.approve(e.wait(did, ["awaiting_approval"]))
        reviewing(e, did, "T01")
        wait_for(lambda: task(e.get(url(did))[1], "T02")["verdict"] == "passed", 10)
        assert e.post(url(did, "/interrupt"), {})[0] == 200
        snap = e.wait(did, ["interrupted"])
        t01 = task(snap, "T01")
        assert (t01["status"], t01["verdict"], t01["reason"], t01["attempt"]) == ("done", "unverified", "review_interrupted", 1)
        assert t01["allowed_actions"] == ["retry"]              # re-review comes back once the delegation runs again
        assert act(e, did, "T01", "review-again")[0] == 409
        used = e.ledger(did)[0]
        assert e.ledger(did)[1] == 0
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert snap["reason"] == "review" and e.ledger(did)[0] == used     # resuming did not review it again by itself
        assert task(snap, "T01")["allowed_actions"] == ["review_again", "retry", "skip"]
    finally:
        e.close()


def test_v316_an_early_report_leaves_out_what_was_not_reviewed():
    e = make({"reviews": {"T01": {"sleep": 4}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=12)
        e.approve(e.wait(did, ["awaiting_approval"]))
        reviewing(e, did, "T01")
        snap = wait_for(lambda: (lambda s: s if task(s, "T02")["verdict"] == "passed" else None)(e.get(url(did))[1]), 10)
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        snap = e.wait(did, ["done"])
        t01, t03 = task(snap, "T01"), task(snap, "T03")
        assert (t01["status"], t01["verdict"]) == ("done", "unverified") and t03["status"] == "skipped"
        frozen = json.loads(e.app.store.conn.execute(
            "SELECT frozen_inputs_json FROM delegations WHERE id=?", (did,)).fetchone()[0])
        assert [r["task_id"] for r in frozen["results"]] == ["T02"]
        assert e.ledger(did)[1] == 0
    finally:
        e.close()


def test_v316_cancel_and_restart_leave_no_review_reserved():
    e = make({"reviews": {"T01": {"sleep": 4}}, "tasks": {"T02": {"sleep": 4}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=12)
        e.approve(e.wait(did, ["awaiting_approval"]))
        reviewing(e, did, "T01")                                # T02 is still running and holds a review for later
        held = e.app.store.conn.execute(
            "SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND state='reserved'", (did,)).fetchone()[0]
        assert held == 1
        e.restart()
        snap = e.wait(did, ["interrupted"], seconds=30)
        t01, t02 = task(snap, "T01"), task(snap, "T02")
        assert (t01["status"], t01["verdict"], t01["reason"]) == ("done", "unverified", "review_interrupted")
        assert (t02["status"], t02["needs_confirmation"]) == ("pending", True)
        assert e.ledger(did)[1] == 0                            # T02 will be claimed afresh, both calls again
        assert e.post(url(did, "/cancel"), {"expected_revision": snap["revision"]})[0] in (200, 202)
        snap = e.wait(did, ["canceled"])
        assert e.ledger(did)[1] == 0
    finally:
        e.close()


def test_v316_a_review_that_never_started_costs_nothing_after_a_restart():
    e = make({"tasks": {"T02": {"sleep": 30}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=12)
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_for(lambda: task(e.get(url(did))[1], "T01")["verdict"] == "passed", 10)
        conn = e.app.store.conn
        # Put T01 back to the moment its review had been handed out and not yet let go: the call row
        # is ``starting`` and nothing was launched. A restart must give that call back and charge nothing.
        used = conn.execute("SELECT used FROM delegations WHERE id=?", (did,)).fetchone()[0]
        e.app.stop()
        import sqlite3
        raw = sqlite3.connect(str(e.tmp / "root" / "delegate.db"))
        raw.execute("PRAGMA foreign_keys=OFF")
        inv = raw.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? AND task_id='T01' "
                          "AND role='Coordinator'", (did,)).fetchone()[0]
        raw.execute("UPDATE delegate_invocations SET state='starting', launch_state='pending', started_at=NULL, "
                    "ended_at=NULL, exit_code=NULL, result_json=NULL, process_identity_json=NULL WHERE id=?", (inv,))
        raw.execute("UPDATE delegate_tasks SET status='reviewing', verdict=NULL, accepted_attempt=NULL "
                    "WHERE delegation_id=? AND id='T01'", (did,))
        raw.execute("UPDATE delegations SET used=used-1, reserved=reserved+1 WHERE id=?", (did,))
        raw.commit(); raw.close()
        from delegate.delegate_server import App
        from delegate.tests.helpers import login
        e.app = App(e.tmp / "root", port=0, adapters=e.adapters, call_timeout=e.timeout, review=True).start()
        e.token = login(e.app)[0]
        snap = e.wait(did, ["interrupted"], seconds=30)
        t01 = task(snap, "T01")
        assert (t01["status"], t01["verdict"]) == ("awaiting_review", None)
        row = e.app.store.conn.execute("SELECT used, reserved FROM delegations WHERE id=?", (did,)).fetchone()
        assert (row["used"], row["reserved"]) == (used - 1, 0)   # the review that never ran is not counted
        assert e.post(url(did, "/cancel"), {"expected_revision": snap["revision"]})[0] in (200, 202)
        e.wait(did, ["canceled"])
    finally:
        e.close()
