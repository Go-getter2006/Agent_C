"""Local portrait keeps real efficiency evidence without another generation request."""
import pytest
from types import SimpleNamespace
from sqlalchemy import func, select

from app import code_metrics, codequality, db, llm, models as m, portrait, progress

UID = "2500000001"


@pytest.mark.parametrize("archived", [False, True])
def test_local_efficiency_uses_measurements_without_archived_score(demo, monkeypatch, archived):
    monkeypatch.setattr(codequality, "ENGINE", "static")
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: pytest.fail("must not call model"))
    sid = demo["server_id"]
    with db.session_scope() as s:
        draft = m.Submission(server_id=sid, submission_id=998001, user_id=UID, problem_id=406,
            submit_time=db.now(), language="C", judgement="AC", detail_status="done")
        s.add(draft)
        s.add(m.SourceSnapshot(server_id=sid, submission_id=draft.submission_id,
            source_bytes=b"int main(){return 0;}", encoding="utf-8"))
        s.flush()
        row = codequality.enqueue(s, draft, "C")
        row.state, row.result = "ready", code_metrics.analyze("int main(){return 0;}")
        if archived:
            s.add(m.CodeAnalysis(user_id=UID, course="C", server_id=sid, problem_id=406,
                submission_id=draft.submission_id, version="archived-v1", model="deepseek-flash",
                fingerprint="efficiency-history", state="ready", result={
                    "metrics": {"efficiency": {"level": 2, "confidence": .9,
                        "reason": "原有的效率评价依据", "lines": [1]}}}))
        for ident, latest in ((998001, False), (998002, True)):
            s.add(m.Judge(server_id=sid, judge_id=ident, submission_id=draft.submission_id,
                          is_latest=latest, result="AC"))
        for ident, judge, passed, elapsed, memory in (
                (998001, 998001, True, 999, 999),  # stale judge must not contribute
                (998002, 998002, False, 888, 888),  # failing runs must not contribute
                (998003, 998002, True, 0, 0),  # measured zero is not missing data
                (998004, 998002, True, 10, 128)):
            s.add(m.JudgeRun(server_id=sid, run_id=ident, judge_id=judge, testcase_id=ident,
                passed=passed, run_time_ms=elapsed, memory_kb=memory))
        s.flush()
        snap = progress.Snapshot(s, UID, visible={(sid, 406)})
        snap.subs = {(sid, 406): [draft]}
        result = portrait.build(snap, [])
        efficiency = result["style"]["efficiency"]
        assert efficiency["count"] == 1
        record = efficiency["records"][0]
        assert "平均耗时 5.00 ms" in record["text"] and "最大内存 128 KB" in record["text"]
        assert "999" not in record["text"] and "888" not in record["text"]
        assert record["timeComplexity"]["value"] == "O(1)"
        # The active score is local even when an archived cloud score exists.
        assert efficiency["value"] == .3333
        assert "assessment" not in record and "lines" not in record
        assert s.scalar(select(func.count()).select_from(m.LlmCall)) == 0


def test_missing_run_data_has_an_explicit_explanation(demo, monkeypatch):
    monkeypatch.setattr(codequality, "ENGINE", "static")
    with db.session_scope() as s:
        snap = progress.Snapshot(s, UID)
        key = next(iter(snap.subs))
        draft = SimpleNamespace(server_id=key[0], submission_id=998099, submit_time=db.now())
        record = portrait.resource_performance(snap, {key: (draft, None)})[0]
        assert record["text"] == "这份提交暂未取得可用的评测耗时与内存记录。"
        assert "lines" not in record
