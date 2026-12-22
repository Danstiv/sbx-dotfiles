import argparse
import asyncio
import logging
import sys
from pathlib import Path

from . import detach
from .config import (
    AuditLog,
    AuthMode,
    Config,
    ConfigError,
    DecisionStore,
    PolicyFile,
    SandboxTokens,
    read_secret,
    read_upstream_proxy_auth,
    read_upstream_tokens,
)
from .control import ControlServer
from .server import build_gateway
from .upstream import HttpClients, login

logger = logging.getLogger(__name__)

# Loggers shown at INFO without -v; everything else only from WARNING up.
OWN_LOGGERS = ("daemon", "protocol")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp-gateway")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "config.json",
        help="path to config.json (state files live beside it)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logs from every library")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser("run", help="run in the foreground (the default)")
    commands.add_parser("start", help="start in the background and return")
    commands.add_parser("stop", help="stop the background daemon")
    commands.add_parser("status", help="say whether it is running")
    issue = commands.add_parser("issue", help="mint a bearer token for a sandbox and print it")
    issue.add_argument("sandbox")
    log_in = commands.add_parser("login", help="log in to an OAuth server in the browser")
    log_in.add_argument("server")
    return parser


def is_not_shutdown_cancel(record: logging.LogRecord) -> bool:
    """False for uvicorn's traceback of a request cancelled at shutdown.

    A client keeps a stream open to the gateway, so every stop outlasts
    uvicorn's grace period and it cancels the stream, logging each one as an
    ERROR with a full traceback. Its one-line "Cancel N running task(s)" stays.
    """
    return not (record.exc_info and isinstance(record.exc_info[1], asyncio.CancelledError))


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        for name in OWN_LOGGERS:
            logging.getLogger(name).setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").addFilter(is_not_shutdown_cancel)


def build_upstream_clients(config: Config) -> HttpClients:
    auth = None
    if config.upstream_proxy is not None:
        auth = read_upstream_proxy_auth(config.upstream_proxy_auth_path)
    return HttpClients(config, auth)


async def run(config: Config, secret: str) -> None:
    policy_file = PolicyFile(config.policy_path, frozenset(config.servers))
    policy_file.read()  # fail here, at startup, rather than on the first call
    control = ControlServer(
        config,
        policy_file=policy_file,
        store=DecisionStore(config.decisions_path),
        audit=AuditLog(config.audit_path),
        secret=secret,
    )
    gateway = build_gateway(
        config=config,
        policy_file=policy_file,
        sandbox_tokens=SandboxTokens(config.sandbox_tokens_path),
        gate=control.gate,
        publish=control.publish,
        clients=build_upstream_clients(config),
        upstream_tokens=read_upstream_tokens(config.upstream_tokens_path, config.servers),
    )

    for server in config.servers.values():
        logger.info(f"{server.name}: {server.url} (auth: {server.auth})")
    if config.upstream_proxy is not None:
        logger.info(f"going out through {config.upstream_proxy}")
    async with control.listen():
        with detach.claim_pidfile(config):
            logger.info(f"MCP on http://{config.listen.host}:{config.listen.port}/mcp")
            await gateway.run_http_async(
                show_banner=False,
                host=config.listen.host,
                port=config.listen.port,
                path="/mcp",
                # Our basicConfig handles the records; uvicorn's own config
                # would print them a second time in its format.
                uvicorn_config={"log_config": None},
            )


def run_foreground(config: Config) -> int:
    secret = read_secret(config.secret_path)
    logger.info(f"control secret in {config.secret_path}")
    try:
        asyncio.run(run(config, secret))
    except KeyboardInterrupt:
        pass
    except OSError as exc:  # a port already taken, most likely by another copy
        print(f"mcp-gateway: {exc}", file=sys.stderr)
        return 1
    return 0


def run_login(config: Config, name: str) -> int:
    server = config.servers.get(name)
    if server is None:
        print(f"mcp-gateway: no server {name!r} in config.json", file=sys.stderr)
        return 2
    if server.auth != AuthMode.OAUTH:
        print(f'mcp-gateway: {name} uses auth "{server.auth}", not oauth', file=sys.stderr)
        return 2
    count = asyncio.run(login(server, config, build_upstream_clients(config)))
    print(f"mcp-gateway: logged in to {name} ({count} tools)")
    return 0


def run_issue(config: Config, sandbox: str) -> int:
    try:
        listed = sandbox in PolicyFile(config.policy_path, frozenset(config.servers)).read().sandboxes
    except ConfigError:
        listed = False
    # Printed, never logged: it goes into `sbx run --kit-arg` and nowhere else.
    print(SandboxTokens(config.sandbox_tokens_path).issue(sandbox))
    if not listed:
        print(f"mcp-gateway: {sandbox} is not in policy.json yet; add it there", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(args.verbose)
    try:
        config = Config.load(args.config)
        match args.command:
            case "start":
                child_argv = ["--config", str(args.config.resolve())]
                if args.verbose:
                    child_argv.append("--verbose")
                return detach.start(config, child_argv)
            case "stop":
                return detach.stop(config)
            case "status":
                return detach.show_status(config)
            case "issue":
                return run_issue(config, args.sandbox)
            case "login":
                return run_login(config, args.server)
            case _:
                return run_foreground(config)
    except ConfigError as exc:
        print(f"mcp-gateway: {exc}", file=sys.stderr)
        return 2
