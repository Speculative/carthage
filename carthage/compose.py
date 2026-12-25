"""Thin wrapper around `docker compose` that always targets the project's
`.carthage/docker-compose.yaml`.

Rationale: users shouldn't need to remember `-f .carthage/docker-compose.yaml`
every time. The CLI injects it, and also sets a project name so containers
and networks get a predictable prefix we can show in `carthage status`.

`carthage up` sometimes needs to splice in an override compose file (e.g. to
strip `ports:` entries for `--no-host-ports`). It does that by passing an
argv that starts with the sentinel `--extra-f-sequence`, followed by a
replacement `-f ... -f ...` block. When we see that sentinel we skip our
default `-f` injection. Keeps the normal-path code short.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Sequence

from carthage.config import CarthageConfig
from carthage.daemon import image_output, runtime_ids


_EXTRA_F_SEQUENCE_SENTINEL = "--extra-f-sequence"


def _docker_compose_base(cfg: CarthageConfig, args: Sequence[str]) -> tuple[list[str], list[str]]:
    """Return (base cmd, remaining args) — splitting off any `--extra-f-sequence`."""
    if args and args[0] == _EXTRA_F_SEQUENCE_SENTINEL:
        # Caller is providing its own `-f` block. Use it in place of ours.
        # args looks like: ["--extra-f-sequence", "-f", ".carthage/docker-compose.yaml", "-f", "<override>.yaml", "up", ...]
        # Find where the `-f` block ends (first non -f / non path arg).
        i = 1
        f_block: list[str] = []
        while i < len(args) and args[i] == "-f":
            f_block.append(args[i])
            if i + 1 < len(args):
                f_block.append(args[i + 1])
                i += 2
            else:
                break
        remaining = list(args[i:])
        return (
            ["docker", "compose", *f_block, "-p", cfg.compose_project_name],
            remaining,
        )
    return (
        ["docker", "compose", "-f", str(cfg.compose_file), "-p", cfg.compose_project_name],
        list(args),
    )


def compose_env(cfg: CarthageConfig) -> dict[str, str]:
    env = os.environ.copy()
    uid, gid = runtime_ids()
    env.setdefault("HOST_UID", str(uid))
    env.setdefault("HOST_GID", str(gid))
    env.setdefault("HOST_HOME", str(Path.home()))
    return env


def run(
    cfg: CarthageConfig,
    args: Sequence[str],
    *,
    check: bool = True,
    capture: bool = False,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    base, remaining = _docker_compose_base(cfg, args)
    if remaining and remaining[0] == "down" and "--remove-orphans" not in remaining:
        remaining.append("--remove-orphans")
    cmd = base + remaining
    env = compose_env(cfg)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        cmd,
        check=check,
        env=env,
        capture_output=capture,
        text=capture,
    )


def build_service(cfg: CarthageConfig, *, no_cache: bool = False) -> subprocess.CompletedProcess:
    """Build the project's service image.

    On the containerd image store, build through `docker buildx bake`, which
    reads the same compose file but, unlike `docker compose build`, accepts
    an output override, so the image exports with fast compression (see
    daemon.LAYER_COMPRESSION). Otherwise use `docker compose build`.

    Bake resolves relative build contexts against its working directory,
    where compose uses the compose file's directory, so it runs from there.
    Its filesystem entitlement check then needs explicit read access to the
    project root (the usual `context: ..`), which compose never asks for.
    """
    output = image_output()
    if output is None:
        return run(cfg, ["build", *(["--no-cache"] if no_cache else []), cfg.service_name])
    cmd = [
        "docker", "buildx", "bake",
        "--allow", f"fs.read={cfg.project_root}",
        "-f", cfg.compose_file.name,
        "--set", f"{cfg.service_name}.output={output}",
        *(["--no-cache"] if no_cache else []),
        cfg.service_name,
    ]
    return subprocess.run(cmd, check=True, env=compose_env(cfg), cwd=cfg.compose_file.parent)


def exec_interactive(
    cfg: CarthageConfig,
    service: str,
    command: Sequence[str],
    *,
    env_overrides: dict[str, str] | None = None,
) -> int:
    """`docker compose exec -it <service> <command>`. Hands the terminal to
    the container (tmux wants a real tty).

    Docker Compose otherwise supplies ``TERM=xterm`` to the exec process.
    Preserve the host terminal identity so tmux can load its matching
    terminfo entry and negotiate the correct color capabilities.
    """
    base, _ = _docker_compose_base(cfg, [])
    terminal_env = {
        name: value
        for name in ("TERM", "COLORTERM")
        if (value := os.environ.get(name)) is not None
    }
    terminal_args = [
        option
        for name, value in terminal_env.items()
        for option in ("--env", f"{name}={value}")
    ]
    cmd = base + ["exec", *terminal_args, service, *command]
    env = compose_env(cfg)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.call(cmd, env=env)


def host_mem_limit_bytes() -> int | None:
    """~75% of host RAM. Linux-only (reads /proc/meminfo); macOS returns None,
    and the compose template treats the absent env var as "no limit" (`0`)."""
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return int(kb * 1024 * 0.75)
    except (OSError, ValueError):
        return None
    return None
