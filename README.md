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

The kit is its own workload rather than sbx's built-in `claude` kit (see
[Permission mode](#permission-mode)), so what that kit provides is copied
here from its spec: the Anthropic network allows and the credential block.
Those blocks are the one place this repo has to track
sbx releases by hand; Docker's `sandbox-kit-spec` repository carries the
built-in kit's v3 descriptor as `examples/claude/claude.yaml`.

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

The sandbox must also be listed in `mcp_gateway/data/policy.json`, which says
which servers it may use. The token is in the sandbox's `~/.claude.json` and
in its effective kit descriptor; it identifies the sandbox to the gateway and
grants nothing the policy and the approval console do not.

sbx still provisions its own MCP gateway for every sandbox and injects
`MCP_GATEWAY_URL`; the kit leaves it unregistered. To leave it empty as well —
no servers, and no `mcp-find`/`mcp-add` to attach one — create the sandbox
with `--static-mcp none` (local sandboxes only):

```powershell
sbx run ./claude-custom --name <sandbox> --kit-arg mcp_token=<token> --static-mcp none
```

## Notification sounds (optional, set up on the host)

There is no audio inside the VM, and the sandbox blocks raw UDP/TCP at the
network layer — the only way out is HTTP to the host. So the `Stop` and
`PermissionRequest` hooks in the settings just POST to a small player running on
the host. The prompt sound hangs on `PermissionRequest` because it fires the
moment the dialog appears; `Notification`/`permission_prompt` waits for about six
seconds without typing and never fires if you answer sooner.

Nothing for that is shipped here. If you want sounds, grab a release of
[http_player](https://github.com/25k1/http_player) (prebuilt for Windows and
Linux) and set it up yourself: put your `.wav` files in its `sounds/` folder,
start it, and arrange for it to run at logon however you prefer.

The port is opened by the kit (its `network-policy` capability), so no
`sbx policy allow` is needed — for sandboxes created from the kit; an existing
one needs the rule added by hand.

The hooks are just `play-sound stop` and `play-sound prompt` — that command
wraps the request and assumes http_player's defaults (port `57919`, sounds named
`stop.wav` and `prompt.wav`). See the script for the rest. The stop sound is
skipped while any of the hook input's `background_tasks` is still `running`: the
turn ended, but the session is not done and will wake up again when they finish.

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
`claude-settings.json` into `~/.claude/settings.json` on startup; if either file
is absent it simply skips that step (the build does not fail).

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

By default the archives go to `claude-backups/` in the current directory — which
is bind-mounted to the host, so they survive a recreate. Each run writes its own
timestamped file, so a backup never lands on an earlier one; an existing archive
is overwritten only when you name it explicitly. Old archives are kept until you
delete them.

Compression is zstd at level 10, overridable with `ZSTD_LEVEL`. On a ~120 MiB
`~/.claude` that is 17 MiB in under a second, against 30 MiB and 2.4 s for gzip;
levels above 10 buy tenths of a megabyte per extra second. `claude-restore`
sniffs the compression instead of the extension, so `.tar.gz` archives still
restore.

`claude-restore` extracts over `~` (merge: files from the archive overwrite,
everything else is left alone); for a clean restore run
`rm -rf ~/.claude && claude-restore <file>`. It names the archive with its size
and waits for `y` first, unless called with `-f`; without a tty the empty answer
aborts.

The archive is for state — sessions, memory, `.credentials.json`. Config that
`init-config.py` lays out from the image (`settings.json`, `CLAUDE.md`, the
status line, the init marker) stays out of it, and `claude-restore` skips those
paths even when an older archive carries them; otherwise a restore would put a
previous sandbox's config over the one this image just laid out. Config
changes belong in `claude-custom/scripts/`, not in a backup.

## Backing up Docker state

`/var/lib/docker` is its own ext4 volume rather than part of the image, so it
survives a stop/start on its own — but it belongs to the sandbox, and `sbx rm`
deletes it. That takes with it built images, the build cache and named volumes
(test databases, credentials typed in by hand).

```bash
docker-backup            # -> <workspace>/docker-data.tar.zst
docker-restore           # wipes /var/lib/docker, then restores
```

Both ask before destroying something: `docker-backup` when the destination
archive already exists (naming its current size), `docker-restore` always
(naming the size of the data root it is about to wipe). `-f` skips the question;
without a tty the empty answer aborts.

Both archives land in the workspace, i.e. inside the mounted repo, so
`init-config.py` appends `claude-backups/` and `docker-data.tar.zst` to
git's global excludes — the file `core.excludesFile` names, else
`~/.config/git/ignore`. sbx sets that key itself when it writes the sandbox's
`~/.gitconfig`, pointing at its own `~/.gitignore_global` (just `.sbx`), and
with the key set git never reads `~/.config/git/ignore`.

Both commands stop the daemon first and start it again afterwards (a data root copied
from under a live dockerd has inconsistent metadata), so running containers do
not survive. The archive keeps hardlinks and, importantly, the
`trusted.overlay.*` xattrs that mark opaque directories — without them files
deleted in an upper layer reappear. Restoring into a newer Docker is fine;
downgrading is not.

## Git state in every prompt

`git-context` is a `UserPromptSubmit` hook (`bin/git-context`, wired up in
`claude-settings.json`) that keeps Claude's picture of the repo current: every
prompt gets a `<git-state>` block with `git status --short --branch` and the
last five commits.

Outside a repo it prints nothing, and a status over 40 lines is truncated.

## Returning memory to the host

The VM does not give memory back to Windows on its own: whatever it has read
from disk stays in the page cache, and to the host that is memory in use. The
balloon device's free page reporting returns every free 2 MiB block within
about a second, so the job is to keep the cache small and the free memory
unfragmented. Memory held by processes (dockerd, containers, the agent) stays
either way.

The kit starts `cache-trim.sh` as root on every boot. Every 30 s it reclaims up
to 512 MiB of the coldest file cache above 1 GiB (through the root cgroup's
`memory.reclaim`, so hot files stay cached), then compacts. The thresholds are
the `CACHE_TRIM_*` variables at the top of the script.

To drop all of the cache at once:

```bash
free-mem
```

## Permission mode

sbx's built-in `claude` kit launches `claude --dangerously-skip-permissions`
and, during create, seeds `~/.claude/settings.json` with
`"defaultMode": "bypassPermissions"` plus the consent keys so nothing prompts.
A mixin can only add to a workload, never take its launch command or hooks
away, so this kit is a workload of its own.

sbx launches the agent from the image's `ENTRYPOINT` + `CMD`. The base image's
`CMD` is `claude --dangerously-skip-permissions`, so the dockerfile sets
`ENTRYPOINT ["env", "-u", "TZ", "claude"]` (see [Time zone](#time-zone)) and
an empty `CMD`. The mode is then whatever
`permissions.defaultMode` in `claude-settings.json` says, laid out by
`init-config.py` as an install hook — install hooks finish during create,
before the first session starts (startup hooks run alongside the agent, too
late for this). `/var/log/sbx-kit-startup.log` saying `marker present, leaving
config untouched` means the install pass did the work.

Note that the permission *mode* is resolved once at session start, while `deny`
rules and hooks are re-read from `settings.json` as it changes — so a session
can be in the wrong mode and still enforce `Read(**/.env)`.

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

So `bin/uv` is a wrapper: it walks up from the current directory to the nearest
`pyproject.toml` and points `UV_PROJECT_ENVIRONMENT` at
`~/.venvs/<repo>-<hash>`, on the VM's native filesystem. Nothing to set up —
`uv sync` in any repo just works, and each repo gets its own environment.
Set `UV_PROJECT_ENVIRONMENT` yourself and the wrapper stays out of the way;
`SBX_VENV_DIR` moves where the venvs are kept. An activated venv does not switch
it off: uv ignores `VIRTUAL_ENV` for project commands (short of `--active`) and
would fall back to `./.venv`.

`uv venv` outside a project (no `pyproject.toml` up the tree) ignores
`UV_PROJECT_ENVIRONMENT` and creates `./.venv` — pass it a path, e.g.
`uv venv ~/.venvs/scratch`.

The visible trade-off: **there is no `./.venv` in the repo** — use `uv run`. As a
side effect a Windows-side `.venv` in the same folder is never touched.

Why a wrapper rather than something simpler: uv takes this path only from the
environment variable (there is no `pyproject.toml` or `uv.toml` equivalent), and
one absolute value would be shared by every repo in the sandbox. Computing it per
invocation is also what makes it work in Claude's non-interactive Bash tool,
where a shell function or direnv would not fire.

Mounting a native directory onto `<repo>/.venv` was tried and does not work:
renaming any file in an ancestor directory invalidates the mountpoint's dentry
and the kernel detaches the mount (`d_invalidate` → `detach_mounts`), so a plain
`git restore` silently kills it, after which uv writes a broken half-venv into
the repo. Passthrough filesystems invalidate dentries because the host owns the
truth about names; on ext4 this never happens.

Recreating the sandbox wipes `~/.venvs` along with the rest of the writable
layer; `uv sync` rebuilds them.

## Notes

- `init-config.py` is idempotent (marker `~/.claude/.sbx-config-initialized`):
  config edits made inside the sandbox survive a restart.
- sbx drops its own `CLAUDE.md` into the workspace's parent directory on every
  start (Claude reads memory files from parent directories) — generic sandbox
  guidance, ~7k tokens in every session's context for little gain — and
  `init-config.py` deletes it. That directory is not mounted from the host, so
  nothing but sbx can put a file there. It is also why the kit declares no
  `agent-context`: sbx would write it to the same file.
- `init-config.py` also sets `hasSeenAutoDefaultNudge` in `~/.claude.json`, which
  suppresses the "Make auto mode your default permission mode?" dialog while
  leaving auto mode itself available. It runs ahead of the marker check, because
  that state is answered-dialog state, not config, and a fresh VM starts without
  it.
- `${SANDBOX_NAME}` in the personal `CLAUDE.md` is replaced with the sandbox's
  name (`$SANDBOX_NAME`, else the hostname) while the file is laid out. It is
  the only placeholder, and it exists so the agent can offer
  `sbx policy allow network --sandbox <name> <host>` ready to paste.
- `CLAUDE_CODE_RESUME_THRESHOLD_MINUTES` (settings `env`) is set absurdly high
  to silence the dialog `/resume` shows on an old, large session — the one
  offering to `/compact` before continuing. It fires when the session is older
  than 70 minutes *and* over ~100k tokens
  (`CLAUDE_CODE_RESUME_TOKEN_THRESHOLD`), so raising either threshold is enough.
- Env vars are set via `ENV` in the Dockerfile so Claude's non-interactive Bash
  tool sees them too.
- Kit `startup` hooks run on **every** sandbox start, not only at creation. The
  kit itself, however, is captured at creation: editing `claude-custom/` does
  not reach an existing sandbox.
- A kit hook sees only the environment variables listed in its `env:` (plus
  `PATH`, `HOME` and a few other baseline names). A variable a hook reads but
  does not list is silently absent.
