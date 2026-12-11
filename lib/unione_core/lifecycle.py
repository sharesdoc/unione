"""Service lifecycle for the UniOne gateway: start/stop/restart, containers, port, install.

Start/stop never run the install script; they call ``docker compose`` directly
(dockerx). Failures raise :class:`LifecycleError` whose ``code`` lets the shell
(CLI exit code 1, HTTP 503/422/409) decide the mapping:

==============  ==============================================  ==========
code            meaning                                         suggested
==============  ==============================================  ==========
docker_down     Docker 未运行                                    exit 1 / 503
port_in_use     端口被其他进程占用 (detail: name, pid, port)       exit 1 / 422
port_invalid    端口非法或等于控制端口                              exit 2 / 422
not_installed   网关尚未安装                                       exit 1 / 409
not_ready       90 秒内未就绪                                      exit 1 / 504
unsupported     非 macOS 启动 Docker                              exit 1 / 422
busy            另一个生命周期操作进行中                           exit 1 / 409
failed          其它失败 (已脱敏)                                  exit 1 / 500
==============  ==============================================  ==========
"""

from __future__ import annotations

from .i18n import join_list, t

import importlib
import inspect
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import dockerx, models, portcheck, store
from . import gateway as gw
from .redact import redact

READY_TIMEOUT = 90
READY_INTERVAL = 1.0
LAST_OP_FILE = "last-op.json"

# Recommended step orders so tasks 8/12/13/16 register without a circular import.
ORDER_PREPARE, ORDER_PORT_CHECK, ORDER_SCRIPT = 10, 20, 30
ORDER_BUILD_APP, ORDER_LOGIN_ITEM, ORDER_FIRST_SCAN, ORDER_MIGRATE = 40, 50, 60, 70


class LifecycleError(RuntimeError):
    """A lifecycle action failed.

    Attributes:
        code: Machine-readable reason (see module docstring).
        detail: Extra safe data, e.g. ``{"process": "python", "pid": 12, "port": 4321}``.
    """

    def __init__(self, code: str, message: str, **detail: object) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- helpers

def _redact(text: str, home: str | os.PathLike[str] | None = None) -> str:
    """Mask secrets in a failure message via the shared :func:`unione_core.redact.redact`.
    Masks ``sk-`` keys, Bearer tokens, ``password=``-style pairs, URLs (with
    userinfo) and every secret value found in ``gateway/.env``. The whole message
    is kept (no 300-character cut) because lifecycle messages are short step texts.
    """
    secrets = []
    try:
        env_text = (gw.home_path(home) / "gateway" / ".env").read_text(encoding="utf-8")
        for line in env_text.splitlines():
            name, _, value = line.partition("=")
            if len(value) >= 8 and re.search(r"KEY|PASSWORD|SALT|SECRET", name):
                secrets.append(value)
    except (OSError, UnicodeError):
        pass
    return redact(text, secrets, limit=None)


def _settings(home: str | os.PathLike[str] | None) -> dict:
    """Return ``config.settings`` (creates the default store when absent)."""
    return store.read(home)["settings"]


def _ensure_docker() -> None:
    """Raise ``docker_down`` unless ``docker info`` answers within 5 seconds."""
    if not dockerx.docker_running():
        raise LifecycleError("docker_down", t("Docker 未运行"))


def _heal_port(home: str | os.PathLike[str] | None) -> bool:
    """Self-heal a half-finished port change: make ``settings.port`` follow ``gateway/.env``.

    Port changes write ``.env`` first and ``settings.port`` second (two files, not atomic).
    A process killed in between leaves ``.env`` = new and ``settings`` = old, after which
    :func:`status` reported ``not_installed`` and start/stop failed. ``.env`` is what the
    containers were (or will be) started with, so it wins. Best effort: any unreadable,
    malformed or out-of-range value leaves everything untouched; never raises.
    Traceability: .

    Returns:
        True when ``settings.port`` was rewritten.
    """
    try:
        env_file = gw.home_path(home).absolute() / "gateway" / ".env"
        if env_file.is_symlink() or not env_file.is_file():
            return False
        values = [line[len("LITELLM_PORT="):].strip()
                  for line in env_file.read_text(encoding="utf-8").splitlines() if line.startswith("LITELLM_PORT=")]
        if len(values) != 1 or not values[0].isdigit():
            return False
        port = int(values[0])
        settings = _settings(home)
        if not 1024 <= port <= 65535 or port == settings["control_port"] or port == settings["port"]:
            return False

        def mutate(config: dict) -> None:
            config["settings"]["port"] = port

        store.update(mutate, home=home)
        return True
    except (OSError, UnicodeError, ValueError, KeyError, store.StorageError, models.ValidationError):
        return False


def _target(home: str | os.PathLike[str] | None) -> dockerx.Target:
    """Resolve the compose target or raise ``not_installed``/``failed``."""
    _heal_port(home)
    try:
        return dockerx.resolve_target(home)
    except gw.GatewayError as exc:
        text = str(exc)
        if "unavailable" in text:
            raise LifecycleError("not_installed", t("网关尚未安装，请先执行 install")) from exc
        raise LifecycleError("failed", _redact(text, home)) from exc


def _port_message(port: int, who: list[portcheck.Listener]) -> str:
    """Build the user-facing "端口 N 被 name(pid) 占用" text."""
    return t("端口 {port} 被 {owners} 占用", port=port, owners=join_list([item.describe() for item in who]))


def _check_port_free(port: int) -> None:
    """Raise ``port_in_use`` (with process name and pid) when ``port`` is taken.

    Raises:
        LifecycleError: ``port_in_use`` when occupied; ``failed`` when neither
            lsof nor ss is usable.
    """
    try:
        who = portcheck.listeners(port)
    except portcheck.PortCheckError as exc:
        raise LifecycleError("failed", t("无法检查端口占用（缺少 lsof 与 ss）")) from exc
    if who:
        raise LifecycleError("port_in_use", _port_message(port, who), port=port,
                             process=who[0].name, pid=who[0].pid)


_OP_LOCK = threading.Lock()


class _Operation:
    """Context manager making lifecycle actions mutually exclusive (in-process)."""

    def __enter__(self) -> "_Operation":
        if not _OP_LOCK.acquire(blocking=False):
            raise LifecycleError("busy", t("另一个启停操作正在进行，请稍后再试"))
        return self

    def __exit__(self, *_exc: object) -> None:
        _OP_LOCK.release()


def record_last_op(op: str, ok: bool, message: str, home: str | os.PathLike[str] | None = None) -> dict:
    """Persist ``run/last-op.json`` (read by as ``last_op``).

    Returns:
        ``{"op", "ok", "message" (redacted), "at" (UTC ISO-8601)}``.
    """
    from . import models
    root = gw.home_path(home)
    value = {"op": op, "ok": bool(ok), "message": _redact(message, home), "at": models.utc_now()}
    run = root / "run"
    store._ensure_layout(root)
    with store._file_lock(run / "last-op.lock"):
        store.atomic_json_write(run / LAST_OP_FILE, value)
    return value


def get_last_op(home: str | os.PathLike[str] | None = None) -> dict | None:
    """Return the last recorded operation or ``None``."""
    run = gw.home_path(home) / "run"
    if not (run / LAST_OP_FILE).is_file():
        return None
    try:
        return store.locked_json_read(run / LAST_OP_FILE, run / "last-op.lock")  # type: ignore[return-value]
    except store.StorageError:
        return None


def wait_ready(port: int, timeout: float = READY_TIMEOUT, interval: float = READY_INTERVAL) -> bool:
    """Poll ``GET http://127.0.0.1:<port>/health/readiness`` until HTTP 200.

    Args:
        port: Gateway host port.
        timeout: Seconds to wait (default 90).
        interval: Seconds between probes.

    Returns:
        True once ready; False after ``timeout``.
    """
    deadline = time.monotonic() + timeout
    while True:
        if _probe_ready(port):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def _probe_ready(port: int) -> bool:
    """One readiness probe (3 s timeout); any error counts as not ready."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health/readiness", timeout=3) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _reconcile(home: str | os.PathLike[str] | None) -> str:
    """Trigger ``sync.reconcile`` when delivered; skip otherwise.

    Failures never fail the lifecycle
    action; the returned word is ``done``, ``skipped`` or ``failed``.
    """
    try:
        func = importlib.import_module("unione_core.sync").reconcile
    except (ImportError, AttributeError):
        return "skipped"
    try:
        func(home=home) if "home" in inspect.signature(func).parameters else func()
        return "done"
    except Exception:  # noqa: BLE001 - reconcile errors must not break start/stop
        return "failed"


# --------------------------------------------------------------------------- status

def status(home: str | os.PathLike[str] | None = None) -> dict:
    """Report Docker, containers, readiness and the last operation.

    Never raises for "Docker down" or "not installed"; those are states.

    Returns:
        ``{"state": running|stopped|starting|error|docker_down|not_installed,
        "docker": bool, "port": int, "containers": {"gateway","db"} each one of
        running/stopped/starting/stopping/restarting/error/missing/unknown,
        "ready": bool, "last_op": dict|None}``.
    """
    _heal_port(home)
    port = int(_settings(home)["port"])
    result = {"state": "docker_down", "docker": False, "port": port,
              "containers": {"gateway": "unknown", "db": "unknown"}, "ready": False,
              "last_op": get_last_op(home)}
    if not dockerx.docker_running():
        return result
    result["docker"] = True
    try:
        target = dockerx.resolve_target(home)
    except gw.GatewayError:
        result["state"] = "not_installed"
        return result
    containers = dockerx.container_states(target)
    result["containers"] = containers
    try:   # 逐容器明细（容器名/健康/运行时长），失败不影响状态判断
        result["container_details"] = dockerx.container_details(target)
    except Exception:  # noqa: BLE001
        result["container_details"] = []
    group = containers["gateway"]
    if group == "running" and containers["db"] == "running":
        result["ready"] = _probe_ready(port)
        result["state"] = "running" if result["ready"] else "starting"
    elif group in ("starting", "restarting") or containers["db"] in ("starting", "restarting"):
        result["state"] = "starting"
    elif group in ("stopped", "missing") and containers["db"] in ("stopped", "missing"):
        result["state"] = "stopped"
    else:
        result["state"] = "error"
    return result


# --------------------------------------------------------------------------- start/stop

def _bring_up(home: str | os.PathLike[str] | None, target: dockerx.Target, port: int) -> dict:
    """``compose up -d``, wait for readiness (<=90 s), then reconcile.

    Raises:
        LifecycleError: ``not_ready`` on timeout, ``failed`` on compose errors.
    """
    try:
        dockerx.up(target)
    except dockerx.DockerError as exc:
        raise LifecycleError("failed", _redact(str(exc), home)) from exc
    if not wait_ready(port):
        raise LifecycleError("not_ready", t("网关 90 秒内未就绪，请查看 unione logs --container；镜像首次拉取较慢时稍后用 status 确认"))
    return {"state": "running", "port": port, "reconcile": _reconcile(home)}


def _gateway_running(target: dockerx.Target) -> bool:
    """True when the front proxy (the port publisher) is already up."""
    return dockerx.container_states(target)["gateway"] in ("running", "starting", "restarting")


def start(home: str | os.PathLike[str] | None = None) -> dict:
    """Start every container and wait up to 90 s for readiness.

    Order: Docker check (never auto-launches Docker) -> installed check ->
    port check (skipped when the gateway itself already holds the port) ->
    ``compose up -d`` -> readiness -> reconcile.

    Raises:
        LifecycleError: docker_down / not_installed / port_in_use / not_ready / busy / failed.
    """
    return _recorded("start", home, _start)


def _start(home: str | os.PathLike[str] | None) -> dict:
    _ensure_docker()
    target = _target(home)
    port = int(_settings(home)["port"])
    if not _gateway_running(target):
        _check_port_free(port)
    return _bring_up(home, target, port)


def stop(home: str | os.PathLike[str] | None = None) -> dict:
    """``compose stop`` of all containers; idempotent.

    Raises:
        LifecycleError: docker_down / not_installed / busy / failed.
    """
    return _recorded("stop", home, _stop)


def _stop(home: str | os.PathLike[str] | None) -> dict:
    _ensure_docker()
    target = _target(home)
    try:
        dockerx.stop(target)
    except dockerx.DockerError as exc:
        raise LifecycleError("failed", _redact(str(exc), home)) from exc
    return {"state": "stopped"}


def restart(home: str | os.PathLike[str] | None = None) -> dict:
    """Stop then start; a failure midway leaves the service stopped.

    Raises:
        LifecycleError: as :func:`start` and :func:`stop`.
    """
    return _recorded("restart", home, lambda h: (_stop(h), _start(h))[1])


def _recorded(op: str, home: str | os.PathLike[str] | None, action: Callable[[object], dict]) -> dict:
    """Run ``action`` under the operation lock and write ``last_op`` (ok or failure)."""
    with _Operation():
        try:
            result = action(home)
        except LifecycleError as exc:
            if exc.code not in ("docker_down", "not_installed"):
                record_last_op(op, False, str(exc), home)
            raise
        record_last_op(op, True, {"start": t("已启动"), "stop": t("已停止"), "restart": t("已重启")}[op], home)
        return result


def container_action(target_name: str, action: str, home: str | os.PathLike[str] | None = None) -> dict:
    """Start/stop/restart one dependency container group .

    Args:
        target_name: ``gateway`` (litellm + unione-proxy) or ``db``.
        action: ``start`` | ``stop`` | ``restart``.
        home: UniOne data root.

    Returns:
        ``{"containers": {...}, "warning": str|None, "ready": bool|None, "reconcile": ...}``.
        Stopping/restarting ``db`` adds a warning that the gateway will turn unhealthy.

    Raises:
        LifecycleError: ``failed`` for an unknown name/action, plus docker_down /
            not_installed / busy; starting the gateway waits <=90 s (not_ready).
    """
    # 除组名 gateway/db 外，也可按 compose 服务名（litellm/unione-proxy/db）单独操作一个容器。
    single = target_name in ("litellm", "unione-proxy")
    if (target_name not in dockerx.SERVICE_GROUPS and not single) or action not in ("start", "stop", "restart"):
        raise LifecycleError("failed", t("不支持的容器或动作"))
    with _Operation():
        _ensure_docker()
        target = _target(home)
        services = [target_name] if single else dockerx.SERVICE_GROUPS[target_name]
        group_name = "gateway" if single else target_name
        try:
            {"start": dockerx.start, "stop": dockerx.stop, "restart": dockerx.restart}[action](target, services)
        except dockerx.DockerError as exc:
            raise LifecycleError("failed", _redact(str(exc), home)) from exc
        result: dict = {"warning": None, "ready": None, "reconcile": None}
        if target_name == "db" and action in ("stop", "restart"):
            result["warning"] = t("数据库容器已停止或重启，网关将不健康，直至数据库恢复")
        containers = dockerx.container_states(target)
        if group_name == "gateway" and action in ("start", "restart") and containers["db"] == "running":
            port = int(_settings(home)["port"])
            result["ready"] = wait_ready(port)
            if not result["ready"]:
                raise LifecycleError("not_ready", t("网关 90 秒内未就绪，请查看 unione logs --container"))
            result["reconcile"] = _reconcile(home)
        result["containers"] = dockerx.container_states(target)
        return result


def start_docker() -> dict:
    """Launch Docker Desktop with ``open -a Docker``.

    Only call this on an explicit user click; ``start`` never does. Returns
    immediately after ``open`` -- observe readiness via :func:`status`.

    Returns:
        ``{"already_running": bool, "launched": bool}``.

    Raises:
        LifecycleError: ``unsupported`` on non-macOS; ``failed`` when ``open`` fails.
    """
    if sys.platform != "darwin":
        raise LifecycleError("unsupported", t("本平台不支持自动启动 Docker，请手工启动"))
    if dockerx.docker_running():
        return {"already_running": True, "launched": False}
    try:
        dockerx.open_docker_app()
    except dockerx.DockerError as exc:
        raise LifecycleError("failed", str(exc)) from exc
    return {"already_running": False, "launched": True}


# --------------------------------------------------------------------------- port change

def _write_env_port(gateway_dir: Path, port: int) -> None:
    """Replace only the ``LITELLM_PORT=`` line of ``gateway/.env`` (mode 0600).

    Raises:
        LifecycleError: The file is unreadable or has not exactly one such line.
    """
    env_file = gateway_dir / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeError) as exc:
        raise LifecycleError("failed", t("无法读取网关 .env")) from exc
    index = [i for i, line in enumerate(lines) if line.startswith("LITELLM_PORT=")]
    if len(index) != 1:
        raise LifecycleError("failed", t("网关 .env 缺少唯一的 LITELLM_PORT 行"))
    lines[index[0]] = f"LITELLM_PORT={port}\n"
    try:
        store._atomic_bytes(env_file, "".join(lines).encode("utf-8"), 0o600)
    except store.StorageError as exc:
        raise LifecycleError("failed", t("无法写入网关 .env")) from exc


def _save_port(home: str | os.PathLike[str] | None, gateway_dir: Path, port: int) -> None:
    """Write ``.env`` first, then ``settings.port`` (keeps installer validation consistent)."""
    _write_env_port(gateway_dir, port)

    def mutate(config: dict) -> None:
        config["settings"]["port"] = port

    store.update(mutate, home=home)


def validate_port(new_port: object, home: str | os.PathLike[str] | None = None) -> int:
    """Synchronous port validation shared by CLI and ``PUT /api/service``.

    Checks: integer 1024-65535, not the control port, Docker running, not occupied.

    Returns:
        The validated port as ``int``.

    Raises:
        LifecycleError: port_invalid / docker_down / port_in_use (with process and pid).
    """
    settings = _settings(home)
    if type(new_port) is not int or not 1024 <= new_port <= 65535:
        raise LifecycleError("port_invalid", t("端口须为 1024-65535 的整数"))
    if new_port == settings["control_port"]:
        raise LifecycleError("port_invalid", t("端口不能等于控制服务端口 {port}", port=settings['control_port']))
    _ensure_docker()
    _check_port_free(new_port)
    return new_port


def set_port(new_port: object, home: str | os.PathLike[str] | None = None, background: bool = True) -> dict:
    """Change the gateway port: validate, save, then restart.

    Unchanged port -> ``{"changed": False}`` without restart. Otherwise the
    synchronous checks run (see :func:`validate_port`) and the apply step
    "stop -> write .env + settings.port -> compose up -> ready -> reconcile"
    runs in a daemon thread (``background=True``, HTTP 202) or inline
    (``background=False``, CLI/tests). On failure the old port is restored
    and the service restarted; the outcome lands in ``last_op`` (op ``set_port``).
    If the service was stopped, the port is only saved (not started).

    Raises:
        LifecycleError: Synchronous validation failures, ``not_installed``, ``busy``.
    """
    old = int(_settings(home)["port"])
    if new_port == old and type(new_port) is int:
        return {"changed": False, "port": old}
    port = validate_port(new_port, home)
    target = _target(home)
    if not _OP_LOCK.acquire(blocking=False):
        raise LifecycleError("busy", t("另一个启停操作正在进行，请稍后再试"))
    try:
        was_running = _gateway_running(target)
    except Exception:
        _OP_LOCK.release()
        raise
    if background:
        threading.Thread(target=_apply_port, args=(home, target, old, port, was_running), daemon=True,
                         name="unione-set-port").start()
        return {"changed": True, "accepted": True, "port": port}
    _apply_port(home, target, old, port, was_running)
    last = get_last_op(home) or {}
    if not last.get("ok"):
        raise LifecycleError("failed", last.get("message") or t("端口修改失败"))
    return {"changed": True, "accepted": False, "port": port}


def _apply_port(home: str | os.PathLike[str] | None, target: dockerx.Target, old: int, new: int,
                was_running: bool) -> None:
    """Background body of :func:`set_port`; always releases the operation lock.

    Rolls back ``.env`` and ``settings.port`` to ``old`` (and restarts if the
    service was running) when any step fails or readiness times out.
    """
    try:
        try:
            if was_running:
                dockerx.stop(target)
            _save_port(home, target.gateway_dir, new)
            if was_running:
                dockerx.up(target)
                if not wait_ready(new):
                    raise LifecycleError("not_ready", t("{new} 重启未就绪", new=new))
                _reconcile(home)
            record_last_op("set_port", True, t("端口已改为 {new}", new=new), home)
        except (LifecycleError, dockerx.DockerError, store.StorageError) as exc:
            reason = str(exc)
            try:
                _save_port(home, target.gateway_dir, old)
                if was_running:
                    dockerx.up(target)
                    wait_ready(old)
                    _reconcile(home)
                reason += t("，已回退到 {old}", old=old)
            except Exception as rollback:  # noqa: BLE001 - report, never raise from the thread
                reason += t("，回退 {old} 也失败：{rollback}", old=old, rollback=rollback)
            record_last_op("set_port", False, reason, home)
    finally:
        _OP_LOCK.release()


# --------------------------------------------------------------------------- install framework

@dataclass(frozen=True)
class Step:
    """One ordered install/uninstall step.

    Attributes:
        order: Ascending run order (see ``ORDER_*`` constants).
        name: Unique step name used in results and error text.
        func: ``func(context: dict) -> None``; raise to abort. Context keys:
            ``home``, ``repo_root``, ``script_path``, ``gateway`` (after the
            script step) and ``results`` (names completed so far).
        phase: ``"install"`` or ``"uninstall"``.
    """

    order: int
    name: str
    func: Callable[[dict], None]
    phase: str = "install"


_STEPS: dict[tuple[str, str], Step] = {}


def register_step(order: int, name: str, func: Callable[[dict], None], phase: str = "install",
                  replace: bool = False) -> None:
    """Register an install (or uninstall) step; tasks 8/12/13/16 call this.

    Raises:
        ValueError: Bad phase, or the name exists and ``replace`` is False.
    """
    if phase not in ("install", "uninstall"):
        raise ValueError("phase must be install or uninstall")
    key = (phase, name)
    if key in _STEPS and not replace:
        raise ValueError(f"step {name} already registered")
    _STEPS[key] = Step(order, name, func, phase)


def steps(phase: str = "install") -> list[Step]:
    """Return registered steps of ``phase`` sorted by order (then name)."""
    return sorted((s for s in _STEPS.values() if s.phase == phase), key=lambda s: (s.order, s.name))


def _step_prepare(ctx: dict) -> None:
    """Step 1: preset gateway files (config.yaml, callbacks, proxy, logs)."""
    ctx["gateway"] = gw.prepare_gateway(ctx["home"], ctx["repo_root"])


def own_gateway_holds_port(gateway_dir: Path, port: int) -> bool:
    """端口是否正由本数据目录自己的网关容器发布（重复安装时不应视为被占用）。

    试用版网关已在运行时再次执行安装，端口检查把自己的
    容器（经 Docker 后台进程监听）误报为“被 com.docker.backend 占用”。

    判定：``docker ps --filter publish=<port>`` 列出的每个容器，其 compose 项目名都属于本目录
    可接受的项目名（:func:`gateway._accepted_projects`）时返回 True；查不到、出错或混有
    其他项目一律返回 False（按占用处理，保持保守）。

    Args:
        gateway_dir: ``<home>/gateway`` 目录。
        port: 要检查的宿主端口。
    """
    try:
        result = subprocess.run(
            ["docker", "ps", "--filter", f"publish={port}",
             "--format", '{{.Label "com.docker.compose.project"}}'],
            capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    projects = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0 or not projects:
        return False
    try:
        accepted = set(gw._accepted_projects(gateway_dir))
    except gw.GatewayError:
        return False
    return all(name in accepted for name in projects)


def _step_port_check(ctx: dict) -> None:
    """Step 2: port self-check; occupied -> ``port_in_use`` (no auto port, no kill).

    端口由本目录自己的网关容器占用时视为可继续（重复安装幂等）。
    """
    gateway_dir = gw.home_path(ctx["home"]).absolute() / "gateway"
    port = gw.configured_port(gateway_dir)
    if own_gateway_holds_port(gateway_dir, port):
        return
    _check_port_free(port)


def _step_script(ctx: dict) -> None:
    """Step 3: run ``install-litellm.sh --yes`` through :func:`gateway.install`."""
    ctx["gateway"] = gw.install(ctx["home"], ctx["script_path"], ctx["repo_root"])


register_step(ORDER_PREPARE, "prepare_files", _step_prepare)
register_step(ORDER_PORT_CHECK, "port_check", _step_port_check)
register_step(ORDER_SCRIPT, "run_script", _step_script)


def _run_steps(phase: str, ctx: dict) -> list[str]:
    """Run registered steps in order; wrap failures with the step name."""
    for step in steps(phase):
        try:
            step.func(ctx)
        except LifecycleError:
            raise
        except gw.GatewayError as exc:
            raise LifecycleError("failed", t("步骤 {name} 失败：{error}", name=step.name, error=_redact(str(exc), ctx['home']))) from exc
        except Exception as exc:  # noqa: BLE001 - steps come from other tasks
            raise LifecycleError("failed", t("步骤 {name} 失败：{error}", name=step.name, error=_redact(str(exc), ctx['home']))) from exc
        ctx["results"].append(step.name)
    return ctx["results"]


def install(home: str | os.PathLike[str] | None = None, script_path: str | os.PathLike[str] | None = None,
            repo_root: str | os.PathLike[str] | None = None) -> dict:
    """Install the gateway: Docker check, then the ordered step registry.

    Built-in steps: prepare files -> port self-check -> run the script. Later
    tasks add build App / login item / first scan / legacy migration via
    :func:`register_step`.

    Returns:
        ``{"steps": [completed names], "gateway": str}``.

    Raises:
        LifecycleError: docker_down / port_in_use / failed (names the step) / busy.
    """
    with _Operation():
        _ensure_docker()
        ctx = {"home": home, "repo_root": repo_root, "script_path": script_path, "gateway": None, "results": []}
        _run_steps("install", ctx)
        return {"steps": ctx["results"], "gateway": str(ctx["gateway"])}


def uninstall(home: str | os.PathLike[str] | None = None, delete_data: bool = False,
              confirm_delete_data: bool = False, script_path: str | os.PathLike[str] | None = None,
              repo_root: str | os.PathLike[str] | None = None) -> dict:
    """Uninstall: ``compose down`` (keep data) or script ``uninstall --yes`` (delete data).

    Containers are handled by :func:`gateway.uninstall`; then the registered
    ``uninstall`` steps run (remove login item and App).

    Raises:
        LifecycleError: docker_down / not_installed / failed / busy.
    """
    with _Operation():
        _ensure_docker()
        try:
            gw.uninstall(home, delete_data=delete_data, confirm_delete_data=confirm_delete_data,
                         script_path=script_path, repo_root=repo_root)
        except gw.GatewayError as exc:
            code = "not_installed" if "unavailable" in str(exc) else "failed"
            raise LifecycleError(code, _redact(str(exc), home)) from exc
        ctx = {"home": home, "repo_root": repo_root, "script_path": script_path, "gateway": None, "results": []}
        _run_steps("uninstall", ctx)
        return {"steps": ctx["results"], "data_deleted": bool(delete_data)}


def reinstall(home: str | os.PathLike[str] | None = None, script_path: str | os.PathLike[str] | None = None,
              repo_root: str | os.PathLike[str] | None = None) -> dict:
    """Uninstall (keeping data) then install again; config and keys survive."""
    result = uninstall(home, script_path=script_path, repo_root=repo_root)
    return {"uninstall": result, "install": install(home, script_path, repo_root)}
