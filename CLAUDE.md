# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Personal config for running Claude Code inside a [Docker Sandbox](https://docs.docker.com/ai/sandboxes/) (sbx) microVM. Two independent halves that never import each other:

| | runs | built/started by |
| -- | -- | -- |
| `claude-custom/` (a v3 kit) | **inside** the sandbox VM | `sbx run ./claude-custom` |
| `mcp_gateway/` | on the **host**, in front of `sandboxd` | `uv run -m daemon` |

`README.md` (image, wrappers, backups) and `mcp_gateway/README.md` (the gate) are the design record — they carry the reasoning for nearly every decision below, as do the module docstrings. Both are worth reading before changing behaviour, and worth updating when you do.

## Commands

Everything Python goes through `uv run` (see the global CLAUDE.md); there is no `./.venv` in the repo — the wrapper puts it under `~/.venvs`. A `mcp_gateway/.venv` with `Scripts/*.exe` may exist: that is the *host's* Windows venv on the bind-mount, not yours. Ignore it.

```bash
# mcp_gateway (cwd: mcp_gateway/)
uv run pytest                                  # 38 tests, ~15s
uv run pytest tests/test_gate.py -q            # one file
uv run pytest tests/test_e2e.py::test_a_json_rpc_batch_is_refused -q   # one test
uv run -m daemon [-v] [-d|--stop|--status]     # the gate
uv run -m cli                                  # the approval console

# kit (cwd: claude-custom/) — validates the descriptor, then builds the image
docker buildx build . -f claude-custom.yaml --output type=cacheonly
```

Every `sbx …` command needs the `sbx` CLI, which exists only on the host — you cannot run them from inside the sandbox. Ask the user. The buildx check does run here, but this sandbox's network allowlist applies to the build: a step that downloads from an unlisted host fails (or, for `curl | sh`, silently does nothing) where a host build would not.

The e2e tests are not mocked: they issue a throwaway CA, run a real HTTPS server, start the real daemon and drive it through the real proxy. They need no network beyond loopback, so they do run in the sandbox.

## mcp_gateway architecture

An approval gate for MCP `tools/call`, sitting on the host outside the VM: `agent (VM) → sbx gateway → sandboxd → this daemon → MCP server`. Layering, strictly one-way:

- `protocol/` — the wire vocabulary (`StrEnum`s + constructor functions), imported by both ends so the daemon and any client cannot drift. Nine message types, nothing else.
- `daemon/addon.py` — the *only* module that touches mitmproxy or HTTP. Parses bodies, strips the sandbox marker, attaches tokens, writes refusals.
- `daemon/gate.py` — the holding pen: pending calls as futures, keyed by id. Knows nothing about mitmproxy or websockets, which is what lets a client drop mid-prompt without losing the call.
- `daemon/control.py` — websocket server, auth, broadcast. Owns no state about pending calls.
- `daemon/config.py` — all file I/O (`Config`, `PolicyFile`, `DecisionStore`, secret/token readers).
- `daemon/detach.py` — background run. Not a POSIX double-fork (Windows); liveness is always the control port answering, never the pidfile.

mitmproxy is used as a library, not as a `mitmdump` subprocess.

### Invariants worth not breaking

- **A refused call is HTTP 200 with `isError: true`.** sbx reads any 4xx from a backend as "not authorized" and parks the whole server until it is kicked by hand. Only a body that could not be parsed far enough to name a tool gets a JSON-RPC `error` object (still inside a 200).
- **Sandbox identity is the `X-Sbx-Sandbox` header**, registered per server with `sbx mcp add … --header 'X-Sbx-Sandbox: project1'`; sbx forwards it verbatim and validates nothing, and the daemon takes it off before the request goes upstream. Nothing sbx sends of its own says which sandbox called. It cannot be a URL marker: sbx checks the registered URL against the `resource` a server publishes in its RFC 9728 metadata, so a suffix, query, port or host of one's own fails registration against an OAuth server. A value absent from `policy.json` means the call is unattributable: the `tools/call` is refused, everything else is forwarded.
- **Nothing forces MCP traffic through the gate.** The registered URL is real, so a call that skips the proxy succeeds ungated and unnoticed. The route is held by two sbx settings (`proxy.daemon`, `mcp.forceLocalGateway`), not by anything in this code; only hosts whose credential lives in `tokens.json` fail closed on their own. Weighed and accepted — see README §Limits before trading it away again.
- **Decisions are keyed by `(sandbox, host, tool)`.** The host is in the key because tool names collide across MCP servers (`get_issue` exists in both Linear and GitHub).
- **Only `tools/call` is gated.** `initialize`, `tools/list`, notifications and OAuth pass through, reported as `passthrough` events.
- **Requests are buffered and parsed; responses never are.** MCP answers over `text/event-stream` and may hold a stream open forever — `responseheaders` sets `flow.response.stream = True`. Bodies over `MAX_BODY` (1 MB) are refused rather than waved through, and a JSON array (a JSON-RPC batch) is refused rather than forwarded.
- **`policy.json` is hot-reloaded; `config.json`, `tokens.json` and `upstream-proxy-auth.txt` are read once.** The split is by whether a setting can change under a running process — ports are bound at startup, a credential re-read is one more moment it is on disk. A policy edit that does not parse leaves the last good policy in force. `watch_policy` polls as well as traffic, because `allow_hosts` is consulted when a connection opens, so a newly added host would otherwise never produce a call to trigger the re-read.
- **Never fail open.** An unreadable `decisions.json` means "ask about everything"; upstream TLS verification is never disabled.

`data/` is gitignored whole; `examples/` holds the copies to seed it from. Editing `examples/policy.json` or `examples/config.json` does not affect a running gate — the user's `data/` is what is read.

## claude-custom/ invariants

`claude-custom/` is a Docker Sandbox kit in the v3 format: `claude-custom.yaml` is the descriptor, `claude-custom.dockerfile` (paired with it by file stem) builds the image, and the directory is the build context. The authoritative grammar is Docker's `sandbox-kit-spec` repository (`docs/spec/SPEC-v3.md`, one page per capability under `docs/spec/capabilities/`, the migrated built-in kit in `examples/claude/`).

- **`bin/uv` is a PATH wrapper that shadows the real binary.** `/opt/sbx/bin` is first in `PATH` (set via `ENV` in the dockerfile so Claude's non-interactive Bash tool sees it too). `shim-lib.sh:resolve_real` finds the real binary by walking `PATH` and skipping anything that resolves to the wrapper itself — so a wrapper must never be renamed apart from the binary it stands in for.
  - `bin/uv` derives `UV_PROJECT_ENVIRONMENT=~/.venvs/<repo>-<hash>` per invocation, because a venv cannot live on the virtiofs workspace (symlinks are EPERM) and uv reads that path only from the environment. It finds the project the way uv does — from `--directory`/`UV_WORKING_DIR` and `--project`, not just `$PWD` — since a project it misses gets `<project>/.venv`, which on the bind-mount is the host's Windows venv.
- **Dockerfile layer order is deliberate**: `COPY bin/ scripts/` comes after the apt, uv and claude installs so editing a script does not invalidate them. `--chmod` on the COPY is what sets modes — a Windows bind-mount reports 0777, and there is no separate chmod step to keep in sync.
- **The launch command is the image's `ENTRYPOINT` + `CMD`, and `CMD []` is load-bearing.** The base image's `CMD` is `claude --dangerously-skip-permissions`; drop the empty `CMD` and the flag comes back. The `env -u TZ` in front of `claude` keeps the sandbox on UTC: sbx passes the host's `TZ` as runtime env, which outranks image `ENV` (shells get the same from `bashrc-extra.sh`). Check with `docker image inspect … --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}'` on a `--load`ed build.
- **The kit is its own workload, not sbx's built-in `claude` kit.** That kit launches with `--dangerously-skip-permissions` and its install hook seeds `"defaultMode": "bypassPermissions"`; a mixin can only add to a workload. So this kit carries copies of the built-in's network allows, credential block and MCP-gateway registration; when sbx changes those, nothing propagates here by itself. `init-config.py` seeds the onboarding/trust flags in `~/.claude.json` the built-in's install hook would.
- **The Claude Code release is pinned by the `version` kit arg** (`buildArg: CLAUDE_VERSION`), and the dockerfile fails the build unless `claude --version` reports it — that is what keeps `provides: claude@<version>` true. sbx rebuilds a source kit only when its files or args change, so a build step that fetches "latest" would run once and stick.
  - **Permission mode is resolved once at session start; deny rules and hooks are re-read as `settings.json` changes.** So the seed has to be beaten before the first read, not corrected after it — a session in the wrong mode still enforces `Read(**/.env)`.
- **`init-config.py` is idempotent** via `~/.claude/.sbx-config-initialized`, so config edited inside the sandbox survives a restart. Three steps run *before* that marker check — removing sbx's generated `CLAUDE.md`, seeding `~/.claude.json` (onboarding, trust, auto-mode nudge) and appending `gitignore-global` to git's global excludes — because none of them is config the user might have edited and all are idempotent. The excludes go to the file `core.excludesFile` names: sbx writes the sandbox's `~/.gitconfig` itself, setting that key to its own `~/.gitignore_global` (`.sbx`), and with the key set git never reads `~/.config/git/ignore` (the previous lay-out there never took effect). It deep-merges `claude-settings.json` over the existing `settings.json` (backing the old one up as `.pre-sbx`) and deletes the `CLAUDE.md` sbx generates in the workspace's parent directory — unconditionally: that directory is ephemeral inside the VM, only the workspace is mounted, so nothing else can be there (an earlier signature check silently stopped matching when sbx reworded the file). A kit `agent-context` capability would be written to that same file, so the kit declares none.
  - **`${SANDBOX_NAME}` in `CLAUDE.md` is the one placeholder** — substituted at lay-out time from `$SANDBOX_NAME` (else the hostname), so the agent can offer `sbx policy allow network --sandbox <name> …` without looking the name up. Everything else is copied byte for byte.
- **`bin/git-context` is a `UserPromptSubmit` hook, not a command anyone runs.** Its stdout is appended to every prompt (`<git-state>`: `git status --short --branch` + last five commits), which is what keeps the agent's picture of the repo current while the user commits in a parallel tab. It must exit 0 no matter what — a failing `UserPromptSubmit` hook blocks the prompt — so "not a repo", "no jq" and an over-long status all degrade to printing less.
- **The kit runs `init-config.py` twice; the `install` hook is the one that matters.** Install hooks finish during create, before the first session reads its config; startup hooks run alongside the agent (measured 1.5 s after it had started). The startup entry stays for restarts and for the steps ahead of the idempotence marker (the generated `CLAUDE.md` only exists by then). Install hooks default to root and startup hooks to uid 1000 — hence the explicit `user: "1000"` on install.
- **Hook environments are deny-by-default.** A hook sees only the variables in its `env:` list plus a baseline (`PATH`, `HOME`, `HOSTNAME`, `TERM`, `PWD`, …); an unlisted one is silently absent, not an error. `init-config.py` needs `WORKSPACE_DIR` and `SANDBOX_NAME`, the MCP hook `MCP_GATEWAY_URL` and `MCP_SENTINEL_TOKEN_NAME`. Changing what a hook reads means changing its `env:`.
- **`${{ … }}` placeholders are found by scanning the descriptor's raw text, comments included.** One in a comment that names an undeclared arg fails validation; describe args by name in prose.
- **The `mcp` kit argument only hides the gateway from the agent.** `${{ kit.args.mcp }}` is substituted textually into the descriptor, so the install step can gate itself on it (`--kit-arg mcp=on` at create time, per sandbox; the default is `off`). What it cannot do is remove the gateway: sbx provisions one for every sandbox and injects `MCP_GATEWAY_URL` with no flag or setting to opt out (`--static-mcp` needs a registered server and only suppresses `mcp-find`/`mcp-add`/`mcp-config-set`), and `mcp-gateway.docker.internal` is routed by the proxy outside policy evaluation, so a network `deny` does not touch it — verified by curl from inside with the deny in place.
- **Validate with the buildx `cacheonly` build, not `sbx kit validate`** — the latter does not accept a v3 source kit. Decoding is strict: an unknown key anywhere fails. A descriptor that fails errors out of `sbx run`; the tempting workaround, launching plain `claude` instead, gives a sandbox that looks normal until you notice `/var/log/sbx-kit-startup.log` has no `[sbx-init]` line and `~/.claude/.sbx-config-initialized` is missing. Inside a sandbox the descriptor as built is at `/usr/share/sandbox/kit/claude-custom/kit.yaml`.
- **The kit is captured at creation.** It is the workload kit, not a mixin (`sbx run ./claude-custom`, never `--kit ./claude-custom`), so an edit reaches only a newly created sandbox. v3 sandboxes cannot mix in v1/v2 kits.
- **The directory name is the kit's identity** (the `/usr/share/sandbox/kit/<name>/` path, the `--kit-arg <name>.<arg>` prefix, volume reattachment). Renaming it makes a different kit.
- **`claude-backup` carries state, never image-managed config.** The paths `init-config.py` writes (`settings.json`, `CLAUDE.md`, `statusline-command.sh`, the marker) are excluded on both the backup and the restore side (`claude-backup-lib.sh`, keep in sync with `init-config.py`), so a restore into a fresh sandbox cannot undo the config the image just laid out. A config change made inside a sandbox is therefore lost on recreate by design — it belongs in `claude-custom/scripts/`.
- **Personal, gitignored, must stay absent from commits**: `claude-custom/scripts/CLAUDE.md`, `claude-custom/scripts/claude-settings.json`, `mcp_gateway/data/`. They are in the kit's build context on purpose (the image bakes them in), so never publish the kit image. Each has an `.example` (or `examples/`) counterpart that *is* tracked; when you change what a config key means, update the example.
