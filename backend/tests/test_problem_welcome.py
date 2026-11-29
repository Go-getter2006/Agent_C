"""从同步评测到会话已读的闭环，全程使用假 XDOJ。"""
import datetime as dt
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import db, llm, models as m
from app.chat import notices, proactive
from app.web.app import create_app
from app.xdoj import endpoints, sync_meta, sync_submissions

UID = "2500000001"
pytestmark = pytest.mark.usefixtures("registered_source")


@pytest.fixture(autouse=True)
def notice_model():
    llm.set_backend(lambda *a: ("这次有一组通过。先检查计算的是否为题目要求的和，再用公开样例逐步核对。", 10, 10))
    yield
    llm.set_backend(None)


def deliver(clock):
    for _ in range(10):
        if not notices.run_pending(now=clock.now()):
            break


def finish_notice(ctx, fake, number):
    """先有列表、再从假 XDOJ 取得源码/逐组评测/输出，不能只插一个总结果就视为取证完成。"""
    sub = deepcopy(fake.submissions[537101])
    sub.id = number
    sub.judges[0].id = number + 1000000
    for index, run in enumerate(sub.judges[0].runs):
        run.id = number * 10 + index
    fake.submissions[number] = sub
    sync_submissions.fetch_detail(ctx, number)
    deliver(ctx)


def test_reading_empty_homework_thread_only_reads_messages(ctx, fake, clock, monkeypatch):
    monkeypatch.setattr("app.config.AUTH_MODE", "dev")
    sync_meta.sync_metadata(ctx)
    key = f"p{ctx.server_id}-406"
    url = f"/api/threads/{key}"

    def triggers():
        with db.session_scope() as s:
            return s.scalars(select(m.Trigger.id).where(m.Trigger.kind == "student_active").order_by(m.Trigger.id)).all()

    with TestClient(create_app()) as client:
        assert client.post("/api/auth/login", json={"loginName": UID, "password": "test-pass"}).status_code == 200
        assert client.get("/api/homeworks").status_code == 200
        before = triggers()
        assert before
        response = client.get(url)
        assert response.status_code == 200 and response.json() == {"messages": []}
        assert triggers() == before

        row = endpoints.SubmissionRow(990000, UID, "", 406, 501, 31, clock.now(), "C", "答案错误", 0)
        with db.session_scope() as s:
            assert sync_submissions._store_submission(s, ctx, row, False) == 1
        assert client.get(url).json()["messages"] == []
        finish_notice(ctx, fake, row.submission_id)
        messages = client.get(url).json()["messages"]
        assert len(messages) == 1 and messages[0]["role"] == "agent" and messages[0]["unreadNotice"]
        text = str(messages[0]["blocks"])
        assert "先检查计算的是否为题目要求的和" in text and "评测明细还不足" not in text
        assert client.get("/api/status").json()["unread"]["problems"][key] == messages[0]["id"]
        assert triggers() == before


def test_sync_writes_once_and_only_acknowledges_the_visible_notice(ctx, fake, clock, monkeypatch):
    monkeypatch.setattr("app.config.AUTH_MODE", "dev")
    sid = ctx.server_id
    sync_meta.sync_metadata(ctx)
    with db.session_scope() as s:
        active = m.ChatRound(user_id=UID, course="C", server_id=sid, problem_id=407,
                             started_at=clock.now(), last_message_at=clock.now(), status="open")
        s.add(active)
    sync_submissions.poll_new_submissions(ctx)
    sync_submissions.fetch_detail(ctx, 537101)
    sync_submissions.fetch_detail(ctx, 537104)
    deliver(clock)
    with db.session_scope() as s:
        first = s.scalar(select(m.ChatMessage).where(m.ChatMessage.failure_submission_id == 537101))
        assert first is not None and first.round_id is None
        assert s.get(m.ChatRound, active.id).status == "open"
        row = endpoints.SubmissionRow(990001, UID, "", 406, 501, 31, clock.now(), "C", "答案错误", 0)
        assert sync_submissions._store_submission(s, ctx, row, False) == 1
        assert sync_submissions._store_submission(s, ctx, row, False) == 0
        assert s.scalar(select(m.ChatMessage).where(m.ChatMessage.failure_submission_id == row.submission_id)) is None
    finish_notice(ctx, fake, row.submission_id)
    with db.session_scope() as s:
        second = s.scalar(select(m.ChatMessage).where(m.ChatMessage.failure_submission_id == row.submission_id))
        assert second and second.id != first.id
        assert proactive.on_failed_submission(s, s.get(m.Submission, (sid, row.submission_id)), clock.now()) is None

    key, other = f"p{sid}-406", f"p{sid}-407"
    with TestClient(create_app()) as client:
        url = "/api/threads/" + key
        assert client.get(url).status_code == 401
        assert client.post("/api/auth/login", json={"loginName":UID, "password":"test-pass"}).status_code == 200
        def unread():
            return client.get("/api/status").json()["unread"]
        assert unread()["problems"][key] == second.id and f"h{sid}-501" in unread()["homeworks"]
        msgs = client.get(url).json()["messages"]
        assert [msg["id"] for msg in msgs if msg.get("unreadNotice")] == [first.id, second.id]
        assert client.post(url + "/welcome").json()["messages"] == msgs
        assert all(msg["role"] == "agent" and "proactive" not in msg for msg in msgs)
        client.post("/api/threads/" + other + "/read", json={"ids":[second.id]})
        client.post(url + "/read", json={"ids":[first.id]})
        assert unread()["problems"][key] == second.id
        client.post("/api/auth/logout")
        client.post("/api/auth/login", json={"loginName":"2500000002", "password":"test-pass"})
        client.post(url + "/read", json={"ids":[second.id]})
        client.post("/api/auth/logout")
        client.post("/api/auth/login", json={"loginName":UID, "password":"test-pass"})
        assert unread()["problems"][key] == second.id
        client.post(url + "/read", json={"ids":[second.id]})
        assert key not in unread()["problems"] and other in unread()["problems"]


@pytest.mark.parametrize("backfill", [True, False])
def test_pending_to_failed_and_old_backfill(ctx, clock, backfill):
    sync_meta.sync_metadata(ctx)
    row = endpoints.SubmissionRow(537101, UID, "", 406, 501, 31, clock.now(), "C", "评测中", None)
    with db.session_scope() as s:
        sync_submissions._store_submission(s, ctx, row, backfill)
        assert s.scalar(select(m.ChatMessage.id)) is None
    clock.advance(dt.timedelta(days=1).total_seconds())
    sync_submissions.fetch_detail(ctx, row.submission_id)
    sync_submissions.fetch_detail(ctx, row.submission_id)
    deliver(clock)
    with db.session_scope() as s:
        notices = s.scalars(select(m.ChatMessage).where(m.ChatMessage.failure_submission_id == row.submission_id)).all()
        assert len(notices) == (0 if backfill else 1)


def test_reading_the_newest_notice_clears_older_ones(ctx, fake, clock, monkeypatch):
    """看到了一道题最新的提醒，更早的、没往上翻到的提醒也算看过：作业和题目上的红点不再一直挂着。"""
    monkeypatch.setattr("app.config.AUTH_MODE", "dev")
    sid = ctx.server_id
    sync_meta.sync_metadata(ctx)
    for no in (990101, 990102):
        with db.session_scope() as s:
            row = endpoints.SubmissionRow(no, UID, "", 406, 501, 31, clock.now(), "C", "答案错误", 0)
            sync_submissions._store_submission(s, ctx, row, False)
        finish_notice(ctx, fake, no)
        clock.advance(60)
    with db.session_scope() as s:
        older, newer = (s.scalar(select(m.ChatMessage.id).where(m.ChatMessage.failure_submission_id == no))
                        for no in (990101, 990102))
    key = f"p{sid}-406"
    with TestClient(create_app()) as client:
        client.post("/api/auth/login", json={"loginName": UID, "password": "test-pass"})
        assert client.get("/api/status").json()["unread"]["problems"][key] == newer
        client.post(f"/api/threads/p{sid}-407/read", json={"ids": [newer]})   # 别的题的对话里报的不算
        assert client.get("/api/status").json()["unread"]["problems"][key] == newer
        client.post(f"/api/threads/{key}/read", json={"ids": [newer]})
        assert key not in client.get("/api/status").json()["unread"]["problems"]
    with db.session_scope() as s:
        assert s.get(m.ChatMessage, older).notice_read_at is not None
