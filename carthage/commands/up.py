"""`carthage up` — bring the project container online, rebuilding if stale.

Includes a host-port collision precheck — multiple Carthage projects can run
simultaneously, but two can't claim the same host port. On conflict we fail
loudly and name the offending project (read from `carthage.managed` labels
on running containers); `--no-host-ports` strips all host bindings for this
run, and `--port HOST:CONTAINER` adds a one-off override.
"""

from __future__ import annotations

import os
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import click
from rich.console import Console

from carthage import CURRENT_TEMPLATE_VERSION, annex_template_is_outdated, compose, image, ports, project_image
from carthage.agents import AgentConfigError, agent_profiles_for, require_agent_profile, supported_agent_kinds
from carthage.config import CarthageConfig, ConfigError, load_config
from carthage.launch import resolve_launch
from carthage.personal_config import PersonalConfigResult, load_personal_config
from carthage.personal_image import (
    PersonalImageRequiredError,
    build_personal_image,
    personal_image_is_current,
    personal_image_ref,
    require_project_personal_image,
)
from carthage.runtime import filter_disabled_overlay, merge_overlays, render_compose_overlay

console = Console()


@click.command()
@click.option(
    "--force-rebuild",
    is_flag=True,
    help="Skip the staleness check and rebuild unconditionally.",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Skip the base-image pull; use whatever is cached locally.",
)
@click.option(
    "--no-host-ports",
    is_flag=True,
    help="Strip all host-side port bindings for this run.",
)
@click.option(
    "--port",
    "port_overrides",
    multiple=True,
    metavar="HOST:CONTAINER",
    help=(
        "One-off port binding to add (may be repeated). Example: --port 3000:3000. "
        "Explicit only — we never silently remap."
    ),
)
@click.option(
    "--agent",
    "agent_override",
    default=None,
    metavar="KIND",
    help=(
        "Launch with this agent instead of the personal default. "
        "Must be in your installed-agent list."
    ),
)
def up(force_rebuild: bool, offline: bool, no_host_ports: bool, port_overrides: tuple[str, ...], agent_override: str | None) -> None:
    """Start the project container (rebuild first if out of date)."""
    try:
        cfg = load_config()
    except ConfigError as exc:
        console.print(f"[red]error:[/red] {exc}")
        sys.exit(2)

    if cfg.schema_is_outdated:
        console.print(
            f"[yellow]note:[/yellow] config schema {cfg.schema_version} is older than "
            "current. Still readable, but consider upgrading the project config."
        )

    if annex_template_is_outdated(cfg.template_version):
        project_template = (
            str(cfg.template_version)
            if cfg.template_version is not None
            else f"legacy ({cfg.legacy_annexed_with_cli or 'unknown'})"
        )
        console.print(
            f"[yellow]note:[/yellow] this project uses template "
            f"{project_template}; current template is {CURRENT_TEMPLATE_VERSION}. "
            "Run /carthage-annex --upgrade from an agent session to pick up template "
            "improvements (mounts, labels, etc.)."
        )

    # Validate port-override syntax early (fail before doing any work).
    overrides = _parse_overrides(port_overrides)
    personal = load_personal_config()
    for warning in personal.warnings:
        console.print(f"[yellow]note:[/yellow] personal config: {warning}")
    if agent_override is not None:
        if agent_override not in supported_agent_kinds():
            console.print(
                f"[red]error:[/red] unsupported agent {agent_override!r}. "
                f"Supported: {', '.join(supported_agent_kinds())}"
            )
            sys.exit(2)
        if agent_override not in personal.config.agents.installed:
            console.print(
                f"[red]error:[/red] agent {agent_override!r} is not in your installed-agent list. "
                f"Run `carthage agent use {agent_override}` and `carthage fortify` first."
            )
            sys.exit(2)
    try:
        require_agent_profile(agent_override or personal.config.agents.default)
    except AgentConfigError as exc:
        console.print(f"[red]error:[/red] {exc}")
        sys.exit(2)
    try:
        require_project_personal_image(cfg.dockerfile, cfg.base_image_tag)
    except PersonalImageRequiredError as exc:
        console.print(f"[red]error:[/red] {exc}")
        sys.exit(2)

    # Validate remote ingress before pulling or building anything.
    try:
        if personal.config.web and "web" not in cfg.personal_disabled:
            personal.config.web.runtime_overlay(cfg.project_slug)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # --- Refresh base image so digest drift is visible to the hash check ---
    # `compute_expected_hash` reads the base image's digest from the local
    # cache; without this pull, an upstream `:vN` rebuild looks like a no-op
    # to the staleness check and the user runs an old base indefinitely.
    if offline:
        console.print(
            f"[yellow]note:[/yellow] --offline: skipping pull of {cfg.base_image}; "
            "using local cache."
        )
    else:
        with console.status(f"pulling {cfg.base_image}…"):
            ok, detail = image.pull_base_image(cfg.base_image)
        if not ok:
            console.print(
                f"[yellow]note:[/yellow] could not refresh {cfg.base_image} ({detail}); "
                "using local cache. Run `carthage build --pull` once you're online."
            )

    personal_ref = personal_image_ref(cfg.base_image_tag)
    current, current_detail = personal_image_is_current(
        image_ref=personal_ref,
        base_image=cfg.base_image,
        config=personal.config,
    )
    if current:
        console.print(f"[green]personal image current[/green] ({current_detail})")
        ok = True
        detail = current_detail
    elif offline:
        if image.local_image_exists(*personal_ref.rsplit(":", 1)):
            console.print(
                f"[yellow]warning:[/yellow] personal image {personal_ref} is "
                f"{current_detail}; using local cache because --offline is set."
            )
            ok = True
            detail = current_detail
        else:
            ok = False
            detail = (
                f"{personal_ref} is missing and --offline is set; "
                "run `carthage fortify` while online first"
            )
    else:
        with console.status(f"rebuilding personal image ({current_detail})…"):
            ok, detail = build_personal_image(
                base_image=cfg.base_image,
                target_image=personal_ref,
                config=personal.config,
            )
    if not ok:
        console.print(
            f"[red]personal image build failed:[/red] {detail}. "
            "Run `carthage fortify` after fixing personal config."
        )
        sys.exit(1)

    # --- Build (conditionally) ---
    expected_hash = project_image.expected_hash(cfg, personal.config)
    have_image = image.local_image_exists(cfg.project_image_repo, expected_hash)

    if force_rebuild or not have_image:
        reason = "forced" if force_rebuild else "image missing or stale"
        console.print(f"[cyan]rebuilding[/cyan] ({reason})…")
        try:
            expected_hash, rebuilt_project = project_image.build(cfg, personal.config, force=force_rebuild)
        except subprocess.CalledProcessError as exc:
            console.print(f"[red]build failed[/red] (exit {exc.returncode})")
            sys.exit(exc.returncode)
        except project_image.ProjectImageError as exc:
            console.print(f"[red]build failed:[/red] {exc}")
            sys.exit(1)
        if not rebuilt_project:
            console.print("[green]project layers current[/green]; updated personal files on top")
        ok, detail = image.tag_built_service_image(cfg, expected_hash)
        if not ok:
            console.print(
                f"[yellow]warning:[/yellow] could not tag image as "
                f"{cfg.project_image_repo}:{expected_hash} ({detail}); "
                "the staleness check will trigger another rebuild next run."
            )
        else:
            project_image.prune_stale_tags(cfg, keep_hash=expected_hash)
        image.write_last_build_hash(cfg, expected_hash)
    else:
        console.print(f"[green]image current[/green] (hash={expected_hash})")

    # --- Port-collision precheck ---
    # We run this AFTER build, because compose config needs the image to
    # have been resolvable. (It doesn't strictly need it to exist yet, but
    # putting the check here keeps the "cheap checks first, expensive work
    # later" flow intact for most reruns.)
    compose_args, cleanup = _build_compose_args(cfg, no_host_ports, overrides, personal, agent_override)
    try:
        _check_port_collisions(
            cfg,
            compose_args,
            invocation_flags=_reconstruct_flags(force_rebuild, offline, no_host_ports, overrides, agent_override),
            user_overrides=overrides,
        )
    except subprocess.CalledProcessError:
        cleanup()
        sys.exit(1)

    # --- Host-side state dir (bind-mounted to /commandhistory) ---------------
    # Must exist before `compose up` so docker doesn't auto-create the mount
    # path as a directory it owns (with root perms on Linux).
    cfg.host_state_dir.mkdir(parents=True, exist_ok=True)
    for profile in agent_profiles_for(personal.config.agents.installed):
        agent_state = cfg.agent_state_dir(profile.kind)
        agent_state.mkdir(parents=True, exist_ok=True)
        profile.remove_mount_placeholder(agent_state)
        profile.seed_files(agent_state)
        credentials = profile.credential_path(agent_state)
        if credentials is not None and not credentials.exists() and profile.login_hint:
            console.print(
                f"[yellow]{profile.kind}[/yellow]: not logged in for this project yet; "
                f"{profile.login_hint} after attaching."
            )

    if personal.config.web and "web" not in cfg.personal_disabled:
        personal.config.web.prepare(cfg.project_slug)

    # --- Start ---
    env_overrides = _resolve_runtime_env(cfg, offline=offline)
    console.print(f"[cyan]starting[/cyan] service '{cfg.service_name}'…")
    try:
        compose.run(cfg, compose_args + ["up", "-d", "--remove-orphans"], env_overrides=env_overrides)
    except subprocess.CalledProcessError as exc:
        cleanup()
        console.print(f"[red]compose up failed[/red] (exit {exc.returncode})")
        sys.exit(exc.returncode)
    cleanup()

    if personal.config.web and "web" not in cfg.personal_disabled:
        console.print(f"web: https://{cfg.project_slug}.{personal.config.web.domain}")

    console.print(f"[green]ready.[/green] attach with: [bold]carthage attach[/bold]")


# --- Helpers --------------------------------------------------------------


def _parse_overrides(raw: tuple[str, ...]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for entry in raw:
        try:
            host, container = entry.split(":", 1)
            out.append((int(host), int(container)))
        except ValueError:
            console.print(
                f"[red]error:[/red] --port {entry!r} must be HOST:CONTAINER with integers."
            )
            sys.exit(2)
    return out


def _resolve_runtime_env(cfg: CarthageConfig, *, offline: bool = False) -> dict[str, str]:
    """Compose env overrides we resolve per-invocation (not stored in the
    compose file itself): memory limit, cpu count, base-image version.

    Mem/cpu fall back to unlimited (`0`) if we can't detect — Docker treats
    that as "no limit". On macOS, /proc/meminfo doesn't exist.

    `CARTHAGE_BASE_IMAGE_VERSION` is the OCI `image.version` label read off
    the locally-cached base image and stamped onto the running container as
    a label (see compose template). Empty when the base image pre-dates
    v1.1.0 (when we started setting the label) — `status` then shows
    "unknown" rather than a misleading version string.
    """
    overrides: dict[str, str] = {}
    mem = compose.host_mem_limit_bytes()
    if mem:
        overrides["CARTHAGE_MEM_LIMIT"] = str(mem)
    cpus = os.cpu_count() or 0
    if cpus > 1:
        overrides["CARTHAGE_CPUS"] = str(max(1, cpus - 1))
    overrides["CARTHAGE_BASE_IMAGE_VERSION"] = image.get_base_image_version(cfg.base_image) or ""
    overrides["CARTHAGE_AGENT_AUTO_UPDATE"] = "0" if offline else "1"
    return overrides


def _build_compose_args(
    cfg: CarthageConfig,
    no_host_ports: bool,
    overrides: list[tuple[int, int]],
    personal: PersonalConfigResult | None = None,
    agent_override: str | None = None,
) -> tuple[list[str], callable]:
    """Return (extra compose args, cleanup fn).

    Runtime settings and loopback-only port bindings are applied through
    temporary override files. The cleanup function removes those files.

    `--port HOST:CONTAINER` semantics: replace any existing entry that targets
    the same container port. `--port 5174:5173` on a project that publishes
    `5173:5173` yields a single `5174:5173` binding, not both. This requires
    rewriting the full ports list under `!override` because compose's default
    list-merge would otherwise produce duplicates.
    """
    runtime_content = _personal_compose_override_content(cfg, personal, agent_override)
    port_content = _port_compose_override_content(cfg, no_host_ports, overrides)
    if runtime_content is None and port_content is None:
        return [], lambda: None

    tmp_dir = tempfile.mkdtemp(prefix="carthage-compose-override-")
    override_files: list[str] = []
    if runtime_content is not None:
        runtime_path = Path(tmp_dir) / "runtime.json"
        runtime_path.write_text(runtime_content)
        override_files.append(str(runtime_path))
    if port_content is not None:
        ports_path = Path(tmp_dir) / "ports.yaml"
        ports_path.write_text(port_content)
        override_files.append(str(ports_path))

    extra_args = ["-f", str(cfg.compose_file)]
    for override_file in override_files:
        extra_args.extend(["-f", override_file])

    def cleanup() -> None:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # Note: extra_args intentionally *replaces* the default -f args that
    # compose.py injects — we rebuild the full `-f` sequence here. This
    # matters because compose.run() always inserts its own `-f` too. To
    # avoid duplication, we return extra args that we'll prepend, and
    # compose.run sees them and skips its own default. See compose.run.
    return ["--extra-f-sequence"] + extra_args, cleanup


def _personal_compose_override_content(
    cfg: CarthageConfig,
    personal: PersonalConfigResult | None,
    agent_override: str | None = None,
) -> str | None:
    if personal is None:
        return None

    disabled = set(cfg.personal_disabled)
    agent_mount_overlays = tuple(
        profile.runtime_overlay(state_dir=cfg.agent_state_dir(profile.kind))
        for profile in agent_profiles_for(personal.config.agents.installed)
    )
    launch = resolve_launch(personal.config, agent_override)
    agent_launch_overlay = launch.provider.runtime_overlay(
        include_mounts=False,
        launch=True,
        launch_command=launch.command if launch.configured else None,
        launch_window=launch.window if launch.configured else None,
    )
    personal_overlay = filter_disabled_overlay(personal.config.runtime_overlay, disabled)
    web_overlay = (
        personal.config.web.runtime_overlay(cfg.project_slug)
        if personal.config.web and "web" not in disabled else None
    )
    overlay = merge_overlays(
        personal_overlay,
        *(item for item in (web_overlay,) if item is not None),
        *agent_mount_overlays,
        *(item for item in (agent_launch_overlay,) if item is not None),
    )
    content = render_compose_overlay(cfg.service_name, overlay)
    if web_overlay is not None:
        document = json.loads(content)
        document["services"].update(personal.config.web.sidecar(cfg.project_slug, cfg.service_name))
        return json.dumps(document, indent=2) + "\n"
    return content


def _port_compose_override_content(
    cfg: CarthageConfig,
    no_host_ports: bool,
    overrides: list[tuple[int, int]],
) -> str | None:
    original = ports.extract_host_ports(cfg, include_automatic=True)
    services = {binding.service for binding in original}
    if overrides or no_host_ports:
        services.add(cfg.service_name)
    if not services:
        return None
    parts = ["services:"]
    for service in sorted(services):
        parts.append(f"  {service}:")
        if no_host_ports:
            parts.append("    ports: !reset []")
            continue
        bindings = [binding for binding in original if binding.service == service]
        replacements = dict((container, host) for host, container in overrides) if service == cfg.service_name else {}
        merged = []
        for binding in bindings:
            published = replacements.pop(binding.target, binding.published)
            merged.append(f"127.0.0.1:{published if published is not None else ''}:{binding.target}/{binding.protocol}")
        merged.extend(f"127.0.0.1:{host}:{container}/tcp" for container, host in replacements.items())
        parts.append("    ports: !override")
        parts.extend(f'      - "{entry}"' for entry in merged)
    return "\n".join(parts) + "\n"


def _extract_compose_files(compose_args: list[str]) -> list[str] | None:
    """If compose_args carries an `--extra-f-sequence` block, return the list
    of compose file paths in it. Otherwise None (caller should use defaults)."""
    if not compose_args or compose_args[0] != "--extra-f-sequence":
        return None
    files: list[str] = []
    i = 1
    while i < len(compose_args) and compose_args[i] == "-f":
        if i + 1 >= len(compose_args):
            break
        files.append(compose_args[i + 1])
        i += 2
    return files or None


def _reconstruct_flags(
    force_rebuild: bool,
    offline: bool,
    no_host_ports: bool,
    overrides: list[tuple[int, int]],
    agent_override: str | None = None,
) -> list[str]:
    """Render the user's invocation flags back to a list of CLI tokens, so we
    can echo them in error suggestions verbatim."""
    flags: list[str] = []
    if force_rebuild:
        flags.append("--force-rebuild")
    if offline:
        flags.append("--offline")
    if no_host_ports:
        flags.append("--no-host-ports")
    for host, container in overrides:
        flags.extend(["--port", f"{host}:{container}"])
    if agent_override is not None:
        flags.extend(["--agent", agent_override])
    return flags


def _check_port_collisions(
    cfg: CarthageConfig,
    compose_args: list[str],
    invocation_flags: list[str],
    user_overrides: list[tuple[int, int]],
) -> None:
    """Run the collision precheck. Exits non-zero via CalledProcessError
    (caught by the caller) on conflict.

    Reads the same `-f` sequence we'll hand to `compose up`, so user-supplied
    overrides (`--port`, `--no-host-ports`) are honored — without this, the
    precheck would flag collisions on bindings the user already remapped.
    """
    extra_files = _extract_compose_files(compose_args)
    bindings = ports.extract_host_ports(cfg, extra_compose_files=extra_files)
    if not bindings:
        return
    conflicts = ports.find_conflicts(bindings, ignore_project=cfg.project_slug)
    if not conflicts:
        return
    console.print("[red]port collision detected:[/red]")
    for c in conflicts:
        console.print(
            f"  - host :{c.binding.published} (for service '{c.binding.service}') "
            f"is already in use by {c.owner}"
        )

    # Build a copy-pasteable retry command: drop any user --port override that
    # targets a container port we're about to remap (otherwise the suggested
    # command would carry the conflicting binding alongside the new one).
    remapped_container_ports = {c.binding.target for c in conflicts}
    carried_flags = list(_reconstruct_flags_excluding(
        invocation_flags, drop_port_for_container=remapped_container_ports,
    ))
    suggested_overrides: list[str] = []
    unresolved: list[int] = []
    for c in conflicts:
        free = ports.find_free_host_port(c.binding.published + 1, c.binding.protocol)
        if free is None:
            unresolved.append(c.binding.published)
            continue
        suggested_overrides.extend(["--port", f"{free}:{c.binding.target}"])

    if unresolved:
        console.print(
            f"\n[red]could not find a free host port near {', '.join(str(p) for p in unresolved)}[/red] "
            "(scanned 100 ports upward). Free a port and retry."
        )
        raise subprocess.CalledProcessError(1, "port-collision")

    retry_cmd = " ".join(["carthage", "up", *carried_flags, *suggested_overrides])
    console.print(
        "\nTo retry on different host ports, run:\n"
        f"  [bold]{retry_cmd}[/bold]\n"
        "[yellow]warning:[/yellow] some apps don't tolerate host-port remapping — "
        "OAuth callbacks, webhooks, CORS allowlists, and hardcoded HMR client ports "
        "may need updating to match the new host port."
    )
    raise subprocess.CalledProcessError(1, "port-collision")


def _reconstruct_flags_excluding(
    flags: list[str],
    drop_port_for_container: set[int],
) -> list[str]:
    """Return `flags` with any `--port HOST:CONTAINER` pair removed when
    CONTAINER is in `drop_port_for_container`. Used to avoid carrying a stale
    user override into the suggested retry command when we're remapping that
    container port to a new host port."""
    out: list[str] = []
    i = 0
    while i < len(flags):
        if flags[i] == "--port" and i + 1 < len(flags):
            value = flags[i + 1]
            try:
                _, container = value.split(":", 1)
                if int(container) in drop_port_for_container:
                    i += 2
                    continue
            except ValueError:
                pass
            out.extend([flags[i], flags[i + 1]])
            i += 2
            continue
        out.append(flags[i])
        i += 1
    return out
