"""Build the project image: project layers, then personal files on top.

    personal base image  (identity, agents, apt packages, web runtime)
    └─ project Dockerfile layers   -> carthage-<slug>:project-<project hash>
       └─ personal files layer     -> carthage-<slug>:latest / :<hash>

The project layers are cached under their own tag, so when only personal
files change (e.g. a new ostraka build), rebuilding a project is one COPY on
top of that cached image instead of a full rebuild. Without personal files
the image is the project layers alone, exactly as before.
"""

from __future__ import annotations

import hashlib
import re
import subprocess

from carthage import compose, image
from carthage.config import CarthageConfig
from carthage.personal_config import PersonalConfig, load_personal_config
from carthage.personal_image import build_files_overlay, personal_files_hash

PROJECT_LAYER_TAG_PREFIX = "project-"


class ProjectImageError(RuntimeError):
    """The personal files layer could not be built."""


def _combine(project_hash: str, files_hash: str | None) -> str:
    if files_hash is None:
        return project_hash
    return hashlib.sha256(f"{project_hash}+{files_hash}".encode()).hexdigest()[:16]


def expected_hash(cfg: CarthageConfig, personal: PersonalConfig | None = None) -> str:
    """Hash the finished image is tagged with (`carthage-<slug>:<hash>`)."""
    if personal is None:
        personal = load_personal_config().config
    return _combine(image.compute_expected_hash(cfg), personal_files_hash(personal))


def build(
    cfg: CarthageConfig,
    personal: PersonalConfig,
    *,
    force: bool = False,
    no_cache: bool = False,
) -> tuple[str, bool]:
    """Build what's stale and leave the result at `<repo>:latest`.

    Returns (expected hash of the result, whether the project layers were
    rebuilt). Raises CalledProcessError if the project build fails and
    ProjectImageError if the personal files layer does.
    """
    repo = cfg.project_image_repo
    files_hash = personal_files_hash(personal)
    project_hash = image.compute_expected_hash(cfg)
    layer_tag = f"{PROJECT_LAYER_TAG_PREFIX}{project_hash}"

    rebuild_project = (
        force or no_cache or files_hash is None or not image.local_image_exists(repo, layer_tag)
    )
    if rebuild_project:
        compose.build_service(cfg, no_cache=no_cache)
        # The base image digest can change across the build (a pull).
        project_hash = image.compute_expected_hash(cfg)
        layer_tag = f"{PROJECT_LAYER_TAG_PREFIX}{project_hash}"
        if files_hash is not None:
            _tag(f"{repo}:latest", f"{repo}:{layer_tag}")
            _drop_stale_layer_tags(repo, keep=layer_tag)

    if files_hash is not None:
        ok, detail = build_files_overlay(
            base_image=f"{repo}:{layer_tag}",
            target_image=f"{repo}:latest",
            config=personal,
        )
        if not ok:
            raise ProjectImageError(f"personal files layer failed: {detail}")

    return _combine(project_hash, files_hash), rebuild_project


_HASH_TAG = re.compile(r"^[0-9a-f]{16}$")


def prune_stale_tags(cfg: CarthageConfig, *, keep_hash: str) -> None:
    """Untag older `<repo>:<hash>` images after a build.

    Every rebuild leaves the previous hash tag behind, and each pins a full
    image; with personal-file layering that happens on every file change.
    Keeps `:latest`, the current hash and the cached project layers.
    """
    repo = cfg.project_image_repo
    result = subprocess.run(
        ["docker", "images", "--format", "{{.Tag}}", repo],
        capture_output=True, text=True,
    )
    stale = [
        f"{repo}:{tag}"
        for tag in result.stdout.split()
        if _HASH_TAG.match(tag) and tag != keep_hash
    ]
    if stale:
        subprocess.run(["docker", "rmi", *stale], capture_output=True)


def _tag(source: str, target: str) -> None:
    subprocess.run(["docker", "tag", source, target], check=True, capture_output=True)


def _drop_stale_layer_tags(repo: str, *, keep: str) -> None:
    """Untag older cached project layers; each pins a full project image."""
    result = subprocess.run(
        ["docker", "images", "--format", "{{.Tag}}", repo],
        capture_output=True, text=True,
    )
    stale = [
        f"{repo}:{tag}"
        for tag in result.stdout.split()
        if tag.startswith(PROJECT_LAYER_TAG_PREFIX) and tag != keep
    ]
    if stale:
        subprocess.run(["docker", "rmi", *stale], capture_output=True)
