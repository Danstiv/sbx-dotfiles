# mcp_gateway

An MCP gateway with an approval gate. Agents in sandboxes reach their MCP
servers only through it; every tool call is confirmed here, on the host,
before it reaches the outside world.

## Why not Claude Code's own permissions

They are enforced inside the agent's process, in the same VM the agent
controls. A prompt injection that can write a file and run it can talk to an
MCP server directly and never pass through them. They are a guardrail against
mistakes, not a boundary against a compromised agent.

This gate sits outside the VM, and it holds the upstream credentials:

```
agent ──▶ host.docker.internal:57920 ──▶ this daemon ──▶ MCP servers
 (VM)        (sandbox proxy)               (host)
```

Linear's OAuth tokens and GitHub's personal access token never enter a
sandbox, so a call that does not go through the daemon has nothing to
authenticate with.

## Shape

Two processes, one socket between them:

```
           MCP (HTTP)                    control socket (ws)
agents ──────────────▶ daemon ◀───────────────────────────── cli
                         │                                   (or anything
                    decisions.json                            else that
                    audit.jsonl                               speaks JSON)
```

The daemon is a [FastMCP](https://gofastmcp.com) server. Each upstream in
`config.json` is mounted under its own name, so Linear's `ListTeams` is
`linear_ListTeams` to the agent; a middleware holds each `tools/call` until it
is answered.

The daemon holds the call and owns the decision. The client only displays it:

- **A held call outlives its audience.** Close the console mid-prompt, or lose
  the connection, and the call stays held. Reattach and it is handed back in
  the snapshot.
- **Several clients may attach at once.** Whoever answers first settles it; the
  others are told by a broadcast, so a second console drops the prompt rather
  than showing a stale one.
- **No client attached is not an error.** The call waits, up to `timeout`, and
  no answer counts as a refusal. While it waits the agent gets a progress
  notification every 60 s — Claude Code abandons a call after 300 s of
  silence.

## How a sandbox is identified

By a bearer token issued for it:

```
uv run -m daemon issue project1
```

prints a token and stores only its hash, in `sandbox_tokens.json`. Issuing
again replaces the old token. The file is re-read when it changes, so a new
sandbox needs no restart.

The sandbox's name also has to be in `policy.json`, which says which servers it
may use. A token the daemon does not know, or a sandbox the policy does not
list, gets HTTP 401 and an `unauthorized` event on the control socket. A
sandbox sees only its own servers' tools in `tools/list`, and a call to any
other server is refused without asking.

A refusal is a tool result with `isError: true`. Its text tells the agent which
of these happened, since each calls for something different next: the user
said no, the user did not answer in time, the tool is not available to this
sandbox, or the tool does not exist (or its server is unreachable).

Decisions are keyed by **(sandbox, server, tool)**. The server is part of the
key because tool names are not unique across MCP servers: `get_issue` exists in
both Linear and GitHub, and an answer about one must not apply to the other.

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
  It opens the browser and waits for the redirect to `localhost`, so run it
  where the browser is. It logs in even to a server that lists its tools
  without a token and wants one only for a call (Greptile does). A login done while the daemon runs is picked up without
  a restart. A server with no login is refused, and `daemon.log` names the
  command.
- `token` — a bearer token from `upstream_tokens.json`, keyed by server name.
  For GitHub, a fine-grained personal access token scopes better than an OAuth
  app can.
- `none`.

A server name is lowercase letters, digits and `-`: the first `_` in
`linear_ListTeams` is where the server name ends.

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

`a` records the answer in `decisions.json` and that combination stops asking.
Tools listed in `always_ask` are only ever offered `y`/`n`, because one name
there covers unbounded behaviour.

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

`policy.json` and `sandbox_tokens.json` are re-read when they change: edit the
policy and the next call obeys. A policy edit that does not parse leaves the
last good policy in force, with one line in the log; a token file that does
not parse refuses everyone, so a revoked token cannot come back through it.

`config.json`, `upstream_tokens.json` and `upstream_proxy_auth.txt` are read at
startup — ports are bound then, and each token is built into its server's
connection — so changing them takes a restart.

`config.json` and `policy.json` are checked strictly: a misspelt key is an
error, not a setting silently ignored.

## Going out through a proxy

If the host has to reach the internet through an HTTP proxy, name it in
`config.json`:

```json
{"upstream_proxy": "http://proxy.corp:3128"}
```

Every upstream request then goes through it — MCP traffic, OAuth discovery,
token refresh. If the proxy wants a login, put `user:password` in
`upstream_proxy_auth.txt`; it is sent as Basic auth. The URL itself refuses
credentials, so they never end up in the file that gets copied from
`examples/`. Without `upstream_proxy`, the usual `HTTPS_PROXY`/`NO_PROXY`
variables apply, and on Windows the system proxy settings.

Upstream certificates are verified against the OS trust store (`SSL_CERT_FILE`
replaces it); verification is never turned off.

## Protocol versions

The daemon speaks to each upstream in the newest MCP revision it supports and
logs which one, once per change. On the 2026-07-28 revision, arguments a tool
marks with `x-mcp-header` also travel as `Mcp-Param-*` request headers, and a
server refuses a call without them; FastMCP sends them. The headers the agent
sent are not forwarded — its `Authorization` is the sandbox token, issued for
this gate and nobody upstream.

## The control socket

`ws://127.0.0.1:57921`, JSON in both directions, one message per frame.
Authenticate with `Authorization: Bearer <contents of secret.txt>`. The message
shapes live in `protocol/__init__.py`, shared by both ends so they cannot
drift; the vocabulary is `StrEnum`, so every name there is also the literal
string on the wire.

The daemon sends `hello` (with the backlog of everything currently held),
`request`, `resolved` (carrying whether it was a client, a timeout, the agent
giving up, or an "always" given meanwhile), `decisions`, `event` and `error`.
A client sends `decide`, `list_decisions` and `forget`. Writing another client
— a tray icon, a phone notifier — means speaking those nine messages and
nothing else.

## What is and is not gated

Only `tools/call` is held. `initialize`, `tools/list`, notifications and the
rest pass through, reported on the control socket as `passthrough` events.

There is no allowlist to maintain: an unknown tool is asked about, and
`decisions.json` fills itself as you work.

A call the agent abandons while it is held — Claude Code gives up, the
connection drops — is never forwarded. Running it then would act behind the
agent's back while it believes the call failed.

## Limits

- **Remote (HTTP) MCP servers only.** A local stdio server is not reachable
  through the gateway; give those a read-only credential instead.
- **Resources and prompts are neither filtered nor held.** Only tools are
  per-sandbox. A sandbox can list and read every upstream's resources,
  including those of servers its policy does not give it.
- **One upstream identity per server.** Every sandbox's Linear calls go out
  as the one account `login` signed in; the policy and the approval are what
  tell sandboxes apart.
- **A sandbox token is readable inside its sandbox** — it is in `~/.claude.json`
  and in the kit's effective descriptor. It names the sandbox and grants
  nothing the policy and the approval console do not.

## Tests

```
uv run pytest
```

The end-to-end tests are not mocked: they issue a throwaway CA, run real
HTTPS MCP servers (one behind OAuth, one behind a bearer token), start the real
daemon, and drive it with a real MCP client and a real approval socket.
