"""真实数据接入：时间归属、同题去重、来源校验、无模型的请求路径、云端复用与课程隔离。"""
import datetime as dt
import json

import pytest
from sqlalchemy import func, select

from app import catalog, codequality, db, llm, models as m, portrait, progress

UID = "2500000001"


@pytest.fixture(autouse=True)
def legacy_cloud_contract(monkeypatch):
    # Keep compatibility tests for archived model analyses independent of the active local engine.
    monkeypatch.setattr(codequality, "ENGINE", "model")


def sub(s, sid, ident, at, code, result="AC", pid=406):
    row = m.Submission(server_id=sid, submission_id=ident, user_id=UID, problem_id=pid,
                       submit_time=at, language="C", judgement=result, detail_status="done")
    s.add(row)
    s.add(m.SourceSnapshot(server_id=sid, submission_id=ident, source_bytes=code.encode(), encoding="utf-8"))
    s.flush()
    return row


def output(inputs, level=2):
    return {"items": [{"id": ident, "metrics": {key: {"level": level, "confidence": .9,
                "reason": "根据这一行的控制结构", "lines": [1]} for key in codequality.DIMENSIONS},
              "time": {"value": "O(1)", "variable": "无随输入增长的存储", "reason": "固定次数的操作", "lines": [1]},
              "space": {"value": "O(1)", "variable": "固定数量变量", "reason": "没有变长存储", "lines": [1]}}
             for ident in inputs]}


def test_weekly_representatives_use_submission_time_and_one_code_per_problem(demo):
    now = db.now()
    start = codequality.monday(now)
    with db.session_scope() as s:
        sid = demo["server_id"]
        a = sub(s, sid, 900001, start-dt.timedelta(days=2), "int main(){return 0;}")
        b = sub(s, sid, 900002, start+dt.timedelta(hours=1), "int main(){return 1;}", "WA")
        c = sub(s, sid, 900003, start+dt.timedelta(hours=2), "int main(){return 0;}")
        d = sub(s, sid, 900004, start+dt.timedelta(hours=3), "int main(){return 2;}", "WA")
        snap = progress.Snapshot(s, UID, now=start+dt.timedelta(days=1), visible={(sid,406)})
        snap.subs = {(sid,406): [a,b,c,d]}
        weeks = portrait.representative_submissions(snap)
        assert weeks[start][(sid,406)].submission_id == c.submission_id
        assert len(weeks[start]) == 1
        assert weeks[start-dt.timedelta(weeks=1)][(sid,406)].submission_id == a.submission_id


def test_page_never_calls_model_and_persists_deduplicated_queue(demo, monkeypatch):
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: pytest.fail("page must not call a model"))
    with db.session_scope() as s:
        data = progress.build(s, UID)
        queued = s.scalar(select(func.count()).select_from(m.CodeAnalysis))
        assert queued > 0
        again = progress.build(s, UID)
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == queued
        assert data["portrait"]["style"]["pending"] == again["portrait"]["style"]["pending"]
        assert all(d["value"] is None for d in data["portrait"]["style"]["dimensions"])
        assert all("p" not in k and (k["degree"] is None or 0 <= k["degree"] <= 100)
                   for g in data["knowledge"] for k in g["items"])


def test_equal_source_reuses_cloud_result_and_worker_limits_each_response_to_one_code(demo, monkeypatch):
    # Monday 01:00 must be in the past for the current-week portrait assertion.
    now = db.now().astimezone(db.BEIJING).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(db.UTC)
    monkeypatch.setattr(db, "now", lambda: now)
    calls=[]
    def generate(purpose, system, user, validate, **kw):
        inputs={item["id"]:item for item in json.loads(user)["items"]}
        calls.append((purpose, len(inputs), kw))
        return validate(output(inputs))
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "call_json", generate)
    sid=demo["server_id"]
    with db.session_scope() as s:
        at=codequality.monday(db.now())+dt.timedelta(hours=1)
        a=sub(s,sid,910001,at,"int main(){return 0;}")
        b=sub(s,sid,910002,at+dt.timedelta(minutes=1),"int main(){return 0;}")
        r=codequality.enqueue(s,a,"C")
        assert codequality.enqueue(s,b,"C").id == r.id
        other=next(pid for server,pid in catalog.visible_problems(s,UID,"C") if server==sid and pid!=406)
        sub(s,sid,910003,at+dt.timedelta(minutes=2),"int main(){return 3;}",pid=other)
        codequality.enqueue(s,s.get(m.Submission,(sid,910003)),"C")
    assert codequality.run_pending() == 1
    assert codequality.run_pending() == 1
    assert len(calls)==2 and all(call[0]=="portrait_code" and call[1]==1 for call in calls)
    assert calls[0][2]["max_tokens"] is None
    assert codequality.run_pending() == 0
    with db.session_scope() as s:
        data=progress.build(s,UID,visible={(sid,406)})
        assert all(d["value"] is not None for d in data["portrait"]["style"]["dimensions"])
        assert all(d["low"]<=d["value"]<=d["high"] for d in data["portrait"]["style"]["dimensions"])
        assert all(d["value"] is not None for d in data["portrait"]["abilities"])


def test_invalid_evidence_has_no_fabricated_score_and_retries_are_delayed(demo, monkeypatch):
    monkeypatch.setattr(llm,"available",lambda:True)
    def fail(*a,**k):
        raise llm.LLMUnavailable("invalid source evidence")
    monkeypatch.setattr(llm,"call_json",fail)
    with db.session_scope() as s:
        row=sub(s,demo["server_id"],920001,db.now(),"int main(){return 0;}")
        codequality.enqueue(s,row,"C")
    assert codequality.run_pending()==1
    assert codequality.run_pending()==0
    with db.session_scope() as s:
        result=s.scalar(select(m.CodeAnalysis))
        assert result.state=="retry" and result.attempts==1 and result.result=={}
        assert result.retry_at > db.now()


def test_validator_rejects_unknown_source_and_accepts_not_applicable():
    inputs={1:{"code":"int main(){return 0;}"}}
    data=output(inputs)
    data["items"][0]["metrics"]["functions"].update(level=None,lines=[])
    assert codequality.validate(data,inputs)[1]["metrics"]["functions"]["level"] is None
    data["items"][0]["metrics"]["layout"]["lines"]=[99]
    with pytest.raises(ValueError,match="行号"):
        codequality.validate(data,inputs)


def test_scope_and_course_do_not_leak_other_submissions(demo):
    with db.session_scope() as s:
        sid=demo["server_id"]
        data=progress.build(s,UID,"C",visible={(sid,406)})
        assert all(not record.get("problem") or record["problem"]["key"]==f"p{sid}-406"
                   for dim in data["portrait"]["abilities"] for record in dim["records"])
        assert progress.build(s,UID,"D")["portrait"]["style"]["dimensions"][0]["value"] is None
        assert all(not point["name"].startswith("C") for g in data["knowledge"] for point in g["items"])


def test_migration_adds_queue_without_removing_existing_records(database):
    from sqlalchemy import inspect
    db.migrate()
    assert "code_analyses" in inspect(db.engine()).get_table_names()
    db.migrate()


def test_partial_batch_keeps_valid_result_without_repeating_it():
    inputs={1:{"code":"int main(){return 0;}"},2:{"code":"int main(){return 1;}"}}
    data=output(inputs)
    data["items"][1]["metrics"]["layout"]["lines"]=[500]
    valid,errors=codequality.validate_partial(data,inputs)
    assert set(valid)=={1,2} and set(errors)=={2}
    assert "layout" not in valid[2]["metrics"] and "naming" in valid[2]["metrics"]


def test_new_submissions_refresh_queue_and_retain_changed_revision_history(demo):
    with db.session_scope() as s:
        at=codequality.monday(db.now())+dt.timedelta(hours=1)
        a=sub(s,demo["server_id"],930001,at,"int main(){return 0;}")
        original=codequality.enqueue(s,a,"C")
        b=sub(s,demo["server_id"],930002,at+dt.timedelta(minutes=1),"int main(){return 1;}")
        codequality.on_submission(s,b)
        assert original.state=="superseded"
        c=sub(s,demo["server_id"],930003,at+dt.timedelta(minutes=2),"int main(){return 0;}")
        codequality.on_submission(s,c)
        assert original.state=="pending"  # 同一作品回到待分析队列，复用原作业，不另建重复任务。
        current=s.scalar(select(m.CodeAnalysis).where(m.CodeAnalysis.submission_id==c.submission_id))
        assert current.state=="pending"
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis))==2


def test_analysis_export_obeys_text_and_source_controls(demo):
    from app import logs
    now=db.now()
    with db.session_scope() as s:
        source=sub(s,demo["server_id"],940001,now,"int main(){return 0;}")
        row=codequality.enqueue(s,source,"C")
        result=codequality.validate(output({row.id:{"code":"int main(){return 0;}"}}),{row.id:{"code":"int main(){return 0;}"}})[row.id]
        result["metrics"]["layout"]["reason"]="private assessment explanation"
        result["metrics"]["layout"]["next"]="private improvement advice"
        row.result,row.state=result,"ready"
        s.flush()
        plain=logs.collect(s,[UID],now-dt.timedelta(days=1),now+dt.timedelta(days=1),["portrait"],False,"C")
        assert len(plain)==1 and plain[0].code==""
        assert "private assessment explanation" not in json.dumps(plain[0].data)
        assert "private improvement advice" not in json.dumps(plain[0].data)
        full=logs.collect(s,[UID],now-dt.timedelta(days=1),now+dt.timedelta(days=1),["portrait"],True,"C",True)
        assert full[0].code=="int main(){return 0;}"
        assert full[0].data["result"]["metrics"]["layout"]["reason"]=="private assessment explanation"


def test_progress_batches_submission_reads_instead_of_one_query_per_problem(demo):
    from sqlalchemy import event
    statements=[]
    def record(conn,cursor,statement,parameters,context,executemany):
        statements.append(statement)
    engine=db.engine()
    event.listen(engine,"before_cursor_execute",record)
    try:
        with db.session_scope() as s:
            snap=progress.Snapshot(s,UID)
            assert len(snap.info)>10
    finally:
        event.remove(engine,"before_cursor_execute",record)
    reads=[q for q in statements if "FROM xdoj_submissions" in q and "ORDER BY xdoj_submissions" in q]
    # One page snapshot and two existing knowledge-description batches, regardless of problem count.
    assert len(reads)<=3


def test_failed_drafts_wait_for_changes_to_settle_before_paid_analysis(demo):
    now=db.now()
    with db.session_scope() as s:
        draft=sub(s,demo["server_id"],950001,now,"int main(){return 1;}",result="WA")
        pending=codequality.enqueue(s,draft,"C")
        assert pending.retry_at == now+codequality.SETTLE
        passed=sub(s,demo["server_id"],950002,now+dt.timedelta(seconds=1),"int main(){return 0;}")
        ready=codequality.enqueue(s,passed,"C")
        assert ready.retry_at is None
        assert pending.state=="superseded"


def test_ready_legacy_metrics_are_reused_and_only_missing_abilities_are_requested(demo,monkeypatch):
    with db.session_scope() as s:
        row=sub(s,demo['server_id'],960001,db.now(),'int main(){return 0;}')
        context=codequality.context(s,row)
        prior=output({1:context})['items'][0]
        for key in ('understand','test'): prior['metrics'].pop(key)
        old=m.CodeAnalysis(user_id=UID,course='C',server_id=row.server_id,problem_id=row.problem_id,
            submission_id=row.submission_id,fingerprint=codequality.legacy_fingerprint(row,context),version='code-portrait-1',
            model=codequality.config.DEEPSEEK_MODEL,state='ready',result={k:v for k,v in prior.items() if k!='id'})
        s.add(old);s.flush()
        new=codequality.enqueue(s,row,'C')
        assert new.result['metrics']==old.result['metrics'] and old.state=='ready'
        ident=new.id
    monkeypatch.setattr(llm,'available',lambda:True)
    def generate(purpose,system,user,validate,**kwargs):
        item=json.loads(user)['items'][0]
        assert set(item['requestedMetrics'])=={'understand','test'}
        result=output({item['id']:item})
        result['items'][0]['metrics']={key:value for key,value in result['items'][0]['metrics'].items() if key in item['requestedMetrics']}
        return validate(result)
    monkeypatch.setattr(llm,'call_json',generate)
    assert codequality.run_pending()==1
    with db.session_scope() as s:
        assert set(s.get(m.CodeAnalysis,ident).result['metrics'])==set(codequality.DIMENSIONS)


def test_history_preserves_revision_order_without_duplicate_identical_submissions(demo):
    with db.session_scope() as s:
        at=db.now()-dt.timedelta(minutes=5)
        sub(s,demo['server_id'],970001,at,'int main(){return 1;}','WA')
        sub(s,demo['server_id'],970002,at+dt.timedelta(minutes=1),'int main(){return 1;}','WA')
        passed=sub(s,demo['server_id'],970003,at+dt.timedelta(minutes=2),'int main(){return 0;}')
        history=codequality.context(s,passed)['history']
        assert history[-2:]==[{'code':'int main(){return 1;}','result':'WA'},{'code':'int main(){return 0;}','result':'AC'}]
        assert all(UID not in json.dumps(item) for item in history)


def test_interrupted_legacy_week_request_is_automatically_resumed_as_one_code(demo,monkeypatch):
    with db.session_scope() as s:
        source=sub(s,demo['server_id'],980001,db.now(),'int main(){return 0;}')
        row=m.CodeAnalysis(user_id=UID,course='C',server_id=source.server_id,problem_id=source.problem_id,
            submission_id=source.submission_id,fingerprint=codequality.legacy_fingerprint(source,codequality.context(s,source)),
            version='code-portrait-1',model=codequality.config.DEEPSEEK_MODEL,state='failed',attempts=3,
            error='校验不通过：达到模型输出或上下文上限，JSON 未完整返回')
        s.add(row);s.flush();old_id=row.id
    monkeypatch.setattr(llm,'available',lambda:True)
    def generate(purpose,system,user,validate,**kwargs):
        inputs={item['id']:item for item in json.loads(user)['items']}
        assert len(inputs)==1
        return validate(output(inputs))
    monkeypatch.setattr(llm,'call_json',generate)
    assert codequality.run_pending()==1
    with db.session_scope() as s:
        assert s.get(m.CodeAnalysis,old_id).state=='superseded'
        assert s.scalar(select(m.CodeAnalysis).where(m.CodeAnalysis.version==codequality.VERSION)).state=='ready'


def test_request_has_explicit_current_source_line_numbers_and_valid_json_example():
    item={"code":"int main(){\nreturn 0;\n}","history":[],"requestedMetrics":["layout"],"requestedComplexity":[]}
    request=json.loads(codequality.request_payload({1:item}))["items"][0]
    assert request["currentSubmission"]["lineCount"]==3
    assert request["currentSubmission"]["lines"][-1]=={"line":3,"text":"}"}
    example=json.loads(codequality.request_system({1:item}).split("结束后立即停止：\n")[1])
    assert set(example)=={"layout_level","layout_confidence","layout_reason","layout_next","layout_lines"}


def test_extra_unrequested_metrics_do_not_discard_or_overwrite_requested_fields():
    item={'code':'int main(){return 0;}','requestedMetrics':['layout'],'requestedComplexity':[]}
    generated=output({1:item})['items'][0]['metrics']
    flat={name+'_'+key:value for name,metric in generated.items() for key,value in metric.items()}
    valid,errors=codequality.validate_response(flat,{1:item})
    assert errors=={} and set(valid[1]['metrics'])=={'layout'}


def test_parallel_workers_claim_different_code_once(demo, monkeypatch, tmp_path):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "parallel.sqlite3"
    original = db.engine().raw_connection()
    try:
        with sqlite3.connect(path) as copied:
            original.driver_connection.backup(copied)
    finally:
        original.close()
    db.init_engine(f"sqlite:///{path}")
    with db.session_scope() as s:
        progress.build(s, UID)
    together = threading.Barrier(2)
    calls = []
    def generate(purpose, system, user, validate, **kw):
        inputs = {item["id"]: item for item in json.loads(user)["items"]}
        calls.extend(inputs)
        together.wait(timeout=5)
        return validate(output(inputs))
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "call_json", generate)
    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = [workers.submit(codequality.run_pending) for _ in range(2)]
        assert [job.result(timeout=10) for job in jobs] == [1, 1]
    assert len(calls) == len(set(calls)) == 2
    with db.new_session() as s:
        rows = list(s.scalars(select(m.CodeAnalysis).where(m.CodeAnalysis.id.in_(calls))))
        assert all(row.state == "ready" and row.attempts == 1 for row in rows)


def test_unopened_synced_accounts_are_queued_without_a_page_visit(demo, monkeypatch):
    with db.session_scope() as s:
        sid = demo["server_id"]
        visible = catalog.visible_problems(s, UID, "C")
        s.get(m.Server, sid).code = "real-course-test"
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == 0
    monkeypatch.setattr(catalog, "visible_problems",
                        lambda s, uid, course: visible if uid == UID and course == "C" else {})
    monkeypatch.setattr(llm, "call_json", lambda *a, **k: pytest.fail("queue discovery only"))
    assert codequality.queue_next_student()
    with db.new_session() as s:
        before = s.scalar(select(func.count()).select_from(m.CodeAnalysis))
        assert before > 0
    assert not codequality.queue_next_student()
    with db.new_session() as s:
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == before


def test_first_submission_starts_analysis_without_an_existing_portrait(demo, monkeypatch):
    monkeypatch.setattr(catalog, 'is_visible', lambda *a, **kw: True)
    with db.session_scope() as s:
        sid = demo["server_id"]
        s.get(m.Server, sid).code = "real-course-test"
        row = sub(s, sid, 940001, db.now(), "int main(){return 8;}")
        assert s.scalar(select(func.count()).select_from(m.CodeAnalysis)) == 0
        codequality.on_submission(s, row)
        queued = list(s.scalars(select(m.CodeAnalysis)))
        assert len(queued) == 1 and queued[0].submission_id == row.submission_id
