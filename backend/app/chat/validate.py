"""答复展示数据。教学内容不做程序验收；_leaks 仅供结构化流程资料使用。"""
from __future__ import annotations

from dataclasses import dataclass, field

from .text import squash


@dataclass
class Draft:
    """一条回复的草稿：前一段话、引用他自己的代码、示例代码、后一段话。"""

    before: str = ""
    quote: tuple[int, int, list[int]] | None = None  # 引用最近一次提交的第几行到第几行，标出哪几行
    submission_quotes: list[dict] = field(default_factory=list)  # 回看时由对应版本的源码构建
    code: str | None = None                          # 新写的示例代码
    code_caption: str = "示例"
    code_is_old: bool = False                        # 是以前给过的那段（不算新写的代码）
    code_mark: list[int] = field(default_factory=list)
    after: str = ""
    key_line: int | None = None                      # 示例代码里最关键的一行
    actions: list[str] = field(default_factory=list)
    flow_steps: list[str] = field(default_factory=list)
    flow_gap: int | None = None
    textbook_refs: list[dict] = field(default_factory=list)
    textbook_skip_reason: str = ""

    def text(self) -> str:
        return f"{self.before}\n{self.after}".strip()



def _leaks(text: str, testcases: list[dict]) -> bool:
    """回复里有没有出现测试点的原始输入、标准输出或程序在测试点上的输出。"""
    hay = squash(text)
    for t in testcases:
        for key in ("standardInput", "standardOutput", "programOutput"):
            raw = t.get(key)
            if not raw:
                continue
            whole = squash(raw)
            if len(whole.split()) >= 2 and len(whole) >= 3 and whole in hay:
                return True
            if key != "standardInput" and len(whole) >= 4 and whole in hay:
                return True
            for line in raw.splitlines():
                line = squash(line)
                if len(line.split()) >= 2 and len(line) >= 3 and line in hay:
                    return True
    return False
