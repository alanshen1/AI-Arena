"""Step 2 of §12: preflight, creation, plan approval and execution with a
scripted stand-in CLI. No model is called.

    python3 -m pytest delegate/tests -q
"""
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest

from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App
from delegate.tests.helpers import call, Env, FAKE, login, make

@pytest.fixture
def env():
    e = Env()
    yield e
    e.close()


# ---------------------------------------------------------------- preflight
def test_preflight_is_local_and_excludes_protected_material(env):
    status, pre = env.preflight()
    assert status == 200 and pre["unmet"] == []
    assert pre["groups"] == [{"id": "workspace", "kind": "directory", "files": 2, "bytes": 37}]
    reasons = {e["path"]: e["reason"] for e in pre["excluded"]}
    assert reasons == {".env": "credential_pattern", "logo.bin": "binary", "arena.db": "system_protected"}
    assert [f["recipient"] for f in pre["flows"]][0] == "Orchestrator"
    assert env.starts() == []                                     # no call during preflight
    assert env.app.store.list_delegations() == []


def test_preflight_rejects_bad_input(env):
    assert env.preflight(call_limit=2)[0] == 422
    assert env.preflight(call_limit=3.0)[0] == 422
    assert env.preflight(cwd=str(env.tmp / "missing"))[0] == 422
    status, out = env.preflight(cwd=str(env.tmp))               # contains the data root
    assert status == 422 and out["error"]["code"] == "DATA_ROOT_OVERLAP"
    assert env.preflight(pattern="parallel", pattern_params={"participants": 2, "rounds": 2})[0] == 422
    status, pre = env.preflight(pattern="parallel", call_limit=3)
    assert pre["known_minimum_calls"] == 4 and pre["call_limit_low"] is True
    status, pre = env.preflight(pattern="group_chat", call_limit=5)
    assert pre["known_minimum_calls"] == 8 and pre["pattern_params"] == {"participants": 3, "rounds": 2}


def test_create_needs_a_fresh_matching_preflight(env):
    _, pre = env.preflight()
    base = {"preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
            "call_limit": 6, "scarce_limit": 0}
    assert env.post("/api/delegate", dict(base, preflight_digest="sha256:0"))[0] == 409
    assert env.post("/api/delegate", dict(base, call_limit=7))[0] == 422
    (env.work / "README.md").write_text("# changed after preflight\n")
    status, out = env.post("/api/delegate", base)
    assert status == 409 and out["error"]["code"] == "SNAPSHOT_CHANGED"
    assert env.app.store.list_delegations() == [] and env.starts() == []


def test_unavailable_pattern_and_unverified_tool_create_nothing():
    e = make(tools=("claude", "codex"))
    try:
        status, pre = e.preflight(pattern="supervisor")
        body = {"preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
                "call_limit": 6, "scarce_limit": 0}
        status, out = e.post("/api/delegate", body)
        assert status == 422 and out["error"]["code"] == "PATTERN_UNAVAILABLE"
        roles = e.roles()
        roles["Subagents"][1].update(tool="antigravity", model="gemini-4-neon-high")
        status, pre = e.preflight(roles=roles)
        assert [u["reason"] for u in pre["unmet"]] == ["capability_unverified"]
        body.update(preflight_id=pre["preflight_id"], preflight_digest=pre["preflight_digest"])
        status, out = e.post("/api/delegate", body)
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED"
        # an idle Coordinator on an unverified tool does not block a P1 delegation
        roles = e.roles(Coordinator={"tool": "antigravity", "model": "gemini-4-neon-high",
                                     "effort": "high", "cost_class": "standard"})
        assert e.preflight(roles=roles)[1]["unmet"] == []
        assert e.app.store.list_delegations() == [] and e.starts() == []
    finally:
        e.close()


# ---------------------------------------------------------------- the main path
def test_three_tasks_run_only_after_approval_and_cost_five_calls(env):
    did = env.create()
    snap = env.wait(did, ["awaiting_approval"])
    assert [t["id"] for t in snap["plan"]["body"]["tasks"]] == ["T01", "T02", "T03"]
    assert snap["plan"]["estimate"]["base"] == 5 and snap["tasks"] == []
    time.sleep(0.3)
    assert [s["purpose"] for s in env.starts() if s["event"] == "start"] == ["plan"]   # nothing ran unapproved
    assert env.ledger(did)[:2] == (1, 0)

    stale = env.approve(snap, plan_digest="sha256:old")
    assert stale[0] == 409 and stale[1]["error"]["code"] == "PLAN_DIGEST_STALE"
    assert env.approve(snap, call_limit=9)[0] == 422
    assert env.approve(snap, expected_revision=snap["revision"] + 1)[0] == 409

    status, out = env.approve(snap)
    assert status == 200 and out["status"] == "running"
    done = env.wait(did, ["done", "failed", "needs_attention"])
    assert done["status"] == "done" and done["outcome"] == "complete"
    assert {t["id"]: (t["status"], t["verdict"]) for t in done["tasks"]} == {
        t: ("done", "not_reviewed") for t in ("T01", "T02", "T03")}
    used, reserved, started, open_rows = env.ledger(did)
    assert (used, reserved, open_rows) == (5, 0, 0) and started == used
    real = [s for s in env.starts() if s["event"] == "start"]
    assert len(real) == 5                                          # the CLI's own count equals the ledger
    assert [s["purpose"] for s in real][0] == "plan" and real[-1]["purpose"] == "synthesize"
    report = env.get("/api/delegate/%s/artifacts/%s" % (did, done["final_artifact_id"]))[1]
    assert "T03 (attempt 1)" in report["text"] and "Inputs: T01, T02" in report["text"]
    assert not list((env.tmp / "root" / "runs" / did / "view").rglob("*.env"))
    view = next((env.tmp / "root" / "runs" / did / "view").iterdir())
    assert sorted(p.name for p in view.iterdir()) == ["README.md", "src"]


def test_tasks_carry_the_label_from_their_own_team_snapshot(env):
    # slot ids are never reused, so after a slot is removed they differ from the visible numbers
    roles = env.roles()
    for slot, n in zip(roles["Subagents"], (2, 3, 4)):
        slot["slot_id"] = "slot-%d" % n
    did = env.create(roles=roles)
    env.approve(env.wait(did, ["awaiting_approval"]))
    done = env.wait(did, ["done", "failed", "needs_attention"])
    assert done["status"] == "done"
    assert {t["slot_id"]: t["slot_label"] for t in done["tasks"]} == {
        "slot-2": "Subagent 01", "slot-3": "Subagent 02", "slot-4": "Subagent 03"}


def test_double_click_approval_claims_once(env):
    did = env.create()
    snap = env.wait(did, ["awaiting_approval"])
    first = env.approve(snap)
    env.n -= 1                                                    # same Idempotency-Key again
    again = env.approve(snap)
    assert first[0] == again[0] == 200 and first[1]["revision"] == again[1]["revision"]
    env.n -= 1
    conflict = env.approve(snap, plan_digest="sha256:different")
    assert conflict[0] == 409 and conflict[1]["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    env.wait(did, ["done"])
    assert env.ledger(did)[0] == 5
    assert call(env.app, "POST", "/api/delegate/%s/cancel" % did, {}, token=env.token)[0] == 400  # no key


def test_two_slots_on_one_tool_run_together_without_crossing():
    e = make({"tasks": {"T01": {"sleep": 0.6}, "T02": {"sleep": 0.6}}})
    try:
        roles = e.roles()
        for slot in roles["Subagents"]:
            slot.update(tool="codex", model="gpt-x")
        did = e.create(roles=roles)
        e.approve(e.wait(did, ["awaiting_approval"]))
        e.wait(did, ["done"])
        log = [s for s in e.starts() if s["purpose"] == "execute"]
        span = {t: [s["t"] for s in log if s["task"] == t] for t in ("T01", "T02", "T03")}
        assert span["T01"][0] < span["T02"][1] and span["T02"][0] < span["T01"][1]      # overlapped
        assert span["T03"][0] >= max(span["T01"][1], span["T02"][1])                    # waited for both
        rows = e.app.store.conn.execute(
            "SELECT task_id, slot_id, tool, id FROM delegate_invocations WHERE delegation_id=? AND purpose='execute'",
            (did,)).fetchall()
        assert {r["task_id"]: r["slot_id"] for r in rows} == {"T01": "slot-1", "T02": "slot-2", "T03": "slot-3"}
        assert len({r["id"] for r in rows}) == 3 and {r["tool"] for r in rows} == {"codex"}
        for t in ("T01", "T02"):
            art = e.app.store.conn.execute(
                "SELECT a.summary FROM delegate_attempts a WHERE delegation_id=? AND task_id=?", (did, t)).fetchone()
            assert art["summary"].startswith(t + " finished")
    finally:
        e.close()


def test_same_slot_tasks_are_serial():
    e = make({"tasks": {"T01": {"sleep": 0.3}, "T02": {"sleep": 0.3}}})
    try:
        did = e.create(pattern="parallel", call_limit=6)
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        for t in plan["tasks"]:
            t["slot_id"] = "slot-1"
        plan["tasks"] = plan["tasks"][:2]
        status, snap = e.post("/api/delegate/%s/plan/preview" % did,
                              {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200 and snap["plan"]["version"] == 2 and len(snap["plan"]["body"]["tasks"]) == 2
        e.approve(snap)
        e.wait(did, ["done"])
        log = [s for s in e.starts() if s["purpose"] == "execute"]
        first_end = [s["t"] for s in log if s["task"] == "T01"][1]
        assert [s["t"] for s in log if s["task"] == "T02"][0] >= first_end
        assert e.ledger(did)[0] == 4
    finally:
        e.close()


# ---------------------------------------------------------------- plan errors and edits
BAD = {"schema_version": 3, "tasks": [{"id": "T01", "title": "x", "brief": "b", "depends_on": ["T01"],
                                       "slot_id": "slot-1", "requested_access": ["read_files"],
                                       "acceptance_criteria": ["c"], "deliverable": "d"}]}


def test_invalid_plan_is_repaired_at_most_once():
    e = make({"plans": [BAD]})
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        assert e.ledger(did)[0] == 2 and snap["plan"]["version"] == 1
        assert [s["purpose"] for s in e.starts() if s["event"] == "start"] == ["plan", "repair"]
    finally:
        e.close()
    e = make({"plans": [BAD, BAD]})
    try:
        did = e.create()
        snap = e.wait(did, ["failed"])
        assert snap["phase"] == "planning" and snap["error"]["code"] == "PLAN_INVALID"
        assert snap["plan"] is None and e.ledger(did)[:2] == (2, 0)
    finally:
        e.close()
    e = make({"plans": [BAD]})
    try:
        did = e.create(allow_repair=False)
        assert e.wait(did, ["failed"])["error"]["code"] == "PLAN_INVALID" and e.ledger(did)[0] == 1
    finally:
        e.close()
    e = make({"plans": [BAD]})
    try:
        did = e.create(call_limit=3, pattern="routing")       # 1 used + repair + synthesis hold = 3
        e.wait(did, ["awaiting_approval"])
        did = None
    finally:
        e.close()
    e = make({"plans": ["not json"]})
    try:
        did = e.create(allow_repair=False)
        assert e.wait(did, ["failed"])["error"]["code"] == "PLAN_INVALID"
    finally:
        e.close()


def test_pattern_shape_is_enforced_on_model_output_and_on_edits():
    fork = {"schema_version": 3, "tasks": [dict(BAD["tasks"][0], depends_on=[]),
                                           dict(BAD["tasks"][0], id="T02", depends_on=[]),
                                           dict(BAD["tasks"][0], id="T03", depends_on=["T01", "T02"])]}
    e = make({"plans": [fork, fork]})
    try:
        did = e.create(pattern="pipeline")
        snap = e.wait(did, ["failed"])
        assert snap["error"]["details"]["pattern_rule"] == "pipeline.single_chain"
    finally:
        e.close()
    e = make()
    try:
        did = e.create(pattern="pipeline")
        snap = e.wait(did, ["awaiting_approval"])
        plan = json.loads(json.dumps(snap["plan"]["body"]))
        plan["tasks"][2]["depends_on"] = ["T01", "T02"]
        url = "/api/delegate/%s/plan/preview" % did
        status, out = e.post(url, {"expected_revision": snap["revision"], "plan": plan})
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "pipeline.single_chain"
        after = e.get("/api/delegate/" + did)[1]
        assert after["plan"]["digest"] == snap["plan"]["digest"]              # draft kept
        status, relaxed = e.post(url, {"expected_revision": snap["revision"], "plan": plan, "pattern": "auto"})
        assert status == 200 and relaxed["effective_pattern"] == "auto" and relaxed["pattern"] == "pipeline"
        assert e.approve(snap)[0] == 409                                      # old digest no longer valid
        assert e.approve(relaxed)[0] == 200
        e.wait(did, ["done"])
        assert e.ledger(did)[0] == 5
    finally:
        e.close()


def test_budget_must_cover_the_base_path_and_raising_needs_a_preview(env):
    did = env.create(call_limit=4)
    snap = env.wait(did, ["awaiting_approval"])
    status, out = env.approve(snap)
    assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT" and out["error"]["details"]["shortfall"] == 1
    assert env.ledger(did)[0] == 1
    url = "/api/delegate/%s/plan/preview" % did
    assert env.post(url, {"expected_revision": snap["revision"], "plan": snap["plan"]["body"], "call_limit": 3})[0] == 422
    status, raised = env.post(url, {"expected_revision": snap["revision"], "plan": snap["plan"]["body"], "call_limit": 5})
    assert status == 200 and raised["budget"]["call_limit"] == 4 and raised["plan"]["limits"]["call_limit"] == 5
    assert env.approve(raised)[0] == 200
    done = env.wait(did, ["done"])
    assert done["budget"]["call_limit"] == 5 and done["budget"]["used"] == 5


# ---------------------------------------------------------------- failure, cancel, restart
def test_failed_task_blocks_only_its_downstream():
    e = make({"tasks": {"T01": {"fail": True}, "T02": {"sleep": 0.2}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        snap = e.wait(did, ["needs_attention"])
        state = {t["id"]: t for t in snap["tasks"]}
        assert state["T01"]["status"] == "failed" and state["T02"]["status"] == "done"
        assert state["T03"]["status"] == "blocked" and state["T03"]["blockers"] == [{"task": "T01", "cause": "failed"}]
        assert e.ledger(did)[:2] == (3, 0)                         # plan + two executions, no report
        assert snap["final_artifact_id"] is None
    finally:
        e.close()


def test_empty_output_is_a_failure():
    e = make({"tasks": {"T01": {"empty": True}}})
    try:
        did = e.create(pattern="routing", call_limit=3)
        e.approve(e.wait(did, ["awaiting_approval"]))
        snap = e.wait(did, ["needs_attention"])
        assert snap["tasks"][0]["status"] == "failed" and snap["tasks"][0]["reason"] == "empty_output"
    finally:
        e.close()


def test_cancel_reaps_before_the_terminal_state():
    e = make({"tasks": {"T01": {"sleep": 30}, "T02": {"sleep": 30}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        deadline = time.time() + 10
        while len([s for s in e.starts() if s["purpose"] == "execute"]) < 2 and time.time() < deadline:
            time.sleep(0.05)
        status, out = e.post("/api/delegate/%s/cancel" % did, {})
        assert status == 200 and out["status"] == "canceling"
        snap = e.wait(did, ["canceled"])
        assert snap["outcome"] is None and snap["intent"] is None
        assert {t["status"] for t in snap["tasks"]} == {"canceled"}
        used, reserved, started, open_rows = e.ledger(did)
        assert (used, reserved, open_rows) == (3, 0, 0)            # started calls stay counted
        assert e.post("/api/delegate/%s/cancel" % did, {})[0] == 200          # already there
        assert e.app.engine._active_count() == 0
        # Verify the real OS child processes are gone before terminal state
        for r in e.app.store.conn.execute(
                "SELECT process_identity_json FROM delegate_invocations WHERE delegation_id=?", (did,)):
            ident = json.loads(r[0] or "{}")
            if ident.get("pid"):
                import os
                try:
                    os.kill(ident["pid"], 0)
                    alive = True
                except ProcessLookupError:
                    alive = False
                assert not alive
    finally:
        e.close()


def test_rejecting_the_first_plan_cancels(env):
    did = env.create()
    snap = env.wait(did, ["awaiting_approval"])
    status, out = env.post("/api/delegate/%s/reject" % did, {"expected_revision": snap["revision"]})
    assert status == 200 and out["status"] == "canceled" and env.ledger(did)[0] == 1
    assert len([s for s in env.starts() if s["event"] == "start"]) == 1


def test_restart_keeps_approval_and_never_resends():
    e = make({"tasks": {"T01": {"sleep": 30}}})
    try:
        waiting = e.create()
        e.wait(waiting, ["awaiting_approval"])
        running = e.create(pattern="routing", call_limit=3)
        e.approve(e.wait(running, ["awaiting_approval"]))
        deadline = time.time() + 10
        while not [s for s in e.starts() if s["purpose"] == "execute"] and time.time() < deadline:
            time.sleep(0.05)
        count = len([s for s in e.starts() if s["event"] == "start"])
        e.restart()
        assert e.get("/api/delegate/" + waiting)[1]["status"] == "awaiting_approval"
        snap = e.get("/api/delegate/" + running)[1]
        assert snap["status"] == "interrupted" and snap["epoch"] == 2
        assert snap["tasks"][0]["status"] == "pending" and snap["budget"] == dict(snap["budget"], used=2, reserved=0)
        time.sleep(0.5)
        assert len([s for s in e.starts() if s["event"] == "start"]) == count           # nothing re-sent
        assert e.approve(e.get("/api/delegate/" + waiting)[1])[0] == 200                # approval survives
        deadline = time.time() + 10                      # the approved one now dispatches
        while len([s for s in e.starts() if s["event"] == "start"]) == count and time.time() < deadline:
            time.sleep(0.05)
        assert len([s for s in e.starts() if s["event"] == "start"]) > count
        e.post("/api/delegate/%s/cancel" % waiting, {})
        e.wait(waiting, ["canceled"])
    finally:
        e.close()


def test_calls_never_exceed_the_global_limit():
    e = make({"tasks": {"T%02d" % i: {"sleep": 0.4} for i in range(1, 4)}})
    try:
        ids = []
        for _ in range(3):
            did = e.create(pattern="parallel", call_limit=6)
            ids.append(did)
        for did in ids:
            e.approve(e.wait(did, ["awaiting_approval"]))
        peak = 0
        deadline = time.time() + 20
        while time.time() < deadline:
            with e.app.engine.lock:
                peak = max(peak, e.app.engine._active_count())
            if all(e.get("/api/delegate/" + d)[1]["status"] == "done" for d in ids):
                break
            time.sleep(0.02)
        assert 1 < peak <= 4
        assert all(e.ledger(d)[:2] == (5, 0) for d in ids)
        # Also verify actual process overlap from starts.log never exceeds 4
        events = []
        for s in e.starts():
            if s["event"] in ("start", "end"):
                events.append((s["t"], 1 if s["event"] == "start" else -1))
        events.sort(key=lambda x: (x[0], x[1]))
        cur = max_overlap = 0
        for _, delta in events:
            cur += delta
            max_overlap = max(max_overlap, cur)
        assert 1 < max_overlap <= 4
    finally:
        e.close()
