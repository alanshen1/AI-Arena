"""v5.19: P2 dynamic coordination (§3.5, §3.5.1). Coordination is on for each instance here,
reviews only where a test says so; only the stand-in CLI runs.

The stand-in answers a round with ``continue`` unless the scenario says otherwise:
    {"coordinate": [{"actions": [...], "reason": "...", "sleep": 1, "fail": true, "raw": "...", "set": {...}}]}
"""
import json
import time

from delegate import delegate_policy as policy
from delegate import delegate_prompts as prompts
from delegate.tests.helpers import make, prompt_of, report, set_rule, task, url, wait_for
from delegate.tests.test_v517 import act, started, verify_plan
from delegate.tests.test_v5162 import alter_view
from delegate.tests.test_v59 import alive, left_behind, put_down

ALL = ["checkpoint", "failure", "escalation", "convergence"]


def on(rounds=4, triggers=("failure",), checkpoints=()):
    return {"enabled": True, "max_rounds": rounds, "triggers": list(triggers), "checkpoint_task_ids": list(checkpoints)}


def one(tid, deps=(), slot="slot-1", verify=False):
    return {"id": tid, "title": tid, "brief": "Work", "depends_on": list(deps), "slot_id": slot,
            "requested_access": ["read_files"], "verify": verify,
            "acceptance_criteria": ["Every claim cites a source location"], "deliverable": tid}


def plan_of(*tasks):
    return {"schema_version": 3, "tasks": list(tasks)}


def go(e, coordination, plan=None, **create):
    """Create, switch coordination on in the plan at approval, approve."""
    create.setdefault("call_limit", 14)
    did = e.create(**create)
    snap = e.wait(did, ["awaiting_approval"])
    body = dict(plan or {"schema_version": 3, "tasks": snap["plan"]["body"]["tasks"]}, coordination=coordination)
    status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": body})
    assert status == 200, snap
    status, out = e.approve(snap)
    assert status == 200, out
    return did


def batches(e, did):
    return [dict(r) for r in e.app.store.conn.execute(
        "SELECT * FROM delegate_coordination WHERE delegation_id=? ORDER BY event_seq", (did,)).fetchall()]


def proposals(e, did):
    return [dict(r) for r in e.app.store.conn.execute(
        "SELECT * FROM delegate_proposals WHERE delegation_id=? ORDER BY created_at, rowid", (did,)).fetchall()]


def rounds(e):
    return len(started(e, "coordinate"))


def envelope(e, did, nth=0):
    rows = e.app.store.conn.execute(
        "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='coordinate' ORDER BY rowid",
        (did,)).fetchall()
    return json.loads((e.tmp / "root" / "runs" / did / "calls" / rows[nth]["id"] / "prompt.txt").read_text())


def pending(e, did):
    """The snapshot once a suggestion waits for the user."""
    snap = e.wait(did, ["awaiting_approval"])
    assert snap["coordination"]["open"]["state"] == "awaiting_approval", snap["coordination"]
    return snap


def named(snap, **more):
    box = snap["coordination"]["open"]
    return dict({"expected_revision": snap["revision"], "trigger_id": box["trigger_id"],
                 "snapshot_digest": box["snapshot_digest"]}, **more)


QUESTION = {"question": "Which billing period applies here?", "options": ["Monthly cycle", "Yearly cycle"]}
FINALIZE = [{"kind": "finalize", "gaps": [{"task_id": "T02", "impact": "no data check"}]}]


def append(tid, **more):
    return {"kind": "append", "task": one(tid, **more)}


def seen(e, did, check, seconds=10):
    return wait_for(lambda: (lambda s: s if check(s) else None)(e.get(url(did))[1]), seconds)


def delete_all(e, did):
    pre = e.get(url(did, "/delete-preview?mode=delete_all"))[1]
    return e.post(url(did, "/delete"), {"mode": "delete_all", "delete_digest": pre["delete_digest"]})


# ---------------------------------------------------------------- settings and the switch (V339)
def test_v339_coordination_is_switched_on_at_approval_and_checked_there():
    e = make(coordination=True)
    try:
        assert e.get("/api/delegate/capabilities")[1]["coordination"] is True
        did = e.create(call_limit=14)
        snap = e.wait(did, ["awaiting_approval"])
        assert snap["coordination"]["settings"] == policy.coordination_off()      # off until the user says otherwise
        assert snap["plan"]["estimate"] == {"base": 5, "upper": 5, "append": 0} and snap["plan"]["coordination_flow"] is None
        tasks = snap["plan"]["body"]["tasks"]

        def preview(coordination):
            now = e.get(url(did))[1]
            return e.post(url(did, "/plan/preview"), {"expected_revision": now["revision"], "plan": {
                "schema_version": 3, "tasks": tasks, "coordination": coordination}})
        for bad in ({"enabled": True, "max_rounds": 5, "triggers": ["failure"]},
                    {"enabled": True, "max_rounds": 0, "triggers": ["failure"]},
                    {"enabled": True, "max_rounds": True, "triggers": ["failure"]},
                    {"enabled": True, "max_rounds": 2, "triggers": []},
                    {"enabled": True, "max_rounds": 2, "triggers": ["sometimes"]},
                    {"enabled": True, "max_rounds": 2, "triggers": ["checkpoint"], "checkpoint_task_ids": ["T09"]},
                    {"enabled": True, "max_rounds": 2, "triggers": ["failure"], "checkpoint_task_ids": ["T01"]},
                    {"enabled": False, "max_rounds": 2},
                    {"enabled": True, "max_rounds": 2, "triggers": ["failure"], "auto_approve": True},
                    "on"):
            status, out = preview(bad)
            assert status == 422 and out["error"]["code"] == "PLAN_INVALID", (bad, out)
        status, snap = preview({"enabled": True, "max_rounds": 3, "triggers": ["failure", "checkpoint", "failure"],
                                "checkpoint_task_ids": ["T02", "T01"]})
        assert status == 200, snap
        kept = {"enabled": True, "max_rounds": 3, "triggers": ["checkpoint", "failure"],
                "checkpoint_task_ids": ["T01", "T02"], "allow_append": True, "append_limit": 3}     # v6.3 writes the append keys out
        assert snap["plan"]["body"]["coordination"] == kept
        assert snap["plan"]["estimate"] == {"base": 5, "upper": 5 + 4 * 3 + 3, "append": 3}       # §7: 4A and C
        assert snap["plan"]["coordination_flow"]["recipient"] == "Orchestrator"
        assert snap["plan"]["coordination_flow"]["forms"] == ["task_states", "released_summaries", "review_escalations"]
        # a preview that leaves the settings out keeps them; one that removes a checkpoint task is refused
        status, again = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": {
            "schema_version": 3, "tasks": tasks}})
        assert status == 200 and again["plan"]["body"]["coordination"] == kept and again["plan"]["digest"] == snap["plan"]["digest"]
        status, out = e.post(url(did, "/plan/preview"), {"expected_revision": again["revision"], "plan": {
            "schema_version": 3, "tasks": [dict(tasks[1]), dict(tasks[2], depends_on=["T02"])]}})
        assert status == 422, out
        status, out = e.approve(again)
        assert status == 200 and out["coordination"]["settings"] == kept and out["coordination"]["rounds"] == {"used": 0, "max": 3}
        done = e.wait(did, ["done"])
        assert rounds(e) == 1 and done["outcome"] == "complete"       # two milestones met together: one round
        assert json.loads(batches(e, did)[0]["cause_entries_json"]) == ["T01:3:1:0", "T02:3:1:0"]
        assert e.app.store.versions() == [(1, "readonly"), (2, "collaboration")]
    finally:
        e.close()


def test_v339_a_service_without_the_switch_has_no_coordination():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        assert e.get("/api/delegate/capabilities")[1]["coordination"] is False
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        assert "coordination" not in snap and "adjustment" not in snap["plan"]
        tasks = snap["plan"]["body"]["tasks"]
        status, out = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": {
            "schema_version": 3, "tasks": tasks, "coordination": on()}})
        assert status == 422 and out["error"]["details"]["field"] == "coordination"
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": {
            "schema_version": 3, "tasks": tasks, "coordination": policy.coordination_off()}})
        assert status == 200 and e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert e.get(url(did, "/coordination"))[0] == 404
        assert e.post(url(did, "/coordination/discard"), {"expected_revision": snap["revision"]})[0] == 404
        assert rounds(e) == 0 and e.app.store.versions() == [(1, "readonly")]
    finally:
        e.close()


# ---------------------------------------------------------------- triggers and their identity
def test_v79_a_failure_is_asked_about_once():
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        did = go(e, on(triggers=("failure", "convergence")))
        snap = e.wait(did, ["needs_attention"])
        assert rounds(e) == 1
        rows = batches(e, did)
        assert [(b["trigger_kind"], b["state"], b["reason"], b["charged"]) for b in rows] == [
            ("failure", "resolved", "continue", 1)]
        assert json.loads(rows[0]["cause_entries_json"]) == ["T02:2:1:0"]       # task : plan version : attempt : reviews
        assert snap["coordination"]["rounds"] == {"used": 1, "max": 4} and snap["coordination"]["open"] is None
        assert snap["coordination"]["last"]["reason"] == "continue" and "wait" in snap and snap["wait"] is None
        assert [p["kind"] + "/" + p["state"] for p in proposals(e, did)] == ["continue/approved"]
        sent = envelope(e, did)
        assert sent["purpose"] == "coordinate" and sent["trigger"]["id"] == rows[0]["trigger_id"]
        assert sent["snapshot_digest"] == rows[0]["snapshot_digest"] and sent["plan_version"] == 2
        assert sent["trigger"]["kinds"] == ["failure"] and sent["trigger"]["facts"] == [
            {"task_id": "T02", "attempt": 1, "kinds": ["failure"], "reason": "tool_error"}]
        assert sent["rounds"] == {"used": 0, "max": 4} and sent["limits"] == {"tasks_max": 8, "tasks_now": 3, "append_left": 3}
        assert [t["id"] for t in sent["tasks"] if "summary" in t] == ["T01"]      # only what was released
        assert task(snap, "T03")["status"] == "blocked" and task(snap, "T02")["allowed_actions"] == ["retry"]
        # a new task fact may be asked about once more; the old one never again
        set_rule(e, "T02", {"fail": True})
        assert act(e, did, "T02", "retry")[0] == 200
        wait_for(lambda: rounds(e) == 2, 10)
        e.wait(did, ["needs_attention"])
        assert [json.loads(b["cause_entries_json"]) for b in batches(e, did)] == [["T02:2:1:0"], ["T02:2:2:0"]]
        assert e.ledger(did)[:2] == (1 + 3 + 2, 0)          # plan, three executions, two rounds
    finally:
        e.close()


def test_v32_a_milestone_is_asked_about_once_and_normal_progress_never():
    e = make({"tasks": {"T01": {"sleep": 0.4}, "T02": {"sleep": 1.4}}, "coordinate": [{"sleep": 0.4}]},
             coordination=True)
    try:
        plan = plan_of(one("T01"), one("T02", slot="slot-2"), one("T03"))
        did = go(e, on(triggers=("checkpoint",), checkpoints=("T01",)), plan=plan)
        held = seen(e, did, lambda s: s["coordination"]["open"])
        assert held["status"] == "running" and held["wait"]["kind"] == "coordination"
        assert held["coordination"]["open"]["state"] == "queued" and held["coordination"]["open"]["kind"] == "checkpoint"
        assert task(held, "T03")["wait"] == "coordination" and task(held, "T03")["status"] == "pending"
        assert not started(e, "coordinate") and not started(e, "execute", "T03")     # T02 is still in flight
        done = e.wait(did, ["done"])
        assert rounds(e) == 1 and done["outcome"] == "complete"
        end = [s["t"] for s in e.starts() if s["purpose"] == "coordinate" and s["event"] == "end"][0]
        assert started(e, "execute", "T03")[0]["t"] >= end                  # held back until the round was over
        assert started(e, "coordinate")[0]["t"] >= [s["t"] for s in e.starts() if s["task"] == "T02"
                                                   and s["event"] == "end"][0]
        # trigger, charge, advice and decision hang on one id
        status, log = e.get(url(did, "/coordination"))
        assert status == 200 and log["next"] is None and len(log["batches"]) == 1
        b = log["batches"][0]
        assert (b["kind"], b["state"], b["charged"], b["entries"]) == ("checkpoint", "resolved", True, ["T01:2:1:0"])
        assert b["advice"] == "Carry on with the plan." and [p["kind"] for p in b["proposals"]] == ["continue"]
        inv = e.app.store.conn.execute("SELECT purpose, role, launch_state FROM delegate_invocations WHERE id=?",
                                       (b["invocation_id"],)).fetchone()
        assert tuple(inv) == ("coordinate", "Orchestrator", "started")
        events = [json.loads(r[0]) for r in e.app.store.conn.execute(
            "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='coordination' ORDER BY seq", (did,))]
        assert [x["state"] for x in events] == ["queued", "consulting", "resolved"]
        assert {x["trigger_id"] for x in events} == {b["trigger_id"]}
        e.restart()                                                         # a replay asks nobody again
        assert e.get(url(did))[1]["status"] == "done" and rounds(e) == 1 and len(batches(e, did)) == 1
    finally:
        e.close()


def test_v34_rounds_are_capped_and_an_early_report_needs_the_user():
    assert policy.estimate(3, 1, append=True, repairs=1, c=4) == {"base": 6, "upper": 25, "append": 3}
    e = make({"tasks": {"T02": {"fail": True}},
              "coordinate": [{"actions": FINALIZE, "reason": "T02 cannot be recovered."}]}, coordination=True)
    try:
        off = e.create(call_limit=14)                       # C = 0: the same failure asks nobody
        e.approve(e.wait(off, ["awaiting_approval"]))
        e.wait(off, ["needs_attention"])
        assert batches(e, off) == [] and rounds(e) == 0
        did = go(e, on(rounds=1, triggers=("failure",)))
        snap = pending(e, did)
        assert snap["allowed_actions"] == ["synthesize", "coordination_discard", "cancel", "budget", "rename", "clone"]
        assert snap["coordination"]["open"]["advice"] == "T02 cannot be recovered." and not started(e, "synthesize")
        status, out = e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT"       # the request has to name it
        assert e.post(url(did, "/approve"), named(snap))[0] == 409                   # approve never reports early
        assert e.post(url(did, "/synthesize"), named(snap))[0] == 200
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial" and len(started(e, "synthesize")) == 1
        b = batches(e, did)[0]
        assert (b["state"], b["reason"]) == ("resolved", "finalize_adopted")
        assert [(p["kind"], p["state"], p["applied_version"]) for p in proposals(e, did)] == [("finalize", "approved", None)]
        # one round allowed, and it is used: the next fact is recorded and asks nobody
        capped = go(e, on(rounds=1, triggers=("failure",)))
        e.wait(capped, ["needs_attention"])
        assert rounds(e) == 2
        set_rule(e, "T02", {"fail": True})
        assert act(e, capped, "T02", "retry")[0] == 200
        seen(e, capped, lambda s: s["status"] == "needs_attention" and task(s, "T02")["attempt"] == 2)
        rows = batches(e, capped)
        assert [(b["state"], b["reason"], b["charged"]) for b in rows] == [
            ("resolved", "continue", 1), ("discarded", "rounds_exhausted", 0)]
        assert rounds(e) == 2 and rows[1]["invocation_id"] is None and rows[1]["gate_digest"]
    finally:
        e.close()


def test_v80_a_round_never_takes_what_the_base_path_needs():
    e = make({"tasks": {"T01": {"fail": True}, "T02": {"sleep": 0.8}}}, coordination=True)
    try:
        plan = plan_of(one("T01"), one("T02", slot="slot-2"), one("T04", slot="slot-2"))
        did = go(e, on(triggers=("failure",)), plan=plan, call_limit=5)      # exactly the base path
        snap = e.wait(did, ["needs_attention"])
        assert rounds(e) == 0 and task(snap, "T04")["status"] == "done"     # dispatch was never stopped
        rows = batches(e, did)
        assert [(b["state"], b["reason"], b["charged"], b["invocation_id"]) for b in rows] == [
            ("discarded", "budget", 0, None)]                               # and the record did not grow with each pass
        assert rows[0]["gate_digest"] and snap["budget"]["used"] == 4
        status, out = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 6})
        assert status == 200, out
        wait_for(lambda: rounds(e) == 1, 10)
        e.wait(did, ["needs_attention"])
        assert [(b["state"], b["reason"]) for b in batches(e, did)] == [("discarded", "budget"), ("resolved", "continue")]
        assert e.ledger(did)[:2] == (5, 0)                                  # the report still fits: 5 + 1 = 6
    finally:
        e.close()


def test_v80_an_unconfirmed_exit_ends_the_round_and_frees_the_other_branches():
    e = make({"tasks": {"T01": {"fail": True}, "T02": {"escape": 60}}}, coordination=True)
    try:
        plan = plan_of(one("T01"), one("T02", slot="slot-2"), one("T04"))
        did = go(e, on(triggers=("failure",)), plan=plan)
        conn = e.app.store.conn
        seen(e, did, lambda s: s["coordination"]["open"] and task(s, "T04")["wait"] == "coordination")
        snap = seen(e, did, lambda s: task(s, "T04")["status"] == "done")
        rows = batches(e, did)
        assert [(b["state"], b["reason"], b["charged"]) for b in rows] == [("discarded", "exit_unconfirmed", 0)]
        assert rows[0]["gate_digest"] and rounds(e) == 0 and snap["status"] == "running"
        pids = left_behind(e, "escaped")
        put_down(pids)
        wait_for(lambda: not alive(pids[0]), 3)
        inv = conn.execute("SELECT id, epoch FROM delegate_invocations WHERE delegation_id=? AND state='unknown'",
                           (did,)).fetchone()
        status, out = e.post(url(did, "/recheck"), {"invocation_id": inv["id"], "epoch": inv["epoch"]})
        assert status == 200 and out["cleared"] is True
        wait_for(lambda: rounds(e) == 1, 10)                                # the condition changed: asked, once
        e.wait(did, ["needs_attention"])
        last = batches(e, did)[-1]
        assert last["state"] == "resolved" and json.loads(last["cause_entries_json"]) == ["T01:2:1:0", "T02:2:1:0"]
    finally:
        put_down(left_behind(e, "escaped"))
        e.close()


def test_v70_a_result_that_can_be_reviewed_again_is_no_cause():
    e = make({"reviews": {"T02": {"fail": [0]}}}, review=True, coordination=True)
    try:
        did = go(e, on(triggers=ALL), review_mode="strict", call_limit=20)
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T02")["verdict"], task(snap, "T02")["reason"]) == ("unverified", "review_failed")
        assert "review_again" in task(snap, "T02")["allowed_actions"]
        assert batches(e, did) == [] and rounds(e) == 0
    finally:
        e.close()


def test_v70_a_round_that_was_only_queued_can_be_opened_again_after_a_restart():
    e = make({"tasks": {"T01": {"fail": True}, "T02": {"sleep": 30}}}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        first = wait_for(lambda: batches(e, did), 10)[0]
        assert first["state"] == "queued" and first["snapshot_digest"] is None
        e.restart()
        snap = e.wait(did, ["interrupted"])
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["gate_digest"], b["charged"]) == ("discarded", "restart", None, 0)
        set_rule(e, "T02", {})
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        wait_for(lambda: rounds(e) == 1, 10)
        e.wait(did, ["needs_attention"])
        rows = batches(e, did)
        assert len(rows) == 2 and rows[1]["trigger_id"] != rows[0]["trigger_id"]
        assert rows[1]["cause_key"] == rows[0]["cause_key"] and rows[1]["state"] == "resolved"
    finally:
        e.close()


def test_v105_a_round_that_never_started_is_not_tried_again_until_something_changes(monkeypatch):
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        real, tried = prompts.coordinate_prompt, []

        def broken(scope, body):
            tried.append(1)
            raise OSError("no space left on device")
        monkeypatch.setattr(prompts, "coordinate_prompt", broken)
        did = go(e, on(triggers=("failure", "convergence")))
        snap = e.wait(did, ["needs_attention"])
        rows = batches(e, did)
        assert [(b["state"], b["reason"], b["charged"]) for b in rows] == [("discarded", "prepare_failed", 0)]
        assert rows[0]["gate_digest"] and rows[0]["invocation_id"]          # the id it was given stays on record
        assert len(tried) == 1 and rounds(e) == 0 and e.ledger(did)[:2] == (3, 0)       # nothing was spent on it
        monkeypatch.setattr(prompts, "coordinate_prompt", real)
        # the same conditions do not spin; a changed one (a raised limit) lets the round open
        status, out = e.post(url(did, "/title"), {"title": "same conditions"})
        assert status == 200 and len(batches(e, did)) == 1
        status, out = e.post(url(did, "/budget"), {"expected_revision": e.get(url(did))[1]["revision"], "call_limit": 15})
        assert status == 200, out
        wait_for(lambda: rounds(e) == 1, 10)
        e.wait(did, ["needs_attention"])
        assert [(b["state"], b["charged"]) for b in batches(e, did)] == [("discarded", 0), ("resolved", 1)]
    finally:
        e.close()


def test_v340_a_scarce_orchestrator_needs_scarce_room_for_a_round():
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        roles = e.roles()
        roles["Orchestrator"].update(tool="antigravity", model="gemini-pro", cost_class="scarce")   # nobody else uses it
        did = go(e, on(triggers=("failure",)), roles=roles, scarce_limit=1)
        snap = e.wait(did, ["needs_attention"])
        assert [(b["state"], b["reason"]) for b in batches(e, did)] == [("discarded", "scarce_budget")] and rounds(e) == 0
        status, out = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "scarce_limit": 2})
        assert status == 200, out
        wait_for(lambda: rounds(e) == 1, 10)
        snap = e.wait(did, ["needs_attention"])
        assert snap["budget"]["scarce_used"] == 2 and batches(e, did)[-1]["state"] == "resolved"
    finally:
        e.close()


# ---------------------------------------------------------------- what a reply may do
def test_v33_a_suggestion_changes_nothing_until_it_is_approved():
    move = {"kind": "reassign", "task_id": "T03", "expected_attempt": 0, "from_slot_id": "slot-3", "to_slot_id": "slot-1"}
    e = make({"tasks": {"T01": {"fail": True}, "T02": {"sleep": 0.6, "fail": True}},
              "coordinate": [{"actions": [append("A01"), move], "reason": "Replace the failed work."}]},
             coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        snap = pending(e, did)
        box = snap["coordination"]["open"]
        assert box["entries"] == ["T01:2:1:0", "T02:2:1:0"] and rounds(e) == 1      # two failures, one call
        assert [p["kind"] for p in box["proposals"]] == ["append", "reassign"] and box["refused"] == []
        assert box["advice"] == "Replace the failed work."
        assert snap["allowed_actions"][:2] == ["plan_preview", "coordination_discard"] and snap["wait"] is None
        assert all(t["allowed_actions"] == [] for t in snap["tasks"]) and act(e, did, "T01", "retry")[0] == 409
        assert len(snap["tasks"]) == 3 and task(snap, "T03")["slot_id"] == "slot-3" and snap["plan"]["state"] == "approved"
        used = e.ledger(did)[:2]
        wrong = named(snap, snapshot_digest="sha256:" + "0" * 64)
        assert e.post(url(did, "/coordination/discard"), wrong)[0] == 409
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 409    # reject is for the first plan
        status, out = e.post(url(did, "/coordination/discard"), named(snap, reason="not now"))
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        assert len(snap["tasks"]) == 3 and task(snap, "T03")["slot_id"] == "slot-3"
        assert e.ledger(did)[:2] == used and rounds(e) == 1
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["charged"]) == ("discarded", "user_discard", 1)
        assert {p["state"] for p in proposals(e, did)} == {"discarded"}
        # the facts that were paid for are not asked about again, whatever is rescheduled
        status, out = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 20})
        assert status == 200 and out["status"] == "needs_attention" and rounds(e) == 1 and len(batches(e, did)) == 1
    finally:
        e.close()


def test_v33_a_suggestion_whose_basis_changed_can_only_be_given_up():
    e = make({"tasks": {"T02": {"fail": True}}, "coordinate": [{"actions": [append("A01")]}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        snap = pending(e, did)
        ids = [p["id"] for p in snap["coordination"]["open"]["proposals"]]
        # Nothing the service offers changes the basis while a suggestion waits, so it is changed
        # underneath: another model on a slot is another authorization than the one it was fixed on.
        conn = e.app.store.conn
        roles = json.loads(conn.execute("SELECT roles_json FROM delegations WHERE id=?", (did,)).fetchone()[0])
        roles["Subagents"][2]["model"] = "sonnet"
        with e.app.engine.lock:
            conn.execute("UPDATE delegations SET roles_json=? WHERE id=?", (json.dumps(roles), did))
            conn.commit()
        status, out = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids))
        assert status == 409 and out["error"]["code"] == "PROPOSAL_EXPIRED"
        assert e.post(url(did, "/coordination/discard"), named(snap))[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert len(snap["tasks"]) == 3 and batches(e, did)[0]["reason"] == "user_discard"
    finally:
        e.close()


def test_v33_a_reply_to_facts_that_changed_is_not_a_suggestion():
    e = make({"tasks": {"T02": {"fail": True}},
              "coordinate": [{"sleep": 1.5, "actions": [append("A01")]},
                             {"actions": [append("A02")], "set": {"snapshot_digest": "sha256:" + "0" * 64}},
                             {"raw": "Sure, carry on."}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), call_limit=20)
        wait_for(lambda: started(e, "coordinate"), 10)
        snap = e.get(url(did))[1]
        # the round is out; a slot is moved to another tool: what the round was fixed on no longer holds
        status, out = e.post(url(did, "/rebind"), {"expected_revision": snap["revision"], "role": "Subagents",
                                                   "slot_id": "slot-3", "binding": {"tool": "codex", "model": "gpt-x"}})
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["charged"]) == ("failed", "snapshot_expired", 1)
        assert proposals(e, did) == [] and len(snap["tasks"]) == 3 and snap["plan_version"] == 2
        for reason in ("identity_mismatch", "response_invalid"):
            set_rule(e, "T02", {"fail": True})
            assert act(e, did, "T02", "retry")[0] == 200
            seen(e, did, lambda s: s["status"] == "needs_attention" and batches(e, did)[-1]["reason"] == reason)
        assert [b["state"] for b in batches(e, did)] == ["failed"] * 3 and rounds(e) == 3 and proposals(e, did) == []
    finally:
        e.close()


def test_v17_only_what_the_rules_allow_becomes_a_new_plan_version():
    started_move = {"kind": "reassign", "task_id": "T01", "expected_attempt": 0, "from_slot_id": "slot-1",
                    "to_slot_id": "slot-3"}
    other_tool = {"kind": "reassign", "task_id": "T03", "expected_attempt": 0, "from_slot_id": "slot-3",
                  "to_slot_id": "slot-2"}
    cyclic = {"kind": "append", "task": one("A05", deps=["T02"])}          # leans on a result that was not released
    e = make({"tasks": {"T02": {"fail": True}},
              "coordinate": [{"actions": [append("A0%d" % i) for i in range(1, 5)] + [started_move, other_tool, cyclic]},
                             {"actions": [append("A09")]}]}, coordination=True)
    try:
        roles = e.roles()
        roles["Subagents"][1].update(tool="codex", model="gpt-x")           # slot-2 is another provider
        did = go(e, on(triggers=("failure",)), roles=roles, call_limit=24)
        snap = pending(e, did)
        box = snap["coordination"]["open"]
        ids = [p["id"] for p in box["proposals"]]
        assert [p["body"]["task"]["id"] for p in box["proposals"]] == ["A01", "A02", "A03", "A04"]
        assert [(r["index"], r["reason"], r["task_id"]) for r in box["refused"]] == [
            (4, "task_started", "T01"), (5, "recipient_changes", "T03"), (6, "invalid", "A05")]
        first_attempt = dict(e.app.store.conn.execute(
            "SELECT * FROM delegate_attempts WHERE delegation_id=? AND task_id='T01'", (did,)).fetchone())
        status, out = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids))
        assert status == 422 and out["error"]["code"] == "PLAN_INVALID"        # four is one too many
        status, out = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=["S000000000000"]))
        assert status == 422
        status, first = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids[:1]))
        assert status == 200 and first["plan"]["state"] == "draft" and first["plan"]["adjustment"]["added"] == ["A01"]
        assert first["allowed_actions"][:3] == ["plan_preview", "approve", "coordination_discard"]
        status, three = e.post(url(did, "/plan/preview"), named(first, proposal_ids=ids[:3]))
        assert status == 200 and three["plan"]["version"] == first["plan"]["version"] + 1
        assert three["plan"]["adjustment"] == {
            "trigger_id": box["trigger_id"], "base_version": 2, "proposal_ids": ids[:3], "added": ["A01", "A02", "A03"],
            "reassigned": [], "calls_needed": 3, "shortfall": 0, "scarce_shortfall": 0}
        assert len(three["plan"]["body"]["tasks"]) == 6 and len(three["tasks"]) == 3       # nothing exists yet
        status, out = e.approve(first, **named(three, proposal_ids=ids[:1]))                # the earlier preview is void
        assert status == 409 and out["error"]["code"] == "PLAN_DIGEST_STALE"
        status, out = e.approve(three, **named(three, proposal_ids=ids[:2]))                # not the previewed selection
        assert status == 409 and out["error"]["code"] == "PLAN_DIGEST_STALE"
        status, out = e.approve(three, **named(three, proposal_ids=ids[:3]))
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        version = three["plan"]["version"]
        assert snap["plan_version"] == version and snap["plan"]["state"] == "approved" and len(snap["tasks"]) == 6
        assert [(t["id"], t["status"], t["attempt"]) for t in snap["tasks"][3:]] == [
            ("A01", "done", 1), ("A02", "done", 1), ("A03", "done", 1)]
        states = [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_plans WHERE delegation_id=? ORDER BY version", (did,))]
        assert states == ["superseded", "superseded", "superseded", "approved"]
        assert [(p["state"], p["applied_version"]) for p in proposals(e, did)] == [
            ("approved", version)] * 3 + [("rejected", None)]
        assert [tuple(r) for r in e.app.store.conn.execute(
            "SELECT id, introduced_version, spec_version FROM delegate_tasks WHERE delegation_id=? ORDER BY idx",
            (did,))][2:] == [("T03", 2, 2), ("A01", version, version), ("A02", version, version), ("A03", version, version)]
        assert dict(e.app.store.conn.execute(
            "SELECT * FROM delegate_attempts WHERE delegation_id=? AND task_id='T01'", (did,)).fetchone()) == first_attempt
        b = batches(e, did)[0]
        assert (b["state"], b["reason"]) == ("resolved", "approved")
        # three were added: a fourth is no longer a suggestion at all
        set_rule(e, "T02", {"fail": True})
        assert act(e, did, "T02", "retry")[0] == 200
        seen(e, did, lambda s: s["status"] == "needs_attention" and len(batches(e, did)) == 2)
        last = batches(e, did)[-1]
        assert (last["state"], last["reason"]) == ("failed", "nothing_applicable") and len(proposals(e, did)) == 4
        log = e.get(url(did, "/coordination"))[1]["batches"][-1]
        assert [(r["reason"], r["task_id"]) for r in log["refused"]] == [("append_limit", "A09")]
    finally:
        e.close()


def test_v17_a_plan_never_grows_past_eight_tasks():
    tasks = [one("T0%d" % i, slot="slot-%d" % ((i - 1) % 3 + 1)) for i in range(1, 7)]
    e = make({"tasks": {"T06": {"fail": True}},
              "coordinate": [{"actions": [append("A01"), append("A02", deps=["A01"]), append("A03")]}]},
             coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), plan=plan_of(*tasks), call_limit=24)
        snap = pending(e, did)
        ids = [p["id"] for p in snap["coordination"]["open"]["proposals"]]
        assert len(ids) == 3                                              # each fits; all three would make nine
        status, out = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids))
        assert status == 422 and out["error"]["details"]["field"] == "tasks"
        status, out = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids[1:2]))
        assert status == 422                                              # A02 without the task it depends on
        status, draft = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids[:2]))
        assert status == 200 and e.approve(draft, **named(draft, proposal_ids=ids[:2]))[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert len(snap["tasks"]) == 8 and task(snap, "A02")["status"] == "done"
        assert started(e, "execute", "A02")[0]["t"] >= [s["t"] for s in e.starts() if s["task"] == "A01"
                                                        and s["event"] == "end"][0]
    finally:
        e.close()


def test_v68_a_raised_limit_keeps_the_suggestion_and_is_approved_with_the_plan():
    tasks = [one("T0%d" % i, slot="slot-%d" % ((i - 1) % 3 + 1), verify=True) for i in range(1, 6)]
    e = make({"reviews": {"T05": {"verdicts": ["reject"]}},
              "coordinate": [{"actions": [append("A01", verify=True), append("A02", slot="slot-2")]}]},
             review=True, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), plan=plan_of(*tasks), review_mode="writes_only", call_limit=14)
        snap = pending(e, did)
        assert e.ledger(did)[:2] == (12, 0)                 # plan, five executions, five reviews, one round
        box = snap["coordination"]["open"]
        ids, digest = [p["id"] for p in box["proposals"]], box["snapshot_digest"]
        assert box["entries"] == ["T05:2:1:1"]
        status, one_task = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids[:1]))
        assert status == 200 and one_task["plan"]["adjustment"]["shortfall"] == 1
        status, both = e.post(url(did, "/plan/preview"), named(one_task, proposal_ids=ids))
        assert status == 200 and both["plan"]["version"] == one_task["plan"]["version"] + 1
        assert both["plan"]["adjustment"]["calls_needed"] == 3 and both["plan"]["adjustment"]["shortfall"] == 2   # needs 16
        states = [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_plans WHERE delegation_id=? ORDER BY version", (did,))]
        assert states[-2:] == ["superseded", "draft"] and states.count("draft") == 1
        status, out = e.approve(both, **named(both, proposal_ids=ids))
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT" and out["error"]["details"]["shortfall"] == 2
        # raising the limit by itself keeps the suggestion and its digest, and makes the draft stale
        status, raised = e.post(url(did, "/budget"), {"expected_revision": both["revision"], "call_limit": 15})
        assert status == 200 and raised["status"] == "awaiting_approval"
        assert raised["coordination"]["open"]["snapshot_digest"] == digest
        status, out = e.approve(both, **named(raised, proposal_ids=ids))
        assert status == 409 and out["error"]["code"] == "PLAN_DIGEST_STALE"
        status, fit = e.post(url(did, "/plan/preview"), named(raised, proposal_ids=ids, call_limit=16))
        assert status == 200 and fit["plan"]["limits"]["call_limit"] == 16 and fit["plan"]["adjustment"]["shortfall"] == 0
        assert fit["budget"]["call_limit"] == 15                           # not in force before it is approved
        status, out = e.approve(fit, **named(fit, proposal_ids=ids))
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        assert snap["budget"]["call_limit"] == 16 and snap["plan_version"] == fit["plan"]["version"]
        assert (task(snap, "A01")["verdict"], task(snap, "A02")["verdict"]) == ("passed", "not_reviewed")
        assert e.ledger(did)[:2] == (15, 0) and rounds(e) == 1             # one call is left for the report
    finally:
        e.close()


def test_v67_a_suggestion_outlives_a_restart_and_pages_from_before_are_refused():
    e = make({"tasks": {"T02": {"fail": True}},
              "coordinate": [{"actions": FINALIZE}, {"actions": FINALIZE}, {"actions": [append("A01")]}]},
             coordination=True)
    try:
        a = go(e, on(triggers=("failure",)))
        old_a = pending(e, a)
        b = go(e, on(triggers=("failure",)))
        old_b = pending(e, b)
        c = go(e, on(triggers=("failure",)))
        old_c = pending(e, c)
        ids = [p["id"] for p in old_c["coordination"]["open"]["proposals"]]
        status, draft = e.post(url(c, "/plan/preview"), named(old_c, proposal_ids=ids))
        assert status == 200
        e.restart()
        for did, old in ((a, old_a), (b, old_b), (c, draft)):
            now = e.get(url(did))[1]
            assert now["status"] == "awaiting_approval" and now["revision"] > old["revision"] and now["epoch"] == old["epoch"]
            assert now["coordination"]["open"]["snapshot_digest"] == old["coordination"]["open"]["snapshot_digest"]
        # a: the page from before the restart is refused, a current one takes the finalize
        status, out = e.post(url(a, "/synthesize"), named(old_a))
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT"
        assert e.post(url(a, "/synthesize"), named(e.get(url(a))[1]))[0] == 200
        assert e.wait(a, ["done"])["outcome"] == "partial"
        assert [(x["state"], x["reason"]) for x in batches(e, a)] == [("resolved", "finalize_adopted")]
        assert [(p["state"], p["applied_version"]) for p in proposals(e, a)] == [("approved", None)]
        # b: discarded, and then the user may still report early
        assert e.post(url(b, "/coordination/discard"), named(old_b))[0] == 409
        assert e.post(url(b, "/coordination/discard"), named(e.get(url(b))[1]))[0] == 200
        now = e.wait(b, ["needs_attention"])
        assert [x["state"] for x in batches(e, b)] == ["discarded"] and [p["state"] for p in proposals(e, b)] == ["discarded"]
        assert e.post(url(b, "/synthesize"), {"expected_revision": now["revision"]})[0] == 200
        assert e.wait(b, ["done"])["outcome"] == "partial"
        # c: the draft is the one that was previewed; an append cannot be turned into an early report
        now = e.get(url(c))[1]
        assert (now["plan"]["version"], now["plan"]["digest"]) == (draft["plan"]["version"], draft["plan"]["digest"])
        status, out = e.approve(draft, **named(draft, proposal_ids=ids))
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT"
        status, out = e.post(url(c, "/synthesize"), named(now))
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        assert e.approve(now, **named(now, proposal_ids=ids))[0] == 200
        now = e.wait(c, ["needs_attention"])
        assert task(now, "A01")["status"] == "done" and rounds(e) == 3
    finally:
        e.close()


def test_v137_discarding_a_suggestion_goes_back_to_the_plan_and_reports_once():
    e = make({"coordinate": [{"actions": [append("A01")]}]}, coordination=True)
    try:
        did = go(e, on(triggers=("checkpoint",), checkpoints=("T03",)))
        snap = pending(e, did)                              # the last task is the milestone: the report waits for the round
        assert all(t["status"] == "done" for t in snap["tasks"]) and not started(e, "synthesize")
        assert e.post(url(did, "/coordination/discard"), named(snap))[0] == 200
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and len(started(e, "synthesize")) == 1 and rounds(e) == 1
        assert len(done["tasks"]) == 3
    finally:
        e.close()


# ---------------------------------------------------------------- stop, cancel, restart
def test_v341_a_stop_or_a_cancel_voids_the_round():
    e = make({"tasks": {"T02": {"fail": True}}, "coordinate": [{"sleep": 30}, {"actions": [append("A01")]}]},
             coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        wait_for(lambda: started(e, "coordinate"), 10)
        assert e.post(url(did, "/interrupt"), {})[0] == 200
        snap = e.wait(did, ["interrupted"])
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["charged"]) == ("discarded", "interrupted", 1)
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        e.wait(did, ["needs_attention"])
        assert rounds(e) == 1 and len(batches(e, did)) == 1                 # the call that was stopped stays paid for
        other = go(e, on(triggers=("failure",)))
        snap = pending(e, other)
        ids = [p["id"] for p in snap["coordination"]["open"]["proposals"]]
        assert e.post(url(other, "/plan/preview"), named(snap, proposal_ids=ids))[0] == 200
        assert e.post(url(other, "/cancel"), {})[0] == 200
        snap = e.wait(other, ["canceled"])
        assert (batches(e, other)[0]["state"], batches(e, other)[0]["reason"]) == ("discarded", "canceled")
        assert [p["state"] for p in proposals(e, other)] == ["discarded"] and len(snap["tasks"]) == 3
        states = [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_plans WHERE delegation_id=? ORDER BY version", (other,))]
        assert states[-1] == "rejected" and "approved" in states
    finally:
        e.close()


def test_v341_a_round_cut_off_by_a_restart_is_over_and_stays_paid():
    e = make({"tasks": {"T02": {"fail": True}}, "coordinate": [{"sleep": 30}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        wait_for(lambda: started(e, "coordinate"), 10)
        seen(e, did, lambda s: s["coordination"]["open"]["state"] == "consulting")
        e.restart()
        snap = e.wait(did, ["interrupted"])
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["charged"]) == ("failed", "restart", 1) and snap["coordination"]["open"] is None
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        e.wait(did, ["needs_attention"])
        assert rounds(e) == 1 and len(batches(e, did)) == 1
    finally:
        e.close()


def test_v342_an_early_synthesis_overrides_a_round_that_is_under_way():
    e = make({"tasks": {"T02": {"fail": True}}, "coordinate": [{"sleep": 30}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        wait_for(lambda: started(e, "coordinate"), 10)
        snap = e.get(url(did))[1]
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial"
        b = batches(e, did)[0]
        assert (b["state"], b["reason"]) == ("discarded", "early_synthesis") and proposals(e, did) == []
        state = e.app.store.conn.execute("SELECT state FROM delegate_invocations WHERE id=?",
                                         (b["invocation_id"],)).fetchone()[0]
        assert state == "interrupted"
    finally:
        e.close()


def test_v345_a_view_found_altered_while_a_round_winds_down_ends_it_without_a_call():
    e = make({"tasks": {"T01": {"fail": True}, "T02": {"sleep": 1.2}}}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)))
        wait_for(lambda: batches(e, did), 10)               # T01 failed: a round is queued while T02 still runs
        wait_for(lambda: started(e, "execute", "T02"), 10)
        alter_view(e, did)                                  # what T02 is reading is no longer what was approved
        snap = e.wait(did, ["needs_attention"])
        assert snap["reason"] == "view_compromised" and task(snap, "T02")["reason"] == "view_changed"
        assert rounds(e) == 0                               # nothing of this delegation goes out any more
        assert [(b["state"], b["reason"], b["charged"]) for b in batches(e, did)] == [
            ("discarded", "view_compromised", 0)]
        assert snap["coordination"]["open"] is None and e.ledger(did)[:2] == (3, 0)
    finally:
        e.close()


# ---------------------------------------------------------------- with acceptance on
def test_v343_an_escalation_reaches_the_orchestrator_and_a_paired_review_still_finishes():
    note = {"reason": "T03 cannot be done as planned", "affected_task_ids": ["T03"], "evidence_ids": []}
    verdict = {"decision": "reject", "criteria": [{"index": 0, "passed": False, "evidence": [], "reason": "not shown"}],
               "feedback": "The plan asks for data that does not exist.", "escalate": note}
    e = make({"tasks": {"T01": {"sleep": 0.8}}, "reviews": {"T02": {"verdicts": [verdict]}}},
             review=True, coordination=True)
    try:
        did = go(e, on(triggers=("escalation",)), review_mode="strict", call_limit=16)
        snap = e.wait(did, ["needs_attention"])
        b = batches(e, did)[0]
        assert (b["trigger_kind"], b["state"]) == ("escalation", "resolved")
        assert json.loads(b["cause_entries_json"]) == ["T02:2:1:1"] and rounds(e) == 1
        sent = envelope(e, did)
        assert sent["escalations"] == [dict(note, task_id="T02")] and sent["trigger"]["kinds"] == ["failure", "escalation"]
        assert "The plan asks for data" not in json.dumps(sent)             # words about a result that was not released
        # T01 finished while the round wound down: the review reserved with it ran before anyone was asked
        review_end = [s["t"] for s in e.starts() if s["purpose"] == "review" and s["task"] == "T01"
                      and s["event"] == "end"][0]
        assert review_end <= started(e, "coordinate")[0]["t"] and task(snap, "T01")["verdict"] == "passed"
    finally:
        e.close()


def test_v343_a_paired_review_that_cannot_start_ends_the_round_without_a_call():
    e = make({"tasks": {"T01": {"sleep": 1.2}, "T02": {"fail": True}}}, review=True, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), review_mode="strict", call_limit=16)
        seen(e, did, lambda s: s["coordination"]["open"])                   # T02 failed, T01 is still running
        e.app.engine.mark_capability_stale("claude", "text_only", "opus")   # the Coordinator can no longer be called
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T01")["status"], task(snap, "T01")["wait"]) == ("awaiting_review", "capability")
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["charged"]) == ("discarded", "review_blocked", 0) and b["gate_digest"]
        assert rounds(e) == 0 and len(batches(e, did)) == 1
        # verified again (as a probe would record it) and resumed: the review runs, and the round is
        # opened after all
        with e.app.engine.lock:
            e.app.store.conn.execute("UPDATE delegate_capabilities SET state='verified' WHERE tool='claude' AND "
                                     "access='text_only' AND state='stale'")
            e.app.store.conn.commit()
        e.app.engine.clear_stale_capability("claude", "text_only", "opus")
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 200
        wait_for(lambda: rounds(e) == 1, 10)
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T01")["verdict"] == "passed" and batches(e, did)[-1]["state"] == "resolved"
    finally:
        e.close()


def test_v344_delete_all_takes_the_p2_records_with_it():
    e = make({"tasks": {"T01": {"fail": True}}, "reviews": {"T02": {"verdicts": ["reject"]}},
              "plans": [verify_plan(), verify_plan("T02")]}, review=True, coordination=True)
    try:
        # one delegation with a round on record, one with an edge waiver
        plan = plan_of(one("T01"), one("T02", slot="slot-2"))
        did = go(e, on(triggers=("failure",)), plan=plan, review_mode="writes_only")
        snap = e.wait(did, ["needs_attention"])
        assert len(batches(e, did)) == 1 and proposals(e, did)
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        e.wait(did, ["done"])
        set_rule(e, "T01", {})
        other = e.create(review_mode="writes_only", call_limit=14)
        assert e.approve(e.wait(other, ["awaiting_approval"]))[0] == 200
        snap = e.wait(other, ["needs_attention"])
        assert act(e, other, "T03", "waive-edge", parent="T02", parent_attempt=1, acknowledge=True)[0] == 200
        snap = seen(e, other, lambda s: s["status"] == "needs_attention" and task(s, "T03")["status"] == "done")
        assert e.post(url(other, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        e.wait(other, ["done"])
        conn = e.app.store.conn
        for gone in (did, other):
            status, out = delete_all(e, gone)
            assert status == 202, out
            for table in ("delegate_coordination", "delegate_proposals", "delegate_edge_waivers", "delegate_tasks"):
                assert conn.execute("SELECT COUNT(*) FROM %s WHERE delegation_id=?" % table, (gone,)).fetchone()[0] == 0
            assert e.get(url(gone))[0] == 404
    finally:
        e.close()


# ---------------------------------------------------------------- questions (§3.5.1)
def test_v287_an_unanswered_question_asks_nobody_else():
    plan = plan_of(one("T01"), one("T02", slot="slot-2"), one("T03", deps=["T02"], slot="slot-2"),
                   one("T04", slot="slot-3"))
    e = make({"tasks": {"T02": {"ask": [QUESTION]}, "T04": {"sleep": 0.8}}}, coordination=True)
    try:
        did = go(e, on(triggers=ALL), plan=plan)
        snap = e.wait(did, ["needs_attention"])
        assert batches(e, did) == [] and rounds(e) == 0 and snap["coordination"]["rounds"]["used"] == 0
        assert task(snap, "T02")["allowed_actions"] == ["decide", "retry"] and task(snap, "T04")["status"] == "done"
        assert task(snap, "T03")["status"] == "blocked" and e.ledger(did)[:2] == (4, 0)
    finally:
        e.close()
    e = make({"tasks": {"T02": {"ask_always": QUESTION}}}, coordination=True)
    try:
        did = go(e, on(triggers=ALL), plan=plan)
        for attempt in (1, 2):                              # two questions are allowed; the third reply is a failure
            seen(e, did, lambda s: s["status"] == "needs_attention"
                 and (task(s, "T02").get("decision") or {}).get("attempt") == attempt)
            assert batches(e, did) == []
            assert act(e, did, "T02", "decide", option=0)[0] == 200
        wait_for(lambda: rounds(e) == 1, 10)
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T02")["reason"] == "decision_limit"
        assert [json.loads(b["cause_entries_json"]) for b in batches(e, did)] == [["T02:2:3:0"]]
    finally:
        e.close()


def test_v288_a_question_and_a_real_failure_keep_apart():
    plan = plan_of(one("T01"), one("T02", slot="slot-2"), one("T05", slot="slot-3"))
    e = make({"tasks": {"T02": {"ask": [QUESTION]}, "T05": {"sleep": 0.5, "fail": True}},
              "coordinate": [{"sleep": 1.5}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), plan=plan)
        wait_for(lambda: started(e, "coordinate"), 10)
        conn = e.app.store.conn
        before = e.ledger(did)[:2]
        open_page = e.get(url(did))[1]                      # the page as it is while the round is open
        assert open_page["coordination"]["open"]["state"] == "consulting"
        assert task(open_page, "T02")["decision"]["question"] == QUESTION["question"]
        assert task(open_page, "T02")["allowed_actions"] == []
        status, out = act(e, did, "T02", "decide", option=0)
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        asked = json.loads(conn.execute("SELECT scope_json FROM delegations WHERE id=?", (did,)).fetchone()[0])["decisions"]
        assert asked["T02"][0]["answer"] is None and e.ledger(did)[:2] == before       # nothing stored, nothing spent
        e.wait(did, ["needs_attention"])
        assert json.loads(batches(e, did)[0]["cause_entries_json"]) == ["T05:2:1:0"]    # the question is no cause
        sent = envelope(e, did)
        text = json.dumps(sent, ensure_ascii=False)
        assert sent["awaiting_user_decision"] == [{"task_id": "T02", "attempt": 1}]
        assert QUESTION["question"] not in text and "Monthly cycle" not in text and "needs a decision" not in text
        status, out = e.post(url(did, "/task/T02/decide"), {"expected_revision": open_page["revision"], "attempt": 1,
                                                            "option": 0})
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT"            # a page from during the round
        set_rule(e, "T02", {"raw": "not a result"})
        assert act(e, did, "T02", "decide", option=1)[0] == 200                         # the question is still valid
        wait_for(lambda: rounds(e) == 2, 10)
        e.wait(did, ["needs_attention"])
        assert [json.loads(b["cause_entries_json"]) for b in batches(e, did)] == [["T05:2:1:0"], ["T02:2:2:0"]]
    finally:
        e.close()


def test_v288_an_answer_given_before_the_round_is_kept_and_runs_after_it():
    plan = plan_of(one("T02", slot="slot-2"), one("T04", slot="slot-2"), one("T05", slot="slot-3"))
    e = make({"tasks": {"T02": {"ask": [QUESTION]}, "T04": {"sleep": 2.2}, "T05": {"sleep": 1.0, "fail": True}},
              "coordinate": [{"sleep": 0.8}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), plan=plan)
        seen(e, did, lambda s: task(s, "T02").get("decision"))
        wait_for(lambda: started(e, "execute", "T04"), 10)                  # T04 has the slot T02 needs
        assert act(e, did, "T02", "decide", option=1)[0] == 200
        assert len(started(e, "execute", "T02")) == 1
        wait_for(lambda: batches(e, did), 10)                               # T05 failed: a round is registered
        status, out = act(e, did, "T02", "decide", option=0)
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T02")["status"], task(snap, "T02")["attempt"]) == ("done", 2)
        assert prompt_of(e, did, "T02")["decisions"][0]["answer"] == "Yearly cycle"      # the answer that was kept
        end = [s["t"] for s in e.starts() if s["purpose"] == "coordinate" and s["event"] == "end"][0]
        assert started(e, "execute", "T02")[1]["t"] >= end and rounds(e) == 1
    finally:
        e.close()


def test_v292_a_suggestion_cannot_touch_a_question():
    plan = plan_of(one("T01"), one("T02", slot="slot-2"), one("T05", slot="slot-3"))
    move = {"kind": "reassign", "task_id": "T02", "expected_attempt": 1, "from_slot_id": "slot-2", "to_slot_id": "slot-1"}
    e = make({"tasks": {"T02": {"ask": [QUESTION]}, "T05": {"fail": True}},
              "coordinate": [{"set": {"answers": {"T02": 0}}},
                             {"actions": [move, append("A01")]},
                             {"actions": [{"kind": "finalize", "gaps": []}]}]}, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), plan=plan, call_limit=20)
        e.wait(did, ["needs_attention"])
        b = batches(e, did)[0]
        assert (b["state"], b["reason"], b["charged"]) == ("failed", "response_invalid", 1)     # a field that answers it
        set_rule(e, "T05", {"fail": True})
        assert act(e, did, "T05", "retry")[0] == 200
        snap = pending(e, did)
        box = snap["coordination"]["open"]
        assert [p["kind"] for p in box["proposals"]] == ["append"]
        assert box["refused"] == [{"index": 0, "kind": "reassign", "reason": "task_started", "task_id": "T02"}]
        assert task(snap, "T02")["decision"] and task(snap, "T02")["allowed_actions"] == []     # shown, not answerable now
        assert e.post(url(did, "/coordination/discard"), named(snap))[0] == 200
        e.wait(did, ["needs_attention"])
        assert act(e, did, "T05", "retry")[0] == 200
        snap = pending(e, did)
        assert e.post(url(did, "/synthesize"), named(snap))[0] == 200
        done = e.wait(did, ["done"])
        text = report(e, done)
        assert "## 用户决定" in text and "未作答" in text and rounds(e) == 3
    finally:
        e.close()


def test_v292_a_skipped_question_stays_unanswered_and_retries_count_as_questions():
    e = make({"tasks": {"T01": {"ask_always": QUESTION}, "T02": {"ask": [QUESTION]}}}, review=True, coordination=True)
    try:
        did = go(e, on(triggers=("failure",)), review_mode="writes_only", call_limit=20)
        snap = seen(e, did, lambda s: s["status"] == "needs_attention")
        assert batches(e, did) == []
        assert act(e, did, "T02", "cancel", scope="task")[0] == 409         # a failed task has nothing to cancel
        assert act(e, did, "T02", "skip", confirm=True)[0] == 200
        status, out = act(e, did, "T02", "decide", option=0)
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        for attempt in (2, 3):                              # going on without answering still uses up a question
            assert act(e, did, "T01", "retry")[0] == 200
            seen(e, did, lambda s: task(s, "T01")["attempt"] == attempt and task(s, "T01")["status"] == "failed")
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T01")["reason"] == "decision_limit" and rounds(e) == 1       # that one is a real failure
        assert [json.loads(b["cause_entries_json"]) for b in batches(e, did)] == [["T01:2:3:0"]]
    finally:
        e.close()
