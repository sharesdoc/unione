"""“最大输出”数值来源记录：存放在运行目录 ``run/max_output_source.json``，不进配置结构。

页面悬停显示数值来源；未知来源显示“来源未记录”。

文件形态：``{"models": {模型 id: {"source": 来源键, "value": 当时写入的数值}}}``。
记下 ``value`` 是为了防止“来源与数值对不上”：配置里的值被别的途径（直接改配置文件、旧版本）改过后，
记录的数值与当前值不一致，读取时视为没有记录，页面显示“来源未记录”，而不是给出错误的出处。

来源键（:data:`SOURCES`）：``upstream``（上游报错/元数据）、``litellm``（LiteLLM 参数表）、``models.dev``、``openrouter``
（联网公开资料）、``manual``（手动输入）、``measure``（深度测量）。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from . import store

FILE = "max_output_source.json"
SOURCES = ("upstream", "litellm", "models.dev", "openrouter", "manual", "measure")
_LOCK = threading.Lock()


def _path(home) -> Path:
    return store.home_path(home) / "run" / FILE


def _load(home) -> dict:
    """读文件；不存在、损坏、形状不对一律当空表（不抛错）。"""
    try:
        doc = json.loads(_path(home).read_text("utf-8"))
        models = doc.get("models") if isinstance(doc, dict) else None
        return {k: v for k, v in models.items() if isinstance(v, dict)} if isinstance(models, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(home, models: dict) -> None:
    """原子写（先写临时文件再替换）；失败只吞掉——来源记录丢了不影响主流程。"""
    path = _path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"models": models}, ensure_ascii=False, sort_keys=True), "utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def read(home=None) -> dict:
    """返回 ``{模型 id: {"source", "value"}}``。"""
    with _LOCK:
        return _load(home)


def record(home, model_id: str, source: str, value: int) -> None:
    """记下某模型最大输出的来源（覆盖旧记录）。未知来源键忽略。"""
    if source not in SOURCES or not isinstance(value, int) or isinstance(value, bool):
        return
    with _LOCK:
        models = _load(home)
        models[model_id] = {"source": source, "value": value}
        _save(home, models)


def forget(home, model_id: str) -> None:
    """删除某模型的来源记录（最大输出被清空时用）。"""
    with _LOCK:
        models = _load(home)
        if models.pop(model_id, None) is not None:
            _save(home, models)


def record_manual(home, model_id: str, value: int | None) -> None:
    """手动设定后的记账：清空则删除记录；数值与已记录的一致（只是把原值原样保存）则保留原来源，否则记为手动。"""
    if value is None:
        forget(home, model_id)
        return
    with _LOCK:
        models = _load(home)
        old = models.get(model_id)
        if isinstance(old, dict) and old.get("value") == value and old.get("source") in SOURCES:
            return
        models[model_id] = {"source": "manual", "value": value}
        _save(home, models)


def source_of(models: dict, model_id: str, value) -> str | None:
    """取某模型当前数值的来源键；没有记录、数值对不上或无数值返回 ``None``（页面显示“来源未记录”）。"""
    rec = models.get(model_id)
    if value is None or not isinstance(rec, dict) or rec.get("value") != value or rec.get("source") not in SOURCES:
        return None
    return rec["source"]
