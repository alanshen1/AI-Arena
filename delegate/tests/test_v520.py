"""v5.20: P2 manual append and its dispatch hold (§9, §5.3, §5.4; V81, V106, V351-V353).
Coordination is switched on for each instance here; only the stand-in CLI runs.
"""
import json

from delegate.tests.helpers import make, set_rule, task, url, wait_for
from delegate.tests.test_v517 import act, started
from delegate.tests.test_v519 import append, batches, go, on, one, pending, plan_of, rounds, seen
from delegate.tests.test_v59 import alive, left_behind, put_down

OFF = {"enabled": False, "max_rounds": 0, "triggers": [], "checkpoint_task_ids": []}


def add(e, did, *tasks, **more):
    snap = e.get(url(did))[1]
    return e.post(url(did, "/plan/preview"), dict({"expected_revision": snap["revision"], "source": "manual",
                                                   "tasks": list(tasks)}, **more))


def hold_of(e, did):
    raw = e.app.store.conn.execute("SELECT dispatch_hold_json FROM delegations WHERE id=?", (did,)).fetchone()[0]
    return json.loads(raw) if raw else None


def held_plan():
    return plan_of(one("T01"), one("T02", slot="slot-2"), one("T04"))       # T04 waits for T01's slot


def test_v81_a_hold_outlives_a_restart_and_can_be_withdrawn():
    e = make({"tasks": {"T01": {"sleep": 30}}}, coordination=True)
    try:
        did = go(e, OFF, plan=held_plan())
        wait_for(lambda: started(e, "execute", "T01"), 10)
        seen(e, did, lambda s: task(s, "T02")["status"] == "done")
        status, snap = add(e, did, one("A01", slot="slot-2"))
        assert status == 202 and snap["status"] == "running" and snap["plan"]["state"] == "approved"
        assert snap["wait"]["kind"] == "proposal" and snap["dispatch_hold"]["plan_version"] == snap["plan_version"]
        assert {"plan_preview", "reject"} <= set(snap["allowed_actions"]) and len(snap["tasks"]) == 3
        assert all(t["allowed_actions"] == [] for t in snap["tasks"])
        e.restart()
        snap = e.wait(did, ["interrupted"])
        assert hold_of(e, did) and task(snap, "T01")["needs_confirmation"]
        status, out = act(e, did, "T01", "retry")
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED" and e.get(url(did))[1]["epoch"] == snap["epoch"]
        calls = len(e.starts())
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 200      # withdrawn
        snap = e.get(url(did))[1]
        assert snap["status"] == "interrupted" and hold_of(e, did) is None and len(e.starts()) == calls
        assert task(snap, "T01")["needs_confirmation"] and len(snap["tasks"]) == 3
        set_rule(e, "T01", {})
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


def test_v81_a_hold_stops_every_new_claim_until_the_preview_is_made():
    e = make({"tasks": {"T01": {"sleep": 1.2}}}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), plan=held_plan())
        wait_for(lambda: started(e, "execute", "T01"), 10)
        assert add(e, did, one("A01", slot="slot-2"))[0] == 202
        snap = seen(e, did, lambda s: s["wait"] and s["wait"].get("ready"))        # T01 is over; T04 could run
        assert snap["status"] == "running" and task(snap, "T04")["wait"] == "proposal"
        assert not started(e, "execute", "T04") and not started(e, "synthesize")
        events = [json.loads(r[0]) for r in e.app.store.conn.execute(
            "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='plan' ORDER BY seq", (did,))]
        assert [x["hold"] for x in events if "hold" in x] == ["set", "ready"]
        status, snap = add(e, did, one("A01", slot="slot-2"))                      # asked again: now it is the draft
        assert status == 200 and snap["status"] == "awaiting_approval" and snap["dispatch_hold"] is None
        assert snap["plan"]["state"] == "draft" and snap["plan"]["adjustment"]["source"] == "manual"
        assert snap["plan"]["adjustment"]["added"] == ["A01"] and snap["plan"]["adjustment"]["calls_needed"] == 1
        assert snap["allowed_actions"][:3] == ["plan_preview", "approve", "reject"]
        assert e.approve(snap)[0] == 200
        done = e.wait(did, ["done"])
        assert [t["id"] for t in done["tasks"]] == ["T01", "T02", "T04", "A01"] and done["outcome"] == "complete"
        assert rounds(e) == 0 and batches(e, did) == []                            # no model was asked, no round used
        assert e.ledger(did)[:2] == (6, 0)
    finally:
        e.close()


def test_v106_the_last_task_finishing_under_a_hold_does_not_start_the_report():
    e = make({"tasks": {"T02": {"sleep": 1.0}}}, coordination=True)
    try:
        did = go(e, OFF, plan=plan_of(one("T01"), one("T02", slot="slot-2")))
        wait_for(lambda: started(e, "execute", "T02"), 10)
        assert add(e, did, one("A01"))[0] == 202
        snap = seen(e, did, lambda s: s["wait"] and s["wait"].get("ready"))
        assert all(t["status"] == "done" for t in snap["tasks"]) and snap["status"] == "running"
        e.restart()
        snap = e.wait(did, ["interrupted"])
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        snap = e.get(url(did))[1]
        assert snap["status"] == "running" and hold_of(e, did) and not started(e, "synthesize")
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 200
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and len(started(e, "synthesize")) == 1 and len(done["tasks"]) == 2
    finally:
        e.close()


def test_v351_with_nothing_in_flight_the_draft_is_made_at_once_and_held_to_the_same_rules():
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        did = go(e, OFF, call_limit=6)
        snap = e.wait(did, ["needs_attention"])
        assert "plan_preview" in snap["allowed_actions"] and "reject" not in snap["allowed_actions"]
        for bad in ([], [one("T01")], [one("A01", deps=["T02"])], [one("A0%d" % i) for i in range(4)],
                    [dict(one("A01"), slot_id="slot-9")]):
            status, out = add(e, did, *bad)
            assert status == 422, (bad, out)
        assert hold_of(e, did) is None and e.get(url(did))[1]["status"] == "needs_attention"
        status, snap = add(e, did, one("A01", deps=["T01"]), one("A02", deps=["A01"]), one("A03"))
        assert status == 200 and snap["status"] == "awaiting_approval" and snap["plan"]["adjustment"]["shortfall"] == 1
        assert act(e, did, "T02", "retry")[0] == 409
        status, out = e.approve(snap)
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT" and out["error"]["details"]["shortfall"] == 1
        status, snap = add(e, did, one("A01", deps=["T01"]), one("A02", deps=["A01"]))          # a new selection
        assert status == 200 and snap["plan"]["adjustment"]["added"] == ["A01", "A02"]
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 409
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "A02")["status"], snap["budget"]["used"]) == ("done", 5) and len(snap["tasks"]) == 5
        status, out = add(e, did, one("A04"), one("A05"))                                       # two were added: one is left
        assert status == 422
        status, snap = add(e, did, one("A04"))
        assert status == 200 and e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert len(snap["tasks"]) == 5 and snap["manual_draft"] is None
        states = [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_plans WHERE delegation_id=? ORDER BY version", (did,))]
        assert states[-1] == "rejected" and states.count("approved") == 1
    finally:
        e.close()


def test_v352_a_manual_append_and_a_round_never_run_together():
    e = make({"tasks": {"T02": {"fail": True}, "T01": {"sleep": 1.0}}, "coordinate": [{"actions": [append("A01")]}]},
             coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        seen(e, did, lambda s: s["coordination"]["open"])                 # a round is queued while T01 runs
        status, out = add(e, did, one("B01"))
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        snap = pending(e, did)
        assert add(e, did, one("B01"))[0] == 409 and "reject" not in snap["allowed_actions"]
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 409
    finally:
        e.close()
    e = make({"tasks": {"T01": {"sleep": 1.0}, "T02": {"sleep": 0.4, "fail": True}}}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        wait_for(lambda: started(e, "execute", "T02"), 10)                # the other way round:
        assert add(e, did, one("B01"))[0] == 202                          # held before T02 fails, so no round opens
        snap = seen(e, did, lambda s: s["wait"] and s["wait"].get("ready"))
        assert task(snap, "T02")["status"] == "failed" and batches(e, did) == [] and rounds(e) == 0
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 200
        wait_for(lambda: rounds(e) == 1, 10)                              # withdrawn: the failure is asked about now
        e.wait(did, ["needs_attention"])
    finally:
        e.close()


def test_v353_cancel_early_synthesis_and_an_unconfirmed_exit_end_a_hold():
    e = make({"tasks": {"T01": {"sleep": 30}}}, coordination=True)
    try:
        did = go(e, OFF, plan=held_plan())
        wait_for(lambda: started(e, "execute", "T01"), 10)
        seen(e, did, lambda s: task(s, "T02")["status"] == "done")
        assert add(e, did, one("A01"))[0] == 202
        snap = e.get(url(did))[1]
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial" and hold_of(e, did) is None and done["dispatch_hold"] is None
        other = go(e, OFF, plan=held_plan())
        wait_for(lambda: len(started(e, "execute", "T01")) == 2, 10)
        assert add(e, other, one("A01"))[0] == 202
        assert e.post(url(other, "/cancel"), {})[0] == 200
        e.wait(other, ["canceled"])
        assert hold_of(e, other) is None
    finally:
        e.close()
    e = make({"tasks": {"T01": {"escape": 60}, "T02": {"sleep": 0.5}}}, coordination=True)
    try:
        did = go(e, OFF, plan=held_plan())
        wait_for(lambda: started(e, "execute", "T02"), 10)
        assert add(e, did, one("A01"))[0] == 202
        wait_for(lambda: e.app.store.conn.execute(
            "SELECT 1 FROM delegate_invocations WHERE delegation_id=? AND state='unknown'", (did,)).fetchone(), 10)
        seen(e, did, lambda s: s["dispatch_hold"] is None)                # lifted by itself, with the reason on record
        events = [json.loads(r[0]) for r in e.app.store.conn.execute(
            "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='plan' ORDER BY seq", (did,))]
        assert [x.get("reason") for x in events if x.get("hold") == "released"] == ["exit_unconfirmed"]
    finally:
        put_down(left_behind(e, "escaped"))
        e.close()


def test_v351_a_service_without_the_switch_takes_no_manual_append():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        snap = e.wait(did, ["needs_attention"])
        status, out = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "source": "manual",
                                                         "tasks": [one("A01")]})
        assert status == 409 and "plan_preview" not in snap["allowed_actions"] and "dispatch_hold" not in snap
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 409
    finally:
        e.close()
