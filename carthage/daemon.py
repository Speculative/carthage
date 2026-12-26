"""Identity mapping for rootful and rootless Docker contexts."""
from __future__ import annotations

import json
import os
import subprocess
from functools import lru_cache


@lru_cache(maxsize=1)
def docker_security_options() -> tuple[str, ...]:
    try:
        result = subprocess.run(
            ['docker', 'info', '--format', '{{json .SecurityOptions}}'],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return ()
        return tuple(json.loads(result.stdout) or ())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ()


def runtime_ids() -> tuple[int, int]:
    # In rootless Docker, namespace UID/GID 0 maps to the invoking host user.
    # Keeping the named carthage user at that ID preserves ordinary bind mounts
    # without broadening permissions or changing ownership of host files.
    if any('rootless' in item for item in docker_security_options()):
        return 0, 0
    return os.getuid(), os.getgid()


# zstd level 1 exports a layer about as fast as leaving it uncompressed
# (~13s vs ~10s for a 1.3 GB layer, against ~70s for the default gzip) while
# keeping the image store about as small as gzip does.
LAYER_COMPRESSION = "compression=zstd,compression-level=1"


@lru_cache(maxsize=1)
def uses_containerd_image_store() -> bool:
    """True when Docker keeps images in containerd (e.g. rootless defaults).

    With this store every build ends by compressing its new layers into the
    content store, single-threaded gzip by default; that export can take
    longer than the build steps themselves.
    """
    try:
        result = subprocess.run(
            ['docker', 'info', '--format', '{{json .DriverStatus}}'],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and 'io.containerd.snapshotter' in result.stdout


def image_output(name: str | None = None) -> str | None:
    """BuildKit `--output` value that exports with fast compression, or None
    when the image store doesn't compress (the classic store) and the
    default output is already fine (or there is no BuildKit to take it)."""
    if not uses_containerd_image_store() or buildx_missing() is not None:
        return None
    target = f",name={name}" if name else ""
    return f"type=image{target},{LAYER_COMPRESSION}"


BUILDX_MISSING = (
    "docker buildx plugin not found, so images build with Docker's legacy "
    "builder: no shared apt cache, and projects whose Dockerfile uses "
    "BuildKit features (template 4's cache mounts) won't build. Install "
    "`docker-buildx` (Arch) or `docker-buildx-plugin` (Debian/Ubuntu/Fedora)."
)


@lru_cache(maxsize=1)
def buildx_missing() -> str | None:
    """What's lost without BuildKit here, or None when it is available.

    Without the buildx plugin `docker build` silently uses the legacy
    builder, which rejects `RUN --mount` and `COPY --chmod`.
    """
    try:
        result = subprocess.run(
            ['docker', 'buildx', 'version'],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return BUILDX_MISSING
    return None if result.returncode == 0 else BUILDX_MISSING
