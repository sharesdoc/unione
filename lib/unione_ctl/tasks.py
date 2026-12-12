"""后台任务与进程内共享状态：状态缓存、长任务互斥、同步触发、定时循环、监测循环。

包含：同步重试、Docker 与容器状态探测、监测循环。

* :class:`StatusCache`   Docker/容器/服务状态缓存（概览、状态轮询只读缓存，后台每 5 秒刷新）；
* :class:`OpTracker`     控制服务发起的长操作互斥，并给出 installing/stopping 等中间态；
* :class:`SyncRunner`    保存后异步触发一次 ``sync.reconcile``，最多等 0.8 秒拿结果（保存 1 秒内返回）；
* :class:`BackgroundTasks` 5 秒检查脏标记与状态、60 秒全量对账、监测循环、启动时首次扫描。
"""

from __future__ import annotations

from unione_core.i18n import localize, t

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from unione_core import lifecycle, scanner, store, sync
from unione_core.monitor import HealthMonitor
from unione_core.redact import redact

from .errors import busy

LOGGER = logging.getLogger("unione.ctl.tasks")

STATUS_INTERVAL = 5.0       # 秒：Docker/容器状态与脏标记检查
RECONCILE_INTERVAL = 60.0   # 秒：同步器全量对账
CACHE_MAX_AGE = 15.0        # 秒：缓存超龄（后台循环没跑）时读取方就地刷新
TRANSIENT_MAX_AGE = 1.5     # 秒：缓存里是“启动中”时的超龄阈值
SYNC_WAIT = 0.8 # 秒：保存后最多等对账多久再返回（保存 1 秒内给出结果）

# 控制服务发起的长操作 -> 对外服务状态（九值中的中间态）
OP_STATE = {"start": "starting", "restart": "starting", "stop": "stopping", "install": "installing",
            "uninstall": "uninstalling", "reinstall": "reinstalling"}


class OpTracker:
    """控制服务内长操作互斥（启停、容器操作、安装卸载重装）。

    同一时刻只允许一个；第二个返回 409 busy。``current`` 给出当前操作名，用于 service.state 的中间态。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: str | None = None

    @property
    def current(self) -> str | None:
        """正在执行的操作名，没有则 None。"""
        return self._current

    def state(self) -> str | None:
        """当前操作对应的 service.state 中间态（容器操作不改变服务状态，返回 None）。"""
        return OP_STATE.get(self._current or "")

    def acquire(self, op: str) -> None:
        """占用；已被占用抛 409 busy。须配对 :meth:`release`。"""
        with self._lock:
            if self._current is not None:
                raise busy(t("已有操作正在进行，请等待完成"))
            self._current = op

    def release(self) -> None:
        """释放占用。"""
        with self._lock:
            self._current = None

    @contextmanager
    def hold(self, op: str) -> Iterator[None]:
        """上下文形式的占用/释放。"""
        self.acquire(op)
        try:
            yield
        finally:
            self.release()


class StatusCache:
    """Docker、容器与网关服务状态缓存。

    ``lifecycle.status`` 要调用 docker 命令（可能数百毫秒到数秒），不适合每次轮询都做；
    后台每 5 秒刷新，读取方（概览/变更轮询）读缓存，超龄才就地刷新。
    """

    def __init__(self, home: Path, tracker: OpTracker, probe: Callable[..., dict] | None = None) -> None:
        self.home = home
        self.tracker = tracker
        self._probe = probe
        self._lock = threading.Lock()
        self._value: dict | None = None
        self._at = 0.0

    def _installed(self) -> bool:
        """网关目录与 .env 是否存在（Docker 未运行时判断“未安装”还是“已停止”）。"""
        gateway = self.home / "gateway"
        return (gateway / ".env").is_file()

    def compute(self) -> dict:
        """调用核心库取一次状态并整理成缓存结构（失败不抛，标 error）。

        Returns:
            ``{"service_state", "detail", "docker", "containers": {gateway, db}, "port", "ready"}``。
        """
        probe = self._probe or lifecycle.status
        try:
            raw = probe(self.home)
        except Exception as exc:  # noqa: BLE001 - 状态探测失败不能拖垮控制服务
            LOGGER.warning("status probe failed: %s", redact(exc))
            raw = {"state": "error", "docker": False, "port": None, "containers": {"gateway": "unknown", "db": "unknown"},
                   "ready": False, "last_op": None}
        state = raw.get("state", "error")
        detail = ""
        last = raw.get("last_op") or {}
        if state == "docker_down":
            detail = "Docker 未运行"   # 缓存里存中文原文，输出时 service_detail() 再按请求语言翻译
            state = "stopped" if self._installed() else "not_installed"
        elif state == "error":
            detail = "容器状态异常"
        if state in ("stopped", "error") and last and not last.get("ok") and last.get("op") in ("start", "restart", "set_port"):
            detail = last.get("message") or detail
        return {"service_state": state, "detail": detail, "docker": bool(raw.get("docker")),
                "containers": dict(raw.get("containers") or {"gateway": "unknown", "db": "unknown"}),
                "container_details": list(raw.get("container_details") or []),
                "port": raw.get("port"), "ready": bool(raw.get("ready"))}

    def refresh(self) -> dict:
        """立即刷新缓存并返回新值。"""
        value = self.compute()
        with self._lock:
            self._value, self._at = value, time.monotonic()
        return value

    def get(self) -> dict:
        """读缓存；没有或超龄则就地刷新。"""
        with self._lock:
            value, at = self._value, self._at
        # 过渡态（启动中）的缓存只信 1.5 秒，让页面尽快看到“运行中”；稳定态信 15 秒（后台每 5 秒刷新）
        limit = TRANSIENT_MAX_AGE if value is not None and value["service_state"] == "starting" else CACHE_MAX_AGE
        if value is None or time.monotonic() - at > limit:
            return self.refresh()
        return value

    def service_state(self) -> str:
        """对外 service.state：进行中的长操作优先，否则取缓存。"""
        return self.tracker.state() or self.get()["service_state"]

    def service_detail(self) -> str:
        """对外 service.detail（进行中的长操作无详情）。"""
        return "" if self.tracker.state() else localize(self.get()["detail"])


class SyncRunner:
    """保存后触发对账：单线程串行，调用方最多等 :data:`SYNC_WAIT` 秒。"""

    def __init__(self, home: Path) -> None:
        self.home = home
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="unione-ctl-sync")
        self._pending: Future | None = None
        self._lock = threading.Lock()

    def _run(self) -> dict:
        """工作线程里的一轮对账；任何异常都吞掉并记日志（保存已成功，下一轮重试）。"""
        try:
            return sync.reconcile(self.home, force=False)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reconcile failed: %s", redact(exc))
            return {}

    def trigger(self, wait: float = SYNC_WAIT) -> dict:
        """提交一次对账并最多等 ``wait`` 秒，然后返回 ``{"state", "detail"}``。

        已有一轮排队/运行中时复用它，不重复提交；对账 busy（别处在同步）不算失败，
        状态由 ``sync.status`` 反映（revision 前进后读作 pending）。
        """
        with self._lock:
            if self._pending is None or self._pending.done():
                self._pending = self._pool.submit(self._run)
            future = self._pending
        try:
            future.result(timeout=wait)
        except Exception:  # noqa: BLE001 - 超时或失败都只影响“是否已同步”的措辞
            pass
        return self.info()

    def info(self) -> dict:
        """当前同步状态 ``{"state": synced|pending|error, "detail": 文本}``。"""
        current = sync.status(self.home)
        return {"state": current["state"], "detail": localize(current["detail"] or "")}

    def shutdown(self) -> None:
        """停止线程池（不等待在途对账）。"""
        self._pool.shutdown(wait=False, cancel_futures=True)


class BackgroundTasks:
    """控制服务随进程运行的后台循环。

    Args:
        home: 数据目录。
        cache: 状态缓存（5 秒刷新）。
        monitor: 是否托管健康监测器；测试可关。
        reconcile: 对账函数，默认 ``sync.reconcile``（测试可注入）。
    """

    def __init__(self, home: Path, cache: StatusCache, *, monitor: bool = True,
                 reconcile: Callable[..., dict] | None = None,
                 status_interval: float = STATUS_INTERVAL, reconcile_interval: float = RECONCILE_INTERVAL) -> None:
        self.home = home
        self.cache = cache
        self._reconcile = reconcile or sync.reconcile
        self._status_interval, self._reconcile_interval = status_interval, reconcile_interval
        self.monitor = HealthMonitor(home) if monitor else None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        """启动状态/脏标记循环、全量对账循环、监测循环与首次扫描（幂等）。"""
        if self._threads:
            return
        self._stop.clear()
        for name, target in (("status", self._status_loop), ("reconcile", self._reconcile_loop),
                             ("first-scan", self._first_scan)):
            thread = threading.Thread(target=target, name=f"unione-ctl-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)
        if self.monitor is not None:
            self.monitor.start()

    def stop(self) -> None:
        """通知各循环退出并停止监测器（随控制服务退出而停止。"""
        self._stop.set()
        if self.monitor is not None:
            self.monitor.stop()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads = []

    def retest(self, model_ids: list[str]) -> list[str]:
        """扫描后立即复测这些大模型（后台进行，立即返回）；没有监测器则什么也不做。

        Returns:
            实际开始探测的大模型 id。
        """
        return self.monitor.probe_models(model_ids) if self.monitor is not None and model_ids else []

    def _guard(self, label: str, func: Callable[[], object]) -> None:
        """执行一步；异常只记日志，循环不退出。"""
        try:
            func()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("%s failed: %s", label, redact(exc))

    def _status_loop(self) -> None:
        """每 5 秒：刷新 Docker/容器状态缓存；配置或可用状态有变化（脏）就按版本对账并重试。"""
        while not self._stop.is_set():
            self._guard("status refresh", self.cache.refresh)
            self._guard("dirty reconcile", self._reconcile_if_dirty)
            self._stop.wait(self._status_interval)

    def _reconcile_if_dirty(self) -> None:
        """脏标记（revision/hrev 变化或上轮失败/待同步）时跑一轮 ``force=False`` 对账。"""
        if sync.status(self.home)["dirty"]:
            self._reconcile(self.home, force=False)

    def _reconcile_loop(self) -> None:
        """每 60 秒：强制全量对账，自愈网关侧被人手改动的漂移。"""
        while not self._stop.wait(self._reconcile_interval):
            self._guard("full reconcile", lambda: self._reconcile(self.home, force=True))

    def _detect_protocols(self) -> None:
        """启动后对 ``protocols`` 里仍有未检测项的供应商各检测一次（不做周期性重复检测）。

        检测失败（网络错误）仍记未检测，下次启动再试；每个供应商只试一次。
        （旧数据/扫描来的供应商鉴权写法未确认，``auth_verified=False``）与
        （首次扫描后给还没有模型级协议的模型补检测）：这两种情况也算“待检测”。
        """
        from . import ops
        try:
            config = store.read(self.home)
            providers = config.get("providers", [])
            unchecked = {m["provider_id"] for m in config.get("models", []) if "protocols" not in m}
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("protocol detection cannot read config: %s", redact(exc))
            return
        for provider in providers:
            if self._stop.is_set():
                return
            value = provider.get("protocols") or {}
            pending = (value.get("anthropic") or {}).get("supported") is None or (value.get("openai") or {}).get("supported") is None
            pending = pending or provider.get("auth_verified") is False or provider["id"] in unchecked
            if pending:
                self._guard("protocol detection", lambda pid=provider["id"]: ops.detect_and_store(self.home, pid))

    def _first_scan(self) -> None:
        """启动时执行首次扫描（``scan.first_scan_done`` 保证只做一次），随后触发对账。"""
        self._guard("install step registration", scanner.register_install_step)
        # 注册“写登录项/移除登录项”安装与卸载步骤
        from unione_core import autostart
        self._guard("login item step registration", autostart.register_install_step)
        result: dict = {}

        def run() -> None:
            result.update(scanner.first_scan(self.home))

        self._guard("first scan", run)
        if result.get("ran"):
            self._guard("reconcile after first scan", lambda: self._reconcile(self.home, force=False))
            if result.get("retest"):   # 首扫后同样立即复测没扫到的旧项
                self._guard("re-test after first scan", lambda: self.retest(result["retest"]))
        if self.monitor is not None:   # 与健康监测同一开关：测试关掉监测时也不在后台联网检测
            self._guard("protocol detection", self._detect_protocols)
