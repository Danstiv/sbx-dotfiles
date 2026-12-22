"""Everything the daemon reads and writes.

The user writes two files: config.json, the ports and upstream servers, read
once; and policy.json, which sandbox may use which server and how calls are
confirmed, re-read whenever it changes. The daemon writes decisions.json for
remembered "always" answers, sandbox_tokens.json for the hashes of the tokens
sandboxes present, secret.txt for the control-socket token, audit.jsonl for
every call held and every decision taken, and oauth/ for upstream OAuth tokens.

Authored and generated files stay apart so that writing one never rewrites the
other.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

logger = logging.getLogger(__name__)

# No underscore: a proxied tool is named `<server>_<tool>`, and the first
# underscore has to be where the server name ends.
ServerName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*$")]


class ConfigError(Exception):
    """Raised for a config file that cannot be honoured as written."""


class AuthMode(StrEnum):
    OAUTH = "oauth"  # tokens obtained by `login` and refreshed by the daemon
    TOKEN = "token"  # a bearer token from upstream_tokens.json
    NONE = "none"


class _FileModel(BaseModel):
    # extra="forbid": a misspelt key is an error, not a setting silently ignored.
    model_config = ConfigDict(frozen=True, extra="forbid")


def _check_http_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError(f"{value!r} is not an http(s) URL")
    return value


class Server(_FileModel):
    """An upstream MCP server. `name` is its key in config.json, checked there."""

    name: str
    url: str
    auth: AuthMode = AuthMode.OAUTH

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        return _check_http_url(value)


class Endpoint(_FileModel):
    host: str = "127.0.0.1"
    port: int


class Config(_FileModel):
    """The wiring. Read once, because the process binds to it at startup."""

    root: Path
    servers: dict[ServerName, Server] = Field(min_length=1)
    listen: Endpoint = Endpoint(port=57920)
    control: Endpoint = Endpoint(port=57921)
    # Every upstream connection goes through it. Credentials, if any, are in
    # upstream_proxy_auth.txt.
    upstream_proxy: str | None = None

    @field_validator("servers", mode="before")
    @classmethod
    def name_servers(cls, servers: Any) -> Any:
        """Copy each key into its entry as "name", so a Server knows its own name.

        Anything that is not a dict is passed on untouched for pydantic to
        reject with a proper message.
        """
        if not isinstance(servers, dict):
            return servers
        return {
            name: {**entry, "name": name} if isinstance(entry, dict) else entry
            for name, entry in servers.items()
        }

    @field_validator("upstream_proxy")
    @classmethod
    def check_proxy_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _check_http_url(value)
        url = urlsplit(value)
        if url.username is not None or url.password is not None:
            raise ValueError("carries no credentials — put them in upstream_proxy_auth.txt")
        return value

    @classmethod
    def load(cls, path: Path) -> Config:
        raw = _read_json_object(path, "copy examples/config.json")
        return _validate(cls, path, {**raw, "root": path.parent})

    @property
    def policy_path(self) -> Path:
        return self.root / "policy.json"

    @property
    def decisions_path(self) -> Path:
        return self.root / "decisions.json"

    @property
    def secret_path(self) -> Path:
        return self.root / "secret.txt"

    @property
    def audit_path(self) -> Path:
        return self.root / "audit.jsonl"

    @property
    def upstream_tokens_path(self) -> Path:
        return self.root / "upstream_tokens.json"

    @property
    def sandbox_tokens_path(self) -> Path:
        return self.root / "sandbox_tokens.json"

    @property
    def oauth_dir(self) -> Path:
        return self.root / "oauth"

    @property
    def upstream_proxy_auth_path(self) -> Path:
        return self.root / "upstream_proxy_auth.txt"

    @property
    def pid_path(self) -> Path:
        return self.root / "daemon.pid"

    @property
    def log_path(self) -> Path:
        return self.root / "daemon.log"


class SandboxPolicy(_FileModel):
    servers: tuple[str, ...] = ()


class Policy(_FileModel):
    """What to gate and how."""

    # Also a whitelist: a sandbox not listed here is refused even with a valid
    # token.
    sandboxes: dict[str, SandboxPolicy] = Field(min_length=1)

    # Tools that are confirmed every time; "always" is never offered for them,
    # because one name covers unbounded behaviour. Upstream names, unprefixed.
    always_ask: tuple[str, ...] = ()

    timeout: float = Field(default=300.0, gt=0)

    @classmethod
    def load(cls, path: Path, servers: frozenset[str]) -> Policy:
        raw = _read_json_object(path, "copy examples/policy.json")
        policy = _validate(cls, path, raw)
        # A typo would otherwise read as "this sandbox may use nothing".
        for name, sandbox in policy.sandboxes.items():
            unknown = sorted(set(sandbox.servers) - servers)
            if unknown:
                raise ConfigError(
                    f"{path}: sandbox {name!r} names servers config.json does not have: "
                    f"{', '.join(unknown)}"
                )
        return policy

    def is_always_asked(self, tool: str) -> bool:
        return tool in self.always_ask

    def may_use(self, sandbox: str, server: str) -> bool:
        entry = self.sandboxes.get(sandbox)
        return entry is not None and server in entry.servers


def _read_json_object(path: Path, remedy: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"nothing at {path} — {remedy}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a JSON object")
    return raw


def _validate[M: BaseModel](model: type[M], path: Path, raw: Any) -> M:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'] if part != '[key]') or 'top level'}: "
            f"{error['msg'].removeprefix('Value error, ')}"
            for error in exc.errors(include_url=False)
        )
        raise ConfigError(f"{path}: {problems}") from None


def _read_file_stamp(path: Path) -> tuple[float, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime, info.st_size)


class PolicyFile:
    """policy.json, re-read when it changes.

    A stat is cheap and a parse is not, so only a moved mtime or size triggers
    one. An edit that will not parse keeps the last good policy: an empty one
    would either gate nothing or refuse everything.
    """

    def __init__(self, path: Path, servers: frozenset[str]) -> None:
        self.path = path
        self._servers = servers
        self._policy: Policy | None = None
        self._stamp: tuple[float, int] | None = None
        self._complained = False

    def read(self) -> Policy:
        stamp = _read_file_stamp(self.path)
        if self._policy is not None and stamp == self._stamp:
            return self._policy
        try:
            policy = Policy.load(self.path, self._servers)
        except ConfigError as exc:
            if self._policy is None:
                raise
            if not self._complained:
                self._complained = True
                logger.warning(f"{self.path} is unusable ({exc}); keeping the last policy")
            self._stamp = stamp
            return self._policy
        self._complained = False
        self._stamp = stamp
        if self._policy is not None:
            logger.info(f"reloaded {self.path.name}")
        self._policy = policy
        return policy


def read_upstream_tokens(path: Path, servers: dict[str, Server]) -> dict[str, str]:
    """Bearer tokens for the servers whose auth is "token", keyed by server name.

    Read once: each token is built into its server's transport at startup, so
    a changed one takes a restart.
    """
    wanted = sorted(name for name, server in servers.items() if server.auth == AuthMode.TOKEN)
    raw = _read_json_object(path, "see the README") if path.exists() else {}
    for name, token in raw.items():
        if name not in servers:
            raise ConfigError(f"{path}: {name!r} is not a server in config.json")
        if not isinstance(token, str):
            raise ConfigError(f"{path}: the value for {name} must be a token string")
    missing = [name for name in wanted if name not in raw]
    if missing:
        raise ConfigError(f'{path}: no token for {", ".join(missing)} (auth "token")')
    return {name: raw[name] for name in wanted}


def read_upstream_proxy_auth(path: Path) -> tuple[str, str] | None:
    """(user, password) for the upstream proxy, sent as Basic auth.

    Absent, the proxy is asked without credentials.
    """
    try:
        auth = path.read_text("utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    user, sep, password = auth.partition(":")
    if not user or not sep:
        raise ConfigError(f"{path} must hold user:password on one line")
    return user, password


def _write_atomic(path: Path, text: str) -> None:
    """Replace `path` in one step, so a crash mid-write cannot truncate it.

    os.replace is atomic on both POSIX and Windows.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, "utf-8")
    os.replace(tmp, path)


def _write_private(path: Path, text: str) -> None:
    """Write a credential file. The 0600 is best effort — Windows ignores
    POSIX modes, and refusing to start over that would refuse to start at all."""
    _write_atomic(path, text)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def read_secret(path: Path) -> str:
    """Return the control-socket secret, generating it on first run.

    A real credential: whoever reads it can approve the agent's tool calls.
    """
    try:
        existing = path.read_text("utf-8").strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    token = secrets.token_urlsafe(32)
    _write_private(path, token + "\n")
    return token


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class SandboxTokens:
    """Which sandbox a bearer token belongs to.

    Only hashes are stored, so the file is harmless to read and can be re-read
    whenever it changes: a token issued while the daemon runs works at once.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._hashes: dict[str, str] = {}
        self._stamp: tuple[float, int] | None = None

    def _read_hashes(self) -> dict[str, str]:
        stamp = _read_file_stamp(self.path)
        if stamp != self._stamp:
            self._stamp = stamp
            try:
                raw = json.loads(self.path.read_text("utf-8")) if stamp else {}
            except (OSError, json.JSONDecodeError) as exc:
                # Not the last good copy, unlike the policy: a revoked token
                # must not keep working because the file got mangled after.
                logger.warning(f"cannot read {self.path} ({exc}); refusing every sandbox")
                raw = {}
            self._hashes = {
                name: digest
                for name, digest in (raw.items() if isinstance(raw, dict) else ())
                if isinstance(digest, str)
            }
        return self._hashes

    def find_sandbox(self, token: str) -> str | None:
        digest = _hash_token(token)
        found = None
        for name, stored in self._read_hashes().items():
            # compare_digest over every entry, so timing says nothing about
            # which one (if any) matched.
            if hmac.compare_digest(stored, digest):
                found = name
        return found

    def issue(self, sandbox: str) -> str:
        """Mint a token for `sandbox`, replacing any earlier one."""
        token = secrets.token_urlsafe(32)
        hashes = dict(self._read_hashes())
        hashes[sandbox] = _hash_token(token)
        _write_private(self.path, json.dumps(hashes, indent=2, sort_keys=True))
        return token


class DecisionStore:
    """Stored answers, keyed by (sandbox, server, tool).

    The server is part of the key on purpose. Tool names are not unique across
    MCP servers — `get_issue` exists in both Linear and GitHub — so keying on
    the name alone would let an answer given about one server silently apply to
    another.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._warned = False

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:
            # Never fail open on an unreadable store: no stored permissions
            # means everything gets asked about, which is the safe direction.
            # Said once per spell of trouble, because this runs on every call.
            if not self._warned:
                self._warned = True
                logger.warning(f"cannot read {self.path} ({exc}); asking about everything")
            return {}
        self._warned = False
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, Any]) -> None:
        _write_atomic(self.path, json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))

    def is_allowed(self, sandbox: str, server: str, tool: str) -> bool:
        return self._read().get(sandbox, {}).get(server, {}).get(tool) == "allow"

    def remember(self, sandbox: str, server: str, tool: str) -> None:
        """Record an "always" answer, merging into whatever is on disk now.

        Re-reading immediately before the write is what keeps edits made by
        hand, while the daemon is up, from being overwritten.
        """
        data = self._read()
        data.setdefault(sandbox, {}).setdefault(server, {})[tool] = "allow"
        self._write(data)

    def forget(self, sandbox: str, server: str, tool: str | None = None) -> int:
        """Drop one stored answer, or every answer for a sandbox/server pair."""
        data = self._read()
        servers = data.get(sandbox)
        if not isinstance(servers, dict) or server not in servers:
            return 0
        tools = servers[server]
        if tool is None:
            removed = len(tools)
            del servers[server]
        else:
            removed = 1 if tools.pop(tool, None) is not None else 0
            if not tools:
                del servers[server]
        if not servers:
            del data[sandbox]
        if removed:
            self._write(data)
        return removed

    def list_entries(self) -> list[dict[str, str]]:
        return [
            {"sandbox": sandbox, "server": server, "tool": tool}
            for sandbox, servers in sorted(self._read().items())
            if isinstance(servers, dict)
            for server, tools in sorted(servers.items())
            if isinstance(tools, dict)
            for tool in sorted(tools)
        ]


class AuditLog:
    """audit.jsonl: one line per call held and per decision taken."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def record(self, event: str, **fields: Any) -> None:
        """Never raises: a full disk must not turn into a stuck call."""
        line = json.dumps({"at": time.time(), "event": event, **fields}, ensure_ascii=False)
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
