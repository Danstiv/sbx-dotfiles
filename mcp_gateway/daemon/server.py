"""The MCP side of the gate: who is calling, what they may see, and the hold.

One FastMCP server fronts every upstream, each mounted under its own name, so
`linear`'s `save_issue` is `linear_save_issue` to the agent. A sandbox proves
who it is with its bearer token; the middleware holds each tools/call in the
Gate until somebody answers it.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware, MiddlewareContext

import protocol

from .config import Config, PolicyFile, SandboxTokens
from .gate import Gate
from .upstream import HttpClients, UpstreamClient, build_transport

logger = logging.getLogger(__name__)

# Claude Code aborts a tool call after 300 s with neither a result nor a
# progress notification, and a held call has neither, so one is sent this often.
HEARTBEAT = 60.0

# What the agent is told when a call does not go through. It acts on this, so
# it has to say which of these actually happened: a refusal and an unattended
# console call for very different things next.
REFUSAL = {
    protocol.Source.CLIENT: "Denied by the user: {tool}",
    protocol.Source.TIMEOUT: (
        "The user did not answer within the timeout, so {tool} was not run. "
        "This is not a refusal — ask again when the user is back at the gate."
    ),
}


class SandboxVerifier(TokenVerifier):
    """A bearer token names a sandbox; the sandbox has to be in the policy."""

    def __init__(
        self,
        tokens: SandboxTokens,
        policy_file: PolicyFile,
        publish: Callable[[dict[str, Any]], None],
    ) -> None:
        super().__init__()
        self._tokens = tokens
        self._policy_file = policy_file
        self._publish = publish

    async def verify_token(self, token: str) -> AccessToken | None:
        sandbox = self._tokens.find_sandbox(token)
        if sandbox is None:
            logger.warning("refused a request with an unknown token")
            self._publish(protocol.event(protocol.Event.UNAUTHORIZED, sandbox=None))
            return None
        if sandbox not in self._policy_file.read().sandboxes:
            logger.warning(f"refused sandbox {sandbox}: it is not in the policy")
            self._publish(protocol.event(protocol.Event.UNAUTHORIZED, sandbox=sandbox))
            return None
        return AccessToken(token=token, client_id=sandbox, scopes=[])


def get_current_sandbox() -> str:
    token = get_access_token()
    if token is None:
        # Cannot happen: FastMCP answers 401 to a request without a valid
        # token before any middleware runs. Should that ever change, a call
        # nobody can be named for is refused, not run.
        raise ToolError("Refused: the request carries no sandbox identity.")
    return token.client_id


class GateMiddleware(Middleware):
    def __init__(
        self,
        config: Config,
        policy_file: PolicyFile,
        gate: Gate,
        publish: Callable[[dict[str, Any]], None],
    ) -> None:
        self._servers = config.servers
        self._policy_file = policy_file
        self._gate = gate
        self._publish = publish

    def _split(self, name: str) -> tuple[str, str] | None:
        """`linear_save_issue` -> ("linear", "save_issue"). Server names have
        no underscore, so the first one is the boundary."""
        server, sep, tool = name.partition("_")
        if not sep or server not in self._servers:
            return None
        return server, tool

    async def on_message(self, context: MiddlewareContext, call_next):
        if context.method != "tools/call":
            # initialize, tools/list, notifications — no side effects, and
            # blocking them would only break the session.
            token = get_access_token()
            self._publish(
                protocol.event(
                    protocol.Event.PASSTHROUGH,
                    sandbox=token.client_id if token else None,
                    method=context.method,
                )
            )
        return await call_next(context)

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        sandbox = get_current_sandbox()
        policy = self._policy_file.read()
        tools = await call_next(context)
        return [
            tool
            for tool in tools
            if (split := self._split(tool.name)) and policy.may_use(sandbox, split[0])
        ]

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        sandbox = get_current_sandbox()
        name = context.message.name
        split = self._split(name)
        if split is None or not self._policy_file.read().may_use(sandbox, split[0]):
            raise ToolError(f"Refused: {name} is not available to this sandbox.")
        server, tool = split

        # Before asking anybody: a prompt for a tool that does not exist, or
        # whose server is down, would be answered only to fail anyway.
        if not await self._has_tool(context, name):
            raise ToolError(f"Unknown tool, or its server is unreachable: {name}")

        heartbeat = asyncio.create_task(self._send_heartbeats(context, name))
        try:
            verdict = await self._gate.ask(sandbox, server, tool, context.message.arguments)
        finally:
            heartbeat.cancel()
        if not verdict.allowed:
            reason = REFUSAL.get(verdict.refused_by, "Refused by the gate: {tool}")
            raise ToolError(reason.format(tool=name))
        return await call_next(context)

    @staticmethod
    async def _has_tool(context: MiddlewareContext, name: str) -> bool:
        server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
        if server is None:
            return False
        try:
            return await server.get_tool(name) is not None
        except Exception as exc:
            logger.warning(f"cannot look up {name}: {exc}")
            return False

    @staticmethod
    async def _send_heartbeats(context: MiddlewareContext, name: str) -> None:
        ctx = context.fastmcp_context
        if ctx is None:
            return
        loop = asyncio.get_running_loop()
        started = loop.time()
        while True:
            await asyncio.sleep(HEARTBEAT)
            waited = loop.time() - started
            try:
                await ctx.report_progress(
                    waited, None, f"{name} is waiting for approval ({waited:.0f}s)"
                )
            except Exception as exc:  # a lost heartbeat must not end the hold
                logger.debug(f"heartbeat for {name} failed: {exc}")


def build_gateway(
    *,
    config: Config,
    policy_file: PolicyFile,
    sandbox_tokens: SandboxTokens,
    gate: Gate,
    publish: Callable[[dict[str, Any]], None],
    clients: HttpClients,
    upstream_tokens: dict[str, str],
) -> FastMCP:
    gateway = FastMCP(
        "mcp-gateway",
        auth=SandboxVerifier(sandbox_tokens, policy_file, publish),
        middleware=[GateMiddleware(config, policy_file, gate, publish)],
    )
    for server in config.servers.values():
        # No header forwarding: the incoming Authorization is the sandbox's
        # token, issued for this gate and nobody upstream.
        # mode="auto": the newest protocol a server speaks, the handshake
        # otherwise (ProxyClient alone defaults to the handshake). On the new
        # one FastMCP mirrors x-mcp-header arguments into Mcp-Param-* headers
        # itself, which GitHub refuses calls without.
        backend = UpstreamClient(
            server.name,
            build_transport(server, config, clients, upstream_tokens),
            forward_incoming_headers=False,
            mode="auto",
        )
        gateway.mount(create_proxy(backend, name=server.name), namespace=server.name)
    return gateway
