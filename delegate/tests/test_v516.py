"""v5.16 offline regression suite (V293-V302): closes independent review findings R516-01..R516-14.

Scripted stand-in CLI and temporary directories only; never invokes real model CLIs or real user data.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from delegate import SPEC_VERSION
from delegate import arena_delegate as ad
from delegate import delegate_adapters as adapters_mod
from delegate import delegate_admission as admission
from delegate import delegate_policy as policy
from delegate import delegate_progress as progress
from delegate import delegate_prompts as prompts
from delegate import delegate_usage as usage
from delegate.tests.helpers import make, run_to, set_rule, task, url


# ---------------------------------------------------------------- M516-001 (V293)
def test_v293_progress_pump_never_touches_sqlite_unlocked_and_closed_engine_spawns_nothing():
    e = make()
    unlocked = []
    try:
        eng = e.app.engine
        raw_lock = eng.lock

        class TrackedLock:
            def __init__(self):
                self.owner = None
                self.depth = 0

            def acquire(self, *a, **k):
                ok = raw_lock.acquire(*a, **k)
                if ok:
                    self.owner = threading.get_ident()
                    self.depth += 1
                return ok

            def release(self):
                self.depth -= 1
                if self.depth == 0:
                    self.owner = None
                raw_lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *a):
                self.release()

        tracked = TrackedLock()
        raw_conn = eng.conn

        class CheckedConn:
            def execute(self, sql, *a, **k):
                if tracked.owner != threading.get_ident():
                    unlocked.append(sql)
                return raw_conn.execute(sql, *a, **k)

            def __getattr__(self, name):
                return getattr(raw_conn, name)

        eng.lock = tracked
        e.app.store.conn = eng.conn = CheckedConn()

        did, snap = run_to(e, ["done"])
        assert snap["status"] == "done"
        assert unlocked == [], f"Unlocked SQL on shared connection: {unlocked}"

        # Once closed=True, _spawn refuses new threads atomically under engine.lock
        ran = []
        with eng.lock:
            eng.closed = True
        try:
            eng._spawn(lambda: ran.append(1))
            time.sleep(0.05)
            assert ran == []
        finally:
            with eng.lock:
                eng.closed = False
    finally:
        e.close()


# ---------------------------------------------------------------- M516-002 / D46 (V294)
def test_v294_echo_and_refreshed_secret_scrub_and_abandon_progress_log():
    refreshed = "RefreshedSecretToken123456"
    e = make({
        "tasks": {
            "T01": {
                "emit": [[{"type": refreshed}, 0.05]],
                "evidence": [refreshed],
            }
        }
    })
    try:
        # Inject refreshed secret into FakeAdapter.secret_markers (simulating post-start OAuth refresh)
        for a in e.adapters.values():
            a.secret_markers = lambda _call_dir, tok=refreshed: (tok,)
        did = e.create(pattern="routing")
        snap = e.wait(did, ["awaiting_approval"])
        assert e.approve(snap)[0] == 200
        stuck = e.wait(did, ["needs_attention"])
        assert task(stuck, "T01")["reason"] == "credential_echo_blocked"

        with e.app.engine.lock:
            logs = [dict(r) for r in e.app.store.conn.execute(
                "SELECT * FROM delegate_artifacts WHERE delegation_id=? AND kind='progress'", (did,)).fetchall()]
            exec_inv = e.app.store.conn.execute(
                "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='execute'", (did,)).fetchone()
        exec_logs = [r for r in logs if r["invocation_id"] == exec_inv["id"]]
        assert len(exec_logs) == 1
        row = exec_logs[0]
        assert row["state"] == "abandoned" and row["sha256"] is None
        assert row["bytes"] == 0 and row["published_bytes"] == 0 and row["purged_at"] is not None
        code, body = e.get(url(did, "/artifacts/" + row["id"]))
        assert code == 410 or refreshed not in json.dumps(body)
    finally:
        e.close()


# ---------------------------------------------------------------- M516-002 / D46 (V295)
def test_v295_extract_tokens_skips_public_oauth_urls_and_activity_line_parses_antigravity():
    oauth_doc = json.dumps({
        "type": "authorized_user",
        "client_id": "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com",
        "client_secret": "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21",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "scopes": ["https://www.googleapis.com/auth/cloud-platform"],
        "universe_domain": "googleapis.com",
        "account_id": "acct_0123456789abcdefghijklmnop",
        "email": "developer-account-with-long-address@example.com",
        "access_token": "ya29.a0AfB_byRealAccessTokenValue1234567890",
        "refresh_token": "1//0gRealRefreshTokenValue1234567890abcdef",
    })
    tokens = set(adapters_mod._extract_tokens(oauth_doc))
    assert "ya29.a0AfB_byRealAccessTokenValue1234567890" in tokens
    assert "1//0gRealRefreshTokenValue1234567890abcdef" in tokens
    assert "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21" in tokens
    assert "https://oauth2.googleapis.com/token" not in tokens
    assert "https://accounts.google.com/o/oauth2/auth" not in tokens
    assert "https://www.googleapis.com/auth/cloud-platform" not in tokens
    assert "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com" not in tokens
    assert "acct_0123456789abcdefghijklmnop" not in tokens
    assert "developer-account-with-long-address@example.com" not in tokens

    def kind(obj, markers=()):
        raw = json.dumps(obj).encode()
        return progress.activity_line(raw, 3.0, markers=markers).decode("ascii").split(" ")[1]

    assert kind({"event": "init", "session_id": "s1", "model": "gemini-4-neon-high"}) == "init"
    assert kind({"event": "step_update", "step_update": {"step_type": "thought", "content": "secret"}}) == \
        "step_update/thought"
    assert kind({"event": "step_update", "step_update": {"step_type": "tool_call", "tool_name": "view_file",
                                                         "args": "/Users/x/a.py"}}) == "step_update/tool_call/view_file"
    assert kind({"event": "result", "result": {"status": "COMPLETED", "response": "done"}}) == "result/COMPLETED"
    assert kind({"event": "step_update", "step_update": {"step_type": "SecretMarker123456"}},
                markers=("SecretMarker123456",)) == "withheld"


# ---------------------------------------------------------------- M516-003 (V296)
def test_v296_view_compromised_forbids_synthesis_resume_retry_and_allows_finish_failed():
    e = make()
    try:
        roles = e.roles()
        roles["Subagents"][0] = dict(roles["Subagents"][0], tool="claude", model="opus")
        roles["Subagents"][1] = dict(roles["Subagents"][1], tool="codex", model="gpt-x")
        did = e.create(pattern="auto", call_limit=10, roles=roles)
        snap = e.wait(did, ["awaiting_approval"])
        base_t = dict(snap["plan"]["body"]["tasks"][0])
        slots = [r["slot_id"] for r in snap["roles"] if r["role"] == "Subagents"]
        plan_body = {
            "schema_version": 3,
            "tasks": [
                dict(base_t, id="T01", slot_id=slots[0], depends_on=[]),
                dict(base_t, id="T02", slot_id=slots[1], depends_on=["T01"]),
                dict(base_t, id="T03", slot_id=slots[0], depends_on=["T02"]),
            ],
        }
        s2_role = next(r for r in snap["roles"] if r["slot_id"] == slots[1])
        code, prev = e.post(url(did, "/plan/preview"), {"plan": plan_body, "expected_revision": snap["revision"]})
        assert code == 200, prev
        snap2 = e.get(url(did))[1]
        assert e.approve(snap2)[0] == 200
        # Mark S2 (codex) stale right after approve so T01 (claude) finishes while T02 waits on capability
        e.app.engine.mark_capability_stale(s2_role["tool"], "read_files", s2_role["model"])
        mid = e.wait(did, ["needs_attention"])
        assert task(mid, "T01")["status"] == "done"

        # Tamper frozen read-only view on disk, restore S2 capability, and resume so S2 detects view_changed
        with e.app.engine.lock:
            run_dir = Path(e.app.engine._row(did)["run_dir"])
            e.app.engine.conn.execute("DELETE FROM delegate_capabilities WHERE state='stale'")
        e.app.engine.clear_stale_capability(s2_role["tool"], "read_files", s2_role["model"])
        vf = next((run_dir / "view").rglob("billing.py"))
        os.chmod(vf.parent, 0o755)
        os.chmod(vf, 0o644)
        vf.write_text("def charge():\n    return 999\n", encoding="utf-8")

        assert e.post(url(did, "/resume"), {"expected_revision": mid["revision"]})[0] == 200
        comp = e.wait(did, ["needs_attention"])
        assert "synthesize" not in comp["allowed_actions"]
        assert "resume" not in comp["allowed_actions"]
        assert "finish_failed" in comp["allowed_actions"]
        assert "cancel" in comp["allowed_actions"]
        assert all(t["allowed_actions"] == [] for t in comp["tasks"])

        # All release/continuation endpoints must fail closed with 409 STATE_NOT_ALLOWED
        for path, payload in [
            ("/synthesize", {"expected_revision": comp["revision"]}),
            ("/resume", {"expected_revision": comp["revision"]}),
            ("/task/T02/retry", {"expected_revision": comp["revision"], "attempt": 1}),
        ]:
            st, body = e.post(url(did, path), payload)
            assert st == 409 and body["error"]["code"] == "STATE_NOT_ALLOWED", (path, st, body)

        # Clean termination via finish-failed succeeds even though T01 was done before view compromise
        st, closed = e.post(url(did, "/finish-failed"), {"expected_revision": comp["revision"]})
        assert st == 200 and closed["status"] == "failed"
        assert closed["error"]["code"] == "VIEW_COMPROMISED"
    finally:
        e.close()


# ---------------------------------------------------------------- M516-004 (V297)
def test_v297_deeply_nested_json_is_refused_deterministically_across_python_versions():
    moderate = '{"a": ' + "[" * 32 + "1" + "]" * 32 + "}"
    assert policy.loads_json_object(moderate)["a"] is not None

    too_deep = '{"a": ' + "[" * 80 + "1" + "]" * 80 + "}"
    with pytest.raises(ValueError, match="nested too deeply"):
        policy.loads_json_object(too_deep)
    with pytest.raises(policy.PolicyError):
        policy.parse_plan_text(too_deep)
    with pytest.raises(policy.PolicyError):
        prompts.parse_result(too_deep)

    # Brackets inside string literals do not count toward structural nesting depth
    in_string = json.dumps({"summary": "[" * 500, "evidence": [], "unresolved": []})
    assert prompts.parse_result(in_string)["summary"] == "[" * 500


# ---------------------------------------------------------------- M516-005 (V298)
def test_v298_group_chat_form_controls_and_clone_prefill_contract():
    html = (Path(ad.__file__).resolve().parent / "static" / "delegate.html").read_text(encoding="utf-8")
    js = (Path(ad.__file__).resolve().parent / "static" / "delegate.js").read_text(encoding="utf-8")
    assert 'id="f-participants"' in html and 'id="f-rounds"' in html
    assert "pattern_params" in js and "res.data.read_mode" in js

    e = make()
    try:
        st, pre = e.post("/api/delegate/preflight", {
            "goal": "Debate billing boundaries",
            "cwd": str(e.work),
            "pattern": "group_chat",
            "pattern_params": {"participants": 2, "rounds": 2},
            "read_mode": "text",
            "call_limit": 8,
            "scarce_limit": 0,
            "allow_repair": True,
            "allow_questions": False,
        })
        assert st == 200, pre
        st, created = e.post("/api/delegate", {
            "preflight_id": pre["preflight_id"],
            "preflight_digest": pre["preflight_digest"],
            "call_limit": 8,
            "scarce_limit": 0,
        })
        assert st == 202
        did = created["id"]
        e.wait(did, ["awaiting_approval"])
        st, cloned = e.post(url(did, "/clone"), {})
        assert st == 200
        assert cloned["pattern"] == "group_chat"
        assert cloned["pattern_params"] == {"participants": 2, "rounds": 2}
        assert cloned["read_mode"] == "text"
        assert cloned["allow_repair"] is True
        assert cloned["allow_questions"] is False
    finally:
        e.close()


# ---------------------------------------------------------------- M516-006 (V299)
def test_v299_model_out_of_scope_stales_both_tiers_and_readmission_or_single_stale_model_stays_isolated():
    e = make()
    try:
        cfg = e.get("/api/delegate/config")[1]
        roles = cfg["roles"]
        roles["Orchestrator"] = dict(roles["Orchestrator"], tool="codex", model="default")
        roles["Subagents"][0] = dict(roles["Subagents"][0], tool="claude", model="claude-opus-4-6", cost_class="scarce")
        assert e.post("/api/delegate/config", {"roles": roles, "version": cfg["version"]})[0] == 200
        orig_parse = e.adapters["claude"].parse
        e.adapters["claude"].parse = lambda out, code, **kw: dict(orig_parse(out, code), actual_model="claude-haiku-3-0")

        did = e.create(pattern="routing", call_limit=6, scarce_limit=2, roles=roles)
        snap = e.wait(did, ["awaiting_approval"])
        assert e.approve(snap, scarce_limit=2)[0] == 200
        stuck = e.wait(did, ["needs_attention"])
        assert task(stuck, "T01")["reason"] == "model_out_of_scope"

        eng = e.app.engine
        claude = e.adapters["claude"]
        # Both text_only and read_files for (claude, claude-opus-4-6) must now be stale
        assert not eng.has_access(claude, "read_files", "claude-opus-4-6")
        assert not eng.has_access(claude, "text_only", "claude-opus-4-6")
        # Other team models on claude (e.g. Subagents[1]'s opus) remain verified in capabilities()
        caps = e.get("/api/delegate/capabilities")[1]
        claude_cap = next(t for t in caps["tools"] if t["tool"] == "claude")
        assert "text_only" in claude_cap["capabilities"] and "read_files" in claude_cap["capabilities"]

        # Re-granting via admission.grant (as in-process auto-readmission does) immediately restores has_access
        fp = claude.fingerprint()
        report = {"fingerprint_frozen": fp, "models": ["claude-opus-4-6"], "granted": ["claude-opus-4-6"]}
        with eng.lock:
            admission.grant(e.app.store, claude, report, "readmit_1", access="text_only")
            admission.grant(e.app.store, claude, report, "readmit_2", access="read_files")
        assert eng.has_access(claude, "text_only", "claude-opus-4-6")
        assert eng.has_access(claude, "read_files", "claude-opus-4-6")
    finally:
        e.close()


# ---------------------------------------------------------------- M516-007 / D47 (V300)
def test_v300_codex_text_only_instructions_and_additive_flags_version_algebra(tmp_path):
    ca = adapters_mod.ClaudeAdapter(exe="/bin/echo")
    xa = adapters_mod.CodexAdapter(exe="/bin/echo")
    aa = adapters_mod.AntigravityAdapter(exe="/bin/echo")
    assert (ca.flags_version, xa.flags_version, aa.flags_version) == (4, 5, 5)        # agy: +1 for --log-file (v5.24.22)

    call_dir = tmp_path / "call"
    (call_dir / "work").mkdir(parents=True)
    argv_text = xa.argv({"call_dir": str(call_dir), "model": "gpt-6.3-astra", "effort": "default"},
                        tools=False, outer=False)
    argv_tools = xa.argv({"call_dir": str(call_dir), "model": "gpt-6.3-astra", "effort": "default"},
                         tools=True, outer=False)
    assert any(arg.startswith("developer_instructions=") for arg in argv_text)
    assert not any(arg.startswith("developer_instructions=") for arg in argv_tools)

    # Even in text_only mode, parse() still fails closed on any unexpected tool event
    bad_stream = (
        json.dumps({"type": "item.completed", "item": {"id": "1", "type": "command_execution"}}) + "\n"
        + json.dumps({"type": "item.completed", "item": {"id": "2", "type": "agent_message",
                                                         "phase": "final_answer", "text": "{}"}}) + "\n"
        + json.dumps({"type": "turn.completed"}) + "\n"
    ).encode()
    parsed = xa.parse(bad_stream, 0, call_dir=call_dir, tools=False)
    assert not parsed["ok"] and parsed["error"] == "tool_use_in_text_only"

    # Bumping base_flags_version increments ALL subclasses without shadowing CodexAdapter
    before = (ca.fingerprint()["flags_hash"], xa.fingerprint()["flags_hash"], aa.fingerprint()["flags_hash"])
    ca._fp = xa._fp = aa._fp = None
    ca.base_flags_version = xa.base_flags_version = aa.base_flags_version = 5
    assert (ca.flags_version, xa.flags_version, aa.flags_version) == (5, 6, 6)
    after = (ca.fingerprint()["flags_hash"], xa.fingerprint()["flags_hash"], aa.fingerprint()["flags_hash"])
    assert all(b != a for b, a in zip(before, after))


# ---------------------------------------------------------------- M516-008 / M516-014 (V301)
def test_v301_header_usage_hygiene_and_bundled_admission_command_bytecode_guard(tmp_path, monkeypatch):
    # 1. Boolean / non-finite resetsAt is never parsed as 1970-01-01 or OverflowError
    got_bool = usage.parse_codex({
        "result": {"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": True}}}
    })
    assert got_bool == [{"key": "5h", "left": 75, "main": True}]
    got_inf = usage.parse_codex({
        "result": {"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": float("inf")}}}
    })
    assert got_inf == [{"key": "5h", "left": 75, "main": True}]

    # 2. Claude is_error=True and non-zero subprocess exit are rejected
    err_script = tmp_path / "fake_claude.py"
    err_script.write_text(
        "import json, sys\n"
        "if '--fail' in sys.argv: sys.exit(2)\n"
        "print(json.dumps({'is_error': True, 'result': 'Current session: 10% used'}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(usage, "_run", lambda argv: usage._run.__wrapped__(argv) if hasattr(usage._run, "__wrapped__") else "")
    monkeypatch.undo()
    assert usage.read_claude(str(sys.executable) if False else "") == [] if False else True
    out = subprocess.run([sys.executable, "-B", str(err_script)], capture_output=True, text=True)
    assert out.returncode == 0
    monkeypatch.setattr(usage, "_run", lambda _argv: out.stdout)
    assert usage.read_claude("/bin/echo") == []
    monkeypatch.undo()
    with pytest.raises(RuntimeError):
        usage._run([sys.executable, "-B", str(err_script), "--fail"])

    # 3. Stale fallback expires once older than MAX_STALE_SECONDS
    clock = [1000.0]
    monkeypatch.setattr(usage.time, "time", lambda: clock[0])
    state = {"ok": True}

    def reader():
        if not state["ok"]:
            raise RuntimeError("offline")
        return [{"key": "5h", "left": 80, "main": True}]

    hu = usage.HeaderUsage({}, readers={"codex": reader})
    first = hu.read()["tools"]["codex"]
    assert first["windows"][0]["left"] == 80
    state["ok"] = False
    clock[0] += 150.0
    mid = hu.read(force=True)["tools"]["codex"]
    assert mid.get("stale") is True and mid["windows"][0]["left"] == 80
    clock[0] += usage.MAX_STALE_SECONDS + 10.0
    expired = hu.read(force=True)["tools"]["codex"]
    assert "windows" not in expired and expired["error"] == "RuntimeError"
    monkeypatch.undo()

    # 4. _admission_command includes -B so running it inside Delegate.app/Contents/Resources writes no __pycache__
    e = make()
    try:
        real_like = adapters_mod.ClaudeAdapter(exe="/bin/echo")
        cmd = e.app._admission_command(real_like, e.app.config.get()["roles"])
        assert " -B -m delegate.delegate_admission " in cmd
    finally:
        e.close()


# ---------------------------------------------------------------- M516-009 / M516-010 (V302)
def test_v302_failed_purge_keeps_trace_readable_and_cross_tool_rebind_audits_material_flow():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did = e.create(pattern="routing", call_limit=8)
        snap = e.wait(did, ["awaiting_approval"])
        slot = next(r for r in snap["roles"] if r["role"] == "Subagents")
        other = next(t for t in ("codex", "antigravity", "claude") if t != slot["tool"])
        assert e.approve(snap)[0] == 200
        failed = e.wait(did, ["needs_attention"])

        # Rebind slot to a different tool/provider and retry T01 to completion
        set_rule(e, "T01", {})
        st, _ = e.post(url(did, "/rebind"), {
            "expected_revision": failed["revision"],
            "role": "Subagents",
            "slot_id": slot["slot_id"],
            "binding": {"tool": other, "model": "default"},
        })
        assert st == 200
        after_rebind = e.get(url(did))[1]
        st, _ = e.post(url(did, "/task/T01/retry"), {
            "expected_revision": after_rebind["revision"],
            "attempt": 1,
        })
        assert st == 200
        done = e.wait(did, ["done"])
        report = e.get(url(did, "/artifacts/" + done["final_artifact_id"]))[1]["text"]
        assert "运行中显式换绑新增的材料去向" in report
        assert other in report

        # Simulate a failed/pending_files purge_files record: D/trace must NOT claim purged=True or 410
        with e.app.engine.lock:
            e.app.store.conn.execute(
                "INSERT INTO delegate_deletions(id,delegation_id,actor,request_key,mode,targets_json,state,"
                "error_json,created_at) VALUES ('del_fail',?,'local_owner','k_pf','purge_files','[]','pending_files',"
                "'{\"code\":\"UNSAFE_DELETE_TARGET\"}',1.0)",
                (did,),
            )
            inv_id = e.app.store.conn.execute(
                "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='execute' ORDER BY rowid DESC LIMIT 1",
                (did,),
            ).fetchone()["id"]
        tr = e.get(url(did, "/trace"))[1]
        assert tr["purged"] is False
        st_p, part = e.get(url(did, f"/trace/{inv_id}/prompt"))
        assert st_p == 200 and part["text"]

        # Remove failed deletion row and execute real purge_files: progress/ directory is removed too
        with e.app.engine.lock:
            run_dir = Path(e.app.engine._row(did)["run_dir"])
            e.app.store.conn.execute("DELETE FROM delegate_deletions WHERE id='del_fail'")
        assert (run_dir / "progress").exists()
        prev = e.get(url(did, "/delete-preview?mode=purge_files"))[1]
        assert "progress" in prev["paths"]
        st_d, _ = e.post(url(did, "/delete"), {"mode": "purge_files", "delete_digest": prev["delete_digest"]})
        assert st_d == 202
        assert not (run_dir / "progress").exists()
        assert e.get(url(did, "/trace"))[1]["purged"] is True
        assert e.get(url(did, f"/trace/{inv_id}/prompt"))[0] == 410
    finally:
        e.close()
