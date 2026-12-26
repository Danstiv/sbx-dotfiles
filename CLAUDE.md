# CLAUDE.md

Personal config for running Claude Code inside a [Docker Sandbox](https://docs.docker.com/ai/sandboxes/) (sbx) microVM. Two independent halves that never import each other:

| | runs | built/started by |
| -- | -- | -- |
| `claude-custom/` (a v3 kit) | **inside** the sandbox VM | `sbx run ./claude-custom` |
| `mcp_gateway/` | on the **host**, between the sandboxes and their MCP servers | `uv run -m daemon` |

`README.md` and `mcp_gateway/README.md` carry the reasoning behind the rules below. Read the relevant section before changing behaviour, and update it when you do.

## Commands

```bash
# mcp_gateway (cwd: mcp_gateway/)
uv run pytest                                  # 50 tests, ~15s
uv run -m daemon [-v] [run|start|stop|status]  # the gate (run is the default)
uv run -m daemon issue <sandbox>               # mint a sandbox token
uv run -m daemon login <server>                # OAuth login, opens a browser (host only)
uv run -m cli                                  # the approval console

# kit (cwd: claude-custom/): validates the descriptor, then builds the image
docker buildx build . -f claude-custom.yaml --output type=cacheonly
```

- There is no `./.venv`: the uv wrapper puts it under `~/.venvs`. A `mcp_gateway/.venv` with `Scripts/*.exe` is the host's Windows venv; ignore it.
- `sbx` exists only on the host; ask the user to run `sbx …` commands.
- The buildx check runs here, but under this sandbox's network allowlist: a step downloading from an unlisted host fails, or for `curl | sh` silently does nothing.
- The e2e tests are real (throwaway CA, HTTPS upstreams, the real daemon and socket) and need only loopback.

## mcp_gateway

`agent (VM) → host.docker.internal:57920 → daemon → MCP servers`. Each upstream is a FastMCP `create_proxy` mounted with `namespace=<server>`, so tools appear as `<server>_<tool>`. Modules, layered one way:

- `protocol/`: the control socket's vocabulary, shared by both ends.
- `daemon/server.py`: `SandboxVerifier`, `GateMiddleware` (filters `tools/list`, holds `tools/call`), `build_gateway`.
- `daemon/upstream.py`: everything leaving the host: httpx2 factory, transports, `StoredOAuth`, `LoginOAuth`, `UpstreamClient`.
- `daemon/gate.py`: pending calls as futures. Knows nothing of MCP or websockets.
- `daemon/control.py`: websocket server; owns no pending-call state.
- `daemon/config.py`: all file I/O; `Config`/`Policy` are pydantic with `extra="forbid"`.
- `daemon/detach.py`: background run; liveness is the control port answering, never the pidfile.

Don't break:

- A sandbox is its bearer token (only the sha256 is stored). Incoming headers are never forwarded upstream.
- Upstream credentials stay on the host. `StoredOAuth` never opens a browser and picks up a new `login` without a restart. OAuth storage is per server name (`data/oauth/<server>/`), since servers may share a URL. `LoginOAuth` forces the browser flow for servers that list tools anonymously.
- A refusal is `isError: true` whose text says which refusal it is; the agent acts on the difference.
- Decisions are keyed by `(sandbox, server, tool)`. Server names have no `_`: the first `_` splits `<server>_<tool>`.
- Only `tools/call` is held. A held call sends progress every 60 s. A call the agent abandons is never forwarded.
- Upstreams use `mode="auto"`: GitHub refuses calls without the `Mcp-Param-*` headers only the newest protocol sends.
- `policy.json` and `sandbox_tokens.json` are hot-reloaded. A bad policy keeps the last good one; a bad token file refuses everyone. The other files are read at startup.
- The pidfile is written only after the control port is bound.
- Never fail open: unreadable decisions mean "ask everything"; TLS verification is never disabled.

`data/` is gitignored and is what the gate reads; `examples/` only seeds it.

## claude-custom

A v3 kit: `claude-custom.yaml` (descriptor) plus `claude-custom.dockerfile` (paired by file stem), with the directory as the build context. The grammar is Docker's `sandbox-kit-spec` repo (`docs/spec/SPEC-v3.md`, `examples/claude/`).

Don't break:

- **`bin/uv` shadows the real binary** via `/opt/sbx/bin` first in `PATH`. `resolve_real` skips anything resolving to the wrapper, so a wrapper keeps the binary's name. It must find the project as uv does (`--directory`, `UV_WORKING_DIR`, `--project`), or uv falls back to the host's `.venv` (README §Python venvs).
- **Dockerfile order:** `COPY bin/ scripts/` comes after the installs. `--chmod` on the COPY sets the modes, because the bind-mount reports 0777.
- **`CMD []` is load-bearing:** without it the base image's `--dangerously-skip-permissions` comes back. `env -u TZ` keeps the sandbox on UTC (README §Permission mode, §Time zone).
- **The kit is its own workload, not a mixin on sbx's `claude`**, so the built-in kit's network allows and credential block are copies, updated by hand.
- **The `version` kit arg pins Claude Code**, and the build fails on a mismatch. A step fetching "latest" would stick, since sbx rebuilds only when files or args change.
- **`init-config.py` runs as an install hook** (as uid 1000, before the first session reads its config) and again at startup. It is idempotent via `~/.claude/.sbx-config-initialized`. Three steps run before the marker check: deleting sbx's generated `CLAUDE.md`, seeding `~/.claude.json`, and appending to the file `core.excludesFile` names. The kit declares no `agent-context`, because it would land in the deleted file. `${SANDBOX_NAME}` is the only placeholder in the laid-out `CLAUDE.md`.
- **`bin/git-context` (a `UserPromptSubmit` hook) must exit 0 whatever happens**, because a failing hook blocks the prompt.
- **Hook environments are deny-by-default:** a variable missing from `env:` is silently absent.
- **`${{ … }}` is found in the raw text, comments included.** Name args in prose.
- **MCP:** the kit args `mcp_token` (empty means nothing is registered) and `mcp_port` (must match `listen` in `mcp_gateway/data/config.json`). Arg keys allow no hyphens. Create-phase args are strictly validated only at `sbx run`.
- **Validate with the buildx `cacheonly` build**, not `sbx kit validate`. Unknown keys fail. If `/var/log/sbx-kit-startup.log` has no `[sbx-init]` line, the kit did not run.
- **The kit is captured at creation**, and its directory name is its identity. Edits reach only new sandboxes.
- **`claude-backup` carries state, never image-managed config.** The excluded paths in `claude-backup-lib.sh` must match what `init-config.py` writes.
- **Personal and gitignored, never commit:** `claude-custom/scripts/CLAUDE.md`, `claude-custom/scripts/claude-settings.json`, `mcp_gateway/data/`. They are baked into the image, so never publish it. Keep their `.example`/`examples/` counterparts in sync.
