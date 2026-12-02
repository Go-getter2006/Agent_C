"""余额不足后共享等待状态，定期用免费余额接口确认恢复。"""
import hashlib
import threading
import time

import httpx

from . import config

_lock = threading.Lock()
_cache = {}
CHECK_SECONDS = 60


def _key():
    return "llm_quota:" + hashlib.sha256((config.DEEPSEEK_BASE_URL + "\0" + config.DEEPSEEK_API_KEY).encode()).hexdigest()[:32]


def mark_exhausted():
    if not config.OFFICIAL_DEEPSEEK or not config.DEEPSEEK_API_KEY:
        return
    with _lock:
        key = _key()
        _cache[key] = (True, time.monotonic() + CHECK_SECONDS)


def ensure_available():
    from .llm import LLMUnavailable

    if not config.OFFICIAL_DEEPSEEK or not config.DEEPSEEK_API_KEY:
        return
    with _lock:
        key = _key()
        blocked, retry = _cache.get(key, (False, 0))
        if not blocked:
            return
        if time.monotonic() >= retry:
            # 只检查服务是否恢复。网络故障时保留最后一次已确认的余额不足状态。
            try:
                response = httpx.get(config.DEEPSEEK_BASE_URL.rstrip("/") + "/user/balance",
                    headers={"Authorization": "Bearer " + config.DEEPSEEK_API_KEY}, timeout=10)
                if response.status_code == 200 and response.json().get("is_available") is True:
                    blocked = False
            except (httpx.HTTPError, ValueError):
                pass
            _cache[key] = (blocked, time.monotonic() + CHECK_SECONDS)
        if blocked:
            error = LLMUnavailable("大模型额度不足，等待余额恢复")
            error.status, error.suppressed = 402, True
            raise error
