"""后台题目任务的持久退避。只存输入指纹、状态和错误，不存提示词或密钥。"""
from __future__ import annotations

import datetime as dt
import json

from . import config, db
from .xdoj.store import get_state, set_state
from .xdoj.util import json_hash


def fingerprint(content: str, version: str) -> str:
    return json_hash([content, version, config.DEEPSEEK_BASE_URL, config.DEEPSEEK_MODEL, config.PROMPT_VERSION])


def _key(purpose: str, target: int) -> str:
    return f"llmjob:{purpose}:{target}"


def start(s, server: int, purpose: str, target: int, digest: str) -> bool:
    raw = get_state(s, server, _key(purpose, target))
    state = json.loads(raw) if raw else {}
    if state.get("fingerprint") == digest:
        if state.get("status") == "blocked":
            return False
        if state.get("nextTryAt") and db.now() < dt.datetime.fromisoformat(state["nextTryAt"]):
            return False
    else:
        state = {"fingerprint": digest, "attempts": 0}
    state.update(status="running", attempts=state["attempts"] + 1,
                 nextTryAt=(db.now() + dt.timedelta(minutes=10)).isoformat())
    set_state(s, server, _key(purpose, target), json.dumps(state, ensure_ascii=False))
    return True


def finish(s, server: int, purpose: str, target: int, error: str = "", *, permanent: bool = False) -> None:
    key = _key(purpose, target)
    state = json.loads(get_state(s, server, key))
    # 网络故障可重试，但同一输入最多三次；参数错误或参考解未通过验证，等输入/模型/版本改变。
    state.update(status=("blocked" if permanent or state["attempts"] >= 3 else "retry") if error else "done",
                 error=error[:250], nextTryAt=(db.now() + dt.timedelta(minutes=15 * 2 ** (state["attempts"] - 1))).isoformat() if error else None)
    set_state(s, server, key, json.dumps(state, ensure_ascii=False))
