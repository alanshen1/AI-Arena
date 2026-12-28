"""v5.19.3: what the material limits left out stays on record and reaches the report (D67, V348-V350).

Seen in a real delegation on 2026-12-23 (Dbe5d4973c1ca): a folder of 18 projects, 66,350 files past
the 20,000-file limit. Seven projects had no file in the material. Only the preflight said so; the
delegation kept no trace, no envelope carried it, and the report ranked ten projects as if they
were all of them. Offline only, no real CLI.
"""
import json

from delegate import delegate_prompts as prompts
from delegate import delegate_workspace as workspace
from delegate.tests.helpers import make, report, run_to


def crowd(e, monkeypatch, limit=6):
    """Three more projects in the default workspace, and room for only part of them."""
    for name, count in (("tools", 3), ("vendor", 4), ("zeta", 2)):
        (e.work / name).mkdir()
        for i in range(count):
            (e.work / name / ("f%d.txt" % i)).write_text("x\n")
    (e.work / "zz-last.txt").write_text("x\n")
    monkeypatch.setattr(workspace, "MAX_FILES", limit)


def prompts_sent(e, did):
    return {s["purpose"]: s for s in (json.loads(p.read_text(encoding="utf-8"))
            for p in (e.tmp / "root" / "runs" / did / "calls").glob("*/prompt.txt")) if s["purpose"] != "execute"}


def test_v348_the_summary_names_every_top_level_entry_the_limits_cut(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    for name, count in (("a", 3), ("b", 4), ("c", 2)):
        (ws / name).mkdir(parents=True)
        for i in range(count):
            (ws / name / ("f%d.txt" % i)).write_text("x\n")
    (ws / "z.txt").write_text("x\n")
    (ws / "a" / "logo.bin").write_bytes(b"\0\1")
    root = tmp_path / "root"
    root.mkdir()
    assert workspace.left_out(workspace.scan(str(ws), root)) is None          # nothing past the limits
    monkeypatch.setattr(workspace, "MAX_FILES", 5)
    out = workspace.left_out(workspace.scan(str(ws), root))
    assert out == {"reason": "over_budget", "files": 5, "entries_total": 3, "entries": [
        {"path": "b/", "files": 2, "included": 2},       # cut part of the way through
        {"path": "c/", "files": 2, "included": 0},       # no file of it is in the material
        {"path": "z.txt", "files": 1, "included": 0}]}
    monkeypatch.setattr(workspace, "LEFT_OUT_ENTRIES_MAX", 2)
    out = workspace.left_out(workspace.scan(str(ws), root))
    assert out["entries_total"] == 3 and [x["path"] for x in out["entries"]] == ["b/", "c/"] and out["files"] == 5


def test_v349_the_delegation_keeps_the_summary_and_both_envelopes_carry_it(monkeypatch):
    e = make()
    try:
        crowd(e, monkeypatch)
        status, pre = e.preflight()
        assert status == 200 and pre["excluded_over_budget"] == 6
        expected = {"reason": "over_budget", "files": 6, "entries_total": 3, "entries": [
            {"path": "vendor/", "files": 3, "included": 1},
            {"path": "zeta/", "files": 2, "included": 0},
            {"path": "zz-last.txt", "files": 1, "included": 0}]}
        assert pre["left_out"] == expected
        did, snap = run_to(e, {"done"})
        assert snap["status"] == "done"
        scope = json.loads(e.app.store.conn.execute("SELECT scope_json FROM delegations WHERE id=?",
                                                    (did,)).fetchone()[0])
        assert scope["left_out"] == expected
        sent = prompts_sent(e, did)
        assert sent["plan"]["materials"]["left_out"] == expected
        assert sent["plan"]["left_out_hint"] == prompts.PLAN_LEFT_OUT_HINT
        assert sent["synthesize"]["left_out"] == expected
        assert sent["synthesize"]["left_out_hint"] == prompts.SYNTHESIS_LEFT_OUT_HINT
        head = report(e, snap).split("## 证据索引")[0]
        assert "6 个文件因超出材料上限没有提供给执行者" in head
        assert "`zeta/`（2 个文件）" in head and "`zz-last.txt`" in head
        assert "`vendor/`（3 / 4 个文件）" in head
    finally:
        e.close()


def test_v350_a_delegation_inside_the_limits_is_unchanged():
    e = make()
    try:
        status, pre = e.preflight()
        assert status == 200 and pre["left_out"] is None
        did, snap = run_to(e, {"done"})
        scope = json.loads(e.app.store.conn.execute("SELECT scope_json FROM delegations WHERE id=?",
                                                    (did,)).fetchone()[0])
        assert "left_out" not in scope
        sent = prompts_sent(e, did)
        assert "left_out" not in sent["plan"]["materials"] and "left_out_hint" not in sent["plan"]
        assert "left_out" not in sent["synthesize"] and "left_out_hint" not in sent["synthesize"]
        assert "超出材料上限" not in report(e, snap)
    finally:
        e.close()
