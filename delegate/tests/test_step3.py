"""Step 3 of §12: retry, interrupt and resume, early synthesis, budget raise,
event stream and reconnect. Scripted stand-in CLI only.
"""
import json
import time
import urllib.request

from delegate.tests.helpers import make, read_stream, run_to, set_rule, task, url, wait_executing


# ---------------------------------------------------------------- retry (V71)
def test_retry_failed_task_then_budget_wait_then_raise():
    e = make({"tasks": {"T01": {"fail": True}}})
    plan = None
    try:
        did = e.create(call_limit=5)
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        plan["tasks"][1]["depends_on"] = ["T01"]              # T02 and T03 both depend on T01
        plan["tasks"][2]["depends_on"] = ["T01"]
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200
        e.approve(snap)
        snap = e.wait(did, ["needs_attention"])
        assert snap["reason"] == "task_failed" and task(snap, "T01")["allowed_actions"] == ["retry"]
        assert task(snap, "T02")["status"] == "blocked" and "finish_failed" in snap["allowed_actions"]
        assert e.post(url(did, "/task/T02/retry"), {"expected_revision": snap["revision"], "attempt": 0})[0] == 409
        assert e.post(url(did, "/task/T01/retry"), {"expected_revision": snap["revision"], "attempt": 9})[0] == 409
        set_rule(e, "T01", {})
        status, out = e.post(url(did, "/task/T01/retry"), {"expected_revision": snap["revision"], "attempt": 1})
        assert status == 200 and out["status"] == "running" and out["epoch"] == 1
        snap = e.wait(did, ["needs_attention"])                # T01 ok, one of T02/T03 ran, the other lacks budget
        assert snap["reason"] == "budget" and snap["budget"]["used"] == 4
        assert task(snap, "T01")["attempt"] == 2
        waiting = [t for t in snap["tasks"] if t["status"] == "pending"]
        assert len(waiting) == 1 and waiting[0]["wait"] == "budget"
        assert e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 4})[0] == 422
        status, out = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 6})
        assert status == 200 and out["status"] == "running" and out["epoch"] == 1
        done = e.wait(did, ["done"])
        assert done["budget"]["used"] == 6 and done["outcome"] == "complete"
        assert e.ledger(did)[:2] == (6, 0)
    finally:
        e.close()


# ---------------------------------------------------------------- interrupt and resume (V69, V75)
def test_interrupt_flags_unfinished_work_and_single_retry_restores_scheduling():
    e = make({"tasks": {"T01": {"sleep": 30}, "T02": {"sleep": 30}}})
    try:
        did = e.create(call_limit=9)
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_executing(e, 2)
        status, out = e.post(url(did, "/interrupt"), {})
        assert status == 200 and out["status"] in ("stopping", "interrupted")
        snap = e.wait(did, ["interrupted"])
        assert snap["epoch"] == 1 and snap["intent"] is None
        for tid in ("T01", "T02"):
            assert task(snap, tid)["status"] == "pending" and task(snap, tid)["needs_confirmation"]
        assert task(snap, "T03")["status"] == "pending" and not task(snap, "T03")["needs_confirmation"]
        assert e.ledger(did)[:2] == (3, 0) and "resume" in snap["allowed_actions"]
        assert e.post(url(did, "/approve"), {"expected_revision": snap["revision"]})[0] == 409
        states = [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_attempts WHERE delegation_id=?", (did,))]
        assert states == ["interrupted", "interrupted"]

        set_rule(e, "T01", {}); set_rule(e, "T02", {"sleep": 0.5})
        status, out = e.post(url(did, "/task/T01/retry"), {"expected_revision": snap["revision"], "attempt": 1})
        assert status == 200 and out["epoch"] == 2 and out["status"] == "running"
        assert out["retry"]["also_dispatching"] == []          # T03 depends on still-flagged T02
        snap = e.wait(did, ["needs_attention"])                # T02 still waits for confirmation
        assert snap["reason"] == "approval" and task(snap, "T02")["needs_confirmation"]
        assert task(snap, "T01")["status"] == "done" and task(snap, "T01")["attempt"] == 2
        status, out = e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})
        assert status == 200 and out["epoch"] == 2             # no new epoch from needs_attention
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and e.ledger(did)[:2] == (7, 0)
        assert len([s for s in e.starts() if s["event"] == "start"]) == 7
    finally:
        e.close()


def test_resume_without_budget_is_refused_and_early_synthesis_still_works():      # V74
    e = make({"tasks": {"T03": {"sleep": 30}}})
    try:
        did = e.create(call_limit=5)
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_executing(e, 3)
        e.post(url(did, "/interrupt"), {})
        snap = e.wait(did, ["interrupted"])
        assert snap["budget"]["used"] == 4 and snap["usable_results"] == 2
        status, out = e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT"
        assert e.get(url(did))[1]["status"] == "interrupted" and e.get(url(did))[1]["epoch"] == 1
        status, out = e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})
        assert status == 200
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial" and done["budget"]["used"] == 5
        assert task(done, "T03")["status"] == "skipped" and not task(done, "T03")["needs_confirmation"]
        assert [g["task_id"] for g in done["gaps"]] == ["T03"]
        report = e.get(url(did, "/artifacts/" + done["final_artifact_id"]))[1]["text"]
        assert "部分交付 · 缺口 1" in report and "| T03" in report and "## 证据索引" in report
    finally:
        e.close()


def test_interrupt_during_planning_then_resume_plans_again():
    e = make()
    try:
        e.app.engine.call_timeout = 20
        path = e.tmp / "scenario.json"
        # make the planning call slow by pointing the adapter at a sleeper
        import sys
        sleeper = e.tmp / "slow.py"
        sleeper.write_text("import time,sys\ntime.sleep(30)\n")
        fast = {t: a.command for t, a in e.adapters.items()}
        for a in e.adapters.values():
            a.command = [sys.executable, "-B", str(sleeper)]
        did = e.create()
        deadline = time.time() + 10
        while e.get(url(did))[1]["budget"]["used"] < 1 and time.time() < deadline:
            time.sleep(0.05)
        assert e.get(url(did))[1]["budget"]["used"] == 1
        e.post(url(did, "/interrupt"), {})
        snap = e.wait(did, ["interrupted"])
        assert snap["phase"] == "planning" and snap["budget"]["used"] == 1 and snap["plan"] is None
        for t, a in e.adapters.items():
            a.command = fast[t]
        status, out = e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})
        assert status == 200 and out["epoch"] == 2
        snap = e.wait(did, ["awaiting_approval"])
        assert snap["budget"]["used"] == 2
    finally:
        e.close()


# ---------------------------------------------------------------- early synthesis
def test_early_synthesis_from_needs_attention_reports_gaps():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did, snap = run_to(e, ["needs_attention"])
        assert "synthesize" in snap["allowed_actions"] and "finish_failed" not in snap["allowed_actions"]
        assert e.post(url(did, "/finish-failed"), {"expected_revision": snap["revision"]})[0] == 409
        e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial"
        assert {t["id"]: t["status"] for t in done["tasks"]} == {"T01": "failed", "T02": "done", "T03": "skipped"}
        assert e.ledger(did)[:2] == (4, 0)                      # plan, T01, T02, report
        assert e.post(url(did, "/synthesize"), {"expected_revision": done["revision"]})[0] == 409
    finally:
        e.close()


def test_no_result_cannot_be_reported_but_can_be_closed():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did, snap = run_to(e, ["needs_attention"], pattern="routing", call_limit=3)
        status, out = e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})
        assert status == 422 and out["error"]["code"] == "NO_USABLE_RESULT"
        assert e.get(url(did))[1]["status"] == "needs_attention"
        status, out = e.post(url(did, "/finish-failed"), {"expected_revision": snap["revision"]})
        assert status == 200 and out["status"] == "failed" and out["error"]["code"] == "FINISHED_FAILED"
        assert out["final_artifact_id"] is None and out["outcome"] is None
    finally:
        e.close()


def test_early_synthesis_while_running_stops_the_rest():
    e = make({"tasks": {"T02": {"sleep": 30}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        deadline = time.time() + 10
        while e.get(url(did))[1]["usable_results"] < 1 and time.time() < deadline:
            time.sleep(0.05)
        cur = e.get(url(did))[1]
        e.post(url(did, "/synthesize"), {"expected_revision": cur["revision"]})
        done = e.wait(did, ["done"])
        assert done["outcome"] == "partial"
        assert {t["id"]: t["status"] for t in done["tasks"]} == {"T01": "done", "T02": "skipped", "T03": "skipped"}
        assert [r[0] for r in e.app.store.conn.execute(
            "SELECT state FROM delegate_attempts WHERE delegation_id=? AND task_id='T02'", (did,))] == ["canceled"]
        assert e.ledger(did)[:2] == (4, 0)
    finally:
        e.close()


def test_cancel_upgrades_a_stop():
    e = make({"tasks": {"T01": {"sleep": 30}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_executing(e, 1)
        e.post(url(did, "/interrupt"), {})
        e.wait(did, ["interrupted"])
        assert e.post(url(did, "/cancel"), {})[0] == 200
        snap = e.wait(did, ["canceled"])
        assert not any(t["needs_confirmation"] for t in snap["tasks"])
        assert e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})[0] == 409 and e.post(url(did, "/interrupt"), {})[0] == 409
    finally:
        e.close()


# ---------------------------------------------------------------- restart
def test_restart_then_resume_runs_each_task_once_more_only_if_unfinished():
    e = make({"tasks": {"T01": {"sleep": 30}}})
    try:
        did = e.create(call_limit=8)
        e.approve(e.wait(did, ["awaiting_approval"]))
        deadline = time.time() + 10
        while e.get(url(did))[1]["usable_results"] < 1 and time.time() < deadline:
            time.sleep(0.05)
        e.restart()
        snap = e.get(url(did))[1]
        assert snap["status"] == "interrupted" and task(snap, "T01")["needs_confirmation"]
        assert task(snap, "T02")["status"] == "done"
        set_rule(e, "T01", {})
        status, out = e.post(url(did, "/resume"), {"expected_revision": snap["revision"]})
        assert status == 200 and out["epoch"] == 3
        done = e.wait(did, ["done"])
        executed = [s["task"] for s in e.starts() if s["purpose"] == "execute" and s["event"] == "start"]
        assert sorted(executed) == ["T01", "T01", "T02", "T03"]            # T02 was not run again
        assert e.ledger(did)[:2] == (6, 0) and done["outcome"] == "complete"
    finally:
        e.close()


# ---------------------------------------------------------------- event stream (V11 shape)
def test_stream_is_ordered_and_resumable_and_resets_on_a_bad_cursor():
    e = make()
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        e.approve(snap)
        done = e.wait(did, ["done"])
        boot = e.app.boot_id
        frames = read_stream(e, did, boot + ":0")
        seqs = [int(f["id"].split(":")[1]) for f in frames]
        assert seqs == list(range(1, len(seqs) + 1)) and frames[-1]["id"] == done["cursor"]
        assert all(json.loads(f["data"])["seq"] == s for f, s in zip(frames, seqs))
        kinds = [f["event"] for f in frames]
        assert kinds[0] == "phase" and "plan" in kinds and "final" in kinds and "budget" in kinds
        tail = read_stream(e, did, "%s:%d" % (boot, seqs[-3]))
        assert [f["id"] for f in tail] == [f["id"] for f in frames[-2:]]      # only the missing part
        assert read_stream(e, did, done["cursor"]) == []
        for bad in ("b000000000000:3", "%s:%d" % (boot, seqs[-1] + 50), "garbage"):
            assert [f["event"] for f in read_stream(e, did, bad)] == ["reset"]
        e.restart()                                            # a cursor from the old boot is refused
        assert [f["event"] for f in read_stream(e, did, done["cursor"])] == ["reset"]
        fresh = e.get(url(did))[1]
        assert fresh["cursor"] == "%s:%d" % (e.app.boot_id, seqs[-1]) and fresh["status"] == "done"
    finally:
        e.close()


def test_budget_raise_makes_an_open_draft_stale():
    e = make()
    try:
        did = e.create(call_limit=6)
        snap = e.wait(did, ["awaiting_approval"])
        status, raised = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 8})
        assert status == 200 and raised["budget"]["call_limit"] == 8 and raised["status"] == "awaiting_approval"
        status, out = e.approve(raised)
        assert status == 409 and out["error"]["code"] == "PLAN_DIGEST_STALE"
        status, again = e.post(url(did, "/plan/preview"), {"expected_revision": raised["revision"],
                                                          "plan": raised["plan"]["body"]})
        assert status == 200 and again["plan"]["limits"]["call_limit"] == 8
        assert e.approve(again)[0] == 200
        assert e.wait(did, ["done"])["budget"] == dict(again["budget"], used=5, reserved=0)
    finally:
        e.close()
