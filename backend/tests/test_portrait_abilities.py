import datetime as dt
from types import SimpleNamespace

from app import code_metrics, db, llm, models as m, portrait_abilities as scores


def fixture(s, items):
    now = db.now()
    subs, info, skills = {}, {}, {}
    for pid, ident, result, day, skill, code in items:
        key = (1, pid)
        sub = SimpleNamespace(server_id=1, problem_id=pid, submission_id=ident,
                              submit_time=now + dt.timedelta(days=day), judgement=result)
        subs.setdefault(key, []).append(sub)
        info[key] = SimpleNamespace(title=f"题目{pid}")
        skills[key] = [skill] if skill else []
        if code is not None:
            s.add(m.SourceSnapshot(server_id=1, submission_id=ident, source_bytes=code.encode(), encoding="utf-8"))
    s.flush()
    snap = SimpleNamespace(s=s, subs=subs, info=info, skills=skills, now=now, course="C")
    snap.problem_view = lambda k: {"key": f"p{k[0]}-{k[1]}", "title": info[k].title, "brief": ""}
    latest = {key: (values[-1], None) for key, values in subs.items()}
    return snap, latest


def run(snap, latest, pairs=()):
    result = scores.build(snap, latest, lambda k, sub, row: {
        "problem": snap.problem_view(k), "title": snap.info[k].title, "time": sub.submit_time.isoformat()}, pairs)
    return {d["id"]: d for d in result}


CODE = "int main(){return 0;}"


def test_no_work_is_zero_and_one_question_cannot_create_full_ability(database, monkeypatch):
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no API")))
    with db.session_scope() as s:
        snap, latest = fixture(s, [])
        assert all(d["value"] == 0 for d in run(snap, latest).values())
        snap, latest = fixture(s, [(1, 11, "AC", -1, "C05.01", CODE)])
        result = run(snap, latest)
        assert list(d["name"] for d in result.values()) == ["题意理解", "思路设计", "编码实现", "边界处理", "调试改错", "举一反三"]
        assert result["understand"]["value"] == .3333
        assert result["boundary"]["value"] < result["implement"]["value"]
        assert result["transfer"]["value"] == 0
        assert all(d["value"] <= .3334 for d in result.values())


def test_same_problem_resubmissions_do_not_inflate_evidence(database):
    with db.session_scope() as s:
        snap, latest = fixture(s, [(1, n, "WA" if n < 50 else "AC", -1, "C05.01", CODE) for n in range(1, 51)])
        result = run(snap, latest)
        assert result["implement"]["count"] == result["debug"]["count"] == 1
        assert result["debug"]["value"] == .3333
        assert result["transfer"]["value"] == 0


def test_transfer_uses_later_first_try_not_final_result_or_broad_topic(database):
    with db.session_scope() as s:
        snap, latest = fixture(s, [(1, 11, "AC", -5, "C05.01", CODE),
            (2, 12, "WA", -3, "C05.01", CODE), (2, 13, "AC", -2, "C05.01", CODE),
            (3, 14, "AC", -1, "C05.02", CODE), (4, 15, "AC", 1, "C05.01", CODE)])
        result = run(snap, latest)
        assert result["transfer"]["count"] == 1
        assert result["transfer"]["value"] == 0
        assert result["transfer"]["records"][0]["problem"]["key"] == "p1-2"
        assert result["transfer"]["records"][0]["related"]["key"] == "p1-1"


def test_transfer_rewards_consistently_good_new_questions_and_review_is_only_bonus(database):
    review = [(SimpleNamespace(judged_has_bug=True, judge_correct=True, skipped=False), None)]
    with db.session_scope() as s:
        snap, latest = fixture(s, [(1, 11, "AC", -3, "C05.01", CODE)])
        assert run(snap, latest, review)["transfer"]["value"] == 0
        snap2, latest2 = fixture(s, [(2, 12, "AC", -1, "C05.01", CODE)])
        snap.subs.update(snap2.subs); snap.info.update(snap2.info); snap.skills.update(snap2.skills); latest.update(latest2)
        basic = run(snap, latest)["transfer"]["value"]
        improved = run(snap, latest, review)["transfer"]["value"]
        assert basic > 0 and 0 < improved - basic <= .0501


def test_confirmed_formatting_fault_does_not_erase_design_and_boundary_fix_counts(database):
    with db.session_scope() as s:
        snap, latest = fixture(s, [(1, 11, "WA", -1, "C05.01", CODE),
            (2, 12, "WA", -3, "C05.01", CODE), (2, 13, "AC", -2, "C05.01", CODE)])
        s.add(m.SubmissionLabel(server_id=1, submission_id=11, error_code="IO04", confidence=.9, skill_code="C01.02"))
        s.add(m.SubmissionLabel(server_id=1, submission_id=12, error_code="AL02", confidence=.9, skill_code="C05.01"))
        s.flush()
        result = run(snap, latest)
        assert result["design"]["value"] > result["implement"]["value"]
        boundary = {r["problem"]["key"]: r for r in result["boundary"]["records"]}
        understand = {r["problem"]["key"]: r for r in result["understand"]["records"]}
        assert "已修复" in boundary["p1-2"]["text"]
        assert "边界" not in understand["p1-1"]["text"]


def test_redundancy_does_not_punish_required_repetition_or_accumulation():
    necessary = code_metrics.analyze('int main(){int x=0; x=x+1; x=x+1; if(x){x=2;}else{x=2;} return x;}')
    assert necessary["metrics"]["redundancy"]["score"] in (None, 1.)
    repeated = code_metrics.analyze('int main(){int x=0;\nx=7;\nx=7;\nreturn x;}')
    assert repeated["metrics"]["redundancy"]["score"] < 1.
    assert repeated["metrics"]["redundancy"]["lines"] == [3]
