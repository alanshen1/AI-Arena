"""Display title of a delegation and restart from the page. Scripted stand-in CLI only."""
from delegate.arena_delegate import derive_title
from delegate.tests.helpers import make, run_to, url, wait_executing, wait_for


def test_derived_title_skips_a_leading_path_or_link():
    assert derive_title("/Users/me/Source/App\n这个程序如何更好的完善？") == "这个程序如何更好的完善？"
    assert derive_title("https://example.com/spec\nReview the spec. Then report") == "Review the spec. Then report"
    assert derive_title("评估计费模块。给出风险") == "评估计费模块"
    assert derive_title("/only/a/path") == "/only/a/path"
    assert len(derive_title("x" * 300)) == 80


def test_rename_changes_only_the_display_title():
    e = make()
    try:
        did, snap = run_to(e, ["done"], goal="/tmp/project\nAssess the billing refactor")
        assert snap["title"] == "Assess the billing refactor" and not snap["title_custom"]
        assert "rename" in snap["allowed_actions"]                       # also after the delegation ended
        status, out = e.post(url(did, "/title"), {"title": "  计费重构\n评估 "})
        assert status == 200 and out["title"] == "计费重构 评估" and out["title_custom"]
        assert out["goal"] == snap["goal"] and out["revision"] == snap["revision"]
        listed = e.get("/api/delegations")[1]["items"][0]
        assert listed["title"] == "计费重构 评估" and "scope_json" not in listed
        assert e.post(url(did, "/title"), {"title": "x" * 81})[0] == 422
        assert e.post(url(did, "/title"), {"title": 5})[0] == 422
        status, out = e.post(url(did, "/title"), {"title": ""})
        assert status == 200 and out["title"] == "Assess the billing refactor" and not out["title_custom"]
    finally:
        e.close()


def test_restart_is_refused_while_a_call_is_in_flight():
    e = make({"tasks": {"T01": {"sleep": 1.0}}})
    try:
        fired = []
        e.app.on_restart = lambda: fired.append(1)
        did = e.create()
        e.approve(e.wait(did, ["awaiting_approval"]))
        wait_executing(e, 1)
        status, out = e.post("/api/service/restart", {})
        assert status == 409 and out["error"]["code"] == "STATE_NOT_ALLOWED" and not e.app.restart.is_set()
        e.wait(did, ["done"])
        status, out = e.post("/api/service/restart", {})
        assert status == 202 and out["restarting"] and e.app.restart.is_set()
        wait_for(lambda: fired)
        assert fired == [1]
    finally:
        e.close()
