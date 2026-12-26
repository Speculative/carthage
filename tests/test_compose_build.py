import subprocess
from pathlib import Path

import pytest

from carthage import compose


class _Cfg:
    service_name = "dev"
    project_root = Path("/proj")
    compose_file = Path("/proj/.carthage/docker-compose.yaml")
    compose_project_name = "carthage-proj"


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        if cmd[:3] == ["docker", "buildx", "bake"]:
            assert kwargs["cwd"] == Path("/proj/.carthage")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(compose.subprocess, "run", fake_run)
    monkeypatch.setattr("carthage.daemon.buildx_missing", lambda: None)
    return recorded


def test_classic_store_builds_with_compose(monkeypatch, calls):
    monkeypatch.setattr("carthage.daemon.uses_containerd_image_store", lambda: False)

    compose.build_service(_Cfg(), no_cache=True)

    assert calls == [[
        "docker", "compose", "-f", "/proj/.carthage/docker-compose.yaml", "-p", "carthage-proj",
        "build", "--no-cache", "dev",
    ]]


def test_containerd_store_builds_with_bake_and_fast_compression(monkeypatch, calls):
    monkeypatch.setattr("carthage.daemon.uses_containerd_image_store", lambda: True)

    compose.build_service(_Cfg())

    assert calls == [[
        "docker", "buildx", "bake", "--allow", "fs.read=/proj", "-f", "docker-compose.yaml",
        "--set", "dev.output=type=image,compression=zstd,compression-level=1",
        "dev",
    ]]


def test_bake_passes_no_cache(monkeypatch, calls):
    monkeypatch.setattr("carthage.daemon.uses_containerd_image_store", lambda: True)

    compose.build_service(_Cfg(), no_cache=True)

    assert "--no-cache" in calls[0]


def test_without_buildx_falls_back_to_compose_build(monkeypatch, calls):
    monkeypatch.setattr("carthage.daemon.uses_containerd_image_store", lambda: True)
    monkeypatch.setattr("carthage.daemon.buildx_missing", lambda: "missing")
    compose.build_service(_Cfg())
    assert calls[-1][:2] == ["docker", "compose"]
