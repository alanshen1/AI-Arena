"""The deterministic JSON format repair behind plan and result parsing
(``delegate_policy.loads_json_object``): what it mends, what it refuses, and
the trace it must leave. It only runs after a strict parse has failed.
Scripted stand-in CLI only.

Spec v5.11.2 §3.2, §3.3; cases V220 to V223.
"""
import json
import random

import pytest

from delegate import delegate_policy as policy
from delegate import delegate_prompts as prompts
from delegate.delegate_policy import PolicyError, loads_json_object
from delegate.tests.test_step2 import make
from delegate.tests.test_step3 import run_to, task
from delegate.tests.test_v54 import frozen, inputs, report

# The shape that failed in real run Dacb8bdc00a2d: source text cited in double quotes inside a string.
REAL_SHAPE = ('{\n "summary": "面向人类操作者：`## Common Rationalizations`'
              '（`"The agent should figure out the conventions"`）；而 `### Level 3` 面向 Agent。",\n'
              ' "evidence": ["SKILL.md《Level 2》（`"Pasting the entire 500-line test output"`）"],\n'
              ' "unresolved": [],\n "checks": []\n}')


def parsed(text, **kw):
    info = {}
    return loads_json_object(text, info=info, **kw), bool(info.get("repaired"))


def test_a_clean_object_is_parsed_strictly_and_never_marked():
    text = json.dumps({"summary": 'he said "ok"\nthen left', "evidence": [{"a": [1, 2]}]}, ensure_ascii=False)
    assert parsed(text) == (json.loads(text), False)
    assert parsed("```json\n%s\n```" % text) == (json.loads(text), False)       # the one accepted wrapper


def test_it_mends_the_slips_models_make_inside_strings():                           # V220
    data, repaired = parsed(REAL_SHAPE)
    assert repaired and data["summary"].count('"') == 2 and "The agent should figure out the conventions" in data["summary"]
    assert data["evidence"] == ['SKILL.md《Level 2》（`"Pasting the entire 500-line test output"`）']
    assert parsed('{"a": "line one\nline two\tend"}') == ({"a": "line one\nline two\tend"}, True)   # raw control characters
    assert parsed('{"a": "C:\\dir and \\d+"}') == ({"a": "C:\\dir and \\d+"}, True)                 # backslashes that are not escapes
    assert parsed('{"a": [1, 2,], "b": {"c": 1,},}') == ({"a": [1, 2], "b": {"c": 1}}, True)        # trailing commas
    assert parsed('{"a": "ends with a quote: "x""}') == ({"a": 'ends with a quote: "x"'}, True)
    assert parsed('{"a": "\\u4e2d\\n ok", "b": "say "hi""}') == ({"a": "中\n ok", "b": 'say "hi"'}, True)   # valid escapes are kept


def test_it_refuses_what_it_cannot_mend():
    for text in ("", "not a JSON object at all", "{", '{"a": "b"', '{"a": }',
                 '{"a": "b"} trailing words', 'Here you go: {"a": "b"}', '{"a": \\}'):
        with pytest.raises(ValueError):
            loads_json_object(text)
    for text in ("[1, 2]", '"just a string"', "7"):           # valid JSON that is not an object: left to the caller
        assert parsed(text)[1] is False
        with pytest.raises(PolicyError):
            policy.parse_plan_text(text)
        with pytest.raises(PolicyError):
            prompts.parse_result(text)
    deep = '{"a": ' + "[" * 5000 + "]" * 5000 + "}"
    with pytest.raises(ValueError):                 # refused, never a RecursionError in the caller
        loads_json_object(deep)
    with pytest.raises(ValueError):
        loads_json_object(deep[:-1] + ',"b": "x "y" z"}')
    with pytest.raises(PolicyError):                # a plan of that shape is refused as a plan, not as a crash
        policy.parse_plan_text(deep)


def test_duplicate_keys_are_still_refused_after_a_repair():
    with pytest.raises(PolicyError):
        policy.parse_plan_text('{"schema_version": 3, "tasks": [], "tasks": ["a "b" c"]}')
    with pytest.raises(PolicyError):
        prompts.parse_result('{"summary": "a "b" c", "summary": "d"}')


def test_realistic_slips_are_mended_exactly_or_refused():
    """Seeded sweep over the citation styles seen in real replies. A repair may
    refuse; it must not return something other than what was written."""
    rng = random.Random(20261221)
    words = "the skill says use short rules agent should figure out conventions before editing level context".split()
    prose = lambda lo=3, hi=10: " ".join(rng.choice(words) for _ in range(rng.randint(lo, hi)))
    styles = (lambda: '%s "%s" %s' % (prose(), prose(1, 5), prose()),
              lambda: '%s（`"%s"`）%s' % (prose(), prose(1, 5), prose()),
              lambda: '%s "%s"' % (prose(), prose(1, 5)),
              lambda: '"%s" %s' % (prose(1, 5), prose()),
              lambda: '%s "%s", "%s" and "%s"' % (prose(), prose(1, 3), prose(1, 3), prose(1, 3)),
              lambda: '%s "%s": %s' % (prose(), rng.choice(words), prose()))
    mended = refused = 0
    for _ in range(600):
        style = rng.choice(styles)
        obj = {"summary": style(), "evidence": [style() if rng.random() < .5 else prose() for _ in range(rng.randint(0, 3))],
               "unresolved": [prose() for _ in range(rng.randint(0, 2))], "checks": []}
        text = json.dumps(obj, ensure_ascii=False, indent=rng.choice([None, 1])).replace('\\"', '"')
        try:
            got, repaired = parsed(text)
        except ValueError:
            refused += 1
            continue
        assert got == obj, text
        mended += repaired
    assert mended > 500 and refused < 60


def test_a_repair_that_leaves_unexpected_fields_is_not_a_result():                   # V221
    strict = '{"summary": "a", "note": "x", "evidence": []}'
    assert "note" not in prompts.parse_result(strict) and "format_repaired" not in prompts.parse_result(strict)
    with pytest.raises(PolicyError):                # the same extra field after a repair marks a wrong cut
        prompts.parse_result('{"summary": "a", "note": "x "y" z", "evidence": []}')
    forged = prompts.parse_result('{"summary": "a", "format_repaired": true}')
    assert "format_repaired" not in forged          # a reply cannot set the mark itself
    mended = prompts.parse_result('{"summary": "say "hi"", "format_repaired": false}'.replace(', "format_repaired": false', ""))
    assert mended == {"summary": 'say "hi"', "evidence": [], "unresolved": [], "checks": [], "format_repaired": True}


def test_a_repaired_result_is_accepted_and_leaves_a_trace():                         # V222
    raw = '{"summary": "the file says "use short rules" twice", "evidence": ["README.md: "Billing""], "unresolved": [], "checks": []}'
    e = make({"tasks": {"T02": {"raw": raw}}})
    try:
        did, done = run_to(e, ["done"])
        assert task(done, "T02")["status"] == "done" and task(done, "T02")["attempt"] == 1     # no attempt lost
        row = e.app.store.conn.execute(
            "SELECT a.summary, f.relative_path FROM delegate_attempts a JOIN delegate_artifacts f ON "
            "f.delegation_id=a.delegation_id AND f.id=a.artifact_id WHERE a.delegation_id=? AND a.task_id='T02'",
            (did,)).fetchone()
        assert row["summary"] == 'the file says "use short rules" twice'
        stored = json.loads((e.tmp / "root" / "runs" / did / row["relative_path"]).read_text())
        assert stored["format_repaired"] is True and stored["evidence"] == ['README.md: "Billing"']
        last, events = e.app.engine.events_after(did, 0)
        done_events = [json.loads(x["payload_json"]) for x in events if x["kind"] == "task_status"]
        flags = {p["task_id"]: p.get("format_repaired") for p in done_events if p.get("status") == "done"}
        assert flags == {"T01": None, "T02": True, "T03": None}
        for got in (inputs(e, did, "T03"), frozen(e, did)):
            assert got["T02"]["format_repaired"] is True and "format_repaired" not in got["T01"]
        text = report(e, done)
        assert "答复经格式修复后才被接受的任务：T02" in text
    finally:
        e.close()


def test_a_repaired_plan_is_marked_and_costs_no_repair_call():                       # V223
    plan = {"schema_version": 3, "tasks": [
        {"id": "T01", "title": "Read", "brief": 'Check the "Billing" heading', "depends_on": [], "slot_id": "slot-1",
         "requested_access": ["read_files"], "verify": False, "acceptance_criteria": ["Cites sources"],
         "deliverable": "notes"}]}
    raw = json.dumps(plan, ensure_ascii=False).replace('\\"', '"')
    with pytest.raises(ValueError):
        json.loads(raw)
    e = make({"plans": [raw]})
    try:
        did = e.create()
        snap = e.wait(did, ["awaiting_approval"])
        assert snap["plan"]["body"]["tasks"][0]["brief"] == 'Check the "Billing" heading'
        last, events = e.app.engine.events_after(did, 0)
        plans = [json.loads(x["payload_json"]) for x in events if x["kind"] == "plan"]
        assert len(plans) == 1 and plans[0]["format_repaired"] is True
        assert [s["purpose"] for s in e.starts() if s["event"] == "start"] == ["plan"]      # no model repair call
    finally:
        e.close()
    e = make()
    try:
        did = e.create()
        e.wait(did, ["awaiting_approval"])
        last, events = e.app.engine.events_after(did, 0)
        assert all("format_repaired" not in json.loads(x["payload_json"]) for x in events if x["kind"] == "plan")
    finally:
        e.close()
