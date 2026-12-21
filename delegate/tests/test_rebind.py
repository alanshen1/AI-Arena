"""Changing a role's tool and model on an approved delegation: the slot's
account runs out of quota mid-run and the user moves it to another tool.
Scripted stand-in CLI only.
"""
import json

from delegate.tests.helpers import make, run_to, set_rule, task, url, wait_executing

CLAUDE = {"tool": "claude", "model": "opus"}


def codex_slot2(e):
    roles = e.roles()
    roles["Subagents"][1].update(tool="codex", model="gpt-x")
    return roles


def role(snap, path):
    return next(r for r in snap["roles"] if r["path"] == path)


def bindings(snap):
    return [(r["path"], r["tool"], r["model"], r["effort"], r["cost_class"]) for r in snap["roles"]]


def calls(e, did, tid):
    return [(r["attempt"], r["tool"], r["requested_model"], r["state"]) for r in e.app.store.conn.execute(
        "SELECT attempt, tool, requested_model, state FROM delegate_invocations WHERE delegation_id=? "
        "AND task_id=? ORDER BY attempt", (did, tid)).fetchall()]


def test_retry_with_binding_moves_the_slot_to_another_tool():
    e = make({"fail_tools": {"codex": ["execute"]}})
    try:
        saved = e.get("/api/delegate/config")[1]
        did, snap = run_to(e, ["needs_attention"], roles=codex_slot2(e), call_limit=8)
        assert task(snap, "T02")["status"] == "failed" and task(snap, "T03")["status"] == "blocked"
        assert role(snap, "Subagents[1]")["tool"] == "codex" and "rebind" in snap["allowed_actions"]
        # a plain retry stays on the tool the delegation was approved with
        assert e.post(url(did, "/task/T02/retry"), {"expected_revision": snap["revision"], "attempt": 1})[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert calls(e, did, "T02") == [(1, "codex", "gpt-x", "failed"), (2, "codex", "gpt-x", "failed")]
        status, out = e.post(url(did, "/task/T02/retry"),
                             {"expected_revision": snap["revision"], "attempt": 2, "binding": CLAUDE})
        assert status == 200 and out["status"] == "running"
        assert role(out, "Subagents[1]")["tool"] == "claude" and role(out, "Subagents[1]")["model"] == "opus"
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and task(done, "T03")["status"] == "done"
        assert calls(e, did, "T02")[2] == (3, "claude", "opus", "succeeded")      # history keeps what each call used
        last, events = e.app.engine.events_after(did, 0)
        moved = [json.loads(x["payload_json"]) for x in events if x["kind"] == "role_rebound"]
        assert len(moved) == 1 and moved[0]["slot_id"] == "slot-2"
        assert moved[0]["from"]["tool"] == "codex" and moved[0]["to"]["tool"] == "claude"
        assert e.get("/api/delegate/config")[1]["roles"] == saved["roles"]         # the saved team is untouched
        shown = [x for x in e.get(url(did, "/trace"))[1]["events"] if x["kind"] == "role_rebound"]
        assert shown[0]["data"]["to"] == {"tool": "claude", "model": "opus", "effort": "default",
                                          "cost_class": "standard"}            # the run log can name the change
    finally:
        e.close()


def test_refused_binding_leaves_the_task_and_roles_untouched():
    e = make({"tasks": {"T02": {"fail": True}}})
    try:
        did, snap = run_to(e, ["needs_attention"], call_limit=8)
        body = {"expected_revision": snap["revision"], "attempt": 1}
        status, out = e.post(url(did, "/task/T02/retry"), dict(body, binding={"tool": "grok", "model": "g1"}))
        assert status == 422 and out["error"]["code"] == "CAPABILITY_UNVERIFIED"   # no adapter for grok here
        status, out = e.post(url(did, "/task/T02/retry"), dict(body, binding={"tool": "nope"}))
        assert status == 422 and out["error"]["code"] == "PLAN_INVALID"
        status, out = e.post(url(did, "/task/T02/retry"), dict(body, binding={"tool": "codex", "extra": "x"}))
        assert status == 422
        after = e.get(url(did))[1]
        assert after["revision"] == snap["revision"] and bindings(after) == bindings(snap)
        assert task(after, "T02")["status"] == "failed" and task(after, "T02")["attempt"] == 1
        assert after["budget"]["used"] == snap["budget"]["used"]
    finally:
        e.close()


def test_rebind_is_refused_before_approval_and_while_the_role_is_in_flight():
    e = make({"tasks": {"T01": {"sleep": 1.5}}})
    try:
        did = e.create(call_limit=8)
        snap = e.wait(did, ["awaiting_approval"])
        body = {"role": "Subagents", "slot_id": "slot-1", "binding": {"tool": "codex", "model": "gpt-x"}}
        assert "rebind" not in snap["allowed_actions"]
        assert e.post(url(did, "/rebind"), dict(body, expected_revision=snap["revision"]))[0] == 409
        e.approve(snap)
        wait_executing(e, 1)
        snap = e.get(url(did))[1]
        assert role(snap, "Subagents[0]")["allowed_actions"] == []                 # T01 is running on slot-1
        status, out = e.post(url(did, "/rebind"), dict(body, expected_revision=snap["revision"]))
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED"
        status, out = e.post(url(did, "/rebind"), {"expected_revision": snap["revision"], "role": "Orchestrator",
                                                   "binding": {"tool": "codex", "model": "gpt-x"}})
        assert status == 422
        assert bindings(e.wait(did, ["done"])) == bindings(snap)
    finally:
        e.close()


def test_rebind_synthesizer_ahead_of_synthesis():
    e = make({"fail_tools": {"codex": ["synthesize"]}, "tasks": {"T01": {"sleep": 0.6}}})
    try:
        did = e.create(call_limit=8)
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_executing(e, 1)
        snap = e.get(url(did))[1]
        assert role(snap, "Synthesizer")["tool"] == "codex" and role(snap, "Synthesizer")["allowed_actions"] == ["rebind"]
        status, out = e.post(url(did, "/rebind"), {"expected_revision": snap["revision"], "role": "Synthesizer",
                                                   "binding": CLAUDE})
        assert status == 200 and out["revision"] == snap["revision"] + 1
        assert e.post(url(did, "/rebind"), {"expected_revision": out["revision"], "role": "Synthesizer",
                                            "binding": CLAUDE})[0] == 422          # nothing to change
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete"
        assert [s["tool"] for s in e.starts() if s["purpose"] == "synthesize" and s["event"] == "start"] == ["claude"]
    finally:
        e.close()


def test_retry_synthesis_with_binding_recovers_a_failed_synthesis():
    e = make({"fail_tools": {"codex": ["synthesize"]}})
    try:
        did, snap = run_to(e, ["failed"], call_limit=8)
        assert snap["phase"] == "synthesis" and "rebind" in snap["allowed_actions"]
        status, out = e.post(url(did, "/retry-synthesis"), {
            "expected_revision": snap["revision"], "frozen_inputs_digest": snap["frozen_inputs_digest"],
            "binding": CLAUDE})
        assert status == 200, out
        done = e.wait(did, ["done"])
        assert done["outcome"] == "complete" and role(done, "Synthesizer")["tool"] == "claude"
        assert done["roles"][-1]["allowed_actions"] == [] and "rebind" not in done["allowed_actions"]
    finally:
        e.close()


def test_rebind_restarts_a_task_waiting_on_capability():
    e = make({"tasks": {"T01": {"sleep": 0.6}}}, tools=("claude", "codex", "antigravity"))
    try:
        did = e.create(call_limit=8, roles=codex_slot2(e))
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        plan["tasks"][1]["depends_on"] = ["T01"]               # T02 (codex slot) waits for T01
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200
        e.approve(snap)
        wait_executing(e, 1)
        e.app.engine.mark_capability_stale("codex", "read_files", "gpt-x")
        snap = e.wait(did, ["needs_attention"])
        assert snap["reason"] == "capability" and task(snap, "T02")["wait"] == "capability"
        status, out = e.post(url(did, "/rebind"), {"expected_revision": snap["revision"], "role": "Subagents",
                                                   "slot_id": "slot-2", "binding": CLAUDE})
        assert status == 200 and out["status"] == "running"
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()
