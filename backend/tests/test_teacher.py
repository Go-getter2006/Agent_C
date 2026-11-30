"""教师端：权限按班级控制；图模型只在教师端出现；教师用 XDOJ 账号登录。"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import config, crypto, db, graphmodel, mastery, sources
from app import models as m
from app.web import teacher as teacher_api
from app.web.app import create_app
from app.xdoj.fake import FakeXdoj

UID = "2500000001"


pytestmark = pytest.mark.usefixtures("offline_chat_model")


@pytest.fixture()
def client(demo):
    with TestClient(create_app()) as c:
        yield c


def login(c, name, password="test-pass"):
    return c.post("/api/auth/login", json={"loginName": name, "password": password})


def dev(c, course="C"):
    """开发者账号：研究（模型检验、理解评估、求助效果）和数据（日志申请、数据源）两块只给它。"""
    return c.post("/api/auth/login", json={"loginName": "dev-test", "password": "dev-pass", "course": course})


def test_interventions_count_completed_linked_reviews(client, demo):
    with db.session_scope() as s:
        sample = s.scalars(select(m.QuizItem)).first()
        def review_item(skill):
            row = m.ReviewItem(user_id=UID, skill_code=skill, origin="recurrence", origin_server_id=demo["server_id"])
            s.add(row)
            s.flush()
            return row
        item = review_item("C-test")
        review_item("D-test")
        for uid, reason, state, correct, skipped in [
                (UID, "review", "done", True, False), (UID, "review", "done", False, False),
                (UID, "review", "done", False, True), (UID, "review", "judge", None, False),
                (UID, "after_pass", "done", True, False), ("other", "review", "done", True, False)]:
            s.add(m.QuizAttempt(user_id=uid, item_id=sample.id, quiz_type="JUDGE", review_item_id=item.id,
                                skill_code=item.skill_code, reason=reason, state=state, correct=correct, skipped=skipped))
    assert dev(client).status_code == 200
    rows = client.get(f"/api/teacher/classes/c{demo['server_id']}-31/interventions").json()["rows"]
    row = next(r for r in rows if r["code"] == "C-test")
    assert (row["right"], row["completed"]) == (1, 2)
    assert list(row["people"]) == [UID]
    assert row["people"][UID]["right"] == 1 and row["people"][UID]["completed"] == 2
    assert row["people"][UID]["reasons"] == ["改正后又出现了同样的错误"]
    assert not any(r["code"] == "D-test" for r in rows)


def test_roles_are_separated(client):
    assert login(client, UID).json()["role"] == "student"
    for path in ("/api/teacher/classes", "/api/teacher/sources", f"/api/teacher/students/{UID}",
                 "/api/teacher/classes/c1-31/overview", "/api/teacher/classes/c1-31/graph",
                 "/api/teacher/classes/c1-31/interventions"):
        assert client.get(path).status_code == 403, path
    client.post("/api/auth/logout")
    assert login(client, "demo-teacher").json() == {"role": "teacher", "name": "演示教师", "course": "C"}
    for path in ("/api/homeworks", "/api/progress", "/api/threads/general"):
        assert client.get(path).status_code == 403, path


def test_research_and_data_only_for_developer(client, demo):
    """老师只有“班级”一块；研究（模型检验、理解评估、求助效果）和数据（日志申请、数据源）只给开发者账号。"""
    key = f"c{demo['server_id']}-31"
    research = [f"/api/teacher/classes/{key}/graph", f"/api/teacher/classes/{key}/interventions", f"/api/teacher/classes/{key}/rating",
                f"/api/teacher/classes/{key}/help", f"/api/teacher/classes/{key}/exam-replay?exam=2026-11-20T16:00:00Z", "/api/teacher/logs", "/api/teacher/sources"]
    login(client, "demo-teacher")
    for path in research:
        assert client.get(path).status_code == 403, path
    assert client.post("/api/teacher/logs", json={"ids": UID, "dateFrom": "2026-11-01", "dateTo": "2026-11-30",
                                                  "kinds": ["submission"], "purpose": "看看"}).status_code == 403
    assert client.get(f"/api/teacher/classes/{key}/overview").status_code == 200
    client.post("/api/auth/logout")
    # 开发者：.env 的 DEV_ACCOUNT、DEV_PASSWORD，一个账号一个密码，登录时照样选课程；看这门课所有的班
    assert client.post("/api/auth/login", json={"loginName": "dev-test", "password": "test-pass"}).status_code == 401
    assert dev(client).json() == {"role": "admin", "name": "开发者", "course": "C"}
    for path in research:
        assert client.get(path).status_code == 200, path
    assert len(client.get("/api/teacher/classes").json()["classes"]) == 2
    with db.session_scope() as s:
        assert s.scalar(select(m.User).where(m.User.login_name == "dev-test")).role == "admin"
    client.post("/api/auth/logout")
    assert dev(client, "D").status_code in (200, 400)   # 数据结构没接入时 400；接入了照样能登录


@pytest.mark.parametrize("remove_teacher", [False, True])
def test_developer_removal_revokes_access_and_stops_sync(ctx, fake, monkeypatch, remove_teacher):
    from dataclasses import replace

    from app.web import auth
    from app.xdoj import sync_meta, sync_submissions
    from app.xdoj.daemon import Daemon

    monkeypatch.setattr(teacher_api, "_test_transport", fake.transport())
    monkeypatch.setattr(auth, "_failures", {})
    monkeypatch.setattr(config, "AUTH_MODE", "dev")
    fake.classes.append({"id": 32, "classId": 32, "className": "测试二班", "ownerId": fake.teacher_id})
    fake.contests.append({**fake.contests[0], "id": 502, "classes": [{"id": 32}]})
    other_uid = "2902100009"
    fake.add_student(other_uid, "学生丁", 32)
    sid = ctx.server_id
    with TestClient(create_app()) as teacher_client, TestClient(create_app()) as admin_client, \
            TestClient(create_app()) as student_client, TestClient(create_app()) as other_client:
        assert login(teacher_client, fake.teacher_id, fake.password).status_code == 200
        with db.session_scope() as s:
            ctx.source_id = s.scalar(select(m.DataSource.id).where(m.DataSource.server_id == sid))
        sync_meta.sync_metadata(ctx)
        sync_submissions.poll_new_submissions(ctx)
        assert login(student_client, UID).status_code == 200
        assert login(other_client, other_uid).status_code == 200
        key = f"c{sid}-31"
        route = (f"/api/teacher/sources/{ctx.source_id}/remove" if remove_teacher
                 else f"/api/teacher/sources/classes/{key}/remove")
        assert student_client.post(route).status_code == 403
        assert teacher_client.post(route).status_code == 403
        assert dev(admin_client).status_code == 200
        source = admin_client.get("/api/teacher/sources").json()["sources"][0]
        assert source["teacherName"] == fake.teacher_name and len(source["rosters"]) == 2
        assert admin_client.post(route).status_code == 200
        assert admin_client.post(route).status_code == 200
        assert student_client.get("/api/homeworks").status_code == 401
        assert login(student_client, UID).status_code in (401, 403)
        assert other_client.get("/api/homeworks").status_code == (401 if remove_teacher else 200)
        if remove_teacher:
            assert teacher_client.get("/api/teacher/classes").status_code == 401
            assert login(teacher_client, fake.teacher_id, fake.password).status_code == 403
        else:
            keys = [row["key"] for row in teacher_client.get("/api/teacher/classes").json()["classes"]]
            assert keys == [f"c{sid}-32"]
        fake.add_student("2500000010", "新学生", 31)
        start_requests = len(fake.requests)
        sync_meta.sync_classes_and_roster(ctx)
        assert sum(path == "/user/listStudents.do" for _, path in fake.requests[start_requests:]) == (
            0 if remove_teacher else 1)
        original = fake.submissions[537101]
        fake.submissions[537105] = replace(original, id=537105)
        fake.submissions[537106] = replace(original, id=537106, user_id=other_uid, class_id=32, contest_id=502)
        assert sync_submissions.poll_new_submissions(ctx) == (0 if remove_teacher else 1)
        before_detail = len(fake.requests)
        assert sync_submissions.fetch_detail(ctx, 537101) == "skipped"
        assert not sync_submissions.recheck_submission(ctx, 537101)
        assert len(fake.requests) == before_detail
        if remove_teacher:
            daemon = Daemon([ctx])
            daemon.step()
            assert daemon.contexts == []
    with db.session_scope() as s:
        assert s.get(m.Student, "2500000010") is None
        assert s.get(m.Submission, (sid, 537101)) is not None
        assert s.get(m.Submission, (sid, 537105)) is None
        assert s.get(m.XClass, (sid, 31)).removed_at is not None
        assert (s.get(m.XClass, (sid, 32)).removed_at is not None) == remove_teacher


def test_shared_roster_stays_active_until_its_last_teacher_is_removed(ctx):
    from app import accounts

    sid, cid = ctx.server_id, 31
    with db.session_scope() as s:
        first = m.DataSource(server_id=sid, teacher_user_id="first")
        second = m.DataSource(server_id=sid, teacher_user_id="second")
        s.add_all([first, second, m.Student(user_id=UID)])
        s.flush()
        cls = m.XClass(server_id=sid, class_id=cid, data_source_id=first.id)
        s.add_all([cls, m.Enrollment(server_id=sid, class_id=cid, user_id=UID),
                   m.ClassSource(server_id=sid, class_id=cid, data_source_id=first.id),
                   m.ClassSource(server_id=sid, class_id=cid, data_source_id=second.id)])
        accounts.remove_teacher_source(s, first, db.now())
        assert accounts.active_class_keys(s, UID, "C") == {(sid, cid)}
        accounts.remove_teacher_source(s, second, db.now())
        assert accounts.active_class_keys(s, UID, "C") == set()


@pytest.mark.parametrize("roster_prefetched", [False, True])
def test_students_need_their_teachers_first_web_login_and_roster(ctx, fake, monkeypatch, roster_prefetched):
    from dataclasses import replace

    from app.web import auth
    from app.xdoj import store, sync_meta
    from app.xdoj.daemon import Daemon

    sid = ctx.server_id
    second = "2767000002"
    fake.classes.append({"id": 32, "classId": 32, "className": "测试二班", "ownerId": fake.teacher_id})
    fake.add_student(second, "二班学生", 32)
    fake.student_passwords.update({UID: "student-first-pass", second: "student-second-pass"})
    monkeypatch.setattr(teacher_api, "_test_transport", fake.transport())
    monkeypatch.setattr(auth, "_failures", {})
    with db.session_scope() as s:
        prepared = m.DataSource(server_id=sid, teacher_user_id=fake.teacher_id, from_env=True)
        unrelated = m.DataSource(server_id=sid, teacher_user_id="another-teacher", last_login_at=db.now())
        s.add_all([prepared, unrelated])
        s.flush()
        ctx.source_id = prepared.id
        other = replace(ctx, source_id=unrelated.id)
        # 别的老师已同步过这台服务器，不影响新老师首次同步的调度。
        store.set_time(s, sid, "last_meta_at", db.now())
        store.set_time(s, sid, other.metadata_key("last_meta_at"), ctx.now())
    if roster_prefetched:
        sync_meta.sync_metadata(ctx)
    daemon = Daemon([other])
    with TestClient(create_app()) as teacher, TestClient(create_app()) as student:
        assert login(student, UID, "student-first-pass").status_code == 401
        if roster_prefetched:
            with db.session_scope() as s:
                u = s.scalar(select(m.User).where(m.User.login_name == UID))
                student.cookies.set("pda_session", crypto.sign_session(u.id, "C"))
            assert student.get("/api/homeworks").status_code == 401
            student.cookies.clear()
        assert login(teacher, fake.teacher_id, fake.password).status_code == 200
        if not roster_prefetched:
            assert login(student, UID, "student-first-pass").status_code == 401
        start = len(fake.requests)
        assert daemon.step() == "trigger" and len(fake.requests) == start
        if not roster_prefetched:
            daemon.contexts.append(ctx)
            assert not daemon._meta_due(other)
            assert daemon.step() == "meta"
        for uid, password in fake.student_passwords.items():
            assert login(student, uid, password).status_code == 200
        assert len(teacher.get("/api/teacher/classes").json()["classes"]) == 2
        if roster_prefetched:
            # 能登录另一个班的学生也不能打开尚未开通的班级的题。
            with db.session_scope() as s:
                never_signed_in = m.DataSource(server_id=sid, teacher_user_id="third-teacher", from_env=True)
                s.add(never_signed_in)
                s.flush()
                s.add_all([
                    m.XClass(server_id=sid, class_id=33, data_source_id=never_signed_in.id),
                    m.Enrollment(server_id=sid, class_id=33, user_id=UID),
                    m.Contest(server_id=sid, contest_id=503, title="尚未开放的作业"),
                    m.ContestClass(server_id=sid, contest_id=503, class_id=33),
                    m.Problem(server_id=sid, problem_id=409, title="尚未开放的题目"),
                    m.ContestProblem(server_id=sid, contest_id=503, problem_id=409),
                ])
            assert login(student, UID, "student-first-pass").status_code == 200
            assert student.get(f"/api/problems/p{sid}-406").status_code == 200
            assert student.get(f"/api/problems/p{sid}-409").status_code == 404


def _avg_to_pass(server_id: int, uid: str) -> float:
    """独立算一遍：每道通过的题交到第几次第一次通过，取平均。"""
    with db.session_scope() as s:
        subs = s.scalars(select(m.Submission).where(m.Submission.server_id == server_id, m.Submission.user_id == uid)
                         .order_by(m.Submission.submission_id)).all()
    by: dict[int, list[str]] = {}
    for x in subs:
        by.setdefault(x.problem_id, []).append(x.judgement)
    tries = [js.index("AC") + 1 for js in by.values() if "AC" in js]
    return round(sum(tries) / len(tries), 1)


def test_class_overview_and_students(client, demo):
    login(client, "demo-teacher")
    sid = demo["server_id"]
    classes = client.get("/api/teacher/classes").json()["classes"]
    assert [(c["name"], c["students"]) for c in classes] == [("C 语言程序设计 01 班", 12), ("C 语言程序设计 02 班", 1)]
    key = f"c{sid}-31"
    ov = client.get(f"/api/teacher/classes/{key}/overview").json()
    assert ov["class"]["students"] == 12 and "knowledge" not in ov and "overconfident" not in ov
    # 要讲的知识点：待加强、卡住过、没来问的人多的排前面，带最常见的错误；全部知识点在知识图谱里看
    focus = ov["focus"]
    assert 0 < len(focus) <= 6 and {"code", "name", "weak", "stuck", "silent", "error"} == set(focus[0])
    load = [f["weak"] + f["stuck"] + f["silent"] for f in focus]
    assert load == sorted(load, reverse=True) and all(x > 0 for x in load)
    top = next(f for f in focus if f["code"] == "C06.03")   # 林晓等人在“求最值”上待加强、卡住过
    assert top["weak"] >= 1 and top["stuck"] >= 1 and top["error"]["name"]
    assert {"code", "name", "students", "count"} == set(ov["errors"][0])
    assert ov["errors"][0]["count"] >= ov["errors"][-1]["count"]
    assert [h["title"] for h in ov["homeworks"]] == ["上机练习：一维数组", "上机练习：循环结构", "上机练习：选择结构"]
    rows = client.get(f"/api/teacher/classes/{key}/students").json()
    me = next(r for r in rows["students"] if r["userId"] == UID)
    assert (me["name"], me["tried"], me["passed"], me["submissions"], me["stuck"]) == ("林晓", 12, 9, 22, 2)
    assert me["avgToPass"] == _avg_to_pass(demo["server_id"], UID)
    assert rows["total"] == 14 and len(rows["students"]) == 12
    detail = client.get(f"/api/teacher/students/{UID}", params={"classKey": key}).json()["assignmentMastery"]
    assert all(me[k] == value for k, value in detail.items()) and me["coveredProblems"] == 12


def test_student_detail_has_internal_fields_for_teacher(client):
    login(client, "demo-teacher")
    d = client.get(f"/api/teacher/students/{UID}").json()
    assert d["student"]["name"] == "林晓" and d["student"]["class"]["name"].endswith("01 班")
    # 概况的几个数和学生列表一致
    rows = client.get(f"/api/teacher/classes/{d['student']['class']['key']}/students").json()
    me = next(r for r in rows["students"] if r["userId"] == UID)
    f = d["facts"]
    assert (f["score"], f["passed"], f["total"], f["avgToPass"], f["weak"]) == (
        me["score"], me["passed"], rows["total"], me["avgToPass"], me["weak"])
    assert f["stuck"] == len(d["stuck"]) and f["lastActive"]
    skill = next(x for x in d["skills"] if x["code"] == "C06.03.02")
    # 演示情节中反复出现最值初始化错误，v2 与学生端一致判为待加强。
    assert skill["level"] == "待加强" and 0 < skill["p"] < 1 and skill["graph"] is not None
    sub = next(x for x in d["submissions"] if x["title"] == "成绩最高分" and x["attemptNo"] == 3)
    assert sub["labels"][0]["code"] == "TY09" and sub["grid"] == [True, True, False, True, True]
    assert sub["problemId"] == 406
    assert [(x["code"], x["nth"], x["resolution"]) for x in d["stuck"]] == [
        ("C06.03.02", 1, "example_given"), ("C02.01.02", 1, "example_given")]
    assert {r["endReason"] for r in d["rounds"]} >= {"通过", "超时"}
    # 最新一项也可能尚未完成；核对接口与实际记录一致，不能假定最近一项已答对。
    with db.session_scope() as s:
        latest_quiz = s.scalars(select(m.QuizAttempt).where(
            m.QuizAttempt.user_id == UID, m.QuizAttempt.skill_code.like("C%"))
            .order_by(m.QuizAttempt.id.desc())).first()
        assert latest_quiz is not None
        assert (d["quizzes"][0]["outcome"], d["quizzes"][0]["state"]) == (latest_quiz.outcome, latest_quiz.state)
    # 教师端也不给测试点的原始数据
    blob = json.dumps(d, ensure_ascii=False)
    assert "-12 -7 -30" not in blob


def test_stuck_list_and_graph_page(client, demo):
    from app.chat import workflow

    sid = demo["server_id"]
    with db.session_scope() as s:   # 让演示学生在同一个技能上第二次卡住
        workflow.handle(s, UID, (sid, 406), action="hint")
    dev(client)   # 研究页只给开发者
    key = f"c{sid}-31"
    # 研究 · 求助效果：按知识点的比例，不列学生
    help_ = client.get(f"/api/teacher/classes/{key}/help").json()
    row = next(r for r in help_["rows"] if r["code"] == "C06.03")   # 按知识点汇总
    assert (row["name"], row["episodes"], row["repeat"]) == ("求最值", 2, 1)
    assert row["skills"][0]["code"] == "C06.03.02" and row["skills"][0]["episodes"] == 2
    assert row["passed"]["d"] >= 1 and help_["version"] == "stuck-kp-1"
    assert all(set(r) >= {"recall", "passed", "transfer", "silent"} for r in help_["rows"])
    assert not any("studentRows" in r for r in help_["rows"])
    assert help_["totals"]["stuck"] >= 1 and {"version", "students", "constructive", "answerSeeking"} == set(help_["dialogue"])
    # 每次帮助之后（app/helpeffect.py）：按帮助级别，最后一行是全部，比例都有分子分母
    nxt = help_["helpNext"]
    assert nxt["version"] == "help-next-3" and nxt["rows"] and nxt["rows"][-1]["level"] == "all"
    assert all(set(r) >= {"n", "resubmitted", "nextPass", "errorGone", "passed", "medianMinutes", "medianTries"}
               for r in nxt["rows"])
    # 上课用：谁卡在这里，在知识图谱的知识点详情里
    node = client.get(f"/api/teacher/classes/{key}/knowledge-map/C06.03").json()
    me = node["stuck"]["students"][0]
    assert (me["userId"], me["name"], me["times"], me["rounds"], me["lastProblem"]) == (UID, "林晓", 2, 2, "成绩最高分")
    assert me["skills"][0].startswith("最值的初值设定")
    nodes = {n["code"]: n for n in client.get(f"/api/teacher/classes/{key}/knowledge-map").json()["nodes"]}
    assert nodes["C06.03"]["stuck"] >= 1 and "silent" in nodes["C06.03"]
    assert client.get(f"/api/teacher/classes/{key}/stuck").status_code == 404   # 旧接口不再有
    g = client.get(f"/api/teacher/classes/{key}/graph").json()
    assert g["trial"] is True and g["prereqStatus"] == "初稿，未审定"
    assert g["data"]["students"] == 12 and g["data"]["evidence"] > 100 and g["data"]["predictions"] > 50
    assert g["data"]["posteriors"] > 100 and g["data"]["updatedAt"]
    assert g["weekly"] and all(0 <= w["simpleAccuracy"] <= 1 and 0 <= w["graphAccuracy"] <= 1 for w in g["weekly"])
    assert g["edges"] and {"parent", "child", "n", "withParent", "withoutParent", "doubtful"} <= set(g["edges"][0])
    assert all(abs(x["v2"] - x["graph"]) >= config.GRAPH["big_gap"] - 0.006 for x in g["gaps"])
    assert all(x["name"] in ("林晓", "周航") or len(x["name"]) <= 4 for x in g["gaps"]) and all("code" in x["skill"] for x in g["gaps"])
    # 掌握分每周学的参数：演示数据入库时学了一版；之后的预测同时记这一版和经验值算的分数
    p = g["masteryParams"]
    assert p["version"].startswith("C-") and p["learned"] and p["n"] >= config.LEARN["min_opportunities"]
    assert p["keys"] and all(k["name"] and k["scale"] > 0 for k in p["keys"])
    assert any(w.get("nScore") for w in g["weekly"]) and all("scoreFixedBrier" in w for w in g["weekly"])


def test_other_teacher_sees_nothing(client, demo):
    with db.session_scope() as s:
        src = m.DataSource(server_id=demo["server_id"], teacher_user_id="someone-else", enabled=False)
        s.add(src)
        s.flush()
        s.add(m.User(role="teacher", login_name="other-teacher", display_name="别的老师", data_source_id=src.id))
        s.add(m.User(role="admin", login_name="root", display_name="管理员"))
    login(client, "other-teacher")
    sid = demo["server_id"]
    assert client.get("/api/teacher/classes").json()["classes"] == []
    assert client.get(f"/api/teacher/classes/c{sid}-31/overview").status_code == 404
    assert client.get(f"/api/teacher/classes/c{sid}-31/students").status_code == 404
    assert client.get(f"/api/teacher/students/{UID}").status_code == 404
    assert client.get("/api/teacher/sources").status_code == 403   # 数据源只给开发者
    client.post("/api/auth/logout")
    login(client, "root")   # 管理员看全部
    assert len(client.get("/api/teacher/classes").json()["classes"]) == 2
    assert len(client.get("/api/teacher/sources").json()["sources"]) == 2
    assert client.get(f"/api/teacher/students/{UID}").status_code == 200


def test_sources_page(client):
    dev(client)
    data = client.get("/api/teacher/sources").json()
    src = data["sources"][0]
    assert (src["account"], src["demo"], src["enabled"], src["classes"], src["submissions"]) == (
        "demo-teacher", True, False, 2, 201)
    assert "password" not in json.dumps(data).lower()
    # 同步全部自动：没有“立即同步”这个手动入口
    assert client.post(f"/api/teacher/sources/{src['id']}/sync").status_code in (404, 405)


def test_teacher_login_by_xdoj_account(client, monkeypatch):
    fx = FakeXdoj(teacher_id="t-wang", password="xdoj-real-password")
    monkeypatch.setattr(teacher_api, "_test_transport", fx.transport())
    with db.session_scope() as s:
        sources.ensure_server(s, "c-test", "C 语言（测试用的假服务器）", "http://fake.test/xdoj-ssm")
    listed = client.get("/api/teacher/servers").json()["servers"]
    assert {"code": "c", "name": "C 语言程序设计"} in listed      # 真实的 C 语言服务器写在代码里
    assert all(x["code"] != "ds" for x in listed)                 # 数据结构那台还没有地址，不能选
    body = {"server": "c-test", "userId": "t-wang", "password": "wrong"}
    assert client.post("/api/teacher/login", json=body).status_code == 401
    assert client.post("/api/teacher/login", json={**body, "server": "nope"}).status_code == 400
    assert client.post("/api/teacher/login", json={**body, "server": "demo"}).status_code == 400
    r = client.post("/api/teacher/login", json={**body, "password": "xdoj-real-password"})
    assert r.status_code == 200 and r.json()["role"] == "teacher"
    assert client.get("/api/teacher/classes").json()["classes"] == []   # 班级要等主循环同步进来
    with db.session_scope() as s:
        src = s.scalar(select(m.DataSource).where(m.DataSource.teacher_user_id == "t-wang"))
        assert src.enabled and src.password_enc and "xdoj-real-password" not in src.password_enc
        assert crypto.decrypt_secret(src.password_enc) == "xdoj-real-password"
        assert sources.password_of(src) == "xdoj-real-password"
        user = s.scalar(select(m.User).where(m.User.login_name == "c-test:t-wang"))
        assert user.role == "teacher" and user.data_source_id == src.id
        assert s.scalars(select(m.Trigger).where(m.Trigger.kind == "sync_meta")).first() is not None
        # 密码明文不在任何表里
        for table in db.Base.metadata.sorted_tables:
            for row in s.execute(table.select()).all():
                assert "xdoj-real-password" not in repr(tuple(row)), table.name
    # 主循环能用这份加密保存的密码建立会话
    ctxs = sources.build_contexts()
    assert [c.source_id for c in ctxs] == [src.id]


def test_known_servers_guard(database):
    from app.servers import C_SERVER, WrongServer, ensure_known

    with db.session_scope() as s:
        known = ensure_known(s)
        assert known["c"].base_url == "http://47.92.139.74/xdoj-ssm" and known["c"].course == "C"
        assert known["ds"].base_url == "" and known["ds"].course == "D"
        with pytest.raises(WrongServer):
            sources.ensure_server(s, "ds", "数据结构", C_SERVER.base_url + "/", "D")   # 数据结构不能用 C 语言那台
        with pytest.raises(WrongServer):
            sources.ensure_server(s, "c", "C 语言", "http://1.2.3.4/xdoj-ssm", "C")   # C 语言那台的地址不能改
        assert sources.ensure_server(s, "ds", "数据结构", "http://10.1.2.3/xdoj-ssm", "D").course == "D"


def test_graph_model_directions(database):
    weak = graphmodel.infer({"C06.03.02": (0.0, 3.0)})
    strong = graphmodel.infer({"C06.03.02": (4.0, 0.0)})
    assert weak["C06.03.02"] < 0.1 < 0.9 < strong["C06.03.02"]
    assert weak["C02.04.02"] < 0.5 < strong["C02.04.02"]          # 证据会传到先修技能上
    assert weak["C06.03.03"] < strong["C06.03.03"]
    assert graphmodel.infer({}) == {}
    again = graphmodel.infer({"C06.03.02": (0.0, 3.0)})
    assert again == weak, "同样的证据得到同样的结果（随机种子固定）"


def test_graph_prior_and_oj_failures_do_not_overstate_mastery(database):
    skill = "C06.03.02"
    parents = ("C02.04.02", "C06.03.03")
    supported_parents = {code: (20.0, 0.0) for code in parents}
    no_local_evidence = graphmodel.infer({**supported_parents, skill: (0.0, 0.0)})
    assert 0.65 < no_local_evidence[skill] < 0.75

    with db.session_scope() as s:
        at = db.now()
        for code in parents:
            mastery.add_evidence(s, UID, code, "pass_first_try", True, 20, f"fixture:{code}", at)
        mastery.add_evidence(s, UID, skill, "pass_first_try", True, 1.0, "pass:1:10", at,
                             independent=True, reliability=0.4)
        for sid in (11, 12):
            sub = m.Submission(server_id=1, submission_id=sid, user_id=UID, problem_id=1,
                               submit_time=at, judgement="WA")
            s.add(sub)
            assert mastery.record_failed_submission(s, sub, skill)
        assert mastery.skill_states(s, UID, at=at, model="v1")[skill].f == 0
        weights = graphmodel.evidence_of(s, UID, at)
        assert weights[skill] == (0.4, 0.75)
        assert graphmodel.infer(weights)[skill] < no_local_evidence[skill]


def test_graph_looks_for_prerequisites_with_direct_evidence_after_repeated_failures():
    skill, parent = "C06.03.02", "C02.04.02"
    state = mastery.SkillState(skill, f=0.65, unresolved_submissions=2)
    assert graphmodel.root_causes({skill: state}, {skill: 0.32}) == []
    assert graphmodel.root_causes({skill: state}, {skill: 0.32, parent: 0.65}) == []
    assert graphmodel.root_causes({skill: state}, {skill: 0.32, parent: 0.27}) == [
        {"skill": skill, "root": parent, "p": 0.27}]


def test_graph_refresh_uses_current_version_and_keeps_old_predictions(database):
    skill = "C01.02.01"
    with db.session_scope() as s:
        mastery.add_evidence(s, UID, skill, "pass_first_try", True, 1.0, "fixture:printf")
        s.add(m.GraphPosterior(user_id=UID, skill_code=skill, p=0.99, has_evidence=True, model_version="old"))
        for model_version in ("old", config.GRAPH_VERSION):
            s.add(m.PredictionLog(user_id=UID, skill_code=skill, source_key=f"fixture:{model_version}", ts=db.now(),
                                  outcome=True, p_simple=0.6, p_v2=0.7, p_graph=0.99, model_version=model_version))
        assert graphmodel.current_posteriors(s, UID) == {}
    assert graphmodel.refresh_old_posteriors() == 1
    assert graphmodel.refresh_old_posteriors() == 0
    with db.session_scope() as s:
        rows = graphmodel.current_posteriors(s, UID)
        assert skill in rows and rows[skill].p < 0.99 and rows[skill].has_evidence
        assert graphmodel.weekly_accuracy(s, [UID], version=config.GRAPH_VERSION)[0]["n"] == 1
        assert graphmodel.weekly_accuracy(s, [UID])[0]["n"] == 2


def test_prediction_log_is_idempotent(demo):
    with db.session_scope() as s:
        before = len(s.scalars(select(m.PredictionLog)).all())
        assert before > 50 and graphmodel.log_predictions(s, UID) == 0
        rows = s.scalars(select(m.PredictionLog).where(m.PredictionLog.user_id == UID)).all()
        assert len(rows) == 12 and sum(r.outcome for r in rows) == 3   # 12 道题里 3 道一次通过
        assert all(0 <= r.p_simple <= 1 and 0 <= r.p_graph <= 1 for r in rows)


def test_graph_page_preserves_historical_predictions_and_shows_repeated_failures(client, demo):
    sid = demo["server_id"]
    now = db.now()
    skill = "C01.01.01"   # 无先修技能，失败记录也应该显示
    with db.session_scope() as s:
        for row in s.scalars(select(m.PredictionLog)):
            row.model_version = "2026-11-17a"
            row.ts = now - dt.timedelta(weeks=8)
        for submission_id in (900_001, 900_002):
            sub = m.Submission(server_id=sid, submission_id=submission_id, user_id=UID, problem_id=900,
                               submit_time=now, judgement="WA")
            s.add(sub)
            assert mastery.record_failed_submission(s, sub, skill)

    login(client, "demo-teacher")
    dev(client)   # 模型检验是研究页，只给开发者
    url = f"/api/teacher/classes/c{sid}-31/graph"
    before = client.get(url).json()
    assert before["weekly"] == []
    archive, = before["predictionHistory"]
    assert archive["version"] == "2026-11-17a" and archive["legacyGraph"]
    assert sum(w["n"] for w in archive["weekly"]) == before["data"]["predictions"] > 50
    row = next(r for r in before["failureRows"] if r["userId"] == UID and r["skill"]["code"] == skill)
    assert row["failures"] >= 2 and row["root"] is None

    with db.session_scope() as s:
        for code in (skill, "D02.01.01"):
            s.add(m.PredictionLog(user_id=UID, skill_code=code, source_key=f"fixture:new:{code}", ts=now,
                                  outcome=True, p_simple=0.6, p_v2=0.7, p_graph=0.8, model_version=config.GRAPH_VERSION))
    after = client.get(url).json()
    assert after["data"]["predictions"] == before["data"]["predictions"] + 1
    week, = after["weekly"]
    assert week["n"] == 1 and week["graphBrier"] == 0.04
    assert after["predictionHistory"] == before["predictionHistory"]


# ------------------------------------------------------------ 概况、知识图谱
def test_overview_kpis_trend_attention(client, demo):
    login(client, "demo-teacher")
    ov = client.get(f"/api/teacher/classes/c{demo['server_id']}-31/overview").json()
    k = ov["kpis"]
    assert k["students"] == 12 and 0 <= k["active"] <= 12 and "avgToPassDelta" in k and "review" in k
    assert "firstTryRate" not in k                      # 不再把“第一次就通过的比例”当成主要指标
    assert len(ov["trend"]) == 8 and ov["trend"][-1]["label"] == "本周"
    assert sum(w["submissions"] for w in ov["trend"]) > 100
    names = {a["name"]: a["reasons"] for a in ov["attention"]}
    assert all(r for r in names.values())


def test_knowledge_map_of_c_class_has_no_data_structures(client, demo):
    """C 语言的班只有 C 语言这张图：没有数据结构的知识点、没有跨课程的边。"""
    login(client, "demo-teacher")
    key = f"c{demo['server_id']}-31"
    g = client.get(f"/api/teacher/classes/{key}/knowledge-map").json()
    assert {n["course"] for n in g["nodes"]} == {"C"} and [c["code"] for c in g["courses"]] == ["C"]
    assert g["edges"] and not any(e["cross"] for e in g["edges"])
    assert all(t["course"] == "C" for t in g["topics"])
    node = {n["code"]: n for n in g["nodes"]}
    assert node["C06.03"]["covered"] and sum(node["C06.03"]["dist"]) == 12 and node["C06.03"]["mean"] is not None
    one = client.get(f"/api/teacher/classes/{key}/knowledge-map", params={"student": UID}).json()
    me = {n["code"]: n for n in one["nodes"]}
    assert me["C06.03"]["student"]["level"] in ("基本掌握", "待加强")
    assert client.get(f"/api/teacher/classes/{key}/knowledge-map", params={"student": "2500000101"}).status_code == 404
    d = client.get(f"/api/teacher/classes/{key}/knowledge-map/C06.03").json()
    assert d["name"] == "求最值" and {p["title"] for p in d["problems"]} >= {"成绩最高分", "最大差值"}
    assert not any(x["cross"] for x in client.get(f"/api/teacher/classes/{key}/knowledge-map/C10.01").json()["next"])
    assert client.get(f"/api/teacher/classes/{key}/knowledge-map/D02.02").status_code == 404
    detail = client.get(f"/api/teacher/students/{UID}").json()
    assert detail["readiness"] == [] and detail["foundation"] == []
    assert all(k["code"].startswith("C") for k in detail["knowledge"])
    assert "数据结构" not in json.dumps(detail, ensure_ascii=False)


# ------------------------------------------------------------ 按需申请学生日志
def test_log_request_scoped_audited_and_minimal(client, demo):
    from app.chat import workflow

    sid = demo["server_id"]
    with db.session_scope() as s:
        workflow.handle(s, UID, (sid, 406), "我的手机号是 13800000000，帮我看看")   # 对话原文默认不导出
    dev(client)   # 日志申请只给开发者
    meta = client.get("/api/teacher/logs").json()
    assert {k["code"] for k in meta["kinds"]} >= {"submission", "ask", "reply", "quiz", "review", "login", "view"}
    body = {"ids": f"{UID}, 2500000002 2500000101 9999999999", "dateFrom": "2026-06-01", "dateTo": "2027-05-31",
            "kinds": ["submission", "ask", "reply", "quiz"], "format": "csv", "purpose": "看看哪些同学卡在最值上"}
    r = client.post("/api/teacher/logs", json=body)
    assert r.status_code == 200, r.text
    req = r.json()["request"]
    assert req["granted"] == 3 and req["denied"] == ["9999999999"]   # 02 班也在他名下；不存在的学号不给
    assert req["rows"] > 20 and req["status"] == "ready" and r.json()["preview"]
    dl = client.get(f"/api/teacher/logs/{req['id']}/download", params={"token": req["token"]})
    assert dl.status_code == 200 and "attachment" in dl.headers["content-disposition"]
    text = dl.content.decode("utf-8-sig")
    header = text.splitlines()[0]
    assert header.startswith("学号,姓名,时间,类型,交互") and "原文" not in header
    assert "13800000000" not in text and "林晓" in text and "周航" in text
    assert "没通过第" in text and "在 XDOJ 提交" in text and "智能体回复" in text
    with db.session_scope() as s:   # 测试点数据不导出
        for tc in s.scalars(select(m.Testcase)).all():
            line = " ".join(tc.input_bytes.decode("utf-8").split())
            if len(line.split()) >= 4:
                assert line not in " ".join(text.split())
    assert client.get(f"/api/teacher/logs/{req['id']}/download", params={"token": "wrong"}).status_code == 404
    # 勾选“包含对话原文”才有原文
    with_text = client.post("/api/teacher/logs", json={**body, "includeText": True, "format": "json"}).json()["request"]
    js = client.get(f"/api/teacher/logs/{with_text['id']}/download", params={"token": with_text["token"]}).json()
    assert any("13800000000" in (row.get("text") or "") for row in js["rows"])
    assert js["request"]["purpose"] == "看看哪些同学卡在最值上"
    # 作废之后不能再下载；记录还在（审计）
    client.post(f"/api/teacher/logs/{req['id']}/revoke")
    assert client.get(f"/api/teacher/logs/{req['id']}/download", params={"token": req["token"]}).status_code == 410
    with db.session_scope() as s:   # 页面上不再列申请记录，库里照样记着（审计）
        listed = s.scalars(select(m.LogRequest).order_by(m.LogRequest.id.desc())).all()
        assert [x.status for x in listed][:2] == ["ready", "revoked"] and listed[1].downloads == 1


def test_research_export_keeps_student_ids(client, demo):
    """研究用的几类记录也带学号和姓名（老师要和期末考试系统按学号比对），不做化名；
    卡点、求助回合、理解评估、独立作答的字段和指标版本都在。"""
    dev(client)
    body = {"ids": UID, "dateFrom": "2026-06-01", "dateTo": "2027-05-31", "format": "json",
            "kinds": ["submission", "ask", "quiz", "review", "round", "stuck", "help", "assess"], "purpose": "论文数据分析",
            "deidentify": True}   # 以前的“去标识”参数：现在不认，照样带学号
    req = client.post("/api/teacher/logs", json=body).json()["request"]
    assert "deidentified" not in req
    js = client.get(f"/api/teacher/logs/{req['id']}/download", params={"token": req["token"]}).json()
    assert js["request"]["students"] == [UID]
    assert {r["user_id"] for r in js["rows"]} == {UID} and {r["name"] for r in js["rows"]} == {"林晓"}
    kinds = {r["kind"] for r in js["rows"]}
    assert {"卡点", "求助回合", "理解评估", "在 XDOJ 提交"} <= kinds
    assert any(r["submission_id"] for r in js["rows"] if r["kind"] == "在 XDOJ 提交")
    stuck = next(r for r in js["rows"] if r["kind"] == "卡点")["data"]
    assert stuck["version"] == "stuck-kp-1" and stuck["kp"] == stuck["skill"][:6] and "passed" in stuck
    rnd = next(r for r in js["rows"] if r["kind"] == "求助回合")["data"]
    assert {"maxHelp", "askedBack", "failedReplies", "studentMessages", "minutes", "endReason"} <= set(rnd)
    quiz = next(r for r in js["rows"] if r["kind"] in ("小题", "复习"))["data"]
    assert {"protocol", "judgedHasBug", "firstLines", "locateHit", "firstFixPass", "firstFixClean", "hints",
            "sampleRuns", "events"} <= set(quiz)
    assert js["request"]["versions"]["stuck"] == "stuck-kp-1" and js["request"]["versions"]["helpNext"] == "help-next-3"
    helped = next(r for r in js["rows"] if r["kind"].startswith("帮助之后"))["data"]
    assert {"level", "helpsBefore", "nextSubmission", "minutes", "nextPass", "errorGone", "passed", "triesToPass"} <= set(helped)
    again = client.post("/api/teacher/logs", json={**body, "format": "csv"}).json()["request"]
    text = client.get(f"/api/teacher/logs/{again['id']}/download", params={"token": again["token"]}).content.decode("utf-8-sig")
    assert text.splitlines()[0].startswith("学号,姓名,时间,类型,交互") and UID in text and "林晓" in text


def test_other_teacher_cannot_get_logs_of_my_students(client, demo):
    """日志申请只给开发者：老师（不管是不是他的班）都申请不了。"""
    with db.session_scope() as s:
        src = m.DataSource(server_id=demo["server_id"], teacher_user_id="someone-else", enabled=False)
        s.add(src)
        s.flush()
        s.add(m.User(role="teacher", login_name="other-teacher", display_name="别的老师", data_source_id=src.id))
    login(client, "other-teacher")
    r = client.post("/api/teacher/logs", json={"ids": UID, "dateFrom": "2026-11-01", "dateTo": "2026-11-30",
                                               "kinds": ["submission"], "purpose": "想看看别班"})
    assert r.status_code == 403


def test_log_request_rules(client, demo):
    dev(client)
    base = {"ids": UID, "dateFrom": "2026-11-01", "dateTo": "2026-11-30", "kinds": ["submission"]}
    assert client.post("/api/teacher/logs", json=base).status_code == 200          # 只有开发者用，用途可以不写
    assert client.post("/api/teacher/logs", json={**base, "kinds": []}).status_code == 400
    assert client.post("/api/teacher/logs", json={**base, "dateFrom": "2025-01-01"}).status_code == 400  # 超过 366 天
    assert client.post("/api/teacher/logs", json={**base, "classKeys": ["c1-32"], "ids": ""}).status_code == 200
    assert client.post("/api/teacher/logs", json={**base, "classKeys": ["c9-99"]}).status_code == 403
    for _ in range(25):   # 不再限每天几次
        assert client.post("/api/teacher/logs", json=base).status_code == 200
    assert "requests" not in client.get("/api/teacher/logs").json()   # 没有申请记录了
    client.post("/api/auth/logout")
    login(client, UID)
    assert client.get("/api/teacher/logs").status_code == 403                # 学生不能申请


def test_student_login_through_xdoj(client, monkeypatch):
    """学生账号来自老师同步下来的名单；登录时去 XDOJ 核对密码，密码不保存。"""
    import httpx

    from app import accounts

    fx = FakeXdoj()
    fx.student_passwords["2599000001"] = "stu-xdoj-pw"
    monkeypatch.setattr(teacher_api, "_test_transport", fx.transport())
    with db.session_scope() as s:
        srv = sources.ensure_server(s, "c-test", "C 语言（测试用的假服务器）", "http://fake.test/xdoj-ssm")
        src = m.DataSource(server_id=srv.id, teacher_user_id=fx.teacher_id, last_login_at=db.now())
        s.add(src)
        s.add(m.Student(user_id="2599000001", name="测试生"))
        s.flush()
        s.add(m.XClass(server_id=srv.id, class_id=77, data_source_id=src.id))
        accounts.ensure_student_user(s, "2599000001", "测试生")
        s.add(m.Enrollment(user_id="2599000001", server_id=srv.id, class_id=77))

    r = client.post("/api/auth/login", json={"loginName": "2599000099", "password": "x"})
    assert r.status_code == 401 and "不对" in r.json()["error"]          # 不在名单里，XDOJ 也登不上
    fx.student_passwords["2599000099"] = "new-pw"
    r = client.post("/api/auth/login", json={"loginName": "2599000099", "password": "new-pw"})
    assert r.status_code == 401 and "名单" in r.json()["error"]          # XDOJ 上有、名单还没同步到
    assert client.post("/api/auth/login", json={"loginName": "2599000001", "password": "wrong"}).status_code == 401
    # 演示口令不能冒充真实名单里的学生
    assert client.post("/api/auth/login", json={"loginName": "2599000001", "password": "test-pass"}).status_code == 401
    r = client.post("/api/auth/login", json={"loginName": "2599000001", "password": "stu-xdoj-pw"})
    assert r.status_code == 200 and r.json() == {"role": "student", "name": "测试生", "course": "C"}
    assert client.get("/api/auth/me").json()["loginName"] == "2599000001"
    with db.session_scope() as s:
        for table in db.Base.metadata.sorted_tables:
            for row in s.execute(table.select()).all():
                assert "stu-xdoj-pw" not in repr(tuple(row)), table.name

    # 演示数据里的学生照旧用演示口令
    client.post("/api/auth/logout")
    assert login(client, "2500000001").status_code == 200

    # XDOJ 连不上：说清楚是连不上，不说密码错
    def down(request):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(teacher_api, "_test_transport", httpx.MockTransport(down))
    r = client.post("/api/auth/login", json={"loginName": "2599000001", "password": "stu-xdoj-pw"})
    assert r.status_code == 502


def test_teacher_login_checks_role_and_reads_name(client, monkeypatch):
    """XDOJ 登录返回 userType：只有教师（1）能登记成老师；姓名从教师首页右上角读。"""
    fx = FakeXdoj(teacher_id="t-li", password="pw")
    fx.teacher_name = "李老师"
    fx.student_passwords["2599000002"] = "stu-pw"
    monkeypatch.setattr(teacher_api, "_test_transport", fx.transport())
    with db.session_scope() as s:
        sources.ensure_server(s, "c-test", "C 语言（测试用的假服务器）", "http://fake.test/xdoj-ssm")
    r = client.post("/api/teacher/login", json={"server": "c-test", "userId": "2599000002", "password": "stu-pw"})
    assert r.status_code == 403
    with db.session_scope() as s:
        assert s.scalar(select(m.DataSource).where(m.DataSource.teacher_user_id == "2599000002")) is None
    r = client.post("/api/teacher/login", json={"server": "c-test", "userId": "t-li", "password": "pw"})
    assert r.status_code == 200 and r.json()["name"] == "李老师"


def test_one_entry_for_teachers_and_students(client, monkeypatch):
    """登录页只有一个入口（学号 / 工号）：不在名单里的账号去这门课的 XDOJ 试登，XDOJ 说是教师就进教师端。"""
    fx = FakeXdoj(teacher_id="t-zhao", password="t-pw")
    fx.teacher_name = "赵老师"
    monkeypatch.setattr(teacher_api, "_test_transport", fx.transport())
    with db.session_scope() as s:
        sources.ensure_server(s, "c-test", "C 语言（测试用的假服务器）", "http://fake.test/xdoj-ssm")
    assert client.post("/api/auth/login", json={"loginName": "t-zhao", "password": "nope"}).status_code == 401
    r = client.post("/api/auth/login", json={"loginName": "t-zhao", "password": "t-pw", "course": "C"})
    assert r.status_code == 200 and r.json() == {"role": "teacher", "name": "赵老师", "course": "C"}
    me = client.get("/api/auth/me").json()
    assert me["role"] == "teacher" and me["course"] == "C"
    with db.session_scope() as s:
        src = s.scalar(select(m.DataSource).where(m.DataSource.teacher_user_id == "t-zhao"))
        assert src.enabled and crypto.decrypt_secret(src.password_enc) == "t-pw"   # 后台同步要用，加密保存
        assert s.scalar(select(m.User).where(m.User.login_name.like("%:t-zhao"))).role == "teacher"
    # 第二次登录还是同一个账号，不重复建
    client.post("/api/auth/logout")
    assert client.post("/api/auth/login", json={"loginName": "t-zhao", "password": "t-pw"}).status_code == 200
    with db.session_scope() as s:
        assert len(s.scalars(select(m.User).where(m.User.role == "teacher", m.User.login_name.like("%t-zhao"))).all()) == 1
    # 数据结构还没接入：同一个工号登录数据结构，不去 C 语言那台试
    client.post("/api/auth/logout")
    r = client.post("/api/auth/login", json={"loginName": "t-zhao", "password": "t-pw", "course": "D"})
    assert r.status_code == 401


def test_all_courses_always_listed(client):
    """首页一直有 C 语言和数据结构两个选项；数据结构没接入时标成还不能登录。"""
    info = client.get("/api/auth/info").json()
    assert [(c["code"], c["name"]) for c in info["allCourses"]] == [("C", "C 语言程序设计"), ("D", "数据结构")]
    avail = {c["code"]: c["available"] for c in info["allCourses"]}
    assert avail == {"C": True, "D": False}
    with db.session_scope() as s:
        sources.ensure_server(s, "ds", "数据结构", "http://10.1.2.3/xdoj-ssm", "D")   # .env 填上 XDOJ_DS_URL 以后
    info = client.get("/api/auth/info").json()
    d = next(c for c in info["allCourses"] if c["code"] == "D")
    assert d["available"] and d["server"] == "ds"


def _two_courses(monkeypatch):
    """两台假的 XDOJ：C 语言（c.test）和数据结构（ds.test），同一位老师在两边的账号密码不同。"""
    import httpx

    from app import accounts

    c_fx = FakeXdoj(teacher_id="t-zhang", password="c-pass")
    ds_fx = FakeXdoj(teacher_id="zhang-ds", password="ds-pass")
    for fx in (c_fx, ds_fx):
        fx.student_passwords["2599000003"] = "both-pw"
    c_fx.student_passwords["2599000004"] = "c-only-pw"
    hosts = {"c.test": c_fx, "ds.test": ds_fx}
    monkeypatch.setattr(teacher_api, "_test_transport", httpx.MockTransport(lambda req: hosts[req.url.host].handle(req)))
    with db.session_scope() as s:
        c_srv = sources.ensure_server(s, "c-test", "C 语言（测试）", "http://c.test/xdoj-ssm")
        d_srv = sources.ensure_server(s, "ds-test", "数据结构（测试）", "http://ds.test/xdoj-ssm", "D")
        for uid, name in (("2599000003", "两门都上"), ("2599000004", "只上C")):
            s.add(m.Student(user_id=uid, name=name))
            s.flush()
            accounts.ensure_student_user(s, uid, name)
        for srv, cid, title, pid, ptitle in ((c_srv, 501, "C 语言第 1 次作业", 9001, "求最大值"),
                                             (d_srv, 601, "数据结构第 1 次作业", 9101, "单链表逆置")):
            s.add(m.XClass(server_id=srv.id, class_id=cid, class_name=f"{srv.name}一班"))
            s.add(m.Contest(server_id=srv.id, contest_id=cid, title=title))
            s.add(m.ContestClass(server_id=srv.id, contest_id=cid, class_id=cid))
            s.add(m.Problem(server_id=srv.id, problem_id=pid, title=ptitle))
            s.add(m.ContestProblem(server_id=srv.id, contest_id=cid, problem_id=pid, seq=1))
            s.add(m.Enrollment(user_id="2599000003", server_id=srv.id, class_id=cid))
        s.add(m.Enrollment(user_id="2599000004", server_id=c_srv.id, class_id=501))
        return c_srv.id, d_srv.id


def _own_class(server_id: int, class_id: int) -> None:
    """名单同步的结果：这个班挂到登录的这位老师在这台服务器上的数据源下。"""
    with db.session_scope() as s:
        src = s.scalar(select(m.DataSource).where(m.DataSource.server_id == server_id))
        if s.get(m.ClassSource, (server_id, class_id, src.id)) is None:
            s.add(m.ClassSource(data_source_id=src.id, server_id=server_id, class_id=class_id))


def test_courses_are_logged_in_and_shown_separately(client, monkeypatch):
    """C 语言和数据结构分开登录：各看各的，C 语言里不出现数据结构；数据结构里没有 C 语言的答题记录。"""
    c_id, d_id = _two_courses(monkeypatch)
    info = client.get("/api/auth/info").json()
    assert [c["code"] for c in info["courses"]] == ["C", "D"]

    # 老师：用 C 语言的账号登录，只有 C 语言
    r = client.post("/api/teacher/login", json={"server": "c-test", "userId": "t-zhang", "password": "c-pass"})
    assert r.status_code == 200 and r.json()["course"] == "C"
    _own_class(c_id, 501)
    assert client.get("/api/auth/me").json()["course"] == "C"
    classes = client.get("/api/teacher/classes").json()
    assert [c["name"] for c in classes["classes"]] == ["C 语言（测试）一班"] and classes["course"] == "C"
    assert client.get("/api/teacher/sources").status_code == 403   # 数据源只给开发者（下面按课程分开看）
    # 关联另一门课的入口没有了
    assert client.post("/api/teacher/sources/link", json={"server": "ds-test", "userId": "zhang-ds",
                                                           "password": "ds-pass"}).status_code in (404, 405)

    # 用数据结构的账号登录（密码不同）：只有数据结构
    client.post("/api/auth/logout")
    bad = {"server": "ds-test", "userId": "zhang-ds", "password": "c-pass"}
    assert client.post("/api/teacher/login", json=bad).status_code == 401
    r = client.post("/api/teacher/login", json={**bad, "password": "ds-pass"})
    assert r.status_code == 200 and r.json()["course"] == "D"
    _own_class(d_id, 601)
    classes = client.get("/api/teacher/classes").json()["classes"]
    assert [c["name"] for c in classes] == ["数据结构（测试）一班"]
    assert client.get(f"/api/teacher/classes/c{c_id}-501/overview").status_code == 404
    g = client.get(f"/api/teacher/classes/c{d_id}-601/knowledge-map").json()
    assert {c["code"] for c in g["courses"]} == {"C", "D"} and any(e["cross"] for e in g["edges"])
    node = {n["code"]: n for n in g["nodes"]}
    assert node["C10.01"]["foundation"] and not node["D02.02"]["foundation"]
    c_node = client.get(f"/api/teacher/classes/c{d_id}-601/knowledge-map/C10.01").json()
    assert c_node["foundation"] and c_node["errors"] == [] and c_node["problems"] == []   # 只有掌握程度
    detail = client.get("/api/teacher/students/2599000003").json()
    assert detail["course"] == "D" and detail["foundation"] and detail["submissions"] == []
    assert all(k["code"].startswith("D") for k in detail["knowledge"])
    assert client.get("/api/teacher/students/2599000004").status_code == 404   # 只上 C 的学生不在数据结构的班里

    # 开发者：一个账号一个密码，登录时选课程，各看各的数据源和班
    client.post("/api/auth/logout")
    dev(client, "C")
    srcs = client.get("/api/teacher/sources").json()   # 这门课所有的数据源（演示的也在），没有数据结构的
    codes = [x["serverCode"] for x in srcs["sources"]]
    assert "c-test" in codes and "ds-test" not in codes and all(k["course"] == "C" for k in srcs["known"])
    names = [c["name"] for c in client.get("/api/teacher/classes").json()["classes"]]
    assert "C 语言（测试）一班" in names and "数据结构（测试）一班" not in names
    client.post("/api/auth/logout")
    assert dev(client, "D").json()["course"] == "D"
    assert [x["serverCode"] for x in client.get("/api/teacher/sources").json()["sources"]] == ["ds-test"]
    assert [c["name"] for c in client.get("/api/teacher/classes").json()["classes"]] == ["数据结构（测试）一班"]
    client.post("/api/auth/logout")

    # 学生：两门都上的，选哪门进哪门
    client.post("/api/auth/logout")
    r = client.post("/api/auth/login", json={"loginName": "2599000003", "password": "both-pw", "course": "D"})
    assert r.status_code == 200 and r.json()["course"] == "D"
    assert [h["title"] for h in client.get("/api/homeworks").json()["homeworks"]] == ["数据结构第 1 次作业"]
    assert client.get(f"/api/problems/p{c_id}-9001").status_code == 404     # C 语言的题在数据结构里打不开
    assert client.get(f"/api/problems/p{d_id}-9101").status_code == 200
    monkeypatch.setattr("app.llm._backend", lambda *_: ('{"before":"先保存下一个结点。"}', 10, 10))
    assert client.post("/api/threads/general/messages", json={"text": "链表逆置要注意什么？"}).status_code == 200
    assert client.get("/api/threads/general").json()["messages"]
    prog = client.get("/api/progress").json()
    assert prog["knowledge"] and "C 语言" not in json.dumps(prog["knowledge"], ensure_ascii=False)

    client.post("/api/auth/logout")
    r = client.post("/api/auth/login", json={"loginName": "2599000003", "password": "both-pw", "course": "C"})
    assert r.status_code == 200 and r.json()["course"] == "C"
    assert [h["title"] for h in client.get("/api/homeworks").json()["homeworks"]] == ["C 语言第 1 次作业"]
    assert client.get(f"/api/problems/p{d_id}-9101").status_code == 404
    assert client.get("/api/threads/general").json()["messages"] == []       # 综合对话两门课各一个
    page = json.dumps([client.get(p).json() for p in ("/api/progress", "/api/review", "/api/status", "/api/homeworks")],
                      ensure_ascii=False)
    assert "数据结构" not in page and "链表" not in page

    # 只上 C 的学生选了数据结构：说清楚是选错了课程
    client.post("/api/auth/logout")
    r = client.post("/api/auth/login", json={"loginName": "2599000004", "password": "c-only-pw", "course": "D"})
    assert r.status_code == 401 and "选错了课程" in r.json()["error"]
    assert client.post("/api/auth/login", json={"loginName": "2599000004", "password": "c-only-pw",
                                                "course": "X"}).status_code == 400


def test_old_session_tokens_need_login_again(client):
    """旧格式（不带课程）的登录凭证不再认，重新登录一次就好。"""
    import hashlib
    import hmac
    import time

    body = f"1.{int(time.time()) + 3600}"
    sig = hmac.new(crypto._derive("session"), body.encode("ascii"), hashlib.sha256).hexdigest()
    client.cookies.set("pda_session", f"{body}.{sig}")
    assert client.get("/api/auth/me").status_code == 401
    assert crypto.verify_session(crypto.sign_session(5, "D")) == (5, "D")
    assert crypto.verify_session(crypto.sign_session(5, "C")[:-1] + "x") is None


def test_version_tells_pages_when_to_refetch(client, demo):
    """教师端页面定时只问 /version：数据没变就不重取；有了新数据 data 变；班级、名单没变时 classes 不变。"""
    from app.chat import workflow

    login(client, "demo-teacher")
    v1 = client.get("/api/teacher/version").json()
    assert set(v1) == {"data", "classes"} and client.get("/api/teacher/version").json() == v1
    with db.session_scope() as s:   # 学生在对话里卡住了：有新数据
        workflow.handle(s, UID, (demo["server_id"], 406), action="hint")
    v2 = client.get("/api/teacher/version").json()
    assert v2["data"] != v1["data"] and v2["classes"] == v1["classes"]
    with db.session_scope() as s:   # 名单变了：班级列表要重取
        s.add(m.Student(user_id="2599999999", name="新同学"))
        s.flush()
        s.add(m.Enrollment(user_id="2599999999", server_id=demo["server_id"], class_id=31))
    assert client.get("/api/teacher/version").json()["classes"] != v2["classes"]
    client.post("/api/auth/logout")
    login(client, UID)
    assert client.get("/api/teacher/version").status_code == 403


def test_correlation_has_interval_and_no_minimum():
    """相关系数人数不设门槛，附 95% 区间（Fisher z）和 p 值；区间跨过 0 就是看不出有没有关系。"""
    from app.web.teacher import correlation

    assert correlation([1, 2, 3], [1, 2, 3])["r"] is None            # 少于 4 人只给人数
    assert correlation([1, 1, 1, 1], [1, 2, 3, 4])["r"] is None      # 没有变化
    few = correlation([1, 2, 3, 4, 5], [2, 1, 4, 3, 5])
    assert few["r"] == 0.8 and few["low"] < 0 < few["high"] and few["p"] > 0.05   # 5 个人：区间很宽，跨过 0
    xs = list(range(40))
    many = correlation(xs, [x + 10 * (x % 4) for x in xs])
    assert many["r"] == 0.75 and 0 < many["low"] < many["r"] < many["high"] < 1 and many["p"] < 0.001


def test_exam_report_requires_developer_and_explicit_time(client, demo):
    path = f"/api/teacher/classes/c{demo['server_id']}-31/exam-replay"
    login(client, UID)
    assert client.get(path, params={"exam": "2026-10-01T00:00:00Z"}).status_code == 403
    client.post("/api/auth/logout")
    dev(client)
    assert client.get(path).status_code == 422
    assert client.get(path, params={"exam": "2026-10-01T08:00"}).status_code == 422
    resp = client.get(path, params={"exam": "2001-01-01T08:00:00+08:00"})
    assert resp.status_code == 200 and "no-store" in resp.headers["cache-control"]
    data = resp.json()
    assert data["pairedOpportunities"] == 0 and not data["rows"]
    assert data["students"] == len(data["noEvidenceStudents"]) > 0


def test_exam_replay_uses_each_class_deadline_and_roster(client, demo):
    sid = demo["server_id"]
    first, second = f"c{sid}-31", f"c{sid}-32"
    path = f"/api/teacher/classes/{first}_32/exam-replay"
    early, late = "2001-01-01T08:00:00+08:00", "2001-01-01T14:00:00+08:00"
    cutoff = dt.datetime.fromisoformat(early)
    body = {"examTimes": {first: early, second: late}}
    with db.session_scope() as s:
        s.add(m.Enrollment(user_id=UID, class_id=32, server_id=sid))
        for level, ts in [(3, cutoff - dt.timedelta(seconds=1)), (0, cutoff)]:
            s.add(m.AgentAssessment(user_id=UID, course="C", skill_code="C01.01.01",
                                    basis="chat", level=level, created_at=ts))
    login(client, "demo-teacher")
    assert client.post(path, json=body).status_code == 403
    dev(client)

    assert client.get(path, params={"exam": early}).status_code == 422
    assert client.post(path, json={"examTimes": {first: early}}).status_code == 422
    assert client.post(path, json={"examTimes": {**body["examTimes"], f"c{sid}-99": early}}).status_code == 422
    assert client.post(path, json={"examTimes": {first: early, second: "2001-01-01T14:00"}}).status_code == 422

    response = client.post(path, json=body)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    a, b = response.json()["classReports"]
    assert (a["classKey"], b["classKey"]) == (first, second)
    assert a["computedAt"] == b["computedAt"]
    assert dt.datetime.fromisoformat(a["cutoffExclusive"]) == cutoff
    assert dt.datetime.fromisoformat(b["cutoffExclusive"]) == dt.datetime.fromisoformat(late)
    assert set(a["roster"]) & set(b["roster"]) == {UID}
    assert a["rows"][0]["studentId"] == b["rows"][0]["studentId"] == UID
    assert a["rows"][0]["evidenceCounts"] == [0, 1, 0]
    assert b["rows"][0]["evidenceCounts"] == [0, 2, 0]
