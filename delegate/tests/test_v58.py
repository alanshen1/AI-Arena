"""v5.8: transactions and scheduling keep their invariants when something
fails half-way (V167-V176). Scripted stand-in CLI only; no model is called.
"""
import sqlite3

import pytest

from delegate import arena_delegate
from delegate.delegate_runner import Launch
from delegate.tests.helpers import make, run_to, set_rule, task, url, wait_for
from delegate.tests.test_p1_rest import probe_env


def call_rows(e, did, tid):
    return [dict(r) for r in e.app.store.conn.execute(
        "SELECT state, launch_state, error_json FROM delegate_invocations WHERE delegation_id=? AND task_id=? "
        "ORDER BY attempt", (did, tid)).fetchall()]


def once(fn, when=lambda *a, **k: True, exc=OSError("injected")):
    """Wrap ``fn`` so that its first matching call raises and every later one runs."""
    state = {"armed": False, "fired": 0}

    def wrapped(*a, **k):
        if state["armed"] and not state["fired"] and when(*a, **k):
            state["fired"] += 1
            raise exc
        return fn(*a, **k)
    wrapped.state = state
    return wrapped


# ---------------------------------------------------------------- M58-001 (V167)
def test_a_failed_commit_is_rolled_back_and_the_engine_keeps_working():
    e = make()
    try:
        did = e.create()
        e.wait(did, ["awaiting_approval"])
        eng = e.app.engine
        with pytest.raises(sqlite3.IntegrityError):
            with eng.tx() as c:                 # a deferred foreign key is only checked at COMMIT
                c.execute("UPDATE delegations SET final_artifact_id='Amissing' WHERE id=?", (did,))
        assert not eng.conn.in_transaction and eng._tx_depth == 0
        with eng.tx():
            pass
        assert eng.conn.execute("SELECT final_artifact_id FROM delegations WHERE id=?", (did,)).fetchone()[0] is None
        status, snap = e.get(url(did))
        assert status == 200 and snap["status"] == "awaiting_approval"
        assert e.approve(snap)[0] == 200 and e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


# ---------------------------------------------------------------- M58-002 (V168)
def test_a_creation_whose_receipt_cannot_be_stored_leaves_nothing_and_can_be_sent_again():
    e = make()
    try:
        status, pre = e.preflight()
        assert status == 200
        body = {"preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
                "call_limit": pre["call_limit"], "scarce_limit": pre["scarce_limit"]}
        eng, runs = e.app.engine, e.tmp / "root" / "runs"
        with eng.lock:
            eng.conn.execute("CREATE TEMP TRIGGER refuse_receipt BEFORE INSERT ON delegate_commands "
                             "WHEN NEW.action='create' BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with pytest.raises(sqlite3.IntegrityError):
            eng.create_delegation("local", "same-key", dict(body))
        with eng.lock:
            eng.conn.execute("DROP TRIGGER refuse_receipt")
        assert eng.conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0] == 0
        assert not runs.exists() or list(runs.iterdir()) == []         # no orphaned view
        status, out = eng.create_delegation("local", "same-key", dict(body))   # the preflight is still good
        assert status == 202
        assert [p.name for p in runs.iterdir()] == [out["id"]]
        assert eng.create_delegation("local", "same-key", dict(body)) == (status, out)   # replay, no second run_dir
        assert [p.name for p in runs.iterdir()] == [out["id"]]
        assert e.post("/api/delegate", body)[1]["error"]["code"] == "PREFLIGHT_STALE"   # single use once committed
    finally:
        e.close()


# ---------------------------------------------------------------- M58-003 (V169)
def test_a_claim_refused_at_the_last_moment_leaves_the_task_waiting_without_an_attempt():
    e = make({"tasks": {"T02": {"sleep": 0.5}}})
    try:
        eng = e.app.engine
        real, refused = eng._claim, []

        def claim(did, role, purpose, **kw):
            if purpose == "execute" and kw.get("task_id") == "T01" and not refused:
                refused.append(1)               # as if the tool's capability stopped matching in between
                return None
            return real(did, role, purpose, **kw)

        eng._claim = claim
        did, done = run_to(e, ["done", "needs_attention"])
        assert refused and done["status"] == "done", done.get("reason")
        assert task(done, "T01")["attempt"] == 1                       # the refused claim used no attempt number
        attempts = e.app.store.conn.execute("SELECT attempt, state FROM delegate_attempts WHERE delegation_id=? "
                                            "AND task_id='T01'", (did,)).fetchall()
        assert [tuple(a) for a in attempts] == [(1, "succeeded")]
        assert [r["state"] for r in call_rows(e, did, "T01")] == ["succeeded"]
        assert e.ledger(did)[:2] == (5, 0)
    finally:
        e.close()


# ---------------------------------------------------------------- M58-004 (V170, V171)
def test_a_call_whose_directory_cannot_be_made_fails_at_once_and_gives_its_reservation_back(monkeypatch):
    e = make()
    try:
        fail = once(arena_delegate.make_call_dir)
        monkeypatch.setattr(arena_delegate, "make_call_dir", fail)
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        fail.state["armed"] = True
        e.approve(snap)
        snap = e.wait(did, ["needs_attention"])          # no restart, no recover()
        failed = [t for t in snap["tasks"] if t["status"] == "failed"]
        assert fail.state["fired"] == 1 and len(failed) == 1 and failed[0]["reason"] == "prepare_failed"
        rows = call_rows(e, did, failed[0]["id"])
        assert [(r["state"], r["launch_state"]) for r in rows] == [("canceled", "not_started")]
        used, reserved, started, open_rows = e.ledger(did)
        assert (reserved, open_rows) == (0, 0) and used == started
        assert e.post(url(did, "/task/%s/retry" % failed[0]["id"]),
                      {"expected_revision": snap["revision"], "attempt": 1})[0] == 200
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


def test_a_launchpad_that_cannot_be_started_fails_the_call_without_counting_it(monkeypatch):
    e = make()
    try:
        fail = once(Launch.start)
        monkeypatch.setattr(Launch, "start", fail)
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        before = e.ledger(did)[0]
        fail.state["armed"] = True
        e.approve(snap)
        snap = e.wait(did, ["needs_attention"])
        failed = [t for t in snap["tasks"] if t["status"] == "failed"]
        assert fail.state["fired"] == 1 and len(failed) == 1 and failed[0]["reason"] == "launch_failed"
        rows = call_rows(e, did, failed[0]["id"])
        assert [(r["state"], r["launch_state"]) for r in rows] == [("canceled", "not_started")]
        used, reserved, started, open_rows = e.ledger(did)
        assert (reserved, open_rows) == (0, 0) and used == started == before + 1    # only the other started task
        calls_dir = e.tmp / "root" / "runs" / did / "calls"
        assert not any((d / "home" / ".credentials").exists() for d in calls_dir.iterdir())
    finally:
        e.close()


# ---------------------------------------------------------------- M58-005 (V172)
def test_a_result_that_cannot_be_stored_ends_its_call_and_frees_the_slot():
    e = make()
    try:
        eng = e.app.engine
        fail = once(eng._artifact, when=lambda did, inv_id, kind, text: kind == "result")
        eng._artifact = fail
        fail.state["armed"] = True
        did, snap = run_to(e, ["needs_attention"])
        failed = [t for t in snap["tasks"] if t["status"] == "failed"]
        assert fail.state["fired"] == 1 and len(failed) == 1 and failed[0]["reason"] == "internal_error"
        rows = call_rows(e, did, failed[0]["id"])
        assert [(r["state"], r["launch_state"]) for r in rows] == [("failed", "started")]
        assert '"internal_error"' in rows[0]["error_json"]
        assert e.ledger(did)[1] == 0 and eng._active_count(did) == 0 and failed[0]["id"] not in eng.launches
        assert e.post(url(did, "/task/%s/retry" % failed[0]["id"]),
                      {"expected_revision": snap["revision"], "attempt": 1})[0] == 200
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


# ---------------------------------------------------------------- M58-006 (V173, V174)
def scarce_opus(e):
    roles = e.roles()
    for r in roles["Subagents"] + [roles["Coordinator"]]:
        r["cost_class"] = "scarce"              # every claude/opus role
    return roles


def test_synthesizer_cannot_be_moved_to_a_scarce_model_the_budget_can_no_longer_pay_for():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did = e.create(roles=scarce_opus(e), pattern="routing", call_limit=5, scarce_limit=1)
        e.approve(e.wait(did, ["awaiting_approval"]))
        snap = e.wait(did, ["needs_attention"])                        # T01 started and used the one scarce call
        assert snap["budget"]["scarce_used"] == 1 and "rebind" in snap["allowed_actions"]
        move = {"role": "Synthesizer", "binding": {"tool": "claude", "model": "opus"}}
        status, out = e.post(url(did, "/rebind"), dict(move, expected_revision=snap["revision"]))
        assert status == 422 and out["error"]["code"] == "SCARCE_BUDGET_INSUFFICIENT", out
        status, snap = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "scarce_limit": 2})
        assert status == 200
        status, out = e.post(url(did, "/rebind"), dict(move, expected_revision=snap["revision"]))
        assert status == 200 and [r["cost_class"] for r in out["roles"] if r["path"] == "Synthesizer"] == ["scarce"]
    finally:
        e.close()


def test_a_synthesis_the_budget_refuses_is_reported_and_a_raise_continues_it():
    e = make()
    try:
        eng = e.app.engine
        real, refuse = eng._can_claim, [True]
        eng._can_claim = lambda row, snapshot, purpose, cost: (
            "scarce_budget" if purpose == "synthesize" and refuse[0] else real(row, snapshot, purpose, cost))
        did, snap = run_to(e, ["needs_attention", "done"])
        assert snap["status"] == "needs_attention" and snap["reason"] == "budget" and snap["phase"] == "synthesis"
        assert "budget" in snap["allowed_actions"] and eng._active_count(did) == 0
        refuse[0] = False
        status, out = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 7})
        assert status == 200 and out["status"] == "synthesizing" and out["reason"] is None
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and e.ledger(did)[:2] == (5, 0)
    finally:
        e.close()


# ---------------------------------------------------------------- M58-007 (V175)
def synthesizer_loses_its_capability(e):
    """Run to the point where every task is done and the Synthesizer's tool is no longer verified."""
    e.post("/api/delegate/probes", {"tool": "codex", "access": "text_only", "model": "gpt-x",
                                    "purpose": "admit", "confirm": True})
    wait_for(lambda: e.preflight()[1]["unmet"] == [])
    did = e.create()
    snap = e.wait(did, ["awaiting_approval"])
    e.app.engine.mark_capability_stale("codex", "text_only", "gpt-x")
    assert e.approve(snap)[0] == 200
    stuck = e.wait(did, ["needs_attention"])
    assert stuck["reason"] == "capability" and stuck["phase"] == "synthesis"
    assert all(t["status"] == "done" for t in stuck["tasks"])
    return did, stuck


def test_a_synthesis_waiting_on_capability_offers_resume_and_resumes_after_reverification():
    e = probe_env()
    try:
        did, stuck = synthesizer_loses_its_capability(e)
        assert "resume" in stuck["allowed_actions"] and "rebind" in stuck["allowed_actions"]
        status, out = e.post(url(did, "/resume"), {"expected_revision": stuck["revision"]})
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED"      # not verified yet
        e.post("/api/delegate/probes", {"tool": "codex", "access": "text_only", "model": "gpt-x",
                                        "purpose": "re-admit", "confirm": True})
        wait_for(lambda: e.app.engine.has_access(e.adapters["codex"], "text_only", "gpt-x"))
        status, out = e.post(url(did, "/resume"), {"expected_revision": stuck["revision"]})
        assert status == 200 and out["status"] == "synthesizing" and out["epoch"] == 1
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


def test_a_synthesis_waiting_on_capability_continues_once_the_synthesizer_is_rebound():
    e = probe_env()
    try:
        did, stuck = synthesizer_loses_its_capability(e)
        status, out = e.post(url(did, "/rebind"), {"expected_revision": stuck["revision"], "role": "Synthesizer",
                                                    "binding": {"tool": "claude", "model": "opus"}})
        assert status == 200 and out["status"] == "synthesizing", out
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete"
        last = e.app.store.conn.execute("SELECT tool, requested_model FROM delegate_invocations WHERE "
                                        "delegation_id=? AND purpose='synthesize'", (did,)).fetchall()
        assert [tuple(r) for r in last] == [("claude", "opus")]
    finally:
        e.close()


# ---------------------------------------------------------------- M58-008 (V176)
def test_a_retry_the_budget_cannot_pay_for_is_refused_and_changes_nothing():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        did = e.create(call_limit=5)
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        plan["tasks"][2]["depends_on"] = ["T01"]                       # T03 does not wait for the failing T02
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200
        e.approve(snap)
        snap = e.wait(did, ["needs_attention"])                        # plan, T01, T02 and T03 started: 4 of 5
        assert snap["reason"] == "task_failed" and snap["budget"]["used"] == 4
        assert task(snap, "T02")["allowed_actions"] == ["retry"]
        set_rule(e, "T02", {})
        seq = lambda: e.app.store.conn.execute("SELECT last_seq FROM delegations WHERE id=?", (did,)).fetchone()[0]
        before = seq()
        retry = lambda rev: e.post(url(did, "/task/T02/retry"), {"expected_revision": rev, "attempt": 1})
        status, out = retry(snap["revision"])                          # a 5th call would leave none for synthesis
        assert status == 422 and out["error"]["code"] == "BUDGET_INSUFFICIENT", out
        after = e.get(url(did))[1]
        assert (after["status"], after["revision"], after["reason"]) == (
            "needs_attention", snap["revision"], "task_failed")
        assert task(after, "T02")["status"] == "failed" and seq() == before
        status, snap = e.post(url(did, "/budget"), {"expected_revision": snap["revision"], "call_limit": 6})
        assert status == 200 and snap["status"] == "needs_attention"
        status, out = retry(snap["revision"])
        assert status == 200 and out["retry"]["expected_calls"] == 1
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and e.ledger(did)[:2] == (6, 0)
    finally:
        e.close()


# ---------------------------------------------------------------- M58-009 (V177)
def test_a_dry_run_of_the_scheduler_writes_nothing():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did, snap = run_to(e, ["needs_attention"])                     # T03 is blocked behind the failed T01
        assert task(snap, "T03")["status"] == "blocked"
        eng, conn = e.app.engine, e.app.store.conn
        with eng.tx() as c:                                            # stored state the recompute would correct
            c.execute("UPDATE delegate_tasks SET status='pending', blockers_json='[]', reason='slot' "
                      "WHERE delegation_id=? AND id='T03'", (did,))
        state = lambda: ([tuple(r) for r in conn.execute(
            "SELECT id, status, blockers_json, reason FROM delegate_tasks WHERE delegation_id=? ORDER BY idx",
            (did,)).fetchall()], tuple(conn.execute(
                "SELECT last_seq, revision, status, reason FROM delegations WHERE id=?", (did,)).fetchone()))
        before = state()
        with eng.tx():
            assert eng._schedule(did, dry_check=True) == []
        assert state() == before
    finally:
        e.close()
