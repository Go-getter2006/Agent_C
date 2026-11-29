"""文本小工具：识别贴的代码、取变量名、选引用的代码行、数字数。"""
from __future__ import annotations

import re

C_WORDS = {
    "int", "long", "short", "char", "float", "double", "unsigned", "signed", "void", "const", "static",
    "if", "else", "for", "while", "do", "switch", "case", "default", "break", "continue", "return",
    "struct", "typedef", "sizeof", "enum", "union", "main", "printf", "scanf", "getchar", "putchar",
    "gets", "puts", "fgets", "strlen", "strcmp", "strcpy", "strcat", "sqrt", "pow", "fabs", "abs",
    "malloc", "free", "NULL", "EOF", "include", "define", "stdio", "stdlib", "string", "math", "h",
    "true", "false", "bool", "max", "min", "i", "j", "k", "n", "m",
}

_CODE_LINE = re.compile(
    r"(;\s*$|^\s*#\s*include|\{\s*$|^\s*\}|^\s*(int|long|double|float|char|void)\s+\w+|"
    r"\b(printf|scanf)\s*\(|^\s*(for|while|if)\s*\()")
_IDENT = re.compile(r"[A-Za-z_]\w*")
_DECL = re.compile(
    r"\b(?:unsigned\s+|signed\s+|const\s+|static\s+)*(?:long\s+long|long|int|short|double|float|char)\b([^;(){}]*);")
EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF\U0000FE0F\U0000200D]")


_DEFINITION_QUESTION = re.compile(
    r"(?:请问[，,\s]*)?(?:(?:什么[是叫]|啥[是叫])\s*(?P<after>.+?)|"
    r"(?P<before>.+?)\s*是(?:什么|啥)(?:意思)?)[呢呀啊吗嘛\s]*[？?。！!]*"
)
_FOLLOWUP = re.compile(r"^(?:那|那么|那要是|这时|还是|也要|可以不|还有呢|再解释)")
_SHORT_FOLLOWUP = re.compile(r"(?:怎么(?:用|写|调用)|如何(?:用|使用|调用)|有(?:什么|啥)用|"
                             r"(?:能|可以)举个例子(?:吗|么)?)[呢呀啊\s]*[？?。！!]*")


def definition_subject(text: str) -> str:
    """提取定义问句的主题，例如「函数是啥」的「函数」。"""
    match = _DEFINITION_QUESTION.fullmatch(text.strip())
    if not match:
        return ""
    return (match["after"] or match["before"]).strip(" `「」‘’“”")


def previous_question_for_followup(text: str, history: list[tuple[str, str]]) -> str:
    text = text.strip()
    if not (_FOLLOWUP.search(text) or _SHORT_FOLLOWUP.fullmatch(text)):
        return ""
    return next((question for role, question in reversed(history) if role == "student"
                 and not _SHORT_FOLLOWUP.fullmatch(question.strip())), "")


def split_message(text: str) -> tuple[str, str]:
    """把消息分成“说的话”和“贴的代码”。三个反引号围起来的、或连续几行像 C 代码的，算代码。"""
    text = (text or "").replace("\r\n", "\n").strip()
    fenced = re.findall(r"```(?:c|C|cpp)?\n?([\s\S]*?)```", text)
    if fenced:
        prose = re.sub(r"```(?:c|C|cpp)?\n?[\s\S]*?```", "\n", text).strip()
        return prose, "\n".join(part.strip("\n") for part in fenced).strip("\n")
    lines = text.split("\n")
    flags = [bool(_CODE_LINE.search(line)) for line in lines]
    if sum(flags) < 2:
        return text, ""
    first = flags.index(True)
    last = len(flags) - 1 - flags[::-1].index(True)
    code = "\n".join(lines[first:last + 1]).strip("\n")
    prose = "\n".join(lines[:first] + lines[last + 1:]).strip()
    return prose, code


def identifiers(source: str) -> set[str]:
    return set(_IDENT.findall(re.sub(r'"(\\.|[^"\\])*"', '""', source or "")))


def declared_vars(source: str) -> list[dict]:
    """声明的变量：名字、是不是数组、所在行。只做粗略的识别，够给模板取变量名用。"""
    out, seen = [], set()
    for line_no, line in enumerate((source or "").split("\n"), start=1):
        for match in _DECL.finditer(line):
            for part in match.group(1).split(","):
                part = re.sub(r"=.*$", "", part).strip()
                m = re.match(r"\**\s*([A-Za-z_]\w*)\s*(\[)?", part)
                if m and m.group(1) not in seen:
                    seen.add(m.group(1))
                    out.append({"name": m.group(1), "array": bool(m.group(2)), "line": line_no})
    return out


def line_assignment(line: str) -> tuple[str, str] | None:
    """这一行给哪个变量赋了什么初值，如 `int max = 0;` → ("max", "0")。"""
    m = re.search(r"([A-Za-z_]\w*)\s*=\s*([^;,=][^;,]*)", line or "")
    return (m.group(1), m.group(2).strip()) if m else None


def quote_range(lines: list[str], a: int, b: int, hi: int = 8) -> tuple[int, int]:
    """短引用补充上下文；模型选择的合法连续范围完整保留，不用行数拒绝整条答复。"""
    if not (1 <= a <= b <= len(lines)):
        raise ValueError("引用范围不在源代码内")
    hi = max(hi, b - a + 1)
    start, end = a, b
    for _ in range(2):
        if start > 1 and end - start + 1 < hi:
            start -= 1
        if end < len(lines) and end - start + 1 < hi:
            end += 1
    target = min(len(lines), hi, 5)
    while end - start + 1 < target:
        if start > 1:
            start -= 1
        elif end < len(lines):
            end += 1
        else:
            break
    return start, end


def dedent(lines: list[str]) -> list[str]:
    """去掉这几行共同的缩进，展开制表符。"""
    lines = [line.expandtabs(4).rstrip() for line in lines]
    indents = [len(line) - len(line.lstrip()) for line in lines if line.strip()]
    cut = min(indents) if indents else 0
    return [line[cut:] if line.strip() else "" for line in lines]


def visible_chars(text: str) -> int:
    """算回复长度：不计空白和反引号。"""
    return len(re.sub(r"[\s`]", "", text or ""))


def code_line_count(code: str | None) -> int:
    return len([line for line in (code or "").split("\n") if line.strip()])


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()
