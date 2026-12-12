"""FastAPI 应用工厂：令牌/Host/Origin 校验中间件、统一错误体、/ui 入口与静态页托管。

~；（GET /ui）。
"""

from __future__ import annotations

from unione_core import i18n
from unione_core.i18n import t

import contextlib
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from unione_core import store
from unione_core.redact import redact

from . import routes_models, routes_routes, routes_service
from .auth import COOKIE_NAME, AuthState
from .context import Context, env_port, log_dir
from .errors import ApiError, convert
from .logs import LogReader
from .scan_job import ScanJob
from .measure_job import MeasureJob
from .test_job import TestJob
from .tasks import BackgroundTasks, OpTracker, StatusCache, SyncRunner

LOGGER = logging.getLogger("unione.ctl")
WEB_DIR = Path(__file__).resolve().parent / "web"
def placeholder() -> str:
    """设置页界面文件缺失时的占位页（按当前请求语言）。"""
    return t("<!doctype html><meta charset=utf-8><title>UniOne</title><p>UniOne 控制服务运行中，设置页界面文件尚未安装（lib/unione_ctl/web/index.html）。</p>")



# 不写访问日志的路径：密钥原文出口（“请求与响应不写日志”）与高频轮询
QUIET_SUFFIXES = ("/secret", "/key/reveal")
QUIET_PATHS = ("/api/changes", "/api/logs/new")


def resolve_port(home: str | os.PathLike[str] | None, port: int | None = None) -> int:
    """确定控制服务端口：显式参数 > 环境变量 UNIONE_CTL_PORT > ``settings.control_port``。

    Raises:
        ValueError: 端口超范围或等于网关端口（B ：不得相等）。
    """
    settings = store.read(home)["settings"]
    chosen = port or env_port() or settings["control_port"]
    if not 1024 <= chosen <= 65535:
        raise ValueError(t("控制服务端口须为 1024-65535"))
    if chosen == settings["port"]:
        raise ValueError(t("控制服务端口不能等于网关端口"))
    return chosen


def create_app(home: str | os.PathLike[str] | None = None, port: int | None = None, *, background: bool = False,
               monitor: bool = True, token: str | None = None, hooks: dict[str, Callable[..., Any]] | None = None,
               status_probe: Callable[..., dict] | None = None, write_runtime: bool = True) -> FastAPI:
    """创建控制服务应用。

    Args:
        home: 数据目录，默认 ``$UNIONE_HOME`` 或 ``~/.unione``。
        port: 实际监听端口（Host/Origin 校验用），省略按 :func:`resolve_port`。
        background: 是否在启动时开后台循环（5 秒状态/60 秒对账/首次扫描）；测试默认关。
        monitor: background 为真时是否托管健康监测器。
        token: 指定会话令牌（测试用），省略随机生成。
        hooks: 外部挂接点，如 ``{"autostart": fn(enabled)}``（接登录项）。
        status_probe: 替换 ``lifecycle.status``（测试用）。
        write_runtime: 是否写 ``run/ctl.token``（及启动后 ctl.pid、ctl.port）。

    Returns:
        FastAPI 应用；运行期对象在 ``app.state.ctx``，后台任务在 ``app.state.tasks``。
    """
    root = store.home_path(home)
    actual_port = resolve_port(root, port)
    auth = AuthState(actual_port, token)
    tracker = OpTracker()
    ctx = Context(home=root, port=actual_port, auth=auth, tracker=tracker, cache=StatusCache(root, tracker, status_probe),
                  syncer=SyncRunner(root), logs=LogReader(log_dir(root)), hooks=hooks if hooks is not None else {})
    tasks = BackgroundTasks(root, ctx.cache, monitor=monitor) if background else None
    if write_runtime:
        auth.write_token_file(root / "run")

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        run = root / "run"
        if write_runtime:
            for name, value in (("ctl.pid", os.getpid()), ("ctl.port", actual_port)):
                (run / name).write_text(f"{value}\n", encoding="utf-8")
        if tasks is not None:
            tasks.start()
        try:
            yield
        finally:
            if tasks is not None:
                tasks.stop()
            ctx.syncer.shutdown()
            if write_runtime:
                for name in ("ctl.pid", "ctl.port", "ctl.token"):
                    with contextlib.suppress(OSError):
                        (run / name).unlink()

    app = FastAPI(title="UniOne 控制服务", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.ctx = ctx
    app.state.tasks = tasks
    # 扫描后把没扫到的旧大模型交给健康监测器立即复测
    app.state.scan_job = ScanJob(root, on_saved=ctx.syncer.trigger, on_retest=tasks.retest if tasks is not None else None)   #
    app.state.test_job = TestJob(root, on_saved=ctx.syncer.trigger)   #
    app.state.measure_job = MeasureJob(root, on_saved=ctx.syncer.trigger)   #
    for module in (routes_service, routes_models, routes_routes):
        app.include_router(module.router)

    # ---- 统一错误体 ---------------------------------------------------------
    def error_response(error: ApiError) -> JSONResponse:
        return JSONResponse(status_code=error.status, content=error.body())

    @app.exception_handler(ApiError)
    async def _api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation(_request: Request, exc: RequestValidationError) -> JSONResponse:
        loc = [part for part in (exc.errors()[0].get("loc") or []) if isinstance(part, str) and part != "body"]
        return error_response(ApiError(422, "invalid", t("请求格式或参数非法"), ".".join(loc) or None))

    @app.exception_handler(StarletteHTTPException)
    async def _http(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return error_response(ApiError(404, "not_found", t("资源不存在")))
        return error_response(ApiError(exc.status_code, "invalid", t("请求不被支持")))

    # ---- 鉴权/校验/日志中间件 -------------------------------------------------
    @app.middleware("http")
    async def guard(request: Request, call_next):
        """顺序：Host(403) -> Origin(403) -> 令牌换 Cookie（/ui?t=）-> Cookie(401) -> 业务 -> 统一头与日志。"""
        started = time.monotonic()
        i18n.set_lang(i18n.lang_from_header(request.headers.get("accept-language")))   # 本请求的文案语言（缺省 zh）
        path = request.url.path
        guarded = path == "/ui" or path.startswith("/ui/") or path.startswith("/api/")
        response: JSONResponse | RedirectResponse | None = None
        if not auth.host_ok(request.headers.get("host")):
            response = error_response(ApiError(403, "forbidden_host", t("Host 不合法")))
        elif not auth.origin_ok(request.headers.get("origin")):
            response = error_response(ApiError(403, "forbidden_host", t("Origin 不合法")))
        elif guarded:
            exchange = path == "/ui" and "t" in request.query_params
            if exchange:
                if auth.token_ok(request.query_params.get("t")):
                    response = RedirectResponse("/ui", status_code=302)
                    response.set_cookie(COOKIE_NAME, auth.new_session(), httponly=True, samesite="strict", path="/")
                else:
                    response = error_response(ApiError(401, "unauthorized", t("会话令牌无效")))
            elif not auth.session_ok(request.cookies.get(COOKIE_NAME)):
                response = error_response(ApiError(401, "unauthorized", t("会话令牌缺失或无效")))
        if response is None:
            try:
                response = await call_next(request)
            except Exception as exc:  # noqa: BLE001 - 未预期异常统一成 500 内部错误体，细节只进 ctl.log
                LOGGER.error("unhandled error on %s: %s: %s", path, type(exc).__name__, redact(exc))
                response = error_response(convert(exc))
        if path.startswith("/api/") or path == "/ui":
            response.headers.setdefault("Cache-Control", "no-store")
        if not (path.endswith(QUIET_SUFFIXES) or path in QUIET_PATHS):
            # 只记方法、路径（不含查询串，令牌在查询串里）与状态码
            LOGGER.info("%s %s %s %dms", request.method, path, response.status_code,
                        int((time.monotonic() - started) * 1000))
        return response

    # ---- 入口页与静态资源 ------------------------------------------
    @app.get("/ui")
    def ui_index(request: Request):
        """ GET /ui：返回设置页入口。``?t=`` 换 Cookie 的 302 由中间件完成；这里已通过 Cookie 校验。"""
        index = WEB_DIR / "index.html"
        if index.is_file():
            # 把已保存的界面语言写进入口页 <meta name="unione-ui-lang">，页面脚本据此同步决定语言（无需先发请求）
            try:
                saved = request.app.state.ctx.config()["settings"].get("ui_lang")
            except Exception:  # noqa: BLE001  读配置失败不影响入口页，回退按浏览器语言
                saved = None
            html = index.read_text(encoding="utf-8")
            if saved in ("zh", "en"):
                html = html.replace('<meta name="unione-ui-lang" content="">', f'<meta name="unione-ui-lang" content="{saved}">', 1)
            return HTMLResponse(html)   # Cache-Control: no-store 由中间件统一加
        return HTMLResponse(placeholder())

    @app.get("/ui/{asset:path}")
    def ui_asset(asset: str):
        """托管 ``lib/unione_ctl/web/`` 下的静态资源（路径穿越一律 404）。"""
        target = (WEB_DIR / asset).resolve()
        if WEB_DIR.resolve() not in target.parents or not target.is_file():
            raise ApiError(404, "not_found", t("资源不存在"))
        # 静态资源每次都向服务端确认是否有更新（no-cache + ETag），避免设置窗口沿用旧版本页面脚本。
        return FileResponse(target, headers={"Cache-Control": "no-cache"})

    return app
