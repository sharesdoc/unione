"""请求处理共用的上下文与小工具。

"""

from __future__ import annotations

from unione_core.i18n import t

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from fastapi import Request

from unione_core import health, secrets, store

from . import ops
from .auth import AuthState
from .errors import ApiError, convert, invalid
from .logs import LogReader
from .tasks import OpTracker, StatusCache, SyncRunner


@dataclass
class Context:
    """控制服务运行期共享对象，挂在 ``app.state.ctx``。

    Attributes:
        home: 数据目录（``$UNIONE_HOME``）。
        port: 控制服务实际监听端口。
        auth: 令牌与会话。
        tracker: 长操作互斥。
        cache: Docker/容器/服务状态缓存。
        syncer: 保存后触发对账。
        logs: 请求日志读取器。
        hooks: 外部挂接点；``autostart(enabled: bool)`` 由 接上登录项（None 表示未接）。
    """

    home: Path
    port: int
    auth: AuthState
    tracker: OpTracker
    cache: StatusCache
    syncer: SyncRunner
    logs: LogReader
    hooks: dict[str, Callable[..., Any]]

    # ---- 读 -------------------------------------------------------------------
    def config(self) -> dict:
        """读当前配置（失败映射为契约错误）。"""
        try:
            return store.read(self.home)
        except Exception as exc:  # noqa: BLE001
            raise convert(exc) from exc

    def health_doc(self) -> dict:
        """读可用状态（无锁、不抛错）。"""
        return health.read(self.home)

    def masks(self) -> dict[str, str | None]:
        """供应商 id -> 等长打码值。"""
        try:
            return ops.provider_masks({"providers": secrets.get("providers", {}, home=self.home)})
        except Exception as exc:  # noqa: BLE001
            raise convert(exc) from exc

    # ---- 写 -------------------------------------------------------------------
    def save(self, mutator: Callable, expected: int | None, pair: bool = False) -> dict:
        """在 store 事务内应用变更并返回保存后的配置。

        Args:
            mutator: ``fn(config)``（pair=False）或 ``fn(config, secrets_doc)``（pair=True）。
            expected: 期望 revision，不符 409。
            pair: 是否同时修改 secrets.json。

        Raises:
            ApiError: 契约错误（404/409/422/500）。
        """
        try:
            if pair:
                return store._update_pair(mutator, expected_revision=expected, home=self.home)
            return store.update(mutator, expected_revision=expected, home=self.home)
        except Exception as exc:  # noqa: BLE001
            raise convert(exc) from exc

    def saved(self, revision: int, **extra: Any) -> dict:
        """修改类接口统一响应：``{revision, sync:{state, detail}, ...extra}``；保存后异步触发一次对账。"""
        return {"revision": revision, "sync": self.syncer.trigger(), **extra}

    def check_revision(self, expected: int | None) -> dict:
        """不写入时的 expected_revision 检查（无操作分支用）；返回当前配置。"""
        config = self.config()
        if expected is not None and expected != config["revision"]:
            raise ApiError(409, "conflict", t("配置已在别处更新，请刷新后重试"))
        return config


def get_ctx(request: Request) -> Context:
    """FastAPI 依赖：取运行上下文。"""
    return request.app.state.ctx


def body_of(payload: object) -> dict:
    """请求体 -> dict；空体视为 {}。"""
    return payload if isinstance(payload, dict) else {}


def pop_expected(body: dict, request: Request) -> int | None:
    """取出 ``expected_revision``（请求体优先，其次查询参数），并从 body 中移除。

    Raises:
        ApiError: 422，不是非负整数。
    """
    raw = body.pop("expected_revision", None)
    if raw is None:
        raw = request.query_params.get("expected_revision")
        if raw is not None:
            try:
                raw = int(raw)
            except ValueError:
                raise invalid(t("expected_revision 必须是整数"), "expected_revision") from None
    if raw is None:
        return None
    if type(raw) is not int or raw < 0:
        raise invalid(t("expected_revision 必须是非负整数"), "expected_revision")
    return raw


def log_dir(home: Path) -> Path:
    """网关请求日志目录。"""
    return home / "gateway" / "logs"


def env_port(name: str = "UNIONE_CTL_PORT") -> int | None:
    """从环境变量读控制服务端口覆盖值（没有则 None）。"""
    raw = os.environ.get(name)
    return int(raw) if raw and raw.isdigit() else None
