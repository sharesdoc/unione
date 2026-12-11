"""UniOne front proxy: transparent HTTP forwarder in front of LiteLLM, plus error masking.

Every method, path, header and body is forwarded to the upstream and the response is
relayed chunk by chunk (streaming stays streaming). Each request path is first classified
(see :func:`classify`):

* ``public``: ``/v1/models``, ``/models``, ``/models/<id>``, ``/health/readiness``,
  ``/health/liveliness``, ``/health/liveness`` -- relayed to every caller;
* ``inference``: the model-call routes (chat/completions, messages, responses, embeddings ...)
  -- relayed to any valid key, with the error masking below;
* ``admin``: EVERYTHING ELSE (``/health``, ``/model/*``, ``/key/*``, ``/model_group/info``,
  ``/v1/model/info``, ``/user/*``, ``/team/*``, ``/spend/*``, ``/config/*``, ``/routes``,
  unknown paths ...) -- only a request that carries the master key (compared in constant
  time with ``LITELLM_MASTER_KEY`` from the container environment) is relayed, untouched;
  any other request gets a fixed generic 403 and never reaches LiteLLM. Default is deny.

For the inference routes the answer is inspected -- *default rewrite, fail-closed* -- and
only while it has not started streaming. The path is first canonicalised the way the
gateway (uvicorn) reads it (absolute-URI form, percent-decoding, duplicate slashes, dot
segments); a path that cannot be canonicalised unambiguously is never allow-listed.

* 2xx: relayed as is, minus leaking headers (``x-litellm-*``, ``llm_provider-*``, ...);
* 401/403 that LiteLLM's own caller checks produced: the status is kept, but the body is
  replaced by this proxy's own generic text ``访问密钥无效或未授权``;
* 400/422 that LiteLLM's own request validation produced: status kept, body replaced by
  the generic ``请求格式错误，请检查请求参数``;
* 400 that says "context window exceeded" (LiteLLM's pre-call check found no deployment of the
  service large enough, or every candidate failed with a context-length error): HTTP 400 with the
  fixed ``上下文超限，请更换大模型`` in the caller's protocol shape;
* every other non-2xx (upstream 401/5xx/429/400, router "no deployments", empty service,
  unknown path ...): replaced by HTTP 503 ``<service name>：暂无可用大模型`` in the
  caller's protocol shape (OpenAI or Anthropic).

No upstream or LiteLLM text is ever forwarded on a rewritten path, so a mistaken
classification can only change the wording or status, never leak. An output that already
started (HTTP 200 + SSE) keeps its status, but error events inside it are replaced event by
event with the unified error event (other events pass through unbuffered). Uses only the Python standard library so it
can run inside the pinned LiteLLM image.
"""

import hmac
import http.client
import json
import os
import re
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM_HOST = os.environ.get("UNIONE_UPSTREAM_HOST", "litellm")
UPSTREAM_PORT = int(os.environ.get("UNIONE_UPSTREAM_PORT", "4000"))
LISTEN_PORT = int(os.environ.get("UNIONE_PROXY_PORT", "4321"))
# Generous read timeout: long streaming completions may be silent for a while.
UPSTREAM_TIMEOUT = float(os.environ.get("UNIONE_UPSTREAM_TIMEOUT", "900"))
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailer", "transfer-encoding", "upgrade", "proxy-connection"}
BAD_GATEWAY_BODY = b'{"error":{"message":"Gateway unavailable","type":"bad_gateway","code":502}}'

# ---- --
# Master key of the gateway, injected by compose from the same ``.env`` as the litellm service
# (``LITELLM_MASTER_KEY``). Never logged, never baked into the image. Empty = nobody is admin.
MASTER_KEY = os.environ.get("LITELLM_MASTER_KEY", "")
# Public paths (any caller, even without a key; LiteLLM still authenticates /v1/models itself).
PUBLIC_EXACT = frozenset({"/models", "/v1/models", "/health/readiness", "/health/liveliness", "/health/liveness"})
PUBLIC_PREFIX = ("/models/", "/v1/models/")   # single model id, no ':' action suffix
# Model-call (inference) routes measured in LiteLLM 1.113.0 that ordinary access keys need
# (Claude Code, Codex, OpenCode ...). Anything NOT matched here or in the public list is a
# management / diagnostic route and needs the master key. Full-match, on the canonical path.
INFERENCE_PATTERNS = tuple(re.compile(p) for p in (
    r"/(v1/)?chat/completions", r"/(v1/)?completions", r"/(v1/)?embeddings",
    r"/(v1/|openai/v1/)?responses(/.*)?", r"/(v1/)?messages(/count_tokens)?",
    r"/anthropic/v1/messages(/count_tokens)?", r"/cursor/chat/completions",
    r"/(v1/)?images/(generations|edits)", r"/(v1/)?audio/(speech|transcriptions)",
    r"/(v1/)?moderations", r"/(v1/|v2/)?rerank", r"/(v1/)?ocr",
    r"/engines/.+/(chat/completions|completions|embeddings)",
    r"/openai/deployments/.+/(chat/completions|completions|embeddings|images/generations|images/edits)",
    r"/(v1beta/)?models/.+:(generateContent|streamGenerateContent|countTokens)",
))
# Headers LiteLLM reads a caller key from; every one that is present must equal the master key.
CREDENTIAL_HEADERS = ("authorization", "x-api-key", "api-key", "x-litellm-api-key", "x-goog-api-key")
ADMIN_ONLY_TEXT = "该接口仅限管理使用 / This endpoint is for administration only"   # fixed generic 403 text, nothing from LiteLLM
# ---- --
# Response headers that can reveal the gateway, vendor or model; removed on rewritten paths.
LEAK_HEADER_PREFIXES = ("x-litellm-", "llm_provider-", "openai-", "anthropic-")
# exact-name headers that also reveal the gateway / vendor
# (``request-id``, ``cf-ray``, ``via`` ...). ``server`` is handled separately: every answer of
# this proxy carries the unified ``Server: UniOne`` and the upstream value is never relayed.
LEAK_HEADER_NAMES = frozenset({"server", "request-id", "x-request-id", "cf-ray", "via",
                               "x-powered-by", "alt-svc", "x-envoy-upstream-service-time"})
SERVER_HEADER = "UniOne"
# LiteLLM's own error ``type`` values for caller authentication / authorisation problems.
OWN_AUTH_TYPES = {"auth_error", "token_not_found_in_db", "expired_key", "auth_provider_unavailable"}
# LiteLLM's own request-validation messages (400/422 before any upstream is called), measured
# with LiteLLM 1.113.0: "/chat/completions: Missing required parameter: 'messages'." and
# "anthropic_messages: Missing required parameter: ...". Anchored: starts with a route label.
OWN_FORMAT_ERROR = re.compile(r"^[\w/.\-]+:\s*(?:Missing required parameter|Invalid JSON payload)")
ERROR_BODY_LIMIT = 1 << 20      # never buffer more than 1 MiB of an error answer
SERVICE_NAME_LIMIT = 64         # characters of the caller-supplied service name echoed back
DEFAULT_SERVICE = "UniOne"      # used when the request names no usable service
UNAVAILABLE_TEXT = "暂无可用大模型 / No model is currently available"   # 容器内不知道调用方语言：中英并列一句
# fixed text for "no model of the service can hold the input".
CONTEXT_TEXT = "上下文超限，请更换大模型 / Context limit exceeded, please switch to another model"
# How LiteLLM signals that case (measured in the installed 1.112.0 source, the image pins 1.113.0):
# the router's pre-call check (litellm/router_rust/steps/precall.py, ``raise ContextWindowExceededError``)
# raises ``litellm.ContextWindowExceededError`` (HTTP 400, a ``BadRequestError``) with the message
# "litellm._pre_call_checks: Context Window exceeded for given call. No models have context window
# large enough for this call." when EVERY candidate of the service is too small; an upstream
# context-length refusal is mapped to the same class (litellm/exceptions.py). The callback
# (custom_callbacks.py) also answers 400 with CONTEXT_TEXT. Any of these markers (lower case) counts.
# only STRUCTURED signals count -- the ``error.message`` must START with
# one of these prefixes (never "anywhere in the body", which may echo client input):
# LiteLLM's own class prefix (``ContextWindowExceededError.__init__`` sets
# ``self.message = f"litellm.ContextWindowExceededError: ..."``, litellm/exceptions.py) or exactly the
# fixed text our callback answers. LiteLLM's request-validation errors start with a route label
# (``/chat/completions: ...``), so client echo cannot take the prefix position.
CONTEXT_MESSAGE_PREFIX = "litellm.ContextWindowExceededError:"
AUTH_TEXT = "访问密钥无效或未授权 / Invalid or unauthorized access key"          # generic: own 401/403, never LiteLLM's text
FORMAT_TEXT = "请求格式错误，请检查请求参数 / Malformed request, please check the request parameters"  # generic: own 400/422, never LiteLLM's text
_SCHEME_AUTHORITY = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://[^/?#]*")


def canonical_path(target):
    """Canonicalise a request target the way the gateway reads its path.

    Steps: drop the fragment; absolute-URI form
    (``http://host/x``) keeps only its path; drop the query string; percent-decode until
    stable (at most 5 rounds); merge duplicate slashes; resolve ``.``/``..`` segments.

    Args:
        target: The raw request target (``self.path``).

    Returns:
        The canonical absolute path, or ``None`` when it cannot be read unambiguously
        (still encoded after 5 rounds, backslash, ``;`` parameters, control characters,
        not starting with ``/``). ``None`` is never allow-listed.
    """
    raw = target.split("#", 1)[0]
    match = _SCHEME_AUTHORITY.match(raw)
    if match:
        raw = raw[match.end():] or "/"
    raw = raw.split("?", 1)[0]
    for _ in range(5):
        decoded = urllib.parse.unquote(raw)
        if decoded == raw:
            break
        raw = decoded
    else:
        return None
    if not raw.startswith("/") or "\\" in raw or ";" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    segments = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if segments:
                segments.pop()
            continue
        segments.append(part)
    return "/" + "/".join(segments)


def classify(target):
    """Classify a request target as ``public``, ``inference``, ``admin`` or ``ambiguous``.

    Default deny: whatever is neither a public path nor a
    known model-call route is ``admin`` (management / diagnostic), which needs the master key.
    The decision is made on :func:`canonical_path`, so encodings, ``//``, dot segments and
    absolute-URI forms cannot turn an admin route into a public one.

    Returns:
        ``"ambiguous"`` when the path cannot be canonicalised unambiguously (never relayed),
        else one of ``"public"``, ``"inference"``, ``"admin"``.
    """
    path = canonical_path(target)
    if path is None:
        return "ambiguous"
    if ":" not in path and (path in PUBLIC_EXACT or any(
            path.startswith(prefix) and "/" not in path[len(prefix):] for prefix in PUBLIC_PREFIX)):
        return "public"
    if any(pattern.fullmatch(path) for pattern in INFERENCE_PATTERNS):
        return "inference"
    return "admin"


def is_master_request(headers):
    """True when the request authenticates with the master key (constant-time comparison).

    Every credential header present (``Authorization:
    Bearer``, ``x-api-key``, ``api-key``, ``x-litellm-api-key``, ``x-goog-api-key``) must carry
    the master key, so a request cannot show the master key in one header while LiteLLM
    authenticates it by another. No master key configured, or no credential, means False.

    Args:
        headers: Mapping with a case-insensitive ``get`` (``self.headers``).
    """
    if not MASTER_KEY:
        return False
    expected = MASTER_KEY.encode("utf-8")
    seen = False
    for name in CREDENTIAL_HEADERS:
        value = headers.get(name)
        if value is None:
            continue
        seen = True
        value = value.strip()
        if name == "authorization":
            scheme, _, token = value.partition(" ")
            value = token.strip() if scheme.lower() == "bearer" else value
        if not hmac.compare_digest(value.encode("utf-8"), expected):
            return False
    return seen


def llm_protocol(method, path):
    """Return the caller protocol whose error shape applies, or ``None`` for relay-untouched paths.

    (default rewrite);  (only the
    inference routes are rewritten; public and admin paths are relayed untouched, admin ones
    only after the master-key check in the handler).

    Args:
        method: HTTP method (kept for call compatibility; no longer decides anything).
        path: Request target (query string, absolute-URI form and percent-encoding allowed).

    Returns:
        ``None`` for public and admin paths, else ``"anthropic"`` for Anthropic-style
        inference paths (``.../messages``, ``count_tokens``, ``/anthropic/...``) and
        ``"openai"`` for every other inference path.
    """
    if classify(path) != "inference":
        return None
    clean = canonical_path(path) or ""
    if clean.endswith(("/messages", "/count_tokens")) or clean.startswith("/anthropic/"):
        return "anthropic"
    return "openai"


def request_service(body):
    """Extract the service name (the request's ``model``) from a JSON body.

    Args:
        body: Raw request bytes or ``None``.

    Returns:
        ``(service, well_formed)``. ``well_formed`` is False when the body is not a JSON
        object with a non-empty string ``model``; then ``service`` is
        :data:`DEFAULT_SERVICE`. The name is the caller's own text, trimmed to
        :data:`SERVICE_NAME_LIMIT` characters with control characters removed.
    """
    try:
        value = json.loads(body.decode("utf-8")) if body else None
    except (ValueError, UnicodeError):
        value = None
    model = value.get("model") if isinstance(value, dict) else None
    if not isinstance(model, str) or not model.strip():
        return DEFAULT_SERVICE, False
    name = "".join(ch for ch in model.strip() if ch.isprintable())[:SERVICE_NAME_LIMIT]
    return (name or DEFAULT_SERVICE), bool(name)


def unified_error_body(protocol, service):
    """Build the masked 503 body in the caller's protocol shape.

    Args:
        protocol: ``"anthropic"`` or ``"openai"``.
        service: Service name shown in the message (``<服务名>：暂无可用大模型``).

    Returns:
        UTF-8 JSON bytes with no model, vendor, URL or upstream text.
    """
    return generic_error_body(protocol, f"{service}：{UNAVAILABLE_TEXT}", 503)


def generic_error_body(protocol, message, status, kind=None):
    """Build a proxy-authored error body (nothing from the upstream) in the caller's shape.

    (own 401/403/400/422 are answered with generic text).

    Args:
        protocol: ``"anthropic"`` or ``"openai"``.
        message: Fixed message chosen by this proxy.
        status: HTTP status echoed in the body (OpenAI ``code``).
        kind: Optional error ``type``; defaults per protocol and status.

    Returns:
        UTF-8 JSON bytes.
    """
    if protocol == "anthropic":
        kind = kind or {401: "authentication_error", 403: "permission_error", 503: "api_error"}.get(status, "invalid_request_error")
        payload = {"type": "error", "error": {"type": kind, "message": message}}
    else:
        kind = kind or {401: "authentication_error", 403: "permission_error", 503: "service_unavailable"}.get(status, "invalid_request_error")
        payload = {"error": {"message": message, "type": kind, "param": None, "code": str(status)}}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def context_error_body(protocol):
    """Build the 400 "context exceeded" body in the caller's protocol shape (nothing from the upstream).

    Anthropic ``/v1/messages``:
    ``{"type":"error","error":{"type":"invalid_request_error","message":...}}``; OpenAI chat/responses:
    ``{"error":{"message":...,"type":"invalid_request_error","param":null,"code":"context_length_exceeded"}}``.

    Args:
        protocol: ``"anthropic"`` or ``"openai"``.

    Returns:
        UTF-8 JSON bytes with the fixed :data:`CONTEXT_TEXT` only.
    """
    if protocol == "anthropic":
        payload = {"type": "error", "error": {"type": "invalid_request_error", "message": CONTEXT_TEXT}}
    else:
        payload = {"error": {"message": CONTEXT_TEXT, "type": "invalid_request_error", "param": None,
                             "code": "context_length_exceeded"}}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def is_context_exceeded(status, body):
    """True when an HTTP 400 answer means "the input does not fit any model of the service".

    Trusted signal only: status 400 and
    the JSON ``error.message`` (OpenAI and Anthropic shapes) either starts with
    :data:`CONTEXT_MESSAGE_PREFIX` or equals :data:`CONTEXT_TEXT` exactly. Free text elsewhere in the
    body (which LiteLLM may echo from the client's request) is ignored. The body itself is never
    forwarded, so a forged look-alike can at most make the caller see the fixed context text.

    Args:
        status: HTTP status of the answer.
        body: Raw answer bytes.
    """
    if status != 400 or not body:
        return False
    message = str(_error_object(body).get("message") or "")
    return message.startswith(CONTEXT_MESSAGE_PREFIX) or message == CONTEXT_TEXT


def _error_object(body):
    """Return the ``error`` dict of a JSON error body (OpenAI and Anthropic shapes), else ``{}``."""
    try:
        value = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError, AttributeError):
        return {}
    error = value.get("error") if isinstance(value, dict) else None
    return error if isinstance(error, dict) else {}


def is_litellm_own_auth_error(status, body):
    """Tell LiteLLM's own caller-authentication 401/403 from an upstream vendor 401/403.

    Measured with LiteLLM 1.113.0 : an invalid or missing access key answers
    ``type`` ``token_not_found_in_db``/``auth_error`` (OpenAI shape) or carries
    ``litellm_error_type`` (Anthropic shape), a service the key may not use answers
    ``key_model_access_denied`` (HTTP 403); in all of them the message starts with
    ``Authentication Error`` or ``The requested model``. An upstream 401/403 is wrapped as
    ``litellm.AuthenticationError: <Provider>Exception - ...`` with ``type``
    ``authentication_error``, so a message starting with ``litellm.`` is never "own".

    Args:
        status: HTTP status of the answer.
        body: Raw answer bytes.

    Returns:
        True only for 401/403 answers that look like LiteLLM's caller checks. The caller
        then gets :data:`AUTH_TEXT`, not this body, so a forged look-alike cannot leak.
    """
    if status not in (401, 403):
        return False
    error = _error_object(body)
    message = str(error.get("message") or "")
    if message.startswith("litellm."):
        return False
    kind = str(error.get("type") or "")
    # (P2 附带): both the fixed message start AND an own error
    # type are required (was: either). A look-alike body can at most make the proxy say the
    # generic "访问密钥无效或未授权"; it is never forwarded.
    typed = bool(error.get("litellm_error_type") or kind in OWN_AUTH_TYPES or kind.endswith("_access_denied"))
    return typed and message.startswith(("Authentication Error", "The requested model"))


def is_own_format_error(status, body):
    """True when a 400/422 was produced by LiteLLM's own request validation.

    The decision depends only on the *answer* (a message
    that starts with a LiteLLM route label followed by a known validation text and not
    ``litellm.``), never on whether the caller's request looks well formed -- that is
    caller-controlled. Even a wrong "yes" is harmless: the body is not forwarded, the proxy
    answers with its own generic :data:`FORMAT_TEXT`.

    Args:
        status: HTTP status of the answer.
        body: Raw answer bytes.
    """
    if status not in (400, 422):
        return False
    message = str(_error_object(body).get("message") or "")
    return not message.startswith("litellm.") and bool(OWN_FORMAT_ERROR.match(message))


SSE_EVENT_LIMIT = 1 << 20       # one SSE event larger than this is never buffered: the stream is cut
_SSE_BOUNDARY = re.compile(rb"\r\n\r\n|\n\n|\r\r")
# Event kinds whose payload carries upstream text: Anthropic ``error``; OpenAI chat chunk
# ``{"error": ...}``; Responses API ``error`` and ``response.failed``.
_SSE_ERROR_TYPES = {"error", "response.failed"}


def is_sse_error_event(event):
    """True when one complete SSE event (bytes, without trailing blank line) reports an error.
    An event is an error when its ``event:`` name is ``error``/``response.failed`` or its JSON
    ``data`` has a top-level ``error`` object or ``type`` in :data:`_SSE_ERROR_TYPES`.
    """
    name, data = "", []
    for line in event.decode("utf-8", "replace").splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if name in _SSE_ERROR_TYPES:
        return True
    try:
        value = json.loads("\n".join(data))
    except ValueError:
        return False
    return isinstance(value, dict) and (isinstance(value.get("error"), dict) or value.get("type") in _SSE_ERROR_TYPES)


def unified_sse_error_event(protocol, service):
    """Build the replacement SSE error event (no upstream text) in the caller's protocol shape."""
    body = unified_error_body(protocol, service).decode("utf-8")
    if protocol == "anthropic":
        return f"event: error\ndata: {body}\n\n".encode("utf-8")
    return f"data: {body}\n\n".encode("utf-8")


class SSEMasker:
    """Incrementally replace error events of an already started SSE stream.

    Bytes are buffered only up to the end of the current event, so ordinary events flow
    through immediately and the whole stream is never held back.
    """

    def __init__(self, protocol, service):
        self.protocol, self.service, self.buffer = protocol, service, b""

    def feed(self, chunk):
        """Add upstream bytes; return the bytes that may be sent now (complete events only).

        Raises:
            ValueError: A single event exceeded :data:`SSE_EVENT_LIMIT` (caller cuts the stream).
        """
        self.buffer += chunk
        out = []
        while True:
            match = _SSE_BOUNDARY.search(self.buffer)
            if not match:
                break
            event, raw = self.buffer[:match.start()], self.buffer[:match.end()]
            self.buffer = self.buffer[match.end():]
            out.append(unified_sse_error_event(self.protocol, self.service) if is_sse_error_event(event) else raw)
        if len(self.buffer) > SSE_EVENT_LIMIT:
            raise ValueError("SSE event too large")
        return b"".join(out)

    def finish(self):
        """Return what remains at end of stream (a trailing incomplete event is an error if it says so)."""
        rest, self.buffer = self.buffer, b""
        if not rest.strip():
            return rest
        return unified_sse_error_event(self.protocol, self.service) if is_sse_error_event(rest) else rest


def strip_leaking_headers(pairs):
    """Drop headers that reveal the gateway or vendor (``x-litellm-*``, ``llm_provider-*``, ``request-id`` ...).

    prefixes plus exact names; standard headers (Content-Type,
    Content-Length, Date, Cache-Control ...) are kept.
    """
    return [(name, value) for name, value in pairs
            if not name.lower().startswith(LEAK_HEADER_PREFIXES) and name.lower() not in LEAK_HEADER_NAMES]


class ProxyHandler(BaseHTTPRequestHandler):
    """Forward one request to the upstream and relay its response unchanged."""

    protocol_version = "HTTP/1.1"
    server_version = SERVER_HEADER   # unified Server header
    sys_version = ""

    def version_string(self):
        """Return the unified ``Server`` value without the stdlib's trailing space."""
        return SERVER_HEADER

    def log_message(self, *_args):
        """Silence default access logging so no URL or header reaches stdout."""

    def _read_body(self):
        """Return the request body (decoding a chunked upload), or None if absent."""
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size < 0:
                    raise ValueError("negative chunk size") #
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass  # discard trailers
                    break
                parts.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(parts)
        length = self.headers.get("Content-Length")
        if length is None:
            return None
        # "-1" or any non-digit length used to make
        # ``rfile.read(-1)`` wait for the client to close; reject it at once (caller answers 400).
        length = length.strip()
        if not (length.isascii() and length.isdigit()):
            raise ValueError("invalid Content-Length")
        return self.rfile.read(int(length)) if int(length) else None

    def _bad_gateway(self):
        """Send a generic 502 that discloses nothing about the upstream."""
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(BAD_GATEWAY_BODY)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(BAD_GATEWAY_BODY)
        self.close_connection = True

    def _send_buffered(self, status, reason, headers, body):
        """Send a fully buffered answer (rewritten or unchanged error) and close the connection."""
        self.send_response_only(status, reason)
        self.send_header("Server", SERVER_HEADER)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _forward(self):
        """Proxy the current request; any upstream failure before headers becomes 502.

        Inference paths get the error masking described in the module docstring (default
        rewrite); public paths and master-key admin paths are relayed transparently.
        """
        self.close_connection = True
        try:
            body = self._read_body()
        except (ValueError, OSError):
            # fixed generic 400, connection closed.
            self._send_buffered(400, "Bad Request", [("Content-Type", "application/json")],
                                generic_error_body("openai", FORMAT_TEXT, 400))
            return
        kind = classify(self.path)
        # management / diagnostic paths relay only for the
        # master key; ambiguous paths never; everyone else gets the fixed generic 403 and the
        # request is NOT forwarded to LiteLLM.
        if kind == "ambiguous" or (kind == "admin" and not is_master_request(self.headers)):
            self._send_buffered(403, "Forbidden", [("Content-Type", "application/json")],
                                generic_error_body("openai", ADMIN_ONLY_TEXT, 403))
            return
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP_BY_HOP and k.lower() != "content-length"}
        if body is not None:
            headers["Content-Length"] = str(len(body))
        protocol = llm_protocol(self.command, self.path)  # (默认改写)
        if protocol:
            # Identity encoding keeps error bodies readable for classification.
            headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
            headers["Accept-Encoding"] = "identity"
        connection = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=UPSTREAM_TIMEOUT)
        try:
            try:
                connection.request(self.command, self.path, body=body, headers=headers)
                upstream = connection.getresponse()
            except (OSError, http.client.HTTPException):
                self._bad_gateway()
                return
            # the upstream Server header is never relayed (all paths).
            pairs = [(n, v) for n, v in upstream.getheaders()
                     if n.lower() not in HOP_BY_HOP and n.lower() != "server"]
            if protocol:
                pairs = strip_leaking_headers(pairs)
                if not 200 <= upstream.status < 300:
                    self._answer_error(upstream, pairs, protocol, body)
                    return
            self.send_response_only(upstream.status, upstream.reason)
            self.send_header("Server", SERVER_HEADER)
            for name, value in pairs:
                self.send_header(name, value)
            # Body length is unknown for streams, so end it by closing the connection.
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command == "HEAD":
                return
            # error events inside an already
            # started SSE stream are replaced event by event (rewritten paths only).
            masker = None
            if protocol and "text/event-stream" in (upstream.getheader("Content-Type") or "").lower():
                masker = SSEMasker(protocol, request_service(body)[0])
            try:
                while True:
                    chunk = upstream.read1(65536)
                    if not chunk:
                        break
                    if masker:
                        chunk = masker.feed(chunk)
                    if chunk:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                if masker:
                    tail = masker.finish()
                    if tail:
                        self.wfile.write(tail)
                        self.wfile.flush()
            except (OSError, http.client.HTTPException, ValueError):
                pass  # headers are already sent; just end the stream
        finally:
            connection.close()

    def _answer_error(self, upstream, pairs, protocol, request_body):
        """Answer a non-2xx response on a rewritten path: generic text for own errors, 503 for the rest.
        The upstream body is read (bounded) only to classify it and is NEVER forwarded.
        """
        try:
            error_body = upstream.read(ERROR_BODY_LIMIT + 1)
        except (OSError, http.client.HTTPException):
            error_body = b""
        service, _well_formed = request_service(request_body)  # only for the message; decides nothing
        status = upstream.status
        if len(error_body) > ERROR_BODY_LIMIT:
            own_auth = own_format = context = False  # too big to classify: mask
        else:
            own_auth = is_litellm_own_auth_error(status, error_body)
            own_format = is_own_format_error(status, error_body)
            context = is_context_exceeded(status, error_body)
        if context and not own_format:
            # LiteLLM's own format error (client input) is judged first.
            # HTTP 400 + fixed text; the caller must not see a 503
            # "暂无可用大模型" for a request that simply does not fit. Not rerouted across services.
            self._send_buffered(400, "Bad Request", [("Content-Type", "application/json")],
                                context_error_body(protocol))
            return
        if own_auth or own_format:
            # status kept, body is this proxy's generic text.
            text = AUTH_TEXT if own_auth else FORMAT_TEXT
            self._send_buffered(status, upstream.reason, [("Content-Type", "application/json")],
                                generic_error_body(protocol, text, status))
            return
        self._send_buffered(503, "Service Unavailable", [("Content-Type", "application/json")],
                            unified_error_body(protocol, service))

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward


class Server(ThreadingHTTPServer):
    """Threaded listener; handler threads never block shutdown."""

    daemon_threads = True
    request_queue_size = 128


def main():
    """Listen on all container interfaces; the host-side publish stays loopback-only."""
    Server(("0.0.0.0", LISTEN_PORT), ProxyHandler).serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
