"""Minimal LiteLLM management client with timeout, retry and safe errors.

All management calls go through the published gateway port (the front proxy
``unione-proxy`` transparently forwards them to LiteLLM, user decision), using
the master key from ``<home>/gateway/.env``. The master key lives only in this
object's memory; it is never placed in a URL, an exception message or a log.
Only the standard library is used .
"""

from __future__ import annotations

from .i18n import t

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import store
from .redact import redact  # single shared redaction rule set

DEFAULT_TIMEOUT = 10.0 # seconds per HTTP attempt (gives no number; set here)
DEFAULT_RETRIES = 2          # extra attempts after the first (3 attempts in total)
DEFAULT_BACKOFF = 0.5        # seconds, multiplied by the attempt number
MASTER_KEY_VAR = "LITELLM_MASTER_KEY"
_UNAVAILABLE_STATUS = {502, 503, 504}

class LiteLLMError(RuntimeError):
    """Base error for management calls; messages are already redacted.

    Attributes:
        status: HTTP status code, or ``None`` for connection-level failures.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GatewayUnavailable(LiteLLMError):
    """Connection refused/timeout or 502/503/504 after all retries (=> pending)."""


class AuthError(LiteLLMError):
    """HTTP 401: the master key was rejected; check ``gateway/.env``."""


class MasterKeyMissing(AuthError):
    """``gateway/.env`` has no master key, i.e. the gateway is not installed yet.

    Distinct from a master key the gateway rejected (plain :class:`AuthError`);
    the control service maps this one to 503 gateway_not_ready.
    Traceability: .
    """


class ApiError(LiteLLMError):
    """Any other non-2xx answer (4xx/500) from the management interface."""


def read_env_value(env_file: str | os.PathLike[str], name: str) -> str | None:
    """Read one ``NAME=value`` entry from a ``.env`` file without exposing others.

    Args:
        env_file: Path of the installer-generated ``gateway/.env``.
        name: The variable to fetch.

    Returns:
        The value (surrounding quotes removed) or ``None`` when absent or the
        file is unreadable.
    """
    try:
        lines = Path(env_file).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        if line.startswith(name + "="):
            value = line[len(name) + 1:].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value or None
    return None


class LiteLLMClient:
    """Thin JSON client for the nine management interfaces used by UniOne.

    Args:
        base_url: Gateway origin, e.g. ``http://127.0.0.1:4321``.
        master_key: LiteLLM master key (kept in memory only).
        timeout: Seconds for each HTTP attempt.
        retries: Extra attempts for connection errors and 5xx answers.
        backoff: Base sleep between attempts (``backoff * attempt`` seconds).
        sleep: Injectable sleep function (tests pass a no-op).
    """

    def __init__(self, base_url: str, master_key: str, timeout: float = DEFAULT_TIMEOUT,
                 retries: int = DEFAULT_RETRIES, backoff: float = DEFAULT_BACKOFF,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._base = base_url.rstrip("/")
        self._key = master_key
        self._timeout = timeout
        self._retries = max(0, retries)
        self._backoff = backoff
        self._sleep = sleep
        # No environment proxies: the gateway is always a loopback address.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def from_home(cls, home: str | os.PathLike[str] | None = None, **options: Any) -> "LiteLLMClient":
        """Build a client from the saved port and ``gateway/.env``.

        Args:
            home: UniOne data root (defaults like :func:`store.home_path`).
            **options: Passed to the constructor (timeout, retries ...).

        Raises:
            MasterKeyMissing: ``LITELLM_MASTER_KEY`` is missing from ``gateway/.env``
                (an :class:`AuthError` subclass).
            store.StorageError: The configuration cannot be read.
        """
        root = store.home_path(home)
        port = int(store.read(root)["settings"]["port"])
        master = read_env_value(root / "gateway" / ".env", MASTER_KEY_VAR)
        if not master:
            raise MasterKeyMissing(t("未找到主密钥，请检查 gateway/.env"), 401)
        return cls(f"http://127.0.0.1:{port}", master, **options)

    # ------------------------------------------------------------------ transport

    def _request(self, method: str, path: str, payload: Any = None, auth: bool = True,
                 bearer: str | None = None) -> Any:
        """Send one JSON request with retries and return the decoded body.

        Args:
            method: HTTP verb.
            path: Path (with optional query string), always beginning ``/``.
            payload: JSON-serialisable body or ``None``.
            auth: Whether to send the master key (readiness needs none).
            bearer: Send this key instead of the master key (access-key probe).

        Returns:
            The parsed JSON body, ``{}`` for an empty body, or the raw text
            wrapped as ``{"raw": ...}`` when the body is not JSON.

        Raises:
            AuthError: HTTP 401.
            GatewayUnavailable: Connection failure/timeout or 502/503/504 even after retries.
            ApiError: Other non-2xx answers (4xx immediately, 500 after retries).
        """
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + (bearer or self._key)
        last: LiteLLMError | None = None
        for attempt in range(self._retries + 1):
            if attempt:
                self._sleep(self._backoff * attempt)
            request = urllib.request.Request(self._base + path, data=data, headers=headers, method=method)
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    return self._decode(response.read())
            except urllib.error.HTTPError as exc:
                status = exc.code
                                # 此处只掩码、不截断（limit=None）。供应商密钥此处未知，若先截断 300 字，
                # 横跨边界的密钥只剩前缀，sync 二次掩码时就匹配不到；
                # 截断统一放在掩码已完整的最后一步（sync.py 的 redact(exc, masks)）。
                text = redact(self._error_text(exc), [self._key], limit=None)
                if status == 401:
                    raise AuthError(t("主密钥被网关拒绝，请检查 gateway/.env"), 401) from None
                if status in _UNAVAILABLE_STATUS:
                    last = GatewayUnavailable(t("网关暂不可用 (HTTP {status})", status=status), status)
                elif status >= 500:
                    last = ApiError(t("网关内部错误 (HTTP {status}): {text}", status=status, text=text), status)
                else:
                    raise ApiError(t("网关拒绝请求 (HTTP {status}): {text}", status=status, text=text), status) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                last = GatewayUnavailable(t("无法连接网关（容器未运行或未就绪）"))
        assert last is not None
        raise last

    @staticmethod
    def _decode(raw: bytes) -> Any:
        """Decode a response body as JSON, tolerating empty or non-JSON text."""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return {"raw": raw.decode("utf-8", "replace")[:300]}

    @staticmethod
    def _error_text(exc: urllib.error.HTTPError) -> str:
        """Extract a short message from an error body without trusting its shape."""
        try:
            body = json.loads(exc.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            return exc.reason if isinstance(exc.reason, str) else ""
        if isinstance(body, dict):
            detail = body.get("detail") or body.get("error") or body
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("error") or json.dumps(detail)
            return str(detail)
        return str(body)

    # ------------------------------------------------------------ deployments

    def readiness(self) -> bool:
        """ ``GET /health/readiness``; any failure means not ready."""
        try:
            self._request("GET", "/health/readiness", auth=False)
            return True
        except LiteLLMError:
            return False

    def model_info(self) -> list[dict]:
        """ ``GET /model/info`` -> deployment rows (``api_key`` is null)."""
        body = self._request("GET", "/model/info")
        rows = body.get("data", []) if isinstance(body, dict) else []
        return [row for row in rows if isinstance(row, dict)]

    def model_new(self, deployment: dict) -> Any:
        """ ``POST /model/new`` (also used to re-add a removed member)."""
        return self._request("POST", "/model/new", deployment)

    def model_update(self, model_id: str, patch: dict) -> Any:
        """ ``PATCH /model/{id}/update`` with only the changed parts."""
        return self._request("PATCH", f"/model/{urllib.parse.quote(model_id, safe='')}/update", patch)

    def model_delete(self, model_id: str) -> Any:
        """ ``POST /model/delete`` (also used to remove unavailable members)."""
        return self._request("POST", "/model/delete", {"id": model_id})

    # -------------------------------------------------------------- access keys

    def key_generate(self, key: str, models: list[str], alias: str, metadata: dict | None = None) -> Any:
        """ ``POST /key/generate`` with a custom value and fresh alias."""
        body: dict[str, Any] = {"key": key, "models": list(models), "key_alias": alias}
        if metadata:
            body["metadata"] = metadata
        return self._request("POST", "/key/generate", body)

    def key_update(self, key: str, models: list[str]) -> Any:
        """ ``POST /key/update`` (only the model whitelist)."""
        return self._request("POST", "/key/update", {"key": key, "models": list(models)})

    def key_delete(self, keys: list[str]) -> Any:
        """ ``POST /key/delete`` for the given key values."""
        return self._request("POST", "/key/delete", {"keys": list(keys)})

    def key_aliases(self) -> list[str]:
        """List the aliases of every key the gateway holds (``GET /key/list``, paged).

        Used only for orphan clean-up ; keys without an alias are skipped.
        Traceability: .

        Returns:
            Alias strings (may be empty).

        Raises:
            GatewayUnavailable / ApiError / AuthError: The gateway call failed.
        """
        aliases: list[str] = []
        page, total_pages = 1, 1
        while page <= total_pages and page <= 50:  # 50 pages x 100 keys is far above a single-user gateway
            body = self._request("GET", f"/key/list?return_full_object=true&page={page}&size=100")
            rows = body.get("keys", []) if isinstance(body, dict) else []
            for row in rows:
                alias = row.get("key_alias") if isinstance(row, dict) else None
                if isinstance(alias, str) and alias:
                    aliases.append(alias)
            pages = body.get("total_pages") if isinstance(body, dict) else None
            total_pages = pages if isinstance(pages, int) and pages > 0 else 1
            page += 1
        return aliases

    def key_delete_aliases(self, aliases: list[str]) -> Any:
        """``POST /key/delete`` addressed by ``key_aliases`` (orphans have no known value)."""
        return self._request("POST", "/key/delete", {"key_aliases": list(aliases)})

    def visible_models(self, key: str) -> list[str] | None:
        """ as the client sees it: ``GET /v1/models`` with an access key.

        This is the authoritative "does the key work and which services does it
        see" check: ``/key/info`` keeps answering from LiteLLM's cache after a
        key was deleted out of band (measured on 1.113.0).

        Returns:
            The service names the key may use, or ``None`` when the key is rejected (401/403).

        Raises:
            GatewayUnavailable / ApiError: The gateway failed for another reason.
        """
        try:
            body = self._request("GET", "/v1/models", bearer=key)
        except AuthError:
            return None
        except ApiError as exc:
            if exc.status == 403:
                return None
            raise
        rows = body.get("data", []) if isinstance(body, dict) else []
        return [str(row.get("id")) for row in rows if isinstance(row, dict)]

    def key_info(self, key: str) -> Any:
        """ ``GET /key/info?key=...`` (loopback only, URL never logged)."""
        return self._request("GET", "/key/info?key=" + urllib.parse.quote(key, safe=""))
