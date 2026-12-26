# mcp_gateway

An MCP gateway with an approval gate. Agents in sandboxes reach their MCP
servers only through it; every tool call is confirmed here, on the host,
before it reaches the outside world.

## Why not Claude Code's own permissions

They run inside the VM the agent controls: an injected script can talk to an
MCP server directly. This gate sits outside the VM and holds the upstream
credentials:

```
agent ──▶ host.docker.internal:57920 ──▶ this daemon ──▶ MCP servers
 (VM)        (sandbox proxy)               (host)
```

No upstream credential enters a sandbox, so a call that skips the daemon has
nothing to authenticate with.

## Shape

Two processes, one socket between them:

```
           MCP (HTTP)                    control socket (ws)
agents ──────────────▶ daemon ◀───────────────────────────── cli
                         │                                   (or anything
                    decisions.json                            else that
                    audit.jsonl                               speaks JSON)
```

The daemon is a [FastMCP](https://gofastmcp.com) server that mounts each
upstream under its name (`linear_ListTeams`) and holds each `tools/call` until
it is answered. The daemon owns the decision; a client only displays it:

- A held call survives the console closing; reattach and it is shown again.
- Several consoles may attach; the first answer wins and the others drop the
  prompt.
- With no console the call waits up to `timeout`, then counts as refused. The
  agent gets a progress notification every 60 s meanwhile, since Claude Code
  abandons a call after 300 s of silence.

## How a sandbox is identified

By a bearer token issued for it:

```
uv run -m daemon issue project1
```

prints a token and stores only its hash. Issuing again replaces it; no
restart needed.

The sandbox must also be in `policy.json`, which lists its servers. An unknown
token or unlisted sandbox gets HTTP 401. A sandbox sees only its servers' tools,
and a call to any other is refused without asking.

A refusal is a tool result with `isError: true` whose text says why (denied,
not answered in time, not available to this sandbox, unknown tool), since each
calls for something different next.

Decisions are keyed by **(sandbox, server, tool)**: `get_issue` exists in both
Linear and GitHub, and an answer about one must not cover the other.

## Setup

**1. Copy the examples:**

```
mkdir data
cp examples/config.json examples/policy.json examples/upstream_tokens.json data/
```

`config.json` names the upstream servers and how each authenticates
(`"auth"`):

- `oauth` — log in once on the host; the daemon refreshes the tokens itself:
  ```
  uv run -m daemon login linear
  ```
  Run it where the browser is. It works for servers that list tools without a
  token, too (Greptile). The running daemon picks a new login up; a server
  without one is refused, and `daemon.log` names the command. Several servers
  may share a URL (two PostHog projects): each logs in separately.
- `token` — a bearer token from `upstream_tokens.json`, keyed by server name.
  For GitHub, a fine-grained personal access token scopes better than an OAuth
  app can.
- `none`.

A server name is lowercase letters, digits and `-`; the first `_` ends it.

**2. Issue a token per sandbox** and list the sandbox in `policy.json`:

```json
{"sandboxes": {"project1": {"servers": ["linear", "github"]}}}
```

**3. Create the sandbox with it.** The `claude-custom` kit registers the
gateway and allows its port (see the repository README):

```powershell
sbx run ./claude-custom --name project1 --kit-arg mcp_token=<token>
```

By hand, inside a sandbox whose network policy allows `localhost:57920`:

```
claude mcp add mcp-gateway http://host.docker.internal:57920/mcp \
  --transport http --scope user --header "Authorization: Bearer <token>"
```

## Running

```
uv run -m daemon        # the gate, in the foreground
uv run -m cli           # the console, in another window
```

Python 3.14, pinned in `.python-version`; uv fetches it if the host does not
have it.

In the background:

```
uv run -m daemon start    # return once it answers
uv run -m daemon status
uv run -m daemon stop
```

A held call looks like this:

```
  sandbox : project1
  server  : linear
  tool    : CreateIssue
  args    : {"team": "Development", "title": "..."}
  [y] once  [a] always  [n] deny >
```

`a` is remembered in `decisions.json`. Tools in `always_ask` (`bash`,
`run_shell`: one name, unbounded behaviour) are offered only `y`/`n`.

## Files

All of these live in `data/`, which is gitignored whole:

| file | written by | what it is |
| -- | -- | -- |
| `config.json` | you | ports, upstream servers, upstream proxy |
| `policy.json` | you | sandboxes and their servers, always_ask, timeout |
| `upstream_tokens.json` | you | a bearer token per `"auth": "token"` server |
| `upstream_proxy_auth.txt` | you, optional | `user:password` for the upstream proxy |
| `oauth/<server>/` | `login`, the daemon | that server's OAuth client registration and tokens |
| `sandbox_tokens.json` | `issue` | hashes of the sandbox tokens |
| `decisions.json` | the daemon | remembered "always" answers |
| `secret.txt` | the daemon | control-socket token, generated on first run |
| `audit.jsonl` | the daemon | every call held and every decision taken |
| `daemon.pid` | the daemon | whom `stop` stops |
| `daemon.log` | the daemon | its output when started with `start` |

`policy.json` and `sandbox_tokens.json` are re-read on change. A policy that
does not parse leaves the last good one in force; a token file that does not
parse refuses everyone. The other files you write need a restart.
`config.json` and `policy.json` reject unknown keys.

## Going out through a proxy

If the host has to reach the internet through an HTTP proxy, name it in
`config.json`:

```json
{"upstream_proxy": "http://proxy.corp:3128"}
```

All upstream traffic, OAuth included, then goes through it. Credentials go in
`upstream_proxy_auth.txt` (`user:password`), never in the URL. Without it,
`HTTPS_PROXY`/`NO_PROXY` and the Windows proxy settings apply.

Certificates are verified against the OS trust store (`SSL_CERT_FILE` replaces
it), always.

## Protocol versions

The daemon speaks each upstream's newest MCP revision and logs which. On
2026-07-28, `x-mcp-header` arguments also go as `Mcp-Param-*` headers, which
GitHub requires. The agent's own headers are never forwarded.

## The control socket

`ws://127.0.0.1:57921`, one JSON message per frame, authenticated with
`Authorization: Bearer <secret.txt>`. The nine message types are in
`protocol/__init__.py`. The daemon sends `hello` (with everything held),
`request`, `resolved`, `decisions`, `event`, `error`; a client sends `decide`,
`list_decisions`, `forget`. That is all another client needs to speak.

## What is and is not gated

Only `tools/call` is held; everything else passes through. There is no
allowlist: an unknown tool is asked about. A call the agent abandons while held
is never forwarded, since the agent believes it failed.

## Limits

- **Remote (HTTP) MCP servers only.** A local stdio server is not reachable
  through the gateway; give those a read-only credential instead.
- **Resources and prompts are neither filtered nor held**: a sandbox can read
  every upstream's resources.
- **One upstream identity per server**, shared by all sandboxes. Two accounts
  means two servers.
- **A sandbox token is readable inside its sandbox.** It grants nothing the
  policy and the console do not.

## Tests

```
uv run pytest
```

The end-to-end tests are not mocked: real HTTPS upstreams behind a throwaway
CA, the real daemon, a real MCP client and approval socket.
