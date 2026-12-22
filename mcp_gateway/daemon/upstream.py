"""The leg from the gate to the real MCP servers: transports, credentials, login.

Everything that leaves the host is built here, so the upstream proxy applies to
MCP traffic and to OAuth discovery and token requests alike.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.auth import OAuth
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyClient
from key_value.aio.stores.filetree import (
    FileTreeStore,
    FileTreeV1CollectionSanitizationStrategy,
    FileTreeV1KeySanitizationStrategy,
)

from .config import AuthMode, Config, Server

logger = logging.getLogger(__name__)


class LoginRequired(Exception):
    """An OAuth server has no usable tokens and the daemon cannot open a browser."""


class HttpClients:
    """The httpx factory every upstream request is made with."""

    def __init__(self, config: Config, proxy_auth: tuple[str, str] | None) -> None:
        self._proxy = (
            httpx2.Proxy(config.upstream_proxy, auth=proxy_auth)
            if config.upstream_proxy is not None
            else None
        )

    def __call__(self, **kwargs: Any) -> httpx2.AsyncClient:
        # **kwargs: FastMCP's transport passes follow_redirects on top of the
        # SDK's declared headers/timeout/auth. Redirects are left to the
        # callers: OAuth discovery wants them off and follows same-origin ones
        # itself.
        # No verify=: httpx2's default trusts the OS store (SSL_CERT_FILE
        # overrides it). Never verify=False: a gate that accepted any
        # certificate on the way out would be the weakest link in the chain it
        # exists to protect.
        return httpx2.AsyncClient(proxy=self._proxy, **kwargs)


def build_token_store(config: Config, server: Server) -> FileTreeStore:
    """One server's OAuth client registration and tokens, in data/oauth/<name>/.

    Shared by `login`, which fills it, and the daemon, which refreshes from
    it. Plain JSON, as protected as upstream_tokens.json is. A directory per
    server because FastMCP keys entries by URL, and two servers may share one
    (two PostHog projects, each its own login). Keys are sanitised into names
    Windows accepts.
    """
    directory = config.oauth_dir / server.name
    directory.mkdir(parents=True, exist_ok=True)
    return FileTreeStore(
        data_directory=directory,
        key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(directory),
        collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(directory),
    )


class _BrowserlessOAuth(OAuth):
    """OAuth that refuses to open a browser: nobody inside the daemon would
    answer the prompt, and the call waiting on it would hang until the agent
    gave up."""

    def __init__(self, server: Server, **kwargs: Any) -> None:
        super().__init__(mcp_url=server.url, **kwargs)
        self._server_name = server.name

    async def redirect_handler(self, authorization_url: str) -> None:
        raise LoginRequired(
            f"{self._server_name} needs a login: uv run -m daemon login {self._server_name}"
        )


class StoredOAuth(httpx2.Auth):
    """The daemon's OAuth for one server: stored tokens, refreshed, never a browser.

    An OAuth provider reads storage once and keeps what it found, so after a
    LoginRequired the provider is replaced and the next request reads storage
    afresh: a `login` done while the daemon runs is picked up without a restart.
    """

    def __init__(self, server: Server, **kwargs: Any) -> None:
        self._server = server
        self._kwargs = kwargs
        self._oauth = _BrowserlessOAuth(server, **kwargs)

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        oauth = self._oauth
        try:
            async with aclosing(oauth.async_auth_flow(request)) as flow:
                response = None
                while True:
                    try:
                        outgoing = await flow.asend(response)
                    except StopAsyncIteration:
                        return
                    response = yield outgoing
        except LoginRequired:
            if self._oauth is oauth:  # concurrent failures replace it once
                self._oauth = _BrowserlessOAuth(self._server, **self._kwargs)
            raise


class LoginOAuth(OAuth):
    """OAuth for `login`: runs the browser flow even if the server never asks.

    The SDK starts authorizing only on a 401. A server that lists its tools
    anonymously and demands a token only on tools/call (Greptile) would let
    `login` succeed with nothing stored, and every call from the daemon would
    then be refused. So the first request to go out without a token, if the
    server accepts it, is answered as if the server had said 401; the flow
    then logs in and resends it with the token.
    """

    _demanded = False

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        async with aclosing(super().async_auth_flow(request)) as flow:
            response = None
            while True:
                try:
                    outgoing = await flow.asend(response)
                except StopAsyncIteration:
                    return
                response = yield outgoing
                if (
                    not self._demanded
                    and outgoing is request  # not a discovery or token request
                    and "authorization" not in outgoing.headers
                    and response.status_code < 400
                ):
                    self._demanded = True
                    # The real response stays with httpx2, which reads and
                    # closes it; the flow sees the 401 in its place.
                    response = httpx2.Response(401, request=outgoing)


class UpstreamClient(ProxyClient):
    """The proxy's client for one server; logs the protocol version it speaks.

    FastMCP copies this client for every session, so the last version logged
    sits in a dict the copies share: one line per change, not per call.
    """

    def __init__(self, server_name: str, transport: StreamableHttpTransport, **kwargs: Any) -> None:
        super().__init__(transport, **kwargs)
        self._server_name = server_name
        self._logged = {"version": None}

    async def __aenter__(self) -> UpstreamClient:
        await super().__aenter__()
        version = self.protocol_version
        if version != self._logged["version"]:
            self._logged["version"] = version
            logger.info(f"{self._server_name}: MCP protocol {version}")
        return self


def build_transport(
    server: Server, config: Config, clients: HttpClients, upstream_tokens: dict[str, str]
) -> StreamableHttpTransport:
    auth: Any = None
    if server.auth == AuthMode.OAUTH:
        auth = StoredOAuth(
            server,
            token_storage=build_token_store(config, server),
            httpx_client_factory=clients,
            client_name="mcp-gateway",
        )
    elif server.auth == AuthMode.TOKEN:
        auth = upstream_tokens[server.name]
    return StreamableHttpTransport(server.url, auth=auth, httpx_client_factory=clients)


async def login(
    server: Server,
    config: Config,
    clients: HttpClients,
    oauth_class: type[LoginOAuth] = LoginOAuth,
) -> int:
    """Run the browser flow for one server and store its tokens.

    Returns how many tools the server offers, as proof the tokens work.
    `oauth_class` is for the tests, which cannot click through a browser.
    """
    oauth = oauth_class(
        mcp_url=server.url,
        token_storage=build_token_store(config, server),
        httpx_client_factory=clients,
        client_name="mcp-gateway",
    )
    transport = StreamableHttpTransport(server.url, auth=oauth, httpx_client_factory=clients)
    async with Client(transport) as client:
        return len(await client.list_tools())
