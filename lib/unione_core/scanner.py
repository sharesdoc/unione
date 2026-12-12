"""扫描器 M04：把 settings.json.<后缀> 读成供应商与大模型，去重合并，新增项直接生效（不再有“待确认”）。

结构（解析与合并都是纯函数，便于用夹具反复验证 ）::

    list_files(paths)   列出候选文件并按跳过规则筛出 skipped（读目录，不读文件内容）
    parse_one(data, rel) 单个文件的 JSON 对象 -> ParsedFile；不合规抛 SkipFile(原因)
    merge(config, secrets, parsed, report)  内存里算出完整新状态与报告，无副作用
    default_assign(config, model_ids)       新发现的大模型按档位给默认归属（追加在服务末尾）
    scan(paths)         备份 -> 读文件 -> merge -> 一次性提交（store._update_pair）
    set_paths / get_paths_info              扫描路径的记住与查询
    confirm_provider / confirm_model        已废弃的空操作（仅为外部调用兼容保留）
    first_scan / register_install_step      首次启动自动扫描一次（scan.first_scan_done 幂等）

约定:
    * 密钥只进 secrets.json，绝不出现在报告、异常文字、日志里；报告写入 ``scan.last_report``。
    * 新发现的大模型直接生效并按默认归属入路由；同步到网关由调用方在
      scan 返回后触发 ``sync.reconcile``，本模块不依赖同步器。
    * 失败统一抛 :class:`ScanError`，``code`` 供外壳映射 HTTP 状态/退出码：

      ============== ==================================== ==========
      code           含义                                 建议
      ============== ==================================== ==========
      busy           另一个扫描正在进行                     409
      backup_failed  扫描前备份失败，已终止，配置不变          500
      not_found      供应商/大模型 id 不存在                 404
      invalid_paths  扫描路径列表不合法                      422
      no_paths       没有启用的扫描路径（全部取消勾选）        422
      failed         合并结果校验失败等其它错误（配置不变）     500
      ============== ==================================== ==========

    版本冲突（expected_revision 不符）直接抛 ``store.ConflictError``（409 conflict）。
"""

from __future__ import annotations

from .i18n import t

import copy
import json
import os
import re
import secrets as _rand
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from . import models, store, tool_detectors

DEFAULT_PATHS = (models.default_scan_path(),) # 默认扫描路径；UNIONE_SCAN_DEFAULT 可覆盖
FILE_PREFIX = "settings.json"
DISABLED_DIR = "disabled"
UNIONE_SUFFIX = "unione"  # 使用方配置，读它会造成自己调自己
MAX_FILE_BYTES = 1024 * 1024  # 超大文件不可能是 settings，直接跳过避免读爆内存

TIERS = ("opus", "sonnet", "haiku")  # 档位的固定顺序
TIER_SERVICE = {"opus": "unione-max", "sonnet": "unione-mid", "haiku": "unione-min"} #
# 档位来源：环境变量 -> 档位；其余来源（ANTHROPIC_MODEL、子代理、availableModels）无档位，只进 unione。
_ENV_TIER = (("ANTHROPIC_DEFAULT_OPUS_MODEL", "opus"), ("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet"),
             ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "haiku"))
# 收集顺序固定，使同一文件内大模型顺序稳定（默认归属追加顺序随之稳定）。
_MODEL_SOURCES = (("ANTHROPIC_MODEL", None), ("ANTHROPIC_DEFAULT_OPUS_MODEL", "opus"),
                  ("ANTHROPIC_DEFAULT_SONNET_MODEL", "sonnet"), ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "haiku"),
                  ("CLAUDE_CODE_SUBAGENT_MODEL", None))
# 虚拟名：Claude Code 内部别名，不是真实大模型，不收（“auto 这类虚拟名”）。
VIRTUAL_NAMES = frozenset({"auto", "default", "best", "opusplan", "inherit", "opus", "sonnet", "haiku"})
_ONE_M = re.compile(r"\[1m\]$", re.IGNORECASE)
_NAME_BAD = re.compile(r"[^a-z0-9_-]")


class ScanError(RuntimeError):
    """扫描/确认失败。

    Attributes:
        code: 机器可读原因，见模块文档；
        message 不含任何密钥或地址原文。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SkipFile(Exception):
    """单个文件不合规，计入 skipped；``args[0]`` 是写入报告的原因（不含地址/密钥）。"""


# --------------------------------------------------------------------------- 数据结构

@dataclass
class ParsedModel:
    """一个文件里解析出的大模型：名称（已去 [1m]）、上下文上限、来源档位。"""

    name: str
    context_tokens: int | None
    tiers: set[str] = field(default_factory=set)


@dataclass
class ParsedFile:
    """一个文件的解析结果。api_key 仅在内存里传递，不进报告。"""

    rel: str            # 文件名（settings.json.<后缀>），写入 provider.source_files
    display: str        # 报告里用的完整路径（含用户给的路径前缀）
    suffix: str         # 后缀，作为新供应商默认名字
    base_url: str       # 访问地址原值
    api_key: str
    models: list[ParsedModel]
    # 默认工具探测器产出的供应商会带上协议、名称提示与修改时间；
    # settings.json.<后缀> 文件保持默认值（anthropic、名称取后缀）。
    protocol: str = "anthropic"
    name_hint: str = ""     # 供应商名提示（如 deepseek）；空则取 suffix
    mtime_ns: int = 0       # 来源文件修改时间，用于与其它文件一起按“最新者为准”排序
    # 密钥的鉴权写法。来自 ANTHROPIC_AUTH_TOKEN 记 bearer，来自 ANTHROPIC_API_KEY
    # 记 x-api-key；OpenAI 协议恒为 bearer。只是来源声明，启动后的检测会以实测结果为准。
    auth_style: str = "x-api-key"


@dataclass
class Candidate:
    """list_files 找到的一个待解析文件。"""

    path: Path
    rel: str
    display: str
    suffix: str


@dataclass
class ScanReport:
    """扫描报告（结构同 的 report，另加 pending 汇总与 backup_id）。

    ``backup_id`` 仅内部使用，``to_dict`` 不输出；整份报告不含密钥。
    """

    paths: list[dict] = field(default_factory=list)       # [{path, exists, files}]
    added: dict = field(default_factory=lambda: {"providers": [], "models": []})
    refreshed: dict = field(default_factory=lambda: {"providers": [], "models": []})
    unchanged: dict = field(default_factory=lambda: {"providers": [], "models": []})
    skipped: list[dict] = field(default_factory=list)     # [{file, reason}]
    conflicts: list[dict] = field(default_factory=list)   # [{provider, note}]
    pending: dict = field(default_factory=lambda: {"providers": 0, "models": 0})  # 合并后全部待确认数量
    # 一行总结用的统计（扫描目录数、配置文件数、发现的供应商数、大模型数）
    stats: dict = field(default_factory=lambda: {"dirs": 0, "files": 0, "providers": 0, "models": 0})
    backup_id: str | None = None
    # 合并后需要立即复测的“旧项”大模型 id（本次没被扫到的旧供应商名下已启用模型，以及本次扫到的供应商名下
    # 已启用但本次文件里没出现的模型）。只给调用方触发探测用，不进 to_dict（不落盘、不对外）。
    retest: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """返回可 JSON 化、可写入 scan.last_report 的字典（不含 backup_id）。"""
        return {"paths": copy.deepcopy(self.paths), "added": copy.deepcopy(self.added),
                "refreshed": copy.deepcopy(self.refreshed), "unchanged": copy.deepcopy(self.unchanged),
                "skipped": copy.deepcopy(self.skipped), "conflicts": copy.deepcopy(self.conflicts),
                "pending": dict(self.pending), "stats": dict(self.stats)}


# --------------------------------------------------------------------------- 列文件

def _expand(path: str) -> Path:
    """展开 ``~`` 得到实际目录；记住的路径仍保存用户写的原样。"""
    return Path(os.path.expanduser(path))


def _skip_reason(name: str) -> str | None:
    """按文件名判断是否直接跳过；返回原因，可解析返回 None。"""
    if name == FILE_PREFIX or name == FILE_PREFIX + ".":
        return t("无后缀的 settings.json，不是供应商配置")
    if name[len(FILE_PREFIX) + 1:] == UNIONE_SUFFIX:
        return t("settings.json.unione 是使用方配置，读取会造成自己调自己")
    return None


def _mtime_ns(path: Path) -> int:
    """文件最后修改时间（纳秒，跟随符号链接取真实文件）；读不到时按 0（最旧）处理，不抛错。

    """
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def list_files(paths: list[str]) -> tuple[list[Candidate], list[dict], list[dict]]:
    """枚举各路径下的 settings.json* 文件并应用文件名跳过规则。

    只看每个路径的顶层文件，以及顶层 ``disabled/`` 子目录里的文件（后者一律跳过并列出）。
    路径不存在或不是目录：报告 ``exists=false``，其余路径继续，不抛错。
    多个路径指向同一文件时只处理一次。

    Args:
        paths: 用户记住的路径列表（可含 ``~``）。

    Returns:
        (待解析文件按“最后修改时间升序、相同再按文件名字母序、再同名按路径顺序”排好——排在后面者
        合并时覆盖前面者，即同一访问地址以修改时间最新者为准，；
        skipped 列表, 路径信息列表)
    """
    candidates: list[tuple[int, str, int, Candidate]] = []
    skipped: list[dict] = []
    infos: list[dict] = []
    seen: set[str] = set()
    for index, given in enumerate(paths):
        directory = _expand(given)
        base = given if given.endswith("/") else given + "/"
        info = {"path": given, "exists": directory.is_dir(), "files": 0}
        infos.append(info)
        if not info["exists"]:
            continue
        for sub, in_disabled in ((directory, False), (directory / DISABLED_DIR, True)):
            try:
                names = sorted(n for n in os.listdir(sub) if n == FILE_PREFIX or n.startswith(FILE_PREFIX + "."))
            except OSError:
                continue
            for name in names:
                full = sub / name
                if not full.is_file():
                    continue
                real = os.path.realpath(full)
                if real in seen:
                    continue
                seen.add(real)
                info["files"] += 1
                rel = f"{DISABLED_DIR}/{name}" if in_disabled else name
                display = base + rel
                reason = t("位于 disabled/ 目录下，已停用") if in_disabled else _skip_reason(name)
                if reason:
                    skipped.append({"file": display, "reason": reason})
                    continue
                candidates.append((_mtime_ns(full), name, index,
                                   Candidate(full, name, display, name[len(FILE_PREFIX) + 1:])))
    # 先按 mtime（纳秒，统一精度）升序，相同再按文件名字母序，
    # 使“后处理者覆盖”即满足“mtime 最新者为准，相同取文件名靠后者”。
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in candidates], skipped, infos


# --------------------------------------------------------------------------- 解析

def _clean_name(raw: object) -> tuple[str, bool] | None:
    """规范化一个大模型名：去空白，去末尾 ``[1m]`` 并标记 1M；冒号原样；虚拟名返回 None。"""
    if not isinstance(raw, str):
        return None
    name = raw.strip()
    one_m = bool(_ONE_M.search(name))
    if one_m:
        name = _ONE_M.sub("", name).strip()
    if not name or name.lower() in VIRTUAL_NAMES:
        return None
    return name, one_m


def _positive_int(value: object) -> int | None:
    """把环境变量里的上限解析为正整数；非法返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number >= 1 else None
    return None


def parse_one(data: object, rel: str, display: str | None = None) -> ParsedFile:
    """把一个 settings.json.<后缀> 的 JSON 内容解析为 :class:`ParsedFile`。

    规则：地址取 env.ANTHROPIC_BASE_URL；密钥取 ANTHROPIC_AUTH_TOKEN，没有则取
    ANTHROPIC_API_KEY；大模型名收集 ANTHROPIC_MODEL、三档默认、CLAUDE_CODE_SUBAGENT_MODEL、
    availableModels（去重）；``[1m]`` 去掉并记 1M，冒号保留，虚拟名不收；上下文上限取
    CLAUDE_CODE_MAX_CONTEXT_TOKENS，否则按 [1m]，都没有为 None。

    Raises:
        SkipFile: 内容不是对象、缺地址/密钥、地址无效（原因不含地址与密钥）。
    """
    if not isinstance(data, dict):
        raise SkipFile(t("内容不是 JSON 对象"))
    env = data.get("env")
    env = env if isinstance(env, dict) else {}

    def text(key: str) -> str:
        value = env.get(key)
        return value.strip() if isinstance(value, str) else ""

    url = text("ANTHROPIC_BASE_URL")
    if not url:
        raise SkipFile(t("缺少访问地址（env.ANTHROPIC_BASE_URL）"))
    token, plain = text("ANTHROPIC_AUTH_TOKEN"), text("ANTHROPIC_API_KEY")
    api_key = token or plain
    if not api_key:
        raise SkipFile(t("缺少密钥（ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY）"))
    auth_style = "bearer" if token else "x-api-key"   #
    try:
        models.normalize_url(url)
    except models.ValidationError:
        raise SkipFile(t("访问地址无效（需 http/https 且不含用户信息）")) from None

    file_context = _positive_int(env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS"))
    found: dict[str, ParsedModel] = {}
    flagged_1m: set[str] = set()

    def collect(raw: object, tier: str | None) -> None:
        cleaned = _clean_name(raw)
        if cleaned is None:
            return
        name, one_m = cleaned
        item = found.setdefault(name, ParsedModel(name, None))
        if tier:
            item.tiers.add(tier)
        if one_m:
            flagged_1m.add(name)

    for key, tier in _MODEL_SOURCES:
        collect(env.get(key), tier)
    available = data.get("availableModels")
    if isinstance(available, list):
        for raw in available:
            collect(raw, None)
    for name, item in found.items():
        item.context_tokens = file_context or (1_000_000 if name in flagged_1m else None)
    suffix = rel.rsplit("/", 1)[-1][len(FILE_PREFIX) + 1:]
    return ParsedFile(rel, display or rel, suffix, url, api_key, list(found.values()), auth_style=auth_style)


def _read_candidates(candidates: list[Candidate]) -> tuple[list[ParsedFile], list[dict]]:
    """读取并解析候选文件；单个文件失败只计入 skipped，不影响其余文件。"""
    parsed: list[ParsedFile] = []
    skipped: list[dict] = []
    for item in candidates:
        try:
            if item.path.stat().st_size > MAX_FILE_BYTES:
                raise SkipFile(t("文件过大，不像 settings 配置"))
            try:
                with item.path.open("r", encoding="utf-8") as stream:
                    data = json.load(stream)
            except (json.JSONDecodeError, UnicodeError):
                raise SkipFile(t("JSON 解析失败")) from None
            except OSError:
                raise SkipFile(t("文件无法读取")) from None
            pf = parse_one(data, item.rel, item.display)
            pf.mtime_ns = _mtime_ns(item.path)   #
            parsed.append(pf)
        except SkipFile as exc:
            skipped.append({"file": item.display, "reason": str(exc)})
    return parsed, skipped


# --------------------------------------------------------------------------- 合并

def _unique_id(prefix: str, nbytes: int, used: set[str]) -> str:
    """生成不与已有 id 冲突的随机 id（p_ 8 位 / m_ 10 位十六进制）。"""
    while True:
        value = prefix + _rand.token_hex(nbytes)
        if value not in used:
            used.add(value)
            return value


def _provider_name(suffix: str, used: set[str]) -> str:
    """由文件后缀得到唯一的供应商名：小写化、非法字符换 ``-``、截 32 位；冲突追加 ``-2``、``-3``…"""
    base = _NAME_BAD.sub("-", suffix.lower()) if re.search(r"[a-z0-9]", suffix.lower()) else "provider"
    base = base[:32]
    name, number = base, 1
    while name in used:
        number += 1
        tail = f"-{number}"
        name = base[:32 - len(tail)] + tail
    used.add(name)
    return name


def _model_params(protocol: str, context_tokens: int | None) -> dict:
    """新大模型的参数：键集合须与协议一致。"""
    params = {"context_tokens": context_tokens, "max_output_tokens": None, "timeout_seconds": None}
    if models.is_chat_protocol(protocol):   #
        params["use_chat_completions_api"] = True
    return params


def merge(config: dict, secrets: dict, parsed: list[ParsedFile], report: ScanReport | None = None,
          now: str | None = None) -> tuple[dict, dict, ScanReport]:
    """把解析结果去重合并进现有配置（纯函数：不改入参，不读写任何文件）。

    身份键：供应商 = 规范化访问地址 + 密钥；大模型 = 供应商 + 大模型名。``parsed`` 须已按 ``list_files`` 的顺序（mtime 升序、相同按文件名字母序），
    同一身份（访问地址 + 密钥）的多个文件以后者为准（即 mtime 最新者）；同地址不同密钥是不同供应商。
    已有的：只用文件值刷新访问地址原值、密钥、上下文（文件没给上下文则保留现值）；名称、协议、
    参数其余项、启停、归属、顺序一律不动。新出现的：``review=pending``，供应商名优先取该地址记下的用户名字（scan.name_anchors），否则取文件后缀。
    不碰 routes：待确认项不进任何大模型服务。

    Args:
        config: 现有 config.json 内容；secrets: 现有 secrets.json 内容。
        parsed: parse_one 的结果列表（有序）。
        report: 预先填好 paths/skipped 的报告；省略则新建。
        now: 时间戳（测试注入）；省略取当前 UTC。

    Returns:
        (新 config, 新 secrets, 填好 added/refreshed/unchanged/conflicts/pending 的报告)
    """
    config, secrets = copy.deepcopy(config), copy.deepcopy(secrets)
    report = report or ScanReport()
    stamp = now or models.utc_now()
    providers: list[dict] = config["providers"]
    model_list: list[dict] = config["models"]
    # 身份键 = (规范化地址, 密钥)；同地址不同密钥是不同供应商
    by_key = {(models.normalize_url(p["base_url"]), secrets["providers"].get(p["id"], {}).get("api_key")): p for p in providers}
    by_model = {(m["provider_id"], m["name"]): m for m in model_list}
    used_pids = {p["id"] for p in providers}
    used_mids = {m["id"] for m in model_list}
    used_names = {p["name"] for p in providers}
    # 合并前快照：用于判断“是否真的被刷新”（比较终值，避免后者覆盖前者时重复计数）。
    orig_provider = {p["id"]: (p["base_url"], secrets["providers"].get(p["id"], {}).get("api_key")) for p in providers}
    orig_context = {m["id"]: m["params"].get("context_tokens") for m in model_list}
    added_p: dict[str, dict] = {}
    added_m: dict[str, dict] = {}
    touched_p: dict[str, dict] = {}   # 本次文件里出现过的已有/新供应商 id -> provider
    touched_m: dict[str, dict] = {}

    for pf in parsed:
        key = (models.normalize_url(pf.base_url), pf.api_key)
        provider = by_key.get(key)
        if provider is None:
            pid = _unique_id("p_", 4, used_pids)
            # 该地址记过用户起的名字（改名/手动添加，含供应商已删除）就用它，被占用时照常加后缀
            provider = {"id": pid, "name": _provider_name(models.anchored_name(config, pf.base_url) or pf.name_hint or pf.suffix, used_names),
                        "base_url": pf.base_url, "secret_ref": f"provider:{pid}",
                        "protocol": pf.protocol,  # 工具探测器带协议
                        "enabled": True,
                        # 来源声明的鉴权写法；未经检测确认（auth_verified=False）
                        "auth_style": pf.auth_style if pf.protocol == "anthropic" else "bearer",
                        "auth_verified": pf.protocol != "anthropic",
                        "review": "confirmed",  # 扫描产物直接生效
 "source_files": [], "created_at": stamp, "updated_at": stamp}
            providers.append(provider)
            by_key[key] = provider
            secrets["providers"][pid] = {"api_key": pf.api_key}
            added_p[pid] = provider
        else:
            # 同一身份（地址与密钥都相同）：只刷新地址原文；密钥相同无需改，鉴权写法保持
            provider["base_url"] = pf.base_url
        touched_p[provider["id"]] = provider
        if pf.rel not in provider.setdefault("source_files", []):
            provider["source_files"].append(pf.rel)
        for pm in pf.models:
            model = by_model.get((provider["id"], pm.name))
            if model is None:
                mid = _unique_id("m_", 5, used_mids)
                model = {"id": mid, "provider_id": provider["id"], "name": pm.name,
                         "params": _model_params(provider["protocol"], pm.context_tokens),
                         "enabled": True, "review": "confirmed",  #
                         "tier_hints": [t for t in TIERS if t in pm.tiers]}
                model_list.append(model)
                by_model[(provider["id"], pm.name)] = model
                added_m[mid] = model
            else:
                if pm.context_tokens is not None:
                    model["params"]["context_tokens"] = pm.context_tokens
            touched_m[model["id"]] = model

    name_of = {p["id"]: p["name"] for p in providers}
    for pid, provider in touched_p.items():
        entry = {"id": pid, "name": provider["name"]}
        if pid in added_p:
            report.added["providers"].append(entry)
            continue
        changed = []
        base, key_before = orig_provider[pid]
        if provider["base_url"] != base:
            changed.append("base_url")
        if secrets["providers"][pid]["api_key"] != key_before:
            changed.append("api_key")
        if changed:
            provider["updated_at"] = stamp
            report.refreshed["providers"].append({**entry, "changed": changed})
        else:
            report.unchanged["providers"].append(entry)
    for mid, model in touched_m.items():
        entry = {"id": mid, "name": model["name"], "provider_name": name_of[model["provider_id"]]}
        if mid in added_m:
            report.added["models"].append(entry)
        elif model["params"].get("context_tokens") != orig_context[mid]:
            report.refreshed["models"].append({**entry, "changed": ["context_tokens"]})
        else:
            report.unchanged["models"].append(entry)
    # 取消“确认”，新发现的大模型直接按原确认时的默认归属入路由
    #（加入 unione，并按 tier_hints 加入档位服务）；已存在的大模型归属已定，不再动。
    default_assign(config, list(added_m))
    # 本次没被扫到的旧项要立即复测。新增的项不算旧项；已停用的供应商/大模型不测。
    report.retest = [m["id"] for m in model_list
                     if m["id"] not in added_m and m["id"] not in touched_m and m.get("enabled")
                     and m["provider_id"] in orig_provider
                     and next(p for p in providers if p["id"] == m["provider_id"]).get("enabled")]
    report.pending = {"providers": 0, "models": 0}  # 字段仅为兼容保留，恒为 0
    return config, secrets, report


def default_assign(config: dict, model_ids: list[str]) -> list[dict]:
    """确认时的默认归属：全部加入 ``unione``，再按 tier_hints 加入对应档位服务，追加在末尾不重复。

    opus -> unione-max，sonnet -> unione-mid，haiku -> unione-min；tier_hints 为空只进 unione。
    原地修改 ``config["routes"]``。

    Returns:
        ``[{"model_id", "services": [本次实际被加入的服务名]}]``，按 model_ids 顺序；已在服务里的不重复也不列出。
    """
    by_id = {m["id"]: m for m in config["models"]}
    result = []
    for mid in model_ids:
        wanted = ["unione"] + [TIER_SERVICE[t] for t in TIERS if t in by_id[mid].get("tier_hints", [])]
        added = []
        for service in wanted:
            if mid not in config["routes"][service]:
                config["routes"][service].append(mid)
                added.append(service)
        result.append({"model_id": mid, "services": added})
    return result


# --------------------------------------------------------------------------- 扫描入口

def normalize_paths(paths: object) -> list[str]:
    """校验并整理扫描路径：去首尾空白、丢空项、去重、保持顺序；至少 1 项。

    Raises:
        ScanError: ``invalid_paths``，不是字符串列表或整理后为空。
    """
    if not isinstance(paths, (list, tuple)) or not all(isinstance(p, str) for p in paths):
        raise ScanError("invalid_paths", t("扫描路径必须是字符串列表"))
    result: list[str] = []
    for item in paths:
        item = item.strip()
        if item and item not in result:
            result.append(item)
    if not result:
        raise ScanError("invalid_paths", t("至少需要一个扫描路径"))
    return result


@contextmanager
def _scan_lock(home: str | os.PathLike[str] | None) -> Iterator[None]:
    """扫描互斥锁（run/scan.lock，不等待）：被占用时抛 ScanError('busy')（并发扫描 409）。"""
    lock = store.home_path(home) / "run" / "scan.lock"
    guard = store._file_lock(lock, timeout=0)
    try:
        guard.__enter__()  # 只有“拿锁超时”才算 busy；正文里的版本冲突(ConflictError)须原样抛出
    except store.ConflictError:
        raise ScanError("busy", t("另一个扫描正在进行")) from None
    try:
        yield
    finally:
        guard.__exit__(None, None, None)


def _disabled_set(scan_cfg: dict) -> set[str]:
    """配置里未勾选“启用”的路径集合（旧配置没有该键时为空）。"""
    return set(scan_cfg.get("disabled_paths") or [])


def _known_tool_paths() -> set[str]:
    """四种工具默认配置文件的显示路径全集（``~/.codex/config.toml`` 等），不论文件是否存在。"""
    return {"~/" + rel for _t, _l, rels in tool_detectors.TOOL_FILES for rel in rels}


def count_enabled_sources(home: str | os.PathLike[str] | None = None, default_tools: bool = True) -> int:
    """记住的路径与（存在的）默认工具配置文件里，已勾选启用的条目数；0 表示“没有启用的扫描路径”。


    Args:
        home: 数据目录。
        default_tools: 是否把默认工具配置条目计入。
    """
    cfg = store.read(home)["scan"]
    disabled = _disabled_set(cfg)
    count = sum(1 for p in cfg["paths"] if p not in disabled)
    if default_tools:
        # 只算真正会被扫描的工具（只有 auth.json 的不算）
        runnable = tool_detectors.runnable_tools(disabled)
        count += sum(1 for i in tool_detectors.default_tool_paths()
                     if i["path"] not in disabled and i["tool"] in runnable)
    return count


def _layout(infos: list[dict], names: list[str]) -> list[tuple[dict, list[str]]]:
    """把路径信息与文件显示名整理成“目录 -> 文件列表”两层结构（供事件与统计共用）。

    普通扫描路径各是一层目录，名下文件按显示路径前缀归属（嵌套路径只归第一个）；默认工具配置文件
    （``source == "default-tool"``）按所在目录（如 ``~/.codex/``）归并成一层。

    Returns:
        ``[({"path", "exists"}, [文件显示路径…])]``，按路径列表原顺序，随后是工具目录。
    """
    layout: list[tuple[dict, list[str]]] = []
    used: set[str] = set()
    tool_dirs: dict[str, list[str]] = {}
    for info in infos:
        if info.get("source") == "default-tool":
            tool_dirs.setdefault(info["path"].rsplit("/", 1)[0] + "/", []).append(info["path"])
            used.add(info["path"])
            continue
        base = info["path"] if info["path"].endswith("/") else info["path"] + "/"
        files = [n for n in names if n.startswith(base) and n not in used]
        used.update(files)
        layout.append(({"path": info["path"], "exists": bool(info.get("exists"))}, files))
    for directory, files in tool_dirs.items():
        layout.append(({"path": directory, "exists": True}, files))
    return layout


def _emit_listing(emit: Callable[[dict], None], layout: list[tuple[dict, list[str]]],
                  parsed: list[ParsedFile], skipped: list[dict]) -> None:
    """按“目录 -> 文件 -> 供应商 -> 大模型”的层次逐条产出扫描事件（不含密钥与地址）。

    事件字段：``kind``（dir/file/note/provider/model）、``path``/``name`` 等。
    ``note`` 是文件被跳过或部分条目被跳过的原因（原因文字由解析器保证不含密钥）。
    """
    by_file: dict[str, list[ParsedFile]] = {}
    for pf in parsed:
        by_file.setdefault(pf.display, []).append(pf)
    reasons: dict[str, list[str]] = {}
    for item in skipped:
        reasons.setdefault(item["file"], []).append(item["reason"])
    for directory, files in layout:
        emit({"kind": "dir", "path": directory["path"], "exists": directory["exists"], "files": len(files)})
        for name in files:
            pfs, why = by_file.get(name, []), reasons.get(name, [])
            emit({"kind": "file", "path": name, "status": "parsed" if pfs else ("skipped" if why else "read")})
            for reason in why:
                emit({"kind": "note", "path": name, "text": reason})
            for pf in pfs:
                label = pf.name_hint or pf.suffix
                emit({"kind": "provider", "name": label, "path": name})
                for pm in pf.models:
                    emit({"kind": "model", "name": pm.name, "provider": label, "path": name})


def scan(paths: list[str] | None = None, home: str | os.PathLike[str] | None = None,
         expected_revision: int | None = None, mark_first_done: bool = False,
         remember_paths: bool = True, default_tools: bool = True,
         on_event: Callable[[dict], None] | None = None) -> ScanReport:
    """执行一次扫描：备份 -> 读文件 -> 去重合并 -> 一次性提交。

    ``paths`` 省略时用已记住的 scan.paths 中**已勾选启用**的那些；显式给出时扫描后一并记住，
    且不受勾选影响。默认工具配置文件中被取消勾选的不扫描。
    备份失败终止，配置完全不变（不读文件、不合并）。结果同时存入 ``scan.last_report`` 与
    ``scan.last_scan_at``。不改策略、端口、访问密钥、自启。提交后由调用方触发网关对账。

    Args:
        paths: 本次扫描的路径列表（可含 ``~``）。
        home: 数据目录（默认 $UNIONE_HOME 或 ~/.unione）。
        expected_revision: 乐观锁；与当前 revision 不符抛 ``store.ConflictError``。
        mark_first_done: 同一次提交里置 ``scan.first_scan_done=true``（首次启动用）。
        remember_paths: 是否把本次路径写回 ``scan.paths``；首次启动扫描默认路径时传 False，
            以免覆盖用户已记住的路径。
        default_tools: 是否把存在的 Claude Code / Codex / OpenCode / 千问代码助手默认配置一并扫描
        on_event: 可选回调，按“目录 -> 文件 -> 供应商 -> 大模型”逐条收到扫描事件（见 :func:`_emit_listing`），
            供后台任务实时展示；回调里的异常会被忽略，不影响扫描。事件不含密钥。

    Returns:
        :class:`ScanReport`（``backup_id`` 为备份目录名）。

    Raises:
        ScanError: busy / backup_failed / invalid_paths / no_paths（没有启用的路径）/ failed。
        store.ConflictError: expected_revision 不符。
    """
    def emit(event: dict) -> None:
        if on_event is not None:
            try:
                on_event(event)
            except Exception:  # noqa: BLE001 — 展示通道出错不得影响扫描
                pass

    scan_cfg = store.read(home)["scan"]
    disabled = _disabled_set(scan_cfg)
    explicit_paths = paths is not None
    if paths is None:
        # 只扫已勾选启用的路径；一个都没有（含默认工具条目）则不扫描
        paths = [p for p in scan_cfg["paths"] if p not in disabled]
        if not paths and not (default_tools and tool_detectors.runnable_tools(disabled)):
            raise ScanError("no_paths", t("没有启用的扫描路径"))
    else:
        paths = normalize_paths(paths)
    with _scan_lock(home):
        try:
            backup_dir = store.backup(home)
        except store.StorageError:
            raise ScanError("backup_failed", t("扫描前备份失败，已终止，配置未改动")) from None
        candidates, skipped, infos = list_files(paths)
        parsed, bad = _read_candidates(candidates)
        if default_tools:
            # 存在的四种工具默认配置自动加入扫描；
            # 与普通文件一起按修改时间升序（稳定排序），同地址以最新者为准。
            try:
                self_cfg = store.read(home)["settings"]
                self_ports = {p for p in (self_cfg.get("port"), self_cfg.get("control_port")) if isinstance(p, int)}
            except store.StorageError:
                self_ports = {4321, 4390}
            tool_parsed, tool_bad, tool_infos = tool_detectors.scan_tools(self_ports, disabled=disabled)
            parsed = sorted(parsed + tool_parsed, key=lambda item: item.mtime_ns)
            bad, infos = bad + tool_bad, infos + tool_infos
        all_skipped = skipped + bad
        names = list(dict.fromkeys([c.display for c in candidates] + [s["file"] for s in all_skipped]
                                   + [pf.display for pf in parsed] + [i["path"] for i in infos
                                                                      if i.get("source") == "default-tool"]))
        layout = _layout(infos, names)
        _emit_listing(emit, layout, parsed, all_skipped)
        base_report = ScanReport(paths=infos, skipped=all_skipped, backup_id=backup_dir.name)
        base_report.stats["dirs"] = sum(1 for d, _f in layout if d["exists"])
        base_report.stats["files"] = sum(len(f) for d, f in layout if d["exists"])
        holder: dict[str, ScanReport] = {}

        def mutate(config: dict, secrets: dict):
            new_config, new_secrets, report = merge(config, secrets, parsed, copy.deepcopy(base_report))
            # 发现的供应商/大模型 = 本次文件里出现的（新增+刷新+未变）
            report.stats["providers"] = sum(len(part["providers"]) for part in (report.added, report.refreshed, report.unchanged))
            report.stats["models"] = sum(len(part["models"]) for part in (report.added, report.refreshed, report.unchanged))
            if remember_paths and explicit_paths:
                # 沿用已记住路径（paths=None）时不回写 paths——
                # 本次 paths 只含已勾选的子集，回写会让未勾选路径消失，全未勾选时还会写成空列表而校验失败。
                new_config["scan"]["paths"] = paths
            new_config["scan"]["last_scan_at"] = models.utc_now()
            if mark_first_done:
                new_config["scan"]["first_scan_done"] = True
            new_config["scan"]["last_report"] = report.to_dict()
            holder["report"] = report
            return new_config, new_secrets

        try:
            store._update_pair(mutate, expected_revision=expected_revision, home=home)
        except models.ValidationError:
            raise ScanError("failed", t("合并结果校验未通过，配置未改动")) from None
        return holder["report"]


def get_paths_info(home: str | os.PathLike[str] | None = None) -> dict:
    """ / 用：记住的路径、默认路径、最近扫描时间与报告。

    另给 ``disabled_paths``（未勾选启用的路径，含默认工具条目），
    ``tool_paths`` 每项带 ``enabled``。
    """
    scan_cfg = store.read(home)["scan"]
    disabled = _disabled_set(scan_cfg)
    tools = [{**item, "enabled": item["path"] not in disabled} for item in tool_detectors.default_tool_paths()]
    return {"paths": list(scan_cfg["paths"]), "default_paths": list(DEFAULT_PATHS),
            "tool_paths": tools,  #
            "disabled_paths": sorted(disabled),
            "last_scan_at": scan_cfg["last_scan_at"], "last_report": scan_cfg["last_report"],
            "first_scan_done": scan_cfg["first_scan_done"]}


def set_paths(paths: list[str], home: str | os.PathLike[str] | None = None,
              expected_revision: int | None = None, disabled_paths: list[str] | None = None) -> dict:
    """ 用：永久记住扫描路径（至少 1 项、去重、保持顺序）；不存在的路径只提示。

    ``disabled_paths`` 是未勾选“启用”的路径集合（允许全部未启用，
    “至少 1 项”只约束路径条目本身）。省略时沿用已有的未启用集合；无论是否给出，都会丢掉既不在新路径列表、
    也不是默认工具配置文件的条目（路径被删除后不留残留）。

    Args:
        paths: 新的路径列表。
        disabled_paths: 未启用的路径（含 ``~/.codex/config.toml`` 这类默认工具条目）；None 表示不改。

    Returns:
        ``{"paths", "disabled_paths", "missing", "revision"}``。

    Raises:
        ScanError: invalid_paths，路径列表或 disabled_paths 不是字符串列表。
    """
    cleaned = normalize_paths(paths)
    if disabled_paths is not None and (not isinstance(disabled_paths, (list, tuple))
                                       or not all(isinstance(p, str) for p in disabled_paths)):
        raise ScanError("invalid_paths", t("未启用路径必须是字符串列表"))
    keep = set(cleaned) | _known_tool_paths()
    holder: dict[str, list[str]] = {}

    def mutate(config: dict) -> None:
        source = disabled_paths if disabled_paths is not None else config["scan"].get("disabled_paths", [])
        result: list[str] = []
        for item in source:
            item = item.strip()
            if item and item in keep and item not in result:
                result.append(item)
        config["scan"]["paths"] = cleaned
        config["scan"]["disabled_paths"] = result
        holder["disabled"] = result

    revision = store.update(mutate, expected_revision=expected_revision, home=home)["revision"]
    return {"paths": cleaned, "disabled_paths": holder["disabled"],
            "missing": [p for p in cleaned if not _expand(p).is_dir()], "revision": revision}


# --------------------------------------------------------------------------- 确认

def _check_noop_revision(current: dict, expected_revision: int | None) -> None:
    """幂等无操作分支也要核对期望版本号。

    Args:
        current: 刚读到的配置。
        expected_revision: 调用方带来的版本号，None 表示不检查。

    Raises:
        store.ConflictError: 版本号与当前 revision 不符。
    """
    if expected_revision is not None and expected_revision != current["revision"]:
        raise store.ConflictError("revision conflict")


def confirm_provider(provider_id: str, home: str | os.PathLike[str] | None = None,
                     expected_revision: int | None = None) -> dict:
    """（已废弃的空操作）确认供应商：“确认”步骤已取消，仅校验存在与版本号后返回成功。

    保留是为了外部调用方不报错；不改配置、不产生提交。

    Returns:
        ``{"provider_id", "confirmed_models": [], "assigned": [], "revision"}``。

    Raises:
        ScanError: not_found。 store.ConflictError: 版本冲突。
    """
    current = store.read(home)
    if not any(p["id"] == provider_id for p in current["providers"]):
        raise ScanError("not_found", t("供应商不存在"))
    _check_noop_revision(current, expected_revision)
    return {"provider_id": provider_id, "confirmed_models": [], "assigned": [], "revision": current["revision"]}


def confirm_model(model_id: str, home: str | os.PathLike[str] | None = None,
                  expected_revision: int | None = None) -> dict:
    """（已废弃的空操作）确认大模型：“确认”步骤已取消，仅校验存在与版本号后返回成功。


    Returns:
        ``{"model_id", "confirmed_provider": None, "assigned": [], "revision"}``。

    Raises:
        ScanError: not_found。 store.ConflictError: 版本冲突。
    """
    current = store.read(home)
    if not any(m["id"] == model_id for m in current["models"]):
        raise ScanError("not_found", t("大模型不存在"))
    _check_noop_revision(current, expected_revision)
    return {"model_id": model_id, "confirmed_provider": None, "assigned": [], "revision": current["revision"]}


# --------------------------------------------------------------------------- 首次启动

def first_scan(home: str | os.PathLike[str] | None = None) -> dict:
    """首次启动自动对默认路径扫描一次；``scan.first_scan_done`` 保证只执行一次。

    无论结果如何（无文件、备份失败、全被跳过）都置 ``first_scan_done=true``，不再重试。
    本函数不抛 ScanError/存储错误，以免拖垮安装步骤与控制服务启动。

    Returns:
        ``{"ran": False}`` 已做过；否则 ``{"ran": True, "report": dict|None, "error": 错误码|None}``，
        成功时另有 ``"retest"``：需要立即复测的旧大模型 id。
    """
    try:
        if store.read(home)["scan"]["first_scan_done"]:
            return {"ran": False}
    except store.StorageError:
        return {"ran": False}
    try:
        report = scan(list(DEFAULT_PATHS), home=home, mark_first_done=True, remember_paths=False)
        return {"ran": True, "report": report.to_dict(), "error": None, "retest": list(report.retest)}
    except ScanError as exc:
        error = exc.code
    except store.StorageError:
        error = "failed"
    if error != "busy":  # 他人正在扫描时不抢标志；其余失败也算做过一次
        try:
            store.update(lambda c: c["scan"].__setitem__("first_scan_done", True), home=home)
        except store.StorageError:
            pass
    return {"ran": True, "report": None, "error": error}


def register_install_step(register: Callable[..., None] | None = None, order: int | None = None) -> None:
    """把“首次扫描”挂成安装步骤（lifecycle.register_step，order 默认 ORDER_FIRST_SCAN）。

    步骤失败不会中断安装（first_scan 不抛错）。幂等（replace=True）。由装配入口（控制服务/CLI）调用，
    本模块导入时不自动注册，以免影响只用扫描器的场景。

    Args:
        register: 注册函数，省略用 ``lifecycle.register_step``（测试可注入）。
        order: 步骤顺序，省略用 ``lifecycle.ORDER_FIRST_SCAN``。
    """
    from . import lifecycle

    def step(ctx: dict) -> None:
        first_scan(ctx.get("home"))

    (register or lifecycle.register_step)(order if order is not None else lifecycle.ORDER_FIRST_SCAN,
                                          "first_scan", step, replace=True)
