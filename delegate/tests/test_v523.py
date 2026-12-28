"""v5.23: presets of the user's own, and the verdict of each review round in the trace
(V364, V365). Only the stand-in CLI runs.
"""
from delegate.tests.helpers import make, url


def config(e, **body):
    now = e.get("/api/delegate/config")[1]
    body.setdefault("version", now["version"])
    return e.post("/api/delegate/config", body)


def test_v364_a_team_can_be_kept_as_a_preset_of_ones_own():
    e = make()
    try:
        first = e.get("/api/delegate/config")[1]
        built_in = set(first["presets"])
        team = e.roles()
        team["Subagents"][0].update(tool="codex", model="gpt-x")
        status, out = config(e, preset={"action": "save", "name": "  周报   团队 ", "roles": team})
        assert status == 200 and out["version"] == first["version"] + 1 and out["saved"] == first["saved"]
        kept = out["presets"]["custom:周报 团队"]
        assert kept["Subagents"][0]["tool"] == "codex" and all("slot_id" not in s and "label" not in s for s in kept["Subagents"])
        assert set(out["presets"]) == built_in | {"custom:周报 团队"} and out["roles"] == first["roles"]    # the team in use is untouched
        # saving the team afterwards keeps the preset; saving under the same name replaces it
        assert config(e, roles=team)[1]["presets"]["custom:周报 团队"] == kept
        team["Subagents"][0].update(tool="claude", model="opus")
        assert config(e, preset={"action": "save", "name": "周报 团队", "roles": team})[1]["presets"]["custom:周报 团队"][
            "Subagents"][0]["tool"] == "claude"
        for bad in ({"action": "save", "name": "", "roles": team}, {"action": "save", "name": "x" * 41, "roles": team},
                    {"action": "save", "name": "no roles"}, {"action": "rename", "name": "a"}, "周报"):
            assert config(e, preset=bad)[0] == 400, bad
        status, out = config(e, preset={"action": "save", "name": "broken", "roles": dict(team, Subagents=[])})
        assert status == 422                                            # held to the rules of any team
        assert config(e, preset={"action": "save", "name": "late", "roles": team}, version=1)[0] == 409
        for i in range(11):
            assert config(e, preset={"action": "save", "name": "p%d" % i, "roles": team})[0] == 200
        status, out = config(e, preset={"action": "save", "name": "one too many", "roles": team})
        assert status == 422 and out["error"]["code"] == "PRESET_LIMIT"
        assert config(e, preset={"action": "delete", "name": "p0"})[0] == 200
        assert config(e, preset={"action": "delete", "name": "p0"})[0] == 404
        assert config(e, preset={"action": "delete", "name": "default"})[0] == 404           # a built-in one is not the user's
        e.restart()
        assert "custom:周报 团队" in e.get("/api/delegate/config")[1]["presets"]
    finally:
        e.close()


def test_v365_the_trace_gives_each_review_round_its_verdict():
    e = make({"reviews": {"T02": {"verdicts": ["redo"]}}}, review=True)
    try:
        did = e.create(review_mode="strict", call_limit=14)
        e.approve(e.wait(did, ["awaiting_approval"]))
        e.wait(did, ["done"])
        calls = e.get(url(did, "/trace"))[1]["calls"]
        rounds = [(c["attempt"], c["purpose"], c.get("decision")) for c in calls if c["task_id"] == "T02"]
        assert rounds == [(1, "execute", None), (1, "review", "redo"), (2, "execute", None), (2, "review", "pass")]
        assert all("decision" not in c for c in calls if c["purpose"] != "review")
        assert all("result_json" not in c for c in calls)
    finally:
        e.close()
