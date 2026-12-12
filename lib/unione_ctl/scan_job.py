"""扫描后台任务：在线程里跑 ``scanner.scan``，把扫描事件存进内存日志，供页面轮询读取。

扫描改为后台任务 + 事件日志；POST 启动，GET 按偏移取增量。
命令行 ``unione scan`` 与启动首次扫描仍直接调用同步的 ``scanner.scan``，不经过本模块。

同一时刻只允许一个任务（本进程内再次启动返回 busy -> 409；别的进程占着扫描锁时任务以 busy 结束）。
事件在写入前统一用 :func:`unione_core.redact.redact` 脱敏；日志只保留最近一次任务，最多 :data:`MAX_EVENTS` 条。
"""

from __future__ import annotations

from unione_core import i18n
from unione_core.i18n import t

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from unione_core import scanner, store
from unione_core.redact import redact

LOGGER = logging.getLogger("unione.ctl.scan")
MAX_EVENTS = 2000   # 单次任务最多保留的事件条数，超出的丢弃（并追加一条提示）
_TEXT_FIELDS = ("path", "name", "provider", "text")


class ScanJob:
    """扫描任务与事件日志的持有者（挂在 ``app.state.scan_job``）。

    Attributes:
        home: 数据目录。
        on_saved: 扫描提交成功后的回调（用来触发网关对账），在任务线程里调用。
    """

    def __init__(self, home: Path, on_saved: Callable[[], object] | None = None,
                 on_retest: Callable[[list[str]], object] | None = None) -> None:
        """
        Args:
            home: 数据目录。
            on_saved: 扫描提交后触发对账的回调。
            on_retest: 扫描提交后，把“本次没扫到的旧大模型 id”交给它去后台复测
                （控制服务里是 ``HealthMonitor.probe_models``，立即返回、不等探测结果）。
        """
        self.home = home
        self.on_saved = on_saved
        self.on_retest = on_retest
        self._lock = threading.Lock()
        self._job = ""            # 最近一次任务 id（空表示还没跑过）
        self._state = "idle"      # idle | running | done | failed
        self._events: list[dict] = []
        self._summary: dict | None = None   # 完成后的统计 {dirs, files, providers, models}
        self._error: dict | None = None     # 失败原因 {code, message}
        self._started = 0.0

    # ------------------------------------------------------------------ 启动
    def running(self) -> bool:
        """是否有扫描任务正在进行（供概览/菜单栏闪烁等读取）。"""
        with self._lock:
            return self._state == "running"

    def start(self, expected_revision: int | None = None) -> str:
        """启动一次后台扫描（全部已勾选启用的路径）。

        Args:
            expected_revision: 乐观锁，原样传给 ``scanner.scan``（不符时任务以 conflict 失败）。

        Returns:
            新任务 id。

        Raises:
            scanner.ScanError: ``busy``，本进程已有任务在运行；``no_paths``，没有启用的扫描路径。
        """
        if scanner.count_enabled_sources(self.home) == 0:
            raise scanner.ScanError("no_paths", t("没有启用的扫描路径"))
        with self._lock:
            if self._state == "running":
                raise scanner.ScanError("busy", t("另一个扫描正在进行"))
            self._job = uuid.uuid4().hex[:12]
            self._state, self._events, self._summary, self._error = "running", [], None, None
            self._started = time.time()
            job = self._job
        threading.Thread(target=self._run, args=(job, expected_revision, i18n.current()), name="unione-ctl-scan", daemon=True).start()
        return job

    # ------------------------------------------------------------------ 线程体
    def _push(self, job: str, event: dict) -> None:
        """追加一条脱敏后的事件（任务已被取代或超出上限时丢弃）。"""
        clean = {k: (redact(v, limit=300) if k in _TEXT_FIELDS and isinstance(v, str) else v) for k, v in event.items()}
        with self._lock:
            if job != self._job:
                return
            if len(self._events) == MAX_EVENTS:
                self._events.append({"kind": "note", "path": "", "text": t("事件过多，后续明细已省略")})
            elif len(self._events) < MAX_EVENTS:
                self._events.append(clean)

    def _run(self, job: str, expected_revision: int | None, lang: str | None = None) -> None:
        """线程体：扫描 -> 记统计/错误 -> 触发对账；任何异常都转成失败状态，不外抛。

        ``lang`` 是启动任务那次请求的语言：整个线程在该语言下渲染事件与错误文案（事件存的是已渲染文本）。
        """
        with i18n.use(lang):
            self._run_inner(job, expected_revision)

    def _run_inner(self, job: str, expected_revision: int | None) -> None:
        summary, error, retest = None, None, []
        try:
            report = scanner.scan(None, home=self.home, expected_revision=expected_revision,
                                  on_event=lambda e: self._push(job, e))
            summary, retest = dict(report.stats), list(report.retest)
        except scanner.ScanError as exc:
            error = {"code": exc.code, "message": redact(str(exc))}
        except store.ConflictError:
            error = {"code": "conflict", "message": t("配置已在别处更新，请刷新后重试")}
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("scan failed: %s", redact(exc))
            error = {"code": "failed", "message": t("扫描失败，配置未改动")}
        if summary is not None and self.on_saved is not None:
            try:
                self.on_saved()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("reconcile after scan failed: %s", redact(exc))
        if retest and self.on_retest is not None:   # 后台复测，不阻塞扫描结果
            try:
                self.on_retest(retest)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("re-test after scan failed: %s", redact(exc))
        with self._lock:
            if job != self._job:
                return
            self._summary, self._error = summary, error
            self._state = "done" if error is None else "failed"

    # ------------------------------------------------------------------ 查询
    def status(self, job: str | None = None, since: int = 0) -> dict:
        """读任务状态与自 ``since`` 起的新事件。

        Args:
            job: 页面上次见到的任务 id；与当前不同（新任务取代了旧任务）时从头返回。
            since: 已读事件条数（偏移）。

        Returns:
            ``{"job", "state", "events", "next", "summary", "error"}``；``next`` 是下次的 since。
        """
        with self._lock:
            start = since if (job == self._job and 0 <= since <= len(self._events)) else 0
            return {"job": self._job, "state": self._state, "events": list(self._events[start:]),
                    "next": len(self._events), "from": start,
                    "summary": dict(self._summary) if self._summary else None, "error": self._error}
