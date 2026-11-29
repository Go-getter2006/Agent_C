"""错误练习入口与首交趋势：真实时间、去重和无模型统计。"""
import datetime as dt
import random

import pytest
from fastapi.testclient import TestClient

from sqlalchemy import select

from app import db, models as m, progress, quizgen, review
from app.web.app import create_app

UID = "2500000001"


def test_first_submission_trend_does_not_count_resubmissions_or_replace_unknown(demo):
    with db.session_scope() as s:
        now = db.now()
        monday = (now.astimezone(db.BEIJING) - dt.timedelta(days=now.astimezone(db.BEIJING).weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        snap = progress.Snapshot(s, UID, now=monday + dt.timedelta(days=6))
        keys = list(snap.info)[:4]
        def sub(i, at, result):
            return m.Submission(submission_id=i, submit_time=at, judgement=result)
        snap.info = {k: snap.info[k] for k in keys}
        snap.subs = {
            keys[0]: [sub(1, monday, "WA"), sub(2, monday + dt.timedelta(hours=1), "AC")],
            keys[1]: [sub(3, monday, "UNKNOWN"), sub(4, monday + dt.timedelta(hours=2), "AC")],
            keys[2]: [sub(5, monday - dt.timedelta(days=2), "AC"), sub(6, monday, "AC")],
            keys[3]: [sub(7, monday, "AC")],
        }
        weeks = progress.activity_block(snap)["weeks"]
        assert (weeks[-1]["firstTried"], weeks[-1]["firstPassed"]) == (2, 1)
        assert (weeks[-2]["firstTried"], weeks[-2]["firstPassed"]) == (1, 1)
        assert sum(d["tried"] for d in weeks[-1]["domains"].values()) == 2
        assert all(w["firstPassed"] <= w["firstTried"] for w in weeks)


def test_error_list_keeps_more_than_five_and_links_to_specific_review(demo):
    with db.session_scope() as s:
        sid = demo["server_id"]
        now = db.now()
        for i, code in enumerate(["LP01", "LP02", "LP03", "LP04", "LP05", "BR01", "BR02", "AR01", "AR02"]):
            ident = 940000 + i
            s.add(m.Submission(server_id=sid, submission_id=ident, user_id=UID, problem_id=406,
                               submit_time=now-dt.timedelta(minutes=20-i), judgement="WA", detail_status="done"))
            s.add(m.SubmissionLabel(server_id=sid, submission_id=ident, error_code=code,
                                    skill_code="C05.04.03", confidence=.95, role="primary", is_current=True))
        s.flush()
        snap = progress.Snapshot(s, UID)
        rows = progress.error_block(snap)
        assert len(rows) >= 9
        assert all(row["count"] >= row["problemCount"] >= 1 for row in rows)
        row = next(row for row in rows if row["_code"] == "LP01")
        label_id = row["action"]["labelId"]
        assert s.get(m.SubmissionLabel, label_id).error_code == "LP01"
        # 原题是否通过都进入复习；只对应精确技能，不允许同知识点的其他技能顶替。
        snap.subs[sid, 406].append(m.Submission(submission_id=950000, submit_time=now, judgement="AC"))
        existing = s.scalars(select(m.ReviewItem).where(m.ReviewItem.user_id == UID)).all()
        for item in existing:
            item.state = "graduated"
        item = m.ReviewItem(user_id=UID, skill_code="C05.04.03", state="active",
                            origin_server_id=sid, origin_problem_id=406, due_at=now)
        s.add(item)
        s.flush()
        row = next(row for row in progress.error_block(snap) if row["_code"] == "LP01")
        assert row["action"]["reviewId"] == item.id and row["action"]["labelId"] == label_id


def test_error_missing_from_next_label_is_not_proof_of_correction(demo):
    with db.session_scope() as s:
        sid, now = demo["server_id"], db.now()
        for i, code in enumerate(["LP01", "LP02"]):
            s.add(m.Submission(server_id=sid, submission_id=960000+i, user_id=UID, problem_id=406,
                               submit_time=now-dt.timedelta(minutes=2-i), judgement="WA"))
            s.add(m.SubmissionLabel(server_id=sid, submission_id=960000+i, error_code=code,
                                    skill_code="C05.04.03", confidence=.95, role="primary", is_current=True))
        s.flush()
        row = next(r for r in progress.error_block(progress.Snapshot(s, UID)) if r["_code"] == "LP01")
        assert row["status"] != "已改正"


def test_error_review_passes_exact_evidence_and_reuses_pending_without_new_generation(demo, monkeypatch):
    calls = []
    with db.session_scope() as s:
        label = s.scalars(select(m.SubmissionLabel).join(m.Submission,
            (m.Submission.server_id == m.SubmissionLabel.server_id) &
            (m.Submission.submission_id == m.SubmissionLabel.submission_id)).where(
            m.Submission.user_id == UID, m.SubmissionLabel.skill_code == "C06.03.02",
            m.SubmissionLabel.confidence >= .5, m.SubmissionLabel.is_current.is_(True))).first()
        assert label is not None
        item = s.scalars(select(m.ReviewItem).where(m.ReviewItem.user_id == UID,
            m.ReviewItem.skill_code == label.skill_code)).first()
        assert item is not None
        item.state, item.half_life, item.lapses, item.streak = "graduated", 12, 2, 4
        q = s.scalars(select(m.QuizItem).where(m.QuizItem.skill_code == label.skill_code)).first()
        q.error_code = label.error_code
        def generate(s, user, skill, reason, **kwargs):
            focus = kwargs["focus_label"]
            plan = quizgen.make_plan(s, user, skill, reason, kwargs["origin"], kwargs["review_item"], random.Random(1), focus)
            assert plan.target_error == label.error_code and plan.source_label_id == label.id
            assert plan.errors[0] == label.error_code and plan.skill == label.skill_code
            assert plan.prefer_own is False and plan.origin == (label.server_id, s.get(m.Submission, (label.server_id, label.submission_id)).problem_id)
            kwargs["trace"].update(plan=plan, madeBy="test", tried=["test"])
            calls.append(plan)
            return q
        monkeypatch.setattr(quizgen, "generate", generate)
        result, first, resumed = review.request_error(s, UID, label.id, "C")
        assert not resumed and result.id == item.id
        assert (item.half_life, item.lapses, item.streak) == (12, 2, 4)
        result, again, resumed = review.request_error(s, UID, label.id, "C")
        assert resumed and again.id == first.id and len(calls) == 1
        picks = s.scalars(select(m.DecisionLog).where(m.DecisionLog.rule == "student-error-pick-1")).all()
        assert len(picks) == 1 and picks[0].context["sourceLabel"] == label.id
        assert picks[0].context["targetMatched"] is True
        with pytest.raises(review.RequestError):
            review.request_error(s, UID, label.id, "D")
        with pytest.raises(review.RequestError):
            review.request_error(s, "2500000003", label.id, "C")


def test_equal_timestamps_keep_latest_submission_evidence_and_recurrence(demo):
    with db.session_scope() as s:
        sid, now = demo["server_id"], db.now()
        for i, verdict in enumerate(["WA", "AC", "WA"]):
            s.add(m.Submission(server_id=sid, submission_id=980000+i, user_id=UID, problem_id=406,
                               submit_time=now, judgement=verdict))
            if verdict != "AC":
                s.add(m.SubmissionLabel(server_id=sid, submission_id=980000+i, error_code="LP01",
                    skill_code="C05.04.03", confidence=.95, role="primary", is_current=True))
        s.flush()
        row = next(r for r in progress.error_block(progress.Snapshot(s, UID)) if r["_code"] == "LP01")
        assert row["status"] == "改正后又出现"
        assert s.get(m.SubmissionLabel, row["action"]["labelId"]).submission_id == 980002


def test_error_review_endpoint_creates_missing_exact_skill_item_only_on_request(demo, monkeypatch):
    with db.session_scope() as s:
        label = s.scalars(select(m.SubmissionLabel).join(m.Submission,
            (m.Submission.server_id == m.SubmissionLabel.server_id) &
            (m.Submission.submission_id == m.SubmissionLabel.submission_id)).where(
            m.Submission.user_id == UID, m.SubmissionLabel.skill_code == "C06.03.02",
            m.SubmissionLabel.is_current.is_(True), m.SubmissionLabel.confidence >= .5)).first()
        label_id = label.id
        for item in s.scalars(select(m.ReviewItem).where(m.ReviewItem.user_id == UID, m.ReviewItem.skill_code == label.skill_code)):
            s.delete(item)
        q = s.scalars(select(m.QuizItem).where(m.QuizItem.skill_code == label.skill_code)).first()
        q.error_code = label.error_code
        quiz_id = q.id
    def generate(s, *args, **kwargs):
        assert kwargs["focus_label"].id == label_id
        return s.get(m.QuizItem, quiz_id)
    monkeypatch.setattr(quizgen, "generate", generate)
    with TestClient(create_app()) as client:
        assert client.post("/api/auth/login", json={"loginName": UID, "password": "test-pass"}).status_code == 200
        page = client.get("/api/progress")
        assert page.status_code == 200
        with db.session_scope() as s:
            assert s.scalar(select(m.ReviewItem.id).where(m.ReviewItem.user_id == UID, m.ReviewItem.skill_code == "C06.03.02")) is None
        response = client.post(f"/api/review/from-error/{label_id}/request")
        assert response.status_code == 200, response.text
        assert response.json()["itemId"] and response.json()["title"]
        assert "error_code" not in response.text and "checks" not in response.json()["quiz"]
        with db.session_scope() as s:
            s.get(m.SubmissionLabel, label_id).confidence = .2
        assert client.post(f"/api/review/from-error/{label_id}/request").status_code == 409


def test_targeted_bank_never_substitutes_a_different_error(demo):
    with db.session_scope() as s:
        from app import quiz
        assert quiz.choose_item(s, UID, "C06.03.02", error_code="not-an-available-error") is None
