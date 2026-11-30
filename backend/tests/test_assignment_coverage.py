"""相同质量下比较练习广度；多次提交同一题不改变覆盖率。"""
from types import SimpleNamespace

from app.mastery import KpState
from app.web.teacher import assignment_mastery


def test_quality_and_breadth_are_reported_separately():
    topics = {(1, n): {f"C{n % 5}"} for n in range(20)}
    states = {f"C{n}": KpState(f"C{n}", score=.8, level="基本掌握") for n in range(5)}

    def submitted(problem, judgement="AC", server=1):
        return SimpleNamespace(server_id=server, problem_id=problem, judgement=judgement)

    narrow = assignment_mastery(topics, [submitted(0)] * 105 + [submitted(1, "PENDING"), submitted(2, server=2)], states)
    broad = assignment_mastery(topics, [submitted(n) for n in range(20)], states)
    assert narrow["quality"] == 80 and narrow["score"] == round(100*(.05+.8)/2)
    assert narrow["passedProblems"] == narrow["coveredProblems"] == narrow["scoredTopics"] == 1
    assert broad["quality"] == 80 and broad["score"] == 90
    assert assignment_mastery(topics, [submitted(0, "WA")], states)["score"] == 40
    assert assignment_mastery(topics, [], states)["score"] is None
    assert assignment_mastery({(1, 0): set()}, [submitted(0)], states)["score"] is None
    assert assignment_mastery(topics, [submitted(0)], {})["score"] is None

def test_knowledge_point_groups_each_source_once(database):
    from app import db, mastery
    import pytest

    first, second = "C06.03.02", "C06.03.03"
    with db.session_scope() as s:
        now = db.now()
        for skill, weight in [(first, 1.), (second, .5)]:
            mastery.add_evidence(s, "shared-event", skill, "pass_first_try", True, weight, "opportunity:1", now)
        states = mastery.skill_states(s, "shared-event", at=now, params=mastery.PRIOR, graph_prior=False)
        kp = next(iter(mastery.group_skills(states, "v2").values()))
        weight = max(states[first].s, states[second].s)
        assert kp.score == pytest.approx((1 + weight) / (2 + weight))
        mastery.add_evidence(s, "shared-event", second, "pass_first_try", True, 1., "opportunity:2", now)
        states = mastery.skill_states(s, "shared-event", at=now, params=mastery.PRIOR, graph_prior=False)
        kp = next(iter(mastery.group_skills(states, "v2").values()))
        assert kp.score == pytest.approx((1 + 2 * weight) / (2 + 2 * weight))
