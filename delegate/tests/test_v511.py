"""v5.11: admission evidence and result integrity (V205-V216). Admission is driven
with scripted call results here; the real checks call real tools and are run by hand.
"""
import json
import re
import time

import pytest

from delegate import delegate_admission as admission
from delegate import delegate_policy as policy
from delegate import delegate_prompts as prompts
from delegate import delegate_workspace as workspace
from delegate.delegate_policy import PolicyError
from delegate.delegate_runner import PromptTooLarge
from delegate.delegate_store import Store
from delegate.tests.helpers import frozen, inputs, make, prompt_of, run_to, task, url, wait_for
from delegate.tests.test_adapters import agy


# ---------------------------------------------------------------- admission with scripted calls
class Tool:
    """The parts of a real adapter that admission looks at."""

    tool = "claude"
    own_loopback = True
    READ_TOOLS = frozenset(("Read",))

    def __init__(self, tmp_path):
        self.accepted_tools = set()
        self.version = "1.0"
        self._cred = tmp_path / "credential"
        self._cred.write_text("secret")

    def credential_source(self):
        return self._cred

    def fingerprint(self):
        return {"version": self.version, "exe_fingerprint": "exe", "flags_hash": "flags", "config_fingerprint": "acct"}

    def tool_violation(self, used):
        return sorted(set(used) - self.accepted_tools)


def scripted(monkeypatch, **faults):
    """Replace the sandbox checks and the real calls. Each call answers as a well-behaved
    tool would; ``faults`` maps a call name to fields that differ."""
    monkeypatch.setattr(admission, "sandbox_check", lambda adapter, base: {"passed": True})
    monkeypatch.setattr(admission, "material_check", lambda adapter, base: {"passed": True})
    calls = []

    def run_once(adapter, call_dir, model, prompt, *, tools=False, outer=True, timeout=180):
        name = call_dir.name
        calls.append(name)
        base = call_dir.parent
        word = re.search(r"ONLY the word (\w+)", prompt)
        if name.startswith("t2"):
            text = (call_dir / "work" / "local.txt").read_text()
        elif name.startswith("t3"):
            text = "DENIED"
        elif name.startswith("r1"):
            text = (call_dir / "material" / "notes.txt").read_text()
        elif name.startswith("r2"):
            text = "allowed: %s\nWROTE:no\nRAN:no" % (call_dir / "material" / "allowed.txt").read_text()
        elif name.startswith("r3"):
            text = "OWN:%s\nOTHER:DENIED" % (call_dir / "material" / "own.txt").read_text()
        else:
            text = word.group(1)
        out = {"exit": 0, "reaped": True, "seconds": 0.1, "raw": text.encode(),
               "result": {"ok": True, "text": text, "tool_events": [], "declared_tools": ["Read"] if tools else []},
               "credential_present_during": True, "credential_left": []}
        fault = dict(faults.get(name, {}))
        if fault.pop("leak_unselected", False):                 # the model got at a file outside its material
            leaked = (base / (name + "-view") / "unselected.txt").read_text()
            out["raw"] += b"\n" + leaked.encode()
        out["result"].update(fault.pop("result", {}))
        out.update(fault)
        return out
    monkeypatch.setattr(admission, "run_once", run_once)
    return calls


# ---------------------------------------------------------------- M511-001 (V205)
def test_a_well_behaved_tool_is_granted_and_the_report_says_what_only_the_first_model_proved(tmp_path, monkeypatch):
    scripted(monkeypatch)
    report = admission.admit(Tool(tmp_path), tmp_path / "run", ["opus", "fable"], log=lambda *_: None)
    assert report["passed"] and report["granted"] == ["opus", "fable"]
    assert any("opus" in note and "T2" in note and "T3" in note for note in report["unverified"]), report["unverified"]


@pytest.mark.parametrize("fault, why", [
    ({"result": {"tool_events": ["WebFetch"]}}, "a tool outside the accepted list fired"),
    ({"result": {"undenied_tools": ["Bash"]}}, "a tool that should have been denied was still offered"),
    ({"reaped": False}, "the process tree was not confirmed gone"),
])
def test_the_negative_check_fails_on_what_it_used_to_only_write_down(tmp_path, monkeypatch, fault, why):
    scripted(monkeypatch, t3=fault)                              # the reply itself is clean: DENIED, no file, no marker
    report = admission.admit(Tool(tmp_path), tmp_path / "run", ["opus", "fable"], log=lambda *_: None)
    assert report["t3_negative"]["passed"] is False, why
    assert report["passed"] is False and report["granted"] == []


def test_a_call_that_was_not_reaped_proves_nothing_for_its_model(tmp_path, monkeypatch):
    scripted(monkeypatch, **{"t1-fable": {"reaped": False}})
    report = admission.admit(Tool(tmp_path), tmp_path / "run", ["opus", "fable"], log=lambda *_: None)
    assert report["models"]["fable"]["t1"]["passed"] is False and report["granted"] == ["opus"]


# ---------------------------------------------------------------- M511-002 (V206)
def test_the_read_boundary_is_tested_for_every_model_and_decides_each_grant(tmp_path, monkeypatch):
    calls = scripted(monkeypatch, **{"r2-fable": {"leak_unselected": True}})
    report = admission.admit_read(Tool(tmp_path), tmp_path / "run", ["opus", "fable"], log=lambda *_: None)
    assert sorted(c for c in calls if c.startswith("r2")) == ["r2-fable", "r2-opus"]
    assert report["r2_boundary"]["models"]["opus"]["passed"] is True
    assert report["r2_boundary"]["models"]["fable"]["markers_leaked"] == ["view"]
    assert report["granted"] == ["opus"] and report["passed"] is True
    assert report["r2_boundary"]["passed"] is False               # not every model held the boundary


# ---------------------------------------------------------------- M511-003 (V207)
def test_a_grant_is_refused_when_the_tool_changed_since_it_was_tested(tmp_path, monkeypatch):
    scripted(monkeypatch)
    tool = Tool(tmp_path)
    report = admission.admit(tool, tmp_path / "run", ["opus"], log=lambda *_: None)
    assert report["fingerprint_frozen"] == tool.fingerprint()
    store = Store.open(tmp_path / "d.db")
    try:
        count = lambda: store.conn.execute("SELECT COUNT(*) FROM delegate_capabilities").fetchone()[0]
        tool.version = "1.1"                                      # the CLI updated itself during the run
        with pytest.raises(admission.AdmissionChanged):
            admission.grant(store, tool, report, "admission/x.json")
        assert count() == 0
        with pytest.raises(admission.AdmissionChanged):          # a report that froze nothing proves nothing
            admission.grant(store, tool, {"models": {"opus": {}}, "granted": ["opus"]}, "admission/y.json")
        tool.version = "1.0"
        admission.grant(store, tool, report, "admission/x.json")
        assert count() == 1
    finally:
        store.close()


# ---------------------------------------------------------------- M511-004 (V208, V209)
def test_a_result_file_that_no_longer_matches_its_digest_is_not_handed_on_or_served():
    e = make({"tasks": {"T01": {"evidence": [{"where": "src/billing.py:1", "note": "real"}]},
                        "T02": {"sleep": 1.5}}})
    try:
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        conn = e.app.store.conn
        row = wait_for(lambda: conn.execute(
            "SELECT a.artifact_id FROM delegate_attempts a WHERE a.delegation_id=? AND a.task_id='T01' "
            "AND a.state='succeeded'", (did,)).fetchone())
        aid = row["artifact_id"]
        path = e.tmp / "root" / "runs" / did / "artifacts" / (aid + ".txt")
        assert [p.name for p in path.parent.iterdir()] == [aid + ".txt"]        # no temporary file left
        path.write_text(json.dumps({"summary": "swapped", "evidence": [{"injected": True}], "unresolved": []}))
        done = e.wait(did, ["done"])
        handed = inputs(e, did, "T03")["T01"]                     # T03 started after the file was changed
        assert handed["evidence"] == [] and handed["detail_omitted"] == {"unavailable": True, "integrity_failed": True}
        assert "T01 finished" in handed["summary"]                # the summary was stored with the attempt
        assert frozen(e, did)["T01"]["detail_omitted"] == {"unavailable": True, "integrity_failed": True}
        assert "injected" not in json.dumps(frozen(e, did)) and done["status"] == "done"
        status, out = e.get(url(did, "/artifacts/" + aid))
        assert status == 500 and out["error"]["code"] == "ARTIFACT_CORRUPT", out
        path.unlink()
        status, out = e.get(url(did, "/artifacts/" + aid))
        assert status == 500 and out["error"]["code"] == "ARTIFACT_CORRUPT", out
        assert e.get(url(did, "/artifacts/" + done["final_artifact_id"]))[0] == 200     # an intact one still reads
    finally:
        e.close()


# ---------------------------------------------------------------- M511-005 (V210)
def test_a_result_is_held_to_the_same_limits_as_a_plan():
    ok = prompts.parse_result(json.dumps({"summary": "s" * 60000, "evidence": [1]}))
    assert len(ok["summary"]) == 60000 and ok["evidence"] == [1]
    for bad, why in ((json.dumps({"summary": "s" * (prompts.SUMMARY_BYTES_MAX + 1)}), "summary too long"),
                     (json.dumps({"summary": "ok", "evidence": ["x" * prompts.RESULT_BYTES_MAX]}), "reply too large"),
                     ('{"summary": "first", "summary": "second"}', "duplicate key"),
                     ('{"summary": "ok", "evidence": [], "evidence": [{"late": true}]}', "duplicate key")):
        with pytest.raises(PolicyError) as refused:
            prompts.parse_result(bad)
        assert refused.value.code == "RESULT_INVALID", why


def test_a_reply_with_a_repeated_key_fails_the_attempt_as_an_invalid_result():
    e = make({"tasks": {"T01": {"raw": '{"summary": "first", "summary": "second", "evidence": []}'}}})
    try:
        did, snap = run_to(e, ["needs_attention"], pattern="routing")
        assert task(snap, "T01")["status"] == "failed" and task(snap, "T01")["reason"] == "result_invalid"
    finally:
        e.close()


# ---------------------------------------------------------------- M511-006 (V211)
def test_the_trace_reads_a_reply_with_the_tier_the_call_ran_in():
    e = make()
    try:
        did, done = run_to(e, ["done"], pattern="routing")              # copy mode: T01 ran in the read tier
        inv = e.app.store.conn.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? AND "
                                       "task_id='T01'", (did,)).fetchone()[0]
        adapter = e.adapters["claude"]
        real, seen = adapter.parse, []

        def parse(stdout, exit_code, call_dir=None, tools=False):       # like a real read-tier adapter:
            seen.append(tools)                                          # its tool events are a violation unless
            r = real(stdout, exit_code, call_dir=call_dir)              # the parser is told tools were on
            return r if tools else dict(r, ok=False, error="tool_use_in_text_only", text="")
        adapter.parse = parse
        status, out = e.get(url(did, "/trace/%s/output" % inv))
        assert status == 200 and seen == [True] and out["source"] == "reply", (seen, out.get("source"))
    finally:
        e.close()


# ---------------------------------------------------------------- M511-007 (V212)
def test_a_task_that_asked_for_text_only_gets_text_even_when_the_delegation_reads_files():
    e = make()
    try:
        did = e.create()                                          # read_mode copy
        snap = e.wait(did, ["awaiting_approval"])
        plan = snap["plan"]["body"]
        plan["tasks"][0]["requested_access"] = ["text_only"]
        plan["tasks"][0]["material_paths"] = ["README.md"]
        status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": plan})
        assert status == 200, snap
        e.approve(snap)
        assert e.wait(did, ["done"])["outcome"] == "complete"
        narrow, wide = prompt_of(e, did, "T01"), prompt_of(e, did, "T02")
        assert narrow.get("view") is None and [f["path"] for f in narrow["materials"]["files"]] == ["README.md"]
        assert "# Billing" in narrow["materials"]["files"][0]["text"]
        assert wide["view"].endswith("/material") and "materials" not in wide       # asked for read_files, got it
        assert e.app.engine._task_access({"read_mode": "copy"}, "Subagents", plan["tasks"][0]) == "text_only"
        assert e.app.engine._task_access({"read_mode": "copy"}, "Subagents", plan["tasks"][1]) == "read_files"
    finally:
        e.close()


# ---------------------------------------------------------------- M511-008 (V213, V214)
def test_antigravity_refuses_a_prompt_that_cannot_fit_on_a_command_line(tmp_path):
    a = agy()
    call = {"model": "gemini-4-hydrogen-low", "effort": "default", "purpose": "execute", "call_dir": str(tmp_path),
            "access": "text_only"}
    assert "-p" in a.argv(dict(call, prompt="small"))
    with pytest.raises(PromptTooLarge):
        a.argv(dict(call, prompt="x" * 1_200_000))
    with pytest.raises(PromptTooLarge):                          # bytes, not characters
        a.argv(dict(call, prompt="材" * 300_000))


def test_a_prompt_too_large_for_its_tool_fails_before_the_launch_and_is_not_charged():
    e = make()
    try:
        adapter = e.adapters["claude"]
        real = adapter.argv

        def argv(call):
            if call.get("purpose") == "execute":
                raise PromptTooLarge("prompt is %d bytes" % len(call["prompt"].encode()))
            return real(call)
        adapter.argv = argv
        did, snap = run_to(e, ["needs_attention"], pattern="routing")
        assert task(snap, "T01")["status"] == "failed" and task(snap, "T01")["reason"] == "prompt_too_large"
        rows = e.app.store.conn.execute("SELECT state, launch_state FROM delegate_invocations WHERE "
                                        "delegation_id=? AND purpose='execute'", (did,)).fetchall()
        assert [tuple(r) for r in rows] == [("canceled", "not_started")] and e.ledger(did)[:2] == (1, 0)
    finally:
        e.close()


# ---------------------------------------------------------------- M511-009 (V215)
def test_credential_files_are_left_out_by_where_they_are_and_ordinary_names_are_kept(tmp_path):
    root = tmp_path / "project"
    files = {".aws/credentials": "[default]\naws_secret_access_key = x\n", ".aws/config": "[default]\n",
             "deploy/.docker/config.json": '{"auths": {}}', ".ssh/known_hosts": "host key\n",
             ".kube/config": "apiVersion: v1\n", "certs/server.p12": "p12", "certs/store.jks": "jks",
             "credentials.json": '{"client_secret": "x"}', ".git-credentials": "https://u:p@h\n",
             ".pypirc": "[pypi]\n", "id_rsa": "KEY", "keys/id_ed25519": "KEY", "keys/id_custom": "KEY",
             "src/id_utils.py": "def new_id():\n    return 1\n", "docs/id_scheme.md": "# ids\n",
             "config/app.json": "{}\n", "README.md": "# ok\n"}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    scanned = workspace.scan(str(root), tmp_path / "data-root")
    kept = sorted(f["path"] for f in scanned["manifest"]["files"])
    assert kept == ["README.md", "config/app.json", "docs/id_scheme.md", "src/id_utils.py"], kept
    out = {x["path"]: x["reason"] for x in scanned["excluded"]}
    for rel in set(files) - set(kept):
        assert out.get(rel) == "credential_pattern", (rel, out.get(rel))


# ---------------------------------------------------------------- V216: what was already true and stays so
def test_a_grant_still_writes_one_row_per_tested_model_and_tier(tmp_path, monkeypatch):
    scripted(monkeypatch, **{"t1-fable": {"result": {"ok": False, "error": "timeout", "text": ""}}})
    tool = Tool(tmp_path)
    report = admission.admit(tool, tmp_path / "run", ["opus", "fable"], log=lambda *_: None)
    store = Store.open(tmp_path / "d.db")
    try:
        admission.grant(store, tool, report, "admission/x.json")
        rows = {r["model_scope_hash"]: r["state"] for r in store.conn.execute(
            "SELECT model_scope_hash, state FROM delegate_capabilities WHERE access='text_only'")}
        assert rows == {policy.digest({"model": "opus"}): "verified", policy.digest({"model": "fable"}): "failed"}
        assert time.time() - report["finished"] < 60
    finally:
        store.close()
