"""v6.2: the form sends the success criteria (M62-001, V403) and the approval card states what the
plan's acceptance policy requires instead of a fixed "all exempt" (M62-002, V404)."""
import json
import re
from pathlib import Path

from delegate.tests.helpers import make, url

STATIC = Path(__file__).resolve().parents[1] / "static"
MARK = "Every finding names the file it was seen in."


def prompts(e, did):
    """purpose -> the prompt texts the delegation's calls were given."""
    rows = e.app.store.conn.execute(
        "SELECT id, purpose FROM delegate_invocations WHERE delegation_id=?", (did,)).fetchall()
    out = {}
    for r in rows:
        path = e.tmp / "root" / "runs" / did / "calls" / r["id"] / "prompt.txt"
        if path.exists():
            out.setdefault(r["purpose"], []).append(path.read_text(encoding="utf-8"))
    return out


# ---------------------------------------------------------------- M62-001 (V403)
def test_v403_the_page_sends_the_success_criteria_and_a_copy_brings_them_back():
    page = (STATIC / "delegate.js").read_text(encoding="utf-8")
    html = (STATIC / "delegate.html").read_text(encoding="utf-8")
    assert 'id="f-criteria"' in html
    body = page[page.index("function formBody()"):page.index("function renderReviewNote()")]
    assert "success_criteria: $('f-criteria').value" in body
    assert "$('f-criteria').value = res.data.success_criteria" in page          # prefilled on copy
    listeners = re.search(r"\[([^\]]*)\]\.forEach\(function \(id\) \{ \$\(id\)\.addEventListener\('input', invalidatePre\)", page)
    assert "'f-criteria'" in listeners.group(1)                                 # an edit voids the preflight


def test_v403_the_criteria_reach_the_planner_and_the_report_writer_only():
    e = make(review=True)
    try:
        did = e.create(success_criteria=MARK, review_mode="strict", call_limit=10)
        scope = json.loads(e.app.store.conn.execute(
            "SELECT scope_json FROM delegations WHERE id=?", (did,)).fetchone()[0])
        assert scope["success_criteria"] == MARK
        e.approve(e.wait(did, ["awaiting_approval"]))
        e.wait(did, ["done"])
        sent = prompts(e, did)
        assert {"plan", "execute", "review", "synthesize"} <= set(sent)
        assert all(MARK in p for p in sent["plan"] + sent["synthesize"])
        assert not any(MARK in p for p in sent["execute"] + sent["review"])
        status, copy = e.post(url(did, "/clone"), {})
        assert status == 200 and copy["success_criteria"] == MARK
    finally:
        e.close()


def test_v403_a_delegation_without_criteria_still_runs():
    e = make()
    try:
        did = e.create()
        status, copy = e.post(url(did, "/clone"), {})
        assert status == 200 and copy["success_criteria"] == ""
    finally:
        e.close()


# ---------------------------------------------------------------- M62-002 (V404)
def summary(e, **create):
    did = e.create(**create)
    plan = e.wait(did, ["awaiting_approval"])["plan"]
    return plan, plan["review"]


def test_v404_the_plan_says_how_many_of_its_tasks_must_be_reviewed():
    e = make(review=True)
    try:
        plan, review = summary(e, review_mode="strict", call_limit=10)
        n = len(plan["body"]["tasks"])
        assert review == {"mode": "strict", "required": n, "exempt": 0}
        assert plan["estimate"]["base"] == 2 + n + n                  # the same count feeds the estimate
        plan, review = summary(e, review_mode="writes_only", call_limit=10)
        marked = sum(1 for t in plan["body"]["tasks"] if t.get("verify"))
        assert review == {"mode": "writes_only", "required": marked, "exempt": len(plan["body"]["tasks"]) - marked}
        plan, review = summary(e, review_mode="off")
        assert review == {"mode": "off", "required": 0, "exempt": len(plan["body"]["tasks"])}
    finally:
        e.close()


def test_v404_with_acceptance_switched_off_nothing_is_required():
    e = make()
    try:
        plan, review = summary(e)
        assert review["required"] == 0 and review["exempt"] == len(plan["body"]["tasks"])
    finally:
        e.close()


def test_v404_the_page_reads_the_policy_instead_of_saying_all_exempt():
    page = (STATIC / "delegate.js").read_text(encoding="utf-8")
    html = (STATIC / "delegate.html").read_text(encoding="utf-8")
    assert "本阶段未启用自动验收" not in page and "执行后跳过自动验收" not in html
    assert "reviewSummary(d.plan)" in page and "plan.review" in page
    assert 'id="f-review-note"' in html and "$('f-review').addEventListener('change', renderReviewNote)" in page
    for mode in ("off", "writes_only", "strict"):                     # one note per policy the form offers
        assert 'value="%s"' % mode in html and re.search(r"\b%s: '" % mode, page)
