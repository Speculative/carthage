"""Build the local personal base image used by project images."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import os
from pathlib import Path

from carthage import EXPECTED_BASE_IMAGE_TAG, PERSONAL_BASE_IMAGE_REPO
from carthage.agents import agent_profiles_for
from carthage import image
from carthage.personal_config import PersonalConfig, PersonalImageFile
from carthage.web import web_build_sources
from carthage.daemon import buildx_missing, image_output, runtime_ids


PERSONAL_IMAGE_HASH_LABEL = "org.carthage.personal-image-hash"

# Host-wide BuildKit cache for apt, shared by the personal image and every
# project image built on this host. Package lists and downloaded .debs
# survive rebuilds, so a rebuild after a personal-image change re-downloads
# nothing (and works on slow networks). Nothing in the mounts lands in an
# image layer.
APT_CACHE_MOUNTS = (
    "--mount=type=cache,target=/var/cache/apt,sharing=locked "
    "--mount=type=cache,target=/var/lib/apt/lists,sharing=locked"
)

# Ubuntu's Docker images delete downloaded .debs after every apt run
# (/etc/apt/apt.conf.d/docker-clean), which would empty the cache above.
# Keep that cleanup for ordinary RUN steps, so they still leave no .debs in
# their layers, but skip it when /var/cache/apt is a cache mount.
APT_KEEP_CACHE_RUN = (
    "RUN printf '%s\\n' \\\n"
    "      'DPkg::Post-Invoke { \"mountpoint -q /var/cache/apt || rm -f /var/cache/apt/archives/*.deb "
    "/var/cache/apt/archives/partial/*.deb /var/cache/apt/*.bin || true\"; };' \\\n"
    "      'APT::Update::Post-Invoke { \"mountpoint -q /var/cache/apt || rm -f /var/cache/apt/archives/*.deb "
    "/var/cache/apt/archives/partial/*.deb /var/cache/apt/*.bin || true\"; };' \\\n"
    "      'Dir::Cache::pkgcache \"\"; Dir::Cache::srcpkgcache \"\";' \\\n"
    "    > /etc/apt/apt.conf.d/docker-clean"
)


class PersonalImageRequiredError(RuntimeError):
    """Project Dockerfile does not inherit from the required personal image."""


def personal_image_ref(tag: str = EXPECTED_BASE_IMAGE_TAG) -> str:
    # Test hook: e2e tests isolate personal images from the user's real
    # carthage-base-personal tag and clean up the generated repo afterward.
    repo = os.environ.get("CARTHAGE_PERSONAL_IMAGE_REPO", PERSONAL_BASE_IMAGE_REPO)
    return f"{repo}:{tag}"


def require_project_personal_image(dockerfile: Path, tag: str) -> str:
    expected = personal_image_ref(tag)
    try:
        from_ref = image.parse_base_image(dockerfile.read_text())
    except OSError as exc:
        raise PersonalImageRequiredError(f"could not read {dockerfile}: {exc}") from exc
    if from_ref is None:
        raise PersonalImageRequiredError(f"{dockerfile} has no FROM line")
    if from_ref != expected:
        raise PersonalImageRequiredError(
            f"{dockerfile} uses {from_ref!r}, but Carthage 2.0 projects must "
            f"use {expected!r}. Run /carthage-annex --upgrade or change the "
            f"Dockerfile to `FROM {expected}`."
        )
    return from_ref


def personal_image_hash(*, base_image: str, config: PersonalConfig) -> str:
    """Fingerprint everything that goes into the personal image.

    The rendered Dockerfile captures every instruction (agent installs, apt
    packages, file destinations and modes, identity mapping), and the
    fingerprints below capture the build-context files it copies in. The
    CLI version is deliberately absent: a release that doesn't change what
    the image contains must not force every project to rebuild.

    The base image's digest is included because the Dockerfile names it
    only by tag (`:v2`), which CI republishes whenever `base/` changes; a
    new base must reach the personal image. (`up` and `fortify` pull the
    base first, so the local digest is the published one.)
    """
    payload = {
        "schema": 3,
        "base_image_digest": image.get_base_image_digest(base_image),
        "dockerfile": _render_dockerfile(base_image, config, label_hash=None),
        "web_runtime": (
            {name: hashlib.sha256(content).hexdigest()
             for name, content in web_build_sources().items()}
            if config.web is not None else None
        ),
        # Build args, not visible in the rendered Dockerfile. Bind-mounted
        # agent state is owned by the host user, so an image built for one
        # identity must not be reused under another.
        "host_uid": runtime_ids()[0],
        "host_gid": runtime_ids()[1],
        "terminfo_files": _terminfo_file_fingerprints(config.image.terminfo_files),
        # Personal files are not part of this image; see
        # render_files_overlay_dockerfile.
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _terminfo_file_fingerprints(files: tuple[str, ...]) -> list[dict[str, str]]:
    """Fingerprint sources so changing a local entry invalidates the image."""
    fingerprints = []
    for source in files:
        path = Path(source)
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            # Let build_personal_image report the actionable error, while still
            # invalidating an image made from a source that has since vanished.
            fingerprints.append({"path": source, "error": str(exc)})
        else:
            fingerprints.append({"path": source, "sha256": digest})
    return fingerprints


def _image_file_fingerprints(files: tuple[PersonalImageFile, ...]) -> list[dict[str, str]]:
    """Fingerprint copied personal files and their image destinations."""
    fingerprints = []
    for item in files:
        path = Path(item.source)
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as exc:
            fingerprints.append({
                "source": item.source,
                "target": item.target,
                "mode": item.mode,
                "error": str(exc),
            })
        else:
            fingerprints.append({
                "source": item.source,
                "target": item.target,
                "mode": item.mode,
                "sha256": digest,
            })
    return fingerprints


def read_personal_image_hash(image_ref: str) -> str | None:
    try:
        result = subprocess.run(
            [
                "docker", "image", "inspect", image_ref,
                "--format", f'{{{{ index .Config.Labels "{PERSONAL_IMAGE_HASH_LABEL}" }}}}',
            ],
            capture_output=True,
            check=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    out = result.stdout.strip()
    if not out or out == "<no value>":
        return None
    return out


def render_personal_image_dockerfile(base_image: str, config: PersonalConfig) -> str:
    expected_hash = personal_image_hash(base_image=base_image, config=config)
    return _render_dockerfile(base_image, config, label_hash=expected_hash)


def _render_dockerfile(base_image: str, config: PersonalConfig, *, label_hash: str | None) -> str:
    """Render the personal Dockerfile; without a label for hashing.

    Without BuildKit (no buildx plugin) the legacy builder takes neither
    cache mounts nor `COPY --chmod`, so apt steps run uncached and clean up
    after themselves, and copied files carry their mode from the context.
    """
    buildkit = buildx_missing() is None
    lines = [
        "# Generated by carthage fortify. Do not edit.",
        f"FROM {base_image}",
        *([f'LABEL {PERSONAL_IMAGE_HASH_LABEL}="{label_hash}"'] if label_hash is not None else []),
        "",
        "ARG HOST_UID=1000",
        "ARG HOST_GID=1000",
        "",
        "USER root",
        "RUN set -eux; \\",
        "    target_user=\"$(getent passwd \"$HOST_UID\" | cut -d: -f1 || true)\"; \\",
        "    if [ -n \"$target_user\" ] && [ \"$target_user\" != carthage ]; then \\",
        "      echo \"HOST_UID=$HOST_UID is already assigned to $target_user\" >&2; \\",
        "      exit 1; \\",
        "    fi; \\",
        "    target_group=\"$(getent group \"$HOST_GID\" | cut -d: -f1 || true)\"; \\",
        "    if [ -n \"$target_group\" ] && [ \"$target_group\" != carthage ]; then \\",
        "      echo \"HOST_GID=$HOST_GID is already assigned to $target_group\" >&2; \\",
        "      exit 1; \\",
        "    fi; \\",
        "    current_gid=\"$(id -g carthage)\"; \\",
        "    if [ \"$current_gid\" != \"$HOST_GID\" ]; then groupmod --gid \"$HOST_GID\" carthage; fi; \\",
        "    current_uid=\"$(id -u carthage)\"; \\",
        "    if [ \"$current_uid\" != \"$HOST_UID\" ] || [ \"$current_gid\" != \"$HOST_GID\" ]; then \\",
        "      usermod --uid \"$HOST_UID\" --gid \"$HOST_GID\" carthage; \\",
        "    fi; \\",
        "    chown -R carthage:carthage /home/carthage /commandhistory",
    ]
    if runtime_ids() == (0, 0) and os.getuid() != 0:
        start = lines.index("RUN set -eux; \\")
        lines[start:] = [
            "RUN groupmod -o --gid 0 carthage \\",
            " && usermod -o --uid 0 --gid 0 carthage \\",
            " && chown -R carthage:carthage /home/carthage /commandhistory",
            "ENV HOME=/home/carthage",
            "ENV IS_SANDBOX=1",
            "RUN sed -i 's|You are running as a non-root user (`carthage`).|You run as namespace UID/GID 0 (named carthage), mapped to the unprivileged host user. HOME remains /home/carthage; this does not grant host root access.|' /etc/carthage/SANDBOX.md",
        ]
    if config.web is not None:
        lines[1:1] = [
            "FROM golang:1.26 AS carthage-web-builder",
            "WORKDIR /build",
            "COPY web/main.go web/ports.go web/go.mod ./",
            'RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /carthage-web .',
        ]
    if buildkit:
        lines.extend(["", "# Keep apt downloads in the build cache mount (see APT_CACHE_MOUNTS).", APT_KEEP_CACHE_RUN])
    apt_run = f"RUN {APT_CACHE_MOUNTS}" if buildkit else "RUN"
    apt_cleanup = "" if buildkit else " && rm -rf /var/lib/apt/lists/*"
    image_packages = list(config.image.apt_packages)
    if config.image.terminfo_files and "ncurses-bin" not in image_packages:
        image_packages.append("ncurses-bin")
    if image_packages:
        lines.extend([
            "",
            f"{apt_run} \\",
            "    apt-get update \\",
            " && apt-get install -y --no-install-recommends \\",
        ])
        lines.extend(f"      {package} \\" for package in image_packages[:-1])
        lines.append(f"      {image_packages[-1]}{apt_cleanup}")

    if config.image.terminfo_files:
        lines.extend([
            "",
            "# Personal terminal descriptions, compiled into the standard terminfo database.",
            "COPY terminfo/ /tmp/carthage-terminfo/",
            "RUN for source in /tmp/carthage-terminfo/*; do tic -x -o /usr/share/terminfo \"$source\"; done \\",
            " && rm -rf /tmp/carthage-terminfo",
        ])

    for profile in agent_profiles_for(config.agents.installed):
        if not profile.root_install_commands and not profile.install_commands:
            continue
        lines.extend([
            "",
            f"# Agent: {profile.kind}",
        ])
        # Root installs may use apt (e.g. Node.js for Codex). Every one gets
        # the cache mounts: a later step's `apt-get install` needs the lists
        # an earlier step's `apt-get update` left in the mount. (Hence also
        # no per-step list cleanup on the legacy builder.)
        for command in profile.root_install_commands:
            lines.append(f"{apt_run} {command}")
        if profile.install_user != "root":
            lines.append(f"USER {profile.install_user}")
        for command in profile.install_commands:
            lines.append(f"RUN {command}")
        if profile.install_user != "root":
            lines.append("USER root")

    if config.web is not None:
        lines.extend([
            "",
            "COPY --from=carthage-web-builder /carthage-web /usr/local/bin/carthage-web",
            # Staged with mode 0755, which the legacy builder's COPY keeps.
            ("COPY --chmod=0755 " if buildkit else "COPY ") + "web/entrypoint.sh /usr/local/bin/carthage-entrypoint",
        ])

    lines.extend([
        "",
        "USER carthage",
        "WORKDIR /workspace",
        "",
    ])
    return "\n".join(lines)


PERSONAL_FILES_HASH_LABEL = "org.carthage.personal-files-hash"


def personal_files_hash(config: PersonalConfig) -> str | None:
    """Fingerprint of the personal files layer, or None without any files."""
    if not config.image.files:
        return None
    payload = {"schema": 1, "files": _image_file_fingerprints(config.image.files)}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def render_files_overlay_dockerfile(base_image: str, config: PersonalConfig) -> str:
    """Personal files as a thin layer on top of a finished project image.

    Personal files (e.g. the ostraka binary) change far more often than
    anything else in the personal setup, and no project build step uses
    them. Copying them on top of the project image, instead of into the
    personal base image under it, means a new file costs one COPY per
    project instead of rebuilding every project from its first step. COPY
    leaves the image's USER, WORKDIR and ENTRYPOINT alone.
    """
    lines = [
        "# Generated by carthage. Do not edit.",
        f"FROM {base_image}",
        f'LABEL {PERSONAL_FILES_HASH_LABEL}="{personal_files_hash(config)}"',
    ]
    for index, item in enumerate(config.image.files):
        lines.extend([
            f"# Personal file: {item.source} -> {item.target}",
            # Files are staged with their mode too, for the legacy builder.
            (f"COPY --chmod={item.mode} " if buildx_missing() is None else "COPY ")
            + f"[\"files/{index}\", {json.dumps(item.target)}]",
        ])
    return "\n".join(lines) + "\n"


def build_files_overlay(*, base_image: str, target_image: str, config: PersonalConfig) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="carthage-personal-files-") as tmp:
        context = Path(tmp)
        try:
            _copy_image_files(context, config.image.files)
        except OSError as exc:
            return False, f"could not stage personal file: {exc}"
        dockerfile = context / "Dockerfile"
        dockerfile.write_text(render_files_overlay_dockerfile(base_image, config))
        output = image_output(target_image)
        result = subprocess.run(
            [
                "docker", "build",
                *(["--output", output] if output else ["-t", target_image]),
                "-f", str(dockerfile),
                tmp,
            ],
            capture_output=True,
            text=True,
        )
    if result.returncode != 0:
        tail = (result.stderr.strip() or result.stdout.strip()).splitlines()
        return False, tail[-1] if tail else f"docker build exited {result.returncode}"
    return True, target_image


def personal_image_is_current(
    *,
    image_ref: str,
    base_image: str,
    config: PersonalConfig,
) -> tuple[bool, str]:
    expected = personal_image_hash(base_image=base_image, config=config)
    actual = read_personal_image_hash(image_ref)
    if actual is None:
        return False, f"missing or unlabeled (expected hash={expected})"
    if actual != expected:
        return False, f"stale (expected hash={expected}, found {actual})"
    return True, f"current (hash={expected})"


def build_personal_image(
    *,
    base_image: str,
    target_image: str,
    config: PersonalConfig,
    no_cache: bool = False,
) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="carthage-personal-image-") as tmp:
        context = Path(tmp)
        try:
            _copy_terminfo_files(context, config.image.terminfo_files)
            if config.web is not None:
                (context / "web").mkdir()
                for name, content in web_build_sources().items():
                    (context / "web" / name).write_bytes(content)
                (context / "web" / "entrypoint.sh").chmod(0o755)
        except OSError as exc:
            return False, f"could not stage personal image file: {exc}"
        dockerfile = Path(tmp) / "Dockerfile"
        dockerfile.write_text(render_personal_image_dockerfile(base_image, config))
        output = image_output(target_image)
        args = [
            "docker", "build",
            *(["--output", output] if output else ["-t", target_image]),
            "-f", str(dockerfile),
            "--build-arg", f"HOST_UID={runtime_ids()[0]}",
            "--build-arg", f"HOST_GID={runtime_ids()[1]}",
        ]
        if no_cache:
            args.append("--no-cache")
        args.append(tmp)
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
        )
    if result.returncode != 0:
        tail = (result.stderr.strip() or result.stdout.strip()).splitlines()
        return False, tail[-1] if tail else f"docker build exited {result.returncode}"
    return True, target_image


def _copy_terminfo_files(context: Path, files: tuple[str, ...]) -> None:
    if not files:
        return
    destination = context / "terminfo"
    destination.mkdir()
    for index, source in enumerate(files):
        path = Path(source)
        if not path.is_file():
            raise OSError(f"{path} is not a readable regular file")
        (destination / str(index)).write_bytes(path.read_bytes())


def _copy_image_files(context: Path, files: tuple[PersonalImageFile, ...]) -> None:
    if not files:
        return
    destination = context / "files"
    destination.mkdir()
    for index, item in enumerate(files):
        path = Path(item.source)
        if not path.is_file():
            raise OSError(f"{path} is not a readable regular file")
        (destination / str(index)).write_bytes(path.read_bytes())
        # The legacy builder's COPY keeps this mode (it has no --chmod).
        (destination / str(index)).chmod(int(item.mode, 8))
