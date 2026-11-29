"""Production reply boundary: final checks, bounded retries, honest failures and source citations."""
import json
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func

from app import config, db, llm, model_jobs, models as m
from app.chat import context, reply, retro, talk, workflow
from app.chat.policy import Decision
from app.web.app import create_app


def produce(s, ctx):
    return workflow._produce(s, ctx, Decision("R02", "NA", "甲", "concept"), "concept", "为什么", [], None, "", "concept", {})


def test_final_validation_is_in_one_bounded_call_and_records_failure(database):
    calls = []
    def backend(messages, *_):
        calls.append(messages)
        return json.dumps({"before": "根据你的学情，这是 H0 的问题。"}, ensure_ascii=False), 100, 20
    llm.set_backend(backend)
    try:
        with db.session_scope() as s:
            with pytest.raises(llm.LLMUnavailable, match="内部用语"):
                produce(s, context.Ctx(user_id="test"))
            llm.flush_records(s)
            row = s.scalars(select(m.LlmCall).where(m.LlmCall.prompt_id == "reply").order_by(m.LlmCall.id.desc())).first()
            assert not row.ok and row.attempts == 2 and "内部用语" in row.error
        assert len(calls) == 2 and "内部用语" in calls[1][-1]["content"]
    finally:
        llm.set_backend(None)


def test_specific_final_failure_is_rewritten_once_and_counted(database):
    calls = []
    def backend(messages, _json, maximum, _temp):
        assert maximum is None
        calls.append(messages)
        value = "请看第 999 行。" if len(calls) == 1 else "循环每次访问前，都要保证下标仍在数组范围内。"
        return json.dumps({"before": value}, ensure_ascii=False), 100, 20
    llm.set_backend(backend)
    try:
        with db.session_scope() as s:
            draft, source, checked, retries = produce(s, context.Ctx(user_id="test", source="int a[3];"))
            assert source == "llm" and retries == 1 and checked["ok"]
            assert "数组范围" in draft.before and len(calls) == 2
            assert "不存在的第 999 行" in calls[1][-1]["content"]
    finally:
        llm.set_backend(None)


def test_concept_can_introduce_a_function_and_exceed_a_suggested_length(database):
    text = "大小写比较可以用 `tolower` 解释。" + "先核对字符含义，再说明处理过程。" * 23
    llm.set_backend(lambda *_: (json.dumps({"before": text}, ensure_ascii=False), 100, 200))
    try:
        with db.session_scope() as s:
            draft, source, checked, retries = produce(s, context.Ctx(user_id="test", source="char word[8];"))
            assert source == "llm" and checked["ok"] and retries == 0 and len(draft.before) > 300
    finally:
        llm.set_backend(None)


def test_unavailable_model_never_becomes_a_concept_refusal(database):
    with db.session_scope() as s, pytest.raises(llm.LLMUnavailable):
        produce(s, context.Ctx(user_id="test"))


def test_tutoring_prompt_change_does_not_unblock_unrelated_background_jobs(database, monkeypatch):
    with db.session_scope() as s:
        digest = model_jobs.fingerprint("unchanged problem", "label-problem-2")
        assert model_jobs.start(s, 1, "label_problem", 42, digest)
        model_jobs.finish(s, 1, "label_problem", 42, "unchanged invalid evidence", permanent=True)
        monkeypatch.setattr(config, "CHAT_PROMPT_VERSION", "another-tutoring-version")
        assert model_jobs.fingerprint("unchanged problem", "label-problem-2") == digest
        assert not model_jobs.start(s, 1, "label_problem", 42, digest)


def test_unavailable_reflection_does_not_become_a_completed_conversation(demo):
    from tests.test_summary import _reflect_setup
    import datetime as dt
    with db.session_scope() as s:
        sub, now = _reflect_setup(s)
        thread = (sub.server_id, sub.problem_id)
        before = s.scalar(select(func.count()).select_from(m.ChatMessage))
    with pytest.raises(llm.LLMUnavailable), db.session_scope() as s:
        workflow.handle(s, "2500000001", thread, "边界没处理好", now=now + dt.timedelta(minutes=1))
    with db.session_scope() as s:
        assert s.scalar(select(func.count()).select_from(m.ChatMessage)) == before


def test_legacy_failure_is_not_used_as_a_previous_explanation():
    old = "这个概念我现在讲不了，讲解功能暂时用不了。可以换一个和你的代码有关的具体问题问我。"
    turns = [("agent", "需要先保证下标不越界。"), ("student", "为什么"), ("agent", old)]
    shown = talk.dialogue(turns)
    assert "下标不越界" in shown and "学生：为什么" in shown and old not in shown


def test_source_fence_becomes_a_real_quote_but_new_code_cannot_pretend_to_be_one():
    sources = {2: "int n = 3;\nfor (int j = 0; j < n; j++) {\n    a[j] = 1;\n}"}
    text, blocks = retro._source_fences("看这里：\n```c\na[j] = 1;\n```\n检查下标范围。", sources, {2})
    assert "```" not in text and "检查下标范围" in text
    block = blocks[0]
    assert "第 2 次" in block["caption"] and block["lines"][3 - block["start"]].strip() == "a[j] = 1;"
    with pytest.raises(ValueError, match="真实提交版本与行号"):
        retro._source_fences("```c\na[j] = 2;\n```", sources, {2})


def test_failed_http_reply_rolls_back_messages_but_keeps_usage(demo):
    def backend(messages, *_):
        if "分析" in messages[0]["content"][:20]:
            return '{"intent":"CONCEPT","hasAttempt":false}', 20, 10
        return json.dumps({"before": "根据你的学情，这是 H0。"}, ensure_ascii=False), 100, 20
    with TestClient(create_app()) as client:
        assert client.post("/api/auth/login", json={"loginName": "2500000001", "password": "test-pass"}).status_code == 200
        with db.session_scope() as s:
            before = s.scalar(select(func.count()).select_from(m.ChatMessage))
        llm.set_backend(backend)
        try:
            response = client.post(f"/api/threads/p{demo['server_id']}-406/messages", json={"text": "为什么"})
            assert response.status_code == 502
        finally:
            llm.set_backend(None)
        with db.session_scope() as s:
            assert s.scalar(select(func.count()).select_from(m.ChatMessage)) == before
            row = s.scalars(select(m.LlmCall).where(m.LlmCall.prompt_id == "reply").order_by(m.LlmCall.id.desc())).first()
            assert row and not row.ok and row.attempts == 2 and "内部用语" in row.error

