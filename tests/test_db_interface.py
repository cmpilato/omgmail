import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import omgmail.db_interface as db_interface
from omgmail.db_interface import (
    QueueConfig,
    count_queue_rows,
    has_pending_mail,
    iterate_queue,
    stash_new_mail,
    stash_pop3_mail,
)


def _queue_config(tmp_path: Path) -> QueueConfig:
    return QueueConfig(
        db_path=tmp_path / "queue.sqlite3",
        emergency_dump_path=tmp_path / "emergency_dump.txt",
        lock_file_path=tmp_path / "queue.lock",
    )


def _sample_message(subject: str) -> bytes:
    return (
        f"From: sender@example.com\n"
        f"Date: Thu, 16 Apr 2026 12:34:56 +0000\n"
        f"Subject: {subject}\n"
        "\n"
        "Body\n"
    ).encode("utf-8")


def test_pop3_uidl_is_recorded_with_queue_entry_and_scoped_to_account(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)
    assert stash_pop3_mail(config, "pop.example.com", 995, "alice", b"id", b"message")
    assert not stash_pop3_mail(config, "pop.example.com", 995, "alice", b"id", b"message")
    assert stash_pop3_mail(config, "pop.example.com", 995, "bob", b"id", b"message")
    assert count_queue_rows(config) == 2
    iterate_queue(config)
    assert not stash_pop3_mail(config, "pop.example.com", 995, "alice", b"id", b"message")


def test_pop3_queue_failure_rolls_back_uidl(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)
    db_interface.set_config_value(config, "test", "value")
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("CREATE TRIGGER fail_queue BEFORE INSERT ON queue BEGIN SELECT RAISE(FAIL, 'fail'); END")
    with pytest.raises(sqlite3.IntegrityError):
        stash_pop3_mail(config, "pop.example.com", 995, "alice", b"id", b"message")
    with sqlite3.connect(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM pop3_seen").fetchone() == (0,)


def test_process_deletes_successes_and_keeps_failures_with_error(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)
    assert stash_new_mail(config, _sample_message("ok")) == 0
    assert stash_new_mail(config, _sample_message("fail")) == 0

    def processor(mail, _baton) -> None:  # type: ignore[no-untyped-def]
        if b"Subject: fail" in mail.raw_content:
            raise RuntimeError("processing error")

    result = iterate_queue(config, readonly=False, processor=processor)
    assert result.total == 2
    assert result.succeeded == 1
    assert result.failed == 1
    assert count_queue_rows(config) == 1

    with sqlite3.connect(config.db_path) as conn:
        row = conn.execute(
            "SELECT processing_mark, processing_error FROM queue"
        ).fetchone()

    assert row is not None
    assert row[0]
    assert row[1] == "processing error"

    observed_errors: list[str | None] = []

    def observe(mail, _baton) -> None:  # type: ignore[no-untyped-def]
        observed_errors.append(mail.processing_error)

    iterate_queue(config, readonly=True, processor=observe)
    assert observed_errors == ["processing error"]


def test_has_pending_mail_tracks_queue_presence(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)

    assert has_pending_mail(config) is False

    assert stash_new_mail(config, _sample_message("pending")) == 0
    assert has_pending_mail(config) is True

    iterate_queue(config, readonly=False)
    assert has_pending_mail(config) is False


def test_process_updates_mark_and_error_on_retry(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)
    assert stash_new_mail(config, _sample_message("fail")) == 0

    def fail_first(mail, _baton) -> None:  # type: ignore[no-untyped-def]
        raise RuntimeError("first error")

    first_result = iterate_queue(config, readonly=False, processor=fail_first)
    assert first_result.total == 1
    assert first_result.succeeded == 0
    assert first_result.failed == 1

    with sqlite3.connect(config.db_path) as conn:
        first_row = conn.execute(
            "SELECT processing_mark, processing_error FROM queue"
        ).fetchone()

    assert first_row is not None
    first_mark = first_row[0]
    assert first_mark
    assert first_row[1] == "first error"

    time.sleep(1.1)

    def fail_second(mail, _baton) -> None:  # type: ignore[no-untyped-def]
        raise RuntimeError("second error")

    second_result = iterate_queue(config, readonly=False, processor=fail_second)
    assert second_result.total == 1
    assert second_result.succeeded == 0
    assert second_result.failed == 1

    with sqlite3.connect(config.db_path) as conn:
        second_row = conn.execute(
            "SELECT processing_mark, processing_error FROM queue"
        ).fetchone()

    assert second_row is not None
    assert second_row[0]
    assert second_row[0] != first_mark
    assert second_row[1] == "second error"


@pytest.mark.parametrize(
    ("free_pages", "page_count", "should_vacuum"),
    [(255, 1000, False), (256, 1025, False), (256, 1024, True)],
)
def test_vacuum_thresholds(free_pages: int, page_count: int, should_vacuum: bool) -> None:
    conn = MagicMock(spec=sqlite3.Connection)
    conn.execute.return_value.fetchone.side_effect = [
        (free_pages,),
        (page_count,),
        (4096,),
        (30000,),
    ]

    db_interface._vacuum_if_worthwhile(conn)

    statements = [call.args[0] for call in conn.execute.call_args_list]
    assert ("VACUUM" in statements) is should_vacuum
    if should_vacuum:
        assert statements[-3:] == ["PRAGMA busy_timeout=0", "VACUUM", "PRAGMA busy_timeout=30000"]


def test_process_vacuums_free_pages_and_preserves_failed_mail_and_config(tmp_path: Path) -> None:
    config = _queue_config(tmp_path)
    db_interface.set_config_value(config, "test.key", "kept")
    assert stash_new_mail(config, b"large message\n" + b"x" * (2 * 1024 * 1024)) == 0
    assert stash_new_mail(config, b"keep this message") == 0
    with closing(sqlite3.connect(config.db_path)) as conn:
        before = conn.execute("PRAGMA page_count").fetchone()[0]

    def processor(mail, _baton) -> None:  # type: ignore[no-untyped-def]
        if mail.raw_content == b"keep this message":
            raise RuntimeError("keep")

    result = iterate_queue(config, processor=processor)

    assert (result.total, result.succeeded, result.failed) == (2, 1, 1)
    with closing(sqlite3.connect(config.db_path)) as conn:
        after = conn.execute("PRAGMA page_count").fetchone()[0]
        assert conn.execute("SELECT raw_content, processing_error FROM queue").fetchall() == [
            (b"keep this message", "keep")
        ]
        assert conn.execute("SELECT value FROM config WHERE key='test.key'").fetchone() == ("kept",)
    assert after < before // 2


def test_readonly_and_failed_processing_do_not_vacuum(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    config = _queue_config(tmp_path)
    assert stash_new_mail(config, b"x" * (2 * 1024 * 1024)) == 0
    vacuum = MagicMock()
    monkeypatch.setattr(db_interface, "_vacuum_if_worthwhile", vacuum)

    def fail(mail, _baton) -> None:  # type: ignore[no-untyped-def]
        raise RuntimeError("failed")

    iterate_queue(config, readonly=True)
    iterate_queue(config, processor=fail)

    vacuum.assert_not_called()
    assert count_queue_rows(config) == 1


def test_vacuum_busy_is_logged_without_losing_processed_mail(
    tmp_path: Path, monkeypatch, caplog
) -> None:  # type: ignore[no-untyped-def]
    config = _queue_config(tmp_path)
    assert stash_new_mail(config, b"x" * (2 * 1024 * 1024)) == 0
    vacuum = db_interface._vacuum_if_worthwhile

    def vacuum_with_writer(conn: sqlite3.Connection) -> None:
        with closing(sqlite3.connect(config.db_path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            vacuum(conn)
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == config.busy_timeout_ms
            writer.rollback()

    monkeypatch.setattr(db_interface, "_vacuum_if_worthwhile", vacuum_with_writer)
    caplog.set_level(logging.WARNING, logger="omgmail.db_interface")

    result = iterate_queue(config)

    assert (result.total, result.succeeded, result.failed) == (1, 1, 0)
    assert count_queue_rows(config) == 0
    assert "Could not vacuum queue database after processing." in caplog.text
    assert "database is locked" in caplog.text
