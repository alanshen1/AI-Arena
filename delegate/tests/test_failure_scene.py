"""A failing test leaves its database, call directories and live state behind; a passing or skipped one leaves nothing."""
import sqlite3

import pytest

from delegate.tests import helpers
from delegate.tests.helpers import make


@pytest.fixture
def keep(tmp_path, monkeypatch):
    monkeypatch.setattr(helpers, "KEEP_DIR", tmp_path / "kept")
    return tmp_path / "kept"


def test_a_wait_that_runs_out_keeps_the_live_state_and_the_database(keep):
    e = make({"tasks": {"T01": {"sleep": 30}}})
    try:
        did = e.create()
        assert e.approve(e.wait(did, ["awaiting_approval"]))[0] == 200
        e.wait(did, ["running"])
        for _ in range(100):
            if any(s.get("purpose") == "execute" for s in e.starts()):
                break
            helpers.time.sleep(0.05)
        with pytest.raises(AssertionError, match="still running"):
            e.wait(did, ["done"], seconds=0.3)
    finally:
        e.close()                                    # no exception is passing here, as behind a fixture
    assert e.kept.parent == keep and not e.tmp.exists()
    live = (e.kept / "live.txt").read_text(encoding="utf-8")
    assert did in live and "still running" in live
    assert "--- thread MainThread" in live and "fake_cli.py" in live.split("--- child processes")[1]
    conn = sqlite3.connect(str(e.kept / "root" / "delegate.db"))
    try:
        assert conn.execute("SELECT COUNT(*) FROM delegations WHERE id=?", (did,)).fetchone()[0] == 1
    finally:
        conn.close()
    assert (e.kept / "root" / "runs" / did).is_dir() and (e.kept / "starts.log").exists()


def test_any_failure_passing_through_close_keeps_the_scene(keep):
    e = make()
    with pytest.raises(AssertionError, match="the test's own"):
        try:
            assert False, "the test's own"
        finally:
            e.close()
    assert e.kept is not None and (e.kept / "scenario.json").exists()


def test_a_pass_and_a_skip_leave_nothing(keep):
    passed, skipped = make(), make()
    passed.close()
    with pytest.raises(pytest.skip.Exception):
        try:
            pytest.skip("not here")
        finally:
            skipped.close()
    assert passed.kept is None and skipped.kept is None
    assert not passed.tmp.exists() and not skipped.tmp.exists() and not keep.exists()


def test_a_scene_that_cannot_be_kept_does_not_hide_the_failure(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(helpers, "KEEP_DIR", blocker / "kept")
    e = make()
    with pytest.raises(AssertionError, match="the test's own"):
        try:
            assert False, "the test's own"
        finally:
            e.close()
    assert e.kept is None and not e.tmp.exists()
