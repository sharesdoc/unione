"""M08 开机自启：LaunchAgent 登录项的生成、加载、卸载与状态读取。

设计要点：
- 登录项只负责“拉起 App”：``/usr/bin/open -g -a $HOME/Applications/UniOne.app``，``RunAtLoad``。
  App 的生命周期由 App 自己管理，所以关闭自启（bootout）只卸载登录项，不会杀掉正在运行的 App。
- 开 = 写 plist 并 ``launchctl bootstrap gui/$UID``；关 = ``bootout`` 并删 plist。
- 开关状态落 ``settings.autostart``（默认 true）；设置页与命令行共用 :func:`enable` / :func:`disable`。
- 非 macOS 抛 ``AutostartError(code="unsupported")``（命令行退出码 1）；安装/卸载步骤在非 macOS 静默跳过。
- 真实 launchctl 与真实 ``~/Library/LaunchAgents`` 只在用户机器上使用；测试通过 ``launch_agents`` 参数
  指向临时目录，并 mock :func:`_run`。

错误码（:attr:`AutostartError.code`）：

==============  ==========================================  ==========
code            含义                                          建议
==============  ==========================================  ==========
unsupported     本平台不支持（非 macOS）                        exit 1 / 422
not_installed   App 未安装（先执行 unione install）              exit 1 / 409
failed          plist 写入或 launchctl 失败（信息已脱敏）           exit 1 / 500
==============  ==========================================  ==========

控制服务接入（对接 挂接点）::

    hooks = {"autostart": autostart.make_hook(home)}   # hook(enabled) 只动登录项，settings 由控制服务落盘
"""

from __future__ import annotations

from .i18n import t

import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

from . import store
from .redact import redact

LABEL = "com.unione.app" # 规定的 LaunchAgent label，同时是 plist 文件名主干
APP_NAME = "UniOne.app"
LAUNCHCTL = "/bin/launchctl"
OPEN_BIN = "/usr/bin/open"
LAUNCHCTL_TIMEOUT = 15  # 秒；launchctl 正常毫秒级返回


class AutostartError(RuntimeError):
    """开机自启操作失败。

    Attributes:
        code: ``unsupported`` / ``not_installed`` / ``failed``（见模块文档）。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- 路径与平台

def is_supported() -> bool:
    """当前平台是否为 macOS（唯一支持 LaunchAgent 的平台）。测试可 mock 本函数。"""
    return sys.platform == "darwin"


def _require_supported() -> None:
    """非 macOS 抛 ``unsupported``（“本平台不支持”）。"""
    if not is_supported():
        raise AutostartError("unsupported", t("本平台不支持开机自启（仅 macOS）"))


def launch_agents_dir() -> Path:
    """默认 LaunchAgents 目录 ``$HOME/Library/LaunchAgents``。"""
    return Path.home() / "Library" / "LaunchAgents"


def plist_path(launch_agents: str | os.PathLike[str] | None = None) -> Path:
    """返回 ``<LaunchAgents>/com.unione.app.plist``（``launch_agents`` 省略用默认目录）。"""
    base = Path(launch_agents) if launch_agents is not None else launch_agents_dir()
    return base / f"{LABEL}.plist"


def app_path() -> Path:
    """菜单栏应用安装位置 ``$HOME/Applications/UniOne.app``（由 的构建步骤保证）。"""
    return Path.home() / "Applications" / APP_NAME


def _domain() -> str:
    """launchd 用户域 ``gui/<uid>``。"""
    return f"gui/{os.getuid()}"


def build_plist(app: str | os.PathLike[str] | None = None) -> dict:
    """生成 plist 内容：登录时执行 ``/usr/bin/open -g -a <App>``（``-g`` 不抢前台）。

    不设 ``KeepAlive``：登录项只拉起一次，App 退出后不被 launchd 重启。
    """
    target = str(app if app is not None else app_path())
    return {"Label": LABEL, "ProgramArguments": [OPEN_BIN, "-g", "-a", target], "RunAtLoad": True}


# --------------------------------------------------------------------------- launchctl

def _run(args: list[str]) -> subprocess.CompletedProcess:
    """执行 launchctl（唯一的子进程入口，测试 mock 本函数）。

    Raises:
        AutostartError: ``failed``，launchctl 缺失或超时。
    """
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=LAUNCHCTL_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise AutostartError("failed", t("执行 launchctl 失败：") + redact(exc)) from exc


def _safe(done: subprocess.CompletedProcess) -> str:
    """取 launchctl 输出末尾并脱敏，供错误信息使用。"""
    return redact((done.stderr or done.stdout or "").strip(), limit=300) or t("退出码 {returncode}", returncode=done.returncode)


def is_loaded() -> bool:
    """登录项是否已被 launchd 加载（``launchctl print gui/$UID/<label>`` 退出码 0）。非 macOS 恒为 False。"""
    if not is_supported():
        return False
    return _run([LAUNCHCTL, "print", f"{_domain()}/{LABEL}"]).returncode == 0


def _bootout() -> None:
    """卸载登录项；未加载视为成功（幂等），其它失败抛 ``failed``。"""
    done = _run([LAUNCHCTL, "bootout", f"{_domain()}/{LABEL}"])
    if done.returncode != 0 and is_loaded():
        raise AutostartError("failed", t("launchctl bootout 失败：") + _safe(done))


def _bootstrap(plist: Path) -> None:
    """加载登录项；已加载视为成功（幂等），其它失败抛 ``failed``。"""
    done = _run([LAUNCHCTL, "bootstrap", _domain(), str(plist)])
    if done.returncode != 0 and not is_loaded():
        raise AutostartError("failed", t("launchctl bootstrap 失败：") + _safe(done))


# --------------------------------------------------------------------------- 登录项（不碰配置）

def is_enabled(launch_agents: str | os.PathLike[str] | None = None) -> bool:
    """登录项是否启用：以 plist 文件实际存在为准（异常分支“以实际 plist 存在性为准”）。"""
    return plist_path(launch_agents).is_file()


def install_login_item(launch_agents: str | os.PathLike[str] | None = None,
                       app: str | os.PathLike[str] | None = None) -> Path:
    """写 plist 并 bootstrap，幂等；**不修改** ``settings.autostart``。

    已存在则覆盖（内容总是当前 App 路径）；已加载时先 bootout 再 bootstrap 以使新 plist 生效。

    Args:
        launch_agents: LaunchAgents 目录（测试用临时目录）。
        app: App 路径，省略用 ``$HOME/Applications/UniOne.app``。

    Returns:
        plist 路径。

    Raises:
        AutostartError: unsupported / not_installed（App 不存在）/ failed（写入或 launchctl 失败）。
            plist 写入失败时不会调用 launchctl，调用方因此不应改 settings。
    """
    _require_supported()
    target = Path(app) if app is not None else app_path()
    if not target.exists():
        raise AutostartError("not_installed", t("UniOne.app 未安装，请先执行 unione install"))
    path = plist_path(launch_agents)
    # 记下原 plist 内容与加载状态，bootstrap 失败时据此还原，避免残留一个下次登录就会拉起的 plist。
    try:
        previous: bytes | None = path.read_bytes() if path.is_file() else None
    except OSError:
        previous = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".unione-", suffix=".plist", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                plistlib.dump(build_plist(target), handle)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise AutostartError("failed", t("写入登录项失败：") + redact(exc)) from exc
    was_loaded = is_loaded()
    try:
        if was_loaded:
            _bootout()
        _bootstrap(path)
    except AutostartError:
        _restore_plist(path, previous, was_loaded)
        raise
    return path


def _restore_plist(path: Path, previous: bytes | None, was_loaded: bool) -> None:
    """尽力还原 plist 到调用前状态（不抛异常）：原无则删除，原有则写回旧内容并按原状态重新加载。"""
    try:
        if previous is None:
            path.unlink(missing_ok=True)
            return
        path.write_bytes(previous)
        os.chmod(path, 0o644)
        if was_loaded and not is_loaded():
            _bootstrap(path)
    except (OSError, AutostartError):
        pass


def remove_login_item(launch_agents: str | os.PathLike[str] | None = None) -> None:
    """bootout 并删 plist，幂等；**不修改** ``settings.autostart``，不影响正在运行的 App。

    Raises:
        AutostartError: unsupported / failed（bootout 失败或 plist 删除失败）。
    """
    _require_supported()
    _bootout()
    try:
        plist_path(launch_agents).unlink(missing_ok=True)
    except OSError as exc:
        raise AutostartError("failed", t("删除登录项失败：") + redact(exc)) from exc


# --------------------------------------------------------------------------- 开关（设置页与命令行共用）

def _save_setting(enabled: bool, home: str | os.PathLike[str] | None) -> None:
    """把 ``settings.autostart`` 落盘（值未变不写，避免无谓的 revision 递增）。"""
    if store.read(home)["settings"]["autostart"] != enabled:
        store.update(lambda config: config["settings"].__setitem__("autostart", enabled), home=home)


def enable(home: str | os.PathLike[str] | None = None, launch_agents: str | os.PathLike[str] | None = None,
           app: str | os.PathLike[str] | None = None) -> dict:
    """开启开机自启：先写登录项，成功后才把 ``settings.autostart`` 置 true（失败不改配置）。

    Returns:
        :func:`status` 的结果。

    Raises:
        AutostartError: 见 :func:`install_login_item`。
    """
    was_enabled = is_enabled(launch_agents)
    install_login_item(launch_agents, app)
    try:
        _save_setting(True, home)
    except Exception:
        # 设置落盘失败则还原登录项，开关与登录项不留分叉
        if not was_enabled:
            try:
                remove_login_item(launch_agents)
            except AutostartError:
                pass
        raise
    return status(home, launch_agents)


def disable(home: str | os.PathLike[str] | None = None,
            launch_agents: str | os.PathLike[str] | None = None) -> dict:
    """关闭开机自启：bootout 并删 plist，成功后 ``settings.autostart`` 置 false；当前运行的 App 不受影响。

    Raises:
        AutostartError: 见 :func:`remove_login_item`。
    """
    was_enabled = is_enabled(launch_agents)
    remove_login_item(launch_agents)
    try:
        _save_setting(False, home)
    except Exception:
        # 溯源 设置落盘失败则把原有登录项装回去
        if was_enabled:
            try:
                install_login_item(launch_agents)
            except AutostartError:
                pass
        raise
    return status(home, launch_agents)


def status(home: str | os.PathLike[str] | None = None,
           launch_agents: str | os.PathLike[str] | None = None) -> dict:
    """读取当前状态。

    Returns:
        ``{"supported": bool, "setting": settings.autostart, "plist": plist 是否存在, "loaded": 是否已加载,
        "consistent": setting 与 plist 是否一致}``。非 macOS 时 plist/loaded 为 False、consistent 为 True（不适用）。
    """
    setting = store.read(home)["settings"]["autostart"]
    supported = is_supported()
    plist = supported and is_enabled(launch_agents)
    return {"supported": supported, "setting": setting, "plist": plist, "loaded": supported and is_loaded(),
            "consistent": (not supported) or setting == plist}


def refresh_setting(home: str | os.PathLike[str] | None = None,
                    launch_agents: str | os.PathLike[str] | None = None) -> bool:
    """以实际 plist 存在性为准刷新 ``settings.autostart``（“状态不一致”分支）；非 macOS 不动。

    Returns:
        刷新后的 ``settings.autostart``。
    """
    if is_supported():
        _save_setting(is_enabled(launch_agents), home)
    return store.read(home)["settings"]["autostart"]


# --------------------------------------------------------------------------- 与控制服务/安装框架的对接

def make_hook(home: str | os.PathLike[str] | None = None,
              launch_agents: str | os.PathLike[str] | None = None) -> Callable[[bool], None]:
    """生成 的 ``hooks["autostart"]``：``hook(enabled)`` 只动登录项，不写 settings
    （settings 由控制服务随后按 revision 落盘；失败时控制服务会反向调用本钩子还原）。"""

    def hook(enabled: bool) -> None:
        if enabled:
            install_login_item(launch_agents)
        else:
            remove_login_item(launch_agents)

    return hook


def register_install_step(register: Callable[..., None] | None = None, order: int | None = None,
                          launch_agents: str | os.PathLike[str] | None = None) -> None:
    """注册“写登录项”安装步骤与“移除登录项”卸载步骤（幂等，replace=True）。

    - 安装步骤（默认 ``lifecycle.ORDER_LOGIN_ITEM``，位于构建 App 之后）：``settings.autostart`` 为 true
      （默认）时写入并加载登录项；false 时不动；非 macOS 跳过。重装沿用已保存的开关。
    - 卸载步骤：无条件移除登录项（保留 ``settings.autostart``，重装后按原开关恢复）；非 macOS 跳过。

    本模块导入时不自动注册，由装配入口（控制服务/CLI）调用。

    Args:
        register: 注册函数，省略用 ``lifecycle.register_step``（测试可注入）。
        order: 安装步骤顺序。
        launch_agents: LaunchAgents 目录（测试用）。
    """
    from . import lifecycle

    def install_step(ctx: dict) -> None:
        if is_supported() and store.read(ctx.get("home"))["settings"]["autostart"]:
            install_login_item(launch_agents)

    def uninstall_step(ctx: dict) -> None:
        if is_supported():
            remove_login_item(launch_agents)

    reg = register or lifecycle.register_step
    reg(order if order is not None else lifecycle.ORDER_LOGIN_ITEM, "login_item", install_step, replace=True)
    reg(order if order is not None else lifecycle.ORDER_LOGIN_ITEM, "login_item", uninstall_step,
        phase="uninstall", replace=True)
