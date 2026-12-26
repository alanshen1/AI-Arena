"""v5.4: what a run could not see is said up front, a result's limits and
sources travel with its summary, and the report shows why an attempt number
is above 1. Scripted stand-in CLI only.
"""
import json

from delegate.arena_delegate import detail_budget, goal_paths_outside
from delegate.tests.helpers import frozen, inputs, make, report, run_to, url
from delegate.tests.test_rebind import CLAUDE, codex_slot2


def test_goal_paths_are_matched_only_when_they_exist_outside_the_workspace(tmp_path):
    inside, outside = tmp_path / "work", tmp_path / "elsewhere"
    (inside / "src").mkdir(parents=True)
    outside.mkdir()
    assert goal_paths_outside("%s\nimprove it" % outside, str(inside)) == [str(outside)]
    assert goal_paths_outside("请分析%s这个项目。" % outside, str(inside)) == [str(outside)]     # CJK runs straight on
    assert goal_paths_outside("see %s, and %s." % (inside / "src", tmp_path), str(inside)) == []  # inside, or a parent
    assert goal_paths_outside("POST /api/service/restart, a/b, https://example.com/x", str(inside)) == []
    assert goal_paths_outside("", str(inside)) == [] and goal_paths_outside(None, str(inside)) == []


def test_empty_workspace_is_flagged_before_creation_and_stated_in_the_report():       # V152
    e = make()
    try:
        empty = e.tmp / "empty"
        empty.mkdir()
        goal = "%s\nHow can this project be improved?" % e.work
        status, pre = e.preflight(goal=goal, cwd=str(empty))
        assert status == 200 and pre["materials_empty"] is True
        assert pre["goal_paths_outside"] == [str(e.work)]
        assert pre["unmet"] == []                                   # advisory: creation stays possible
        did, done = run_to(e, ["done"], goal=goal, cwd=str(empty))
        text = report(e, done)
        assert "工作区为空，执行者未读取任何文件" in text and "`%s`" % e.work in text
        status, pre = e.preflight(goal="Review %s first" % (e.work / "src"))
        assert pre["materials_empty"] is False and pre["goal_paths_outside"] == []
        did, done = run_to(e, ["done"])
        text = report(e, done)
        assert "工作区为空" not in text and "不在工作区内" not in text
    finally:
        e.close()


def test_limits_and_sources_travel_with_the_summary():                              # V153
    big = ["x" * 60000 for _ in range(5)]            # more than any consumer's share (v5.6: a pooled budget)
    e = make({"tasks": {"T01": {"unresolved": ["billing.py was not run"],
                                "evidence": [{"path": "src/billing.py", "line": 1}, "README.md"]},
                        "T02": {"evidence": big}}})
    try:
        did, done = run_to(e, ["done"])
        for got, n in ((inputs(e, did, "T03"), 2), (frozen(e, did), 3)):     # T03 reads two results, synthesis three
            assert got["T01"]["unresolved"] == ["billing.py was not run"]
            assert got["T01"]["evidence"] == [{"path": "src/billing.py", "line": 1}, "README.md"]
            assert "detail_omitted" not in got["T01"]
            kept = got["T02"]["evidence"]                           # whole items within the budget, the rest counted
            assert kept == big[:len(kept)] and 0 < len(kept) < 5
            assert got["T02"]["detail_omitted"] == {"evidence": 5 - len(kept)}
            assert len(kept) == detail_budget(n) // 60002          # each item is 60,002 bytes as JSON
        assert frozen(e, did)["T03"]["evidence"] == [] and "earlier_attempts" not in frozen(e, did)["T03"]
    finally:
        e.close()


def test_report_shows_failed_attempts_and_role_changes():                            # V154
    e = make({"fail_tools": {"codex": ["execute"]}})
    try:
        did, snap = run_to(e, ["needs_attention"], roles=codex_slot2(e), call_limit=8)
        assert e.post(url(did, "/task/T02/retry"),
                      {"expected_revision": snap["revision"], "attempt": 1, "binding": CLAUDE})[0] == 200
        done = e.wait(did, ["done"])
        text = report(e, done)
        assert "## 尝试记录" in text and "## 换绑记录" in text
        assert "| T02 | 1 | codex · gpt-x | failed | tool_error |" in text
        assert "| T02 | 2 | claude · opus | succeeded |  |" in text
        assert "| T01 | 1 |" not in text                           # first-time successes are not listed
        assert "- Subagent 02：codex · gpt-x → claude · opus" in text
        assert frozen(e, did)["T02"]["earlier_attempts"] == [
            {"attempt": 1, "outcome": "failed", "reason": "tool_error"}]
    finally:
        e.close()


def test_clean_run_has_no_history_sections():
    e = make()
    try:
        did, done = run_to(e, ["done"])
        text = report(e, done)
        assert "## 证据索引" in text and "## 尝试记录" not in text and "## 换绑记录" not in text
    finally:
        e.close()
