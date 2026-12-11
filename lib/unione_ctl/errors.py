"""统一错误体与核心库异常到 HTTP 错误的适配。

错误体统一为 ``{"error": {"code": 短码, "message": 中文原因, "field": 可选字段}}``。
任何对外 message 不得含密钥：核心库异常的文本已由各自模块脱敏，本模块对未知异常
只给固定文案，细节写 ctl.log（同样脱敏）。
"""

from __future__ import annotations

from unione_core import models, store
from unione_core.i18n import t
from unione_core.lifecycle import LifecycleError
from unione_core.litellm_client import GatewayUnavailable, LiteLLMError, MasterKeyMissing
from unione_core.scanner import ScanError


class ApiError(Exception):
    """可直接转成 HTTP 错误响应的业务异常。

    Attributes:
        status: HTTP 状态码。
        code: 短码（见）。
        message: 中文原因。
        field: 出错字段名（可选）。
    """

    def __init__(self, status: int, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.field = field

    def body(self) -> dict:
        """返回 规定的错误体。"""
        error: dict = {"code": self.code, "message": self.message}
        if self.field:
            error["field"] = self.field
        return {"error": error}


def invalid(message: str, field: str | None = None) -> ApiError:
    """422 invalid：校验失败。"""
    return ApiError(422, "invalid", message, field)


def not_found(message: str) -> ApiError:
    """404 not_found：资源不存在。"""
    return ApiError(404, "not_found", message)


def conflict(message: str | None = None) -> ApiError:
    """409 conflict：revision 冲突或配置锁超时。"""
    return ApiError(409, "conflict", message or t("配置已在别处更新，请刷新后重试"))


def busy(message: str) -> ApiError:
    """409 busy：已有长任务执行中。"""
    return ApiError(409, "busy", message)


def docker_down() -> ApiError:
    """503 docker_down：Docker 未运行。"""
    return ApiError(503, "docker_down", t("Docker 未运行"))


def internal(message: str | None = None) -> ApiError:
    """500 internal：内部错误。"""
    return ApiError(500, "internal", message or t("内部错误，详见 ctl.log"))


def from_lifecycle(exc: LifecycleError, field: str | None = None) -> ApiError:
    """把 lifecycle.LifecycleError(code) 映射为契约错误码。

    映射：docker_down→503；port_in_use/port_invalid→422 invalid；not_installed→422 invalid
    （网关尚未安装）；not_ready→500 internal（就绪超时）；unsupported→422；busy→409；failed→500。
    """
    code = getattr(exc, "code", "failed")
    message = str(exc)
    if code == "docker_down":
        return docker_down()
    if code in ("port_in_use", "port_invalid"):
        return invalid(message, field or "port")
    if code == "not_installed":
        return invalid(t("网关尚未安装，请先安装"))
    if code == "unsupported":
        return ApiError(422, "unsupported", message)
    if code == "busy":
        return busy(message)
    return internal(message if code == "not_ready" else (message or t("操作失败")))


def from_scan(exc: ScanError) -> ApiError:
    """把 scanner.ScanError(code) 映射为契约错误码。"""
    code = getattr(exc, "code", "failed")
    message = str(exc)
    if code == "not_found":
        return not_found(message)
    if code == "busy":
        return busy(t("已有扫描在进行，请等待完成"))
    if code == "invalid_paths":
        return invalid(message, "paths")
    if code == "no_paths":   #
        return invalid(t("没有启用的扫描路径"), "paths")
    if code == "backup_failed":
        return internal(t("扫描前备份失败，已终止，配置未改动"))
    return internal(message or t("扫描失败，配置未改动"))


def convert(exc: BaseException) -> ApiError:
    """把任意核心库异常转成 ApiError（未知异常给固定文案）。

    顺序很重要：ConflictError/CorruptDataError 都是 StorageError 子类。
    """
    if isinstance(exc, ApiError):
        return exc
    if isinstance(exc, store.ConflictError):
        return conflict()
    if isinstance(exc, store.CorruptDataError):
        return internal(t("配置文件损坏，请从 backups 目录恢复"))
    if isinstance(exc, store.StorageError):
        return internal(t("配置写入失败，配置未改动"))
    if isinstance(exc, models.ValidationError):
        text = str(exc)
        if text == "duplicate_address":
            return ApiError(422, "duplicate_address", t("该供应商已存在（访问地址与密钥都相同）"), "base_url")
        return invalid(t("配置校验未通过：{text}", text=text))
    if isinstance(exc, LifecycleError):
        return from_lifecycle(exc)
    if isinstance(exc, ScanError):
        return from_scan(exc)
    if isinstance(exc, GatewayUnavailable):
        return ApiError(503, "gateway_not_ready", t("网关未就绪，未做任何修改，请先启动服务"))
    if isinstance(exc, MasterKeyMissing):
        # 网关未安装（无主密钥）属“网关未就绪”，
        # 而“主密钥被网关拒绝”（普通 AuthError）仍是 500，二者必须区分。
        return ApiError(503, "gateway_not_ready", t("网关尚未安装，请先安装并启动服务，未做任何修改"))
    if isinstance(exc, LiteLLMError):
        return internal(t("网关管理接口调用失败，详见 ctl.log"))
    return internal()
