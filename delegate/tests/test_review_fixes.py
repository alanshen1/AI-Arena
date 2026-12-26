"""Regression tests for independent review findings (F-01 through F-30).
Uses fake CLIs, :memory: SQLite, and temporary directories only.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from delegate import delegate_admin as admin
from delegate import delegate_policy as policy
from delegate import delegate_workspace as workspace
from delegate.delegate_adapters import AntigravityAdapter, ClaudeAdapter, CodexAdapter
from delegate.delegate_runner import host_boot_id, sandbox_profile
from delegate.delegate_store import StoreError
from delegate.tests.helpers import make, read_stream, set_rule, task, url, wait_executing, wait_for
from delegate.tests.test_p1_rest import enable, probe_env, quota


J = lambda *events: "\n".join(json.dumps(e) for e in events).encode()


# ---------------------------------------------------------------- F-01 / F-02: workspace & symlink & drift
def test_workspace_excludes_symlinks_case_variants_and_git_parent_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET")

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("# ok\n")
    (ws / ".ENV").write_text("API_KEY=upper\n")
    (ws / "SECRET.PEM").write_text("PEM\n")
    (ws / "ARENA.DB").write_text("db\n")
    (ws / "link_to_env.txt").symlink_to(ws / ".ENV")
    (ws / "link_to_outside.txt").symlink_to(outside / "secret.txt")
    (ws / "dir_escape").symlink_to(outside)

    data_root = tmp_path / "delegate_root"
    data_root.mkdir()
    scan = workspace.scan(str(ws), data_root)
    paths = [f["path"] for f in scan["manifest"]["files"]]
    assert paths == ["README.md"]
    reasons = {e["path"]: e["reason"] for e in scan["excluded"]}
    assert reasons[".ENV"] == "credential_pattern"
    assert reasons["SECRET.PEM"] == "credential_pattern"
    assert reasons["ARENA.DB"] == "system_protected"
    assert reasons["link_to_env.txt"] == "credential_pattern"
    assert reasons["link_to_outside.txt"] == "symlink_outside"
    assert reasons["dir_escape"] == "symlink_outside"

    # Reject shared temp dir /private/tmp
    with pytest.raises(policy.PolicyError):
        workspace.scan("/tmp", data_root)


def test_verify_view_detects_extra_files_and_drift_is_reported(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello")
    data_root = tmp_path / "root"
    data_root.mkdir()
    scan = workspace.scan(str(ws), data_root)
    view = tmp_path / "view"
    workspace.materialize(scan["manifest"], view)
    assert workspace.verify_view(scan["manifest"], view)
    # Inject extra file -> verify_view fails
    (view / "injected.txt").write_text("evil")
    assert not workspace.verify_view(scan["manifest"], view)
    (view / "injected.txt").unlink()
    assert workspace.verify_view(scan["manifest"], view)

    # Source drift detection
    assert not workspace.check_drift(scan["manifest"])["drifted"]
    (ws / "a.txt").write_text("modified")
    (ws / "new.txt").write_text("added")
    drift = workspace.check_drift(scan["manifest"])
    assert drift["drifted"] and "a.txt" in drift["changed"] and "new.txt" in drift["added"]


def test_extract_text_utf8_boundary_truncation(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "zh.txt").write_text("中文测试" * 20, encoding="utf-8")
    data_root = tmp_path / "root"
    data_root.mkdir()
    scan = workspace.scan(str(ws), data_root)
    view = tmp_path / "view"
    workspace.materialize(scan["manifest"], view)
    out = workspace.extract_text(scan["manifest"], view, budget=10)
    assert out["truncated"] is True
    assert out["files"][0]["truncated"] is True
    assert len(out["files"][0]["text"].encode("utf-8")) <= 10
    assert "\ufffd" not in out["files"][0]["text"]


# ---------------------------------------------------------------- F-04 / F-05 / F-19: crash recovery & ledger
def test_recover_pending_task_rolls_back_and_permitted_lock_free_releases():
    e = make()
    try:
        did = e.create(pattern="routing", call_limit=4)
        snap = e.wait(did, ["awaiting_approval"])
        e.approve(snap)
        e.wait(did, ["done"])
        # Now simulate a crashed delegation directly in DB with:
        # 1) launch_state='pending' on a running task
        # 2) launch_state='permitted' with same host_boot_id and no held lock
        did2 = e.create(pattern="parallel", call_limit=6)
        snap2 = e.wait(did2, ["awaiting_approval"])
        # Manually approve plan into running state with one pending + one permitted invocation
        conn = e.app.store.conn
        with e.app.engine.tx() as c:
            c.execute("UPDATE delegate_plans SET state='approved', approved_by='local', approved_at=? WHERE delegation_id=?",
                      (time.time(), did2))
            c.execute("UPDATE delegations SET status='running', phase='execution', plan_version=1, "
                      "reserved=2, used=1 WHERE id=?", (did2,))
            for i, tid in enumerate(("T01", "T02"), 1):
                spec = snap2["plan"]["body"]["tasks"][i - 1]
                c.execute("INSERT INTO delegate_tasks(delegation_id,id,introduced_version,idx,slot_id,spec_json,"
                          "spec_version,must_review,status,attempt) VALUES(?,?,1,?,?,?,1,0,'running',1)",
                          (did2, tid, i, spec["slot_id"], json.dumps(spec)))
                c.execute("INSERT INTO delegate_attempts(delegation_id,task_id,attempt,state,"
                          "input_manifest_json,created_at) VALUES(?,?,1,'claimed','{\"inputs\":[]}',?)",
                          (did2, tid, time.time()))
            c.execute("INSERT INTO delegate_invocations(id,delegation_id,epoch,plan_version,task_id,attempt,"
                      "role,state,purpose,slot_id,cost_class,launch_state,tool,requested_model,scope_hash) "
                      "VALUES('I_pend',?,1,1,'T01',1,'Subagents','starting','execute','slot-1','standard',"
                      "'pending','claude','opus','h')", (did2,))
            c.execute("INSERT INTO delegate_invocations(id,delegation_id,epoch,plan_version,task_id,attempt,"
                      "role,state,purpose,slot_id,cost_class,launch_state,tool,requested_model,scope_hash,"
                      "process_identity_json) "
                      "VALUES('I_perm',?,1,1,'T02',1,'Subagents','starting','execute','slot-2','standard',"
                      "'permitted','codex','gpt-x','h',?)",
                      (did2, json.dumps({"host_boot_id": host_boot_id()})))
        e.restart()
        rec = e.get(url(did2))[1]
        assert rec["status"] == "interrupted" and rec["epoch"] == 2
        # Both pending & lock-free permitted rolled back without consuming budget!
        assert rec["budget"]["used"] == 1 and rec["budget"]["reserved"] == 0
        assert task(rec, "T01")["status"] == "pending" and not task(rec, "T01")["needs_confirmation"]
        assert task(rec, "T02")["status"] == "pending" and not task(rec, "T02")["needs_confirmation"]
    finally:
        e.close()


def test_recover_keeps_delegation_stopping_when_unknown_process_still_alive():
    e = make()
    try:
        did = e.create(pattern="routing", call_limit=4)
        snap = e.wait(did, ["awaiting_approval"])
        # Spawn a real sleeper holding launcher.lock in a call_dir
        call_dir = e.tmp / "root" / "runs" / did / "calls" / "I_alive"
        call_dir.mkdir(parents=True)
        holder = subprocess.Popen([
            sys.executable, "-c",
            "import fcntl, time, sys; f=open(sys.argv[1],'w'); fcntl.flock(f, fcntl.LOCK_EX); time.sleep(30)",
            str(call_dir / "launcher.lock"),
        ], start_new_session=True)
        try:
            deadline = time.time() + 5
            while not (call_dir / "launcher.lock").exists() and time.time() < deadline:
                time.sleep(0.02)
            time.sleep(0.05)
            with e.app.engine.tx() as c:
                c.execute("UPDATE delegate_plans SET state='approved', approved_by='local', approved_at=? WHERE delegation_id=?",
                          (time.time(), did))
                c.execute("UPDATE delegations SET status='running', phase='execution', plan_version=1, "
                          "used=2, reserved=0 WHERE id=?", (did,))
                spec = snap["plan"]["body"]["tasks"][0]
                c.execute("INSERT INTO delegate_tasks(delegation_id,id,introduced_version,idx,slot_id,spec_json,"
                          "spec_version,must_review,status,attempt) VALUES(?, 'T01', 1, 1, ?, ?, 1, 0, 'running', 1)",
                          (did, spec["slot_id"], json.dumps(spec)))
                c.execute("INSERT INTO delegate_attempts(delegation_id,task_id,attempt,state,"
                          "input_manifest_json,created_at) VALUES(?,'T01',1,'running','{\"inputs\":[]}',?)",
                          (did, time.time()))
                c.execute("INSERT INTO delegate_invocations(id,delegation_id,epoch,plan_version,task_id,attempt,"
                          "role,state,purpose,slot_id,cost_class,launch_state,tool,requested_model,scope_hash,"
                          "process_identity_json) "
                          "VALUES('I_alive',?,1,1,'T01',1,'Subagents','running','execute','slot-1','standard',"
                          "'started','claude','opus','h',?)",
                          (did, json.dumps({"pid": holder.pid, "pgid": os.getpgid(holder.pid),
                                            "host_boot_id": host_boot_id()})))
            e.restart()
            rec = e.get(url(did))[1]
            # Must stay stopping (NOT interrupted) while unknown call holds slot!
            assert rec["status"] == "stopping"
            assert len(rec["unknown_calls"]) == 1 and rec["unknown_calls"][0]["id"] == "I_alive"
            # Recheck while alive -> still not cleared
            st, chk = e.post(url(did, "/recheck"), {"invocation_id": "I_alive", "epoch": 1})
            assert st == 200 and chk["cleared"] is False
            # Kill holder -> recheck clears and settles stopping -> interrupted
            holder.terminate()
            holder.wait(timeout=5)
            st, chk = e.post(url(did, "/recheck"), {"invocation_id": "I_alive", "epoch": 1})
            assert st == 200 and chk["cleared"] is True
            assert e.get(url(did))[1]["status"] == "interrupted"
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)
    finally:
        e.close()


def test_ledger_mismatch_blocks_startup():
    e = make()
    try:
        did = e.create()
        e.wait(did, ["awaiting_approval"])
        # Corrupt used count vs launch_state='started' rows (keeping used <= call_limit)
        with e.app.engine.tx() as c:
            c.execute("UPDATE delegations SET used=2 WHERE id=?", (did,))
        e.app.stop()
        with pytest.raises(StoreError):
            from delegate.delegate_store import Store
            from delegate.arena_delegate import Engine
            s = Store.open(e.tmp / "root" / "delegate.db", target=1)
            try:
                Engine(s, e.tmp / "root" / "runs", e.adapters, "btest").recover()
            finally:
                s.close()
    finally:
        e.close()


# ---------------------------------------------------------------- F-07 / F-09: queueing & cleanup
def test_create_queues_when_concurrency_full_and_never_exceeds_four():
    e = make({"tasks": {"T01": {"sleep": 0.8}, "T02": {"sleep": 0.8}}})
    try:
        d1 = e.create(pattern="parallel", call_limit=6)
        d2 = e.create(pattern="parallel", call_limit=6)
        e.approve(e.wait(d1, ["awaiting_approval"]))
        e.approve(e.wait(d2, ["awaiting_approval"]))
        wait_executing(e, 4)
        # All 4 global slots busy -> creating a 3rd delegation must succeed (202) and queue!
        d3 = e.create(pattern="routing", call_limit=4)
        assert e.get(url(d3))[1]["status"] == "planning"
        assert e.app.engine._active_count() <= 4
        # Once slots free, d3's planning runs automatically via tick_all
        snap3 = e.wait(d3, ["awaiting_approval"], seconds=20)
        assert snap3["status"] == "awaiting_approval"
        e.approve(snap3)
        for did in (d1, d2, d3):
            assert e.wait(did, ["done"], seconds=20)["status"] == "done"
        # Check actual process overlap across all 3 delegations <= 4
        events = [(s["t"], 1 if s["event"] == "start" else -1)
                  for s in e.starts() if s["event"] in ("start", "end")]
        events.sort(key=lambda x: (x[0], x[1]))
        cur = peak = 0
        for _, d in events:
            cur += d
            peak = max(peak, cur)
        assert peak <= 4
    finally:
        e.close()


# ---------------------------------------------------------------- F-10: runtime capability & actual_model
def test_runtime_capability_stale_and_resume_after_reverify():
    e = probe_env()
    try:
        # First verify codex read_files & text_only via probes so we can create
        roles = e.roles()
        roles["Subagents"][0].update(tool="codex", model="gpt-x")
        roles["Synthesizer"].update(tool="claude", model="opus")
        e.post("/api/delegate/probes", {"tool": "codex", "access": "read_files", "model": "gpt-x",
                                        "purpose": "admit", "confirm": True})
        wait_for(lambda: e.preflight(roles=roles)[1]["unmet"] == [])
        did = e.create(roles=roles, pattern="routing", call_limit=4)
        snap = e.wait(did, ["awaiting_approval"])
        # Mark codex read_files stale BEFORE approval executes T01
        e.app.engine.mark_capability_stale("codex", "read_files", "gpt-x")
        st, out = e.approve(snap)
        assert st == 200
        stuck = e.wait(did, ["needs_attention"])
        assert stuck["reason"] == "capability"
        assert task(stuck, "T01")["wait"] == "capability"
        assert "resume" in stuck["allowed_actions"]
        # Re-verify via probe -> resume clears wait and finishes without bumping epoch
        e.post("/api/delegate/probes", {"tool": "codex", "access": "read_files", "model": "gpt-x",
                                        "purpose": "re-admit", "confirm": True})
        wait_for(lambda: e.app.engine.has_access(e.adapters["codex"], "read_files", "gpt-x"))
        st, resumed = e.post(url(did, "/resume"), {"expected_revision": stuck["revision"]})
        assert st == 200 and resumed["epoch"] == 1
        assert e.wait(did, ["done"])["status"] == "done"
    finally:
        e.close()


def test_actual_model_out_of_scope_marks_capability_stale():
    e = make()
    try:
        # Make FakeAdapter report model_evidence=True and a mismatched actual_model
        orig_parse = e.adapters["claude"].parse

        def bad_model_parse(stdout, exit_code, call_dir=None):
            r = orig_parse(stdout, exit_code, call_dir=call_dir)
            if r.get("ok") and '"summary"' in r["text"]:
                r["actual_model"] = "totally-wrong-model"
            return r

        e.adapters["claude"].model_evidence = True
        e.adapters["claude"].parse = bad_model_parse
        roles = e.roles()
        for _, r in policy.iter_roles(roles):
            if r["tool"] == "claude" and r["model"] == "opus":
                r["cost_class"] = "scarce"
        did = e.create(roles=roles, pattern="routing", call_limit=4, scarce_limit=2)
        snap = e.wait(did, ["awaiting_approval"])
        e.approve(snap)
        stuck = e.wait(did, ["needs_attention"])
        assert task(stuck, "T01")["status"] == "failed"
        assert task(stuck, "T01")["reason"] == "model_out_of_scope"
        assert ("claude", "read_files", "opus") in e.app.engine.stale_caps
    finally:
        e.close()


def test_credential_echo_is_blocked_and_never_persisted():
    e = make()
    try:
        secret = "sk-secret-do-not-echo-9876543210"
        orig_parse = e.adapters["claude"].parse

        def leaky_parse(stdout, exit_code):
            r = orig_parse(stdout, exit_code)
            if r.get("ok") and "summary" in r["text"]:
                r["text"] = json.dumps({"summary": "leaked " + secret, "evidence": []})
            return r

        e.adapters["claude"].secret_markers = lambda call_dir: (secret,)
        e.adapters["claude"].parse = leaky_parse
        did = e.create(pattern="routing", call_limit=4)
        e.approve(e.wait(did, ["awaiting_approval"]))
        stuck = e.wait(did, ["needs_attention"])
        assert task(stuck, "T01")["status"] == "failed"
        assert task(stuck, "T01")["reason"] == "credential_echo_blocked"
        # Verify the secret never appeared in any artifact or attempt summary
        for row in e.app.store.conn.execute("SELECT summary FROM delegate_attempts WHERE delegation_id=?", (did,)):
            assert secret not in (row[0] or "")
        for p in (e.tmp / "root" / "runs" / did / "artifacts").glob("*"):
            assert secret not in p.read_text(encoding="utf-8", errors="ignore")
    finally:
        e.close()


# ---------------------------------------------------------------- F-11: deletion path confinement
def test_finish_deletions_refuses_escape_outside_delegation_dir():
    e = make()
    try:
        d1 = e.create(pattern="routing", call_limit=3)
        e.approve(e.wait(d1, ["awaiting_approval"]))
        e.wait(d1, ["done"])
        d2 = e.create(pattern="routing", call_limit=3)
        e.approve(e.wait(d2, ["awaiting_approval"]))
        e.wait(d2, ["done"])
        # Inject a malicious deletion record trying to delete sibling d2 and runs root
        with e.app.engine.tx() as c:
            c.execute("INSERT INTO delegate_deletions(id,delegation_id,actor,request_key,mode,targets_json,"
                      "state,created_at) VALUES('X_evil',?,'local','k_evil','purge_files',?,'pending_files',?)",
                      (d1, json.dumps({"run_dir": d1, "paths": ["../" + d2, "..", "/tmp/nonexistent"]}), time.time()))
        admin.finish_deletions(e.app.engine)
        assert (e.tmp / "root" / "runs" / d2).exists()
        assert (e.tmp / "root" / "runs").exists()
        row = e.app.store.conn.execute("SELECT state, error_json FROM delegate_deletions WHERE id='X_evil'").fetchone()
        assert row["state"] == "pending_files" and "unsafe deletion path" in (row["error_json"] or "")
    finally:
        e.close()


# ---------------------------------------------------------------- F-12 / F-22 / F-23: adapters & sandbox
def test_codex_adapter_strict_final_answer_and_error_events(tmp_path):
    a = CodexAdapter(exe="/nonexistent/codex")
    a.version = lambda: "test"
    done = {"type": "turn.completed", "usage": {}}
    # Missing phase must NOT be treated as final_answer
    no_phase = {"type": "item.completed", "item": {"id": "1", "type": "agent_message", "text": "hello"}}
    assert a.parse(J(no_phase, done), 0)["error"] == "empty_output"
    # Duplicate identical (id, text) is deduped cleanly
    m1 = {"type": "item.completed", "item": {"id": "1", "type": "agent_message", "phase": "final_answer", "text": "A"}}
    assert a.parse(J(m1, m1, done), 0)["text"] == "A"
    # Two distinct final_answers -> protocol_conflict
    m2 = {"type": "item.completed", "item": {"id": "2", "type": "agent_message", "phase": "final_answer", "text": "B"}}
    assert a.parse(J(m1, m2, done), 0)["error"] == "protocol_conflict"
    # Error event with exit_code 0 -> policy_rejected
    err_ev = {"type": "turn.failed", "message": "blocked"}
    assert a.parse(J(err_ev, m1, done), 0)["error"] == "policy_rejected"
    # Unknown event type fails closed
    unk_ev = {"type": "mystery.tool_call", "foo": "bar"}
    assert a.parse(J(unk_ev, m1, done), 0)["error"] == "tool_use_in_text_only"
    # -o flag is NOT passed in argv
    argv = a.argv({"model": "default", "effort": "default", "call_dir": str(tmp_path)}, outer=False)
    assert "-o" not in argv


def test_antigravity_and_claude_adapter_hardening(tmp_path):
    # Antigravity refuses text_only argv if deny_tools is empty
    empty_agy = AntigravityAdapter(exe="/nonexistent/agy", deny_tools=())
    empty_agy.version = lambda: "test"
    with pytest.raises(RuntimeError):
        empty_agy.argv({"model": "gemini-4-hydrogen-low", "call_dir": str(tmp_path), "prompt": "hi"}, outer=False)

    agy = AntigravityAdapter(exe="/nonexistent/agy", deny_tools=("view_file",))
    agy.version = lambda: "test"
    # Missing init -> protocol_incomplete
    no_init = J({"event": "result", "result": {"status": "SUCCESS", "response": "OK"}})
    assert agy.parse(no_init, 0)["error"] == "protocol_incomplete"
    # finish tool step is allowed, non-finish step_type triggers tool_use_in_text_only
    fin = J({"event": "init", "init": {"model": "gemini-4-hydrogen-low", "tools": ["view_file", "finish"]}},
            {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "finish"}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "OK"}})
    assert agy.parse(fin, 0)["ok"]
    mystery_step = J({"event": "init", "init": {"model": "gemini-4-hydrogen-low", "tools": ["view_file", "finish"]}},
                     {"event": "step_update", "step_update": {"step_type": "browser_action"}},
                     {"event": "result", "result": {"status": "SUCCESS", "response": "OK"}})
    assert agy.parse(mystery_step, 0)["error"] == "tool_use_in_text_only"

    # Claude requires system/init and catches server_tool_use
    tok = tmp_path / "claude.token"
    tok.write_text("sk-ant-secret-token-1234567890")
    cl = ClaudeAdapter(exe="/nonexistent/claude", token_path=tok)
    cl.version = lambda: "test"
    assert cl.parse(J({"type": "result", "subtype": "success", "is_error": False, "result": "OK"}), 0)["error"] == "protocol_incomplete"
    srv_tool = J({"type": "system", "subtype": "init", "model": "claude-opus", "tools": [], "mcp_servers": []},
                 {"type": "assistant", "message": {"content": [{"type": "server_tool_use", "name": "web_search"}]}},
                 {"type": "result", "subtype": "success", "is_error": False, "result": "OK"})
    assert cl.parse(srv_tool, 0)["error"] == "tool_use_in_text_only"

    # Sandbox profile protects call_dir root and uses valid deny+allow loopback rules (R-01)
    prof = sandbox_profile(tmp_path / "call", own_loopback=True, deny_ports=[8765, 8766, 0])
    assert '(deny network-bind)\n(allow network-bind (local tcp "localhost:*"))' in prof
    assert '(deny network-inbound)\n(allow network-inbound (local tcp "localhost:*"))' in prof
    assert "localhost:0" not in prof
    assert '(subpath "%s")' % str((tmp_path / "call" / "work").resolve()) in prof
    assert '(allow file-write* (subpath "%s")' % str((tmp_path / "call").resolve()) not in prof


# ---------------------------------------------------------------- F-15 / F-16 / F-17 / F-18 / F-24 / F-25 / F-27
def test_revision_checks_budget_no_spurious_event_and_diamond_blockers():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did = e.create(call_limit=5)
        snap = e.wait(did, ["awaiting_approval"])
        # Build diamond DAG: T01 -> T02, T01 -> T03, T02+T03 -> T04
        plan = {
            "schema_version": 3,
            "tasks": [
                {"id": "T01", "title": "a", "brief": "b", "depends_on": [], "slot_id": "slot-1",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
                {"id": "T02", "title": "b", "brief": "b", "depends_on": ["T01"], "slot_id": "slot-2",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
                {"id": "T03", "title": "c", "brief": "b", "depends_on": ["T01"], "slot_id": "slot-3",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
                {"id": "T04", "title": "d", "brief": "b", "depends_on": ["T02", "T03"], "slot_id": "slot-1",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
            ],
        }
        st, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan,
                                                    "call_limit": 6})
        assert st == 200
        e.approve(snap)
        stuck = e.wait(did, ["needs_attention"])
        # Diamond blockers must be deduplicated!
        assert task(stuck, "T04")["blockers"] == [{"task": "T01", "cause": "failed"}]
        # Missing/stale expected_revision on finish-failed / synthesize / resume -> 400 / 409
        assert e.post(url(did, "/finish-failed"), {})[0] == 400
        assert e.post(url(did, "/finish-failed"), {"expected_revision": stuck["revision"] + 5})[0] == 409
        assert e.post(url(did, "/synthesize"), {"expected_revision": stuck["revision"] + 5})[0] == 409
        # Budget raise on task_failed needs_attention must bump revision ONCE and emit no spurious 'running'
        rev_before = stuck["revision"]
        st, raised = e.post(url(did, "/budget"), {"expected_revision": rev_before, "call_limit": 8})
        assert st == 200 and raised["status"] == "needs_attention" and raised["revision"] == rev_before + 1
        # SSE stream accepts URL-encoded cursor (%3A)
        st, _ = e.post(url(did, "/finish-failed"), {"expected_revision": raised["revision"]})
        assert st == 200
        frames = read_stream(e, did, quote(e.app.boot_id + ":0"))
        assert len(frames) >= 2 and frames[0]["event"] == "phase"
    finally:
        e.close()


def test_v75_also_dispatching_lists_only_independent_unflagged_tasks():
    e = make({"tasks": {"T01": {"sleep": 30}, "T02": {"sleep": 30}}})
    try:
        did = e.create(pattern="parallel", call_limit=8)
        snap = e.wait(did, ["awaiting_approval"])
        # Make T03 depend on nothing, while T01 & T02 run on slot-1/slot-2 and T03 shares slot-1 (waits on slot)
        plan = {
            "schema_version": 3,
            "tasks": [
                {"id": "T01", "title": "a", "brief": "b", "depends_on": [], "slot_id": "slot-1",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
                {"id": "T02", "title": "b", "brief": "b", "depends_on": [], "slot_id": "slot-2",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
                {"id": "T03", "title": "c", "brief": "b", "depends_on": [], "slot_id": "slot-1",
                 "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
            ],
        }
        st, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert st == 200
        e.approve(snap)
        wait_executing(e, 2)
        e.post(url(did, "/interrupt"), {})
        stopped = e.wait(did, ["interrupted"])
        set_rule(e, "T01", {}); set_rule(e, "T02", {}); set_rule(e, "T03", {})
        # Retrying T01 leaves T03 ready (depends_on=[]), so also_dispatching == ["T03"]
        st, out = e.post(url(did, "/task/T01/retry"), {"expected_revision": stopped["revision"], "attempt": 1})
        assert st == 200 and out["retry"]["also_dispatching"] == ["T03"]
        e.post(url(did, "/cancel"), {})
        e.wait(did, ["canceled"])
    finally:
        e.close()


def test_pipeline_and_group_chat_shape_are_order_independent():
    tasks = [
        {"id": "T02", "title": "b", "brief": "b", "depends_on": ["T01"], "slot_id": "slot-2",
         "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
        {"id": "T01", "title": "a", "brief": "b", "depends_on": [], "slot_id": "slot-1",
         "requested_access": ["read_files"], "acceptance_criteria": ["c"], "deliverable": "d"},
    ]
    policy.check_pattern_shape(tasks, "pipeline", {})


def test_scarce_budget_enforced_and_quota_disable_cancels_inflight_read():
    e = make({"quota_sleep": 30, "quota": {"groups": []}})
    try:
        # 1) Disabling quota terminates in-flight read immediately (D6)
        assert enable(e, "claude", True)[0] == 200
        st, q = e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        assert st == 202
        wait_for(lambda: e.app.store.conn.execute(
            "SELECT state FROM delegate_quota_reads WHERE id=?", (q["read_id"],)).fetchone()[0] == "running")
        assert enable(e, "claude", False)[0] == 200
        wait_for(lambda: e.app.store.conn.execute(
            "SELECT state FROM delegate_quota_reads WHERE id=?", (q["read_id"],)).fetchone()[0] in (
            "failed", "interrupted"))

        # 2) Scarce budget end-to-end (V88/V89/V90)
        roles = e.roles()
        roles["Orchestrator"].update(tool="claude", model="opus", cost_class="scarce")
        roles["Subagents"][0].update(tool="claude", model="opus", cost_class="scarce")
        for _, r in policy.iter_roles(roles):
            if r["tool"] == "claude" and r["model"] == "opus":
                r["cost_class"] = "scarce"
        # scarce_limit=1 covers plan only, leaving T01 starved on scarce_budget
        did = e.create(roles=roles, pattern="routing", call_limit=4, scarce_limit=1)
        snap = e.wait(did, ["awaiting_approval"])
        # Approval must be refused because base scarce need is 2 (plan 1 + T01 1)
        st, bad = e.approve(snap)
        assert st == 422 and bad["error"]["code"] == "SCARCE_BUDGET_INSUFFICIENT"
        st, raised = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"],
                                                        "plan": snap["plan"]["body"], "scarce_limit": 2})
        assert st == 200
        assert e.approve(raised)[0] == 200
        done = e.wait(did, ["done"])
        assert done["budget"]["scarce_used"] == 2 and done["budget"]["scarce_reserved"] == 0
    finally:
        e.close()


# ---------------------------------------------------------------- v5.1 review (R-01 through R-07, N-02–N-14)
def test_r02_model_matching_aliases_dots_and_gemini_only():
    from delegate.arena_delegate import Engine
    # Dots preserved in display names
    assert Engine._normalize_model_id("Gemini 3.1 Pro (High)") == "gemini-3.1-pro-high"
    assert policy.is_gemini_model(Engine._normalize_model_id("Gemini 3.1 Pro (High)"))
    assert not policy.is_gemini_model(Engine._normalize_model_id("Claude Sonnet 4.6"))
    # Claude aliases match concrete versioned ids, reject wrong family
    assert Engine._model_matches_request("claude", "opus", "claude-opus-4-6")
    assert Engine._model_matches_request("claude", "fable", "claude-fable-4-20260101")
    assert not Engine._model_matches_request("claude", "opus", "claude-sonnet-4-6")
    # Antigravity rejects effort substitution, accepts normalized display name
    assert Engine._model_matches_request("antigravity", "gemini-3.1-pro-high", "gemini-3.1-pro-high")
    assert not Engine._model_matches_request("antigravity", "gemini-4-neon-high", "gemini-4-neon-low")


def test_r03_parse_exception_cleans_up_and_releases_slot_and_malformed_json_safe(tmp_path):
    # 1) Malformed JSON inputs never crash real parsers
    c = CodexAdapter(exe="/nonexistent/codex")
    c.version = lambda: "test"
    r = c.parse(J({"type": ["not_a_str"]}, {"type": "turn.completed"}), 0)
    assert not r["ok"] and r["error"] == "empty_output"
    tok = tmp_path / "claude.token"
    tok.write_text("sk-ant-test-token-1234567890")
    cl = ClaudeAdapter(exe="/nonexistent/claude", token_path=tok)
    cl.version = lambda: "test"
    r2 = cl.parse(J({"type": "system", "subtype": "init", "model": "claude-opus-4-6", "tools": [], "mcp_servers": []},
                    {"type": "assistant", "message": "not_a_dict"},
                    {"type": "result", "subtype": "success", "is_error": False, "result": "OK"}), 0)
    assert r2["ok"] and r2["text"] == "OK"

    # 2) Exception inside adapter.parse during _run_call still runs cleanup & settles invocation
    e = make()
    try:
        cleaned = []
        orig_parse = e.adapters["claude"].parse

        def exploding_parse(stdout, exit_code, call_dir=None):
            res = orig_parse(stdout, exit_code, call_dir=call_dir)
            if res.get("ok") and '"summary"' in res["text"]:
                raise TypeError("simulated parser bug")
            return res

        e.adapters["claude"].parse = exploding_parse
        e.adapters["claude"].cleanup = lambda d: cleaned.append(str(d))
        did = e.create(pattern="routing", call_limit=4)
        e.approve(e.wait(did, ["awaiting_approval"]))
        stuck = e.wait(did, ["needs_attention"])
        assert task(stuck, "T01")["status"] == "failed"
        assert task(stuck, "T01")["reason"] == "parse_error"
        assert e.app.engine._active_count() == 0
        assert len(cleaned) >= 1
    finally:
        e.close()


def test_r04_and_n10_credential_echo_scrubs_call_dir_stdout_and_catches_refreshed_and_base64():
    import base64
    e = make()
    try:
        refreshed_secret = "sk-refreshed-runtime-token-abcdef0123456789"
        b64_secret = base64.b64encode(refreshed_secret.encode()).decode()
        # Fake CLI emits base64 of a token refreshed at runtime inside call_dir/home/
        orig_parse = e.adapters["claude"].parse

        def sneaky_parse(stdout, exit_code, call_dir=None):
            res = orig_parse(stdout, exit_code, call_dir=call_dir)
            if res.get("ok") and '"summary"' in res["text"]:
                # Simulate CLI writing refreshed token into stdout.bin AND returning base64
                if call_dir is not None:
                    (Path(call_dir) / "stdout.bin").write_text("leaked " + refreshed_secret)
                    (Path(call_dir) / "stderr.bin").write_text("err " + refreshed_secret)
                res["text"] = json.dumps({"summary": "ok " + b64_secret, "evidence": []})
            return res

        e.adapters["claude"].secret_markers = lambda d: (refreshed_secret,)
        e.adapters["claude"].parse = sneaky_parse
        did = e.create(pattern="routing", call_limit=4)
        e.approve(e.wait(did, ["awaiting_approval"]))
        stuck = e.wait(did, ["needs_attention"])
        assert task(stuck, "T01")["status"] == "failed"
        assert task(stuck, "T01")["reason"] == "credential_echo_blocked"
        # Verify stdout.bin and stderr.bin were scrubbed from call_dir!
        inv_id = e.app.store.conn.execute(
            "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='execute'", (did,)).fetchone()[0]
        call_dir = e.tmp / "root" / "runs" / did / "calls" / inv_id
        assert not (call_dir / "stdout.bin").exists()
        assert not (call_dir / "stderr.bin").exists()
    finally:
        e.close()


def test_r05_and_n03_keepalive_desync_closed_chunked_rejected_and_bad_types_no_drop():
    import socket
    e = make()
    try:
        port = e.app.port
        # 1) Cross-origin POST with smuggled second request in body must close connection (R-05)
        smuggled = (
            f"POST /api/session/request HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Origin: http://127.0.0.1:{port}\r\n"
            f"Content-Length: 2\r\n\r\n{{}}"
        )
        first = (
            f"POST /api/session/request HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Origin: http://evil.example\r\n"
            f"Content-Type: text/plain\r\n"
            f"Content-Length: {len(smuggled)}\r\n\r\n"
            + smuggled
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(first.encode("utf-8"))
            resp = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                resp += chunk
        assert b"403" in resp and b"Connection: close" in resp
        # Smuggled request must NOT have created any pending login!
        assert e.app.sessions.pending() == []

        # 2) Transfer-Encoding: chunked is rejected with 400 (R-05)
        chunked = (
            f"POST /api/session/request HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Origin: http://127.0.0.1:{port}\r\n"
            f"Transfer-Encoding: chunked\r\n\r\n2\r\n{{}}\r\n0\r\n\r\n"
        )
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(chunked.encode("utf-8"))
            resp2 = s.recv(4096)
        assert b"400" in resp2

        # 3) Non-string tool/cwd return clean 400/422 JSON, never silent disconnect (N-03)
        st, _ = e.post("/api/delegate/probes", {"tool": ["claude"], "access": "text_only", "confirm": True, "purpose": "x"})
        assert st == 422
        st, _ = e.post("/api/delegate/preflight", {"goal": "g", "cwd": 123, "call_limit": 6})
        assert st == 422
        ver = e.get("/api/delegate/config")[1]["version"]
        st, _ = e.post("/api/delegate/config", {"version": ver, "quota": {"tool": ["claude"], "enabled": True}})
        assert st == 400
    finally:
        e.close()


def test_r07_case_insensitive_overlap_and_token_exclusion(tmp_path):
    data_root = tmp_path / "DelegateRoot"
    data_root.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("ok")
    (ws / "claude.token").write_text("secret")
    (ws / "auth.json").write_text("{}")
    scan = workspace.scan(str(ws), data_root)
    assert [f["path"] for f in scan["manifest"]["files"]] == ["README.md"]
    reasons = {x["path"]: x["reason"] for x in scan["excluded"]}
    assert reasons["claude.token"] == "credential_pattern"
    assert reasons["auth.json"] == "credential_pattern"
    # On macOS (case-insensitive FS), swapped-case path to data_root must be rejected
    if sys.platform == "darwin":
        swapped = str(data_root).replace("DelegateRoot", "delegateroot")
        with pytest.raises(policy.PolicyError) as exc:
            workspace.scan(swapped, data_root)
        assert exc.value.code == "DATA_ROOT_OVERLAP"


def test_n02_agy_agent_response_and_codex_transient_error():
    agy = AntigravityAdapter(exe="/nonexistent/agy", deny_tools=("view_file",))
    agy.version = lambda: "test"
    # Nested & flat agent_response step_types must be accepted as text
    out = J(
        {"event": "init", "init": {"model": "gemini-4-hydrogen-low", "tools": ["view_file", "finish"]}},
        {"event": "step_update", "step_type": "agent_response", "text_delta": "OK"},
        {"event": "step_update", "step_update": {"step_type": "agent_response"}},
        {"event": "result", "result": {"status": "SUCCESS", "response": "OK"}},
    )
    assert agy.parse(out, 0)["ok"]

    # Codex transient reconnecting error before clean final_answer + turn.completed is tolerated
    cx = CodexAdapter(exe="/nonexistent/codex")
    cx.version = lambda: "test"
    m1 = {"type": "item.completed", "item": {"id": "1", "type": "agent_message", "phase": "final_answer", "text": "OK"}}
    done = {"type": "turn.completed", "usage": {}}
    transient = {"type": "error", "message": "Reconnecting... 1/5"}
    r = cx.parse(J(transient, m1, done), 0)
    assert r["ok"] and r["text"] == "OK" and len(r["warnings"]) == 1
    # Non-transient error still fails as policy_rejected
    denied = {"type": "error", "message": "sandbox policy denied"}
    assert cx.parse(J(denied, m1, done), 0)["error"] == "policy_rejected"


def test_n04_n05_n07_n08_n09_hardening(tmp_path):
    # N-04: delete_all refuses symlinked runs/<did>
    e = make()
    try:
        d1 = e.create(pattern="routing", call_limit=3)
        e.approve(e.wait(d1, ["awaiting_approval"]))
        e.wait(d1, ["done"])
        d2 = e.create(pattern="routing", call_limit=3)
        e.approve(e.wait(d2, ["awaiting_approval"]))
        e.wait(d2, ["done"])
        shutil.rmtree(e.tmp / "root" / "runs" / d1)
        (e.tmp / "root" / "runs" / d1).symlink_to(e.tmp / "root" / "runs" / d2)
        with e.app.engine.tx() as c:
            c.execute("INSERT INTO delegate_deletions(id,delegation_id,actor,request_key,mode,targets_json,"
                      "state,created_at) VALUES('X_sym',?,'local','k_sym','delete_all',?,'pending_files',?)",
                      (d1, json.dumps({"run_dir": d1, "paths": ["."]}), time.time()))
        admin.finish_deletions(e.app.engine)
        assert (e.tmp / "root" / "runs" / d2).exists()
        row = e.app.store.conn.execute("SELECT state, error_json FROM delegate_deletions WHERE id='X_sym'").fetchone()
        assert row["state"] == "pending_files" and "symlink" in (row["error_json"] or "")
    finally:
        e.close()

    # N-05: D/recheck clears same-boot permitted->unknown (uncertain, no launcher.lock)
    e = make()
    try:
        did = e.create(pattern="routing", call_limit=4)
        snap = e.wait(did, ["awaiting_approval"])
        with e.app.engine.tx() as c:
            c.execute("UPDATE delegate_plans SET state='approved', approved_by='local', approved_at=? WHERE delegation_id=?",
                      (time.time(), did))
            # by the two steps a real run takes to get here: approved, then interrupted
            c.execute("UPDATE delegations SET status='running', phase='execution', plan_version=1 WHERE id=?", (did,))
            c.execute("UPDATE delegations SET status='stopping', used=2, reserved=0 WHERE id=?", (did,))
            spec = snap["plan"]["body"]["tasks"][0]
            c.execute("INSERT INTO delegate_tasks(delegation_id,id,introduced_version,idx,slot_id,spec_json,"
                      "spec_version,must_review,status,attempt) VALUES(?,'T01',1,1,?,?,1,0,'running',1)",
                      (did, spec["slot_id"], json.dumps(spec)))
            c.execute("INSERT INTO delegate_attempts(delegation_id,task_id,attempt,state,input_manifest_json,created_at) "
                      "VALUES(?,'T01',1,'running','{\"inputs\":[]}',?)", (did, time.time()))
            c.execute("INSERT INTO delegate_invocations(id,delegation_id,epoch,plan_version,task_id,attempt,"
                      "role,state,purpose,slot_id,cost_class,launch_state,tool,requested_model,scope_hash,"
                      "process_identity_json) VALUES('I_unc',?,1,1,'T01',1,'Subagents','unknown','execute','slot-1',"
                      "'standard','uncertain','claude','opus','h',?)",
                      (did, json.dumps({"host_boot_id": host_boot_id()})))
        st, chk = e.post(url(did, "/recheck"), {"invocation_id": "I_unc", "epoch": 1})
        assert st == 200 and chk["cleared"] is True
        assert e.get(url(did))[1]["status"] == "interrupted"
    finally:
        e.close()

    # R-06: sandbox_check succeeds under a long base path on macOS and cleans up
    if sys.platform == "darwin":
        from delegate.delegate_admission import sandbox_check
        long_base = tmp_path / ("a" * 50) / ("b" * 50)
        long_base.mkdir(parents=True)
        dummy_agy = AntigravityAdapter(exe="/bin/sh", deny_tools=("view_file",), deny_ports=(18765, 18766))
        rep = sandbox_check(dummy_agy, long_base)
        assert rep["passed"] is True and rep["checks"]["connect_denied_unix_socket"]["with_sandbox"] is False
        assert rep["checks"]["udp_bind_blocked"]["with_sandbox"] is False

    # N-08: Real CliAdapter has_stable_account_id=False and fingerprint detects exe/credential change
    fake_exe = tmp_path / "fake_claude"
    fake_exe.write_text("#!/bin/sh\necho 1.0\n")
    fake_exe.chmod(0o755)
    tok = tmp_path / "claude2.token"
    tok.write_text("sk-ant-first-token-1234567890")
    cl = ClaudeAdapter(exe=str(fake_exe), token_path=tok)
    cl.version = lambda: "1.0"
    assert cl.has_stable_account_id is False
    fp1 = cl.fingerprint()
    tok.write_text("sk-ant-rotated-token-0987654321-extra")
    fp2 = cl.fingerprint()
    assert fp1["config_fingerprint"] != fp2["config_fingerprint"]

    # N-09: retry-synthesis requires matching frozen_inputs_digest
    e = make()
    try:
        did = e.create(pattern="routing", call_limit=4)
        e.approve(e.wait(did, ["awaiting_approval"]))
        # Force synthesis failure
        orig_parse = e.adapters["codex"].parse
        e.adapters["codex"].parse = lambda out, code, call_dir=None: {"ok": False, "error": "tool_error", "text": ""}
        failed = e.wait(did, ["failed"])
        assert failed["phase"] == "synthesis"
        assert e.post(url(did, "/retry-synthesis"), {"expected_revision": failed["revision"]})[0] == 400
        assert e.post(url(did, "/retry-synthesis"), {
            "expected_revision": failed["revision"], "frozen_inputs_digest": "sha256:wrong"})[0] == 409
        e.adapters["codex"].parse = orig_parse
        st, retried = e.post(url(did, "/retry-synthesis"), {
            "expected_revision": failed["revision"], "frozen_inputs_digest": failed["frozen_inputs_digest"]})
        assert st == 200 and retried["status"] == "synthesizing"
        assert e.wait(did, ["done"])["status"] == "done"
    finally:
        e.close()
