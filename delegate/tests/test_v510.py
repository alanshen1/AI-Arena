"""v5.10: what the page needs from the service (V190-V196). The page's own
behaviour is checked in a browser against the stand-in CLI; see the spec.
"""
import threading
import time
import urllib.request

from delegate.tests.helpers import call, make, url, wait_for
from delegate.tests.test_p1_rest import probe_env


# ---------------------------------------------------------------- M510-006 (V190)
def test_an_idle_stream_asks_for_the_status_only():
    e = make()
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])               # nothing will happen until someone approves
        eng = e.app.engine
        real, built = eng.snapshot, []
        eng.snapshot = lambda d: built.append(d) or real(d)
        req = urllib.request.Request("http://127.0.0.1:%d/api/delegate/stream/%s?after=%s" % (
            e.app.port, did, snap["cursor"]), headers={"Authorization": "Bearer " + e.token})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.status == 200
            time.sleep(1.2)                                     # four or five idle rounds of the stream
        eng.snapshot = real
        assert built == [], "the stream built %d full snapshots while idle" % len(built)
        assert eng.status(did) == "awaiting_approval"
    finally:
        e.close()


# ---------------------------------------------------------------- M510-008 (V191)
def test_the_list_pages_by_cursor_and_can_leave_finished_delegations_out():
    e = make()
    try:
        ids = []
        for _ in range(3):
            ids.append(e.create())
            e.wait(ids[-1], ["awaiting_approval"])
        a, b, c = ids                                           # c is the newest
        e.post(url(c, "/cancel"), {})
        e.wait(c, ["canceled"])
        listing = lambda q: e.get("/api/delegations" + q)[1]
        page = listing("?limit=2")
        assert [d["id"] for d in page["items"]] == [c, b] and page["next"]
        rest = listing("?limit=2&before=" + page["next"])
        assert [d["id"] for d in rest["items"]] == [a] and rest["next"] is None
        # the newest one is finished: a console that takes one page and filters it would show nothing
        assert [d["id"] for d in listing("?limit=1")["items"]] == [c]
        active = listing("?active=1&limit=1")
        assert [d["id"] for d in active["items"]] == [b] and active["next"]
        more = listing("?active=1&limit=1&before=" + active["next"])
        assert [d["id"] for d in more["items"]] == [a] and more["next"] is None
        assert [d["id"] for d in listing("?active=1")["items"]] == [b, a]
        assert e.get("/api/delegations?before=nonsense")[0] == 400
        assert e.get("/api/delegations?limit=201")[0] == 400 and e.get("/api/delegations?limit=200")[0] == 200
        assert "scope_json" not in page["items"][0] and page["items"][0]["title"]
    finally:
        e.close()


# ---------------------------------------------------------------- M510-009 (V192)
def test_capabilities_say_which_roles_are_unverified_for_each_read_mode():
    e = probe_env()                                             # codex has to earn every capability
    try:
        e.post("/api/delegate/probes", {"tool": "codex", "access": "text_only", "model": "gpt-x",
                                        "purpose": "admit", "confirm": True})
        wait_for(lambda: e.app.engine.has_access(e.adapters["codex"], "text_only", "gpt-x"))
        roles = e.roles()
        roles["Subagents"][1].update(tool="codex", model="gpt-x")
        version = e.get("/api/delegate/config")[1]["version"]
        assert e.post("/api/delegate/config", {"version": version, "roles": roles})[0] == 200
        caps = e.get("/api/delegate/capabilities")[1]
        assert caps["read_modes"] == ["text"] and caps["unmet"] == []
        by_mode = caps["unmet_by_mode"]
        assert by_mode["text"] == []
        assert [(u["role"], u["tool"], u["access"], u["reason"]) for u in by_mode["copy"]] == [
            ("Subagents[1]", "codex", "read_files", "capability_unverified")]
    finally:
        e.close()


# ---------------------------------------------------------------- M510-010 (V193)
def test_every_response_carries_a_content_security_policy():
    e = make()
    try:
        for path in ("/", "/static/delegate.js", "/api/status", "/api/delegations", "/api/nothing-here"):
            status, _, headers = call(e.app, "GET", path, token=e.token) if path != "/" and not path.startswith(
                "/static") else _raw(e, path)
            csp = headers.get("Content-Security-Policy") or ""
            assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp, (path, status, csp)
            assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
            assert headers.get("X-Frame-Options") == "DENY"
    finally:
        e.close()


def _raw(e, path):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (e.app.port, path))
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.read(), r.headers


# ---------------------------------------------------------------- M510-005 (V196)
def test_a_damaged_team_file_can_be_started_again_from_the_default_team():
    """What the page's repair button sends: no roles of its own, since it could not read any."""
    e = make()
    try:
        path = e.tmp / "root" / "delegate_config.json"
        path.write_text("{\"version\": 3, \"roles\"")
        assert e.post("/api/delegate/config", {"version": 0})[1]["error"]["code"] == "BAD_REQUEST"
        status, out = e.post("/api/delegate/config", {"version": 0, "reset": True})
        assert status == 200 and out["version"] == 1 and out["saved"] is False
        assert [s["slot_id"] for s in out["roles"]["Subagents"]] == ["slot-1", "slot-2", "slot-3"]
        assert e.get("/api/delegate/capabilities")[0] == 200
        assert (path.parent / "delegate_config.json.corrupt").exists()
        # on a file that is fine, the same request is an ordinary stale write
        status, out = e.post("/api/delegate/config", {"version": 0, "reset": True})
        assert status == 409 and out["error"]["code"] == "REVISION_CONFLICT"
    finally:
        e.close()


# ---------------------------------------------------------------- M510-004 (V194)
def test_two_requests_with_one_key_at_the_same_moment_do_the_work_once():
    e = make({"tasks": {"T01": {"sleep": 0.3}, "T02": {"sleep": 0.3}}})
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        body = {"expected_revision": snap["revision"], "plan_version": snap["plan"]["version"],
                "plan_digest": snap["plan"]["digest"], "call_limit": snap["plan"]["limits"]["call_limit"],
                "scarce_limit": snap["plan"]["limits"]["scarce_limit"]}
        gate, answers = threading.Barrier(4), []

        def click():
            gate.wait()
            answers.append(e.post(url(did, "/approve"), body, key="one-click"))
        threads = [threading.Thread(target=click) for _ in range(4)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        assert [s for s, _ in answers] == [200] * 4
        assert len({out["revision"] for _, out in answers}) == 1          # the same stored answer four times
        done = e.wait(did, ["done"])
        assert done["budget"]["used"] == 5 and e.ledger(did)[:2] == (5, 0)
        starts = [s["task"] for s in e.starts() if s["event"] == "start" and s["purpose"] == "execute"]
        assert sorted(starts) == ["T01", "T02", "T03"]
        rows = e.app.store.conn.execute("SELECT COUNT(*) FROM delegate_commands WHERE action='approve'").fetchone()
        assert rows[0] == 1
        status, out = e.post(url(did, "/approve"), dict(body, call_limit=99), key="one-click")
        assert status == 409 and out["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    finally:
        e.close()


# ---------------------------------------------------------------- M510-007 (V195)
def test_the_session_tells_the_page_when_it_ends_and_never_extends_itself():
    e = make()
    try:
        sessions = e.app.sessions
        now = [1000.0]
        sessions.clock = lambda: now[0]
        _, req, _ = call(e.app, "POST", "/api/session/request", {})
        sessions.decide(req["request_id"], True)
        status, claim, _ = call(e.app, "POST", "/api/session/claim",
                                {"request_id": req["request_id"], "challenge": req["challenge"]})
        assert status == 200 and claim["expires_in"] == 1800
        token = claim["session"]
        for _ in range(5):                                      # use does not buy time
            now[0] += 300
            assert call(e.app, "GET", "/api/delegations", token=token)[0] == 200
        now[0] += 301
        assert call(e.app, "GET", "/api/delegations", token=token)[0] == 401
    finally:
        e.close()
