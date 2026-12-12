"""手动“测试”后台任务：对指定大模型各发一次探测，结果写入可用状态，并按需校准“最大输出 Token 数”。

对应模型行/供应商卡片的“测试”按钮；POST 启动立即返回，GET 轮询进度。

做法（与扫描任务 :mod:`unione_ctl.scan_job` 同一套路：线程里跑、状态存内存、页面轮询）：

* 每个大模型一个守护线程，全局最多 :data:`~unione_core.probe.PROBE_CONCURRENCY`（4）个同时在探测，
  与健康监测器的并发度一致；同一大模型正在测试时再点返回 busy。
* 探测用 :func:`unione_core.probe.probe`（与监测器完全相同的最小请求，30 秒超时；前端不会被拖住，因为这里是后台任务）。
  结果以 ``source="test"`` 写入 ``health.json``（同一份可用状态，概览、路由页、菜单栏、网关同步都读它）：
  通过 -> 可用并清零复查计数；失败 -> 不可用。已不可用的模型再次测试失败不增加 ``probe_streak``
  （递增复查规则只由后台复查推动），但会刷新 ``last_probe_at``，后台复查的计时从此刻重新开始。
* 通过的模型若 ``params.max_output_tokens`` 为空：先看上游 /models 元数据（同一供应商一次测试只拉一次列表），
  拿不到再用 :func:`unione_core.probe.calibrate` 发超大 max_tokens 请求解析上限，仍拿不到（上游截断不报错或报错认不出）
  再按模型名查 LiteLLM 自带参数表（:func:`unione_core.probe.litellm_max_output`）。
  校准报错若是“exceed context limit: a + b > N”，N 是上下文上限：只在 ``params.context_tokens`` 为空时回填上下文。
  回填在配置事务里再次确认“仍为空”才写（手工填写的值永远不被覆盖），解析不出则保持为空。
* 探测、列举、校准都只用与网关相同的那一种鉴权头（``provider.auth_style``）。
* 密钥只在内存里传给探测函数的请求头；状态里除固定短语外只多一条遮蔽后的报错摘要 ``detail``，不含密钥或上游原文。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from unione_core import autodisable, health, maxsrc, probe, store
from unione_core.redact import redact, summarize_error

from . import ops

LOGGER = logging.getLogger("unione.ctl.test")
MAX_FINISHED = 20   # 最近完成的任务摘要最多保留几条
# 工作线程池上限：原先每个模型一个线程，300 模型的供应商一次起 300 线程并
# 排队争抢 4 个探测名额；改为固定 8 个工作线程（探测本身仍受 PROBE_CONCURRENCY=4 的名额限制）。
TEST_WORKERS = 8
# 校准（发 10,000,000 的超大 max_tokens）得不到上限时，记下该模型此刻，
# 这段时间内不再重发；上游接受超大值或报错不可解析时，重发只会白烧一次请求并可能触发限流。
CALIBRATE_RETRY_SECONDS = 24 * 3600


class TestJob:
    """测试任务的持有者（挂在 ``app.state.test_job``）。

    Attributes:
        home: 数据目录。
        on_saved: 健康状态或配置有变化后的回调（用来触发网关对账），在任务线程里调用。
    """

    __test__ = False   # 名字以 Test 开头，告诉 pytest 这不是测试类

    def __init__(self, home: Path, on_saved: Callable[[], object] | None = None, *,
                 prober=probe.probe, lister=probe.list_models, calibrator=probe.calibrate) -> None:
        """
        Args:
            home: 数据目录。
            on_saved: 有变化后触发对账的回调。
            prober: 探测函数，签名同 :func:`unione_core.probe.probe`（测试可替换）。
            lister: 列举上游模型函数，签名同 :func:`unione_core.probe.list_models`（测试可替换）。
            calibrator: 校准函数，签名同 :func:`unione_core.probe.calibrate`（返回 :class:`~unione_core.probe.Calibration`；
                旧签名返回整数的替身也接受，视为只有最大输出）（测试可替换）。
        """
        self.home = home
        self.on_saved = on_saved
        self._prober, self._lister, self._calibrator = prober, lister, calibrator
        self._slots = threading.BoundedSemaphore(probe.PROBE_CONCURRENCY)
        self._lock = threading.Lock()
        # (模型 id, 协议, 地址, 模型名) -> 上次校准失败的 time.time()；换协议/地址/模型名即视为用户改过，自动重试。
        # 仅存内存：进程重启后最多每模型多发一次。
        self._uncalibratable: dict[tuple, float] = {}
        self._running: dict[str, dict] = {}    # job id -> {"provider_id", "model_ids"(尚未测完的), "ok", "failed", "filled"}
        self._busy: dict[str, str] = {}        # model id -> job id
        self._finished: dict[str, dict] = {}   # job id -> 摘要 {"provider_id", "ok", "failed", "filled"}（保留最近若干条）

    # ------------------------------------------------------------------ 启动
    def start(self, provider_id: str, model_ids: list[str]) -> tuple[str, list[str], list[str]]:
        """启动一次测试：对 ``model_ids`` 中当前没有在测的大模型各探测一次。

        Args:
            provider_id: 这些大模型所属的供应商 id。
            model_ids: 要测的大模型 id（调用方已校验存在且都属于该供应商）。

        Returns:
            ``(任务 id, 实际开始测试的 id, 因已在测试而跳过的 id)``；全部都在测时任务 id 为空串、开始列表为空。
        """
        with self._lock:
            skipped = [m for m in model_ids if m in self._busy]
            todo = [m for m in model_ids if m not in self._busy]
            if not todo:
                return "", [], skipped
            job = uuid.uuid4().hex[:12]
            for model_id in todo:
                self._busy[model_id] = job
            self._running[job] = {"provider_id": provider_id, "model_ids": list(todo), "ok": 0, "failed": 0, "filled": 0}
        threading.Thread(target=self._run, args=(job, provider_id, todo), name="unione-ctl-test", daemon=True).start()
        return job, todo, skipped

    # ------------------------------------------------------------------ 线程体
    def _targets(self, provider_id: str, model_ids: list[str]) -> tuple[dict | None, dict[str, tuple]]:
        """读配置与密钥，生成 ``(供应商信息, {模型 id: (协议, 地址, 模型名, 密钥, 最大输出是否为空, 鉴权写法, 上下文是否为空, 供应商名, 鉴权是否已确认)})``。

        供应商不存在或没有密钥时对应项缺失（调用方按“鉴权失败”处理）。密钥只存在于返回值的元组里。
        """
        config, secret_doc = store._read_pair(self.home)
        provider = next((p for p in config.get("providers", []) if p["id"] == provider_id), None)
        jobs: dict[str, tuple] = {}
        if provider is not None:
            entry = secret_doc.get("providers", {}).get(provider_id)
            for model in config.get("models", []):
                if model["id"] in model_ids and model["provider_id"] == provider_id and isinstance(entry, dict) and "api_key" in entry:
                    empty = (model.get("params") or {}).get("max_output_tokens") is None
                    ctx_empty = (model.get("params") or {}).get("context_tokens") is None
                    jobs[model["id"]] = (provider["protocol"], provider["base_url"], model["name"], entry["api_key"], empty,
                                         provider.get("auth_style"), ctx_empty, provider.get("name", ""),
                                         provider.get("auth_verified", True))
        return provider, jobs

    def _run(self, job: str, provider_id: str, model_ids: list[str]) -> None:
        """线程体：为每个大模型起一个工作线程，等全部结束后统一回填最大输出、触发对账、记摘要。任何异常都不外抛。"""
        fills: dict[str, int] = {}
        try:
            _provider, jobs = self._targets(provider_id, model_ids)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("test job cannot read config: %s", redact(exc))
            jobs = {}
        meta = _LazyMeta(self._lister, self._slots)
        # 固定大小线程池，不再每模型一线程。
        with ThreadPoolExecutor(max_workers=TEST_WORKERS, thread_name_prefix="unione-test") as pool:
            for model_id in model_ids:
                pool.submit(self._test_one, job, model_id, jobs.get(model_id), meta, fills)
        try:   # 点“测试”时顺带重新检测该供应商的 Anthropic / OpenAI 两种协议（探测函数与测试共用，可替换）
            # 只对本次测过的模型重新检测它们各自的协议
            ops.detect_and_store(self.home, provider_id, prober=self._prober, model_ids=list(model_ids))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("test job cannot detect protocols: %s", redact(exc))
        filled = 0
        try:
            filled = self._write_fills(fills, meta.context_fills, meta.sources)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("test job cannot save max output: %s", redact(exc))
        self._notify()
        with self._lock:
            entry = self._running.pop(job, None) or {}
            for model_id in model_ids:
                if self._busy.get(model_id) == job:
                    del self._busy[model_id]
            self._finished[job] = {"provider_id": provider_id, "ok": entry.get("ok", 0),
                                   "failed": entry.get("failed", 0), "filled": filled}
            while len(self._finished) > MAX_FINISHED:
                del self._finished[next(iter(self._finished))]

    def _test_one(self, job: str, model_id: str, target: tuple | None, meta: "_LazyMeta", fills: dict[str, int]) -> None:
        """测一个大模型：探测 -> 写可用状态 -> 通过且最大输出为空时取元数据/校准。从不抛异常。"""
        ok = False
        cause = None   # 本次失败是否“确定作废”（auth / model_missing）；缺密钥这类本地缺失不算
        try:
            if target is None:   # 供应商或密钥缺失：按鉴权失败记
                result = probe.ProbeResult(False, "auth", None, 0)
                sent = done = health.iso(time.time())
            else:
                protocol, base_url, name, api_key, empty, *rest = target   # 后两项（鉴权写法、上下文是否为空）可缺省
                auth_style = rest[0] if rest else None
                ctx_empty = bool(rest[1]) if len(rest) > 1 else False
                vendor = rest[2] if len(rest) > 2 else ""   # 联网查询的厂商提示
                verified = rest[3] if len(rest) > 3 else True   # 鉴权方式是否已确认
                with self._slots:
                    sent = health.iso(time.time())
                    try:
                        result = probe.call_prober(self._prober, (protocol, base_url, name, api_key, auth_style),
                                                   probe.PROBE_TIMEOUT_SECONDS)
                    except Exception as exc:  # noqa: BLE001 - 探测函数异常按失败处理
                        LOGGER.warning("test of %s failed unexpectedly: %s", model_id, type(exc).__name__)
                        result = probe.ProbeResult(False, "unknown", None, 0)
                    if not result.ok:   # 鉴权方式未确认时，401/403 要换另一种鉴权头复测才算认证失败
                        cause = autodisable.judge(self._prober, (protocol, base_url, name, api_key, auth_style, verified),
                                                  result, probe.PROBE_TIMEOUT_SECONDS)
                    done = health.iso(time.time())
            ok = bool(result.ok)
            self._write_health(model_id, result, sent, done, cause)
            if ok and target is not None and empty:   # 只在最大输出为空时才校准；上下文只是校准的副产品
                source = "upstream"   # 记录数值来源（上游元数据/报错、LiteLLM 表、公开资料）
                value = meta.lookup(protocol, base_url, api_key, name, auth_style)
                if value is None:
                    key = (model_id, protocol, base_url, name)
                    with self._lock:
                        failed_at = self._uncalibratable.get(key)
                    if failed_at is None or time.time() - failed_at >= CALIBRATE_RETRY_SECONDS:
                        with self._slots:
                            got = _as_calibration(self._calibrator(protocol, base_url, name, api_key,
                                                                   probe.PROBE_TIMEOUT_SECONDS, **_style_kwargs(auth_style)))
                        value = got.max_output
                        if ctx_empty and isinstance(got.context, int) and got.context >= 1:
                            meta.context_fills[model_id] = got.context   #
                        with self._lock:
                            if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                                self._uncalibratable.pop(key, None)
                            else:
                                self._uncalibratable[key] = time.time()
                if value is None:
                    value = probe.litellm_max_output(name)   # 校准拿不到时查 LiteLLM 参数表
                    source = "litellm"
                if value is None:   # 第三层，联网查公开模型资料（失败/不唯一静默跳过）
                    found = probe.lookup_online(name, vendor, self.home)
                    if found:
                        value, source = found
                if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                    fills[model_id] = value
                    meta.sources[model_id] = source
            if ok and target is not None and ctx_empty and model_id not in meta.context_fills:
                # 上下文仍为空：先查 LiteLLM 参数表，再查公开目录（复用同一份缓存）；上游元数据/校准报错已得到的优先
                context = probe.litellm_context(name)
                if context is None:
                    found_ctx = probe.lookup_online_context(name, vendor, self.home)
                    context = found_ctx[0] if found_ctx else None
                if isinstance(context, int) and not isinstance(context, bool) and context >= 1:
                    meta.context_fills[model_id] = context
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("test of %s failed: %s", model_id, redact(exc))
        with self._lock:
            entry = self._running.get(job)
            if entry is not None:
                entry["ok" if ok else "failed"] += 1   # 大模型保持“测试中”直到整个任务收尾（回填/对账完成）

    def _write_health(self, model_id: str, result: probe.ProbeResult, sent: str, done: str, cause: str | None = None) -> None:
        """把一次测试结果并入 ``health.json``（模型已被删除则丢弃）。

        ``cause`` 为 :func:`unione_core.autodisable.judge` 的结论；写入后按连续次数决定是否自动停用。
        """
        if model_id not in {m["id"] for m in store.read(self.home)["models"]}:
            return
        state = health.AVAILABLE if result.ok else health.UNAVAILABLE
        kind = None if result.ok else health.reason_kind_of(result.err_kind)
        stamp = health.iso(time.time())
        # 报错摘要按全部已知密钥再遮一次后入库；带上事件用的“供应商 / 模型”名。
        detail = summarize_error(result.detail, health.known_secrets(self.home)) if not result.ok else ""
        config = store.read(self.home)
        names = {p["id"]: p.get("name", "") for p in config["providers"]}
        model = next((m for m in config["models"] if m["id"] == model_id), None)
        label = (names.get(model["provider_id"], ""), model["name"]) if model else None
        doc = health.update(lambda doc: health.observe(doc, model_id, state, observed_at=done, source="test",
                                                       reason_kind=kind, probe_at=sent, now=stamp,
                                                       detail=detail, label=label, dead=cause), self.home)
        if cause:
            autodisable.check(self.home, model_id, doc["models"].get(model_id))

    def _write_fills(self, fills: dict[str, int], contexts: dict[str, int] | None = None,
                     sources: dict[str, str] | None = None) -> int:
        """在配置事务里回填最大输出：只写当前仍为空的模型（手工值不覆盖）。

        ``sources``（模型 id -> 来源键）只对实际写入的模型记录到 ``run/max_output_source.json``。

        Returns:
            实际写入的模型数。
        """
        contexts = contexts or {}
        if not fills and not contexts:
            return 0
        written = {"n": 0, "ids": []}

        def mutate(config: dict) -> None:
            written["n"] = 0
            written["ids"] = []
            for model in config["models"]:
                value = fills.get(model["id"])
                if value is not None and model["params"].get("max_output_tokens") is None:
                    model["params"]["max_output_tokens"] = value
                    written["n"] += 1
                    written["ids"].append(model["id"])
                known = contexts.get(model["id"])   # 上下文只在仍为空时回填
                if known is not None and model["params"].get("context_tokens") is None:
                    model["params"]["context_tokens"] = known

        store.update(mutate, home=self.home)
        for model_id in written["ids"]:
            if sources and sources.get(model_id):
                maxsrc.record(self.home, model_id, sources[model_id], fills[model_id])
        return written["n"]

    def _notify(self) -> None:
        """触发一次对账（可用状态/最大输出变化要同步到网关）。回调失败只记日志。"""
        if self.on_saved is None:
            return
        try:
            self.on_saved()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reconcile after test failed: %s", redact(exc))

    # ------------------------------------------------------------------ 查询
    def status(self) -> dict:
        """当前进行中的测试与最近完成的任务摘要（页面轮询用）。

        Returns:
            ``{"running": [{"job", "provider_id", "model_ids"}], "finished": {job: {provider_id, ok, failed, filled}}}``；
            ``model_ids`` 是该任务内“测试中”的大模型（任务收尾后才移出）；摘要不含密钥与上游正文。
        """
        with self._lock:
            running = [{"job": job, "provider_id": e["provider_id"], "model_ids": list(e["model_ids"])}
                       for job, e in self._running.items()]
            return {"running": running, "finished": {k: dict(v) for k, v in self._finished.items()}}


def _style_kwargs(auth_style: str | None) -> dict:
    """鉴权写法不是默认值时才作为关键字参数传给列举/校准函数（旧签名的测试替身不受影响）。"""
    return {"auth_style": auth_style} if auth_style and auth_style != probe.DEFAULT_AUTH_STYLE else {}


def _as_calibration(value: object) -> probe.Calibration:
    """校准函数的返回值规整为 :class:`~unione_core.probe.Calibration`（旧签名返回整数/None 的替身视为只有最大输出）。"""
    if isinstance(value, probe.Calibration):
        return value
    return probe.Calibration(value if isinstance(value, int) and not isinstance(value, bool) else None, None)


class _LazyMeta:
    """同一供应商一次测试最多拉一次上游 /models，按需返回某模型的最大输出元数据（线程安全）。"""

    def __init__(self, lister, slots: threading.BoundedSemaphore) -> None:
        self._lister, self._slots = lister, slots
        self._lock = threading.Lock()
        self._table: dict[str, int | None] | None = None
        self.sources: dict[str, str] = {}   # 模型 id -> 最大输出来源键
        self.context_fills: dict[str, int] = {}   # 校准顺带得出的上下文上限（模型 id -> 值）

    def lookup(self, protocol: str, base_url: str, api_key: str, name: str, auth_style: str | None = None) -> int | None:
        """返回上游 /models 给出的该模型最大输出；没有、拉取失败均为 ``None``。"""
        with self._lock:
            if self._table is None:
                self._table = {}
                try:
                    with self._slots:
                        listing = self._lister(protocol, base_url, api_key, probe.PROBE_TIMEOUT_SECONDS,
                                               **_style_kwargs(auth_style))
                    self._table = {m["name"]: m.get("max_output_tokens") for m in listing.models}
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("test cannot list upstream models: %s", type(exc).__name__)
            return self._table.get(name)
