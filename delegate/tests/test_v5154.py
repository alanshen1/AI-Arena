"""v5.15.4: the ways a model says "no question" all mean null (V250, V251). Scripted CLI only."""
import json

import pytest

from delegate import delegate_prompts as prompts
from delegate.delegate_policy import PolicyError
from delegate.tests.helpers import make, run_to, task

EMPTY = (None, {}, [], "", "   ", False, "null", "None", " NONE ", "n/a", "N/A", "无", "没有")


# ---------------------------------------------------------------- M5154-001 (V250)
def test_an_empty_decision_in_any_common_spelling_asks_nothing():
    for value in EMPTY:
        assert prompts.parse_decision(value) is None, repr(value)
        reply = json.dumps({"summary": "done", "evidence": [], "unresolved": [], "checks": [], "decision": value})
        assert "decision" not in prompts.parse_result(reply), repr(value)
    # anything that is not one of those is still held to the full shape
    # v5.15.5 (M5155-001): {"question": ""} and {"question": None, "options": None} left this list;
    # an object whose every value is empty now asks nothing, see test_v5155.py
    for value in (True, 0, 1, "yes", "ask the user", {"question": "q"}, ["A", "B"],
                  {"question": "q", "options": []}, {"options": ["A", "B"]}):
        with pytest.raises(PolicyError) as refused:
            prompts.parse_decision(value)
        assert refused.value.code == "RESULT_INVALID", repr(value)
    assert prompts.parse_decision({"question": "q", "options": ["A", "B"]}) == {"question": "q", "options": ["A", "B"]}


# ---------------------------------------------------------------- M5154-001 (V251)
@pytest.mark.parametrize("value", [{}, False, "", "none"])
def test_a_result_with_an_empty_decision_is_accepted_as_a_result(value):
    raw = json.dumps({"summary": "T01 finished", "evidence": [{"where": "a"}], "unresolved": [], "checks": [],
                      "decision": value})
    e = make({"tasks": {"T01": {"raw": raw}}})
    try:
        did, done = run_to(e, ["done", "needs_attention"], pattern="routing")
        assert done["status"] == "done", task(done, "T01").get("reason")
        assert "decision" not in task(done, "T01") and done["budget"]["used"] == 3
        art = e.app.store.conn.execute("SELECT relative_path FROM delegate_artifacts WHERE delegation_id=? AND "
                                       "kind='result'", (did,)).fetchone()[0]
        stored = json.loads((e.tmp / "root" / "runs" / did / art).read_text())
        assert "decision" not in stored and stored["summary"] == "T01 finished"
    finally:
        e.close()
