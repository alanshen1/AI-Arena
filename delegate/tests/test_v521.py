"""v5.21: the three P2 patterns (§3.6; V130, V131, V133). Only the stand-in CLI runs."""
import json

from delegate import delegate_policy as policy
from delegate.tests.helpers import make, report, set_rule, task, url, wait_for
from delegate.tests.test_v517 import act, started
from delegate.tests.test_v519 import append, batches, named, pending, proposals, rounds, seen

ALL = list(policy.COORDINATION_TRIGGERS)


def start(e, **create):
    create.setdefault("call_limit", 24)
    did = e.create(**create)
    return did, e.wait(did, ["awaiting_approval"])


def preview(e, snap, coordination=None, **more):
    plan = {"schema_version": 3, "tasks": snap["plan"]["body"]["tasks"]}
    if coordination is not None:
        plan["coordination"] = coordination
    return e.post(url(snap["id"], "/plan/preview"), dict({"expected_revision": snap["revision"], "plan": plan}, **more))


def take(e, did, pick=None):
    """Preview and approve what the waiting round suggested."""
    snap = pending(e, did)
    ids = [p["id"] for p in snap["coordination"]["open"]["proposals"]] if pick is None else pick
    status, draft = e.post(url(did, "/plan/preview"), named(snap, proposal_ids=ids))
    assert status == 200, draft
    status, out = e.approve(draft, **named(draft, proposal_ids=ids))
    assert status == 200, out
    return draft


def test_v130_supervisor_reviews_everything_and_reports_its_decisions_from_the_records():
    e = make({"tasks": {"T01": {"fail": True}}, "reviews": {"T02": {"verdicts": ["redo"]}},
              "coordinate": [{"reason": "I, the supervisor, decided to wait."}]}, review=True, coordination=True)
    try:
        names = {p["id"]: p for p in e.get("/api/delegate/capabilities")[1]["patterns"]}
        assert names["supervisor"]["available"] and names["handoff"]["available"] and names["magentic"]["available"]
        status, pre = e.preflight(pattern="supervisor", review_mode="writes_only", call_limit=24)
        assert status == 200 and pre["unmet"] == [{"reason": "supervisor_needs_strict"}]
        status, out = e.post("/api/delegate", {"preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
                                               "call_limit": 24, "scarce_limit": 0})
        assert status == 422 and out["error"]["code"] == "PATTERN_UNAVAILABLE"
        did, snap = start(e, pattern="supervisor", review_mode="strict")
        preset = {"enabled": True, "max_rounds": 2, "triggers": ["failure", "escalation", "convergence"],
                  "checkpoint_task_ids": [], "allow_append": True, "append_limit": 3}       # v6.3 writes the append keys out
        assert snap["plan"]["body"]["coordination"] == preset and snap["plan"]["pattern"] == "supervisor"
        status, out = preview(e, snap, policy.coordination_off())
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "supervisor.coordination_on"
        assert "auto" in out["error"]["message"]
        status, relaxed = preview(e, snap, policy.coordination_off(), pattern="auto")       # the way out it names
        assert status == 200 and relaxed["plan"]["pattern"] == "auto"
        assert e.post(url(did, "/cancel"), {})[0] == 200
        did, snap = start(e, pattern="supervisor", review_mode="strict")
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention"])
        assert rounds(e) == 1 and task(snap, "T02")["verdict"] == "passed" and task(snap, "T02")["attempt"] == 2
        set_rule(e, "T01", {})
        assert act(e, did, "T01", "retry")[0] == 200
        done = e.wait(did, ["done"])
        assert all(t["must_review"] and t["verdict"] == "passed" for t in done["tasks"])
        text = report(e, done)
        record = text[text.index("## 主管决策记录"):].split("\n---")[0]
        assert "- 计划版本 1：由用户批准（local）" in record
        assert "- 验收 T02（第 1 次结果）：要求返工" in record and "- 验收 T02（第 2 次结果）：通过" in record
        assert "（failure）：resolved，continue；建议：continue approved" in record and "- 人工：T01 重试" in record
        assert record.count("- 协调 ") == len(batches(e, did)) == 1
        assert record.count("- 验收 ") == len(started(e, "review"))
        assert "I, the supervisor" not in text                      # what the model says about itself is not in it
    finally:
        e.close()
    e = make(coordination=True)                                     # without acceptance there is no supervisor
    try:
        names = {p["id"]: p for p in e.get("/api/delegate/capabilities")[1]["patterns"]}
        assert not names["supervisor"]["available"] and names["handoff"]["available"]
        assert e.preflight(pattern="supervisor", call_limit=24)[1]["unmet"] == [{"reason": "needs_p2_review"}]
    finally:
        e.close()


def test_v131_handoff_goes_one_approved_step_at_a_time():
    e = make({"tasks": {"A03": {"fail": True}},
              "coordinate": [{"actions": [append("A00"), append("A01", slot="slot-2")]},
                             {"actions": [append("A02", slot="slot-3", deps=["A01"])]},
                             {"actions": [append("A03")]},
                             {"actions": [append("A04", slot="slot-2")]}]}, coordination=True)
    try:
        roles = e.roles()
        roles["Subagents"] = roles["Subagents"][:1]
        status, pre = e.preflight(pattern="handoff", roles=roles, call_limit=24)
        assert status == 200 and pre["unmet"] == [{"reason": "slots_short:1"}]
        status, out = e.post("/api/delegate", {"preflight_id": pre["preflight_id"], "preflight_digest": pre["preflight_digest"],
                                               "call_limit": 24, "scarce_limit": 0})
        assert status == 422 and out["error"]["code"] == "PATTERN_UNAVAILABLE"
        did, snap = start(e, pattern="handoff")
        assert [t["id"] for t in snap["plan"]["body"]["tasks"]] == ["T01"]
        assert snap["plan"]["body"]["coordination"] == {"enabled": True, "max_rounds": 3, "triggers": ALL,
                                                        "checkpoint_task_ids": ["T01"], "allow_append": True, "append_limit": 3}
        status, out = preview(e, snap, {"enabled": True, "max_rounds": 3, "triggers": ["failure"]})
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "handoff.checkpoint_trigger"
        status, snap = preview(e, snap, {"enabled": True, "max_rounds": 4, "triggers": ALL, "checkpoint_task_ids": ["T01"]})
        assert status == 200 and e.approve(snap)[0] == 200
        # first hand-over: the step that stays on T01's slot cannot be applied
        snap = pending(e, did)
        box = snap["coordination"]["open"]
        assert [p["body"]["task"]["id"] for p in box["proposals"]] == ["A01"] and box["kind"] == "checkpoint"
        assert [(r["task_id"], r["reason"]) for r in box["refused"]] == [("A00", "invalid")]
        assert "another slot" in box["refused"][0]["message"] and not started(e, "execute", "A01")
        draft = take(e, did)
        assert draft["plan"]["body"]["coordination"]["checkpoint_task_ids"] == ["T01", "A01"]      # the newest checkpoint
        assert take(e, did)["plan"]["body"]["coordination"]["checkpoint_task_ids"] == ["T01", "A01", "A02"]
        # third and last hand-over: nothing can follow it, so it is no checkpoint
        assert take(e, did)["plan"]["body"]["coordination"]["checkpoint_task_ids"] == ["T01", "A01", "A02"]
        snap = e.wait(did, ["needs_attention"])
        assert rounds(e) == 4 and [t["id"] for t in snap["tasks"]] == ["T01", "A01", "A02", "A03"]
        last = batches(e, did)[-1]
        assert (last["trigger_kind"], last["state"], last["reason"]) == ("failure", "failed", "nothing_applicable")
        log = e.get(url(did, "/coordination"))[1]["batches"][-1]
        assert [(r["task_id"], r["reason"]) for r in log["refused"]] == [("A04", "append_limit")]
        assert len([p for p in proposals(e, did) if p["state"] == "approved"]) == 3
    finally:
        e.close()


def test_v131_handoff_without_room_for_a_round_just_finishes():
    e = make({"coordinate": [{"actions": [append("A01", slot="slot-2")]}]}, coordination=True)
    try:
        did, snap = start(e, pattern="handoff", call_limit=3)       # plan, the entry step, the report
        assert e.approve(snap)[0] == 200
        done = e.wait(did, ["done"])
        assert rounds(e) == 0 and done["outcome"] == "complete" and len(done["tasks"]) == 1
        assert [(b["state"], b["reason"]) for b in batches(e, did)] == [("discarded", "budget")]
        # a step added by hand follows the same rules
        set_rule(e, "T01", {"sleep": 30})
        did, snap = start(e, pattern="handoff", call_limit=24)
        assert e.approve(snap)[0] == 200
        wait_for(lambda: len(started(e, "execute", "T01")) == 2, 10)

        def by_hand(*tasks):
            now = e.get(url(did))[1]
            return e.post(url(did, "/plan/preview"), {"expected_revision": now["revision"], "source": "manual",
                                                      "tasks": list(tasks)})
        one = lambda tid, slot: append(tid, slot=slot)["task"]
        status, out = by_hand(one("B01", "slot-1"))
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "handoff.other_slot"
        status, out = by_hand(one("B01", "slot-2"), one("B02", "slot-3"))
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "handoff.one_at_a_time"
        assert by_hand(one("B01", "slot-2"))[0] == 202
        assert e.post(url(did, "/cancel"), {})[0] == 200
        e.wait(did, ["canceled"])
    finally:
        e.close()


def test_v133_magentic_keeps_the_team_and_the_material_it_was_approved_with():
    beyond = [dict(append("A01")["task"], slot_id="slot-9"), dict(append("A02")["task"], material_paths=["secrets/"]),
              dict(append("A03")["task"], requested_access=["edit_files"])]
    move = {"kind": "reassign", "task_id": "T03", "expected_attempt": 0, "from_slot_id": "slot-3", "to_slot_id": "slot-2"}
    e = make({"tasks": {"T02": {"sleep": 0.6}},
              "coordinate": [{"actions": [{"kind": "append", "task": t} for t in beyond] + [move]}]}, coordination=True)
    try:
        roles = e.roles()
        roles["Subagents"][1].update(tool="codex", model="gpt-x")
        did, snap = start(e, pattern="magentic", roles=roles)
        assert snap["plan"]["body"]["coordination"] == {"enabled": True, "max_rounds": 4, "triggers": ALL,
                                                        "checkpoint_task_ids": ["T01", "T02"], "allow_append": True, "append_limit": 3}
        status, out = preview(e, snap, policy.coordination_off())
        assert status == 422 and out["error"]["details"]["pattern_rule"] == "magentic.coordination_on"
        before = e.get(url(did))[1]["roles"]
        assert e.approve(snap)[0] == 200
        # since v5.24.28 a magentic plan whose round failed waits for the user instead of reporting
        done = e.wait(did, ["needs_attention"])
        assert done["reason"] == "coordination_failed" and all(t["status"] == "done" for t in done["tasks"])
        team = lambda roles: [{k: v for k, v in r.items() if k != "allowed_actions"} for r in roles]
        assert rounds(e) == 1 and len(done["tasks"]) == 3 and team(done["roles"]) == team(before)
        b = batches(e, did)[0]
        assert (b["state"], b["reason"]) == ("failed", "nothing_applicable")
        assert json.loads(b["cause_entries_json"]) == ["T01:1:1:0", "T02:1:1:0"]        # both milestones, one call
        refused = e.get(url(did, "/coordination"))[1]["batches"][0]["refused"]
        assert [(r["kind"], r["reason"]) for r in refused] == [("append", "invalid")] * 3 + [("reassign", "recipient_changes")]
    finally:
        e.close()
