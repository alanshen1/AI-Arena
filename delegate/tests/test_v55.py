"""v5.5: a planned task names the files it needs, and in text mode it receives
only those, in its own order. Scripted stand-in CLI only.
"""
import json

import pytest

from delegate import delegate_policy as policy
from delegate import delegate_workspace as workspace
from delegate.delegate_policy import PolicyError
from delegate.tests.helpers import make, prompt_of, report, run_to, url

MANIFEST = {"root": "/w", "files": [{"path": p, "bytes": n, "mode": 0o644, "sha256": "0" * 64}
                                    for p, n in (("README.md", 10), ("src/a.py", 60), ("src/b.py", 50),
                                                 ("srcx/c.py", 5))]}
SNAP = {"Subagents": [{"slot_id": "slot-%d" % i} for i in (1, 2, 3)]}


def task(tid, deps=(), slot="slot-1", **extra):
    return dict({"id": tid, "title": tid, "brief": "Work", "depends_on": list(deps), "slot_id": slot,
                 "requested_access": ["read_files"], "verify": False,
                 "acceptance_criteria": ["Cites sources"], "deliverable": tid}, **extra)


def plan(*tasks):
    return {"schema_version": 3, "tasks": list(tasks)}


def three(first, second, third):
    return plan(task("T01", material_paths=first) if first is not None else task("T01"),
                task("T02", slot="slot-2", material_paths=second),
                task("T03", ["T01", "T02"], "slot-3", material_paths=third))


def sent(e, did, tid):
    return [f["path"] for f in prompt_of(e, did, tid)["materials"]["files"]]


def test_selection_keeps_the_tasks_order_and_never_leaves_the_manifest():
    names = lambda paths: [e["path"] for e in workspace.select_paths(MANIFEST, paths)]
    assert names(None) == ["README.md", "src/a.py", "src/b.py", "srcx/c.py"]
    assert names([]) == []
    assert names(["src/b.py", "README.md"]) == ["src/b.py", "README.md"]          # the task's order, not the manifest's
    assert names(["src/"]) == ["src/a.py", "src/b.py"]                            # a directory, not a name prefix
    assert names(["src/b.py", "src/"]) == ["src/b.py", "src/a.py"]                # no file twice
    assert workspace.unknown_paths(MANIFEST, ["src/", "src", "nope.py", "lib/"]) == ["src", "nope.py", "lib/"]
    assert workspace.unknown_paths(MANIFEST, None) == []
    assert workspace.selection_summary(MANIFEST, None) == {
        "files": 4, "bytes": 125, "not_full": 0, "selected": False}
    assert workspace.selection_summary(MANIFEST, ["src/"], budget=100) == {
        "files": 2, "bytes": 110, "not_full": 1, "selected": True}
    assert workspace.selection_summary(MANIFEST, [], budget=100)["files"] == 0


def test_material_paths_shape_is_validated():
    ok = policy.validate_plan(plan(task("T01", material_paths=["src/", "README.md"]), task("T02")), SNAP)
    assert ok["tasks"][0]["material_paths"] == ["src/", "README.md"] and "material_paths" not in ok["tasks"][1]
    assert policy.validate_plan(plan(task("T01", material_paths=[])), SNAP)["tasks"][0]["material_paths"] == []
    for bad in ("src/", [1], [""], ["/etc/passwd"], ["~/x"], ["../x"], ["src/../../x"], ["a", "a"],
                ["f%d" % i for i in range(policy.MATERIAL_PATHS_MAX + 1)]):
        with pytest.raises(PolicyError) as err:
            policy.validate_plan(plan(task("T01", material_paths=bad)), SNAP)
        assert err.value.details["field"] == "tasks[0].material_paths"


def test_text_mode_sends_each_task_its_own_selection():                              # V155
    e = make({"plans": [three(["src/billing.py", "README.md"], ["README.md"], [])]})
    try:
        did = e.create(read_mode="text")
        snap = e.wait(did, ["awaiting_approval"])
        got = snap["plan"]["materials"]
        assert got["T01"] == {"files": 2, "bytes": 37, "not_full": 0, "selected": True}
        assert got["T02"]["files"] == 1 and got["T03"] == {"files": 0, "bytes": 0, "not_full": 0, "selected": True}
        e.approve(snap)
        e.wait(did, ["done"])
        assert sent(e, did, "T01") == ["src/billing.py", "README.md"]          # in the task's order
        assert sent(e, did, "T02") == ["README.md"] and sent(e, did, "T03") == []
        planning = e.app.store.conn.execute(
            "SELECT id FROM delegate_invocations WHERE delegation_id=? AND purpose='plan'", (did,)).fetchone()[0]
        asked = json.loads((e.tmp / "root" / "runs" / did / "calls" / planning / "prompt.txt").read_text())
        assert asked["materials"]["paths"] == ["README.md", "src/billing.py"]
        assert asked["materials"]["sizes"] == [10, 27]
        assert asked["materials"]["text_budget_bytes"] == workspace.TEXT_BUDGET
        assert "material_paths" in asked["material_hint"] and "material_paths" in asked["reply"]["tasks"][0]
    finally:
        e.close()


def test_a_task_that_names_nothing_still_gets_the_whole_material():
    e = make({"plans": [three(None, ["src/"], ["README.md"])]})
    try:
        did, done = run_to(e, ["done"], read_mode="text")
        assert sent(e, did, "T01") == ["README.md", "src/billing.py"] and sent(e, did, "T02") == ["src/billing.py"]
        assert done["plan"]["materials"]["T01"]["selected"] is False
    finally:
        e.close()


def test_a_path_outside_the_material_is_repaired_once_and_refused_on_edit():        # V156
    good = three(["README.md"], ["src/"], [])
    e = make({"plans": [three([".env"], ["src/"], []), good]})       # .env is excluded from the manifest
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        assert [t.get("material_paths") for t in snap["plan"]["body"]["tasks"]] == [["README.md"], ["src/"], []]
        assert len([s for s in e.starts() if s["purpose"] in ("plan", "repair") and s["event"] == "start"]) == 2
        edited = three(["README.md"], ["arena.db"], [])
        status, out = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"], "plan": edited})
        assert status == 422 and out["error"]["details"]["field"] == "tasks[1].material_paths"
        assert out["error"]["details"]["paths"] == ["arena.db"]
    finally:
        e.close()


def test_report_names_the_tasks_whose_text_was_cut():                               # V157
    e = make({"plans": [three(None, ["README.md"], ["big.txt", "README.md"])]})
    try:
        (e.work / "big.txt").write_text("x" * (workspace.TEXT_BUDGET + 1000))
        did = e.create(read_mode="text")
        snap = e.wait(did, ["awaiting_approval"])
        assert snap["plan"]["materials"]["T01"]["not_full"] == 2      # README.md fits, big.txt is cut, src/ is left out
        assert snap["plan"]["materials"]["T02"]["not_full"] == 0
        e.approve(snap)
        done = e.wait(did, ["done"])
        text = report(e, done)
        assert "未完整提供的任务：T01（2 / 3 个文件）、T03（2 / 2 个文件）" in text and "T02（" not in text
        first = prompt_of(e, did, "T01")["materials"]
        assert first["truncated"] and first["omitted"] == ["src/billing.py"]
        assert [f["truncated"] for f in first["files"]] == [False, True]
    finally:
        e.close()


def test_copy_mode_has_no_text_budget_and_reports_no_cut():
    e = make({"plans": [three(["README.md"], ["src/"], [])]})
    try:
        (e.work / "big.txt").write_text("x" * (workspace.TEXT_BUDGET + 1000))
        did, done = run_to(e, ["done"])
        assert prompt_of(e, did, "T01")["view"] and "materials" not in prompt_of(e, did, "T01")
        assert all(m["not_full"] == 0 for m in done["plan"]["materials"].values())
        assert "未完整提供的任务" not in report(e, done)
    finally:
        e.close()
