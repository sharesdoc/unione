"""请求日志读取：分页与增量游标。

日志格式见 compose/custom_callbacks.py
（每行一个 JSON，文件 ``<gateway>/logs/requests-YYYYMMDD.jsonl``，字段含 ts、request_id、
service、model_id、model_name、provider_name、protocol、tokens_in、tokens_out、ms、ok、
terminal 等）。

只展示 ``terminal=true`` 的调用行，映射为六字段（时间、大模型服务、大模型、协议、Token 收发、
耗时、成败）加 id；请求/回复正文本来就不在日志里，错误原文（err_msg）也不对外返回。

游标格式（接口文档称“api 假设，实现期以 dev 为准”）：``YYYYMMDD:<偏移>``，偏移是该行
**行尾之后**的字节位置。日志项 ``id`` 就是这一行的游标，因此：
* ``before=<id>`` 返回严格早于该行的更旧的行（新到旧）；
* ``after=<id>`` 返回严格晚于该行的新行（旧到新）。
只处理以换行结尾的完整行，写入中的半行不会被读到。
"""

from __future__ import annotations

from unione_core.i18n import t

import json
import os
import re
import time
from pathlib import Path

from unione_core.redact import redact

FILE_PATTERN = re.compile(r"^requests-(\d{8})\.jsonl$")
CURSOR_PATTERN = re.compile(r"^(\d{8}):(\d{1,15})$")
EVENT_TAIL_BYTES = 256 * 1024  # 概览事件每次最多读日志文件末尾 256KB
WINDOW_BYTES = 16 * 1024 * 1024  # 单次最多读一个文件里最近的 16MB，防止巨型日志撑爆内存


class CursorError(ValueError):
    """游标格式非法。"""


def parse_cursor(text: str) -> tuple[str, int]:
    """解析 ``YYYYMMDD:偏移`` 游标。

    Raises:
        CursorError: 格式非法。
    """
    match = CURSOR_PATTERN.match(text or "")
    if not match:
        raise CursorError(t("游标格式非法"))
    return match.group(1), int(match.group(2))


def format_cursor(day: str, offset: int) -> str:
    """生成游标文本。"""
    return f"{day}:{offset}"


def _clean(value: object) -> str:
    """名称类字段过一遍统一脱敏（正常大模型名/供应商名不会被改动）。"""
    return redact(value, limit=None)


def to_item(day: str, end: int, row: dict) -> dict:
    """把一行 terminal=true 的日志映射成 日志项。

    model 为 null 表示全部失败、无实际应答大模型。Token 取不到为 null。
    """
    model = None
    if row.get("model_id") or row.get("model_name"):
        model = {"id": row.get("model_id"), "name": _clean(row.get("model_name") or ""),
                 "provider_name": _clean(row.get("provider_name") or "")}
    return {"id": format_cursor(day, end), "ts": row.get("ts"), "service": row.get("service"),
            "model": model, "protocol": row.get("protocol"),
            "tokens_in": row.get("tokens_in"), "tokens_out": row.get("tokens_out"),
            "ms": row.get("ms"), "ok": bool(row.get("ok"))}


class LogReader:
    """读取 ``<log_dir>/requests-YYYYMMDD.jsonl`` 的调用行。"""

    def __init__(self, log_dir: str | os.PathLike[str]) -> None:
        self.log_dir = Path(log_dir)

    # ---- 文件枚举与窗口读取 -------------------------------------------------
    def _files(self) -> list[tuple[str, Path]]:
        """按日期升序列出日志文件；目录不存在返回空。"""
        try:
            names = os.listdir(self.log_dir)
        except OSError:
            return []
        found = []
        for name in names:
            match = FILE_PATTERN.match(name)
            if match and (self.log_dir / name).is_file():
                found.append((match.group(1), self.log_dir / name))
        return sorted(found)

    @staticmethod
    def _rows_in(path: Path, start: int, end: int | None) -> tuple[list[tuple[int, dict]], int, bool]:
        """读取 ``[start, end)`` 内的完整行，返回 (调用行[(行尾偏移, 行)], 完整部分末尾偏移, 是否被窗口截断)。

        只保留 terminal=true 的行；JSON 损坏的行直接跳过。窗口超过 16MB 时只取靠后的部分。
        """
        try:
            size = path.stat().st_size
            end = size if end is None else min(end, size)
            if start >= end:
                return [], max(start, 0) if start <= size else size, False
            low = max(start, end - WINDOW_BYTES)
            with path.open("rb") as stream:
                stream.seek(low)
                data = stream.read(end - low)
        except OSError:
            return [], start, False
        position, cut = low, low > start
        if cut:  # 窗口起点落在行中间，丢到第一个换行之后
            first = data.find(b"\n")
            if first < 0:
                return [], start, True
            data, position = data[first + 1:], low + first + 1
        last = data.rfind(b"\n")
        if last < 0:
            return [], position, cut
        complete_end = position + last + 1
        rows: list[tuple[int, dict]] = []
        for line in data[:last].split(b"\n"):
            position += len(line) + 1
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(row, dict) and row.get("terminal") is True:
                rows.append((position, row))
        return rows, complete_end, cut

    # ---- 概览事件：最近的“上下文超限” -------------------------------------------
    def recent_events(self, within_seconds: float = 300.0, limit: int = 5, now: float | None = None) -> list[dict]:
        """返回最近 ``within_seconds`` 秒内的“上下文超限”事件（旧到新，最多 ``limit`` 条）。

        事件来自网关回调写的 ``terminal=true`` 且 ``err_kind=context_length``
        的失败行；只读最新日志文件的末尾 256KB（概览每 5 秒轮询，不能全量扫描），跨天时多看前一个文件。
        事件只含 id（日志游标）、kind、ts、service，不含错误原文、请求正文与密钥。

        Args:
            within_seconds: 只返回此时间窗内的事件，避免菜单栏刚启动时重放旧事件。
            limit: 最多返回条数。
            now: 当前 Unix 秒（测试注入）；默认取系统时钟。

        Returns:
            ``[{"id": "YYYYMMDD:偏移", "kind": "context_exceeded", "ts": ISO 时间, "service": 服务名}]``。
            读不到日志返回空列表，从不抛异常。
        """
        from datetime import datetime, timezone
        moment = time.time() if now is None else now
        found: list[dict] = []
        for day, path in reversed(self._files()[-2:]):
            try:
                size = path.stat().st_size
                low = max(0, size - EVENT_TAIL_BYTES)
                with path.open("rb") as stream:
                    stream.seek(low)
                    data = stream.read()
            except OSError:
                continue
            base = low
            if low > 0:  # 起点落在行中间，丢到第一个换行之后
                cut = data.find(b"\n")
                if cut < 0:
                    continue
                data, base = data[cut + 1:], low + cut + 1
            last = data.rfind(b"\n")
            if last < 0:
                continue
            position, rows = base, []
            for line in data[:last].split(b"\n"):
                position += len(line) + 1
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not (isinstance(row, dict) and row.get("terminal") is True and row.get("ok") is False
                        and row.get("err_kind") == "context_length"):
                    continue
                try:
                    stamp = datetime.strptime(str(row.get("ts")), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if moment - stamp.timestamp() > within_seconds:
                    continue
                rows.append({"id": format_cursor(day, position), "kind": "context_exceeded",
                             "ts": row.get("ts"), "service": _clean(row.get("service") or "")})
            found = rows + found
            if len(found) >= limit:
                break
        return found[-limit:]

    # ---- 向更旧翻页 -------------------------------------------------
    def page(self, limit: int, before: str | None = None) -> tuple[list[dict], str | None]:
        """返回最新的 ``limit`` 条调用行（新到旧）与下一页游标。

        Args:
            limit: 1~500。
            before: 上一页的 ``next_before``；省略表示从最新开始。

        Returns:
            ``(items, next_before)``；没有更旧的行时 ``next_before`` 为 None。

        Raises:
            CursorError: before 非法。
        """
        cutoff = parse_cursor(before) if before else None
        items: list[dict] = []
        for day, path in reversed(self._files()):
            end = None
            if cutoff:
                if day > cutoff[0]:
                    continue
                if day == cutoff[0]:
                    end = cutoff[1]
            rows, _complete, _cut = self._rows_in(path, 0, end)
            for offset, row in reversed(rows):
                if cutoff and day == cutoff[0] and offset >= cutoff[1]:
                    continue
                items.append(to_item(day, offset, row))
                if len(items) > limit:
                    return items[:limit], items[limit - 1]["id"]
        return items, None

    # ---- 向更新增量 -------------------------------------------------
    def latest_cursor(self) -> str:
        """当前最新完整行末尾的游标；没有日志文件时用今天的 0 偏移。"""
        files = self._files()
        if not files:
            from datetime import datetime, timezone
            return format_cursor(datetime.now(timezone.utc).strftime("%Y%m%d"), 0)
        day, path = files[-1]
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                low = max(0, size - 65536)
                stream.seek(low)
                tail = stream.read()
        except OSError:
            return format_cursor(day, 0)
        last = tail.rfind(b"\n")
        return format_cursor(day, low + last + 1 if last >= 0 else (0 if low == 0 else size))

    def new(self, after: str | None, limit: int) -> tuple[list[dict], str, bool]:
        """返回游标之后新增的调用行（旧到新）。

        Args:
            after: 上一次的 ``next_after``；省略时不返回日志项，只返回当前最新游标。
            limit: 1~500；新增超过时只保留最新 limit 条并标 truncated。

        Returns:
            ``(items, next_after, truncated)``。

        Raises:
            CursorError: after 非法。
        """
        if not after:
            return [], self.latest_cursor(), False
        cursor = parse_cursor(after)
        collected: list[dict] = []
        truncated = False
        next_after = after
        for day, path in self._files():
            if day < cursor[0]:
                continue
            start = cursor[1] if day == cursor[0] else 0
            rows, complete_end, cut = self._rows_in(path, start, None)
            truncated = truncated or cut
            for offset, row in rows:
                collected.append(to_item(day, offset, row))
            next_after = format_cursor(day, max(complete_end, start))
        if len(collected) > limit:
            collected, truncated = collected[-limit:], True
        return collected, next_after, truncated
