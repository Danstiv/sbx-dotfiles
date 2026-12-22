"""config.json, policy.json and the sandbox tokens, read the way the daemon reads them."""

import json

import pytest

from daemon.config import (
    Config,
    ConfigError,
    Policy,
    PolicyFile,
    SandboxTokens,
    read_upstream_tokens,
)

SERVERS = frozenset({"linear", "github"})


def write_policy(path, **overrides):
    body = {"sandboxes": {"sbx": {"servers": ["linear"]}}, "timeout": 300}
    body.update(overrides)
    path.write_text(json.dumps(body), "utf-8")


def write_config(path, **overrides):
    body = {"servers": {"linear": {"url": "https://mcp.linear.app/mcp"}}}
    body.update(overrides)
    path.write_text(json.dumps(body), "utf-8")


def test_an_edit_takes_effect_without_a_restart(tmp_path):
    path = tmp_path / "policy.json"
    write_policy(path)
    policy = PolicyFile(path, SERVERS)
    assert not policy.read().may_use("sbx", "github")

    write_policy(path, sandboxes={"sbx": {"servers": ["linear", "github"]}})
    assert policy.read().may_use("sbx", "github")


def test_an_unchanged_file_is_not_reparsed(tmp_path):
    path = tmp_path / "policy.json"
    write_policy(path)
    policy = PolicyFile(path, SERVERS)
    first = policy.read()
    assert policy.read() is first  # same object: no parse, no allocation


def test_a_broken_edit_keeps_the_last_good_policy(tmp_path, caplog):
    """Mid-edit garbage must not gate nothing, nor refuse everything."""
    path = tmp_path / "policy.json"
    write_policy(path)
    policy = PolicyFile(path, SERVERS)
    good = policy.read()

    path.write_text("{ half-typed", "utf-8")
    with caplog.at_level("WARNING"):
        assert policy.read() == good
    assert len(caplog.records) == 1

    write_policy(path, sandboxes={"other": {"servers": []}})
    assert list(policy.read().sandboxes) == ["other"]


def test_a_policy_naming_an_unknown_server_is_refused(tmp_path):
    """A typo would otherwise read as "this sandbox may use nothing"."""
    path = tmp_path / "policy.json"
    write_policy(path, sandboxes={"sbx": {"servers": ["lineer"]}})
    with pytest.raises(ConfigError, match="lineer"):
        Policy.load(path, SERVERS)


def test_a_policy_with_no_sandboxes_is_refused(tmp_path):
    path = tmp_path / "policy.json"
    write_policy(path, sandboxes={})
    with pytest.raises(ConfigError, match="sandboxes"):
        Policy.load(path, SERVERS)


def test_server_names_cannot_hold_an_underscore(tmp_path):
    """`<server>_<tool>` is split at the first underscore."""
    path = tmp_path / "config.json"
    write_config(path, servers={"my_linear": {"url": "https://mcp.linear.app/mcp"}})
    with pytest.raises(ConfigError, match="my_linear"):
        Config.load(path)


def test_upstream_proxy_credentials_stay_out_of_config_json(tmp_path):
    """config.json is the file that gets copied around; the password is not."""
    path = tmp_path / "config.json"
    write_config(path, upstream_proxy="http://user:pw@proxy:3128")
    with pytest.raises(ConfigError, match="upstream_proxy_auth.txt"):
        Config.load(path)

    write_config(path, upstream_proxy="http://proxy:3128")
    assert Config.load(path).upstream_proxy == "http://proxy:3128"


def test_a_token_server_without_a_token_fails_at_startup(tmp_path):
    path = tmp_path / "config.json"
    write_config(path, servers={"github": {"url": "https://api.githubcopilot.com/mcp/", "auth": "token"}})
    config = Config.load(path)
    with pytest.raises(ConfigError, match="github"):
        read_upstream_tokens(config.upstream_tokens_path, config.servers)

    config.upstream_tokens_path.write_text(json.dumps({"github": "pat"}), "utf-8")
    assert read_upstream_tokens(config.upstream_tokens_path, config.servers) == {"github": "pat"}


def test_sandbox_tokens_are_stored_hashed_and_reissue_revokes(tmp_path):
    tokens = SandboxTokens(tmp_path / "sandbox_tokens.json")
    first = tokens.issue("sbx")
    assert first not in (tmp_path / "sandbox_tokens.json").read_text("utf-8")
    assert tokens.find_sandbox(first) == "sbx"

    second = tokens.issue("sbx")
    assert tokens.find_sandbox(second) == "sbx"
    assert tokens.find_sandbox(first) is None


def test_a_mangled_token_file_refuses_everyone(tmp_path, caplog):
    """Unlike the policy, no last good copy: a revoked token must stay revoked."""
    path = tmp_path / "sandbox_tokens.json"
    tokens = SandboxTokens(path)
    token = tokens.issue("sbx")
    path.write_text("{ broken", "utf-8")
    with caplog.at_level("WARNING"):
        assert tokens.find_sandbox(token) is None
