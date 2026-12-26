# sbx-dotfiles

My personal config and image build for [Docker Sandbox](https://docs.docker.com/ai/sandboxes/)
(sbx). Everything here is currently about running Claude Code inside an sbx
microVM: it installs tools and applies `settings.json`, the status line and
`CLAUDE.md`.

Dotfiles, so the usual caveat applies: this is what works for me, not a product.
Take the parts you like.

## Layout

```
sbx-dotfiles/
    claude-custom/                # the kit (v3): descriptor + image, built by sbx
        claude-custom.yaml        # kit descriptor: network, credentials, hooks
        claude-custom.dockerfile  # FROM docker/sandbox-templates:claude-code-docker
        bin/                      # -> /opt/sbx/bin, which is on PATH
            uv                    # wrapper that puts each repo's venv on native fs
            claude-backup         # snapshot ~/.claude to a tarball
            claude-restore        # restore such a snapshot
            docker-backup         # snapshot /var/lib/docker onto the workspace
            docker-restore        # restore such a snapshot
            play-sound            # ask the host's http_player to play a sound (hooks)
            git-context           # UserPromptSubmit hook: current git state into the prompt
            free-mem              # drop caches so the VM hands memory back to the host
        scripts/                  # -> /opt/sbx, plain data
            shim-lib.sh           # helper sourced by the uv wrapper
            claude-backup-lib.sh  # archive paths and what to leave out, sourced by both
            docker-daemon.sh      # stop/start dockerd, sourced by the docker-* commands
            cache-trim.sh         # background loop that keeps the page cache small
            init-config.py        # lays out ~/.claude on startup (idempotent)
            claude-settings.json.example # sample settings.json
            claude-settings.json  # your settings.json, deep-merged over the base (gitignored)
            statusline-command.sh # status line
            bashrc-extra.sh       # interactive-only shell bits -> ~/.bashrc
            gitignore-global      # appended to git's global excludes (the backup archives)
            CLAUDE.md.example     # sample global CLAUDE.md
            CLAUDE.md             # your personal CLAUDE.md (gitignored)
```

## Build and run

Needs sbx v0.45+ and Docker Buildx on the host.

```bash
sbx run ./claude-custom --name <sandbox>   # first run: builds the kit, creates the sandbox
sbx run --name <sandbox>                   # later: re-attach, no kit needed
```

`claude-custom/` is a [v3 kit](https://docs.docker.com/ai/sandboxes/customize/):
`claude-custom.yaml` declares what the sandbox gets (network, credentials,
setup hooks), `claude-custom.dockerfile` builds its image, and sbx builds both
into one image on `sbx run`, caching by the directory's contents and the kit
args. Its directory name is the kit's identity, so keep it.

It is a *workload* kit: it defines the agent itself and takes the place of the
agent name (`sbx run ./claude-custom`, not `sbx run claude --kit …`). It is
captured when the sandbox is created; an edited kit needs a new sandbox.

The Claude Code release is pinned by the `version` arg in `claude-custom.yaml`;
the build fails if the installed binary does not report it. Bump the default to
update. Inside the sandbox claude still updates itself as usual.

To check the kit without sbx (the frontend validates the descriptor before it
builds anything):

```bash
cd claude-custom && docker buildx build . -f claude-custom.yaml --output type=cacheonly
```

The Anthropic network allows and the credential block are copied from sbx's
built-in `claude` kit (`examples/claude/claude.yaml` in Docker's
`sandbox-kit-spec`), since this kit replaces it (see
[Permission mode](#permission-mode)); they have to follow sbx releases by hand.

### MCP gateway, per sandbox

MCP goes through [`mcp_gateway/`](mcp_gateway/README.md) on the host. A sandbox
gets it when created with a token issued for it:

```powershell
cd mcp_gateway; uv run -m daemon issue <sandbox>      # prints the token
sbx run ./claude-custom --name <sandbox> --kit-arg mcp_token=<token>
```

The install hook registers `http://host.docker.internal:<port>/mcp` with
claude as `mcp-gateway`, and the kit's network policy allows `localhost:<port>`.
The port is the `mcp_port` kit argument, `57920` by default; it has to match
`listen` in `mcp_gateway/data/config.json`. Without `mcp_token` nothing is
registered and the agent starts with no MCP server.

The sandbox must also be listed in `mcp_gateway/data/policy.json`. The token
is readable inside the sandbox; it names the sandbox and grants nothing the
policy and the approval console do not.

sbx's own per-sandbox MCP gateway stays unregistered. To empty it too (no
servers, no `mcp-find`/`mcp-add`), add `--static-mcp none` (local sandboxes
only):

```powershell
sbx run ./claude-custom --name <sandbox> --kit-arg mcp_token=<token> --static-mcp none
```

## Notification sounds (optional, set up on the host)

The VM has no audio, so the `Stop` and `PermissionRequest` hooks run
`play-sound stop` / `play-sound prompt`, which POST to
[http_player](https://github.com/25k1/http_player) on the host (its defaults:
port `57919`, `stop.wav`, `prompt.wav`). Install and autostart it yourself; the
kit already allows the port.

The prompt sound is on `PermissionRequest` because `Notification` fires only
after ~6 s of idleness. The stop sound is skipped while a background task is
still running: the session will wake up again.

## Personal config

The global `CLAUDE.md` and `claude-settings.json` are per-person, so they are
gitignored. `CLAUDE.md.example` carries the parts that describe the sandbox
itself (network policy, the bind-mount's quirks, git state, `uv`); personal
rules go in your copy. Copy the samples and edit them to taste:

```bash
cp claude-custom/scripts/CLAUDE.md.example            claude-custom/scripts/CLAUDE.md
cp claude-custom/scripts/claude-settings.json.example claude-custom/scripts/claude-settings.json
```

`init-config.py` lays `CLAUDE.md` out to `~/.claude/CLAUDE.md` and deep-merges
`claude-settings.json` into `~/.claude/settings.json`; an absent file is
skipped. `${SANDBOX_NAME}` in `CLAUDE.md` becomes the sandbox's name, so the
agent can offer `sbx policy allow network --sandbox <name> <host>` ready to
paste.

## Backing up / restoring ~/.claude

Everything in the VM except the working directory is ephemeral — on a sandbox
recreate `~/.claude` (session history, memory, config edits) is wiped. Two
commands are baked into the image:

```bash
claude-backup            # -> ./claude-backups/claude-home-2026-09-17-14-30-02.tar.zst
claude-restore           # <- newest archive in ./claude-backups/

claude-backup <dir>      # timestamped file in that directory
claude-restore <dir>     # newest archive in that directory
claude-backup <file>     # exactly that path
claude-restore <file>
claude-restore -f [...]  # skip the confirmation
```

The default directory is bind-mounted, so archives survive a recreate. Each
run writes a new timestamped file. Compression is zstd level 10 (`ZSTD_LEVEL`);
restore detects the format, `.tar.gz` included.

`claude-restore` asks first (`-f` skips) and merges over `~`; for a clean
restore, `rm -rf ~/.claude` before it.

Archives carry state: sessions, memory, `.credentials.json`. The config the
image lays out (`settings.json`, `CLAUDE.md`, the status line, the init marker)
is left out on both sides, so a restore cannot undo it. Config changes belong
in `claude-custom/scripts/`.

## Backing up Docker state

`/var/lib/docker` is its own ext4 volume rather than part of the image, so it
survives a stop/start on its own — but it belongs to the sandbox, and `sbx rm`
deletes it. That takes with it built images, the build cache and named volumes
(test databases, credentials typed in by hand).

```bash
docker-backup            # -> <workspace>/docker-data.tar.zst
docker-restore           # wipes /var/lib/docker, then restores
```

Both ask before overwriting or wiping anything (`-f` skips) and stop dockerd
for the duration, so running containers do not survive. The archive keeps
hardlinks and the `trusted.overlay.*` xattrs, without which deleted files
reappear. Restoring into a newer Docker is fine, an older one is not.

Both kinds of archive are added to git's global excludes, so they never show up
in the repo.

## Git state in every prompt

`bin/git-context`, a `UserPromptSubmit` hook, appends a `<git-state>` block to
every prompt: `git status --short --branch` and the last five commits (nothing
outside a repo, truncated past 40 lines).

## Returning memory to the host

To the host, the VM's page cache is memory in use; free 2 MiB blocks go back
within a second. So `cache-trim.sh` (started as root on every boot) reclaims,
every 30 s, up to 512 MiB of the coldest cache above 1 GiB via
`memory.reclaim`, then compacts. Thresholds: `CACHE_TRIM_*` in the script.

To drop all of the cache at once:

```bash
free-mem
```

## Permission mode

sbx's built-in `claude` kit launches with `--dangerously-skip-permissions` and
seeds `"defaultMode": "bypassPermissions"`. A mixin cannot remove either, so
this kit is a workload of its own.

The base image's `CMD` carries that flag, so the dockerfile sets
`ENTRYPOINT ["env", "-u", "TZ", "claude"]` and an empty `CMD`. The mode is then
`permissions.defaultMode` from `claude-settings.json`, laid out by an install
hook, which finishes before the first session; a startup hook would be too late,
because the mode is read once at session start (deny rules and hooks, by
contrast, are re-read live).

## Time zone

Sandboxes run in UTC, whatever the host's zone. sbx passes the host's `TZ` into
the sandbox as runtime environment, which outranks the image's `ENV`, so the
variable is removed where processes start instead: the entrypoint launches
claude through `env -u TZ` (the agent and everything it spawns), and
`bashrc-extra.sh` unsets it in interactive shells. With `TZ` gone, the image's
`/etc/localtime` (UTC) applies.

## Python venvs

A venv cannot live in the workspace at all. The workspace is a virtiofs
passthrough of a host folder and it refuses to create symlinks (EPERM), while
every venv needs them — uv symlinks the interpreter
([uv#2103](https://github.com/astral-sh/uv/issues/2103)), and even
`python -m venv --copies` still creates `lib64 -> lib`.

So `bin/uv` is a wrapper that points `UV_PROJECT_ENVIRONMENT` at
`~/.venvs/<repo>-<hash>` for whichever project uv would use. A wrapper, because
uv reads that path only from the environment and it differs per repo, and
because it has to work in Claude's non-interactive Bash tool too. A mount onto
`<repo>/.venv` does not survive: renaming anything in an ancestor directory
detaches it.

- **There is no `./.venv` in the repo**: use `uv run`. A Windows-side `.venv`
  is never touched.
- Your own `UV_PROJECT_ENVIRONMENT` wins; `SBX_VENV_DIR` moves the venvs.
- `uv venv` outside a project creates `./.venv`; give it a path instead.
- A recreate wipes `~/.venvs`; `uv sync` rebuilds.

## Notes

- `init-config.py` runs once per sandbox (marker
  `~/.claude/.sbx-config-initialized`), so config edited inside survives a
  restart. It deletes the ~7k-token `CLAUDE.md` sbx drops into the workspace's
  parent directory, and pre-answers the "make auto mode your default?" dialog.
- `CLAUDE_CODE_RESUME_THRESHOLD_MINUTES` is set very high to silence `/resume`'s
  offer to `/compact` an old, large session.
