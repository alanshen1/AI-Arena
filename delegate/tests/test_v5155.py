"""v5.15.5: a decision object with nothing in it asks nothing (V252). Scripted CLI only."""
import json

import pytest

from delegate import delegate_prompts as prompts
from delegate.delegate_policy import PolicyError
from delegate.tests.helpers import make, run_to, task

HOLLOW = ({"question": "", "options": []}, {"question": None, "options": None}, {"question": "  \n ", "options": []},
          {"question": ""}, {"question": None}, {"options": []}, {"options": None}, {"question": "", "options": None})
STILL_A_QUESTION = ({"question": "q"}, {"question": "q", "options": []}, {"question": "", "options": ["A", "B"]},
                    {"options": ["A", "B"]}, {"question": "", "options": [""]}, {"question": False, "options": []},
                    {"question": "", "options": {}}, {"question": "", "options": [], "note": ""},
                    {"question": 0, "options": []})


# ---------------------------------------------------------------- M5155-001 (V252)
def test_an_object_whose_every_value_is_empty_asks_nothing():
    for value in HOLLOW:
        assert prompts.parse_decision(value) is None, repr(value)
        reply = json.dumps({"summary": "done", "evidence": [], "unresolved": [], "checks": [], "decision": value})
        assert "decision" not in prompts.parse_result(reply), repr(value)


def test_one_value_that_is_not_empty_makes_it_a_question_again():
    for value in STILL_A_QUESTION:
        with pytest.raises(PolicyError) as refused:
            prompts.parse_decision(value)
        assert refused.value.code == "RESULT_INVALID", repr(value)


def test_a_result_with_a_hollow_decision_is_accepted_and_handed_on():
    raw = json.dumps({"summary": "T02 is finished", "evidence": [], "unresolved": [], "checks": [],
                      "decision": {"question": "", "options": []}})
    e = make({"tasks": {"T02": {"raw": raw}}})
    try:
        did, done = run_to(e, ["done"])
        t2 = task(done, "T02")
        assert (t2["status"], t2["attempt"], t2.get("decision")) == ("done", 1, None)
        scope = json.loads(e.app.store.conn.execute("SELECT scope_json FROM delegations WHERE id=?",
                                                    (did,)).fetchone()[0])
        assert not scope.get("decisions")
    finally:
        e.close()
