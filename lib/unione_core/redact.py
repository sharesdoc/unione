"""Unified redaction for every host-side output (API errors, CLI text, logs, snippets).
One rule set, one function: replace known secret literals, ``sk-`` tokens,
``Bearer`` tokens, URLs (including ``user:pass@`` userinfo) and ``name=value``
secret pairs with ``***``, then optionally truncate. The container-side twin is
``compose/custom_callbacks.py::sanitize`` (it cannot import this package,
one copy of the same rules on each side); it applies exactly these rules plus a hostname/IP
rule; keep the two in step when changing either.
"""

from __future__ import annotations

import json
import re
from typing import Iterable

MASK = "***"
DEFAULT_LIMIT = 300 # characters kept after masking (err_msg)
MIN_LITERAL = 4      # shorter known literals are ignored: they would mask ordinary words

# Order matters: URLs go first so their userinfo/query secrets vanish as a whole.
_PATTERNS = (
    re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+"),                # any URL, incl. user:pass@host
    re.compile(r"(?i)bearer\s+\S+"),                                      # Authorization header values
    re.compile(r"sk-[A-Za-z0-9_\-]{4,}"),                                 # provider / access keys
    re.compile(r"(?i)(?:password|secret|token|key)=\S+"),                 # name=value secret pairs
)


def redact(text: object, secrets: Iterable[str] = (), limit: int | None = DEFAULT_LIMIT) -> str:
    """Return ``text`` with secrets masked and (optionally) truncated.

    Args:
        text: Any value; it is converted with ``str`` (never raises for odd objects
            whose ``__str__`` works; callers pass exceptions or plain text).
        secrets: Known secret literals (provider keys, master key, salt...) to mask
            first, longest first. Items that are not strings or shorter than
            :data:`MIN_LITERAL` characters are skipped.
        limit: Maximum length of the result; ``None`` keeps the whole text.

    Returns:
        A string safe to write to a state file, API error body, CLI output or log.
    """
    result = str(text)
    for literal in sorted({s for s in secrets if isinstance(s, str) and len(s) >= MIN_LITERAL},
                          key=len, reverse=True):
        result = result.replace(literal, MASK)
    for pattern in _PATTERNS:
        result = pattern.sub(MASK, result)
    return result if limit is None else result[:limit]


# ---------------------------------------------------------------------------
# 供应商报错摘要
# （需求第 4 条：先遮密钥令牌，再取 HTML 标题/JSON 报错字段，最后截到 200 字）
# ---------------------------------------------------------------------------

DETAIL_LIMIT = 200   # 报错摘要最终长度上限（字符）
_DETAIL_KEYS = ("message", "msg", "detail")      # JSON 里优先取的报错字段（error 对象内外都找）
_EXTRA_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]*"),            # JWT 形态
    re.compile(r"(?i)(?:x-api-key|api[_-]?key|authorization|access[_-]?token)\s*[:=]\s*\S+"),   # 头/字段写法
)
_TAG = re.compile(r"<[^>]*>")
_TITLE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_DROP_BLOCK = re.compile(r"(?is)<(script|style|head)\b.*?</\1\s*>")
_JSON_FIELD = re.compile(r'"(?:message|msg|detail)"\s*:\s*"((?:[^"\\]|\\.)*)')   # 截断/夹杂前缀的 JSON：直接抓字段值


def _mask_all(text: str, secrets: Iterable[str]) -> str:
    """已知密钥字面值 + 通用形态（sk-、Bearer、token=、URL、JWT、api-key 头）全部遮成 ``***``，不截断。"""
    result = redact(text, secrets, limit=None)
    for pattern in _EXTRA_PATTERNS:
        result = pattern.sub(MASK, result)
    return result


def _json_message(payload: object) -> str:
    """从解析后的 JSON 取报错文字：先看 ``error``（对象取 message/msg/detail，字符串直接用），再看顶层同名字段。"""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            return error
        for holder in (error, payload):
            if isinstance(holder, dict):
                for key in _DETAIL_KEYS:
                    value = holder.get(key)
                    if isinstance(value, str) and value.strip():
                        return value
    return ""


def summarize_error(text: object, secrets: Iterable[str] = (), limit: int = DETAIL_LIMIT) -> str:
    """把供应商的报错应答体整理成一行不含密钥的摘要（给不可用原因与通知显示）。

    处理顺序：先整体遮密钥 -> JSON 取 ``error.message`` / ``message`` / ``msg`` / ``detail``
    （取不出 JSON 时用正则抓这些字段的值，应付被截断的日志文字）-> HTML 去标签，优先 ``<title>``，否则取首段有效文字
    -> 压缩空白 -> 再遮一次 -> 截到 ``limit`` 个字符。

    Args:
        text: 应答体或日志里的 ``err_msg``；非字符串按空处理。
        secrets: 已知密钥字面值（所有供应商密钥、主密钥、访问密钥）。
        limit: 最大字符数，默认 200。

    Returns:
        摘要文字；没有可用内容时为空串。从不抛异常。
    """
    if not isinstance(text, str) or not text.strip():
        return ""
    try:
        body = _mask_all(text, secrets)
        picked = ""
        stripped = body.strip()
        if stripped[:1] in "{[":
            try:
                picked = _json_message(json.loads(stripped))
            except ValueError:
                picked = ""
        if not picked:
            match = _JSON_FIELD.search(body)
            if match:
                picked = match.group(1).replace('\\"', '"').replace("\\n", " ")
        if not picked and "<" in body:
            title = _TITLE.search(body)
            cleaned = _TAG.sub(" ", title.group(1)) if title and title.group(1).strip() else ""
            if not cleaned.strip():
                cleaned = _TAG.sub(" ", _DROP_BLOCK.sub(" ", body))
            picked = cleaned
        if not picked:
            picked = body
        picked = re.sub(r"\s+", " ", _TAG.sub(" ", picked) if "<" in picked else picked).strip()
        return _mask_all(picked, secrets)[:limit]
    except Exception:  # noqa: BLE001 - 摘要只是辅助信息，任何意外都不能影响探测与状态写入
        return ""
