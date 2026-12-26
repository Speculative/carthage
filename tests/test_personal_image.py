import os
import pytest

from carthage.daemon import buildx_missing as real_buildx_missing
from pathlib import Path

from carthage.personal_config import PersonalAgents, PersonalConfig, PersonalImage, PersonalImageFile
from carthage.personal_image import (
    APT_CACHE_MOUNTS,
    APT_KEEP_CACHE_RUN,
    PERSONAL_IMAGE_HASH_LABEL,
    PersonalImageRequiredError,
    build_personal_image,
    personal_image_is_current,
    personal_image_hash,
    personal_image_ref,
    read_personal_image_hash,
    render_personal_image_dockerfile,
    require_project_personal_image,
)


@pytest.fixture(autouse=True)
def rootful_identity(monkeypatch):
    # Unit tests specify the daemon identity; the developer's active context
    # must not change Dockerfile expectations or introduce real Docker calls.
    monkeypatch.setattr("carthage.daemon.docker_security_options", lambda: ())
    monkeypatch.setattr("carthage.daemon.uses_containerd_image_store", lambda: False)
    monkeypatch.setattr("carthage.personal_image.buildx_missing", lambda: None)
    monkeypatch.setattr("carthage.daemon.buildx_missing", lambda: None)
    monkeypatch.setattr("carthage.image.get_base_image_digest", lambda ref: f"{ref}@sha256:fixed")


def test_personal_image_ref_defaults_to_expected_tag():
    assert personal_image_ref() == "carthage-base-personal:v2"


def test_personal_image_ref_can_be_overridden(monkeypatch):
    monkeypatch.setenv("CARTHAGE_PERSONAL_IMAGE_REPO", "carthage-base-personal-e2e-test")

    assert personal_image_ref() == "carthage-base-personal-e2e-test:v2"


def test_render_personal_image_without_packages():
    dockerfile = render_personal_image_dockerfile(
        "ghcr.io/speculative/carthage-base:v2",
        PersonalConfig(),
    )

    assert "FROM ghcr.io/speculative/carthage-base:v2" in dockerfile
    assert f"LABEL {PERSONAL_IMAGE_HASH_LABEL}=" in dockerfile
    assert "apt-get install" not in dockerfile
    assert dockerfile.endswith("WORKDIR /workspace\n")


def test_render_personal_image_remaps_host_identity():
    dockerfile = render_personal_image_dockerfile(
        "ghcr.io/speculative/carthage-base:v2",
        PersonalConfig(),
    )

    assert "ARG HOST_UID=1000" in dockerfile
    assert "ARG HOST_GID=1000" in dockerfile
    assert "groupmod --gid \"$HOST_GID\" carthage" in dockerfile
    assert "usermod --uid \"$HOST_UID\" --gid \"$HOST_GID\" carthage" in dockerfile
    assert "chown -R carthage:carthage /home/carthage /commandhistory" in dockerfile


def test_render_personal_image_with_apt_packages():
    dockerfile = render_personal_image_dockerfile(
        "ghcr.io/speculative/carthage-base:v2",
        PersonalConfig(image=PersonalImage(apt_packages=("fzf", "shellcheck"))),
    )

    assert f"RUN {APT_CACHE_MOUNTS} \\\n    apt-get update \\" in dockerfile
    assert "      fzf \\\n      shellcheck\n" in dockerfile
    # Lists live in the cache mount, never in the layer, so nothing to remove.
    assert "rm -rf /var/lib/apt/lists/*" not in dockerfile
    assert "USER carthage" in dockerfile


def test_render_personal_image_compiles_terminfo_sources():
    dockerfile = render_personal_image_dockerfile(
        "ghcr.io/speculative/carthage-base:v2",
        PersonalConfig(image=PersonalImage(terminfo_files=("/tmp/xterm-ghostty",))),
    )

    assert "      ncurses-bin\n" in dockerfile
    assert "COPY terminfo/ /tmp/carthage-terminfo/" in dockerfile
    assert 'tic -x -o /usr/share/terminfo "$source"' in dockerfile


def test_render_personal_image_installs_codex_agent():
    dockerfile = render_personal_image_dockerfile(
        "ghcr.io/speculative/carthage-base:v2",
        PersonalConfig(agents=PersonalAgents(installed=("claude", "codex"), default="codex")),
    )

    assert "# Agent: codex" in dockerfile
    assert f"# Agent: codex\nRUN {APT_CACHE_MOUNTS} curl -fsSL https://deb.nodesource.com/setup_20.x | bash -" in dockerfile
    assert f"RUN {APT_CACHE_MOUNTS} apt-get install -y --no-install-recommends nodejs" in dockerfile
    assert "RUN npm config set prefix" in dockerfile.split(f"RUN {APT_CACHE_MOUNTS} npm --version\nUSER carthage\n", 1)[1]
    assert "RUN npm config set prefix /home/carthage/.local" in dockerfile
    assert "RUN npm install -g @openai/codex" in dockerfile
    assert "RUN codex --version" in dockerfile
    assert "RUN codex --version\nUSER root" in dockerfile


def test_render_personal_image_installs_claude_agent():
    dockerfile = render_personal_image_dockerfile(
        "ghcr.io/speculative/carthage-base:v2",
        PersonalConfig(agents=PersonalAgents(installed=("claude",), default="claude")),
    )

    assert "# Agent: claude" in dockerfile
    assert "# Agent: claude\nUSER carthage\nRUN curl -fsSL https://claude.ai/install.sh | bash" in dockerfile
    assert "RUN claude --version" in dockerfile
    assert "RUN claude --version\nUSER root" in dockerfile


def test_personal_image_hash_tracks_image_affecting_config():
    base = personal_image_hash(
        base_image="ghcr.io/speculative/carthage-base:v2",
        config=PersonalConfig(
            agents=PersonalAgents(installed=("codex",), default="codex"),
            image=PersonalImage(apt_packages=("fzf",)),
        ),
    )
    different_default = personal_image_hash(
        base_image="ghcr.io/speculative/carthage-base:v2",
        config=PersonalConfig(
            agents=PersonalAgents(installed=("codex",), default="claude"),
            image=PersonalImage(apt_packages=("fzf",)),
        ),
    )
    different_agent = personal_image_hash(
        base_image="ghcr.io/speculative/carthage-base:v2",
        config=PersonalConfig(
            agents=PersonalAgents(installed=("claude",), default="claude"),
            image=PersonalImage(apt_packages=("fzf",)),
        ),
    )
    different_package = personal_image_hash(
        base_image="ghcr.io/speculative/carthage-base:v2",
        config=PersonalConfig(
            agents=PersonalAgents(installed=("codex",), default="codex"),
            image=PersonalImage(apt_packages=("ripgrep",)),
        ),
    )

    assert different_default == base
    assert different_agent != base
    assert different_package != base


def test_personal_image_hash_tracks_terminfo_source_contents(tmp_path):
    source = tmp_path / "xterm-ghostty"
    source.write_text("xterm-ghostty|first,\n\tcols#80,\n")
    config = PersonalConfig(image=PersonalImage(terminfo_files=(str(source),)))

    first = personal_image_hash(base_image="base:v2", config=config)
    source.write_text("xterm-ghostty|second,\n\tcols#80,\n")
    second = personal_image_hash(base_image="base:v2", config=config)

    assert second != first


def test_personal_image_hash_tracks_root_agent_install_commands(monkeypatch):
    from carthage import agents
    from carthage.agents import AgentProfile

    base_profile = AgentProfile(
        kind="test",
        binary="test",
        root_install_commands=("install-a",),
        install_commands=("test --version",),
        launch_command="test",
        tmux_window="test",
    )
    changed_profile = AgentProfile(
        kind="test",
        binary="test",
        root_install_commands=("install-b",),
        install_commands=("test --version",),
        launch_command="test",
        tmux_window="test",
    )
    config = PersonalConfig(agents=PersonalAgents(installed=("test",), default="test"))

    monkeypatch.setitem(agents.AGENT_PROFILES, "test", base_profile)
    first = personal_image_hash(base_image="base:v2", config=config)

    monkeypatch.setitem(agents.AGENT_PROFILES, "test", changed_profile)
    second = personal_image_hash(base_image="base:v2", config=config)

    assert first != second


def test_personal_image_is_current_compares_stored_hash(monkeypatch):
    config = PersonalConfig(agents=PersonalAgents(installed=("codex",), default="codex"))
    expected = personal_image_hash(base_image="base:v1", config=config)
    monkeypatch.setattr(
        "carthage.personal_image.read_personal_image_hash",
        lambda image_ref: expected,
    )

    current, detail = personal_image_is_current(
        image_ref="personal:v1",
        base_image="base:v1",
        config=config,
    )

    assert current is True
    assert expected in detail


def test_personal_image_is_current_detects_stale_hash(monkeypatch):
    config = PersonalConfig(agents=PersonalAgents(installed=("codex",), default="codex"))
    monkeypatch.setattr(
        "carthage.personal_image.read_personal_image_hash",
        lambda image_ref: "old",
    )

    current, detail = personal_image_is_current(
        image_ref="personal:v1",
        base_image="base:v1",
        config=config,
    )

    assert current is False
    assert "stale" in detail


def test_read_personal_image_hash_handles_missing_image(monkeypatch):
    import subprocess

    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "docker")

    monkeypatch.setattr("carthage.personal_image.subprocess.run", fake_run)

    assert read_personal_image_hash("missing:v1") is None


def test_build_personal_image_uses_docker_cache_by_default(monkeypatch):
    import subprocess

    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("carthage.personal_image.subprocess.run", fake_run)

    ok, detail = build_personal_image(
        base_image="base:v2",
        target_image="personal:v2",
        config=PersonalConfig(),
    )

    assert ok is True
    assert detail == "personal:v2"
    assert f"HOST_UID={os.getuid()}" in calls[0][0]
    assert f"HOST_GID={os.getgid()}" in calls[0][0]
    args, kwargs = calls[0]
    assert args[:5] == ["docker", "build", "-t", "personal:v2", "-f"]
    assert "--no-cache" not in args
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True


def test_build_personal_image_can_disable_docker_cache(monkeypatch):
    import subprocess

    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("carthage.personal_image.subprocess.run", fake_run)

    ok, detail = build_personal_image(
        base_image="base:v2",
        target_image="personal:v2",
        config=PersonalConfig(),
        no_cache=True,
    )

    assert ok is True
    assert detail == "personal:v2"
    assert "--no-cache" in calls[0]


def test_build_personal_image_stages_terminfo_source(tmp_path, monkeypatch):
    import subprocess

    source = tmp_path / "xterm-ghostty"
    source.write_text("xterm-ghostty|Ghostty terminal,\n\tcols#80,\n")
    staged = {}

    def fake_run(args, **kwargs):
        context = args[-1]
        staged["source"] = (Path(context) / "terminfo" / "0").read_text()
        staged["dockerfile"] = (Path(context) / "Dockerfile").read_text()
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("carthage.personal_image.subprocess.run", fake_run)

    ok, detail = build_personal_image(
        base_image="base:v2",
        target_image="personal:v2",
        config=PersonalConfig(image=PersonalImage(terminfo_files=(str(source),))),
    )

    assert (ok, detail) == (True, "personal:v2")
    assert staged["source"] == source.read_text()
    assert "COPY terminfo/ /tmp/carthage-terminfo/" in staged["dockerfile"]


def test_require_project_personal_image_accepts_expected_from(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM carthage-base-personal:v2\n")

    assert require_project_personal_image(dockerfile, "v2") == "carthage-base-personal:v2"


def test_require_project_personal_image_rejects_published_base(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM ghcr.io/speculative/carthage-base:v2\n")

    try:
        require_project_personal_image(dockerfile, "v2")
    except PersonalImageRequiredError as exc:
        assert "carthage-base-personal:v2" in str(exc)
        assert "/carthage-annex --upgrade" in str(exc)
    else:
        raise AssertionError("expected PersonalImageRequiredError")


def test_web_configuration_installs_runtime_and_changes_image_hash(tmp_path):
    from carthage.web import WebAccess, web_build_sources

    base = 'ghcr.io/speculative/carthage-base:v2'
    configured = PersonalConfig(web=WebAccess('tunnel.example.com', 'agents.example.com', str(tmp_path/'token')))
    plain = PersonalConfig()
    assert personal_image_hash(base_image=base, config=configured) != personal_image_hash(base_image=base, config=plain)
    dockerfile = render_personal_image_dockerfile(base, configured)
    assert 'FROM golang:1.26 AS carthage-web-builder' in dockerfile
    assert 'frpc' not in dockerfile
    assert 'COPY --chmod=0755 web/entrypoint.sh /usr/local/bin/carthage-entrypoint' in dockerfile
    assert set(web_build_sources()) == {'main.go', 'ports.go', 'go.mod', 'entrypoint.sh'}


def test_personal_image_keeps_apt_downloads_only_in_cache_mounts():
    dockerfile = render_personal_image_dockerfile("base:v2", PersonalConfig())

    assert APT_KEEP_CACHE_RUN in dockerfile
    # Ordinary RUN steps still drop downloaded .debs; cache mounts keep them.
    assert "mountpoint -q /var/cache/apt || rm -f /var/cache/apt/archives/*.deb" in dockerfile
    assert "> /etc/apt/apt.conf.d/docker-clean" in dockerfile


def test_personal_image_hash_ignores_cli_version(monkeypatch):
    import carthage

    first = personal_image_hash(base_image="base:v2", config=PersonalConfig())
    monkeypatch.setattr(carthage, "__version__", "99.0.0")
    assert personal_image_hash(base_image="base:v2", config=PersonalConfig()) == first


def test_personal_image_hash_tracks_rendered_dockerfile(monkeypatch):
    first = personal_image_hash(base_image="base:v2", config=PersonalConfig())
    monkeypatch.setattr("carthage.personal_image.APT_KEEP_CACHE_RUN", "RUN true")
    assert personal_image_hash(base_image="base:v2", config=PersonalConfig()) != first


def test_hashed_dockerfile_matches_built_dockerfile_except_label():
    from carthage.personal_image import _render_dockerfile

    config = PersonalConfig(image=PersonalImage(apt_packages=("jq",)))
    built = render_personal_image_dockerfile("base:v2", config)
    hashed = _render_dockerfile("base:v2", config, label_hash=None)
    assert [line for line in built.splitlines() if not line.startswith("LABEL ")] == hashed.splitlines()


def test_build_personal_image_exports_with_fast_compression_on_containerd(monkeypatch):
    import subprocess

    calls = []
    monkeypatch.setattr("carthage.daemon.uses_containerd_image_store", lambda: True)
    monkeypatch.setattr(
        "carthage.personal_image.subprocess.run",
        lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""),
    )

    ok, _ = build_personal_image(base_image="base:v2", target_image="personal:v2", config=PersonalConfig())

    assert ok is True
    args = calls[0]
    assert "-t" not in args
    assert args[args.index("--output") + 1] == "type=image,name=personal:v2,compression=zstd,compression-level=1"


def _ostraka_config(source="/x/ostraka", target="/usr/local/bin/ostraka", mode="0755"):
    return PersonalConfig(image=PersonalImage(files=(PersonalImageFile(source, target, mode),)))


def test_personal_files_are_not_in_the_personal_image():
    # They go on top of each project image instead (render_files_overlay_dockerfile).
    dockerfile = render_personal_image_dockerfile("base:v2", _ostraka_config())
    assert "ostraka" not in dockerfile
    assert personal_image_hash(base_image="base:v2", config=_ostraka_config()) == personal_image_hash(
        base_image="base:v2", config=PersonalConfig()
    )


def test_files_overlay_copies_personal_files_on_top():
    from carthage.personal_image import PERSONAL_FILES_HASH_LABEL, render_files_overlay_dockerfile

    dockerfile = render_files_overlay_dockerfile("carthage-proj:project-abc", _ostraka_config())

    assert dockerfile.splitlines()[1] == "FROM carthage-proj:project-abc"
    assert f'LABEL {PERSONAL_FILES_HASH_LABEL}="' in dockerfile
    assert 'COPY --chmod=0755 ["files/0", "/usr/local/bin/ostraka"]' in dockerfile
    # COPY only: the project image's USER, WORKDIR and ENTRYPOINT carry over.
    assert not any(line.startswith(("USER", "WORKDIR", "ENTRYPOINT", "RUN")) for line in dockerfile.splitlines())


def test_personal_files_hash_tracks_contents_and_destination(tmp_path):
    from carthage.personal_image import personal_files_hash

    assert personal_files_hash(PersonalConfig()) is None
    source = tmp_path / "ostraka"
    source.write_bytes(b"one")
    first = personal_files_hash(_ostraka_config(str(source)))
    source.write_bytes(b"two")
    second = personal_files_hash(_ostraka_config(str(source)))
    moved = personal_files_hash(_ostraka_config(str(source), target="/opt/ostraka"))
    assert len({first, second, moved}) == 3


def test_build_files_overlay_stages_files(tmp_path, monkeypatch):
    import subprocess

    from carthage.personal_image import build_files_overlay

    source = tmp_path / "ostraka"
    source.write_bytes(b"binary")
    staged = {}

    def fake_run(args, **kwargs):
        context = Path(args[-1])
        staged["source"] = (context / "files" / "0").read_bytes()
        staged["args"] = args
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("carthage.personal_image.subprocess.run", fake_run)

    ok, detail = build_files_overlay(
        base_image="proj:project-abc", target_image="proj:latest", config=_ostraka_config(str(source))
    )

    assert (ok, detail) == (True, "proj:latest")
    assert staged["source"] == b"binary"
    assert staged["args"][:4] == ["docker", "build", "-t", "proj:latest"]



def test_without_buildx_dockerfiles_avoid_buildkit_only_syntax(monkeypatch):
    from carthage.daemon import BUILDX_MISSING
    from carthage.web import WebAccess
    from carthage.personal_image import render_files_overlay_dockerfile

    monkeypatch.setattr("carthage.personal_image.buildx_missing", lambda: BUILDX_MISSING)
    config = PersonalConfig(
        image=PersonalImage(
            apt_packages=("fzf",),
            files=(PersonalImageFile("/bin/true", "/usr/local/bin/t", "0755"),),
        ),
        agents=PersonalAgents(installed=("codex",), default="codex"),
        web=WebAccess("tunnel.example.com", "agents.example.com", "/nonexistent"),
    )
    for dockerfile in (
        render_personal_image_dockerfile("carthage-base:v2", config),
        render_files_overlay_dockerfile("project:latest", config),
    ):
        assert "--mount" not in dockerfile
        assert "--chmod" not in dockerfile
    personal = render_personal_image_dockerfile("carthage-base:v2", config)
    assert "fzf && rm -rf /var/lib/apt/lists/*" in personal
    assert "docker-clean" not in personal


def test_staged_personal_files_carry_their_mode(tmp_path):
    from carthage.personal_image import _copy_image_files

    source = tmp_path / "tool"
    source.write_text("x")
    source.chmod(0o600)
    _copy_image_files(tmp_path, (PersonalImageFile(str(source), "/usr/local/bin/tool", "0755"),))
    assert (tmp_path / "files" / "0").stat().st_mode & 0o777 == 0o755

def test_buildx_missing_detects_plugin(monkeypatch):
    import subprocess as sp

    from carthage import daemon

    for code, expected in ((0, None), (1, daemon.BUILDX_MISSING)):
        real_buildx_missing.cache_clear()
        monkeypatch.setattr(
            daemon.subprocess, "run",
            lambda *a, code=code, **k: sp.CompletedProcess(a, code, "", ""),
        )
        assert real_buildx_missing() == expected
    real_buildx_missing.cache_clear()


def test_hash_tracks_base_image_digest(monkeypatch):
    # CI republishes :v2 under the same tag; a new build must invalidate
    # the personal image even though its Dockerfile text is unchanged.
    config = PersonalConfig()
    monkeypatch.setattr("carthage.image.get_base_image_digest", lambda ref: "base@sha256:old")
    old = personal_image_hash(base_image="base:v2", config=config)
    monkeypatch.setattr("carthage.image.get_base_image_digest", lambda ref: "base@sha256:new")
    assert personal_image_hash(base_image="base:v2", config=config) != old
