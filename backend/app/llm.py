"""大模型网关（DeepSeek，OpenAI 兼容接口）。

统一做这几件事：结构化输出、程序校验、重试、提示词带版本号、记录耗时和费用。
发给大模型的内容不带学号和姓名；源码里的姓名学号先去掉（strip_identity）。
没有配置 key 时 available() 为假；教学答疑报告真实错误，不返回固定教学答复。
"""
from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from contextvars import ContextVar
from typing import Callable, TypeVar

import httpx

from . import config, db, pdftext
from . import models as m

log = logging.getLogger("llm")
T = TypeVar("T")

# 测试时可以换成假的后端：fn(messages, json_mode, max_tokens, temperature) -> (text, tokens_in, tokens_out)
_backend: Callable | None = None
last_model: ContextVar[str] = ContextVar("last_successful_llm_model", default="")
last_attempts: ContextVar[int] = ContextVar("last_llm_attempts", default=0)
# 调大模型之前先做的事（后台任务用 db.releasing 设：先把已经写的提交，不拿着 SQLite 的写锁等大模型）
before_call: ContextVar[Callable[[], None] | None] = ContextVar("llm_before_call", default=None)


class LLMUnavailable(RuntimeError):
    """没有配置大模型，或者调用、校验反复失败。调用方报告真实状态，不能用固定教学内容冒充有效回复。"""

    invalid = False   # True：连上了、但输出反复不合格（换个时间再问多半还是不合格）；False：没配置、没连上
    status: int | None = None

    def student_message(self) -> str:
        if self.status == 402:
            return "答疑服务额度不足，请联系管理员。"
        if self.status in (400, 401, 403, 404, 422) or not available():
            return "答疑服务配置异常，请联系管理员。"
        if self.status == 429:
            return "答疑服务请求过多，请稍后再试。"
        if self.invalid:
            return "答疑服务未能生成有效回复，请重新发送。"
        return "暂时未能取得答疑服务的回复，请稍后再试。"


def set_backend(fn: Callable | None) -> None:
    global _backend
    _backend = fn


def available() -> bool:
    return _backend is not None or bool(config.DEEPSEEK_API_KEY)


def _http_backend(messages, json_mode: bool, max_tokens: int | None, temperature: float, *, model: str | None = None,
                  non_thinking: bool = False, schema: dict | None = None):
    from . import provider_quota
    provider_quota.ensure_available()
    payload = {"model": model or config.DEEPSEEK_MODEL, "messages": messages, "temperature": temperature,
               "stream": False}
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    base_url = config.DEEPSEEK_BASE_URL
    if schema is not None:
        payload["tools"] = [{"type": "function", "function": {"name": "record_json", "description": "提交分析的结构化结果",
                            "parameters": schema, "strict": True}}]
        payload["tool_choice"] = {"type": "function", "function": {"name": "record_json"}}
        if config.OFFICIAL_DEEPSEEK:
            base_url = "https://api.deepseek.com/beta"
    elif json_mode:
        payload["response_format"] = {"type": "json_object"}
    if non_thinking and config.OFFICIAL_DEEPSEEK and payload["model"] == config.DEEPSEEK_FLASH:
        payload["thinking"] = {"type": "disabled"}
    resp = httpx.post(
        f"{base_url}/chat/completions", json=payload, timeout=60,
        headers={"Authorization": f"Bearer {config.DEEPSEEK_API_KEY}"})
    if resp.status_code == 402:
        provider_quota.mark_exhausted()
    if resp.status_code != 200:
        # 只保存结构化的错误类型/参数名，不保存可能复述提示词、源码或凭证的原始报错正文。
        try:
            detail = resp.json().get("error") or {}
        except (ValueError, AttributeError):
            detail = {}
        fields = []
        if isinstance(detail, dict):
            for key in ("type", "code", "param"):
                value = str(detail.get(key) or "")
                if re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,80}", value):
                    fields.append(f"{key}={value}")
        err = LLMUnavailable(f"大模型接口返回 {resp.status_code}" + ("（" + ", ".join(fields) + "）" if fields else ""))
        err.status = resp.status_code
        raise err
    data = resp.json()
    usage = data.get("usage") or {}
    choice = data["choices"][0]
    message = choice["message"]
    content = message.get("content") or ""
    if schema is not None:
        calls = message.get("tool_calls") or []
        content = calls[0].get("function", {}).get("arguments", "") if len(calls) == 1 and calls[0].get("function", {}).get("name") == "record_json" else ""
    return (content, int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)), choice.get("finish_reason"))


_pending: list[dict] = []
_pending_lock = threading.Lock()
_CHAT_PURPOSES = frozenset({"reply", "reflect_reply", "retro_reply", "retro_compare",
                            "knowledge_reply", "knowledge_search", "reply_probe", "plan_guide",
                            "summary_compare", "quiz_recap", "proactive_reply"})


def _record(prompt_id: str, ok: bool, attempts: int, started: float, tin: int, tout: int, error: str = "",
            model: str | None = None) -> None:
    """先记在内存里，由调用方在自己的事务里写库（flush_records），避免另开连接和正在进行的事务互相等待。"""
    cost = (tin * config.LLM_PRICE_IN + tout * config.LLM_PRICE_OUT) / 1_000_000
    with _pending_lock:
        _pending.append(dict(
            ts=db.now(), prompt_id=prompt_id,
            prompt_version=config.CHAT_PROMPT_VERSION if prompt_id in _CHAT_PURPOSES else config.PROMPT_VERSION,
            model=model or config.DEEPSEEK_MODEL,
            ok=ok, attempts=attempts, duration_ms=int((time.monotonic() - started) * 1000),
            tokens_in=tin, tokens_out=tout, cost_yuan=round(cost, 6), error=error[:250]))


def flush_records(s) -> int:
    """把还没落库的调用记录写进当前事务。"""
    with _pending_lock:
        rows, _pending[:] = list(_pending), []
    for row in rows:
        s.add(m.LlmCall(**row))
    return len(rows)


def call_text(prompt_id: str, system: str, user: str, *, max_tokens: int | None = None,
              images: list[tuple[str, bytes]] | None = None, document: str = "",
              pages: list[tuple[int, bytes]] | None = None, non_thinking: bool = True) -> str:
    """One ordinary completion: no response_format, schema, content validator or automatic rewrite."""
    if not available():
        raise LLMUnavailable("没有配置大模型")
    last_attempts.set(1)
    if (hook := before_call.get()) is not None:
        hook()
    attachments = images or [(f"公开题面第 {n} 页", png) for n, png in pages or []]
    model = config.DEEPSEEK_MODEL
    content = document + "\n\n" + user if document else user
    if attachments and config.DEEPSEEK_VISION_MODEL.lower() not in ("", "off"):
        model = config.DEEPSEEK_VISION_MODEL
        content = [{"type": "text", "text": document or user}]
        for label, png in attachments:
            content.extend([{"type": "text", "text": label}, {"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(png).decode("ascii"), "detail": "high"}}])
        if document:
            content.append({"type": "text", "text": user})
    elif attachments:
        system += "\n本次未附可用题图，不能推测图案。"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": content}]
    started, tin, tout = time.monotonic(), 0, 0
    try:
        if _backend:
            text, tin, tout = _backend(messages, False, max_tokens, 0.0)
        else:
            text, tin, tout, _ = _http_backend(messages, False, max_tokens, 0.0, model=model, non_thinking=non_thinking)
        if not isinstance(text, str) or not text.strip():
            raise LLMUnavailable("模型没有返回正文")
    except Exception as exc:
        error = exc if isinstance(exc, LLMUnavailable) else LLMUnavailable(type(exc).__name__)
        if not getattr(error, "suppressed", False):
            _record(prompt_id, False, 1, started, tin, tout, str(error), model=model)
        else:
            last_attempts.set(0)
        raise error from None
    _record(prompt_id, True, 1, started, tin, tout, model=model)
    last_model.set(model)
    return text.strip()


def call_json(prompt_id: str, system: str, user: str, validate: Callable[[dict], T],
              retries: int = 1, max_tokens: int | None = 800, *, pages: list[tuple[int, bytes]] | None = None,
              text_fallback: bool = True, images: list[tuple[str, bytes]] | None = None,
              document: str = "", non_thinking: bool = True, temperature: float = 0.0, schema: dict | None = None,
              content_field: str | None = None) -> T:
    """结构化调用；content_field 允许对话直接展示模型原文。max_tokens=None 使用服务端默认值。"""
    if not available():
        raise LLMUnavailable("没有配置大模型")
    if "json" not in system.lower():
        system += "\n只输出一个 JSON 对象，不要输出别的内容。"
    attachments = images or [(f"公开题面第 {n} 页（图文按原位置，精确输出以评测记录为准）", png) for n, png in pages or []]
    if attachments and config.DEEPSEEK_VISION_MODEL.lower() not in ("", "off"):
        parts = [{"type": "text", "text": document or user}]
        for label, png in attachments:
            data = base64.b64encode(png).decode("ascii")
            parts.extend([{"type": "text", "text": label},
                          {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}", "detail": "high"}}])
        if document:
            parts.append({"type": "text", "text": user})
        try:
            return _json_request(prompt_id, system, parts, validate, retries, max_tokens, config.DEEPSEEK_VISION_MODEL,
                                 non_thinking, temperature, schema, content_field)
        except LLMUnavailable as exc:
            if not text_fallback or exc.status in (401, 402, 403, 429):
                raise
    if attachments:
        system += "\n本次没有附上可用的题面图片。只根据文字和已有评测证据回答，不能推测图案。"
    if document:
        user = document + "\n\n" + user
    return _json_request(prompt_id, system, user, validate, retries, max_tokens, config.DEEPSEEK_MODEL,
                         non_thinking, temperature, schema, content_field)


_JSON_FENCE = re.compile(r"\A```(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n[ \t]*```\Z", re.IGNORECASE)


def _decode_flat_fields(body: str, fields: set[str]) -> dict:
    """Read literal complete key/value pairs; tolerate only misplaced top-level closing delimiters."""
    if not body.startswith("{") or not body.rstrip().endswith("}"):
        raise ValueError("结构化结果没有完整边界")
    decoder, result, pos = json.JSONDecoder(), {}, 1
    while pos < len(body):
        while pos < len(body) and body[pos] in " \t\r\n,}]":
            pos += 1
        if pos == len(body):
            break
        if body[pos] != '"':
            raise ValueError("结构化结果中有额外对象或非字段内容")
        key, end = decoder.raw_decode(body, pos)
        if key in result:
            raise ValueError("结构化字段重复")
        pos = end
        while pos < len(body) and body[pos].isspace():
            pos += 1
        if pos == len(body) or body[pos] != ":":
            raise ValueError("结构化字段缺少分隔符")
        pos += 1
        while pos < len(body) and body[pos].isspace():
            pos += 1
        try:
            value, end = decoder.raw_decode(body, pos)
        except json.JSONDecodeError:
            break  # Never invent an incomplete value; validated prior fields can be retained.
        if key in fields and isinstance(value, dict):
            raise ValueError("扁平结果不能包含嵌套对象")
        pos = end
        while pos < len(body) and body[pos].isspace():
            pos += 1
        if pos < len(body) and body[pos] not in ",}]":
            break  # Includes unescaped quotes inside text; do not adopt that field.
        if key in fields:
            result[key] = value
    if not result:
        raise ValueError("没有完整的结构化字段")
    return result


def decode_json_object(text: str, *, allow_extra_closers: bool = False, flat_fields: set[str] | None = None) -> tuple[dict, str]:
    """Only tolerate closing delimiters after an already complete object, never repair its contents."""
    text = text.strip()
    match = _JSON_FENCE.fullmatch(text)
    body = match[1] if match else text
    note = ""
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        if not allow_extra_closers:
            raise
        if flat_fields is not None:
            data = _decode_flat_fields(body, flat_fields)
            note = "结构化结果顶层封闭符不匹配，仅保留完整字段值"
        else:
            data, end = json.JSONDecoder().raw_decode(body)
            suffix = body[end:].strip()
            if not suffix or any(char not in "}] \t\r\n" for char in suffix):
                raise ValueError("完整JSON对象后还有其他内容")
            note = "结构化结果尾部有多余结束符，已按完整对象边界读取"
    if not isinstance(data, dict):
        raise ValueError("输出不是 JSON 对象")
    return data, note


def _json_request(prompt_id, system, user, validate, retries, max_tokens, model, non_thinking=False, temperature=0.0, schema=None,
                  content_field=None):
    last_attempts.set(0)
    hook = before_call.get()
    if hook is not None:
        hook()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    if schema is not None:
        messages[0]["content"] += "\n通过record_json提交上述JSON对象，不另发文字消息。"
    started, tin, tout, last, invalid = time.monotonic(), 0, 0, "", False
    for attempt in range(1, retries + 2):
        last_attempts.set(attempt)
        try:
            finish_reason = None
            if _backend:
                text, a, b = _backend(messages, True, max_tokens, temperature)
            else:
                text, a, b, finish_reason = _http_backend(messages, True, max_tokens, temperature, model=model,
                                                          non_thinking=non_thinking, schema=schema)
            tin, tout = tin + a, tout + b
            text = text.strip()
            try:
                properties = schema.get("properties", {}) if schema else {}
                flat_fields = set(properties) if len(properties) > 1 and all(v.get("type") != "object" for v in properties.values()) else None
                data, framing_note = decode_json_object(text, allow_extra_closers=schema is not None and finish_reason != "length",
                                                      flat_fields=flat_fields)
            except json.JSONDecodeError as exc:
                if finish_reason == "length":
                    raise ValueError("达到模型输出或上下文上限，JSON 未完整返回") from exc
                if not text:
                    raise ValueError("模型没有返回正文") from exc
                if content_field and not text.startswith(("{", "[", '"', "```json")):
                    # 对话接口可展示模型直接返回的原文；不编造、不补写，不另调模型修格式。
                    data, framing_note = {content_field: text}, "模型直接返回正文"
                else:
                    raise ValueError("模型正文不是有效 JSON") from exc
            if framing_note:
                last = (last + "；" if last else "") + framing_note
            result = validate(data)
            _record(prompt_id, True, attempt, started, tin, tout, last, model=model)
            last_model.set(model)
            return result
        except ValueError as exc:
            prefix = "模型响应格式异常" if content_field else "校验不通过"
            last, invalid = f"{prefix}：{exc}", True
            messages = messages[:2] + [{"role": "user", "content": f"上一次的输出不合格（{exc}）。请严格按要求重新输出。"}]
        except LLMUnavailable as exc:
            if getattr(exc, "suppressed", False):
                last_attempts.set(attempt - 1)
                raise
            if exc.status is None or exc.status < 500 or attempt > retries or isinstance(user, list):
                _record(prompt_id, False, attempt, started, tin, tout, str(exc), model=model)
                raise
            last, invalid = str(exc), False
            time.sleep(0.5 * attempt)
        except Exception as exc:  # 网络、接口错误
            last, invalid = f"{type(exc).__name__}", False
            if isinstance(user, list):
                break  # 视觉接口不可用，本次仍可用普通模型分析代码与评测证据
            time.sleep(0.5 * attempt)
    _record(prompt_id, False, attempt, started, tin, tout, last, model=model)
    err = LLMUnavailable(last)
    err.invalid = invalid
    raise err


def evidence_for_model(evidence: dict, user_id: str = "", name: str = "") -> dict:
    """保留诊断所需的题面和评测证据，姓名、学号等身份字段不进入模型上下文。源码由调用方单独编号。"""
    fields = ("testcaseId", "runId", "result", "resultCode", "passed", "runTimeMs", "memoryKb",
              "standardInput", "standardOutput", "programOutput", "outputTruncated", "firstDiffLine", "base64")
    return {
        "problemText": pdftext.for_llm(strip_identity(evidence.get("problemText") or "", user_id, name)),
        "judgement": evidence.get("judgement"),
        "judgementCode": evidence.get("judgementCode"),
        "compileOutput": strip_identity(evidence.get("compileOutput") or "", user_id, name),
        "testCases": [{**{key: row[key] for key in fields if key in row},
                       "standardInputAvailable": row.get("standardInput") is not None,
                       "standardOutputAvailable": row.get("standardOutput") is not None,
                       "programOutputAvailable": row.get("programOutput") is not None}
                      for row in evidence.get("testCases", [])],
    }


def failed_cases(evidence: dict, user_id: str = "", name: str = "", limit: int = 3, chars: int = 400) -> list[dict]:
    """没通过的测试点（只给大模型分析用，回复里不能出现）：结果、输入、期望输出、他的输出；过长的截断。"""
    def cut(v):
        return v if not isinstance(v, str) or len(v) <= chars else v[:chars] + f"…（共 {len(v)} 字）"

    rows = [t for t in evidence_for_model(evidence, user_id, name)["testCases"] if t.get("passed") is False][:limit]
    keys = ("result", "standardInput", "standardOutput", "programOutput", "firstDiffLine", "outputTruncated")
    return [{k: cut(row[k]) for k in keys if k in row} for row in rows]


def numbered(source: str, user_id: str = "", name: str = "", limit: int = 80) -> str:
    """带行号的源码（去掉学号姓名），最多 limit 行。"""
    lines = strip_identity(source or "", user_id, name).replace("\r\n", "\n").split("\n")
    out = "\n".join(f"{i + 1:>3}| {x}" for i, x in enumerate(lines[:limit]))
    return out + (f"\n（后面还有 {len(lines) - limit} 行）" if len(lines) > limit else "")


# ------------------------------------------------------------ 去掉身份信息
_COMMENT_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/")
_IDENTITY_HINT = re.compile(r"\d{6,}|姓名|学号|班级|作者|name|author|student|@", re.I)


def strip_identity(text: str, user_id: str = "", name: str = "") -> str:
    """发给大模型之前：去掉学号、姓名；注释里像是身份信息的整条去掉。"""
    if not text:
        return text

    def clean_comment(match: re.Match) -> str:
        body = match.group(0)
        if _IDENTITY_HINT.search(body) or (name and name in body) or (user_id and user_id in body):
            return ("/*" + "\n" * body.count("\n") + "*/" if "\n" in body else "/* */") if body.startswith("/*") else "//"
        return body

    out = _COMMENT_RE.sub(clean_comment, text)
    for secret in (user_id, name):
        if secret and len(secret) >= 2:
            out = out.replace(secret, "某同学")
    return out
