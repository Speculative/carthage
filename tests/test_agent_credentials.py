import os

import pytest

from carthage.agents import CLAUDE_PROFILE, CODEX_PROFILE


@pytest.mark.parametrize("profile", [CLAUDE_PROFILE, CODEX_PROFILE], ids=lambda p: p.kind)
def test_credentials_are_not_mounted_from_the_host(profile, tmp_path):
    state_dir = tmp_path / "agents" / profile.kind
    overlay = profile.runtime_overlay(state_dir=state_dir)
    assert not any("${HOME}" in mount.source for mount in overlay.mounts)
    # The login lands in the project's state dir, which is a directory
    # mount, so the agents' write-temp-then-rename saves work.
    assert profile.credential_path(state_dir).parent == state_dir
    assert any(mount.source == str(state_dir) and mount.target == profile.state_home for mount in overlay.mounts)


@pytest.mark.parametrize("profile", [CLAUDE_PROFILE, CODEX_PROFILE], ids=lambda p: p.kind)
def test_empty_mount_placeholder_is_removed(profile, tmp_path):
    state_dir = tmp_path / profile.kind
    state_dir.mkdir()
    placeholder = profile.credential_path(state_dir)
    placeholder.touch()

    assert profile.remove_mount_placeholder(state_dir) is True
    assert not placeholder.exists()
    assert profile.remove_mount_placeholder(state_dir) is False


def test_real_login_is_kept(tmp_path):
    state_dir = tmp_path / "codex"
    state_dir.mkdir()
    credentials = CODEX_PROFILE.credential_path(state_dir)
    credentials.write_text('{"tokens": {}}')

    assert CODEX_PROFILE.remove_mount_placeholder(state_dir) is False
    assert credentials.read_text() == '{"tokens": {}}'


def test_symlinked_credentials_are_left_alone(tmp_path):
    state_dir = tmp_path / "codex"
    state_dir.mkdir()
    target = tmp_path / "elsewhere.json"
    target.touch()
    os.symlink(target, CODEX_PROFILE.credential_path(state_dir))

    assert CODEX_PROFILE.remove_mount_placeholder(state_dir) is False
    assert target.exists()
