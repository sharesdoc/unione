"""“构建并安装 App”安装步骤（M01 菜单栏应用的构建挂接）。

构建通过 app/build.sh 完成，安装到 $HOME/Applications/UniOne.app；执行顺序见 lifecycle.ORDER_BUILD_APP。

与 ``scanner.register_install_step`` 同一模式：模块导入时不自动注册，由装配入口（CLI/控制服务）
调用 :func:`register_install_step`。本步骤只构建并安装 .app，不启动、不设登录项（登录项由 autostart 模块负责）。
"""

from __future__ import annotations

from .i18n import t

import subprocess
import sys
from pathlib import Path
from typing import Callable

BUILD_TIMEOUT = 600  # swiftc 编译 + 签名的上限秒数


def build_and_install(repo_root: str | Path) -> Path | None:
    """调用 ``<repo>/app/build.sh -i`` 构建并安装 UniOne.app。

    Args:
        repo_root: 仓库根目录（其下有 app/build.sh）。

    Returns:
        安装后的 .app 路径；非 macOS 返回 None（跳过）。

    Raises:
        RuntimeError: 脚本缺失、构建失败或超时（消息含脚本输出末尾，供 lifecycle 脱敏后上报）。
    """
    if sys.platform != "darwin":
        return None
    script = Path(repo_root) / "app" / "build.sh"
    if not script.is_file():
        raise RuntimeError(t("找不到 {script}", script=script))
    try:
        done = subprocess.run(["bash", str(script), "-i"], capture_output=True, text=True, timeout=BUILD_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(t("构建 App 超时")) from exc
    if done.returncode != 0:
        raise RuntimeError(t("构建 App 失败：") + (done.stderr or done.stdout)[-500:])
    return Path.home() / "Applications" / "UniOne.app"


def register_install_step(register: Callable[..., None] | None = None, order: int | None = None) -> None:
    """把“构建并安装 App”挂成安装步骤（order 默认 ``lifecycle.ORDER_BUILD_APP``，幂等）。

    Args:
        register: 注册函数，省略用 ``lifecycle.register_step``（测试可注入）。
        order: 步骤顺序。
    """
    from . import lifecycle

    def step(ctx: dict) -> None:
        build_and_install(ctx["repo_root"])

    (register or lifecycle.register_step)(order if order is not None else lifecycle.ORDER_BUILD_APP,
                                          "build_app", step, replace=True)
