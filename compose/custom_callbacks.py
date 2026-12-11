"""UniOne LiteLLM callback: one JSONL line per model call attempt, plus error masking.

Runs inside the LiteLLM container as ``custom_callbacks.proxy_handler_instance``
(``config.yaml``: ``callbacks``). It only needs the Python standard library plus
LiteLLM's ``CustomLogger``/``HTTPException`` that ship with the image.

What it writes (``/logs/requests-YYYYMMDD.jsonl``, metadata only, never prompt or reply
text, never keys): fields ``ts, request_id, service, model_id, model_name, provider_name,
protocol, tokens_in, tokens_out, ms, ok, status, err_kind, err_msg, terminal``.

* ``terminal=true`` -- the final line of a call:
  success (``async_log_success_event``) or final failure (``async_post_call_failure_hook``,
  model fields null).
* ``terminal=false`` -- one failed attempt on one deployment
  (``async_post_call_failure_deployment_hook``; the health monitor's failure source).
  ``logs_every_failed_attempt`` is deliberately left off: it measured 2/3 attempts and
  would double-write what the deployment hook already records.

``async_post_call_failure_hook`` also rewrites errors the router raised itself (no
deployment, retries exhausted, empty service) to ``<service>：暂无可用大模型`` (HTTP 503).
The front proxy ``unione_proxy.py`` does the same for every upstream error; this is the
second safety net . Caller mistakes (invalid key, unauthorised service,
malformed request) are neither logged nor rewritten.

Every hook swallows its own exceptions (stderr only): logging must never break a request.
Retention: ``RETENTION_DAYS`` days; old files are removed at start-up and whenever the
first line of a new UTC day is written.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from typing import Any

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger

LOG_DIR = os.environ.get("UNIONE_LOG_DIR", "/logs")   # compose mounts ./logs here
RETENTION_DAYS = 14 # 配置项: keep today and the 13 days before it
ERR_MSG_LIMIT = 300 # err_msg: sanitized, at most 300 characters
UNAVAILABLE_TEXT = "暂无可用大模型 / No model is currently available"   # 容器内不知道调用方语言：中英并列一句
# fixed caller text when no model of the service can hold the input.
CONTEXT_TEXT = "上下文超限，请更换大模型 / Context limit exceeded, please switch to another model"
# LiteLLM's pre-call check message ends each candidate with "Max Input Tokens=<n>, Got=<input tokens>"
# (litellm/router_rust/steps/precall.py, ContextWindowExceededError); only the counter is read.
_CONTEXT_GOT = re.compile(r"Got=(\d+)")
FILE_PATTERN = re.compile(r"^requests-(\d{8})\.jsonl$")
_SEEN_LIMIT = 4096         # remembered request ids per de-duplication set

# ---- sanitize(): the container-side twin of unione_core.redact.redact -------------------
# Same rules as the host library (keep them aligned), plus
# the host-name / IPv4 rules.
_MASK = "***"
_PATTERNS = (
    re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+"),       # URL incl. user:pass@host
    re.compile(r"(?i)bearer\s+\S+"),                             # Authorization values
    re.compile(r"sk-[A-Za-z0-9_\-]{4,}"),                        # provider / access keys
    re.compile(r"(?i)(?:password|secret|token|key)=\S+"),        # name=value secret pairs
)
_HOST_PATTERNS = (
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"),                # IPv4[:port]
    re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?\b"),             # lower-case dotted host names
)
_SECRET_ENV = re.compile(r"KEY|SALT|PASSWORD|SECRET")


def _env_secrets():
    """Return secret literals found in this container's environment (master key, salt, DB password...)."""
    return [value for name, value in os.environ.items() if _SECRET_ENV.search(name) and len(value) >= 8]


def sanitize(text: Any, secrets=()) -> str:
    """Mask secrets, URLs and host names in ``text`` and cut it to 300 characters.

    Args:
        text: Any value; converted with ``str``.
        secrets: Extra known secret literals (e.g. the failing deployment's ``api_key``);
            the container's own secret environment variables are always masked.

    Returns:
        A string safe to put in a log line (``err_msg``). Never raises.
    """
    try:
        result = str(text)
        literals = {s for s in (*secrets, *_env_secrets()) if isinstance(s, str) and len(s) >= 4}
        for literal in sorted(literals, key=len, reverse=True):
            result = result.replace(literal, _MASK)
        for pattern in (*_PATTERNS, *_HOST_PATTERNS):
            result = pattern.sub(_MASK, result)
        return result[:ERR_MSG_LIMIT]
    except Exception:  # noqa: BLE001 - masking must never raise
        return _MASK


# ---- kind_of(): map an exception / status to the eleven err_kind classes ----------------
def _status_of(exception: Any, status: Any = None) -> int | None:
    """Best-effort HTTP status of an exception (``status_code`` or numeric ``code``)."""
    for candidate in (status, getattr(exception, "status_code", None), getattr(exception, "code", None)):
        try:
            value = int(candidate)
        except (TypeError, ValueError):
            continue
        if 100 <= value <= 599:
            return value
    return None


def kind_of(exception: Any, status: Any = None) -> str:
    """Classify a failure into one of the eleven ``err_kind`` values.

    Only a *category*: whether the model is marked unavailable is decided on the host
    (``health.classify``). Order matters: quota is checked before rate limit (a 429 with
    ``insufficient_quota``), context length before the generic 400.

    Args:
        exception: The raised exception (may be ``None``).
        status: Optional explicit HTTP status overriding the exception's own.

    Returns:
        ``connect|timeout|server_error|auth|quota|rate_limit|not_found|context_length|
        bad_request|client_abort|unknown``.
    """
    try:
        name = type(exception).__name__.lower() if exception is not None else ""
        text = f"{name} {exception}".lower() if exception is not None else ""
        code = _status_of(exception, status)
        if "cancelled" in name or code == 499 or "client disconnected" in text or "clientdisconnect" in name:
            return "client_abort"
        # context overflow only for HTTP 400/413 (or LiteLLM's own
        # ``ContextWindowExceededError`` class); 429/5xx never become context failures, and the wide
        # words ("context window", "exceeds the maximum") are gone -- ``max_tokens exceeds the maximum``
        # or "exceeds the maximum number of requests" are not overflows. Markers are precise phrases
        # taken from LiteLLM 1.112 (litellm_core_utils/exception_mapping_utils.py): the OpenAI code
        # ``"context_length_exceeded"`` and "this model's maximum context length is" (ExceptionCheckers.
        # is_error_str_context_window_exceeded), Anthropic "prompt is too long" (anthropic mapping),
        # "Input is too long" (Bedrock mapping), and the router pre-call check text "No models have
        # context window large enough" (router_rust/steps/precall.py).
        if "contextwindowexceeded" in name or (code in (400, 413) and any(m in text for m in (
                "context_length_exceeded", "maximum context length", "prompt is too long",
                "input is too long", "no models have context window large enough"))):
            return "context_length"
        if code == 402 or any(m in text for m in (
                "insufficient_quota", "insufficient quota", "insufficient balance", "quota exceeded",
                "exceeded your current quota", "out of credits", "billing", "余额", "额度")):
            return "quota"
        if code == 429 or "ratelimit" in name or "rate limit" in text or "too many requests" in text:
            return "rate_limit"
        if code in (401, 403) or "authentication" in name or "permissiondenied" in name:
            return "auth"
        if code == 404 or "notfound" in name:
            return "not_found"
        if code in (408, 504) or "timeout" in name or "timed out" in text:
            return "timeout"
        if "connect" in name or any(m in text for m in (
                "connection refused", "connection error", "all connection attempts failed", "name or service not known",
                "nodename nor servname", "cannot connect", "connection reset", "temporary failure in name resolution")):
            return "connect"
        if code is not None and code >= 500:
            return "server_error"
        if "internalservererror" in name or "serviceunavailable" in name or "badgateway" in name:
            return "server_error"
        if code in (400, 422) or "badrequest" in name or "unprocessable" in name:
            return "bad_request"
    except Exception:  # noqa: BLE001 - classification must never raise
        pass
    return "unknown"


# ---- small extraction helpers -----------------------------------------------------------
def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read ``name`` from a dict / Mapping (``.get``) or an object attribute; never raises."""
    if obj is None:
        return default
    try:
        if hasattr(obj, "get"):
            value = obj.get(name)
        else:
            value = getattr(obj, name, None)
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


def _int_or_none(value: Any) -> int | None:
    """Return ``value`` as a non-negative int, or None when it is not a plain number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if value >= 0 else None


def _utc_iso(moment: Any) -> str:
    """UTC ISO-8601 with milliseconds (``ts``) for a datetime/float; "now" when unusable."""
    try:
        if isinstance(moment, datetime.datetime):
            moment = moment.timestamp()
        stamp = datetime.datetime.fromtimestamp(float(moment), datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        stamp = datetime.datetime.now(datetime.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond // 1000:03d}Z"


def _elapsed_ms(start: Any, end: Any = None) -> int:
    """Milliseconds between two datetimes/floats (``end`` defaults to now); 0 when unknown."""
    try:
        first = start.timestamp() if isinstance(start, datetime.datetime) else float(start)
        last = (end.timestamp() if isinstance(end, datetime.datetime) else float(end)) if end is not None else time.time()
        return max(0, int(round((last - first) * 1000)))
    except (TypeError, ValueError, AttributeError, OverflowError, OSError):
        return 0


# Call types LiteLLM reports for each entry protocol (outer layer of a bridged call).
_ENTRY_CALL_TYPES = {
    "anthropic": {"anthropic_messages"},
    "openai_responses": {"aresponses", "responses"},
    "openai_chat": {"acompletion", "completion", "atext_completion", "text_completion"},
}


def _protocol(request_like: Any, call_type: Any = None) -> str:
    """Entry protocol the caller used: from the request URL path, else from ``call_type``.

    Returns ``anthropic``, ``openai_chat`` or ``openai_responses`` (``protocol``).
    """
    url = str(_get(_get(request_like, "proxy_server_request"), "url") or "")
    path = url.split("?", 1)[0].rstrip("/")
    if path.endswith("/messages"):
        return "anthropic"
    if path.endswith("/responses"):
        return "openai_responses"
    if path.endswith("/completions"):
        return "openai_chat"
    kind = str(getattr(call_type, "value", call_type) or _get(request_like, "call_type") or "")
    for protocol, names in _ENTRY_CALL_TYPES.items():
        if kind in names:
            return protocol
    return "openai_chat"


def _call_type_name(call_type: Any) -> str:
    """Plain string of a ``CallTypes`` enum member or string."""
    return str(getattr(call_type, "value", call_type) or "")


def _usage_pair(source: Any) -> tuple[int | None, int | None]:
    """(tokens_in, tokens_out) from a usage object/dict in either vendor naming, else (None, None)."""
    usage = _get(source, "usage", source)
    tokens_in = _int_or_none(_get(usage, "prompt_tokens", _get(usage, "input_tokens")))
    tokens_out = _int_or_none(_get(usage, "completion_tokens", _get(usage, "output_tokens")))
    return tokens_in, tokens_out


class UnioneHandler(CustomLogger):
    """Write the request log and mask router errors (see the module docstring)."""

    def __init__(self, log_dir: str | None = None, *args: Any, **kwargs: Any) -> None:
        """Create the handler and prune expired files.

        Args:
            log_dir: Directory for ``requests-YYYYMMDD.jsonl`` (default ``/logs``).
        """
        super().__init__(*args, **kwargs)
        self._dir = log_dir or LOG_DIR
        self._lock = threading.Lock()
        self._pruned_day = ""
        self._seen: dict[str, OrderedDict] = {"success": OrderedDict(), "terminal": OrderedDict()}
        self._attempt_start: OrderedDict = OrderedDict()
        self._warn_state = 0 # count of swallowed errors
        self._prune(datetime.datetime.now(datetime.timezone.utc).date())

    # ---- file output ---------------------------------------------------------------
    def _warn(self, where: str, exc: BaseException) -> None:
        """Swallow a callback error: count it and write a sanitized one-liner to stderr."""
        self._warn_state += 1
        try:
            print(f"unione-callback {where}: {type(exc).__name__}: {sanitize(exc)}", file=sys.stderr, flush=True)
        except Exception:  # noqa: BLE001
            pass

    def _prune(self, today: datetime.date) -> None:
        """Delete ``requests-YYYYMMDD.jsonl`` files dated ``RETENTION_DAYS`` days or more before ``today``."""
        cutoff = today - datetime.timedelta(days=RETENTION_DAYS)
        try:
            names = os.listdir(self._dir)
        except OSError:
            return
        for name in names:
            match = FILE_PATTERN.match(name)
            if not match:
                continue
            try:
                stamp = datetime.datetime.strptime(match.group(1), "%Y%m%d").date()
                if stamp <= cutoff:
                    os.remove(os.path.join(self._dir, name))
            except (ValueError, OSError) as exc:
                self._warn("prune", exc)

    def _remember(self, bucket: str, key: Any) -> bool:
        """Return True the first time ``key`` is seen in ``bucket`` (bounded memory)."""
        seen = self._seen[bucket]
        if not key:
            return True
        if key in seen:
            return False
        seen[key] = True
        while len(seen) > _SEEN_LIMIT:
            seen.popitem(last=False)
        return True

    def _write(self, row: dict) -> None:
        """Append one row to today's file with a flush; prune on the first write of a new day.

        Disk errors only warn on stderr and drop the line (第 6 章 降级为不记录).
        """
        try:
            now = datetime.datetime.now(datetime.timezone.utc)
            day = now.strftime("%Y%m%d")
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                os.makedirs(self._dir, exist_ok=True)
                if day != self._pruned_day:
                    self._pruned_day = day
                    self._prune(now.date())
                with open(os.path.join(self._dir, f"requests-{day}.jsonl"), "a", encoding="utf-8") as stream:
                    stream.write(line)
                    stream.flush()
        except Exception as exc:  # noqa: BLE001
            self._warn("write", exc)

    @staticmethod
    def _row(*, ts, request_id, service, model_id=None, model_name=None, provider_name=None, protocol,
             tokens_in=None, tokens_out=None, ms=0, ok, status=None, err_kind=None, err_msg=None,
             terminal) -> dict:
        """Assemble one line with the fixed field order."""
        return {"ts": ts, "request_id": request_id, "service": service, "model_id": model_id,
                "model_name": model_name, "provider_name": provider_name, "protocol": protocol,
                "tokens_in": tokens_in, "tokens_out": tokens_out, "ms": ms, "ok": ok, "status": status,
                "err_kind": err_kind, "err_msg": err_msg, "terminal": terminal}

    # ---- success: the call's final line --------------------------------------------
    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        """Write the terminal success line (model that actually answered, tokens, duration).

        Args:
            kwargs: LiteLLM logging payload; deployment facts live in
                ``litellm_params.metadata.model_info`` (``unione_*`` keys).
            response_obj: The (stream-assembled) response; its ``usage`` supplies the tokens.
            start_time: Call start. end_time: Call end.
        """
        try:
            params = _get(kwargs, "litellm_params", {})
            meta = _get(params, "metadata", {})
            info = _get(meta, "model_info") or _get(params, "model_info") or {}
            slo = _get(kwargs, "standard_logging_object", {})
            request_id = str(_get(kwargs, "litellm_call_id", ""))
            if not self._remember("success", request_id):
                return
            tokens_in, tokens_out = _usage_pair(response_obj)
            if tokens_in is None and tokens_out is None:
                for source in (_get(kwargs, "complete_streaming_response"),
                               _get(kwargs, "async_complete_streaming_response")):
                    tokens_in, tokens_out = _usage_pair(source)
                    if tokens_in is not None or tokens_out is not None:
                        break
            if tokens_in is None and tokens_out is None:
                tokens_in, tokens_out = _int_or_none(_get(slo, "prompt_tokens")), _int_or_none(_get(slo, "completion_tokens"))
            if (tokens_in, tokens_out) == (0, 0):
                tokens_in = tokens_out = None  # nothing reported: record null, never an estimate
            self._write(self._row(
                ts=_utc_iso(start_time), request_id=request_id,
                service=_get(meta, "model_group") or _get(slo, "model_group"),
                model_id=_get(info, "unione_model_id"), model_name=_get(info, "unione_model_name"),
                provider_name=_get(info, "unione_provider_name"),
                protocol=_protocol(params, _get(kwargs, "call_type")),
                tokens_in=tokens_in, tokens_out=tokens_out, ms=_elapsed_ms(start_time, end_time),
                ok=True, status=200, terminal=True))
        except Exception as exc:  # noqa: BLE001
            self._warn("success", exc)

    # ---- failure events that must NOT write (avoid duplicates) -----------------------
    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        """Intentionally empty: attempts come from the deployment hook, the final failure from the post-call hook."""

    async def async_log_failed_attempt(self, kwargs, start_time, end_time):
        """Intentionally empty (LiteLLM would route it to ``async_log_failure_event``)."""

    # ---- per-attempt timing ----------------------------------------------------------
    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        """Remember when an attempt on a deployment started, so the failure line can carry its own duration.

        Returns ``None`` so LiteLLM keeps the request unchanged.
        """
        try:
            key = (str(_get(kwargs, "litellm_call_id", "")), _call_type_name(call_type),
                   str(_get(_get(kwargs, "model_info"), "id", "")))
            self._attempt_start[key] = time.time()
            while len(self._attempt_start) > _SEEN_LIMIT:
                self._attempt_start.popitem(last=False)
        except Exception as exc:  # noqa: BLE001
            self._warn("pre_call", exc)
        return None

    # ---- failed attempt on one deployment (terminal=false) ---------------------------
    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, fallback_depth=None):
        """Write one ``terminal=false`` line for one failed attempt on one deployment.

        A request bridged between protocols triggers this hook once per layer; only the
        layer whose call type equals the caller's entry protocol is logged, so every
        real attempt yields exactly one line.

        Args:
            request_data: LiteLLM's per-attempt kwargs (``model_info``, ``api_key``,
                ``proxy_server_request`` ...); only metadata is read.
            exception: The deployment's error. call_type: LiteLLM call type of this layer.
            fallback_depth: Unused.
        """
        try:
            protocol = _protocol(request_data, call_type)
            kind = _call_type_name(call_type)
            if kind and kind not in _ENTRY_CALL_TYPES[protocol] and any(
                    kind in names for names in _ENTRY_CALL_TYPES.values()):
                return  # inner layer of a bridged call: the outer layer logs it
            info = _get(request_data, "model_info", {})
            request_id = str(_get(request_data, "litellm_call_id", ""))
            started = self._attempt_start.pop((request_id, kind, str(_get(info, "id", ""))), None)
            logging_obj = _get(request_data, "litellm_logging_obj")
            ms = _elapsed_ms(started) if started else _elapsed_ms(getattr(logging_obj, "start_time", None))
            status = _status_of(exception)
            body = _get(_get(request_data, "proxy_server_request"), "body")
            service = _get(_get(request_data, "metadata"), "model_group") or _get(body, "model")
            secrets = [s for s in (_get(request_data, "api_key"),) if isinstance(s, str)]
            self._write(self._row(
                ts=_utc_iso(started or time.time()), request_id=request_id, service=service,
                model_id=_get(info, "unione_model_id"), model_name=_get(info, "unione_model_name"),
                provider_name=_get(info, "unione_provider_name"), protocol=protocol, ms=ms, ok=False,
                status=status, err_kind=kind_of(exception, status),
                err_msg=sanitize(exception, secrets), terminal=False))
        except Exception as exc:  # noqa: BLE001
            self._warn("deployment_failure", exc)

    # ---- final failure: log it and mask what the caller sees -------------------------
    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict, traceback_str=None):
        """Write the terminal failure line and answer ``<service>：暂无可用大模型`` (HTTP 503).

        when the final failure is a context-length failure
        (``err_kind=context_length``: LiteLLM's pre-call check ``ContextWindowExceededError`` "No
        models have context window large enough", or every candidate refused for context), the
        answer is HTTP 400 ``上下文超限，请更换大模型`` instead of 503 and the terminal line carries
        ``err_kind=context_length`` + ``status=400`` + ``tokens_in`` (the counted input size, when
        LiteLLM reports it); it never marks a model unavailable (health.classify) and the service
        is never rerouted to another service name.

        Covers the final failure of a model call and the router's own errors (no
        deployment, retries exhausted, empty service). Caller mistakes (invalid or
        unauthorised key, malformed request) return ``None``: LiteLLM's answer is kept
        and nothing is logged (错误代码).

        Args:
            request_data: The caller's request (``model`` = service name).
            original_exception: What went wrong.
            user_api_key_dict: Unused.
            traceback_str: Unused.

        Returns:
            An ``HTTPException(503)`` with the masked text (``HTTPException(400)`` with
            :data:`CONTEXT_TEXT` for context-length failures), or ``None`` to keep the original.
        """
        try:
            if self._is_caller_error(original_exception):
                return None
            service = str(_get(request_data, "model") or "UniOne")
            service = "".join(ch for ch in service if ch.isprintable())[:64] or "UniOne"
            request_id = str(_get(request_data, "litellm_call_id", ""))
            status = _status_of(original_exception)
            kind = kind_of(original_exception, status)
            if kind == "context_length":
                status = 400
            if self._remember("terminal", request_id):
                tokens_in = None
                if kind == "context_length":
                    found = _CONTEXT_GOT.search(str(original_exception))
                    tokens_in = int(found.group(1)) if found else None
                self._write(self._row(
                    ts=_utc_iso(_get(request_data, "start_time")), request_id=request_id, service=service,
                    protocol=_protocol(request_data), tokens_in=tokens_in,
                    ms=_elapsed_ms(_get(request_data, "start_time")),
                    ok=False, status=status, err_kind=kind,
                    err_msg=sanitize(original_exception), terminal=True))
            if kind == "context_length":
                return HTTPException(status_code=400, detail=CONTEXT_TEXT)
            return HTTPException(status_code=503, detail=f"{service}：{UNAVAILABLE_TEXT}")
        except Exception as exc:  # noqa: BLE001
            self._warn("post_call_failure", exc)
            return None

    @staticmethod
    def _is_caller_error(exception: Any) -> bool:
        """True for LiteLLM's own caller-side errors: auth/authorisation (401/403) and malformed request."""
        module = type(exception).__module__ or ""
        code = _status_of(exception)
        if module.startswith("litellm.proxy") and "ModelNotFound" not in type(exception).__name__:
            if code in (401, 403) or str(getattr(exception, "type", "")).endswith(
                    ("auth_error", "token_not_found_in_db", "expired_key", "access_denied")):
                return True
            if code in (400, 422):
                return True
        return False


proxy_handler_instance = UnioneHandler()
