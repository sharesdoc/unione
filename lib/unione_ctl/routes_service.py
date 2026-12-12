"""服务与概览命名空间（-xxx，/ui 入口页除外，见 app.py）。

控制服务只做“HTTP <-> 核心库”的外壳：生命周期调 ``unione_core.lifecycle``，同步状态调
``unione_core.sync.status``，可用状态读 ``unione_core.health``。
"""

from __future__ import annotations

from unione_core import i18n
from unione_core.i18n import t

import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from unione_core import dockerx, lifecycle, snippets, sync
from unione_core.models import SERVICE_NAMES
from unione_core.lifecycle import LifecycleError
from unione_core.redact import redact, summarize_error

from . import ops
from .context import Context, body_of, get_ctx, pop_expected
from .errors import ApiError, convert, docker_down, from_lifecycle, invalid
from . import logs as logs_mod
from .logs import CursorError

LOGGER = logging.getLogger("unione.ctl.service")
router = APIRouter()

DEFAULT_PAGE, DEFAULT_NEW, MAX_LIMIT = 100, 200, 500
SETTLE_TIMEOUT = 90.0                       # 秒：容器启停后等待状态稳定的上限
TRANSIENT = ("starting", "restarting", "stopping")  # 容器过渡态


def _run_lifecycle(func: Any, *args: Any, field: str | None = None, **kwargs: Any) -> Any:
    """调用核心库生命周期函数，把 LifecycleError 与其他异常转成契约错误。"""
    try:
        return func(*args, **kwargs)
    except LifecycleError as exc:
        raise from_lifecycle(exc, field) from exc
    except ApiError:
        raise
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("lifecycle call failed: %s", redact(exc))
        raise convert(exc) from exc


def _limit(request: Request, default: int) -> int:
    """解析 limit 查询参数（1~500），非法 422。"""
    raw = request.query_params.get("limit")
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise invalid(t("limit 必须是 1~500 的整数"), "limit") from None
    if not 1 <= value <= MAX_LIMIT:
        raise invalid(t("limit 必须是 1~500 的整数"), "limit")
    return value


# --------------------------------------------------------------------------- 概览

@router.get("/api/overview")
def overview(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/overview：概览页与菜单栏（每 5 秒）共用的聚合状态。Docker 未运行仍 200。"""
    config = ctx.config()
    health_doc = ctx.health_doc()
    status = ctx.cache.get()
    sync_state = sync.status(ctx.home)
    settings = config["settings"]
    containers = status["containers"]
    return {
        "revision": config["revision"],
        "health_rev": health_doc.get("hrev", 0),
        "app": {
            "running": True,
            "service": {"state": ctx.cache.service_state(), "detail": ctx.cache.service_detail()},
            "port": settings["port"], "autostart": settings["autostart"], "policy": config["policy"]["mode"],
            # 用户在设置页手动选择的界面语言（null = 跟随系统）；设置页与菜单栏据此切换语言
            "ui_lang": settings.get("ui_lang"),
            # 扫描是否进行中，菜单栏图标据此闪烁。
            "scan_running": request.app.state.scan_job.running(),
            "sync": {"state": sync_state["state"], "detail": sync_state["detail"] or "",
                     "synced_revision": sync_state["synced_revision"]},
        },
        "docker": {"running": status["docker"]},
        "containers": [{"name": name, "state": containers.get(name, "unknown"), "detail": ""}
                       for name in ("gateway", "db")],
        # 逐容器明细（真实容器名、状态、健康、运行时长），服务页“依赖”卡逐行展示
        "container_details": status.get("container_details", []),
        "services": ops.service_cards(config, health_doc),
        "pending": {"providers": sum(1 for p in config["providers"] if p["review"] == "pending"),
                    "models": sum(1 for m in config["models"] if m["review"] == "pending")},
        # 最近 5 分钟内的“上下文超限”事件，菜单栏据此弹系统通知。
        # 再加上“模型变为不可用”事件（含遮蔽后的供应商报错摘要）。
        "events": ctx.logs.recent_events() + ops.model_unavailable_events(health_doc) + ops.auto_disabled_events(health_doc),
    }


# --------------------------------------------------------------------------- 服务配置

@router.get("/api/service")
def get_service(ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/service：服务页的端口、自启、运行状态与最近一次后台操作结果。"""
    settings = ctx.config()["settings"]
    return {"state": ctx.cache.service_state(), "detail": ctx.cache.service_detail(), "port": settings["port"],
            "control_port": ctx.port, "bind": settings["bind"], "autostart": settings["autostart"],
            "image_digest": settings["image_digest"], "last_op": lifecycle.get_last_op(ctx.home)}


@router.put("/api/service")
def put_service(request: Request, payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)):
    """ PUT /api/service：保存端口（202 后台重启）与/或开机自启。

    顺序：参数校验 -> expected_revision -> 端口同步校验（范围/控制端口/Docker/占用，失败立即 422/503 且配置不变）
    -> 自启（先调外部挂接，成功后落盘）-> 端口后台保存并重启（失败回退并写 last_op，经  读取）。
    端口未变视为无操作 200。
    """
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"port", "autostart"})
    port, autostart = body.get("port"), body.get("autostart")
    if port is None and autostart is None:
        raise invalid(t("至少提供 port 或 autostart"))
    if autostart is not None and type(autostart) is not bool:
        raise invalid(t("autostart 必须是布尔值"), "autostart")
    if port is not None and type(port) is not int:
        raise invalid(t("端口须为 1024-65535 的整数"), "port")
    config = ctx.check_revision(expected)
    settings = config["settings"]
    change_port = port is not None and port != settings["port"]
    if change_port:
        _run_lifecycle(lifecycle.validate_port, port, ctx.home, field="port")
    revision = config["revision"]
    if autostart is not None and autostart != settings["autostart"]:
        hook = ctx.hooks.get("autostart")
        if hook is not None:
            try:
                hook(autostart)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("autostart hook failed: %s", redact(exc))
                raise ApiError(500, "internal", t("开机自启设置失败，配置未改动")) from exc
        try:
            revision = ctx.save(lambda c: c["settings"].__setitem__("autostart", autostart), expected)["revision"]
        except Exception:
            # 挂接点已改登录项而落盘失败（409/写盘错误）时，
            # 反向调用挂接点还原，保证“登录项 == settings.autostart”；还原失败只记日志，仍抛出原错误。
            if hook is not None:
                try:
                    hook(not autostart)
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("autostart hook rollback failed: %s", redact(exc))
            raise
    if change_port:
        _run_lifecycle(lifecycle.set_port, port, ctx.home, background=True, field="port")
        return JSONResponse(status_code=202, content={"port": port, "restart": "started",
                                                       "revision": ctx.config()["revision"]})
    if autostart is not None and autostart != settings["autostart"]:
        return ctx.saved(revision, autostart=autostart)
    return {"port": settings["port"], "autostart": settings["autostart"], "revision": revision,
            "sync": ctx.syncer.info()}


@router.put("/api/settings/ui-lang")
def put_ui_lang(payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)):
    """ PUT /api/settings/ui-lang：保存界面语言，请求体 ``{"lang": "zh" | "en" | null}``（null = 跟随系统）。

    只是个人偏好，不带 expected_revision（不会因别处的配置更新而 409）；值相同视为无操作。
    422：缺 lang 字段或取值不合法。
    """
    body = body_of(payload)
    ops.check_unknown(body, {"lang"})
    if "lang" not in body or body["lang"] not in (None, "zh", "en"):
        raise invalid(t("界面语言必须是 \"zh\"、\"en\" 或 null"), "lang")
    lang = body["lang"]
    config = ctx.config()
    if config["settings"].get("ui_lang") == lang:
        return {"ui_lang": lang, "revision": config["revision"]}
    saved = ctx.save(lambda c: c["settings"].__setitem__("ui_lang", lang), None)
    return {"ui_lang": lang, "revision": saved["revision"]}


# --------------------------------------------------------------------------- 动作

@router.post("/api/service/actions/{action}")
def service_action(action: str, request: Request, payload: Optional[dict] = Body(default=None),
                   ctx: Context = Depends(get_ctx)):
    """（start/stop/restart，阻塞至稳定）与 （install/uninstall/reinstall，202 后台）。

    两组动作共用同一路径形态 ``/api/service/actions/{action}``，按 action 取值分流；其他取值 422。
    """
    if action in ("start", "stop", "restart"):
        with ctx.tracker.hold(action):
            _run_lifecycle(getattr(lifecycle, action), ctx.home)
        return {"state": ctx.cache.refresh()["service_state"]}
    if action in ("install", "uninstall", "reinstall"):
        body = body_of(payload)
        ops.check_unknown(body, {"delete_data"})
        delete_data = body.get("delete_data", False)
        if type(delete_data) is not bool:
            raise invalid(t("delete_data 必须是布尔值"), "delete_data")
        if not dockerx.docker_running():
            raise docker_down()
        ctx.tracker.acquire(action)  # 409 busy
        threading.Thread(target=_background_op, args=(ctx, action, delete_data and action == "uninstall"),
                         name=f"unione-ctl-{action}", daemon=True).start()
        return JSONResponse(status_code=202, content={"task": "accepted"})
    raise invalid(t("动作须是 start/stop/restart/install/uninstall/reinstall"), "action")


def _background_op(ctx: Context, action: str, delete_data: bool) -> None:
    """安装/卸载/重装的后台线程体：执行安装/卸载/重装，结果写 last_op，最后释放占用并刷新状态缓存。

    ``delete_data`` 已由页面二次确认，故同时作为核心库要求的 confirm_delete_data。
    """
    try:
        if action == "install":
            lifecycle.install(ctx.home)
        elif action == "uninstall":
            lifecycle.uninstall(ctx.home, delete_data=delete_data, confirm_delete_data=delete_data)
        else:
            lifecycle.reinstall(ctx.home)
        lifecycle.record_last_op(action, True, {"install": t("已安装"), "uninstall": t("已卸载"), "reinstall": t("已重装")}[action],
                                 ctx.home)
    except Exception as exc:  # noqa: BLE001 - 后台线程不能抛出；失败进 last_op
        LOGGER.warning("%s failed: %s", action, redact(exc))
        try:
            lifecycle.record_last_op(action, False, str(exc) or t("操作失败"), ctx.home)
        except Exception as inner:  # noqa: BLE001
            LOGGER.warning("record last_op failed: %s", redact(inner))
    finally:
        ctx.tracker.release()
        try:
            ctx.cache.refresh()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("status refresh failed: %s", redact(exc))


# --------------------------------------------------------------------------- 日志

@router.get("/api/logs")
def logs_page(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/logs：请求日志分页（limit≤500，before 游标，新到旧；只含 terminal=true 调用行）。"""
    limit = _limit(request, DEFAULT_PAGE)
    try:
        items, next_before = ctx.logs.page(limit, request.query_params.get("before"))
    except CursorError:
        raise invalid(t("before 游标非法"), "before") from None
    return {"items": items, "next_before": next_before}


@router.get("/api/logs/new")
def logs_new(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/logs/new：按游标增量读取新日志行（页面每 3 秒轮询；旧到新）。"""
    limit = _limit(request, DEFAULT_NEW)
    try:
        items, next_after, truncated = ctx.logs.new(request.query_params.get("after"), limit)
    except CursorError:
        raise invalid(t("after 游标非法"), "after") from None
    return {"items": items, "next_after": next_after, "truncated": truncated}


# --------------------------------------------------------------------------- 变更轮询

@router.get("/api/changes")
def changes(ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/changes：设置页每 3 秒轮询的四个变化计数（只读缓存与文件，极小响应）。"""
    return {"revision": ctx.config()["revision"], "health_rev": ctx.health_doc().get("hrev", 0),
            "service_state": ctx.cache.service_state(), "docker_running": ctx.cache.get()["docker"]}


# --------------------------------------------------------------------------- 依赖

@router.post("/api/dependencies/containers/{name}/actions/{action}")
def container_action(name: str, action: str, ctx: Context = Depends(get_ctx)) -> dict:
    """ 对 gateway/db 容器组 start/stop/restart，阻塞至稳定（≤90 秒）；网关就绪后核心库触发对账。"""
    if name not in ("gateway", "db", "litellm", "unione-proxy"):
        raise invalid(t("name 须是 gateway、db、litellm 或 unione-proxy"), "name")
    if action not in ("start", "stop", "restart"):
        raise invalid(t("action 须是 start/stop/restart"), "action")
    with ctx.tracker.hold(f"container:{name}:{action}"):
        result = _run_lifecycle(lifecycle.container_action, name, action, ctx.home)
        group = "gateway" if name in ("litellm", "unione-proxy") else name   # 单容器操作按所属组判断稳定
        state = _settle(ctx, group, (result.get("containers") or {}).get(group, "unknown"))
    ctx.cache.refresh()
    return {"name": name, "state": state, "detail": result.get("warning") or ""}


def _settle(ctx: Context, name: str, state: str, timeout: float | None = None, interval: float = 1.0) -> str:
    """阻塞至容器状态稳定（契约：≤90 秒）。

    核心库的 ``container_action`` 对 db 与 stop 只发命令即返回，此时状态可能仍是 starting/restarting/stopping；
    这里每秒复查，直到不再是过渡态。超时抛 500 internal（“90 秒内状态未稳定”）。
    """
    deadline = time.monotonic() + (SETTLE_TIMEOUT if timeout is None else timeout)
    while state in TRANSIENT:
        if time.monotonic() >= deadline:
            raise ApiError(500, "internal", t("容器状态 90 秒内未稳定，请查看容器日志"))
        time.sleep(interval)
        try:
            state = dockerx.container_states(dockerx.resolve_target(ctx.home)).get(name, "unknown")
        except Exception as exc:  # noqa: BLE001 - 复查失败按未知处理，不拖垮请求
            LOGGER.warning("container state recheck failed: %s", redact(exc))
            return "unknown"
    return state


@router.post("/api/dependencies/docker/start")
def start_docker(ctx: Context = Depends(get_ctx)):
    """ 启动 Docker（macOS ``open -a Docker``）。已在运行 200；已发出启动 202；非 macOS 422。"""
    result = _run_lifecycle(lifecycle.start_docker)
    if result.get("already_running"):
        return {"started": False, "running": True}
    return JSONResponse(status_code=202, content={"started": True})


# --------------------------------------------------------------------------- 服务名端到端测试

SERVICE_TEST_TIMEOUT = 60.0   # 秒：单次经网关测试的超时上限
LOG_WAIT_SECONDS = 3.0        # 秒：请求结束后最多等这么久，让网关回调把日志行写出来（回调是异步的）
LOG_POLL_SECONDS = 0.2
# 失败成员的原因文案（unione_core.health 的固定短语一致，不含上游正文）
_SKIP_REASON = {"connect": "连不上", "timeout": "超时", "server_error": "服务端错误", "auth": "鉴权失败",
                "quota": "额度用尽", "rate_limit": "限流", "not_found": "大模型不存在", "context_length": "上下文超长",
                "bad_request": "请求被拒绝", "client_abort": "客户端取消", "unknown": "未知错误"}


def _read_attempts(reader: Any, service: str, started: float, request_id: str | None = None) -> tuple[dict | None, list[dict]]:
    """从请求日志里取这次测试的“最终行”和它之前被跳过的失败尝试。

    真实响应的部署只记录在网关请求日志里：``terminal=true`` 的行带 ``provider_name`` /
    ``model_name``，同一个 ``request_id`` 下的 ``terminal=false`` 行是改投途中失败的尝试。
    定位方式：有请求 id 时按 id；拿不到时（网关前置代理会去掉响应里的 id 头）取该服务名在开始时间之后的首条 terminal 行。

    Args:
        reader: :class:`unione_ctl.logs.LogReader`（只用它的 ``log_dir``）。
        service: 服务名。
        started: 测试开始的 Unix 秒（日志时间早于它减 1 秒的行不要）。
        request_id: 已知的请求 id；没有传 ``None``。

    Returns:
        ``(最终行或 None, 失败尝试列表（按时间先后）)``；日志读不到时 ``(None, [])``。
    """
    from datetime import datetime, timezone
    rows: list[dict] = []
    try:
        names = sorted(n for n in os.listdir(reader.log_dir) if logs_mod.FILE_PATTERN.match(n))[-2:]
    except OSError:
        return None, []
    for name in names:
        try:
            with open(os.path.join(reader.log_dir, name), "rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - logs_mod.EVENT_TAIL_BYTES))
                data = stream.read()
        except OSError:
            continue
        for line in data.split(b"\n")[1:-1] if size > logs_mod.EVENT_TAIL_BYTES else data.split(b"\n"):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(row, dict):
                rows.append(row)

    def stamp(row: dict) -> float:
        try:
            return datetime.strptime(str(row.get("ts")), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return 0.0

    recent = [r for r in rows if r.get("service") == service and stamp(r) >= started - 1.0]
    if request_id:
        recent = [r for r in rows if r.get("request_id") == request_id]
    finals = sorted((r for r in recent if r.get("terminal") is True), key=stamp)
    if not finals:
        return None, []
    final = finals[0]
    tries = sorted((r for r in recent if r.get("terminal") is False and r.get("request_id") == final.get("request_id")),
                   key=stamp)
    return final, tries


def _served_info(final: dict | None, tries: list[dict]) -> dict:
    """把日志里的最终行与失败尝试整理成接口返回的补充字段（不含密钥与上游正文）。

    * 最终行成功且带供应商/模型名：``served = {"provider", "model", "label"}``（label 形如 ``vendor-a / model-x``），
      并把 ``served_model`` 设为 label；
    * 查不到：``served`` 为 ``None``，``served_note = "未能确定实际响应模型"``（绝不回显服务名）；
    * 之前失败被跳过的成员：``skipped = [{"provider", "model", "reason", "text"}]``，text 形如
      ``先试 vendor-a/model-x：鉴权失败，已跳过``。
    """
    skipped = []
    for row in tries:
        provider, model = redact(row.get("provider_name") or "", limit=None), redact(row.get("model_name") or "", limit=None)
        if not (provider or model):
            continue
        reason = t(_SKIP_REASON.get(row.get("err_kind"), _SKIP_REASON["unknown"]))
        skipped.append({"provider": provider, "model": model, "reason": reason,
                        "text": t("先试 {provider}/{model}：{reason}，已跳过", provider=provider, model=model, reason=reason)})
    out: dict = {"skipped": skipped}
    if final is not None and final.get("ok") is True and (final.get("provider_name") or final.get("model_name")):
        provider, model = redact(final.get("provider_name") or "", limit=None), redact(final.get("model_name") or "", limit=None)
        out["served"] = {"provider": provider, "model": model, "label": f"{provider} / {model}"}
        out["served_model"] = out["served"]["label"]
    else:
        out["served"] = None
        out["served_note"] = t("未能确定实际响应模型")
    return out


def _lookup_served(ctx: Context, service: str, started: float, request_id: str | None) -> dict:
    """等网关回调写出日志后读取（最多 :data:`LOG_WAIT_SECONDS` 秒），整理成 :func:`_served_info` 的结果。"""
    deadline = time.monotonic() + LOG_WAIT_SECONDS
    while True:
        final, tries = _read_attempts(ctx.logs, service, started, request_id)
        if final is not None or time.monotonic() >= deadline:
            return _served_info(final, tries)
        time.sleep(LOG_POLL_SECONDS)


@router.post("/api/services/{name}/test")
def test_service(name: str, ctx: Context = Depends(get_ctx)) -> dict:
    """对外服务名端到端测试；显示真正响应的供应商/模型。

    用本机保存的访问密钥，经本机网关 ``127.0.0.1:<端口>/v1/messages`` 发一条 ``model=<服务名>``、``max_tokens=1`` 的请求。
    网关未运行、未设置访问密钥、上游报错都以 200 + ``ok=false`` + 文案返回（页面直接展示）；服务名非法 422。
    响应与日志都不含访问密钥：密钥只进请求头，报错摘要经 ``summarize_error`` 遮蔽。

    响应体里的 ``model`` 是网关回显的服务名，不能当作真实响应者；真实部署读网关请求日志（见 :func:`_read_attempts`）。

    Returns:
        ``{ok, ms, served, skipped, served_model?, served_note?, error?}``：``served`` 为 ``{provider, model, label}`` 或 ``None``；
        ``skipped`` 为中途失败被跳过的成员（``text`` 可直接显示）；``served_model`` 等于 ``served.label``，查不到时缺省，
        同时给 ``served_note``。失败（``ok=false``）时同样附 ``skipped``，说明前面哪些成员为什么失败。
    """
    if name not in SERVICE_NAMES:
        raise invalid(t("name 须是 {names}", names=i18n.join_list(SERVICE_NAMES)), "name")
    key = (snippets.reveal(ctx.home).get("key") or "").strip()
    if not key:
        return {"ok": False, "ms": 0, "error": t("尚未设置访问密钥，请先在接入页设置")}
    port = ctx.config()["settings"]["port"]
    body = json.dumps({"model": name, "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/messages", data=body, method="POST",
        headers={"Content-Type": "application/json", "x-api-key": key, "Authorization": f"Bearer {key}",
                 "anthropic-version": "2023-06-01"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 回环地址不走环境代理
    started = time.monotonic()
    started_wall = time.time()

    def spent() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        with opener.open(request, timeout=SERVICE_TEST_TIMEOUT) as response:
            response.read(65536)
            request_id = response.headers.get("x-litellm-call-id") or response.headers.get("x-request-id")
        return {"ok": True, "ms": spent(), **_lookup_served(ctx, name, started_wall, request_id)}
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read(4096).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 应答体只是提示
            text = ""
        finally:
            exc.close()
        headers = exc.headers
        request_id = (headers.get("x-litellm-call-id") or headers.get("x-request-id")) if headers else None
        detail = summarize_error(text, [key])
        extra = _lookup_served(ctx, name, started_wall, request_id)
        extra.pop("served_note", None)   # 失败时没有“实际响应者”，只保留失败成员列表
        return {"ok": False, "ms": spent(), "error": (t("网关返回 {code}：{detail}", code=exc.code, detail=detail) if detail else t("网关返回 {code}", code=exc.code)),
                "skipped": extra["skipped"]}
    except (socket.timeout, TimeoutError):
        return {"ok": False, "ms": spent(), "error": t("测试超时（{seconds} 秒无响应）", seconds=int(SERVICE_TEST_TIMEOUT))}
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            return {"ok": False, "ms": spent(), "error": t("测试超时（{seconds} 秒无响应）", seconds=int(SERVICE_TEST_TIMEOUT))}
        return {"ok": False, "ms": spent(), "error": t("连不上网关（127.0.0.1:{port}），请确认服务已启动", port=port)}
    except (OSError, ValueError):
        return {"ok": False, "ms": spent(), "error": t("连不上网关（127.0.0.1:{port}），请确认服务已启动", port=port)}
