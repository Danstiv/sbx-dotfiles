"""The whole chain, end to end: agent client, gate, control socket, upstream.

The agent is a real MCP client with a sandbox token, the upstreams are real MCP
servers over real HTTPS, and a websocket client stands in for the console.
Nothing is mocked between them.
"""

import asyncio
import json
import logging
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx2
import pytest
import websockets
from fastmcp import Client
from fastmcp.client.auth.oauth import ClientNotFoundError
from fastmcp.server.auth.providers import in_memory
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from mcp.server.auth.settings import ClientRegistrationOptions

import protocol
from daemon import server as gate_server
from daemon.config import Config, SandboxTokens
from daemon.main import run
from daemon.upstream import HttpClients, LoginOAuth, login

from .fake_proxy import FakeProxy
from .upstream import (
    Upstream,
    build_server,
    find_free_port,
    issue_certs,
    serve,
    serve_half_open,
    wait_for_port,
)

SECRET = "test-secret"
GITHUB_TOKEN = "github_pat_test"
PROXY_AUTH = "gate:pr0xy-pass"


class Operator:
    """A minimal control-socket client — what the console does, without a TTY."""

    def __init__(self, ws) -> None:
        self.ws = ws

    async def next_of(self, *types: str, kind: str | None = None) -> dict:
        async for raw in self.ws:
            message = json.loads(raw)
            if message["type"] in types and (kind is None or message.get("kind") == kind):
                return message
        raise AssertionError("control socket closed")

    async def answer(self, request_id: str, decision: str) -> None:
        await self.ws.send(json.dumps(protocol.decide(request_id, decision)))


@asynccontextmanager
async def attach(config: Config):
    async with websockets.connect(
        f"ws://127.0.0.1:{config.control.port}",
        additional_headers={"Authorization": f"Bearer {SECRET}"},
    ) as ws:
        operator = Operator(ws)
        await operator.next_of(protocol.Message.HELLO)
        yield operator


@dataclass
class Stand:
    config: Config
    linear: Upstream
    github: Upstream
    operator: Operator
    tokens: dict[str, str]  # sandbox -> bearer token

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.config.listen.port}/mcp"

    def agent(self, sandbox: str = "sbx", **kwargs) -> Client:
        token = self.tokens.get(sandbox, sandbox)
        return Client(self.url, auth=token, **kwargs)


@asynccontextmanager
async def gate_running(config: Config):
    task = asyncio.create_task(run(config, SECRET))
    try:
        await wait_for_port(config.listen.port)
        await wait_for_port(config.control.port)
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def upstream_proxy():
    """A proxy the gate has to go out through. Asking for it is what makes the
    stand use it."""
    with FakeProxy(PROXY_AUTH) as proxy:
        yield proxy


@pytest.fixture
async def stand(tmp_path, request, monkeypatch):
    """The gate in front of two upstreams: `linear` needs nothing, `github`
    needs the bearer token from upstream_tokens.json.

    Parametrise indirectly with a number to shorten the hold timeout.
    """
    param = getattr(request, "param", None)
    hold = param if isinstance(param, (int, float)) else 10.0
    ca_pem, server_pem = issue_certs(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_pem))  # what the gate trusts upstream
    linear, github = Upstream(find_free_port()), Upstream(find_free_port())
    github_auth = StaticTokenVerifier({GITHUB_TOKEN: {"client_id": "gate", "scopes": []}})
    servers = [
        await serve(build_server(linear), linear.port, server_pem),
        await serve(build_server(github, auth=github_auth), github.port, server_pem),
    ]

    via = None
    if "upstream_proxy" in request.fixturenames:
        via = f"http://127.0.0.1:{request.getfixturevalue('upstream_proxy').port}"
        (tmp_path / "upstream_proxy_auth.txt").write_text(PROXY_AUTH + "\n", "utf-8")
    (tmp_path / "config.json").write_text(json.dumps({
        "listen": {"port": find_free_port()},
        "control": {"port": find_free_port()},
        **({"upstream_proxy": via} if via else {}),
        "servers": {
            "linear": {"url": linear.url, "auth": "none"},
            "github": {"url": github.url, "auth": "token"},
        },
    }), "utf-8")
    config = Config.load(tmp_path / "config.json")
    (tmp_path / "upstream_tokens.json").write_text(json.dumps({"github": GITHUB_TOKEN}), "utf-8")
    config.policy_path.write_text(json.dumps({
        "sandboxes": {
            "sbx": {"servers": ["linear", "github"]},
            "narrow": {"servers": ["linear"]},
        },
        "always_ask": ["bash"],
        "timeout": hold,
    }), "utf-8")
    issued = SandboxTokens(config.sandbox_tokens_path)
    tokens = {name: issued.issue(name) for name in ("sbx", "narrow", "stranger")}

    try:
        async with gate_running(config), attach(config) as operator:
            yield Stand(config, linear, github, operator, tokens)
    finally:
        for task in servers:
            task.cancel()
        await asyncio.gather(*servers, return_exceptions=True)


async def held(stand: Stand) -> dict:
    return (await stand.operator.next_of(protocol.Message.REQUEST))["request"]


async def test_an_allowed_call_reaches_upstream(stand):
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {"title": "hi"}))
        request = await held(stand)
        assert (request["sandbox"], request["server"], request["tool"]) == (
            "sbx", "linear", "save_issue",
        )
        assert request["arguments"] == {"title": "hi"}
        await stand.operator.answer(request["id"], "once")

        result = await pending
    assert result.content[0].text == "did the thing"
    assert stand.linear.list_tools() == ["save_issue"]


async def test_a_denied_call_never_reaches_upstream(stand):
    async with stand.agent() as agent:
        pending = asyncio.create_task(
            agent.call_tool("linear_save_issue", {"title": "no"}, raise_on_error=False)
        )
        await stand.operator.answer((await held(stand))["id"], "deny")
        result = await pending
    # A failed tool, not a broken session.
    assert result.is_error
    assert result.content[0].text == "Denied by the user: linear_save_issue"
    assert stand.linear.calls == []


@pytest.mark.parametrize("stand", [0.4], indirect=True)
async def test_an_expired_call_does_not_blame_the_user(stand):
    """"I said no" and "I was away" call for different next steps."""
    async with stand.agent() as agent:
        result = await agent.call_tool("linear_save_issue", {}, raise_on_error=False)
    assert result.is_error
    assert "The user did not answer" in result.content[0].text
    assert stand.linear.calls == []


async def test_always_is_remembered_and_the_next_call_is_not_held(stand):
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_list_teams", {}))
        await stand.operator.answer((await held(stand))["id"], "always")
        await pending

        await agent.call_tool("linear_list_teams", {})
        event = await stand.operator.next_of(
            protocol.Message.EVENT, kind=protocol.Event.AUTO_ALLOWED
        )
    assert event["server"] == "linear"
    assert stand.linear.list_tools() == ["list_teams", "list_teams"]
    stored = json.loads(stand.config.decisions_path.read_text("utf-8"))
    assert stored == {"sbx": {"linear": {"list_teams": "allow"}}}


async def test_the_same_tool_on_another_server_is_asked_again(stand):
    """Decisions are per server: a yes for linear is not a yes for github."""
    stand.config.decisions_path.write_text(
        json.dumps({"sbx": {"linear": {"save_issue": "allow"}}}), "utf-8"
    )
    async with stand.agent() as agent:
        await agent.call_tool("linear_save_issue", {})
        pending = asyncio.create_task(agent.call_tool("github_save_issue", {}))
        request = await held(stand)
        assert request["server"] == "github"
        await stand.operator.answer(request["id"], "once")
        await pending


async def test_an_unknown_token_is_turned_away_and_announced(stand):
    with pytest.raises(Exception):
        async with stand.agent("not-a-token") as agent:
            await agent.list_tools()
    event = await stand.operator.next_of(
        protocol.Message.EVENT, kind=protocol.Event.UNAUTHORIZED
    )
    assert event["sandbox"] is None


async def test_a_sandbox_missing_from_the_policy_is_turned_away(stand):
    """A valid token is not enough: the policy names who may come in."""
    with pytest.raises(Exception):
        async with stand.agent("stranger") as agent:
            await agent.list_tools()
    event = await stand.operator.next_of(
        protocol.Message.EVENT, kind=protocol.Event.UNAUTHORIZED
    )
    assert event["sandbox"] == "stranger"


async def test_a_token_issued_while_running_works_at_once(stand):
    stand.tokens["late"] = SandboxTokens(stand.config.sandbox_tokens_path).issue("late")
    policy = json.loads(stand.config.policy_path.read_text("utf-8"))
    policy["sandboxes"]["late"] = {"servers": ["linear"]}
    stand.config.policy_path.write_text(json.dumps(policy), "utf-8")

    async with stand.agent("late") as agent:
        assert [tool.name for tool in await agent.list_tools()][:1] == ["linear_save_issue"]


async def test_a_sandbox_sees_and_calls_only_its_servers(stand):
    async with stand.agent("narrow") as agent:
        names = {tool.name for tool in await agent.list_tools()}
        assert names == {"linear_save_issue", "linear_list_teams", "linear_bash", "linear_read_pull"}
        result = await agent.call_tool("github_save_issue", {}, raise_on_error=False)
    assert result.is_error
    assert "not available to this sandbox" in result.content[0].text
    assert stand.github.calls == []
    assert stand.config.audit_path.exists() is False  # nobody was asked


async def test_an_unknown_tool_is_refused_without_asking(stand):
    async with stand.agent() as agent:
        result = await agent.call_tool("linear_no_such_tool", {}, raise_on_error=False)
    assert result.is_error
    assert "Unknown tool" in result.content[0].text
    assert stand.config.audit_path.exists() is False


async def test_non_tool_traffic_is_never_held(stand):
    async with stand.agent() as agent:
        await agent.list_tools()
    event = await stand.operator.next_of(
        protocol.Message.EVENT, kind=protocol.Event.PASSTHROUGH
    )
    assert event["sandbox"] == "sbx"


async def test_a_call_the_agent_abandons_is_never_run(stand):
    """Releasing it after the agent gave up would run it behind its back."""
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {}))
        request = await held(stand)
        pending.cancel()
        settled = await stand.operator.next_of(protocol.Message.RESOLVED)
    assert settled == protocol.resolved(request["id"], "deny", "cancelled")
    assert stand.linear.calls == []


async def test_a_held_call_sends_progress_so_the_client_keeps_waiting(stand, monkeypatch):
    """Claude Code drops a tool call after 300 s of silence."""
    monkeypatch.setattr(gate_server, "HEARTBEAT", 0.1)
    beats: list[str | None] = []

    async def on_progress(progress, total, message):
        beats.append(message)

    async with stand.agent() as agent:
        pending = asyncio.create_task(
            agent.call_tool("linear_save_issue", {}, progress_handler=on_progress)
        )
        request = await held(stand)
        await asyncio.sleep(0.5)
        await stand.operator.answer(request["id"], "once")
        await pending
    assert len(beats) >= 2
    assert "waiting for approval" in beats[0]


async def test_a_second_operator_is_told_who_answered(stand):
    async with attach(stand.config) as other, stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {}))
        request = await held(stand)
        assert (await other.next_of(protocol.Message.REQUEST))["request"]["id"] == request["id"]

        await stand.operator.answer(request["id"], "once")
        settled = await other.next_of(protocol.Message.RESOLVED)
        assert settled == protocol.resolved(request["id"], "once", "client")
        await pending


async def test_a_late_operator_is_handed_the_backlog(stand):
    async with stand.agent() as agent:
        pending = asyncio.create_task(
            agent.call_tool("linear_save_issue", {}, raise_on_error=False)
        )
        request = await held(stand)
        async with websockets.connect(
            f"ws://127.0.0.1:{stand.config.control.port}",
            additional_headers={"Authorization": f"Bearer {SECRET}"},
        ) as late_ws:
            late = Operator(late_ws)
            hello = await late.next_of(protocol.Message.HELLO)
            assert [item["id"] for item in hello["pending"]] == [request["id"]]
            await late.answer(request["id"], "deny")
        assert (await pending).is_error


async def test_dropping_the_socket_does_not_release_the_call(stand):
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {}))
        request = await held(stand)
        await stand.operator.ws.close()
        await asyncio.sleep(0.1)
        assert not pending.done()

        async with websockets.connect(
            f"ws://127.0.0.1:{stand.config.control.port}",
            additional_headers={"Authorization": f"Bearer {SECRET}"},
        ) as ws:
            again = Operator(ws)
            hello = await again.next_of(protocol.Message.HELLO)
            assert [item["id"] for item in hello["pending"]] == [request["id"]]
            await again.answer(request["id"], "once")
        await pending
    assert stand.linear.list_tools() == ["save_issue"]


async def test_the_control_socket_needs_the_secret(stand):
    with pytest.raises(websockets.InvalidStatus) as caught:
        async with websockets.connect(
            f"ws://127.0.0.1:{stand.config.control.port}",
            additional_headers={"Authorization": "Bearer wrong"},
        ):
            pass
    assert caught.value.response.status_code == 401


async def test_upstream_credentials_are_the_gates_not_the_sandboxs(stand):
    """github gets its token from upstream_tokens.json; the sandbox token goes nowhere."""
    async with stand.agent() as agent:
        for tool in ("github_save_issue", "linear_save_issue"):
            pending = asyncio.create_task(agent.call_tool(tool, {}))
            request = await held(stand)
            await stand.operator.answer(request["id"], "once")
            await pending

    assert [call.authorization for call in stand.github.calls] == [f"Bearer {GITHUB_TOKEN}"]
    assert [call.authorization for call in stand.linear.calls] == [None]
    assert GITHUB_TOKEN not in json.dumps(request)
    assert GITHUB_TOKEN not in stand.config.audit_path.read_text("utf-8")


async def test_x_mcp_header_arguments_reach_upstream_as_headers(stand):
    """GitHub refuses a call whose `owner` is not also an Mcp-Param-Owner
    header (SEP-2243). The agent's headers are not forwarded, so the gate's
    own upstream session has to send it."""
    # The refusal being guarded against: a client that never listed the tool
    # does not know to send the header.
    async with Client(stand.linear.url) as direct:
        with pytest.raises(Exception, match="Mcp-Param-owner header is missing"):
            await direct.call_tool("read_pull", {"owner": "acme"})

    async with stand.agent() as agent:
        # Listed first, as Claude Code does: the gate checks the header on its
        # own inbound leg just the same.
        await agent.list_tools()
        pending = asyncio.create_task(agent.call_tool("linear_read_pull", {"owner": "acme"}))
        await stand.operator.answer((await held(stand))["id"], "once")
        await pending
    call = stand.linear.calls[-1]
    assert (call.tool, call.arguments) == ("read_pull", {"owner": "acme"})
    assert call.protocol == "2026-07-28"
    assert call.mcp_params == {"mcp-param-owner": "acme"}


async def test_the_upstream_protocol_version_is_logged_once(stand, caplog):
    """Every agent request opens a fresh upstream session; one line is enough."""
    with caplog.at_level(logging.INFO, logger="daemon.upstream"):
        for _ in range(2):
            async with stand.agent() as agent:
                await agent.list_tools()
    lines = [r.getMessage() for r in caplog.records if r.name == "daemon.upstream"]
    assert lines.count("linear: MCP protocol 2026-07-28") == 1


async def test_an_untrusted_upstream_certificate_is_refused(stand, monkeypatch):
    """Without the stand's CA in SSL_CERT_FILE the gate trusts only the OS
    store, which has never heard of it: verification is on, not skipped."""
    monkeypatch.delenv("SSL_CERT_FILE")
    async with HttpClients(stand.config, None)() as http:
        with pytest.raises(httpx2.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await http.get(stand.linear.url)


async def test_upstream_traffic_goes_out_through_the_upstream_proxy(upstream_proxy, stand):
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {}))
        await stand.operator.answer((await held(stand))["id"], "once")
        result = await pending
    assert result.content[0].text == "did the thing"
    # FakeProxy turns away a CONNECT without the credentials, so getting here
    # also proves they were sent.
    assert f"localhost:{stand.linear.port}" in upstream_proxy.connects


# ------------------------------------------------------------------- OAuth


class ClickThroughOAuth(LoginOAuth):
    """The browser step, done by a script: follow the authorization server's
    redirect to the callback the OAuth helper is about to start listening on."""

    def __init__(self, *args, ca: Path, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._ca = ssl.create_default_context(cafile=str(ca))

    async def redirect_handler(self, authorization_url: str) -> None:
        async with httpx2.AsyncClient(verify=self._ca) as http:
            answer = await http.get(authorization_url)
        if answer.status_code == 400:
            # As FastMCP's own handler does: a stale registration (one the
            # daemon made for another callback port) is dropped and redone.
            raise ClientNotFoundError(answer.text)
        callback = answer.headers["location"]

        async def click() -> None:
            async with httpx2.AsyncClient() as http:
                for _ in range(100):
                    try:
                        await http.get(callback)
                        return
                    except httpx2.ConnectError:
                        await asyncio.sleep(0.05)

        self._click = asyncio.create_task(click())


@pytest.fixture
async def oauth_stand(tmp_path, monkeypatch, request):
    """The gate in front of one OAuth-protected upstream, mounted twice:
    `linear`, and `linear-twin` at the same URL with a login of its own.

    Access tokens live 2 s, so a refresh is forced within one test.
    Parametrise indirectly with "half_open" for an upstream that lists its
    tools to anyone and wants a token only for a call.
    """
    monkeypatch.setattr(in_memory, "DEFAULT_ACCESS_TOKEN_EXPIRY_SECONDS", 2)
    ca_pem, server_pem = issue_certs(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_pem))  # what the gate trusts upstream
    linear = Upstream(find_free_port())
    provider = InMemoryOAuthProvider(
        base_url=linear.base_url,
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    if getattr(request, "param", None) == "half_open":
        task = await serve_half_open(linear, provider, server_pem)
    else:
        task = await serve(build_server(linear, auth=provider), linear.port, server_pem)
    (tmp_path / "config.json").write_text(json.dumps({
        "listen": {"port": find_free_port()},
        "control": {"port": find_free_port()},
        "servers": {
            "linear": {"url": linear.url, "auth": "oauth"},
            "linear-twin": {"url": linear.url, "auth": "oauth"},
        },
    }), "utf-8")
    config = Config.load(tmp_path / "config.json")
    config.policy_path.write_text(json.dumps({
        "sandboxes": {"sbx": {"servers": ["linear", "linear-twin"]}},
        "timeout": 10,
    }), "utf-8")
    tokens = {"sbx": SandboxTokens(config.sandbox_tokens_path).issue("sbx")}
    try:
        async with gate_running(config), attach(config) as operator:
            stand = Stand(config, linear, linear, operator, tokens)

            async def log_in(server: str = "linear") -> int:
                def oauth(**kwargs):
                    return ClickThroughOAuth(ca=ca_pem, **kwargs)

                return await login(config.servers[server], config, HttpClients(config, None), oauth)

            yield stand, log_in, provider
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def approve_next(stand: Stand) -> None:
    await stand.operator.answer((await held(stand))["id"], "once")


@pytest.mark.parametrize("oauth_stand", ["half_open"], indirect=True)
async def test_login_logs_in_even_where_listing_needs_no_token(oauth_stand):
    """Greptile lists its tools to anyone: `login` must still end with tokens,
    or every call from the daemon is refused for want of one."""
    stand, log_in, _ = oauth_stand
    assert await log_in() == 4
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {}))
        await approve_next(stand)
        await pending
    assert stand.linear.calls[-1].authorization.startswith("Bearer ")


async def test_an_oauth_server_without_a_login_is_refused_without_asking(oauth_stand):
    """No browser opens inside the daemon; the log names `login`."""
    stand, log_in, _ = oauth_stand
    async with stand.agent() as agent:
        # The gate cannot even list the server's tools, so the call is refused
        # before anybody is asked.
        result = await agent.call_tool("linear_save_issue", {}, raise_on_error=False)
    assert result.is_error
    assert stand.linear.calls == []
    assert not stand.config.audit_path.exists()


async def test_servers_sharing_a_url_log_in_separately(oauth_stand):
    """Two projects behind one URL (PostHog): a login is for one server name,
    never handed to the other. The second login, done while the daemon runs,
    is picked up without a restart."""
    stand, log_in, _ = oauth_stand
    assert await log_in("linear") == 4
    async with stand.agent() as agent:
        result = await agent.call_tool("linear-twin_save_issue", {}, raise_on_error=False)
    assert result.is_error
    assert stand.linear.calls == []

    assert await log_in("linear-twin") == 4
    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear-twin_save_issue", {}))
        asked = asyncio.create_task(held(stand))
        await asyncio.wait({pending, asked}, return_when=asyncio.FIRST_COMPLETED)
        assert asked.done(), f"refused instead of asked: {pending.exception()}"
        await stand.operator.answer(asked.result()["id"], "once")
        await pending
    assert stand.linear.calls[-1].authorization.startswith("Bearer ")


async def test_after_login_calls_carry_the_oauth_token_and_survive_a_refresh(oauth_stand):
    stand, log_in, provider = oauth_stand
    assert await log_in() == 4

    async with stand.agent() as agent:
        pending = asyncio.create_task(agent.call_tool("linear_save_issue", {}))
        await approve_next(stand)
        await pending

        first = stand.linear.calls[-1].authorization
        assert first is not None and first.startswith("Bearer ")

        await asyncio.sleep(2.5)  # the access token is now expired
        # Several at once: one refresh must serve them all, or the rotated
        # refresh token would lock out every call after the first.
        calls = [asyncio.create_task(agent.call_tool("linear_list_teams", {})) for _ in range(3)]
        for _ in calls:
            await approve_next(stand)
        await asyncio.gather(*calls)

    tokens = {call.authorization for call in stand.linear.calls[1:]}
    assert len(tokens) == 1 and first not in tokens
