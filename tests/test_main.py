import io
import runpy
import signal
from unittest.mock import Mock

import pytest


def write_config(tmp_path):
    config = tmp_path / "s3auth.conf"
    config.write_text(
        "AccessKeyId = key\n"
        "SecretAccessKey = secret\n"
        "Region = eu-west-1\n"
    )
    return config


def test_main_runs_method_with_explicit_config(
        s3, tmp_path, monkeypatch, capsys):
    config = write_config(tmp_path)
    monkeypatch.setattr(s3.sys, "argv", ["s3", str(config)])
    monkeypatch.setattr(s3.sys, "stdin", io.StringIO(""))
    signal_handler = Mock()
    monkeypatch.setattr(s3.signal, "signal", signal_handler)

    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(s3.__file__), run_name="__main__")

    assert raised.value.code == 0
    signal_handler.assert_called_once()
    assert signal_handler.call_args.args[0] == signal.SIGINT
    assert capsys.readouterr().out.startswith("100 Capabilities\n")


def test_main_sigint_handler_exits_with_conventional_status(
        s3, tmp_path, monkeypatch):
    config = write_config(tmp_path)
    monkeypatch.setattr(s3.sys, "argv", ["s3", str(config)])
    monkeypatch.setattr(s3.sys, "stdin", io.StringIO(""))
    handlers = {}
    monkeypatch.setattr(
        s3.signal,
        "signal",
        lambda number, handler: handlers.update({number: handler}),
    )
    exit_call = Mock()
    monkeypatch.setattr(s3.os, "_exit", exit_call)

    with pytest.raises(SystemExit):
        runpy.run_path(str(s3.__file__), run_name="__main__")

    handlers[signal.SIGINT]()
    exit_call.assert_called_once_with(128 + signal.SIGINT)


def test_main_uses_default_config_when_argument_is_not_a_file(
        s3, tmp_path, monkeypatch):
    monkeypatch.setattr(s3.sys, "argv", ["s3", str(tmp_path / "missing")])
    monkeypatch.setattr(s3.sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(s3.signal, "signal", Mock())
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)

    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(s3.__file__), run_name="__main__")

    assert raised.value.code == 0


def test_main_exits_cleanly_on_keyboard_interrupt(
        s3, tmp_path, monkeypatch):
    class InterruptedInput:
        def readline(self):
            raise KeyboardInterrupt

    config = write_config(tmp_path)
    monkeypatch.setattr(s3.sys, "argv", ["s3", str(config)])
    monkeypatch.setattr(s3.sys, "stdin", InterruptedInput())
    monkeypatch.setattr(s3.signal, "signal", Mock())

    namespace = runpy.run_path(str(s3.__file__), run_name="__main__")

    assert namespace["config"] == str(config)
