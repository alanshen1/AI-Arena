"""Two things the real handoff of 2026-12-27 (trial delegation D2f145057c31f) and the parallel
run before it (D536774d5997c) left in their reports.

The appended task named no files, so it was treated as wanting every approved file, and the
report said its material was cut. And the head of every report said all results were exempt
from review, "review is not on in this phase", also when one of them had just passed it."""
import json

from delegate import delegate_prompts as prompts
from delegate.tests.helpers import make, report
from delegate.tests.test_v517 import run, verify_plan

BODY = {"trigger": {"id": "evt-1", "kinds": ["checkpoint"], "facts": []}, "plan_version": 1,
        "snapshot_digest": "sha256:x", "pattern": "handoff", "tasks": []}


def scope(files, read_mode="text"):
    return {"goal": "g", "read_mode": read_mode, "manifest": {"files": files}}


def test_a_round_over_a_workspace_with_files_says_how_an_appended_task_names_its_files():
    files = [{"path": "data/big.html", "bytes": 1508563}, {"path": "notes.py", "bytes": 46148}]
    given = json.loads(prompts.coordinate_prompt(scope(files), dict(BODY)))
    assert given["append_task"]["material_paths"] == []          # by default an appended step needs no files
    assert given["materials"]["paths"] == ["notes.py", "data/big.html"]        # shallow paths first, as in planning
    assert given["materials"]["sizes"] == [46148, 1508563] and given["materials"]["text_budget_bytes"]
    assert "material_paths" in given["material_hint"] and "every" in given["material_hint"]
    copy_mode = json.loads(prompts.coordinate_prompt(scope(files, "copy"), dict(BODY)))
    assert copy_mode["materials"]["text_budget_bytes"] is None


def test_a_round_over_an_empty_workspace_says_nothing_about_files():
    given = json.loads(prompts.coordinate_prompt(scope([]), dict(BODY)))
    assert "material_paths" not in given["append_task"] and "materials" not in given and "material_hint" not in given


def test_the_head_of_a_report_counts_what_was_reviewed_and_what_was_exempt():
    e = make({"plans": [verify_plan("T02")]}, review=True)
    try:
        did, done = run(e, ["done"], review_mode="writes_only", call_limit=6)
        head = report(e, done).split("## ", 1)[0]
        assert "完整交付 · 1/3 已验收" in head
        assert "已纳入结果：3 / 3 项任务，其中 1 项已验收通过，2 项按策略免审" in head
        assert "未启用自动验收" not in head
    finally:
        e.close()


def test_the_head_of_a_report_without_review_reads_as_before():
    e = make()
    try:
        did = e.create()
        assert e.approve(e.wait(did, ["awaiting_approval"]))[0] == 200
        done = e.wait(did, ["done"])
        head = report(e, done).split("## ", 1)[0]
        assert "均为按策略免审（本阶段未启用自动验收）" in head
    finally:
        e.close()
