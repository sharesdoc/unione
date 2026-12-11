"""Thin, mockable wrappers around the ``docker`` CLI for the UniOne gateway.

(``dockerx.py``; docker
compose 封装; open -a Docker). All compose calls run with the
gateway directory as cwd, the installer-derived project name and
``docker-compose.quickstart.yml``; they never delete volumes.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import gateway as gw

DOCKER_INFO_TIMEOUT = 5
COMPOSE_TIMEOUT = 300
# UI container names -> compose services. "gateway" is the dependency-card
# 网关 container: litellm plus the front proxy that publishes the port.
SERVICE_GROUPS = {"gateway": ["litellm", "unione-proxy"], "db": ["db"]}
STATES = ("running", "stopped", "starting", "stopping", "restarting", "error", "missing", "unknown")


class DockerError(RuntimeError):
    """A docker command failed; the message is already safe to display."""


@dataclass(frozen=True)
class Target:
    """Resolved compose target.

    Attributes:
        gateway_dir: ``<home>/gateway`` (cwd of every compose call).
        project: Installer-derived compose project name.
    """

    gateway_dir: Path
    project: str


def resolve_target(home: str | os.PathLike[str] | None = None) -> Target:
    """Validate the installed gateway and return its compose target.

    Raises:
        gw.GatewayError: Gateway is not installed or its ``.env`` is unsafe.
    """
    gateway_dir = gw.home_path(home).absolute() / "gateway"
    if gateway_dir.is_symlink() or not gateway_dir.is_dir():
        raise gw.GatewayError("gateway installation is unavailable")
    return Target(gateway_dir, gw._installed_project(gateway_dir))


def docker_running() -> bool:
    """Return True when ``docker info`` succeeds within 5 seconds.

    A missing CLI, a timeout, or a nonzero exit all mean "Docker not running".
    """
    try:
        result = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True,
                                text=True, timeout=DOCKER_INFO_TIMEOUT, check=False, env=gw._safe_environment())
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def compose(target: Target, arguments: list[str], timeout: float = COMPOSE_TIMEOUT) -> subprocess.CompletedProcess:
    """Run ``docker compose -p <project> -f <file> <arguments>`` in the gateway dir.

    Raises:
        DockerError: The command cannot start, times out, or exits nonzero
            (message carries only the exit code, never raw output).
    """
    command = ["docker", "compose", "-p", target.project, "-f", gw.COMPOSE_NAME, *arguments]
    try:
        result = subprocess.run(command, cwd=target.gateway_dir, env=gw._safe_environment(),
                                capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DockerError("docker compose could not run") from exc
    if result.returncode != 0:
        raise DockerError(f"docker compose {arguments[0]} failed (exit {result.returncode})")
    return result


def up(target: Target, services: list[str] | None = None) -> None:
    """``compose up -d [services]`` (creates/recreates, so port changes apply)."""
    compose(target, ["up", "-d", *(services or [])])


def start(target: Target, services: list[str]) -> None:
    """``compose start <services>`` (existing containers only)."""
    compose(target, ["start", *services])


def stop(target: Target, services: list[str] | None = None) -> None:
    """``compose stop [services]`` (idempotent when already stopped)."""
    compose(target, ["stop", *(services or [])])


def restart(target: Target, services: list[str] | None = None) -> None:
    """``compose restart [services]``."""
    compose(target, ["restart", *(services or [])])


def down(target: Target) -> None:
    """``compose down`` -- removes containers, keeps volumes (no ``-v``)."""
    compose(target, ["down"])


def logs(target: Target, service: str | None = None, tail: int = 200) -> str:
    """Return the last ``tail`` lines of container output (not secret-redacted here)."""
    args = ["logs", "--no-color", "--tail", str(int(tail)), *([service] if service else [])]
    return compose(target, args, timeout=30).stdout


def map_state(entry: dict) -> str:
    """Map one ``compose ps --format json`` object to a UI state.

    ``running`` + health ``starting`` -> starting; ``restarting`` -> restarting;
    ``exited``/``created`` -> stopped (nonzero exit code -> error); ``dead`` ->
    error; ``removing`` -> stopping; ``paused`` -> stopped; anything else unknown.
    """
    state = str(entry.get("State", "")).lower()
    health = str(entry.get("Health", "")).lower()
    if state == "running":
        return "starting" if health == "starting" else ("error" if health == "unhealthy" else "running")
    if state == "restarting":
        return "restarting"
    if state in ("exited", "created", "paused"):
        return "error" if state == "exited" and int(entry.get("ExitCode") or 0) not in (0, 137, 143) else "stopped"
    if state == "dead":
        return "error"
    if state == "removing":
        return "stopping"
    return "unknown"


def parse_ps(output: str) -> dict[str, dict]:
    """Parse ``compose ps -a --format json`` (NDJSON or one JSON array) by service."""
    text = output.strip()
    if not text:
        return {}
    try:
        items = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line.strip()]
    except ValueError as exc:
        raise DockerError("cannot parse docker compose ps output") from exc
    return {str(item.get("Service")): item for item in items if isinstance(item, dict)}


def container_states(target: Target) -> dict[str, str]:
    """Return ``{"gateway": state, "db": state}`` from the real compose state.

    A group is ``missing`` when none of its services exist; otherwise the worst
    member state wins (error > restarting > starting > stopping > running/stopped).
    Docker/compose failures yield ``unknown`` for both groups.
    """
    try:
        services = parse_ps(compose(target, ["ps", "-a", "--format", "json"], timeout=30).stdout)
    except DockerError:
        return {name: "unknown" for name in SERVICE_GROUPS}
    order = ["error", "restarting", "starting", "stopping", "unknown", "stopped", "running"]
    result: dict[str, str] = {}
    for name, members in SERVICE_GROUPS.items():
        states = [map_state(services[m]) for m in members if m in services]
        result[name] = "missing" if not states else min(states, key=order.index)
    return result


def container_details(target: Target) -> list[dict]:
    """每个真实容器一项，供服务页“依赖”卡展示。

    Returns:
        ``[{"service": compose 服务名, "name": 容器名, "group": gateway|db, "state": UI 状态, "health": healthy|unhealthy|starting|"",
        "status": docker 原始状态文案（如 ``Up 3 hours (healthy)``，含运行时长）}]``；Docker/compose 失败返回空列表。
    """
    try:
        services = parse_ps(compose(target, ["ps", "-a", "--format", "json"], timeout=30).stdout)
    except DockerError:
        return []
    out = []
    for group, members in SERVICE_GROUPS.items():
        for member in members:
            entry = services.get(member)
            if not entry:
                continue
            out.append({"service": member, "name": str(entry.get("Name") or member), "group": group,
                        "state": map_state(entry), "health": str(entry.get("Health") or "").lower(),
                        "status": str(entry.get("Status") or "")})
    return out


def open_docker_app() -> None:
    """Issue ``open -a Docker``; does not wait for readiness.

    Raises:
        DockerError: ``open`` is missing, fails, or Docker Desktop is not installed.
    """
    try:
        result = subprocess.run(["open", "-a", "Docker"], capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DockerError("cannot launch Docker Desktop") from exc
    if result.returncode != 0:
        raise DockerError("Docker Desktop is not installed or cannot start")


def stop_legacy_project(published_port: int = 4000, keep_project: str | None = None) -> list[str]:
    """Stop (never remove) the compose project publishing ``published_port``.

    capability for the old 4000 gateway
    stop ; the migration flow itself is separate. Finds containers
    publishing the port via ``docker ps``, then runs ``docker compose -p <proj>
    stop`` per project. No ``down``, no volume removal.

    Args:
        published_port: Host port the old gateway publishes.
        keep_project: Project that must never be stopped (UniOne's own).

    Returns:
        Names of the compose projects that were stopped.

    Raises:
        DockerError: Listing or stopping fails.
    """
    try:
        listing = subprocess.run(
            ["docker", "ps", "--filter", f"publish={int(published_port)}", "--format",
             '{{.Label "com.docker.compose.project"}}'],
            capture_output=True, text=True, timeout=30, check=False, env=gw._safe_environment())
    except (OSError, subprocess.SubprocessError) as exc:
        raise DockerError("cannot list legacy gateway containers") from exc
    if listing.returncode != 0:
        raise DockerError("cannot list legacy gateway containers")
    stopped: list[str] = []
    for project in sorted({line.strip() for line in listing.stdout.splitlines() if line.strip()}):
        if project == keep_project:
            continue
        try:
            result = subprocess.run(["docker", "compose", "-p", project, "stop"], capture_output=True,
                                    text=True, timeout=COMPOSE_TIMEOUT, check=False, env=gw._safe_environment())
        except (OSError, subprocess.SubprocessError) as exc:
            raise DockerError("cannot stop legacy gateway") from exc
        if result.returncode != 0:
            raise DockerError("cannot stop legacy gateway")
        stopped.append(project)
    return stopped
