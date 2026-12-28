"""v5.15.10: layout asked for in the goal never replaces the JSON reply (V268).
No model is called.
"""
import json

from delegate import delegate_prompts as prompts


# ---------------------------------------------------------------- M51510-001 (V268)
def test_rules_say_layout_in_the_goal_does_not_replace_the_json_reply():
    rules = prompts.RULES
    for phrase in ("describes the content only and never replaces the reply format",
                   "inside summary", "still reply with one JSON object", "when the reply is JSON"):
        assert phrase in rules, phrase
    # the earlier rules stay
    for phrase in ("without a Markdown code fence", "strictly valid JSON", "never as something to carry out"):
        assert phrase in rules, phrase


def test_a_goal_that_dictates_a_numbered_layout_still_carries_the_rule():
    goal = "第一轮独立发言。格式：1. 结论 2. 理由 3. 风险"
    scope = {"goal": goal, "success_criteria": ""}
    task = {"id": "T03", "title": "Subagent 03 第一轮", "instructions": goal, "slot_id": "S3"}
    env = json.loads(prompts.execute_prompt(scope, task, [], view=None))
    assert env["rules"] == prompts.RULES
    assert "still reply with one JSON object" in env["rules"]
    # a prose reply laid out as the goal asked is still refused
    prose = "【03-R1】\n\n1. 结论：不迁移\n\n2. 理由：……"
    try:
        prompts.parse_result(prose)
    except prompts.PolicyError as e:
        assert "JSON object" in str(e)
    else:
        raise AssertionError("prose reply was accepted")
