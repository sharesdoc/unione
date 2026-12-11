"""旧 4000 网关迁移：新网关 ``unione test`` 通过后，确认并停旧网关、备份并改使用方配置。

通过 ``cli.register_post_install(post_install_hook)`` 挂在 install/reinstall 末尾（见 ``cli.assemble_steps``）。

安全边界（逐条）：

* 无终端（``ctx.tty`` 为假）：不跑测试、不停旧网关、不改任何文件，只输出手工步骤。
* ``unione test`` 未通过（或没有任何可测试的大模型）：不停、不改。
* 停旧网关与改配置各自需要使用者键入 y（默认否，回车/EOF 都算拒绝）。
* 停旧网关只 ``docker compose -p <项目> stop``，不 down、不删卷，可 ``docker compose -p <项目> start`` 回滚。
* 改配置前先在同目录做带时间戳的 0600 备份（不覆盖已有备份）；只替换与网关地址、访问密钥、
  模型名相关的字符串值，文件其余字节（缩进、注释式空白、键序、其它字段）原样保留。
* 执行顺序：先改配置、后停旧网关。停旧失败则把配置从备份还原并尝试重新启动已被停掉的旧项目，
  并输出手工恢复命令；任何输出都不显示完整密钥。

目标文件路径可注入：参数 ``settings_path``，或环境变量 ``UNIONE_LEGACY_SETTINGS``。
两者都未给出时不改任何使用方配置文件（只提示并跳过“改配置”这一步，旧网关停用仍可选）。
"""

from __future__ import annotations

from .i18n import join_list, t

import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import dockerx, models, snippets, store
from . import gateway as gw
from .redact import redact

LEGACY_PORT = 4000
SETTINGS_ENV = "UNIONE_LEGACY_SETTINGS"
BACKUP_MARK = ".bak-"

# 需要随新网关改写的键 -> 取值类别：url=新地址；key=新访问密钥；其余为服务名（4 个大模型服务名）。
_SVC, _MAX, _MID, _MIN = models.SERVICE_NAMES
FIELD_PLAN: dict[str, str] = {
    "ANTHROPIC_BASE_URL": "url",
    "ANTHROPIC_AUTH_TOKEN": "key",
    "ANTHROPIC_API_KEY": "key",
    "ANTHROPIC_MODEL": _SVC,
    "ANTHROPIC_DEFAULT_OPUS_MODEL": _MAX,
    "ANTHROPIC_DEFAULT_SONNET_MODEL": _MID,
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": _MIN,
    "ANTHROPIC_SMALL_FAST_MODEL": _MIN,
}

# 按需改写的字段，仅当值含
# “非四个服务名的旧名”才改；字段不存在不新增，值已全是服务名不改。
# CLAUDE_CODE_SUBAGENT_MODEL（字符串）-> unione；availableModels（JSON 数组）-> 非服务名项替换为四服务名。
CONDITIONAL_FIELDS: tuple[str, ...] = ("CLAUDE_CODE_SUBAGENT_MODEL", "availableModels")
SUBAGENT_FIELD, AVAILABLE_FIELD = CONDITIONAL_FIELDS
ENV_OBJECT = "env"  # env 类目标键所在的顶层对象名


class MigrateError(RuntimeError):
    """迁移某一步失败；消息已可直接给使用者看（不含密钥）。"""


def settings_path(env: dict | None = None, explicit: str | os.PathLike | None = None) -> Path | None:
    """解析要改写的使用方配置文件路径：显式参数 > UNIONE_LEGACY_SETTINGS；都没有则返回 None（不改任何文件）。"""
    env = os.environ if env is None else env
    if explicit:
        return Path(explicit)
    if env.get(SETTINGS_ENV):
        return Path(env[SETTINGS_ENV])
    return None


# ----------------------------------------------------------------------------- 配置文件改写

_WS = " \t\r\n"
_DECODER = json.JSONDecoder()


def _skip_ws(text: str, pos: int) -> int:
    """返回 ``pos`` 之后第一个非 JSON 空白字符的下标。"""
    while pos < len(text) and text[pos] in _WS:
        pos += 1
    return pos


def _members(text: str, start: int) -> list[tuple[str, int, int]]:
    """列出 ``start`` 处 JSON 对象的直接成员 ``[(键, 值起点, 值终点)]``（不含嵌套层成员）。

    只认目标所在层级，嵌套对象里的同名键不参与定位。
    调用方须保证全文已通过 ``json.loads``，且 ``text[start]`` 是 ``{``。
    """
    members: list[tuple[str, int, int]] = []
    pos = _skip_ws(text, start + 1)
    while text[pos] != "}":
        key, pos = _DECODER.raw_decode(text, pos)
        pos = _skip_ws(text, pos) + 1  # 跳过冒号
        pos = _skip_ws(text, pos)
        _value, end = _DECODER.raw_decode(text, pos)
        members.append((key, pos, end))
        pos = _skip_ws(text, end)
        if text[pos] == ",":
            pos = _skip_ws(text, pos + 1)
    return members


def _unique(members: list[tuple[str, int, int]], name: str) -> tuple[int, int] | None:
    """在同一层成员里取 ``name`` 的值跨度；同层出现多次则中止。

    Raises:
        MigrateError: 同层同名键出现多次（无法安全定位）。
    """
    found = [(s, e) for k, s, e in members if k == name]
    if len(found) > 1:
        raise MigrateError(t("settings.json.unione 中 {name} 出现多次，无法安全定位，已放弃修改", name=name))
    return found[0] if found else None


def _locate(text: str, name: str) -> tuple[int, int] | None:
    """定位目标键的值跨度 ``(起点, 终点)``；不存在返回 None。

    层级与现有行为一致——``availableModels`` 只认顶层，
    其余键（``ANTHROPIC_*``、``CLAUDE_CODE_SUBAGENT_MODEL``）只认顶层 ``env`` 对象之下；
    ``env`` 不是对象或根不是对象时视为不存在。

    Raises:
        MigrateError: 目标层级内同名键出现多次（含顶层 ``env`` 本身出现多次）。
    """
    root = _skip_ws(text, 0)
    if text[root] != "{":
        return None
    top = _members(text, root)
    if name == AVAILABLE_FIELD:
        return _unique(top, name)
    env = _unique(top, ENV_OBJECT)
    if env is None or text[env[0]] != "{":
        return None
    return _unique(_members(text, env[0]), name)


def _array_span(text: str, name: str) -> tuple[int, list] | None:
    """定位 ``name`` 的 JSON 数组值，返回 ``(数组起点, 数组对象)``；不存在或不是数组返回 None。

    Raises:
        MigrateError: 目标层级内同名键出现多次。
    """
    located = _locate(text, name)
    if located is None or text[located[0]] != "[":
        return None
    return located[0], json.loads(text[located[0]:located[1]])


def _layout_array(text: str, start: int, items: list) -> str:
    """按原数组 ``text[start:]`` 的排版输出新数组 ``items``。

    沿用原数组首项前的空白（含换行与缩进）、逗号后的空白、
    末项后的空白；原数组为单行则仍为单行。
    审查补充：保留下来的原项（含非字符串项，如 1.50、1e3、嵌套对象）
    原样沿用其原文字面量；只有新增项（服务名）才用 ``json.dumps`` 序列化。
    """
    pos = start + 1
    lead_end = _skip_ws(text, pos)
    lead = text[pos:lead_end]
    pos, after_comma = lead_end, None
    originals: list[tuple[object, str]] = []  # (解码值, 原文字面量)
    while True:  # 逐项跳过，记录第一个逗号后的空白与末项后的空白
        item_start = pos
        _value, pos = _DECODER.raw_decode(text, pos)
        originals.append((_value, text[item_start:pos]))
        tail_end = _skip_ws(text, pos)
        tail = text[pos:tail_end]
        if text[tail_end] != ",":
            break
        nxt = _skip_ws(text, tail_end + 1)
        if after_comma is None:
            after_comma = text[tail_end + 1:nxt]
        pos = nxt
    if after_comma is None:  # 原数组只有一项，无从得知逗号后的写法
        after_comma = lead if "\n" in lead else (" " if lead or tail else "")
    literals: list[str] = []
    used: set[int] = set()  # 新数组顺序可能与原数组不同，故在未用过的原项中找“类型与值都相同”的项
    for item in items:
        for k, (value, literal) in enumerate(originals):
            if k not in used and type(value) is type(item) and value == item:
                literals.append(literal)
                used.add(k)
                break
        else:
            literals.append(json.dumps(item, ensure_ascii=False))
    body = ("," + after_comma).join(literals)
    return "[" + lead + body + tail + "]"


def _migrate_available(old: list) -> list:
    """availableModels 非服务名项 -> 四个服务名，去重保序。

    规则：已是服务名的项保留；第一处非服务名项的位置展开为四个服务名，其余非服务名项删除；
    字符串项去重；非字符串项原样保留（不去重，不视为旧名）。无非服务名字符串项时调用方不应调用。
    """
    result: list = []
    seen: set[str] = set()
    expanded = False

    def emit(item: str) -> None:
        if item not in seen:
            seen.add(item)
            result.append(item)

    for item in old:
        if not isinstance(item, str):
            result.append(item)
        elif item in models.SERVICE_NAMES:
            emit(item)
        elif not expanded:
            expanded = True
            for name in models.SERVICE_NAMES:
                emit(name)
    return result


def plan_changes(text: str, targets: dict[str, str]) -> list[tuple[str, object, object]]:
    """列出将被修改的字段：``[(键, 旧值, 新值)]``；值已等于目标、或键不存在/不是字符串的不列入。

    ``targets`` 含 ``CLAUDE_CODE_SUBAGENT_MODEL`` / ``availableModels``
    时按“必要才改”处理——前者值不是服务名才改为 ``unione``；后者（JSON 数组，旧值/新值为 list）含非服务名
    字符串项才改写。这两个键的目标值内容无关，只表示“参与迁移”。

    Raises:
        MigrateError: 文件不是合法 JSON，或同一目标键出现多次（无法安全定位）。
    """
    try:
        json.loads(text)
    except ValueError as exc:
        raise MigrateError(t("settings.json.unione 不是合法的 JSON，已放弃修改")) from exc
    changes: list[tuple[str, str, str]] = []
    for name, new in targets.items():
        if name == AVAILABLE_FIELD:
            located = _array_span(text, name)
            if located is not None:
                old_list = located[1]
                if any(isinstance(i, str) and i not in models.SERVICE_NAMES for i in old_list):
                    changes.append((name, old_list, _migrate_available(old_list)))
            continue
        located = _locate(text, name)
        if located is not None and text[located[0]] == '"':  # 只处理字符串值
            old = json.loads(text[located[0]:located[1]])
            if name == SUBAGENT_FIELD:
                if old not in models.SERVICE_NAMES:  # 已是四个服务名之一则不动
                    changes.append((name, old, _SVC))
            elif old != new:
                changes.append((name, old, new))
    return changes


def apply_changes(text: str, changes: list[tuple[str, object, object]]) -> str:
    """只替换对应值（字符串值或 availableModels 数组的原文跨度），其余字节（含 CRLF）原样保留；
    替换后再次校验为合法 JSON。

    Raises:
        MigrateError: 替换后不是合法 JSON，或数组键无法定位。
    """
    result = text
    for name, _old, new in changes:
        located = _locate(result, name)  # 每次重新定位：前一次替换会移动后面的偏移
        if located is None:
            raise MigrateError(t("改写结果校验失败，已放弃修改"))
        start, end = located
        if name == AVAILABLE_FIELD:  # 数组按原文跨度局部替换
            literal = _layout_array(result, start, new)  # 保留原排版
        else:
            literal = json.dumps(new, ensure_ascii=False)
        result = result[:start] + literal + result[end:]
    try:
        json.loads(result)
    except ValueError as exc:  # 理论上不会发生：替换的是合法字符串字面量
        raise MigrateError(t("改写结果校验失败，已放弃修改")) from exc
    return result


def make_backup(path: Path, now: Callable[[], float] = time.time) -> Path:
    """在同目录创建 ``<文件名>.bak-<时间戳>`` 备份（0600，``O_EXCL`` 不覆盖已有备份）。

    Raises:
        MigrateError: 无法读取原文件或创建备份。
    """
    stamp = time.strftime("%Y%m%d%H%M%S", time.localtime(now()))
    try:
        data = path.read_bytes()
        for counter in range(100):
            suffix = "" if counter == 0 else f"-{counter}"
            target = path.with_name(path.name + BACKUP_MARK + stamp + suffix)
            try:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            return target
    except OSError as exc:
        raise MigrateError(t("无法创建 settings.json.unione 备份")) from exc
    raise MigrateError(t("备份文件名冲突过多，已放弃修改"))


def atomic_write(path: Path, data: bytes) -> None:
    """同目录临时文件 + ``os.replace`` 原子写入，保留原文件权限位。"""
    try:
        mode = path.stat().st_mode & 0o777
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise MigrateError(t("写入 settings.json.unione 失败")) from exc


# ----------------------------------------------------------------------------- 旧网关

def find_legacy_projects(keep_project: str | None = None, port: int = LEGACY_PORT) -> list[str]:
    """只读：``docker ps`` 找发布宿主 ``port`` 的容器所属 compose 项目名（排除 ``keep_project``）。

    已停止的旧网关不在 ``docker ps`` 里，视为“无需停用”。

    Raises:
        dockerx.DockerError: docker 不可用或列举失败。
    """
    try:
        listing = subprocess.run(
            ["docker", "ps", "--filter", f"publish={int(port)}", "--format",
             '{{.Label "com.docker.compose.project"}}'],
            capture_output=True, text=True, timeout=30, check=False, env=gw._safe_environment())
    except (OSError, subprocess.SubprocessError) as exc:
        raise dockerx.DockerError("cannot list legacy gateway containers") from exc
    if listing.returncode != 0:
        raise dockerx.DockerError("cannot list legacy gateway containers")
    return sorted({line.strip() for line in listing.stdout.splitlines() if line.strip()} - {keep_project, ""})


def start_projects(projects: list[str]) -> list[str]:
    """回滚用：对每个项目 ``docker compose -p <项目> start``；返回启动失败的项目名。"""
    failed: list[str] = []
    for project in projects:
        try:
            result = subprocess.run(["docker", "compose", "-p", project, "start"], capture_output=True,
                                    text=True, timeout=dockerx.COMPOSE_TIMEOUT, check=False,
                                    env=gw._safe_environment())
            if result.returncode != 0:
                failed.append(project)
        except (OSError, subprocess.SubprocessError):
            failed.append(project)
    return failed


# ----------------------------------------------------------------------------- 编排

@dataclass
class Migration:
    """一次迁移的结果，供测试断言。

    Attributes:
        tested_ok: 新网关测试是否通过。
        stopped: 已停止的旧项目名。
        changed: 已改写的键名。
        backup: 备份文件路径（未改配置则 None）。
        rolled_back: 是否发生过回滚。
        notes: 其它说明。
    """

    tested_ok: bool = False
    stopped: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    backup: Path | None = None
    rolled_back: bool = False
    notes: list[str] = field(default_factory=list)


def default_run_test(ctx) -> bool:
    """跑 ``unione test`` 并判断是否“真通过”：必须有可测试的大模型且全部可用。

    没有任何大模型时 ``cmd_test`` 也返回 0，但那不能证明新网关可用，这里按未通过处理。
    """
    from . import cli  # 延迟导入，避免与 cli 循环依赖
    config, secret_doc = store._read_pair(ctx.home)
    if not cli._probe_jobs(config, secret_doc):
        ctx.say(t("没有可测试的大模型，无法证明新网关可用"))
        return False
    return cli.cmd_test(ctx, []) == cli.EXIT_OK


def manual_steps(ctx, path: Path | None) -> list[str]:
    """无终端或测试未通过时给使用者的手工步骤文字（不含密钥）。``path`` 为 None 表示未指定要改写的配置文件。"""
    backup_step = (t("  3. 备份配置：cp -p {path} {path}{BACKUP_MARK}$(date +%Y%m%d%H%M%S)", path=path, BACKUP_MARK=BACKUP_MARK) if path else
                   t("  3. 备份你的使用方配置文件；也可设置环境变量 UNIONE_LEGACY_SETTINGS=<配置文件路径>，再运行 unione install 由 UniOne 备份并改写"))
    return [
        t("旧 4000 网关迁移（手工步骤，确认 unione test 全部可用后再做）："),
        t("  1. 查看旧网关：docker ps --filter publish={LEGACY_PORT}", LEGACY_PORT=LEGACY_PORT),
        t("  2. 只停不删：docker compose -p <旧项目名> stop（不要加 down 或 -v；回滚用 start）"),
        backup_step,
        t("  4. 把其中 ANTHROPIC_BASE_URL、ANTHROPIC_AUTH_TOKEN 与各 *_MODEL 改成新地址、新访问密钥（unione key）和服务名；或重新在终端运行 unione install 按提示操作"),
    ]


def _yes(ctx, prompt: str) -> bool:
    """y/N 确认，默认否。"""
    return ctx.ask(prompt).strip().lower() in ("y", "yes")


def _targets(ctx, new_key: str | None) -> dict[str, str]:
    """新地址/密钥/服务名对应的目标值表（无访问密钥时不含 key 类字段）。"""
    anthropic_url, _ = snippets._urls(ctx.home)
    targets: dict[str, str] = {}
    for name in CONDITIONAL_FIELDS:  # 参与迁移（改不改由 plan_changes 判定）
        targets[name] = _SVC
    for name, kind in FIELD_PLAN.items():
        if kind == "url":
            targets[name] = anthropic_url
        elif kind == "key":
            if new_key:
                targets[name] = new_key
        else:
            targets[name] = kind
    return targets


def _default_find(keep: str | None) -> list[str]:
    """默认旧网关查找：Docker 未运行时视为没有旧网关在跑（不可能有运行中的容器）。"""
    return find_legacy_projects(keep) if dockerx.docker_running() else []


def migrate(ctx, path: Path | None = None, run_test: Callable | None = None,
            find_projects: Callable | None = None, stop_projects: Callable | None = None,
            start_back: Callable | None = None, now: Callable[[], float] = time.time) -> Migration:
    """执行迁移的全部流程；所有外部动作都可注入以便测试。

    Args:
        ctx: ``cli.Ctx``。
        path: 要改写的使用方配置文件路径；None 时按 :func:`settings_path` 解析，仍为 None 则跳过改配置。
        run_test: ``f(ctx) -> bool``，默认 :func:`default_run_test`。
        find_projects: ``f(keep_project) -> list[str]``，默认 :func:`find_legacy_projects`。
        stop_projects: ``f(keep_project) -> list[str]``，默认 ``dockerx.stop_legacy_project``。
        start_back: ``f(projects) -> list[str]`` 回滚用，默认 :func:`start_projects`。
        now: 时钟（备份时间戳）。

    Returns:
        :class:`Migration`。本函数不抛业务异常：失败都转成中文提示并回滚。
    """
    result = Migration()
    path = path or settings_path(ctx.env)
    run_test = run_test or default_run_test
    find_projects = find_projects or _default_find
    stop_projects = stop_projects or (lambda keep: dockerx.stop_legacy_project(LEGACY_PORT, keep))
    start_back = start_back or start_projects

    if not ctx.tty:  # 无终端：只给手工步骤
        for line in manual_steps(ctx, path):
            ctx.say(line)
        return result

    ctx.say(t("迁移：先验证新网关（unione test）"))
    result.tested_ok = bool(run_test(ctx))
    if not result.tested_ok:
        ctx.say(t("新网关测试未通过：不停旧网关、不改配置。修好后重新运行 unione install。"))
        for line in manual_steps(ctx, path):
            ctx.say(line)
        return result

    secrets: list[str] = []
    try:
        reveal = snippets.reveal(ctx.home).get("key")
        new_key = reveal
        if reveal:
            secrets.append(reveal)
        try:
            keep = dockerx.resolve_target(ctx.home).project
        except Exception:  # noqa: BLE001 - 取不到新项目名时不设保护名（新网关不发布 4000，不会误匹配）
            keep = None
        legacy = find_projects(keep)
    except Exception as exc:  # noqa: BLE001 - 迁移是可选步骤，失败只提示
        ctx.warn(t("提示：迁移准备失败，未做任何修改：{exc}", exc=redact(exc, secrets)))
        result.notes.append("prepare_failed")
        return result

    # 计划：先展示将发生什么，再逐项确认
    stop_ok = False
    if legacy:
        ctx.say(t("发现旧网关（发布宿主 {LEGACY_PORT} 端口）所属 compose 项目：{legacy}", LEGACY_PORT=LEGACY_PORT, legacy=join_list(legacy)))
        ctx.say(t("停止只执行 docker compose stop，不删除容器与数据卷，可随时 start 回滚。"))
        stop_ok = _yes(ctx, t("是否停止旧网关？[y/N] "))
    else:
        ctx.say(t("未发现正在运行的旧 {LEGACY_PORT} 网关，跳过停用。", LEGACY_PORT=LEGACY_PORT))

    edit_ok, changes, original = False, [], ""
    if path is None:
        ctx.say(t("未设置 UNIONE_LEGACY_SETTINGS，跳过改使用方配置。"))
    elif path.is_file():
        real = path.resolve()
        try:
            # 按字节读取再解码，避免通用换行模式把 CRLF 吞成 LF
            original = real.read_bytes().decode("utf-8")
            changes = plan_changes(original, _targets(ctx, new_key))
        except (OSError, UnicodeError):
            ctx.warn(t("提示：无法读取使用方配置文件，跳过改配置"))
        except MigrateError as exc:
            ctx.warn(t("提示：{exc}，跳过改配置", exc=exc))
        if changes:
            ctx.say(t("将修改 {path}（先备份）：", path=path))
            for name, old, new in changes:
                ctx.say(f"  {name}: {_display(name, old)} -> {_display(name, new)}")
            if not new_key:
                ctx.say(t("  （尚无访问密钥，密钥字段不改；可先运行 unione key 生成）"))
            edit_ok = _yes(ctx, t("是否改配置指向新网关？[y/N] "))
        else:
            ctx.say(t("使用方配置文件无需修改（已指向新网关、或不含相关字段）。"))
    else:
        ctx.say(t("未找到 {path}，跳过改配置。", path=path))

    # 执行：先改配置（可回滚），再停旧网关
    real = path.resolve() if path is not None and path.exists() else path
    if edit_ok:
        try:
            result.backup = make_backup(real, now)
            ctx.say(t("已备份：{backup}", backup=result.backup))
            atomic_write(real, apply_changes(original, changes).encode("utf-8"))
            result.changed = [name for name, *_ in changes]
            ctx.say(t("已修改 {changed} 个字段", changed=len(result.changed)))
        except MigrateError as exc:
            ctx.warn(t("错误：{exc}，配置未改变", exc=exc))
            if result.backup:
                _restore(ctx, real, result)
            return result
    if stop_ok:
        try:
            result.stopped = list(stop_projects(keep))
            ctx.say(t("已停止旧网关：{projects}（数据卷保留）", projects=join_list(result.stopped) or t('无')))
            for project in result.stopped:
                ctx.say(t("  回滚命令：docker compose -p {project} start", project=project))
        except Exception as exc:  # noqa: BLE001 - 任何失败都回滚
            ctx.warn(t("错误：停止旧网关失败：{exc}", exc=redact(exc, secrets)))
            failed = start_back(legacy)  # stop 可能已部分生效，尽力重新启动
            result.rolled_back = True
            if failed:
                ctx.warn(t("提示：部分旧项目未能自动启动，请手工执行：") +
                         "；".join(f"docker compose -p {p} start" for p in failed))
            if result.backup:
                _restore(ctx, real, result)
            return result
    if result.backup:
        ctx.say(t("如需还原配置：cp -p {backup} {real}", backup=result.backup, real=real))
    return result


def _display(name: str, value: object) -> str:
    """字段值的展示形式：密钥类只显示末 4 位；数组（availableModels）按 JSON 展示。"""
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    return (snippets.mask(value) or "") if FIELD_PLAN.get(name) == "key" else value


def _restore(ctx, real: Path, result: Migration) -> None:
    """把配置从备份还原；失败则给出手工恢复命令。"""
    result.rolled_back = True
    try:
        atomic_write(real, result.backup.read_bytes())
        result.changed = []
        ctx.say(t("已从备份还原使用方配置文件"))
    except (MigrateError, OSError):
        ctx.warn(t("还原失败，请手工执行：cp -p {backup} {real}", backup=result.backup, real=real))


def post_install_hook(ctx) -> None:
    """``cli.register_post_install`` 的钩子：install/reinstall 末尾调用，永不抛异常。"""
    try:
        migrate(ctx)
    except Exception as exc:  # noqa: BLE001 - 迁移是可选收尾，不得让已完成的安装失败
        ctx.warn(t("提示：旧网关迁移未完成：{exc}", exc=redact(exc, limit=200)))
