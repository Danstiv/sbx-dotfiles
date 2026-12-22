"""A real MCP server over real HTTPS, so the gate can be exercised for real.

Built with FastMCP and served by uvicorn behind a throwaway CA. The only thing
pretended here is what its tools do — everything between the agent's client
and this file is the code that ships.
"""

import asyncio
import datetime
import ipaddress
import json
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastmcp import FastMCP
from fastmcp.server.auth import OAuthProvider
from fastmcp.server.dependencies import get_http_headers
from pydantic import Field


def find_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def wait_for_port(port: int, timeout: float = 15.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            return
        except OSError:
            await asyncio.sleep(0.05)
    raise TimeoutError(f"nothing listening on {port}")


def issue_certs(directory: Path, hostname: str = "localhost") -> tuple[Path, Path]:
    """Write a CA and a server certificate. Returns (ca.pem, server.pem).

    Key usage and key identifiers are there for Python's strict verification.
    """
    now = datetime.datetime.now(datetime.UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mcp-gateway test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(hostname), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = directory / "ca.pem"
    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    server_path = directory / "server.pem"
    server_path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return ca_path, server_path


@dataclass
class Call:
    tool: str
    arguments: dict[str, Any]
    authorization: str | None
    protocol: str | None  # the MCP-Protocol-Version it came with
    mcp_params: dict[str, str]  # the Mcp-Param-* headers it came with


@dataclass
class Upstream:
    """Records every tool call that actually ran, with the credential it carried."""

    port: int
    calls: list[Call] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"https://localhost:{self.port}/mcp"

    @property
    def base_url(self) -> str:
        return f"https://localhost:{self.port}"

    def list_tools(self) -> list[str]:
        return [call.tool for call in self.calls]


def build_server(upstream: Upstream, auth=None) -> FastMCP:
    mcp = FastMCP("upstream", auth=auth)

    def record(tool: str, **arguments: Any) -> None:
        headers = get_http_headers(include_all=True)
        params = {name: value for name, value in headers.items() if name.startswith("mcp-param-")}
        upstream.calls.append(
            Call(tool, arguments, headers.get("authorization"), headers.get("mcp-protocol-version"), params)
        )

    @mcp.tool
    def save_issue(title: str = "") -> str:
        record("save_issue", title=title)
        return "did the thing"

    @mcp.tool
    def list_teams() -> str:
        record("list_teams")
        return "teams"

    @mcp.tool
    def bash(command: str = "") -> str:
        record("bash", command=command)
        return "ran"

    # Like GitHub's tools: `owner` has to travel as an Mcp-Param-Owner header
    # too, and the SDK server refuses a modern-protocol call without it.
    @mcp.tool
    def read_pull(owner: Annotated[str, Field(json_schema_extra={"x-mcp-header": "owner"})]) -> str:
        record("read_pull", owner=owner)
        return "pull"

    return mcp


async def serve(mcp: FastMCP, port: int, server_pem: Path) -> asyncio.Task:
    task = asyncio.create_task(
        mcp.run_http_async(
            show_banner=False,
            host="127.0.0.1",
            port=port,
            path="/mcp",
            uvicorn_config={"ssl_certfile": str(server_pem), "log_config": None},
        )
    )
    await wait_for_port(port)
    return task


class CallsNeedAToken:
    """ASGI wrapper: everything passes but a tools/call without a valid token.

    That is Greptile's shape — tools listed to anyone, a 401 only once one is
    called — which an OAuth client that waits for a 401 never logs in to.
    """

    def __init__(self, app: Any, provider: OAuthProvider) -> None:
        self._app = app
        self._provider = provider

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/mcp":
            return await self._app(scope, receive, send)
        chunks, more = [], True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        headers = dict(scope["headers"])
        scheme, _, token = headers.get(b"authorization", b"").decode().partition(" ")
        method = json.loads(body or b"{}").get("method") if body.startswith(b"{") else None
        if method == "tools/call" and not (
            scheme.lower() == "bearer" and await self._provider.verify_token(token)
        ):
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"www-authenticate", b"Bearer")]})
            return await send({"type": "http.response.body", "body": b""})
        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self._app(scope, replay, send)


async def serve_half_open(upstream: Upstream, provider: OAuthProvider, server_pem: Path) -> asyncio.Task:
    """The MCP endpoint open to anyone, the provider's OAuth routes beside it."""
    app = build_server(upstream).http_app(path="/mcp")
    app.router.routes.extend(provider.get_routes(mcp_path="/mcp"))
    config = uvicorn.Config(
        CallsNeedAToken(app, provider), host="127.0.0.1", port=upstream.port,
        ssl_certfile=str(server_pem), log_config=None, lifespan="on",
    )
    task = asyncio.create_task(uvicorn.Server(config).serve())
    await wait_for_port(upstream.port)
    return task
