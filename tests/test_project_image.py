import pytest

from carthage import project_image
from carthage.personal_config import PersonalConfig, PersonalImage, PersonalImageFile


class _Cfg:
    project_image_repo = "carthage-proj"


FILES = PersonalConfig(image=PersonalImage(files=(PersonalImageFile("/x/ostraka", "/usr/local/bin/ostraka", "0755"),)))


@pytest.fixture
def fake(monkeypatch):
    state = {"existing": set(), "calls": []}
    monkeypatch.setattr(project_image.image, "compute_expected_hash", lambda cfg: "p1")
    monkeypatch.setattr(project_image, "personal_files_hash", lambda config: "f1" if config.image.files else None)
    monkeypatch.setattr(
        project_image.image, "local_image_exists", lambda repo, tag: f"{repo}:{tag}" in state["existing"]
    )
    monkeypatch.setattr(
        project_image.compose, "build_service",
        lambda cfg, no_cache=False: state["calls"].append(("build", no_cache)),
    )
    monkeypatch.setattr(project_image, "_tag", lambda src, dst: state["calls"].append(("tag", src, dst)))
    monkeypatch.setattr(project_image, "_drop_stale_layer_tags", lambda repo, keep: None)

    def overlay(**kwargs):
        state["calls"].append(("overlay", kwargs["base_image"], kwargs["target_image"]))
        return True, kwargs["target_image"]

    monkeypatch.setattr(project_image, "build_files_overlay", overlay)
    return state


def test_without_personal_files_the_image_is_the_project_build(fake):
    final, rebuilt = project_image.build(_Cfg(), PersonalConfig())

    assert (final, rebuilt) == ("p1", True)
    assert fake["calls"] == [("build", False)]
    assert project_image.expected_hash(_Cfg(), PersonalConfig()) == "p1"


def test_changed_personal_files_reuse_cached_project_layers(fake):
    fake["existing"].add("carthage-proj:project-p1")

    final, rebuilt = project_image.build(_Cfg(), FILES)

    assert rebuilt is False
    assert fake["calls"] == [("overlay", "carthage-proj:project-p1", "carthage-proj:latest")]
    assert final == project_image.expected_hash(_Cfg(), FILES) != "p1"


def test_missing_project_layers_build_then_overlay(fake):
    final, rebuilt = project_image.build(_Cfg(), FILES)

    assert rebuilt is True
    assert fake["calls"] == [
        ("build", False),
        ("tag", "carthage-proj:latest", "carthage-proj:project-p1"),
        ("overlay", "carthage-proj:project-p1", "carthage-proj:latest"),
    ]


@pytest.mark.parametrize("kwargs", [{"force": True}, {"no_cache": True}])
def test_forced_builds_rebuild_project_layers(fake, kwargs):
    fake["existing"].add("carthage-proj:project-p1")

    _, rebuilt = project_image.build(_Cfg(), FILES, **kwargs)

    assert rebuilt is True
    assert fake["calls"][0][0] == "build"


def test_overlay_failure_raises(fake, monkeypatch):
    monkeypatch.setattr(project_image, "build_files_overlay", lambda **kwargs: (False, "boom"))

    with pytest.raises(project_image.ProjectImageError, match="boom"):
        project_image.build(_Cfg(), FILES)


def test_prune_stale_tags_keeps_latest_current_and_project_layers(monkeypatch):
    import subprocess

    removed = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["docker", "images"]:
            return subprocess.CompletedProcess(cmd, 0, "latest\naaaaaaaaaaaaaaaa\nbbbbbbbbbbbbbbbb\nproject-cccccccccccccccc\nmytag\n", "")
        removed.extend(cmd[2:])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(project_image.subprocess, "run", fake_run)

    project_image.prune_stale_tags(_Cfg(), keep_hash="bbbbbbbbbbbbbbbb")

    assert removed == ["carthage-proj:aaaaaaaaaaaaaaaa"]
