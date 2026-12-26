"""v5.14: Codex quota through app-server, and the planning evaluation (V233-V238).
Scripted stand-ins only; no model, no account and no provider is reached.
"""
import json
import os
import stat
import subprocess
import sys

import pytest

from delegate import delegate_eval as ev
from delegate import delegate_policy as policy
from delegate.delegate_adapters import CodexAdapter
from delegate.delegate_runner import QuotaError
from delegate.tests.helpers import make, wait_for

# A stand-in for `codex app-server`: answers initialize, then does what SCRIPT says.
FAKE_APP_SERVER = r'''#!%s
import json, os, sys, time
mode = os.environ.get("FAKE_CODEX_MODE", "ok")
assert sys.argv[1:] == ["app-server"], sys.argv
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        print(json.dumps({"method": "remoteControl/status/changed", "params": {}}), flush=True)
        print(json.dumps({"id": m["id"], "result": {"userAgent": "fake"}}), flush=True)
    elif m.get("method") == "account/rateLimits/read":
        if mode == "silent":
            time.sleep(30)
        elif mode == "old":
            print(json.dumps({"id": m["id"], "error": {"code": -32601, "message": "Method not found"}}), flush=True)
        elif mode == "signed_out":
            print(json.dumps({"id": m["id"], "error": {"code": -32600, "message": "authentication required"}}), flush=True)
        else:
            print(json.dumps({"id": m["id"], "result": json.loads(os.environ["FAKE_CODEX_RESULT"])}), flush=True)
''' % sys.executable

TWO_WINDOWS = {"rateLimits": {"limitId": "codex", "limitName": None,
                              "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1798000000},
                              "secondary": {"usedPercent": 94, "windowDurationMins": 10080, "resetsAt": 1798500000}}}


@pytest.fixture
def codex(tmp_path, monkeypatch):
    exe = tmp_path / "codex"
    exe.write_text(FAKE_APP_SERVER)
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"tokens": {"account_id": "acct-one", "access_token": "a" * 40}}))
    adapter = CodexAdapter(exe=str(exe))
    monkeypatch.setattr(adapter, "credential_source", lambda: str(auth))
    adapter.auth = auth
    return adapter


def read(adapter, mode="ok", result=TWO_WINDOWS):
    env = dict(os.environ, FAKE_CODEX_MODE=mode, FAKE_CODEX_RESULT=json.dumps(result))
    return subprocess.run(adapter.quota_argv(), env=env, capture_output=True, timeout=30)


# ---------------------------------------------------------------- M514-001 (V233, V234)
def test_codex_quota_is_read_over_app_server_and_mapped_to_pools(codex):
    done = read(codex)
    assert done.returncode == 0
    assert codex.parse_quota(done.stdout) == [{"pool": "codex", "windows": [
        {"id": "5h", "remaining_fraction": 0.75, "reset_time": "2026-12-23T04:26:40Z"},
        {"id": "weekly", "remaining_fraction": 0.06, "reset_time": "2026-12-28T23:20:00Z"}]}]


def test_several_limits_become_several_pools_and_a_bad_number_is_not_made_up(codex):
    result = {"rateLimits": TWO_WINDOWS["rateLimits"], "rateLimitsByLimitId": {
        "codex": {"limitName": "Codex", "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": None}},
        "other": {"limitId": "other", "primary": {"usedPercent": 140, "windowDurationMins": 90, "resetsAt": 1798000000},
                  "secondary": None}}}
    pools = codex.parse_quota(read(codex, result=result).stdout)
    assert pools[0] == {"pool": "Codex", "windows": [{"id": "5h", "remaining_fraction": 1.0, "reset_time": None}]}
    assert pools[1]["pool"] == "other" and pools[1]["windows"][0]["id"] == "90m"
    assert pools[1]["windows"][0]["remaining_fraction"] < 0        # left out of range for the sidecar to refuse
    from delegate.delegate_sidecar import Sidecar
    normalized, state = Sidecar._normalize_pools(pools)
    assert state == "partial" and [p["valid"] for p in normalized] == [True, False]


def test_an_older_cli_and_a_signed_out_account_are_named_and_silence_ends_in_time(codex, monkeypatch):
    with pytest.raises(QuotaError) as old:
        codex.parse_quota(read(codex, "old").stdout)
    assert old.value.code == "quota_method_unsupported"
    with pytest.raises(QuotaError) as out:
        codex.parse_quota(read(codex, "signed_out").stdout)
    assert out.value.code == "quota_refused"
    monkeypatch.setattr(CodexAdapter, "QUOTA_RPC_SECONDS", 1)
    silent = read(codex, "silent")
    assert silent.returncode == 4 and silent.stdout == b""     # no reply: nothing to parse, the read fails
    with pytest.raises((ValueError, KeyError)):               # the sidecar records either as unparseable
        codex.parse_quota(b'{"result": {"note": "no rateLimits"}}')


# ---------------------------------------------------------------- M514-002 (V235)
def test_the_quota_key_follows_the_account_and_leaves_the_capability_fingerprint_alone(codex):
    assert codex.quota_source and codex.has_stable_account_id
    key, config = codex.quota_account(), codex.fingerprint()["config_fingerprint"]
    assert key.startswith("codex:acct-") and "acct-one" not in key and key != config
    # a token refresh rewrites the file: same account, same key
    codex.auth.write_text(json.dumps({"tokens": {"account_id": "acct-one", "access_token": "b" * 64}}))
    assert codex.quota_account() == key
    codex.auth.write_text(json.dumps({"tokens": {"account_id": "acct-two", "access_token": "b" * 64}}))
    assert codex.quota_account() != key
    # no account id (an API-key login): quota stays unsupported, as D26 requires
    codex.auth.write_text(json.dumps({"OPENAI_API_KEY": "k" * 40, "tokens": None}))
    assert not codex.has_stable_account_id
    assert codex.quota_account() == codex.fingerprint()["config_fingerprint"]


# ---------------------------------------------------------------- M514-003 (V236)
def test_a_refusal_the_tool_names_is_shown_as_that_reason():
    e = make()
    try:
        adapter = e.app.engine.adapters["claude"]

        def refuse(stdout):
            raise QuotaError("quota_method_unsupported")
        adapter.parse_quota = refuse
        version = e.get("/api/delegate/config")[1]["version"]
        assert e.post("/api/delegate/config", {"version": version, "quota": {"tool": "claude", "enabled": True}})[0] == 200
        e.post("/api/delegate/quota/refresh", {"tool": "claude"})

        def view():
            tools = {t["tool"]: t for t in e.get("/api/delegate/capabilities")[1]["tools"]}
            return tools["claude"]["quota"] if tools["claude"]["quota"]["state"] == "failed" else None
        shown = wait_for(view)
        assert shown["error"] == "quota_method_unsupported" and shown["pools"] == []
    finally:
        e.close()


# ---------------------------------------------------------------- M514-004 (V237, V238)
SNAPSHOT = policy.normalize_roles(policy.default_team())


def plan(n, deps=lambda i: []):
    return json.dumps({"schema_version": 3, "tasks": [
        {"id": "T%02d" % (i + 1), "title": "t", "brief": "b", "depends_on": deps(i),
         "slot_id": "slot-%d" % (i % 3 + 1), "requested_access": ["text_only"], "verify": False,
         "acceptance_criteria": ["c"], "deliverable": "d"} for i in range(n)]})


def scenario(sid):
    return next(s for s in ev.SCENARIOS if s["id"] == sid)


def test_grading_is_the_engines_own_plan_check():
    assert ev.grade(plan(2), scenario("parallel-options"), SNAPSHOT) == (None, False, 2)
    problem, _, _ = ev.grade(plan(1), scenario("parallel-options"), SNAPSHOT)
    assert problem["pattern_rule"] == "parallel.count"
    problem, _, _ = ev.grade("not json", scenario("auto-review"), SNAPSHOT)
    assert problem["field"] == "plan"
    for s in ev.SCENARIOS:                                   # every built-in scenario is one P1 can run
        assert policy.normalize_pattern(s["pattern"], s.get("pattern_params"), SNAPSHOT)[2] == [], s["id"]


def test_one_repair_call_at_most_and_a_lost_run_is_not_a_failed_plan():
    replies = iter([{"ok": True, "text": plan(1)}, {"ok": True, "text": plan(3)}])
    prompts_seen = []

    def call(prompt):
        prompts_seen.append(json.loads(prompt))
        return next(replies)
    one = ev.run_scenario(call, scenario("parallel-options"), SNAPSHOT)
    assert (one["outcome"], one["calls"], one["repair_call"], one["first_try"], one["tasks"]) == (
        "passed", 2, True, False, 3)
    assert prompts_seen[0]["purpose"] == "plan" and prompts_seen[1]["purpose"] == "repair"
    assert prompts_seen[1]["previous_plan_error"]["pattern_rule"] == "parallel.count"

    always_bad = ev.run_scenario(lambda p: {"ok": True, "text": plan(1)}, scenario("parallel-options"), SNAPSHOT)
    assert (always_bad["outcome"], always_bad["calls"]) == ("failed", 2)
    no_repair = ev.run_scenario(lambda p: {"ok": True, "text": plan(1)}, scenario("parallel-options"), SNAPSHOT,
                                allow_repair=False)
    assert (no_repair["outcome"], no_repair["calls"]) == ("failed", 1)
    lost = ev.run_scenario(lambda p: {"ok": False, "error": "rate_limited", "text": ""},
                           scenario("auto-review"), SNAPSHOT)
    assert (lost["outcome"], lost["calls"], lost["problem"]) == ("infrastructure", 1, {"message": "rate_limited"})


def test_the_call_limit_is_never_exceeded_and_rates_leave_lost_runs_out():
    made = []

    def call(prompt):
        made.append(1)
        return {"ok": True, "text": plan(1)}               # refused for parallel: every run wants a repair call
    run = ev.evaluate(call, [scenario("parallel-options")], SNAPSHOT, runs=5, max_calls=5)
    # v5.15.1: a run is not begun with one call left; cut off before its repair it was graded as a failed plan
    assert len(made) == run["calls"] == 4 and run["stopped_at_limit"]
    assert [r["calls"] for r in run["results"]] == [2, 2]

    rows = ([{"scenario": "a", "outcome": "passed", "first_try": True, "format_repaired": False, "repair_call": False}] * 7
            + [{"scenario": "a", "outcome": "passed", "first_try": False, "format_repaired": False, "repair_call": True}]
            + [{"scenario": "a", "outcome": "failed", "first_try": False, "format_repaired": True, "repair_call": True}] * 2
            + [{"scenario": "b", "outcome": "infrastructure", "first_try": False, "format_repaired": False,
                "repair_call": False}] * 4)
    summary = ev.summarize(rows)
    overall = summary["overall"]
    assert (overall["runs"], overall["graded"], overall["infrastructure"], overall["passed"]) == (14, 10, 4, 8)
    assert overall["pass_rate"] == 0.8 and overall["interval_95"] == [0.49, 0.943]
    assert (overall["clean_first_try"], overall["format_repaired"], overall["repair_calls"]) == (7, 2, 3)
    assert summary["scenarios"]["b"]["pass_rate"] is None and summary["scenarios"]["b"]["interval_95"] is None
    low, high = ev.wilson(0, 0)
    assert (low, high) == (0.0, 1.0)
    low, high = ev.wilson(3, 3)
    assert 0.43 < low < 0.44 and high == 1.0                # three passes out of three prove little
