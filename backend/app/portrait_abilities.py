"""Simple, local evidence scores. No cloud rubric and no learner personality inference.

Scores describe observed code performance, not validated psychological traits.
Each distinct problem contributes at most once to each dimension.
"""
from collections import defaultdict

from sqlalchemy import select, tuple_

from . import models as m
from .taxonomy import course_of, error_name
from .xdoj.assemble import source_text

NAMES = {"understand": "题意理解", "design": "思路设计", "implement": "编码实现",
         "boundary": "边界处理", "debug": "调试改错", "transfer": "举一反三"}
BOUNDARY = {"BR01", "LP01", "AR01", "AR02", "AR04", "ST02", "ST05", "AL02", "AL03"}
DESIGN = {"BR02", "BR03", "BR04", "BR05", "LP04", "FN01", "FN04"}
# Formatting problems alone do not show a wrong interpretation or algorithm.
FORMAT = {"IO04", "IO05"}


def conservative_score(values):
    """Two zero-evidence units prevent one successful question producing 100 points."""
    return round(sum(values) / (len(values) + 2), 4) if values else 0.


def build(snap, latest, evidence, pairs):
    subs = {key: sorted((sub for sub in values if sub.submit_time and sub.submit_time <= snap.now
            and sub.judgement not in ("PENDING", "UNKNOWN", "")),
            key=lambda sub: (sub.submit_time, sub.submission_id)) for key, values in snap.subs.items()}
    keys = [(sub.server_id, sub.submission_id) for values in subs.values() for sub in values]
    labels, run_results = defaultdict(list), defaultdict(list)
    if keys:
        # Hold identities for first submissions as well as weekly representatives;
        # evidence links must not cause a source query for every question.
        loaded_sources = list(snap.s.scalars(select(m.SourceSnapshot).where(
            tuple_(m.SourceSnapshot.server_id, m.SourceSnapshot.submission_id).in_(keys))))
        for lab in snap.s.scalars(select(m.SubmissionLabel).where(
                tuple_(m.SubmissionLabel.server_id, m.SubmissionLabel.submission_id).in_(keys),
                m.SubmissionLabel.is_current.is_(True), m.SubmissionLabel.confidence >= .5)):
            if lab.skill_code and course_of(lab.skill_code) != snap.course:
                continue
            if lab.error_code != "OT99":
                labels[lab.server_id, lab.submission_id].append(lab)
        # Two indexed queries, no per-problem round trips or output-content exposure.
        by_judge = {(j.server_id, j.judge_id): (j.server_id, j.submission_id)
                    for j in snap.s.scalars(select(m.Judge).where(
                        tuple_(m.Judge.server_id, m.Judge.submission_id).in_(keys), m.Judge.is_latest.is_(True)))}
        if by_judge:
            for sid, jid, passed in snap.s.execute(select(m.JudgeRun.server_id, m.JudgeRun.judge_id,
                    m.JudgeRun.passed).where(tuple_(m.JudgeRun.server_id, m.JudgeRun.judge_id).in_(list(by_judge)))):
                if passed is not None:
                    run_results[by_judge[sid, jid]].append(bool(passed))

    def tests(sub):
        if sub.judgement == "AC":
            return 1.
        results = run_results[sub.server_id, sub.submission_id]
        return sum(results) / len(results) if results else 0.

    def labs(sub):
        return labels[sub.server_id, sub.submission_id] if sub.judgement != "AC" else []

    dimensions = {key: {"id": key, "name": name, "records": [], "values": []}
                  for key, name in NAMES.items()}

    def add(name, key, sub, row, value, text, marks=(), related=None):
        record = evidence(key, sub, row)
        record.update(source="代码与评测记录", text=text,
                      lines=(source_text(snap.s, sub.server_id, sub.submission_id) or "").splitlines(),
                      mark=sorted({line for line in marks if line}))
        if related:
            record["related"] = related
        dimensions[name]["records"].append(record)
        dimensions[name]["values"].append(max(0., min(1., value)))

    # Same exact primary skill, rather than merely the same broad chapter.
    history = defaultdict(list)
    for key in sorted(subs, key=lambda k: (subs[k][0].submit_time, subs[k][0].submission_id) if subs[k]
                      else (snap.now, 0)):
        values = subs[key]
        if not values or key not in latest:
            continue
        sub, row = latest[key]
        code = source_text(snap.s, sub.server_id, sub.submission_id)
        if not code:
            continue  # A missing source is a synchronization gap, not a student's failure.
        first = values[0]
        current = labs(sub)
        errors = {lab.error_code for lab in current}
        mark = [lab.line for lab in current]
        described = "、".join(dict.fromkeys(error_name(c, student_facing=True) for c in sorted(errors)))
        outcome = "这份代码已通过题目评测" if sub.judgement == "AC" else (
            f"这份代码通过了 {sum(run_results[sub.server_id, sub.submission_id])} / "
            f"{len(run_results[sub.server_id, sub.submission_id])} 个测试点" if run_results[sub.server_id, sub.submission_id]
            else "这份代码尚未通过，暂未取得分测试点结果")
        rate = tests(sub)
        # A confirmed formatting-only fault can preserve task/algorithm credit.
        conceptual = .75 if errors and errors <= FORMAT else rate
        understanding_error = bool(errors & {"AL01", "AL06"})
        strategy_error = any(c in DESIGN or c in {"AL04", "AL05", "AL06"} or c.startswith("DA") for c in errors)
        add("understand", key, sub, row, min(conceptual, .25) if understanding_error else conceptual,
            outcome + (f"；已有代码诊断为{described}。" if described else "。")
            + ("本题要求：" + snap.info[key].brief if getattr(snap.info[key], "brief", "") else ""), mark)
        add("design", key, sub, row, min(conceptual, .25) if strategy_error else conceptual,
            outcome + (f"；核心处理相关诊断为{described}。" if strategy_error else "；目前没有已确认的核心策略错误。"), mark)
        add("implement", key, sub, row, (tests(first) + rate) / 2,
            f"本题有效提交 {len(values)} 次，首次" + ("通过" if first.judgement == "AC" else "未通过")
            + ("，目前已通过。" if sub.judgement == "AC" else "，目前尚未通过。"))
        prior_boundary = [lab for draft in values for lab in labs(draft) if lab.error_code in BOUNDARY]
        remaining = [lab for lab in current if lab.error_code in BOUNDARY]
        if remaining or prior_boundary:
            add("boundary", key, sub, row, 1. if sub.judgement == "AC" else .0,
                ("先前记录的边界错误在后续通过稿中已修复。" if sub.judgement == "AC" else
                 "本题已有边界错误记录，尚未通过评测确认修复。"),
                [lab.line for lab in remaining] if remaining else ())
        else:
            # AC alone is only limited evidence about boundaries, not a claim that
            # hidden tests cover all edge cases. WA is never labelled a boundary error.
            add("boundary", key, sub, row, .5 if sub.judgement == "AC" else 0.,
                outcome + "；没有独立的边界诊断记录，边界项仅记有限的评测支持。")
        failed = [draft for draft in values if draft.judgement != "AC"]
        if failed:
            first_bad = failed[0]
            gain = max(0., rate - tests(first_bad))
            add("debug", key, sub, row, 1. if sub.judgement == "AC" else gain,
                "本题出错后" + ("最终改到了通过稿。" if sub.judgement == "AC" else
                f"测试点通过比例提高了 {round(100 * gain)} 个百分点，尚未全部通过。"))
        skill = (snap.skills.get(key) or [None])[0]
        if skill:
            earlier = [(k, at) for k, at in history[skill] if at < first.submit_time]
            if earlier and source_text(snap.s, first.server_id, first.submission_id):
                previous, _ = earlier[-1]
                add("transfer", key, first, row, tests(first),
                    f"练过同类型的「{snap.info[previous].title}」后，本题首次提交"
                    + ("通过。" if first.judgement == "AC" else "尚未全部通过。")
                    + "这里只计不同题的后续首次表现。", related=snap.problem_view(previous))
            history[skill].append((key, first.submit_time))

    review = [bool(a.judge_correct) for a, _ in pairs if a.judged_has_bug is not None
              and a.judge_correct is not None and not a.skipped]
    for key, dimension in dimensions.items():
        values = dimension.pop("values")
        dimension.update(value=conservative_score(values), count=len(values), facts=[])
        if key == "transfer" and values and review:
            # Review may add up to five points but cannot replace actual OJ transfer.
            dimension["value"] = round(min(1., dimension["value"] + .05 * sum(review) / len(review)), 4)
            dimension["facts"] = [{"label": "复习首次判断正确（补充）", "n": sum(review), "d": len(review)}]
        dimension["state"] = ("表现较稳" if dimension["value"] >= .75 else
                              "继续巩固" if dimension["value"] >= .5 else "优先练习") if values else (
                              "尚未练习" if not any(subs.values()) else "待积累同类新题" if key == "transfer"
                              else "暂未发生改错" if key == "debug" else "源码待补齐")
    return list(dimensions.values())
