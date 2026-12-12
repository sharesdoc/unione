"""Health monitor loop (M13): request-log failures + probes -> ``health.json`` -> reconcile.

The control service owns one :class:`HealthMonitor` and calls::

    monitor = HealthMonitor(home)       # nothing runs yet
    monitor.start()                     # background daemon thread, returns at once
    ...
    monitor.stop()                      # ask it to end, join briefly; safe to call twice

``tick()`` runs every duty that is due *once* and returns; it is what the thread calls
about every 0.1 s and what tests call with a fake clock. ``wait_idle()`` waits for
probes/reconcile started by earlier ticks.

Duties and their constants (配置项, all keyword arguments of the constructor):

=========================  ==========  ==================================================
duty                       interval    what it does
=========================  ==========  ==================================================
heartbeat                  5 s         write ``monitor_alive_at`` (no ``hrev`` change)
read request logs          1 s         failed-attempt rows -> unavailable, success -> available
due probes                 5 s check   every ``unavailable`` model whose last probe is
                                       >= min(10 s x (probe_streak+1), 600 s) old gets one
                                       probe (10, 20, 30 ... s, capped at 600 s); a failed
                                       re-check adds 1 to ``probe_streak``; success ->
                                       available and the streak is cleared
start-up probe             once        load persisted state (kept as is), then probe every
                                       model of an enabled provider (pending ones included)
reconcile                  500 ms      debounce after an ``hrev`` change, then ``sync.reconcile``
=========================  ==========  ==================================================

Sources of truth for a state change :

* a ``terminal=false`` row with ``ok=false`` whose ``err_kind`` marks (``health.classify``)
  -> ``unavailable``; ``context_length``/``bad_request``/``client_abort``/``unknown`` are ignored;
* a ``terminal=true`` row with ``ok=true`` and a ``model_id`` -> ``available`` (this is how a
  service whose members are all unavailable recovers on its first real success);
* terminal failure rows have no model and are ignored; rows of unknown/deleted models too;
* a probe: success -> ``available``; any failure -> ``unavailable`` (reason from its ``err_kind``).

The observation time of a row is ``ts + ms`` (when the outcome was known), of a probe the
time its answer arrived; ``health.observe`` keeps the newer one. Probes run on daemon
threads (at most 4 at once) so a slow upstream never delays heartbeat or log reading.
Every duty swallows its own errors (logged without secrets) and is retried next round.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from typing import Callable

from . import autodisable, health, store
from .logtail import LogTail
from .probe import PROBE_CONCURRENCY, PROBE_TIMEOUT_SECONDS, ProbeResult, call_prober, probe
from .redact import redact, summarize_error

LOGGER = logging.getLogger("unione.monitor")

LOG_INTERVAL = 1.0          # read request logs every second
# 到期检查粒度 5 秒；复查间隔 min(10 秒 x (probe_streak+1), 600 秒)
DUE_INTERVAL = 5.0          # look for due probes every 5 seconds
PROBE_STEP = 10.0           # re-check gap grows by 10 s per failed re-check: 10, 20, 30 ...
PROBE_CAP = 600.0           # ... and stays at 600 s (10 minutes) from the 60th re-check on
DEBOUNCE = 0.5              # reconcile 500 ms after the last hrev change
HEARTBEAT_INTERVAL = 5.0    # monitor_alive_at refresh
LOOP_SLEEP = 0.1            # granularity of the background loop
RETRY_DELAY = 5.0           # wait before a failed or busy reconcile is tried again


class HealthMonitor:
    """Background health monitor with a ``start`` / ``stop`` / ``tick`` interface."""

    def __init__(self, home: str | os.PathLike[str] | None = None, *,
                 reconcile: Callable[[], object] | None = None,
                 prober: Callable[..., ProbeResult] = probe,
                 clock: Callable[[], float] = time.time,
                 log_dir: str | os.PathLike[str] | None = None,
                 log_interval: float = LOG_INTERVAL, due_interval: float = DUE_INTERVAL,
                 probe_step: float = PROBE_STEP, probe_cap: float = PROBE_CAP,
                 probe_timeout: float = PROBE_TIMEOUT_SECONDS,
                 concurrency: int = PROBE_CONCURRENCY, debounce: float = DEBOUNCE,
                 heartbeat_interval: float = HEARTBEAT_INTERVAL, loop_sleep: float = LOOP_SLEEP) -> None:
        """Create a stopped monitor.

        Args:
            home: UniOne data root.
            reconcile: Called (on its own thread) after an ``hrev`` change, 500 ms debounced.
                Default: ``sync.reconcile(home, force=False)``. A result dict with
                ``busy=True`` re-arms the trigger.
            prober: ``prober(protocol, base_url, model_name, api_key, timeout) -> ProbeResult``;
                replaced in tests.
            clock: Epoch seconds source (tests move it by hand).
            log_dir: Request-log directory (default ``<home>/gateway/logs``).
            probe_step, probe_cap: Re-check gap = ``min(probe_step * (probe_streak + 1), probe_cap)``.
            log_interval, due_interval, probe_timeout, concurrency, debounce,
            heartbeat_interval: The constants of ; shorten them only for tests.
            loop_sleep: Pause between ticks of the background thread.
        """
        self.home = store.home_path(home)
        self._reconcile = reconcile or self._default_reconcile
        self._prober = prober
        self._clock = clock
        self._tail = LogTail(self.home, log_dir)
        self._log_interval, self._due_interval = log_interval, due_interval
        self._probe_step, self._probe_cap, self._probe_timeout = probe_step, probe_cap, probe_timeout
        self._debounce, self._heartbeat_interval, self._loop_sleep = debounce, heartbeat_interval, loop_sleep
        self._slots = threading.BoundedSemaphore(max(1, concurrency))
        self._tick_lock = threading.Lock()
        self._state_lock = threading.Lock()      # guards the fields below
        self._begun = False
        self._next_log = self._next_due = self._next_beat = 0.0
        self._inflight: set[str] = set()         # model ids being probed
        self._startup_left = 0                   # start-up probes not finished yet
        self._seen_hrev = 0
        self._dirty = False
        self._last_change = 0.0
        self._reconciling = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        """Start the background loop (idempotent). The first tick does the start-up work."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="unione-health-monitor", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the loop to end and wait up to ``timeout`` seconds for it (idempotent).

        Probes already in flight finish on their own daemon threads but their results are
        no longer written. The heartbeat is not cleared: it simply goes stale, which is
        what ``unione status`` reads as "监测未运行".
        """
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    @property
    def running(self) -> bool:
        """Whether the background thread is alive."""
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def _run(self) -> None:
        """Thread body: tick until stopped; an unexpected error never ends the loop."""
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the monitor must outlive any single failure
                LOGGER.warning("monitor tick failed: %s", redact(exc))
            self._stop.wait(self._loop_sleep)

    # ---- one pass -------------------------------------------------------------
    def tick(self) -> dict:
        """Run every duty that is due now, once, without waiting for probes.

        The first call performs the start-up work (heartbeat, then probing every model).

        Returns:
            ``{"heartbeat": bool, "rows": int, "probes": [model_id...], "reconcile": bool}``
            describing what this pass did (for tests and diagnostics).
        """
        with self._tick_lock:
            summary = {"heartbeat": False, "rows": 0, "probes": [], "reconcile": False}
            now = self._clock()
            if not self._begun:
                self._begin(now, summary)
            if now >= self._next_beat:
                summary["heartbeat"] = self._guard("heartbeat", self._heartbeat, now)
                self._next_beat = now + self._heartbeat_interval
            if now >= self._next_log:
                summary["rows"] = self._guard("read logs", self._read_logs, now) or 0
                self._next_log = now + self._log_interval
            if now >= self._next_due:
                summary["probes"] += self._guard("due probes", self._submit_due, now) or []
                self._next_due = now + self._due_interval
            summary["reconcile"] = self._debounced_reconcile(now)
            return summary

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Wait until no probe or reconcile started by earlier ticks is still running.

        Returns:
            ``True`` when idle, ``False`` on timeout.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._state_lock:
                if not self._inflight and not self._reconciling:
                    return True
            time.sleep(0.01)
        return False

    @staticmethod
    def _guard(name: str, func: Callable, *args):
        """Run one duty; log (secret-free) and return ``None`` when it fails."""
        try:
            return func(*args)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("health monitor %s failed: %s", name, redact(exc))
            return None

    # ---- start-up -------------------------------------------------------------
    def _begin(self, now: float, summary: dict) -> None:
        """Start-up: keep the persisted states, write the first heartbeat, probe everything.

        The persisted ``unavailable`` entries are untouched: they stay removed until a
        probe succeeds. A missing or damaged file simply means every model is unchecked;
        the first heartbeat write recreates it.
        """
        self._seen_hrev = health.read(self.home)["hrev"]
        summary["heartbeat"] = bool(self._guard("heartbeat", self._heartbeat, now))
        self._begun = True
        self._next_beat = now + self._heartbeat_interval
        self._probe_all(summary["probes"])

    def _probe_all(self, started: list[str]) -> None:
        """Probe every model of an enabled provider at once (start-up, or after the file was lost).

        Appends the probed ids to ``started``; ``last_probe_all_at`` is written when the last
        of these probes has answered.
        """
        targets = self._guard("targets", self._targets) or (None, {})
        jobs = targets[1]
        with self._state_lock:
            self._startup_left += len(jobs)
        if not jobs:
            self._guard("last_probe_all_at", self._finish_startup)
        for model_id in jobs:
            self._start_probe(model_id, jobs[model_id], startup=True)
            started.append(model_id)

    def _finish_startup(self) -> None:
        """Record ``last_probe_all_at`` once every start-up probe has answered."""
        stamp = health.iso(self._clock())
        self._note(health.update(lambda doc: doc.__setitem__("last_probe_all_at", stamp), self.home))

    # ---- duties ---------------------------------------------------------------
    def _heartbeat(self, now: float) -> bool:
        """Write ``monitor_alive_at`` (never changes ``hrev``).

        If ``health.json`` was deleted or ruined while the monitor runs, the write rebuilds it
        with every model "未检测" and every model is probed again straight away.
        """
        lost = self._begun and health.file_state(self.home) != "ok"
        stamp = health.iso(now)
        self._note(health.update(lambda doc: doc.__setitem__("monitor_alive_at", stamp), self.home))
        if lost:
            LOGGER.warning("health.json was lost; every model is probed again")
            self._probe_all([])
        return True

    def _targets(self) -> tuple[set[str], dict[str, tuple]]:
        """Return ``(all model ids, probe jobs)`` from the current configuration.

        Probe jobs cover every model of an *enabled* provider, confirmed or still pending
        (the scan creates pending ones and they are probed too). ``jobs`` maps
        ``model_id -> (protocol, base_url, model_name, api_key, auth_style, auth_verified)`` with the base address as saved
        (auth_style: 探测与网关用同一种鉴权头；auth_verified: 鉴权方式未确认时，401/403 要换另一种鉴权头复测才算认证失败).
        """
        config, secret_doc = store._read_pair(self.home)
        providers = {item["id"]: item for item in config.get("providers", [])}
        keys = secret_doc.get("providers", {})
        jobs: dict[str, tuple] = {}
        for model in config.get("models", []):
            provider = providers.get(model["provider_id"])
            if provider and provider.get("enabled") and provider["id"] in keys:
                jobs[model["id"]] = (provider["protocol"], provider["base_url"], model["name"],
                                     keys[provider["id"]]["api_key"], provider.get("auth_style"),
                                     provider.get("auth_verified", True))
        return {model["id"] for model in config.get("models", [])}, jobs

    def _labels(self) -> dict[str, tuple[str, str]]:
        """``{model_id: (供应商名, 大模型名)}``，写“变为不可用”事件用；读不到返回空。"""
        config, _ = store._read_pair(self.home)
        names = {item["id"]: item.get("name", "") for item in config.get("providers", [])}
        return {m["id"]: (names.get(m["provider_id"], ""), m["name"]) for m in config.get("models", [])}

    def _read_logs(self, now: float) -> int:
        """Read new request-log rows and fold them into ``health.json`` in one write.

        On any failure the cursor is not committed, so the same rows are read again.
        """
        try:
            rows = self._tail.read()
        except OSError as exc:
            LOGGER.warning("cannot read request logs: %s", type(exc).__name__)
            self._tail.discard()
            return 0
        if not rows:
            self._tail.commit()
            return 0
        try:
            known = self._targets()[0]
            observations = self._observations(rows, known)
            if observations:
                stamp = health.iso(now)
                # 日志里的 err_msg 已脱敏过一次；这里按全部已知密钥再提炼一次摘要。
                labels, secret_values = self._labels(), health.known_secrets(self.home)
                details = [summarize_error(raw, secret_values) if state == health.UNAVAILABLE else ""
                           for _m, state, _o, _k, raw in observations]

                def apply(doc: dict) -> None:
                    for (model_id, state, observed, kind, _raw), detail in zip(observations, details):
                        health.observe(doc, model_id, state, observed_at=observed, source="request",
                                       reason_kind=kind, now=stamp, detail=detail, label=labels.get(model_id))

                self._note(health.update(apply, self.home))
            self._tail.commit()
        except Exception:
            self._tail.discard()
            raise
        return len(rows)

    @staticmethod
    def _observations(rows: list[dict], known: set[str]) -> list[tuple]:
        """Turn log rows into ``(model_id, state, observed_at, err_kind, err_msg)`` in time order.

        ``err_msg`` is the gateway's already-sanitized text of an unavailable row
        (``None`` for a success row); the caller condenses it into the stored ``detail``.

        Only two row shapes carry information (see the module docstring); rows of models
        that no longer exist are dropped.
        """
        found = []
        for row in rows:
            model_id, started = row.get("model_id"), health.parse_ts(row.get("ts"))
            if not isinstance(model_id, str) or model_id not in known or started is None:
                continue
            ms = row.get("ms")
            # Infinity/NaN/超大耗时的毒行只忽略耗时（按 0 计），绝不能让整批抛错、游标不前进。
            usable_ms = type(ms) in (int, float) and math.isfinite(ms) and 0 <= ms <= 86_400_000
            observed = started + (ms / 1000.0 if usable_ms else 0.0)
            if row.get("terminal") is False and row.get("ok") is False:
                kind = health.reason_kind_of(row.get("err_kind"))
                if health.classify(kind).unavailable:
                    msg = row.get("err_msg")
                    found.append((observed, model_id, health.UNAVAILABLE, kind, msg if isinstance(msg, str) else None))
            elif row.get("terminal") is True and row.get("ok") is True:
                found.append((observed, model_id, health.AVAILABLE, None, None))
        found.sort(key=lambda item: item[0])
        out = []
        for observed, model_id, state, kind, msg in found:
            try:
                stamp = health.iso(observed)
            except (OverflowError, ValueError, OSError):  # 时间戳超出可表示范围的毒行：跳过该行
                continue
            out.append((model_id, state, stamp, kind, msg))
        return out

    def _submit_due(self, now: float) -> list[str]:
        """Start one probe for each unavailable model whose last probe is old enough.

        required age = ``min(probe_step * (probe_streak + 1), probe_cap)``
        (10, 20, 30 ... s, capped at 600 s); a missing ``probe_streak`` counts as 0.
        The age counts from the later of ``last_probe_at`` and ``since`` (the time it became unavailable),
        so a fresh failure waits the first interval (10 s) too, even when an older probe time exists.
        """
        doc = health.read(self.home)
        _, jobs = self._targets()
        started = []
        for model_id, entry in doc["models"].items():
            if entry.get("state") != health.UNAVAILABLE or model_id not in jobs:
                continue
            with self._state_lock:
                busy = model_id in self._inflight
            # 模型因请求/测试失败刚转为不可用时，旧的 last_probe_at
            # （如启动探测）早于 since，不能作计时起点，否则 5 秒内即复查；取两者较晚者。since 只在状态
            # 变化时重置、两字段都已持久化，故并发写与重启后结果一致，无需额外清理字段。
            stamps = [t for t in (health.parse_ts(entry.get("last_probe_at")),
                                  health.parse_ts(entry.get("since"))) if t is not None]
            # 旧写法 min(max(stamps), now) 使“now-起点”恒为 0，起点在未来时
            # 复查被无限推迟。正确语义：起点晚于当前时间（时钟回拨/日志时间超前）视为已到期，立即复查一次；
            # 复查后 last_probe_at 为当前时间，未来的 since 不再作起点，之后按 10/20/30 秒正常递增。
            valid = [t for t in stamps if t <= now]
            last = max(valid) if valid else None   # 全部在未来或无时间戳 -> None -> 立即复查
            gap = min(self._probe_step * (health.streak_of(entry) + 1), self._probe_cap)
            if busy or (last is not None and now - last < gap):
                continue
            self._start_probe(model_id, jobs[model_id], startup=False)
            started.append(model_id)
        return started

    # ---- probes ---------------------------------------------------------------
    def probe_models(self, model_ids: list[str]) -> list[str]:
        """Probe the given models once, right now (in the background; does not wait for answers).

        after a provider is added and its models are listed, the new
        models get one probe at once. Models of a disabled provider, unknown ids and models already being
        probed are skipped. Never raises: a failure is logged (secret-free) and simply starts nothing.

        Args:
            model_ids: Model ids to probe.

        Returns:
            The ids for which a probe was started.
        """
        targets = self._guard("targets", self._targets)
        if not targets:
            return []
        started = []
        for model_id in model_ids:
            if model_id in targets[1]:
                self._start_probe(model_id, targets[1][model_id], startup=False)
                started.append(model_id)
        return started

    def _start_probe(self, model_id: str, job: tuple, *, startup: bool) -> None:
        """Run one probe on a daemon thread (at most ``concurrency`` run at the same time)."""
        with self._state_lock:
            if model_id in self._inflight:
                if startup:
                    self._startup_left = max(0, self._startup_left - 1)
                return
            self._inflight.add(model_id)
        threading.Thread(target=self._probe_job, args=(model_id, job, startup), daemon=True,
                         name=f"unione-probe-{model_id}").start()

    def _probe_job(self, model_id: str, job: tuple, startup: bool) -> None:
        """Probe, then write the result (dropped if stopped or the model was deleted meanwhile)."""
        try:
            with self._slots:
                sent = health.iso(self._clock())
                try:
                    result = call_prober(self._prober, job, self._probe_timeout)
                except Exception as exc:  # noqa: BLE001 - a broken prober counts as a failed probe
                    LOGGER.warning("probe of %s failed unexpectedly: %s", model_id, type(exc).__name__)
                    result = ProbeResult(False, "unknown", None, 0)
                # 判定是否“确定作废”（401/403 -> auth，404 模型不存在 -> model_missing）
                cause = autodisable.judge(self._prober, job, result, self._probe_timeout) if not result.ok else None
                done = health.iso(self._clock())
            if not self._stop.is_set():
                self._write_probe(model_id, result, sent, done, cause)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("cannot record the probe of %s: %s", model_id, redact(exc))
        finally:
            with self._state_lock:
                if startup:
                    self._startup_left = max(0, self._startup_left - 1)
                last_one = startup and self._startup_left == 0
            if last_one and not self._stop.is_set():
                self._guard("last_probe_all_at", self._finish_startup)
            with self._state_lock:  # released last, so wait_idle() sees every write of this probe
                self._inflight.discard(model_id)

    def _write_probe(self, model_id: str, result: ProbeResult, sent: str, done: str, cause: str | None = None) -> None:
        """Merge one probe result (config re-checked: a deleted model's result is dropped).

        ``cause`` 是 :func:`unione_core.autodisable.judge` 的结论；写入后由 :func:`unione_core.autodisable.check`
        按连续次数决定是否自动停用。
        """
        if model_id not in self._targets()[0]:
            return
        state = health.AVAILABLE if result.ok else health.UNAVAILABLE
        kind = None if result.ok else health.reason_kind_of(result.err_kind)
        stamp = health.iso(self._clock())
        # 探测的报错摘要按全部已知密钥再遮一次后入库，并带上事件用的名字。
        detail = summarize_error(result.detail, health.known_secrets(self.home)) if not result.ok else ""
        label = self._labels().get(model_id)
        doc = health.update(lambda doc: health.observe(
            doc, model_id, state, observed_at=done, source="probe", reason_kind=kind,
            probe_at=sent, now=stamp, detail=detail, label=label, dead=cause), self.home)
        self._note(doc)
        if cause and autodisable.check(self.home, model_id, doc["models"].get(model_id)):
            with self._state_lock:   # 配置变了（停用）：尽快对账，让网关不再带上它
                self._dirty, self._last_change = True, self._clock()

    # ---- reconcile trigger ----------------------------------------------------
    def _note(self, doc: dict) -> None:
        """Remember a written document; a changed ``hrev`` arms the debounced reconcile."""
        with self._state_lock:
            if doc["hrev"] != self._seen_hrev:
                self._seen_hrev = doc["hrev"]
                self._dirty = True
                self._last_change = self._clock()

    def _debounced_reconcile(self, now: float) -> bool:
        """Fire one reconcile when the state has been quiet for ``debounce`` seconds."""
        with self._state_lock:
            if not self._dirty or self._reconciling or now - self._last_change < self._debounce:
                return False
            self._dirty, self._reconciling = False, True
        threading.Thread(target=self._reconcile_job, daemon=True, name="unione-health-reconcile").start()
        return True

    def _reconcile_job(self) -> None:
        """Call the reconcile hook; a busy answer or an exception re-arms the trigger."""
        retry = False
        try:
            result = self._reconcile()
            retry = isinstance(result, dict) and bool(result.get("busy"))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("reconcile after a health change failed: %s", redact(exc))
            retry = True
        finally:
            with self._state_lock:
                self._reconciling = False
                if retry and not self._stop.is_set():
                    # Try again in about RETRY_DELAY seconds, not in a tight loop.
                    self._dirty, self._last_change = True, self._clock() + RETRY_DELAY - self._debounce

    def _default_reconcile(self) -> object:
        """``sync.reconcile`` for this data root; it returns at once when nothing changed."""
        from . import sync
        return sync.reconcile(self.home, force=False)
