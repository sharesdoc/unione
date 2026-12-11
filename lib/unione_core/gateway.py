"""Prepare and install the isolated UniOne LiteLLM gateway."""

from __future__ import annotations

import os
import json
import stat
import subprocess
from pathlib import Path

from . import models
from . import store
from .store import home_path

GATEWAY_PORT = 4321
COMPOSE_NAME = "docker-compose.quickstart.yml"
OWNER_MARKER = ".unione-owned.json"
_ROOT_ENTRIES = {OWNER_MARKER, "config.json", "secrets.json", "backups", "run", "logs", "gateway"}
# unione_proxy.py is the mounted front proxy.
_GATEWAY_ENTRIES = {"config.yaml", "custom_callbacks.py", "unione_proxy.py", "logs", ".gitignore"}
_INSTALLED_ENTRIES = _GATEWAY_ENTRIES | {".env", COMPOSE_NAME, "quickstart.sh", "quickstart.ps1",
                                         "litellm-gateway", "litellm-gateway.cmd"}


class GatewayError(RuntimeError):
    """Safe-to-display gateway installation or lifecycle failure."""


def _project_root(repo_root: str | os.PathLike[str] | None) -> Path:
    """Resolve the checkout containing the pinned Compose and callback templates."""
    return Path(repo_root).expanduser().resolve() if repo_root else Path(__file__).resolve().parents[2]


def _private_directory(path: Path) -> None:
    """Create a private directory while refusing links to unrelated data."""
    if path.is_symlink():
        raise GatewayError("gateway directory must not be a symbolic link")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.is_dir() or path.is_symlink():
            raise GatewayError("gateway path is not a private directory")
        path.chmod(0o700)
    except OSError as exc:
        raise GatewayError("cannot prepare gateway directory") from exc


def _claim_root(root: Path, existed: bool) -> None:
    """Read-only validate an existing root before marking it as app-owned."""
    marker = root / OWNER_MARKER
    try:
        if root.is_symlink() or not root.is_dir():
            raise GatewayError("data root is not a private directory")
        entries = {entry.name for entry in root.iterdir()}
        if entries - _ROOT_ENTRIES:
            raise GatewayError("existing data directory is not a recognized UniOne root")
        gateway = root / "gateway"
        if os.path.lexists(gateway):
            if gateway.is_symlink() or not gateway.is_dir():
                raise GatewayError("existing gateway directory is not app-owned")
            if {entry.name for entry in gateway.iterdir()} - _INSTALLED_ENTRIES:
                raise GatewayError("existing gateway directory contains unknown files")
        if os.path.lexists(marker):
            _assert_owned_root(root)
            return
        if existed and entries and not {"config.json", "secrets.json"} <= entries:
            raise GatewayError("existing data directory is not a recognized UniOne root")
        if existed and entries:
            try:
                existing = json.loads((root / "config.json").read_text(encoding="utf-8"))
                # 与读取配置一致，先补齐旧版本结构再校验
                if isinstance(existing, dict):
                    store.migrate_config(existing)
                models.validate_config(existing)
                models.validate_secrets(json.loads((root / "secrets.json").read_text(encoding="utf-8")))
            except (OSError, UnicodeError, ValueError, models.ValidationError) as exc:
                raise GatewayError("existing data directory is not a valid UniOne root") from exc
        payload = json.dumps({"kind": "unione-data-root", "path": str(root.resolve())}) + "\n"
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    except GatewayError:
        raise
    except OSError as exc:
        raise GatewayError("cannot mark UniOne data directory") from exc


def _assert_owned_root(root: Path) -> None:
    """Reject an unmarked, linked, or relocated data root before deletion."""
    marker = root / OWNER_MARKER
    try:
        if root.is_symlink() or not stat.S_ISREG(marker.lstat().st_mode):
            raise GatewayError("data directory has no valid UniOne ownership marker")
        identity = json.loads(marker.read_text(encoding="utf-8"))
        if identity != {"kind": "unione-data-root", "path": str(root.resolve())}:
            raise GatewayError("data directory ownership marker does not match its path")
    except GatewayError:
        raise
    except (OSError, ValueError) as exc:
        raise GatewayError("data directory has no valid UniOne ownership marker") from exc


def _safe_environment() -> dict[str, str]:
    """Remove inherited Compose overrides and secret values before invocation."""
    blocked = {"POSTGRES_PASSWORD", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "LITELLM_BIND",
               "LITELLM_PORT", "LITELLM_DIR", "LITELLM_COMPOSE_URL", "LITELLM_SCRIPT_URL"}
    return {key: value for key, value in os.environ.items()
            if not key.startswith("COMPOSE_") and key not in blocked}


def configured_port(gateway: Path) -> int:
    """Return the gateway host port recorded in ``settings.port`` (default 4321).

    the port is user-changeable, so
    the installed ``.env`` is validated against the saved setting instead of a
    constant. A missing or unreadable config falls back to ``GATEWAY_PORT``.

    Args:
        gateway: The ``<home>/gateway`` directory.
    """
    root = gateway.parent
    if not (root / "config.json").is_file():
        return GATEWAY_PORT
    try:
        return int(store.read(root)["settings"]["port"])
    except (store.StorageError, KeyError, TypeError, ValueError):
        return GATEWAY_PORT


def _cksum_project(path: Path) -> str:
    """Return ``litellm-gateway-<POSIX cksum of path>`` for exactly the given path text.

    Raises:
        GatewayError: ``cksum`` is unavailable or produced unusable output.
    """
    try:
        result = subprocess.run(["cksum"], input=str(path), text=True,
                                capture_output=True, env=_safe_environment(), check=False)
    except OSError as exc:
        raise GatewayError("cannot verify isolated gateway project") from exc
    parts = result.stdout.split()
    if result.returncode != 0 or len(parts) < 2 or not parts[0].isdigit():
        raise GatewayError("cannot verify isolated gateway project")
    return f"litellm-gateway-{parts[0]}"


def _expected_project(gateway: Path) -> str:
    """Reproduce the project name derived from the symlink-resolved gateway path."""
    return _cksum_project(gateway.resolve())


def _accepted_projects(gateway: Path) -> list[str]:
    """Return every name this directory may legitimately carry (resolved first).

    the external installer hashes the path
    as given (symlinks unresolved) while verification hashes the resolved path,
    so a data directory under a symlink was locked out after install. Both
    spellings of the SAME directory are accepted; the name is still derived
    from this directory, never an arbitrary value. Already-installed
    instances (old, unresolved convention) keep working.
    """
    names = [_expected_project(gateway)]
    raw = Path(os.path.abspath(gateway))
    if raw != gateway.resolve():
        names.append(_cksum_project(raw))
    return names


def _installed_project(gateway: Path) -> str:
    """Validate the existing private .env before any external lifecycle action."""
    try:
        env_file = gateway / ".env"
        metadata = env_file.lstat()
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & ~0o600:
            raise GatewayError("gateway .env must be a private regular file")
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise GatewayError("gateway installation is unavailable") from exc
    except UnicodeError as exc:
        raise GatewayError("gateway .env is unreadable") from exc

    def one_value(name: str) -> str:
        """Require exactly one installer-generated value without exposing it."""
        values = [line[len(name) + 1:] for line in lines if line.startswith(name + "=")]
        if len(values) != 1:
            raise GatewayError("gateway .env is missing required installation metadata")
        return values[0]

    # accept resolved and unresolved spellings.
    recorded = one_value("COMPOSE_PROJECT_NAME")
    if recorded not in _accepted_projects(gateway):
        raise GatewayError("gateway project identity does not match this directory")
    expected = recorded
    if one_value("LITELLM_PORT") != str(configured_port(gateway)) or one_value("LITELLM_BIND") != "127.0.0.1:":
        raise GatewayError("gateway .env does not use the local fixed endpoint")
    return expected


def _verify_project_removed(project: str, environment: dict[str, str]) -> None:
    """Prove the target project's containers and database volume are absent."""
    commands = (
        ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
    )
    try:
        results = [subprocess.run(command, env=environment, capture_output=True,
                                  text=True, check=False) for command in commands]
    except OSError as exc:
        raise GatewayError("cannot verify gateway data removal") from exc
    if any(result.returncode != 0 for result in results):
        raise GatewayError("cannot verify gateway data removal")
    if results[0].stdout.strip() or f"{project}_postgres_data" in results[1].stdout.splitlines():
        raise GatewayError("gateway containers or database volume remain; local data was kept")


def _assert_install_owned(root: Path) -> None:
    """Refuse destructive work when an existing root contains foreign entries."""
    _assert_owned_root(root)
    if {entry.name for entry in root.iterdir()} - _ROOT_ENTRIES:
        raise GatewayError("unrecognized files in UniOne data directory")
    gateway = root / "gateway"
    if {entry.name for entry in gateway.iterdir()} - _INSTALLED_ENTRIES:
        raise GatewayError("unrecognized gateway files remain")
    try:
        for path in (gateway / ".env", gateway / COMPOSE_NAME):
            if not stat.S_ISREG(path.lstat().st_mode):
                raise GatewayError("gateway install file is not a regular file")
    except OSError as exc:
        raise GatewayError("gateway installation is unavailable") from exc


def _remove_owned_root(root: Path) -> None:
    """Preflight every managed path, then unlink regular files and empty dirs."""
    _assert_owned_root(root)
    try:
        if {entry.name for entry in root.iterdir()} - _ROOT_ENTRIES:
            raise GatewayError("unrecognized files in UniOne data directory; local data was kept")
        gateway = root / "gateway"
        if gateway.is_dir() and {entry.name for entry in gateway.iterdir()} - _GATEWAY_ENTRIES:
            raise GatewayError("unrecognized gateway files remain; local data was kept")
        paths = list(root.rglob("*"))
        device = root.stat().st_dev
        for path in paths:
            metadata = path.lstat()
            if metadata.st_dev != device or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
                raise GatewayError("unsafe data-directory entry; local data was kept")
        for path in sorted((path for path in paths if path.is_file()), key=lambda item: len(item.parts), reverse=True):
            path.unlink()
        for path in sorted((path for path in paths if path.is_dir()), key=lambda item: len(item.parts), reverse=True):
            path.rmdir()
        root.rmdir()
    except GatewayError:
        raise
    except OSError as exc:
        raise GatewayError("cannot remove UniOne data directory") from exc


def _copy_if_absent(source: Path, target: Path, *, refresh: bool = False) -> None:
    """Create a 0600 template copy without replacing existing gateway settings.

    Args:
        source: Versioned template in the checkout.
        target: File inside the private gateway directory.
        refresh: Replace an existing regular file (for code the app owns, such
            as the front proxy, which must follow the checkout on reinstall).
    """
    created = False
    try:
        payload = source.read_bytes()
        if os.path.lexists(target):
            if not stat.S_ISREG(target.lstat().st_mode):
                raise GatewayError("gateway configuration must be a regular file")
            if refresh:
                target.unlink()
            else:
                target.chmod(0o600)
                return
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = -1
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if descriptor >= 0:
                os.close(descriptor)
    except GatewayError:
        raise
    except OSError as exc:
        if created:
            target.unlink(missing_ok=True)
        raise GatewayError("cannot prepare gateway configuration") from exc


def prepare_gateway(
    home: str | os.PathLike[str] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Create private gateway files before invoking the external installer.

    Args:
        home: Optional UniOne data root; defaults to ``UNIONE_HOME`` or ``~/.unione``.
        repo_root: Optional checkout containing the versioned templates.

    Returns:
        The private gateway directory. Existing regular config and callback
        files remain intact so a reinstall preserves later task changes.

    Raises:
        GatewayError: A path is unsafe, a template is missing, or a write fails.
    """
    root = home_path(home).absolute()
    gateway = root / "gateway"
    project = _project_root(repo_root)
    root_existed = os.path.lexists(root)
    if root_existed:
        _claim_root(root, True)
        _private_directory(root)
    else:
        _private_directory(root)
        _claim_root(root, False)
    _private_directory(gateway)
    _private_directory(gateway / "logs")
    _copy_if_absent(project / "compose" / "config.yaml.tmpl", gateway / "config.yaml")
    _copy_if_absent(project / "compose" / "custom_callbacks.py", gateway / "custom_callbacks.py")
    # app-owned proxy code is refreshed every time.
    _copy_if_absent(project / "compose" / "unione_proxy.py", gateway / "unione_proxy.py", refresh=True)
    return gateway


def _installer(script_path: str | os.PathLike[str] | None, repo_root: str | os.PathLike[str] | None = None) -> Path:
    """Locate the installer (``UNIONE_INSTALL_SCRIPT`` override, else the bundled script) without changing it."""
    configured = script_path or os.environ.get("UNIONE_INSTALL_SCRIPT")
    target = Path(configured).expanduser() if configured else _project_root(repo_root) / "scripts" / "install-litellm.sh"
    if not target.is_file():
        raise GatewayError("LiteLLM installation script is unavailable")
    return target.resolve()


def _script_environment(gateway: Path, project: Path) -> dict[str, str]:
    """Supply the installer's fixed directory, port and local Compose URL."""
    compose = project / "compose" / "docker-compose.unione.yml"
    if not compose.is_file():
        raise GatewayError("pinned gateway Compose file is unavailable")
    environment = _safe_environment()
    environment.update(
        LITELLM_DIR=str(gateway),
        LITELLM_PORT=str(configured_port(gateway)),
        LITELLM_COMPOSE_URL=compose.resolve().as_uri(),
    )
    return environment


def _run(arguments: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    """Run ``arguments`` in ``cwd`` with ``env`` and hide sensitive output.

    Raises:
        GatewayError: The command cannot start or returns a nonzero exit code.
    """
    try:
        result = subprocess.run(arguments, cwd=cwd, env=env, check=False)
    except OSError as exc:
        raise GatewayError("gateway command could not be started") from exc
    if result.returncode != 0:
        raise GatewayError(f"gateway command failed (exit {result.returncode})")


def install(
    home: str | os.PathLike[str] | None = None,
    script_path: str | os.PathLike[str] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Install or reapply the pinned gateway, preserving an existing ``.env``.

    Args:
        home: Optional UniOne data root.
        script_path: Optional installer override; otherwise use
            ``UNIONE_INSTALL_SCRIPT`` or the bundled ``scripts/install-litellm.sh``.
        repo_root: Optional checkout containing pinned Compose and templates.

    Returns:
        The installed gateway directory.

    Raises:
        GatewayError: Preparation or the external installer fails.
    """
    existing_gateway = home_path(home).absolute() / "gateway"
    if os.path.lexists(existing_gateway / ".env"):
        if existing_gateway.is_symlink():
            raise GatewayError("gateway directory must not be a symbolic link")
        _installed_project(existing_gateway)
    project = _project_root(repo_root)
    gateway = prepare_gateway(home, project)
    # drop a stale copied Compose so the installer re-fetches the pinned one.
    stale = gateway / COMPOSE_NAME
    if stale.is_file() and not stale.is_symlink():
        stale.unlink()
    _run(["sh", str(_installer(script_path, repo_root)), "--yes"], env=_script_environment(gateway, project))
    return gateway


def uninstall(
    home: str | os.PathLike[str] | None = None,
    *,
    delete_data: bool = False,
    confirm_delete_data: bool = False,
    script_path: str | os.PathLike[str] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
) -> None:
    """Remove UniOne containers while retaining the database by default.

    Args:
        home: Optional UniOne data root.
        delete_data: Request removal of the Compose volume and UniOne data root.
        confirm_delete_data: Explicit upper-layer confirmation for deletion.
        script_path: Optional external installer override for data deletion.
        repo_root: Optional checkout containing the pinned Compose file.

    Raises:
        GatewayError: The install is missing, a delete is unconfirmed or unsafe,
            the Compose command fails, or data removal remains incomplete.
    """
    root = home_path(home).absolute()
    gateway = root / "gateway"
    if gateway.is_symlink() or not gateway.is_dir():
        raise GatewayError("gateway installation is unavailable")
    _assert_install_owned(root)
    project = _installed_project(gateway)
    environment = _safe_environment()
    if delete_data:
        if not confirm_delete_data:
            raise GatewayError("deleting gateway data requires confirmation")
        resolved_root = root.resolve()
        if (root.is_symlink() or resolved_root in (Path("/"), Path.home().resolve())
                or _project_root(repo_root).is_relative_to(resolved_root)):
            raise GatewayError("refusing to delete an unsafe data directory")
        _run(
            ["sh", str(_installer(script_path, repo_root)), "uninstall", "--yes"],
            env=_script_environment(gateway, _project_root(repo_root)),
        )
        if (gateway / ".env").exists():
            raise GatewayError("gateway data removal did not finish")
        _verify_project_removed(project, environment)
        _remove_owned_root(root)
        return
    _run(["docker", "compose", "-p", project, "-f", COMPOSE_NAME, "down"],
         cwd=gateway, env=environment)


def reinstall(
    home: str | os.PathLike[str] | None = None,
    script_path: str | os.PathLike[str] | None = None,
    repo_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Recreate containers while keeping the installer-generated ``.env`` and volume.

    Args:
        home: Optional UniOne data root.
        script_path: Optional installer override.
        repo_root: Optional checkout containing the pinned templates.

    Returns:
        The gateway directory after the external installer succeeds.

    Raises:
        GatewayError: Either the non-destructive uninstall or reinstall fails.
    """
    uninstall(home, repo_root=repo_root)
    return install(home, script_path, repo_root)
