"""默认工具配置探测器：Claude Code / Codex / OpenCode / 千问代码助手（Qwen Code）。

每个探测器只做三件事：读这个工具文档里写明的默认配置文件 -> 取出供应商（地址、密钥、协议）与
配置里点名的大模型 -> 返回与 ``settings.json.<后缀>`` 同形的 :class:`scanner.ParsedFile`，
由 ``scanner.merge`` 统一去重合并（同地址只留一个供应商，修改时间最新者的密钥/地址为准）。

字段与路径的出处（均为各工具官方文档/源码，实现时核对；字段名文档未给全的用“出处补充”标明）：
    * Claude Code：``~/.claude/settings.json`` 的 ``env`` 块（ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN /
      ANTHROPIC_API_KEY / ANTHROPIC_MODEL 等）与顶层 ``model``。
      https://docs.claude.com/en/docs/claude-code/settings
    * Codex：``~/.codex/config.toml``：``model`` / ``model_provider`` /
      ``model_providers.<id>.{name,base_url,env_key,wire_api,requires_openai_auth,experimental_bearer_token}`` /
      ``openai_base_url`` / ``profiles.<n>.{model,model_provider}``；密钥来自 ``env_key`` 指名的环境变量，
      或 ``~/.codex/auth.json`` 的 ``OPENAI_API_KEY`` 字段。
      https://learn.chatgpt.com/docs/config-file/config-reference （wire_api 文档现仅列 responses，
      旧版本还有 chat，两者都认）；auth.json 字段出处补充：openai/codex 源码 codex-rs 登录模块 AuthDotJson。
    * OpenCode：``~/.config/opencode/opencode.json`` / ``opencode.jsonc``：``provider.<id>``（新文档写作 ``providers``）
      的 ``npm``（新文档 ``package``）、``options.baseURL`` / ``options.apiKey``（新文档 ``settings.*``）、``models``
      （键即模型 id），``{env:VAR}`` 引用环境变量；顶层 ``model``/``small_model`` 形如 ``provider/model``；
      登录密钥在 ``~/.local/share/opencode/auth.json``，形如 ``{"<provider>": {"type": "api", "key": "..."}}``。
      https://opencode.ai/docs/config/ 、https://opencode.ai/docs/providers/ ；auth.json 格式出处补充：
      sst/opencode 源码 packages/opencode/src/auth。
    * Qwen Code：``~/.qwen/settings.json``：``modelProviders.<openai|anthropic|...>[]`` 每项
      ``{id,name,baseUrl,envKey}``（openai 项可带 ``wireApi: "responses"``）、顶层 ``env`` 块、
      ``model.name``；``~/.qwen/.env``（OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL 等）。
      https://qwenlm.github.io/qwen-code-docs/en/users/configuration/model-providers/ 、
      .../users/configuration/settings/

安全：只读（绝不修改工具原配置）；环境变量只从传入的进程环境取；密钥只在内存里传递，
跳过原因与异常文字一律不含地址与密钥；指向 UniOne 自己网关的地址一律不导入（避免自己调自己）。
"""

from __future__ import annotations

from .i18n import t

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlsplit

from . import models

# 测试可用该环境变量把“用户主目录”指到临时目录，避免读到真实配置。
TOOLS_HOME_ENV = "UNIONE_TOOLS_HOME"
MAX_FILE_BYTES = 1024 * 1024

# 各工具的默认文件（相对主目录，显示时以 ~/ 开头）。顺序即路径列表里的顺序。
TOOL_FILES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("claude-code", "Claude Code", (".claude/settings.json",)),
    ("codex", "Codex", (".codex/config.toml", ".codex/auth.json")),
    ("opencode", "OpenCode", (".config/opencode/opencode.json", ".config/opencode/opencode.jsonc",
                              ".local/share/opencode/auth.json")),
    ("qwen-code", "千问代码助手", (".qwen/settings.json", ".qwen/.env")),
)

# 主机名片段 -> 供应商名（须符合 provider.name：小写字母数字 _ -，≤32）。按顺序匹配。
VENDOR_HOSTS: tuple[tuple[str, str], ...] = (
    ("api.deepseek.com", "deepseek"), ("dashscope", "qwen"), ("aliyuncs.com", "qwen"),
    ("api.openai.com", "openai"), ("api.anthropic.com", "anthropic"), ("moonshot", "kimi"),
    ("bigmodel.cn", "zhipu"), ("api.z.ai", "zhipu"), ("openrouter.ai", "openrouter"),
    ("api.groq.com", "groq"), ("googleapis.com", "gemini"), ("api.x.ai", "xai"),
    ("api.mistral.ai", "mistral"), ("minimax", "minimax"), ("siliconflow", "siliconflow"),
    ("volces.com", "volcengine"), ("api.together.xyz", "together"),
)
_LOOPBACK = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\{env:([A-Za-z_][A-Za-z0-9_]*)\}")
_NAME_BAD = re.compile(r"[^a-z0-9_-]+")


def tools_root() -> Path:
    """工具配置所在的“主目录”：环境变量 UNIONE_TOOLS_HOME 优先，否则用户主目录。"""
    return Path(os.environ.get(TOOLS_HOME_ENV) or os.path.expanduser("~"))


def vendor_name(base_url: str) -> str:
    """按上游地址识别供应商名（小写，符合 provider.name）。

    已知厂商按主机名匹配（api.deepseek.com -> deepseek 等）；未知地址取主机名转成合法名
    （去掉 ``api.`` 前缀，``.`` 换 ``-``）；取不到主机时返回 ``provider``。
    """
    try:
        host = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        host = ""
    for piece, name in VENDOR_HOSTS:
        if piece in host:
            return name
    host = host[4:] if host.startswith("api.") else host
    cleaned = _NAME_BAD.sub("-", host).strip("-_")[:32]
    return cleaned or "provider"


def is_self_url(base_url: str, self_ports: set[int]) -> bool:
    """地址是否指向 UniOne 自己的网关/控制服务（本机回环地址 + UniOne 端口）。"""
    try:
        parts = urlsplit(base_url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    return host in _LOOPBACK and port in self_ports


def _resolve(value: object, environ: Mapping[str, str]) -> str:
    """把字符串里的 ``${VAR}`` / ``{env:VAR}`` 换成进程环境变量的值；未设置的换成空串。

    只认这两种写法（``$VAR`` 单独写法不认，避免误伤含 $ 的真实密钥）。非字符串返回空串。
    """
    if not isinstance(value, str):
        return ""
    return _ENV_REF.sub(lambda m: environ.get(m.group(1) or m.group(2) or "", ""), value).strip()


_FILE_REF = re.compile(r"^\{file:([^}]+)\}$")


def _resolve_file_ref(value: object, environ: Mapping[str, str], root: Path, base_dir: Path) -> str:
    """解析 OpenCode 的 ``{file:路径}`` 写法：读该文件内容（去首尾空白）作为值。

    ``~`` 指工具主目录 ``root``，相对路径相对配置文件所在目录（出处：https://opencode.ai/docs/config/ 的
    “Files”小节）。读不到/过大/非 UTF-8 返回空串（调用方据此回退 auth.json）；不带异常文字以防泄露。
    其余写法（含 ``{env:VAR}``）仍走 :func:`_resolve`。
    """
    if isinstance(value, str):
        m = _FILE_REF.match(value.strip())
        if m:
            raw = m.group(1).strip()
            path = root / raw[2:] if raw.startswith("~/") else Path(raw)
            path = path if path.is_absolute() else base_dir / path
            try:
                return _read_text(path).strip()
            except Exception:   # noqa: BLE001 — SkipFile 等一律视为取不到
                return ""
    return _resolve(value, environ)


def _read_text(path: Path) -> str:
    """读文本文件（≤1MiB、UTF-8）；失败统一抛 SkipFile 且不带内容。"""
    from .scanner import SkipFile
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise SkipFile(t("文件过大，不像工具配置"))
        return path.read_text(encoding="utf-8")
    except SkipFile:
        raise
    except UnicodeError:
        raise SkipFile(t("文件不是 UTF-8 文本")) from None
    except OSError:
        raise SkipFile(t("文件无法读取")) from None


def _load_json(path: Path, jsonc: bool = False) -> dict:
    """读 JSON（可选 JSONC：去注释与尾逗号）为对象；格式坏或不是对象抛 SkipFile。"""
    from .scanner import SkipFile
    text = _read_text(path)
    try:
        data = json.loads(_strip_jsonc(text) if jsonc else text)
    except ValueError:
        raise SkipFile(t("JSON 解析失败")) from None
    if not isinstance(data, dict):
        raise SkipFile(t("内容不是 JSON 对象"))
    return data


def _strip_jsonc(text: str) -> str:
    """去掉 JSONC 里的 ``//`` 与 ``/* */`` 注释和 ``}``/``]`` 前的尾逗号（字符串内部原样保留）。"""
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 1
        else:
            out.append(ch)
        i += 1
    return _drop_trailing_commas("".join(out))


def _drop_trailing_commas(text: str) -> str:
    """去掉 ``}`` / ``]`` 前的尾逗号；字符串内部（含 ``,}``）原样保留。

    原先对整段文本做正则替换，会改写字符串值里的 ``,}`` / ``,]``。
    """
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif ch == ",":
            j = i + 1
            while j < n and text[j].isspace():
                j += 1
            if j >= n or text[j] not in "}]":
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _load_toml(path: Path) -> dict:
    """读 TOML 为字典（标准库 tomllib）；格式坏抛 SkipFile。"""
    from .scanner import SkipFile
    try:
        return tomllib.loads(_read_text(path))
    except tomllib.TOMLDecodeError:
        raise SkipFile(t("TOML 解析失败")) from None


def _load_dotenv(path: Path) -> dict[str, str]:
    """读 ``.env``：``KEY=VALUE``，支持 ``export`` 前缀、引号、``#`` 注释行与行尾注释；不展开变量。"""
    result: dict[str, str] = {}
    for line in _read_text(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        key = key[7:].strip() if key.startswith("export ") else key
        value = value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]   # 带引号：取到配对引号，其后的行尾注释丢弃
        else:
            # 无引号的值，空白后的 ``#`` 起为行尾注释
            value = re.split(r"\s#", value, maxsplit=1)[0].strip()
        if key:
            result[key] = value
    return result


class _Collector:
    """某个工具的结果收集器：按地址归并（同工具内同地址合并模型），并记录跳过原因。"""

    def __init__(self, tool: str, display: str, mtime_ns: int, self_ports: set[int]) -> None:
        self.tool, self.display, self.mtime_ns, self.self_ports = tool, display, mtime_ns, self_ports
        self.items: dict[tuple, object] = {}   # (规范化地址, 密钥) -> ParsedFile
        self.skipped: list[dict] = []

    def skip(self, reason: str) -> None:
        """记一条跳过（原因不含地址与密钥）。"""
        self.skipped.append({"file": self.display, "reason": reason})

    def add(self, label: str, base_url: str, api_key: str, protocol: str, model_names: list[str]) -> None:
        """加入一个供应商候选；缺密钥/地址无效/指向自己都跳过并记原因。

        Args:
            label: 仅用于日志的条目标识（供应商 id，不含密钥）。
            base_url: 上游地址原值。
            api_key: 已解析出的密钥（可为空 -> 跳过）。
            protocol: 具体协议（anthropic / openai-chat / openai-responses）。
            model_names: 配置里点名的大模型名（已去重由此处处理）。
        """
        from .scanner import ParsedFile, ParsedModel, _clean_name
        if not base_url:
            return self.skip(t("{label}：缺少访问地址", label=label))
        try:
            models.normalize_url(base_url)
        except models.ValidationError:
            return self.skip(t("{label}：访问地址无效（需 http/https 且不含用户信息）", label=label))
        if is_self_url(base_url, self.self_ports):
            return self.skip(t("{label}：指向 UniOne 自己的网关，不导入以免自己调自己", label=label))
        if not api_key:
            return self.skip(t("{label}：未找到密钥（未配置、环境变量未设置或使用账号登录）", label=label))
        names: list[str] = []
        for raw in model_names:
            cleaned = _clean_name(raw)
            if cleaned and cleaned[0] not in names:
                names.append(cleaned[0])
        # 身份 = 规范化地址 + 密钥；同工具内同地址不同密钥是不同供应商
        key = (models.normalize_url(base_url), api_key)
        existing = self.items.get(key)
        if existing is not None:   # 同工具内同地址同密钥：合并模型
            have = {m.name for m in existing.models}
            existing.models.extend(ParsedModel(n, None) for n in names if n not in have)
            return
        self.items[key] = ParsedFile(self.display, self.display, vendor_name(base_url), base_url, api_key,
                                     [ParsedModel(n, None) for n in names], protocol=protocol,
                                     name_hint=vendor_name(base_url), mtime_ns=self.mtime_ns,
                                     auth_style="x-api-key" if protocol == "anthropic" else "bearer")   #


def _mtime(*paths: Path) -> int:
    """若干文件中最新的修改时间（纳秒）；读不到按 0。"""
    best = 0
    for p in paths:
        try:
            best = max(best, os.stat(p).st_mtime_ns)
        except OSError:
            pass
    return best


def _text(value: object) -> str:
    """非空字符串取去空白值，否则空串。"""
    return value.strip() if isinstance(value, str) else ""


# --------------------------------------------------------------------------- Claude Code

def detect_claude(root: Path, environ: Mapping[str, str], self_ports: set[int], disabled=frozenset()):
    """Claude Code：``~/.claude/settings.json`` 的 env 块。

    未写 ANTHROPIC_BASE_URL 但有密钥时按官方地址 https://api.anthropic.com；没有密钥（多为账号登录）则跳过。
    顶层 ``model`` 也计入大模型。其余收集规则复用 ``scanner.parse_one``。
    """
    from .scanner import ParsedFile, SkipFile, parse_one, ParsedModel, _clean_name
    path = root / ".claude" / "settings.json"
    display = "~/.claude/settings.json"
    data = _load_json(path)
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    env = {k: (_resolve(v, environ) if isinstance(v, str) else v) for k, v in env.items()}
    if not _text(env.get("ANTHROPIC_BASE_URL")):
        env["ANTHROPIC_BASE_URL"] = "https://api.anthropic.com"
    data = {**data, "env": env}
    pf = parse_one(data, "settings.json.claude-code", display)   # 缺密钥 -> SkipFile
    cleaned = _clean_name(data.get("model"))
    if cleaned and all(m.name != cleaned[0] for m in pf.models):
        pf.models.append(ParsedModel(cleaned[0], 1_000_000 if cleaned[1] else None))
    if is_self_url(pf.base_url, self_ports):
        raise SkipFile(t("指向 UniOne 自己的网关，不导入以免自己调自己"))
    pf.rel, pf.protocol, pf.name_hint, pf.mtime_ns = display, "anthropic", vendor_name(pf.base_url), _mtime(path)
    return [pf], []


# --------------------------------------------------------------------------- Codex

def detect_codex(root: Path, environ: Mapping[str, str], self_ports: set[int], disabled=frozenset()):
    """Codex：config.toml 的 model_providers + 内置 openai；密钥来自 env_key 环境变量或 auth.json。

    协议：wire_api = chat -> openai-chat，responses（文档默认）-> openai-responses；内置 openai 为 responses。
    模型：顶层 ``model`` 归 ``model_provider``（缺省 openai），``profiles.*`` 里的 model 同理。
    auth.json 里 ``OPENAI_API_KEY`` 仅用于内置 openai 与声明 ``requires_openai_auth`` 的供应商。
    ``disabled`` 里的文件（显示路径）一律不读取。
    """
    cfg_path, auth_path = root / ".codex" / "config.toml", root / ".codex" / "auth.json"
    display = "~/.codex/config.toml"
    cfg = _load_toml(cfg_path)
    auth_key = ""
    if "~/.codex/auth.json" in disabled:
        auth_path = root / ".codex" / "auth.json.disabled-not-read"   # 取消勾选：不读也不计修改时间
    if auth_path.is_file():
        try:
            auth_key = _text(_load_json(auth_path).get("OPENAI_API_KEY"))
        except Exception:   # auth.json 坏：只影响密钥，配置照常解析
            auth_key = ""
    col = _Collector("codex", display, _mtime(cfg_path, auth_path), self_ports)
    providers = cfg.get("model_providers") if isinstance(cfg.get("model_providers"), dict) else {}
    wanted: dict[str, list[str]] = {}   # 供应商 id -> 点名的模型
    selected = _text(cfg.get("model_provider")) or "openai"
    if _text(cfg.get("model")):
        wanted.setdefault(selected, []).append(cfg["model"])
    profiles = cfg.get("profiles") if isinstance(cfg.get("profiles"), dict) else {}
    for prof in profiles.values():
        if isinstance(prof, dict) and _text(prof.get("model")):
            wanted.setdefault(_text(prof.get("model_provider")) or selected, []).append(prof["model"])
    for pid, entry in providers.items():
        if not isinstance(entry, dict):
            continue
        wire = _text(entry.get("wire_api")).lower()
        protocol = "openai-chat" if wire == "chat" else "openai-responses"
        key = ""
        if _text(entry.get("env_key")):
            key = _text(environ.get(entry["env_key"]))
        key = key or _text(entry.get("experimental_bearer_token"))
        if not key and entry.get("requires_openai_auth") is True:
            key = auth_key
        col.add(pid, _text(entry.get("base_url")), key, protocol, wanted.get(pid, []))
    if "openai" not in providers and (selected == "openai" or "openai" in wanted):
        base = _text(cfg.get("openai_base_url")) or "https://api.openai.com/v1"
        col.add("openai", base, auth_key or _text(environ.get("OPENAI_API_KEY")), "openai-responses",
                wanted.get("openai", []))
    return list(col.items.values()), col.skipped


# --------------------------------------------------------------------------- OpenCode

_OC_DEFAULT_URL = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com/v1",
                   "deepseek": "https://api.deepseek.com"}


def _opencode_protocol(pid: str, entry: dict) -> str:
    """OpenCode provider -> 协议：看 npm/package（@ai-sdk/anthropic、openai、openai-compatible），
    没写时内置 anthropic/openai 各按本家协议，其余按 OpenAI 兼容（chat）。"""
    pkg = _text(entry.get("npm")) or _text(entry.get("package"))
    if "anthropic" in pkg:
        return "anthropic"
    if pkg.endswith("/openai") or pkg.endswith("openai-responses"):
        return "openai-responses"
    if pkg:
        return "openai-chat"
    return {"anthropic": "anthropic", "openai": "openai-responses"}.get(pid, "openai-chat")


def detect_opencode(root: Path, environ: Mapping[str, str], self_ports: set[int], disabled=frozenset()):
    """OpenCode：opencode.json / opencode.jsonc 的 provider（兼容新文档 providers/settings 写法）。

    密钥：``options.apiKey``（可写 ``{env:VAR}``）；没有则取 auth.json 里同名条目的 ``key``（type=api）。
    地址：``options.baseURL``；内置 anthropic/openai/deepseek 没写时用官方地址。
    模型：provider.models 的键，加顶层 model / small_model（形如 ``provider/model``）。
    """
    from .scanner import SkipFile
    cfg_files = [root / ".config/opencode/opencode.json", root / ".config/opencode/opencode.jsonc"]
    auth_path = root / ".local/share/opencode/auth.json"
    auth: dict = {}
    # 取消勾选的文件（含 auth.json、二选一的 json/jsonc）不读取
    cfg_files = [p for p in cfg_files if "~/" + p.relative_to(root).as_posix() not in disabled]
    if "~/.local/share/opencode/auth.json" in disabled:
        auth_path = root / ".local/share/opencode/auth.json.disabled-not-read"
    if auth_path.is_file():
        try:
            auth = _load_json(auth_path)
        except SkipFile:
            auth = {}
    parsed, skipped = [], []
    for path in (p for p in cfg_files if p.is_file()):
        display = "~/" + path.relative_to(root).as_posix()
        try:
            cfg = _load_json(path, jsonc=path.suffix == ".jsonc")
        except SkipFile as exc:
            skipped.append({"file": display, "reason": str(exc)})
            continue
        col = _Collector("opencode", display, _mtime(path, auth_path), self_ports)
        block = cfg.get("provider") if isinstance(cfg.get("provider"), dict) else cfg.get("providers")
        block = block if isinstance(block, dict) else {}
        named: dict[str, list[str]] = {}
        for ref in (cfg.get("model"), cfg.get("small_model")):
            if isinstance(ref, str) and "/" in ref:
                pid, _, name = ref.partition("/")
                named.setdefault(pid, []).append(name)
        for pid, entry in block.items():
            if not isinstance(entry, dict):
                continue
            opts = entry.get("options") if isinstance(entry.get("options"), dict) else entry.get("settings")
            opts = opts if isinstance(opts, dict) else {}
            base = _resolve_file_ref(opts.get("baseURL"), environ, root, path.parent) or _OC_DEFAULT_URL.get(pid, "")
            # ``{file:...}`` 读文件；取不到则回退 auth.json
            key = _resolve_file_ref(opts.get("apiKey"), environ, root, path.parent)
            if not key and isinstance(auth.get(pid), dict) and auth[pid].get("type") == "api":
                key = _text(auth[pid].get("key"))
            mdl = entry.get("models") if isinstance(entry.get("models"), dict) else {}
            names = [(v.get("id") or v.get("modelID") or k) if isinstance(v, dict) else k for k, v in mdl.items()]
            col.add(pid, base, key, _opencode_protocol(pid, entry), names + named.get(pid, []))
        parsed.extend(col.items.values())
        skipped.extend(col.skipped)
    return parsed, skipped


# --------------------------------------------------------------------------- Qwen Code

def detect_qwen(root: Path, environ: Mapping[str, str], self_ports: set[int], disabled=frozenset()):
    """千问代码助手：settings.json 的 modelProviders（openai / anthropic）+ env 块 + ~/.qwen/.env。

    密钥：条目 ``envKey``（缺省 OPENAI_API_KEY / ANTHROPIC_API_KEY）依次在 settings.env、.env、进程环境里找。
    协议：openai 项 -> openai-chat（``wireApi: responses`` -> openai-responses）；anthropic 项 -> anthropic；
    gemini / vertex-ai 等不支持，跳过并记原因。没有 modelProviders 时用 .env 里 OPENAI_API_KEY /
    OPENAI_BASE_URL / OPENAI_MODEL（及 settings 的 model.name）。
    """
    set_path, env_path = root / ".qwen" / "settings.json", root / ".qwen" / ".env"
    # 取消勾选的文件不读取（也不参与显示名与修改时间）
    if "~/.qwen/settings.json" in disabled:
        set_path = root / ".qwen" / "settings.json.disabled-not-read"
    if "~/.qwen/.env" in disabled:
        env_path = root / ".qwen" / ".env.disabled-not-read"
    display = "~/.qwen/settings.json" if set_path.is_file() else "~/.qwen/.env"
    data = _load_json(set_path) if set_path.is_file() else {}
    dotenv = _load_dotenv(env_path) if env_path.is_file() else {}
    inline = data.get("env") if isinstance(data.get("env"), dict) else {}
    col = _Collector("qwen-code", display, _mtime(set_path, env_path), self_ports)

    def lookup(name: str) -> str:
        for source in (inline, dotenv, environ):
            if _text(source.get(name)):
                return _resolve(source[name], environ)
        return ""

    model_name = data.get("model", {}).get("name") if isinstance(data.get("model"), dict) else None
    providers = data.get("modelProviders") if isinstance(data.get("modelProviders"), dict) else {}
    for kind, entries in providers.items():
        if kind not in ("openai", "anthropic"):
            col.skip(t("{kind}：暂不支持的供应商类型", kind=kind))
            continue
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            default_key = "OPENAI_API_KEY" if kind == "openai" else "ANTHROPIC_API_KEY"
            default_url = lookup("OPENAI_BASE_URL") if kind == "openai" else "https://api.anthropic.com"
            base = _resolve(entry.get("baseUrl"), environ) or default_url
            protocol = "anthropic" if kind == "anthropic" else (
                "openai-responses" if _text(entry.get("wireApi")).lower() == "responses" else "openai-chat")
            col.add(f"{kind}:{_text(entry.get('id')) or '?'}", base, lookup(_text(entry.get("envKey")) or default_key),
                    protocol, [entry.get("id")])
    if not providers and lookup("OPENAI_API_KEY"):
        col.add("openai", lookup("OPENAI_BASE_URL") or "https://api.openai.com/v1", lookup("OPENAI_API_KEY"),
                "openai-chat", [lookup("OPENAI_MODEL") or model_name])
    return list(col.items.values()), col.skipped


DETECTORS: dict[str, Callable] = {"claude-code": detect_claude, "codex": detect_codex,
                                  "opencode": detect_opencode, "qwen-code": detect_qwen}


def default_tool_paths(root: Path | None = None) -> list[dict]:
    """列出存在的默认工具配置文件，供路径列表展示（不存在的不出现）。

    Returns:
        ``[{"path": "~/.codex/config.toml", "tool": "codex", "label": "Codex", "exists": True,
        "files": 1, "source": "default-tool"}]``
    """
    root = root or tools_root()
    return [{"path": "~/" + rel, "tool": tool, "label": t(label), "exists": True, "files": 1,
             "source": "default-tool"}
            for tool, label, rels in TOOL_FILES for rel in rels if (root / rel).is_file()]


def runnable_tools(disabled: "set[str] | frozenset[str]" = frozenset(), root: Path | None = None) -> set[str]:
    """真正会被扫描（会读文件）的工具集合：存在至少一份**已勾选**的非 auth.json 配置文件。

    只有登录文件（auth.json）或配置文件全部取消勾选的工具不会扫描。扫描入口、启用来源计数与
    ``scan_tools`` 共用本判断，保证口径一致。
    """
    root = root or tools_root()
    return {tool for tool, _label, rels in TOOL_FILES
            if any((root / r).is_file() and "~/" + r not in disabled for r in rels if not r.endswith("auth.json"))}


def scan_tools(self_ports: set[int], environ: Mapping[str, str] | None = None, root: Path | None = None,
               disabled: "set[str] | frozenset[str]" = frozenset()):
    """对存在默认配置的工具运行探测器。

    ``disabled`` 是未勾选启用的显示路径（如 ``~/.codex/config.toml``）。
    返回的路径信息不含被取消勾选的条目；某工具除 auth.json 外的存在文件全部被取消勾选时，整个工具不扫描
    （探测器会同时读取同一工具的多个文件，故按工具为单位生效）。

    单个工具解析失败（文件损坏等）只记入 skipped，不影响其余工具与普通扫描路径。

    Returns:
        (ParsedFile 列表, skipped 列表, 路径信息列表)
    """
    from .scanner import SkipFile
    root = root or tools_root()
    environ = os.environ if environ is None else environ
    infos = [i for i in default_tool_paths(root) if i["path"] not in disabled]
    runnable = runnable_tools(disabled, root)
    parsed, skipped = [], []
    for tool, _label, rels in TOOL_FILES:
        if tool not in runnable:
            if tool in {i["tool"] for i in infos} and not any(
                    (root / r).is_file() and "~/" + r not in disabled for r in rels if not r.endswith("auth.json")) \
                    and any((root / r).is_file() for r in rels if not r.endswith("auth.json")):
                infos = [i for i in infos if i["tool"] != tool]   # 该工具的配置文件都被取消勾选，连带其登录文件不列出
            continue   #
        try:
            found, bad = DETECTORS[tool](root, environ, self_ports, disabled=disabled)
            parsed.extend(found)
            skipped.extend(bad)
        except SkipFile as exc:
            skipped.append({"file": next("~/" + r for r in rels if (root / r).is_file()), "reason": str(exc)})
        except Exception:   # noqa: BLE001 — 探测器的意外错误不得中断整个扫描；不带异常文字以防泄露
            skipped.append({"file": next("~/" + r for r in rels if (root / r).is_file()), "reason": t("解析失败")})
    return parsed, skipped, infos
