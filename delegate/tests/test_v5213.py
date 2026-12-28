"""v5.21.3: re-admission after a team change (D74, V354-V359).

The checks of D38 ran once, when the service started. A team saved later could name a
model the installed build was never checked for, and the page then asked for a terminal.
The admission checks are replaced here: no tool is started and no model is called."""
import json
import threading
import time

from delegate import delegate_admission as admission
from delegate import delegate_policy as policy
from delegate.delegate_server import App, ConfigStore
from delegate.tests.helpers import call, login
from delegate.tests.test_v5159 import ACCEPTED, BOTH, OLD, Cli, held, plan, scripted, seed, tmp_path  # noqa: F401


def team_of(model):
    return policy._uniform("claude", model)


def save_team(root, model):
    """The team file as an earlier save left it, before the service starts."""
    root.mkdir(parents=True, exist_ok=True)
    ConfigStore(root / "delegate_config.json").save(team_of(model), 0)


def idle(app, seconds=20):
    end = time.time() + seconds
    while app._readmit_busy and time.time() < end:
        time.sleep(0.01)
    assert not app._readmit_busy


def started(root, adapter, **kw):
    app = App(root, 0, adapters={"claude": adapter}, **kw).start()
    idle(app)
    return app


def post_team(app, token, model):
    _, cfg, _ = call(app, "GET", "/api/delegate/config", token=token)
    status, out, _ = call(app, "POST", "/api/delegate/config",
                          {"version": cfg["version"], "roles": team_of(model)}, token=token)
    assert status == 200, out
    return out


def view_of(app):
    return [t for t in app.capabilities()["tools"] if t["tool"] == "claude"][0]


NEW = "claude-v4-mcp:a"
NOW = {"version": "2.0", "accepted_tools": ["mcp:a"]}


# V354
def test_a_model_the_installed_build_lacks_is_planned_from_the_previous_build(tmp_path):
    seed(tmp_path, BOTH + [("2.0", NEW, "acct", "text_only", "fable", "verified")], NOW)
    got = plan(tmp_path, Cli("2.0"))
    # fable is held under 2.0 already; the list is the one 2.0 runs under, so its rows stay valid
    assert got == {"tool": "claude", "from": "1.0", "to": "2.0", "text_only": ["opus"],
                   "read_files": ["opus"], "accepted_tools": ["mcp:a"]}


# V355
def test_one_attempt_per_build_and_model_and_nothing_beyond_the_previous_build(tmp_path):
    failed = tmp_path / "failed"
    seed(failed, BOTH + [("2.0", NEW, "acct", "text_only", "fable", "verified"),
                         ("2.0", NEW, "acct", "text_only", "opus", "failed")], NOW)
    assert plan(failed, Cli("2.0")) is None                         # opus was tried under 2.0 already
    revoked = tmp_path / "revoked"
    seed(revoked, BOTH[:1] + [("1.0", OLD, "acct", "text_only", "opus", "stale"),
                              ("2.0", NEW, "acct", "text_only", "fable", "verified")], NOW)
    assert plan(revoked, Cli("2.0")) is None                        # a revoked grant is not renewed
    older = tmp_path / "older"
    seed(older, [("0.9", OLD, "acct", "text_only", "opus", "verified"),
                 ("1.0", OLD, "acct", "text_only", "fable", "verified"),
                 ("2.0", NEW, "acct", "text_only", "fable", "verified")], NOW)
    assert plan(older, Cli("2.0")) is None                          # only the build before this one counts
    other = tmp_path / "other"
    seed(other, BOTH + [("2.0", NEW, "acct", "text_only", "fable", "verified"),
                        ("2.0", NEW, "else", "text_only", "opus", "verified")], NOW)
    assert plan(other, Cli("2.0")) is None                          # recorded under 2.0, for another login


# V356
def test_saving_a_team_readmits_the_model_it_brought_in(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    save_team(tmp_path, "fable")
    seen, adapter = [], Cli("2.0")
    scripted(monkeypatch, seen=seen)
    app = started(tmp_path, adapter)
    try:
        assert seen == [(["mcp:a"], ["fable"])]                     # the start checks what the team uses
        assert view_of(app)["readmission"]["cause"] == "update"
        assert not app.engine.has_access(adapter, "text_only", "opus")
        token, _, _ = login(app)
        post_team(app, token, "opus")
        assert app.readmission["claude"]["models"] == ["opus"]      # known before the save is answered
        idle(app)
        assert seen[1:] == [(["mcp:a"], ["opus"]), (["mcp:a"], ["opus"])]     # text tier, then read tier
        view = view_of(app)["readmission"]
        assert (view["state"], view["cause"], view["from"], view["to"]) == ("done", "team", "1.0", "2.0")
        assert app.engine.has_access(adapter, "text_only", "opus")
        assert app.engine.has_access(adapter, "read_files", "opus")
        assert app.engine.has_access(adapter, "text_only", "fable")           # what was held stays held
        assert app.capabilities()["can_create"]
        post_team(app, token, "fable")
        idle(app)
        assert len(seen) == 3                                       # nothing is checked twice
    finally:
        app.stop()


# V357
def test_a_team_saved_after_an_update_nobody_was_checked_for(tmp_path, monkeypatch):
    seed(tmp_path, BOTH[1:], ACCEPTED)                              # only opus was ever verified
    save_team(tmp_path, "fable")
    seen, adapter = [], Cli("2.0")
    scripted(monkeypatch, seen=seen)
    app = started(tmp_path, adapter)
    try:
        assert app.readmission == {} and seen == []                 # the start found nothing to check
        token, _, _ = login(app)
        post_team(app, token, "opus")
        idle(app)
        assert seen == [(["mcp:a"], ["opus"]), (["mcp:a"], ["opus"])]
        assert app.engine.has_access(adapter, "text_only", "opus")
    finally:
        app.stop()


# V358
def test_a_save_during_the_checks_is_taken_up_when_they_end(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    save_team(tmp_path, "fable")
    seen, adapter, gate, entered = [], Cli("2.0"), threading.Event(), threading.Event()
    scripted(monkeypatch, seen=seen)
    text = admission.admit

    def slow(a, base, models, log=print):
        entered.set()
        assert gate.wait(20)
        return text(a, base, models, log)
    monkeypatch.setattr(admission, "admit", slow)
    app = App(tmp_path, 0, adapters={"claude": adapter}).start()
    try:
        assert entered.wait(20)
        token, _, _ = login(app)
        post_team(app, token, "opus")                               # answered while fable is being checked
        assert app.readmission["claude"]["models"] == ["fable"] and seen == []
        gate.set()
        idle(app)
        assert [models for _, models in seen] == [["fable"], ["opus"], ["opus"]]
        assert app.readmission["claude"]["cause"] == "team"
    finally:
        gate.set()
        app.stop()


# V359
def test_checks_that_broke_are_not_started_again_by_the_next_save(tmp_path, monkeypatch):
    seed(tmp_path, BOTH, ACCEPTED)
    save_team(tmp_path, "fable")
    seen, adapter = [], Cli("2.0")
    scripted(monkeypatch, seen=seen)
    app = started(tmp_path, adapter)
    seed(tmp_path / "off", BOTH, ACCEPTED)
    off = started(tmp_path / "off", Cli("2.0"), readmit=False)
    try:
        def broken(a, base, models, log=print):
            seen.append("broken")
            raise RuntimeError("no report")
        monkeypatch.setattr(admission, "admit", broken)
        token, _, _ = login(app)
        post_team(app, token, "opus")
        idle(app)
        assert seen.count("broken") == 1
        assert (app.readmission["claude"]["state"], app.readmission["claude"]["error"]) == ("failed", "internal")
        post_team(app, token, "fable")
        post_team(app, token, "opus")
        idle(app)
        assert seen.count("broken") == 1                            # once per service run when no row was left
        assert not app.engine.has_access(adapter, "text_only", "opus")
        token, _, _ = login(off)                                    # switched off: a save checks nothing
        post_team(off, token, "opus")
        assert off.readmission == {} and not off._readmit_busy
    finally:
        app.stop()
        off.stop()
