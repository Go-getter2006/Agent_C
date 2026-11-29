"""Optional display annotations. The reply body is ordinary model text, never a required JSON document."""
from __future__ import annotations

import json
import re

_ANNOTATION = re.compile(r"<!--\s*agent\s*:?\s*(\{.*?\})\s*-->", re.S)
_BODY = ("before", "reply", "analysis", "after", "code")
GUIDANCE = """直接用自然的 Markdown 回答，正文不要包装成 JSON。段落分开，列表每项另起一行，代码使用代码围栏。
需要源码引用、流程图或教材定位时，可以在正文后附加一条可选的展示标记：<!-- agent:{...} -->。
quote={from:起始行,to:结束行,mark:[关键行]} 引用当前稿；quotes=[{attempt:提交次数,from:起始行,to:结束行,mark:[关键行]}] 引用给定的历史稿。
逻辑流程可用 issues:[问题类型]、steps:[节点文字]、gap:关键节点下标。标记只描述展示位置，不代替解释。
不需要标记时只写正文。按问题需要解释和举例；学生说“不知道”“为什么”也是正常追问，应承接前文继续说明。"""


def payload(raw: str, field: str = "before") -> dict:
    """Read optional annotations and legacy envelopes without rejecting or rewriting any model answer."""
    text = raw.strip()
    framed = re.fullmatch(r"```json\s*\n(.*?)\n```", text, re.S | re.I)
    try:
        value = json.loads(framed[1] if framed else text)
    except (ValueError, TypeError):
        value = None
    if isinstance(value, dict) and any(key in value for key in (*_BODY, "textbookSearch")):
        return value
    metadata = {}
    def extract(match):
        try:
            item = json.loads(match[1])
        except ValueError:
            return match[0]
        if not isinstance(item, dict):
            return match[0]
        metadata.update({key: val for key, val in item.items() if key not in _BODY})
        return ""
    body = _ANNOTATION.sub(extract, text).strip()
    return {**metadata, field: body}


def body(raw: str, field: str = "reply") -> str:
    data = payload(raw, field)
    selected = data.get(field)
    if isinstance(selected, str) and selected.strip():
        return selected.strip()
    parts = [data.get(key) for key in ("before", "after")]
    return "\n\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip()) or raw.strip()
