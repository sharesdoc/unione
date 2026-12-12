"""Global availability state of every model (``run/health.json``) and its rules.

One file, one state per model, shared by every page and the command line:

``{schema:1, hrev, monitor_alive_at, last_probe_all_at,
   models:{<model_id>:{state, reason_kind, reason, since, updated_at, observed_at,
                       last_probe_at, probe_streak, source}}}``

``probe_streak`` : how many re-checks of an ``unavailable``
model have failed; default 0 (an old file without the field reads as 0, no schema bump).
Persisted here so a restart of the monitor keeps the back-off. Rule in :func:`observe`.

``detail``: optional, the supplier's own error text condensed by
:func:`unione_core.redact.summarize_error` (secrets masked, <= 200 chars); ``""`` / absent in an old
file reads as empty, and it is cleared when the model turns ``available``.
Top level may also hold ``events`` (最近 50 条“可用/未知 -> 不可用”转变：``{id, ts, model_id, provider,
model, detail, reason}``) and ``event_seq`` (单调 id 计数); an old file without them reads as no events.

``state`` is ``available`` / ``unavailable`` / ``unknown`` ("未检测": only for a model
that has never been checked; it takes part in routing and is never removed).

Public interface::

    read(home=None) -> dict                      # lock-free, never raises, never half a file
    update(mutator, home=None) -> dict           # health.lock + re-read + merge + hrev + atomic write
    classify(err_kind) -> Classification         # the single place that decides "mark unavailable?"
    observe(doc, model_id, state, ...) -> bool   # the merge rule, for use inside a mutator

Rules kept here (and nowhere else):

* Writers (the monitor, ``unione test``) go through :func:`update`: ``run/health.lock``
  exclusive for at most 5 seconds, re-read, mutate, bump ``hrev`` **only when some
  model's ``state`` changed**, atomic rename. A lock timeout raises
  :class:`unione_core.store.ConflictError`; the caller logs it and retries next round.
* Merge by observation time: an observation older than the stored ``observed_at`` is
  discarded (a slow probe must not overwrite a newer real request result). Same state
  only refreshes times (and the reason), never ``since`` and never ``hrev``.
* A missing or damaged file reads as "nothing known": every model is ``unknown``.
  The next write rebuilds the file (``hrev`` restarts from the clock, so it can never
  equal the ``synced_hrev`` the synchroniser remembers from the lost file).
* Reasons are fixed Chinese phrases chosen by ``err_kind``; the only upstream text stored is
  ``detail``, which callers must have masked with every known secret (:func:`known_secrets`) and cut
  to 200 characters before it reaches :func:`observe` (which masks the generic token shapes again).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Callable, NamedTuple

from . import store
from .redact import DETAIL_LIMIT, _mask_all

LOGGER = logging.getLogger("unione.health")

SCHEMA = 1
HEALTH_FILE = "health.json"
LOCK_FILE = "health.lock"
LOCK_TIMEOUT_SECONDS = 5.0 # give up this write after 5 s, the next round merges again

_LAST_HREV: dict[str, int] = {}  # 本进程最近一次写出的 hrev（按文件路径），供“文件被删后重建”取下限

AVAILABLE, UNAVAILABLE, UNKNOWN = "available", "unavailable", "unknown"
STATES = (AVAILABLE, UNAVAILABLE, UNKNOWN)
SOURCES = ("request", "probe", "test")
MAX_EVENTS = 50   # health.json 里最多保留最近多少条“变为不可用”事件

# error table: err_kind -> (marks the model unavailable?, short Chinese reason).
# Only the first seven kinds mark a model; the other four are recorded nowhere.
_KINDS: dict[str, tuple[bool, str]] = {
    "connect": (True, "连接失败"),
    "timeout": (True, "超时"),
    "server_error": (True, "服务端错误"),
    "auth": (True, "鉴权失败"),
    "quota": (True, "额度用尽"),
    "rate_limit": (True, "限流"),
    "not_found": (True, "大模型不存在"), # 404 counts as unavailable
    "context_length": (False, "上下文超长"),  # only reroute, never mark
    "bad_request": (False, "请求被拒绝"),
    "client_abort": (False, "客户端取消"),
    "unknown": (False, "未知错误"),
}


class Classification(NamedTuple):
    """Result of :func:`classify`.

    Attributes:
        unavailable: ``True`` when this kind of failure marks the model unavailable.
        reason: Short fixed Chinese phrase for the kind (also used for probe failures
            whose kind does not mark by itself, because a failed probe always marks).
    """

    unavailable: bool
    reason: str


def classify(err_kind: object) -> Classification:
    """Decide whether a failure kind marks a model unavailable (the only place).

    Args:
        err_kind: One of the eleven ``err_kind`` values written by the gateway callback
            or the prober. Anything else (``None``, a new value) is treated as
            ``unknown``: recorded nowhere, never marks (avoid wrongful removal).

    Returns:
        :class:`Classification` -- ``unavailable`` for connect, timeout, server_error,
        auth, quota, rate_limit and not_found; ``False`` for context_length,
        bad_request, client_abort and unknown.
    """
    mark, reason = _KINDS.get(err_kind if isinstance(err_kind, str) else "", _KINDS["unknown"])
    return Classification(mark, reason)


def reason_kind_of(err_kind: object) -> str:
    """Return ``err_kind`` when it is one of the eleven known kinds, else ``unknown``."""
    return err_kind if isinstance(err_kind, str) and err_kind in _KINDS else "unknown"


# ---------------------------------------------------------------------------
# time helpers (all stored times are UTC ISO-8601 with milliseconds)
# ---------------------------------------------------------------------------

# 库中时间超过当前时间这么多秒，视为时钟回拨留下的不可信值。
FUTURE_SLACK = 5.0


def iso(epoch: float | None = None) -> str:
    """Format an epoch (default now) as ``YYYY-MM-DDTHH:MM:SS.mmmZ`` (UTC)."""
    moment = datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_ts(value: object) -> float | None:
    """Parse a stored/log ISO-8601 UTC time (with or without fraction) to epoch seconds.

    Returns ``None`` for anything unparsable. Comparisons always go through this
    function: the two spellings ``...:00Z`` and ``...:00.000Z`` do not sort as text.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# ---------------------------------------------------------------------------
# file access
# ---------------------------------------------------------------------------

def _paths(home: str | os.PathLike[str] | None):
    """Return ``(root, health.json path, health.lock path)`` of the data directory."""
    root = store.home_path(home)
    return root, root / "run" / HEALTH_FILE, root / "run" / LOCK_FILE


def _empty() -> dict:
    """A document that knows nothing: every model reads as ``unknown``."""
    return {"schema": SCHEMA, "hrev": 0, "monitor_alive_at": None, "last_probe_all_at": None, "models": {}}


def _normalize(value: object) -> dict | None:
    """Return a well-formed copy of a parsed document, or ``None`` when it is unusable.

    Entries that are not objects are dropped; an entry with an unknown ``state`` is
    kept as ``unknown``. A newer ``schema`` is refused (``None``) so an old build never
    rewrites a file it does not understand.
    """
    if not isinstance(value, dict) or not isinstance(value.get("models", {}), dict):
        return None
    if type(value.get("schema", SCHEMA)) is not int or value.get("schema", SCHEMA) > SCHEMA:
        return None
    hrev = value.get("hrev", 0)
    doc = _empty()
    doc["hrev"] = hrev if type(hrev) is int and hrev >= 0 else 0
    for name in ("monitor_alive_at", "last_probe_all_at"):
        if isinstance(value.get(name), str):
            doc[name] = value[name]
    for model_id, entry in value.get("models", {}).items():
        if isinstance(model_id, str) and isinstance(entry, dict):
            entry = dict(entry)
            if entry.get("state") not in STATES:
                entry["state"] = UNKNOWN
            doc["models"][model_id] = entry
    # 事件列表与计数可选；旧文件没有时不补字段，坏条目丢弃，只留最近 MAX_EVENTS 条。
    events = [dict(item) for item in value.get("events", []) if isinstance(item, dict) and type(item.get("id")) is int] \
        if isinstance(value.get("events"), list) else []
    if events:
        doc["events"] = events[-MAX_EVENTS:]
    seq = value.get("event_seq")
    if type(seq) is int and seq > 0:
        doc["event_seq"] = seq
    return doc


def _load(path) -> tuple[dict, bool]:
    """Read ``path`` without locking; return ``(document, damaged)``.

    A missing file is the normal first-run case (``damaged`` false). Unreadable,
    non-JSON or wrongly shaped content is ``damaged``: the document is then empty.
    The atomic rename of every write guarantees no reader sees half a file.
    """
    try:
        with open(path, "r", encoding="utf-8") as stream:
            doc = _normalize(json.load(stream))
    except FileNotFoundError:
        return _empty(), False
    except (OSError, ValueError):  # ValueError covers JSONDecodeError and UnicodeDecodeError
        return _empty(), True
    if doc is None:
        return _empty(), True
    return doc, False


def read(home: str | os.PathLike[str] | None = None) -> dict:
    """Read the current state without taking any lock (CLI ``status``, pages, sync).

    Args:
        home: UniOne data root (``UNIONE_HOME`` / ``~/.unione`` by default).

    Returns:
        The normalized document. A missing or damaged file gives the empty document
        (no models, ``hrev`` 0): every model is then "未检测". Never raises.
    """
    _, path, _ = _paths(home)
    return _load(path)[0]


def file_state(home: str | os.PathLike[str] | None = None) -> str:
    """Report the condition of ``health.json`` without locking: ``ok``, ``missing`` or ``damaged``.

    The monitor uses it to notice that the file was lost or ruined while it runs (everything
    is then "未检测" and must be probed again at once, 错误处理).
    """
    _, path, _ = _paths(home)
    if not os.path.lexists(path):
        return "missing"
    return "damaged" if _load(path)[1] else "ok"


def update(mutator: Callable[[dict], object], home: str | os.PathLike[str] | None = None) -> dict:
    """Apply ``mutator`` to the state under ``health.lock`` and persist the result.

    Sequence : exclusive ``run/health.lock`` (5 s at most) -> re-read the file
    -> run ``mutator(doc)`` on a copy -> add 1 to ``hrev`` if any model's ``state``
    changed -> atomic write (temp file, fsync, rename). Nothing is written when the
    result equals what was read.

    Args:
        mutator: Receives the document and edits it in place (or returns a replacement
            dict). It must not take other locks nor block.
        home: UniOne data root.

    Returns:
        The document as stored after this call.

    Raises:
        store.ConflictError: The lock was not obtained within 5 seconds.
        store.StorageError: The file could not be written.
    """
    root, path, lock = _paths(home)
    store._ensure_layout(root)
    with store._file_lock(lock, LOCK_TIMEOUT_SECONDS):
        missing = not os.path.lexists(path)
        current, damaged = _load(path)
        if damaged:
            LOGGER.warning("health.json is damaged; rebuilding it with every model unchecked")
        if damaged or missing:
            # Never reuse a small counter: it could equal the synced_hrev remembered from the lost file.
            # Missing is treated like damaged :
            # a file deleted while running restarted hrev from 0 and could collide with synced_hrev.
            # 用毫秒时钟，并在同进程内保证不低于上次写出值，避免同一秒内重建后反而更小。
            current["hrev"] = max(int(time.time() * 1000), _LAST_HREV.get(str(path), 0) + 1)
        edited = copy.deepcopy(current)
        result = mutator(edited)
        if isinstance(result, dict):
            edited = result
        edited = _normalize(edited) or current
        if _states(edited) != _states(current):
            edited["hrev"] = current["hrev"] + 1
        else:
            edited["hrev"] = current["hrev"]
        if damaged or missing or edited != current:
            store.atomic_json_write(path, edited)
            _LAST_HREV[str(path)] = edited["hrev"]
        return edited


def _states(doc: dict) -> dict[str, str]:
    """Map model id -> state for ``hrev`` comparison; a missing entry equals ``unknown``."""
    states = {model_id: entry.get("state", UNKNOWN) for model_id, entry in doc.get("models", {}).items()}
    return {model_id: state for model_id, state in states.items() if state != UNKNOWN}


# ---------------------------------------------------------------------------
# the merge rule
# ---------------------------------------------------------------------------

def streak_of(entry: object) -> int:
    """读取条目的 ``probe_streak``；缺失、非整数（含 bool）、负数一律按 0。"""
    value = entry.get("probe_streak") if isinstance(entry, dict) else None
    return value if type(value) is int and value >= 0 else 0


def observe(doc: dict, model_id: str, state: str, *, observed_at: str, source: str,
            reason_kind: str | None = None, reason: str | None = None,
            probe_at: str | None = None, now: str | None = None,
            detail: str | None = None, label: tuple[str, str] | None = None, dead: str | None = None) -> bool:
    """Merge one observation of one model into ``doc`` (call it inside an :func:`update` mutator).

    Merge rule (invariant 2/3): the newer ``observed_at`` wins. An observation
    older than the stored one is discarded -- only a later ``probe_at`` is still kept in
    ``last_probe_at`` so a slow probe does not run again at once. Equal times count as
    newer (the later write wins). With the same ``state`` only ``updated_at``,
    ``observed_at``, ``last_probe_at``, ``source`` and the reason are refreshed; ``since``
    moves only when the state changes or the entry is new. ``available`` clears the reason.
    ``probe_streak`` 仅在“已不可用的模型被 source=probe 再次探测仍失败”
    时 +1；状态变化、新条目、恢复可用、请求日志来源的重复失败均不累加（后者保持原值，其余清零）。

    Args:
        doc: The state document (mutated).
        model_id: ``m_xxxxxxxxxx``.
        state: ``available`` / ``unavailable`` / ``unknown``.
        observed_at: When the observation really happened (log row end, probe end), see :func:`iso`.
        source: ``request`` / ``probe`` / ``test``.
        reason_kind: ``err_kind`` for ``unavailable`` (one of the eleven kinds).
        reason: Fixed Chinese phrase (see :func:`classify`); defaults from ``reason_kind``.
        probe_at: When the probe was sent (probe and test only).
        now: Write time for ``updated_at`` (default: now).
        detail: 供应商报错摘要，仅 ``unavailable`` 时保存（其余状态清空）；
            已被调用方遮过密钥，这里再按通用令牌形态遮一次并截到 200 字，保证任何入口都不会把令牌写进文件。
        label: ``(供应商名, 大模型名)``；给了才会在“可用/未知/新条目 -> 不可用”时追加一条事件
            （最多保留 :data:`MAX_EVENTS` 条）；已经不可用时再次失败不追加。
        dead: 本次失败被判定为“确定作废”的原因（``auth`` / ``model_missing``），仅 ``unavailable`` 时有意义。
            条目里的 ``dead_kind`` / ``dead_count`` 记录“连续多少次同一作废原因”：本次原因与上次相同则 +1，
            不同则从 1 起；没给 ``dead``（暂时性失败、成功、未检测）一律清除，唯一例外是请求日志来源
            （``source=request``）且仍为不可用——它不参与计数，保持原值。

    Returns:
        ``True`` if the observation was applied, ``False`` if it was discarded as older.
    """
    if state not in STATES or source not in SOURCES:
        raise ValueError("invalid health observation")
    models = doc.setdefault("models", {})
    entry = models.get(model_id)
    new_time, old_time = parse_ts(observed_at), None
    if isinstance(entry, dict):
        old_time = parse_ts(entry.get("observed_at"))
        # 时钟回拨后库中 observed_at 可能晚于当前时间；
        # 这样的旧值不可信，若仍据此丢弃新观察，复查结果写不进去、退避失效、状态卡死。
        # 因此旧时间超过“当前写入时间 + FUTURE_SLACK 秒”时不再作为丢弃依据，新观察照常生效。
        wall = parse_ts(now) if now else time.time()
        if old_time is not None and wall is not None and old_time > wall + FUTURE_SLACK:
            old_time = None
        if new_time is not None and old_time is not None and new_time < old_time:
            old_probe, new_probe = parse_ts(entry.get("last_probe_at")), parse_ts(probe_at)
            if new_probe is not None and (old_probe is None or new_probe > old_probe):
                entry["last_probe_at"] = probe_at
            return False
    else:
        entry = None
    if state == UNAVAILABLE:
        reason_kind = reason_kind_of(reason_kind)
        reason = reason or classify(reason_kind).reason
    else:
        reason_kind = reason = None
    same = entry is not None and entry.get("state") == state
    detail = _clean_detail(detail) if state == UNAVAILABLE else ""
    # 仍为不可用且本次没有报错原话（如请求日志无 err_msg）时，保留上一次的 detail，不被冲成空
    if state == UNAVAILABLE and same and not detail:
        detail = str(entry.get("detail") or "")
    if state == UNAVAILABLE and not same and label is not None:
        _append_event(doc, model_id, label, detail, reason, now)
    streak = 0
    if same and state == UNAVAILABLE:
        streak = streak_of(entry)
        if source == "probe":
            streak += 1
    # 连续同一作废原因的计数（停用规则见 autodisable 模块）
    dead_fields: dict = {}
    if state == UNAVAILABLE and dead:
        before = entry.get("dead_count") if entry and entry.get("dead_kind") == dead else 0
        dead_fields = {"dead_kind": dead, "dead_count": (before if type(before) is int and before > 0 else 0) + 1}
    elif state == UNAVAILABLE and same and source == "request" and entry.get("dead_kind"):
        dead_fields = {"dead_kind": entry["dead_kind"], "dead_count": entry.get("dead_count", 1)}
    models[model_id] = {
        **dead_fields,
        "state": state,
        "reason_kind": reason_kind,
        "reason": reason,
        "since": entry.get("since", observed_at) if same else observed_at,
        "updated_at": now or iso(),
        "observed_at": observed_at,
        "last_probe_at": probe_at or (entry.get("last_probe_at") if entry else None),
        "probe_streak": streak,
        "source": source,
        "detail": detail,
    }
    return True


def _clean_detail(detail: object) -> str:
    """入库前最后一道遮蔽（通用令牌形态）与 200 字截断；非字符串按空。

    调用方传入的已是摘要，这里只遮密钥、压缩空白并截断，不再做 JSON/HTML 提取（否则会二次改写摘要）。
    """
    if not isinstance(detail, str) or not detail:
        return ""
    try:
        return re.sub(r"\s+", " ", _mask_all(detail, ())).strip()[:DETAIL_LIMIT]
    except Exception:  # noqa: BLE001 - 与 summarize_error 一致：辅助信息不得影响状态写入
        return ""


def _append_event(doc: dict, model_id: str, label: tuple[str, str], detail: str, reason: str | None,
                  now: str | None, kind: str | None = None) -> None:
    """追加一条“变为不可用”事件并裁到最近 :data:`MAX_EVENTS` 条。

    ``id`` 单调递增：取 ``event_seq + 1`` 与当前毫秒时钟的较大者，所以文件被重建后新 id 也不会与旧 id 重复。
    """
    wall = parse_ts(now) if now else None
    seq = max(int(doc.get("event_seq") or 0) + 1, int((time.time() if wall is None else wall) * 1000))
    doc["event_seq"] = seq
    events = doc.setdefault("events", [])
    item = {"id": seq, "ts": now or iso(), "model_id": model_id, "provider": str(label[0]),
            "model": str(label[1]), "detail": detail, "reason": reason or ""}
    if kind:   # 自动停用事件带 kind="auto_disabled"；没有 kind 的是“变为不可用”
        item["kind"] = kind
    events.append(item)
    del events[:-MAX_EVENTS]


def append_event(doc: dict, model_id: str, label: tuple[str, str], reason: str, kind: str, now: str | None = None) -> None:
    """给其他模块追加一条带 ``kind`` 的事件（如 ``auto_disabled``）。"""
    _append_event(doc, model_id, label, "", reason, now, kind)


def known_secrets(home: str | os.PathLike[str] | None = None) -> list[str]:
    """收集必须从报错摘要里遮掉的全部已知密钥字面值。

    包括所有已存供应商密钥、网关主密钥（``gateway/.env``）、访问密钥。读不到的来源直接跳过；从不抛异常。
    """
    values: list[str] = []
    try:
        _, secret_doc = store._read_pair(home)
        values += [item.get("api_key") for item in secret_doc.get("providers", {}).values() if isinstance(item, dict)]
        access = secret_doc.get("access")
        values.append(access.get("value") if isinstance(access, dict) else None)
        from .litellm_client import MASTER_KEY_VAR, read_env_value
        values.append(read_env_value(store.home_path(home) / "gateway" / ".env", MASTER_KEY_VAR))
    except Exception as exc:  # noqa: BLE001 - 读不到就少遮几个，通用形态仍会遮
        LOGGER.warning("cannot collect known secrets: %s", type(exc).__name__)
    return [v for v in values if isinstance(v, str) and v]
