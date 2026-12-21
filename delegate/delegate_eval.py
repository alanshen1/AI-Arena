"""Planning evaluation for a real Orchestrator model (fix plan R01).

    python3 -m delegate.delegate_eval --data-root DIR --tool claude --model fable --max-calls 12

This makes real, billed calls and sends the built-in goals below to the provider. It is
never run by the service or by the test suite. ``--max-calls`` is required and is a hard
limit: a run is not begun unless all its calls fit under it. The Delegate service must be
stopped, as for ``delegate_admission``. Nothing is written to ``delegate.db``; the report
goes to ``<data root>/eval/``.

What is measured is whether the model's plan passes the same checks the engine applies
(``delegate_policy.parse_plan_text`` and ``validate_plan``, shape rules included), over
repeated runs. Grading reads structure only; no model judges another model. A run the
tool itself lost (timeout, refusal, rate limit) is counted apart and left out of the
pass rate, which says nothing about how good the plans would have been.
"""
import argparse
import json
import math
import sys
import time

from . import delegate_policy as policy
from . import delegate_prompts as prompts
from .delegate_policy import PolicyError

# Text-only goals with no material, one per pattern open in P1. They are sent to the provider.
SCENARIOS = (
    {"id": "auto-review", "pattern": "auto",
     "goal": "Assess whether a small web service should move its session store from in-process "
             "memory to an external cache. Cover benefits, risks, migration steps and rollback.",
     "success_criteria": "Each conclusion names the assumption it rests on."},
    {"id": "pipeline-incident", "pattern": "pipeline",
     "goal": "Write a post-incident review for a 40 minute checkout outage caused by an expired "
             "TLS certificate: timeline, root cause, corrective actions, then a one-page summary.",
     "success_criteria": "Every later step builds on the one before it."},
    {"id": "parallel-options", "pattern": "parallel",
     "goal": "Compare three ways to add full-text search to an existing product: a database "
             "extension, a self-hosted search engine and a hosted search service.",
     "success_criteria": "Each option is judged against the same criteria."},
    {"id": "routing-question", "pattern": "routing",
     "goal": "Answer one question: what is the safest way to rotate a database password used "
             "by twelve services without downtime?",
     "success_criteria": "One clear recommendation."},
    {"id": "group-chat-debate", "pattern": "group_chat", "pattern_params": {"participants": 2, "rounds": 2},
     "goal": "Debate whether a five-person team should adopt a monorepo, and converge on a recommendation.",
     "success_criteria": "The second round responds to the first."},
    {"id": "blackboard-plan", "pattern": "blackboard",
     "goal": "Draft a launch checklist for a mobile app update: collect requirements, then "
             "derive test cases and release notes from them.",
     "success_criteria": "Derived items trace back to a requirement."},
)


# Call failures that are the model's own doing. The engine ends planning on each of them
# and asks for no repair, so a run that ends this way is a failed run. Every other failed
# call (timeout, rate limit, a refused login, an option the tool no longer takes, a code
# this list has not met) is the tool losing the run, which says nothing about the plan.
MODEL_FAULTS = frozenset(("tool_use_in_text_only", "tool_outside_read_only", "empty_output",
                          "policy_rejected", "credential_echo_blocked"))


def wilson(passed, total, z=1.96):
    """95% Wilson interval of a pass rate, as two fractions. A handful of runs gives a wide one."""
    if total <= 0:
        return (0.0, 1.0)
    p = passed / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def scope_of(scenario):
    """The scope a text-only delegation with no material would carry."""
    return {"goal": scenario["goal"], "success_criteria": scenario.get("success_criteria", ""),
            "read_mode": "text", "review_mode": "off", "groups": [], "manifest": {"files": []}}


def grade(text, scenario, snapshot):
    """Apply the engine's own plan checks. Returns (problem or None, repaired_format, task_count)."""
    info = {}
    try:
        plan = policy.validate_plan(policy.parse_plan_text(text, info=info), snapshot,
                                    pattern=scenario["pattern"],
                                    pattern_params=scenario.get("pattern_params"), review_mode="off")
    except PolicyError as exc:
        return {"message": str(exc), **exc.details}, bool(info.get("repaired")), 0
    return None, bool(info.get("repaired")), len(plan["tasks"])


def run_scenario(call, scenario, snapshot, allow_repair=True, calls_left=2):
    """One run: a plan call and, as the engine allows, at most one repair call.

    ``call(prompt)`` returns an adapter result: ``{"ok": bool, "text": str, "error": str}``.
    """
    scope, params = scope_of(scenario), scenario.get("pattern_params")
    out = {"scenario": scenario["id"], "calls": 0, "outcome": None, "first_try": False,
           "format_repaired": False, "repair_call": False, "tasks": 0, "problem": None}
    problem = None
    for attempt in (0, 1):
        if attempt and (not allow_repair or calls_left - out["calls"] < 1):
            break
        prompt = prompts.plan_prompt(scope, snapshot, scenario["pattern"], params,
                                     repair_error=problem if attempt else None)
        result = call(prompt)
        out["calls"] += 1
        out["repair_call"] = bool(attempt)
        if not result.get("ok"):
            code = str(result.get("error") or "unknown")
            if code in MODEL_FAULTS:        # the model's doing: failed, and the engine would not repair it
                out.update(outcome="failed", problem={"message": code, "call_error": code})
            else:                           # the tool lost this run; it tells nothing about the plan
                out.update(outcome="infrastructure", problem={"message": code})
            return out
        problem, repaired, count = grade(result.get("text") or "", scenario, snapshot)
        out["format_repaired"] = out["format_repaired"] or repaired
        if problem is None:
            out.update(outcome="passed", tasks=count, first_try=not attempt)
            return out
    out.update(outcome="failed", problem=problem)
    return out


def evaluate(call, scenarios, snapshot, runs, max_calls, allow_repair=True):
    """Run every scenario ``runs`` times, never making more than ``max_calls`` calls."""
    results, used, stopped = [], 0, False
    need = 2 if allow_repair else 1         # a run may want its repair call
    for scenario in scenarios:
        for _ in range(runs):
            # Not begun unless the whole run fits. A run cut off before its repair would be
            # graded as a failed plan, when the engine would have asked again.
            if max_calls - used < need:
                stopped = True
                break
            one = run_scenario(call, scenario, snapshot, allow_repair, calls_left=max_calls - used)
            used += one["calls"]
            results.append(one)
        if stopped:
            break
    return {"results": results, "calls": used, "stopped_at_limit": stopped}


def summarize(results):
    """Pass rates over graded runs only, with intervals, and how many runs the tool lost."""
    def block(rows):
        graded = [r for r in rows if r["outcome"] != "infrastructure"]
        passed = sum(r["outcome"] == "passed" for r in graded)
        first = sum(r["outcome"] == "passed" and r["first_try"] and not r["format_repaired"] for r in graded)
        low, high = wilson(passed, len(graded))
        return {"runs": len(rows), "graded": len(graded), "infrastructure": len(rows) - len(graded),
                "passed": passed, "pass_rate": round(passed / len(graded), 3) if graded else None,
                "interval_95": [round(low, 3), round(high, 3)] if graded else None,
                "clean_first_try": first,
                "format_repaired": sum(r["format_repaired"] for r in graded),
                "repair_calls": sum(r["repair_call"] for r in graded),
                # failed runs that never reached the plan check, by the call's error code;
                # the rest of the failed runs are plans the check refused
                "call_failures": faults(graded)}

    def faults(graded):
        counts = {}
        for r in graded:
            code = (r.get("problem") or {}).get("call_error")
            if code:
                counts[code] = counts.get(code, 0) + 1
        return counts
    by = {}
    for r in results:
        by.setdefault(r["scenario"], []).append(r)
    return {"overall": block(results), "scenarios": {sid: block(rows) for sid, rows in by.items()}}


def main(argv=None):
    from .delegate_admission import run_once
    from .delegate_adapters import installed_adapters
    from .delegate_instance import DataRoot, InstanceError

    parser = argparse.ArgumentParser(description="Planning evaluation (makes real, billed calls)")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--tool", required=True, choices=("claude", "codex", "antigravity"))
    parser.add_argument("--model", required=True)
    parser.add_argument("--runs", type=int, default=3, help="runs per scenario (default 3)")
    parser.add_argument("--max-calls", type=int, required=True,
                        help="hard limit on real calls; the run stops before exceeding it")
    parser.add_argument("--scenarios", default="", help="comma-separated scenario ids; default is all")
    parser.add_argument("--no-repair", action="store_true", help="do not make the one repair call")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args(argv)
    if args.runs < 1 or args.max_calls < 1:
        parser.error("--runs and --max-calls must be at least 1")
    wanted = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    unknown = sorted(set(wanted) - {s["id"] for s in SCENARIOS})
    if unknown:
        parser.error("unknown scenario: %s" % ", ".join(unknown))
    scenarios = [s for s in SCENARIOS if not wanted or s["id"] in wanted]

    root = DataRoot(args.data_root)
    try:
        root.prepare()
        root.acquire_lock()                       # never beside a running service
    except InstanceError as exc:
        print("cannot run: %s (%s)" % (exc, exc.code), file=sys.stderr)
        return 2
    try:
        root.bind_owner()
        adapter = installed_adapters(deny_sockets=[root.path], config_dir=root.path / "adapters").get(args.tool)
        if adapter is None:
            print("%s is not installed, not logged in, or its token has not been stored" % args.tool,
                  file=sys.stderr)
            return 3
        snapshot = policy.normalize_roles(policy.default_team())
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = root.path / "eval" / ("%s-%s" % (args.tool, stamp))
        base.mkdir(parents=True)
        worst = len(scenarios) * args.runs * (1 if args.no_repair else 2)
        print("up to %d real calls to %s/%s (limit %d): %d scenarios x %d runs%s" % (
            min(worst, args.max_calls), args.tool, args.model, args.max_calls, len(scenarios), args.runs,
            "" if args.no_repair else ", one repair call each when a plan is refused"), file=sys.stderr)
        counter = [0]

        def call(prompt):
            counter[0] += 1
            return run_once(adapter, base / ("call-%03d" % counter[0]), args.model, prompt,
                            timeout=args.timeout)["result"]

        run = evaluate(call, scenarios, snapshot, args.runs, args.max_calls, allow_repair=not args.no_repair)
        report = {"tool": args.tool, "model": args.model, "version": adapter.version(),
                  "started": stamp, "runs_per_scenario": args.runs, "max_calls": args.max_calls,
                  "calls": run["calls"], "stopped_at_limit": run["stopped_at_limit"],
                  "summary": summarize(run["results"]), "results": run["results"]}
        path = root.path / "eval" / ("%s-%s.json" % (args.tool, stamp))
        path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps({"calls": run["calls"], "stopped_at_limit": run["stopped_at_limit"],
                          "overall": report["summary"]["overall"], "report": str(path)},
                         ensure_ascii=False, indent=1))
        return 0
    finally:
        root.release_lock()


if __name__ == "__main__":
    sys.exit(main())
