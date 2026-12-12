"""探测失败后的“确定作废自动停用”判定（唯一决策点）。


只有两种失败属于“确定作废”，其余（超时、连接失败、5xx、429、额度不足……）一律只标不可用，
沿用健康监测的逐步拉长复查与自动恢复，永不停用：

* ``auth``：供应商返回认证失败（HTTP 401/403，或 ``err_kind == "auth"``）-> 停用**供应商**（密钥已失效）；
* ``model_missing``：上游 404 且应答体是“模型不存在”形态（:func:`unione_core.probe.is_model_not_found`）-> 停用**大模型**。

防误判规则（都在这里，调用方只负责“探测 -> 判因 -> 写状态 -> 调 :func:`check`”）：

1. **连续 2 次**：同一大模型连续 :data:`THRESHOLD` 次探测都得到同一作废原因才停用。次数记在 ``health.json``
   的该模型条目里（``dead_kind`` / ``dead_count``，规则见 :func:`unione_core.health.observe`）；成功、暂时性失败、
   换了原因都会让计数重新开始。单次 401 不停用，第二次可以是紧接着的复查或手动测试。
2. **24 小时豁免**：供应商/大模型上的 ``manual_enabled_at``（用户手动重新启用的时间）距今不足 24 小时，
   期间只标不可用，不再自动停用。
3. **鉴权方式未确认**：Anthropic 协议的供应商 ``auth_verified=false`` 时，一次 401/403 之后换另一种鉴权头再探一次
   （:func:`judge`）；另一种方式不是认证失败，就不算“认证失败”（不计数、不停用），两种都被拒才算。

停用 = 配置事务里把 ``enabled`` 置 false 并写 ``auto_disabled = {reason, at}``；不删任何数据、不动路由表成员
（已停用的项本来就不参与同步与路由）。同时在 ``health.json`` 的 ``events`` 追加 ``kind="auto_disabled"`` 事件。
用户手动重新启用时由 :mod:`unione_ctl.ops` 清除 ``auto_disabled`` 并记下 ``manual_enabled_at``。
"""

from __future__ import annotations

import logging
import os
import time

from . import health, models, store
from .probe import ProbeResult, call_prober, is_model_not_found

LOGGER = logging.getLogger("unione.autodisable")

THRESHOLD = 2                  # 连续多少次同一作废原因才停用
EXEMPT_SECONDS = 24 * 3600     # 手动重新启用后多久内不再自动停用
AUTH, MODEL_MISSING = "auth", "model_missing"
REASONS = (AUTH, MODEL_MISSING)


def cause_of(result: ProbeResult) -> str | None:
    """从一次探测结果判断是否属于“确定作废”。

    Args:
        result: 探测结果。

    Returns:
        ``"auth"``（401/403，额度类 403 除外）、``"model_missing"``（404 + 模型不存在形态），其余为 ``None``。
    """
    if result.ok:
        return None
    if result.model_missing or (result.status == 404 and is_model_not_found(result.detail or "")):
        return MODEL_MISSING
    if result.err_kind == "auth" or (result.status in (401, 403) and result.err_kind != "quota"):
        return AUTH
    return None


def judge(prober, job: tuple, result: ProbeResult, timeout: float) -> str | None:
    """判定本次探测的作废原因；鉴权方式未确认时先换一种鉴权头复测。

    Args:
        prober: 探测函数（签名同 :func:`unione_core.probe.probe`）。
        job: ``(协议, 地址, 模型名, 密钥, 鉴权写法, 鉴权是否已确认)``；后两项可缺省（缺省视为已确认）。
        result: 已得到的探测结果。
        timeout: 复测超时秒数。

    Returns:
        ``"auth"`` / ``"model_missing"`` / ``None``。复测抛异常按“无结论”处理（返回 ``None``，不停用）。
    """
    cause = cause_of(result)
    if cause != AUTH:
        return cause
    protocol, base_url, name, api_key, *rest = job
    style = rest[0] if rest else None
    verified = rest[1] if len(rest) > 1 else True
    if verified is not False or models.canonical_protocol(protocol) != "anthropic":
        return cause
    other = next((s for s in models.AUTH_STYLES if s != (style or "x-api-key")), None)
    try:
        again = call_prober(prober, (protocol, base_url, name, api_key, other), timeout)
    except Exception as exc:  # noqa: BLE001 - 复测失败只是没有结论，宁可不停用
        LOGGER.warning("auth style re-probe failed: %s", type(exc).__name__)
        return None
    return AUTH if cause_of(again) == AUTH else None


def _target(config: dict, model_id: str, cause: str, now: float) -> tuple[dict, dict, dict] | None:
    """返回 ``(被停用的对象, 供应商, 大模型)``；对象已停用、不存在或在 24 小时豁免内则 ``None``。"""
    model = next((m for m in config.get("models", []) if m["id"] == model_id), None)
    provider = next((p for p in config.get("providers", []) if model and p["id"] == model["provider_id"]), None)
    if model is None or provider is None:
        return None
    target = provider if cause == AUTH else model
    if not target.get("enabled"):
        return None
    manual = health.parse_ts(target.get("manual_enabled_at"))
    if manual is not None and now - manual < EXEMPT_SECONDS:
        return None
    return target, provider, model


def check(home: str | os.PathLike[str] | None, model_id: str, entry: object, now: float | None = None) -> bool:
    """按 ``health.json`` 里该模型条目的连续计数决定是否自动停用（达到 :data:`THRESHOLD` 才动手）。

    调用时机：探测/测试结果写入 ``health.json`` 之后。从不抛异常（失败只记日志，下一轮探测再判）。

    Args:
        home: 数据目录。
        model_id: 大模型 id。
        entry: ``health.update`` 返回文档里该模型的条目。
        now: 当前 Unix 秒（测试注入）。

    Returns:
        是否真的执行了停用。
    """
    try:
        if not isinstance(entry, dict) or entry.get("state") != health.UNAVAILABLE:
            return False
        cause, count = entry.get("dead_kind"), entry.get("dead_count")
        if cause not in REASONS or type(count) is not int or count < THRESHOLD:
            return False
        moment = time.time() if now is None else now
        if _target(store.read(home), model_id, cause, moment) is None:
            return False
        names: dict = {}

        def mutate(config: dict) -> None:
            found = _target(config, model_id, cause, moment)   # 事务内再确认一次（读到现在之间可能被用户改过）
            if found is None:
                return
            target, provider, model = found
            stamp = models.utc_now()
            target["enabled"] = False
            target["auto_disabled"] = {"reason": cause, "at": stamp}
            if target is provider:   # 大模型条目没有 updated_at 字段
                provider["updated_at"] = stamp
            names["label"] = (provider["name"], model["name"] if cause == MODEL_MISSING else "")

        store.update(mutate, home=home)
        if "label" not in names:
            return False
        label = names["label"]
        health.update(lambda doc: health.append_event(doc, model_id, label, cause, "auto_disabled", health.iso(moment)), home)
        LOGGER.warning("auto-disabled %s (%s)", label[0] + (" / " + label[1] if label[1] else ""), cause)
        return True
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("auto-disable check failed: %s", type(exc).__name__)
        return False
