"""v5.25, v5.25.1: admission no longer blocks (D92, V391-V397).
A tool, model and tier nobody has checked may be launched unless the service was started
with --require-admission; since v5.25.1 that includes one whose check ran and failed. A runtime
revocation and a tier the adapter does not declare still block. No tool is started and no model is called here.
"""
import shutil
import tempfile
from pathlib import Path

import pytest

from delegate import delegate_policy as policy
from delegate import delegate_server
from delegate.delegate_runner import FakeAdapter
from delegate.delegate_server import App


@pytest.fixture
def tmp_path():
    """A short data root: the control socket lives in it and its path has a length limit."""
    root = Path(tempfile.mkdtemp(prefix="dlg"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


class Cli(FakeAdapter):
    """A terminal-admitted tool with nothing on record."""

    admission_only = True
    test_only = False

    def __init__(self, tool, tiers=("text_only", "read_files")):
        FakeAdapter.__init__(self, tool, ["true"], preverified=False)
        self.probe_access = frozenset(tiers)
        self.accepted_tools = set()


def started(root, adapters=None, **kw):
    adapters = adapters or {t: Cli(t) for t in policy.FORMAL_TOOLS}
    return App(root, 0, adapters=adapters, readmit=False, **kw).start()


def record(app, tool, access, model, state):
    fp = app.adapters[tool].fingerprint()
    app.store.conn.execute(
        "INSERT OR REPLACE INTO delegate_capabilities(tool,version,exe_fingerprint,flags_hash,config_fingerprint,"
        "access,model_scope_hash,method,state,verified_at,evidence_ref) VALUES(?,?,?,?,?,?,?,'model_probe',?,1,'x')",
        (tool, fp["version"], fp["exe_fingerprint"], fp["flags_hash"], fp["config_fingerprint"], access,
         policy.digest({"model": model}), state))
    app.store.conn.commit()


def team_roles(app):
    return list(policy.iter_roles(app.config.get()["roles"]))


# V391
def test_with_admission_required_an_unchecked_team_cannot_start(tmp_path):
    app = started(tmp_path)                                  # the constructor keeps the rule before v5.25
    try:
        caps = app.capabilities()
        assert caps["require_admission"] is True and caps["can_create"] is False and caps["read_modes"] == []
        assert caps["unmet"] and {u["reason"] for u in caps["unmet"]} == {"capability_unverified"}
        assert caps["unverified"] == [] and caps["unverified_by_mode"] == {"copy": [], "text": []}
    finally:
        app.stop()


# V392
def test_without_it_the_unchecked_team_starts_and_is_listed_as_unchecked(tmp_path):
    app = started(tmp_path, require_admission=False)
    try:
        caps = app.capabilities()
        assert caps["require_admission"] is False and caps["can_create"] is True
        assert caps["read_modes"] == ["copy", "text"] and caps["unmet"] == []
        roles = team_roles(app)
        assert [(u["role"], u["tool"], u["model"]) for u in caps["unverified"]] == \
            [(path, r["tool"], r["model"]) for path, r in roles if path != "Coordinator"]
        assert {u["access"] for u in caps["unverified"]} == {"text_only"}
        copy = {u["role"]: u["access"] for u in caps["unverified_by_mode"]["copy"]}
        assert all(a == ("read_files" if path.startswith("Subagents") else "text_only") for path, a in copy.items())
        assert all(t["state"] == "unverified" and t["capabilities"] == [] for t in caps["tools"] if t["formal"])
        scope = {"read_mode": "copy"}
        snapshot = policy.normalize_roles(app.config.get()["roles"])
        assert app.engine._role_capability_ok(scope, snapshot, "Orchestrator")
        assert app.engine._role_capability_ok(scope, snapshot, "Subagents", snapshot["Subagents"][0]["slot_id"])
    finally:
        app.stop()


# V393
def test_a_check_that_ran_and_failed_does_not_block_and_is_named(tmp_path):
    app = started(tmp_path, require_admission=False)
    try:
        path, role = team_roles(app)[0]
        record(app, role["tool"], "text_only", role["model"], "failed")
        caps = app.capabilities()
        assert caps["can_create"] is True and caps["unmet"] == []
        states = {u["role"]: u["state"] for u in caps["unverified"]}
        assert states[path] == "failed" and set(states.values()) == {"failed", "none"}
        app.engine.require_admission = True                  # under the old rule it still blocks
        assert path in [u["role"] for u in app.capabilities()["unmet"]]
        app.engine.require_admission = False
        record(app, role["tool"], "text_only", role["model"], "verified")
        caps = app.capabilities()
        assert caps["can_create"] is True and path not in [u["role"] for u in caps["unverified"]]
    finally:
        app.stop()


# V394
def test_a_runtime_revocation_still_blocks(tmp_path):
    app = started(tmp_path, require_admission=False)
    try:
        path, role = team_roles(app)[0]
        app.engine.mark_capability_stale(role["tool"], "text_only", role["model"])
        caps = app.capabilities()
        assert caps["can_create"] is False and path in [u["role"] for u in caps["unmet"]]
        assert app.engine.capability_state(app.adapters[role["tool"]], "text_only", role["model"]) == "stale"
    finally:
        app.stop()


# V395
def test_a_tier_the_adapter_does_not_declare_is_not_opened(tmp_path):
    adapters = {t: Cli(t, tiers=("text_only",)) for t in policy.FORMAL_TOOLS}
    app = started(tmp_path, adapters, require_admission=False)
    try:
        caps = app.capabilities()
        assert caps["read_modes"] == ["text"] and caps["can_create"] is True
        assert caps["unmet_by_mode"]["copy"] and {u["access"] for u in caps["unmet_by_mode"]["copy"]} == {"read_files"}
    finally:
        app.stop()


# V396
def test_a_checked_team_is_not_listed(tmp_path):
    app = started(tmp_path, require_admission=False)
    try:
        for path, role in team_roles(app):
            record(app, role["tool"], "text_only", role["model"], "verified")
            if path.startswith("Subagents"):
                record(app, role["tool"], "read_files", role["model"], "verified")
        caps = app.capabilities()
        assert caps["can_create"] is True and caps["unverified_by_mode"] == {"copy": [], "text": []}
    finally:
        app.stop()


# V397
def test_the_service_starts_without_the_rule_and_without_checks_of_its_own(tmp_path, monkeypatch):
    seen = []

    class Stop(Exception):
        pass

    def app(root, port, **kw):
        seen.append(kw)
        raise Stop()
    monkeypatch.setattr(delegate_server, "App", app)
    fake = str(Path(__file__).with_name("fake_cli.py"))
    for extra in ([], ["--require-admission"], ["--require-admission", "--no-readmit"], ["--readmit"]):
        with pytest.raises(Stop):
            delegate_server.main(["--data-root", str(tmp_path), "--port", "0", "--fake-cli", fake] + extra)
    assert [(k["require_admission"], k["readmit"]) for k in seen] == \
        [(False, False), (True, True), (True, False), (False, True)]
