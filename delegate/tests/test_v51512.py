"""v5.15.12: a quota window past its reset is unknown, and an approval records the quota
reading its approver was shown (V277-V279; A09 of the independent review of v5.15.7).
Scripted stand-in CLI only; no account is read and no model is called.
"""
import json
import os
import time

from delegate.tests.helpers import make, url, wait_for

PAST = "2020-01-01T00:00:00Z"


def later(seconds):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


def pool(*windows, name="Main"):
    return {"groups": [{"name": name, "buckets": [
        {"id": wid, "remaining_fraction": fraction, **({"reset_time": reset} if reset else {})}
        for wid, fraction, reset in windows]}]}


def set_quota(e, **change):
    """What the stand-in CLI answers to the next quota read (``quota`` or ``quota_raw``)."""
    path = e.tmp / "scenario.json"
    data = json.loads(path.read_text())
    data.pop("quota", None), data.pop("quota_raw", None)
    data.update(change)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def quota(e, tool="claude"):
    return {t["tool"]: t for t in e.get("/api/delegate/capabilities")[1]["tools"]}[tool]["quota"]


def enable(e, tool="claude"):
    version = e.get("/api/delegate/config")[1]["version"]
    assert e.post("/api/delegate/config", {"version": version, "quota": {"tool": tool, "enabled": True}})[0] == 200


class Clock:
    """The service's clock, movable: a second quota read needs the minimum gap to have passed."""
    def __init__(self, e):
        self.ahead = 0
        e.app.engine.clock = lambda: time.time() + self.ahead


def read(e, clock, tool="claude"):
    """One accepted quota read, waited to its end. Returns the view after it."""
    clock.ahead += 400
    before = e.app.store.conn.execute("SELECT COUNT(*) FROM delegate_quota_reads WHERE state IN "
                                      "('succeeded','failed')").fetchone()[0]
    assert e.post("/api/delegate/quota/refresh", {"tool": tool})[0] == 202
    wait_for(lambda: e.app.store.conn.execute("SELECT COUNT(*) FROM delegate_quota_reads WHERE state IN "
                                              "('succeeded','failed')").fetchone()[0] > before)
    return quota(e, tool)


def shown(e, did, tool="claude"):
    views = e.get(url(did, "/quota"))[1]["quota_views"]
    return next(v for v in views if v["tool"] == tool), [v["credential"] for v in views if v.get("credential")]


def plan_events(e, did):
    return [json.loads(r[0]) for r in e.app.store.conn.execute(
        "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind='plan' ORDER BY seq", (did,))]


def context(e, did):
    approved = [p for p in plan_events(e, did) if p.get("approved")]
    assert len(approved) == 1
    return {c["tool"]: c for c in approved[0]["quota_context"]}


def called_tools(snap):
    return sorted({r["tool"] for r in snap["roles"] if r["path"] != "Coordinator"})


# ---------------------------------------------------------------- M51512-001 (V277)
def test_a_window_whose_reset_has_passed_is_unknown_and_never_the_tightest():
    e = make({"quota": pool(("5h", 0.02, PAST), ("weekly", 0.4, later(86400)))})
    try:
        enable(e)
        clock = Clock(e)
        view = read(e, clock)
        assert view["state"] == "ok" and view["tightest"] == {
            "pool": "Main", "window": "weekly", "remaining_fraction": 0.4, "level": "ok"}
        assert [(w["id"], w.get("expired", False)) for w in view["pools"][0]["windows"]] == [
            ("5h", True), ("weekly", False)]
        set_quota(e, quota=pool(("5h", 0.02, PAST)))                          # nothing left that is still current
        view = read(e, clock)
        assert view["state"] == "ok" and "tightest" not in view and view["expired"] is True
        set_quota(e, quota=pool(("5h", 0.05, later(clock.ahead + 400 + 200)), ("weekly", 1, None)))
        view = read(e, clock)
        assert view["tightest"]["window"] == "5h" and view["tightest"]["level"] == "warning"
        clock.ahead += 300                                                    # the reset passes; nothing is read again
        view = quota(e)
        assert view["tightest"] == {"pool": "Main", "window": "weekly", "remaining_fraction": 1, "level": "ok"}
        assert view["pools"][0]["windows"][0]["expired"] is True
    finally:
        e.close()


# ---------------------------------------------------------------- M51512-002 (V278; V99)
def test_an_approval_records_the_reading_its_approver_was_shown_not_the_latest():
    e = make({"quota": pool(("5h", 0.6, later(7200)))})
    try:
        enable(e)
        clock = Clock(e)
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        assert read(e, clock)["tightest"]["remaining_fraction"] == 0.6
        first, held = shown(e, did)
        assert first["tightest"]["remaining_fraction"] == 0.6 and first["observed_at"] and len(held) == 1
        assert shown(e, did)[1] == held                                       # the same reading, the same credential
        others = [v for v in e.get(url(did, "/quota"))[1]["quota_views"] if v["tool"] != "claude"]
        assert "quota_views" not in e.get(url(did))[1]                        # not part of the snapshot
        assert sorted(v["tool"] for v in others) == [t for t in called_tools(snap) if t != "claude"]
        assert all(v["enabled"] is False and "credential" not in v for v in others)
        set_quota(e, quota=pool(("5h", 0.05, later(7200))))                   # the account drops behind the open page
        assert read(e, clock)["tightest"]["remaining_fraction"] == 0.05
        latest, fresh = shown(e, did)
        assert latest["tightest"]["level"] == "warning" and fresh != held
        current = e.get(url(did))[1]
        assert current["plan"]["digest"] == snap["plan"]["digest"]            # a reading never stales the approval
        status, out = e.approve(current, quota_view=held)                     # approved without looking again
        assert status == 200, out
        seen = context(e, did)
        assert sorted(seen) == called_tools(snap)
        assert seen["claude"] == {"tool": "claude", "seen": "shown", "pool": "Main", "window": "5h",
                                  "remaining_fraction": 0.6, "level": "ok", "state": "ok", "stale": False,
                                  "observed_at": first["observed_at"]}
        assert all(seen[t] == {"tool": t, "seen": "unknown", "why": "missing"} for t in seen if t != "claude")
        assert e.wait(did, ["done"])["budget"]["used"] == 5                   # and the run is what it would have been
        assert "quota" not in json.dumps([p for p in plan_events(e, did) if not p.get("approved")])
    finally:
        e.close()


# ---------------------------------------------------------------- M51512-003 (V279; V86)
def test_a_failed_read_keeps_the_last_reading_with_its_time_and_the_reason():
    e = make({"quota": pool(("5h", 0.05, later(7200)))})
    try:
        enable(e)
        clock = Clock(e)
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        good = read(e, clock)
        set_quota(e, quota_raw="<html>not json</html>")
        failed = read(e, clock)
        assert failed["state"] == "failed" and failed["error"] == "unparseable"
        view, held = shown(e, did)
        assert view["tightest"]["remaining_fraction"] == 0.05 and view["observed_at"] == good["observed_at"]
        assert view["state"] == "failed" and view["error"] == "unparseable"
        assert e.approve(snap, quota_view=held)[0] == 200
        seen = context(e, did)["claude"]
        assert (seen["seen"], seen["remaining_fraction"], seen["level"]) == ("shown", 0.05, "warning")
        assert (seen["state"], seen["error"], seen["observed_at"]) == ("failed", "unparseable", good["observed_at"])
        e.wait(did, ["done"])
    finally:
        e.close()


def test_what_cannot_be_verified_is_recorded_as_unknown_and_never_blocks_the_approval():
    e = make({"quota": pool(("5h", 0.6, later(7200)))})
    try:
        enable(e)
        clock, side = Clock(e), e.app.sidecar
        read(e, clock)
        unknown = lambda why: {"tool": "claude", "seen": "unknown", "why": why}
        for given in (None, {}, "x", [], ["x"], [7, None], ["a.b"]):
            did = e.create()
            snap = e.wait(did, ["awaiting_approval"])
            status, out = e.approve(snap, **({} if given is None else {"quota_view": given}))
            assert status == 200, (given, out)
            assert context(e, did)["claude"] == unknown("missing"), given
            e.wait(did, ["done"])
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        held = shown(e, did)[1]
        actor = e.app.store.conn.execute("SELECT actor FROM delegate_commands LIMIT 1").fetchone()[0]
        tools = called_tools(snap)
        claude = lambda rows: next(r for r in rows if r["tool"] == "claude")
        assert claude(side.witness_quota(actor, held, tools))["seen"] == "shown"
        body, _, mac = held[0].partition(".")
        forged = [body[:-2] + ("AA" if body[-2:] != "AA" else "BB") + "." + mac]
        assert claude(side.witness_quota(actor, forged, tools)) == unknown("missing")
        assert claude(side.witness_quota("someone-else", held, tools)) == unknown("other_operator")
        assert side.witness_quota(actor, held, ["codex"]) == [{"tool": "codex", "seen": "unknown", "why": "missing"}]
        e.adapters["claude"].account = "another-account"                      # the login switched after the page drew
        view, none = shown(e, did)
        assert view["enabled"] is False and "tightest" not in view and none == []
        assert e.approve(e.get(url(did))[1], quota_view=held)[0] == 200
        assert context(e, did)["claude"] == unknown("account_changed")
        e.adapters["claude"].account = "test-account"
        e.wait(did, ["done"])
    finally:
        e.close()
