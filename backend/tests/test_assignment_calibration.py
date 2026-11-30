"""时间顺序、学生等权、弱证据保护与按周续用。"""
import datetime as dt

import pytest
from sqlalchemy import select

from app import accounts, assignment, config, db, models as m


def timestamp(day, hour=0):
    return dt.datetime(2026, 11, day, hour, tzinfo=db.BEIJING)


def test_validation_cannot_train_candidate_or_constant():
    examples = []
    for day in range(1, 9):
        for n in range(24):
            passed = n % 3 != 0
            examples.append((timestamp(day).date(), str(n), float(passed), float(not passed),
                             int(passed), timestamp(day, 12)))
    # This training-day outcome arrived after validation began.
    examples.append((timestamp(2).date(), "late", 0., 1., 1, timestamp(7)))
    result = assignment.fit(examples)
    assert result["lateTrainLabels"] == 1
    assert result["split"] == "2026-11-07"
    assert result["promoted"] and result["deltaBrier95"][1] < 0
    assert result["constantPrediction"] == pytest.approx(2 / 3)
    assert result["brier"]["constant"] == pytest.approx(2 / 9)
    reversed_outcomes = [(day, uid, a, k, 1-y if day >= timestamp(7).date() else y, fetched)
                         for day, uid, a, k, y, fetched in examples]
    opposite = assignment.fit(reversed_outcomes)
    assert opposite["candidate"] == result["candidate"]
    assert opposite["constantPrediction"] == result["constantPrediction"]
    assert not opposite["promoted"] and opposite["weight"] == .5


def test_sparse_weeks_keep_compatible_weights(database, monkeypatch):
    monkeypatch.setattr(assignment, "samples", lambda *args: ([], {}))
    with db.session_scope() as s:
        s.add(m.AssignmentFit(course="C", week="C-2026W47", weight=.27,
                              report={"version": assignment.fit_version(), "learned": True}))
        assignment.weekly(s, timestamp(24))
        c, d = assignment.active(s, "C"), assignment.active(s, "D")
        assert c["learned"] and not c["promoted"] and c["weight"] == .27
        assert c["sourceWeek"] == "C-2026W47" and c["reason"] == "insufficientData"
        assert not d["learned"] and d["weight"] == .5
        monkeypatch.setattr(config, "MASTERY_MODEL", "v1")
        assert assignment.active(s, "C")["weight"] == .5


def test_replay_excludes_backfills_relabels_and_future_targets(database, monkeypatch):
    monkeypatch.setattr(accounts, "student_class_scope", lambda *args:
                        select(m.Enrollment.server_id, m.Enrollment.class_id))
    with db.session_scope() as s:
        srv = m.Server(code="oj-test", name="实际课程", course="C")
        s.add(srv)
        s.flush()
        sid = srv.id
        s.add(m.Student(user_id="u", name="学员"))
        s.flush()
        s.add(m.Enrollment(server_id=sid, user_id="u", class_id=1, course="C", since=timestamp(1)))
        s.add(m.Contest(server_id=sid, contest_id=1, start_time=timestamp(1)))
        s.add(m.ContestClass(server_id=sid, contest_id=1, class_id=1))
        for n in range(1, 6):
            s.add(m.ContestProblem(server_id=sid, contest_id=1, problem_id=n))
            s.add(m.ProblemLabel(server_id=sid, problem_id=n, primary_skill="C01.01", created_at=timestamp(1)))
        s.add(m.ProblemLabel(server_id=sid, problem_id=1, primary_skill="C01.01", version=2,
                             created_at=timestamp(4, 1)))
        for problem, day, fetched in [(1, 2, 3), (2, 3, 3), (3, 4, 4), (4, 5, 5), (5, 6, 9)]:
            s.add(m.Submission(server_id=sid, user_id="u", submission_id=problem, problem_id=problem,
                               judgement="AC", submit_time=timestamp(day, 1), fetched_at=timestamp(fetched, 2)))
        s.add(m.SkillEvidence(user_id="u", skill_code="C01.01", event_type="pass_first_try", success=True,
                              weight=1., ts=timestamp(2), source_key=f"pass:{sid}:1", independent=True))
        s.flush()
        examples, excluded = assignment.samples(s, "C", timestamp(8))
        assert [r[0] for r in examples] == [timestamp(5).date()]
        assert excluded == {"resultUnavailableAtFit": 1, "priorSubmissionsNotYetSynced": 1, "noPriorScore": 1}
