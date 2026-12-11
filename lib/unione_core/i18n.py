"""界面文案本地化：简体中文（zh）与英文（en）。

约定：
* 代码里的文案直接写中文原文，``t("中文", name=值)`` 在中文环境原样返回（做 ``str.format`` 插值），
  在英文环境按 :mod:`unione_core.i18n_en` 的目录查英文；目录里没有的文案原样回落中文（不会报错）。
* 语言来源：
  - 控制服务：请求头 ``Accept-Language``，以 ``zh`` 开头 -> zh，其他 -> en，缺省 -> zh；
    由中间件写入 :data:`_LANG`（contextvar），后台线程用 :func:`use` 固定为“启动任务那次请求”的语言。
  - 命令行：``UNIONE_LANG`` > ``LC_ALL`` > ``LC_MESSAGES`` > ``LANG`` 的第一个非空值，以 zh 开头 -> zh，其他 -> en，
    全部为空 -> zh；由 :func:`init_from_env` 设为进程默认语言。
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from typing import Iterator, Mapping

ZH = "zh"
EN = "en"

_LANG: contextvars.ContextVar[str | None] = contextvars.ContextVar("unione_lang", default=None)
_DEFAULT = ZH   # 进程默认语言（命令行启动时按环境变量设置）


def normalize(value: str | None) -> str:
    """把任意语言标记规整为 ``zh`` 或 ``en``：以 zh 开头（忽略大小写）为 zh，空串/None 为 zh，其余为 en。"""
    text = (value or "").strip().lower()
    if not text or text.startswith("zh"):
        return ZH
    return EN


def lang_from_header(header: str | None) -> str:
    """由 ``Accept-Language`` 取语言：取第一个条目（逗号前、去掉 ``;q=``）；缺省/空 -> zh。"""
    first = (header or "").split(",")[0].split(";")[0].strip()
    return normalize(first)


def lang_from_env(env: Mapping[str, str] | None = None) -> str:
    """命令行语言：``UNIONE_LANG`` 为 zh/en 时直接用；否则 ``LC_ALL`` -> ``LC_MESSAGES`` -> ``LANG`` 第一个非空值；都空 -> zh。"""
    env = os.environ if env is None else env
    forced = (env.get("UNIONE_LANG") or "").strip().lower()
    if forced in (ZH, EN):
        return forced
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = (env.get(key) or "").strip()
        if value:
            return normalize(value)
    return ZH


def init_from_env(env: Mapping[str, str] | None = None) -> str:
    """把进程默认语言设为环境变量所指语言（命令行入口调用），返回该语言。"""
    global _DEFAULT
    _DEFAULT = lang_from_env(env)
    return _DEFAULT


def set_lang(lang: str | None) -> contextvars.Token:
    """设置当前上下文语言（中间件用），返回可交给 :func:`reset_lang` 的令牌。"""
    return _LANG.set(normalize(lang) if lang else None)


def reset_lang(token: contextvars.Token) -> None:
    """还原 :func:`set_lang` 之前的语言。"""
    _LANG.reset(token)


def current() -> str:
    """当前语言：上下文语言优先，其次进程默认语言。"""
    return _LANG.get() or _DEFAULT


@contextlib.contextmanager
def use(lang: str | None) -> Iterator[None]:
    """临时把当前上下文语言设为 ``lang``（后台线程用；``None`` 表示不改）。"""
    if lang is None:
        yield
        return
    token = set_lang(lang)
    try:
        yield
    finally:
        reset_lang(token)


def t(text: str, /, **params: object) -> str:
    """翻译一条文案并做 ``{name}`` 插值。

    Args:
        text: 中文原文（兼作目录键）。
        **params: 插值参数；没有参数时不调用 ``format``（文案里的花括号原样保留）。

    Returns:
        当前语言的文案；英文目录缺失时回落中文。
    """
    if current() == EN:
        from .i18n_en import EN_CATALOG
        text = EN_CATALOG.get(text, text)
    return text.format(**params) if params else text


def join_list(items: "list[str] | tuple[str, ...]") -> str:
    """把名字列表连成一句话里的并列项：中文用“、”，英文用“, ”。"""
    return ("、" if current() == ZH else ", ").join(items)


_PATTERNS: list | None = None


def _patterns() -> list:
    """把英文目录里带占位符的条目编译成（正则, 英文模板）列表（首次使用时构建）。"""
    global _PATTERNS
    if _PATTERNS is None:
        import re
        from .i18n_en import EN_CATALOG
        out = []
        for zh, en in EN_CATALOG.items():
            if "{" not in zh:
                continue
            pieces = re.split(r"\{(\w+)(?:![rsa])?(?::[^}]*)?\}", zh)
            names = pieces[1::2]
            body = "".join(re.escape(p) if i % 2 == 0 else "(.*?)" for i, p in enumerate(pieces))
            out.append((re.compile("^" + body + "$", re.S), names, en))
        out.sort(key=lambda item: -len(item[0].pattern))
        _PATTERNS = out
    return _PATTERNS


def localize(text: str) -> str:
    """把“已经渲染成中文”的文案（落盘/缓存里的原文）按当前语言翻译。

    英文环境：先精确查目录，再按带占位符条目的模板反向匹配（占位符里的值递归翻译）；
    都不命中（如上游原始报错）原样返回。中文环境原样返回。
    """
    if current() != EN or not text or not isinstance(text, str):
        return text
    from .i18n_en import EN_CATALOG
    if text in EN_CATALOG:
        return EN_CATALOG[text]
    for regex, names, en in _patterns():
        match = regex.match(text)
        if match:
            values = {name: localize(value) for name, value in zip(names, match.groups())}
            try:
                return en.format(**values)
            except (KeyError, IndexError, ValueError):
                return text
    return text
