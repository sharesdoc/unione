"""路由与接入相关接口：策略、成员、访问密钥、配置片段。

密钥与片段复用 ``unione_core.snippets``；手工设置与自动生成访问密钥有意不使用 expected_revision。
访问密钥原文只由  返回（no-store，不写日志）。
"""

from __future__ import annotations

from unione_core.i18n import t

import logging
from typing import Optional

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from unione_core import snippets
from unione_core.redact import redact

from . import ops
from .context import Context, body_of, get_ctx, pop_expected
from .errors import convert, internal, invalid

LOGGER = logging.getLogger("unione.ctl.routes")
router = APIRouter()


def _members_save(ctx: Context, name: str, expected: int | None, compute) -> dict:
    """整体保存/置顶/追加/移除共用：读当前成员 -> 计算新顺序 -> 无变化直接返回，有变化落盘并触发对账。

    Args:
        compute: ``fn(config) -> 新成员列表 | None``，None 表示无变化（幂等）。
    """
    config = ctx.check_revision(expected)
    members = compute(config)
    if members is None or members == config["routes"][name]:
        return {"members": config["routes"][name], "revision": config["revision"], "sync": ctx.syncer.info()}
    saved = ctx.save(ops.mutate_members(name, members), expected)
    return ctx.saved(saved["revision"], members=saved["routes"][name])


# --------------------------------------------------------------------------- 策略与读取

@router.get("/api/routes")
def get_routes(ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/routes：全局策略、四个大模型服务的有序成员、可添加目录（已启用供应商下已启用的大模型，含 health）。"""
    config, health_doc = ctx.config(), ctx.health_doc()
    providers = {p["id"]: p for p in config["providers"]}
    # 候选 = 已启用供应商下已启用的全部大模型（不再看 review）；
    # health 供前端把不可用的置灰不可选。
    catalog = []
    for m in config["models"]:
        if not (m["enabled"] and providers[m["provider_id"]]["enabled"]):
            continue
        protocols, source = ops.model_protocols(providers[m["provider_id"]], m)   #
        catalog.append({"model_id": m["id"], "name": m["name"], "provider_name": providers[m["provider_id"]]["name"],
                        "protocol": providers[m["provider_id"]]["protocol"],
                        "protocols": protocols, "protocols_source": source,   #
                        "health": ops.health_view(health_doc, m["id"])})
    return {"policy": {"mode": config["policy"]["mode"]},
            "services": [{"name": name, "members": ops.member_view(config, health_doc, name)}
                         for name in ops.SERVICE_NAMES],
            "catalog": catalog}


@router.put("/api/routes/policy")
def put_policy(request: Request, payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)) -> dict:
    """ PUT /api/routes/policy：切换全局策略（同值重复提交为无操作）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"mode"})
    mode = body.get("mode")
    if mode not in ("sequential", "random"):
        raise invalid(t("mode 必须是 sequential 或 random"), "mode")
    config = ctx.check_revision(expected)
    if config["policy"]["mode"] == mode:
        return {"revision": config["revision"], "sync": ctx.syncer.info()}
    return ctx.saved(ctx.save(ops.mutate_policy(mode), expected)["revision"])


# --------------------------------------------------------------------------- 成员

@router.put("/api/routes/{name}/members")
def put_members(name: str, request: Request, payload: Optional[dict] = Body(default=None),
                ctx: Context = Depends(get_ctx)) -> dict:
    """ PUT /api/routes/{name}/members：整体替换成员（拖动排序后保存；可为空）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"members"})
    ops.check_service(name)
    members = body.get("members")
    if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
        raise invalid(t("members 必须是大模型 id 的数组"), "members")
    config = ctx.check_revision(expected)
    if members == config["routes"][name] and len(set(members)) == len(members):
        return {"members": members, "revision": config["revision"], "sync": ctx.syncer.info()}
    saved = ctx.save(ops.mutate_members(name, members), expected)
    return ctx.saved(saved["revision"], members=saved["routes"][name])


@router.post("/api/routes/{name}/members/{model_id}/pin")
def pin_member(name: str, model_id: str, request: Request, payload: Optional[dict] = Body(default=None),
               ctx: Context = Depends(get_ctx)) -> dict:
    """ 置顶（移到第 1 位；已在第 1 位无变化 200）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_service(name)
    return _members_save(ctx, name, expected, lambda config: ops.reorder_pin(config, name, model_id))


@router.post("/api/routes/{name}/members")
def add_member(name: str, request: Request, payload: Optional[dict] = Body(default=None),
               ctx: Context = Depends(get_ctx)) -> dict:
    """ 把已确认大模型追加到该大模型服务末尾（重复 422 duplicate_member）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, {"model_id"})
    ops.check_service(name)
    model_id = ops.need_str(body, "model_id") or ""
    return _members_save(ctx, name, expected, lambda config: ops.append_member(config, name, model_id))


@router.delete("/api/routes/{name}/members/{model_id}")
def remove_member(name: str, model_id: str, request: Request, payload: Optional[dict] = Body(default=None),
                  ctx: Context = Depends(get_ctx)) -> dict:
    """ 从该大模型服务移除（不在其中 404；重复移除 404）。"""
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_service(name)
    return _members_save(ctx, name, expected, lambda config: ops.remove_member(config, name, model_id))


# --------------------------------------------------------------------------- 接入

def _urls(ctx: Context) -> dict:
    """两个入口地址（端口取已保存的网关端口）。"""
    port = ctx.config()["settings"]["port"]
    return {"base_url_anthropic": f"http://127.0.0.1:{port}", "base_url_openai": f"http://127.0.0.1:{port}/v1"}


def _core(ctx: Context, func, *args, **kwargs):
    """调用 snippets 核心库并映射异常（ValidationError->422、GatewayUnavailable->503 gateway_not_ready）。"""
    try:
        return func(*args, **kwargs)
    except snippets.SnippetLeakError as exc:
        LOGGER.error("snippet self-check refused output")
        raise internal(t("配置片段含有不应出现的密钥，已拒绝输出")) from exc
    except Exception as exc:  # noqa: BLE001
        converted = convert(exc)
        if converted.status == 500:
            LOGGER.warning("access key call failed: %s", redact(exc))
        raise converted from exc


@router.get("/api/access")
def get_access(ctx: Context = Depends(get_ctx)) -> dict:
    """ GET /api/access：两个入口地址、打码访问密钥与默认含打码密钥的配置片段。"""
    shown = _core(ctx, snippets.show, ctx.home)
    return {**_urls(ctx), "key_masked": shown["key_masked"], "updated_at": shown["updated_at"],
            "snippets": _core(ctx, snippets.snippets, ctx.home),
            # 片段自定义项（已保存值/自动展开值/不支持项/页面说明）
            "custom": _core(ctx, snippets.view, ctx.home)}


@router.put("/api/access/snippet")
def put_access_snippet(request: Request, payload: Optional[dict] = Body(default=None),
                       ctx: Context = Depends(get_ctx)) -> dict:
    """PUT /api/access/snippet：保存配置片段自定义项（按工具分组的部分字段；字段为 null 即恢复自动）。

    持久化在 config.snippet，使用 expected_revision（409 冲突）；
    取值不合法 422（信息只含字段名，不回显取值）。返回 ``{revision, sync, custom}``。
    """
    body = body_of(payload)
    expected = pop_expected(body, request)
    ops.check_unknown(body, set(snippets.models.SNIPPET_FIELDS))
    saved = ctx.save(snippets.mutate_prefs(body), expected)
    return ctx.saved(saved["revision"], custom=_core(ctx, snippets.view, ctx.home))


@router.put("/api/access/key")
def put_access_key(payload: Optional[dict] = Body(default=None), ctx: Context = Depends(get_ctx)) -> dict:
    """ PUT /api/access/key：手工保存访问密钥（须 sk- 开头且不少于 16 位）。

    网关未就绪 503 gateway_not_ready 且不改任何东西。有意不使用 expected_revision（密钥单值覆盖）。
    """
    body = body_of(payload)
    body.pop("expected_revision", None)
    ops.check_unknown(body, {"value"})
    value = body.get("value")
    if not isinstance(value, str):
        raise invalid(t("缺少访问密钥 value"), "value")
    result = _core(ctx, snippets.set_key, value, ctx.home)
    return {"key_masked": result["key_masked"], "updated_at": result["updated_at"]}


@router.post("/api/access/key/generate")
def generate_access_key(ctx: Context = Depends(get_ctx)) -> dict:
    """ POST /api/access/key/generate：自动生成并安装新访问密钥（非幂等）。"""
    result = _core(ctx, snippets.generate, ctx.home)
    return {"key_masked": result["key_masked"], "updated_at": result["updated_at"]}


@router.get("/api/access/key/reveal")
def reveal_access_key(ctx: Context = Depends(get_ctx)):
    """ GET /api/access/key/reveal：访问密钥原文及含真实密钥的片段（复制用）。

    响应 ``Cache-Control: no-store``；请求与响应不写日志；不含网关主密钥。
    """
    shown = _core(ctx, snippets.reveal, ctx.home)
    body = {"key": shown["key"], "updated_at": shown["updated_at"],
            "snippets": _core(ctx, snippets.snippets, ctx.home, reveal=True) if shown["key"] else {}}
    return JSONResponse(body, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
