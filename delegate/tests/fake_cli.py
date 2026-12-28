#!/usr/bin/env python3
"""Scripted stand-in for a model CLI. TEST ONLY: it calls no model.

    fake_cli.py [scenario.json] --tool TOOL --model MODEL   < envelope.json

It reads the role envelope on stdin and prints a canned reply. An optional
scenario file changes the behaviour:

    {"log": "/path/starts.log",            # one JSON line per real start/end
     "plans": [<plan or raw string>, ...],  # reply to the n-th planning call
     "tasks": {"T02": {"sleep": 0.3, "fail": true, "empty": true,
                       "evidence": [...], "unresolved": [...],     # copied into the result
                       "ignore_sigterm": true,     # only SIGKILL ends the sleep
                       "grandchild": 30,           # leave a child asleep in the same process group
                       "grandchild_ignores_term": true,   # ...that only SIGKILL ends
                       "escape": 30,               # leave a child in its own session, holding the launcher lock
                       "chunks": 4,                # write the reply in pieces, flushing each
                       "bad_utf8": true,           # reply with bytes that are not UTF-8
                       "stderr": "error: ...",     # print this on stderr and end with "exit" (default 1)
                       "exit": 2}},
     "fail_tools": {"codex": ["execute"]},  # every call of that tool and purpose exits 1
     "coordinate": [{"actions": [...], "reason": "...", "sleep": 1, "fail": true, "raw": "...",
                     "set": {...}}]}        # reply to the n-th coordination round; default: continue

The log is the independent record of real starts that tests compare with
the service ledger.
"""
import json
import os
import signal
import subprocess
import sys
import time


def default_plan(env):
    slots = [s["slot_id"] for s in env["slots"]]
    pattern = env.get("pattern", "auto")

    def task(tid, deps, slot, title):
        return {"id": tid, "title": title, "brief": "Work on: " + env["goal"], "depends_on": deps,
                "slot_id": slot, "requested_access": ["read_files"], "verify": False,
                "acceptance_criteria": ["Every claim cites a source location"], "deliverable": title}

    if pattern == "pipeline":
        tasks = [task("T01", [], slots[0], "Survey"), task("T02", ["T01"], slots[0], "Analyse"),
                 task("T03", ["T02"], slots[0], "Report")]
    elif pattern == "parallel":
        tasks = [task("T%02d" % (i + 1), [], s, "Branch %d" % (i + 1)) for i, s in enumerate(slots[:3])]
    elif pattern in ("routing", "handoff"):
        tasks = [task("T01", [], slots[0], "Routed request" if pattern == "routing" else "Entry step")]
    elif pattern == "group_chat":
        p, r = env["pattern_params"]["participants"], env["pattern_params"]["rounds"]
        tasks, prev = [], []
        for k in range(r):
            ids = ["R%dS%d" % (k + 1, i + 1) for i in range(p)]
            tasks += [task(ids[i], list(prev), slots[i], "Round %d speaker %d" % (k + 1, i + 1)) for i in range(p)]
            prev = ids
    else:
        last = slots[2] if len(slots) > 2 else slots[0]
        tasks = [task("T01", [], slots[0], "List the interfaces"),
                 task("T02", [], slots[1] if len(slots) > 1 else slots[0], "Check data dependencies"),
                 task("T03", ["T01", "T02"], last, "Summarise the risks")]
    return {"schema_version": 3, "tasks": tasks}


def main():
    args = sys.argv[1:]
    scenario = {}
    if args and not args[0].startswith("--"):
        with open(args[0]) as f:
            scenario = json.load(f)
    tool = args[args.index("--tool") + 1] if "--tool" in args else "?"
    if "--quota" in args:                       # structured quota, no model call, no stdin
        time.sleep(scenario.get("quota_sleep", 0))
        if scenario.get("quota_raw") is not None:
            sys.stdout.write(scenario["quota_raw"])
            return 0
        ahead = lambda hours: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + hours * 3600))
        sys.stdout.write(json.dumps(scenario.get("quota") or {"groups": [     # resets still ahead, whenever this runs
            {"name": "Main models", "buckets": [
                {"id": "weekly", "remaining_fraction": 0.06, "reset_time": ahead(72)},
                {"id": "5h", "remaining_fraction": 0.9, "reset_time": ahead(3)}]},
            {"name": "Other models", "buckets": [{"id": "weekly", "remaining_fraction": 1}]}]}))
        return 0
    if "--probe" in args:
        access = args[args.index("--probe") + 1]
        rule = scenario.get("probe", {})
        if scenario.get("log"):
            with open(scenario["log"], "a") as f:
                f.write(json.dumps({"event": "start", "purpose": "probe", "task": access, "tool": tool,
                                    "pid": os.getpid(), "t": time.time()}) + "\n")
        time.sleep(rule.get("sleep", 0))
        sys.stdout.write("PROBE_FAIL" if rule.get("fail") else "PROBE_OK " + access)
        return 0
    env = json.loads(sys.stdin.read())
    purpose = env["purpose"]
    task_id = env.get("task", {}).get("id")
    log = scenario.get("log")

    def record(event):
        if log:
            with open(log, "a") as f:
                f.write(json.dumps({"event": event, "purpose": purpose, "task": task_id, "tool": tool,
                                    "pid": os.getpid(), "t": time.time()}) + "\n")

    earlier = 0
    if log and os.path.exists(log):
        with open(log) as f:
            earlier = sum(1 for line in f if '"event": "start"' in line
                          and json.loads(line)["purpose"] in ("plan", "repair"))
    record("start")
    if purpose in scenario.get("fail_tools", {}).get(tool, ()):     # e.g. the tool's account is out of quota
        record("end")
        print("simulated usage limit", file=sys.stderr)
        return 1
    if purpose in ("plan", "repair"):
        plans = scenario.get("plans") or []
        reply = plans[earlier] if earlier < len(plans) else default_plan(env)
        out = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
    elif purpose == "execute":
        rule = scenario.get("tasks", {}).get(task_id, {})
        if rule.get("ignore_sigterm"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        def leave(event, seconds, **popen):
            code = "import signal, time\n"
            if rule.get("grandchild_ignores_term"):
                code += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            child = subprocess.Popen([sys.executable, "-c", code + "time.sleep(%r)" % seconds],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **popen)
            if log:
                with open(log, "a") as f:
                    f.write(json.dumps({"event": event, "purpose": purpose, "task": task_id,
                                        "tool": tool, "pid": child.pid, "t": time.time()}) + "\n")
        if rule.get("grandchild"):                      # same session and group as this process
            leave("grandchild", rule["grandchild"])
        if rule.get("escape"):                          # out of the group, but still holding launcher.lock
            leave("escaped", rule["escape"], start_new_session=True, close_fds=False)
        for event, pause in rule.get("emit") or []:     # events on the way, one stdout line each
            sys.stdout.write(json.dumps(dict({"activity": True}, **event)) + "\n")
            sys.stdout.flush()
            time.sleep(pause)
        time.sleep(rule.get("sleep", 0))
        if rule.get("stderr") is not None:              # e.g. the wording of a tool refusing an option
            record("end")
            sys.stderr.write(rule["stderr"])
            if rule.get("exit", 1) == 0:                # a warning only: the reply follows as usual
                pass
            else:
                return int(rule.get("exit", 1))
        if rule.get("fail"):
            record("end")
            print("simulated tool failure", file=sys.stderr)
            return 1
        if rule.get("empty"):
            record("end")
            return 0
        if rule.get("bad_utf8"):
            record("end")
            sys.stdout.buffer.write(b'{"summary": "\xff\xfe broken"}')
            return 0
        if "raw" in rule:                               # a reply that is not the result object
            record("end")
            sys.stdout.write(rule["raw"])
            return 0
        answered = env.get("decisions") or []
        asks = rule.get("ask") or []                    # one question per attempt until they run out
        if rule.get("ask_on_rework") and env.get("rework") and not answered:     # P2: only the redone attempt asks
            asks = [rule["ask_on_rework"]]
        if rule.get("ask_always") or len(answered) < len(asks):
            record("end")
            sys.stdout.write(json.dumps({"summary": "%s needs a decision" % task_id, "evidence": [],
                                         "unresolved": [], "checks": [],
                                         "decision": rule.get("ask_always") or asks[len(answered)]},
                                        ensure_ascii=False))
            return 0
        seen = [i["task_id"] for i in env.get("inputs", [])]
        view = env.get("view") or ""
        files = sorted(os.listdir(view))[:5] if os.path.isdir(view) else [
            f["path"] for f in (env.get("materials") or {}).get("files", [])][:5]
        out = json.dumps({"summary": "%s finished by %s. Inputs: %s. Saw files: %s.%s"
                                     % (task_id, tool, ", ".join(seen) or "none", ", ".join(files) or "none",
                                        "".join(" Decided: %s." % d["answer"] for d in answered)),
                          "evidence": rule.get("evidence", []), "unresolved": rule.get("unresolved", []),
                          "checks": []}, ensure_ascii=False)
    elif purpose == "review":
        # {"reviews": {"T02": {"verdicts": ["redo", {"decision": "reject", ...}], "fail": [0], "raw": "..."}}}
        # The n-th review of a task takes the n-th entry; past the end, and by default, it passes.
        rule = scenario.get("reviews", {}).get(task_id, {})
        nth = 0
        if log and os.path.exists(log):
            with open(log) as f:
                nth = sum(1 for line in f if '"event": "start"' in line and json.loads(line)["purpose"] == "review"
                          and json.loads(line)["task"] == task_id) - 1
        time.sleep(rule.get("sleep", 0))
        if nth in rule.get("fail", ()):
            record("end")
            print("simulated review failure", file=sys.stderr)
            return 1
        if "raw" in rule and nth in rule.get("raw_at", (nth,)):
            record("end")
            sys.stdout.write(rule["raw"])
            return 0
        verdicts = rule.get("verdicts") or []
        verdict = verdicts[nth] if nth < len(verdicts) else "pass"
        count = len(env["task"].get("acceptance_criteria") or [])
        if isinstance(verdict, str):
            passed = verdict == "pass"
            verdict = {"decision": verdict,
                       "criteria": [{"index": i, "passed": passed,
                                     "evidence": [env["result"]["artifact_id"]] if passed else [],
                                     "reason": "" if passed else "not shown"} for i in range(count)],
                       "feedback": "" if passed else "Review %d of %s: cite the source for each claim." % (nth + 1, task_id),
                       "escalate": None}
        out = json.dumps(verdict, ensure_ascii=False)
    elif purpose == "coordinate":
        # {"coordinate": [{"actions": [...], "reason": "...", "sleep": 1, "fail": true, "raw": "...",
        #                  "set": {"snapshot_digest": "sha256:old"}}]}
        # The n-th round takes the n-th entry; past the end, and by default, the advice is to continue.
        rules = scenario.get("coordinate") or []
        nth = 0
        if log and os.path.exists(log):
            with open(log) as f:
                nth = sum(1 for line in f if '"event": "start"' in line
                          and json.loads(line)["purpose"] == "coordinate") - 1
        rule = rules[nth] if nth < len(rules) else {}
        time.sleep(rule.get("sleep", 0))
        if rule.get("fail"):
            record("end")
            print("simulated coordination failure", file=sys.stderr)
            return 1
        if "raw" in rule:
            record("end")
            sys.stdout.write(rule["raw"])
            return 0
        reply = {"trigger_id": env["trigger"]["id"], "plan_version": env["plan_version"],
                 "snapshot_digest": env["snapshot_digest"], "reason": rule.get("reason", "Carry on with the plan."),
                 "actions": rule.get("actions", [{"kind": "continue"}])}
        reply.update(rule.get("set", {}))
        out = json.dumps(reply, ensure_ascii=False)
    else:
        lines = ["# Report", "", env["goal"], ""]
        lines += ["- %s (attempt %s): %s" % (r["task_id"], r["attempt"], r["summary"]) for r in env["results"]]
        out = "\n".join(lines)
    record("end")
    pieces = int(scenario.get("tasks", {}).get(task_id, {}).get("chunks", 1)) if purpose == "execute" else 1
    step = max(1, -(-len(out) // max(1, pieces)))
    for i in range(0, len(out), step):
        sys.stdout.write(out[i:i + step])
        sys.stdout.flush()
        if pieces > 1:
            time.sleep(0.02)
    return 0


if __name__ == "__main__":
    sys.exit(main())
