"""v6.3: a plan says whether tasks may be added after approval and how many (M63-001, V405, V406).

Before this, coordination switched on meant up to three appended tasks and there was no way to
have the rounds without the appends. The two keys are written into new plans only: a plan that
was drafted earlier is read by the rule it was approved under and its body is left alone."""
import json
from pathlib import Path

import pytest

from delegate import delegate_policy as policy
from delegate.delegate_policy import PolicyError
from delegate.tests.helpers import make, url, wait_for
from delegate.tests.test_v519 import append, batches, envelope, go, on, one, plan_of
from delegate.tests.test_v520 import OFF, add

STATIC = Path(__file__).resolve().parents[1] / "static"
KEYS = ("allow_append", "append_limit")


def settings(e, did, state="approved"):
    row = e.app.store.conn.execute(
        "SELECT body_json FROM delegate_plans WHERE delegation_id=? AND state=?", (did, state)).fetchone()
    return json.loads(row["body_json"])["coordination"]


class before_v63:
    """Plans drafted inside this block are written the way a service older than v6.3 wrote them:
    no append keys. A stored plan cannot be edited afterwards (the schema refuses it), so the old
    form has to be produced at the moment the plan is drafted."""
    def __enter__(self):
        self.real = policy.validate_coordination
        policy.validate_coordination = lambda value, ids: {
            k: v for k, v in self.real(value, ids).items() if k not in KEYS}

    def __exit__(self, *exc):
        policy.validate_coordination = self.real


def stored(e, did, version):
    row = e.app.store.conn.execute(
        "SELECT body_json, digest FROM delegate_plans WHERE delegation_id=? AND version=?", (did, version)).fetchone()
    return json.loads(row["body_json"]), row["digest"]


# ---------------------------------------------------------------- the two keys (V405)
def test_v405_the_two_keys_are_checked_and_written_out():
    ids = ["T01", "T02"]
    check = lambda **more: policy.validate_coordination(dict(on(), **more), ids)
    assert {k: check()[k] for k in KEYS} == {"allow_append": True, "append_limit": 3}      # left out: as before
    assert {k: check(allow_append=True)[k] for k in KEYS} == {"allow_append": True, "append_limit": 3}
    assert {k: check(allow_append=True, append_limit=1)[k] for k in KEYS} == {"allow_append": True, "append_limit": 1}
    assert {k: check(allow_append=False)[k] for k in KEYS} == {"allow_append": False, "append_limit": 0}
    assert {k: check(allow_append=False, append_limit=0)[k] for k in KEYS} == {"allow_append": False, "append_limit": 0}
    for bad in ({"allow_append": False, "append_limit": 2}, {"allow_append": True, "append_limit": 0},
                {"allow_append": True, "append_limit": 4}, {"allow_append": True, "append_limit": True},
                {"allow_append": "no"}, {"append_limit": 2}):
        with pytest.raises(PolicyError):
            check(**bad)
    assert policy.validate_coordination(dict(OFF), ids) == OFF                 # off and unnamed: nothing is added
    assert policy.validate_coordination(dict(OFF, allow_append=False), ids) == dict(OFF, allow_append=False, append_limit=0)
    assert policy.append_allowance(OFF) == (True, 3) and policy.append_allowance(None) == (True, 3)
    assert policy.append_allowance(on()) == (True, 3)                          # a plan from before v6.3
    assert policy.append_allowance(dict(on(), allow_append=False, append_limit=0)) == (False, 0)
    assert policy.append_allowance(dict(on(), allow_append=True, append_limit=2)) == (True, 2)
    for pattern in ("supervisor", "handoff", "magentic"):
        preset = policy.pattern_preset(pattern, [one("T01")])
        assert preset["allow_append"] is True and preset["append_limit"] == policy.APPEND_MAX
    with pytest.raises(PolicyError) as refused:                                # a handoff is made of appends
        policy.check_pattern_settings("handoff", dict(on(triggers=("checkpoint",)), allow_append=False, append_limit=0))
    assert refused.value.details["pattern_rule"] == "handoff.allow_append"


def test_v405_rounds_without_appends_refuse_the_models_task_and_the_users():
    e = make({"tasks": {"T02": {"fail": True}},
              "coordinate": [{"actions": [append("A01")], "reason": "Add a check."}]}, coordination=True)
    try:
        did = go(e, dict(on(triggers=("failure",)), allow_append=False))
        assert settings(e, did)["allow_append"] is False and settings(e, did)["append_limit"] == 0
        snap = e.wait(did, ["needs_attention"])
        assert envelope(e, did)["limits"]["append_left"] == 0                  # the Orchestrator is told
        last = batches(e, did)[-1]
        assert last["state"] == "failed" and last["reason"] == "nothing_applicable"
        engine = e.app.engine
        with engine.lock:                                                      # and why: its own reason, not the ceiling
            assert engine._coord_append_refusal(did, engine._row(did), engine._coord_tasks(did), one("A01"), [])[0] == "append_off"
        assert snap["plan"]["append"] == {"allowed": False, "limit": 0, "used": 0, "left": 0}
        assert len(snap["tasks"]) == 3                                         # nothing was added
        status, out = add(e, did, one("B01"))                                  # by hand: the same answer
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "append.off", out
    finally:
        e.close()


def test_v405_one_allowance_serves_both_ways_of_adding():
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        did = go(e, dict(OFF, allow_append=True, append_limit=1), call_limit=12)
        snap = e.wait(did, ["needs_attention"])
        assert snap["plan"]["append"] == {"allowed": True, "limit": 1, "used": 0, "left": 1}
        assert add(e, did, one("A01"), one("A02"))[0] == 422                   # two do not fit an allowance of one
        status, snap = add(e, did, one("A01"))
        assert status == 200, snap
        assert e.approve(snap)[0] == 200
        snap = wait_for(lambda: (lambda s: s if s["plan"]["append"]["used"] == 1 and s["status"] != "awaiting_approval"
                                 else None)(e.get(url(did))[1]))
        assert snap["plan"]["append"]["left"] == 0
        assert settings(e, did)["append_limit"] == 1                           # carried into the new version
        snap = e.wait(did, ["needs_attention", "done"])
        if snap["status"] == "needs_attention":
            assert add(e, did, one("A02"))[0] == 422                           # the allowance is spent
    finally:
        e.close()


# ---------------------------------------------------------------- plans from before v6.3 (V406)
def test_v406_a_plan_waiting_for_approval_keeps_its_body_and_its_rule():
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        did = e.create(call_limit=14)
        snap = e.wait(did, ["awaiting_approval"])
        body = {"schema_version": 3, "tasks": snap["plan"]["body"]["tasks"], "coordination": on(triggers=("failure",))}
        with before_v63():
            status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": body})
        assert status == 200
        old_body, old_digest = stored(e, did, 2)
        assert snap["plan"]["digest"] == old_digest and snap["plan"]["append"] == {"allowed": True, "limit": 3, "used": 0, "left": 3}
        assert e.approve(snap)[0] == 200                                       # approved as it was drafted
        e.wait(did, ["needs_attention", "awaiting_approval"])
        assert stored(e, did, 2) == (old_body, old_digest)
        assert not set(KEYS) & set(old_body["coordination"])
    finally:
        e.close()


def test_v406_a_running_plan_and_one_met_after_a_restart_still_take_three():
    e = make({"tasks": {"T01": {"sleep": 30}}}, coordination=True)
    try:
        with before_v63():
            did = go(e, on(triggers=("failure",)), plan=plan_of(one("T01"), one("T02", slot="slot-2")), call_limit=14)
        wait_for(lambda: e.get(url(did))[1]["status"] == "running" or None)
        old_body, old_digest = stored(e, did, 2)
        assert not set(KEYS) & set(old_body["coordination"])
        status, snap = add(e, did, one("A01"), one("A02"), one("A03"))         # in flight: the request holds
        assert status == 202, snap
        assert snap["plan"]["append"] == {"allowed": True, "limit": 3, "used": 0, "left": 3}
        assert add(e, did, *[one("A0%d" % i) for i in range(1, 5)])[0] == 422  # four never fitted
        e.restart()
        snap = e.get(url(did))[1]
        assert snap["plan"]["append"] == {"allowed": True, "limit": 3, "used": 0, "left": 3}
        assert stored(e, did, 2) == (old_body, old_digest)                     # read, never rewritten
    finally:
        e.close()


# ---------------------------------------------------------------- the page
def test_v405_the_page_offers_the_setting_only_to_a_service_that_takes_it():
    page = (STATIC / "delegate.js").read_text(encoding="utf-8")
    html = (STATIC / "delegate.html").read_text(encoding="utf-8")
    assert 'id="c-append"' in html and 'id="c-append-limit"' in html
    reader = page[page.index("function readAppendSettings()"):page.index("function readCoordSettings()")]
    assert "caps.append_settings" in reader and "allow_append: on" in reader
    assert "append_off:" in page and "'c-append', 'c-append-limit'" in page
    e = make(coordination=True)
    try:
        assert e.get("/api/delegate/capabilities")[1]["append_settings"] is True
    finally:
        e.close()
    e = make()
    try:
        assert e.get("/api/delegate/capabilities")[1]["append_settings"] is False
    finally:
        e.close()
