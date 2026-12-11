"""控制服务启动入口：``PYTHONPATH=<仓库>/lib python -m unione_ctl``。

用法（Linux 命令标准模式）::

    python -m unione_ctl [--home 目录] [--port 端口] [--no-monitor] [--no-background]

选项:
    --home 目录        数据目录，默认 $UNIONE_HOME，否则 ~/.unione
    --port 端口        覆盖监听端口，默认 $UNIONE_CTL_PORT，否则 settings.control_port（默认 4390）
    --no-monitor       不托管健康监测器
    --no-background    不开后台循环（5 秒状态/60 秒对账/首次扫描），仅提供接口

只绑 127.0.0.1。启动时生成会话令牌写入 run/ctl.token（0600），并写 run/ctl.pid、run/ctl.port；
正常退出时删除。已有实例在运行则退出码 1；参数错误退出码 2。
"""

from __future__ import annotations

from unione_core import i18n
from unione_core.i18n import t

import argparse
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from unione_core import store
from unione_core.redact import redact


class _RedactFormatter(logging.Formatter):
    """日志出口统一脱敏（ctl.log 脱敏）。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record), limit=None)


def _setup_logging(home: Path) -> None:
    """控制服务日志写 ``logs/ctl.log``（脱敏，轮转 5MB x 3）。"""
    logs = home / "logs"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(logs / "ctl.log", maxBytes=5 * 1024 * 1024, backupCount=3,
                                                   encoding="utf-8")
    handler.setFormatter(_RedactFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger("unione")
    root.setLevel(logging.INFO)
    root.addHandler(handler)


def _running_instance(home: Path) -> int | None:
    """run/ctl.pid 指向仍存活的进程时返回其 pid。"""
    try:
        pid = int((home / "run" / "ctl.pid").read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    """解析参数并启动 uvicorn（阻塞），返回退出码。

    启动期的帮助与错误提示按环境变量语言输出（``UNIONE_LANG`` > ``LC_ALL`` > ``LC_MESSAGES`` > ``LANG``，全空为中文）；
    进入服务循环后文案语言只由各请求的 ``Accept-Language`` 决定。
    """
    with i18n.use(i18n.lang_from_env()):
        prepared = _prepare(argv)
    if isinstance(prepared, int):
        return prepared
    import uvicorn
    from .app import create_app

    args, home, port = prepared
    # 接上开机自启挂接点；登录项安装/卸载步骤由 tasks 后台启动时注册。
    from unione_core import autostart
    app = create_app(home, port, background=not args.no_background, monitor=not args.no_monitor,
                     hooks={"autostart": autostart.make_hook(home)})
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, log_level="warning")
    return 0


def _prepare(argv: list[str] | None):
    """解析参数并做启动前检查；失败返回退出码（int），成功返回 ``(args, home, port)``。"""
    parser = argparse.ArgumentParser(prog="python -m unione_ctl", description=t("UniOne 本地控制服务（127.0.0.1）"))
    parser.add_argument("--home", help=t("数据目录，默认 $UNIONE_HOME 或 ~/.unione"))
    parser.add_argument("--port", type=int, help=t("监听端口，默认 settings.control_port（4390）"))
    parser.add_argument("--no-monitor", action="store_true", help=t("不托管健康监测器"))
    parser.add_argument("--no-background", action="store_true", help=t("不开后台循环"))
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    from .app import resolve_port

    home = store.home_path(args.home)
    try:
        port = resolve_port(home, args.port)
    except (ValueError, store.StorageError) as exc:
        print(t("错误：{exc}", exc=exc), file=sys.stderr)
        return 2
    existing = _running_instance(home)
    if existing is not None:
        print(t("控制服务已在运行（pid {existing}）", existing=existing), file=sys.stderr)
        return 1
    _setup_logging(home)
    return args, home, port


if __name__ == "__main__":
    sys.exit(main())
