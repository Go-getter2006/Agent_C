"""Authenticated recommendation receipts; no model calls or invented historical exposure."""
import hashlib
import json
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from . import crypto, db, models as m

VERSION = "observation-1"

def receipts(items, *, course, audience, scope, model=None, candidates=None):
    payload = {"version": VERSION, "course": course, "audience": audience, "scope": scope,
               "generatedAt": db.now().isoformat(), "model": model or {},
               "candidates": candidates or [], "selected": [i["problem"]["key"] for i in items]}
    for rank, item in enumerate(items, 1):
        snapshot = {**payload, "rank": rank, "problem": item["problem"]["key"], "reason": item["reason"]}
        item["receipt"] = crypto.encrypt_secret(json.dumps(snapshot, ensure_ascii=False))
    return items

def decode(receipt):
    value = json.loads(crypto.decrypt_secret(receipt))
    if value.get("version") != VERSION:
        raise ValueError("unknown receipt")
    return value

def record(s, actor, receipt, kind, authorize):
    data = decode(receipt)
    if kind not in ("shown", "clicked") or data["course"] != actor.course:
        raise ValueError("invalid observation")
    authorize(data)
    key = hashlib.sha256(json.dumps({k: v for k, v in data.items() if k != "generatedAt"}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    uid = actor.student_id if data["audience"] == "student" else ""
    row = s.scalar(select(m.ResearchObservation).where(m.ResearchObservation.actor_id == actor.id,
        m.ResearchObservation.course == actor.course, m.ResearchObservation.snapshot_key == key,
        m.ResearchObservation.kind == kind))
    if row is None:
        try:
            with s.begin_nested():
                row = m.ResearchObservation(actor_id=actor.id, user_id=uid or "", course=actor.course,
                    snapshot_key=key, kind=kind, snapshot=data)
                s.add(row); s.flush()
        except IntegrityError:
            pass  # Concurrent duplicate delivery is already recorded.
    return {"ok": True}

def participation(attempt):
    kinds = {e.get("kind") for e in attempt.events or []}
    answered = attempt.judged_has_bug is not None
    return {"prepared": True, "viewed": True if kinds & {"viewed", "shown"} else None,
            "answered": answered, "completed": attempt.state == "done" and not attempt.skipped,
            "incompleteAtExport": attempt.state != "done", "skipped": attempt.skipped,
            "observationVersion": VERSION}


def export_rows(s, users, course, start, end):
    from . import catalog
    q = select(m.ResearchObservation).where(m.ResearchObservation.ts >= start, m.ResearchObservation.ts <= end)
    if course:
        q = q.where(m.ResearchObservation.course == course)
    for row in s.scalars(q.order_by(m.ResearchObservation.id)):
        data = row.snapshot
        members = [row.user_id] if row.user_id else sorted(set(data["scope"].get("members", [])) & set(users))
        if row.user_id and row.user_id not in users:
            continue
        server, problem = catalog.parse_key(data["problem"], "p")
        for uid in members:
            # Next submission is an observed association, never attributed as a causal effect.
            sub = s.scalar(select(m.Submission).where(m.Submission.user_id == uid,
                m.Submission.server_id == server, m.Submission.problem_id == problem,
                m.Submission.submit_time > row.ts, m.Submission.submit_time <= end)
                .order_by(m.Submission.submit_time, m.Submission.submission_id).limit(1)) if row.user_id else None
            previous = s.scalar(select(m.Submission.submission_id).where(m.Submission.user_id == uid,
                m.Submission.server_id == server, m.Submission.problem_id == problem,
                m.Submission.submit_time <= row.ts).limit(1))
            public = {k: v for k, v in data.items() if k != "scope"}
            yield dict(user_id=uid, time=row.ts, kind="recommendation", action=row.kind,
                course=row.course, problem_id=problem, detail="学生推荐" if row.user_id else "教师查看班级推荐（不代表学生接受干预）",
                data={"observation": row.id, "recommendation": row.snapshot_key, "actorRole": data["audience"],
                    "snapshot": public, "previousSubmissionKnown": previous is not None,
                    "nextSubmission": sub.submission_id if sub else None, "nextResult": sub.judgement if sub else None,
                    "nextAt": sub.submit_time.isoformat() if sub else None,
                    "systemHelpBeforeNext": bool(s.scalar(select(m.ChatMessage.id).where(
                        m.ChatMessage.user_id == uid, m.ChatMessage.course == row.course,
                        m.ChatMessage.server_id == server, m.ChatMessage.problem_id == problem,
                        m.ChatMessage.role == "student", m.ChatMessage.created_at >= row.ts,
                        m.ChatMessage.created_at < sub.submit_time).limit(1))) if sub else None,
                    "externalHelp": "unknown",
                    "outcomeStatus": "observed" if sub else "not_observed_by_export_cutoff",
                    "observationEnd": end.isoformat(), "causalEffect": False})
