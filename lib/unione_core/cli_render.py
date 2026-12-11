"""命令行的纯文本渲染：status 树形、test 结果行、logs 调用行。

本模块只做“数据 -> 文字”，不读写任何文件、不访问网络，所以可以直接用夹具测试。
对齐一律按显示宽度（中文占 2 列）计算，复用 ``lib/table.py`` 的宽度函数；
颜色用 ANSI 转义，补空格时按“去掉颜色后的原文”计算宽度，避免颜色码把列撑歪。

对外函数::

    use_color(stream, environ)                     是否输出颜色（NO_COLOR 非空或非终端 -> 否）
    status_lines(view, color)                      status 的完整输出行
    service_lines(view, color, only_service) 只渲染树形部分（config“查看状态”复用）
    test_lines(rows, color)                        test 的逐行结果
    log_line(row, widths)                          logs 的一行调用行

约定：这里不输出任何密钥；传入的 ``view`` 只含名称、状态、原因（原因是核心库的固定中文短语）。
"""

from __future__ import annotations

from .i18n import localize, t

import os
from datetime import datetime, timezone
from typing import Iterable

try:  # PYTHONPATH 含 lib/ 时直接可用；单测里同样如此
    from table import display_width
except ImportError:  # pragma: no cover - 兜底：与 table._width 同规则
    import unicodedata

    def display_width(text):
        """显示宽度：全角、宽字符算 2。"""
        return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))

RESET = "\033[0m"
COLORS = {"green": "\033[32m", "red": "\033[31m", "gray": "\033[90m", "yellow": "\033[33m"}
class _TextMap(dict):
    """取值时按当前语言翻译的映射（值是中文原文，``[]``/``get`` 返回译文）。"""

    def __getitem__(self, key):
        return t(super().__getitem__(key))

    def get(self, key, default=None):
        value = super().get(key)
        return default if value is None else t(value)


STATE_TEXT = _TextMap({"available": "可用", "unavailable": "不可用", "unknown": "未检测"})
STATE_COLOR = {"available": "green", "unavailable": "red", "unknown": "gray"}
# 三种具体协议；旧值 openai 视同 Chat。
PROTOCOL_TEXT = {"anthropic": "Anthropic", "openai-chat": "OpenAI Chat", "openai-responses": "OpenAI Responses",
                 "openai": "OpenAI Chat"}
POLICY_TEXT = _TextMap({"sequential": "顺序", "random": "随机"})
SERVICE_STATE_TEXT = _TextMap({"running": "运行中", "stopped": "已停止", "starting": "启动中", "error": "不健康",
                               "not_installed": "未安装", "docker_down": "Docker 未运行"})
MONITOR_STALE_TEXT = "监测未运行，状态可能过期"   # 使用处经 t() 翻译


def use_color(stream, environ: dict | None = None) -> bool:
    """是否输出颜色：环境变量 NO_COLOR 非空，或输出不是终端时不用颜色（改用文字标记）。"""
    env = os.environ if environ is None else environ
    if env.get("NO_COLOR"):
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def paint(text: str, color: str, enabled: bool) -> str:
    """给文字上色；不启用颜色时原样返回。"""
    return f"{COLORS[color]}{text}{RESET}" if enabled else text


def pad(text: str, width: int, right: bool = False) -> str:
    """按显示宽度补空格（text 必须是不含颜色码的原文）。"""
    gap = max(0, width - display_width(text))
    return " " * gap + text if right else text + " " * gap


def local_hhmm(stamp: object) -> str:
    """把存储的 UTC ISO 时间转成本地 ``HH:MM``；解析失败返回空串。"""
    if not isinstance(stamp, str) or not stamp:
        return ""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%H:%M")


# --------------------------------------------------------------------------- status

def build_view(config: dict, health_doc: dict) -> list[dict]:
    """把配置与可用状态整理成按大模型服务分组的视图（顺序固定为 unione、unione-max、unione-mid、unione-min）。

    “n/m 可用”口径：m 为“参与路由的成员数”（已确认、已启用、供应商已启用），
    n 为其中状态不是不可用者（未检测视同可用，与设置页概览一致）；已停用的成员仍列出，行尾标“已停用”。
    待确认的大模型不在任何服务名下，因此不会出现。

    Returns:
        ``[{"name", "total", "available", "rows": [{"index","state","name","provider","protocol","note"}]}]``。
    """
    models_by_id = {m["id"]: m for m in config["models"]}
    providers = {p["id"]: p for p in config["providers"]}
    records = health_doc.get("models") or {}
    view = []
    for service in ("unione", "unione-max", "unione-mid", "unione-min"):
        rows, total, available = [], 0, 0
        for index, model_id in enumerate(config["routes"].get(service, []), start=1):
            model = models_by_id.get(model_id)
            if model is None:
                continue
            provider = providers[model["provider_id"]]
            record = records.get(model_id) or {}
            state = record.get("state") if record.get("state") in STATE_TEXT else "unknown"
            effective = model["enabled"] and provider["enabled"]
            notes = []
            if state == "unavailable":
                reason = t("不可用：{reason}", reason=localize(record.get('reason') or '') or t('原因未知'))
                stamp = local_hhmm(record.get("since"))
                notes.append(f"{reason} {stamp}".rstrip())
            if not effective:
                notes.append(t("已停用"))
            else:
                total += 1
                available += 0 if state == "unavailable" else 1
            rows.append({"index": index, "state": state, "name": model["name"], "provider": provider["name"],
                         "protocol": PROTOCOL_TEXT.get(provider["protocol"], provider["protocol"]),
                         "note": "  ".join(notes), "unavailable_note": state == "unavailable"})
        view.append({"name": service, "total": total, "available": available, "rows": rows})
    return view


def service_lines(view: list[dict], color: bool, only_service: str | None = None) -> list[str]:
    """渲染树形部分：服务一行，名下大模型缩进两格一行一个，各列按显示宽度上下对齐（跨服务全局对齐）。

    服务行形如 ``unione-max  ● 2/3 可用``：服务名补到“序号+标记+大模型名”列的宽度，使汇总落在供应商列上。
    彩色模式标记为绿/红 ``●``、灰 ``○``；文字模式标记为“可用/不可用/未检测”，服务行不带标记。
    """
    groups = [g for g in view if only_service in (None, g["name"])]
    rows = [r for g in groups for r in g["rows"]]
    index_w = max([display_width(str(r["index"])) for r in rows] or [1])
    mark_texts = [("●" if STATE_COLOR[r["state"]] != "gray" else "○") if color else STATE_TEXT[r["state"]]
                  for r in rows]
    mark_w = max([display_width(t) for t in mark_texts] or [1])
    name_w = max([display_width(r["name"]) for r in rows] or [1])
    provider_w = max([display_width(r["provider"]) for r in rows] or [1])
    proto_w = max([display_width(r["protocol"]) for r in rows] or [1])
    # 左侧前缀宽度 = 缩进 2 + 序号 + 间隔 2 + 标记 + 间隔 2 + 大模型名；服务名更长时整体加宽名列
    prefix_w = 2 + index_w + 2 + mark_w + 2 + name_w
    prefix_w = max([prefix_w] + [display_width(g["name"]) for g in groups])
    name_w = prefix_w - (2 + index_w + 2 + mark_w + 2)
    lines: list[str] = []
    for group in groups:
        total, avail = group["total"], group["available"]
        summary = t("{avail}/{total} 可用", avail=avail, total=total)
        if color:
            tone = "gray" if total == 0 else ("red" if avail == 0 else "green")
            summary = f"{paint('○' if tone == 'gray' else '●', tone, True)} {summary}"
        lines.append(f"{pad(group['name'], prefix_w)}  {summary}".rstrip())
        for row in group["rows"]:
            tone = STATE_COLOR[row["state"]]
            plain = ("○" if tone == "gray" else "●") if color else STATE_TEXT[row["state"]]
            mark = paint(plain, tone, color) + " " * (mark_w - display_width(plain))
            note = row["note"]
            if note and color and row["unavailable_note"]:
                note = paint(note, "red", True)
            cells = [pad(str(row["index"]), index_w, right=True), mark, pad(row["name"], name_w),
                     pad(row["provider"], provider_w), pad(row["protocol"], proto_w), note]
            lines.append(("  " + "  ".join(cells)).rstrip())
    return lines


def status_lines(state: str, port: int, policy: str, view: list[dict], pending: int, color: bool,
                 monitor_stale: bool = False) -> list[str]:
    """status 的完整输出：监测提示（可选）、首行、空行、树形、待确认提示（可选）。

    首行为 ``UniOne  <运行状态>  端口 <p>  策略 <顺序|随机>``。
    """
    lines: list[str] = []
    if monitor_stale:
        lines.append(paint(t(MONITOR_STALE_TEXT), "yellow", color))
    state_text = SERVICE_STATE_TEXT.get(state, state)
    lines.append(t("UniOne  {state_text}  端口 {port}  策略 {policy}", state_text=state_text, port=port, policy=POLICY_TEXT.get(policy, policy)))
    lines.append("")
    lines.extend(service_lines(view, color))
    if pending:
        lines.append("")
        lines.append(t("{pending} 个待确认，请在设置页确认", pending=pending))
    return lines


# --------------------------------------------------------------------------- test

def test_lines(rows: Iterable[dict], color: bool) -> list[str]:
    """渲染 ``unione test`` 的逐行结果：大模型、供应商、可用|不可用、原因、耗时（按显示宽度对齐）。

    Args:
        rows: ``{"name","provider","ok","reason","ms"}``；reason 只能是核心库的固定中文短语。
    """
    items = list(rows)
    name_w = max([display_width(r["name"]) for r in items] or [1])
    prov_w = max([display_width(r["provider"]) for r in items] or [1])
    res_w = display_width(t("不可用"))
    reason_w = max([display_width(r["reason"] or "") for r in items] or [0])
    lines = []
    for row in items:
        text = t("可用") if row["ok"] else t("不可用")
        shown = paint(text, "green" if row["ok"] else "red", color) + " " * (res_w - display_width(text))
        cells = [pad(row["name"], name_w), pad(row["provider"], prov_w), shown,
                 pad(row["reason"] or "-", max(reason_w, 1)), f"{row['ms']}ms"]
        lines.append("  ".join(cells).rstrip())
    return lines


# --------------------------------------------------------------------------- logs

def local_datetime(stamp: object) -> str:
    """把日志里的 UTC 时间转成本地 ``YYYY-MM-DD HH:MM:SS``；解析失败原样返回（空则 ``-``）。"""
    if not isinstance(stamp, str) or not stamp:
        return "-"
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def log_fields(row: dict, clean=lambda v: v) -> list[str]:
    """把一行请求日志（terminal=true）转成七个文字字段：时间、服务、大模型、协议、Token、耗时、成败。

    大模型缺失（全部失败）显示 ``-``；Token 取不到的一侧显示 ``-``。``clean`` 用于脱敏名称类字段。
    """
    def num(value: object) -> str:
        return "-" if value is None or isinstance(value, bool) else str(value)

    ms = row.get("ms")
    return [local_datetime(row.get("ts")), clean(row.get("service") or "-"), clean(row.get("model_name") or "-"),
            clean(row.get("protocol") or "-"), f"{num(row.get('tokens_in'))}/{num(row.get('tokens_out'))}",
            "-" if ms is None or isinstance(ms, bool) else f"{ms}ms", t("成功") if row.get("ok") else t("失败")]


def log_line(fields: list[str], widths: tuple[int, int, int] = (10, 16, 16)) -> str:
    """拼一行调用行；服务、大模型、协议三列按给定显示宽度补齐（流式输出无法预知全局最大宽度）。"""
    when, service, model, protocol, tokens, ms, outcome = fields
    return " ".join([when, pad(service, widths[0]), pad(model, widths[1]), pad(protocol, widths[2]),
                     tokens, ms, outcome]).rstrip()
