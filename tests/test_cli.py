import logging
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from omgmail.cli import (
    LOG_DATE_FORMAT,
    LOG_FORMAT,
    _build_arg_parser,
    _configure_logging,
    _do_process,
    _do_queue,
    main,
)
from omgmail.db_interface import QueueConfig, build_config, set_config_value, stash_new_mail


def _queue_config(tmp_path: Path) -> QueueConfig:
    return QueueConfig(
        db_path=tmp_path / "queue.sqlite3",
        emergency_dump_path=tmp_path / "emergency_dump.txt",
        lock_file_path=tmp_path / "queue.lock",
    )


def test_config_redacts_passwords_unless_explicitly_requested(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    options = ["--db-path", str(tmp_path / "queue.sqlite3")]
    assert main([*options, "config", "set", "imap.password", "secret"]) == 0
    assert "secret" not in capsys.readouterr().out
    assert main([*options, "config", "list"]) == 0
    assert "imap.password=********" in capsys.readouterr().out
    assert main([*options, "config", "get", "imap.password"]) == 0
    assert capsys.readouterr().out.strip() == "********"
    assert main([*options, "config", "get", "imap.password", "--show-secret"]) == 0
    assert capsys.readouterr().out.strip() == "secret"


def test_pull_rejects_missing_or_invalid_configuration(tmp_path: Path) -> None:
    options = ["--db-path", str(tmp_path / "queue.sqlite3")]
    assert main([*options, "pull"]) == 1
    assert main([*options, "config", "set", "pop3.host", "example.com"]) == 0
    assert main([*options, "config", "set", "pop3.user", "user"]) == 0
    assert main([*options, "config", "set", "pop3.password", "secret"]) == 0
    assert main([*options, "config", "set", "pop3.delete-after-pull", "maybe"]) == 0
    assert main([*options, "pull"]) == 1


def test_process_returns_without_imap_config_when_queue_is_empty(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)

    assert _do_process(config) == 0


def test_configure_logging_uses_datestamped_format(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    pkg_logger = logging.getLogger("omgmail")
    original_handlers = pkg_logger.handlers[:]
    pkg_logger.handlers.clear()
    try:
        _configure_logging(level=logging.WARNING)
        assert pkg_logger.level == logging.WARNING
        assert len(pkg_logger.handlers) == 1
        handler = pkg_logger.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        fmt = handler.formatter
        assert fmt is not None
        assert fmt._fmt == LOG_FORMAT
        assert fmt.datefmt == LOG_DATE_FORMAT
    finally:
        pkg_logger.handlers[:] = original_handlers


def test_process_logs_message_context_for_upload_failures(
    tmp_path: Path,
    monkeypatch,
    caplog,
) -> None:  # type: ignore[no-untyped-def]
    config = _queue_config(tmp_path)
    raw_message = (
        b"From: Sender Example <sender@example.com>\n"
        b"Date: Thu, 16 Apr 2026 12:34:56 +0000\n"
        b"Subject: Upload Failure \xe2\x80\x94 urgent\n"
        b"\n"
        b"Body\n"
    )
    assert stash_new_mail(config, raw_message) == 0

    set_config_value(config, "imap.host", "imap.example.com")
    set_config_value(config, "imap.user", "user")
    set_config_value(config, "imap.password", "secret")

    @contextmanager
    def fake_with_configured_imap(self):  # type: ignore[no-untyped-def]
        yield object()

    def fail_upload(*args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        raise RuntimeError("simulated upload failure")

    monkeypatch.setattr(
        "omgmail.cli.OMGMailIMAPConfig.with_configured_imap",
        fake_with_configured_imap,
    )
    monkeypatch.setattr("omgmail.cli.upload_mail_record", fail_upload)

    caplog.set_level(logging.INFO, logger="omgmail")

    assert _do_process(config) == 0

    assert "Processed batch: total=1, succeeded=0, failed=1" in caplog.text
    assert "Processing failed for mail id=1" in caplog.text
    assert "Sender Example <sender@example.com>" in caplog.text
    assert "Upload Failure" in caplog.text
    assert "simulated upload failure" in caplog.text


def test_queue_displays_mail_with_unknown_8bit_headers(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:  # type: ignore[no-untyped-def]
    config = _queue_config(tmp_path)
    raw_message = (
        b"From: Sender Example <sender@example.com>\n"
        b"Date: Thu, 16 Apr 2026 12:34:56 +0000\n"
        b"Subject: Queue Summary \xe2\x80\x94 visible\n"
        b"\n"
        b"Body\n"
    )
    assert stash_new_mail(config, raw_message) == 0
    monkeypatch.setattr(
        "omgmail.cli.shutil.get_terminal_size", lambda fallback: os.terminal_size((200, 20))
    )

    assert _do_queue(config) == 0

    output = capsys.readouterr().out
    assert "Sender Example" in output
    assert "Queue Summary" in output
    assert "Total messages in queue: 1" in output


def test_profile_moves_default_paths_into_profile_subdirectory(monkeypatch, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    base = tmp_path / ".local" / "state" / "omgmail"

    default_config = build_config(_build_arg_parser().parse_args(["queue"]))
    assert default_config.db_path == base / "queue.sqlite3"
    assert default_config.emergency_dump_path == base / "emergency_dump.txt"
    assert default_config.lock_file_path == base / "queue.lock"

    profile_config = build_config(_build_arg_parser().parse_args(["--profile", "alice", "queue"]))
    assert profile_config.db_path == base / "alice" / "queue.sqlite3"
    assert profile_config.emergency_dump_path == base / "alice" / "emergency_dump.txt"
    assert profile_config.lock_file_path == base / "alice" / "queue.lock"


def test_explicit_paths_override_profile_defaults(monkeypatch, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    args = _build_arg_parser().parse_args(
        ["--profile", "alice", "--db-path", str(tmp_path / "custom.sqlite3"), "queue"]
    )
    config = build_config(args)
    assert config.db_path == tmp_path / "custom.sqlite3"
    assert config.lock_file_path == (
        tmp_path / ".local" / "state" / "omgmail" / "alice" / "queue.lock"
    )


@pytest.mark.parametrize("name", ["", ".", "..", "../evil", "a/b", "-x", ".hidden"])
def test_invalid_profile_names_are_rejected(name: str) -> None:
    with pytest.raises(SystemExit):
        _build_arg_parser().parse_args(["--profile", name, "queue"])
