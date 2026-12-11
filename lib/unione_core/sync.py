"""Gateway synchroniser (M05): config + availability -> LiteLLM deployments and key.

One-way and idempotent: the source of truth (``config.json`` / ``secrets.json``
plus ``run/health.json``) is translated into the deployments of the four fixed
services and the single access key. Members that are unavailable are removed
(and added back later under the same id) only through the deployment
create/delete interfaces. Order of work is "create/update first, delete last"
so no service is ever empty in between.

Locking: :func:`reconcile` holds ``run/sync.lock`` for the whole round (the long
lock of) and never takes another write lock while holding it; it works
from one snapshot read at the start. Because the lock is held, ``sync-state.json``
is written directly (atomic rename) and readers use the lock-free
:func:`status`.

Public entry points::

    reconcile(home=None, *, force=True, client=None) -> dict   # one round
    status(home=None) -> dict                                    # lock-free view
    desired(config, health, secrets) / actual(client) / diff(...) / apply(...)

Not in this module: judging availability, request callbacks,
HTTP endpoints and the 5/60 second scheduling.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import dockerx, keys, models, store
from .litellm_client import (ApiError, AuthError, GatewayUnavailable, LiteLLMClient, LiteLLMError,
                             redact)

LOGGER = logging.getLogger("unione.sync")
STATE_FILE = "sync-state.json"
LOCK_FILE = "sync.lock"
CONTAINER_HOST = "host.docker.internal"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
# Service name -> deployment-id abbreviation (no underscores, so ids split unambiguously).
SERVICE_ABBR = {"unione": "all", "unione-max": "max", "unione-mid": "mid", "unione-min": "min"}
OPTIONAL_PARAMS = ("timeout", "use_chat_completions_api")
VISIBLE_PARAMS = ("model", "api_base", "order", "timeout", "use_chat_completions_api")
MAX_ERRORS = 20


# ---------------------------------------------------------------------------
# desired state
# ---------------------------------------------------------------------------

def deployment_id(service: str, model_id: str) -> str:
    """Return the deterministic deployment id ``u_<abbr>_<sha1(model_id)[:10]>``.

    Args:
        service: One of the four fixed service names.
        model_id: The model's ``m_xxxxxxxxxx`` identifier.

    Raises:
        KeyError: ``service`` is not one of the four services.
    """
    return f"u_{SERVICE_ABBR[service]}_{hashlib.sha1(model_id.encode('utf-8')).hexdigest()[:10]}"


def container_url(base_url: str) -> str:
    """Rewrite a loopback provider address so the container can reach the host.

    ``127.0.0.1``/``localhost``/``::1`` become ``host.docker.internal`` ;
    other hosts stay unchanged. Trailing slashes of the path are dropped.
    """
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    netloc = parts.netloc
    if host in LOCAL_HOSTS:
        netloc = CONTAINER_HOST + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), parts.query, ""))


def _hash(deployment: dict, salt: str) -> str:
    """HMAC-SHA256 over the canonical deployment (including the provider key)."""
    material = {"model_name": deployment["model_name"], "litellm_params": deployment["litellm_params"],
                "model_info": {k: v for k, v in deployment["model_info"].items() if k != "unione_hash"}}
    text = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(salt.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_unavailable(health: dict, model_id: str) -> bool:
    """Whether ``health`` marks the model unavailable (unknown/missing counts as available)."""
    entry = (health.get("models") or {}).get(model_id)
    return isinstance(entry, dict) and entry.get("state") == "unavailable"


def _litellm_prefix(protocol: str) -> str:
    """LiteLLM 注册用的模型名前缀（``<前缀>/<上游模型名>``）。

    LiteLLM 源码核对（本机 1.112.0；网关镜像按 为 1.113.x 同系）：
    * Anthropic 上游：``anthropic/<name>``。
    * OpenAI Chat：``openai/<name>`` 且 ``use_chat_completions_api=True``；/v1/responses 入口也桥接成上游
      /chat/completions（litellm/responses/main.py ``_bridges_to_chat_completions``：该参数为真即走 Chat）。
    * OpenAI Responses：``openai/responses/<name>``。``responses/`` 前缀令 chat 入口强制按 responses 模式调上游
      /responses（litellm/responses/bridge_check.py ``explicit_responses_prefix`` -> ``mode=responses``）；
      且不设 use_chat_completions_api，/v1/responses 入口去前缀后（``strip_responses_routing_prefix``）原生直通上游 /responses。

    Args:
        protocol: 具体协议（已规整为三种之一）。
    """
    return {"anthropic": "anthropic", "openai-chat": "openai", "openai-responses": "openai/responses"}[protocol]


def desired(config: dict, health: dict, secrets_value: dict) -> dict[str, dict]:
    """Compute the deployments the gateway must hold (mapping).

    A model takes part when it is enabled and its provider is
    enabled. Per service, unavailable members are removed when at least one
    other eligible member exists; if all are unavailable all are kept. Order is
    the 1-based position among the kept members (sequential) or 1 (random).

    Args:
        config: ``config.json`` content.
        health: ``health.json`` content (``{}`` when never written).
        secrets_value: ``secrets.json`` content (provider keys, ``hash_salt``).

    Returns:
        ``{deployment_id: {"model_name", "litellm_params", "model_info"}}``;
        ``model_info.unione_hash`` is already filled in.
    """
    providers = {p["id"]: p for p in config.get("providers", [])}
    models_by_id = {m["id"]: m for m in config.get("models", [])}
    sequential = config.get("policy", {}).get("mode") == "sequential"
    salt = secrets_value["hash_salt"]
    result: dict[str, dict] = {}
    for service in models.SERVICE_NAMES:
        eligible = []
        for model_id in config.get("routes", {}).get(service, []):
            model = models_by_id.get(model_id)
            provider = providers.get(model["provider_id"]) if model else None
            if (model and provider and model["enabled"]
                    and provider["enabled"]):
                eligible.append((model, provider))
        kept = [pair for pair in eligible if not _is_unavailable(health, pair[0]["id"])] or eligible
        for position, (model, provider) in enumerate(kept, start=1):
            params = model["params"]
            protocol = models.canonical_protocol(provider["protocol"])
            litellm_params: dict = {
                "model": f"{_litellm_prefix(protocol)}/{model['name']}",
                "api_base": container_url(provider["base_url"]),
                "api_key": secrets_value["providers"][provider["id"]]["api_key"],
                "order": position if sequential else 1,
            }
            if protocol == "openai-chat":
                litellm_params["use_chat_completions_api"] = params.get("use_chat_completions_api", True)
            bearer = protocol == "anthropic" and provider.get("auth_style") == "bearer"
            if bearer:
                # LiteLLM 的 anthropic 提供方默认只发 x-api-key；只认
                # Authorization: Bearer 的上游（如 vendor-a）会一律 401。LiteLLM 源码核对（本机 1.112.0；网关为 1.113.0 同系，
                # 升级网关镜像后须重新核对以下行为）：
                #  * /v1/messages 入口（Claude Code 走这里）走 litellm/llms/anthropic/messages/native/transformation.py
                #    ``validate_anthropic_messages_environment``：请求头里已带 authorization / x-api-key 时（含部署的
                #    ``extra_headers``，由 llm_http_handler ``async_anthropic_messages_handler`` 并入）不再追加 x-api-key，
                #    所以上游只收到 Authorization: Bearer 一种头；
                #  * /v1/chat/completions 入口走 litellm/llms/anthropic/common_utils.py ``validate_environment``，
                #    会把 extra_headers 与自己的 x-api-key 一起发（两种头并存）——本网关只对外开放 Anthropic 与 OpenAI 入口，
                #    使用方（Claude Code）走前者；
                #  * ``use_bearer_for_custom_base`` 参数只在后一条路径生效且实测不可靠，不采用。
                # 头名用小写 authorization，与 LiteLLM 自己写的键一致，避免大小写不同的两个键并存。
                # 注意：extra_headers 里的密钥随部署写入网关数据库（LiteLLM 只加密字符串型参数如 api_key），数据库仅在本机容器内。
                litellm_params["extra_headers"] = {
                    "authorization": f"Bearer {secrets_value['providers'][provider['id']]['api_key']}"}
            if params.get("timeout_seconds") is not None:
                litellm_params["timeout"] = params["timeout_seconds"]
            info: dict = {
                "id": deployment_id(service, model["id"]), "unione_managed": True,
                "unione_model_id": model["id"], "unione_model_name": model["name"],
                "unione_provider_name": provider["name"],
            }
            if params.get("context_tokens") is not None:
                info["max_input_tokens"] = params["context_tokens"]
            if params.get("max_output_tokens") is not None:
                info["max_output_tokens"] = params["max_output_tokens"]
            # Marker of the limits WE set: LiteLLM echoes catalogue limits for known
            # model names, so a bare max_* in the readback cannot tell us what we set.
            info["unione_limits"] = f"{params.get('context_tokens') or '-'}/{params.get('max_output_tokens') or '-'}"
            if bearer:
                # 记下“这个部署带了 Bearer 头”。PATCH 删不掉 extra_headers，
                # 鉴权写法一变（bearer <-> x-api-key）就要删后重建，靠这个标记发现。
                info["unione_auth"] = "bearer"
            body = {"model_name": service, "litellm_params": litellm_params, "model_info": info}
            info["unione_hash"] = _hash(body, salt)
            result[info["id"]] = body
    return result


# ---------------------------------------------------------------------------
# actual state, diff, apply
# ---------------------------------------------------------------------------

def actual(client: LiteLLMClient) -> tuple[dict[str, dict], list[dict]]:
    """Read the gateway deployments and split them into managed and foreign.

    Returns:
        ``(managed, foreign)``. ``managed`` maps id -> row for rows carrying
        ``model_info.unione_managed=true``. ``foreign`` lists unmanaged rows
        that sit in one of the four services (they are deleted);
        rows with other names are ignored.

    Raises:
        LiteLLMError: The read failed.
    """
    managed: dict[str, dict] = {}
    foreign: list[dict] = []
    for row in client.model_info():
        info = row.get("model_info") or {}
        row_id = info.get("id")
        if not row_id:
            continue
        if info.get("unione_managed") is True:
            managed[str(row_id)] = row
        elif row.get("model_name") in models.SERVICE_NAMES:
            foreign.append(row)
    return managed, foreign


def _row_drifted(want: dict, row: dict) -> bool:
    """Whether a managed row differs from the wanted one (hash or visible fields)."""
    info = row.get("model_info") or {}
    if row.get("model_name") != want["model_name"]:
        return True
    if info.get("unione_hash") != want["model_info"]["unione_hash"]:
        return True
    params = row.get("litellm_params") or {}
    return any(params.get(name) != want["litellm_params"].get(name) for name in VISIBLE_PARAMS)


def _limit_removed(want: dict, row: dict) -> bool:
    """Whether a limit we once set was cleared in the config.

    ``PATCH`` cannot delete ``model_info`` keys (null is ignored), so such a row
    must be recreated. The ``unione_limits`` marker (``"<in>/<out>"``, ``-`` =
    unset) records what this app wrote; LiteLLM's own catalogue echo is ignored.
    """
    old = str((row.get("model_info") or {}).get("unione_limits") or "-/-").split("/")
    new = str(want["model_info"]["unione_limits"]).split("/")
    return any(before != "-" and after == "-" for before, after in zip(old, new))


def _auth_changed(want: dict, row: dict) -> bool:
    """部署的鉴权写法是否变了（有无 ``unione_auth=bearer`` 标记不同）。

    ``PATCH`` 无法删掉已有的 ``extra_headers``，所以从 bearer 改回 x-api-key 必须删后重建；反向也一并重建，保证请求头干净。
    """
    return (want["model_info"].get("unione_auth") or "") != ((row.get("model_info") or {}).get("unione_auth") or "")


def diff(want: dict[str, dict], managed: dict[str, dict], foreign: list[dict]) -> dict:
    """Compare wanted and actual deployments (key: ``model_info.id``).

    Returns:
        ``{"add": [ids], "update": [ids], "replace": [ids], "delete": [ids],
        "foreign": [ids]}``. ``replace`` marks an id that must be deleted before it
        is created again: its service differs from the wanted one, or a token
        limit was cleared (``PATCH`` cannot remove ``model_info`` keys);
        ``delete`` holds stale managed ids; ``foreign`` holds unmanaged ids.
    """
    plan = {"add": [], "update": [], "replace": [], "delete": [], "foreign": []}
    for dep_id, body in want.items():
        row = managed.get(dep_id)
        if row is None:
            plan["add"].append(dep_id)
        elif row.get("model_name") != body["model_name"]:
            plan["replace"].append(dep_id)
        elif _row_drifted(body, row):
            plan["replace" if _limit_removed(body, row) or _auth_changed(body, row) else "update"].append(dep_id)
    plan["delete"] = [dep_id for dep_id in managed if dep_id not in want]
    plan["foreign"] = [str(row["model_info"]["id"]) for row in foreign]
    return plan


def _patch_for(body: dict, row: dict) -> dict:
    """Build the PATCH body; keys that disappeared are listed for removal."""
    patch: dict = {"litellm_params": dict(body["litellm_params"]), "model_info": dict(body["model_info"])}
    existing = row.get("litellm_params") or {}
    removed = [name for name in OPTIONAL_PARAMS if existing.get(name) is not None
               and name not in body["litellm_params"]]
    if removed:
        patch["litellm_params_to_remove"] = removed
    return patch


def apply(client: LiteLLMClient, plan: dict, want: dict[str, dict],
          managed: dict[str, dict], secret_values: list[str] | None = None) -> dict:
    """Execute a plan: create/update first, delete last; one failure never stops the rest.

    A deletion is skipped when it would leave a service with nothing while
    that service still wants deployments (a failed create must not cause an
    outage); it is retried on the next round.

    Args:
        client: Management client.
        plan: Output of :func:`diff`.
        want: Output of :func:`desired`.
        managed: Output of :func:`actual` (first item).
        secret_values: Literals to mask in recorded errors.

    Returns:
        ``{"added", "updated", "deleted", "foreign_removed", "errors"}`` where the
        first four are id lists and ``errors`` is a list of redacted strings.

    Raises:
        AuthError: The master key was rejected (aborts the round).
        GatewayUnavailable: The gateway became unreachable (aborts the round).
    """
    result: dict = {"added": [], "updated": [], "deleted": [], "foreign_removed": [], "errors": []}
    masks = secret_values or []

    def attempt(label: str, dep_id: str, action) -> bool:
        """Run one call; fatal errors propagate, others are recorded."""
        try:
            action()
            return True
        except (AuthError, GatewayUnavailable):
            raise
        except LiteLLMError as exc:
            result["errors"].append(f"{label} {dep_id}: {redact(exc, masks)}")
            return False

    for dep_id in plan["replace"]:  # same id in the wrong service: must go first
        if attempt("删除错位部署", dep_id, lambda d=dep_id: client.model_delete(d)):
            plan["add"].append(dep_id)
    for dep_id in plan["add"]:
        if attempt("新增部署", dep_id, lambda d=dep_id: client.model_new(want[d])):
            result["added"].append(dep_id)
    for dep_id in plan["update"]:
        patch = _patch_for(want[dep_id], managed[dep_id])
        if attempt("更新部署", dep_id, lambda d=dep_id, p=patch: client.model_update(d, p)):
            result["updated"].append(dep_id)
    survivors: dict[str, int] = {}
    for dep_id, body in want.items():
        if dep_id in result["added"] or (dep_id in managed and dep_id not in plan["replace"]):
            survivors[body["model_name"]] = survivors.get(body["model_name"], 0) + 1
    for dep_id in plan["delete"] + plan["foreign"]:
        service = (managed.get(dep_id) or {}).get("model_name")
        wanted_here = any(b["model_name"] == service for b in want.values()) if service else False
        if wanted_here and survivors.get(service, 0) == 0:
            result["errors"].append(f"跳过删除 {dep_id}: 服务 {service} 暂无可用部署，避免空窗")
            continue
        if attempt("删除部署", dep_id, lambda d=dep_id: client.model_delete(d)):
            (result["foreign_removed"] if dep_id in plan["foreign"] else result["deleted"]).append(dep_id)
    return result


# ---------------------------------------------------------------------------
# sync-state.json and the reconcile entry point
# ---------------------------------------------------------------------------

def _default_state() -> dict:
    """The initial ``sync-state.json`` content (plus ``dirty``/``detail``)."""
    return {"synced_revision": None, "synced_hrev": None, "state": "pending", "dirty": True,
            "detail": "尚未同步", "last_ok_at": None, "last_error": None, "gateway_started_at": None,
            "updated_at": None}


def _read_state(root: Path) -> dict:
    """Read ``sync-state.json`` without any lock (atomic rename makes this safe)."""
    path = root / "run" / STATE_FILE
    try:
        value = store._read_json_file(path) if os.path.lexists(path) else None
    except store.CorruptDataError:
        value = None
    state = _default_state()
    if isinstance(value, dict):
        state.update({k: v for k, v in value.items() if k in state})
    return state


def _save_state(root: Path, state: dict) -> None:
    """Write ``sync-state.json`` atomically; the caller holds ``run/sync.lock``."""
    state["updated_at"] = models.utc_now()
    state["dirty"] = state["state"] != "synced"
    store.atomic_json_write(root / "run" / STATE_FILE, state)


def status(home: str | os.PathLike[str] | None = None) -> dict:
    """Report the sync state without taking ``sync.lock`` (safe during a round).

    A stored ``synced`` state is reported as ``pending`` when the configuration
    ``revision`` or the availability ``hrev`` moved on since the last sync
    (the dirty marker of), so a save is visible immediately.

    Returns:
        ``{"state": synced|pending|error, "dirty": bool, "detail": str|None,
        "synced_revision", "synced_hrev", "revision", "hrev", "last_ok_at",
        "last_error", "gateway_started_at"}``.
    """
    root = store.home_path(home)
    state = _read_state(root)
    revision = store.read(root).get("revision")
    health = store.read_runtime("health.json", {}, home=root) or {}
    hrev = health.get("hrev", 0) if isinstance(health, dict) else 0
    current = state["state"]
    detail = state["detail"]
    if current == "synced" and (state["synced_revision"] != revision or state["synced_hrev"] != hrev):
        current, detail = "pending", "配置已保存，等待同步到网关"
    return {"state": current, "dirty": current != "synced", "detail": detail,
            "synced_revision": state["synced_revision"], "synced_hrev": state["synced_hrev"],
            "revision": revision, "hrev": hrev, "last_ok_at": state["last_ok_at"],
            "last_error": state["last_error"], "gateway_started_at": state["gateway_started_at"]}


def note_own_revision(root: Path, before: int, after: int) -> None:
    """Advance ``synced_revision`` over a config write the caller just made to match the gateway.

    Used by :func:`keys.rotate` (holding ``run/sync.lock``): the secrets write
    only records what was already applied to the gateway, so it must not turn
    a ``synced`` state into ``pending``. Does nothing unless the state is
    ``synced`` at exactly ``before``.

    Args:
        root: UniOne data root.
        before: ``revision`` before the caller's writes.
        after: ``revision`` after them (the caller made all of them).
    """
    state = _read_state(root)
    if state["state"] == "synced" and state["synced_revision"] == before:
        state["synced_revision"] = after
        _save_state(root, state)


def _outcome(state: dict, **extra: object) -> dict:
    """Merge a state record with per-round details into the return value."""
    base = {"state": state["state"], "detail": state["detail"], "busy": False, "added": [],
            "updated": [], "deleted": [], "foreign_removed": [], "errors": [], "key_actions": []}
    base.update(extra)
    return base


def reconcile(home: str | os.PathLike[str] | None = None, *, force: bool = True,
              client: LiteLLMClient | None = None) -> dict:
    """Run one idempotent sync round and record the result in ``sync-state.json``.

    Never raises for expected conditions: a gateway that is not ready gives
    ``pending``, a rejected master key or failed single steps give ``error``
    (steps after a failed one still run). The lifecycle module calls this after
    every start and treats exceptions as "failed".

    Args:
        home: UniOne data root (``UNIONE_HOME``/``~/.unione`` by default).
        force: ``True`` always compares with the gateway (drift self-healing,
            the 60 s full reconcile). ``False`` returns immediately when
            neither ``revision`` nor ``hrev`` changed and the state is ``synced``.
        client: Optional management client (tests); otherwise one is built from
            the saved port and ``gateway/.env``.

    Returns:
        ``{"state", "detail", "busy", "added", "updated", "deleted",
        "foreign_removed", "errors", "key_actions"}``; ``busy`` is true when
        another round holds ``run/sync.lock`` (nothing was done).

    Raises:
        store.StorageError: The data directory itself cannot be prepared.
    """
    root = store.home_path(home)
    store._ensure_layout(root)
    try:
        with store._file_lock(root / "run" / LOCK_FILE, 0.0):
            return _reconcile_locked(root, force, client)
    except store.ConflictError:
        current = _read_state(root)
        return _outcome(current, busy=True, detail="另一轮同步正在进行")


def _reconcile_locked(root: Path, force: bool, client: LiteLLMClient | None) -> dict:
    """The body of :func:`reconcile`; the caller holds ``run/sync.lock``."""
    state = _read_state(root)
    try:
        config, secret_doc = store._read_pair(root)
        health = store.read_runtime("health.json", {}, home=root)
    except store.StorageError as exc:
        state.update(state="error", detail="配置读取失败", last_error=redact(exc))
        _save_state(root, state)
        return _outcome(state, errors=[state["last_error"]])
    health = health if isinstance(health, dict) else {}
    revision, hrev = config["revision"], health.get("hrev", 0)
    if (not force and state["state"] == "synced"
            and state["synced_revision"] == revision and state["synced_hrev"] == hrev):
        return _outcome(state)
    masks = [item["api_key"] for item in secret_doc.get("providers", {}).values()]
    access = secret_doc.get("access") or {}
    masks += [v for v in (access.get("value"), access.get("previous")) if v]
    if client is None and not (root / "gateway" / ".env").is_file():
        state.update(state="pending", detail="网关尚未安装，配置已保存，安装并启动后自动生效")
        _save_state(root, state)
        return _outcome(state)
    try:
        client = client or LiteLLMClient.from_home(root)
        masks.append(getattr(client, "_key", ""))
        if not client.readiness():
            reason = "Docker 未运行" if not _docker_up() else "网关未就绪"
            state.update(state="pending", detail=f"{reason}，配置已保存，网关就绪后自动生效")
            _save_state(root, state)
            return _outcome(state)
        managed, foreign = actual(client)
        want = desired(config, health, secret_doc)
        plan = diff(want, managed, foreign)
        outcome = apply(client, plan, want, managed, masks)
        key_actions: list[str] = []
        try:
            key_result = keys.sync_key(client, access)
            key_actions = key_result["actions"]
            if key_result["previous_cleared"]:
                updated = keys.clear_previous(root)
                if updated["revision"] == revision + 1:
                    revision = updated["revision"]  # our own bookkeeping write, not a user change
        except (AuthError, GatewayUnavailable):
            raise
        except LiteLLMError as exc:
            outcome["errors"].append(f"同步访问密钥: {redact(exc, masks)}")
        except store.StorageError as exc:
            outcome["errors"].append(f"清除 previous 失败: {redact(exc, masks)}")
    except AuthError:
        state.update(state="error", detail="主密钥被网关拒绝，请检查 gateway/.env 中的 LITELLM_MASTER_KEY",
                     last_error="主密钥被网关拒绝 (401)")
        _save_state(root, state)
        return _outcome(state, errors=[state["last_error"]])
    except GatewayUnavailable:
        state.update(state="pending", detail="网关暂不可用，稍后自动重试")
        _save_state(root, state)
        return _outcome(state)
    errors = outcome["errors"][:MAX_ERRORS]
    if plan["foreign"]:
        LOGGER.warning("removed %d foreign deployments from managed services", len(outcome["foreign_removed"]))
    if errors:
        state.update(state="error", detail=f"{len(outcome['errors'])} 个同步步骤失败，下一轮重试", last_error=errors[0])
    else:
        state.update(state="synced", detail=None, last_error=None, synced_revision=revision,
                     synced_hrev=hrev, last_ok_at=models.utc_now())
    _save_state(root, state)
    return _outcome(state, added=outcome["added"], updated=outcome["updated"], deleted=outcome["deleted"],
                    foreign_removed=outcome["foreign_removed"], errors=errors, key_actions=key_actions)


def _docker_up() -> bool:
    """Whether the Docker daemon answers (used only to word the pending reason)."""
    try:
        return dockerx.docker_running()
    except Exception:  # noqa: BLE001 - wording only; never fail the round
        return True
