"""v5.15.1: what the planning evaluation counts (V244, V245). Scripted replies only."""
import json

from delegate import delegate_eval as ev
from delegate import delegate_policy as policy

SNAPSHOT = policy.normalize_roles(policy.default_team())
PARALLEL = next(s for s in ev.SCENARIOS if s["id"] == "parallel-options")


def plan(n):
    return json.dumps({"schema_version": 3, "tasks": [
        {"id": "T%02d" % (i + 1), "title": "t", "brief": "b", "depends_on": [],
         "slot_id": "slot-%d" % (i % 3 + 1), "requested_access": ["text_only"], "verify": False,
         "acceptance_criteria": ["c"], "deliverable": "d"} for i in range(n)]})


# ---------------------------------------------------------------- M5151-001 (V244)
def test_a_run_is_not_started_when_the_limit_could_cut_its_repair_off():
    made = []

    def refused(prompt):                    # one task where parallel needs two: every run wants its repair call
        made.append(json.loads(prompt)["purpose"])
        return {"ok": True, "text": plan(1)}
    run = ev.evaluate(refused, [PARALLEL], SNAPSHOT, runs=5, max_calls=5)
    assert made == ["plan", "repair", "plan", "repair"] and run["calls"] == 4 and run["stopped_at_limit"]
    # every run that was graded got the repair the engine would have given it
    assert [(r["outcome"], r["calls"]) for r in run["results"]] == [("failed", 2), ("failed", 2)]

    made.clear()
    run = ev.evaluate(refused, [PARALLEL], SNAPSHOT, runs=5, max_calls=5, allow_repair=False)
    assert len(made) == run["calls"] == 5 and not run["stopped_at_limit"]      # one call a run: all five fit

    made.clear()
    run = ev.evaluate(lambda p: made.append(1) or {"ok": True, "text": plan(2)}, [PARALLEL], SNAPSHOT,
                      runs=3, max_calls=3)
    # a run may need two calls, so the third is not begun with one call left even though it would have passed
    assert run["calls"] == 2 and run["stopped_at_limit"] and [r["outcome"] for r in run["results"]] == ["passed"] * 2
    assert ev.evaluate(lambda p: {"ok": True, "text": plan(2)}, [PARALLEL], SNAPSHOT, runs=2, max_calls=4)[
        "stopped_at_limit"] is False


# ---------------------------------------------------------------- M5151-002 (V245)
def test_what_the_model_did_wrong_is_a_failed_run_and_what_the_tool_lost_is_not():
    for code in ("tool_use_in_text_only", "tool_outside_read_only", "empty_output", "policy_rejected",
                 "credential_echo_blocked"):
        made = []
        one = ev.run_scenario(lambda p: made.append(1) or {"ok": False, "error": code, "text": ""},
                              PARALLEL, SNAPSHOT)
        # the engine fails planning on these and does not ask for a repair
        assert (one["outcome"], one["calls"], one["repair_call"], one["problem"]) == (
            "failed", 1, False, {"message": code, "call_error": code}), code
    for code in ("timeout", "tool_error", "rate_limited", "quota_exhausted", "auth_failed",
                 "cli_option_rejected", "parse_error", "something_new"):
        one = ev.run_scenario(lambda p: {"ok": False, "error": code, "text": ""}, PARALLEL, SNAPSHOT)
        assert (one["outcome"], one["calls"]) == ("infrastructure", 1), code
    rows = ([ev.run_scenario(lambda p: {"ok": True, "text": plan(2)}, PARALLEL, SNAPSHOT)] * 6
            + [ev.run_scenario(lambda p: {"ok": False, "error": "tool_use_in_text_only", "text": ""}, PARALLEL, SNAPSHOT)] * 2
            + [ev.run_scenario(lambda p: {"ok": False, "error": "timeout", "text": ""}, PARALLEL, SNAPSHOT)] * 2)
    overall = ev.summarize(rows)["overall"]
    assert (overall["runs"], overall["graded"], overall["infrastructure"], overall["passed"]) == (10, 8, 2, 6)
    assert overall["pass_rate"] == 0.75                       # 6 of 8, not 6 of 6
    assert overall["call_failures"] == {"tool_use_in_text_only": 2}
