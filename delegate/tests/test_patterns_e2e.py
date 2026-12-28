"""Every orchestration pattern P1 offers, run from preflight to report on the stand-in CLI.

One delegation per pattern over the made-up project in ``fixtures/sample_project``. Each run
is checked for the shape its pattern promises and for what v5.15.11 to v5.15.13 added: the
approval's quota record, one sealed activity log per call, progress notices, and a log that
carries nothing of what the tool printed. Scripted stand-in CLI only; no model is called.
"""
import hashlib
import json
import re
from pathlib import Path

import pytest

from delegate import delegate_policy as policy
from delegate.tests.helpers import make, report, url

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "sample_project"
LINE = re.compile(r"\d\d:\d\d [A-Za-z][A-Za-z0-9_.:/-]* \d+B")
SAID = "words only the tool printed"

# pattern -> (goal, extra preflight fields, expected task ids -> the tasks each depends on)
CASES = {
    "auto": ("Review the Lantern Shelf sample for correctness risks", {},
             {"T01": [], "T02": [], "T03": ["T01", "T02"]}),
    "pipeline": ("Survey the Lantern Shelf sample, analyse it, then write up the findings", {},
                 {"T01": [], "T02": ["T01"], "T03": ["T02"]}),
    "parallel": ("Check inventory, pricing and the open questions of Lantern Shelf independently", {},
                 {"T01": [], "T02": [], "T03": []}),
    "routing": ("Answer open question 1 of the Lantern Shelf notes", {},
                {"T01": []}),
    "group_chat": ("Debate whether reserve() in Lantern Shelf needs a lock", {"call_limit": 9},
                   {"R1S1": [], "R1S2": [], "R1S3": [],
                    "R2S1": ["R1S1", "R1S2", "R1S3"], "R2S2": ["R1S1", "R1S2", "R1S3"],
                    "R2S3": ["R1S1", "R1S2", "R1S3"]}),
    "blackboard": ("Collect what is known and unknown about Lantern Shelf on a shared board", {},
                   {"T01": [], "T02": [], "T03": ["T01", "T02"]}),
}


def events(e, did, kind):
    return [json.loads(r[0]) for r in e.app.store.conn.execute(
        "SELECT payload_json FROM delegate_events WHERE delegation_id=? AND kind=? ORDER BY seq", (did, kind))]


def test_the_cases_cover_every_pattern_p1_offers():
    assert sorted(CASES) == sorted(policy.P1_PATTERNS)


@pytest.mark.parametrize("pattern", sorted(CASES))
def test_a_delegation_runs_to_its_report_in_this_pattern(pattern):
    goal, extra, shape = CASES[pattern]
    emit = [[{"type": "assistant", "text": SAID}, 0.05], [{"type": "tool_use", "name": "Read", "text": SAID}, 0.05]]
    e = make({"tasks": {tid: {"emit": emit} for tid in shape}})
    try:
        e.app.engine.progress_interval = 0.05
        did = e.create(goal=goal, cwd=str(SAMPLE), pattern=pattern, **extra)
        snap = e.wait(did, ["awaiting_approval"])
        # the plan has the shape this pattern promises
        tasks = {t["id"]: t["depends_on"] for t in snap["plan"]["body"]["tasks"]}
        assert tasks == shape and all(policy.TASK_ID.fullmatch(tid) for tid in tasks)
        assert snap["pattern"] == pattern
        assert sorted(snap["plan"]["materials"]) == sorted(shape)
        assert all(m["files"] == 4 for m in snap["plan"]["materials"].values())      # the four sample files
        views = e.get(url(did, "/quota"))[1]["quota_views"]
        assert e.approve(snap, quota_view=[v["credential"] for v in views if v.get("credential")])[0] == 200
        done = e.wait(did, ["done"], seconds=40)
        assert done["outcome"] == "complete" and done["phase"] == "synthesis" and done["streams"] == []
        calls = len(shape) + 2                                                       # plan, every task, synthesis
        assert done["budget"]["used"] == calls and done["budget"]["reserved"] == 0
        assert all(t["status"] == "done" and t["attempt"] == 1 and t["allowed_actions"] == [] for t in done["tasks"])
        # the approval recorded what was shown of each tool's quota (v5.15.12)
        approved = [p for p in events(e, did, "plan") if p.get("approved")]
        assert len(approved) == 1 and sorted(c["tool"] for c in approved[0]["quota_context"]) == sorted(
            {r["tool"] for r in done["roles"] if r["path"] != "Coordinator"})
        # every call left one sealed activity log (v5.15.13)
        conn = e.app.store.conn
        logs = [dict(r) for r in conn.execute(
            "SELECT * FROM delegate_artifacts WHERE delegation_id=? AND kind='progress'", (did,))]
        started = [r[0] for r in conn.execute("SELECT id FROM delegate_invocations WHERE delegation_id=? "
                                              "AND launch_state='started'", (did,))]
        assert len(logs) == calls and sorted(l["invocation_id"] for l in logs) == sorted(started)
        notices = events(e, did, "output_progress")
        for log in logs:
            assert log["state"] == "sealed" and log["bytes"] == log["published_bytes"] > 0
            text = e.get(url(did, "/artifacts/" + log["id"]))[1]["text"]
            assert hashlib.sha256(text.encode()).hexdigest() == log["sha256"]
            assert all(LINE.fullmatch(line) for line in text.splitlines())
            assert SAID not in text and "Lantern" not in text and "reserve" not in text
            mine = [n["published_bytes"] for n in notices if n["artifact_id"] == log["id"]]
            assert mine and mine == sorted(set(mine)) and mine[-1] == log["bytes"]
        task_logs = [l for l in logs if conn.execute(
            "SELECT purpose FROM delegate_invocations WHERE id=?", (l["invocation_id"],)).fetchone()[0] == "execute"]
        for log in task_logs:                                                        # two events, then the reply
            kinds = [line.split(" ")[1] for line in e.get(url(did, "/artifacts/" + log["id"]))[1]["text"].splitlines()]
            assert kinds == ["assistant", "tool_use", "json"]
        # the report: the service's head, then the model's text
        text = report(e, done)
        head = text.split("\n---\n")[0]
        assert head.startswith("# " + goal) and "完整交付" in head and "## 缺口" not in head
        assert [line.split(" ")[1] for line in head.splitlines() if re.match(r"\| [A-Z]", line)] == list(shape)
        assert "## 尝试记录" not in head
    finally:
        e.close()
