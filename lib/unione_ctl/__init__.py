"""UniOne 本地控制服务（FastAPI）。

控制服务是“HTTP <-> unione_core 核心库调用”的外壳：只绑 127.0.0.1，
所有 /api 与 /ui 请求须带会话令牌换取的 Cookie，并通过 Host/Origin 校验。
启动入口：``PYTHONPATH=<仓库>/lib python -m unione_ctl``。
"""

from .app import create_app

__all__ = ["create_app"]
