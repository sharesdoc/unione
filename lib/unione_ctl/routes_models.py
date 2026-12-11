"""模型与供应商相关接口：供应商、大模型、扫描、确认。

供应商/大模型的增删改由 :mod:`unione_ctl.ops` 在 store 事务内完成（核心库无此 CRUD）；
扫描与确认复用 ``unione_core.scanner``。密钥原文只由一个出口返回（no-store，不写日志）。
"""

from __future__ import annotations

from unione_core.i18n import t

from typing import Optional

from fastapi import APIRouter, Body, Depends, Request, Response
from fastapi.responses import JSONResponse

from unione_core import maxsrc, probe, scanner, secrets, store

from . import ops
from .context import Context, body_of, get_ctx, pop_expected
from .errors import busy, convert, invalid, not_found
from .measure_job import MeasureBusy, MeasureRefused

router = APIRouter()


def config_provider_id(config: dict, model_id: str) -> str:
    """某大模型所属供应商 id。"""
    return ops.find_model(config, model_id)["provider_id"]


def _provider_out(ctx: Context, config: dict, provider_id: str) -> dict:
    """读最新配置后生成供应商对象（打码）。"""
    return ops.provider_view(config, ctx.health_doc(), ctx.masks(), ops.find_provider(config, provider_id),
                             sources=maxsrc.read(ctx.home))


# --------------------------------------------------------------------------- 供应商树与密钥原文

@router.get("/api/providers")
def list_providers(ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/providers：供应商树（含名下大模型与可用状态；密钥只给等长打码值）。"""
    config, health_doc, masks = ctx.config(), ctx.health_doc(), ctx.masks()
    sources = maxsrc.read(ctx.home)   #
    return {"providers": [ops.provider_view(config, health_doc, masks, p, sources=sources) for p in config["providers"]]}


@router.get("/api/providers/{provider_id}/secret")
def provider_secret(provider_id: str, ctx: Context = Depends(get_ctx)):
    """ GET /api/providers/{id}/secret：供应商密钥原文的唯一出口。

    响应 ``Cache-Control: no-store``；请求与响应均不写日志（见 app 日志中间件对该路径的豁免）。
    """
    ops.find_provider(ctx.config(), provider_id)  # 404
    try:
        entry = secrets.get(f"providers.{provider_id}", None, home=ctx.home)
    except Exception as exc:  # noqa: BLE001
        raise convert(exc) from exc
    if not isinstance(entry, dict) or "api_key" not in entry:
        raise not_found(t("该供应商没有保存密钥"))
    return JSONResponse({"api_key": entry["api_key"]}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


# --------------------------------------------------------------------------- 导入导出

@router.get("/api/models/export")
def export_models(ctx: Context = Depends(get_ctx)) -> JSONResponse:
    """GET /api/models/export：导出全部供应商（含密钥明文）与大模型（含参数）为 JSON 附件。

    带 ``Content-Disposition: attachment``（应用设置窗口据此弹出“存储”对话框）
    与 ``Cache-Control: no-store``（含密钥，不缓存）。不含扫描路径与路由。
    """
    config, secret_doc = store._read_pair(ctx.home)
    doc = ops.export_doc(config, secret_doc)
    stamp = doc["exported_at"].replace("-", "").replace(":", "").replace("T", "-").rstrip("Z")
    return JSONResponse(doc, headers={"Content-Disposition": f'attachment; filename="unione-models-{stamp}.json"',
                                      "Cache-Control": "no-store"})


@router.post("/api/models/import")
def import_models(request: Request, payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)) -> dict:
    """POST /api/models/import：把导出文件合并进当前配置（一次事务）。

    请求体就是导出文件内容；格式或版本不对 422 且不改任何配置；
    单条非法只跳过并在 ``report.skipped`` 说明原因。响应 ``{revision, sync, report}``。
    """
    body = body_of(payload)
    expected = pop_expected(body, request)
    entries = ops.check_import_doc(body)
    out: dict = {}
    config = ctx.save(ops.mutate_import(entries, out), expected, pair=True)
    return ctx.saved(config["revision"], report=out["report"])


# --------------------------------------------------------------------------- 深度测量（后台任务）
# 手动触发一次真实长输出请求测最大输出；有真实费用。响应与状态里没有密钥。

@router.post("/api/models/{model_id}/measure")
def measure_model(model_id: str, request: Request, response: Response, ctx: Context = Depends(get_ctx)) -> dict:
    """POST /api/models/{id}/measure：启动深度测量（202）。最大输出已有值/模型不可用 422；已有测量在进行 409。"""
    ops.find_model(ctx.config(), model_id)   # 404
    try:
        status = request.app.state.measure_job.start(model_id)
    except MeasureBusy as exc:
        raise busy(str(exc)) from exc
    except MeasureRefused as exc:
        raise invalid(str(exc)) from exc
    response.status_code = 202
    return status


@router.get("/api/measure/status")
def measure_status(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """GET /api/measure/status：当前/最近一次深度测量的进度与结果（页面每秒轮询）。"""
    return request.app.state.measure_job.status()


@router.post("/api/measure/cancel")
def measure_cancel(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """POST /api/measure/cancel：取消进行中的深度测量并立即断开连接；没有进行中的测量时 ``cancelled=false``。"""
    return {"cancelled": request.app.state.measure_job.cancel()}


# --------------------------------------------------------------------------- 供应商

# 添加供应商后列举上游模型的结果提示（固定中文短语，不含上游正文与密钥）
_LIST_HINT = {
    "unsupported": t("该上游不支持列出模型，请手动添加大模型"),
    "auth": t("上游拒绝了密钥，未能列出模型，请手动添加大模型"),
    "connect": t("连不上上游，未能列出模型，请手动添加大模型"),
    "timeout": t("上游响应超时，未能列出模型，请手动添加大模型"),
}


def _list_and_add_models(request: Request, ctx: Context, provider_id: str, protocol: str, base_url: str,
                         api_key: str, revision: int) -> tuple[int, dict]:
    """添加供应商之后：列举上游模型 -> 建为大模型卡片（直接启用）-> 对新模型各探测一次（后台）。

    列举失败或不支持都不让“添加供应商”失败：返回 ``{"state": "unsupported"|"failed"|"empty", "added": 0, "message": ...}``。
    密钥只传给 :func:`unione_core.probe.list_models` 的请求头，不进任何返回值。

    Returns:
        ``(最新 revision, 列举摘要 {state: ok|empty|unsupported|failed, added, skipped, message})``。
    """
    current = ops.find_provider(ctx.config(), provider_id)
    listing = probe.list_models(protocol, base_url, api_key, auth_style=current.get("auth_style"))   # 列举也用与网关相同的鉴权头
    if listing.err_kind is not None:
        state = "unsupported" if listing.err_kind == "unsupported" else "failed"
        return revision, {"state": state, "added": 0, "skipped": 0,
                          "message": t(_LIST_HINT.get(listing.err_kind, "未能列出模型，请手动添加大模型"))}
    if not listing.models:
        return revision, {"state": "empty", "added": 0, "skipped": 0, "message": t("上游没有返回任何模型，请手动添加大模型")}
    out: dict = {}
    config = ctx.save(ops.mutate_add_listed_models(provider_id, listing.models, out), None, pair=True)
    # 新生成的大模型各自检测协议（后台；供应商级结果已在添加时得出，不重做）
    ops.run_detached(ops.detect_and_store, ctx.home, provider_id, None, list(out["ids"]), False)
    tasks = getattr(request.app.state, "tasks", None)
    if out["ids"] and tasks is not None and tasks.monitor is not None:
        tasks.monitor.probe_models(out["ids"])   # 后台各探测一次，结果写入可用状态；测试按钮见后续任务
    return config["revision"], {"state": "ok", "added": out["added"], "skipped": out["skipped"],
                                "message": t("已列出 {added} 个大模型", added=out["added"])
                                + (t("（{skipped} 个已存在）", skipped=out["skipped"]) if out["skipped"] else "")}


@router.post("/api/providers")
def create_provider(request: Request, payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)) -> dict:
    """ POST /api/providers：新增供应商（名称/访问地址重复 422）。

    protocol 可传 auto（缺省亦然，自动发现并保存具体协议；全部失败 422
    ``protocol_undetected`` 且不保存）、anthropic、openai-chat、openai-responses（旧值 openai 视同 openai-chat）。
    保存后自动列举上游模型并生成大模型卡片，响应多一个 ``listing`` 摘要。
    """
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"name", "base_url", "api_key", "protocol", "enabled"})
    out: dict = {}
    config = ctx.save(ops.mutate_add_provider(body, out), expected, pair=True)
    provider = ops.find_provider(config, out["id"])
    revision, listing = _list_and_add_models(request, ctx, provider["id"], provider["protocol"], provider["base_url"],
                                             body["api_key"],
                                             config["revision"])
    config = ctx.config()
    return ctx.saved(revision, provider=_provider_out(ctx, config, out["id"]), listing=listing)


@router.put("/api/providers/{provider_id}")
def edit_provider(provider_id: str, request: Request, payload: Optional[dict] = Body(default=None),
                  ctx: Context = Depends(get_ctx)) -> dict:
    """ PUT /api/providers/{id}：编辑/停用供应商（api_key 不传则不变；改协议重置协议专属参数）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"name", "base_url", "api_key", "protocol", "enabled"})
    if body.get("protocol") == ops.AUTO_PROTOCOL:
        # 编辑选“自动发现”：用新地址/新密钥（没传则用已存的）探测并落成具体协议
        current = ops.find_provider(ctx.config(), provider_id)
        entry = secrets.get(f"providers.{provider_id}", None, home=ctx.home)
        key = body.get("api_key") or (entry.get("api_key") if isinstance(entry, dict) else "") or ""
        body["protocol"] = ops.resolve_protocol(body.get("base_url") or current["base_url"], str(key).strip(), ops.AUTO_PROTOCOL)
    config = ctx.save(ops.mutate_edit_provider(provider_id, body), expected, pair=True)
    if any(body.get(k) is not None for k in ("base_url", "api_key", "protocol")):
        # 编辑地址/密钥/协议后重新检测鉴权写法与供应商级协议（同步，
        # 只发少量请求）；名下各模型的逐个检测放后台
        ops.detect_and_store(ctx.home, provider_id, model_ids=[])
        ops.run_detached(ops.detect_and_store, ctx.home, provider_id, None, None, False)
        config = ctx.config()
    return ctx.saved(config["revision"], provider=_provider_out(ctx, config, provider_id))


@router.delete("/api/providers/{provider_id}")
def delete_provider(provider_id: str, request: Request, payload: Optional[dict] = Body(default=None),
                    ctx: Context = Depends(get_ctx)) -> dict:
    """ DELETE /api/providers/{id}：删除供应商及其名下大模型（同时移出全部大模型服务）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    out: dict = {}
    config = ctx.save(ops.mutate_delete_provider(provider_id, out), expected, pair=True)
    return ctx.saved(config["revision"], removed_models=out["removed_models"])


# --------------------------------------------------------------------------- 大模型

@router.post("/api/models")
def create_model(request: Request, payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)) -> dict:
    """ POST /api/models：新增大模型（同一供应商内重名 422；params 键须与协议相符）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"provider_id", "name", "params", "enabled"})
    out: dict = {}
    config = ctx.save(ops.mutate_add_model(body, out), expected, pair=True)
    # 新增的大模型检测它自己的协议（后台）
    ops.run_detached(ops.detect_and_store, ctx.home, config_provider_id(config, out["id"]), None, [out["id"]], False)
    return ctx.saved(config["revision"], model=ops.model_view(config, ctx.health_doc(), ops.find_model(config, out["id"]),
                                                              detail=False, sources=maxsrc.read(ctx.home)))


@router.put("/api/models/{model_id}")
def edit_model(model_id: str, request: Request, payload: Optional[dict] = Body(default=None),
               ctx: Context = Depends(get_ctx)) -> dict:
    """ PUT /api/models/{id}：编辑/停用大模型（params 按键合并，null 表示清除）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"name", "params", "enabled"})
    config = ctx.save(ops.mutate_edit_model(model_id, body), expected, pair=True)
    if isinstance(body.get("params"), dict) and "max_output_tokens" in body["params"]:   # 手动设定记来源
        maxsrc.record_manual(ctx.home, model_id, ops.find_model(config, model_id)["params"].get("max_output_tokens"))
    if body.get("name") is not None:   # 改名后旧结果已作废，重新检测（后台）
        ops.run_detached(ops.detect_and_store, ctx.home, config_provider_id(config, model_id), None, [model_id], False)
    return ctx.saved(config["revision"], model=ops.model_view(config, ctx.health_doc(), ops.find_model(config, model_id),
                                                              detail=False, sources=maxsrc.read(ctx.home)))


@router.delete("/api/models/{model_id}")
def delete_model(model_id: str, request: Request, payload: Optional[dict] = Body(default=None),
                 ctx: Context = Depends(get_ctx)) -> dict:
    """ DELETE /api/models/{id}：删除大模型（同时从全部大模型服务移除）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    config = ctx.save(ops.mutate_delete_model(model_id), expected, pair=True)
    return ctx.saved(config["revision"])


@router.get("/api/models/{model_id}")
def model_detail(model_id: str, ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/models/{id}：大模型详情（含所属大模型服务与完整可用状态）。"""
    config = ctx.config()
    return {"model": ops.model_view(config, ctx.health_doc(), ops.find_model(config, model_id), detail=True,
                                    sources=maxsrc.read(ctx.home))}


# --------------------------------------------------------------------------- 扫描

@router.get("/api/scan/paths")
def scan_paths(ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/scan/paths：记住的扫描路径、默认路径、最近扫描时间与报告。

    多返回 ``disabled_paths``（未勾选启用的路径，含默认工具条目）；
    ``tool_paths`` 每项带 ``enabled``。
    """
    try:
        info = scanner.get_paths_info(ctx.home)
    except Exception as exc:  # noqa: BLE001
        raise convert(exc) from exc
    return {"paths": info["paths"], "default_paths": info["default_paths"],
            "tool_paths": info["tool_paths"],  # 默认工具配置（已存在的）
            "disabled_paths": info["disabled_paths"],
            "last_scan_at": info["last_scan_at"],
            "last_report": info["last_report"]}


@router.put("/api/scan/paths")
def save_scan_paths(request: Request, payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)) -> dict:
    """ PUT /api/scan/paths：整体替换扫描路径（至少 1 项；不存在的路径只在 missing 里提示）。

    可选 ``disabled_paths`` 记录未勾选启用的路径（允许全部未启用）；不传则不改。
    """
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"paths", "disabled_paths"})
    try:
        return scanner.set_paths(body.get("paths"), ctx.home, expected_revision=expected,
                                 disabled_paths=body.get("disabled_paths"))
    except Exception as exc:  # noqa: BLE001
        raise convert(exc) from exc


@router.post("/api/scan")
def run_scan(request: Request, response: Response, payload: Optional[dict] = Body(default=None),
             ctx: Context = Depends(get_ctx)) -> dict:
    """ POST /api/scan：启动后台扫描（全部已勾选启用的路径），立即返回 202。

    扫描改为后台任务，进度与结果用 GET /api/scan/status 轮询；
    已有扫描在进行返回 409 busy；没有启用的路径时不启动，返回 200 ``{"started": false, "message": ...}``。
    """
    body = body_of(payload)
    expected = pop_expected(body, request)
    ctx.check_revision(expected)
    try:
        job = request.app.state.scan_job.start()   # 版本号已在上面核对，不再传进线程，避免扫描期间别处写入造成误报冲突
    except scanner.ScanError as exc:
        if exc.code == "no_paths":
            return {"started": False, "job": None, "message": t("没有启用的扫描路径")}
        raise convert(exc) from exc
    response.status_code = 202
    return {"started": True, "job": job}


@router.get("/api/scan/status")
def scan_status(request: Request, job: Optional[str] = None, since: int = 0, ctx: Context = Depends(get_ctx)) -> dict:
    """GET /api/scan/status?job=&since=：扫描任务状态与自 ``since`` 起的新事件（页面每约 300 毫秒轮询）。

    ``state``：idle（还没扫过）/running/done/failed；事件已脱敏，不含密钥。
    ``job`` 与当前任务不一致时从头返回；完成后 ``summary`` 给出 {dirs, files, providers, models}。
    """
    return request.app.state.scan_job.status(job, max(since, 0))


# --------------------------------------------------------------------------- 测试（后台任务）
# POST 立即返回 202，进度/结果用 GET /api/tests/status 轮询；
# 测试结果写入同一份可用状态（概览、路由页、菜单栏都读它），响应与状态里没有密钥与上游正文。

def _start_test(request: Request, response: Response, provider_id: str, model_ids: list[str]) -> dict:
    """启动测试任务；这些大模型全部已在测试中时 409 busy，部分在测则只测其余的。"""
    job, started, skipped = request.app.state.test_job.start(provider_id, model_ids)
    if not started:
        raise busy(t("所选大模型正在测试中"))
    response.status_code = 202
    return {"job": job, "provider_id": provider_id, "model_ids": started, "skipped": skipped}


@router.post("/api/models/{model_id}/test")
def test_model(model_id: str, request: Request, response: Response, ctx: Context = Depends(get_ctx)) -> dict:
    """POST /api/models/{id}/test：只测这一个大模型（后台任务，202）。"""
    model = ops.find_model(ctx.config(), model_id)   # 404
    return _start_test(request, response, model["provider_id"], [model_id])


@router.post("/api/providers/{provider_id}/test")
def test_provider(provider_id: str, request: Request, response: Response, ctx: Context = Depends(get_ctx)) -> dict:
    """POST /api/providers/{id}/test：测这个供应商名下全部大模型（后台任务，202；没有大模型时 200 ``started=false``）。"""
    config = ctx.config()
    ops.find_provider(config, provider_id)   # 404
    ids = [m["id"] for m in config["models"] if m["provider_id"] == provider_id]
    if not ids:
        return {"job": None, "provider_id": provider_id, "model_ids": [], "skipped": [], "started": False}
    return {**_start_test(request, response, provider_id, ids), "started": True}


@router.get("/api/tests/status")
def tests_status(request: Request, ctx: Context = Depends(get_ctx)) -> dict:
    """GET /api/tests/status：进行中的测试（供应商 id + 测试中的大模型 id）与最近完成任务的摘要（页面每约 500 毫秒轮询）。"""
    return request.app.state.test_job.status()


# --------------------------------------------------------------------------- 确认

@router.post("/api/providers/{provider_id}/confirm")
def confirm_provider(provider_id: str, request: Request, payload: Optional[dict] = Body(default=None),
                     ctx: Context = Depends(get_ctx)) -> dict:
    """ POST /api/providers/{id}/confirm：确认供应商并连带确认名下全部待确认大模型（幂等）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    try:
        result = scanner.confirm_provider(provider_id, ctx.home, expected_revision=expected)
    except Exception as exc:  # noqa: BLE001
        raise convert(exc) from exc
    config = ctx.config()
    return ctx.saved(result["revision"], provider=_provider_out(ctx, config, provider_id),
                     confirmed_models=result["confirmed_models"], assigned=result["assigned"])


@router.post("/api/models/{model_id}/confirm")
def confirm_model(model_id: str, request: Request, payload: Optional[dict] = Body(default=None),
                  ctx: Context = Depends(get_ctx)) -> dict:
    """ POST /api/models/{id}/confirm：确认大模型；供应商待确认则一并确认（幂等）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    try:
        result = scanner.confirm_model(model_id, ctx.home, expected_revision=expected)
    except Exception as exc:  # noqa: BLE001
        raise convert(exc) from exc
    config = ctx.config()
    return ctx.saved(result["revision"], model=ops.model_view(config, ctx.health_doc(), ops.find_model(config, model_id),
                                                              detail=False, sources=maxsrc.read(ctx.home)),
                     confirmed_provider=result["confirmed_provider"], assigned=result["assigned"])
