"""Exercise the real sync -> durable job -> model -> cloud conversation boundary with fake XDOJ/HTTP."""
import datetime as dt

import pytest
from sqlalchemy import select

from app import config, db, llm, models as m
from app.chat import notices, proactive
from app.xdoj import sync_meta, sync_submissions

pytestmark = pytest.mark.usefixtures("registered_source")


@pytest.fixture()
def submitted(ctx):
    sync_meta.sync_metadata(ctx)
    sync_submissions.poll_new_submissions(ctx)
    sync_submissions.fetch_detail(ctx, 537101)
    yield ctx.server_id
    llm.set_backend(None)


def jobs(s):
    return s.scalars(select(m.FetchTask).where(m.FetchTask.kind == notices.KIND)).all()


def messages(s):
    return s.scalars(select(m.ChatMessage).where(m.ChatMessage.failure_submission_id == 537101)).all()


@pytest.mark.parametrize("course", ["C", "D"])
def test_notice_uses_real_evidence_profile_and_plain_model_text_once(submitted, clock, monkeypatch, course):
    sid = submitted
    seen = []
    monkeypatch.setattr(notices.profile, "tutor_note", lambda *a: "最近容易把运算关系写错，应从题意和算式的对应关系解释")
    with db.session_scope() as s:
        assert not messages(s) and len(jobs(s)) == 1  # sync never calls a model or writes a placeholder
        s.get(m.Server, sid).course = course
        s.add(m.SubmissionLabel(server_id=sid, submission_id=537101, role="primary", error_code="AL01",
            skill_code="C03.01.03" if course == "C" else "D01.01.01", confidence=.9, line=3, is_current=True))
        s.add(m.ChatMessage(user_id="2500000001", server_id=sid, problem_id=406, course=course,
            role="student", content={"blocks": [{"t": "p", "text": "我检查过输入顺序了"}]}))
        s.add(m.ChatMessage(user_id="2500000001", server_id=sid, problem_id=406,
            course="D" if course == "C" else "C", role="student",
            content={"blocks": [{"t": "p", "text": "OTHER-COURSE-SECRET"}]}))
        s.add(m.ChatMessage(user_id="2500000002", server_id=sid, problem_id=406, course=course,
            role="student", content={"blocks": [{"t": "p", "text": "OTHER-STUDENT-SECRET"}]}))

    def backend(turns, json_mode, max_tokens, temperature):
        seen.append(turns)
        assert json_mode is False and max_tokens is None
        # Nested worker invocation cannot claim the in-flight lease or bill it twice.
        assert notices.run_pending(now=clock.now()) == 0
        return ('失败组的输出与要求的和不一致。你已经检查过读入，接下来把读入后的值和计算式逐步对照。\n\n'
            '<!-- agent:{"issues":["logic"],"steps":["读入","计算","输出"],"gap":1} -->', 20, 30)
    llm.set_backend(backend)
    assert notices.run_pending(now=clock.now()) == 1
    with db.session_scope() as s:
        row = messages(s)[0]
        assert row.course == course and row.content["proactive"]["source"] == "llm"
        assert row.content["proactive"]["model"] == config.DEEPSEEK_MODEL
        assert row.content["proactive"]["failedOutputsAvailable"] == 1
        assert row.content["blocks"][0]["text"].startswith("失败组的输出")
        assert any(b["t"] == "flow" for b in row.content["blocks"])
        assert jobs(s)[0].status == "done"
        assert s.scalar(select(m.LlmCall).where(m.LlmCall.prompt_id == "proactive_reply")).attempts == 1
        decision = s.scalar(select(m.DecisionLog).where(m.DecisionLog.kind == "notice",
            m.DecisionLog.chosen == "send:failure"))
        assert decision.ref["message"] == row.id and decision.probability == 1.0
        assert decision.context["analysisVersion"] == notices.VERSION
        assert decision.context["kind"] == "failure" and decision.context["recurrence"] is False
        for _ in range(3):
            proactive.on_failed_submission(s, s.get(m.Submission, (sid, 537101)), clock.now())
        assert len(jobs(s)) == 1 and len(messages(s)) == 1
    assert notices.run_pending(now=clock.now() + dt.timedelta(days=1)) == 0
    assert len(seen) == 1
    prompt = seen[0][1]["content"]
    if isinstance(prompt, list):
        prompt = "\n".join(part["text"] for part in prompt if part.get("type") == "text")
    for field in ('2 3\\n', '5\\n', '7\\n', 'a*b+1', '最近容易把运算关系写错', '我检查过输入顺序了', '【第 1 次提交】'):
        assert field in prompt
    assert '2500000001' not in prompt and '学生甲' not in prompt
    assert 'OTHER-COURSE-SECRET' not in prompt and 'OTHER-STUDENT-SECRET' not in prompt


def test_upstream_failure_has_no_teaching_fallback_and_backs_off(submitted, clock):
    calls = []
    def backend(*args):
        calls.append(1)
        raise llm.LLMUnavailable("test unavailable")
    llm.set_backend(backend)
    for minutes in (0, 15, 45):
        assert notices.run_pending(now=clock.now() + dt.timedelta(minutes=minutes)) == 1
        with db.session_scope() as s:
            assert not messages(s)
            assert len(jobs(s)) == 1 and jobs(s)[0].attempts == len(calls)
        assert notices.run_pending(now=clock.now() + dt.timedelta(minutes=minutes, seconds=1)) == 0
    with db.session_scope() as s:
        assert jobs(s)[0].status == "failed" and jobs(s)[0].last_error == "test unavailable"
        proactive.on_failed_submission(s, s.get(m.Submission, (submitted, 537101)), clock.now())
        assert len(s.scalars(select(m.LlmCall).where(m.LlmCall.prompt_id == "proactive_reply")).all()) == 3
    assert notices.run_pending(now=clock.now() + dt.timedelta(days=2)) == 0
    assert len(calls) == 3


def test_valid_plain_reply_is_not_rejected_for_missing_or_bad_markers(submitted, clock):
    llm.set_backend(lambda *a: ('先按题意确认算式。\n\n- 读入两个数。\n- 单独算出它们的和。'
        '\n<!-- agent:{"quote":{"from":999,"to":1000}} -->', 10, 10))
    assert notices.run_pending(now=clock.now()) == 1
    with db.session_scope() as s:
        blocks = messages(s)[0].content["blocks"]
        assert blocks == [{"t": "p", "text": "先按题意确认算式。\n\n- 读入两个数。\n- 单独算出它们的和。"}]


def test_newer_submission_suppresses_obsolete_notice_before_or_during_http(submitted, clock):
    calls = []
    def backend(*a):
        calls.append(1)
        with db.session_scope() as s:
            sub = s.get(m.Submission, (submitted, 537101))
            s.add(m.Submission(server_id=submitted, submission_id=537999, user_id=sub.user_id,
                problem_id=sub.problem_id, contest_id=sub.contest_id, class_id=sub.class_id,
                submit_time=clock.now(), judgement="AC", judgement_text="通过", detail_status="done"))
        return "先对照题意核对算式。", 10, 10
    llm.set_backend(backend)
    assert notices.run_pending(now=clock.now()) == 1
    with db.session_scope() as s:
        assert not messages(s) and jobs(s)[0].status == "done"
        sub = s.get(m.Submission, (submitted, 537101))
        ctx, materials, prompt, _ = notices.material(s, sub, clock.now())
        assert len(ctx.attempts) == 1 and "第 2 次提交" not in materials.prefix
    assert len(calls) == 1


def test_lease_and_access_checks_survive_worker_restart(submitted, clock):
    llm.set_backend(lambda *a: pytest.fail("A removed/obsolete student's job must not call the model"))
    with db.session_scope() as s:
        job = jobs(s)[0]
        job.status, job.attempts = "running", 1
        job.next_try_at = clock.now() + dt.timedelta(minutes=15)
    assert notices.run_pending(now=clock.now()) == 0
    with db.session_scope() as s:
        s.get(m.XClass, (submitted, 31)).removed_at = clock.now()
    assert notices.run_pending(now=clock.now() + dt.timedelta(minutes=15)) == 1
    with db.session_scope() as s:
        assert jobs(s)[0].status == "done" and not messages(s)


def test_compile_failure_model_receives_real_compiler_diagnostic(ctx, clock):
    sync_meta.sync_metadata(ctx)
    sync_submissions.poll_new_submissions(ctx)
    sync_submissions.fetch_detail(ctx, 537102)
    seen = []
    def backend(turns, json_mode, max_tokens, temperature):
        seen.append(turns[1]["content"])
        assert json_mode is False and max_tokens is None
        return "编译器指出返回语句附近缺少分号，先核对这条语句是否完整结束。", 10, 10
    llm.set_backend(backend)
    try:
        assert notices.run_pending(now=clock.now()) == 1
    finally:
        llm.set_backend(None)
    assert len(seen) == 1 and "expected ';' before '}'" in seen[0]
    with db.session_scope() as s:
        notice = s.scalar(select(m.ChatMessage).where(m.ChatMessage.failure_submission_id == 537102))
        assert notice.content["proactive"]["testCount"] == 0
        assert notice.content["blocks"][0]["text"].startswith("编译器指出")
