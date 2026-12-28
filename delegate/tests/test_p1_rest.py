"""Remaining P1 interfaces: recheck of unknown exits, clone, delete, probes,
quota reads, and the upgrade-failure drill. Scripted stand-in CLI only.
"""
import json
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path

import pytest

from delegate import delegate_store as store
from delegate.delegate_runner import FakeAdapter, Launch
from delegate.delegate_server import App
from delegate.tests.helpers import Env, FAKE, login, make, run_to, task, url, wait_executing, wait_for


# ---------------------------------------------------------------- D/recheck (V63 case 4, V73)
def test_unknown_exit_keeps_its_slot_until_machine_evidence_clears_it(monkeypatch):
    e = make({"tasks": {"T01": {"sleep": 60}}}, timeout=1)
    try:
        monkeypatch.setattr(Launch, "terminate", lambda self: False)      # the kill cannot be confirmed
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        conn = e.app.store.conn
        inv = wait_for(lambda: conn.execute(
            "SELECT * FROM delegate_invocations WHERE delegation_id=? AND state='unknown'", (did,)).fetchone())
        snap = e.wait(did, ["running"])
        assert task(snap, "T01")["status"] == "running" and task(snap, "T02")["status"] == "done"
        assert snap["concurrency"]["active"] == 1                         # still counted as in flight
        used = snap["budget"]["used"]
        body = {"invocation_id": inv["id"], "epoch": inv["epoch"]}
        status, out = e.post(url(did, "/recheck"), body)
        assert status == 200 and out["cleared"] is False and out["evidence"]["pid_gone"] is False
        assert e.get(url(did))[1]["concurrency"]["active"] == 1           # a claim alone releases nothing
        assert e.post(url(did, "/recheck"), dict(body, epoch=99))[0] == 409

        os.killpg(json.loads(inv["process_identity_json"])["pgid"], signal.SIGKILL)
        time.sleep(0.3)
        status, out = e.post(url(did, "/recheck"), body)
        assert status == 200 and out["cleared"] is True
        snap = e.wait(did, ["needs_attention"])
        row = conn.execute("SELECT state, launch_state, clearance_json FROM delegate_invocations WHERE id=?",
                           (inv["id"],)).fetchone()
        assert (row["state"], row["launch_state"]) == ("failed", "started") and row["clearance_json"]
        assert snap["budget"]["used"] == used and snap["concurrency"]["active"] == 0
        assert task(snap, "T01")["status"] == "failed" and task(snap, "T01")["allowed_actions"] == ["retry"]
        assert e.post(url(did, "/recheck"), body)[0] == 409               # nothing left to clear
    finally:
        e.close()


# ---------------------------------------------------------------- D/clone (V76)
def test_clone_only_prefills():
    e = make({"tasks": {"T01": {"fail": True}}})
    try:
        did, _ = run_to(e, ["needs_attention"])
        e.post(url(did, "/cancel"), {})
        e.wait(did, ["canceled"])
        before = len(e.app.store.list_delegations())
        starts = len(e.starts())
        status, pre = e.post(url(did, "/clone"), {})
        assert status == 200 and pre["source_id"] == did and pre["goal"] == "Assess the billing refactor"
        assert pre["pattern"] == "auto" and len(pre["task_draft"]) == 3 and "preflight_digest" not in pre
        assert len(e.app.store.list_delegations()) == before and len(e.starts()) == starts
        assert e.post("/api/delegate", {"preflight_id": "Pold", "preflight_digest": "sha256:old",
                                        "call_limit": 6, "scarce_limit": 0})[0] == 409
    finally:
        e.close()


# ---------------------------------------------------------------- D/delete (V66, V77, V78)
def test_purge_files_keeps_the_report_and_marks_the_rest_gone():
    e = make()
    try:
        did, done = run_to(e, ["done"])
        run_dir = e.tmp / "root" / "runs" / did
        status, pre = e.get(url(did, "/delete-preview"))
        assert status == 200 and pre["mode"] == "purge_files" and "view" in pre["paths"] and "calls" in pre["paths"]
        assert e.post(url(did, "/delete"), {"mode": "purge_files", "delete_digest": "sha256:x"})[0] == 409
        key = "del-purge"
        status, out = e.post(url(did, "/delete"), {"mode": "purge_files", "delete_digest": pre["delete_digest"]}, key)
        assert status == 202
        status, again = e.post(url(did, "/delete"), {"mode": "purge_files", "delete_digest": pre["delete_digest"]}, key)
        assert status == 200 and again["state"] == "done"                 # same key after the files are gone
        assert not (run_dir / "view").exists() and not (run_dir / "calls").exists()
        gone = [a for a in pre["artifact_ids"]]
        assert done["final_artifact_id"] not in gone and len(gone) == 8       # three results, five activity logs
        assert e.get(url(did, "/artifacts/" + gone[0]))[0] == 410
        assert "## 证据索引" in e.get(url(did, "/artifacts/" + done["final_artifact_id"]))[1]["text"]
        assert e.get(url(did))[1]["status"] == "done"
    finally:
        e.close()


def test_delete_all_removes_rows_and_files_but_only_for_finished_work():
    e = make({"tasks": {"T01": {"sleep": 30}}})
    try:
        live = e.create()
        e.approve(e.wait(live, ["awaiting_approval"]))
        assert e.get(url(live, "/delete-preview?mode=delete_all"))[0] == 409
        with pytest.raises(sqlite3.IntegrityError):                       # the trigger also guards direct SQL
            e.app.store.conn.execute("DELETE FROM delegations WHERE id=?", (live,))
        e.post(url(live, "/cancel"), {})
        e.wait(live, ["canceled"])
        other = e.create(pattern="routing", call_limit=3)
        e.wait(other, ["awaiting_approval"])
        pre = e.get(url(live, "/delete-preview?mode=delete_all"))[1]
        status, out = e.post(url(live, "/delete"), {"mode": "delete_all", "delete_digest": pre["delete_digest"]}, "del-all")
        assert status == 202
        assert e.get(url(live))[0] == 404 and not (e.tmp / "root" / "runs" / live).exists()
        conn = e.app.store.conn
        for table in ("delegate_tasks", "delegate_invocations", "delegate_attempts", "delegate_events",
                      "delegate_plans", "delegate_artifacts"):
            assert conn.execute("SELECT COUNT(*) FROM %s WHERE delegation_id=?" % table, (live,)).fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        kept = conn.execute("SELECT COUNT(*) FROM delegate_commands WHERE delegation_id IS NULL AND action IN "
                            "('approve','cancel','delete')").fetchone()[0]
        assert kept >= 3                                                  # receipts survive with a NULL link
        assert e.post(url(live, "/delete"), {"mode": "delete_all", "delete_digest": pre["delete_digest"]},
                      "del-all")[1]["state"] == "done"
        assert e.get(url(other))[1]["status"] == "awaiting_approval"      # the neighbour is untouched
    finally:
        e.close()


def test_interrupted_cleanup_is_finished_at_the_next_start():
    e = make()
    try:
        did, _ = run_to(e, ["done"])
        from delegate import delegate_admin as admin
        pre = e.get(url(did, "/delete-preview?mode=delete_all"))[1]
        real = admin.finish_deletions
        admin.finish_deletions = lambda engine: 0                         # "crash" after the database commit
        try:
            assert e.post(url(did, "/delete"), {"mode": "delete_all", "delete_digest": pre["delete_digest"]},
                          "del-crash")[0] == 202
        finally:
            admin.finish_deletions = real
        run_dir = e.tmp / "root" / "runs" / did
        assert run_dir.exists()
        e.restart()
        assert not run_dir.exists()
        row = e.app.store.conn.execute("SELECT state FROM delegate_deletions WHERE delegation_id=?", (did,)).fetchone()
        assert row["state"] == "done"
    finally:
        e.close()


# ---------------------------------------------------------------- probes (V64)
def probe_env(scenario=None):
    e = Env(scenario)
    e.app.stop()
    command = [sys.executable, "-B", FAKE, str(e.tmp / "scenario.json")]
    e.adapters = {t: FakeAdapter(t, command, preverified=(t != "codex")) for t in ("claude", "codex", "antigravity")}
    e.app = App(e.tmp / "root", port=0, adapters=e.adapters, call_timeout=20).start()
    e.token = login(e.app)[0]
    return e


def test_probe_grants_exactly_what_it_tested():
    e = probe_env()
    try:
        roles = e.roles()
        roles["Subagents"][0].update(tool="codex", model="gpt-x")
        unmet = e.preflight(roles=roles)[1]["unmet"]
        assert {u["role"] for u in unmet} == {"Subagents[0]", "Synthesizer"}
        body = {"tool": "codex", "access": "read_files", "model": "gpt-x", "purpose": "admit codex", "confirm": True}
        assert e.post("/api/delegate/probes", dict(body, confirm=False))[0] == 422
        status, first = e.post("/api/delegate/probes", body, "probe-1")
        assert status == 202
        assert e.post("/api/delegate/probes", body, "probe-1")[1]["probe_id"] == first["probe_id"]   # double click
        wait_for(lambda: e.get("/api/delegate/probes/" + first["probe_id"])[1]["state"] == "succeeded")
        assert len([s for s in e.starts() if s["purpose"] == "probe"]) == 1
        unmet = e.preflight(roles=roles)[1]["unmet"]
        assert [u["role"] for u in unmet] == ["Synthesizer"]              # text_only was not probed
        e.post("/api/delegate/probes", dict(body, access="text_only"))
        wait_for(lambda: e.preflight(roles=roles)[1]["unmet"] == [])
        roles["Subagents"][0]["model"] = "gpt-other"                     # a different model is not covered
        assert [u["role"] for u in e.preflight(roles=roles)[1]["unmet"]] == ["Subagents[0]"]
        conn = e.app.store.conn
        assert conn.execute("SELECT COUNT(*) FROM delegate_invocations").fetchone()[0] == 0   # own table only
        assert conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0] == 0
        tools = {t["tool"]: t for t in e.get("/api/delegate/capabilities")[1]["tools"]}
        assert tools["codex"]["capabilities"] == ["read_files", "text_only"]
    finally:
        e.close()


def test_failed_probe_grants_nothing_and_active_probe_is_exclusive():
    e = probe_env({"probe": {"sleep": 1.0, "fail": True}})
    try:
        body = {"tool": "codex", "access": "read_files", "model": "gpt-x", "purpose": "admit", "confirm": True}
        first = e.post("/api/delegate/probes", body)[1]
        status, out = e.post("/api/delegate/probes", body)
        assert status == 409 and out["error"]["code"] == "PROBE_ACTIVE"
        assert out["error"]["details"]["probe_id"] == first["probe_id"]
        assert e.post("/api/delegate/probes", dict(body, access="text_only"))[0] == 202   # other capability may run
        assert e.get("/api/delegate/capabilities")[1]["concurrency"]["active"] == 2        # shares the global limit
        wait_for(lambda: e.get("/api/delegate/probes/" + first["probe_id"])[1]["state"] == "failed")
        assert e.app.store.conn.execute("SELECT COUNT(*) FROM delegate_capabilities").fetchone()[0] == 0
        assert e.post("/api/delegate/probes", dict(body, tool="grok"))[0] == 422
    finally:
        e.close()


def test_probe_can_be_cancelled():
    e = probe_env({"probe": {"sleep": 30}})
    try:
        body = {"tool": "codex", "access": "read_files", "model": "gpt-x", "purpose": "admit", "confirm": True}
        pid = e.post("/api/delegate/probes", body)[1]["probe_id"]
        wait_for(lambda: e.get("/api/delegate/probes/" + pid)[1]["state"] == "running")
        e.post("/api/delegate/probes/%s/cancel" % pid, {})
        wait_for(lambda: e.get("/api/delegate/probes/" + pid)[1]["state"] == "canceled")
        assert e.app.store.conn.execute("SELECT COUNT(*) FROM delegate_capabilities").fetchone()[0] == 0
        assert e.get("/api/delegate/capabilities")[1]["concurrency"]["active"] == 0
    finally:
        e.close()


# ---------------------------------------------------------------- quota (V85, V117 part, V143 part)
def quota(e, tool="claude"):
    return {t["tool"]: t for t in e.get("/api/delegate/capabilities")[1]["tools"]}[tool]["quota"]


def enable(e, tool="claude", on=True):
    version = e.get("/api/delegate/config")[1]["version"]
    return e.post("/api/delegate/config", {"version": version, "quota": {"tool": tool, "enabled": on}})


def test_quota_is_off_by_default_and_reads_no_material():
    e = make()
    try:
        assert quota(e) == {"tool": "claude", "supported": True, "enabled": False, "state": "unknown", "pools": []}
        status, out = e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        assert status == 409 and out["error"]["code"] == "QUOTA_DISABLED" and e.starts() == []
        assert e.post("/api/delegate/quota/refresh", {"tool": "grok"})[1]["error"]["code"] == "QUOTA_UNSUPPORTED"
        assert enable(e)[0] == 200
        status, out = e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        assert status == 202
        view = wait_for(lambda: quota(e) if quota(e)["state"] == "ok" else None)
        assert view["tightest"] == {"pool": "Main models", "window": "weekly", "remaining_fraction": 0.06,
                                    "level": "warning"}
        full = next(p for p in view["pools"] if p["pool"] == "Other models")
        assert full["valid"] and full["windows"][0]["reset_time"] is None      # full without a reset time is valid
        status, again = e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        assert status == 200 and again["state"] == "throttled"                 # 60 s minimum gap
        assert quota(e, "codex")["enabled"] is False                            # per tool and account
        assert e.app.store.conn.execute("SELECT COUNT(*) FROM delegate_events").fetchone()[0] == 0
        conn = e.app.store.conn
        stored = conn.execute("SELECT windows_json FROM delegate_quota_snapshots").fetchone()[0]
        assert "account" not in stored and "token" not in stored
        e.adapters["claude"].account = "another-account"                        # login switched
        assert quota(e)["enabled"] is False and quota(e)["state"] == "unknown"
        assert e.post("/api/delegate/quota/refresh", {"tool": "claude"})[0] == 409
        e.adapters["claude"].account = "test-account"
        assert enable(e, on=False)[0] == 200
        assert quota(e)["enabled"] is False
    finally:
        e.close()


def test_partial_and_broken_quota_never_show_as_zero_or_full():
    e = make({"quota": {"groups": [
        {"name": "Good", "buckets": [{"id": "5h", "remaining_fraction": 0.4, "reset_time": "2099-12-19T18:00:00Z"}]},
        {"name": "Out of range", "buckets": [{"id": "5h", "remaining_fraction": 1.7, "reset_time": "x"}]},
        {"name": "No reset", "buckets": [{"id": "5h", "remaining_fraction": 0.5}]}]}})
    try:
        enable(e)
        e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        view = wait_for(lambda: quota(e) if quota(e)["state"] != "unknown" else None)
        assert view["state"] == "partial" and view["tightest"]["pool"] == "Good"
        assert [(p["pool"], p["valid"], p["windows"]) for p in view["pools"][1:]] == [
            ("Out of range", False, []), ("No reset", False, [])]
    finally:
        e.close()
    e = make({"quota_raw": "<html>not json</html>"})
    try:
        enable(e)
        e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        view = wait_for(lambda: quota(e) if quota(e)["state"] == "failed" else None)
        assert view["error"] == "unparseable" and view["pools"] == [] and "tightest" not in view
    finally:
        e.close()


def test_quota_does_not_change_approval_or_budget():
    e = make()
    try:
        enable(e)
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        e.post("/api/delegate/quota/refresh", {"tool": "claude"})
        wait_for(lambda: quota(e)["state"] == "ok")
        fresh = e.get(url(did))[1]
        assert fresh["plan"]["digest"] == snap["plan"]["digest"] and fresh["budget"] == snap["budget"]
        assert e.approve(snap)[0] == 200                                        # a low reading never blocks (D7)
        assert e.wait(did, ["done"])["budget"]["used"] == 5
    finally:
        e.close()


# ---------------------------------------------------------------- upgrade failure drill (V39, V61)
def test_failed_migration_rolls_back_whole_segment_and_leaves_data(tmp_path, monkeypatch):
    db = tmp_path / "delegate.db"
    s = store.Store.open(db)
    s.conn.execute(
        "INSERT INTO delegations(id,created_at,updated_at,goal,cwd,run_dir,status,phase,scope_json,roles_json,"
        "call_limit) VALUES('D1',0,0,'keep me','/w','/r','planning','planning','{}','{}',5)")
    s.close()
    broken = tmp_path / "schema"
    broken.mkdir()
    good = (store.SCHEMA_DIR / "002_collaboration.sql").read_text()
    (broken / "002_collaboration.sql").write_text(good.replace(
        "INSERT INTO delegate_schema_versions VALUES (2,'collaboration');", "INSERT INTO no_such_table VALUES (1);"))
    for name in ("001_readonly.sql", "003_application.sql"):
        (broken / name).write_text((store.SCHEMA_DIR / name).read_text())
    monkeypatch.setattr(store, "SCHEMA_DIR", broken)
    conn = store.connect(db)
    before = sorted(store._tables(conn))
    columns = [r[1] for r in conn.execute("PRAGMA table_info(delegate_tasks)")]
    with pytest.raises(sqlite3.OperationalError):
        store.migrate(conn, 3)
    assert sorted(store._tables(conn)) == before                               # nothing half-installed
    assert [r[1] for r in conn.execute("PRAGMA table_info(delegate_tasks)")] == columns
    assert store.installed_versions(conn) == [(1, "readonly")]
    assert conn.execute("SELECT goal FROM delegations").fetchone()[0] == "keep me"
    monkeypatch.undo()
    assert store.migrate(conn, 3)["applied"] == [2, 3]                         # the fixed build then succeeds
    assert conn.execute("SELECT goal FROM delegations").fetchone()[0] == "keep me"
    conn.close()
    assert not Path(str(tmp_path / "arena.db")).exists()                       # Compare is never touched
