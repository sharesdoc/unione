"""Direct probe of one upstream model with a minimal request (M11).

The probe talks to the provider *directly*, not through the gateway, so it produces no
request-log line and does not depend on the gateway being up. Loopback provider
addresses are used as saved (the container rewrite to ``host.docker.internal`` is for
the gateway only).

* Anthropic protocol: ``POST <base>/v1/messages``, ``max_tokens=1``.
* OpenAI Chat protocol: ``POST <base>/chat/completions``, ``max_tokens=1``.
* OpenAI Responses protocol: ``POST <base>/responses``, ``max_output_tokens=16`` (OpenAI's minimum).
  The legacy value ``openai`` means Chat.

Also here (same no-redirect / no-key-in-output rules): :func:`discover_protocol` (自动发现) and
:func:`list_models` (upstream model list).

30 seconds per probe, at most 4 at a time (:func:`probe_many`). HTTP redirects are not
followed (the key headers must never be re-sent to another host). The upstream answer
text is inspected for quota wording and condensed (masked, <= 200 chars) into ``ProbeResult.detail``
; the raw text is neither stored nor logged.

A probe that fails always means "unavailable" to the monitor, including kinds that do
not mark by themselves in the request path (``bad_request``): checks that healthy
models do not hit such false 400s.
"""

from __future__ import annotations

from .i18n import t

import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple
from urllib.parse import quote, urlsplit

from .models import AUTH_STYLES, LEGACY_PROTOCOLS
from .redact import summarize_error

PROBE_TIMEOUT_SECONDS = 30.0
PROBE_CONCURRENCY = 4
DETECT_TIMEOUT_SECONDS = 10.0   # 双协议检测每次请求的超时（一次检测最多发约 6 次请求，比单次探测的 30 秒短）
USER_AGENT = "UniOne-Probe/1.0"   # urllib's default agent is refused by some gateways/CDNs
ANTHROPIC_VERSION = "2023-06-01"
# Anthropic 协议的鉴权头只有两种写法，探测/列举/校准/网关必须用同一种，
# 否则只认其中一种的上游会出现“探测通过、网关 401”的假象。OpenAI 协议恒为 Authorization: Bearer，不受影响。
DEFAULT_AUTH_STYLE = "x-api-key"   # LiteLLM anthropic 提供方的默认写法（只发 x-api-key）
_BODY_PEEK = 2048                 # bytes of an error answer inspected for quota wording
_QUOTA_WORDS = ("insufficient_quota", "insufficient quota", "insufficient balance", "quota exceeded",
                "exceeded your current quota", "out of credits", "billing", "余额", "额度")


class ProbeResult(NamedTuple):
    """Outcome of one probe.

    Attributes:
        ok: The upstream answered 2xx.
        err_kind: ``None`` on success, else one of the eleven ``err_kind`` values.
        status: HTTP status when one was received, else ``None``.
        ms: Elapsed milliseconds.
        model_missing: 404 且应答体是“模型不存在”形状（而非“接口不存在”）。仅 :func:`discover_protocol` 用它判定
            “接口在”；默认 False，旧调用方/测试替身按四个字段构造不受影响。
        detail: 失败时供应商应答体的报错摘要（已遮掉本次所用密钥与通用令牌形态、最多 200 字）；成功、无应答体
            （连不上/超时）时为空串。调用方入库前还会再按全部已知密钥遮一次。默认空串，旧调用方不受影响。
    """

    ok: bool
    err_kind: str | None
    status: int | None
    ms: int
    model_missing: bool = False
    detail: str = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: a 3xx becomes an HTTPError instead of re-sending the key headers."""

    def redirect_request(self, *args, **kwargs): # noqa: - urllib hook
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
# Loopback providers (the local proxy) must never go through an environment proxy.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def auth_headers(protocol: str, api_key: str, auth_style: str | None = DEFAULT_AUTH_STYLE) -> dict:
    """某协议的鉴权请求头：**只带一种**，与网关发给上游的那一种完全一致。

    Anthropic 协议：``x-api-key``（默认）或 ``Authorization: Bearer``（auth_style=bearer，
    如只认 Bearer 的上游）；OpenAI Chat / Responses 恒为 Bearer。网关侧的同步写法见 ``sync.desired``。

    Args:
        protocol: 具体协议（含旧值 ``openai``）。
        api_key: 密钥（只进请求头）。
        auth_style: ``x-api-key`` 或 ``bearer``；``None`` 视同默认。

    Returns:
        仅含鉴权相关键的请求头字典（Anthropic 另含 ``anthropic-version``）。
    """
    protocol = LEGACY_PROTOCOLS.get(protocol, protocol)
    if protocol == "anthropic":
        style = auth_style or DEFAULT_AUTH_STYLE
        head = {"Authorization": f"Bearer {api_key}"} if style == "bearer" else {"x-api-key": api_key}
        return {**head, "anthropic-version": ANTHROPIC_VERSION}
    return {"Authorization": f"Bearer {api_key}"}


def build_request(protocol: str, base_url: str, model_name: str, api_key: str,
                  max_tokens: int | None = None, auth_style: str | None = DEFAULT_AUTH_STYLE) -> urllib.request.Request:
    """Build the minimal request for a provider protocol.

    Args:
        protocol: ``anthropic``, ``openai-chat``, ``openai-responses`` (or legacy ``openai`` = Chat).
        base_url: The provider address exactly as saved.
        model_name: The real upstream model name.
        api_key: The provider key (sent in headers only).
        max_tokens: ``None`` (default) keeps the smallest allowed output; a number replaces the output
            limit field (``max_tokens`` / ``max_output_tokens``) -- only :func:`calibrate_max_output` uses it.
        auth_style: Anthropic 协议的鉴权写法（``x-api-key`` / ``bearer``），见 :func:`auth_headers`；
            OpenAI 协议忽略。

    Returns:
        A ready ``urllib`` request with the smallest allowed output (unless ``max_tokens`` is given)
        and a one-word user message.

    Raises:
        ValueError: ``protocol`` is not one of the supported values.
    """
    base = base_url.rstrip("/")
    protocol = LEGACY_PROTOCOLS.get(protocol, protocol)
    body = {"model": model_name, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if protocol == "openai-responses":
        # Responses 请求体是 input / max_output_tokens（下限 16），不是 messages。
        body = {"model": model_name, "input": "ping", "max_output_tokens": 16}
        url = base + "/responses"
        headers.update(auth_headers(protocol, api_key))
        if max_tokens is not None:
            body["max_output_tokens"] = max_tokens
    elif protocol == "anthropic":
        url = base + "/v1/messages"
        headers.update(auth_headers(protocol, api_key, auth_style))   # 只带一种头
    elif protocol == "openai-chat":
        url = base + "/chat/completions"
        headers.update(auth_headers(protocol, api_key))
    else:
        raise ValueError("unsupported provider protocol")
    if max_tokens is not None and protocol != "openai-responses":
        body["max_tokens"] = max_tokens
    return urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")


def _opener_for(base_url: str):
    """Pick the no-redirect opener; loopback providers bypass any environment proxy."""
    local = (urlsplit(base_url).hostname or "").lower() in _LOOPBACK
    return _LOCAL_OPENER if local else _OPENER


def kind_of_status(status: int, text: str = "") -> str:
    """Map an HTTP error status (and a peek at the answer) to an ``err_kind``.

    Mirrors the gateway callback's order: quota wording wins over 429, 402 is quota.
    """
    lowered = text.lower()
    if status == 402 or (status in (400, 403, 429) and any(word in lowered for word in _QUOTA_WORDS)):
        return "quota"
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status in (408, 504):
        return "timeout"
    if status == 429:
        return "rate_limit"
    if status >= 500:
        return "server_error"
    if 400 <= status < 500:
        return "bad_request"
    return "unknown"  # 1xx / 3xx (redirects are refused)


_MODEL_MISSING_CODES = ("model_not_found", "model_not_exist", "model_not_exists", "unknown_model", "invalid_model")


def is_model_not_found(text: str) -> bool:
    """404 应答体是否是“模型不存在”（接口本身在），而非“接口/路径不存在”。

    根因：404 有两种含义——网关没有该路径，或路径在但模型名不认识。
    OpenAI 系回 ``{"error": {"code": "model_not_found", ...}}``；Anthropic 回
    ``{"error": {"type": "not_found_error", "message": "model: xxx"}}``；其余网关多写 “model ... not found / does not exist”。
    路径不存在的 404（nginx HTML、Anthropic ``"message": "Not Found"``）不含 model 字样，仍判为接口缺失。

    Args:
        text: 应答体前若干字节（只在内存里看，不保存）。

    Returns:
        True 表示属于“模型不存在”形状。
    """
    if not isinstance(text, str) or not text:
        return False
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = str(error.get("code") or "").lower()
        if code in _MODEL_MISSING_CODES:
            return True
        message = str(error.get("message") or "").lower()
        if str(error.get("type") or "").lower() == "not_found_error" and "model" in message:
            return True
    lowered = text.lower()
    return "model" in lowered and any(w in lowered for w in ("not found", "not_found", "does not exist", "unknown model", "no such model"))


def probe(protocol: str, base_url: str, model_name: str, api_key: str,
          timeout: float = PROBE_TIMEOUT_SECONDS, auth_style: str | None = DEFAULT_AUTH_STYLE) -> ProbeResult:
    """Send one minimal request to the upstream and classify the outcome.

    Never raises for network or HTTP problems; those become ``ok=False`` with an
    ``err_kind`` (``connect`` for refused/DNS/TLS/reset, ``timeout`` for slow answers).

    Args:
        protocol: ``anthropic``, ``openai-chat``, ``openai-responses`` (or legacy ``openai``).
        base_url: Provider address as saved.
        model_name: Real upstream model name.
        api_key: Provider key.
        timeout: Seconds before giving up (default 30).
        auth_style: Anthropic 协议的鉴权写法，必须与网关一致。
    """
    started = time.monotonic()

    def finish(ok: bool, kind: str | None, status: int | None) -> ProbeResult:
        return ProbeResult(ok, kind, status, int((time.monotonic() - started) * 1000))

    try:
        request = build_request(protocol, base_url, model_name, api_key, auth_style=auth_style)
        with _opener_for(base_url).open(request, timeout=timeout) as response:
            response.read(_BODY_PEEK)
            return finish(True, None, response.status)
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(_BODY_PEEK).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - the body is only a hint
            text = ""
        finally:
            exc.close()
        result = finish(False, kind_of_status(exc.code, text), exc.code)
        # 应答体只在内存里提炼成遮蔽后的摘要，原文不保存、不写日志。
        result = result._replace(detail=summarize_error(text, [api_key]))
        return result._replace(model_missing=True) if exc.code == 404 and is_model_not_found(text) else result
    except (socket.timeout, TimeoutError):
        return finish(False, "timeout", None)
    except urllib.error.URLError as exc:
        timed_out = isinstance(exc.reason, (socket.timeout, TimeoutError))
        return finish(False, "timeout" if timed_out else "connect", None)
    except (OSError, ValueError):
        # Connection reset/refused mid-way, TLS failure, malformed answer, bad address text.
        return finish(False, "connect", None)


def call_prober(prober, job: tuple, timeout: float) -> ProbeResult:
    """按任务元组调用探测函数；第 5 项是鉴权写法（可缺省）。

    鉴权写法只对 Anthropic 协议有意义，且只在“不是默认值”时才以关键字参数传入，
    因此旧签名的探测替身（``prober(protocol, base_url, name, key, timeout)``）与 OpenAI 协议的调用都不受影响。

    Args:
        prober: 探测函数，签名同 :func:`probe`。
        job: ``(协议, 地址, 模型名, 密钥[, 鉴权写法])``。
        timeout: 秒数。
    """
    protocol, base_url, model_name, api_key, *rest = job
    style = rest[0] if rest else None
    if style and style != DEFAULT_AUTH_STYLE and LEGACY_PROTOCOLS.get(protocol, protocol) == "anthropic":
        return prober(protocol, base_url, model_name, api_key, timeout, auth_style=style)
    return prober(protocol, base_url, model_name, api_key, timeout)


def probe_many(jobs: dict[str, tuple], timeout: float = PROBE_TIMEOUT_SECONDS,
               concurrency: int = PROBE_CONCURRENCY) -> dict[str, ProbeResult]:
    """Probe several models at once, at most ``concurrency`` in parallel.

    Args:
        jobs: ``{model_id: (protocol, base_url, model_name, api_key[, auth_style])}``。
        timeout: Per-probe seconds.
        concurrency: Parallel probes (default 4).

    Returns:
        ``{model_id: ProbeResult}`` for every job (blocks until all are done).
    """
    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {model_id: pool.submit(call_prober, probe, args, timeout) for model_id, args in jobs.items()}
        return {model_id: future.result() for model_id, future in futures.items()}


# ===========================================================================
# 自动发现协议 / 列举上游模型
# 与 probe 同一套安全规则：不跟随重定向、
# 密钥只放请求头、上游返回的正文既不写日志也不回传，失败只给固定的 err_kind。
# ===========================================================================

DISCOVER_PLACEHOLDER_MODEL = "unione-probe"   # 上游没有模型列表时，用它去敲各协议的接口
LIST_MAX_BYTES = 4 * 1024 * 1024              # 模型列表响应最多读 4 MiB
LIST_MAX_MODELS = 300                         # 单个供应商最多自动生成的模型数
LIST_MAX_PAGES = 5                            # Anthropic 分页最多翻几页
# 接口存在但本次请求被拒（模型名不对、额度、限流、请求体不合）：说明“该协议的接口在”。
_ENDPOINT_EXISTS = {400, 402, 409, 413, 422, 429}
_CONTEXT_KEYS = ("context_length", "context_window", "max_context_length", "max_model_len", "max_input_tokens")
_OUTPUT_KEYS = ("max_output_tokens", "max_completion_tokens", "max_tokens")


class ModelList(NamedTuple):
    """:func:`list_models` 的结果。

    Attributes:
        models: ``[{"name": str, "context_tokens": int|None, "max_output_tokens": int|None}]``；失败时为空。
        err_kind: ``None`` 表示上游支持列举（列表可能为空）；``"unsupported"`` 表示上游没有该接口或返回的不是
            模型列表（404/405/非 JSON 等，调用方应提示手动添加）；其余为 :func:`kind_of_status` 的 err_kind
            或 ``connect`` / ``timeout``。
    """

    models: list[dict]
    err_kind: str | None


def discover_order(base_url: str) -> list[str]:
    """自动发现的协议尝试顺序。

    地址里含 ``anthropic`` 先试 Anthropic；否则依次 OpenAI Chat -> OpenAI Responses -> Anthropic。
    """
    if "anthropic" in base_url.lower():
        return ["anthropic", "openai-chat", "openai-responses"]
    return ["openai-chat", "openai-responses", "anthropic"]


def probe_either_style(prober, protocol: str, base_url: str, model_name: str, api_key: str, timeout: float,
                       auth_style: str | None = None) -> tuple[ProbeResult, str | None]:
    """探测一次；Anthropic 协议在鉴权写法未知（``auth_style=None``）时先用 x-api-key，被 401/403 拒绝再用 Bearer。

    每次请求都只带一种鉴权头（网关一致），所以“不知道上游认哪种”时必须逐种试，
    而不是像旧版那样同时带两种头把差别掩盖掉。非 Anthropic 协议只发一次。

    Args:
        prober: 探测函数，签名同 :func:`probe`（Anthropic 且非默认写法时多一个关键字参数 ``auth_style``）。
        protocol: 具体协议。
        base_url: 访问地址。
        model_name: 模型名。
        api_key: 密钥。
        timeout: 秒数。
        auth_style: 已知的鉴权写法；``None`` 表示未知，逐种试。

    Returns:
        ``(探测结果, 实际采用的鉴权写法)``；非 Anthropic 协议的写法为 ``None``。
    """
    if LEGACY_PROTOCOLS.get(protocol, protocol) != "anthropic":
        return prober(protocol, base_url, model_name, api_key, timeout), None
    order = [auth_style] if auth_style else list(AUTH_STYLES)
    result, used = None, order[0]
    for style in order:
        result, used = call_prober(prober, (protocol, base_url, model_name, api_key, style), timeout), style
        if result.err_kind != "auth":
            break
    return result, used


def detect_auth_style(protocol: str, base_url: str, model_name: str | None, api_key: str,
                      timeout: float = DETECT_TIMEOUT_SECONDS, prober=probe) -> str | None:
    """判定上游认哪种鉴权头：先用 x-api-key，被 401/403 拒绝再用 Bearer。

    结论规则：
    * x-api-key 没被当作鉴权失败拒绝（2xx，或 400/404/422 等“进了业务层”的状态）-> ``x-api-key``；
    * x-api-key 被拒、Bearer 没被拒 -> ``bearer``；
    * 两种都被拒、或网络层失败（连不上/超时/5xx）-> ``None``（没有结论，调用方保持现状）。
    OpenAI 协议恒为 Bearer，不发请求。

    Args:
        protocol: 供应商协议。
        base_url: 访问地址（原值）。
        model_name: 已知真实模型名；缺省用占位名（占位名更容易得到 404，所以尽量传真实名）。
        api_key: 密钥（只进请求头）。
        timeout: 每次请求的秒数。
        prober: 探测函数（测试可替换）。

    Returns:
        ``"x-api-key"`` / ``"bearer"`` / ``None``。
    """
    if LEGACY_PROTOCOLS.get(protocol, protocol) != "anthropic":
        return "bearer"
    name = model_name or DISCOVER_PLACEHOLDER_MODEL
    for style in AUTH_STYLES:
        result = call_prober(prober, (protocol, base_url, name, api_key, style), timeout)
        if result.err_kind == "auth":
            continue
        if result.status is None or (result.err_kind or "") in ("connect", "timeout", "server_error"):
            return None   # 网络层失败：没有结论
        return style
    return None


def discover_protocol(base_url: str, api_key: str, timeout: float = PROBE_TIMEOUT_SECONDS,
                      prober=probe, lister=None, model_name: str | None = None,
                      auth_style: str | None = None) -> tuple[str | None, str | None]:
    """依次探测各协议的接口，第一个“接口在”的就是该上游的协议。

    判定：用上游模型列表里的第一个模型名（取不到则用占位名）向各协议的接口发一个最小请求；
    2xx，或 400/402/409/413/422/429（接口在，只是本次请求被拒）都算命中；405/401/403/5xx/连不上不算。
    404 要看应答体：是“模型不存在”（``ProbeResult.model_missing``）说明接口在，算命中；是“路径不存在”不算。
    模型名优先级：调用方传入的真实名 > 上游列表第一个 > 占位名（占位名最容易触发 404，所以排最后）。

    Args:
        base_url: 供应商地址（原值）。
        api_key: 供应商密钥（只进请求头）。
        timeout: 每次请求的秒数。
        prober: 探测函数，签名同 :func:`probe`（测试可替换）。
        lister: 列举函数，签名同 :func:`list_models`（测试可替换；默认用本模块的）。
        model_name: 可选，用户已知的真实模型名；给了就不再列举、不用占位名。
        auth_style: Anthropic 协议的鉴权写法；``None`` 表示未知，逐种试（见 :func:`probe_either_style`）。

    Returns:
        ``(协议, None)``；全部不命中时 ``(None, err_kind)``：任一为鉴权失败 -> ``auth``；
        全部连不上 -> ``connect``；全部超时 -> ``timeout``；其余 -> ``not_found``。不含任何上游正文或密钥。
    """
    order = discover_order(base_url)
    lister = lister or list_models
    if not model_name:
        model_name = DISCOVER_PLACEHOLDER_MODEL
        for protocol in order:
            listing = (lister(protocol, base_url, api_key, timeout, auth_style) if auth_style
                       else lister(protocol, base_url, api_key, timeout))
            if listing.models:
                model_name = listing.models[0]["name"]
                break
    kinds: list[str] = []
    for protocol in order:
        result, _used = probe_either_style(prober, protocol, base_url, model_name, api_key, timeout, auth_style)
        if result.ok or result.status in _ENDPOINT_EXISTS or (result.status == 404 and result.model_missing):
            return protocol, None
        kinds.append(result.err_kind or "unknown")
    if "auth" in kinds:
        return None, "auth"
    for kind in ("connect", "timeout"):
        if all(k == kind for k in kinds):
            return None, kind
    return None, "not_found"


# ===========================================================================
# 双协议检测（Anthropic / OpenAI 两列展示）
# 与 probe 同一套安全规则：不跟随重定向、密钥只在请求头、
# 上游正文不保存不回传。只读不改网关转发路径；结果只用于页面展示。
# ===========================================================================

# 这些 err_kind 说明“没能得出结论”（网络、鉴权、服务端异常），记为未检测而不是不支持。
_INCONCLUSIVE_KINDS = {"connect", "timeout", "auth", "server_error", "unknown"}


def _strip_tail(base: str, tail: str) -> str | None:
    """地址（已去末尾斜杠）以 ``tail`` 结尾则返回去掉后的前缀，否则 None。"""
    return base[: -len(tail)] if base.endswith(tail) else None


# 厂商已知的两种协议地址（路径部分，接在 scheme://host[:port] 之后）。
# 光靠“补/去 /v1、/anthropic”推导不出这些厂商的另一种协议地址（例如阿里云百炼 Anthropic 在 /apps/anthropic，
# OpenAI 兼容在 /compatible-mode/v1）。按主机名精确匹配；命中时作为该协议族的**第一候选**，推导规则排在后面。
# 出处（均为厂商公开文档，本次未联网复核，需要时按文档增补）：
#   dashscope.aliyuncs.com：阿里云百炼“兼容 Anthropic API / OpenAI 兼容模式”文档，OpenAI 为 /compatible-mode/v1、Anthropic 为 /apps/anthropic；
#   open.bigmodel.cn / api.z.ai：智谱开放平台文档，OpenAI 为 /api/paas/v4、Anthropic 为 /api/anthropic；
#   api.deepseek.com：DeepSeek API 文档，OpenAI 为 /v1（根地址同样可用）、Anthropic 为 /anthropic。
VENDOR_ADDRESSES: dict[str, dict[str, str]] = {
    "dashscope.aliyuncs.com": {"openai": "/compatible-mode/v1", "anthropic": "/apps/anthropic"},
    "open.bigmodel.cn": {"openai": "/api/paas/v4", "anthropic": "/api/anthropic"},
    "api.z.ai": {"openai": "/api/paas/v4", "anthropic": "/api/anthropic"},
    "api.deepseek.com": {"openai": "/v1", "anthropic": "/anthropic"},
}


def vendor_url(family: str, base_url: str) -> str | None:
    """厂商已知地址表（:data:`VENDOR_ADDRESSES`）里该协议族的地址；主机不在表里返回 ``None``。

    保留原地址的 scheme 与端口，只替换路径。
    """
    try:
        parts = urlsplit(base_url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    path = VENDOR_ADDRESSES.get(host, {}).get(family)
    if path is None or not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}{path}"


def candidate_urls(family: str, base_url: str) -> list[str]:
    """某协议族（``anthropic`` / ``openai``）要依次尝试的访问地址（已去重，保持顺序）。

    规则：
    * 当前地址以 ``/anthropic`` 结尾：OpenAI 依次试 ``<去掉 /anthropic>/v1``、``<去掉 /anthropic>``；
    * 当前地址以 ``/v1`` 结尾：Anthropic 依次试 ``<去掉 /v1>/anthropic``、``<去掉 /v1>``；
    * 其他情况：先试原地址，再试变形（Anthropic 补 ``/anthropic``，OpenAI 补 ``/v1``）；
    * 主机在厂商已知地址表里（data:`VENDOR_ADDRESSES`）时，该地址排在最前。

    Args:
        family: ``anthropic`` 或 ``openai``。
        base_url: 供应商地址（原值）。
    """
    base = base_url.rstrip("/")
    out: list[str] = []
    if family == "openai":
        stem = _strip_tail(base, "/anthropic")
        out = [stem + "/v1", stem] if stem is not None else [base] + ([] if base.endswith("/v1") else [base + "/v1"])
    else:
        stem = _strip_tail(base, "/v1")
        out = [stem + "/anthropic", stem] if stem is not None else [base] + ([] if base.endswith("/anthropic") else [base + "/anthropic"])
    known = vendor_url(family, base_url)
    return list(dict.fromkeys(u for u in ([known] if known else []) + out if u))


def _verdict(result: ProbeResult) -> bool | None:
    """一次探测的结论：True 接口在；None 无法判断（网络/鉴权/服务端）；False 接口不在。"""
    if result.ok or result.status in _ENDPOINT_EXISTS or (result.status == 404 and result.model_missing):
        return True
    return None if (result.err_kind or "unknown") in _INCONCLUSIVE_KINDS else False


def _first_hit(protocol: str, urls: list[str], model_name: str, api_key: str, timeout: float, prober,
               auth_style: str | None = None) -> tuple[bool | None, str | None]:
    """按顺序探测各地址，第一个命中的即该协议的地址。

    Returns:
        ``(True, 命中地址)``；没命中时 ``(None, None)``（至少一个地址无法判断）或 ``(False, None)``（全部明确不存在）。
    """
    inconclusive = False
    for url in urls:
        verdict = _verdict(probe_either_style(prober, protocol, url, model_name, api_key, timeout, auth_style)[0])
        if verdict:
            return True, url
        inconclusive = inconclusive or verdict is None
    return (None if inconclusive else False), None


def detect_protocols(base_url: str, protocol: str, api_key: str, model_name: str | None = None,
                     timeout: float = DETECT_TIMEOUT_SECONDS, prober=probe, auth_style: str | None = None) -> dict:
    """检测上游同时支持哪些协议及各自地址，返回供应商 ``protocols`` 字段的结构。

    每种协议发与 :func:`probe` 相同的最小请求（max_tokens=1），用
    :func:`discover_protocol` 同一套“接口存在”判定（含“模型不存在”的 404）；地址推导见 :func:`candidate_urls`。
    OpenAI 在每个候选地址上先试 Chat，再试 Responses；命中的第一个地址即为 OpenAI 地址，并在该地址上给出两者各自是否可用。
    网络错误、鉴权失败、服务端 5xx 记为未检测（None），不记为不支持（False）。
    供应商当前所用协议族的原地址作为最后一个候选（避免已知可用的地址被推导规则漏掉）。

    Args:
        base_url: 供应商地址（原值）。
        protocol: 供应商当前协议（含旧值 ``openai``）。
        api_key: 密钥（只进请求头）。
        model_name: 已知的真实模型名；缺省用占位名。
        timeout: 每次请求的秒数。
        prober: 探测函数，签名同 :func:`probe`（测试可替换）。
        auth_style: Anthropic 协议的鉴权写法（与网关一致）；``None`` 表示未知，逐种试（见 :func:`probe_either_style`）。

    Returns:
        ``{"anthropic": {supported, base_url}, "openai": {supported, base_url, chat, responses}}``，不含密钥与上游正文。
    """
    name = model_name or DISCOVER_PLACEHOLDER_MODEL
    current = "anthropic" if LEGACY_PROTOCOLS.get(protocol, protocol) == "anthropic" else "openai"
    result = {"anthropic": {"supported": None, "base_url": None},
              "openai": {"supported": None, "base_url": None, "chat": None, "responses": None}}

    urls = candidate_urls("anthropic", base_url) + ([base_url] if current == "anthropic" else [])
    supported, url = _first_hit("anthropic", list(dict.fromkeys(urls)), name, api_key, timeout, prober, auth_style)
    result["anthropic"] = {"supported": supported, "base_url": url}

    urls = list(dict.fromkeys(candidate_urls("openai", base_url) + ([base_url] if current == "openai" else [])))
    inconclusive = False
    for url in urls:
        chat = _verdict(prober("openai-chat", url, name, api_key, timeout))
        responses = _verdict(prober("openai-responses", url, name, api_key, timeout))
        if chat or responses:
            result["openai"] = {"supported": True, "base_url": url, "chat": chat, "responses": responses}
            return result
        inconclusive = inconclusive or chat is None or responses is None
    result["openai"]["supported"] = None if inconclusive else False
    return result


def detect_model_protocols(provider_protocols: dict, model_name: str, api_key: str, timeout: float = DETECT_TIMEOUT_SECONDS,
                           prober=probe, auth_style: str | None = None) -> dict | None:
    """逐个模型检测它自己支持的协议，返回与供应商级 ``protocols`` 同形的结构。

    协议跟模型挂钩。**不重新推导地址**：地址取供应商级检测已得出的
    Anthropic 地址与 OpenAI 地址（含厂商地址表，见 :func:`candidate_urls`），在这些地址上用该模型的真实名各发一次
    最小请求（Anthropic 1 次，OpenAI Chat、Responses 各 1 次），所以一个模型最多 3 次请求。判定与
    :func:`_verdict` 相同，但有一处不同：404 且应答体是“模型不存在”时，对**整个供应商**说明接口在，对**这个模型**
    说明它不走这个协议，因此记为 ``False``。供应商级地址没有（不支持或未检测）的那一族不发请求，沿用供应商级的值。

    Args:
        provider_protocols: 供应商级 ``protocols``（含地址）。
        model_name: 该模型在上游的真实名。
        api_key: 供应商密钥（只进请求头）。
        timeout: 每次请求的秒数。
        prober: 探测函数，签名同 :func:`probe`（测试可替换）。
        auth_style: Anthropic 协议的鉴权写法（与网关一致）。

    Returns:
        同供应商级的结构；一个结论都没得出（全是 ``None``）时返回 ``None``（调用方保持“按供应商推断”）。
    """
    def verdict(result: ProbeResult) -> bool | None:
        if result.status == 404 and result.model_missing:
            return False
        return _verdict(result)

    anth = provider_protocols.get("anthropic") or {}
    oa = provider_protocols.get("openai") or {}
    out = {"anthropic": {"supported": anth.get("supported"), "base_url": anth.get("base_url")},
           "openai": {"supported": oa.get("supported"), "base_url": oa.get("base_url"),
                      "chat": oa.get("chat"), "responses": oa.get("responses")}}
    if anth.get("base_url") and anth.get("supported") is not False:
        result, _ = probe_either_style(prober, "anthropic", anth["base_url"], model_name, api_key, timeout, auth_style)
        out["anthropic"]["supported"] = verdict(result)
    if oa.get("base_url") and oa.get("supported") is not False:
        chat = verdict(prober("openai-chat", oa["base_url"], model_name, api_key, timeout))
        responses = verdict(prober("openai-responses", oa["base_url"], model_name, api_key, timeout))
        out["openai"].update(chat=chat, responses=responses,
                             supported=True if (chat or responses) else (None if chat is None or responses is None else False))
    flags = [out["anthropic"]["supported"], out["openai"]["chat"], out["openai"]["responses"]]
    return None if all(f is None for f in flags) else out


def _first_int(entry: dict, keys: tuple[str, ...]) -> int | None:
    """在条目（及 OpenRouter 风格的 ``top_provider``）里按键序取第一个正整数，没有则 None。"""
    for source in (entry, entry.get("top_provider")):
        if isinstance(source, dict):
            for key in keys:
                value = source.get(key)
                if type(value) is int and value >= 1:
                    return value
    return None


def parse_model_entries(payload: object) -> list[dict]:
    """把上游模型列表响应（OpenAI 与 Anthropic 形状相同：``{"data": [{"id": ...}]}``）解析成模型清单。

    丢弃：非对象条目、id 不是 1~200 字符的可见字符串、以 ``[1m]`` 结尾的名字（本系统不接受）、重复名。

    Returns:
        ``[{"name", "context_tokens", "max_output_tokens"}]``，保持上游顺序；响应形状不对返回 ``[]``。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    seen: set[str] = set()
    result: list[dict] = []
    for entry in data:
        name = entry.get("id") if isinstance(entry, dict) else None
        if (not isinstance(name, str) or not 1 <= len(name) <= 200 or not name.isprintable()
                or name.endswith("[1m]") or name in seen):
            continue
        seen.add(name)
        result.append({"name": name, "context_tokens": _first_int(entry, _CONTEXT_KEYS),
                       "max_output_tokens": _first_int(entry, _OUTPUT_KEYS)})
    return result


def _get_json(url: str, headers: dict, base_url: str, timeout: float) -> tuple[object, str | None]:
    """GET 一个 JSON 地址；返回 ``(JSON 或 None, err_kind 或 None)``。从不抛网络/HTTP 异常，也不带出正文。"""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers}, method="GET")
    try:
        with _opener_for(base_url).open(request, timeout=timeout) as response:
            raw = response.read(LIST_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(_BODY_PEEK).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 正文只是线索
            text = ""
        finally:
            exc.close()
        kind = kind_of_status(exc.code, text)
        return None, "unsupported" if exc.code in (404, 405, 501) else kind
    except (socket.timeout, TimeoutError):
        return None, "timeout"
    except urllib.error.URLError as exc:
        return None, "timeout" if isinstance(exc.reason, (socket.timeout, TimeoutError)) else "connect"
    except (OSError, ValueError):
        return None, "connect"
    if len(raw) > LIST_MAX_BYTES:
        return None, "unsupported"
    try:
        return json.loads(raw.decode("utf-8")), None
    except ValueError:
        return None, "unsupported"   # 例如返回了 HTML 页面：不是模型列表接口


def list_models(protocol: str, base_url: str, api_key: str, timeout: float = PROBE_TIMEOUT_SECONDS,
                auth_style: str | None = DEFAULT_AUTH_STYLE) -> ModelList:
    """向上游请求可用模型列表。

    * OpenAI 系（Chat / Responses / 旧值 openai）：``GET <base>/models``，Bearer 鉴权。
    * Anthropic：``GET <base>/v1/models?limit=1000``，``x-api-key`` + ``anthropic-version``；``has_more`` 时按
      ``after_id`` 翻页，最多 :data:`LIST_MAX_PAGES` 页。

    结果至多 :data:`LIST_MAX_MODELS` 个。密钥只放请求头；上游正文不进日志也不进结果。

    Args:
        protocol: 供应商的具体协议。
        base_url: 供应商地址（原值）。
        api_key: 供应商密钥。
        timeout: 每次请求的秒数。
        auth_style: Anthropic 协议的鉴权写法（只带一种头，与网关一致）。

    Returns:
        :class:`ModelList`；``err_kind`` 为 ``unsupported`` 表示上游不支持列举。
    """
    base = base_url.rstrip("/")
    protocol = LEGACY_PROTOCOLS.get(protocol, protocol)
    if protocol == "anthropic":
        headers = auth_headers("anthropic", api_key, auth_style)
        collected: list[dict] = []
        after = None
        for _ in range(LIST_MAX_PAGES):
            url = f"{base}/v1/models?limit=1000" + (f"&after_id={quote(after, safe='')}" if after else "")
            payload, kind = _get_json(url, headers, base_url, timeout)
            if kind:
                return ModelList(collected, None) if collected else ModelList([], kind)
            page = parse_model_entries(payload)
            if not page and not collected and not (isinstance(payload, dict) and isinstance(payload.get("data"), list)):
                return ModelList([], "unsupported")
            collected.extend(page)
            last = payload.get("last_id") if isinstance(payload, dict) else None
            if not (isinstance(payload, dict) and payload.get("has_more") is True and isinstance(last, str) and last):
                break
            after = last
        unique: dict[str, dict] = {}
        for item in collected:   # 翻页之间去重，保持上游顺序
            unique.setdefault(item["name"], item)
        return ModelList(list(unique.values())[:LIST_MAX_MODELS], None)
    payload, kind = _get_json(base + "/models", {"Authorization": f"Bearer {api_key}"}, base_url, timeout)
    if kind:
        return ModelList([], kind)
    if not (isinstance(payload, dict) and isinstance(payload.get("data"), list)):
        return ModelList([], "unsupported")
    return ModelList(parse_model_entries(payload)[:LIST_MAX_MODELS], None)


# ===========================================================================
# 最大输出 Token 数校准
# 上游若没有在 /models 里给出最大输出，就故意发一个超大的
# max_tokens，让上游报错并在报错文字里说出上限，再解析出来。与 probe() 同一套安全规则：
# 不跟随重定向、密钥只在请求头、上游正文只在内存里解析、既不写日志也不返回，只返回一个整数。
# ===========================================================================

CALIBRATE_MAX_TOKENS = 10_000_000   # 故意取远大于任何模型上限、又小于 int32 的值
_CALIBRATE_PEEK = 4096              # 报错正文最多读这么多字节来解析上限
_LIMIT_MIN, _LIMIT_MAX = 16, 9_999_999   # 解析结果的合理范围；之外一律视为解析失败（防误读无关数字）
_NUM = r"(\d{1,9})"
# 每条规则取一个“上限”数字（第 1 个分组）；按可靠程度从高到低依次尝试。
_LIMIT_PATTERNS = (
    # 区间写法 “[1, N]”，上限是第二个数。真实上游原文见 diag：
    #   “[1210][max_tokens参数非法：限制数值范围[1,131072]]”（vendor-a）、“Range of max_completion_tokens should be [1, 393216]”（vendor-b）、
    #   “Invalid max_tokens value, the valid range of max_tokens is [1, 393216]”（vendor-c）。
    # 关键词“范围 / range”后面（中间不含方括号与数字）紧跟 “[下限, 上限]”。
    re.compile("(?:范围|range)[^\\[\\]0-9]{0,60}\\[\\s*\\d{1,9}\\s*[,，]\\s*" + _NUM + r"\s*\]"),
    # "max_tokens: 10000000 > 8192" / "max_tokens: 10000000 > 8192, which is the maximum ..."（Anthropic 风格，取 > 之后的数）
    re.compile(r"max[_ ](?:completion_|output_)?tokens?\W{0,3}\d+\s*>\s*" + _NUM),
    # "must be less than or equal to 8192" / "should be <= 8192" / "no more than 8192" / "at most 8192" / "cannot exceed 8192"
    re.compile(r"(?:less than or equal to|lower than or equal to|no (?:more|greater|larger) than|not (?:be )?(?:greater|larger|more) than"
               r"|at most|cannot exceed|can't exceed|must not exceed|not exceed|<=|\u2264)\s*[:=]?\s*" + _NUM),
    # "maximum ... is 8192" / "maximum allowed: 8192" / "maximum context length is 8192 tokens"
    re.compile(r"maximum[^0-9]{0,80}?(?:is|of|:|=|to be)\s*" + _NUM),
    # "limit is 8192" / "limit of 8192" / "upper limit: 8192"
    re.compile(r"limit(?: is| of|:|=)\s*" + _NUM),
    # "8192 is the maximum" / "8192 tokens is the max"
    re.compile(_NUM + r"\s*(?:tokens?\s*)?(?:is|are)\s*the\s*max"),
    # 中文：“最大不超过 8192” / “上限为 8192” / “最大值为 8192”
    re.compile("(?:不超过|上限(?:为|是)?|最大(?:值|输出)?(?:为|是)?|小于等于)\\s*[:：]?\\s*" + _NUM),
)


# “input length and max_tokens exceed context limit: 5 + 10000000 > 524288”：输入长度 + 请求的输出 > 上下文上限。
_CONTEXT_LIMIT = re.compile(r"exceed(?:s|ed)?\s+(?:the\s+)?context\s+(?:limit|length|window)[^0-9]{0,10}\d+\s*\+\s*\d+\s*>\s*" + _NUM)


# 常见 OpenAI 风格的上下文上限写法（数字为第 1 个分组）：
#   “This model's maximum context length is 131072 tokens. However, you requested ...”
#   “... has a context length of 8192 tokens”、“context window is 32768”
_CONTEXT_PHRASES = (
    re.compile(r"maximum\s+(?:input\s+)?context\s+(?:length|window|size)\s*(?:is|of|:|=)?\s*" + _NUM),
    re.compile(r"context\s+(?:length|window|size)\s*(?:of|is|:|=)\s*" + _NUM),
)


def parse_context_limit(text: str) -> int | None:
    """从上游报错里取上下文上限 N：“exceed context limit: a + b > N”，以及 OpenAI 风格的
    “maximum context length is N tokens” / “context length of N” / “context window is N”；其他写法返回 ``None``。

    只用来在“上下文”字段为空时回填，绝不当作最大输出。

    Args:
        text: 上游报错正文（只在内存里解析）。

    Returns:
        上下文上限（16 ~ 9,999,999 之间）；解析不出返回 ``None``。
    """
    if not isinstance(text, str) or not text:
        return None
    lowered = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text.lower())
    match = _CONTEXT_LIMIT.search(lowered)
    value = int(match.group(1)) if match else 0
    if _LIMIT_MIN <= value <= _LIMIT_MAX:
        return value
    for pattern in _CONTEXT_PHRASES:
        for found in pattern.finditer(lowered):
            value = int(found.group(1))
            if _LIMIT_MIN <= value <= _LIMIT_MAX:
                return value
    return None


def parse_max_output_limit(text: str, sent: int = CALIBRATE_MAX_TOKENS) -> int | None:
    """从上游的报错文字里解析“最大输出 token 上限”。

    兼容常见写法（大小写不敏感，数字里的千分位逗号先去掉）：
    ``max_tokens: 10000000 > 8192``、``max_tokens must be less than or equal to 8192``、
    ``maximum allowed is 8192``、``supports at most 8192 completion tokens``、``limit is 8192``、中文“不超过 8192”，
    以及区间写法“限制数值范围[1,131072]”“Range of max_completion_tokens should be [1, 393216]”“valid range of max_tokens is [1, 393216]”


    ``exceed context limit: 5 + 10000000 > 524288`` 这类说的是**上下文**上限（输入长度 + 最大输出），不是最大输出：返回 ``None``，
    其数值由 :func:`parse_context_limit` 单独取。

    Args:
        text: 上游报错正文（可含 JSON 外壳；只在内存里解析）。
        sent: 本次请求发出去的 max_tokens；等于它的数字是上游在回显我们的请求，不当作上限。

    Returns:
        上限整数（16 ~ 9,999,999 之间且不等于 ``sent``）；解析不出返回 ``None``。
    """
    if not isinstance(text, str) or not text:
        return None
    lowered = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text.lower())
    if _CONTEXT_LIMIT.search(lowered):
        return None   # 这是上下文上限，不是最大输出
    for pattern in _LIMIT_PATTERNS:
        for match in pattern.finditer(lowered):
            value = int(match.group(1))
            if any(word in match.group(0) for word in ("context", "input", "prompt")):
                continue   # “最大上下文长度 131072”之类说的是输入侧上限，不是最大输出
            if _LIMIT_MIN <= value <= _LIMIT_MAX and value != sent:
                return value
    return None


class Calibration(NamedTuple):
    """:func:`calibrate` 的结果。

    Attributes:
        max_output: 从报错里解析出的最大输出上限；解析不出为 ``None``。
        context: 从 “exceed context limit” 报错里解析出的上下文上限；没有为 ``None``。
    """

    max_output: int | None
    context: int | None


def calibrate(protocol: str, base_url: str, model_name: str, api_key: str,
              timeout: float = PROBE_TIMEOUT_SECONDS, auth_style: str | None = DEFAULT_AUTH_STYLE) -> Calibration:
    """发一个超大 max_tokens 的请求，从上游报错里解析该模型的最大输出上限（以及顺带出现的上下文上限）。

    成本控制：
    * 请求体只有一个单词 ``ping``，超大的只是“上限参数”；上游计费按实际生成的 token，不按上限计。
    * 预期被上游拒绝（400/422 等，报错里带上限）：此时没有任何生成，零输出成本，这是主路径。
    * 若上游照单全收（2xx，如 DeepSeek 直接截断）：上游本来就不校验该值，生成的只是对 ``ping`` 的一句简短回复，随即读完丢弃；
      此时无法得知上限，返回全空（调用方再回退到 LiteLLM 参数表，见 :func:`litellm_max_output`）。
    * 每次校准最多发一次请求，不重试（鉴权失败等也不重试）。

    Args:
        protocol: 供应商协议。
        base_url: 供应商地址（原值）。
        model_name: 上游真实模型名。
        api_key: 供应商密钥（只进请求头，不出现在返回值或日志里）。
        timeout: 秒数。
        auth_style: Anthropic 协议的鉴权写法，与网关一致。

    Returns:
        :class:`Calibration`；2xx、连不上、解析不出等对应字段为 ``None``。从不抛异常。
    """
    try:
        request = build_request(protocol, base_url, model_name, api_key, max_tokens=CALIBRATE_MAX_TOKENS,
                                auth_style=auth_style)
        with _opener_for(base_url).open(request, timeout=timeout) as response:
            response.read(_BODY_PEEK)
            return Calibration(None, None)
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(_CALIBRATE_PEEK).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 正文只是线索
            text = ""
        finally:
            exc.close()
        if exc.code not in (400, 413, 422):   # 只有“请求被拒”类状态才可能带上限；鉴权/限流/服务端错误里的数字不可信
            return Calibration(None, None)
        return Calibration(parse_max_output_limit(text), parse_context_limit(text))
    except Exception:  # noqa: BLE001 - 超时/连不上/地址非法等：保持为空
        return Calibration(None, None)


def calibrate_max_output(protocol: str, base_url: str, model_name: str, api_key: str,
                         timeout: float = PROBE_TIMEOUT_SECONDS, auth_style: str | None = DEFAULT_AUTH_STYLE) -> int | None:
    """:func:`calibrate` 的只取最大输出版本（保持旧调用方的签名与返回值）。"""
    return calibrate(protocol, base_url, model_name, api_key, timeout, auth_style).max_output


# 校准拿不到数值（上游截断不报错，或报错格式认不出）时，回退到 LiteLLM 自带的模型参数表。
_MODEL_COST_CACHE: dict | None = None


def _model_cost_table() -> dict:
    """LiteLLM 自带模型参数表 ``litellm.model_cost``（进程内懒加载一次；导入失败返回空表）。

    以控制服务实际可用的 LiteLLM 版本为准（本机 ``litellm`` 包；不联网——本函数不触发参数表的在线更新）。
    """
    global _MODEL_COST_CACHE
    if _MODEL_COST_CACHE is None:
        try:
            import os
            os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")   # 只用包内自带的表，禁止启动时联网拉取
            import litellm
            table = getattr(litellm, "model_cost", None)
            _MODEL_COST_CACHE = table if isinstance(table, dict) else {}
        except Exception:  # noqa: BLE001 - 没装 LiteLLM 或导入失败：当作没有表
            _MODEL_COST_CACHE = {}
    return _MODEL_COST_CACHE


def litellm_max_output(model_name: str, table: dict | None = None) -> int | None:
    """按模型名到 LiteLLM 参数表查 ``max_output_tokens``（没有该字段时看 ``max_tokens``）；查不到返回 ``None``。

    匹配规则（保守，宁可查不到也不猜）：先按原名整键匹配（忽略大小写）；再匹配 ``<厂商>/<名>`` 里 ``/`` 之后部分等于
    该名的键；多个键命中而数值不一致时视为查不到。

    Args:
        model_name: 上游真实模型名。
        table: 参数表（测试注入）；缺省用 :func:`_model_cost_table`。

    Returns:
        最大输出上限（正整数）；查不到 ``None``。
    """
    return _litellm_lookup(model_name, ("max_output_tokens", "max_tokens"), table)


def litellm_context(model_name: str, table: dict | None = None) -> int | None:
    """按模型名到 LiteLLM 参数表查上下文上限 ``max_input_tokens``；查不到返回 ``None``。

    只认 ``max_input_tokens``：LiteLLM 参数表（``model_prices_and_context_window.json``）的
    ``sample_spec`` 里只定义 ``max_input_tokens``（“max input tokens”）与 ``max_output_tokens``；``max_tokens`` 是历史字段，
    优先指输出上限，含义不明确，不当作上下文。匹配规则同 :func:`litellm_max_output`（保守，多键数值不一致视为查不到）。

    Args:
        model_name: 上游真实模型名。
        table: 参数表（测试注入）；缺省用 :func:`_model_cost_table`。

    Returns:
        上下文上限（正整数）；查不到 ``None``。
    """
    return _litellm_lookup(model_name, ("max_input_tokens",), table)


def _litellm_lookup(model_name: str, keys: tuple, table: dict | None) -> int | None:
    """:func:`litellm_max_output` / :func:`litellm_context` 共用的保守匹配：按 ``keys`` 顺序取第一个正整数字段。"""
    table = _model_cost_table() if table is None else table
    wanted = (model_name or "").strip().lower()
    if not wanted:
        return None

    def value_of(entry: object) -> int | None:
        if not isinstance(entry, dict):
            return None
        for key in keys:
            number = entry.get(key)
            if type(number) is int and number >= 1:
                return number
        return None

    exact = [v for k, v in table.items() if isinstance(k, str) and k.lower() == wanted]
    found = {n for n in map(value_of, exact) if n}
    if not found:
        tails = [v for k, v in table.items() if isinstance(k, str) and "/" in k and k.lower().rsplit("/", 1)[-1] == wanted]
        found = {n for n in map(value_of, tails) if n}
    return found.pop() if len(found) == 1 else None


# ======================================================================================================================
# 联网查询公开模型资料。第三层：报错解析、LiteLLM 参数表都取不到时，查两个公开免鉴权目录。
# 只发 GET，不带密钥/用户信息，User-Agent 固定为通用的 "UniOne"；约 10 秒超时；结果缓存在 run/ 目录 24 小时；失败静默跳过。
#
# 字段格式（2026-12 用 WebFetch 查证）：
# * models.dev  https://models.dev/api.json —— 顶层对象，键为厂商 id（如 "zhipuai"），值含 ``id``、``name``、``models``；
#   ``models`` 是以模型 id 为键的对象（键可含 "/" 与 "@"，且 ``models[k].id == k``）；每个模型的最大输出在
#   ``<厂商>.models[<模型 id>].limit.output``（正整数；同时有 ``limit.context``）。同一模型在不同转售厂商处上限可能不同。
# * OpenRouter  https://openrouter.ai/api/v1/models —— ``{"data": [...]}``；每项 ``id``（形如 "vendor/name"，免费版带 ":free" 之类后缀）、
#   ``name``，最大输出在 ``data[i].top_provider.max_completion_tokens``（可为 null）。（本次抓取时站点返回的是另一种形状，
#   代码只认上述文档字段，字段缺失即视为没有值。）
# ======================================================================================================================
CATALOG_TTL_SECONDS = 24 * 3600
CATALOG_TIMEOUT_SECONDS = 10.0
CATALOG_MAX_BYTES = 40 * 1024 * 1024        # models.dev 全量约 7 MB，给足余量
CATALOG_RETRY_SECONDS = 600.0               # 下载失败后这段时间内不再重试（否则批量测试时每个模型都会再下载一次）
CATALOG_USER_AGENT = "UniOne"
CATALOG_DEFAULT_URLS = {"models.dev": "https://models.dev/api.json", "openrouter": "https://openrouter.ai/api/v1/models"}
CATALOG_FILE = "online_catalog.json"
_CATALOG_LOCK = threading.Lock()
_CATALOG_MEM: dict = {}                      # 目录名 -> {"at": 抓取时刻, "rows": [[厂商, 模型键, 最大输出], ...]}（按 home 区分见 _mem_key）
_CATALOG_FAILED: dict = {}                   # (home, 目录名) -> 上次失败时刻


def reset_online_cache() -> None:
    """清空进程内的目录缓存与失败记录（测试用）。"""
    with _CATALOG_LOCK:
        _CATALOG_MEM.clear()
        _CATALOG_FAILED.clear()


def catalog_urls() -> dict[str, str]:
    """两个目录的地址。环境变量 ``UNIONE_CATALOG_URLS`` 可覆盖：``models.dev地址,openrouter地址``（某项留空即不查该目录）；
    变量存在但整体为空表示完全关闭联网查询（测试默认如此）。"""
    raw = os.environ.get("UNIONE_CATALOG_URLS")
    if raw is None:
        return dict(CATALOG_DEFAULT_URLS)
    parts = [x.strip() for x in raw.split(",")]
    names = list(CATALOG_DEFAULT_URLS)
    return {n: parts[i] for i, n in enumerate(names) if i < len(parts) and parts[i]}


def _fetch_json(url: str) -> object:
    """普通 GET（无任何凭据头）；会跟随重定向；回环地址不走环境代理。失败抛异常，由调用方吞掉。"""
    local = (urlsplit(url).hostname or "").lower() in _LOOPBACK
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if local else urllib.request.build_opener()
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": CATALOG_USER_AGENT, "Accept": "application/json"})
    with opener.open(request, timeout=CATALOG_TIMEOUT_SECONDS) as response:
        data = response.read(CATALOG_MAX_BYTES + 1)
    if len(data) > CATALOG_MAX_BYTES:
        raise ValueError("catalog too large")
    return json.loads(data.decode("utf-8"))


def _positive_int(value: object) -> int | None:
    """正整数（含整数值的浮点）；其余 ``None``。"""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and value >= 1 else None


def _rows_models_dev(doc: object) -> list[list]:
    """models.dev 的 ``<厂商>.models[<键>].limit.output`` / ``limit.context`` 抽成 ``[厂商 id, 模型键, 最大输出, 上下文]``（缺的为 ``None``）。"""
    rows: list[list] = []
    if not isinstance(doc, dict):
        return rows
    for vendor, entry in doc.items():
        models = entry.get("models") if isinstance(entry, dict) else None
        if not isinstance(models, dict):
            continue
        for key, model in models.items():
            limit = model.get("limit") if isinstance(model, dict) else None
            out = _positive_int(limit.get("output")) if isinstance(limit, dict) else None
            ctx = _positive_int(limit.get("context")) if isinstance(limit, dict) else None
            if out or ctx:
                rows.append([str(vendor), str(key), out, ctx])
    return rows


def _rows_openrouter(doc: object) -> list[list]:
    """OpenRouter 的 ``data[i].id``、``top_provider.max_completion_tokens``、``context_length``（缺则 ``top_provider.context_length``）
    抽成 ``[厂商前缀, 模型键, 最大输出, 上下文]``（缺的为 ``None``）。"""
    rows: list[list] = []
    items = doc.get("data") if isinstance(doc, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        top = item.get("top_provider")
        out = _positive_int(top.get("max_completion_tokens")) if isinstance(top, dict) else None
        ctx = _positive_int(item.get("context_length")) or (_positive_int(top.get("context_length")) if isinstance(top, dict) else None)
        if out or ctx:
            vendor, _, rest = item["id"].partition("/")
            rows.append([vendor, rest or item["id"], out, ctx])
    return rows


_ROW_PARSERS = {"models.dev": _rows_models_dev, "openrouter": _rows_openrouter}


def _catalog_rows(name: str, url: str, home) -> list[list]:
    """取某目录的精简行：进程内缓存 -> run/ 文件缓存（24 小时内）-> 下载。失败返回空（并在一段时间内不再重试）。"""
    from . import store   # 延迟导入，避免与 store 的循环依赖
    now = time.time()
    path = store.home_path(home) / "run" / CATALOG_FILE
    key = (str(path), name, url)
    with _CATALOG_LOCK:
        mem = _CATALOG_MEM.get(key)
        if mem and now - mem["at"] < CATALOG_TTL_SECONDS:
            return mem["rows"]
        try:
            disk = json.loads(path.read_text("utf-8"))
            cached = disk.get("catalogs", {}).get(name) if isinstance(disk, dict) else None
            if isinstance(cached, dict) and cached.get("url") == url and isinstance(cached.get("rows"), list) \
                    and 0 <= now - float(cached.get("at", 0)) < CATALOG_TTL_SECONDS:
                _CATALOG_MEM[key] = {"at": float(cached["at"]), "rows": cached["rows"]}
                return cached["rows"]
        except Exception:  # noqa: BLE001
            disk = None
        if now - _CATALOG_FAILED.get(key, -1e9) < CATALOG_RETRY_SECONDS:
            return []
        try:
            rows = _ROW_PARSERS[name](_fetch_json(url))
        except Exception:  # noqa: BLE001 - 联网失败/解析失败：静默跳过
            _CATALOG_FAILED[key] = now
            return []
        _CATALOG_MEM[key] = {"at": now, "rows": rows}
        try:
            catalogs = dict(disk.get("catalogs", {})) if isinstance(disk, dict) and isinstance(disk.get("catalogs"), dict) else {}
            catalogs[name] = {"url": url, "at": now, "rows": rows}
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"catalogs": catalogs}, ensure_ascii=False), "utf-8")
            os.replace(tmp, path)
        except OSError:
            pass
        return rows


def _norm_name(text: str) -> str:
    """名字规范化：小写，去掉所有空白与下划线。"""
    return re.sub(r"[\s_]+", "", (text or "").lower())


def _strip_prefix(name: str) -> str:
    """去掉 ``cn:`` 之类的前缀（第一个冒号及其之前）。"""
    return name.split(":", 1)[1] if ":" in name else name


def _lookup_rows(rows: list[list], wanted: str, vendor_hints: list[str], index: int = 2) -> int | None:
    """在一个目录的行里按规范化名字匹配数值（``index`` 2 为最大输出，3 为上下文）：厂商命中的优先；剩下的数值必须唯一，否则不取值。

    旧版缓存文件里的行只有 3 项（没有上下文），取 3 号位时视为没有值。
    """
    hits = []
    for row in rows:
        vendor, key = row[0], row[1]
        out = row[index] if len(row) > index else None
        if not out:
            continue
        if ":" in key.rsplit("/", 1)[-1]:   # OpenRouter 的 ":free" 之类变体不参与（上限常与正式版不同，会造成歧义）
            continue
        tail = key.rsplit("/", 1)[-1].split("@", 1)[0]
        if wanted in (_norm_name(key), _norm_name(tail)):
            hits.append((_norm_name(vendor), out))
    if not hits:
        return None
    if vendor_hints:
        preferred = [h for h in hits if any(len(v) >= 3 and (v == h[0] or v in h[0] or h[0] in v) for v in vendor_hints)]
        if preferred:
            hits = preferred
    values = {out for _, out in hits}
    return values.pop() if len(values) == 1 else None


def lookup_online_context(model_name: str, vendor: str | None = None, home=None) -> tuple[int, str] | None:
    """联网查公开模型目录里该模型的上下文上限（models.dev 的 ``limit.context``、OpenRouter 的 ``context_length``）。

    匹配规则与缓存同 :func:`lookup_online`（复用同一份目录缓存，不多发请求）。

    Returns:
        ``(上下文上限, 来源键)``；查不到、不唯一、下载失败均为 ``None``（从不抛异常）。
    """
    return lookup_online(model_name, vendor, home, index=3)


def lookup_online(model_name: str, vendor: str | None = None, home=None, index: int = 2) -> tuple[int, str] | None:
    """联网查公开模型目录里该模型的最大输出（先 models.dev，后 OpenRouter；前者有值就停）。

    匹配：先去掉 ``cn:`` 之类前缀，统一小写、去掉空白与下划线；与目录里的模型键整串或 “/” 之后的部分相等才算命中。
    能按 ``vendor`` 或名字里的厂商前缀（如 ``deepseek/xxx``）命中厂商时只看该厂商；之后命中的数值不唯一则不取值。

    Args:
        model_name: 上游真实模型名。
        vendor: 厂商/供应商名提示（可为空）。
        home: 数据目录（缓存放在其 ``run/`` 下）。
        index: 取行里的哪一项：2 最大输出（默认）、3 上下文（见 :func:`lookup_online_context`）。

    Returns:
        ``(最大输出, 来源键 "models.dev"|"openrouter")``；查不到、不唯一、下载失败均为 ``None``（从不抛异常）。
    """
    try:
        name = _strip_prefix((model_name or "").strip())
        wanted = _norm_name(name.rsplit("/", 1)[-1])
        if not wanted:
            return None
        hints = [h for h in (_norm_name(vendor or ""), _norm_name(name.rsplit("/", 1)[0]) if "/" in name else "") if h]
        for source, url in catalog_urls().items():
            value = _lookup_rows(_catalog_rows(source, url, home), wanted, hints, index)
            if value:
                return value, source
    except Exception:  # noqa: BLE001 - 联网查询永远是尽力而为
        return None
    return None


# ======================================================================================================================
# 最大输出“深度测量”
# 免费办法（报错解析、LiteLLM 参数表）测不出时，用户手动触发：发一次**流式**请求，让模型从 1 开始一直数数，
# 数到被上游按 max_tokens 截断为止，截断时的实际输出 token 数就是该模型的最大输出。有真实费用，所以只在手动确认后才发。
#
# 流式事件形状（逐字段核对来源）：
# * Anthropic Messages 流（https://docs.anthropic.com/en/api/messages-streaming ；LiteLLM
#   ``litellm/llms/anthropic/chat/handler.py`` 的 ``ModelResponseIterator._handle_message_delta``）：
#   ``event: message_delta`` / ``data: {"type":"message_delta","delta":{"stop_reason":"max_tokens"},"usage":{"output_tokens":N}}``，
#   usage 为累计值；文字在 ``content_block_delta`` 的 ``delta.text``（thinking 在 ``delta.thinking``）。
# * OpenAI Chat 流（https://platform.openai.com/docs/api-reference/chat-streaming ；LiteLLM
#   ``litellm_core_utils/streaming_handler.py`` 对 ``stream_options.include_usage`` 的处理）：
#   末个内容块 ``choices[0].finish_reason == "length"``（被 max_tokens 截断）；请求带 ``stream_options.include_usage=true`` 后，
#   紧随其后多一个 ``choices == []`` 的块，其 ``usage.completion_tokens`` 即实际输出 token 数；最后 ``data: [DONE]``。
# * OpenAI Responses 流（https://platform.openai.com/docs/api-reference/responses-streaming ；LiteLLM
#   ``types/llms/openai.py`` 的 ``ResponsesAPIStreamEvents``）：被截断时终结事件为 ``response.incomplete``，
#   ``response.incomplete_details.reason == "max_output_tokens"``；``response.usage.output_tokens`` 为实际输出；
#   正常结束为 ``response.completed``；文字在 ``response.output_text.delta`` 的 ``delta``。
# ======================================================================================================================
MEASURE_PROMPT = "从 1 开始逐行数数，每行只写一个数字，一直数下去，不得停止，不得添加任何其他文字。"
MEASURE_MAX_TOKENS = CALIBRATE_MAX_TOKENS   # 远大于任何已知上限；与校准同值，报错解析时同样排除“回显”
MEASURE_SECONDS = 2 * 3600                  # 单次测量的最长时长，到时自动停止并判为“未测出”
MEASURE_IDLE_SECONDS = 120.0                # 流式连接上超过这么久没有任何数据按失败处理
MEASURE_CHARS_PER_TOKEN = 3.0               # 用户可见进度里，用户尚未拿到 usage 时按“字符数 / 3”估算已输出 token
_TRUNCATED = {"anthropic": ("max_tokens",), "openai-chat": ("length",), "openai-responses": ("max_output_tokens",)}


class MeasureHandle:
    """一次深度测量的“遥控器”：取消/超时从别的线程调用 :meth:`abort`，进度由读流线程更新。

    Attributes:
        tokens: 已输出 token 数（拿到上游 usage 前是按字符数估的）。
        estimated: ``tokens`` 是否为估算值。
        reason: ``""``（未中止）/ ``"cancel"`` / ``"timeout"``。
    """

    def __init__(self) -> None:
        self.tokens = 0
        self.estimated = True
        self.reason = ""
        self._chars = 0
        self._sock = None
        self._lock = threading.Lock()

    def add_chars(self, count: int) -> None:
        """累加收到的文字字符数并更新估算进度（已拿到 usage 后不再改写）。"""
        self._chars += count
        if self.estimated:
            self.tokens = int(self._chars / MEASURE_CHARS_PER_TOKEN)

    def set_usage(self, tokens: int) -> None:
        """上游给出了实际输出 token 数：以它为准。"""
        self.tokens, self.estimated = tokens, False

    def attach(self, response) -> None:
        """记下响应底层的 socket，供 :meth:`abort` 立刻断开（取不到时只能等读超时）。"""
        try:
            sock = response.fp.raw._sock
        except Exception:  # noqa: BLE001 - 私有属性取不到只影响“立即断开”的速度
            sock = None
        with self._lock:
            self._sock = sock
            if self.reason:
                self._shutdown()

    def _shutdown(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def abort(self, reason: str = "cancel") -> None:
        """中止测量：记下原因并立刻断开连接（阻塞中的读会马上返回）。可重复调用，先到的原因生效。"""
        with self._lock:
            if not self.reason:
                self.reason = reason
            self._shutdown()


class MeasureResult(NamedTuple):
    """:func:`measure_max_output` 的结果。

    Attributes:
        outcome: ``filled``（测得上限）/ ``not_measured``（模型提前停止、拿不到 usage、超时等，不回填）/
            ``cancelled`` / ``error``（上游报错且解析不出上限）。
        max_output: ``filled`` 时的上限；其余为 ``None``。
        output_tokens: 实际输出 token 数（拿不到为 ``None``）。
        message: 给用户看的一句话（固定中文短语或遮蔽后的报错摘要，不含密钥）。
        context: 顺带解析出的上下文上限（只在报错里出现时有值；本函数不回填）。
    """

    outcome: str
    max_output: int | None
    output_tokens: int | None
    message: str
    context: int | None = None


def build_measure_request(protocol: str, base_url: str, model_name: str, api_key: str, max_tokens: int,
                          auth_style: str | None = DEFAULT_AUTH_STYLE) -> urllib.request.Request:
    """深度测量用的流式请求：协议与鉴权头和网关一致（复用 :func:`build_request`），只改提示词并打开流式。

    Args:
        protocol: 具体协议（含旧值 ``openai``）。
        base_url: 供应商地址（原值）。
        model_name: 上游真实模型名。
        api_key: 密钥（只进请求头，不进请求体）。
        max_tokens: 请求的最大输出（输出上限字段，Responses 为 ``max_output_tokens``）。
        auth_style: Anthropic 协议鉴权写法，与网关一致。

    Returns:
        可直接发送的 ``urllib`` 请求。

    Raises:
        ValueError: 协议不受支持。
    """
    base = build_request(protocol, base_url, model_name, api_key, max_tokens=max_tokens, auth_style=auth_style)
    protocol = LEGACY_PROTOCOLS.get(protocol, protocol)
    body = json.loads(base.data)
    if protocol == "openai-responses":
        body["input"] = MEASURE_PROMPT
    else:
        body["messages"] = [{"role": "user", "content": MEASURE_PROMPT}]
    body["stream"] = True
    if protocol == "openai-chat":
        body["stream_options"] = {"include_usage": True}   # 否则 OpenAI 兼容流不给 usage
    headers = {k: v for k, v in base.header_items()}
    headers["Accept"] = "text/event-stream"
    return urllib.request.Request(base.full_url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")


class _StreamState:
    """一次流式应答的累计状态（逐个 SSE 事件喂入）。"""

    def __init__(self, protocol: str, handle: MeasureHandle) -> None:
        self.protocol, self.handle = protocol, handle
        self.stop: str | None = None        # 停止原因（Anthropic stop_reason / Chat finish_reason / Responses incomplete reason 或 completed）
        self.usage: int | None = None       # 实际输出 token 数
        self.error: str = ""                # 流内 error 事件的原文（调用方遮蔽）
        self.done = False

    def _usage(self, value: object) -> None:
        if type(value) is int and value >= 0:
            self.usage = value
            self.handle.set_usage(value)

    def feed(self, data: dict) -> None:
        """处理一个 SSE data JSON。未知事件一律忽略（只取判定需要的字段）。"""
        kind = data.get("type")
        if isinstance(data.get("error"), (dict, str)) and kind in (None, "error"):
            err = data["error"]
            self.error = err.get("message", "") if isinstance(err, dict) else err
            return
        if self.protocol == "anthropic":
            if kind == "content_block_delta":
                delta = data.get("delta") or {}
                self.handle.add_chars(len(delta.get("text") or delta.get("thinking") or ""))
            elif kind == "message_delta":
                self.stop = (data.get("delta") or {}).get("stop_reason") or self.stop
                self._usage((data.get("usage") or {}).get("output_tokens"))
            elif kind == "message_stop":
                self.done = True
        elif self.protocol == "openai-chat":
            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                self.handle.add_chars(len(delta.get("content") or "") + len(delta.get("reasoning_content") or ""))
                if choice.get("finish_reason"):
                    self.stop = choice["finish_reason"]
            if isinstance(data.get("usage"), dict):
                self._usage(data["usage"].get("completion_tokens"))
        else:   # openai-responses
            if kind == "response.output_text.delta":
                self.handle.add_chars(len(data.get("delta") or ""))
            elif kind in ("response.completed", "response.incomplete"):
                resp = data.get("response") or {}
                self.stop = ((resp.get("incomplete_details") or {}).get("reason") if kind == "response.incomplete" else "completed") or "incomplete"
                self._usage((resp.get("usage") or {}).get("output_tokens"))
                self.done = True
            elif kind in ("response.failed", "error"):
                err = (data.get("response") or {}).get("error") or data.get("error") or {}
                self.error = (err.get("message") if isinstance(err, dict) else str(err)) or "failed"


def measure_max_output(protocol: str, base_url: str, model_name: str, api_key: str, handle: MeasureHandle, *,
                       auth_style: str | None = DEFAULT_AUTH_STYLE, max_tokens: int = MEASURE_MAX_TOKENS) -> MeasureResult:
    """发一次流式“持续数数”请求，按停止原因与实际输出 token 数判定模型的最大输出。从不抛异常。

    判定（第 3、4 条）：

    * 被上限截断（停止原因见上面各协议说明）且拿到实际输出 token 数且小于请求值 -> ``filled``，值为该 token 数。
    * 自然结束或其他停止原因（含上下文窗口耗尽）、拿不到 usage、流异常提前断开 -> ``not_measured``，不回填。
    * 上游直接报错：能解析出最大输出就 ``filled``；只解析出上下文上限时，按“上下文 - 1000”重试一次（只重试一次）；
      解析不出 -> ``error``，附遮蔽后的报错摘要。
    * ``handle.abort("cancel")`` -> ``cancelled``；``abort("timeout")`` -> ``not_measured``（超时）。

    Args:
        protocol: 具体协议。
        base_url: 供应商地址。
        model_name: 上游真实模型名。
        api_key: 密钥（只进请求头；返回值与进度里都没有它）。
        handle: 取消/进度遥控器。
        auth_style: Anthropic 协议鉴权写法。
        max_tokens: 请求的最大输出，默认 10,000,000。

    Returns:
        :class:`MeasureResult`。
    """
    protocol = LEGACY_PROTOCOLS.get(protocol, protocol)
    context: int | None = None
    sent = max_tokens
    for attempt in (0, 1):
        try:
            request = build_measure_request(protocol, base_url, model_name, api_key, sent, auth_style)
            response = _opener_for(base_url).open(request, timeout=MEASURE_IDLE_SECONDS)
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read(_CALIBRATE_PEEK).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                text = ""
            finally:
                exc.close()
            value = parse_max_output_limit(text, sent) if exc.code in (400, 413, 422) else None
            if value is not None:
                return MeasureResult("filled", value, None, t("上游报错中给出了上限 {value}", value=value), context)
            ctx = parse_context_limit(text) if exc.code in (400, 413, 422) else None
            context = ctx or context
            if attempt == 0 and ctx and ctx > 2000 and not handle.reason:
                sent = ctx - 1000   # 只有上下文上限：把请求值压到上下文以内再试一次，让上游暴露自己的输出上限
                continue
            summary = summarize_error(text, [api_key])
            return MeasureResult("error", None, None, (t("上游返回 HTTP {code}：{summary}", code=exc.code, summary=summary) if summary else t("上游返回 HTTP {code}", code=exc.code)), context)
        except Exception:  # noqa: BLE001 - 连不上/超时/地址非法/中途被取消
            return _aborted(handle) or MeasureResult("error", None, None, t("连不上上游或响应超时"), context)
        break
    state = _StreamState(protocol, handle)
    handle.attach(response)
    try:
        with response:
            for raw in response:   # 逐行读 SSE；abort() 断开 socket 后这里立刻抛错或结束
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    data = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(data, dict):
                    state.feed(data)
                if state.done and protocol != "openai-chat":
                    break
    except Exception:  # noqa: BLE001 - 流中途断开
        pass
    stopped = _aborted(handle)
    if stopped:
        return stopped
    if state.error:
        summary = summarize_error(state.error, [api_key])
        value = parse_max_output_limit(state.error, sent)
        if value is not None:
            return MeasureResult("filled", value, None, t("上游报错中给出了上限 {value}", value=value), context)
        return MeasureResult("error", None, None, (t("上游流内报错：{summary}", summary=summary) if summary else t("上游流内报错")), context)
    if state.stop in _TRUNCATED[protocol] and state.usage is not None and 1 <= state.usage < sent:
        return MeasureResult("filled", state.usage, state.usage, t("模型输出到 {usage} 个 token 时被上限截断", usage=state.usage), context)
    if state.stop in _TRUNCATED[protocol] and state.usage is None:
        return MeasureResult("not_measured", None, None, t("上游没有返回实际输出 token 数，无法确定上限"), context)
    return MeasureResult("not_measured", None, state.usage, t("模型提前停止，无法确定上限"), context)


def _aborted(handle: MeasureHandle) -> MeasureResult | None:
    """取消/超时导致的结束；没有中止返回 ``None``。"""
    if handle.reason == "cancel":
        return MeasureResult("cancelled", None, None, t("已取消，未回填"))
    if handle.reason == "timeout":
        return MeasureResult("not_measured", None, None, t("超过时限已自动停止，未测出"))
    return None
