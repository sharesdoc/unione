"""最大输出“深度测量”后台任务：手动触发一次真实的长输出请求，用停止原因与实际输出 token 数确定模型的最大输出。

POST 启动立即返回 202，GET 轮询进度，POST 取消；与 :mod:`unione_ctl.test_job` 同一套路。

* 全局同一时刻只允许一个深度测量（再启动返回 busy）；单次最长 :data:`~unione_core.probe.MEASURE_SECONDS`（默认 2 小时），
  到时自动中止并判为“未测出”。
* 只对“最大输出为空且当前可用”的大模型开放；回填在配置事务里再次确认“仍为空”才写，**不覆盖手工值**。
* 请求协议与鉴权头和网关一致（:func:`unione_core.probe.build_measure_request`）；密钥只在内存里传给请求头，
  状态/日志里只有固定短语或遮蔽后的报错摘要。
* 取消：:meth:`MeasureJob.cancel` 立刻断开与上游的连接，不回填。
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

from unione_core import health, maxsrc, probe, store
from unione_core.redact import redact

LOGGER = logging.getLogger("unione.ctl.measure")


class MeasureRefused(Exception):
    """不满足开始条件（模型不存在/已有最大输出/不可用/无密钥）；``str(exc)`` 为给用户看的中文原因。"""


class MeasureBusy(Exception):
    """已有深度测量在进行。"""


class MeasureJob:
    """深度测量任务的持有者（挂在 ``app.state.measure_job``）。

    Attributes:
        home: 数据目录。
        on_saved: 最大输出写入后触发对账的回调。
    """

    def __init__(self, home: Path, on_saved: Callable[[], object] | None = None, *,
                 runner=probe.measure_max_output, max_seconds: float = probe.MEASURE_SECONDS) -> None:
        """
        Args:
            home: 数据目录。
            on_saved: 回填后触发网关对账的回调。
            runner: 测量函数，签名同 :func:`unione_core.probe.measure_max_output`（测试可替换）。
            max_seconds: 单次时长上限（秒）；测试可调小。
        """
        self.home, self.on_saved, self._runner, self._max = home, on_saved, runner, max_seconds
        self._lock = threading.Lock()
        self._state: dict = {"state": "idle"}
        self._handle: probe.MeasureHandle | None = None

    # ------------------------------------------------------------------ 启动
    def start(self, model_id: str) -> dict:
        """启动一次深度测量。

        Args:
            model_id: 大模型 id。

        Returns:
            初始状态（同 :meth:`status`）。

        Raises:
            MeasureRefused: 模型不存在、最大输出已有值（含手工值）、当前不可用或供应商没有密钥。
            MeasureBusy: 已有深度测量在进行。
        """
        config, secret_doc = store._read_pair(self.home)
        model = next((m for m in config["models"] if m["id"] == model_id), None)
        if model is None:
            raise MeasureRefused(t("大模型不存在"))
        if (model.get("params") or {}).get("max_output_tokens") is not None:
            raise MeasureRefused(t("最大输出已有值，无需测量（也不会覆盖已有值）"))
        if (health.read(self.home).get("models", {}).get(model_id) or {}).get("state") != health.AVAILABLE:
            raise MeasureRefused(t("该模型当前不可用，请先点“测试”确认可用"))
        provider = next(p for p in config["providers"] if p["id"] == model["provider_id"])
        entry = (secret_doc.get("providers") or {}).get(provider["id"])
        if not isinstance(entry, dict) or "api_key" not in entry:
            raise MeasureRefused(t("该供应商没有保存密钥"))
        protocol = provider["protocol"]   # 与“测试”探测、网关同一协议与地址（供应商级）
        with self._lock:
            if self._state.get("state") == "running":
                raise MeasureBusy(t("已有深度测量在进行"))
            handle = probe.MeasureHandle()
            job = uuid.uuid4().hex[:12]
            self._handle = handle
            self._state = {"state": "running", "job": job, "model_id": model_id, "model_name": model["name"],
                           "started": time.time(), "protocol": protocol}
        threading.Thread(target=self._run, args=(job, model, provider, protocol, entry["api_key"], handle, i18n.current()),
                         name="unione-ctl-measure", daemon=True).start()
        return self.status()

    # ------------------------------------------------------------------ 线程体
    def _run(self, job: str, model: dict, provider: dict, protocol: str, api_key: str, handle: probe.MeasureHandle,
             lang: str | None = None) -> None:
        """线程体：计时器到点即中止；跑完判定、回填、记结果。任何异常都不外抛。

        ``lang`` 是启动测量那次请求的语言；结果文案（``message``）在该语言下渲染后存入状态。
        """
        with i18n.use(lang):
            self._run_inner(job, model, provider, protocol, api_key, handle)

    def _run_inner(self, job: str, model: dict, provider: dict, protocol: str, api_key: str, handle: probe.MeasureHandle) -> None:
        timer = threading.Timer(self._max, handle.abort, args=("timeout",))
        timer.daemon = True
        timer.start()
        try:
            result = self._runner(protocol, provider["base_url"], model["name"], api_key, handle,
                                  auth_style=provider.get("auth_style"))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("measure of %s failed: %s", model["id"], redact(exc))
            result = probe.MeasureResult("error", None, None, t("测量异常中断"))
        finally:
            timer.cancel()
        filled, message = False, result.message
        if result.outcome == "filled" and result.max_output:
            try:
                filled = self._write(model["id"], result.max_output)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("measure cannot save max output: %s", redact(exc))
            if not filled:
                message = t("最大输出已被手工填写，未覆盖")
        if filled:
            self._notify()
        with self._lock:
            if self._state.get("job") == job:
                self._state.update({"state": "done", "outcome": result.outcome, "message": message,
                                    "value": result.max_output if filled else None, "filled": filled,
                                    "tokens": result.output_tokens if result.output_tokens is not None else handle.tokens,
                                    "estimated": False if result.output_tokens is not None else handle.estimated,
                                    "finished": time.time()})
                self._handle = None

    def _write(self, model_id: str, value: int) -> bool:
        """在配置事务里回填：仅当最大输出仍为空才写（手工值永不覆盖）。返回是否写入。"""
        written = {"ok": False}

        def mutate(config: dict) -> None:
            written["ok"] = False
            for model in config["models"]:
                if model["id"] == model_id and model["params"].get("max_output_tokens") is None:
                    model["params"]["max_output_tokens"] = value
                    written["ok"] = True

        store.update(mutate, home=self.home)
        if written["ok"]:   # 记录来源为深度测量
            maxsrc.record(self.home, model_id, "measure", value)
        return written["ok"]

    def _notify(self) -> None:
        """触发一次对账；失败只记日志。"""
        if self.on_saved is None:
            return
        try:
            self.on_saved()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reconcile after measure failed: %s", redact(exc))

    # ------------------------------------------------------------------ 取消 / 查询
    def cancel(self) -> bool:
        """取消进行中的测量：立刻断开上游连接，不回填。没有进行中的测量返回 ``False``。"""
        with self._lock:
            handle = self._handle if self._state.get("state") == "running" else None
        if handle is None:
            return False
        handle.abort("cancel")
        return True

    def status(self) -> dict:
        """当前/最近一次测量的状态（页面每秒轮询；不含密钥）。

        Returns:
            ``{"state": "idle"}``；或 ``{"state": "running"|"done", "job", "model_id", "model_name", "elapsed"(秒),
            "tokens"(已输出，estimated 为真时是估算), "estimated", "max_seconds"}``；
            done 另有 ``outcome``（filled/not_measured/cancelled/error）、``message``、``value``、``filled``。
        """
        with self._lock:
            st = dict(self._state)
            handle = self._handle
        if st.get("state") == "idle":
            return st
        end = st.pop("finished", None) or time.time()
        out = {k: v for k, v in st.items() if k not in ("started", "protocol")}
        out["elapsed"] = int(max(0, end - st["started"]))
        out["max_seconds"] = int(self._max)
        if st["state"] == "running" and handle is not None:
            out["tokens"], out["estimated"] = handle.tokens, handle.estimated
        return out
