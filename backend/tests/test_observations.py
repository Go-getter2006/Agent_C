import datetime as dt
from types import SimpleNamespace
import pytest
from sqlalchemy import select, func
from app import db, models as m, observations as o, logs, quiz


def test_receipt_dedup_scope_and_unobserved_outcome(database):
    with db.session_scope() as s:
        actor=SimpleNamespace(id=1,student_id="u",course="C")
        item=o.receipts([{"problem":{"key":"p1-2"},"reason":"related skill"}],course="C",
            audience="student",scope={"student":"u"},model={"revision":"frozen"})[0]
        def auth(d):
            assert d["scope"]["student"]==actor.student_id
        o.record(s,actor,item["receipt"],"shown",auth)
        o.record(s,actor,item["receipt"],"shown",auth)
        rebuilt=o.receipts([{"problem":{"key":"p1-2"},"reason":"related skill"}],course="C",
            audience="student",scope={"student":"u"},model={"revision":"frozen"})[0]
        o.record(s,actor,rebuilt["receipt"],"shown",auth)
        assert s.scalar(select(func.count()).select_from(m.ResearchObservation))==1
        end=db.now()+dt.timedelta(seconds=1)
        rows=list(o.export_rows(s,["u"],"C",end-dt.timedelta(days=1),end))
        assert rows[0]["data"]["outcomeStatus"]=="not_observed_by_export_cutoff"
        assert list(o.export_rows(s,["other"],"C",end-dt.timedelta(days=1),end))==[]
        assert list(o.export_rows(s,["u"],"D",end-dt.timedelta(days=1),end))==[]
        actor.course="D"
        with pytest.raises(ValueError): o.record(s,actor,item["receipt"],"clicked",auth)
        with pytest.raises(ValueError): o.decode(item["receipt"]+"tamper")


def test_participation_and_versions():
    a=SimpleNamespace(events=[{"kind":"prepared"}],judged_has_bug=None,state="judge",skipped=False)
    assert o.participation(a)=={"prepared":True,"viewed":None,"answered":False,"completed":False,
        "incompleteAtExport":True,"skipped":False,"observationVersion":o.VERSION}
    assert logs.versions()["quizProtocol"]==quiz.PROTOCOL
    assert logs.versions()["reviewSchedule"]=="thompson-1"


def test_online_backup_restores_to_separate_file(tmp_path,monkeypatch):
    import sqlite3
    from app import research_backup as b
    source=tmp_path/"source.db"
    with sqlite3.connect(source) as c:
        c.execute("create table evidence(value text)");c.execute("insert into evidence values ('original')")
    monkeypatch.setattr(b.config,"DATABASE_URL","sqlite:///"+str(source))
    result=b.create_backup(tmp_path/"backups")
    with sqlite3.connect(tmp_path/"backups"/result["file"]) as c:
        assert c.execute("select value from evidence").fetchone()[0]=="original"
    assert b.create_backup(tmp_path/"backups")["status"]=="already_created"


def test_authenticated_receipts_and_teacher_scope(demo):
    from fastapi.testclient import TestClient
    from app.web.app import create_app
    sid=demo["server_id"]
    item={"problem":{"key":f"p{sid}-406"},"reason":"synthetic"}
    student=o.receipts([dict(item)],course="C",audience="student",scope={"student":"2500000001"})[0]
    teacher=o.receipts([dict(item)],course="C",audience="teacher",scope={"server":sid,"members":["2500000001"]})[0]
    with TestClient(create_app()) as c:
        url="/api/research/observation"
        assert c.post(url,json={"receipt":student["receipt"],"kind":"shown"}).status_code==401
        c.post("/api/auth/login",json={"loginName":"2500000001","password":"test-pass","course":"C"})
        for _ in range(2):
            assert c.post(url,json={"receipt":student["receipt"],"kind":"shown"}).status_code==200
        assert c.post(url,json={"receipt":teacher["receipt"],"kind":"shown"}).status_code==403
        c.post("/api/auth/logout")
        c.post("/api/auth/login",json={"loginName":"demo-teacher","password":"test-pass","course":"C"})
        url=f"/api/teacher/classes/c{sid}-31/recommendation-observation"
        assert c.post(url,json={"receipt":teacher["receipt"],"kind":"clicked"}).status_code==200
        assert c.post(url.replace("-31/","-999/"),json={"receipt":teacher["receipt"],"kind":"shown"}).status_code==404
    with db.session_scope() as s:
        assert s.scalar(select(func.count()).select_from(m.ResearchObservation))==2
