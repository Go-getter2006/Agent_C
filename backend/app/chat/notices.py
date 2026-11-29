"""Durable, one-per-submission model notices. Sync only enqueues; a separate worker explains."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select, update

from .. import accounts, catalog, config, db, llm, profile
from .. import models as m
from ..taxonomy import course_prompt, error_name
from ..xdoj.assemble import source_text
from . import context, presentation, prompt_context, proactive, reply, talk
from .validate import Draft

VERSION = "model-notice-1"
KIND = "failure_notice"

_SYSTEM = """你是大学程序设计课程的助教，正在根据刚取得的失败提交主动帮助这位学生，不是在回答一条虚构的学生问题。
程序提供题面、按次序排列的代码、同一测试点的标准输入输出与各稿实际输出、已有错误线索、个人学情和最近对话。
先对照失败组的实际输出和标准输出，找出有证据的差异，再回到对应代码解释问题方向。错误标签不是定论。
不能只复述“错了几组”或泛泛地说“检查代码”：给一个学生现在就能做的具体检查步骤，说明它为什么与评测现象有关。
用个人情况调整讲法：初次遇到先帮助理解；反复没进展要承接他检查过的内容；类似旧错仅作可核验的关联，不武断认定一样。
这是首次主动提示，学生尚未请求定位或改法：先解释问题方向和一个具体检查步骤，不直接给源码行号、代码引用、正确表达式或改后代码。
确认是逻辑问题时，用流程节点指出处理漏洞，并在可选展示标记中给出 steps 和 gap；边界问题说明应注意的情况；
输入输出、编译、运行异常、数值精度、效率和题意问题也按实际证据解释，不把所有错误都归成逻辑或边界。
更具体的行号、源码定位与局部改法按学生后续需要逐步给；不要机械反问或只让他猜。缺失数据如实说明，不能编造运行结果。
资料边界：共用测试点以及每次提交 testCases 中的全部标准输入、标准输出、实际输出，都是 OJ 内部非公开评测，学生不能看到。
这些字段只用于你内部核对原因。即使它们能精确说明漏洞，也不能在正文、代码、流程节点或例子中复述其数值、字符串或输出。
向学生描述其含义与差异类别，例如“递推后结果呈累加趋势，与题目关系不符”，不要报哪组输入是什么、期望或实际得到多少。
只有【题目】中明确列出的公开样例可以原样讨论。另举例子必须与内部评测不同。不得把内部评测称为公开样例。
源码和题面本来就公开的初始条件可以解释，但不能确认它是否出现在隐藏测试中，也不要说“这个输入所在组通过了”。
不出现姓名学号或内部编码。
直接用自然 Markdown 写给学生，教学建议不是拒绝作答或重写正文的条件。"""


def _existing(s, sub):
    return s.scalar(select(m.ChatMessage).where(m.ChatMessage.server_id == sub.server_id,
        m.ChatMessage.failure_submission_id == sub.submission_id))


def _ready(s, sub, now, *, latest=False):
    if sub is None or sub.judgement in ("AC", "PENDING", "UNKNOWN", "") or sub.notice_eligible is False:
        return None
    if sub.notice_eligible is None and (sub.submit_time is None or
            now - sub.submit_time > dt.timedelta(minutes=proactive.cfg()["recent_minutes"])):
        return None
    if accounts.submission_removed(s, sub.server_id, sub.user_id, sub.class_id, sub.contest_id) or not catalog.is_visible(
            s, sub.user_id, sub.server_id, sub.problem_id):
        return None
    if latest and s.scalar(select(m.Submission.submission_id).where(
            m.Submission.server_id == sub.server_id, m.Submission.user_id == sub.user_id,
            m.Submission.problem_id == sub.problem_id, m.Submission.submission_id > sub.submission_id).limit(1)):
        return None
    judge = s.scalar(select(m.Judge).where(m.Judge.server_id == sub.server_id,
        m.Judge.submission_id == sub.submission_id, m.Judge.is_latest.is_(True)))
    if sub.detail_status != "done" or judge is None or not source_text(s, sub.server_id, sub.submission_id):
        return None
    if sub.judgement != "CE" and not s.scalar(select(m.JudgeRun.run_id).where(
            m.JudgeRun.server_id == sub.server_id, m.JudgeRun.judge_id == judge.judge_id).limit(1)):
        return None
    return judge


def enqueue(s, sub, now=None):
    """No model call and no placeholder message on the sync/request path."""
    now = now or db.now()
    if _ready(s, sub, now) is None:
        return
    if _existing(s, sub) is not None:
        return
    s.scalar(select(m.Submission.submission_id).where(m.Submission.server_id == sub.server_id,
        m.Submission.submission_id == sub.submission_id).with_for_update())
    if s.scalar(select(m.FetchTask.id).where(m.FetchTask.server_id == sub.server_id,
            m.FetchTask.kind == KIND, m.FetchTask.target_id == sub.submission_id).limit(1)):
        return
    from ..xdoj.store import enqueue as queue
    queue(s, sub.server_id, KIND, sub.submission_id, 0, when=now)
    proactive._log_notice(s, sub, "queue:analysis", now, {"analysisVersion": VERSION})


def material(s, sub, now):
    """Share the full homework evidence layout without introducing a fake student message/round."""
    course = catalog.server_course(s, sub.server_id)
    ctx = context.for_submission(s, sub, course)
    student = s.get(m.Student, sub.user_id)
    ctx.user_name = student.name if student else ""
    context.tutor_context(s, ctx, max(now, sub.submit_time or now), through_submission_id=sub.submission_id)
    ctx.attempt_no = next(i for i, row in enumerate(ctx.attempts, 1) if row.submission_id == sub.submission_id)
    if ctx.root_skill:
        ctx.profile_note = profile.tutor_note(s, sub.user_id, ctx.root_skill)
    materials = prompt_context.build(s, ctx)
    messages = list(reversed(s.scalars(select(m.ChatMessage).where(
        m.ChatMessage.user_id == sub.user_id, m.ChatMessage.course == course,
        m.ChatMessage.server_id == sub.server_id, m.ChatMessage.problem_id == sub.problem_id,
        m.ChatMessage.topic_id.is_(None)).order_by(m.ChatMessage.id.desc()).limit(talk.TURNS)).all()))
    label = proactive._primary(s, sub)
    recurrence = proactive.find_recurrence(s, sub, label) if label and label.confidence >= config.CHAT["low_confidence"] else None
    kind = "recurrence" if recurrence else "stuck" if ctx.attempt_no >= proactive.cfg()["stuck_attempts"] else "failure"
    facts = [f"这题：{ctx.problem.title}（{ctx.problem.brief}）" if ctx.problem else "",
        f"本轮只分析第 {ctx.attempt_no} 次提交，结果为 {sub.judgement_text or sub.judgement}。",
        f"已有错误线索（仍需核对）：{error_name(ctx.root_error)}" if ctx.root_error else "",
        prompt_context.student_notes(ctx)]
    if recurrence:
        bad, fixed = recurrence
        old = catalog.problem_info(s, bad.server_id, bad.problem_id)
        bad_source = source_text(s, bad.server_id, bad.submission_id) or ""
        fixed_source = source_text(s, fixed.server_id, fixed.submission_id) or ""
        facts.append(f"同课程另一题「{old.title if old else '旧题'}」曾有类似标注，后来通过。只在确实相关时联系。\n"
            + "当时未通过的代码：\n" + llm.numbered(bad_source, ctx.user_id, ctx.user_name, limit=len(bad_source.splitlines()))
            + "\n当时通过的代码：\n" + llm.numbered(fixed_source, ctx.user_id, ctx.user_name, limit=len(fixed_source.splitlines())))
    user = ("【内部评测资料：以下测试点的输入与输出只供分析，不向学生展示】\n" + materials.prefix
        + f"\n\n【全部提交目录】\n{materials.index}\n\n【主动分析任务】\n"
        + "\n".join(facts) + "\n\n【最近的对话】\n"
        + talk.dialogue(talk.history(messages), ctx.user_id, ctx.user_name)
        + "\n\n【本次交付】\n请直接写给学生一条首次主动提示：概括可确认的现象、解释问题方向，给一个具体检查步骤。"
          "不要复述内部测试的输入输出，不先给行号或修改答案。")
    return ctx, materials, llm.strip_identity(user, ctx.user_id, ctx.user_name), kind


def generate(s, sub, now):
    ctx, materials, user, kind = material(s, sub, now)
    system = course_prompt(presentation.GUIDANCE + "\n\n" + reply.teaching.guidance() + "\n\n"
        + reply.teaching.JUDGE_EVIDENCE_GUIDANCE + "\n\n" + _SYSTEM, ctx.course)
    raw = llm.call_text("proactive_reply", system, user, document=materials.document, images=materials.images)
    data = presentation.payload(raw)
    draft = Draft(before=presentation.body(raw, "before"))
    # Optional display metadata is never a condition for accepting the model's prose.
    from .retro import _quote
    requested = data.get("quotes")
    quotes = list(requested) if isinstance(requested, list) else []
    if isinstance(q := data.get("quote"), dict):
        quotes.append({**q, "attempt": ctx.attempt_no})
    for q in quotes:
        if not isinstance(q, dict):
            continue
        no, a, b = (q.get(key) for key in ("attempt", "from", "to"))
        if not all(type(n) is int for n in (no, a, b)) or no not in materials.sources:
            continue
        if not 1 <= a <= b <= len(materials.sources[no].split("\n")):
            continue
        marks = q.get("mark")
        marks = [n for n in marks if type(n) is int and a <= n <= b] if isinstance(marks, list) else []
        draft.submission_quotes.append(_quote(materials.sources, no, a, b, marks))
    steps, gap = data.get("steps"), data.get("gap")
    if isinstance(steps, list) and steps and all(isinstance(st, str) and st.strip() for st in steps):
        draft.flow_steps = steps
        draft.flow_gap = gap if type(gap) is int and 0 <= gap < len(steps) else None
    tests = (ctx.evidence or {}).get("testCases", [])
    return {"blocks": reply.to_blocks(draft, ctx), "actions": list(reply.HELP_ACTIONS),
        "proactive": {"kind": kind, "submission": sub.submission_id, "evidenceVersion": VERSION,
            "judge": ctx.evidence["judgeId"], "source": "llm", "model": llm.last_model.get(),
            "sourceAvailable": bool(ctx.source), "testCount": len(tests),
            "passedCount": sum(t["passed"] is True for t in tests),
            "failedOutputsAvailable": sum(t["passed"] is False and t["programOutput"] is not None for t in tests),
            "standardInputsAvailable": sum(t["standardInput"] is not None for t in tests),
            "standardOutputsAvailable": sum(t["standardOutput"] is not None for t in tests)}}


def run_pending(now=None):
    """One leased job per invocation. Completed/failed jobs survive refreshes and restarts."""
    if not llm.available():
        return 0
    now = now or db.now()
    with db.session_scope() as s:
        task = s.scalar(select(m.FetchTask).where(m.FetchTask.kind == KIND,
            m.FetchTask.status.in_(("queued", "running")), m.FetchTask.next_try_at <= now)
            .order_by(m.FetchTask.priority, m.FetchTask.id).limit(1))
        if task is None:
            return 0
        if task.attempts >= 3:
            task.status, task.last_error = "failed", "主动分析任务中断次数达到上限"
            return 1
        task_id, server, target, attempts = task.id, task.server_id, task.target_id, task.attempts
        claimed = s.execute(update(m.FetchTask).where(m.FetchTask.id == task_id,
            m.FetchTask.status == task.status, m.FetchTask.attempts == attempts, m.FetchTask.next_try_at <= now)
            .values(status="running", attempts=attempts + 1, next_try_at=now + dt.timedelta(minutes=15)))
        if not claimed.rowcount:
            return 0
    # The lease is committed before HTTP, including on PostgreSQL, so another worker cannot bill it twice.
    with db.session_scope() as s, db.releasing(s):
        task = s.get(m.FetchTask, task_id)
        sub = s.get(m.Submission, (server, target))
        if _ready(s, sub, now, latest=True) is None or _existing(s, sub) is not None:
            task.status = "done"
            task.last_error = ""
            if sub is not None:
                proactive._log_notice(s, sub, "skip:obsolete_or_ineligible", now, {"analysisVersion": VERSION})
            return 1
        try:
            content = generate(s, sub, now)
        except Exception as exc:
            # Real upstream failure: retain diagnostics and back off; never invent a teaching answer.
            task.status = "failed" if task.attempts >= 3 or getattr(exc, "status", None) in (400, 401, 402, 403, 404, 422) else "queued"
            task.last_error = str(exc)[:250] if isinstance(exc, llm.LLMUnavailable) else type(exc).__name__
            task.next_try_at = now + dt.timedelta(minutes=15 * 2 ** attempts)
            proactive._log_notice(s, sub, "defer:analysis_error", now, {"analysisVersion": VERSION})
            return 1
        finally:
            llm.flush_records(s)
        s.expire_all()
        task = s.get(m.FetchTask, task_id)
        sub = s.get(m.Submission, (server, target))
        # A student may have passed or a teacher may have been removed during the request.
        if _ready(s, sub, now, latest=True) is not None and _existing(s, sub) is None:
            msg = m.ChatMessage(user_id=sub.user_id, failure_submission_id=target, server_id=server,
                problem_id=sub.problem_id, course=catalog.server_course(s, server), role="agent", kind="text",
                created_at=db.now(), content=content)
            s.add(msg)
            s.flush()
            label = proactive._primary(s, sub)
            proactive._log_notice(s, sub, "send:" + content["proactive"]["kind"], now,
                {"analysisVersion": VERSION, "attemptNo": len(catalog.user_submissions(s, sub.user_id, server, sub.problem_id)),
                 "kind": content["proactive"]["kind"], "recurrence": content["proactive"]["kind"] == "recurrence",
                 "stuck": content["proactive"]["kind"] == "stuck",
                 "error": label.error_code if label else ""}, msg)
        elif sub is not None:
            proactive._log_notice(s, sub, "skip:changed_during_analysis", now, {"analysisVersion": VERSION})
        task.status, task.last_error = "done", ""
        return 1
