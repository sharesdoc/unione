"""Data defaults, URL identity normalization, and schema validation."""

from __future__ import annotations

import os

import re
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

class ValidationError(ValueError):
    """Raised when configuration data violates the persisted schema."""


SERVICE_NAMES = ("unione", "unione-max", "unione-mid", "unione-min")
# — 供应商协议：三种具体协议；"auto"（自动发现）只作输入，
# 探测后落成具体协议存储；旧值 "openai" 等同 "openai-chat"（读取时迁移，校验时仍接受）。
PROTOCOLS = ("anthropic", "openai-chat", "openai-responses")
LEGACY_PROTOCOLS = {"openai": "openai-chat"}
# — 供应商鉴权写法：Anthropic 协议用 x-api-key 还是 Authorization: Bearer
# （OpenAI 协议恒为 Bearer，字段值记为 bearer）。网关、探测、手动测试、校准必须用同一种。
AUTH_STYLES = ("x-api-key", "bearer")


def canonical_protocol(protocol: str) -> str:
    """把旧协议值规整为当前枚举（``openai`` -> ``openai-chat``），其余原样返回。"""
    return LEGACY_PROTOCOLS.get(protocol, protocol)


def default_protocols(protocol: str, base_url: str) -> dict:
    """旧数据/新建供应商的 ``protocols`` 默认值：当前所用协议按已知支持记，另一协议记为未检测（None）。


    Args:
        protocol: 供应商当前选定的协议（含旧值 ``openai``）。
        base_url: 供应商当前地址（原值）。

    Returns:
        ``{"anthropic": {supported, base_url}, "openai": {supported, base_url, chat, responses}}``。
    """
    protocol = canonical_protocol(protocol)
    anthropic = {"supported": None, "base_url": None}
    openai = {"supported": None, "base_url": None, "chat": None, "responses": None}
    if protocol == "anthropic":
        anthropic = {"supported": True, "base_url": base_url}
    elif protocol in ("openai-chat", "openai-responses"):
        openai = {"supported": True, "base_url": base_url,
                  "chat": True if protocol == "openai-chat" else None,
                  "responses": True if protocol == "openai-responses" else None}
    return {"anthropic": anthropic, "openai": openai}


def _tri(value: object) -> bool:
    """协议支持标记的合法值：True / False / None。"""
    return value is None or type(value) is bool


def validate_protocols(value: object) -> None:
    """校验供应商 ``protocols`` 字段的形状（可选字段，存在时才校验）。


    Raises:
        ValidationError: 结构、键或取值不合法。
    """
    if not isinstance(value, dict) or set(value) != {"anthropic", "openai"}:
        raise ValidationError("provider.protocols must have anthropic and openai")
    for name, keys in (("anthropic", {"supported", "base_url"}), ("openai", {"supported", "base_url", "chat", "responses"})):
        item = value[name]
        if not isinstance(item, dict) or set(item) != keys:
            raise ValidationError(f"provider.protocols.{name} is invalid")
        if not all(_tri(item[k]) for k in keys - {"base_url"}):
            raise ValidationError(f"provider.protocols.{name} flags must be true, false or null")
        if item["base_url"] is not None and not isinstance(item["base_url"], str):
            raise ValidationError(f"provider.protocols.{name}.base_url must be a string or null")


def default_scan_path() -> str:
    """默认扫描路径。

    测试与临时环境必须能把默认扫描路径指向空的临时目录，
    否则全新数据目录首次启动会扫描并导入使用者真实的 Claude Code 配置（含密钥）。
    环境变量 ``UNIONE_SCAN_DEFAULT`` 非空时用它，否则为 ``~/.claude/``。
    """
    return os.environ.get("UNIONE_SCAN_DEFAULT") or "~/.claude/"


def is_chat_protocol(protocol: str) -> bool:
    """是否 OpenAI Chat Completions 协议（含旧值 ``openai``）；只有它带 ``use_chat_completions_api`` 参数。"""
    return canonical_protocol(protocol) == "openai-chat"

_PROVIDER_ID = re.compile(r"^p_[0-9a-f]{8}$")
_MODEL_ID = re.compile(r"^m_[0-9a-f]{10}$")
_PROVIDER_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
_KEY_ALIAS = re.compile(r"^unione-access-(?:[0-9]{14}|[0-9]{17})$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def utc_now() -> str:
    """Return a UTC timestamp in the canonical seconds-resolution format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_url(value: str) -> str:
    """Return the canonical provider-address key specified by the data model.

    The saved provider URL remains unchanged; this result is only a uniqueness
    key. URL paths and query strings are preserved, apart from trailing slashes
    on the path. Invalid or unsupported URL forms are rejected.
    """
    if not isinstance(value, str) or not value:
        raise ValidationError("base_url must be a non-empty http/https URL")
    try:
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise ValidationError("base_url is invalid") from exc
    if scheme not in {"http", "https"} or not host or parts.username or parts.password or parts.fragment:
        raise ValidationError("base_url must be an http/https URL without user information")
    if host == "localhost":
        host = "127.0.0.1"
    if (scheme, port) in {("http", 80), ("https", 443)}:
        port = None
    host_display = f"[{host}]" if ":" in host and not host.startswith("[") else host
    netloc = host_display if port is None else f"{host_display}:{port}"
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, ""))


# 接入页“配置片段”的用户自定义项（持久化在 config.snippet）。
# 每项 None = 自动（由路由里的大模型推导，推导规则见 snippets.py）；布尔项有固定默认值。
# 取值种类：service=四个固定大模型服务名之一；int=正整数；pct=1~100 的整数；bool=布尔。
SNIPPET_FIELDS: dict[str, dict[str, str]] = {
    "claude_code": {"model": "service", "subagent_model": "service", "context_tokens": "int",
                    "max_output_tokens": "int", "compact_pct": "pct", "auto_compact": "bool"},
    "codex": {"model": "service", "context_tokens": "int", "compact_token_limit": "int"},
    "opencode": {"model": "service", "subagent_model": "service", "context_tokens": "int",
                 "max_output_tokens": "int", "compact_auto": "bool", "compact_buffer_pct": "pct"},
}
SNIPPET_BOOL_DEFAULTS = {"auto_compact": True, "compact_auto": True}
SNIPPET_MAX_INT = 100_000_000  # 防止离谱数值写进片段；远大于任何真实上下文


def default_snippet_prefs() -> dict:
    """返回全部为默认（自动）的片段自定义项。"""
    return {client: {name: (SNIPPET_BOOL_DEFAULTS[name] if kind == "bool" else None)
                     for name, kind in fields.items()} for client, fields in SNIPPET_FIELDS.items()}


def validate_snippet_prefs(value: object) -> None:
    """校验 ``config.snippet``：键集合固定、每项类型/取值范围合法。

    只做白名单类型检查，数值与服务名都不可能含引号/换行，因此写进 JSON/TOML 片段时不会破坏结构。
    异常信息只含字段名，不回显取值。

    Raises:
        ValidationError: 结构、字段名或取值不合法。
    """
    if not isinstance(value, dict) or set(value) != set(SNIPPET_FIELDS):
        raise ValidationError("config.snippet must contain exactly the supported clients")
    for client, fields in SNIPPET_FIELDS.items():
        item = value[client]
        if not isinstance(item, dict) or set(item) != set(fields):
            raise ValidationError(f"config.snippet.{client} fields are invalid")
        for name, kind in fields.items():
            got = item[name]
            where = f"config.snippet.{client}.{name}"
            if kind == "bool":
                if type(got) is not bool:
                    raise ValidationError(f"{where} must be a boolean")
            elif got is None:
                continue
            elif kind == "service":
                if got not in SERVICE_NAMES:
                    raise ValidationError(f"{where} must be one of the four service names or null")
            elif kind == "int":
                if type(got) is not int or not 1 <= got <= SNIPPET_MAX_INT:
                    raise ValidationError(f"{where} must be null or a positive integer")
            elif kind == "pct":
                if type(got) is not int or not 1 <= got <= 100:
                    raise ValidationError(f"{where} must be null or an integer between 1 and 100")


def default_config() -> dict:
    """Build a new schema-1 configuration without inventing provider data."""
    return {
        "schema": 1,
        "revision": 0,
        "updated_at": utc_now(),
        "settings": {
            "port": 4321,
            "control_port": 4390,
            "bind": "127.0.0.1",
            "autostart": True,
            "image_digest": "sha256:pending",
            "ui_lang": None,  # 界面语言：None 跟随系统，"zh" / "en" 为用户在设置页手动选择
        },
        "policy": {"mode": "sequential"},
        "providers": [],
        "models": [],
        "routes": {name: [] for name in SERVICE_NAMES},
        "scan": {
            "paths": [default_scan_path()],
            "disabled_paths": [],  # 未勾选“启用”的扫描路径（含默认工具配置条目）
            "first_scan_done": False,
            "last_scan_at": None,
            "last_report": None,
            "name_anchors": {},       # 规范化访问地址 -> 用户起的供应商名
        },
        "snippet": default_snippet_prefs(),
    }


def default_secrets() -> dict:
    """Build a secret document with a fresh 256-bit HMAC salt."""
    import secrets

    return {"hash_salt": secrets.token_hex(32), "providers": {}, "access": {}}


def validate_secrets(value: object) -> None:
    """Validate the secret document while never including secret values in errors."""
    if not isinstance(value, dict):
        raise ValidationError("secrets root must be an object")
    _reject_unknown(value, {"hash_salt", "providers", "access"}, "secrets")
    salt = value.get("hash_salt")
    if not isinstance(salt, str) or not _HEX64.fullmatch(salt):
        raise ValidationError("secrets.hash_salt must be 64 lowercase hexadecimal characters")
    providers = value.get("providers")
    if not isinstance(providers, dict):
        raise ValidationError("secrets.providers must be an object")
    for provider_id, item in providers.items():
        if not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id):
            raise ValidationError("secrets.providers contains an invalid provider id")
        if not isinstance(item, dict) or not isinstance(item.get("api_key"), str) or not item["api_key"]:
            raise ValidationError("provider secret must contain a non-empty api_key")
        _reject_unknown(item, {"api_key"}, "secrets.providers entry")
    if "access" not in value:
        raise ValidationError("secrets.access is required")
    access = value["access"]
    if not isinstance(access, dict):
        raise ValidationError("secrets.access must be an object")
    _reject_unknown(access, {"value", "previous", "key_alias", "updated_at"}, "secrets.access")
    if not access:
        # The first access key is created later; a freshly initialised store may be empty.
        return
    if "value" not in access:
        raise ValidationError("secrets.access.value is required once access data is present")
    if "value" in access and (not isinstance(access["value"], str) or not access["value"].startswith("sk-") or len(access["value"]) < 16):
        raise ValidationError("secrets.access.value has an invalid format")
    if "key_alias" not in access or not isinstance(access.get("key_alias"), str) or not _KEY_ALIAS.fullmatch(access["key_alias"]):
        raise ValidationError("secrets.access.key_alias is required and must have a valid format")
    if "updated_at" not in access or not _is_timestamp(access.get("updated_at")):
        raise ValidationError("secrets.access.updated_at is required and must be a UTC ISO-8601 timestamp")
    if "previous" in access and access["previous"] is not None and (not isinstance(access["previous"], str) or not access["previous"].startswith("sk-") or len(access["previous"]) < 16):
        raise ValidationError("secrets.access.previous has an invalid format")


def validate_config(value: object, secrets_value: dict | None = None) -> None:
    """Validate all schema-1 configuration fields and their relationships."""
    if not isinstance(value, dict):
        raise ValidationError("config root must be an object")
    _reject_unknown(value, {"schema", "revision", "updated_at", "settings", "policy", "providers", "models", "routes", "scan", "snippet"}, "config")
    if type(value.get("schema")) is not int or value["schema"] != 1:
        raise ValidationError("config.schema is unsupported")
    if type(value.get("revision")) is not int or value["revision"] < 0:
        raise ValidationError("config.revision must be a non-negative integer")
    if not _is_timestamp(value.get("updated_at")):
        raise ValidationError("config.updated_at must be a UTC ISO-8601 timestamp")

    settings = value.get("settings")
    if not isinstance(settings, dict):
        raise ValidationError("config.settings must be an object")
    _reject_unknown(settings, {"port", "control_port", "bind", "autostart", "image_digest", "ui_lang"}, "config.settings")
    port = settings.get("port")
    control_port = settings.get("control_port")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValidationError("settings.port must be between 1024 and 65535")
    if type(control_port) is not int or not 1024 <= control_port <= 65535:
        raise ValidationError("settings.control_port must be between 1024 and 65535")
    if port == control_port:
        raise ValidationError("settings.port and settings.control_port must differ")
    if settings.get("bind") != "127.0.0.1":
        raise ValidationError("settings.bind must be 127.0.0.1")
    if type(settings.get("autostart")) is not bool:
        raise ValidationError("settings.autostart must be a boolean")
    if not isinstance(settings.get("image_digest"), str) or not settings["image_digest"].startswith("sha256:"):
        raise ValidationError("settings.image_digest must start with sha256:")
    if settings.get("ui_lang") not in (None, "zh", "en"):
        raise ValidationError("settings.ui_lang must be null, \"zh\" or \"en\"")

    policy = value.get("policy")
    if not isinstance(policy, dict):
        raise ValidationError("config.policy must be an object")
    _reject_unknown(policy, {"mode"}, "config.policy")
    if not isinstance(policy.get("mode"), str) or policy.get("mode") not in {"sequential", "random"}:
        raise ValidationError("config.policy.mode must be sequential or random")

    providers = value.get("providers")
    models = value.get("models")
    if not isinstance(providers, list) or not isinstance(models, list):
        raise ValidationError("config.providers and config.models must be arrays")
    provider_ids: set[str] = set()
    provider_names: set[str] = set()
    provider_urls: set[tuple] = set()   # (规范化地址, 密钥)
    provider_by_id: dict[str, dict] = {}
    for provider in providers:
        if not isinstance(provider, dict):
            raise ValidationError("provider entries must be objects")
        _reject_unknown(provider, {"id", "name", "base_url", "secret_ref", "protocol", "enabled", "review", "source_files", "created_at", "updated_at", "protocols", "auth_style", "auth_verified", "auto_disabled", "manual_enabled_at"}, "config provider")
        _validate_auto_fields(provider, "provider")   # 可选字段
        # （可选字段）：auth_style 鉴权写法；auth_verified 是否已被检测确认（迁移/扫描的默认值为未确认）
        if "auth_style" in provider and provider["auth_style"] not in AUTH_STYLES:
            raise ValidationError("provider.auth_style must be x-api-key or bearer")
        if "auth_verified" in provider and type(provider["auth_verified"]) is not bool:
            raise ValidationError("provider.auth_verified must be a boolean")
        if "protocols" in provider:   # （可选字段）
            validate_protocols(provider["protocols"])
        provider_id = provider.get("id")
        name = provider.get("name")
        if not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id) or provider_id in provider_ids:
            raise ValidationError("provider id is invalid or duplicated")
        if not isinstance(name, str) or not _PROVIDER_NAME.fullmatch(name) or name in provider_names:
            raise ValidationError("provider name is invalid or duplicated")
        # 供应商身份 = 规范化地址 + 密钥；同地址不同密钥允许并存。
        # 没有 secrets（只读校验）时无法判定身份，只校验地址合法。
        key = normalize_url(provider.get("base_url"))
        if secrets_value is not None:
            ident = (key, ((secrets_value.get("providers") or {}).get(provider_id) or {}).get("api_key"))
            if ident in provider_urls:
                raise ValidationError("duplicate_address")
            provider_urls.add(ident)
        protocol = provider.get("protocol")
        # — 协议枚举扩为三种具体协议；旧值 openai 仍可校验（视同 openai-chat）。
        if not isinstance(protocol, str) or protocol not in PROTOCOLS + tuple(LEGACY_PROTOCOLS):
            raise ValidationError("provider.protocol must be anthropic, openai-chat or openai-responses")
        if not isinstance(provider.get("secret_ref"), str) or not provider["secret_ref"]:
            raise ValidationError("provider.secret_ref must be a non-empty string")
        if type(provider.get("enabled")) is not bool or not isinstance(provider.get("review"), str) or provider.get("review") not in {"pending", "confirmed"}:
            raise ValidationError("provider enabled/review value is invalid")
        if "source_files" in provider and (not isinstance(provider["source_files"], list) or not all(isinstance(x, str) for x in provider["source_files"])):
            raise ValidationError("provider.source_files must be an array of strings")
        for field in ("created_at", "updated_at"):
            if not _is_timestamp(provider.get(field)):
                raise ValidationError(f"provider.{field} must be a UTC ISO-8601 timestamp")
        provider_ids.add(provider_id)
        provider_names.add(name)
        provider_by_id[provider_id] = provider

    if secrets_value is not None:
        secret_providers = secrets_value.get("providers", {})
        for provider in providers:
            ref = provider["secret_ref"]
            expected = f"provider:{provider['id']}"
            if ref != expected or provider["id"] not in secret_providers:
                raise ValidationError("provider secret_ref does not exist in secrets")

    model_ids: set[str] = set()
    model_names: set[tuple[str, str]] = set()
    for model in models:
        if not isinstance(model, dict):
            raise ValidationError("model entries must be objects")
        _reject_unknown(model, {"id", "provider_id", "name", "params", "enabled", "review", "tier_hints", "protocols", "auto_disabled", "manual_enabled_at"}, "config model")
        _validate_auto_fields(model, "model")   # 可选字段
        if "protocols" in model:   # 模型级协议（可选；缺省按供应商级推断）
            validate_protocols(model["protocols"])
        model_id, provider_id, name = model.get("id"), model.get("provider_id"), model.get("name")
        if not isinstance(model_id, str) or not _MODEL_ID.fullmatch(model_id) or model_id in model_ids:
            raise ValidationError("model id is invalid or duplicated")
        if provider_id not in provider_by_id:
            raise ValidationError("model.provider_id does not exist")
        if not isinstance(name, str) or not name or name.endswith("[1m]"):
            raise ValidationError("model.name is invalid")
        if (provider_id, name) in model_names:
            raise ValidationError("model name is duplicated within its provider")
        review = model.get("review")
        # — review 仅为兼容保留，不再约束供应商/大模型的联动。
        if not isinstance(review, str) or review not in {"pending", "confirmed"}:
            raise ValidationError("model review state is invalid")
        if type(model.get("enabled")) is not bool:
            raise ValidationError("model.enabled must be a boolean")
        params = model.get("params")
        if not isinstance(params, dict):
            raise ValidationError("model.params must be an object")
        protocol = provider_by_id[provider_id]["protocol"]
        allowed = {"context_tokens", "max_output_tokens", "timeout_seconds"}
        if is_chat_protocol(protocol):   # 仅 Chat 协议有该参数
            allowed.add("use_chat_completions_api")
        _reject_unknown(params, allowed, "model.params")
        if set(params) != allowed:
            raise ValidationError("model.params keys must match provider protocol")
        for field in ("context_tokens", "max_output_tokens"):
            if field in params and params[field] is not None and (type(params[field]) is not int or params[field] < 1):
                raise ValidationError(f"model.params.{field} must be null or a positive integer")
        if "timeout_seconds" in params and params["timeout_seconds"] is not None and (type(params["timeout_seconds"]) is not int or not 1 <= params["timeout_seconds"] <= 3600):
            raise ValidationError("model.params.timeout_seconds must be null or between 1 and 3600")
        if "use_chat_completions_api" in params and type(params["use_chat_completions_api"]) is not bool:
            raise ValidationError("model.params.use_chat_completions_api must be a boolean")
        if "tier_hints" in model and (not isinstance(model["tier_hints"], list) or not all(isinstance(tier, str) for tier in model["tier_hints"]) or not set(model["tier_hints"]) <= {"opus", "sonnet", "haiku"}):
            raise ValidationError("model.tier_hints is invalid")
        model_ids.add(model_id)
        model_names.add((provider_id, name))

    routes = value.get("routes")
    if not isinstance(routes, dict) or set(routes) != set(SERVICE_NAMES):
        raise ValidationError("config.routes must contain exactly the four fixed service names")
    for service, members in routes.items():
        if not isinstance(members, list) or not all(isinstance(member, str) for member in members):
            raise ValidationError(f"routes.{service} must contain model ids")
        if len(members) != len(set(members)):
            raise ValidationError(f"routes.{service} must be an array without duplicates")
        # — 只要求成员存在，不再要求 review==confirmed。
        if not set(members) <= model_ids:
            raise ValidationError(f"routes.{service} contains a missing model")

    validate_snippet_prefs(value.get("snippet"))  #

    scan = value.get("scan")
    if not isinstance(scan, dict) or not isinstance(scan.get("paths"), list) or not scan["paths"] or not all(isinstance(x, str) and x for x in scan["paths"]):
        raise ValidationError("config.scan.paths must contain at least one non-empty path")
    _reject_unknown(scan, {"paths", "disabled_paths", "first_scan_done", "last_scan_at", "last_report", "name_anchors"}, "config.scan")
    # name_anchors 可缺省（旧配置）；出现时键为地址字符串、值须是合法供应商名
    anchors = scan.get("name_anchors", {})
    if not isinstance(anchors, dict) or not all(isinstance(k, str) and k and isinstance(v, str) and _PROVIDER_NAME.fullmatch(v)
                                                for k, v in anchors.items()):
        raise ValidationError("config.scan.name_anchors must map addresses to valid provider names")
    # disabled_paths 可缺省（旧配置），出现时必须是非空字符串列表
    disabled = scan.get("disabled_paths", [])
    if not isinstance(disabled, list) or not all(isinstance(x, str) and x for x in disabled):
        raise ValidationError("config.scan.disabled_paths must be a list of non-empty paths")
    if type(scan.get("first_scan_done")) is not bool:
        raise ValidationError("config.scan.first_scan_done must be a boolean")
    if scan.get("last_scan_at") is not None and not _is_timestamp(scan["last_scan_at"]):
        raise ValidationError("config.scan.last_scan_at must be null or a UTC ISO-8601 timestamp")
    if scan.get("last_report") is not None and not isinstance(scan["last_report"], dict):
        raise ValidationError("config.scan.last_report must be null or an object")


def remember_name(config: dict, base_url: str, name: str) -> None:
    """记下“该访问地址 -> 用户起的供应商名”（名称锚定），以后扫描到同一地址沿用这个名字。

    键用 :func:`normalize_url` 规范化（主机名大小写、结尾斜杠不影响）；
    同一地址再次记录时以最后一次为准；记录不随供应商删除而清理。

    Args:
        config: 配置对象（原地修改；旧配置缺 ``scan.name_anchors`` 时补上）。
        base_url: 访问地址原值（须是合法地址，否则抛 :class:`ValidationError`）。
        name: 用户起的供应商名（调用方已校验）。

    Raises:
        ValidationError: 地址非法。
    """
    config["scan"].setdefault("name_anchors", {})[normalize_url(base_url)] = name


def anchored_name(config: dict, base_url: str) -> str | None:
    """查该访问地址记下的用户供应商名（名称锚定）；没记过或地址非法返回 ``None``。


    Args:
        config: 配置对象（只读）。
        base_url: 访问地址原值。

    Returns:
        记下的名字或 ``None``。
    """
    try:
        key = normalize_url(base_url)
    except ValidationError:
        return None
    return (config.get("scan") or {}).get("name_anchors", {}).get(key)


AUTO_DISABLE_REASONS = ("auth", "model_missing")   # 自动停用原因：密钥已失效 / 模型不存在


def _validate_auto_fields(item: dict, label: str) -> None:
    """校验供应商/大模型上的两个可选字段（缺省合法，旧数据没有）。

    ``auto_disabled`` = ``{reason: auth|model_missing, at: UTC 时间}``，表示该项被健康探测自动停用；
    ``manual_enabled_at`` = 用户最近一次手动重新启用的 UTC 时间（24 小时内不再自动停用）。

    Raises:
        ValidationError: 字段类型或取值非法。
    """
    if "auto_disabled" in item:
        value = item["auto_disabled"]
        if (not isinstance(value, dict) or set(value) != {"reason", "at"} or value["reason"] not in AUTO_DISABLE_REASONS
                or not _is_timestamp(value["at"])):
            raise ValidationError(f"{label}.auto_disabled must be {{reason: auth|model_missing, at: UTC timestamp}}")
    if "manual_enabled_at" in item and not _is_timestamp(item["manual_enabled_at"]):
        raise ValidationError(f"{label}.manual_enabled_at must be a UTC ISO-8601 timestamp")


def _is_timestamp(value: object) -> bool:
    """Return whether value is an ISO-8601 timestamp explicitly normalized to UTC."""
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.tzinfo is not None and parsed.utcoffset() == timezone.utc.utcoffset(parsed)
    except ValueError:
        return False


def _reject_unknown(value: dict, allowed: set[str], context: str) -> None:
    """Reject fields outside the persisted schema to prevent secret-field smuggling."""
    if set(value) - allowed:
        raise ValidationError(f"{context} contains an unsupported field")
