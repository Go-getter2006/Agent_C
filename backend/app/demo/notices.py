"""Explicit offline story fixture, never imported by the production notice worker."""
from sqlalchemy import select

from .. import models as m
from ..chat import notices, proactive
from .. import catalog
from ..xdoj.assemble import source_text


def _lines(s, sub):
    text = source_text(s, sub.server_id, sub.submission_id)
    return text.replace("\r\n", "\n").rstrip("\n").split("\n") if text else None


def add(s, sub, at):
    if notices._ready(s, sub, at) is None or notices._existing(s, sub) is not None:
        return
    label = proactive._primary(s, sub)
    recur = proactive.find_recurrence(s, sub, label) if label else None
    attempt = len([x for x in catalog.user_submissions(s, sub.user_id, sub.server_id, sub.problem_id)
                   if x.submission_id <= sub.submission_id])
    blocks, kind = [], "failure"
    if recur:
        kind = "recurrence"
        bad, fixed = recur
        old = catalog.problem_info(s, bad.server_id, bad.problem_id)
        before, after = _lines(s, bad), _lines(s, fixed)
        bad_label = proactive._primary(s, bad)
        excerpt = proactive.fix_excerpt(before, after, bad_label.line if bad_label else None) if before and after else None
        blocks.append({"t": "p", "text": f"这次没过的地方，和你以前在「{old.title}」里遇到过的问题很像。"})
        if excerpt:
            start, lines, marks = excerpt
            end = start + len(lines) - 1
            where = f"第 {start} 行" if start == end else f"第 {start} 到 {end} 行"
            blocks.extend([{"t": "p", "text": "当时你是这样改对的："},
                {"t": "code", "caption": f"你在「{old.title}」里改对后的代码，{where}",
                 "start": start, "lines": lines, "mark": marks}])
        blocks.append({"t": "p", "text": "对照一下，你这次的代码里，哪一处是同样的问题？"})
    else:
        cells = catalog.grid(s, sub)
        result = f"{len(cells)} 组过 {sum(cells)} 组" if cells else sub.judgement_text
        blocks = [{"t": "p", "text": f"你的第 {attempt} 次提交没有通过（{result}）。"}]
    msg = m.ChatMessage(user_id=sub.user_id, failure_submission_id=sub.submission_id,
        server_id=sub.server_id, problem_id=sub.problem_id, course=catalog.server_course(s, sub.server_id),
        role="agent", kind="text", created_at=at,
        content={"blocks": blocks, "actions": ["think", "hint", "tell"],
                 "proactive": {"kind": kind, "source": "demo", "evidenceVersion": "demo-notice-1"}})
    s.add(msg)
    s.flush()
    proactive._log_notice(s, sub, "send:" + kind, at, {"attemptNo": attempt, "error": label.error_code if label else ""}, msg)
    for task in s.scalars(select(m.FetchTask).where(m.FetchTask.server_id == sub.server_id,
            m.FetchTask.target_id == sub.submission_id, m.FetchTask.kind == notices.KIND)).all():
        task.status = "done"
