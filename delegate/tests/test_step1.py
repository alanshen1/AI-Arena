"""Step 1 of §12: independent start, own database, session boundary, team rules.

Run from the project root:  python3 -m pytest delegate/tests -q
Uses only temporary directories. Never opens arena.db or Compare files.
"""
import json
import shutil
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from delegate import delegate_policy as policy
from delegate import delegate_store as store
from delegate.delegate_instance import DataRoot, DataRootOverlap, InstanceLocked
from delegate.delegate_server import App, SessionManager, ApiError, control_call
from delegate.tests.helpers import call, login

SPEC = Path(__file__).resolve().parents[2] / "DELEGATE_DESIGN" / "DELEGATE_DESIGN.v5.15.2.md"


@pytest.fixture
def tmp():
    path = tempfile.mkdtemp(prefix="dlg")
    yield Path(path)
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def app(tmp):
    a = App(tmp / "root", port=0).start()
    yield a
    a.stop()


# ---------------------------------------------------------------- storage
def test_schema_files_match_spec():
    if not SPEC.exists():
        pytest.skip("spec not present")
    import re
    blocks = re.findall(r"```sql\n(.*?)```", SPEC.read_text(encoding="utf-8"), re.S)
    files = [(store.SCHEMA_DIR / name).read_text(encoding="utf-8") for _, _, name in store.SEGMENTS]
    assert blocks == files


def test_fresh_database_installs_only_p1(tmp):
    s = store.Store.open(tmp / "delegate.db")
    assert s.versions() == [(1, "readonly")]
    tables = store._tables(s.conn)
    assert "delegations" in tables and "delegate_coordination" not in tables
    assert all(t == "delegations" or t.startswith("delegate_") for t in tables)
    settings = s.settings()
    assert settings["foreign_keys"] == 1 and settings["synchronous"] >= 2
    assert settings["journal_mode"] == "wal"
    if sys.platform == "darwin":
        assert settings["fullfsync"] == 1
    assert s.list_delegations() == []
    s.close()


def test_migration_is_idempotent_and_staged(tmp):
    db = tmp / "delegate.db"
    store.Store.open(db).close()
    conn = store.connect(db)
    assert store.migrate(conn, 1)["applied"] == []
    assert store.migrate(conn, 3)["applied"] == [2, 3]
    assert store.migrate(conn, 3)["applied"] == []
    assert [v for v, _ in store.installed_versions(conn)] == [1, 2, 3]
    conn.close()


def test_foreign_database_is_refused_untouched(tmp):
    db = tmp / "other.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE outputs (id INTEGER)")
    c.commit(); c.close()
    with pytest.raises(store.UnrecognizedDatabase):
        store.Store.open(db)
    c = sqlite3.connect(db)
    assert [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")] == ["outputs"]
    c.close()


def test_newer_schema_is_refused(tmp):
    db = tmp / "delegate.db"
    store.Store.open(db).close()
    c = sqlite3.connect(db)
    c.execute("INSERT INTO delegate_schema_versions VALUES (9,'future')")
    c.commit(); c.close()
    with pytest.raises(store.SchemaTooNew):
        store.Store.open(db)


def test_budget_limit_cannot_decrease(tmp):
    s = store.Store.open(tmp / "delegate.db")
    s.conn.execute(
        "INSERT INTO delegations(id,created_at,updated_at,goal,cwd,run_dir,status,phase,"
        "scope_json,roles_json,call_limit) VALUES('D1',0,0,'g','/w','/r','planning','planning','{}','{}',5)")
    with pytest.raises(sqlite3.IntegrityError):
        s.conn.execute("UPDATE delegations SET call_limit=4")
    with pytest.raises(sqlite3.IntegrityError):
        s.conn.execute("INSERT INTO delegations(id,created_at,updated_at,goal,cwd,run_dir,status,phase,"
                       "scope_json,roles_json,call_limit) VALUES('D2',0,0,'g','/w','/r2','planning','planning','{}','{}',2)")
    s.close()


# ---------------------------------------------------------------- instance
def test_second_instance_cannot_lock_or_write(tmp):
    first = App(tmp / "root", port=0).start()
    try:
        before = (tmp / "root" / "delegate.db").stat().st_mtime_ns
        second = App(tmp / "root", port=0)
        with pytest.raises(InstanceLocked):
            second.start()
        assert second.store is None
        assert (tmp / "root" / "delegate.db").stat().st_mtime_ns == before
        assert first.ready
    finally:
        first.stop()


def test_data_root_must_not_overlap_compare(tmp):
    (tmp / "arena.db").write_bytes(b"")
    with pytest.raises(DataRootOverlap):
        DataRoot(tmp / "inside").prepare()
    assert not (tmp / "inside").exists()


def test_restart_reuses_database(tmp):
    a = App(tmp / "root", port=0).start()
    instance = a.root.identity["instance_id"]
    boot = a.boot_id
    a.stop()
    b = App(tmp / "root", port=0).start()
    try:
        assert b.ready and b.root.identity["instance_id"] == instance and b.boot_id != boot
        assert b.store.versions() == [(1, "readonly")]
    finally:
        b.stop()


# ---------------------------------------------------------------- sessions
def test_shell_and_status_are_public_without_business_data(app):
    status, body, headers = call(app, "GET", "/api/status", origin=None)
    assert status == 200 and body["ready"] is True and set(body) == {"stage", "ready", "boot"}
    assert headers.get("Set-Cookie") is None
    assert call(app, "GET", "/api/delegations", origin=None)[0] == 401
    assert call(app, "GET", "/api/delegate/config", origin=None)[0] == 401


def test_login_needs_local_confirmation_and_is_single_use(app):
    _, req, _ = call(app, "POST", "/api/session/request", {})
    claim = {"request_id": req["request_id"], "challenge": req["challenge"]}
    assert call(app, "POST", "/api/session/claim", claim)[0] == 202          # not confirmed yet
    wrong = dict(claim, challenge="x" * 43)
    assert call(app, "POST", "/api/session/claim", wrong)[0] == 403
    assert control_call(app.root.path, {"op": "pending"})["pending"][0]["request_id"] == req["request_id"]
    assert control_call(app.root.path, {"op": "approve", "id": req["request_id"]})["ok"]
    status, data, headers = call(app, "POST", "/api/session/claim", claim)
    assert status == 200 and data["boot"] == app.boot_id
    assert headers.get("Set-Cookie") is None
    assert call(app, "POST", "/api/session/claim", claim)[0] == 403          # replay
    assert call(app, "GET", "/api/delegations", token=data["session"])[0] == 200
    assert call(app, "POST", "/api/session/logout", {}, token=data["session"])[0] == 200
    assert call(app, "GET", "/api/delegations", token=data["session"])[0] == 401


def test_denied_and_expired_logins_never_become_sessions():
    now = [1000.0]
    sm = SessionManager("b1", clock=lambda: now[0])
    r = sm.request("http://127.0.0.1:1")
    assert sm.decide(r["request_id"], False)
    with pytest.raises(ApiError):
        sm.claim(r["request_id"], r["challenge"])
    r = sm.request("http://127.0.0.1:1")
    sm.decide(r["request_id"], True)
    now[0] += 61
    with pytest.raises(ApiError):
        sm.claim(r["request_id"], r["challenge"])
    r = sm.request("http://127.0.0.1:1")
    sm.decide(r["request_id"], True)
    token = sm.claim(r["request_id"], r["challenge"])["session"]
    assert sm.check(token) == "local"
    now[0] += 30 * 60 + 1
    assert sm.check(token) is None
    for _ in range(5):
        sm.request("o")
    with pytest.raises(ApiError) as e:
        sm.request("o")
    assert e.value.status == 429


def test_origin_host_and_url_credentials_are_rejected(app):
    token, _, _ = login(app)
    assert call(app, "POST", "/api/session/request", {}, origin="http://evil.example")[0] == 403
    assert call(app, "POST", "/api/session/request", {}, origin=None)[0] == 403
    assert call(app, "POST", "/api/session/request", {}, origin="http://127.0.0.1:8765")[0] == 403
    assert call(app, "GET", "/api/delegations", token=token, host="evil.example")[0] == 403
    assert call(app, "GET", "/api/delegations?token=" + token, origin=None)[0] == 400
    # a cookie is never read as a credential
    assert call(app, "GET", "/api/delegations", origin=None, headers={"Cookie": "session=" + token})[0] == 401
    assert call(app, "POST", "/api/delegate/config", {"actor": "root", "version": 0, "roles": {}}, token=token)[0] == 400
    assert call(app, "POST", "/api/delegate/D123/changes/apply", {}, token=token)[0] == 404  # P2 only


def test_session_does_not_survive_restart(tmp):
    a = App(tmp / "root", port=0).start()
    token, _, _ = login(a)
    a.stop()
    b = App(tmp / "root", port=0).start()
    try:
        assert call(b, "GET", "/api/delegations", token=token)[0] == 401
    finally:
        b.stop()


# ---------------------------------------------------------------- config and capabilities
def test_model_catalog_prefers_fetched_lists():
    fetched = {"codex": [{"id": "gpt-x", "label": "GPT X"}, {"id": "gpt-x"}, {"id": "gpt-y"}, {"id": ""}, "junk",
                         {"id": "default", "label": "Default"}],
               "antigravity": [], "claude": "junk", "gemini": [{"id": "gemini-z"}]}
    catalog = policy.model_catalog(fetched)
    assert set(catalog) == set(policy.KNOWN_TOOLS)
    assert catalog["codex"] == [{"id": "gpt-x", "label": "GPT X"}, {"id": "gpt-y", "label": "gpt-y"}]
    assert [m["id"] for m in catalog["claude"]][0] == "opus"
    assert len(catalog["claude"]) == 10
    assert catalog["antigravity"][0] == {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"}
    assert policy.model_catalog(None) == policy.model_catalog({})


def test_default_team_and_save_roundtrip(app):
    token, _, _ = login(app)
    _, cfg, _ = call(app, "GET", "/api/delegate/config", token=token)
    assert cfg["saved"] is False and cfg["version"] == 0
    assert [s["slot_id"] for s in cfg["roles"]["Subagents"]] == ["slot-1", "slot-2", "slot-3"]
    assert cfg["roles"]["Coordinator"] == {"tool": "antigravity", "model": "gemini-4-neon-high",
                                           "effort": "high", "cost_class": "standard"}
    assert "default" in cfg["presets"] and "slot_id" not in cfg["presets"]["default"]["Subagents"][0]
    assert all(cfg["models"][t] for t in policy.KNOWN_TOOLS)
    assert all(v["required"] is False for v in cfg["verification"])
    roles = cfg["roles"]
    roles["Synthesizer"]["model"] = "gpt-x"
    status, saved, _ = call(app, "POST", "/api/delegate/config", {"version": 0, "roles": roles}, token=token)
    assert status == 200 and saved["saved"] and saved["version"] == 1
    assert call(app, "POST", "/api/delegate/config", {"version": 0, "roles": roles}, token=token)[0] == 409
    roles["Subagents"][0]["tool"] = "gemini"
    status, err, _ = call(app, "POST", "/api/delegate/config", {"version": 1, "roles": roles}, token=token)
    assert status == 422 and err["error"]["code"] == "PLAN_INVALID"
    assert json.loads(app.root.config_path.read_text())["version"] == 1


def test_capabilities_list_nine_patterns_and_no_verified_tool(app):
    token, _, _ = login(app)
    _, caps, _ = call(app, "GET", "/api/delegate/capabilities", token=token)
    assert [p["id"] for p in caps["patterns"]] == list(policy.PATTERNS)
    off = {p["id"]: p["reason"] for p in caps["patterns"] if not p["available"]}
    assert off == {"supervisor": "needs_p2_review", "handoff": "needs_p2_coordination",
                   "magentic": "needs_p2_coordination"}
    assert all(t["state"] == "unverified" for t in caps["tools"])


# ---------------------------------------------------------------- team rules
def team(**changes):
    t = policy.default_team()
    t.update(changes)
    return t


def expect_invalid(fn, rule=None, field=None):
    with pytest.raises(policy.PolicyError) as e:
        fn()
    assert e.value.code == "PLAN_INVALID"
    if rule:
        assert e.value.details.get("rule") == rule or e.value.details.get("pattern_rule") == rule
    if field:
        assert e.value.details.get("field") == field
    return e.value


def test_gemini_only_is_a_hard_constraint():                      # D20
    t = policy.default_team()
    t["tool_options"] = {"antigravity": {"gemini_only": True}}
    snap = policy.normalize_roles(t)
    assert [v["reason"] for v in policy.verification_requirements(snap) if v["tool"] == "antigravity"] == ["model_family_filter"]
    t["Subagents"][0].update(tool="antigravity", model="claude-opus-via-agy")
    expect_invalid(lambda: policy.normalize_roles(t), rule="gemini_only", field="Subagents[0].model")
    t["Subagents"][0]["model"] = "default"
    expect_invalid(lambda: policy.normalize_roles(t), rule="default_forbidden")
    t["tool_options"] = {"antigravity": {"gemini_only": False}}
    t["Subagents"][0]["model"] = "claude-opus-via-agy"
    off = policy.normalize_roles(t)
    del t["tool_options"]
    assert policy.digest(off) == policy.digest(policy.normalize_roles(t))   # false equals omitted
    t["tool_options"] = {"antigravity": {"gemini_only": "yes"}}
    expect_invalid(lambda: policy.normalize_roles(t))
    t["tool_options"] = {"claude": {"x": True}}
    expect_invalid(lambda: policy.normalize_roles(t))


def test_scarce_rules():
    t = policy.default_team()
    t["Subagents"][0]["cost_class"] = "scarce"                    # same tool+model, mixed class
    expect_invalid(lambda: policy.normalize_roles(t))
    t = policy.default_team()
    t["Subagents"][0].update(tool="codex", model="gpt-x", cost_class="scarce")
    expect_invalid(lambda: policy.normalize_roles(t), rule="default_forbidden", field="Synthesizer.model")
    t["Synthesizer"]["model"] = "gpt-y"
    snap = policy.normalize_roles(t)
    need = {v["role"]: v["required"] for v in policy.verification_requirements(snap)}
    assert need["Synthesizer"] and need["Subagents[0]"] and not need["Orchestrator"]
    t = policy.default_team()
    t["Orchestrator"]["cost_class"] = "scarce"
    t["Synthesizer"].update(model="gpt-y", cost_class="scarce")
    snap = policy.normalize_roles(t)
    assert policy.scarce_minimum(snap, repairs=1) == {"minimum": 2, "prefill": 3}
    with pytest.raises(policy.PolicyError) as e:
        policy.validate_limits(5, 1, snap)
    assert e.value.code == "SCARCE_BUDGET_INSUFFICIENT"
    policy.validate_limits(5, 2, snap)
    for bad in (2, True, "3", 3.0):
        expect_invalid(lambda: policy.validate_limits(bad, 0, policy.default_team()))


def test_role_structure_is_strict():
    expect_invalid(lambda: policy.normalize_roles(team(Extra={})))
    t = policy.default_team(); del t["Coordinator"]
    expect_invalid(lambda: policy.normalize_roles(t), field="Coordinator")
    t = policy.default_team(); t["Subagents"] = []
    expect_invalid(lambda: policy.normalize_roles(t))
    t = policy.default_team(); t["Subagents"][1]["slot_id"] = "slot-1"
    expect_invalid(lambda: policy.normalize_roles(t))
    t = policy.default_team(); t["Orchestrator"]["secret"] = "x"
    expect_invalid(lambda: policy.normalize_roles(t), field="Orchestrator.secret")
    t = policy.default_team(); t["Coordinator"]["effort"] = "low"     # derived from the model id
    assert policy.normalize_roles(t)["Coordinator"]["effort"] == "high"


# ---------------------------------------------------------------- plans and shapes
def task(tid, deps=(), slot="slot-1", **extra):
    base = {"id": tid, "title": "t " + tid, "brief": "b", "depends_on": list(deps), "slot_id": slot,
            "requested_access": ["read_files"], "verify": False,
            "acceptance_criteria": ["c"], "deliverable": "d"}
    base.update(extra)
    return base


def plan(*tasks):
    return {"schema_version": 3, "tasks": list(tasks)}


SNAP = policy.normalize_roles(policy.default_team())


def test_plan_basic_rules():
    ok = policy.validate_plan(plan(task("T01"), task("T02"), task("T03", ["T01", "T02"], "slot-3",
                                                                requested_access=["text_only"])), SNAP)
    assert [t["id"] for t in ok["tasks"]] == ["T01", "T02", "T03"]
    v = lambda p, **k: (lambda: policy.validate_plan(p, SNAP, **k))
    expect_invalid(v(plan()))
    expect_invalid(v(plan(task("T01"), task("T01"))))
    expect_invalid(v(plan(task("T01", ["T01"]))))
    expect_invalid(v(plan(task("T01", ["T09"]))))
    expect_invalid(v(plan(task("T01", ["T02"]), task("T02", ["T01"]))))
    expect_invalid(v(plan(task("T01"), task("T02", ["T01", "T01"]))))
    expect_invalid(v(plan(task("T01", slot="slot-9"))))
    expect_invalid(v(plan(task("T01", verify=True))))                       # P1 has no review
    expect_invalid(v(plan(task("T01", requested_access=["edit_files"]))))   # P1 is read-only
    expect_invalid(v(plan(task("T01", edit_paths=["src/"]))))
    expect_invalid(v(plan(task("T01", command="rm -rf /"))))
    expect_invalid(v(dict(plan(task("T01")), pattern="parallel")))          # model may not set it
    expect_invalid(v(plan(*[task("T%02d" % i) for i in range(9)])))
    expect_invalid(lambda: policy.parse_plan_text('{"schema_version":3,"schema_version":3,"tasks":[]}'))
    expect_invalid(lambda: policy.parse_plan_text("[]"))
    expect_invalid(lambda: policy.parse_plan_text("x" * (64 * 1024 + 1)))


def test_pattern_shapes():
    v = lambda p, pat, params=None: (lambda: policy.validate_plan(p, SNAP, pattern=pat, pattern_params=params))
    chain = plan(task("A"), task("B", ["A"]), task("C", ["B"]))
    v(chain, "pipeline")()
    expect_invalid(v(plan(task("A"), task("B"), task("C", ["A", "B"])), "pipeline"), rule="pipeline.single_chain")
    v(plan(task("A"), task("B")), "parallel")()
    expect_invalid(v(plan(task("A")), "parallel"), rule="parallel.count")
    expect_invalid(v(chain, "parallel"), rule="parallel.no_dependencies")
    v(plan(task("A")), "routing")()
    expect_invalid(v(plan(task("A"), task("B")), "routing"), rule="routing.distinct_slots")
    four = SNAP["Subagents"] + [dict(SNAP["Subagents"][0], slot_id="slot-4")]
    snap4 = dict(SNAP, Subagents=four)
    with pytest.raises(policy.PolicyError) as e:
        policy.validate_plan(plan(*[task("T%d" % i, slot="slot-%d" % i) for i in range(1, 5)]), snap4, pattern="routing")
    assert e.value.details["pattern_rule"] == "routing.count"
    gc = {"participants": 3, "rounds": 2}
    r1 = [task("R1S%d" % i, slot="slot-%d" % i) for i in (1, 2, 3)]
    ids = [t["id"] for t in r1]
    r2 = [task("R2S%d" % i, ids, slot="slot-%d" % i) for i in (1, 2, 3)]
    v(plan(*r1, *r2), "group_chat", gc)()
    broken = [dict(t) for t in r2]; broken[0]["depends_on"] = ids[:2]
    expect_invalid(v(plan(*r1, *broken), "group_chat", gc), rule="group_chat.round_dependencies")
    same = [dict(t) for t in r2]; same[2]["slot_id"] = "slot-1"
    expect_invalid(v(plan(*r1, *same), "group_chat", gc), rule="group_chat.slots")
    assert policy.detect_shape(chain["tasks"]) == "pipeline"
    assert policy.detect_shape([task("A"), task("B")]) == "parallel"


def test_pattern_preflight_rules():
    assert policy.normalize_pattern(None, None, SNAP)[:2] == ("auto", None)
    assert policy.normalize_pattern("group_chat", None, SNAP)[1] == {"participants": 3, "rounds": 2}
    for bad in ({"participants": 4, "rounds": 3}, {"participants": 1, "rounds": 2}, {"participants": 2, "rounds": 5}):
        expect_invalid(lambda: policy.normalize_pattern("group_chat", bad, SNAP))
    expect_invalid(lambda: policy.normalize_pattern("parallel", {"participants": 2, "rounds": 2}, SNAP))
    expect_invalid(lambda: policy.normalize_pattern("nope", None, SNAP))
    assert policy.normalize_pattern("supervisor", None, SNAP)[2] == ["needs_p2_review"]
    one = dict(SNAP, Subagents=SNAP["Subagents"][:1])
    assert policy.normalize_pattern("group_chat", None, one)[2] == ["slots_short:2"]
    assert policy.known_minimum_calls("group_chat", {"participants": 3, "rounds": 2}) == 8
    assert policy.known_minimum_calls("parallel") == 4 and policy.known_minimum_calls("auto") is None


def test_budget_estimates_match_spec_tables():
    e = policy.estimate
    assert (e(3, repairs=1)["base"], e(3, repairs=1)["upper"]) == (5, 6)
    assert (e(3, 1)["base"], e(3, 1)["upper"]) == (6, 8)
    assert e(3, 1, append=True)["upper"] == 20
    assert e(3, 1, append=True, repairs=1)["upper"] == 21
    assert (e(6, 6)["base"], e(6, 6)["upper"]) == (14, 26)
    assert (e(8, 8, append=True, repairs=1)["base"], e(8, 8, append=True, repairs=1)["upper"]) == (18, 35)
    assert e(3, 1, append=True, repairs=1, c=4)["upper"] == 25
    assert (e(1)["base"], e(1)["upper"]) == (3, 3)
    assert e(3, 3, c=2)["upper"] == 16
    assert e(1, 0, append=True, c=3)["upper"] == 18
    assert e(3, 1, append=True, c=4)["upper"] == 24
