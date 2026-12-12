"""命令行入口 ``unione``：启停、状态树、扫描、测试、日志、密钥、自启、安装、卸载、打开设置。

运行方式::

    bin/unione <子命令> ...   # bash 薄壳 -> exec $UNIONE_PYTHON -m unione_core.cli "$@"

设计要点：

* 本模块只做“参数解析 + 调用核心库 + 文字输出 + 退出码”，业务全部在核心库
  （lifecycle / sync / health / probe / scanner / snippets / autostart），与设置页读写同一份数据，
  不依赖控制服务在线（日志跟随也是自己轮询文件）。
* 退出码：0 成功；1 服务未就绪或操作失败（含 Docker 未运行）；2 参数错误（含已废弃的旧选项）。
* 统一出口 :func:`main` 捕获所有异常，只输出一行原因（经 ``redact`` 脱敏），不打印堆栈；
  只有 ``key`` 命令按需求明文输出访问密钥，其余命令任何输出都不含密钥。
* 环境变量：``UNIONE_HOME`` 数据目录；``UNIONE_PYTHON`` 解释器（由 bash 薄壳使用）；``NO_COLOR`` 关闭颜色；
  ``UNIONE_NO_APP=1`` 让 install/uninstall/start/stop 跳过菜单栏应用相关动作（构建、登录项、拉起、退出、删除；
  测试与冒烟用，避免动用户真实的 $HOME/Applications 与 LaunchAgents）；``UNIONE_INSTALL_SCRIPT`` 安装脚本路径。

给后续任务的扩展点（见各函数文档）：

* 提供 ``unione_core/cli_config.py``，导出 ``run(args: list[str], ctx: Ctx) -> int``，本模块自动分发 ``config``；
  树形状态可复用 ``cli_render.build_view`` 与 ``cli_render.service_lines``。
* 通过 :func:`register_post_install` 登记 install 末尾的钩子 ``hook(ctx)``（旧 4000 网关停用与改配置），
  或在 ``assemble_steps`` 里经 ``lifecycle.register_step`` 登记（建议顺序 ``lifecycle.ORDER_MIGRATE``）。
"""

from __future__ import annotations

from .i18n import current, init_from_env, join_list, localize, t

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TextIO

from . import appbuild, autostart, dockerx, health, lifecycle, models, probe, scanner, snippets, store, sync
from . import gateway as gw
from .litellm_client import GatewayUnavailable, LiteLLMError
from .redact import redact
from . import cli_render as render

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
MONITOR_STALE_SECONDS = 60          # health.json 的 monitor_alive_at 超过此秒数视为监测未运行
LOG_DEFAULT_LINES = 50              # logs 默认输出最近多少条调用行
LOG_TAIL_BYTES = 4 * 1024 * 1024    # 每个日志文件最多往回读多少字节
LOG_POLL_SECONDS = 1.0 # logs -f 轮询间隔（约每秒一次）
APP_BUNDLE_ID = "local.unione.app"  # 菜单栏应用的 bundle id（app/Info.plist）
SETTINGS_URL = "unione://settings" #
DEPRECATED = ("-s", "-c", "--auto", "--ctx", "reset") # 已废弃
SUBCOMMANDS = ("start", "stop", "restart", "status", "config", "scan", "install", "uninstall", "reinstall",
               "open", "test", "logs", "key", "autostart")

HELP = ("NAME\n    unione - UniOne 本地大模型网关的命令行控制入口\n\nSYNOPSIS\n    unione [-h]\n    unione <命令> [选项]\n\nDESCRIPTION\n    UniOne 把多个供应商的大模型汇聚到四个固定的大模型服务（unione、unione-max、unione-mid、unione-min）。\n    本命令与设置页读写同一份配置和同一份可用状态，不依赖设置页（菜单栏应用）在线。\n    无参数或 -h 输出本帮助。\n\n    命令:\n      start                 启动服务（容器），最长等待 90 秒就绪；并拉起菜单栏应用\n      stop                  停止服务（容器）；并退出菜单栏应用\n      restart               重启服务\n      status                打印运行状态、端口、全局策略，及四个大模型服务下各大模型的可用状态\n      config                交互式配置：查看服务状态、置顶大模型、切换全局策略（需要终端）\n      scan                  按记住的路径扫描 settings.json.* 里的供应商与大模型\n      install               安装容器与菜单栏应用（调用 install-litellm.sh）\n      uninstall             卸载容器与菜单栏应用；有终端时询问是否同时删除数据\n      reinstall             卸载后重装，保留配置与密钥\n      open                  打开设置窗口（仅 macOS，需已安装应用）\n      test                  对所有大模型各探测一次，更新全局可用状态并逐行输出结果\n      logs                  查看请求日志（每次调用一行）\n      key                   显示当前访问密钥（明文）\n      autostart on|off      开启或关闭开机自启（仅 macOS）\n\nOPTIONS\n    -h, --help              显示本帮助；对任意命令都有效\n    logs --container        显示容器输出而不是请求日志（需要 Docker 运行）\n    logs -f                 持续跟随，直到按 Ctrl-C；可与 --container 组合\n    key --new               自动生成新访问密钥并显示（旧密钥立即失效，需要网关就绪）\n    key --set <密钥>        手工设置访问密钥（格式不合法退出码 2，需要网关就绪）\n\n    已废弃: -s、-c、--auto、--ctx 与 reset 不再支持，请使用设置页、unione config 或 unione scan。\n\nENVIRONMENT\n    UNIONE_HOME             数据目录，默认 $HOME/.unione\n    UNIONE_PYTHON           Python 解释器，默认取 PATH 中的 python3\n    NO_COLOR                非空时 status/test 用文字“可用/不可用/未检测”代替彩色标记；输出不是终端时同样\n\nEXIT STATUS\n    0   成功（status：服务运行中；test：全部可用）\n    1   服务未就绪或操作失败（status：服务不在运行中；test：有不可用；Docker 未运行输出“Docker 未运行”）\n    2   参数错误（含未知命令、未知选项与已废弃的旧选项）\n\nEXAMPLES\n    unione status                  查看状态树，服务运行中退出码为 0\n    NO_COLOR=1 unione status       用文字标记输出\n    unione test                    探测全部大模型，有不可用时退出码为 1\n    unione logs -f                 跟随请求日志\n    unione logs --container        查看容器输出\n    unione key --new               换一个新的访问密钥并显示\n    unione autostart off           关闭开机自启\n")

HELP_EN = """NAME
    unione - command-line control for the UniOne local LLM gateway

SYNOPSIS
    unione [-h]
    unione <command> [options]

DESCRIPTION
    UniOne merges the models of many providers into four fixed model services (unione, unione-max, unione-mid, unione-min).
    This command reads and writes the same configuration and availability state as the settings page, and does not need
    the settings page (menu bar app) to be running.
    With no arguments, or with -h, this help is printed.

    Commands:
      start                 Start the service (containers); waits up to 90 seconds until ready; also launches the menu bar app
      stop                  Stop the service (containers); also quits the menu bar app
      restart               Restart the service
      status                Print run state, port, global policy, and the availability of every model under the four services
      config                Interactive configuration: view service status, pin a model, switch the global policy (needs a terminal)
      scan                  Scan the remembered paths for providers and models in settings.json.*
      install               Install the containers and the menu bar app (runs install-litellm.sh)
      uninstall             Uninstall the containers and the menu bar app; asks whether to delete data too when a terminal is present
      reinstall             Uninstall, then install again, keeping configuration and keys
      open                  Open the settings window (macOS only, requires the app to be installed)
      test                  Probe every model once, update the global availability state and print one result per line
      logs                  Show request logs (one line per call)
      key                   Show the current access key (plain text)
      autostart on|off      Turn start-at-login on or off (macOS only)

OPTIONS
    -h, --help              Show this help; works with any command
    logs --container        Show container output instead of request logs (needs Docker running)
    logs -f                 Keep following until Ctrl-C; can be combined with --container
    key --new               Generate and show a new access key (the old key stops working at once; the gateway must be ready)
    key --set <key>         Set the access key by hand (an invalid format exits with status 2; the gateway must be ready)

    Removed: -s, -c, --auto, --ctx and reset are no longer supported; use the settings page, unione config or unione scan.

ENVIRONMENT
    UNIONE_HOME             Data directory, default $HOME/.unione
    UNIONE_PYTHON           Python interpreter, default python3 from PATH
    UNIONE_LANG             Force the output language: zh or en (otherwise LC_ALL, LC_MESSAGES, LANG decide; default zh)
    NO_COLOR                When non-empty, status/test print the words Available/Unavailable/Unchecked instead of colored marks; same when output is not a terminal

EXIT STATUS
    0   Success (status: service running; test: all available)
    1   Service not ready or operation failed (status: service not running; test: some unavailable; Docker not running prints "Docker is not running")
    2   Usage error (unknown command, unknown option, or a removed legacy option)

EXAMPLES
    unione status                  Show the status tree; exit status 0 when the service is running
    NO_COLOR=1 unione status       Print with text marks
    unione test                    Probe all models; exit status 1 when any is unavailable
    unione logs -f                 Follow the request log
    unione logs --container        Show container output
    unione key --new               Switch to a new access key and show it
    unione autostart off           Turn start-at-login off
"""


def help_text() -> str:
    """按当前语言返回 ``unione -h`` 帮助正文（中文为默认）。"""
    return HELP_EN if current() == "en" else HELP


# =========================================================================== 基础设施

class CliError(Exception):
    """命令执行失败；``code`` 为退出码，``message`` 为给使用者看的一行原因。"""

    def __init__(self, message: str, code: int = EXIT_FAIL) -> None:
        super().__init__(message)
        self.code = code


class UsageError(CliError):
    """参数错误（退出码 2）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, EXIT_USAGE)


@dataclass
class Ctx:
    """一次命令行调用的上下文。

    Attributes:
        home: 数据目录（None 表示按 UNIONE_HOME 或 ~/.unione 解析，与核心库一致）。
        out / err: 标准输出与错误流。
        color: 是否输出颜色（NO_COLOR 非空或 stdout 非终端为 False）。
        tty: stdin 与 stdout 都是终端（交互式提示只在此时出现）。
        env: 环境变量快照。
    """

    home: str | None = None
    out: TextIO = field(default_factory=lambda: sys.stdout)
    err: TextIO = field(default_factory=lambda: sys.stderr)
    color: bool = False
    tty: bool = False
    env: dict = field(default_factory=lambda: dict(os.environ))

    def say(self, text: str = "") -> None:
        """输出一行到标准输出。"""
        print(text, file=self.out)

    def warn(self, text: str) -> None:
        """输出一行到标准错误。"""
        print(text, file=self.err)

    def ask(self, prompt: str) -> str:
        """交互提问；输入结束（EOF）按空串处理。"""
        print(prompt, end="", file=self.out, flush=True)
        try:
            return input().strip()
        except EOFError:
            return ""

    @property
    def skip_app(self) -> bool:
        """UNIONE_NO_APP 非空时跳过菜单栏应用相关动作。"""
        return bool(self.env.get("UNIONE_NO_APP"))


def make_ctx(out: TextIO | None = None, err: TextIO | None = None) -> Ctx:
    """按当前进程环境创建上下文。"""
    out = out or sys.stdout
    err = err or sys.stderr
    tty = False
    try:
        tty = bool(sys.stdin.isatty() and out.isatty())
    except (AttributeError, ValueError):
        tty = False
    return Ctx(home=None, out=out, err=err, color=render.use_color(out), tty=tty, env=dict(os.environ))


def _known_secrets(ctx: Ctx) -> list[str]:
    """收集需要从错误文字里抹掉的已知密钥（供应商密钥、网关主密钥、访问密钥）；任何失败都返回已得部分。"""
    found: list[str] = []
    try:
        found.extend(snippets._reserved_values(ctx.home))
        access = snippets.reveal(ctx.home).get("key")
        if access:
            found.append(access)
    except Exception:  # noqa: BLE001 - 脱敏辅助，不能因它再出错
        pass
    return found


def _one_line(text: object, ctx: Ctx) -> str:
    """把异常文字压成一行并脱敏（含已知密钥字面值）。"""
    return " ".join(redact(text, _known_secrets(ctx), limit=300).split())


def _run(command: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess | None:
    """运行外部命令；不存在、超时等都返回 None（调用方按“没成功”处理）。"""
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def _no_args(command: str, args: list[str]) -> None:
    """不接受参数的命令：出现任何多余参数都是参数错误。"""
    if args:
        raise UsageError(t("{command} 不接受参数：{args}", command=command, args=args[0]))


def _gateway_ready(ctx: Ctx) -> bool:
    """网关是否已就绪（Docker 未运行、未安装、状态探测失败都算未就绪）。"""
    try:
        return bool(lifecycle.status(ctx.home)["ready"])
    except Exception:  # noqa: BLE001
        return False


def _try_reconcile(ctx: Ctx) -> None:
    """网关就绪时触发一次对账；失败只给一行提示，不改变命令的退出码。"""
    if not _gateway_ready(ctx):
        return
    try:
        result = sync.reconcile(ctx.home)
    except Exception as exc:  # noqa: BLE001
        ctx.warn(t("提示：网关对账失败：{exc}", exc=_one_line(exc, ctx)))
        return
    if result.get("state") == "error":
        ctx.warn(t("提示：网关对账未完成：{reason}", reason=_one_line(localize(result.get('detail') or '') or t('原因未知'), ctx)))


def _pending_count(config: dict) -> int:
    """待确认的供应商与大模型数量之和。"""
    return (sum(1 for p in config["providers"] if p["review"] == "pending")
            + sum(1 for m in config["models"] if m["review"] == "pending"))


# =========================================================================== 菜单栏应用（尽力而为）

def app_installed() -> bool:
    """菜单栏应用是否已安装（仅 macOS）。"""
    return autostart.is_supported() and autostart.app_path().is_dir()


def app_launch(ctx: Ctx) -> None:
    """尽力拉起菜单栏应用：``open -g -a <应用>``（不抢前台）；非 macOS、未安装、UNIONE_NO_APP 时什么都不做。"""
    if ctx.skip_app or not app_installed():
        return
    _run(["open", "-g", "-a", str(autostart.app_path())])


def app_quit(ctx: Ctx) -> None:
    """尽力退出菜单栏应用：仅当应用正在运行时发 ``tell application id "<bundle id>" to quit``。

    先用 ``is running`` 判断，避免对没运行的应用发 quit 反而把它拉起来。
    """
    if ctx.skip_app or not autostart.is_supported():
        return
    done = _run(["osascript", "-e", f'application id "{APP_BUNDLE_ID}" is running'])
    if done is not None and done.stdout.strip() == "true":
        _run(["osascript", "-e", f'tell application id "{APP_BUNDLE_ID}" to quit'])


# =========================================================================== 生命周期命令

def cmd_start(ctx: Ctx, args: list[str]) -> int:
    """start：启动容器并等待就绪（<=90 秒），随后尽力拉起菜单栏应用。"""
    _no_args("start", args)
    result = lifecycle.start(ctx.home)
    ctx.say(t("已启动，服务运行中，端口 {port}", port=result.get('port')))
    app_launch(ctx)
    return EXIT_OK


def cmd_stop(ctx: Ctx, args: list[str]) -> int:
    """stop：停止全部容器（幂等）。菜单栏应用常驻，不随 stop 退出。"""
    _no_args("stop", args)
    lifecycle.stop(ctx.home)
    ctx.say(t("已停止"))
    return EXIT_OK


def cmd_restart(ctx: Ctx, args: list[str]) -> int:
    """restart：停止后再启动；中途失败保持停止并报错。"""
    _no_args("restart", args)
    result = lifecycle.restart(ctx.home)
    ctx.say(t("已重启，服务运行中，端口 {port}", port=result.get('port')))
    app_launch(ctx)
    return EXIT_OK


def cmd_status(ctx: Ctx, args: list[str]) -> int:
    """status：运行状态 + 按大模型服务分组的树形可用状态；运行中退出码 0，其余 1。

    Docker 未运行只输出“Docker 未运行”；未安装只提示安装；监测器心跳过期时在最顶部先输出
    “监测未运行，状态可能过期”。
    """
    _no_args("status", args)
    info = lifecycle.status(ctx.home)
    if info["state"] == "docker_down":
        ctx.say(t("Docker 未运行"))
        return EXIT_FAIL
    if info["state"] == "not_installed":
        ctx.say(t("UniOne 未安装，请先运行 unione install"))
        return EXIT_FAIL
    config = store.read(ctx.home)
    health_doc = health.read(ctx.home)
    alive = health.parse_ts(health_doc.get("monitor_alive_at"))
    stale = alive is None or time.time() - alive > MONITOR_STALE_SECONDS
    view = render.build_view(config, health_doc)
    for line in render.status_lines(info["state"], info["port"], config["policy"]["mode"], view,
                                    _pending_count(config), ctx.color, stale):
        ctx.say(line)
    return EXIT_OK if info["state"] == "running" else EXIT_FAIL


def cmd_open(ctx: Ctx, args: list[str]) -> int:
    """open：经 ``unione://settings`` 唤起设置窗口；非 macOS 或应用未安装退出码 1。"""
    _no_args("open", args)
    if not autostart.is_supported():
        raise CliError(t("本平台不支持打开设置窗口（仅 macOS）"))
    if not autostart.app_path().is_dir():
        raise CliError(t("菜单栏应用未安装，请先运行 unione install"))
    done = _run(["open", SETTINGS_URL])
    if done is None or done.returncode != 0:
        raise CliError(t("无法打开设置窗口"))
    ctx.say(t("已打开设置窗口"))
    return EXIT_OK


# =========================================================================== install / uninstall / reinstall

STEP_TEXT = {"prepare_files": "预置网关文件", "port_check": "端口自查", "run_script": "安装容器",
             "build_app": "构建并安装菜单栏应用", "login_item": "登录项", "first_scan": "首次扫描",
             "remove_app": "移除菜单栏应用"}   # 使用处经 t() 翻译

POST_INSTALL_HOOKS: list[Callable[[Ctx], None]] = []


def register_post_install(hook: Callable[[Ctx], None]) -> None:
    """登记 install 末尾的钩子（旧 4000 网关停用与改 settings.json.unione）。

    钩子在全部安装步骤成功后依次调用 ``hook(ctx)``；``ctx.tty`` 为 False 时钩子必须不停用、不修改，
    只输出手工步骤。钩子抛异常会使 install 以退出码 1 结束，但此时容器与应用已装好。
    重复登记同一函数无效。
    """
    if hook not in POST_INSTALL_HOOKS:
        POST_INSTALL_HOOKS.append(hook)


def _remove_app_step(ctx: dict) -> None:
    """卸载步骤：退出并删除 $HOME/Applications/UniOne.app（登录项由 autostart 的卸载步骤负责）。"""
    if not autostart.is_supported():
        return
    app_quit(Ctx(env={}))  # 步骤里没有 Ctx，env 为空表示不跳过；整体是否跳过由是否注册决定
    target = autostart.app_path()
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)


def assemble_steps(ctx: Ctx) -> None:
    """装配 install/uninstall 步骤注册表（各核心模块不自动注册，由本入口显式调用，幂等）。

    首次扫描始终注册；构建应用、登录项、移除应用三步在 UNIONE_NO_APP 非空时不注册。
    """
    scanner.register_install_step()
    from . import migrate  # （旧 4000 网关迁移钩子）；延迟导入避免循环依赖
    register_post_install(migrate.post_install_hook)
    if ctx.skip_app:
        return
    appbuild.register_install_step()
    autostart.register_install_step()
    lifecycle.register_step(lifecycle.ORDER_LOGIN_ITEM + 5, "remove_app", _remove_app_step,
                            phase="uninstall", replace=True)


def _steps_text(names: list[str]) -> str:
    """把步骤名列表转成中文进度文字。"""
    return join_list([t(STEP_TEXT.get(n, n)) for n in names])


def _after_install(ctx: Ctx) -> None:
    """安装成功后的收尾：挂接钩子、提示待确认数量。"""
    for hook in list(POST_INSTALL_HOOKS):
        hook(ctx)
    try:
        pending = _pending_count(store.read(ctx.home))
    except store.StorageError:
        pending = 0
    if pending:
        ctx.say(t("{pending} 个待确认，请在设置页确认", pending=pending))


def cmd_install(ctx: Ctx, args: list[str]) -> int:
    """install：Docker 检查 -> 预置文件 -> 端口自查 -> 安装脚本 -> 构建应用 -> 登录项 -> 首次扫描 -> 钩子。"""
    _no_args("install", args)
    assemble_steps(ctx)
    result = lifecycle.install(ctx.home)
    ctx.say(t("安装完成：{steps}", steps=_steps_text(result['steps'])))
    _after_install(ctx)
    return EXIT_OK


def _confirm_delete_data(ctx: Ctx) -> bool:
    """有终端时询问是否同时删除数据（两次确认）；无终端按“保留数据”处理（的 api 假设）。"""
    if not ctx.tty:
        return False
    if ctx.ask(t("是否同时删除数据（配置、访问密钥、日志、数据库）？[y/N] ")).lower() not in ("y", "yes"):
        return False
    ctx.say(t("警告：删除后无法恢复；网关的 LITELLM_SALT_KEY 随 .env 一并删除，数据库里已加密保存的内容将无法解密。"))
    return ctx.ask(t("请输入 yes 确认删除，其他任何输入都会保留数据：")) == "yes"


def cmd_uninstall(ctx: Ctx, args: list[str]) -> int:
    """uninstall：卸载容器与菜单栏应用；有终端时询问是否删除数据，否则保留。"""
    _no_args("uninstall", args)
    assemble_steps(ctx)
    delete = _confirm_delete_data(ctx)
    lifecycle.uninstall(ctx.home, delete_data=delete, confirm_delete_data=delete)
    ctx.say(t("卸载完成，数据已删除") if delete else t("卸载完成，数据已保留"))
    return EXIT_OK


def cmd_reinstall(ctx: Ctx, args: list[str]) -> int:
    """reinstall：卸载（保留配置与密钥）后重新安装。"""
    _no_args("reinstall", args)
    assemble_steps(ctx)
    result = lifecycle.reinstall(ctx.home)
    ctx.say(t("重装完成：{steps}；配置与密钥已保留", steps=_steps_text(result['install']['steps'])))
    _after_install(ctx)
    return EXIT_OK


# =========================================================================== test

def _probe_jobs(config: dict, secret_doc: dict) -> dict[str, tuple]:
    """全部启用供应商下的全部大模型（含待确认）的探测任务：``{id: (协议, 地址, 大模型名, 密钥)}``。"""
    providers = {p["id"]: p for p in config["providers"]}
    keys = secret_doc.get("providers", {})
    jobs: dict[str, tuple] = {}
    for model in config["models"]:
        provider = providers.get(model["provider_id"])
        if provider and provider["enabled"] and provider["id"] in keys:
            jobs[model["id"]] = (provider["protocol"], provider["base_url"], model["name"],
                                 keys[provider["id"]]["api_key"], provider.get("auth_style"))
    return jobs


def cmd_test(ctx: Ctx, args: list[str]) -> int:
    """test：对所有大模型各探测一次，写入全局可用状态（health.json），网关就绪时触发对账；全部可用 0，否则 1。

    直连上游探测，不经网关；原因只用核心库的固定中文短语，不会带出上游返回的原文或密钥。
    """
    _no_args("test", args)
    config, secret_doc = store._read_pair(ctx.home)
    jobs = _probe_jobs(config, secret_doc)
    if not jobs:
        ctx.say(t("没有可测试的大模型"))
        return EXIT_OK
    sent = health.iso()
    results = probe.probe_many(jobs)
    done = health.iso()

    def apply(doc: dict) -> None:
        for model_id, result in results.items():
            state = health.AVAILABLE if result.ok else health.UNAVAILABLE
            kind = None if result.ok else health.reason_kind_of(result.err_kind)
            health.observe(doc, model_id, state, observed_at=done, source="test", reason_kind=kind,
                           probe_at=sent, now=done)
        doc["last_probe_all_at"] = done

    health.update(apply, ctx.home)
    by_provider = {p["id"]: p["name"] for p in config["providers"]}
    rows = []
    for model in config["models"]:
        result = results.get(model["id"])
        if result is None:
            continue
        reason = "" if result.ok else localize(health.classify(health.reason_kind_of(result.err_kind)).reason)
        rows.append({"name": model["name"], "provider": by_provider[model["provider_id"]], "ok": result.ok,
                     "reason": reason, "ms": result.ms})
    for line in render.test_lines(rows, ctx.color):
        ctx.say(line)
    bad = sum(1 for r in rows if not r["ok"])
    ctx.say(t("共 {total} 个大模型，{bad} 个不可用", total=len(rows), bad=bad) if bad else t("共 {total} 个大模型，全部可用", total=len(rows)))
    _try_reconcile(ctx)
    return EXIT_FAIL if bad else EXIT_OK


# =========================================================================== logs

LOG_FILE = re.compile(r"^requests-(\d{8})\.jsonl$")


def _log_dir(ctx: Ctx) -> Path:
    """请求日志目录 ``<数据目录>/gateway/logs``。"""
    return store.home_path(ctx.home) / "gateway" / "logs"


def _log_files(log_dir: Path) -> list[tuple[str, Path]]:
    """按日期升序列出日志文件；目录不存在返回空。"""
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    return sorted((n, log_dir / n) for n in names if LOG_FILE.match(n) and (log_dir / n).is_file())


def _terminal_rows(data: bytes) -> tuple[list[dict], int]:
    """解析一段字节里的完整行，返回 (terminal=true 的行, 已消费的字节数)；写到一半的行留给下次，损坏行跳过。"""
    last = data.rfind(b"\n")
    if last < 0:
        return [], 0
    rows = []
    for line in data[:last].split(b"\n"):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(row, dict) and row.get("terminal") is True:
            rows.append(row)
    return rows, last + 1


def recent_calls(log_dir: Path, count: int) -> tuple[list[dict], tuple[str, int]]:
    """读最近 ``count`` 条调用行（旧到新），并返回“读到哪了”的位置 ``(最新文件名, 完整行末尾偏移)``。"""
    files = _log_files(log_dir)
    position = ("", 0)
    collected: list[dict] = []
    for index, (name, path) in enumerate(reversed(files)):
        try:
            size = path.stat().st_size
            start = max(0, size - LOG_TAIL_BYTES)
            with path.open("rb") as stream:
                stream.seek(start)
                data = stream.read()
        except OSError:
            continue
        if start > 0:  # 起点落在行中间，丢到第一个换行之后
            cut = data.find(b"\n")
            data, start = (data[cut + 1:], start + cut + 1) if cut >= 0 else (b"", size)
        rows, used = _terminal_rows(data)
        if index == 0:
            position = (name, start + used)
        collected = rows + collected
        if len(collected) >= count:
            break
    return collected[-count:], position


def poll_calls(log_dir: Path, position: tuple[str, int]) -> tuple[list[dict], tuple[str, int]]:
    """读 ``position`` 之后新增的调用行（旧到新）；跨天时先读完旧文件再读更新的文件；文件变短则从头读。"""
    name0, offset0 = position
    rows: list[dict] = []
    for name, path in _log_files(log_dir):
        if name < name0:
            continue
        offset = offset0 if name == name0 else 0
        try:
            size = path.stat().st_size
            if size < offset:
                offset = 0
            with path.open("rb") as stream:
                stream.seek(offset)
                data = stream.read()
        except OSError:
            continue
        new_rows, used = _terminal_rows(data)
        rows.extend(new_rows)
        position = (name, offset + used)
    return rows, position


def follow_calls(ctx: Ctx, position: tuple[str, int], secrets: list[str], stop: Callable[[], bool] = lambda: False,
                 sleep: Callable[[float], None] = time.sleep) -> None:
    """持续轮询日志文件（约每秒一次）并输出新增调用行，直到 ``stop()`` 为真或被 Ctrl-C 打断。不经控制服务。"""
    log_dir = _log_dir(ctx)
    clean = lambda value: redact(value, secrets, limit=None) # noqa:
    while not stop():
        rows, position = poll_calls(log_dir, position)
        for row in rows:
            ctx.say(render.log_line(render.log_fields(row, clean)))
        ctx.out.flush()
        sleep(LOG_POLL_SECONDS)


def _container_logs(ctx: Ctx, follow: bool) -> int:
    """logs --container：容器输出（逐行脱敏）；-f 时用 ``docker compose logs -f`` 跟随。"""
    if not dockerx.docker_running():
        raise CliError(t("Docker 未运行"))
    try:
        target = dockerx.resolve_target(ctx.home)
    except gw.GatewayError:
        raise CliError(t("UniOne 未安装，请先运行 unione install")) from None
    secrets = _known_secrets(ctx)
    if not follow:
        for line in dockerx.logs(target).splitlines():
            ctx.say(redact(line, secrets, limit=None))
        return EXIT_OK
    command = ["docker", "compose", "-p", target.project, "-f", gw.COMPOSE_NAME, "logs", "-f", "--no-color",
               "--tail", "50"]
    proc = subprocess.Popen(command, cwd=target.gateway_dir, env=gw._safe_environment(), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            ctx.say(redact(line.rstrip("\n"), secrets, limit=None))
            ctx.out.flush()
    finally:
        proc.terminate()
    return EXIT_OK


def cmd_logs(ctx: Ctx, args: list[str]) -> int:
    """logs：默认最近的请求日志调用行（时间、服务、大模型、协议、Token、耗时、成败）；--container 容器输出；-f 跟随。"""
    container = follow = False
    for arg in args:
        if arg == "--container":
            container = True
        elif arg == "-f":
            follow = True
        else:
            raise UsageError(t("logs 不支持的参数：{arg}", arg=arg))
    if container:
        return _container_logs(ctx, follow)
    secrets = _known_secrets(ctx)
    clean = lambda value: redact(value, secrets, limit=None) # noqa:
    rows, position = recent_calls(_log_dir(ctx), LOG_DEFAULT_LINES)
    for row in rows:
        ctx.say(render.log_line(render.log_fields(row, clean)))
    if follow:
        try:
            follow_calls(ctx, position, secrets)
        except KeyboardInterrupt:
            pass
    elif not rows:
        ctx.say(t("暂无请求日志"))
    return EXIT_OK


# =========================================================================== key

def cmd_key(ctx: Ctx, args: list[str]) -> int:
    """key：明文显示访问密钥（唯一允许输出密钥的命令）；``--new`` 自动生成；``--set <密钥>`` 手工设置。

    换密钥需要网关就绪（未就绪退出码 1 且不改动）；``--set`` 格式非法退出码 2。
    密钥单独打印在标准输出，提示语走标准错误，便于脚本取值。
    """
    new, value = False, None
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--new":
            new = True
        elif arg == "--set":
            if not rest:
                raise UsageError(t("--set 需要给出密钥"))
            value = rest.pop(0)
        elif arg.startswith("--set="):
            value = arg[len("--set="):]
        else:
            raise UsageError(t("key 不支持的参数：{arg}", arg=arg))
    if new and value is not None:
        raise UsageError(t("--new 与 --set 不能同时使用"))
    if not new and value is None:
        current = snippets.reveal(ctx.home)["key"]
        if not current:
            raise CliError(t("尚未生成访问密钥，请先运行 unione key --new"))
        ctx.say(current)
        return EXIT_OK
    try:
        if new:
            snippets.generate(ctx.home)
        else:
            snippets.set_key(value, ctx.home)
    except models.ValidationError as exc:
        raise UsageError(redact(exc, [value or ""], limit=200)) from None
    except GatewayUnavailable:
        raise CliError(t("网关未就绪，访问密钥未改动，请先运行 unione start")) from None
    if new:
        ctx.say(snippets.reveal(ctx.home)["key"])
        ctx.warn(t("已生成新访问密钥，旧密钥已失效"))
    else:
        ctx.say(t("访问密钥已更新，旧密钥已失效"))
    return EXIT_OK


# =========================================================================== autostart

def cmd_autostart(ctx: Ctx, args: list[str]) -> int:
    """autostart on|off：开关开机自启（登录项 + settings.autostart，与设置页同源）；非 macOS 或操作失败退出码 1。"""
    if len(args) != 1 or args[0] not in ("on", "off"):
        raise UsageError(t("autostart 需要参数 on 或 off"))
    if args[0] == "on":
        autostart.enable(ctx.home)
        ctx.say(t("开机自启已开启"))
    else:
        autostart.disable(ctx.home)
        ctx.say(t("开机自启已关闭"))
    return EXIT_OK


# =========================================================================== scan

def _show_paths(ctx: Ctx, paths: list[str]) -> None:
    """列出记住的扫描路径（带序号）。"""
    ctx.say(t("记住的扫描路径："))
    for index, path in enumerate(paths, start=1):
        ctx.say(f"  {index}  {path}")


def _confirm_paths(ctx: Ctx) -> bool:
    """TTY 下的路径确认循环：回车开始，``a <路径>`` 新增，``d <序号>`` 删除，``q`` 退出。返回是否开始扫描。"""
    while True:
        paths = scanner.get_paths_info(ctx.home)["paths"]
        _show_paths(ctx, paths)
        answer = ctx.ask(t("回车开始扫描，a <路径> 新增，d <序号> 删除，q 退出："))
        if answer == "":
            return True
        if answer.lower() == "q":
            return False
        action, _, rest = answer.partition(" ")
        rest = rest.strip()
        try:
            if action.lower() == "a" and rest:
                scanner.set_paths(paths + [rest], ctx.home)
            elif action.lower() == "d" and rest.isdigit() and 1 <= int(rest) <= len(paths):
                scanner.set_paths(paths[:int(rest) - 1] + paths[int(rest):], ctx.home)
            else:
                ctx.say(t("无法识别，请输入 回车、a <路径>、d <序号> 或 q"))
        except scanner.ScanError as exc:
            ctx.say(t("未修改：{exc}", exc=exc))


def _scan_summary(ctx: Ctx, report: scanner.ScanReport) -> None:
    """输出新增/刷新/跳过摘要与待确认提示（报告本身不含密钥）。"""
    data = report.to_dict()
    for info in data["paths"]:
        if info.get("exists"):
            ctx.say(t("路径 {path}：{count} 个文件", path=info['path'], count=info.get('files', 0)))
        else:
            ctx.say(t("路径 {path}：不存在", path=info['path']))
    for title, key in ((t("新增"), "added"), (t("刷新"), "refreshed"), (t("未变"), "unchanged")):
        part = data[key]
        ctx.say(t("{title}：供应商 {providers} 个，大模型 {models} 个", title=title, providers=len(part['providers']), models=len(part['models'])))
    for item in data["skipped"]:
        ctx.say(t("跳过：{file}（{reason}）", file=redact(item.get('file'), limit=200), reason=redact(item.get('reason'), limit=200)))
    for item in data["conflicts"]:
        ctx.say(t("冲突：{provider}，{note}", provider=redact(item.get('provider'), limit=100), note=redact(item.get('note'), limit=200)))
    pending = data["pending"]["providers"] + data["pending"]["models"]
    if pending:
        ctx.say(t("{pending} 个待确认，请在设置页确认", pending=pending))


def cmd_scan(ctx: Ctx, args: list[str]) -> int:
    """scan：按记住的路径扫描；TTY 下先确认/调整路径，非 TTY 直接扫描；扫描后网关就绪则对账。"""
    _no_args("scan", args)
    if ctx.tty:
        if not _confirm_paths(ctx):
            return EXIT_OK
    else:
        _show_paths(ctx, scanner.get_paths_info(ctx.home)["paths"])
    report = scanner.scan(home=ctx.home)
    _scan_summary(ctx, report)
    _retest(ctx, report.retest)   # 本次没扫到的旧项立即复测（先输出了扫描结果）
    _try_reconcile(ctx)
    return EXIT_OK


def _retest(ctx: Ctx, model_ids: list[str]) -> None:
    """:func:`retest_models` 的挂接点（测试把它换成空操作，避免向用例里的假地址发探测）。"""
    retest_models(ctx, model_ids)


def retest_models(ctx: Ctx, model_ids: list[str]) -> None:
    """扫描后立即复测本次没扫到的旧大模型（命令行没有常驻监测器，临时起一个只做这件事的）。

    探测结果照常写入 health.json；确定作废的（连续 2 次 401/403、模型不存在）由
    :mod:`unione_core.autodisable` 自动停用。最多等 90 秒，失败只给一行提示，不影响扫描的退出码。

    Args:
        ctx: 命令行上下文。
        model_ids: :attr:`unione_core.scanner.ScanReport.retest`。
    """
    if not model_ids:
        return
    try:
        from .monitor import HealthMonitor
        monitor = HealthMonitor(ctx.home, reconcile=lambda: None)
        started = monitor.probe_models(model_ids)
        if started:
            ctx.say(t("正在复测本次没扫到的 {count} 个旧大模型", count=len(started)))
            monitor.wait_idle(90.0)
    except Exception as exc:  # noqa: BLE001
        ctx.warn(t("提示：复测未完成：{exc}", exc=_one_line(exc, ctx)))


# =========================================================================== config（的挂接点）

def cmd_config(ctx: Ctx, args: list[str]) -> int:
    """config：分发给 ``unione_core.cli_config.run(args, ctx)``（提供）；模块不存在时给出明确提示。"""
    try:
        module = importlib.import_module("unione_core.cli_config")
    except ModuleNotFoundError as exc:
        if exc.name != "unione_core.cli_config":
            raise
        raise CliError(t("config 交互式配置尚未提供")) from None
    return int(module.run(args, ctx))


# =========================================================================== 入口

COMMANDS: dict[str, Callable[[Ctx, list[str]], int]] = {
    "start": cmd_start, "stop": cmd_stop, "restart": cmd_restart, "status": cmd_status, "config": cmd_config,
    "scan": cmd_scan, "install": cmd_install, "uninstall": cmd_uninstall, "reinstall": cmd_reinstall,
    "open": cmd_open, "test": cmd_test, "logs": cmd_logs, "key": cmd_key, "autostart": cmd_autostart,
}


def _usage_hint(argument: str) -> str:
    """未知参数的提示文字；已废弃的旧选项与 reset 额外说明去向。"""
    name = argument.split("=", 1)[0]
    if name in DEPRECATED:
        return t("{name} 已废弃，请使用设置页或 unione config / unione scan（unione -h 查看帮助）", name=name)
    return t("未知参数：{name}（unione -h 查看帮助）", name=name)


def dispatch(ctx: Ctx, argv: list[str]) -> int:
    """解析并执行；参数错误抛 :class:`UsageError`，操作失败抛 :class:`CliError` 或核心库异常（由 :func:`main` 统一处理）。"""
    if not argv or argv[0] in ("-h", "--help", "help"):
        ctx.out.write(help_text())
        return EXIT_OK
    command, args = argv[0], argv[1:]
    if command not in COMMANDS:
        raise UsageError(_usage_hint(command))
    if any(a in ("-h", "--help") for a in args):
        ctx.out.write(help_text())
        return EXIT_OK
    for arg in args:  # 旧选项出现在任何子命令后面同样按已废弃处理，提示更明确
        if arg.split("=", 1)[0] in DEPRECATED:
            raise UsageError(_usage_hint(arg))
    return COMMANDS[command](ctx, args)


def main(argv: list[str] | None = None, ctx: Ctx | None = None) -> int:
    """统一出口：把所有异常转成“一行原因 + 退出码”，不打印堆栈，文字一律脱敏。

    退出码映射：参数错误 2；``lifecycle.LifecycleError`` 的 ``port_invalid`` 为 2，其余 1
    （``docker_down`` 输出“Docker 未运行”）；其余失败 1；Ctrl-C 130。
    """
    ctx = ctx or make_ctx()
    try:
        return dispatch(ctx, list(sys.argv[1:] if argv is None else argv))
    except UsageError as exc:
        ctx.warn(t("错误：{exc}", exc=exc))
        return EXIT_USAGE
    except CliError as exc:
        ctx.warn(t("错误：{exc}", exc=_one_line(exc, ctx)))
        return exc.code
    except lifecycle.LifecycleError as exc:
        if exc.code == "docker_down":
            ctx.warn(t("Docker 未运行"))
            return EXIT_FAIL
        ctx.warn(t("错误：{exc}", exc=_one_line(exc, ctx)))
        return EXIT_USAGE if exc.code == "port_invalid" else EXIT_FAIL
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return EXIT_OK
    except (scanner.ScanError, store.StorageError, autostart.AutostartError, LiteLLMError, gw.GatewayError,
            dockerx.DockerError, models.ValidationError) as exc:
        ctx.warn(t("错误：{exc}", exc=_one_line(exc, ctx)))
        return EXIT_FAIL
    except Exception as exc:  # noqa: BLE001 - 统一出口：只留一行原因，不打印堆栈
        ctx.warn(t("错误：{kind}：{exc}", kind=type(exc).__name__, exc=_one_line(exc, ctx)))
        return EXIT_FAIL


if __name__ == "__main__":
    init_from_env()   # 命令行语言：UNIONE_LANG > LC_ALL > LC_MESSAGES > LANG，全空为中文
    sys.exit(main())
