"""What the real-model trial of 2026-12-25..28 left to fix after its seven scenarios.

A pipeline could never take a task added by hand while it ran (trial delegation Dcd9a963ecaee):
the one place a new step fits is after the last task, which is not released while it runs, and
the request was checked before the hold was set. Once the last task is released the report starts."""
from pathlib import Path

from delegate.tests.helpers import make, report, task, url, wait_for
from delegate.tests.test_v517 import started
from delegate.tests.test_v519 import one, plan_of, seen
from delegate.tests.test_v520 import add
from delegate.tests.test_v521 import start
from delegate.tests.test_coordination_stall import AS_SEEN, stalled

CHAIN = plan_of(one("T01"), one("T02", deps=["T01"], slot="slot-2"), one("T03", deps=["T02"], slot="slot-3"))


def test_a_pipeline_takes_a_step_added_while_its_last_task_runs():
    e = make({"plans": [CHAIN], "tasks": {"T03": {"sleep": 1.5}}}, coordination=True)
    try:
        did, snap = start(e, pattern="pipeline")
        assert e.approve(snap)[0] == 200
        wait_for(lambda: started(e, "execute", "T03"), 10)
        step = one("A01", deps=["T03"], slot="slot-1")
        status, out = add(e, did, step)                        # T03 is not released yet: the request only holds
        assert status == 202, out
        snap = seen(e, did, lambda s: s["wait"] and s["wait"].get("ready"))
        assert snap["status"] == "running" and not started(e, "synthesize")         # held: no report yet
        status, draft = add(e, did, step)                      # now it is checked, and T03 is released
        assert status == 200 and draft["status"] == "awaiting_approval", draft
        assert e.approve(draft)[0] == 200
        done = e.wait(did, ["done"])
        assert task(done, "A01")["status"] == "done" and len(started(e, "synthesize")) == 1
    finally:
        e.close()


def test_a_step_that_does_not_fit_is_still_refused_at_once_and_a_held_one_can_be_withdrawn():
    e = make({"plans": [CHAIN], "tasks": {"T03": {"sleep": 1.5}}}, coordination=True)
    try:
        did, snap = start(e, pattern="pipeline")
        assert e.approve(snap)[0] == 200
        wait_for(lambda: started(e, "execute", "T03"), 10)
        branch = one("A01", deps=["T01"], slot="slot-1")       # a pipeline does not branch
        status, out = add(e, did, branch)
        assert status == 422 and out["error"]["code"] == "PLAN_INVALID", out      # refused at once, no hold
        assert add(e, did, "not a task")[0] == 422
        assert e.get(url(did))[1]["dispatch_hold"] is None
        assert add(e, did, one("A01", deps=["T03"], slot="slot-1"))[0] == 202     # the one rule that waits
        seen(e, did, lambda s: s["wait"] and s["wait"].get("ready"))
        snap = e.get(url(did))[1]
        assert e.post(url(did, "/reject"), {"expected_revision": snap["revision"]})[0] == 200
        e.wait(did, ["done"])                                  # withdrawn: the plan finishes as it was
    finally:
        e.close()


def test_a_report_made_after_a_failed_round_says_the_relay_may_not_be_finished():
    e = make({"coordinate": [{"actions": [AS_SEEN]}]}, coordination=True)
    try:
        did, snap = stalled(e)
        assert e.post(url(did, "/synthesize"), {"expected_revision": snap["revision"]})[0] == 200
        head = report(e, e.wait(did, ["done"])).split("## ", 1)[0]
        assert "最近一轮协调没有得到可用的建议" in head and "可能没有做完" in head
    finally:
        e.close()


def test_the_page_says_why_approve_is_greyed_and_ticks_a_trigger_when_coordination_is_switched_on():
    static = Path(__file__).resolve().parents[1] / "static"
    page, html = (static / "delegate.js").read_text(encoding="utf-8"), (static / "delegate.html").read_text(encoding="utf-8")
    assert 'id="d-approve-why"' in html and "请先点「重新预览」" in page
    assert "value=failure]').checked = true" in page           # switched on with nothing ticked: the usual trigger
