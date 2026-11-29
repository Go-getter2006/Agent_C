"""Explicit demonstration data only. Never used to answer a real student request.

Legacy state-machine tests exercise binding, help levels and persistence, not model quality.
Tests of generation failures and validation use the real production path instead.
"""
from __future__ import annotations
import re
from app.chat.reply import HELP_ACTIONS, ctx_located, default_quote, _diagnosis_heading
from app.chat.context import Ctx
from app.chat.policy import Decision
from app.taxonomy import HELP_ORDER
from app.chat.validate import Draft
from app.chat import hints, teaching
from app.chat.text import definition_subject

BLANK = "______"
_ALL_FAILED = re.compile(r"全(?:部)?(?:错|失败|没过|没通过|未过|未通过)|都(?:错|失败|没过|没通过|未过|未通过)|一组都[没未]")


def example_for(ctx: Ctx) -> Draft | None:
    """卡住那一块的示例代码，3~8 行，不给整题。这里只覆盖最常见的几种；其余靠大模型，或退成讲清楚改法。"""
    n = ctx.names()
    var, arr, cnt, i = n["var"], n["arr"] or "a", n["n"] or "n", n["i"] or "i"
    if ctx.root_skill == "C06.03.02":
        direction = n["direction"] or "max"
        what, op = ("最大的", ">") if direction == "max" else ("最小的", "<")
        var = var or direction
        code = (f"{n['type']} {var} = {arr}[0];\n"
                f"for ({i} = 1; {i} < {cnt}; {i}++)\n"
                f"    if ({arr}[{i}] {op} {var}) {var} = {arr}[{i}];")
        return Draft(before=f"你已经把数据读进 `{arr}` 里了，接下来这样找{what}：", code=code, key_line=1,
                     after=f"`{var}` 先等于第一个数，再逐个比较。用它换掉你原来的那几行，输出的部分你自己接上。")
    if ctx.root_error in ("TY02", "IO02") and var:
        code = f"long long {var} = {n['init'] or 0};\nprintf(\"%lld\\n\", {var});"
        return Draft(before="结果会超出 `int` 的范围，要换成更大的类型，输出的写法也要跟着换：", code=code, key_line=1,
                     after="照这两行改你代码里对应的地方，中间的计算不用动。")
    if ctx.root_error == "TY01" and ctx.diag_line:
        m = re.search(r"([A-Za-z_]\w*)\s*/\s*([A-Za-z_]\w*)", ctx.lines[ctx.diag_line - 1])
        if m:
            code = f"double avg = (double){m.group(1)} / {m.group(2)};"
            return Draft(before="两个整数相除会丢掉小数。先把其中一个转成 double：", code=code, key_line=1,
                         after="照这个写法改你的那一行，变量名用你自己的。")
    return None

def template(ctx: Ctx, decision: Decision, flow: str, text: str = "", prior=None, prior_ref: str = "") -> Draft:
    """flow：policy 的 kind，或卡点流程里的具体一步（example / recall / blank / recalled / reveal_line / stubborn / explain）。"""
    hint = ctx.hint()
    quote = default_quote(ctx)
    names = ctx.names()

    if flow == "ack":
        return Draft(before="好，你先想。想到什么，或者卡住了，随时接着说。", actions=["hint", "tell"])
    if flow == "other":
        return Draft(before="这个我帮不上忙。学习上的问题可以接着问，比如哪道题卡住了、哪个概念没弄清。")
    if flow == "concept":
        if definition_subject(text) in ("函数", "C语言函数", "C 语言函数", "function"):
            return Draft(before="函数是一段有名字、用来完成特定任务的代码。调用时可以传入参数，函数可以返回结果。"
                                "例如，`int square(int x) { return x * x; }` 定义了求平方的函数，`square(3)` 得到 9。")
        for pattern, note in hints.CONCEPT_NOTES:
            if re.search(pattern, text):
                return Draft(before=note)
        return Draft(before="这是离线演示消息，用于展示会话流程。")
    if flow == "task":
        brief = ctx.problem.brief if ctx.problem else ""
        return Draft(before=(f"这题要做的是：{brief}。" if brief else "") +
                     "具体的输入输出格式以题面为准。哪一句没看懂，把那句话发过来。")
    if flow == "ask_which":
        if ctx.candidates:
            refs = "和".join(c.ref for c in ctx.candidates[:2])
            return Draft(before=f"你最近有 {len(ctx.candidates)} 道题没通过：{refs}，问的是哪一道？")
        if ctx.problem is not None and ctx.submission is None:
            return Draft(before="这道题你还没有提交过。先在 XDOJ 上交一次，或者把代码贴过来，我再帮你看。")
        if ctx.knowledge:
            return Draft(before="要结合作业题问的话，打开输入框上方的“结合当前题”，或者到“作业引导”里打开那道题；"
                                "也可以直接把代码贴过来。")
        return Draft(before="你问的是哪一道题？在题目列表里选一道，或者把代码贴过来。")
    if flow == "passed":
        return Draft(before="这道题你已经通过了。还有哪里想弄清楚，可以直接问。")
    if flow == "pending":
        return Draft(before="这次提交的详细结果还在取，稍等几秒再问一次。")
    if flow == "affirm":
        if "懂" in text or "明白" in text or "过了" in text or "会了" in text:
            return Draft(before="好。改完再交一次，有新的问题随时接着说。")
        return Draft(before="对，就是这个原因。你来改这一处，改完再交一次看看。")
    if flow == "diagnose":
        kinds, body, chart = teaching.first_hint(ctx)
        head = _diagnosis_heading(kinds)
        return Draft(before=head, after=body, flow_steps=chart, flow_gap=1 if chart else None, actions=HELP_ACTIONS)
    if flow == "diagnose_where":
        if quote and ctx.diag_confidence >= 0.5:
            return Draft(before=f"先核对高亮的第 {ctx.diag_line} 行及它前后的处理。", quote=quote,
                         after="用上一轮讨论的那类情况走一遍，看看从哪一步开始和预期不一致？", actions=HELP_ACTIONS)
        return Draft(before="目前还不能确定具体行号。用一个公开样例跟踪变量，先找值最早偏离预期的那一步。",
                     actions=HELP_ACTIONS)
    if flow == "locate":
        if ctx.situation:
            return Draft(before=f"我还不能确定问题出在哪。没过的是{ctx.situation}的情况，这种情况下你的程序打算怎么处理？",
                         actions=HELP_ACTIONS)
        return Draft(before="我还不能确定问题出在哪。没过的那一组和通过的有什么不同，你有想法吗？比如数据很少、很多，或者有负数。",
                     actions=HELP_ACTIONS)

    if flow == "help":
        level = decision.help_level
        if level == "H0":
            return Draft(before="看你这几行：" if quote else "", quote=quote, after=ctx.fill(hint.ask), actions=HELP_ACTIONS)
        if level == "H1":
            return Draft(before="看你这几行：" if quote and not ctx_located(ctx) else "",
                         quote=None if ctx_located(ctx) else quote, after=ctx.fill(hint.where), actions=HELP_ACTIONS)
        body = explain(ctx, hint, decision.reveal_level == "乙")
        if re.search(r"没关系|不影响|没问题|没事", text):
            body = "有关系。" + body
        return Draft(before="", quote=None if ctx_located(ctx) else quote, after=body, actions=HELP_ACTIONS)

    # ---- 卡点流程（5.6）
    if flow == "example":
        ex = example_for(ctx)
        if ex is not None:
            return ex
        body = explain(ctx, hint, True)
        tail = f"照这个思路改第 {ctx.diag_line} 行，改完再交一次。" if ctx.diag_line else "照这个思路改一下，改完再交一次。"
        return Draft(before="这一处我直接说。", quote=None if ctx_located(ctx) else quote, after=f"{body}{tail}")
    if flow == "recall":
        if prior_ref:
            return Draft(before=f"上次{prior_ref}你也卡在这里。还记得当时是怎么解决的吗？先说说思路。")
        return Draft(before="之前你也在这类地方卡过。还记得当时是怎么解决的吗？先说说思路。")
    if flow == "blank" and prior is not None and prior.given_code:
        lines = prior.given_code.split("\n")
        k = min(max(prior.key_line or 1, 1), len(lines))
        indent = lines[k - 1][:len(lines[k - 1]) - len(lines[k - 1].lstrip())]
        lines[k - 1] = indent + BLANK
        tail = "空着的那一行，换成这道题的变量该怎么写？"
        if names["arr"] and names["n"]:
            tail = f"这题的数组是 `{names['arr']}`、个数是 `{names['n']}`。" + tail
        return Draft(before="这是上次那段：", code="\n".join(lines), code_caption="上次给你的那段", code_is_old=True,
                     code_mark=[k], after=tail)
    if flow == "blank":  # 上次没有留下代码：直接讲原理
        return Draft(before="那我再讲一遍。", after=explain(ctx, hint, True))
    if flow == "recalled":
        return Draft(before="对，就是这个思路。你自己写写看，写完交一次。")
    if flow == "reveal_line" and prior is not None and prior.given_code:
        lines = prior.given_code.split("\n")
        k = min(max(prior.key_line or 1, 1), len(lines))
        return Draft(before="那一行是这样写的：", code=lines[k - 1].strip(), code_caption="上次给你的那段", code_is_old=True,
                     after="把变量名换成这道题的，写进你的代码里，再交一次。")
    if flow == "stubborn":
        ex = example_for(ctx)
        code = ex.code if ex is not None else (prior.given_code if prior is not None and prior.given_code else None)
        if code:
            return Draft(before="这个点已经卡过几次了，这次先看一个完整的小例子：", code=code, key_line=1,
                         after="试着用自己的话说说，这一处为什么要这样改。")
        return Draft(before="这个点已经卡过几次了。" + ctx.fill(hint.why), after="建议找老师当面讲一遍。")
    if flow == "explain":
        return Draft(before="先把上面那段照着写进你的代码里，交一次看看。哪一行没看懂，把那一行发给我。")
    return Draft(before="再把你的想法说具体一点，我接着帮你看。")

def all_failed_overview(ctx: Ctx, text: str) -> str:
    """固定回复只概括已取得的评测证据，不能从主要错误推断每一组都为什么失败。"""
    if not ctx.has_failure or not _ALL_FAILED.search(text):
        return ""
    rows = (ctx.evidence or {}).get("testCases", [])
    if not rows:
        return "目前还没有取到逐组评测明细，代码里的一个问题不足以解释所有组为什么失败。"
    if any(row.get("passed") is True for row in rows):
        return ""
    whitespace, content = 0, 0
    for row in rows:
        expected, actual = row.get("standardOutput"), row.get("programOutput")
        if (row.get("resultCode") != "WA" or expected is None or actual is None
                or row.get("base64") or row.get("outputTruncated") or expected == actual):
            continue
        if "".join(expected.split()) == "".join(actual.split()):
            whitespace += 1
        else:
            content += 1
    notes = []
    if whitespace:
        notes.append(f"有 {whitespace} 组的输出只差空格或换行。")
    if content:
        notes.append(f"{'另有' if notes else '有'} {content} 组的输出内容也有差异。")
    if whitespace + content < len(rows):
        notes.append("其余组的失败原因还需要更多评测细节才能确认。" if notes
                     else "目前还无法从评测细节确认各组失败的原因。")
    return "按目前能核对的记录，" + "".join(notes)

def explain(ctx: Ctx, hint: hints.Hint, with_example: bool) -> str:
    """讲原理：有结论句（so）时，例子代替原理句，再接结论；否则原理句后面跟例子。"""
    why, example, so = ctx.fill(hint.why), ctx.fill(hint.example), ctx.fill(hint.so)
    if so:
        return (example if (with_example and example) else why) + so
    return why + (example if with_example else "")


def produce(s, ctx, decision, flow, text, history, prior, prior_ref, kind, visible_titles,
            reflect=None, retro_hist=None, plan_text=None, compare=None, retro_focus=0):
    """可重复的演示数据与策略测试桩，不调用在线模型。"""
    if flow == "reflect":
        from app.chat.summary import reflect_template
        draft = Draft(before=reflect_template(reflect))
    elif flow in ("plan", "plan_step") and plan_text is not None:
        draft = Draft(before=plan_text)
    else:
        draft = template(ctx, decision, flow, text, prior, prior_ref)
        if flow in ("help", "locate", "diagnose", "example", "reveal_line", "explain"):
            overview = all_failed_overview(ctx, text)
            if overview:
                draft.before = "\n".join(part for part in (overview, draft.before) if part)
    return draft, "demo", {"ok": True, "problems": []}, 0
