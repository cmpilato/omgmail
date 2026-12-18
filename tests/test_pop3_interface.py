import poplib
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from omgmail.db_interface import QueueConfig, count_queue_rows, iterate_queue
from omgmail.pop3_interface import OMGMailPOP3Config, pull_mail


@pytest.fixture
def queue_config(tmp_path: Path) -> QueueConfig:
    return QueueConfig(tmp_path / "queue.sqlite3", tmp_path / "dump", tmp_path / "lock")


@pytest.fixture
def session(monkeypatch) -> MagicMock:  # type: ignore[no-untyped-def]
    server = MagicMock()
    server.uidl.return_value = (b"+OK", [b"1 first", b"2 second"], 0)
    server.retr.side_effect = lambda number: (b"+OK", [b"Subject: mail", str(number).encode()], 0)
    monkeypatch.setattr("omgmail.pop3_interface.poplib.POP3_SSL", MagicMock(return_value=server))
    return server


def test_pull_keeps_messages_and_suppresses_duplicates(
    queue_config: QueueConfig, session: MagicMock
) -> None:
    config = OMGMailPOP3Config("pop.example.com", 995, "user", "secret")
    assert pull_mail(queue_config, config) == 2
    assert count_queue_rows(queue_config) == 2
    session.dele.assert_not_called()
    session.retr.reset_mock()
    iterate_queue(queue_config)
    assert pull_mail(queue_config, config) == 0
    session.retr.assert_not_called()
    assert count_queue_rows(queue_config) == 0
    session.quit.assert_called()


def test_delete_retries_seen_messages_after_failed_quit(
    queue_config: QueueConfig, session: MagicMock
) -> None:
    config = OMGMailPOP3Config("pop.example.com", 995, "user", "secret", True)
    session.quit.side_effect = [poplib.error_proto("disconnected"), b"+OK"]
    with pytest.raises(poplib.error_proto):
        pull_mail(queue_config, config)
    assert count_queue_rows(queue_config) == 2
    session.retr.reset_mock()
    session.dele.reset_mock()
    assert pull_mail(queue_config, config) == 0
    session.retr.assert_not_called()
    assert [call.args for call in session.dele.call_args_list] == [(1,), (2,)]
    assert count_queue_rows(queue_config) == 2


def test_queue_failure_does_not_delete_or_commit_pop3_session(
    queue_config: QueueConfig, session: MagicMock, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    def fail(*args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("omgmail.pop3_interface.stash_pop3_mail", fail)
    config = OMGMailPOP3Config("pop.example.com", 995, "user", "secret", True)
    with pytest.raises(sqlite3.OperationalError):
        pull_mail(queue_config, config)
    session.dele.assert_not_called()
    session.quit.assert_not_called()
    session.close.assert_called_once()


@pytest.mark.parametrize("lines", [[b"1 same", b"2 same"], [b"1 first", b"1 second"], [b"bad"]])
def test_invalid_uidl_listing_never_deletes(
    queue_config: QueueConfig, session: MagicMock, lines: list[bytes]
) -> None:
    session.uidl.return_value = (b"+OK", lines, 0)
    config = OMGMailPOP3Config("pop.example.com", 995, "user", "secret", True)
    with pytest.raises(ValueError):
        pull_mail(queue_config, config)
    session.retr.assert_not_called()
    session.dele.assert_not_called()
    session.quit.assert_not_called()
