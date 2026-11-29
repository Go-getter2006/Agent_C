"""判定失败后给对应的作业会话留一条消息，已读状态跨设备保存。"""
from __future__ import annotations

import datetime as dt
import difflib

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import catalog, config
from .. import models as m


def cfg() -> dict:
    return config.PROACTIVE


def _primary(s: Session, sub: m.Submission) -> m.SubmissionLabel | None:
    return s.scalars(select(m.SubmissionLabel).where(
        m.SubmissionLabel.server_id == sub.server_id, m.SubmissionLabel.submission_id == sub.submission_id,
        m.SubmissionLabel.is_current.is_(True), m.SubmissionLabel.role == "primary")).first()


def _course(s: Session, server_id: int) -> str:
    server = s.get(m.Server, server_id)
    return server.course if server is not None else "C"


def find_recurrence(s: Session, sub: m.Submission, label: m.SubmissionLabel) -> tuple[m.Submission, m.Submission] | None:
    """以前在别的题上犯过同一种错误、后来改对了：返回 (当时犯错的那次提交, 后来改对的那次提交)。最近的一个。"""
    course = _course(s, sub.server_id)
    rows = s.execute(
        select(m.Submission, m.SubmissionLabel)
        .join(m.SubmissionLabel, (m.SubmissionLabel.server_id == m.Submission.server_id)
              & (m.SubmissionLabel.submission_id == m.Submission.submission_id))
        .where(m.Submission.user_id == sub.user_id, m.SubmissionLabel.error_code == label.error_code,
               m.SubmissionLabel.is_current.is_(True), m.SubmissionLabel.role == "primary",
               m.Submission.submission_id < sub.submission_id)
        .order_by(m.Submission.submission_id.desc())).all()
    for bad, _lab in rows:
        if (bad.server_id, bad.problem_id) == (sub.server_id, sub.problem_id):
            continue
        if _course(s, bad.server_id) != course or not catalog.is_visible(s, sub.user_id, bad.server_id, bad.problem_id):
            continue  # 只在同一门课里找
        fixed = s.scalars(select(m.Submission).where(
            m.Submission.server_id == bad.server_id, m.Submission.user_id == sub.user_id,
            m.Submission.problem_id == bad.problem_id, m.Submission.judgement == "AC",
            m.Submission.submission_id > bad.submission_id, m.Submission.submission_id < sub.submission_id)
            .order_by(m.Submission.submission_id)).first()
        if fixed is not None:
            return bad, fixed
    return None


def fix_excerpt(before: list[str], after: list[str], hint_line: int | None = None,
                max_lines: int = 8) -> tuple[int, list[str], list[int]] | None:
    """从犯错时的代码到改对后的代码，改了哪几行：返回 (起始行号, 改对后的这几行, 改动的行号)。"""
    matcher = difflib.SequenceMatcher(a=[x.strip() for x in before], b=[x.strip() for x in after], autojunk=False)
    changed = [op for op in matcher.get_opcodes() if op[0] in ("replace", "insert") and op[4] > op[3]]
    if changed:
        if hint_line is not None:  # 优先取离标注出问题的那一行最近的改动
            changed.sort(key=lambda op: abs(op[1] + 1 - hint_line))
        _tag, _i1, _i2, j1, j2 = changed[0]
        marks = list(range(j1 + 1, j2 + 1))[:max_lines]
        a = max(1, j1 + 1 - 1)
        b = min(len(after), max(marks) + 1)
        if b - a + 1 > max_lines:
            b = a + max_lines - 1
        return a, after[a - 1:b], [x for x in marks if a <= x <= b]
    if hint_line and 1 <= hint_line <= len(after):
        a, b = max(1, hint_line - 2), min(len(after), hint_line + 2)
        return a, after[a - 1:b], [hint_line]
    return None


def _log_notice(s: Session, sub: m.Submission, chosen: str, now: dt.datetime, feats: dict | None = None,
                msg: m.ChatMessage | None = None) -> None:
    """决策记录（decisions.py）：这次没过的提交发没发主动消息、发的哪种、为什么。"""
    from .. import decisions

    feats = feats or {}
    cands = [{"option": "recurrence", "applies": bool(feats.get("recurrence"))},
             {"option": "stuck", "applies": bool(feats.get("stuck"))},
             {"option": "failure", "applies": chosen.startswith(("queue", "send", "update"))}]
    decisions.record(s, sub.user_id, _course(s, sub.server_id), "notice", cands, chosen, 1.0,
                     context={**feats, "recentMinutes": cfg()["recent_minutes"], "stuckAttempts": cfg()["stuck_attempts"]},
                     ref={"submission": sub.submission_id, "server": sub.server_id, "problem": sub.problem_id,
                          "message": msg.id if msg is not None else None}, ts=now)


def on_failed_submission(s: Session, sub: m.Submission, now: dt.datetime | None = None) -> None:
    """登记主动分析；同步与后处理均不在这里调用模型或先发固定文本。"""
    from .notices import enqueue

    enqueue(s, sub, now)
