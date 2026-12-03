"""Local recommendations: error evidence, exact skills and a small fitted predictor.

The predictor estimates first-attempt success, not a causal learning benefit.
Models are fitted in the background; page requests only read the stored parameters.
"""
from collections import defaultdict
import datetime as dt
from itertools import groupby
import json
import math

from sqlalchemy import func, select, tuple_

from . import accounts, catalog, db, models as m
from .taxonomy import KNOWLEDGE_POINTS, course_of, error_name, kp_of_skill, skill_name

VERSION = "practice-rec-1"
MODEL_KEY = "practice_predictor:"


def sigmoid(z):
    return 1 / (1 + math.exp(-max(-30., min(30., z))))


def features(wins, fails, total_wins, total, item_wins, item_total, days):
    return [1., wins / (wins + 1), fails / (fails + 1), (total_wins + 1) / (total + 2),
            (item_wins + 1) / (item_total + 2), math.log1p(min(365., max(0., days))) / 6]


def fit(samples):
    """Chronological holdout; never publish a model worse than item-rate baseline."""
    split = len(samples) * 4 // 5
    # Keep every timestamp on one side of the holdout boundary.
    if samples and split < len(samples):
        at = samples[split][0]
        while split and samples[split - 1][0] == at:
            split -= 1
    train, valid = samples[:split], samples[split:]
    result = {"version": VERSION, "learned": False, "samples": len(samples),
              "train": len(train), "validation": len(valid), "weights": []}
    if len(train) < 40 or len(valid) < 10 or len({y for _, x, y in train}) < 2:
        return result
    w = [0.] * 6
    for _ in range(120):
        grad = [0.] * 6
        for _, x, y in train:
            err = sigmoid(sum(a * b for a, b in zip(w, x))) - y
            for j in range(6):
                grad[j] += err * x[j]
        for j in range(6):
            w[j] -= .5 * (grad[j] / len(train) + (.01 * w[j] if j else 0.))
    baseline = sum((x[4] - y) ** 2 for _, x, y in valid) / len(valid)
    score = sum((sigmoid(sum(a * b for a, b in zip(w, x))) - y) ** 2 for _, x, y in valid) / len(valid)
    result.update(brier=round(score, 5), baseline=round(baseline, 5),
                  learned=score <= baseline, weights=w if score <= baseline else [])
    return result


def fit_course(s, course, at=None):
    """Read authorized enrolled accounts, stream real timestamps, fit without an API."""
    at = at or db.now()
    enrolled = accounts.student_class_scope(m.Submission.user_id, course).where(
        m.Enrollment.server_id == m.Submission.server_id).correlate(m.Submission).exists()
    events = s.execute(select(m.Submission.user_id, m.Submission.server_id, m.Submission.problem_id,
        m.Submission.submit_time, m.Submission.judgement, m.Submission.submission_id)
        .join(m.Server, m.Server.id == m.Submission.server_id)
        .where(m.Server.course == course, enrolled, m.Submission.submit_time <= at,
               m.Submission.judgement.not_in(("PENDING", "UNKNOWN", "")))
        .order_by(m.Submission.submit_time, m.Submission.submission_id)).all()
    labels = { (r.server_id, r.problem_id): r.primary_skill for r in s.scalars(select(m.ProblemLabel)
        .join(m.Server, m.Server.id == m.ProblemLabel.server_id)
        .where(m.Server.course == course, m.ProblemLabel.is_current.is_(True))
        .order_by(m.ProblemLabel.id)) if course_of(r.primary_skill) == course}
    state, items, people, seen, last, samples = defaultdict(dict), defaultdict(lambda: [0, 0]), defaultdict(dict), set(), {}, []
    for stamp, group in groupby(events, key=lambda r: r[3]):
        group = list(group)
        first_in_group = set()
        for uid, sid, pid, when, verdict, ident in group:
            key, skill = (sid, pid), labels.get((sid, pid))
            if not skill or (uid, key) in seen or (uid, key) in first_in_group:
                continue
            first_in_group.add((uid, key))
            hist, user = state[uid, skill], people[uid]
            wins = sum(hist.values())
            days = (when - last.get((uid, skill), when)).total_seconds() / 86400
            samples.append((when, features(wins, len(hist) - wins, sum(user.values()), len(user), *items[key], days), int(verdict == "AC")))
        for uid, sid, pid, when, verdict, ident in group:
            key, skill = (sid, pid), labels.get((sid, pid))
            if not skill:
                continue
            if (uid, key) not in seen:
                items[key][0] += verdict == "AC"
                items[key][1] += 1
                seen.add((uid, key))
            state[uid, skill][key] = state[uid, skill].get(key, False) or verdict == "AC"
            people[uid][key] = people[uid].get(key, False) or verdict == "AC"
            last[uid, skill] = when
    # The background caller owns this session. Release the read transaction
    # before CPU fitting so the final model write uses a fresh SQLite snapshot.
    s.commit()
    result = fit(samples)
    result.update(fittedAt=at.isoformat(), items={f"{sid}:{pid}": v for (sid, pid), v in items.items()})
    row = s.get(m.SyncState, (0, MODEL_KEY + course))
    if row is None:
        row = m.SyncState(server_id=0, key=MODEL_KEY + course)
        s.add(row)
    # Preserve each fitted state before replacing the online pointer.
    import hashlib
    encoded = json.dumps(result, sort_keys=True)
    result["revision"] = hashlib.sha256(encoded.encode()).hexdigest()
    history_key = "practice_history:" + course + ":" + result["revision"][:40]
    if s.get(m.SyncState, (0, history_key)) is None:
        s.add(m.SyncState(server_id=0, key=history_key, value=json.dumps(result), updated_at=at))
    row.value, row.updated_at = json.dumps(result), at
    return result


def model(s, course):
    row = s.get(m.SyncState, (0, MODEL_KEY + course))
    try:
        data = json.loads(row.value) if row else {}
        return data if data.get("version") == VERSION else {}
    except (TypeError, ValueError):
        return {}


def bank(s, server_id, course):
    """A server's shared bank, not just the currently assigned class questions."""
    memo = s.info.setdefault("recommendation_bank", {})
    if (server_id, course) in memo:
        return memo[server_id, course]
    rows = s.execute(select(m.Problem, m.ProblemLabel).join(m.ProblemLabel,
        (m.ProblemLabel.server_id == m.Problem.server_id) & (m.ProblemLabel.problem_id == m.Problem.problem_id))
        .where(m.Problem.server_id == server_id, m.ProblemLabel.is_current.is_(True))
        .order_by(m.ProblemLabel.id)).all()
    memo[server_id, course] = {p.problem_id: (p, lab) for p, lab in rows if course_of(lab.primary_skill) == course}
    return memo[server_id, course]


def teacher(s, server_id, users, course, allowed, period="week", at=None):
    """Unique student/problem/error cases; top error categories, one question each."""
    if not users or not allowed:
        return []
    at = at or db.now()
    local = at.astimezone(db.BEIJING)
    start = (local - dt.timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    q = select(m.Submission, m.SubmissionLabel).join(m.SubmissionLabel,
        (m.SubmissionLabel.server_id == m.Submission.server_id) & (m.SubmissionLabel.submission_id == m.Submission.submission_id))
    q = q.where(m.Submission.server_id == server_id, m.Submission.user_id.in_(users),
        tuple_(m.Submission.server_id, m.Submission.problem_id).in_(allowed), m.Submission.submit_time <= at,
        m.Submission.judgement.not_in(("AC", "PENDING", "UNKNOWN", "")), m.SubmissionLabel.is_current.is_(True),
        m.SubmissionLabel.confidence >= .5, m.SubmissionLabel.error_code.not_in(("OT99", "")))
    if period == "week":
        q = q.where(m.Submission.submit_time >= start)
    groups = defaultdict(set)
    evidence = defaultdict(set)
    for sub, lab in s.execute(q):
        if course_of(lab.skill_code) != course:
            continue
        groups[lab.error_code, lab.skill_code].add((sub.user_id, sub.problem_id))
        evidence[lab.error_code, lab.skill_code].add(sub.problem_id)
    candidates, out, used_errors, used_problems = bank(s, server_id, course), [], set(), set()
    ordered = sorted(groups, key=lambda k: (-len({u for u, p in groups[k]}), -len(groups[k]), k))
    for error, skill in ordered:
        if error in used_errors:
            continue
        pool = [(pid, p, lab) for pid, (p, lab) in candidates.items() if pid not in used_problems
                and (skill == lab.primary_skill or skill in (lab.secondary_skills or []))]
        if not pool:
            continue
        pid, p, lab = min(pool, key=lambda x: (x[0] not in evidence[error, skill], x[2].primary_skill != skill, x[0]))
        cases = groups[error, skill]
        out.append({"error": error_name(error, student_facing=True), "skill": skill_name(skill),
            "students": len({u for u, _ in cases}), "cases": len(cases),
            "problem": {"key": catalog.problem_key(server_id, pid), "title": p.title, "brief": lab.brief},
            "problemId": pid, "reason": ("本班已在这道题记录到该错误，可用于集中讲解。" if pid in evidence[error, skill]
                else "题目标注包含相同技能，可用作相关练习，尚未确认覆盖该错误的特定情形。")})
        used_errors.add(error); used_problems.add(pid)
        if len(out) == 3:
            break
    from .observations import receipts
    return receipts(out, course=course, audience="teacher", scope={"server": server_id, "members": sorted(users), "period": period},
                    model={"version": VERSION}, candidates=[{"error": e, "skill": sk, "cases": len(groups[e, sk])} for e, sk in ordered])


def student(snap, errors):
    """Only assigned AND never submitted. No training or model API in this path."""
    candidates = [k for k in snap.info if not snap.subs.get(k)]
    if not candidates:
        return []
    cfg = model(snap.s, snap.course)
    evidence = {}
    for row in errors:
        if row["status"] == "已改正":
            continue
        skills = [row["_skill"]] if row.get("_skill") else snap.skills.get(row["_key"], [])
        if skills:
            evidence.setdefault(skills[0], row)
    histories, user, last = defaultdict(dict), {}, {}
    for key, values in snap.subs.items():
        dated = [sub for sub in values if sub.submit_time and sub.submit_time <= snap.now
                 and sub.judgement not in ("PENDING", "UNKNOWN", "")]
        if not dated:
            continue
        passed = any(sub.judgement == "AC" for sub in dated)
        user[key] = passed
        for skill in (snap.skills.get(key) or [])[:1]:
            histories[skill][key] = passed
            last[skill] = max([last.get(skill, dated[0].submit_time), *(sub.submit_time for sub in dated)])
    ranked = []
    for key in candidates:
        skills = snap.skills.get(key) or []
        if not skills:
            continue
        primary = skills[0]
        matched = next((skill for skill in skills if skill in evidence), None)
        kp = kp_of_skill(primary)
        state = snap.kp.get(kp)
        weak = state is not None and state.level == "待加强"
        hist = histories[primary]; wins = sum(hist.values())
        counts = cfg.get("items", {}).get(f"{key[0]}:{key[1]}", [0, 0])
        days = (snap.now - last.get(primary, snap.now)).total_seconds() / 86400
        x = features(wins, len(hist) - wins, sum(user.values()), len(user), *counts, days)
        probability = sigmoid(sum(a * b for a, b in zip(cfg["weights"], x))) if cfg.get("learned") else x[4]
        priority = 0 if matched else 1 if weak else 2
        reason = (f"你近期在相关技能上出现过“{evidence[matched]['name']}”，这道未做作业涉及相同技能。" if matched else
                  f"“{KNOWLEDGE_POINTS.get(kp, '')}”还需要加强，这道未做作业可以继续练习。" if weak else
                  "这是已布置且尚未提交的题，可以继续推进作业。")
        ranked.append(((priority, -probability, key), key, primary, reason))
    def finish(chosen):
        from .observations import receipts
        return receipts([{"problem": snap.problem_view(k), "reason": why} for k, why in chosen],
            course=snap.course, audience="student", scope={"student": snap.user_id},
            model={k: v for k, v in cfg.items() if k != "items"},
            candidates=[{"problem": catalog.problem_key(*key), "skill": skill, "priority": rank[0],
                         "predictedFirstPass": -rank[1], "reason": reason} for rank, key, skill, reason in sorted(ranked)])
    chosen, used_skills = [], set()
    # Cover different weak skills first, then fill remaining places.
    for diversify in (True, False):
        for rank, key, skill, reason in sorted(ranked):
            if key in {k for k, _ in chosen} or diversify and skill in used_skills:
                continue
            chosen.append((key, reason)); used_skills.add(skill)
            if len(chosen) == 3:
                return finish(chosen)
    return finish(chosen)
