"""会话令牌、会话 Cookie 与 Host/Origin 校验。

机制：
* 每次启动生成随机会话令牌，写入 ``run/ctl.token``（0600），不进日志；
* ``GET /ui?t=<令牌>`` 校验通过后发放 HttpOnly + SameSite=Strict 的会话 Cookie
  （Cookie 值是另一个随机会话号，不是令牌本身），302 到 ``/ui``；
* 其余 /api 与 /ui 请求必须带有效 Cookie；
* Host 必须是 ``127.0.0.1:<控制端口>``；若带 Origin，必须是 ``http://127.0.0.1:<控制端口>``
  （防 DNS 重绑定与其他网页滥用本机接口）。
"""

from __future__ import annotations

import hmac
import os
import secrets
import tempfile
import threading
from pathlib import Path

COOKIE_NAME = "unione_session"
MAX_SESSIONS = 64  # 内存里最多保留的会话数，超出丢最早的


class AuthState:
    """保存本次启动的令牌与已发放的会话号。

    Args:
        port: 控制服务实际监听端口（Host/Origin 校验用）。
        token: 指定令牌（测试用）；省略则随机生成 256 位。
    """

    def __init__(self, port: int, token: str | None = None) -> None:
        self.port = port
        self.token = token or secrets.token_urlsafe(32)
        self._sessions: list[str] = []
        self._lock = threading.Lock()

    # ---- 令牌文件 ---------------------------------------------------------
    def write_token_file(self, run_dir: Path) -> Path:
        """原子写入 ``run/ctl.token``（权限 0600，内容仅令牌+换行）。

        Raises:
            OSError: 目录不可写。
        """
        run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = run_dir / "ctl.token"
        fd, name = tempfile.mkstemp(prefix=".ctl.token.", dir=run_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(self.token + "\n")
            os.replace(name, target)
        except BaseException:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise
        return target

    # ---- Host / Origin ------------------------------------------------------
    def host_ok(self, host: str | None) -> bool:
        """Host 头须严格等于 ``127.0.0.1:<端口>``。"""
        return host == f"127.0.0.1:{self.port}"

    def origin_ok(self, origin: str | None) -> bool:
        """没有 Origin 视为合法（同源 GET、非浏览器客户端）；有则必须同源。"""
        return origin is None or origin == f"http://127.0.0.1:{self.port}"

    # ---- 令牌与会话 ---------------------------------------------------------
    def token_ok(self, candidate: str | None) -> bool:
        """常量时间比较令牌。"""
        return bool(candidate) and hmac.compare_digest(candidate.encode("utf-8"), self.token.encode("utf-8"))

    def new_session(self) -> str:
        """发放新会话号并记入内存（控制服务重启后全部失效）。"""
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions.append(sid)
            del self._sessions[:-MAX_SESSIONS]
        return sid

    def session_ok(self, sid: str | None) -> bool:
        """会话号是否是本次启动发放过的。"""
        if not sid:
            return False
        with self._lock:
            return any(hmac.compare_digest(sid.encode("utf-8"), known.encode("utf-8")) for known in self._sessions)
