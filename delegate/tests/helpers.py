"""Shared test helpers. TEST ONLY: scripted stand-in CLI, temporary directories.

Every test module imports from here, so no test module imports another one for
its helpers. ``Env.close`` checks the engine invariants (``assert_invariants``)
before it stops the service; a test that builds a broken state on purpose sets
``e.check = False``.

A failing test leaves its scene behind: ``Env.close`` moves the temporary directory
(database, call directories, starts.log) to ``KEEP_DIR`` instead of deleting it. When
``Env.wait`` runs out of time it first writes ``live.txt`` there: the thread stacks and
child processes of the moment, which the files alone cannot show afterwards.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from delegate.arena_delegate import ACTIVE, MAX_ACTIVE, TERMINAL
from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App, control_call

FAKE = str(Path(__file__).resolve().parent / "fake_cli.py")
KEEP_DIR = Path(os.environ.get("DELEGATE_TEST_KEEP_DIR") or Path(tempfile.gettempdir()) / "delegate-test-failures")


# ---------------------------------------------------------------- the scene of a failure
def _failing():
    """Whether a failure is on its way out. True inside the ``finally`` of a failing test; a skip is no failure."""
    kind = sys.exc_info()[0]
    return kind is not None and kind.__name__ != "Skipped"


def live_state():
    """Every thread's stack and every process below this one, as text."""
    names = {t.ident: t.name for t in threading.enumerate()}
    out = ["pid %d  %s  python %s  load %s" % (os.getpid(), time.strftime("%F %T"), sys.version.split()[0],
                                                " ".join("%.1f" % x for x in os.getloadavg()))]
    for ident, frame in sys._current_frames().items():
        out.append("\n--- thread %s\n%s" % (names.get(ident, ident), "".join(traceback.format_stack(frame))))
    try:
        text = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,etime=,command="], capture_output=True, text=True,
                              errors="replace", timeout=10).stdout
        rows, below, grown = [line.split(None, 4) for line in text.splitlines()], {str(os.getpid())}, True
        while grown:
            more = {r[0] for r in rows if len(r) > 1 and r[1] in below} - below
            below, grown = below | more, bool(more)
        out.append("--- child processes")
        out += [" ".join(r) for r in rows if r and r[0] in below]
    except (OSError, subprocess.SubprocessError) as exc:
        out.append("--- child processes: unreadable, %r" % exc)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- HTTP and session
def call(app, method, path, body=None, token=None, origin="same", host=None, headers=None):
    url = "http://127.0.0.1:%d%s" % (app.port, path)
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    if origin == "same":
        origin = "http://127.0.0.1:%d" % app.port
    if origin:
        req.add_header("Origin", origin)
    if host:
        req.add_header("Host", host)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), e.headers


def login(app):
    _, req, _ = call(app, "POST", "/api/session/request", {})
    assert control_call(app.root.path, {"op": "approve", "id": req["request_id"]})["ok"]
    status, data, headers = call(app, "POST", "/api/session/claim",
                                 {"request_id": req["request_id"], "challenge": req["challenge"]})
    assert status == 200
    return data["session"], req, headers


# ---------------------------------------------------------------- invariants
def assert_invariants(engine):
    """What must hold at every committed instant, whatever the test did (§5.3, §7, §8.4).

    0. No status was changed along an edge the transition tables do not list.
    1. No transaction is left open on the shared connection.
    2. Every running task, and every claimed or running attempt, has exactly one live call.
    3. Live calls never exceed the global limit.
    4. Neither ledger is negative or above its limit, and both match the call rows.
    5. A finished delegation has no running task and no call still starting or running.
    """
    live = ",".join("'%s'" % s for s in ACTIVE)
    with engine.lock:
        c = engine.conn
        assert engine._tx_depth == 0 and not c.in_transaction, "a transaction was left open"
        for t in c.execute("SELECT delegation_id, id, attempt FROM delegate_tasks WHERE status='running'").fetchall():
            n = c.execute("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND task_id=? "
                          "AND attempt=? AND purpose='execute' AND state IN (%s)" % live,
                          (t["delegation_id"], t["id"], t["attempt"])).fetchone()[0]
            assert n == 1, "running task %s/%s attempt %s has %d live calls" % (
                t["delegation_id"], t["id"], t["attempt"], n)
        for a in c.execute("SELECT delegation_id, task_id, attempt, state FROM delegate_attempts "
                           "WHERE state IN ('claimed','running')").fetchall():
            n = c.execute("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND task_id=? "
                          "AND attempt=? AND state IN (%s)" % live,
                          (a["delegation_id"], a["task_id"], a["attempt"])).fetchone()[0]
            assert n == 1, "%s attempt %s/%s #%s has %d live calls" % (
                a["state"], a["delegation_id"], a["task_id"], a["attempt"], n)
        assert engine._active_count() <= MAX_ACTIVE, "more live calls than the global limit"
        for d in c.execute("SELECT * FROM delegations").fetchall():
            assert min(d["used"], d["reserved"], d["scarce_used"], d["scarce_reserved"]) >= 0, \
                "negative ledger on %s" % d["id"]
            assert d["used"] + d["reserved"] <= d["call_limit"], "call budget exceeded on %s" % d["id"]
            assert d["scarce_used"] + d["scarce_reserved"] <= d["scarce_limit"], \
                "scarce budget exceeded on %s" % d["id"]
            if d["status"] in TERMINAL:
                n = c.execute("SELECT COUNT(*) FROM delegate_tasks WHERE delegation_id=? AND status='running'",
                              (d["id"],)).fetchone()[0]
                assert n == 0, "finished delegation %s has a running task" % d["id"]
                n = c.execute("SELECT COUNT(*) FROM delegate_invocations WHERE delegation_id=? AND state IN "
                              "('starting','running','collecting')", (d["id"],)).fetchone()[0]
                assert n == 0, "finished delegation %s has a call in flight" % d["id"]
        engine._reconcile_ledgers()
        assert engine.illegal_transitions == [], "unlisted state changes: %r" % engine.illegal_transitions


# ---------------------------------------------------------------- one service on a scripted CLI
class Env:
    def __init__(self, scenario=None, tools=("claude", "codex", "antigravity"), timeout=20, review=False,
                 coordination=False):
        self.review = review                 # P2 acceptance: off unless a test asks for it
        self.coordination = coordination     # P2 coordination: likewise
        self.tmp = Path(tempfile.mkdtemp(prefix="dlg"))
        self.log = self.tmp / "starts.log"
        scenario = dict(scenario or {}, log=str(self.log))
        (self.tmp / "scenario.json").write_text(json.dumps(scenario))
        self.work = self.tmp / "project"
        (self.work / "src").mkdir(parents=True)
        (self.work / "src" / "billing.py").write_text("def charge():\n    return 1\n")
        (self.work / "README.md").write_text("# Billing\n")
        (self.work / ".env").write_text("SECRET=1\n")
        (self.work / "logo.bin").write_bytes(b"\0\1\2")
        (self.work / "arena.db").write_bytes(b"x")
        command = [sys.executable, "-B", FAKE, str(self.tmp / "scenario.json")]
        self.adapters = {t: FakeAdapter(t, command) for t in tools}
        self.timeout = timeout
        self.check = True
        self.failed = False                  # set when a wait ran out: keeps the scene even behind a fixture
        self.kept = None                     # where the scene of a failure went
        self.app = App(self.tmp / "root", port=0, adapters=self.adapters, call_timeout=timeout,
                       review=review, coordination=coordination).start()
        self.token = login(self.app)[0]
        self.n = 0

    def close(self):
        failed = self.failed or _failing()
        try:
            if self.check and self.app.ready and self.app.engine is not None:
                assert_invariants(self.app.engine)
        except BaseException:
            failed = True
            raise
        finally:
            try:
                self.app.stop()
            finally:
                if failed:
                    self._keep()
                shutil.rmtree(self.tmp, ignore_errors=True)

    def _keep(self):
        """Move the scene out of the way of the clean-up. Never raises: the test's own failure is what matters."""
        test = os.environ.get("PYTEST_CURRENT_TEST", "unknown").split("::")[-1].split(" ")[0]
        name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in test)[:80]
        try:
            KEEP_DIR.mkdir(parents=True, exist_ok=True)
            target = KEEP_DIR / ("%s-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), name, self.tmp.name))
            shutil.move(str(self.tmp), str(target))
            self.kept = target
            print("scene of the failure kept in %s" % target, file=sys.stderr)
        except Exception as exc:
            print("scene of the failure not kept: %r" % exc, file=sys.stderr)

    def restart(self):
        self.app.stop()
        self.app = App(self.tmp / "root", port=0, adapters=self.adapters, call_timeout=self.timeout,
                       review=self.review, coordination=self.coordination).start()
        self.token = login(self.app)[0]

    def post(self, path, body, key=None):
        self.n += 1
        return call(self.app, "POST", path, body, token=self.token,
                    headers={"Idempotency-Key": key or "k%d" % self.n})[:2]

    def get(self, path):
        return call(self.app, "GET", path, token=self.token)[:2]

    def roles(self, **changes):
        roles = self.get("/api/delegate/config")[1]["roles"]
        roles["Coordinator"] = {"tool": "claude", "model": "opus", "effort": "default", "cost_class": "standard"}
        roles["Synthesizer"]["model"] = "gpt-x"
        roles.update(changes)
        return roles

    def preflight(self, **changes):
        body = {"goal": "Assess the billing refactor", "cwd": str(self.work), "call_limit": 6,
                "scarce_limit": 0, "allow_repair": True, "roles": self.roles()}
        body.update(changes)
        return self.post("/api/delegate/preflight", body)

    def create(self, **changes):
        status, pre = self.preflight(**changes)
        assert status == 200, pre
        status, out = self.post("/api/delegate", {
            "preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
            "call_limit": pre["call_limit"], "scarce_limit": pre["scarce_limit"]})
        assert status == 202, out
        return out["id"]

    def wait(self, did, statuses, seconds=15):
        deadline = time.time() + seconds
        while time.time() < deadline:
            snap = self.get("/api/delegate/" + did)[1]
            if snap["status"] in statuses:
                return snap
            time.sleep(0.05)
        self.failed = True
        try:
            (self.tmp / "live.txt").write_text("waiting for %s on %s, still %s\n%s" % (
                statuses, did, snap["status"], live_state()), encoding="utf-8")
        except Exception as exc:
            print("live state not written: %r" % exc, file=sys.stderr)
        raise AssertionError("still %s: %s" % (snap["status"], snap.get("error")))

    def approve(self, snap, **changes):
        body = {"expected_revision": snap["revision"], "plan_version": snap["plan"]["version"],
                "plan_digest": snap["plan"]["digest"], "call_limit": snap["plan"]["limits"]["call_limit"],
                "scarce_limit": snap["plan"]["limits"]["scarce_limit"]}
        body.update(changes)
        return self.post("/api/delegate/%s/approve" % snap["id"], body)

    def starts(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def ledger(self, did):
        row = self.app.store.conn.execute("SELECT used,reserved FROM delegations WHERE id=?", (did,)).fetchone()
        rows = self.app.store.conn.execute(
            "SELECT state, launch_state FROM delegate_invocations WHERE delegation_id=?", (did,)).fetchall()
        started = sum(1 for r in rows if r["launch_state"] in ("started", "uncertain"))
        open_rows = sum(1 for r in rows if r["state"] in ("reserved", "starting"))
        return row["used"], row["reserved"], started, open_rows


def make(scenario=None, **kw):
    return Env(scenario, **kw)


# ---------------------------------------------------------------- driving a delegation
def url(did, tail=""):
    return "/api/delegate/%s%s" % (did, tail)


def run_to(e, statuses, **create):
    did = e.create(**create)
    e.approve(e.wait(did, ["awaiting_approval"]))
    return did, e.wait(did, statuses)


def wait_for(fn, seconds=10):
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not reached")


def wait_executing(e, n, seconds=10):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if len([s for s in e.starts() if s["purpose"] == "execute" and s["event"] == "start"]) >= n:
            return
        time.sleep(0.05)
    raise AssertionError("executions did not start")


def task(snap, tid):
    return next(t for t in snap["tasks"] if t["id"] == tid)


def set_rule(e, tid, rule):
    """Replace one task's rule. The stand-in CLI may be reading the file, so it is swapped whole."""
    path = e.tmp / "scenario.json"
    data = json.loads(path.read_text())
    data.setdefault("tasks", {})[tid] = rule
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def read_stream(e, did, after, seconds=8):
    req = urllib.request.Request("http://127.0.0.1:%d/api/delegate/stream/%s?after=%s" % (e.app.port, did, after))
    req.add_header("Authorization", "Bearer " + e.token)
    frames, current = [], {}
    with urllib.request.urlopen(req, timeout=seconds) as r:
        assert r.headers.get("Set-Cookie") is None
        for raw in r:
            line = raw.decode().rstrip("\n")
            if not line:
                if current:
                    frames.append(current)
                current = {}
            elif not line.startswith(":"):
                key, _, value = line.partition(": ")
                current[key] = value
    return frames


# ---------------------------------------------------------------- reading what was stored
def report(e, done):
    return e.get(url(done["id"], "/artifacts/" + done["final_artifact_id"]))[1]["text"]


def frozen(e, did):
    row = e.app.store.conn.execute("SELECT frozen_inputs_json FROM delegations WHERE id=?", (did,)).fetchone()
    return {r["task_id"]: r for r in json.loads(row["frozen_inputs_json"])["results"]}


def inputs(e, did, tid):
    row = e.app.store.conn.execute(
        "SELECT input_manifest_json FROM delegate_attempts WHERE delegation_id=? AND task_id=? "
        "ORDER BY attempt DESC", (did, tid)).fetchone()
    return {i["task_id"]: i for i in json.loads(row["input_manifest_json"])["inputs"]}


def prompt_of(e, did, tid):
    inv = e.app.store.conn.execute(
        "SELECT id FROM delegate_invocations WHERE delegation_id=? AND task_id=? ORDER BY attempt DESC",
        (did, tid)).fetchone()[0]
    return json.loads((e.tmp / "root" / "runs" / did / "calls" / inv / "prompt.txt").read_text())
