import datetime as dt
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db, llm, models as m, progress, recommendations as rec
from app.web.app import create_app

UID = "2500000001"


def labelled(s, sid, pid, skill):
    s.add(m.Problem(server_id=sid, problem_id=pid, title=f"推荐测试题{pid}"))
    s.add(m.ProblemLabel(server_id=sid, problem_id=pid, primary_skill=skill, brief="合成题目说明"))


def test_teacher_counts_people_and_distinct_problems_not_resubmission_volume(demo):
    sid, now = demo["server_id"], db.now()
    with db.session_scope() as s:
        labelled(s, sid, 900001, "C05.01.01")
        labelled(s, sid, 900002, "C01.02.04")
        for i in range(20):
            ident = 900010 + i
            s.add(m.Submission(server_id=sid, submission_id=ident, user_id=UID, problem_id=406,
                               submit_time=now, judgement="WA"))
            s.add(m.SubmissionLabel(server_id=sid, submission_id=ident, skill_code="C05.01.01",
                                   error_code="LP01", confidence=.9))
        for i, uid in enumerate((UID, "2500000002")):
            s.add(m.Submission(server_id=sid, submission_id=900100+i, user_id=uid, problem_id=407,
                               submit_time=now, judgement="WA"))
            s.add(m.SubmissionLabel(server_id=sid, submission_id=900100+i, skill_code="C01.02.04",
                                   error_code="IO04", confidence=.9))
        s.flush()
        items = rec.teacher(s, sid, [UID, "2500000002"], "C", [(sid,406),(sid,407)], "week", now)
        assert items[0]["students"] == 2 and items[0]["cases"] == 2
        assert next(r for r in items if r["skill"] == rec.skill_name("C05.01.01"))["cases"] == 1
        assert len(items) <= 3 and len({r["problemId"] for r in items}) == len(items)
        assert rec.teacher(s, sid, [], "C", [(sid,406)]) == []
        assert rec.teacher(s, sid, [UID], "D", [(sid,406)]) == []


def test_student_only_recommends_unsubmitted_assigned_work_and_updates_after_submit(demo, monkeypatch):
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model")))
    sid = demo["server_id"]
    with db.session_scope() as s:
        snap = progress.Snapshot(s, UID, course="C")
        # Make one visible question unattempted; keep others attempted.
        candidate = next(iter(snap.info))
        snap.subs[candidate] = []
        snap.skills[candidate] = ["C05.01.01"]
        result = rec.student(snap, [])
        assert result and all(not snap.subs[(int(r["problem"]["key"].split('-')[0][1:]),
                     int(r["problem"]["key"].split('-')[1]))] for r in result)
        assert all(r["problem"]["key"] in {snap.info[k].key for k in snap.info} for r in result)
        snap.subs[candidate] = [SimpleNamespace(submit_time=db.now(), judgement="PENDING")]
        assert snap.info[candidate].key not in {r["problem"]["key"] for r in rec.student(snap, [])}
        assert not rec.student(progress.Snapshot(s, UID, course="D"), [])


def test_model_uses_only_prior_events_and_same_second_retries_are_one_sample(demo):
    sid, now = demo["server_id"], db.now()
    with db.session_scope() as s:
        labelled(s, sid, 900003, "C05.01.01")
        for ident, day, verdict in ((901001, -2, "WA"), (901002, -2, "AC"), (901003, 2, "AC")):
            s.add(m.Submission(server_id=sid, submission_id=ident, problem_id=900003, user_id=UID,
                               submit_time=now+dt.timedelta(days=day), judgement=verdict))
        s.flush()
        cfg = rec.fit_course(s, "C", now)
        assert cfg["items"][f"{sid}:900003"] == [0, 1]
        assert s.get(m.SyncState, (0, rec.MODEL_KEY+"C")) is not None


def test_fit_keeps_tied_timestamps_together_and_only_promotes_validated_weights():
    t = db.now()
    x = rec.features(1, 1, 2, 4, 1, 4, 2)
    rows = [(t+dt.timedelta(days=i//10), x, i%2) for i in range(100)]
    cfg = rec.fit(rows)
    assert cfg["train"] == 80 and cfg["validation"] == 20
    if cfg["learned"]:
        assert cfg["brier"] <= cfg["baseline"] and len(cfg["weights"]) == 6
    assert not rec.fit([(t,x,1) for _ in range(100)])["learned"]


def test_teacher_bank_preview_and_assets_are_class_authorized(demo):
    sid = demo["server_id"]
    with db.session_scope() as s:
        labelled(s, sid, 900004, "C05.01.01")
        s.add(m.ProblemText(server_id=sid, problem_id=900004, extracted_text="题面合成内容", extract_status="ok"))
    with TestClient(create_app()) as c:
        assert c.post("/api/auth/login",json={"loginName":"demo-teacher","password":"test-pass","course":"C"}).status_code==200
        root=f"/api/teacher/classes/c{sid}-31/recommended-problems/900004"
        result=c.get(root)
        assert result.status_code==200 and result.json()["title"]=="推荐测试题900004"
        assert "submissions" not in result.json() and "testcases" not in result.json()
        assert c.get(f"/api/teacher/classes/c{sid}-999999/recommended-problems/900004").status_code==404
        c.post("/api/auth/logout")
        c.post("/api/auth/login",json={"loginName":UID,"password":"test-pass","course":"C"})
        assert c.get(root).status_code==403
