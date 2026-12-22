# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

Personal config for running Claude Code inside a [Docker Sandbox](https://docs.docker.com/ai/sandboxes/) (sbx) microVM. Two independent halves that never import each other:

| | runs | built/started by |
| -- | -- | -- |
| `claude-custom/` (a v3 kit) | **inside** the sandbox VM | `sbx run ./claude-custom` |
| `mcp_gateway/` | on the **host**, between the sandboxes and their MCP servers | `uv run -m daemon` |

`README.md` (image, wrappers, backups) and `mcp_gateway/README.md` (the gate) are the design record — they carry the reasoning for nearly every decision below, as do the module docstrings. Both are worth reading before changing behaviour, and worth updating when you do.

## Commands

Everything Python goes through `uv run` (see the global CLAUDE.md); there is no `./.venv` in the repo — the wrapper puts it under `~/.venvs`. A `mcp_gateway/.venv` with `Scripts/*.exe` may exist: that is the *host's* Windows venv on the bind-mount, not yours. Ignore it.

```bash
# mcp_gateway (cwd: mcp_gateway/)
uv run pytest                                  # 50 tests, ~15s
uv run pytest tests/test_gate.py -q            # one file
uv run pytest tests/test_e2e.py::test_an_allowed_call_reaches_upstream -q   # one test
uv run -m daemon [-v] [run|start|stop|status]  # the gate (run is the default)
uv run -m daemon issue <sandbox>               # mint a sandbox token
uv run -m daemon login <server>                # OAuth login, opens a browser
uv run -m cli                                  # the approval console

# kit (cwd: claude-custom/) — validates the descriptor, then builds the image
docker buildx build . -f claude-custom.yaml --output type=cacheonly
```

Every `sbx …` command needs the `sbx` CLI, which exists only on the host — you cannot run them from inside the sandbox. Ask the user. The buildx check does run here, but this sandbox's network allowlist applies to the build: a step that downloads from an unlisted host fails (or, for `curl | sh`, silently does nothing) where a host build would not.

The e2e tests are not mocked: they issue a throwaway CA, run real HTTPS MCP servers (one behind OAuth with 2 s tokens, one behind a bearer token), start the real daemon and drive it with a real MCP client and a real approval socket. They need no network beyond loopback, so they do run in the sandbox. `login` cannot run here — its browser and `localhost` callback belong on the host.

## mcp_gateway architecture

An MCP gateway with an approval gate, on the host outside the VM: `agent (VM) → host.docker.internal:57920 (sandbox proxy) → this daemon → MCP servers`. Built on FastMCP: each upstream in `config.json` is a `create_proxy` mounted with `namespace=<server>`, so tools reach the agent as `<server>_<tool>`. Layering, strictly one-way:

- `protocol/` — the wire vocabulary of the control socket (`StrEnum`s + constructor functions), imported by both ends so the daemon and any client cannot drift. Nine message types, nothing else.
- `daemon/server.py` — the MCP side: `SandboxVerifier` (bearer token → sandbox), `GateMiddleware` (filters `tools/list`, holds `tools/call`, sends the heartbeat, writes refusals), `build_gateway`.
- `daemon/upstream.py` — everything that leaves the host: the httpx2 client factory (upstream proxy), transports per auth mode, `StoredOAuth`, `UpstreamClient` (logs the protocol version), `login`.
- `daemon/gate.py` — the holding pen: pending calls as futures, keyed by id. Knows nothing about MCP, HTTP or websockets, which is what lets a client drop mid-prompt without losing the call.
- `daemon/control.py` — websocket server, auth, broadcast. Owns no state about pending calls.
- `daemon/config.py` — all file I/O. `Config`/`Policy` are pydantic models (`extra="forbid"`); `PolicyFile`, `SandboxTokens`, `DecisionStore`, `AuditLog`, secret/token readers.
- `daemon/detach.py` — background run. Not a POSIX double-fork (Windows); liveness is always the control port answering, never the pidfile.

### Invariants worth not breaking

- **A sandbox is its bearer token.** `issue` stores only the sha256; `SandboxVerifier` maps a token to a sandbox and refuses (401) one the policy does not list. The incoming headers are never forwarded upstream (`forward_incoming_headers=False`): the sandbox token is for this gate only.
- **Upstream credentials live only on the host** — OAuth tokens in `data/oauth/<server>/` (per server name, not URL: two servers may share a URL with different logins), PATs in `upstream_tokens.json`. That is what makes the gate non-optional: a call that skips it has nothing to authenticate with. `StoredOAuth` refreshes but never opens a browser; a missing login raises `LoginRequired` and the call is refused. `LoginOAuth` (used by `login`) answers the first tokenless request the server accepts with a synthetic 401, because the SDK only authorizes on a 401 and some servers (Greptile) list tools anonymously.
- **A refusal is a tool result with `isError: true`, and its text says why** — denied, timed out ("not a refusal, ask again"), not available to this sandbox, unknown tool. The agent acts on the difference.
- **Decisions are keyed by `(sandbox, server, tool)`.** The server is in the key because tool names collide across MCP servers (`get_issue` exists in both Linear and GitHub). Server names have no `_`, so the first `_` splits `<server>_<tool>` — the same rule FastMCP's namespace uses.
- **Only `tools/call` is held; `tools/list` is filtered per sandbox.** Everything else passes through as `passthrough` events. Resources and prompts are neither filtered nor held (README §Limits).
- **A held call sends a progress notification every 60 s** (`HEARTBEAT`), because Claude Code abandons a call after 300 s with neither result nor progress.
- **A call the agent abandons is never forwarded.** Cancellation inside `Gate.ask` denies it with source `cancelled`. An answer landing in the same loop tick as the cancel is "no longer pending", not a second `resolved`.
- **Upstream sessions use `mode="auto"`.** On the 2026-07-28 revision FastMCP mirrors `x-mcp-header` arguments into `Mcp-Param-*` headers, which GitHub refuses calls without. A bare `ProxyClient` defaults to the older handshake.
- **`policy.json` and `sandbox_tokens.json` are hot-reloaded; `config.json`, `upstream_tokens.json` and `upstream_proxy_auth.txt` are read once** — ports are bound and tokens are built into transports at startup. A policy edit that does not parse leaves the last good policy in force; a token file that does not parse refuses everyone (a revoked token must stay revoked).
- **The pidfile is written only after the control port is bound**, so a second copy that fails to bind cannot overwrite the running one's pid.
- **Never fail open.** An unreadable `decisions.json` means "ask about everything"; upstream TLS verification is never disabled (httpx2's default: OS trust store, `SSL_CERT_FILE` overrides).

`data/` is gitignored whole; `examples/` holds the copies to seed it from. Editing `examples/policy.json` or `examples/config.json` does not affect a running gate — the user's `data/` is what is read.

## claude-custom/ invariants

`claude-custom/` is a Docker Sandbox kit in the v3 format: `claude-custom.yaml` is the descriptor, `claude-custom.dockerfile` (paired with it by file stem) builds the image, and the directory is the build context. The authoritative grammar is Docker's `sandbox-kit-spec` repository (`docs/spec/SPEC-v3.md`, one page per capability under `docs/spec/capabilities/`, the migrated built-in kit in `examples/claude/`).

- **`bin/uv` is a PATH wrapper that shadows the real binary.** `/opt/sbx/bin` is first in `PATH` (set via `ENV` in the dockerfile so Claude's non-interactive Bash tool sees it too). `shim-lib.sh:resolve_real` finds the real binary by walking `PATH` and skipping anything that resolves to the wrapper itself — so a wrapper must never be renamed apart from the binary it stands in for.
  - `bin/uv` derives `UV_PROJECT_ENVIRONMENT=~/.venvs/<repo>-<hash>` per invocation, because a venv cannot live on the virtiofs workspace (symlinks are EPERM) and uv reads that path only from the environment. It finds the project the way uv does — from `--directory`/`UV_WORKING_DIR` and `--project`, not just `$PWD` — since a project it misses gets `<project>/.venv`, which on the bind-mount is the host's Windows venv.
- **Dockerfile layer order is deliberate**: `COPY bin/ scripts/` comes after the apt, uv and claude installs so editing a script does not invalidate them. `--chmod` on the COPY is what sets modes — a Windows bind-mount reports 0777, and there is no separate chmod step to keep in sync.
- **The launch command is the image's `ENTRYPOINT` + `CMD`, and `CMD []` is load-bearing.** The base image's `CMD` is `claude --dangerously-skip-permissions`; drop the empty `CMD` and the flag comes back. The `env -u TZ` in front of `claude` keeps the sandbox on UTC: sbx passes the host's `TZ` as runtime env, which outranks image `ENV` (shells get the same from `bashrc-extra.sh`). Check with `docker image inspect … --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}'` on a `--load`ed build.
- **The kit is its own workload, not sbx's built-in `claude` kit.** That kit launches with `--dangerously-skip-permissions` and its install hook seeds `"defaultMode": "bypassPermissions"`; a mixin can only add to a workload. So this kit carries copies of the built-in's network allows and credential block; when sbx changes those, nothing propagates here by itself. `init-config.py` seeds the onboarding/trust flags in `~/.claude.json` the built-in's install hook would.
- **The Claude Code release is pinned by the `version` kit arg** (`buildArg: CLAUDE_VERSION`), and the dockerfile fails the build unless `claude --version` reports it — that is what keeps `provides: claude@<version>` true. sbx rebuilds a source kit only when its files or args change, so a build step that fetches "latest" would run once and stick.
  - **Permission mode is resolved once at session start; deny rules and hooks are re-read as `settings.json` changes.** So the seed has to be beaten before the first read, not corrected after it — a session in the wrong mode still enforces `Read(**/.env)`.
- **`init-config.py` is idempotent** via `~/.claude/.sbx-config-initialized`, so config edited inside the sandbox survives a restart. Three steps run *before* that marker check — removing sbx's generated `CLAUDE.md`, seeding `~/.claude.json` (onboarding, trust, auto-mode nudge) and appending `gitignore-global` to git's global excludes — because none of them is config the user might have edited and all are idempotent. The excludes go to the file `core.excludesFile` names: sbx writes the sandbox's `~/.gitconfig` itself, setting that key to its own `~/.gitignore_global` (`.sbx`), and with the key set git never reads `~/.config/git/ignore` (the previous lay-out there never took effect). It deep-merges `claude-settings.json` over the existing `settings.json` (backing the old one up as `.pre-sbx`) and deletes the `CLAUDE.md` sbx generates in the workspace's parent directory — unconditionally: that directory is ephemeral inside the VM, only the workspace is mounted, so nothing else can be there (an earlier signature check silently stopped matching when sbx reworded the file). A kit `agent-context` capability would be written to that same file, so the kit declares none.
  - **`${SANDBOX_NAME}` in `CLAUDE.md` is the one placeholder** — substituted at lay-out time from `$SANDBOX_NAME` (else the hostname), so the agent can offer `sbx policy allow network --sandbox <name> …` without looking the name up. Everything else is copied byte for byte.
- **`bin/git-context` is a `UserPromptSubmit` hook, not a command anyone runs.** Its stdout is appended to every prompt (`<git-state>`: `git status --short --branch` + last five commits), which is what keeps the agent's picture of the repo current while the user commits in a parallel tab. It must exit 0 no matter what — a failing `UserPromptSubmit` hook blocks the prompt — so "not a repo", "no jq" and an over-long status all degrade to printing less.
- **The kit runs `init-config.py` twice; the `install` hook is the one that matters.** Install hooks finish during create, before the first session reads its config; startup hooks run alongside the agent (measured 1.5 s after it had started). The startup entry stays for restarts and for the steps ahead of the idempotence marker (the generated `CLAUDE.md` only exists by then). Install hooks default to root and startup hooks to uid 1000 — hence the explicit `user: "1000"` on install.
- **Hook environments are deny-by-default.** A hook sees only the variables in its `env:` list plus a baseline (`PATH`, `HOME`, `HOSTNAME`, `TERM`, `PWD`, …); an unlisted one is silently absent, not an error. `init-config.py` needs `WORKSPACE_DIR` and `SANDBOX_NAME`; the MCP hook reads nothing from the environment, its inputs are kit args. Changing what a hook reads means changing its `env:`.
- **`${{ … }}` placeholders are found by scanning the descriptor's raw text, comments included.** One in a comment that names an undeclared arg fails validation; describe args by name in prose.
- **MCP is `mcp_gateway/` on the host, wired in by two kit args.** `mcp_token` (from `uv run -m daemon issue <sandbox>`, default empty = nothing registered) and `mcp_port` (default `57920`, must match `listen` in `mcp_gateway/data/config.json`). The install hook runs `claude mcp add mcp-gateway http://host.docker.internal:<port>/mcp --header "Authorization: Bearer <token>"`; the network policy allows `localhost:<port>`, which is how the sandbox proxy names the host's loopback. Arg keys must match `[A-Za-z_][A-Za-z0-9_]*` (no hyphens), and create-phase args expand into capability configs too — buildx validates such entries leniently, the strict check happens at `sbx run`. sbx's own per-sandbox gateway (`MCP_GATEWAY_URL`) still exists and is left unregistered; `sbx run … --static-mcp none` empties it too (no servers, no `mcp-find`/`mcp-add`).
- **Validate with the buildx `cacheonly` build, not `sbx kit validate`** — the latter does not accept a v3 source kit. Decoding is strict: an unknown key anywhere fails. A descriptor that fails errors out of `sbx run`; the tempting workaround, launching plain `claude` instead, gives a sandbox that looks normal until you notice `/var/log/sbx-kit-startup.log` has no `[sbx-init]` line and `~/.claude/.sbx-config-initialized` is missing. Inside a sandbox the descriptor as built is at `/usr/share/sandbox/kit/claude-custom/kit.yaml`.
- **The kit is captured at creation.** It is the workload kit, not a mixin (`sbx run ./claude-custom`, never `--kit ./claude-custom`), so an edit reaches only a newly created sandbox. v3 sandboxes cannot mix in v1/v2 kits.
- **The directory name is the kit's identity** (the `/usr/share/sandbox/kit/<name>/` path, the `--kit-arg <name>.<arg>` prefix, volume reattachment). Renaming it makes a different kit.
- **`claude-backup` carries state, never image-managed config.** The paths `init-config.py` writes (`settings.json`, `CLAUDE.md`, `statusline-command.sh`, the marker) are excluded on both the backup and the restore side (`claude-backup-lib.sh`, keep in sync with `init-config.py`), so a restore into a fresh sandbox cannot undo the config the image just laid out. A config change made inside a sandbox is therefore lost on recreate by design — it belongs in `claude-custom/scripts/`.
- **Personal, gitignored, must stay absent from commits**: `claude-custom/scripts/CLAUDE.md`, `claude-custom/scripts/claude-settings.json`, `mcp_gateway/data/`. They are in the kit's build context on purpose (the image bakes them in), so never publish the kit image. Each has an `.example` (or `examples/`) counterpart that *is* tracked; when you change what a config key means, update the example.
