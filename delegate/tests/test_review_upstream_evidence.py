"""A pass may rest on the released results the reviewed task was built on.

Found with real models on 2026-12-25 (trial delegation D4cd56764c088): T02 built on T01, the
Coordinator passed T02 citing both results, and the whole verdict was thrown away because the
id of T01's result was not one the engine let a pass cite."""
import json
import os

from delegate.tests.helpers import make, task
from delegate.tests.test_v517 import act, envelopes, run, started, verify_plan


def set_review(e, tid, rule):
    path = e.tmp / "scenario.json"
    data = json.loads(path.read_text())
    data.setdefault("reviews", {})[tid] = rule
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def citing(*refs):
    return {"decision": "pass", "feedback": "", "escalate": None, "criteria": [
        {"index": 0, "passed": True, "evidence": list(refs), "reason": "follows from what it was built on"}]}


def result_id(e, did, tid):
    return envelopes(e, did, "review", tid)[0]["result"]["artifact_id"]


def test_a_pass_may_cite_the_released_result_the_task_depends_on():
    e = make({"reviews": {"T03": {"verdicts": [citing("no such thing")]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14)
        assert (task(snap, "T03")["verdict"], task(snap, "T03")["reason"]) == ("unverified", "review_invalid")
        own, upstream = result_id(e, did, "T03"), result_id(e, did, "T01")
        assert own != upstream and task(snap, "T01")["verdict"] == "passed"
        set_review(e, "T03", {"verdicts": [citing("no such thing"), citing(own, upstream)]})
        assert act(e, did, "T03", "review-again")[0] == 200
        snap = e.wait(did, ["done"])
        assert task(snap, "T03")["verdict"] == "passed" and len(started(e, "review", "T03")) == 2
    finally:
        e.close()


def test_a_pass_may_not_cite_a_result_the_task_does_not_depend_on():
    e = make({"reviews": {"T01": {"verdicts": [citing("no such thing")]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14)
        own, other = result_id(e, did, "T01"), result_id(e, did, "T02")     # T01 and T02 are side by side
        assert task(snap, "T02")["verdict"] == "passed"
        set_review(e, "T01", {"verdicts": [citing("no such thing"), citing(own, other)]})
        assert act(e, did, "T01", "review-again")[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert (task(snap, "T01")["verdict"], task(snap, "T01")["reason"]) == ("unverified", "review_invalid")
        assert len(started(e, "review", "T01")) == 2
    finally:
        e.close()


def test_a_pass_may_not_cite_an_upstream_result_that_was_not_released():
    # an edge can be waived only outside the strict policy, so only T02 and T03 are reviewed here
    e = make({"plans": [verify_plan("T02", "T03")], "reviews": {"T02": {"verdicts": ["reject"]}}}, review=True)
    try:
        did, snap = run(e, ["needs_attention"], call_limit=14, review_mode="writes_only")
        assert task(snap, "T02")["verdict"] == "unapproved"
        refused = result_id(e, did, "T02")
        set_review(e, "T03", {"verdicts": [citing(refused)]})
        status, out = act(e, did, "T03", "waive-edge", parent="T02", parent_attempt=1, acknowledge=True)
        assert status == 200, out
        snap = e.wait(did, ["needs_attention"])
        t03 = task(snap, "T03")
        assert (t03["status"], t03["verdict"], t03["reason"]) == ("done", "unverified", "review_invalid"), t03
    finally:
        e.close()
