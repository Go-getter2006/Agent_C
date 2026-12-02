"""Persisted work is reused; new work receives prior findings and only unseen revisions."""
import datetime as dt
import json

import pytest

from sqlalchemy import func, select

from app import codequality, db, llm, models as m
from tests.test_portrait import UID, output, sub


@pytest.fixture(autouse=True)
def legacy_cloud_contract(monkeypatch):
    monkeypatch.setattr(codequality, "ENGINE", "model")


def worker(monkeypatch, calls):
    monkeypatch.setattr(llm, "available", lambda: True)
    def generate(purpose, system, user, validate, **kwargs):
        items = json.loads(user)["items"]
        calls.extend(items)
        return validate(output({item["id"]: item for item in items}))
    monkeypatch.setattr(llm, "call_json", generate)


def test_new_code_uses_saved_analysis_and_actual_delta(demo, monkeypatch):
    calls = []
    worker(monkeypatch, calls)
    sid, at = demo["server_id"], db.now() - dt.timedelta(hours=2)
    original = "int main(){\nint total = 0;\nreturn total;\n}"
    current = original.replace("int total = 0;", "int total = 1;")
    with db.session_scope() as s:
        first = sub(s, sid, 951001, at, original)
        baseline_id = codequality.enqueue(s, first, "C").id
    assert codequality.run_pending() == 1
    # The next work should read the actual baseline and intervening revisions only.
    build_context = codequality.context
    def check_context(*args, **kwargs):
        assert kwargs.get("with_history") is False
        return build_context(*args, **kwargs)
    monkeypatch.setattr(codequality, "context", check_context)
    with db.session_scope() as s:
        second = sub(s, sid, 951002, at + dt.timedelta(minutes=1), current)
        codequality.on_submission(s, second)
    assert codequality.run_pending() == 1
    assert len(calls) == 2
    latest = calls[-1]
    assert latest["previousAnalysis"]["metrics"]["layout"]["level"] == 2
    assert latest["history"] == []
    assert "\n".join(row["text"] for row in latest["currentSubmission"]["lines"]) == current
    assert "-int total = 0;" in latest["changes"] and "+int total = 1;" in latest["changes"]
    with db.session_scope() as s:
        row = codequality.enqueue(s, s.get(m.Submission, (sid, 951002)), "C")
        assert row.state == "ready" and row.result["_context"]["baseline"] == baseline_id
    assert codequality.run_pending() == 0 and len(calls) == 2


def test_late_historical_submission_does_not_reanalyse_completed_code(demo, monkeypatch):
    calls = []
    worker(monkeypatch, calls)
    sid, at = demo["server_id"], db.now() - dt.timedelta(hours=2)
    with db.session_scope() as s:
        current = sub(s, sid, 952001, at, "int main(){return 3;}")
        original_id = codequality.enqueue(s, current, "C").id
    assert codequality.run_pending() == 1
    with db.session_scope() as s:
        sub(s, sid, 952000, at - dt.timedelta(minutes=1), "int main(){return 2;}", "WA")
    with db.session_scope() as s:
        row = codequality.enqueue(s, s.get(m.Submission, (sid, 952001)), "C")
        assert row.id == original_id and row.state == "ready"
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == 1
    assert codequality.run_pending() == 0 and len(calls) == 1


def test_completed_old_fingerprint_is_reused_without_paid_work(demo, monkeypatch):
    calls = []
    worker(monkeypatch, calls)
    sid, at = demo["server_id"], db.now() - dt.timedelta(hours=2)
    with db.session_scope() as s:
        current = sub(s, sid, 953001, at, "int main(){return 3;}")
        data = codequality.context(s, current)
        saved = codequality.validate(output({1: data}), {1: data})[1]
        legacy = m.CodeAnalysis(user_id=UID, course="C", server_id=sid, problem_id=current.problem_id,
            submission_id=current.submission_id, fingerprint=codequality.historical_fingerprint(current, data),
            version=codequality.VERSION, model=codequality.config.DEEPSEEK_MODEL, state="ready", result=saved)
        s.add(legacy)
        s.flush()
        legacy_id = legacy.id
    with db.session_scope() as s:
        row = codequality.enqueue(s, s.get(m.Submission, (sid, 953001)), "C")
        assert row.state == "ready" and row.result == saved
        assert row.id == legacy_id and s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == 1
    assert codequality.run_pending() == 0 and calls == []


def test_progress_cache_reuses_student_and_teacher_scope_and_updates_on_own_work(demo, monkeypatch):
    from app import accounts, progress
    from app.web import cache

    builds = []
    build = progress.build
    def tracked(*args, **kwargs):
        builds.append(args[1])
        return build(*args, **kwargs)
    monkeypatch.setattr(progress, "build", tracked)
    with db.session_scope() as s:
        initial = cache.learning_progress(s, UID, "C")
        classes = accounts.active_class_keys(s, UID, "C")
        assert classes and initial["summary"]["total"]
    with db.session_scope() as s:
        assert cache.learning_progress(s, UID, "C", class_keys=classes) == initial
    with db.session_scope() as s:
        foreign = sub(s, demo["server_id"], 954000, db.now(), "int main(){return 1;}")
        foreign.user_id = "another-student"
    with db.session_scope() as s:
        assert cache.learning_progress(s, UID, "C") == initial
        assert builds == [UID]
        empty = cache.learning_progress(s, UID, "C", class_keys=[])
        assert empty["summary"]["total"] == 0 and empty["activity"]["homeworks"] == []
    with db.session_scope() as s:
        sub(s, demo["server_id"], 954001, db.now(), "int main(){return 2;}")
    with db.session_scope() as s:
        changed = cache.learning_progress(s, UID, "C")
        assert changed["summary"]["thisWeek"] == initial["summary"]["thisWeek"] + 1
        assert len(builds) == 3
