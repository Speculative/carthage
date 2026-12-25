# syntax=docker/dockerfile:1.7
#
# carthage-base — the foundation image for every Carthage project.
#
# What lives here:
#   - git, tmux, curl, openssh-client, jq, ripgrep, ca-certificates
#   - Python 3.12 + uv
#   - /etc/carthage/SANDBOX.md (sandbox-awareness document)
#   - a non-root `carthage` user whose UID/GID match the host
#
# What does NOT live here:
#   - Project-specific runtimes/toolchains (Rust, Go, pyenv versions, nvm, etc.) —
#     those belong in each project's `.carthage/Dockerfile` which FROMs this image.
#   - docker/podman CLI or the docker socket — the container never needs to run containers.
#   - passwordless sudo — system packages are Dockerfile-time, not runtime.
#   - agent CLIs — `carthage fortify` installs configured agents in the local
#     personal image layer.
#   - language runtimes that are not needed by every project. For example,
#     Codex installs Node/npm in the personal layer; project-specific Node
#     versions belong in `.carthage/Dockerfile`.
#   - An in-container host-LAN firewall. Carthage does NOT isolate the container
#     from the host's LAN; see README "Security model" for what we do and do not
#     defend against.

FROM golang:1.26 AS web-builder
WORKDIR /build
COPY web/ ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /carthage-web .


FROM ubuntu:24.04

ARG HOST_UID=1000
ARG HOST_GID=1000

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    CARTHAGE=1 \
    PATH=/home/carthage/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PAGER=less \
    EDITOR=vim \
    VISUAL=vim

# --- System packages --------------------------------------------------------
# passwd gives us groupadd/useradd. libcap2-bin gives us `capsh` which the
# hardening acceptance check uses. We intentionally do NOT install sudo.
# Ubuntu's minbase image strips /usr/share/doc/*, but fzf ships its bash
# key-binding script there — keep fzf's docs so we can source key-bindings.bash.
RUN echo 'path-include=/usr/share/doc/fzf/*' > /etc/dpkg/dpkg.cfg.d/keep-fzf-docs \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      bat \
      ca-certificates \
      curl \
      fzf \
      git \
      git-delta \
      gnupg \
      jq \
      less \
      libcap2-bin \
      openssh-client \
      passwd \
      python3.12 \
      python3.12-venv \
      python3-pip \
      ripgrep \
      tmux \
      tzdata \
      vim \
 && rm -rf /var/lib/apt/lists/*

# Ubuntu's docker-clean hook deletes downloaded .debs after every apt run,
# which empties BuildKit apt cache mounts (`RUN --mount=type=cache,target=
# /var/cache/apt`) and forces every rebuild to re-download. Keep the cleanup
# for ordinary RUN steps, so they still leave no .debs in their layers, but
# skip it when /var/cache/apt is a cache mount. Mirrors APT_KEEP_CACHE_RUN in
# carthage/personal_image.py.
RUN printf '%s\n' \
      'DPkg::Post-Invoke { "mountpoint -q /var/cache/apt || rm -f /var/cache/apt/archives/*.deb /var/cache/apt/archives/partial/*.deb /var/cache/apt/*.bin || true"; };' \
      'APT::Update::Post-Invoke { "mountpoint -q /var/cache/apt || rm -f /var/cache/apt/archives/*.deb /var/cache/apt/archives/partial/*.deb /var/cache/apt/*.bin || true"; };' \
      'Dir::Cache::pkgcache ""; Dir::Cache::srcpkgcache "";' \
    > /etc/apt/apt.conf.d/docker-clean

# --- CLI tweaks ------------------------------------------------------------
# Ubuntu ships `bat` as `batcat` to avoid a binary-name conflict; symlink so
# `bat` works directly. System-level git config sets delta as the diff pager;
# any host-mounted ~/.gitconfig with its own core.pager still wins. Bashrc
# additions (heredoc): fzf Ctrl-R/-T/Alt-C bindings, plus persistent bash
# history pointed at /commandhistory (host-side bind mount the CLI sets up) so
# it survives `carthage down`/`up`. `history -a` flushes after every command
# so a `kill -9`'d shell doesn't lose state. The /commandhistory dir is
# created (with carthage ownership) after the user is added below.
RUN ln -s /usr/bin/batcat /usr/local/bin/bat \
 && git config --system core.pager delta \
 && git config --system interactive.diffFilter 'delta --color-only' \
 && git config --system delta.navigate true \
 && cat >> /etc/bash.bashrc <<'EOF'

# fzf key bindings (Ctrl-R history, Ctrl-T files, Alt-C cd)
[ -f /usr/share/doc/fzf/examples/key-bindings.bash ] && source /usr/share/doc/fzf/examples/key-bindings.bash

# Persistent bash history — file lives on the host at ~/.carthage/state/<slug>/.
export HISTFILE=/commandhistory/.bash_history
export PROMPT_COMMAND="${PROMPT_COMMAND:+$PROMPT_COMMAND$'\n'}history -a"
# Refresh in-memory history from $HISTFILE just before fzf's Ctrl-R reads it,
# so Ctrl-R sees commands typed in sibling tmux panes (each pane only seeds
# its own history at startup; PROMPT_COMMAND above only appends, never reads).
# Done as an on-demand rebind rather than `history -n` in PROMPT_COMMAND so
# `!!` and arrow-up keep their per-shell semantics. Must come after fzf's
# key-bindings.bash (which binds \C-r itself); `bind` is interactive-only,
# hence the [[ $- == *i* ]] guard.
if [[ $- == *i* ]] && [ -f /usr/share/doc/fzf/examples/key-bindings.bash ]; then
  bind -m emacs-standard -x '"\C-r": "history -n; __fzf_history__"'
  bind -m vi-command     -x '"\C-r": "history -n; __fzf_history__"'
  bind -m vi-insert      -x '"\C-r": "history -n; __fzf_history__"'
fi
EOF

# --- uv (system-wide; users get it on PATH via /usr/local/bin) -------------
RUN curl -LsSf https://astral.sh/uv/install.sh | \
      env UV_INSTALL_DIR=/usr/local/bin sh \
 && uv --version

# --- Non-root user matching host UID/GID -----------------------------------
# On Ubuntu 24.04 the default `ubuntu` user already claims UID 1000. If the
# host's UID/GID is 1000 we rename/repurpose it; otherwise we create fresh.
RUN set -eux; \
    if getent passwd "${HOST_UID}" >/dev/null; then \
        existing_user=$(getent passwd "${HOST_UID}" | cut -d: -f1); \
        if [ "${existing_user}" != "carthage" ]; then \
            userdel -r "${existing_user}" 2>/dev/null || true; \
        fi; \
    fi; \
    if getent group "${HOST_GID}" >/dev/null; then \
        existing_group=$(getent group "${HOST_GID}" | cut -d: -f1); \
        if [ "${existing_group}" != "carthage" ]; then \
            groupdel "${existing_group}" 2>/dev/null || true; \
        fi; \
    fi; \
    groupadd --gid "${HOST_GID}" carthage; \
    useradd --uid "${HOST_UID}" --gid "${HOST_GID}" \
            --shell /bin/bash --create-home carthage

# --- Persistent shell-history mount point ---------------------------------
# The CLI bind-mounts ~/.carthage/state/<slug>/ on the host onto this path.
# We create it with carthage ownership so an interactive shell can write
# bash_history even before the first `carthage up` has populated the host
# side. The HISTFILE export above resolves to /commandhistory/.bash_history.
RUN mkdir -p /commandhistory \
 && chown carthage:carthage /commandhistory

# --- Sandbox-awareness doc -------------------------------------------------
RUN mkdir -p /etc/carthage
COPY SANDBOX.md /etc/carthage/SANDBOX.md
COPY --from=web-builder /carthage-web /usr/local/bin/carthage-web
COPY entrypoint.sh /usr/local/bin/carthage-entrypoint
RUN chmod 0755 /usr/local/bin/carthage-entrypoint \
 && chmod 0644 /etc/carthage/SANDBOX.md

# --- tmux config -----------------------------------------------------------
# Status bar reads $CARTHAGE_PROJECT (set by compose); falls back to a
# placeholder so a bare `docker run` still renders.
COPY --chown=carthage:carthage tmux.conf /home/carthage/.tmux.conf
RUN chmod 0644 /home/carthage/.tmux.conf

WORKDIR /workspace
USER carthage

ENTRYPOINT ["/usr/local/bin/carthage-entrypoint"]
CMD ["sleep", "infinity"]
