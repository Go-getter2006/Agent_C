"""C/C++ 作品的本地结构指标。规则结果可复算，不调用模型、不执行源码。"""
from collections import Counter
from functools import lru_cache
import re

from tree_sitter import Language, Parser
import tree_sitter_c
import tree_sitter_cpp

VERSION = "static-code-2"
LANGUAGES = {"C": Language(tree_sitter_c.language()), "C++": Language(tree_sitter_cpp.language())}
BRANCHES = {"if_statement", "for_statement", "while_statement", "do_statement", "switch_statement"}


def walk(root):
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.named_children))


def text(node):
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def ancestors(node):
    node = node.parent
    while node is not None:
        yield node
        node = node.parent


def metric(score, reason, lines=(), suggestion=""):
    return {"score": score, "level": round(3 * score) if score is not None else None,
            "confidence": 1.0 if score is not None else 0.0, "reason": reason,
            "next": suggestion, "lines": sorted(set(lines))}


def proportion(checks, bad, reason, suggestion):
    checked = set(checks)
    bad = set(bad) & checked
    if not checked:
        return metric(None, "这份代码没有可适用的检查项。")
    return metric(1 - len(bad) / len(checked), reason, bad or checked, suggestion if bad else "")


def complexity(nodes, root):
    """只推导固定次数与单调计数 for 循环；递归、while、未知调用保留未确定。"""
    calls = [text(n.child_by_field_name("function")) for n in nodes if n.type == "call_expression"]
    fixed_calls = {"printf", "scanf", "putchar", "getchar", "puts", "abs", "fabs", "sqrt", "pow"}
    unknown = set(calls) - fixed_calls
    if any(n.type in {"new_expression", "template_type", "qualified_identifier"} for n in nodes):
        unknown.add("C++库或动态存储")
    if any(n.type == "string_literal" and re.search(r"%[^%]*[s\[]", text(n)) for n in nodes):
        unknown.add("变长字符串输入输出")
    loops = [n for n in nodes if n.type in {"for_statement", "while_statement", "do_statement"}]
    unknown_loop = any(n.type != "for_statement" for n in loops)
    growth = {}
    indices = {}
    constants = {text(n.child_by_field_name("name")): text(n.child_by_field_name("value")).strip()
                 for n in nodes if n.type == "preproc_def" and text(n.child_by_field_name("value")).strip().isdigit()}
    loop_lines = [n.start_point.row + 1 for n in loops]
    for loop in loops:
        if loop.type != "for_statement":
            continue
        init = text(loop.child_by_field_name("initializer"))
        condition = text(loop.child_by_field_name("condition"))
        update = text(loop.child_by_field_name("update"))
        initial = re.fullmatch(r"\s*(?:(?:int|long|unsigned|size_t)\s+)*(\w+)\s*=\s*(\d+)\s*;?\s*", init)
        if not initial:
            unknown_loop = True
            continue
        variable, first = initial.groups()
        bound = re.fullmatch(rf"\s*{re.escape(variable)}\s*(?:<|<=)\s*(\w+)\s*", condition)
        linear = re.fullmatch(rf"\s*(?:{variable}\s*\+\+|\+\+\s*{variable}|{variable}\s*\+=\s*1)\s*", update)
        logarithmic = re.fullmatch(rf"\s*{variable}\s*\*=\s*(\d+)\s*", update)
        if not bound or not (linear or logarithmic and int(logarithmic[1]) > 1 and int(first) > 0):
            unknown_loop = True
            continue
        body = loop.child_by_field_name("body")
        changed = {text(n.child_by_field_name("left")) for n in walk(body) if n.type == "assignment_expression"}
        changed.update(text(n.child_by_field_name("argument")) for n in walk(body) if n.type == "update_expression")
        if changed & {variable, bound[1]}:
            unknown_loop = True
            continue
        limit = constants.get(bound[1], bound[1])
        for parent in ancestors(loop):
            if parent.id in indices and indices[parent.id][0] == limit:
                limit = indices[parent.id][1]
                break
        indices[loop.id] = (variable, limit)
        if limit.isdigit():
            growth[loop.id] = []
        elif any(a.type in BRANCHES and a.type != "for_statement" for a in ancestors(loop)):
            unknown_loop = True
        else:
            growth[loop.id] = [f"log({limit})" if logarithmic else limit]
    terms = []
    for loop in loops:
        if loop.id not in growth:
            continue
        chain = [loop, *(n for n in ancestors(loop) if n.type == "for_statement")]
        terms.append([factor for n in chain for factor in growth.get(n.id, [])])
    # Mixed independent bounds are kept symbolic; incomparable loop branches need a summed bound.
    maximal = [term for term in terms if not any(Counter(term) < Counter(other) for other in terms)]
    expressions = sorted({"*".join(sorted(term)) or "1" for term in maximal})
    if unknown or unknown_loop:
        time = {"value": None, "variable": "", "reason": "存在未知调用、递归或未能证明单调终止的循环，暂不推导时间复杂度。", "lines": loop_lines}
    else:
        expression = "+".join(expressions) if expressions else "1"
        time = {"value": f"O({expression})", "variable": "循环上界采用源码中的变量名；基本输入输出按单次标量操作计。",
                "reason": "顺序循环的工作量相加，嵌套循环的上界相乘；这是结构上界，固定容量数组不随输入增长。", "lines": loop_lines or [root.start_point.row + 1]}
    arrays = [n for n in nodes if n.type == "array_declarator"]
    sizes = [text(n.child_by_field_name("size")) for n in arrays]
    variable_sizes = [size for size in sizes if size and not size.isdigit() and size not in constants]
    if unknown or any(not re.fullmatch(r"[A-Za-z_]\w*", size) for size in variable_sizes):
        space = {"value": None, "variable": "", "reason": "动态分配、未知调用或复杂数组长度需要进一步分析。", "lines": []}
    elif variable_sizes:
        # Multiple dimensions must be multiplied, not mistaken for independent arrays.
        terms = []
        for array in arrays:
            if array.parent and array.parent.type == "array_declarator":
                continue
            sizes = [text(n.child_by_field_name("size")) for n in walk(array) if n.type == "array_declarator"]
            terms.append("*".join(size for size in sizes if size and not size.isdigit() and size not in constants) or "1")
        space = {"value": "O(" + "+".join(sorted(set(terms))) + ")", "variable": "源码中的变长数组维度",
                 "reason": "按自动存储数组的各维长度乘积计算空间上界。", "lines": [n.start_point.row + 1 for n in arrays]}
    else:
        space = {"value": "O(1)", "variable": "固定数量的标量与固定容量数组",
                 "reason": "可识别的局部存储大小固定，未发现递归或动态存储。", "lines": [n.start_point.row + 1 for n in arrays] or [1]}
    return time, space


@lru_cache(maxsize=512)
def analyze(code, language="C", result="UNKNOWN"):
    lang = "C++" if "++" in language else "C" if "c" in language.lower() else None
    names = ("layout", "naming", "constants", "control", "functions", "redundancy", "design", "efficiency", "understand", "test")
    empty = {key: metric(None, "这一维度需要相应的作答证据。") for key in names}
    unknown = {"value": None, "variable": "", "reason": "当前代码未能完成语法结构分析。", "lines": []}
    if lang is None or not code.strip():
        return {"metrics": empty, "time": unknown, "space": dict(unknown), "method": VERSION, "parseStatus": "unsupported"}
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    # The grammar rejects trailing horizontal whitespace after some include directives.
    # Normalize only that whitespace; source lines and executable tokens stay aligned.
    code = re.sub(r'(?m)^([ \t]*#[ \t]*include[ \t]*[<"][^\n>"]+[>"])[ \t]+$', r'\1', code)
    root = Parser(LANGUAGES[lang]).parse(code.encode("utf-8")).root_node
    if root.has_error:
        errors = [n.start_point.row + 1 for n in walk(root) if n.is_error or n.is_missing]
        return {"metrics": {key: metric(None, "语法树存在解析错误，本次保留评测事实，结构指标暂缺。", errors) for key in names},
                "time": unknown, "space": dict(unknown), "method": VERSION, "parseStatus": "syntax_error"}
    nodes = list(walk(root))
    source = code.splitlines()
    statements = [n for n in nodes if n.type.endswith("_statement") and n.type != "compound_statement" or n.type == "declaration"]
    indentation = []
    for node in statements:
        row = node.start_point.row
        prefix = source[row][:node.start_point.column]
        if prefix.strip():
            continue  # 同一行中的后续语句不是新的缩进机会。
        depth = sum(a.type == "compound_statement" for a in ancestors(node))
        if depth:
            indentation.append((row + 1, depth, len(prefix.expandtabs(4))))
    units = [width / depth for _, depth, width in indentation if width > 0]
    unit = Counter(units).most_common(1)[0][0] if units else 4
    bad = [line for line, depth, width in indentation if width != depth * unit]
    empty["layout"] = proportion([line for line, _, _ in indentation], bad,
        f"检查 {len(indentation)} 个语句起始行，{len(bad)} 行与本稿主要缩进宽度不一致。", "把标出的行与同层语句对齐。")

    declarations = [n for n in nodes if n.type in {"declaration", "parameter_declaration", "function_declarator", "field_declaration"}]
    identifiers = []
    for node in declarations:
        for candidate in node.children_by_field_name("declarator"):
            while candidate and candidate.type != "identifier":
                candidate = candidate.child_by_field_name("declarator")
            if candidate:
                identifiers.append((text(candidate), candidate.start_point.row + 1))
    conventions = ["snake" if "_" in name else "camel" for name, _ in identifiers if "_" in name or re.search(r"[a-z][A-Z]", name)]
    dominant = Counter(conventions).most_common(1)[0][0] if conventions else None
    bad = [line for name, line in identifiers if name.startswith("__") or re.match(r"_[A-Z]", name)
           or dominant == "snake" and re.search(r"[a-z][A-Z]", name) or dominant == "camel" and "_" in name and not name.isupper()]
    empty["naming"] = proportion([line for _, line in identifiers], bad,
        f"检查 {len(identifiers)} 个声明名称，{len(set(bad))} 行存在保留名或命名形式混用；合理的短变量名接受。", "统一名称形式，并避开实现保留的标识符。")

    literals = [n for n in nodes if n.type == "number_literal" and text(n) not in {"0", "1", "2"}
                and not any(a.type.startswith("preproc_") or a.type == "enumerator" or a.type == "declaration" and "const" in text(a).split() for a in ancestors(n))]
    counts = Counter(text(n) for n in literals)
    bad = [n.start_point.row + 1 for n in literals if counts[text(n)] >= 2]
    empty["constants"] = proportion([n.start_point.row + 1 for n in literals], bad,
        f"有 {sum(v for v in counts.values() if v >= 2)} 处重复使用的非常用数字字面量，可核对是否代表同一含义。", "同一含义的重复数字可以统一为有名称的常量。")

    controls = [n for n in nodes if n.type in BRANCHES]
    bad = [n.start_point.row + 1 for n in controls if sum(a.type in BRANCHES for a in ancestors(n)) >= 3]
    empty["control"] = proportion([n.start_point.row + 1 for n in controls], bad,
        f"有 {len(controls)} 个分支或循环，{len(set(bad))} 行处于四层及以上控制嵌套。", "检查深层嵌套能否用提前返回或提取子过程表达。")
    functions = [n for n in nodes if n.type == "function_definition"]
    bad = [n.start_point.row + 1 for n in functions if sum(c.type.endswith("_statement") and c.type != "compound_statement" for c in walk(n)) > 50]
    empty["functions"] = proportion([n.start_point.row + 1 for n in functions], bad,
        f"有 {len(functions)} 个函数，{len(bad)} 个包含超过 50 条执行语句；短程序采用 main 函数可以接受。", "检查较长函数是否可以按处理步骤拆出有名称的子过程。")
    # Identical fragments in separate branches can be necessary. Only consecutive
    # pure scalar assignments to the same target are a reproducible redundancy.
    checked, bad = [], []
    if not any(n.type == "type_qualifier" and text(n) == "volatile" for n in nodes):
        for block in (n for n in nodes if n.type == "compound_statement"):
            previous = None
            for statement in block.named_children:
                if statement.type == "comment":
                    continue
                assignment = next((n for n in statement.named_children if n.type == "assignment_expression"), None)
                target = assignment.child_by_field_name("left") if assignment else None
                pure = assignment is not None and target.type == "identifier" and assignment.child_by_field_name("operator").type == "="
                pure = pure and not any(n.type in {"call_expression", "update_expression", "pointer_expression", "subscript_expression"}
                                       for n in walk(assignment.child_by_field_name("right")))
                pure = pure and not any(n.type == "identifier" and text(n) == text(target)
                                       for n in walk(assignment.child_by_field_name("right")))
                fragment = re.sub(r"\s+", "", text(assignment)) if pure else None
                if fragment:
                    checked.append(statement.start_point.row + 1)
                    if fragment == previous:
                        bad.append(statement.start_point.row + 1)
                previous = fragment
    empty["redundancy"] = proportion(checked, bad,
        f"检查 {len(checked)} 个无调用的标量赋值，发现 {len(bad)} 处相邻重复赋值；不同分支的必要重复不扣分。",
        "相邻两次相同赋值可保留一次，检查是否遗漏了本应不同的处理。")
    time, space = complexity(nodes, root)
    return {"metrics": empty, "time": time, "space": space, "method": VERSION,
            "parseStatus": "parsed", "facts": {"functions": len(functions), "controls": len(controls), "statements": len(statements)}}
