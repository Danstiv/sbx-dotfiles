"""Background start and stop, driven the way a person would drive them.

Nothing is stubbed: `main(["start"])` really starts a second process, and the
assertions are the same ones the operator makes — does the control port answer,
and does it stop answering.
"""

import asyncio
import json
import logging
import socket
from pathlib import Path

from daemon.config import Config
from daemon.main import is_not_shutdown_cancel, main

from .upstream import find_free_port


def write_config(root: Path) -> Config:
    (root / "config.json").write_text(json.dumps({
        "listen": {"port": find_free_port()},
        "control": {"port": find_free_port()},
        "servers": {"linear": {"url": "https://mcp.linear.app/mcp", "auth": "none"}},
    }), "utf-8")
    config = Config.load(root / "config.json")
    config.policy_path.write_text(json.dumps({
        "sandboxes": {"sbx": {"servers": ["linear"]}},
    }), "utf-8")
    return config


def answering(config: Config) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", config.control.port), 0.3):
            return True
    except OSError:
        return False


def test_start_and_stop(tmp_path):
    config = write_config(tmp_path)
    argv = ["--config", str(tmp_path / "config.json")]

    assert main([*argv, "status"]) == 1  # nothing there yet
    try:
        assert main([*argv, "start"]) == 0
        assert answering(config)
        assert main([*argv, "status"]) == 0
        assert config.pid_path.exists()
        # Started detached, so it must have outlived the call that started it.
        assert main([*argv, "start"]) == 0  # idempotent, not a second copy
        pid = config.pid_path.read_text("utf-8")
        # A foreground copy cannot bind the port, and must leave the running
        # daemon's pid in place for `stop`.
        assert main([*argv, "run"]) == 1
        assert config.pid_path.read_text("utf-8") == pid
    finally:
        assert main([*argv, "stop"]) == 0

    assert not answering(config)
    assert not config.pid_path.exists()
    assert main([*argv, "stop"]) == 0  # stopping a stopped daemon is fine


def test_start_reports_a_daemon_that_dies(tmp_path, capsys):
    config = write_config(tmp_path)
    config.policy_path.write_text(json.dumps({"sandboxes": {}}), "utf-8")

    assert main(["--config", str(tmp_path / "config.json"), "start"]) == 1
    # The reason is in the log, and the log's tail is on stderr.
    assert "sandboxes" in capsys.readouterr().err
    assert not config.pid_path.exists()


def test_stop_clears_a_stale_pidfile(tmp_path):
    config = write_config(tmp_path)
    config.pid_path.write_text("999999\n", "utf-8")

    assert main(["--config", str(tmp_path / "config.json"), "stop"]) == 0
    assert not config.pid_path.exists()


def test_a_request_cancelled_at_shutdown_logs_no_traceback():
    """Every stop cancels the stream a client holds open; that is not an error."""
    def make_record(exc: BaseException) -> logging.LogRecord:
        return logging.LogRecord(
            "uvicorn.error", logging.ERROR, __file__, 0, "Exception in ASGI application",
            None, (type(exc), exc, None),
        )

    assert not is_not_shutdown_cancel(make_record(asyncio.CancelledError()))
    assert is_not_shutdown_cancel(make_record(RuntimeError("a real bug")))
