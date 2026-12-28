"""v5.16.2: a shared view found altered ends every way to a report (V304-V306).

v5.16 (M516-003) closed ``D/synthesize``, ``D/resume`` and ``T/retry`` once ``view_compromised``
is set. The early synthesis the user had already asked for was still open: when the flag was set
while the delegation was draining, the drain went on to the Synthesizer and the delegation ended
``done`` with a report.
"""
import json
import os
import threading
from pathlib import Path

from delegate import arena_delegate as ad
from delegate.tests.helpers import make, task, url, wait_executing


def chain(e):
    """An approved T01 -> T02 -> T03 chain: T01 and T03 on the first slot, T02 on the second."""
    roles = e.roles()
    roles["Subagents"][0] = dict(roles["Subagents"][0], tool="claude", model="opus")
    roles["Subagents"][1] = dict(roles["Subagents"][1], tool="codex", model="gpt-x")
    did = e.create(pattern="auto", call_limit=10, roles=roles)
    snap = e.wait(did, ["awaiting_approval"])
    base = dict(snap["plan"]["body"]["tasks"][0])
    slots = [r["slot_id"] for r in snap["roles"] if r["role"] == "Subagents"]
    plan = {"schema_version": 3, "tasks": [
        dict(base, id="T01", slot_id=slots[0], depends_on=[]),
        dict(base, id="T02", slot_id=slots[1], depends_on=["T01"]),
        dict(base, id="T03", slot_id=slots[0], depends_on=["T02"])]}
    assert e.post(url(did, "/plan/preview"), {"plan": plan, "expected_revision": snap["revision"]})[0] == 200
    second = next(r for r in snap["roles"] if r["slot_id"] == slots[1])
    return did, second


def park_after_t01(e):
    """T01 is done and released; T02 waits because its slot's capability went stale."""
    did, second = chain(e)
    assert e.approve(e.get(url(did))[1])[0] == 200
    e.app.engine.mark_capability_stale(second["tool"], "read_files", second["model"])
    mid = e.wait(did, ["needs_attention"])
    assert task(mid, "T01")["status"] == "done"
    return did, second, mid


def restore_capability(e, second):
    with e.app.engine.lock:
        e.app.engine.conn.execute("DELETE FROM delegate_capabilities WHERE state='stale'")
    e.app.engine.clear_stale_capability(second["tool"], "read_files", second["model"])


def alter_view(e, did):
    with e.app.engine.lock:
        run_dir = Path(e.app.engine._row(did)["run_dir"])
    target = next((run_dir / "view").rglob("billing.py"))
    os.chmod(target.parent, 0o755)
    os.chmod(target, 0o644)
    target.write_text("def charge():\n    return 999\n", encoding="utf-8")


def ended(e, did):
    with e.app.engine.lock:
        row = e.app.engine._row(did)
        calls = e.app.engine.conn.execute(
            "SELECT state FROM delegate_invocations WHERE delegation_id=? AND purpose='synthesize'",
            (did,)).fetchall()
    return json.loads(row["scope_json"]), [c["state"] for c in calls]


# ---------------------------------------------------------------- M5162-001 (V304)
def test_v304_view_found_altered_before_a_call_starts_while_draining_ends_without_a_report(monkeypatch):
    e = make()
    try:
        did, second, mid = park_after_t01(e)
        restore_capability(e, second)
        alter_view(e, did)

        # T02 is held at the check it makes before it starts, the user confirms early synthesis,
        # and only then does the check answer.
        entered, go, real = threading.Event(), threading.Event(), ad.workspace.verify_view

        def held(manifest, view):
            entered.set()
            go.wait(10)
            return real(manifest, view)
        monkeypatch.setattr(ad.workspace, "verify_view", held)
        assert e.post(url(did, "/resume"), {"expected_revision": mid["revision"]})[0] == 200
        assert entered.wait(10)
        now = e.get(url(did))[1]
        status, body = e.post(url(did, "/synthesize"), {"expected_revision": now["revision"]})
        assert status == 200 and body["status"] == "draining"
        go.set()

        end = e.wait(did, ["done", "failed", "needs_attention"])
        scope, synth = ended(e, did)
        assert scope.get("view_compromised") is True
        assert end["status"] == "failed" and end["error"]["code"] == "VIEW_COMPROMISED"
        assert synth == []                               # the Synthesizer was never called
        assert task(end, "T02")["reason"] == "view_changed"
    finally:
        e.close()


# ---------------------------------------------------------------- M5162-002 (V305)
def test_v305_view_found_altered_by_a_call_that_ends_after_the_stop_is_recorded():
    # T02 ignores the stop it is sent and still ends with an answer; what it read had been altered.
    e = make({"tasks": {"T02": {"sleep": 1.2, "ignore_sigterm": True}}})
    try:
        did, _ = chain(e)
        assert e.approve(e.get(url(did))[1])[0] == 200
        wait_executing(e, 2)                             # T02 is past the check before its start
        alter_view(e, did)
        now = e.get(url(did))[1]
        assert task(now, "T01")["status"] == "done"
        status, body = e.post(url(did, "/synthesize"), {"expected_revision": now["revision"]})
        assert status == 200 and body["status"] == "draining"

        end = e.wait(did, ["done", "failed", "needs_attention"])
        scope, synth = ended(e, did)
        assert scope.get("view_compromised") is True
        assert end["status"] == "failed" and end["error"]["code"] == "VIEW_COMPROMISED"
        assert synth == []
    finally:
        e.close()


# ---------------------------------------------------------------- M5162-003 (V306)
def test_v306_budget_and_rebind_are_refused_as_the_page_says_once_the_view_is_altered():
    e = make()
    try:
        did, second, mid = park_after_t01(e)
        restore_capability(e, second)
        alter_view(e, did)
        assert e.post(url(did, "/resume"), {"expected_revision": mid["revision"]})[0] == 200
        stuck = e.wait(did, ["needs_attention"])
        assert stuck["reason"] == "view_compromised"
        assert "budget" not in stuck["allowed_actions"] and "rebind" not in stuck["allowed_actions"]

        for path, payload in [
            ("/budget", {"call_limit": 20}),
            ("/rebind", {"role": "Subagents", "slot_id": second["slot_id"],
                         "binding": {"tool": "claude", "model": "opus"}}),
        ]:
            status, body = e.post(url(did, path), dict(payload, expected_revision=stuck["revision"]))
            assert status == 409 and body["error"]["code"] == "STATE_NOT_ALLOWED", (path, status, body)
        after = e.get(url(did))[1]
        assert after["revision"] == stuck["revision"]    # neither command changed anything
        scope, _ = ended(e, did)
        assert not scope.get("rebound_flows")
    finally:
        e.close()
