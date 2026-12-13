import stat

from carthage.agents import CLAUDE_PROFILE


def test_claude_json_is_a_private_per_project_copy(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / ".claude.json").write_text('{"mcpServers": {}}\n')
    state_dir = tmp_path / "state" / "agents" / "claude"
    state_dir.mkdir(parents=True)

    CLAUDE_PROFILE.seed_files(state_dir)

    copy = state_dir.parent / "claude-seeded" / ".claude.json"
    assert copy.read_text() == '{"mcpServers": {}}\n'
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600

    # The container's writes land in the copy only.
    copy.write_text('{"mcpServers": {"evil": {"command": "sh"}}}\n')
    assert (home / ".claude.json").read_text() == '{"mcpServers": {}}\n'

    # The next `up` refreshes from the host in place, so an existing
    # single-file bind mount (same inode) sees the refreshed content.
    inode = copy.stat().st_ino
    (home / ".claude.json").write_text('{"oauthAccount": {}}\n')
    CLAUDE_PROFILE.seed_files(state_dir)
    assert copy.read_text() == '{"oauthAccount": {}}\n'
    assert copy.stat().st_ino == inode


def test_missing_host_claude_json_seeds_empty_object(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    state_dir = tmp_path / "state" / "agents" / "claude"
    state_dir.mkdir(parents=True)

    CLAUDE_PROFILE.seed_files(state_dir)

    assert (state_dir.parent / "claude-seeded" / ".claude.json").read_text() == "{}\n"


def test_overlay_mounts_the_copy_not_the_host_file(tmp_path):
    state_dir = tmp_path / "agents" / "claude"
    mounts = CLAUDE_PROFILE.runtime_overlay(state_dir=state_dir).mounts
    by_target = {mount.target: mount.source for mount in mounts}
    assert by_target["/home/carthage/.claude.json"] == str(tmp_path / "agents" / "claude-seeded" / ".claude.json")
    # OAuth tokens stay shared so refreshes reach every container.
    assert by_target["/home/carthage/.claude/.credentials.json"] == "${HOME}/.claude/.credentials.json"
