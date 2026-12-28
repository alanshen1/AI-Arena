"""v5.18.13: the planner's file index lists shallow paths first (D59, V336-V338).

Seen in a real delegation on 2026-12-23 (Df0d90b20c37f): a working directory that was not a Git
repository held a .venv of 8,457 files. The index gave the first 400 paths in path order, 396 of
them inside .venv, and none of the project's own source files. Offline only, no real CLI.
"""
import json

from delegate import delegate_prompts as prompts
from delegate.tests.helpers import make

SNAPSHOT = {"Subagents": [{"slot_id": "slot-1", "tag": ""}]}


def scope_of(paths):
    files = [{"path": p, "bytes": 10 + i, "mode": 0o644, "sha256": "0" * 64} for i, p in enumerate(sorted(paths))]
    return {"goal": "g", "review_mode": "off", "read_mode": "text", "manifest": {"root": "/x", "files": files},
            "groups": [{"id": "workspace", "kind": "directory", "files": len(files), "bytes": 0}]}


def index_of(scope):
    return json.loads(prompts.plan_prompt(scope, SNAPSHOT, "parallel", {}))["materials"]


def depth(path):
    return path.count("/")


def test_v336_a_large_dependency_folder_does_not_hide_the_project_files():
    project = [".gitignore", "README.md", "agent.py", "pages/1_Metrics.py", "skills/triage/SKILL.md",
               "data/diffs/a3f9c21.diff"]
    deps = [".venv/lib/python3.11/site-packages/pkg%03d/__init__.py" % i for i in range(450)]
    scope = scope_of(project + deps)
    index = index_of(scope)
    assert index["paths_total"] == 456 and index["paths_truncated"] is True and len(index["paths"]) == 400
    assert set(project) <= set(index["paths"])
    assert index["paths"][:3] == [".gitignore", "README.md", "agent.py"]
    assert [depth(p) for p in index["paths"]] == sorted(depth(p) for p in index["paths"])
    size = {f["path"]: f["bytes"] for f in scope["manifest"]["files"]}
    assert index["sizes"] == [size[p] for p in index["paths"]]          # each size still belongs to its path
    assert index["paths"][6:] == sorted(deps)[:394]                     # the cut falls on the deepest paths


def test_v337_within_one_depth_the_order_is_by_path_and_a_small_manifest_is_listed_whole():
    paths = ["src/b.py", "src/a.py", "zeta.md", "Alpha.md", "docs/guide/intro.md", "src/core/x.py"]
    scope = scope_of(paths)
    index = index_of(scope)
    assert index["paths"] == ["Alpha.md", "zeta.md", "src/a.py", "src/b.py", "docs/guide/intro.md", "src/core/x.py"]
    assert index["paths_total"] == 6 and index["paths_truncated"] is False
    size = {f["path"]: f["bytes"] for f in scope["manifest"]["files"]}
    assert index["sizes"] == [size[p] for p in index["paths"]]
    assert [f["path"] for f in scope["manifest"]["files"]] == sorted(paths)   # the manifest itself is untouched


def test_v338_the_planning_call_of_a_delegation_sees_the_project_files():
    e = make()
    try:
        deps = e.work / ".deps" / "lib" / "site"
        deps.mkdir(parents=True)
        for i in range(450):
            (deps / ("m%03d.py" % i)).write_text("x = %d\n" % i)
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        assert snap["status"] == "awaiting_approval"
        sent = [json.loads(p.read_text(encoding="utf-8"))
                for p in (e.tmp / "root" / "runs" / did / "calls").glob("*/prompt.txt")]
        plan = [s for s in sent if s["purpose"] == "plan"]
        assert len(plan) == 1
        index = plan[0]["materials"]
        assert index["paths_total"] == 452 and index["paths_truncated"] is True
        assert index["paths"][:2] == ["README.md", "src/billing.py"]
        assert sum(1 for p in index["paths"] if p.startswith(".deps/")) == 398
    finally:
        e.close()
