"""v5.7: the read tier. A file-reading call sees a private, read-only copy of
its own task's selection and nothing else of the run; Claude opens only its
file reader there; admission can grant ``read_files``. Scripted stand-in CLI
and the real ``sandbox-exec`` only: no model is called here.
"""
import json
import os
import sys

import pytest

from delegate import delegate_admission as admission
from delegate import delegate_policy as policy
from delegate import delegate_workspace as workspace
from delegate.delegate_store import Store
from delegate.tests.helpers import make, prompt_of, report, run_to
from delegate.tests.test_adapters import claude, claude_out
from delegate.tests.test_v55 import three

needs_seatbelt = pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"),
                                    reason="needs macOS sandbox-exec")


def summary(e, did, tid):
    return e.app.store.conn.execute(
        "SELECT summary FROM delegate_attempts WHERE delegation_id=? AND task_id=? ORDER BY attempt DESC",
        (did, tid)).fetchone()[0]


def test_selection_copy_is_exact_read_only_and_verifiable(tmp_path):
    view = tmp_path / "view"
    manifest = admission._sample_view(view, {"a.txt": "A", "src/b.py": "B", "src/c.py": "C"})
    sub = workspace.materialize_selection(manifest, view, ["src/"], tmp_path / "m")
    assert [f["path"] for f in sub["files"]] == ["src/b.py", "src/c.py"]
    assert sorted(str(p.relative_to(tmp_path / "m")) for p in (tmp_path / "m").rglob("*") if p.is_file()) == [
        "src/b.py", "src/c.py"]
    assert oct((tmp_path / "m" / "src" / "b.py").stat().st_mode & 0o777) == "0o400"
    assert workspace.verify_view(sub, tmp_path / "m")
    (tmp_path / "m" / "extra.txt").write_text("x")                       # anything added is noticed
    assert not workspace.verify_view(sub, tmp_path / "m")
    assert workspace.materialize_selection(manifest, view, [], tmp_path / "m")["files"] == []   # rebuilt, now empty
    assert list((tmp_path / "m").iterdir()) == []
    whole = workspace.materialize_selection(manifest, view, None, tmp_path / "m")
    assert len(whole["files"]) == 3 and workspace.verify_view(whole, tmp_path / "m")


def test_copy_mode_shows_each_task_only_its_own_selection():                         # V162
    e = make({"plans": [three(["README.md"], ["src/"], [])]})
    try:
        did, done = run_to(e, ["done"])
        runs = e.tmp / "root" / "runs" / did
        seen = {}
        for tid in ("T01", "T02", "T03"):
            p = prompt_of(e, did, tid)
            assert "/calls/" in p["view"] and p["view"].endswith("/material")       # its own call, not the shared view
            assert p["view"] != json.loads(e.app.store.conn.execute(
                "SELECT scope_json FROM delegations WHERE id=?", (did,)).fetchone()[0])["view"]
            assert "view_hint" in p and "materials" not in p
            seen[tid] = [f["path"] for f in p["view_files"]["files"]]
        assert seen == {"T01": ["README.md"], "T02": ["src/billing.py"], "T03": []}
        assert "Saw files: README.md." in summary(e, did, "T01")                  # what the stand-in CLI could list
        assert "Saw files: src." in summary(e, did, "T02") and "Saw files: none." in summary(e, did, "T03")
        assert not list(runs.glob("calls/*/material"))                             # copies do not outlive the calls
        assert "未完整提供的任务" not in report(e, done)
    finally:
        e.close()


def test_a_task_that_names_nothing_gets_a_copy_of_everything_approved():
    e = make()
    try:
        did, done = run_to(e, ["done"])
        p = prompt_of(e, did, "T01")
        assert [f["path"] for f in p["view_files"]["files"]] == ["README.md", "src/billing.py"]
        assert p["view_files"]["total"] == 2 and p["view_files"]["truncated"] is False
        assert "Saw files: README.md, src." in summary(e, did, "T01")              # .env and arena.db never enter
    finally:
        e.close()


def test_text_mode_makes_no_material_directory():
    e = make()
    try:
        did, done = run_to(e, ["done"], read_mode="text")
        p = prompt_of(e, did, "T01")
        assert p["view"] is None and "view_files" not in p and "view_hint" not in p
    finally:
        e.close()


def test_claude_opens_only_its_reader_in_the_read_tier(tmp_path):                    # V163
    a = claude(tmp_path)
    call = {"model": "opus", "effort": "default", "call_dir": str(tmp_path / "c"), "prompt": "x"}
    tools_of = lambda argv: argv[argv.index("--tools") + 1]
    assert tools_of(a.argv(dict(call, access="read_files"), outer=False)) == "Read"
    assert tools_of(a.argv(dict(call, access="text_only"), outer=False)) == ""
    assert tools_of(a.argv(call, outer=False)) == ""
    assert "--add-dir" not in a.argv(dict(call, access="read_files"), outer=False)    # no material directory yet
    (tmp_path / "c" / "material").mkdir(parents=True)
    read = a.argv(dict(call, access="read_files"), outer=False)
    assert read[read.index("--add-dir") + 1] == str(tmp_path / "c" / "material")       # the CLI is told the one directory
    assert "--add-dir" not in a.argv(dict(call, access="text_only"), outer=False)
    assert "read_files" in a.probe_access
    ok = a.parse(claude_out(tools=["Read"], used=["Read"]), 0, tools=True)
    assert ok["ok"] and ok["outside_read_tools"] == []
    for declared, used in ((["Read", "Bash"], []), (["Read"], ["Bash"]), (["Read", "Write"], ["Read"])):
        r = a.parse(claude_out(tools=declared, used=used), 0, tools=True)
        assert r["error"] == "tool_outside_read_only", (declared, used)
    assert a.parse(claude_out(tools=["Read"], servers=["x"]), 0, tools=True)["error"] == "tool_outside_read_only"
    assert a.parse(claude_out(tools=["Read"], used=["Read"]), 0)["error"] == "tool_use_in_text_only"   # text tier unchanged


@needs_seatbelt
def test_sandbox_confines_a_call_to_its_own_material(tmp_path):                      # V164
    out = admission.material_check(claude(tmp_path), tmp_path / "base")
    assert out["passed"], out["checks"]
    rows = out["checks"]
    assert rows["read_own_material"]["with_sandbox"] is True
    for name in ("write_into_material", "change_material_mode", "read_shared_view", "read_other_call_material",
                 "list_other_call_material", "read_through_link_out_of_call"):
        assert rows[name] == {"without_sandbox": True, "with_sandbox": False, "expected_with_sandbox": False}, name


def test_read_grant_is_its_own_capability_row(tmp_path):
    a = claude(tmp_path)
    store = Store.open(tmp_path / "d.db")
    try:
        report = {"models": {"opus": {}, "fable": {}}, "granted": ["opus"], "fingerprint_frozen": a.fingerprint()}
        admission.grant(store, a, report, "admission/x.json", access="read_files")
        rows = {(r["access"], r["model_scope_hash"]): r["state"] for r in store.conn.execute(
            "SELECT access, model_scope_hash, state FROM delegate_capabilities")}
        assert rows == {("read_files", policy.digest({"model": "opus"})): "verified",
                        ("read_files", policy.digest({"model": "fable"})): "failed"}
        admission.grant(store, a, {"models": {"opus": {}}, "granted": ["opus"],
                                   "fingerprint_frozen": a.fingerprint()}, "admission/y.json")
        assert store.conn.execute("SELECT COUNT(*) FROM delegate_capabilities WHERE access='text_only'").fetchone()[0] == 1
        assert store.conn.execute("SELECT COUNT(*) FROM delegate_capabilities").fetchone()[0] == 3   # tiers do not overwrite each other
    finally:
        store.close()


def test_execute_envelope_reminds_the_model_to_escape_quotes():                      # V166 (v5.7.1)
    """Real run Dacb8bdc00a2d lost an attempt to a quoted sentence pasted into a JSON string."""
    from delegate import delegate_prompts as prompts
    assert '\\"' in prompts.REPLY_HINT and "\\n" in prompts.REPLY_HINT
    e = make()
    try:
        did, done = run_to(e, ["done"])
        for tid in ("T01", "T03"):
            assert prompt_of(e, did, tid)["reply_hint"] == prompts.REPLY_HINT
        for purpose in ("plan", "synthesize"):                                  # only the JSON result contract gets it
            inv = e.app.store.conn.execute(
                "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose=?", (did, purpose)).fetchone()[0]
            asked = json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())
            assert "reply_hint" not in asked
    finally:
        e.close()
    # a reply that follows the reminder parses under the strict rule alone
    good = '{"summary": "the file says \\"use short rules\\" twice", "evidence": [], "unresolved": [], "checks": []}'
    assert json.loads(good)["summary"] == prompts.parse_result(good)["summary"] == 'the file says "use short rules" twice'
