"""配置读写适配层：供应商/大模型/路由的校验、变更函数与响应视图。

核心库没有“供应商/大模型 CRUD”，这里按契约在 ``store`` 的事务内做变更；
最终仍由 ``models.validate_config`` 兜底校验（失败 -> 422，配置不变）。

约定：变更函数 ``mutate_*`` 形如 ``fn(config, secrets_doc)``，在 ``store._update_pair`` 的锁内原地修改；
业务错误抛 :class:`ApiError`，事务随之放弃。视图函数 ``*_view`` 只读，输出不含密钥原文
（供应商密钥只给等长打码值）。
"""

from __future__ import annotations

from unione_core.i18n import localize, t

import copy
import logging
import re
import secrets as _rand
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from unione_core import health, maxsrc, models, probe, scanner, snippets, store, sync, tool_detectors
from unione_core.models import SERVICE_NAMES, normalize_url, utc_now

from .errors import ApiError, invalid, not_found

LOG = logging.getLogger("unione.ctl.ops")

PROVIDER_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
# 协议输入可选 auto（自动发现）+ 三种具体协议；auto 探测后落成具体协议存储。
PROTOCOLS = models.PROTOCOLS
AUTO_PROTOCOL = "auto"
BASE_PARAMS = ("context_tokens", "max_output_tokens", "timeout_seconds")
CHAT_PARAM = "use_chat_completions_api"


# =========================================================================== 输入校验

def check_unknown(body: dict, allowed: set[str]) -> None:
    """请求体含契约外字段时 422（防止偷塞 review 等内部字段）。"""
    extra = sorted(set(body) - allowed)
    if extra:
        raise invalid(t("不支持的字段：{field}", field=extra[0]), extra[0])


def need_str(body: dict, field: str, required: bool = True) -> str | None:
    """取非空字符串字段；必填缺失或类型不符 422。"""
    if field not in body or body[field] is None:
        if required:
            raise invalid(t("缺少必填字段 {field}", field=field), field)
        return None
    value = body[field]
    if not isinstance(value, str) or not value.strip():
        raise invalid(t("{field} 必须是非空字符串", field=field), field)
    return value


def need_bool(body: dict, field: str) -> bool | None:
    """取可选布尔字段；类型不符 422。"""
    if field not in body or body[field] is None:
        return None
    if type(body[field]) is not bool:
        raise invalid(t("{field} 必须是布尔值", field=field), field)
    return body[field]


def check_provider_name(name: str) -> str:
    """供应商名须匹配 ``[a-z0-9_-]{1,32}``。"""
    if not PROVIDER_NAME.fullmatch(name):
        raise invalid(t("供应商名只能由小写字母、数字、下划线、连字符组成，长度 1~32"), "name")
    return name


def check_protocol(value: object, allow_auto: bool = False) -> str:
    """校验协议并规整为当前枚举。

    Args:
        value: 请求里的协议值；旧值 ``openai`` 规整为 ``openai-chat``。
        allow_auto: 是否接受 ``auto``（自动发现；原样返回，由调用方负责探测落成具体协议）。

    Raises:
        ApiError: 422 invalid，不是 anthropic / openai-chat / openai-responses（或 auto）。
    """
    if allow_auto and value == AUTO_PROTOCOL:
        return AUTO_PROTOCOL
    if not isinstance(value, str) or models.canonical_protocol(value) not in PROTOCOLS:
        raise invalid(t("协议必须是 auto、anthropic、openai-chat 或 openai-responses") if allow_auto
                      else t("协议必须是 anthropic、openai-chat 或 openai-responses"), "protocol")
    return models.canonical_protocol(value)


# 自动发现失败原因 -> 给使用者看的中文（固定短语，不含上游正文与密钥）
_DISCOVER_FAIL = {
    "auth": "上游拒绝了这个密钥（401/403），无法自动识别协议，请检查密钥或手动选择协议",
    "connect": "连不上该访问地址，无法自动识别协议，请检查地址与网络",
    "timeout": "访问该地址超时，无法自动识别协议，请稍后重试或手动选择协议",
    "not_found": "无法自动识别协议（三种协议的接口都没有响应），请手动选择协议",
}


def resolve_protocol(base_url: str, api_key: str, requested: object) -> str:
    """把请求里的协议落成具体协议；``auto``（或未传）时联网自动发现。

    手选协议直接采用，不探测、不自动切换；自动发现按
    :func:`unione_core.probe.discover_protocol` 的顺序探测，全部不命中则 422 且不保存任何内容。

    Args:
        base_url: 访问地址（原值）。
        api_key: 密钥（只进请求头，不进错误信息）。
        requested: 请求体里的 protocol；``None`` 视同 ``auto``。

    Raises:
        ApiError: 422 invalid（协议值非法）；422 ``protocol_undetected``（自动发现失败，消息按原因）。
    """
    if requested is None:
        requested = AUTO_PROTOCOL
    protocol = check_protocol(requested, allow_auto=True)
    if protocol != AUTO_PROTOCOL:
        return protocol
    found, kind = probe.discover_protocol(base_url, api_key)   # Anthropic 鉴权写法未知：内部逐种试
    if found is None:
        raise ApiError(422, "protocol_undetected", t(_DISCOVER_FAIL.get(kind or "", _DISCOVER_FAIL["not_found"])), "protocol")
    return found


def check_base_url(value: str) -> str:
    """校验访问地址并返回规范化键（保存时仍存原值）。"""
    try:
        return normalize_url(value)
    except models.ValidationError as exc:
        raise invalid(t("访问地址非法：{reason}", reason=exc), "base_url") from None


def default_params(protocol: str) -> dict:
    """新大模型的默认参数：键集合随协议。"""
    params: dict[str, Any] = {key: None for key in BASE_PARAMS}
    if models.is_chat_protocol(protocol):   # 仅 Chat 协议有该参数
        params[CHAT_PARAM] = True
    return params


def merge_params(protocol: str, current: dict, patch: object) -> dict:
    """把请求里的 params 合并进现有参数：传入的键整体覆盖，null 表示清除（恢复默认）。

    Raises:
        ApiError: patch 不是对象、键与协议不符、取值非法（422 invalid，field=params.<键>）。
    """
    if not isinstance(patch, dict):
        raise invalid(t("params 必须是对象"), "params")
    allowed = set(default_params(protocol))
    result = dict(current)
    for key, value in patch.items():
        if key not in allowed:
            raise invalid(t("参数 {key} 与供应商协议 {protocol} 不符", key=key, protocol=protocol), f"params.{key}")
        if key == CHAT_PARAM:
            if value is None:
                value = True
            elif type(value) is not bool:
                raise invalid(t("{key} 必须是布尔值", key=key), f"params.{key}")
        elif value is not None:
            limit = (1, 3600) if key == "timeout_seconds" else (1, None)
            if type(value) is not int or value < limit[0] or (limit[1] is not None and value > limit[1]):
                message = (t("{key} 必须是 {low}~{high} 的整数", key=key, low=limit[0], high=limit[1]) if limit[1]
                           else t("{key} 必须是 {low} 以上 的整数", key=key, low=limit[0]))
                raise invalid(message, f"params.{key}")
        result[key] = value
    return result


def check_model_name(name: str) -> str:
    """大模型名：非空，且不能以 ``[1m]`` 结尾；冒号原样保留。"""
    if name.endswith("[1m]"):
        raise invalid(t("大模型名不能以 [1m] 结尾"), "name")
    return name


# =========================================================================== 查找工具

def find_provider(config: dict, provider_id: str) -> dict:
    """按 id 找供应商，没有则 404。"""
    for provider in config["providers"]:
        if provider["id"] == provider_id:
            return provider
    raise not_found(t("供应商不存在"))


def find_model(config: dict, model_id: str) -> dict:
    """按 id 找大模型，没有则 404。"""
    for model in config["models"]:
        if model["id"] == model_id:
            return model
    raise not_found(t("大模型不存在"))


def _new_id(prefix: str, nbytes: int, used: set[str]) -> str:
    """生成不冲突的随机 id（供应商 p_+8 位、大模型 m_+10 位十六进制）。"""
    while True:
        value = prefix + _rand.token_hex(nbytes)
        if value not in used:
            return value


def _identity_taken(config: dict, secret_doc: dict, key: str, api_key: str | None, skip_id: str | None = None) -> bool:
    """是否已有其他供应商与给定的“规范化访问地址 + 密钥”完全相同。

    供应商身份 = 访问地址 + 密钥；只有地址相同、密钥不同的允许并存。

    Args:
        config: 配置。
        secret_doc: secrets 文档（取各供应商密钥）。
        key: 规范化访问地址。
        api_key: 密钥原文。
        skip_id: 编辑时排除自身。

    Returns:
        是否重复。
    """
    keys = secret_doc.get("providers") or {}
    return any(normalize_url(p["base_url"]) == key and (keys.get(p["id"]) or {}).get("api_key") == api_key
               for p in config["providers"] if p["id"] != skip_id)


# =========================================================================== 供应商变更

def mutate_add_provider(body: dict, out: dict) -> Callable[[dict, dict], None]:
    """ 新增供应商（直接 confirmed）。结果写入 ``out["id"]``。"""
    name = check_provider_name(need_str(body, "name") or "")
    base_url = need_str(body, "base_url") or ""
    key = check_base_url(base_url)
    api_key = need_str(body, "api_key") or ""
    # 协议缺省/auto -> 自动发现并存具体协议（在取锁之前联网，失败不保存任何东西）
    protocol = resolve_protocol(base_url, api_key, body.get("protocol"))
    enabled = need_bool(body, "enabled")
    # 先判定鉴权写法（x-api-key 被 401/403 拒绝再试 bearer），后续检测都用同一种写法；
    # 判定不出（网络/两种都被拒）时用默认 x-api-key 并记“未确认”，启动后的检测会再试。
    detected_style = _detect_auth(protocol, base_url, None, api_key)
    auth_style = detected_style or probe.DEFAULT_AUTH_STYLE
    protocols = _detect(base_url, protocol, api_key, None, auth_style=auth_style)   # 同样在取锁之前联网；失败只记未检测

    def mutate(config: dict, secret_doc: dict) -> None:
        if any(p["name"] == name for p in config["providers"]):
            raise invalid(t("供应商名已存在"), "name")
        if _identity_taken(config, secret_doc, key, api_key):
            raise ApiError(422, "duplicate_address", t("该供应商已存在（访问地址与密钥都相同）"), "base_url")
        provider_id = _new_id("p_", 4, {p["id"] for p in config["providers"]})
        now = utc_now()
        config["providers"].append({
            "id": provider_id, "name": name, "base_url": base_url, "secret_ref": f"provider:{provider_id}",
            "protocol": protocol, "enabled": True if enabled is None else enabled, "review": "confirmed",
            "source_files": [], "created_at": now, "updated_at": now,
            "protocols": protocols,   #
            "auth_style": auth_style, "auth_verified": detected_style is not None})   #
        secret_doc["providers"][provider_id] = {"api_key": api_key}
        models.remember_name(config, base_url, name)   # 手动添加时填的名字也按地址记下
        out["id"] = provider_id

    return mutate


def mutate_edit_provider(provider_id: str, body: dict) -> Callable[[dict, dict], None]:
    """ 编辑/停用供应商；改协议时名下大模型的协议专属参数重置。"""
    name = need_str(body, "name", required=False)
    base_url = need_str(body, "base_url", required=False)
    api_key = need_str(body, "api_key", required=False)
    # 编辑时 auto 已由路由层探测落成具体协议，这里只接受具体协议
    protocol = check_protocol(body["protocol"]) if body.get("protocol") is not None else None
    enabled = need_bool(body, "enabled")
    if name is not None:
        check_provider_name(name)
    key = check_base_url(base_url) if base_url is not None else None
    if all(v is None for v in (name, base_url, api_key, protocol, enabled)):
        raise invalid(t("没有可修改的字段"))

    def mutate(config: dict, secret_doc: dict) -> None:
        provider = find_provider(config, provider_id)
        old_name, old_url = provider["name"], provider["base_url"]   # 判断是否要记名称锚定
        if name is not None:
            if any(p["name"] == name for p in config["providers"] if p["id"] != provider_id):
                raise invalid(t("供应商名已存在"), "name")
            provider["name"] = name
        if base_url is not None or api_key is not None:
            # 用编辑后的最终地址与密钥判重
            final_key = key if base_url is not None else normalize_url(provider["base_url"])
            final_secret = api_key if api_key is not None else (secret_doc["providers"].get(provider_id) or {}).get("api_key")
            if _identity_taken(config, secret_doc, final_key, final_secret, provider_id):
                raise ApiError(422, "duplicate_address", t("该供应商已存在（访问地址与密钥都相同）"), "base_url")
        if base_url is not None:
            if base_url != provider["base_url"]:   # 地址变了，旧的检测结果作废，保存后重新检测
                provider["protocols"] = models.default_protocols(provider["protocol"], base_url)
                provider["auth_verified"] = False   # 换了上游，鉴权写法需重新确认
                _drop_model_protocols(config, provider_id)   # 模型级结果随地址作废
            provider["base_url"] = base_url
        if api_key is not None:
            secret_doc["providers"][provider_id] = {"api_key": api_key}
            provider["auth_verified"] = False   # 换了密钥（可能换了来源），重新确认
        if protocol is not None and protocol != provider["protocol"]:
            provider["protocol"] = protocol
            provider["protocols"] = models.default_protocols(protocol, provider["base_url"])
            provider["auth_verified"] = protocol != "anthropic"
            if protocol != "anthropic":
                provider["auth_style"] = "bearer"   # OpenAI 协议恒为 Bearer
            _drop_model_protocols(config, provider_id)
            for model in config["models"]:
                if model["provider_id"] == provider_id:
                    model["params"] = _reset_protocol_params(protocol, model["params"])
        if enabled is not None:
            apply_enabled(provider, enabled)
        #  * 改了名字 -> 最终地址记新名字；同一次编辑还改了地址时，旧地址也记新名字（这个地址上的供应商是用户改过名的）；
        #  * 只改地址、旧地址记过名字 -> 新地址也记当前名字，旧地址的记录保留；
        #  * 只改地址、旧地址没记过（名字是扫描起的） -> 不记，新地址仍按扫描规则起名。
        if provider["name"] != old_name:
            models.remember_name(config, provider["base_url"], provider["name"])
            if provider["base_url"] != old_url:
                models.remember_name(config, old_url, provider["name"])
        elif provider["base_url"] != old_url and models.anchored_name(config, old_url) is not None:
            models.remember_name(config, provider["base_url"], provider["name"])
        provider["updated_at"] = utc_now()

    return mutate


def apply_enabled(item: dict, enabled: bool) -> None:
    """手动改启用状态（供应商/大模型通用）：值有变化时清除 ``auto_disabled``；变为启用时记下 ``manual_enabled_at``。

    用户手动重新启用后，24 小时内不再被自动停用（见 :mod:`unione_core.autodisable`）。
    值没有变化（如对已自动停用的项再次提交“停用”）时保持原样，原因标记仍在。

    Args:
        item: 供应商或大模型条目（原地修改）。
        enabled: 目标启用状态。
    """
    if item["enabled"] != enabled:
        item.pop("auto_disabled", None)
        if enabled:
            item["manual_enabled_at"] = utc_now()
    item["enabled"] = enabled


def _drop_model_protocols(config: dict, provider_id: str) -> None:
    """删掉该供应商名下全部模型的模型级 ``protocols``（地址/协议变了，旧结果不再可信，回退为“按供应商推断”，保存后重新检测）。

    原地修改。
    """
    for model in config["models"]:
        if model["provider_id"] == provider_id:
            model.pop("protocols", None)


def _reset_protocol_params(protocol: str, params: dict) -> dict:
    """改协议后的参数：改 Anthropic / OpenAI Responses 丢弃 use_chat_completions_api；改 OpenAI Chat 补默认 true。"""
    result = {key: params.get(key) for key in BASE_PARAMS}
    if models.is_chat_protocol(protocol):
        result[CHAT_PARAM] = params.get(CHAT_PARAM, True)
    return result


def mutate_delete_provider(provider_id: str, out: dict) -> Callable[[dict, dict], None]:
    """ 删除供应商及其名下大模型（同时从全部大模型服务移除，并删掉其密钥）。"""
    def mutate(config: dict, secret_doc: dict) -> None:
        find_provider(config, provider_id)
        removed = [m["id"] for m in config["models"] if m["provider_id"] == provider_id]
        config["providers"] = [p for p in config["providers"] if p["id"] != provider_id]
        config["models"] = [m for m in config["models"] if m["provider_id"] != provider_id]
        for service in SERVICE_NAMES:
            config["routes"][service] = [mid for mid in config["routes"][service] if mid not in removed]
        secret_doc["providers"].pop(provider_id, None)
        out["removed_models"] = removed

    return mutate


# =========================================================================== 大模型变更

def mutate_add_model(body: dict, out: dict) -> Callable[[dict, dict], None]:
    """ 新增大模型（不自动加入任何大模型服务，故此时不产生网关部署）。

    review：手工新建的大模型一律 confirmed（契约）。
    所属供应商为待确认时，同一次变更中先把供应商置已确认，
    再创建已确认大模型（满足“供应商待确认则其名下大模型必待确认”不变式）；该供应商名下
    其他扫描来的待确认大模型保持 pending，不触发默认归属；供应商已确认时行为不变。
    """
    provider_id = need_str(body, "provider_id") or ""
    name = check_model_name(need_str(body, "name") or "")
    patch = body.get("params")
    enabled = need_bool(body, "enabled")
    if patch is not None and not isinstance(patch, dict):
        raise invalid(t("params 必须是对象"), "params")

    def mutate(config: dict, _secret_doc: dict) -> None:
        provider = find_provider(config, provider_id)
        if any(m["provider_id"] == provider_id and m["name"] == name for m in config["models"]):
            raise invalid(t("同一供应商下大模型名已存在"), "name")
        if provider["review"] != "confirmed":
            # 供应商与手工新增的模型一并保存为已确认
            provider["review"] = "confirmed"
            provider["updated_at"] = models.utc_now()
        params = merge_params(provider["protocol"], default_params(provider["protocol"]), patch or {})
        model_id = _new_id("m_", 5, {m["id"] for m in config["models"]})
        config["models"].append({
            "id": model_id, "provider_id": provider_id, "name": name, "params": params,
            "enabled": True if enabled is None else enabled,
            "review": "confirmed", "tier_hints": []})
        out["id"] = model_id

    return mutate


def mutate_add_listed_models(provider_id: str, listed: list[dict], out: dict) -> Callable[[dict, dict], None]:
    """把上游列出的模型一次性建为该供应商的大模型（直接启用）。

    只新增、不改已有：同一供应商下已有的同名模型跳过；上下文/最大输出取上游给的值（没给则 null）。
    不加入任何大模型服务（用不用由使用者在路由页自己选）。新增的 id 写入 ``out["ids"]``，
    新增数写入 ``out["added"]``，跳过数写入 ``out["skipped"]``。

    Args:
        provider_id: 供应商 id。
        listed: :func:`unione_core.probe.list_models` 的 ``models``。
        out: 结果输出。

    Raises:
        ApiError: 404，供应商已不存在（事务内抛出，随之放弃）。
    """
    def mutate(config: dict, _secret_doc: dict) -> None:
        provider = find_provider(config, provider_id)
        have = {m["name"] for m in config["models"] if m["provider_id"] == provider_id}
        used = {m["id"] for m in config["models"]}
        ids: list[str] = []
        for item in listed:
            if item["name"] in have:
                continue
            params = default_params(provider["protocol"])
            params["context_tokens"] = item.get("context_tokens")
            params["max_output_tokens"] = item.get("max_output_tokens")
            model_id = _new_id("m_", 5, used)
            used.add(model_id)
            have.add(item["name"])
            config["models"].append({"id": model_id, "provider_id": provider_id, "name": item["name"],
                                     "params": params, "enabled": True, "review": "confirmed", "tier_hints": []})
            ids.append(model_id)
        out["ids"], out["added"], out["skipped"] = ids, len(ids), len(listed) - len(ids)

    return mutate


def mutate_edit_model(model_id: str, body: dict) -> Callable[[dict, dict], None]:
    """ 编辑/停用大模型；params 按键合并，null 清除。"""
    name = need_str(body, "name", required=False)
    enabled = need_bool(body, "enabled")
    patch = body.get("params")
    if name is not None:
        check_model_name(name)
    if patch is not None and not isinstance(patch, dict):
        raise invalid(t("params 必须是对象"), "params")
    if name is None and enabled is None and patch is None:
        raise invalid(t("没有可修改的字段"))

    def mutate(config: dict, _secret_doc: dict) -> None:
        model = find_model(config, model_id)
        provider = find_provider(config, model["provider_id"])
        if name is not None:
            if any(m["provider_id"] == model["provider_id"] and m["name"] == name
                   for m in config["models"] if m["id"] != model_id):
                raise invalid(t("同一供应商下大模型名已存在"), "name")
            if name != model["name"]:
                model.pop("protocols", None)   # 改了模型名，旧的模型级协议结果作废
            model["name"] = name
        if patch is not None:
            model["params"] = merge_params(provider["protocol"], model["params"], patch)
        if enabled is not None:
            apply_enabled(model, enabled)

    return mutate


def mutate_delete_model(model_id: str) -> Callable[[dict, dict], None]:
    """ 删除大模型并从全部大模型服务移除。"""
    def mutate(config: dict, _secret_doc: dict) -> None:
        find_model(config, model_id)
        config["models"] = [m for m in config["models"] if m["id"] != model_id]
        for service in SERVICE_NAMES:
            config["routes"][service] = [mid for mid in config["routes"][service] if mid != model_id]

    return mutate


# =========================================================================== 路由变更

def check_service(name: str) -> str:
    """大模型服务名须是四个固定值之一，否则 404。"""
    if name not in SERVICE_NAMES:
        raise not_found(t("大模型服务名不存在"))
    return name


def confirmed_ids(config: dict) -> set[str]:
    """全部大模型 id（函数名为兼容保留：取消“确认”后，存在即有效）。"""
    return {m["id"] for m in config["models"]}


def mutate_policy(mode: str) -> Callable[[dict], None]:
    """ 切换全局策略。"""
    def mutate(config: dict) -> None:
        config["policy"]["mode"] = mode

    return mutate


def mutate_members(name: str, members: list[str]) -> Callable[[dict], None]:
    """ 整体替换某大模型服务的成员（顺序即路由顺序）。"""
    def mutate(config: dict) -> None:
        if len(set(members)) != len(members):
            raise invalid(t("成员含重复的大模型"), "members")
        known = confirmed_ids(config)
        for model_id in members:
            if model_id not in known:
                raise invalid(t("成员必须是已存在的大模型"), "members")  #
        config["routes"][name] = list(members)

    return mutate


def reorder_pin(config: dict, name: str, model_id: str) -> list[str] | None:
    """ 返回置顶后的成员顺序；已在第 1 位返回 None（无变化）。

    Raises:
        ApiError: 404 大模型不在该服务名下。
    """
    members = config["routes"][name]
    if model_id not in members:
        raise not_found(t("该大模型不在此大模型服务下"))
    if members[0] == model_id:
        return None
    return [model_id] + [m for m in members if m != model_id]


def append_member(config: dict, name: str, model_id: str) -> list[str]:
    """ 返回追加后的成员顺序。

    Raises:
        ApiError: 404 大模型不存在；422 duplicate_member。
    """
    find_model(config, model_id)  # 不再要求“已确认”，仅要求存在
    if model_id in config["routes"][name]:
        raise ApiError(422, "duplicate_member", t("该大模型已在此大模型服务下"), "model_id")
    return config["routes"][name] + [model_id]


def remove_member(config: dict, name: str, model_id: str) -> list[str]:
    """ 返回移除后的成员顺序；不在其中 404。"""
    if model_id not in config["routes"][name]:
        raise not_found(t("该大模型不在此大模型服务下"))
    return [m for m in config["routes"][name] if m != model_id]


# =========================================================================== 视图

def health_view(health_doc: dict, model_id: str, detail: bool = False) -> dict:
    """可用状态对象 ``{state, reason, reason_kind, since}``（detail 时另含 updated_at、last_probe_at）。

    没有记录视为 unknown（未检测）。
    """
    entry = (health_doc.get("models") or {}).get(model_id) or {}
    # 新增可选 detail（供应商报错摘要，已遮密钥）；旧数据没有该字段按空串。
    text = entry.get("detail")   # 注意：形参 detail 是“是否带时间字段”，不能与这里同名
    view = {"state": entry.get("state", "unknown"), "reason": localize(entry.get("reason") or ""),
            "reason_kind": entry.get("reason_kind"), "since": entry.get("since"),
            "detail": text if isinstance(text, str) else ""}
    if detail:
        view["updated_at"] = entry.get("updated_at")
        view["last_probe_at"] = entry.get("last_probe_at")
    return view


def model_unavailable_events(health_doc: dict, within_seconds: float = 300.0, limit: int = 20,
                             now: float | None = None) -> list[dict]:
    """概览 ``events`` 里的 ``model_unavailable`` 事件（旧到新）。

    来源是 ``health.json`` 的 ``events``（模型从可用/未知变为不可用时记一条，同一次持续不可用只记一次）；
    只返回最近 ``within_seconds`` 秒内的，避免菜单栏刚启动时重放旧事件。

    Args:
        health_doc: ``health.read`` 的结果。
        within_seconds: 时间窗（秒）。
        limit: 最多返回条数（取最新的）。
        now: 当前 Unix 秒（测试注入），默认系统时钟。

    Returns:
        ``[{"id": "mu:<单调号>", "kind": "model_unavailable", "ts", "service": "", "provider", "model",
        "detail", "reason"}]``；``detail``/``reason`` 已在入库时遮过密钥，``detail`` 缺失时为空串。
    """
    moment = time.time() if now is None else now
    out = []
    for item in health_doc.get("events") or []:
        if item.get("kind") == "auto_disabled":   # 自动停用事件另走 auto_disabled_events
            continue
        stamp = health.parse_ts(item.get("ts"))
        if stamp is None or moment - stamp > within_seconds:
            continue
        out.append({"id": f"mu:{item['id']}", "kind": "model_unavailable", "ts": item.get("ts"), "service": "",
                    "provider": str(item.get("provider") or ""), "model": str(item.get("model") or ""),
                    "detail": str(item.get("detail") or ""), "reason": localize(str(item.get("reason") or ""))})
    return out[-limit:]


def auto_disabled_events(health_doc: dict, within_seconds: float = 300.0, limit: int = 20,
                         now: float | None = None) -> list[dict]:
    """概览 ``events`` 里的 ``auto_disabled`` 事件（旧到新）。

    来源是 ``health.json`` 的 ``events`` 中 ``kind == "auto_disabled"`` 的条目；只返回最近 ``within_seconds`` 秒内的。

    Returns:
        ``[{"id": "ad:<单调号>", "kind": "auto_disabled", "ts", "service": "", "provider", "model", "reason"}]``；
        ``reason`` 为 ``auth``（密钥已失效，``model`` 为空串）或 ``model_missing``（模型不存在）；不含报错原文。
    """
    moment = time.time() if now is None else now
    out = []
    for item in health_doc.get("events") or []:
        stamp = health.parse_ts(item.get("ts"))
        if item.get("kind") != "auto_disabled" or stamp is None or moment - stamp > within_seconds:
            continue
        out.append({"id": f"ad:{item['id']}", "kind": "auto_disabled", "ts": item.get("ts"), "service": "",
                    "provider": str(item.get("provider") or ""), "model": str(item.get("model") or ""),
                    "reason": str(item.get("reason") or "")})
    return out[-limit:]


def enabled_effective(model: dict, provider: dict) -> bool:
    """已启用且所属供应商已启用（与同步器 ``desired`` 的参与条件一致）。"""
    return model["enabled"] and provider["enabled"]


def provider_protocols(provider: dict) -> dict:
    """供应商的两列协议信息（深拷贝）；没有该字段（尚未迁移的数据）时按当前协议补默认值。

    """
    value = provider.get("protocols")
    return copy.deepcopy(value) if isinstance(value, dict) else models.default_protocols(provider["protocol"], provider["base_url"])


def _detect(base_url: str, protocol: str, api_key: str, model_name: str | None, prober=None,
            auth_style: str | None = None) -> dict:
    """双协议检测的唯一调用点（测试夹具把它替换成离线桩，避免单元测试访问任何地址）。

    联网失败不抛错，结果为“未检测”。``auth_style`` 是 Anthropic 协议的鉴权写法
``None`` 表示未知、逐种试。
    """
    kwargs = {"prober": prober} if prober is not None else {}
    if auth_style:
        kwargs["auth_style"] = auth_style
    return probe.detect_protocols(base_url, protocol, api_key, model_name, **kwargs)


def _detect_auth(protocol: str, base_url: str, model_name: str | None, api_key: str, prober=None) -> str | None:
    """鉴权写法检测的唯一调用点（测试夹具替换成离线桩）。

    先 x-api-key，被 401/403 拒绝再 bearer；OpenAI 协议恒为 bearer；
    没有结论（网络失败、两种都被拒）返回 ``None``。
    """
    kwargs = {"prober": prober} if prober is not None else {}
    return probe.detect_auth_style(protocol, base_url, model_name, api_key, **kwargs)


def _detect_model(provider_protocols_value: dict, model_name: str, api_key: str, auth_style: str | None,
                  prober=None) -> dict | None:
    """单个模型的协议检测的唯一调用点（测试夹具替换成离线桩）。

    没有任何结论时返回 ``None``（该模型继续按供应商级推断）。
    """
    kwargs = {"prober": prober} if prober is not None else {}
    return probe.detect_model_protocols(provider_protocols_value, model_name, api_key, auth_style=auth_style, **kwargs)


# 一次检测最多逐个检测多少个模型（每个模型最多 3 次请求）；超出的保持“按供应商推断”，
# 下次检测（测试按钮、启动后补检测）再轮到——避免 300 个模型的供应商一次发出近千次请求。
MODEL_DETECT_MAX = 100


def detect_and_store(home, provider_id: str, prober=None, model_ids: list[str] | None = None,
                     provider_level: bool = True) -> bool:
    """检测一个供应商的鉴权写法、双协议和（逐个）模型协议，并写回配置（联网在事务之外，失败不抛错）。

    * 模型名用该供应商第一个大模型的真实名（没有则占位名）；密钥只进请求头。
    * 鉴权写法：先 x-api-key，被 401/403 拒绝再 bearer；有结论就写 ``auth_style`` 并记 ``auth_verified=True``，
      没有结论保持原值；之后的协议检测、模型检测都用这个写法（与网关一致）。
    * 模型级：在供应商级检测得出的地址上，用各模型的真实名逐个检测（见 :func:`unione_core.probe.detect_model_protocols`），
      得不出任何结论的模型不写（继续按供应商级推断）。
    * 写回前确认供应商仍在且协议/地址未变（期间被改过则丢弃本次结果，由那次改动自己的检测负责）；模型已被删或改名同理。
    * 网络错误记为未检测（None），不记为不支持。

    Args:
        home: 数据目录。
        provider_id: 供应商 id。
        prober: 探测函数（测试可替换），缺省 :func:`unione_core.probe.probe`。
        model_ids: 只检测这些模型（如“测试”按钮只测了其中一个）；``None`` 表示全部。
        provider_level: ``False`` 时不重做供应商级检测，直接用已保存的供应商级结果与鉴权写法
            （新增/改名单个模型时用，省去重复请求）。

    Returns:
        是否写入了结果。
    """
    try:
        config, secret_doc = store._read_pair(home)
        provider = next((p for p in config["providers"] if p["id"] == provider_id), None)
        entry = secret_doc.get("providers", {}).get(provider_id)
        if provider is None or not isinstance(entry, dict) or not entry.get("api_key"):
            return False
        api_key = entry["api_key"]
        mine = [m for m in config["models"] if m["provider_id"] == provider_id]
        first = mine[0]["name"] if mine else None
        base_url, protocol = provider["base_url"], provider["protocol"]
        style, verified = provider.get("auth_style") or probe.DEFAULT_AUTH_STYLE, provider.get("auth_verified", True)
        if provider_level:
            seen = _detect_auth(protocol, base_url, first, api_key, prober=prober)
            if seen is not None:
                style, verified = seen, True
            found = _detect(base_url, protocol, api_key, first, prober, auth_style=style)
        else:
            found = provider_protocols(provider)
        targets = [m for m in mine if model_ids is None or m["id"] in model_ids][:MODEL_DETECT_MAX]
        per_model: dict[str, tuple[str, dict]] = {}
        if targets:
            with ThreadPoolExecutor(max_workers=probe.PROBE_CONCURRENCY) as pool:
                futures = {m["id"]: (m["name"], pool.submit(_detect_model, found, m["name"], api_key, style, prober))
                           for m in targets}
                for model_id, (name, future) in futures.items():
                    try:
                        value = future.result()
                    except Exception as exc:  # noqa: BLE001 - 单个模型检测失败不影响其余
                        LOG.warning("model protocol detection failed: %s", type(exc).__name__)
                        value = None
                    if value is not None:
                        per_model[model_id] = (name, value)
        done = {"ok": False}

        def changed(cfg: dict) -> bool:
            """本次结果与已保存的是否有差别（没有差别就不写，避免白白抬高配置版本号）。"""
            current = next((p for p in cfg["providers"] if p["id"] == provider_id), None)
            if current is None:
                return False
            if provider_level and (current.get("protocols") != found or current.get("auth_style") != style
                                   or current.get("auth_verified") != verified):
                return True
            return any(m["provider_id"] == provider_id and per_model.get(m["id"]) is not None
                       and m["name"] == per_model[m["id"]][0] and m.get("protocols") != per_model[m["id"]][1]
                       for m in cfg["models"])

        def mutate(cfg: dict) -> None:
            current = next((p for p in cfg["providers"] if p["id"] == provider_id), None)
            if current is None or current["base_url"] != base_url or current["protocol"] != protocol:
                return
            if provider_level:
                current["protocols"] = found
                current["auth_style"], current["auth_verified"] = style, verified
            for model in cfg["models"]:
                saved = per_model.get(model["id"])
                if saved is not None and model["provider_id"] == provider_id and model["name"] == saved[0]:
                    model["protocols"] = saved[1]
            done["ok"] = True

        if not changed(store.read(home)):
            return False   # 结果与已保存的完全一致：不写
        store.update(mutate, home=home)
        return done["ok"]
    except Exception as exc:  # noqa: BLE001 - 检测只是展示用，任何失败都不能影响主流程
        LOG.warning("protocol detection failed: %s", type(exc).__name__)
        return False


def run_detached(func: Callable[..., object], *args: Any, **kwargs: Any) -> None:
    """在守护线程里跑一个耗时检测（不阻塞请求；任何异常只记日志）。

    逐模型检测要发很多请求，不能放在添加供应商/模型的 HTTP 请求里同步等。
    测试夹具把本函数换成“当场同步执行”，用例才可复现。
    """
    def run() -> None:
        try:
            func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("background detection failed: %s", type(exc).__name__)

    threading.Thread(target=run, name="unione-ctl-detect", daemon=True).start()


def model_protocols(provider: dict, model: dict) -> tuple[dict, str]:
    """某模型实际生效的协议信息及其来源。

    模型自己有检测结果（``model["protocols"]``）-> ``(深拷贝, "model")``；
    还没检测过 -> 用供应商级结果兜底 ``(供应商级深拷贝, "provider")``（界面标注“按供应商推断”）。

    Args:
        provider: 所属供应商。
        model: 大模型。

    Returns:
        ``(protocols, protocols_source)``，``protocols_source`` 取 ``"model"`` 或 ``"provider"``。
    """
    own = model.get("protocols")
    if isinstance(own, dict):
        return copy.deepcopy(own), "model"
    return provider_protocols(provider), "provider"


def _auto_view(item: dict) -> dict:
    """供应商/大模型对象的可选字段 ``auto_disabled``（``{reason, at}``）；没有自动停用记录时不输出该键。"""
    value = item.get("auto_disabled")
    return {"auto_disabled": {"reason": value["reason"], "at": value["at"]}} if isinstance(value, dict) else {}


def model_view(config: dict, health_doc: dict, model: dict, detail: bool = True, sources: dict | None = None) -> dict:
    """大模型对象（ 共用）。

    ``sources`` 是 :func:`unione_core.maxsrc.read` 的结果；``max_output_source`` 为最大输出的来源键，无数值或无记录为 ``None``

    """
    provider = find_provider(config, model["provider_id"])
    protocols, source = model_protocols(provider, model)   #
    return {"id": model["id"], "provider_id": provider["id"], "provider_name": provider["name"],
            "protocol": provider["protocol"], "protocols": protocols, "protocols_source": source,
            "name": model["name"], "params": copy.deepcopy(model["params"]),
            "max_output_source": maxsrc.source_of(sources or {}, model["id"], model["params"].get("max_output_tokens")),
            "enabled": model["enabled"], "review": model["review"],
            "tier_hints": list(model.get("tier_hints", [])),
            "services": [s for s in SERVICE_NAMES if model["id"] in config["routes"][s]],
            "health": health_view(health_doc, model["id"], detail=detail), **_auto_view(model)}


def provider_view(config: dict, health_doc: dict, masks: dict[str, str | None], provider: dict,
                  sources: dict | None = None) -> dict:
    """供应商树节点（ 及 ）；密钥只给等长打码值。"""
    models_out = []
    for m in config["models"]:
        if m["provider_id"] != provider["id"]:
            continue
        protocols, source = model_protocols(provider, m)   #
        models_out.append({"id": m["id"], "name": m["name"], "params": copy.deepcopy(m["params"]), "enabled": m["enabled"],
                           "max_output_source": maxsrc.source_of(sources or {}, m["id"], m["params"].get("max_output_tokens")),
                           "review": m["review"], "tier_hints": list(m.get("tier_hints", [])),
                           "protocols": protocols, "protocols_source": source,
                           "health": health_view(health_doc, m["id"]), **_auto_view(m)})
    masked = masks.get(provider["id"])
    return {"id": provider["id"], "name": provider["name"], "base_url": provider["base_url"],
            "container_url": sync.container_url(provider["base_url"]), "protocol": provider["protocol"],
            "protocols": provider_protocols(provider), "enabled": provider["enabled"], "review": provider["review"],
            "source_files": list(provider.get("source_files", [])), "has_secret": masked is not None,
            "api_key_masked": masked, "models": models_out, **_auto_view(provider)}


def provider_masks(secret_doc: dict) -> dict[str, str | None]:
    """供应商 id -> 等长打码值（缺密钥为 None）。"""
    return {pid: snippets.mask(item.get("api_key")) for pid, item in secret_doc.get("providers", {}).items()}


def member_view(config: dict, health_doc: dict, name: str) -> list[dict]:
    """某大模型服务的成员列表（序号从 1 起，与同步器 order 一致）。"""
    by_id = {m["id"]: m for m in config["models"]}
    providers = {p["id"]: p for p in config["providers"]}
    out = []
    for index, model_id in enumerate(config["routes"][name], start=1):
        model = by_id.get(model_id)
        if model is None:
            continue
        provider = providers[model["provider_id"]]
        protocols, source = model_protocols(provider, model)   #
        out.append({"index": index, "model_id": model_id, "name": model["name"], "provider_name": provider["name"],
                    "protocol": provider["protocol"], "protocols": protocols, "protocols_source": source,
                    "enabled_effective": enabled_effective(model, provider),
                    "health": health_view(health_doc, model_id)})
    return out


def service_cards(config: dict, health_doc: dict) -> list[dict]:
    """概览的四张大模型服务卡（固定顺序）。

    available_count = 已生效成员中状态不是 unavailable 的个数（unknown 视同可用）；
    enabled_count = 已生效（enabled_effective）成员数。
    """
    cards = []
    for name in SERVICE_NAMES:
        members = member_view(config, health_doc, name)
        effective = [m for m in members if m["enabled_effective"]]
        cards.append({"name": name, "enabled_count": len(effective),
                      "available_count": sum(1 for m in effective if m["health"]["state"] != "unavailable"),
                      "models": members})
    return cards


# =========================================================================== 导入导出

EXPORT_FORMAT = "unione-models"
EXPORT_VERSION = 1
_IMPORT_PROVIDER_KEYS = {"name", "base_url", "protocol", "enabled", "auth_style", "api_key", "models"}
_IMPORT_MODEL_KEYS = {"name", "enabled", "params"}
# 导入上限（防止误选超大文件把配置撑爆）：条目数与字段长度，超出的条目跳过并说明原因
IMPORT_MAX_PROVIDERS = 500
IMPORT_MAX_MODELS = 2000
IMPORT_MAX_URL = 2048
IMPORT_MAX_KEY = 4096
IMPORT_MAX_MODEL_NAME = 256


def export_doc(config: dict, secret_doc: dict) -> dict:
    """生成导出文件内容：全部供应商（含密钥明文）与其名下大模型（含全部参数）。

    不含扫描路径、路由、健康状态、内部 id、检测结果（导入后由后台重新检测）。
    用户选择“总是带密钥”，所以密钥以明文写入。

    Args:
        config: 配置。
        secret_doc: secrets 文档。

    Returns:
        ``{format, version, exported_at, providers:[{name, base_url, protocol, enabled, auth_style, api_key, models:[{name, enabled, params}]}]}``。
    """
    out = []
    for provider in config["providers"]:
        out.append({
            "name": provider["name"], "base_url": provider["base_url"], "protocol": provider["protocol"],
            "enabled": provider["enabled"], "auth_style": provider.get("auth_style") or probe.DEFAULT_AUTH_STYLE,
            "api_key": (secret_doc["providers"].get(provider["id"]) or {}).get("api_key"),
            "models": [{"name": m["name"], "enabled": m["enabled"], "params": copy.deepcopy(m["params"])}
                       for m in config["models"] if m["provider_id"] == provider["id"]],
        })
    return {"format": EXPORT_FORMAT, "version": EXPORT_VERSION, "exported_at": utc_now(), "providers": out}


def _import_params(protocol: str, base: dict, given: object) -> dict:
    """把文件里的参数叠加到 ``base`` 上，只取该协议合法的键与合法的值。

    Args:
        protocol: 供应商协议。
        base: 起点参数（新模型为扫描默认值，已有模型为当前值）。
        given: 文件里的 params。

    Returns:
        新参数字典（键集合与协议一致）。

    Raises:
        ValueError: 某个参数值非法（调用方把该大模型记为跳过）。
    """
    result = _reset_protocol_params(protocol, base)
    if given is None:
        return result
    if not isinstance(given, dict):
        raise ValueError(t("params 不是对象"))
    for field in ("context_tokens", "max_output_tokens"):
        if field in given:
            value = given[field]
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(t("{field} 必须为正整数或空", field=field))
            result[field] = value
    if "timeout_seconds" in given:
        value = given["timeout_seconds"]
        if value is not None and (type(value) is not int or not 1 <= value <= 3600):
            raise ValueError(t("timeout_seconds 必须在 1~3600 之间或为空"))
        result["timeout_seconds"] = value
    if CHAT_PARAM in result and CHAT_PARAM in given:
        if type(given[CHAT_PARAM]) is not bool:
            raise ValueError(t("{CHAT_PARAM} 必须为布尔值", CHAT_PARAM=CHAT_PARAM))
        result[CHAT_PARAM] = given[CHAT_PARAM]
    return result


def check_import_doc(doc: object) -> list:
    """校验导入文件的整体格式（不合格整体拒绝，不改任何配置）。

    Args:
        doc: 请求体。

    Returns:
        providers 列表。

    Raises:
        ApiError: 422 invalid（格式或版本不对）。
    """
    if not isinstance(doc, dict) or doc.get("format") != EXPORT_FORMAT:
        raise invalid(t("不是 UniOne 导出的模型配置文件"))
    if doc.get("version") != EXPORT_VERSION:
        raise invalid(t("不支持的文件版本：{version!r}", version=doc.get('version')))
    providers = doc.get("providers")
    if not isinstance(providers, list):
        raise invalid(t("文件缺少 providers 列表"))
    if len(providers) > IMPORT_MAX_PROVIDERS:
        raise invalid(t("供应商超过 {IMPORT_MAX_PROVIDERS} 个，文件可能不对", IMPORT_MAX_PROVIDERS=IMPORT_MAX_PROVIDERS))
    return providers


def mutate_import(entries: list, out: dict) -> Callable[[dict, dict], None]:
    """WEB 导入：把导出文件里的供应商与大模型合并进配置（一次事务）。

    规则：
      * 身份 = 规范化地址 + 密钥。已有同身份供应商：名字、协议、启停不动；文件里有而本地没有的大模型新增，
        同名大模型用文件参数覆盖，本地多出的保留。
      * 否则新建供应商：名字取文件中的名字（规整为合法名），重名加 ``-2``、``-3``；鉴权写法记为未确认，交给后台检测。
      * 单条非法（地址、密钥、协议、参数）只跳过该条并记原因；不改路由。

    Args:
        entries: :func:`check_import_doc` 返回的 providers 列表。
        out: 结果写入 ``out["report"]``：``{providers_added, models_added, models_updated, skipped:[{item, reason}]}``。
    """
    def mutate(config: dict, secret_doc: dict) -> None:
        report = {"providers_added": 0, "models_added": 0, "models_updated": 0, "skipped": []}
        out["report"] = report
        used_pids = {p["id"] for p in config["providers"]}
        used_mids = {m["id"] for m in config["models"]}
        used_names = {p["name"] for p in config["providers"]}
        keys = secret_doc["providers"]
        by_ident = {(normalize_url(p["base_url"]), (keys.get(p["id"]) or {}).get("api_key")): p for p in config["providers"]}
        now = utc_now()
        settings = config.get("settings") or {}
        self_ports = {p for p in (settings.get("port"), settings.get("control_port")) if isinstance(p, int)}

        def skip(item: str, reason: str) -> None:
            report["skipped"].append({"item": item, "reason": reason})

        for index, entry in enumerate(entries, 1):
            label = t("第 {index} 个供应商", index=index)
            if not isinstance(entry, dict):
                skip(label, t("不是对象"))
                continue
            label = t("供应商 {name}", name=entry.get('name')) if isinstance(entry.get("name"), str) and entry.get("name") else label
            base_url, api_key = entry.get("base_url"), entry.get("api_key")
            try:
                url_key = normalize_url(base_url)
            except models.ValidationError:
                skip(label, t("访问地址非法"))
                continue
            if len(base_url) > IMPORT_MAX_URL:
                skip(label, t("访问地址过长"))
                continue
            if tool_detectors.is_self_url(base_url, self_ports):   # 与扫描一致：不导入指向自己的地址，以免自己调自己
                skip(label, t("指向 UniOne 自己的网关"))
                continue
            if not isinstance(api_key, str) or not api_key.strip():
                skip(label, t("缺少密钥"))
                continue
            if len(api_key) > IMPORT_MAX_KEY:
                skip(label, t("密钥过长"))
                continue
            if "enabled" in entry and not isinstance(entry["enabled"], bool):
                skip(label, t("enabled 必须为 true 或 false"))
                continue
            provider = by_ident.get((url_key, api_key))
            if provider is None:
                try:
                    protocol = check_protocol(entry.get("protocol"))
                except ApiError:
                    skip(label, t("协议非法"))
                    continue
                style = entry.get("auth_style") if entry.get("auth_style") in models.AUTH_STYLES else probe.DEFAULT_AUTH_STYLE
                if protocol != "anthropic":
                    style = "bearer"
                raw_name = entry.get("name") if isinstance(entry.get("name"), str) else ""
                pid = _new_id("p_", 4, used_pids)
                used_pids.add(pid)
                provider = {
                    "id": pid, "name": _import_name(raw_name, used_names), "base_url": base_url,
                    "secret_ref": f"provider:{pid}", "protocol": protocol,
                    "enabled": entry.get("enabled") if isinstance(entry.get("enabled"), bool) else True,
                    "review": "confirmed", "source_files": [], "created_at": now, "updated_at": now,
                    "protocols": models.default_protocols(protocol, base_url),
                    "auth_style": style, "auth_verified": protocol != "anthropic",
                }
                config["providers"].append(provider)
                keys[pid] = {"api_key": api_key}
                by_ident[(url_key, api_key)] = provider
                report["providers_added"] += 1
            changed_before = report["models_added"] + report["models_updated"]
            existing = {m["name"]: m for m in config["models"] if m["provider_id"] == provider["id"]}
            model_entries = entry.get("models") or []
            if not isinstance(model_entries, list):
                skip(t("{label} 的大模型", label=label), t("models 不是列表，大模型未导入"))
                continue
            if len(model_entries) > IMPORT_MAX_MODELS:
                skip(t("{label} 的大模型", label=label), t("超过 {IMPORT_MAX_MODELS} 个，大模型未导入", IMPORT_MAX_MODELS=IMPORT_MAX_MODELS))
                continue
            for item in model_entries:
                name = item.get("name") if isinstance(item, dict) else None
                if not isinstance(name, str) or not name.strip() or name.endswith("[1m]") or len(name) > IMPORT_MAX_MODEL_NAME:
                    skip(t("{label} 的大模型", label=label), t("名字非法"))
                    continue
                if "enabled" in item and not isinstance(item["enabled"], bool):
                    skip(f"{label} / {name}", t("enabled 必须为 true 或 false"))
                    continue
                model = existing.get(name)
                try:
                    params = _import_params(provider["protocol"], model["params"] if model else
                                            {key: None for key in BASE_PARAMS}, item.get("params"))
                except ValueError as exc:
                    skip(f"{label} / {name}", str(exc))
                    continue
                if model is None:
                    mid = _new_id("m_", 5, used_mids)
                    used_mids.add(mid)
                    model = {"id": mid, "provider_id": provider["id"], "name": name, "params": params,
                             "enabled": item.get("enabled") if isinstance(item.get("enabled"), bool) else True,
                             "review": "confirmed", "tier_hints": []}
                    config["models"].append(model)
                    existing[name] = model
                    report["models_added"] += 1
                elif params != model["params"]:
                    model["params"] = params
                    report["models_updated"] += 1
            if report["models_added"] + report["models_updated"] != changed_before:
                provider["updated_at"] = now   # 只有真有变化才动时间戳（同一文件重复导入不产生任何改动）

    return mutate


def _import_name(raw: str, used: set[str]) -> str:
    """导入供应商的名字：规整为合法供应商名（小写、非法字符换 ``-``、截 32 位），重名加 ``-2``、``-3``…

    （名字冲突加后缀）。复用扫描的起名规则，保证两条路径一致。
    """
    return scanner._provider_name(raw or "provider", used)
