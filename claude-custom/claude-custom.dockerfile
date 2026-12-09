FROM docker/sandbox-templates:claude-code-docker

# Env vars must reach both interactive shells and Claude's non-interactive Bash
# tool, so they go here (not ~/.bashrc).
#
# PATH gains /opt/sbx/bin so the commands in bin/ are callable everywhere —
# interactive shells, Claude's Bash tool, `sbx exec`, scripts. It also has to
# come first: the uv wrapper there only works by shadowing the real binary.
ENV PYTHON_BASIC_REPL=1 \
    LANG=C.UTF-8 \
    PATH=/opt/sbx/bin:$PATH

USER root

RUN apt-get update \
 && apt-get install -y --no-install-recommends nano zstd \
 && rm -rf /var/lib/apt/lists/*

USER agent
RUN curl -LsSf https://astral.sh/uv/install.sh | sh

# The release the kit's `version` arg names, in the native installer's layout
# (the base image ships an older one the same way). The final check keeps the
# kit's `provides` honest.
ARG CLAUDE_VERSION
ARG TARGETARCH
RUN case "$TARGETARCH" in \
      amd64) platform=linux-x64 ;; \
      arm64) platform=linux-arm64 ;; \
      *) echo "unsupported TARGETARCH: $TARGETARCH" >&2; exit 1 ;; \
    esac \
 && bin="$HOME/.local/share/claude/versions/$CLAUDE_VERSION" \
 && curl -fsSL "https://downloads.claude.ai/claude-code-releases/$CLAUDE_VERSION/$platform/claude" -o "$bin" \
 && chmod 0755 "$bin" \
 && ln -sfn "$bin" "$HOME/.local/bin/claude" \
 && claude --version | grep -qx "$CLAUDE_VERSION (Claude Code)"

# Config goes after the installs on purpose: editing a script must not
# invalidate the layers above.
#
# Commands go on PATH (see ENV above); assets stay plain data. --chmod covers
# both, so no chmod step has to be kept in sync by hand — and it normalises the
# mode, which otherwise comes from the host fs (0777 on a Windows mount).
# init-config.py runs under python3 and statusline-command.sh is installed with
# its own mode by init-config.py, so neither needs to be executable here.
USER root
COPY --chmod=0755 bin/ /opt/sbx/bin/
COPY --chmod=0644 scripts/ /opt/sbx/

USER agent
RUN cat /opt/sbx/bashrc-extra.sh >> /home/agent/.bashrc

# sbx launches the agent with ENTRYPOINT + CMD. The base image's CMD is
# `claude --dangerously-skip-permissions`; the empty CMD is what keeps that
# flag out, the permission mode comes from settings.json.
#
# sbx passes the host's TZ in as runtime env, which outranks any ENV here;
# dropping it at launch leaves the agent and everything it spawns on the
# image's UTC /etc/localtime.
ENTRYPOINT ["env", "-u", "TZ", "claude"]
CMD []
