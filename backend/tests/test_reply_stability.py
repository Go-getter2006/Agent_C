"""Production replies: no content gate or rewrite, original model text and real transport failures."""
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


@pytest.mark.parametrize("body", [
    {"before": "根据你的学情，先看初值。这是 H0。"},
    {"before": "第 406 题里，`total` 表示累计值。"},
    {"before": "可以举一个 3 5 的例子。😊"},
    {"before": "看第 999 行只是模型本轮的说法。"},
    {"before": "可以这样理解。", "code": "int x = 0;\n" * 20},
    {"before": "先看循环边界。", "issues": ["logic"]},
    {"before": "先看循环边界。", "issues": ["logic"], "steps": ["先检查范围", "再读取元素"], "gap": 99},
    {"before": "检查这一步。", "quote": {"from": 999, "to": 1000}},
    {"before": "解释保留。", "quote": {"from": "wrong", "to": 1, "mark": "wrong"}},
])
def test_model_answer_is_not_rejected_or_rewritten_for_content(database, body):
    calls = []
    def backend(messages, *_):
        calls.append(messages)
        return json.dumps(body, ensure_ascii=False), 100, 20
    llm.set_backend(backend)
    try:
        with db.session_scope() as s:
            draft, source, checked, retries = workflow._produce(
                s, context.Ctx(user_id="test", source="int a[3];"),
                Decision("R12", "H0", "甲", "diagnose"), "diagnose", "为什么", [], None, "", "diagnose", {})
            assert body["before"] in draft.before and source == "llm" and checked["ok"]
            assert retries == 0 and len(calls) == 1
            llm.flush_records(s)
            row = s.scalar(select(m.LlmCall).where(m.LlmCall.prompt_id == "reply").order_by(m.LlmCall.id.desc()))
            assert row.ok and row.attempts == 1 and not row.error
    finally:
        llm.set_backend(None)


def test_plain_model_answer_is_preserved_without_a_format_rewrite(database):
    calls = []
    text = "先保证下标在数组内，再读元素。\n\n```c\nint x = 1;\n```"
    def backend(messages, *_):
        calls.append(messages)
        return text, 100, 20
    llm.set_backend(backend)
    try:
        with db.session_scope() as s:
            draft, source, checked, retries = produce(s, context.Ctx(user_id="test"))
            blocks = reply.to_blocks(draft, context.Ctx(user_id="test"))
            assert blocks[0]["text"] == text.split("\n")[0]
            assert blocks[1]["lines"] == ["int x = 1;"]
            assert source == "llm" and checked["ok"] and retries == 0 and len(calls) == 1
    finally:
        llm.set_backend(None)


@pytest.mark.parametrize("flow", ["pending", "ask_which", "passed", "ack"])
def test_missing_evidence_or_submission_does_not_replace_the_question_with_a_status(database, flow):
    calls = []
    answer = "用目前已有的代码也可以解释这个循环条件。"
    def backend(messages, *_):
        calls.append(messages)
        return json.dumps({"before": answer}), 100, 20
    llm.set_backend(backend)
    try:
        with db.session_scope() as s:
            draft, source, _, retries = workflow._produce(
                s, context.Ctx(user_id="test"), Decision("R00", "NA", "甲", flow),
                flow, "为什么", [], None, "", flow, {})
            assert draft.before == answer and source == "llm" and retries == 0 and len(calls) == 1
    finally:
        llm.set_backend(None)


def test_failed_image_reply_does_not_silently_resend_without_images(database, monkeypatch):
    calls = []
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-no-network")
    monkeypatch.setattr(config, "DEEPSEEK_VISION_MODEL", config.DEEPSEEK_MODEL)
    def upstream(*args, **kwargs):
        calls.append(kwargs)
        raise llm.LLMUnavailable("image upstream unavailable")
    monkeypatch.setattr(llm, "_http_backend", upstream)
    from app.chat.prompt_context import PromptContext
    materials = PromptContext(document="", images=[("公开题图", b"test-image")], prefix="", index="", tests=[])
    with pytest.raises(llm.LLMUnavailable, match="image upstream unavailable"):
        reply.generate_llm(context.Ctx(user_id="test"), Decision("R02", "NA", "甲", "concept"),
                           "concept", "图里为什么", [], materials=materials)
    assert len(calls) == 1


def test_incomplete_json_is_model_text_not_a_format_rejection(database):
    calls = []
    raw = '{"before":"unfinished'
    def backend(messages, json_mode, *_):
        assert json_mode is False
        calls.append(messages)
        return raw, 100, 20
    llm.set_backend(backend)
    try:
        with db.session_scope() as s:
            draft, source, _, retries = produce(s, context.Ctx(user_id="test"))
            assert draft.before == raw and source == "llm" and retries == 0
            llm.flush_records(s)
            row = s.scalar(select(m.LlmCall).where(m.LlmCall.prompt_id == "reply").order_by(m.LlmCall.id.desc()))
            assert row.ok and row.attempts == 1
        assert len(calls) == 1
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
    example = "```c\na[j] = 2;\n```"
    text, blocks = retro._source_fences(example, sources, {2})
    assert text == example and blocks == []


def test_failed_http_reply_rolls_back_messages_but_keeps_usage(demo):
    def backend(messages, *_):
        if "分析" in messages[0]["content"][:20]:
            return '{"intent":"CONCEPT","hasAttempt":false}', 20, 10
        raise llm.LLMUnavailable("upstream unavailable")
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
            assert row and not row.ok and row.attempts == 1 and row.error == "upstream unavailable"



def test_plan_guidance_keeps_model_code_and_explanation_without_template(database):
    from app.chat import plan
    answer = "这是原因。" * 90 + "\n```c\nint i = 0;\n```"
    calls = []
    def backend(messages, *_):
        calls.append(messages)
        return json.dumps({"reply": answer}), 100, 250
    llm.set_backend(backend)
    try:
        out, source = plan.guide([{"title": "读入", "how": "读取整数"}], 0, 0, "为什么", "题面", "C", [])
        assert out == answer and source == "llm" and len(calls) == 1
    finally:
        llm.set_backend(None)
    with pytest.raises(llm.LLMUnavailable):
        plan.guide([{"title": "读入"}], 0, 0, "为什么", "题面", "C", [])


def test_reflection_keeps_model_code_without_a_second_request(database):
    from app.chat import summary
    calls = []
    answer = "可以用这个局部例子理解。\n```c\nint i = 0;\n```"
    def backend(messages, *_):
        calls.append(messages)
        return json.dumps({"reply": answer}), 100, 40
    llm.set_backend(backend)
    try:
        out, source = summary.reflect_reply(summary.ReflectFacts(ac=None, names=[], fix=[]), "我不知道", [], "C")
        assert out == answer and source == "llm" and len(calls) == 1
    finally:
        llm.set_backend(None)


def test_actual_reply_request_has_no_json_or_tool_format_constraint(database, monkeypatch):
    import httpx
    payloads = []
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-no-network")
    def upstream(url, **kwargs):
        payloads.append(kwargs["json"])
        return httpx.Response(200, json={"choices":[{"message":{"content":"不知道没关系，我们从路径分段这一步看。"}}]})
    monkeypatch.setattr(llm.httpx, "post", upstream)
    with db.session_scope() as s:
        draft, _, _, _ = produce(s, context.Ctx(user_id="test"))
        assert "不知道没关系" in draft.before
    assert len(payloads) == 1
    assert not ({"response_format", "tools", "tool_choice", "max_tokens"} & payloads[0].keys())
    assert payloads[0]["model"] == config.DEEPSEEK_MODEL


def test_dont_know_followup_can_reference_a_complete_long_source(database):
    from app.chat.prompt_context import PromptContext
    source = "\n".join(f"int value_{n} = {n};" for n in range(20))
    raw = '我们从这段的执行顺序看。\n<!-- agent:{"quotes":[{"attempt":1,"from":1,"to":20,"mark":[12]}]} -->'
    calls = []
    def backend(messages, mode, *_):
        assert mode is False and "我不知道" in messages[1]["content"]
        calls.append(messages)
        return raw, 50, 25
    llm.set_backend(backend)
    try:
        materials = PromptContext("", [], "", "", [], {1:source})
        draft = retro.reply([], "我不知道", [], "C", materials=materials, focus=1)
        assert draft.before == "我们从这段的执行顺序看。"
        assert draft.submission_quotes[0]["lines"] == source.splitlines()
        assert draft.submission_quotes[0]["mark"] == [12] and len(calls) == 1
    finally:
        llm.set_backend(None)
