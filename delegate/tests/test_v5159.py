"""v5.15.9: re-admission after a CLI update (D38, V262-V267).
The admission checks themselves are replaced: no tool is started and no model is called.
"""
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from delegate import delegate_admission as admission
from delegate import delegate_policy as policy
from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App
from delegate.delegate_store import Store


@pytest.fixture
def tmp_path():
    """A short data root: the control socket lives in it and its path has a length limit."""
    root = Path(tempfile.mkdtemp(prefix="dlg"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


class Cli(FakeAdapter):
    """A terminal-admitted tool whose build can change, as a real CLI's does."""

    admission_only = True
    test_only = False
    flags_version = 4

    def __init__(self, version="2.0", account="acct"):
        FakeAdapter.__init__(self, "claude", ["true"], preverified=False, account=account)
        self.build = version
        self.accepted_tools = set()

    def fingerprint(self):
        return {"version": self.build, "exe_fingerprint": "exe-" + self.build,
                "flags_hash": "claude-v%d-%s" % (self.flags_version, "+".join(sorted(self.accepted_tools)) or "none"),
                "config_fingerprint": "claude:" + self.account}

    def version(self):
        return self.build


def seed(root, rows, accepted=None):
    """Capability rows as an earlier admission left them: (version, flags, account, access, model, state)."""
    root.mkdir(parents=True, exist_ok=True)
    store = Store.open(root / "delegate.db")
    for n, (version, flags, account, access, model, state) in enumerate(rows):
        store.conn.execute(
            "INSERT INTO delegate_capabilities(tool,version,exe_fingerprint,flags_hash,config_fingerprint,access,"
            "model_scope_hash,method,state,verified_at,evidence_ref) VALUES('claude',?,?,?,?,?,?,'model_probe',?,?,'x')",
            (version, "exe-" + version, flags, "claude:" + account, access, policy.digest({"model": model}), state, 100 + n))
    store.conn.commit()
    store.close()
    if accepted is not None:
        (root / "adapters").mkdir(exist_ok=True)
        (root / "adapters" / "claude.accepted.json").write_text(json.dumps(accepted))


OLD = "claude-v4-mcp:a"
BOTH = [("1.0", OLD, "acct", "text_only", "fable", "verified"), ("1.0", OLD, "acct", "text_only", "opus", "verified"),
        ("1.0", OLD, "acct", "read_files", "opus", "verified")]
ACCEPTED = {"version": "1.0", "accepted_tools": ["mcp:a"]}


def plan(root, adapter):
    store = Store.open(root / "delegate.db")
    try:
        return admission.readmit_plan(store.conn, adapter, policy.default_team(), root / "adapters" / "claude.accepted.json")
    finally:
        store.close()


def scripted(monkeypatch, fail=(), seen=None):
    """Stand-ins for the two tiers: every model passes unless named in ``fail``."""
    def tier(adapter, base, models, log=print):
        if seen is not None:
            seen.append((sorted(adapter.accepted_tools), list(models)))
        granted = [m for m in models if m not in fail]
        return {"models": {m: {} for m in models}, "granted": granted, "passed": granted == list(models),
                "calls": len(models), "fingerprint_frozen": adapter.fingerprint()}
    monkeypatch.setattr(admission, "admit", tier)
    monkeypatch.setattr(admission, "admit_read", tier)


def started(root, adapter, **kw):
    app = App(root, 0, adapters={"claude": adapter}, **kw).start()
    if app._readmit_thread:
        app._readmit_thread.join(20)
    return app


def held(app, adapter):
    fp = adapter.fingerprint()
    return sorted((r[0], r[1]) for r in app.store.conn.execute(
        "SELECT access, state FROM delegate_capabilities WHERE tool='claude' AND version=? AND flags_hash=?",
        (fp["version"], fp["flags_hash"])))


# V262
def test_an_updated_cli_is_planned_for_what_its_previous_build_held(tmp_path):
    seed(tmp_path, BOTH, ACCEPTED)
    got = plan(tmp_path, Cli("2.0"))
    assert got == {"tool": "claude", "from": "1.0", "to": "2.0", "text_only": ["fable", "opus"],
                   "read_files": ["opus"], "accepted_tools": ["mcp:a"]}


# V263
def test_nothing_is_planned_without_an_update_or_beyond_what_was_held(tmp_path):
    seed(tmp_path, BOTH, ACCEPTED)
    assert plan(tmp_path, Cli("1.0")) is None                       # same build: nothing was lost
    assert plan(tmp_path, Cli("2.0", account="other")) is None      # another login was never verified
    probed = Cli("2.0"); probed.admission_only = False
    assert plan(tmp_path, probed) is None                           # probed from the page, not here
    rules = Cli("2.0"); rules.flags_version = 5
    assert plan(tmp_path, rules) is None                            # the sandbox rules changed too
    one = tmp_path / "one"
    seed(one, BOTH[:1], {"version": "0.9", "accepted_tools": ["mcp:a"]})
    got = plan(one, Cli("2.0"))
    assert got["text_only"] == ["fable"] and got["read_files"] == []    # opus was never verified
    assert got["accepted_tools"] == []                              # a list accepted for another build is not carried
    stale = tmp_path / "stale"
    seed(stale, [("1.0", OLD, "acct", "text_only", "fable", "stale")])
    assert plan(stale, Cli("2.0")) is None                          # a revoked grant is not renewed


# V264
def test_the_service_readmits_an_updated_cli_on_start(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    seen, adapter, usable = [], Cli("2.0"), []
    scripted(monkeypatch, seen=seen)
    read = admission.admit_read

    def read_tier(a, base, models, log=print):                     # the text grant is usable by now
        usable.append(app_box[0].engine.has_access(a, "text_only", "fable"))
        return read(a, base, models, log)
    monkeypatch.setattr(admission, "admit_read", read_tier)
    app_box = []
    app = App(tmp_path, 0, adapters={"claude": adapter})
    app_box.append(app)
    app.start()
    app._readmit_thread.join(20)
    try:
        assert usable == [True]
        assert seen == [(["mcp:a"], ["fable", "opus"]), (["mcp:a"], ["opus"])]   # the old list, never a wider one
        assert held(app, adapter) == [("read_files", "verified"), ("text_only", "verified"), ("text_only", "verified")]
        view = [t for t in app.capabilities()["tools"] if t["tool"] == "claude"][0]
        assert view["readmission"]["state"] == "done" and view["readmission"]["from"] == "1.0"
        assert view["capabilities"] == ["read_files", "text_only"]
        assert json.loads((tmp_path / "adapters" / "claude.accepted.json").read_text()) == \
            {"version": "2.0", "accepted_tools": ["mcp:a"]}
    finally:
        app.stop()


# V265
def test_a_failed_readmission_grants_nothing_and_is_not_repeated(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    seen, adapter = [], Cli("2.0")
    scripted(monkeypatch, fail=("fable", "opus"), seen=seen)
    app = started(tmp_path, adapter)
    try:
        assert app.readmission["claude"]["state"] == "failed"
        assert app.readmission["claude"]["error"] == "checks_failed"
        assert held(app, adapter) == [("text_only", "failed"), ("text_only", "failed")]
        assert len(seen) == 1                                       # no read tier after a failed text tier
        assert json.loads((tmp_path / "adapters" / "claude.accepted.json").read_text())["version"] == "1.0"
    finally:
        app.stop()
    again = started(tmp_path, Cli("2.0"))
    try:
        assert again.readmission == {} and len(seen) == 1           # one attempt per build
    finally:
        again.stop()


# V266
def test_readmission_can_be_switched_off(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    seen = []
    scripted(monkeypatch, seen=seen)
    app = started(tmp_path, Cli("2.0"), readmit=False)
    try:
        assert app.readmission == {} and seen == []
        assert [t for t in app.capabilities()["tools"] if t["tool"] == "claude"][0]["readmission"] is None
    finally:
        app.stop()


# V267
def test_a_cli_that_changes_during_the_checks_is_granted_nothing(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    adapter = Cli("2.0")

    def tier(a, base, models, log=print):
        frozen = a.fingerprint()
        a.build = "2.1"                                             # the CLI updated itself mid-run
        return {"models": {m: {} for m in models}, "granted": list(models), "passed": True, "calls": 1,
                "fingerprint_frozen": frozen}
    monkeypatch.setattr(admission, "admit", tier)
    app = started(tmp_path, adapter)
    try:
        assert app.readmission["claude"]["error"] == "changed_during_checks"
        assert not app.store.conn.execute(
            "SELECT 1 FROM delegate_capabilities WHERE version IN ('2.0','2.1') AND state='verified'").fetchone()
    finally:
        app.stop()
