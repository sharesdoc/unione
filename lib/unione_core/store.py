"""Permission-safe, locked JSON persistence for UniOne configuration."""

from __future__ import annotations

import copy
import fcntl
import json
import os
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from . import models

CURRENT_SCHEMA = 1
LOCK_TIMEOUT_SECONDS = 5.0
BACKUP_LIMIT = 5
CONFIG_FILE = "config.json"
SECRETS_FILE = "secrets.json"
JOURNAL_FILE = ".config-transaction.json"


class StorageError(RuntimeError):
    """Safe-to-display storage error that never includes persisted values."""


class ConflictError(StorageError):
    """Raised when a lock times out or an expected revision is stale."""


class CorruptDataError(StorageError):
    """Raised when persisted data is invalid and requires manual recovery."""


def home_path(home: str | os.PathLike[str] | None = None) -> Path:
    """Resolve the UniOne data directory without reading or writing elsewhere."""
    if home is not None:
        return Path(home).expanduser()
    configured = os.environ.get("UNIONE_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".unione"


def _ensure_layout(root: Path) -> None:
    """Create and secure the private data directories used by this module."""
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        (root / "run").mkdir(mode=0o700, exist_ok=True)
        os.chmod(root / "run", 0o700)
        (root / "backups").mkdir(mode=0o700, exist_ok=True)
        os.chmod(root / "backups", 0o700)
    except OSError as exc:
        raise StorageError("cannot prepare private storage directory") from exc


@contextmanager
def _file_lock(lock_path: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Hold a stable lock inode exclusively for a bounded interval."""
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = None
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.fchmod(descriptor, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ConflictError("configuration lock timed out")
                time.sleep(min(0.025, max(0.0, deadline - time.monotonic())))
        yield
    except ConflictError:
        raise
    except OSError as exc:
        raise StorageError("configuration lock failed") from exc
    finally:
        if descriptor is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(descriptor)


@contextmanager
def _lock(root: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Hold the stable config.lock inode exclusively for a bounded interval."""
    _ensure_layout(root)
    with _file_lock(root / "run" / "config.lock", timeout):
        yield


def _json_bytes(value: object) -> bytes:
    """Encode stable UTF-8 JSON and a terminal newline."""
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _atomic_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Atomically replace one file, syncing both its contents and parent dir."""
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        # os.replace is the write's commit point. The temp already has mode;
        # a later fsync error must not be reported as if the old file remained.
        try:
            _fsync_directory(path.parent)
        except OSError:
            pass
    except OSError as exc:
        raise StorageError("atomic file write failed") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def _fsync_directory(path: Path) -> None:
    """Persist directory entry changes where the platform supports it."""
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_json_write(path: str | os.PathLike[str], value: object, mode: int = 0o600) -> None:
    """Safely replace a JSON file; callers needing serialization must hold a lock."""
    _atomic_bytes(Path(path), _json_bytes(value), mode)


def locked_json_read(path: str | os.PathLike[str], lock_path: str | os.PathLike[str] | None = None) -> object:
    """Read JSON while holding a stable adjacent lock file for up to five seconds."""
    target = Path(path)
    lock_file = Path(lock_path) if lock_path is not None else target.with_suffix(target.suffix + ".lock")
    with _file_lock(lock_file):
        return _read_json_file(target)


def _read_json_file(path: Path) -> object:
    """Load one JSON object while converting parse and I/O details to safe errors."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise CorruptDataError("stored JSON must be a regular file; restore it from backups")
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except CorruptDataError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CorruptDataError("stored JSON is unreadable; restore it from backups") from exc


def _recover_transaction(root: Path) -> None:
    """Recover a prepared transaction by rollback or a committed one by roll-forward."""
    journal = root / JOURNAL_FILE
    if not os.path.lexists(journal):
        return
    try:
        if not stat.S_ISREG(journal.lstat().st_mode):
            raise CorruptDataError("configuration transaction is invalid; restore it from backups")
        value = _read_json_file(journal)
        if not isinstance(value, dict) or not isinstance(value.get("phase"), str) or value.get("phase") not in {"prepared", "committed"}:
            raise CorruptDataError("configuration transaction is invalid; restore it from backups")
        allowed = {"phase", "old_config", "old_secrets", "config", "secrets"}
        if set(value) != allowed:
            raise CorruptDataError("configuration transaction is invalid; restore it from backups")
        if not isinstance(value.get("config"), dict) or not isinstance(value.get("secrets"), dict):
            raise CorruptDataError("configuration transaction is invalid; restore it from backups")
        _validate_pair(value["config"], value["secrets"])
        if value["phase"] == "committed":
            _atomic_bytes(root / CONFIG_FILE, _json_bytes(value["config"]), 0o600)
            _atomic_bytes(root / SECRETS_FILE, _json_bytes(value["secrets"]), 0o600)
        else:
            old_config, old_secrets = value.get("old_config"), value.get("old_secrets")
            if (old_config is None) != (old_secrets is None):
                raise CorruptDataError("configuration transaction is invalid; restore it from backups")
            if old_config is None:
                for target in (root / CONFIG_FILE, root / SECRETS_FILE):
                    try:
                        target.unlink()
                    except FileNotFoundError:
                        pass
            else:
                if not isinstance(old_config, dict) or not isinstance(old_secrets, dict):
                    raise CorruptDataError("configuration transaction is invalid; restore it from backups")
                _validate_pair(old_config, old_secrets)
                _atomic_bytes(root / CONFIG_FILE, _json_bytes(old_config), 0o600)
                _atomic_bytes(root / SECRETS_FILE, _json_bytes(old_secrets), 0o600)
        journal.unlink()
        _fsync_directory(root)
    except CorruptDataError:
        raise
    except (OSError, StorageError, models.ValidationError) as exc:
        raise CorruptDataError("configuration transaction recovery failed; restore it from backups") from exc


def _commit_pair(root: Path, config: dict, secrets_value: dict,
                 old_config: dict | None, old_secrets: dict | None) -> None:
    """Commit a consistent pair; the committed journal record is the commit point."""
    _validate_pair(config, secrets_value)
    journal = root / JOURNAL_FILE
    prepared = {
        "phase": "prepared", "old_config": old_config, "old_secrets": old_secrets,
        "config": config, "secrets": secrets_value,
    }
    _atomic_bytes(journal, _json_bytes(prepared), 0o600)
    try:
        _atomic_bytes(root / CONFIG_FILE, _json_bytes(config), 0o600)
        _atomic_bytes(root / SECRETS_FILE, _json_bytes(secrets_value), 0o600)
        committed = {**prepared, "phase": "committed"}
        _atomic_bytes(journal, _json_bytes(committed), 0o600)
    except (OSError, StorageError) as exc:
        try:
            _recover_transaction(root)
        except CorruptDataError as recovery_error:
            raise recovery_error from exc
        raise StorageError("configuration write failed; previous data restored") from exc
    # A cleanup failure cannot undo the committed pair; next access replays it.
    try:
        journal.unlink()
        _fsync_directory(root)
    except OSError:
        pass


def _validate_pair(config: dict, secrets_value: dict) -> None:
    """Validate the coupled persisted documents without exposing secret values."""
    models.validate_secrets(secrets_value)
    models.validate_config(config, secrets_value)


def _load_pair(root: Path) -> tuple[dict, dict]:
    """Read or initialize a complete pair, refusing incomplete first-run state."""
    _recover_transaction(root)
    config_path, secrets_path = root / CONFIG_FILE, root / SECRETS_FILE
    config_exists, secrets_exists = os.path.lexists(config_path), os.path.lexists(secrets_path)
    if not config_exists and not secrets_exists:
        config, secrets_value = models.default_config(), models.default_secrets()
        _commit_pair(root, config, secrets_value, None, None)
        return config, secrets_value
    if config_exists != secrets_exists:
        raise CorruptDataError("only one configuration file exists; restore the pair from backups")
    try:
        if not stat.S_ISREG(config_path.lstat().st_mode) or not stat.S_ISREG(secrets_path.lstat().st_mode):
            raise CorruptDataError("configuration files must be regular files; restore them from backups")
    except OSError as exc:
        raise CorruptDataError("stored configuration is unavailable; restore it from backups") from exc
    config = _read_json_file(config_path)
    secrets_value = _read_json_file(secrets_path)
    if not isinstance(config, dict) or not isinstance(secrets_value, dict):
        raise CorruptDataError("stored configuration is invalid; restore it from backups")
    try:
        models.validate_secrets(secrets_value)
    except models.ValidationError as exc:
        raise CorruptDataError("stored configuration is invalid; restore it from backups") from exc
    config, secrets_value = _upgrade_pair(root, config, secrets_value)
    migrate_config(config)
    try:
        _validate_pair(config, secrets_value)
    except models.ValidationError as exc:
        raise CorruptDataError("stored configuration is invalid; restore it from backups") from exc
    os.chmod(config_path, 0o600)
    os.chmod(secrets_path, 0o600)
    return config, secrets_value


def migrate_config(config: dict) -> None:
    """把旧版本程序写下的配置就地补齐到当前结构（内存迁移，下次写入时落盘）。

    读取配置与安装前校验数据目录都必须先走同一套迁移，
    否则旧版本留下的配置（如缺 snippet、scan.disabled_paths）会被新校验误判为不合法。

    参数:
        config: 已解析的 config.json 对象，原地修改。
    """
    _migrate_review(config)
    _migrate_protocol(config)
    _migrate_protocols(config)
    _migrate_auth_style(config)
    _migrate_auto_disabled(config)
    _migrate_scan(config)
    _migrate_snippet(config)
    _migrate_ui_lang(config)


def _migrate_review(config: dict) -> None:
    """把旧数据里的 review=pending 就地视为 confirmed（内存迁移，下次写入时落盘）。

    “确认”步骤已取消，字段仅为兼容保留；
    非 list/非 dict 的畸形数据原样放过，交给后续校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    for key in ("providers", "models"):
        items = config.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("review") == "pending":
                    item["review"] = "confirmed"


def _migrate_protocol(config: dict) -> None:
    """把旧数据里的协议 ``openai`` 就地视为 ``openai-chat``（内存迁移，下次写入时落盘）。

    畸形数据原样放过，交给后续校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    providers = config.get("providers")
    if isinstance(providers, list):
        for item in providers:
            if isinstance(item, dict) and item.get("protocol") in models.LEGACY_PROTOCOLS:
                item["protocol"] = models.LEGACY_PROTOCOLS[item["protocol"]]


def _migrate_protocols(config: dict) -> None:
    """旧供应商没有 ``protocols`` 时补齐：当前所用协议按已知支持，另一协议未检测（内存迁移，下次写入时落盘）。

    畸形数据（协议/地址不是字符串）原样放过，交给后续校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    providers = config.get("providers")
    if isinstance(providers, list):
        for item in providers:
            if (isinstance(item, dict) and "protocols" not in item and isinstance(item.get("protocol"), str)
                    and isinstance(item.get("base_url"), str)):
                item["protocols"] = models.default_protocols(item["protocol"], item["base_url"])


def _migrate_auto_disabled(config: dict) -> None:
    """供应商/大模型的 ``auto_disabled`` 与 ``manual_enabled_at`` 是可选字段，旧配置没有它们，
    按“从未自动停用/从未手动启用”读取，不补写；格式不合法的值（手工改坏）就地丢弃，免得整份配置校验失败。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    for key in ("providers", "models"):
        items = config.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            value = item.get("auto_disabled")
            if "auto_disabled" in item and not (isinstance(value, dict) and set(value) == {"reason", "at"}
                                                and value["reason"] in models.AUTO_DISABLE_REASONS
                                                and models._is_timestamp(value["at"])):
                del item["auto_disabled"]
            if "manual_enabled_at" in item and not models._is_timestamp(item["manual_enabled_at"]):
                del item["manual_enabled_at"]


def _migrate_auth_style(config: dict) -> None:
    """旧供应商没有 ``auth_style`` 时补齐（内存迁移，下次写入时落盘）。

    Anthropic 协议的旧供应商先按 ``bearer`` 处理（它们的密钥多半来自
    Claude Code 的 ANTHROPIC_AUTH_TOKEN，属 Bearer 用法），并记 ``auth_verified=False``，由启动后的检测
    （先 x-api-key、被 401/403 拒绝再 bearer）以检测结果为准；OpenAI 协议恒为 Bearer，记 ``bearer`` 且已确认。
    畸形数据（协议不是字符串）原样放过，交给后续校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    providers = config.get("providers")
    if isinstance(providers, list):
        for item in providers:
            if isinstance(item, dict) and "auth_style" not in item and isinstance(item.get("protocol"), str):
                item["auth_style"] = "bearer"
                item["auth_verified"] = models.canonical_protocol(item["protocol"]) != "anthropic"


def _migrate_scan(config: dict) -> None:
    """旧配置没有 ``scan.disabled_paths`` 时补空列表（全部路径视为启用），没有 ``scan.name_anchors`` 时补空对象（内存迁移，下次写入时落盘）。

    畸形数据原样放过，交给后续校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    scan = config.get("scan")
    if isinstance(scan, dict) and "disabled_paths" not in scan:
        scan["disabled_paths"] = []
    if isinstance(scan, dict) and "name_anchors" not in scan:   # 旧配置补空的名称锚定表
        scan["name_anchors"] = {}


def _migrate_snippet(config: dict) -> None:
    """旧配置没有 ``snippet``（接入页片段自定义项）时补默认值；缺的子项也补（内存迁移，下次写入时落盘）。

    畸形数据（非 dict）原样放过，交给后续校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    defaults = models.default_snippet_prefs()
    current = config.get("snippet")
    if current is None:
        config["snippet"] = defaults
        return
    if isinstance(current, dict):
        for client, fields in defaults.items():
            if client not in current:
                current[client] = fields
            elif isinstance(current[client], dict):
                for name, default in fields.items():
                    current[client].setdefault(name, default)


def _migrate_ui_lang(config: dict) -> None:
    """旧配置没有 ``settings.ui_lang``（界面语言）时补 ``None``（跟随系统）；畸形数据原样放过，交给校验报错。

    Args:
        config: 刚读到的配置（原地修改）。
    """
    settings = config.get("settings")
    if isinstance(settings, dict):
        settings.setdefault("ui_lang", None)


def _upgrade_pair(root: Path, config: dict, secrets_value: dict) -> tuple[dict, dict]:
    """Back up before supported schema upgrades; reject unknown future versions."""
    schema = config.get("schema")
    if type(schema) is not int or schema > CURRENT_SCHEMA or schema < 0:
        raise CorruptDataError("configuration schema is unsupported; restore a compatible backup")
    revision = config.get("revision", 0)
    if type(revision) is not int or revision < 0:
        raise CorruptDataError("configuration revision is invalid; restore it from backups")
    if schema == CURRENT_SCHEMA:
        return config, secrets_value
    _create_backup_locked(root, config, secrets_value)
    migrated = copy.deepcopy(config)
    defaults = models.default_config()
    for key, default in defaults.items():
        if key not in migrated:
            migrated[key] = copy.deepcopy(default)
    migrated["schema"] = CURRENT_SCHEMA
    migrated["revision"] = revision + 1
    migrated["updated_at"] = models.utc_now()
    _commit_pair(root, migrated, secrets_value, config, secrets_value)
    return migrated, secrets_value


def read(home: str | os.PathLike[str] | None = None) -> dict:
    """Read the complete configuration under the shared lock, initializing once."""
    root = home_path(home)
    with _lock(root):
        config, _ = _load_pair(root)
        return copy.deepcopy(config)


def _read_pair(home: str | os.PathLike[str] | None = None) -> tuple[dict, dict]:
    """Internal pair reader used by secret accessors without exposing mutable state."""
    root = home_path(home)
    with _lock(root):
        config, secrets_value = _load_pair(root)
        return copy.deepcopy(config), copy.deepcopy(secrets_value)


def _update_pair(mutator: Callable[[dict, dict], object], expected_revision: int | None = None,
                 home: str | os.PathLike[str] | None = None) -> dict:
    """Apply one locked transaction that may update both documents."""
    root = home_path(home)
    with _lock(root):
        config, secrets_value = _load_pair(root)
        if expected_revision is not None and expected_revision != config["revision"]:
            raise ConflictError("configuration revision conflict")
        next_config, next_secrets = copy.deepcopy(config), copy.deepcopy(secrets_value)
        result = mutator(next_config, next_secrets)
        if isinstance(result, tuple) and len(result) == 2:
            next_config, next_secrets = result
        elif isinstance(result, dict):
            next_config = result
        old_access = secrets_value.get("access", {})
        new_access = next_secrets.get("access", {}) if isinstance(next_secrets, dict) else None
        old_access_value = old_access.get("value") if isinstance(old_access, dict) else None
        new_access_value = new_access.get("value") if isinstance(new_access, dict) else None
        if old_access_value and not new_access_value:
            raise models.ValidationError("secrets.access.value cannot be cleared once configured")
        if old_access_value and new_access_value != old_access_value:
            old_alias = old_access.get("key_alias")
            new_alias = new_access.get("key_alias") if isinstance(new_access, dict) else None
            old_timestamp = old_access.get("updated_at")
            new_timestamp = new_access.get("updated_at") if isinstance(new_access, dict) else None
            if new_alias == old_alias:
                raise models.ValidationError("access key rotation must use a new key_alias")
            if not models._is_timestamp(new_timestamp):
                raise models.ValidationError("access key rotation requires a valid UTC updated_at")
            old_time = datetime.fromisoformat(old_timestamp.replace("Z", "+00:00"))
            new_time = datetime.fromisoformat(new_timestamp.replace("Z", "+00:00"))
            if new_time <= old_time:
                raise models.ValidationError("access key rotation updated_at must be later than the previous timestamp")
        next_config["revision"] = config["revision"] + 1
        next_config["updated_at"] = models.utc_now()
        _commit_pair(root, next_config, next_secrets, config, secrets_value)
        return copy.deepcopy(next_config)


def update(mutator: Callable[[dict], object], expected_revision: int | None = None,
           home: str | os.PathLike[str] | None = None) -> dict:
    """Update config under lock, validate it, and increment revision once.

    Mutators may modify their argument and return None, or return a replacement
    configuration dictionary. A stale expected_revision raises ConflictError.
    """
    def apply(config: dict, _secrets: dict) -> object:
        result = mutator(config)
        return config if result is None else result

    return _update_pair(apply, expected_revision=expected_revision, home=home)


def backup(home: str | os.PathLike[str] | None = None) -> Path:
    """Create an immutable paired snapshot and retain only the newest five."""
    root = home_path(home)
    with _lock(root):
        config, secrets_value = _load_pair(root)
        return _create_backup_locked(root, config, secrets_value)


def _create_backup_locked(root: Path, config: dict, secrets_value: dict) -> Path:
    """Write and prune a paired backup while caller holds config.lock."""
    backups = root / "backups"
    backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(backups, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
    folder = backups / stamp
    try:
        folder.mkdir(mode=0o700)
        os.chmod(folder, 0o700)
        _atomic_bytes(folder / CONFIG_FILE, _json_bytes(config), 0o600)
        _atomic_bytes(folder / SECRETS_FILE, _json_bytes(secrets_value), 0o600)
        _fsync_directory(folder)
        _fsync_directory(backups)
    except (OSError, StorageError) as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise StorageError("paired backup failed") from exc
    snapshots = sorted((item for item in backups.iterdir() if _is_complete_backup(item)), key=lambda item: item.name)
    for obsolete in snapshots[:-BACKUP_LIMIT]:
        try:
            shutil.rmtree(obsolete)
        except OSError as exc:
            raise StorageError("backup retention cleanup failed") from exc
    return folder


def read_runtime(name: str, default: object = None, home: str | os.PathLike[str] | None = None) -> object:
    """Read a JSON file beneath run/ with its named stable lock."""
    if name not in {"health.json", "sync-state.json", "health-cursor.json"}:
        raise ValueError("unsupported runtime filename")
    root = home_path(home)
    _ensure_layout(root)
    target = root / "run" / name
    with _file_lock(_runtime_lock_path(root, name)):
        if not os.path.lexists(target):
            return copy.deepcopy(default)
        return _read_json_file(target)


def write_runtime(name: str, value: object, home: str | os.PathLike[str] | None = None) -> None:
    """Atomically write a JSON file beneath run/ with its named stable lock."""
    if name not in {"health.json", "sync-state.json", "health-cursor.json"}:
        raise ValueError("unsupported runtime filename")
    root = home_path(home)
    _ensure_layout(root)
    target = root / "run" / name
    with _file_lock(_runtime_lock_path(root, name)):
        atomic_json_write(target, value, 0o600)


def _runtime_lock_path(root: Path, name: str) -> Path:
    """Map runtime data files to their stable lock files from ."""
    return root / "run" / ("sync.lock" if name == "sync-state.json" else "health.lock")


def _is_complete_backup(folder: Path) -> bool:
    """Count only directories holding both valid JSON snapshot files."""
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            return False
        for filename in (CONFIG_FILE, SECRETS_FILE):
            path = folder / filename
            if not stat.S_ISREG(path.lstat().st_mode):
                return False
            if not isinstance(_read_json_file(path), dict):
                return False
        return True
    except (OSError, CorruptDataError):
        return False
