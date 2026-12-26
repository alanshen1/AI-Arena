"""v5.9: process exit and service life cycle (V178-V189). Scripted stand-in CLI
only; no model is called.
"""
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from delegate import delegate_launcher
from delegate.arena_delegate import Engine
from delegate.delegate_instance import DataRoot
from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App
from delegate.tests.helpers import FAKE, call, login, make, run_to, task, url, wait_for


@pytest.fixture
def tmp():
    """A short path: the control socket lives under it and AF_UNIX paths are limited to 104 bytes."""
    path = tempfile.mkdtemp(prefix="dlg")
    yield Path(path)
    shutil.rmtree(path, ignore_errors=True)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def left_behind(e, event):
    return [s["pid"] for s in e.starts() if s["event"] == event]


def put_down(pids):
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


# ---------------------------------------------------------------- M59-001 (V178, V179, V180)
def test_what_a_finished_call_left_in_its_process_group_is_ended_before_the_call_is_settled():
    e = make({"tasks": {"T01": {"grandchild": 60}}})
    try:
        did, done = run_to(e, ["done", "needs_attention"])
        pids = left_behind(e, "grandchild")
        assert len(pids) == 1 and done["status"] == "done"            # the call itself was fine
        wait_for(lambda: not alive(pids[0]), seconds=3)
        assert task(done, "T01")["status"] == "done" and e.ledger(did)[:2] == (5, 0)
    finally:
        put_down(left_behind(e, "grandchild"))
        e.close()


def test_a_timeout_kills_the_whole_group_even_when_the_leader_dies_at_the_first_signal():
    e = make({"tasks": {"T01": {"sleep": 60, "grandchild": 60, "grandchild_ignores_term": True}}}, timeout=1)
    try:
        did, snap = run_to(e, ["needs_attention"], pattern="routing")
        pids = left_behind(e, "grandchild")
        assert len(pids) == 1 and task(snap, "T01")["reason"] == "timeout"
        wait_for(lambda: not alive(pids[0]), seconds=3)
        assert e.app.engine._active_count(did) == 0
    finally:
        put_down(left_behind(e, "grandchild"))
        e.close()


def test_a_call_whose_leftover_still_holds_the_launcher_lock_stays_unknown_until_it_is_gone():
    e = make({"tasks": {"T01": {"escape": 60}}})
    try:
        did = e.create(pattern="routing")
        e.approve(e.wait(did, ["awaiting_approval"]))
        conn = e.app.store.conn
        inv = wait_for(lambda: conn.execute(
            "SELECT * FROM delegate_invocations WHERE delegation_id=? AND state='unknown'", (did,)).fetchone())
        pids = left_behind(e, "escaped")
        assert len(pids) == 1 and alive(pids[0])
        snap = e.get(url(did))[1]
        assert task(snap, "T01")["status"] == "running" and snap["concurrency"]["active"] == 1
        call_dir = e.tmp / "root" / "runs" / did / "calls" / inv["id"]
        assert (call_dir / "launcher.lock").exists()                  # nothing was cleaned under a live process
        body = {"invocation_id": inv["id"], "epoch": inv["epoch"]}
        status, out = e.post(url(did, "/recheck"), body)
        assert status == 200 and out["cleared"] is False
        assert out["evidence"]["group_gone"] is True and out["evidence"]["lock_free"] is False
        put_down(pids)
        wait_for(lambda: not alive(pids[0]), seconds=3)
        status, out = e.post(url(did, "/recheck"), body)
        assert status == 200 and out["cleared"] is True
        snap = e.wait(did, ["needs_attention"])
        assert task(snap, "T01")["status"] == "failed" and snap["concurrency"]["active"] == 0
    finally:
        put_down(left_behind(e, "escaped"))
        e.close()


# ---------------------------------------------------------------- M59-002 (V181)
def test_nothing_is_accepted_between_an_accepted_restart_and_the_stop():
    e = make()
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        fired = []
        e.app.on_restart = lambda: fired.append(1)                    # the stop itself is not part of this test
        status, out = e.post("/api/service/restart", {})
        assert status == 202 and out["restarting"]
        assert e.app.ready is False and e.app.stage == "restarting" and e.app.engine.closed
        status, out = e.approve(snap)                                 # arrives before the timer fires
        assert status == 503 and out["error"]["code"] == "NOT_READY", out
        with pytest.raises(Exception) as refused:                     # and the engine refuses on its own
            e.app.engine.approve("local", did, {"_key": "direct", "expected_revision": snap["revision"],
                                                "plan_version": snap["plan"]["version"],
                                                "plan_digest": snap["plan"]["digest"],
                                                "call_limit": snap["plan"]["limits"]["call_limit"],
                                                "scarce_limit": snap["plan"]["limits"]["scarce_limit"]})
        assert getattr(refused.value, "code", None) == "NOT_READY"
        conn = e.app.store.conn
        assert conn.execute("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND "
                            "purpose='execute'", (did,)).fetchone()[0] == 0
        assert conn.execute("SELECT status FROM delegations WHERE id=?", (did,)).fetchone()[0] == "awaiting_approval"
        assert call(e.app, "GET", "/api/status")[1]["stage"] == "restarting"       # the page can still follow it
        wait_for(lambda: fired)
    finally:
        e.close()


# ---------------------------------------------------------------- M59-003 (V182)
def test_the_store_is_closed_only_while_holding_the_engine_lock():
    """A stream or call thread that is inside the store holds the engine lock. Closing
    the connection without it pulls the database from under that thread."""
    e = make()
    did = e.create()
    e.wait(did, ["awaiting_approval"])
    eng, store = e.app.engine, e.app.store
    held, release, seen = threading.Event(), threading.Event(), []

    def reader():                           # e.g. the event stream reading the log
        with eng.lock:
            held.set()
            release.wait(2)
            seen.append(store.conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0])
    real_shutdown, real_close = eng.shutdown, store.close

    def shutdown():                         # the reader gets in right after the engine has shut down
        real_shutdown()
        threading.Thread(target=reader, daemon=True).start()
        assert held.wait(5)
        threading.Timer(0.3, release.set).start()

    def close():
        seen.append("closed")
        real_close()
    eng.shutdown, store.close = shutdown, close
    try:
        e.app.stop()
        assert seen == [1, "closed"], seen                           # the reader finished first
    finally:
        release.set()
        e.check = False
        shutil.rmtree(e.tmp, ignore_errors=True)


# ---------------------------------------------------------------- M59-004 (V183, V184, V185)
@pytest.mark.parametrize("garbage", ["", "{not json", "[]"])
def test_a_damaged_instance_file_blocks_the_service_instead_of_crashing_it(tmp, garbage):
    App(tmp / "root", port=0).start().stop()
    (tmp / "root" / "instance.json").write_text(garbage)
    a = App(tmp / "root", port=0).start()                        # must not raise
    try:
        assert (a.stage, a.error, a.ready) == ("blocked", "INSTANCE_CORRUPT", False)
        status, out, _ = call(a, "GET", "/api/status")
        assert status == 200 and out["stage"] == "blocked" and out["error"] == "INSTANCE_CORRUPT"
        assert call(a, "POST", "/api/session/request", {})[0] == 503
        assert (tmp / "root" / "instance.json").read_text() == garbage      # never rewritten on a guess
    finally:
        a.stop()


def test_an_unexpected_failure_while_starting_blocks_the_service_and_is_logged(tmp, monkeypatch, capsys):
    def broken(self):
        raise RuntimeError("recovery exploded")
    monkeypatch.setattr(Engine, "recover", broken)
    a = App(tmp / "root", port=0).start()
    try:
        assert (a.stage, a.error, a.ready) == ("blocked", "STARTUP_FAILED", False)
        assert call(a, "GET", "/api/status")[1] == {"stage": "blocked", "ready": False, "boot": a.boot_id,
                                                    "error": "STARTUP_FAILED"}
        assert "recovery exploded" in capsys.readouterr().err
    finally:
        a.stop()
    monkeypatch.undo()
    b = App(tmp / "root", port=0).start()                        # the lock and the port were given back
    try:
        assert b.ready and "error" not in call(b, "GET", "/api/status")[1]
    finally:
        b.stop()


def test_identity_and_token_files_are_synced_before_they_replace_the_old_ones(tmp_path, monkeypatch):
    synced, real = [], os.fsync

    def fsync(fd):
        synced.append(os.fstat(fd).st_size)
        return real(fd)
    monkeypatch.setattr(os, "fsync", fsync)
    root = DataRoot(tmp_path / "root")
    root.prepare()
    root.acquire_lock()
    try:
        identity = root.bind_owner()
    finally:
        root.release_lock()
    assert len(synced) == 1 and synced[0] == len(json.dumps(identity))
    assert json.loads(root.identity_path.read_text()) == identity
    monkeypatch.setattr("getpass.getpass", lambda prompt: "t" * 40)
    assert delegate_launcher.store_token(tmp_path / "root", "claude") == 0
    path = tmp_path / "root" / "credentials" / "claude.token"
    assert synced[1:] == [40] and path.read_text() == "t" * 40 and oct(path.stat().st_mode & 0o777) == "0o600"
    assert sorted(p.name for p in path.parent.iterdir()) == ["claude.token"]      # no temporary file left


# ---------------------------------------------------------------- M59-005 (V186)
class SlowIdentity(FakeAdapter):
    """Stands for a CLI whose binary or credential file just changed: computing its
    fingerprint means running ``--version`` and hashing the binary."""

    slow = 0.0
    computed = 0

    def fingerprint(self):
        if self.slow:
            self.computed += 1
            time.sleep(self.slow)
        return super().fingerprint()


def test_a_slow_fingerprint_is_computed_outside_the_engine_lock():
    e = make()
    try:
        e.app.stop()
        command = [sys.executable, "-B", FAKE, str(e.tmp / "scenario.json")]
        e.adapters = {t: SlowIdentity(t, command) for t in ("claude", "codex", "antigravity")}
        e.app = App(e.tmp / "root", port=0, adapters=e.adapters, call_timeout=20).start()
        e.token = login(e.app)[0]
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        slow = e.adapters["claude"]
        slow.slow = 1.0
        worker = threading.Thread(target=lambda: e.approve(snap), daemon=True)
        worker.start()
        wait_for(lambda: slow.computed, seconds=5)                    # the command is computing it now
        began = time.time()
        assert e.get(url(did))[0] == 200                              # needs the engine lock
        waited = time.time() - began
        worker.join(20)
        slow.slow = 0.0
        assert waited < 0.6, "a reader waited %.1fs behind a fingerprint" % waited
        assert slow.computed <= 3, "computed %d times for one command" % slow.computed
        assert e.wait(did, ["done"])["outcome"] == "complete"
    finally:
        e.close()


# ---------------------------------------------------------------- M59-006 (V187)
def test_a_capability_revoked_while_a_call_is_being_prepared_stops_it_before_the_launch():
    e = make()
    try:
        eng, adapter = e.app.engine, e.adapters["claude"]
        did = e.create(pattern="routing")
        snap = e.wait(did, ["awaiting_approval"])
        real, revoked = adapter.prepare, []

        def prepare(call_dir):              # runs after the claim and before the launch permit
            if not revoked:
                revoked.append(1)
                eng.mark_capability_stale("claude", "read_files", "opus")
            return real(call_dir)
        adapter.prepare = prepare
        e.approve(snap)
        snap = e.wait(did, ["needs_attention", "done"])
        assert revoked and snap["status"] == "needs_attention" and snap["reason"] == "capability"
        assert task(snap, "T01")["status"] == "pending" and task(snap, "T01")["wait"] == "capability"
        assert [s["purpose"] for s in e.starts() if s["event"] == "start"] == ["plan"]     # the target never ran
        rows = e.app.store.conn.execute("SELECT state, launch_state FROM delegate_invocations WHERE "
                                        "delegation_id=? AND purpose='execute'", (did,)).fetchall()
        assert [tuple(r) for r in rows] == [("canceled", "not_started")]
        assert e.ledger(did)[:2] == (1, 0) and "resume" in snap["allowed_actions"]
    finally:
        e.close()


# ---------------------------------------------------------------- M59-007 (V188, V189)
def test_an_internal_error_is_answered_with_500_and_leaves_a_trace_in_the_log(capsys):
    e = make()
    try:
        def broken():
            raise RuntimeError("config exploded")
        e.app.config.get = broken
        status, out = e.get("/api/delegate/config")
        assert status == 500 and out["error"]["code"] == "INTERNAL_ERROR"
        err = capsys.readouterr().err
        assert "config exploded" in err and "GET /api/delegate/config" in err and "Traceback" in err
        assert e.token not in err
    finally:
        e.close()


@pytest.mark.parametrize("garbage", ["", "{\"version\": 3, \"roles\"", "[1, 2]"])
def test_a_damaged_team_file_is_named_and_can_be_replaced_from_the_page(garbage):
    e = make()
    try:
        roles = e.roles()
        path = e.tmp / "root" / "delegate_config.json"
        path.write_text(garbage)
        preflight = lambda: e.post("/api/delegate/preflight", {
            "goal": "Assess the billing refactor", "cwd": str(e.work), "call_limit": 6, "scarce_limit": 0,
            "allow_repair": True, "roles": roles})
        status, out = e.get("/api/delegate/config")
        assert status == 500 and out["error"]["code"] == "CONFIG_CORRUPT", out
        assert preflight()[1]["error"]["code"] == "CONFIG_CORRUPT"
        status, out = e.post("/api/delegate/config", {"version": 3, "roles": roles})
        assert status == 500 and out["error"]["code"] == "CONFIG_CORRUPT"         # only version 0 may replace it
        status, out = e.post("/api/delegate/config", {"version": 0, "roles": roles})
        assert status == 200 and out["version"] == 1 and out["saved"] is True, out
        assert json.loads(path.read_text())["version"] == 1
        assert (path.parent / "delegate_config.json.corrupt").read_text() == garbage   # kept for a look
        assert e.get("/api/delegate/config")[0] == 200 and preflight()[0] == 200
    finally:
        e.close()
