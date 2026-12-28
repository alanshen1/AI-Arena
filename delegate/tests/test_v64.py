"""v6.4: the upper bound counts the tasks the plan may really have added (M64-001, V407).

Coordination switched on used to add three appended tasks to the bound whatever the plan allowed,
so a plan with appending off showed twelve calls it could never spend. The approval card now
shows the base, this bound and the user's ceiling side by side."""
from pathlib import Path

from delegate import delegate_policy as policy
from delegate.tests.helpers import make, url
from delegate.tests.test_v519 import go, on, one, plan_of
from delegate.tests.test_v520 import OFF, add

STATIC = Path(__file__).resolve().parents[1] / "static"
FIVE = [one("T0%d" % i, slot="slot-%d" % (i % 3 + 1), verify=True) for i in range(1, 6)]


def drafted(e, coordination, **create):
    did = e.create(**create)
    snap = e.wait(did, ["awaiting_approval"])
    status, snap = e.post(url(did, "/plan/preview"), {"expected_revision": snap["revision"],
                                                       "plan": dict(plan_of(*FIVE), coordination=coordination)})
    assert status == 200, snap
    return did, snap


def test_v407_the_formula_takes_the_room_the_plan_has():
    assert policy.estimate(5, 5, append=True, c=2) == {"base": 12, "upper": 36, "append": 3}    # as before
    assert policy.estimate(5, 5, append=0, c=2) == {"base": 12, "upper": 24, "append": 0}
    assert policy.estimate(5, 5, append=False, c=2) == {"base": 12, "upper": 24, "append": 0}
    assert policy.estimate(5, 5, append=1, c=2) == {"base": 12, "upper": 28, "append": 1}
    assert policy.estimate(7, 0, append=3, c=1)["append"] == 1                 # the task ceiling still binds
    assert policy.estimate(5, 0, append=9)["append"] == 3                      # and three is the most there is


def test_v407_five_reviewed_tasks_two_rounds_and_no_appends_come_to_24():
    e = make(review=True, coordination=True)
    try:
        did, snap = drafted(e, dict(on(rounds=2), allow_append=False), review_mode="strict", call_limit=24)
        assert snap["plan"]["estimate"] == {"base": 12, "upper": 24, "append": 0}
        assert snap["plan"]["append"]["left"] == 0 and snap["plan"]["limits"]["call_limit"] == 24
        did, snap = drafted(e, dict(on(rounds=2), allow_append=True, append_limit=1), review_mode="strict", call_limit=24)
        assert snap["plan"]["estimate"] == {"base": 12, "upper": 28, "append": 1}
        did, snap = drafted(e, on(rounds=2), review_mode="strict", call_limit=24)                # unnamed: three
        assert snap["plan"]["estimate"] == {"base": 12, "upper": 36, "append": 3}
        did, snap = drafted(e, OFF, review_mode="strict", call_limit=24)                         # no rounds, no proposals
        assert snap["plan"]["estimate"] == {"base": 12, "upper": 22, "append": 0}
    finally:
        e.close()


def test_v407_what_was_added_no_longer_counts_as_room():
    e = make({"tasks": {"T02": {"fail": True}}}, coordination=True)
    try:
        did = go(e, dict(on(rounds=2, triggers=("convergence",)), allow_append=True, append_limit=2), call_limit=20)
        snap = e.wait(did, ["needs_attention"])
        assert snap["plan"]["estimate"]["append"] == 2
        status, snap = add(e, did, one("A01"))
        assert status == 200 and snap["plan"]["estimate"]["append"] == 2       # the draft: nothing is added yet
        assert e.approve(snap)[0] == 200
        snap = e.wait(did, ["needs_attention", "done"])
        assert snap["plan"]["append"]["used"] == 1 and snap["plan"]["estimate"]["append"] == 1
    finally:
        e.close()


def test_v407_the_card_shows_base_bound_and_ceiling():
    page = (STATIC / "delegate.js").read_text(encoding="utf-8")
    html = (STATIC / "delegate.html").read_text(encoding="utf-8")
    assert 'id="d-plan-calls"' in html and 'id="d-plan-calls-warn"' in html
    card = page[page.index("function drawPlanCalls(plan)"):page.index("function renderReadModeHint()")]
    for piece in ("est.base", "est.upper", "plan.limits.call_limit", "limit < est.upper", "limit < est.base"):
        assert piece in card, piece
    assert "drawPlanCalls(d.plan)" in page
