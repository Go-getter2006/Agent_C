"""作业综合分。合成权重按课程、按周冻结，使用新题首交做时间外验证。"""
import datetime as dt
from collections import defaultdict
from itertools import groupby
from random import Random
from statistics import fmean

from sqlalchemy import select

from . import config, db, mastery, models as m
from .taxonomy import JUDGEMENTS, LEVEL_NONE, course_of, kp_of_skill


def fit_version():
    return f"blend-1/{config.MASTERY_MODEL}/{config.MASTERY_VERSION}"


def score(value):
    return None if value is None else round(100 * value)


def assignment_mastery(topics, submissions, states, weight=0.5) -> dict:
    """班级作业综合分，练习广度与已练部分的掌握质量分别展示。"""
    result, _ = _assignment_parts(topics, submissions, states, weight)
    return result


def _assignment_parts(topics, submissions, states, weight=.5):
    practiced, passed = set(), set()
    for sub in submissions:
        key = (sub.server_id, sub.problem_id)
        if key in topics and sub.judgement in JUDGEMENTS and sub.judgement not in ("UNKNOWN", "PENDING"):
            practiced.add(key)
            if sub.judgement == "AC":
                passed.add(key)
    assigned = set().union(*topics.values())
    reached = set().union(*(topics[key] for key in practiced))
    values = [states[c].score for c in reached if c in states and not states[c].predicted
              and states[c].score is not None and states[c].level != LEVEL_NONE]
    quality = sum(values) / len(values) if values else None
    completion = len(passed) / len(topics) if practiced else None
    combined = weight * completion + (1 - weight) * quality if completion is not None and quality is not None else None
    return {"score": score(combined), "passedProblems": len(passed), "quality": score(quality), "scoredTopics": len(values),
            "coveredTopics": len(reached), "totalTopics": len(assigned),
            "coveredProblems": len(practiced), "totalProblems": len(topics)}, quality


def active(s, course):
    cache = s.info.setdefault("assignment_fit_by_course", {})
    key = (course, fit_version())
    if key not in cache:
        cache[key] = previous_fit(s, course)
    return cache[key]


def previous_fit(s, course, week=None):
    q = select(m.AssignmentFit).where(m.AssignmentFit.course == course)
    if week is not None:
        q = q.where(m.AssignmentFit.week < week)
    for row in s.scalars(q.order_by(m.AssignmentFit.week.desc())):
        if row.report.get("version") == fit_version():
            return dict(row.report, weight=row.weight, week=row.week)
    return {"weight": .5, "learned": False, "version": fit_version()}


def scheduled(s, server_id, classes):
    """同题出现在多份作业时，使用最早可确认的开放时间。"""
    cp, cc, contest = m.ContestProblem, m.ContestClass, m.Contest
    rows = s.execute(select(cp.problem_id, contest.start_time).join_from(cp, cc,
        (cc.server_id == cp.server_id) & (cc.contest_id == cp.contest_id)).join(contest,
        (contest.server_id == cp.server_id) & (contest.contest_id == cp.contest_id))
        .where(cp.server_id == server_id, cc.class_id.in_(classes)))
    starts = {}
    for pid, at in rows:
        if pid not in starts or (at and (starts[pid] is None or at < starts[pid])):
            starts[pid] = at
    return starts


def dated_evidence(s, uid, course, sid, subs, labels, error_dates):
    """证据的作答时间用于遗忘；实际可以用于回算的时间还取决于同步和标注。"""
    available = {}
    for sub in subs:
        pid, sub_id = sub.problem_id, sub.submission_id
        if sub.judgement == "AC" and labels[pid]:
            # follow_relabel 会重写原通过证据。旧分配不可还原，等现有标注生效才使用。
            available[f"pass:{sid}:{sub_id}"] = max(sub.fetched_at, labels[pid][-1].created_at)
        elif sub_id in error_dates:
            available[f"fail:{sid}:{pid}:{sub_id}"] = max(sub.fetched_at, error_dates[sub_id])
    rows = s.scalars(select(m.SkillEvidence).where(m.SkillEvidence.user_id == uid)
                     .order_by(m.SkillEvidence.ts, m.SkillEvidence.id))
    dated = []
    for row in rows:
        if course_of(row.skill_code) != course:
            continue
        if row.source_key.startswith(("pass:", "fail:")):
            known = available.get(row.source_key)
            if known is None:
                continue
        else:
            known = row.ts
        dated.append((max(known, row.ts), row))
    return dated


def historical_states(s, uid, dated, cutoff):
    # One scoped read-only view. Never populate the normal page's mastery cache with a replay.
    live = s.info.get(mastery.MEMO)
    s.info[mastery.MEMO] = {("rows", uid): [row for known, row in dated if known < cutoff]}
    try:
        model = config.MASTERY_MODEL
        skills = mastery.skill_states(s, uid, at=cutoff - dt.timedelta(microseconds=1),
                                      model=model, graph_prior=False, replay=True)
        return mastery.group_skills(skills, model)
    finally:
        if live is None:
            del s.info[mastery.MEMO]
        else:
            s.info[mastery.MEMO] = live


def samples(s, course, before):
    """每人每天第一道已布置的新题；用当天零点之前的记录构造两个分量。"""
    from . import accounts
    examples = []
    excluded = defaultdict(int)
    servers = s.scalars(select(m.Server.id).where(m.Server.course == course, m.Server.code != "demo")).all()
    for sid in servers:
        labels = defaultdict(list)
        for lab in s.scalars(select(m.ProblemLabel).where(m.ProblemLabel.server_id == sid)
                             .order_by(m.ProblemLabel.created_at, m.ProblemLabel.id)):
            labels[lab.problem_id].append(lab)
        error_dates = {}
        for sub_id, created in s.execute(select(m.SubmissionLabel.submission_id, m.SubmissionLabel.created_at)
                .where(m.SubmissionLabel.server_id == sid, m.SubmissionLabel.role == "primary")
                .order_by(m.SubmissionLabel.created_at)):
            error_dates[sub_id] = created
        pupils = defaultdict(list)
        for sub in s.scalars(select(m.Submission).where(m.Submission.server_id == sid,
                m.Submission.submit_time < before).order_by(m.Submission.submit_time, m.Submission.submission_id)):
            pupils[sub.user_id].append(sub)
        scope = {}
        for uid, subs in pupils.items():
            memberships = [(cid, since) for server, cid, since in s.execute(
                accounts.student_class_scope(uid, course).add_columns(m.Enrollment.since)) if server == sid]
            if not memberships:
                continue
            dated = dated_evidence(s, uid, course, sid, subs, labels, error_dates)
            seen, history = set(), []
            for day, group in groupby(subs, lambda sub: sub.submit_time.astimezone(db.BEIJING).date()):
                daily = list(group)
                cutoff = dt.datetime.combine(day, dt.time(), db.BEIJING)
                classes = tuple(sorted({cid for cid, since in memberships if since < cutoff}))
                if classes not in scope:
                    scope[classes] = scheduled(s, sid, classes) if classes else {}
                starts = scope[classes]
                tasks = {pid for pid, opening in starts.items() if opening and opening <= cutoff}
                target = None
                for sub in daily:
                    if target is None and sub.problem_id in tasks and sub.problem_id not in seen:
                        target = sub
                    seen.add(sub.problem_id)
                if target is not None and target.fetched_at >= before:
                    excluded["resultUnavailableAtFit"] += 1
                elif target is not None and any(sub.fetched_at >= cutoff for sub in history):
                    # An unseen later AC or changed error could otherwise resolve a previous failure.
                    excluded["priorSubmissionsNotYetSynced"] += 1
                elif target is not None and target.judgement in JUDGEMENTS and target.judgement not in ("PENDING", "UNKNOWN") and history:
                    topics = {}
                    for pid in tasks:
                        lab = next((l for l in reversed(labels[pid]) if l.created_at < cutoff), None)
                        topics[sid, pid] = {kp_of_skill(c) for c in [lab.primary_skill, *(lab.secondary_skills or [])]
                                             if c and course_of(c) == course} if lab else set()
                    if not any(topics.values()):
                        excluded["noHistoricalLabels"] += 1
                    else:
                        states = historical_states(s, uid, dated, cutoff)
                        parts, quality = _assignment_parts(topics, history, states)
                        if quality is not None and parts["coveredProblems"]:
                            # Use unrounded values for both fitting and serving.
                            examples.append((day, uid, parts["passedProblems"]/len(tasks),
                                             quality, int(target.judgement == "AC"), target.fetched_at))
                        else:
                            excluded["noPriorScore"] += 1
                history.extend(daily)
    return examples, dict(excluded)


def fit(examples, previous=None):
    previous = previous or {}
    incumbent = previous.get("weight", .5)
    days = sorted({r[0] for r in examples})
    split = days[max(1, min(len(days)-1, len(days)*3//4))] if len(days) >= 2 else None
    boundary = dt.datetime.combine(split, dt.time(), db.BEIJING) if split else None
    prior_days = [r for r in examples if split and r[0] < split]
    train = [r for r in prior_days if len(r) == 5 or r[5] < boundary]
    valid = [r for r in examples if split and r[0] >= split]
    stats = {"split": str(split) if split else None, "train": len(train), "validation": len(valid),
             "version": fit_version(), "lateTrainLabels": len(prior_days) - len(train),
             "trainStudents": len({r[1] for r in train}), "validationStudents": len({r[1] for r in valid}),
             "sourceWeek": (previous.get("sourceWeek") or previous.get("week")) if previous.get("learned") else None,
             "learned": bool(previous.get("learned")), "weight": incumbent, "promoted": False,
             "reason": "insufficientData"}
    if len(train) < config.LEARN["min_opportunities"] or len({r[4] for r in train}) < 2 or not valid:
        return stats

    def balanced(rows):
        counts = defaultdict(int)
        for row in rows:
            counts[row[1]] += 1
        return [(r[2], r[3], r[4], 1/counts[r[1]]) for r in rows]
    training, validation = balanced(train), balanced(valid)
    validation_mass = sum(r[3] for r in validation)
    # Brier objective, equal total mass per student. A symmetric log barrier
    # keeps both components present and favours equal weights on sparse data.
    lo, hi = 0., 1.
    for _ in range(48):
        w = (lo + hi)/2
        gradient = sum(2 * n * (k + w*(a-k) - y) * (a-k) for a, k, y, n in training) - 1/w + 1/(1-w)
        if gradient > 0:
            hi = w
        else:
            lo = w
    candidate = round((lo+hi)/2, 6)

    def loss(weight):
        return sum(n * (k + weight*(a-k) - y)**2 for a, k, y, n in validation) / validation_mass

    scores = {key: loss(w) for key, w in (
        ("candidate", candidate), ("incumbent", incumbent), ("equal", .5), ("passed", 1.), ("knowledge", 0.))}
    constant = sum(y*n for _, _, y, n in training) / sum(r[3] for r in training)
    scores["constant"] = sum(n*(constant-y)**2 for _, _, y, n in validation) / validation_mass
    # Paired, student-cluster bootstrap: one frequently active learner cannot dominate the interval.
    differences = defaultdict(list)
    for (_, uid, a, k, y, *_) in valid:
        differences[uid].append((k+candidate*(a-k)-y)**2 - (k+incumbent*(a-k)-y)**2)
    deltas = [fmean(differences[uid]) for uid in sorted(differences)]
    interval = None
    if len(deltas) >= 2:
        rng = Random(202611)
        means = sorted(fmean(rng.choices(deltas, k=len(deltas))) for _ in range(1000))
        interval = [means[24], means[974]]
    # This validation set is used for promotion. The interval does not measure variation across cohorts/weeks.
    promoted = interval is not None and interval[1] < 0
    return dict(stats, candidate=candidate, weight=candidate if promoted else incumbent,
                learned=promoted or stats["learned"], promoted=promoted, brier=scores,
                reason="validated" if promoted else "noClearImprovement",
                constantPrediction=constant, deltaBrier95=interval)


def weekly(s, at=None):
    from .learn import week_version
    at = at or db.now()
    for course in ("C", "D"):
        week = week_version(course, at)
        row = s.get(m.AssignmentFit, (course, week))
        if row and row.report.get("version") == fit_version():
            continue
        examples, excluded = samples(s, course, at)
        report = dict(fit(examples, previous_fit(s, course, week)), excluded=excluded)
        if report["promoted"]:
            report["sourceWeek"] = week
        if row is None:
            row = m.AssignmentFit(course=course, week=week)
            s.add(row)
        row.report, row.weight, row.fitted_at = report, report["weight"], at
    s.flush()
    s.info.pop("assignment_fit_by_course", None)
