"""用已有/合成证据验证去重、退避和大输入处理，不请求真实模型。"""
import json

import httpx
import pytest
from sqlalchemy import select

from app import config, db, llm, model_jobs, models as m
from app.labeling import problems
from app.sandbox import ProgramResult, RunResult


def test_job_backoff_survives_sessions_and_resets_with_input(database):
    with db.session_scope() as s:
        assert model_jobs.start(s, 1, "label_problem", 8, "original")
        model_jobs.finish(s, 1, "label_problem", 8, "HTTP 400", permanent=True)
    with db.session_scope() as s:
        assert not model_jobs.start(s, 1, "label_problem", 8, "original")
        assert model_jobs.start(s, 1, "label_problem", 8, "new-input")
        model_jobs.finish(s, 1, "label_problem", 8, "timeout")
    with db.session_scope() as s:
        assert not model_jobs.start(s, 1, "label_problem", 8, "new-input")
        # 不同服务器不共用退避状态。
        assert model_jobs.start(s, 2, "label_problem", 8, "new-input")


def test_large_testcases_are_explicit_previews_without_losing_case_ids():
    small, huge = "1 2\n", "BEGIN\n" + "1234 " * 600000 + "\nEND"
    cases = [m.Testcase(server_id=1, testcase_id=i, problem_id=9, input_bytes=value,
                        input_encoding="utf-8", output_bytes=b"", output_encoding="utf-8")
             for i, value in enumerate((small.encode(), huge.encode(), None), 1)]
    rows = problems.testcase_input(cases)
    assert [r["testcaseId"] for r in rows] == [1, 2, 3]
    assert rows[0]["standardInput"] == small
    assert rows[2]["standardInput"] is None and rows[2]["standardOutput"] == ""
    preview = rows[1]["standardInput"]
    assert preview["complete"] is False and preview["chars"] == len(huge)
    assert preview["head"].startswith("BEGIN") and preview["tail"].endswith("END")
    assert len(json.dumps(rows)) < 20000


def test_failed_reference_reuses_saved_candidate_without_new_calls(database, monkeypatch):
    with db.session_scope() as s:
        s.add(m.Server(id=1, code="test", name="test", course="C", base_url="http://fake.test"))
        s.flush()
        s.add(m.Problem(server_id=1, problem_id=9, title="test"))
        s.flush()
        s.add(m.ProblemText(server_id=1, problem_id=9, extracted_text="输入一个数，输出它本身"))
        s.add(m.ReferenceSolution(server_id=1, problem_id=9, origin="llm", verified=False,
                                   source_code="int main(){return 0;}"))
        s.add(m.Testcase(server_id=1, problem_id=9, testcase_id=1, input_bytes=b"1", output_bytes=b"1"))
    calls = []
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(problems, "sandbox_available", lambda: True)
    monkeypatch.setattr(problems, "verify_solution", lambda *a: calls.append("verify") or False)
    monkeypatch.setattr(llm, "call_json", lambda *a, **kw: pytest.fail("不应付费重新生成"))
    for _ in range(2):
        with db.session_scope() as s:
            assert problems.reference_solution(s, 1, 9) is None
            assert len(s.scalars(select(m.ReferenceSolution)).all()) == 1
    assert calls == ["verify"]


def test_large_expected_output_does_not_hit_quiz_output_limit(database, monkeypatch):
    expected = "abc\n" * (config.SANDBOX_OUTPUT_LIMIT // 4 + 5)
    with db.session_scope() as s:
        s.add(m.Testcase(server_id=1, problem_id=9, testcase_id=1,
                         input_bytes=b"", input_encoding="utf-8", output_bytes=expected.encode(), output_encoding="utf-8"))
    def run(_source, inputs, **kw):
        assert inputs == [""] and kw["output_limit"] >= len(expected.encode())
        return ProgramResult(status="ok", runs=[RunResult(status="ok", stdout=expected)])
    monkeypatch.setattr(problems, "run_program", run)
    with db.session_scope() as s:
        assert problems.verify_solution(s, 1, 9, "int main(){return 0;}")


def test_http_error_records_safe_metadata_without_provider_body(database, monkeypatch):
    monkeypatch.setattr(config, "DEEPSEEK_API_KEY", "test-secret-never-log")
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(400, json={"error": {
        "type": "invalid_request_error", "code": "context_length_exceeded", "param": "messages",
        "message": "private student source and test-secret-never-log"}}))
    llm.set_backend(None)
    with pytest.raises(llm.LLMUnavailable, match="context_length_exceeded"):
        llm.call_json("label_problem", "Output JSON", "{}", lambda d: d)
    with db.session_scope() as s:
        llm.flush_records(s)
        row = s.scalar(select(m.LlmCall).where(m.LlmCall.prompt_id == "label_problem").order_by(m.LlmCall.id.desc()))
        assert row.attempts == 1 and row.tokens_in == row.tokens_out == 0
        assert "param=messages" in row.error and "private" not in row.error and "secret" not in row.error
