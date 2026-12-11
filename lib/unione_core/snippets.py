"""Access-key management (generate / validate / mask / reveal) and client config snippets.

Scope (core library only; no HTTP, no CLI shell, no copy feedback):

* value rules: ``sk-`` + 40 lowercase hex for generated keys; manual keys must start
  with ``sk-`` and have at least 16 characters, otherwise a concrete reason is given;
* masking: same length as the original, every character becomes ``*`` except the last 4
  (a value of 4 or fewer characters is masked completely);
* saving: validation -> :func:`unione_core.keys.rotate` (new alias -> switch ->
  delete old). Nothing is changed while the gateway is not ready (``GatewayUnavailable``);
* snippets for Claude Code / Codex / OpenCode, masked by default; the self-check refuses
  to return text that contains the gateway master key or any provider key .

Secret hygiene: no function here logs or raises with a key value. Functions that return
the plain key (:func:`reveal`, ``snippets(..., reveal=True)``) are for the CLI and for
 only; their callers must send ``Cache-Control: no-store`` and never log.
"""

from __future__ import annotations

from .i18n import localize, t

import json
import os
import re
import secrets as _secrets
from datetime import datetime

from . import keys, models, secrets, store
from .litellm_client import MASTER_KEY_VAR, LiteLLMClient, read_env_value

KEY_PREFIX = "sk-"
MIN_LENGTH = 16
# 允许字符集：可打印 ASCII（0x21-0x7e），去掉双引号、单引号、反斜杠、反引号；空白与控制字符天然排除。
_SAFE_KEY = re.compile(r"[!#-&(-\[\]-_a-~]+")
VISIBLE_TAIL = 4

# Tier service names. Index 0/1/2 = max/mid/min.
TIER_MAX, TIER_MID, TIER_MIN = models.SERVICE_NAMES[1], models.SERVICE_NAMES[2], models.SERVICE_NAMES[3]
CLIENTS = ("claude_code", "codex", "opencode")


class SnippetLeakError(RuntimeError):
    """A generated snippet would contain the master key or a provider key .

    The message never includes the offending value.
    """


# ------------------------------------------------------------------ value rules

def generate_value() -> str:
    """Return a fresh access key ``sk-`` + 40 hex (``^sk-[0-9a-f]{40}$``).

    Uses the OS secure random source (``secrets.token_hex(20)`` = 40 hex digits).
    """
    return KEY_PREFIX + _secrets.token_hex(20)


def validate_value(value: object) -> str:
    """Check a manually entered access key and explain why it is rejected.

    Args:
        value: The candidate key.

    Returns:
        The key unchanged when valid.

    Raises:
        models.ValidationError: Not a string, missing the ``sk-`` prefix or shorter than
            16 characters. The message states the reason and never echoes the value.
    """
    if not isinstance(value, str):
        raise models.ValidationError(t("访问密钥必须是字符串"))
    if not value.startswith(KEY_PREFIX):
        raise models.ValidationError(t("访问密钥必须以 sk- 开头"))
    if len(value) < MIN_LENGTH:
        raise models.ValidationError(t("访问密钥长度不少于 {MIN_LENGTH} 位", MIN_LENGTH=MIN_LENGTH))
    # 密钥会被原样拼进
    # Codex TOML、JSON 与 HTTP 头，引号/反斜杠/换行/空白/控制字符都可能破坏或注入片段，一律拒绝。
    if not _SAFE_KEY.fullmatch(value):
        raise models.ValidationError(t("访问密钥只能包含可打印的英文字符，不得含空格、引号、反斜杠、反引号或控制字符"))
    return value


def mask(value: str | None) -> str | None:
    """Mask a secret: same length, ``*`` everywhere except the last 4 characters.

    A value of 4 or fewer characters is masked completely (nothing to reveal safely).
    Depends only on the length and the last 4 characters. Also used for
    provider keys .

    Args:
        value: The plain secret, or ``None``/empty when not set.

    Returns:
        The masked text; ``None`` when ``value`` is ``None`` or empty.
    """
    if not value:
        return None
    if len(value) <= VISIBLE_TAIL:
        return "*" * len(value)
    return "*" * (len(value) - VISIBLE_TAIL) + value[-VISIBLE_TAIL:]


# ------------------------------------------------------------------ key management

def _access(home: str | os.PathLike[str] | None) -> dict:
    """Return the stored ``access`` object (empty dict before the first key)."""
    return secrets.get("access", {}, home=home) or {}


def show(home: str | os.PathLike[str] | None = None) -> dict:
    """Masked view for the access page.

    Returns:
        ``{"key_masked": str | None, "updated_at": str | None}``; both ``None`` before
        the first key exists. Never contains the plain key.
    """
    access = _access(home)
    return {"key_masked": mask(access.get("value")), "updated_at": access.get("updated_at")}


def reveal(home: str | os.PathLike[str] | None = None) -> dict:
    """Plain view (``unione key``): contains the real key.

    The caller must send ``no-store`` and must not log the result.

    Returns:
        ``{"key": str | None, "updated_at": str | None}``.
    """
    access = _access(home)
    return {"key": access.get("value"), "updated_at": access.get("updated_at")}


def _reserved_values(home: str | os.PathLike[str] | None) -> list[str]:
    """Collect secrets that must never be used as, or appear next to, the access key.

    Returns the gateway master key (``gateway/.env``) and every provider key.
    Used for redaction and the snippet self-check; no longer to reject a manual access key
.
    """
    root = store.home_path(home)
    values = [item.get("api_key") for item in secrets.get("providers", {}, home=root).values()]
    master = read_env_value(root / "gateway" / ".env", MASTER_KEY_VAR)
    if master:
        values.append(master)
    return [v for v in values if isinstance(v, str) and v]


def _save(value: str, home: str | os.PathLike[str] | None, client: LiteLLMClient | None,
          now: datetime | None) -> dict:
    """Shared tail of :func:`generate` and :func:`set_key`: rotate, view.

    不再拒绝与网关主密钥/供应商密钥相同的访问密钥（由使用者自担风险）；
    只保留格式校验（见 :func:`validate_value`，在 :func:`set_key` 里先做）。
    """
    result = keys.rotate(value, home=home, client=client, now=now)
    return {"key_masked": mask(value), "updated_at": result["updated_at"], "key_alias": result["key_alias"],
            "previous_deleted": result["previous_deleted"], "unchanged": result["unchanged"]}


def generate(home: str | os.PathLike[str] | None = None, client: LiteLLMClient | None = None,
             now: datetime | None = None) -> dict:
    """Create and install a new random access key (also the very first one).

    Args:
        home: UniOne data root.
        client: Optional gateway client (tests); default built from ``gateway/.env``.
        now: Optional clock (tests).

    Returns:
        ``{"key_masked", "updated_at", "key_alias", "previous_deleted", "unchanged"}``;
        the plain key is read with :func:`reveal`.

    Raises:
        GatewayUnavailable: The gateway is not ready; nothing was changed.
        LiteLLMError / store.ConflictError: see :func:`unione_core.keys.rotate`.
    """
    return _save(generate_value(), home, client, now)


def set_key(value: str, home: str | os.PathLike[str] | None = None, client: LiteLLMClient | None = None,
            now: datetime | None = None) -> dict:
    """Install a manually entered access key.

    Raises:
        models.ValidationError: Bad format (reason in the message). Checked before the gateway
            is contacted. 值与主密钥/供应商密钥相同不再拒绝。
        GatewayUnavailable: The gateway is not ready; nothing was changed.

    Returns:
        Same shape as :func:`generate`.
    """
    validate_value(value)
    return _save(value, home, client, now)


# ------------------------------------------------------------------ snippets

def _urls(home: str | os.PathLike[str] | None) -> tuple[str, str]:
    """Return (Anthropic base URL, OpenAI base URL) from the saved port."""
    port = store.read(home)["settings"]["port"]
    base = f"http://127.0.0.1:{port}"
    return base, base + "/v1"


# 配置键名全部对照官方文档核实（2026-12-11 抓取），出处：
#   Claude Code  https://code.claude.com/docs/en/env-vars 与 /model-config、/settings
#     ANTHROPIC_MODEL；ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU}_MODEL；CLAUDE_CODE_SUBAGENT_MODEL；
#     CLAUDE_CODE_MAX_OUTPUT_TOKENS；CLAUDE_CODE_MAX_CONTEXT_TOKENS（网关/自定义模型 ID 的上下文窗口，
#     model-config“Correct the window for a gateway or custom model ID”）；
#     CLAUDE_AUTOCOMPACT_PCT_OVERRIDE（1-100，自动压缩触发百分比）；DISABLE_AUTO_COMPACT（=1 关闭自动压缩）。
#     settings.json 是严格 JSON，不支持注释（settings 页：“a // comment ... is a syntax error”）。
#   Codex  https://developers.openai.com/codex/config-reference（现址 learn.chatgpt.com/docs/config-file/config-reference）
#     model、model_provider、model_context_window、model_auto_compact_token_limit；
#     [model_providers.<id>]：name、base_url、wire_api（仅支持 "responses"）、env_key、experimental_bearer_token、
#     request_max_retries（默认 4）、stream_idle_timeout_ms（默认 300000）。
#     未发现 model_max_output_tokens：无官方键，页面标为“不支持”，片段里不写。
#   OpenCode  https://opencode.ai/docs/config/ 与 https://opencode.ai/config.json（JSON Schema）
#     （2026-12-11 实测 opencode.ai/config.json 与 /docs/providers、/docs/agents、/docs/config）：
#     schema 中 provider / agent / permission 等已标 "deprecated": true，现行键为 providers / agents；
#     providers.<id>.{name, env, package, settings{baseURL, apiKey}, models}（providers 文档的 acme 示例用
#     package="@opencode/ai/providers/openai-compatible"，baseURL 放 settings 内；apiKey 放 settings.apiKey，见 config 文档 Variables 节）；
#     models.<m>.{name, limit{context,input,output}}（新 schema 的 limit 各项均可选；片段仍保守地只在 context 与 output 都有值时写）；
#     顶层 model="provider/model"；agents.<id>.model（内置 general 子代理同名覆盖，见 /docs/agents）；
#     compaction.{auto,buffer}（buffer 为 "15%" 这样的百分比字符串或整数）。
#     旧键（provider/options.baseURL/agent.general）在当前 schema 里仍被接受但已弃用；旧版 OpenCode 则不认新键。
# 无官方键的项（须在页面显示为“不支持”）：见 UNSUPPORTED。
UNSUPPORTED: dict[str, list[dict[str, str]]] = {
    "claude_code": [],
    "codex": [{"name": "最大输出长度", "reason": "Codex 官方配置参考里没有对应的配置键（model_max_output_tokens 并不存在），无法通过 config.toml 设置"}],
    "opencode": [],
}
# 页面说明（settings.json 不能写注释，说明放页面；其余两种文件的注释写在片段里，页面再给一份概要）。
NOTES: dict[str, list[str]] = {
    "claude_code": [
        "settings.json 是严格 JSON，不能写注释，所以说明都放在这里。",
        "默认模型 = ANTHROPIC_MODEL；子代理模型 = CLAUDE_CODE_SUBAGENT_MODEL；三个 ANTHROPIC_DEFAULT_*_MODEL 把 opus/sonnet/haiku 别名对应到 UniOne 的三档服务。",
        "上下文总大小 = CLAUDE_CODE_MAX_CONTEXT_TOKENS（Claude Code 不认识 unione-* 这类名字，必须自己告诉它窗口大小）；最大输出 = CLAUDE_CODE_MAX_OUTPUT_TOKENS，超过模型上限会被压到上限。",
        "压缩时机 = CLAUDE_AUTOCOMPACT_PCT_OVERRIDE（1-100，用到窗口的百分之几时自动压缩，越小越早压缩）；关闭自动压缩 = DISABLE_AUTO_COMPACT=1（仍可手动 /compact）。",
        "留空表示“自动”：上下文与最大输出取 UniOne 里相关服务全部成员模型的最小值，没有数据就不写该项。",
    ],
    "codex": [
        "config.toml 支持 # 注释，片段里已写了中文说明。",
        "wire_api 目前官方只支持 responses，所以 Codex 必须走 OpenAI 地址的 /v1/responses。",
        "上下文窗口 = model_context_window；压缩触发 = model_auto_compact_token_limit（累计达到该 token 数就压缩，留空由 Codex 按模型默认处理）。",
    ],
    "opencode": [
        "OpenCode 支持 JSONC（带注释的 JSON）：请把片段保存为 opencode.jsonc。",
        "本片段按 OpenCode 当前配置格式书写（providers / settings / agents；旧的 provider / agent 已被官方标为弃用）。若你的 OpenCode 版本较旧不认新键，请先升级。",
        "每个模型的 limit.context / limit.output 同时有值才会写入。",
        "压缩：compaction.auto 控制是否自动压缩；compaction.buffer 为窗口中预留的百分比。",
        "子代理模型写在 agents.general.model；留空则不写，子代理沿用主模型。",
    ],
}


def _prefs(home: str | os.PathLike[str] | None) -> tuple[dict, dict]:
    """读取已保存配置，返回 (config, 片段自定义项)。"""
    config = store.read(home)
    return config, config["snippet"]


def _limit(config: dict, services: list[str], field: str) -> int | None:
    """若干大模型服务的全部成员里，某参数（context_tokens/max_output_tokens）的最小正整数；全无则 None。

    默认值“取所选路由下模型的最小值”，与 口径一致。
    """
    by_id = {m["id"]: m for m in config["models"]}
    found = []
    for service in services:
        for model_id in config["routes"].get(service, []):
            value = by_id.get(model_id, {}).get("params", {}).get(field)
            if type(value) is int and value > 0:
                found.append(value)
    return min(found) if found else None


def _auto_first(manual: int | None, auto: int | None) -> int | None:
    """最大输出：能由模型参数算出就用算出的值，算不出（无值）才用手工填写的值。

    用户要求“最大输出根据所选模型自动计算，除非没有该参数、无值或无法计算，
    才允许手动填写”。因此自动值优先于已保存的手工值（手工值保留在配置里，模型参数缺失时自动回退使用）。
    """
    return auto if auto is not None else manual


def effective(home: str | os.PathLike[str] | None = None) -> dict:
    """把“自动（None）”展开成实际生效值，供片段生成与页面占位提示共用。

    Returns:
        ``{"claude_code": {...}, "codex": {...}, "opencode": {...}}``，键同 ``models.SNIPPET_FIELDS``；
        仍为 None 表示没有可推导的值，片段里不写该项。
    """
    config, prefs = _prefs(home)
    cc, cx, oc = prefs["claude_code"], prefs["codex"], prefs["opencode"]
    all_services = [TIER_MAX, TIER_MID, TIER_MIN]
    cc_model = cc["model"] or TIER_MID
    cc_sub = cc["subagent_model"] or TIER_MID
    cc_scope = list({cc_model, cc_sub, *all_services})
    cx_model = cx["model"] or TIER_MID
    oc_model = oc["model"] or TIER_MID
    return {
        "claude_code": {"model": cc_model, "subagent_model": cc_sub,
                        "context_tokens": cc["context_tokens"] or _limit(config, cc_scope, "context_tokens"),
                        "max_output_tokens": _auto_first(cc["max_output_tokens"], _limit(config, cc_scope, "max_output_tokens")),
                        "compact_pct": cc["compact_pct"], "auto_compact": cc["auto_compact"]},
        "codex": {"model": cx_model,
                  "context_tokens": cx["context_tokens"] or _limit(config, [cx_model], "context_tokens"),
                  "compact_token_limit": cx["compact_token_limit"]},
        "opencode": {"model": oc_model, "subagent_model": oc["subagent_model"],
                     "context_tokens": oc["context_tokens"],
                     # 按所选默认模型与子代理模型对应服务的成员自动计算
                     "max_output_tokens": _auto_first(oc["max_output_tokens"], _limit(
                         config, list({oc_model, oc["subagent_model"] or oc_model}), "max_output_tokens")),
                     "compact_auto": oc["compact_auto"], "compact_buffer_pct": oc["compact_buffer_pct"]},
    }


def view(home: str | os.PathLike[str] | None = None) -> dict:
    """接入页“自定义项”所需：已保存值、自动展开后的生效值、不支持项与页面说明（不含任何密钥）。"""
    _config, prefs = _prefs(home)
    eff = effective(home)
    # 告诉页面哪些“最大输出”已由模型参数自动算出（此时输入框只读、不允许手填）。
    config, _ = _prefs(home)
    cc, oc = prefs["claude_code"], prefs["opencode"]
    cc_scope = list({cc["model"] or TIER_MID, cc["subagent_model"] or TIER_MID, TIER_MAX, TIER_MID, TIER_MIN})
    oc_model = oc["model"] or TIER_MID
    computed = {
        "claude_code": {"max_output_tokens": _limit(config, cc_scope, "max_output_tokens") is not None},
        "opencode": {"max_output_tokens": _limit(config, list({oc_model, oc["subagent_model"] or oc_model}),
                                                 "max_output_tokens") is not None},
        "codex": {},
    }
    return {"prefs": prefs, "effective": eff, "computed": computed, "unsupported": {tool: [{k: localize(v) for k, v in item.items()} for item in items] for tool, items in UNSUPPORTED.items()},
            "notes": {tool: [localize(note) for note in notes] for tool, notes in NOTES.items()}}


def mutate_prefs(patch: dict):
    """返回 store.update 用的变更函数：把 ``patch``（按工具分组的部分字段）合并进 ``config.snippet`` 并整体校验。

    Args:
        patch: ``{"claude_code": {"model": "unione-max", ...}, ...}``；字段为 None 表示恢复“自动”。

    Raises:
        models.ValidationError: 未知工具/字段或取值不合法（在 store 事务内抛出，不落盘；信息不含取值）。
    """
    def mutate(config: dict) -> None:
        merged = {client: dict(fields) for client, fields in config["snippet"].items()}
        for client, fields in patch.items():
            if client not in models.SNIPPET_FIELDS or not isinstance(fields, dict):
                raise models.ValidationError("snippet client is unsupported")
            unknown = set(fields) - set(models.SNIPPET_FIELDS[client])
            if unknown:
                raise models.ValidationError(f"snippet.{client} contains an unsupported field")
            merged[client].update(fields)
        models.validate_snippet_prefs(merged)
        config["snippet"] = merged
    return mutate


def _num(value: int | None) -> str | None:
    """数值转环境变量字符串；None 保持 None（表示不写）。"""
    return None if value is None else str(value)


def _claude_code(anthropic_url: str, key_text: str, eff: dict) -> str:
    """Claude Code ``settings.json``：地址、令牌、默认模型、子代理模型、三档别名、上下文/输出/压缩。

    JSON 不能写注释，说明见 :data:`NOTES`（页面展示）。值为 None 的项不写。
    """
    env = {
        "ANTHROPIC_BASE_URL": anthropic_url,
        "ANTHROPIC_AUTH_TOKEN": key_text,
        "ANTHROPIC_MODEL": eff["model"],
        "ANTHROPIC_DEFAULT_OPUS_MODEL": TIER_MAX,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": TIER_MID,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": TIER_MIN,
        "CLAUDE_CODE_SUBAGENT_MODEL": eff["subagent_model"],
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": _num(eff["context_tokens"]),
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": _num(eff["max_output_tokens"]),
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": _num(eff["compact_pct"]),
        "DISABLE_AUTO_COMPACT": None if eff["auto_compact"] else "1",
    }
    return json.dumps({"env": {k: v for k, v in env.items() if v is not None}}, ensure_ascii=False, indent=2)


def _codex(openai_url: str, key_text: str, eff: dict) -> str:
    """Codex ``config.toml``：provider 指向 ``/v1``（Responses），带模型、上下文、压缩设置；``#`` 中文注释。

    所有插入的值只有：服务名（白名单）、整数、地址与密钥（密钥字符集已在 validate_value 限制）。
    """
    lines = [
        t("# UniOne 的 Codex 配置片段：保存到 ~/.codex/config.toml（与已有内容合并，勿重复键）。"),
        t("model_provider = \"unione\"  # 使用下面定义的 UniOne 供应商"),
        t("model = \"{model}\"  # 大模型服务名：{TIER_MAX}（最强）/ {TIER_MID} / {TIER_MIN}（最快）/ unione（全部）", model=eff['model'], TIER_MAX=TIER_MAX, TIER_MID=TIER_MID, TIER_MIN=TIER_MIN),
    ]
    if eff["context_tokens"] is not None:
        lines += [t("# 模型上下文窗口（token 数），默认取该服务全部成员里最小的上下文上限"),
                  f'model_context_window = {eff["context_tokens"]}']
    if eff["compact_token_limit"] is not None:
        lines += [t("# 对话累计达到该 token 数就自动压缩历史"),
                  f'model_auto_compact_token_limit = {eff["compact_token_limit"]}']
    else:
        lines += [t("# model_auto_compact_token_limit = 0  # 自动压缩的 token 阈值；不写则由 Codex 按模型默认处理")]
    lines += [
        t("# 注意：Codex 没有“最大输出长度”配置项，此处无法设置。"),
        "",
        "[model_providers.unione]",
        'name = "UniOne"',
        t("base_url = \"{openai_url}\"  # OpenAI 地址（带 /v1）", openai_url=openai_url),
        t("wire_api = \"responses\"  # Codex 目前只支持 responses 协议"),
        t("experimental_bearer_token = \"{key_text}\"  # 访问密钥（官方不推荐明文，可改用 env_key 读环境变量）", key_text=key_text),
        t("# request_max_retries = 4  # 请求失败重试次数，默认 4"),
        t("# stream_idle_timeout_ms = 300000  # 流式响应空闲超时（毫秒），默认 300000"),
        "",
    ]
    return "\n".join(lines)


def _opencode(openai_url: str, key_text: str, eff: dict) -> str:
    """OpenCode ``opencode.jsonc``（JSONC，支持 ``//`` 注释；保存时文件名用 opencode.jsonc）。

    改用当前 schema（providers/package/settings/agents，旧键已弃用，出处见上方 OpenCode 注释）。
    每个服务一个模型条目；``limit.context`` 与 ``limit.output`` 同时有值才写（保守处理）。
    子代理模型、压缩缓冲仅在用户设置时写入。所有值同样只来自白名单/整数/地址/密钥，用 json.dumps 转义。
    """
    q = lambda text: json.dumps(text, ensure_ascii=False) # noqa:
    names = [TIER_MAX, TIER_MID, TIER_MIN]
    for extra in (eff["model"], eff["subagent_model"]):
        if extra and extra not in names:
            names.append(extra)
    limit = None
    if eff["context_tokens"] is not None and eff["max_output_tokens"] is not None:
        limit = f'"limit": {{"context": {eff["context_tokens"]}, "output": {eff["max_output_tokens"]}}}'
    lines = [
        "{",
        t("  // UniOne 的 OpenCode 配置片段：保存为 opencode.jsonc（OpenCode 支持带注释的 JSONC）。"),
        '  "$schema": "https://opencode.ai/config.json",',
        t("  // 供应商：OpenAI 兼容协议，地址带 /v1（Chat Completions 与 Responses 均可）"),
        '  "providers": {',
        '    "unione": {',
        '      "package": "@opencode/ai/providers/openai-compatible",',
        '      "name": "UniOne",',
        '      "settings": {',
        f'        "baseURL": {q(openai_url)},',
        t("        \"apiKey\": {key_text}  // 访问密钥", key_text=q(key_text)),
        "      },",
        t("      // 可选模型；limit.context=上下文窗口，limit.output=最大输出（token 数），未设置则不写"),
        '      "models": {',
    ]
    for index, name in enumerate(names):
        tail = "," if index < len(names) - 1 else ""
        body = f'{{"name": {q(name)}' + (f", {limit}" if limit else "") + "}"
        lines.append(f"        {q(name)}: {body}{tail}")
    lines += ["      }", "    }", "  },", t("  // 默认模型，格式 供应商/模型"),
              f'  "model": {q("unione/" + eff["model"])},']
    lines += [t("  // 自动压缩：auto 开关；buffer 为窗口里预留的百分比（较新版本才支持）"),
              '  "compaction": {', f'    "auto": {"true" if eff["compact_auto"] else "false"}' +
              ("," if eff["compact_buffer_pct"] is not None else "")]
    if eff["compact_buffer_pct"] is not None:
        lines.append(f'    "buffer": {q(str(eff["compact_buffer_pct"]) + "%")}')
    lines.append("  }" + ("," if eff["subagent_model"] else ""))
    if eff["subagent_model"]:
        lines += [t("  // 子代理（general）使用的模型"), '  "agents": {', f'    "general": {{"model": {q("unione/" + eff["subagent_model"])}}}', "  }"]
    lines += ["}", ""]
    return "\n".join(lines)


def snippets(home: str | os.PathLike[str] | None = None, reveal: bool = False) -> dict:
    """Build the three client snippets, already filled with address, key and service names.

    Args:
        home: UniOne data root.
        reveal: ``False`` (default) puts the masked key into the text; ``True`` puts the
            real access key in (only; response must be ``no-store``).

    Returns:
        ``{"claude_code": str, "codex": str, "opencode": str}``; an empty dict when no
        access key exists yet.

    Raises:
        SnippetLeakError: The self-check found the master key or a provider key in a
            snippet ; nothing is returned.

    + 自检保留，但与当前访问密钥同值的主密钥/供应商密钥
    不算泄露对象，故访问密钥被使用者设成同值时 ``reveal=True`` 也正常返回；其它敏感值混入仍抛错。
    """
    value = _access(home).get("value")
    if not value:
        return {}
    anthropic_url, openai_url = _urls(home)
    key_text = value if reveal else mask(value)
    eff = effective(home)  # 用户自定义项（持久化）+ 自动推导
    result = {"claude_code": _claude_code(anthropic_url, key_text, eff["claude_code"]),
              "codex": _codex(openai_url, key_text, eff["codex"]),
              "opencode": _opencode(openai_url, key_text, eff["opencode"])}
    # （“相不相同用户自己决定”）：与当前访问密钥同值的
    # 主密钥/供应商密钥不作为泄露检查对象；其余敏感值若混入片段仍判泄露。
    reserved = [secret for secret in _reserved_values(home) if secret != value]
    for text in result.values():
        for secret in reserved:
            if secret in text:
                raise SnippetLeakError(t("配置片段含有主密钥或供应商密钥，已拒绝输出"))
    return result
