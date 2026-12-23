import argparse
import email
import logging
import shutil
import sys
from collections.abc import Sequence
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from . import __version__
from .db_interface import (
    MailRecord,
    ProcessorAlreadyRunningError,
    QueueConfig,
    build_config,
    default_db_path,
    default_emergency_dump_path,
    default_lock_file_path,
    delete_config_value,
    get_config_value,
    get_imap_config_from_db,
    has_pending_mail,
    iterate_queue,
    list_config_values,
    set_config_value,
    stash_new_mail,
    validate_profile_name,
)
from .imap_interface import OMGMailIMAPConfig, upload_mail_record
from .pop3_interface import OMGMailPOP3Config, pull_mail

LOGGER = logging.getLogger(__name__)
LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _profile_name(value: str) -> str:
    try:
        return validate_profile_name(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Store incoming mail in a SQLite queue and process it later."
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"OMGmail {__version__}",
    )
    parser.add_argument(
        "--profile",
        type=_profile_name,
        metavar="NAME",
        help=(
            "Use a named profile: default file locations move into a NAME "
            f"subdirectory (e.g. {default_db_path('NAME')})"
        ),
    )
    parser.add_argument(
        "--db-path",
        help=f"SQLite queue DB path (default: {default_db_path()})",
    )
    parser.add_argument(
        "--emergency-dump",
        help=(
            "Emergency fallback file when DB writes fail "
            f"(default: {default_emergency_dump_path()})"
        ),
    )
    parser.add_argument(
        "--lock-file",
        help=f"Processor lock file path (default: {default_lock_file_path()})",
    )
    parser.add_argument(
        "--busy-timeout-ms",
        type=int,
        default=30_000,
        help="SQLite busy timeout in milliseconds (default: %(default)s)",
    )
    parser.add_argument(
        "--log-level",
        choices=["debug", "info", "warning", "error"],
        default="info",
        help="Minimum log level (default: %(default)s)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("ingest", help="Read a message from stdin and queue it")
    subparsers.add_parser("pull", help="Pull messages from POP3 into the queue")
    subparsers.add_parser("process", help="Process a batch of queued messages")
    subparsers.add_parser("queue", help="Print a summary table of queued messages")

    # Config subcommands
    config_parser = subparsers.add_parser("config", help="Manage configuration")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)

    config_subparsers.add_parser("list", help="List all configuration values")

    get_parser = config_subparsers.add_parser("get", help="Get a configuration value")
    get_parser.add_argument("key", help="Configuration key (e.g., 'imap.host')")
    get_parser.add_argument("--show-secret", action="store_true", help="Show a password value")

    set_parser = config_subparsers.add_parser("set", help="Set a configuration value")
    set_parser.add_argument("key", help="Configuration key (e.g., 'imap.host')")
    set_parser.add_argument("value", help="Configuration value")

    delete_parser = config_subparsers.add_parser("delete", help="Delete a configuration value")
    delete_parser.add_argument("key", help="Configuration key (e.g., 'imap.host')")

    return parser


def _decode_mail_header(value: str | None) -> str:
    if not value:
        return ""

    decoded_parts: list[str] = []
    for part, encoding in decode_header(value):
        if isinstance(part, bytes):
            try:
                decoded_parts.append(part.decode(encoding or "utf-8", errors="replace"))
            except LookupError:
                decoded_parts.append(part.decode("utf-8", errors="replace"))
        else:
            decoded_parts.append(part)
    return "".join(decoded_parts).replace("\r", " ").replace("\n", " ").strip()


def _truncate_to_width(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def _sender_from_header(from_header: str | None) -> str:
    decoded = _decode_mail_header(from_header)
    name, address = parseaddr(decoded)
    if name and address:
        return f"{name} <{address}>"
    if address:
        return address
    return decoded or "(unknown sender)"


def _sent_date_from_header(date_header: str | None, fallback: str) -> str:
    decoded = _decode_mail_header(date_header)
    if not decoded:
        return fallback
    try:
        parsed = parsedate_to_datetime(decoded)
    except (TypeError, ValueError, OverflowError):
        return fallback
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _mail_summary_from_record(mail: MailRecord) -> tuple[str, str, str]:
    message = email.message_from_bytes(mail.raw_content)
    sender = _sender_from_header(message.get("From"))
    sent_date = _sent_date_from_header(message.get("Date"), mail.received_at)
    subject = _decode_mail_header(message.get("Subject")) or "(no subject)"
    return sender, sent_date, subject


def _do_ingest(queue_config: QueueConfig) -> int:
    return stash_new_mail(queue_config)


def _do_pull(queue_config: QueueConfig) -> int:
    try:
        stored = list_config_values(queue_config)
        host = stored["pop3.host"]
        user = stored["pop3.user"]
        password = stored["pop3.password"]
        port = int(stored.get("pop3.port", "995"))
        delete = stored.get("pop3.delete-after-pull", "false").lower()
        if not host or not user or not password or not 1 <= port <= 65535:
            raise ValueError("POP3 configuration is incomplete or invalid")
        if delete not in ("true", "false"):
            raise ValueError("pop3.delete-after-pull must be true or false")
        config = OMGMailPOP3Config(host, port, user, password, delete == "true")
        count = pull_mail(queue_config, config)
    except Exception as exc:
        LOGGER.error("POP3 pull failed: %s", exc)
        return 1
    LOGGER.info("Queued %d POP3 message(s).", count)
    return 0


def _configure_logging(level: int = logging.INFO) -> None:
    """Configure the 'omgmail' package logger.

    All module loggers (e.g. omgmail.cli, omgmail.imap_interface) are children
    of this logger and inherit its level and handlers.
    """
    pkg_logger = logging.getLogger("omgmail")
    pkg_logger.setLevel(level)
    if not pkg_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT))
        pkg_logger.addHandler(handler)


def _do_process(queue_config: QueueConfig) -> int:

    if not has_pending_mail(queue_config):
        LOGGER.debug("Queue is empty; nothing to process.")
        return 0

    try:
        stored = get_imap_config_from_db(queue_config)
    except KeyError as e:
        LOGGER.error(f"Missing required IMAP config value: {e}")
        return 1
    except Exception as e:
        LOGGER.error(f"Failed to read IMAP config from DB: {e}")
        return 1

    imap_config = None
    if stored["host"]:
        imap_config = OMGMailIMAPConfig(
            imap_host=stored["host"],
            imap_port=int(stored["port"]) if stored["port"] else 993,
            imap_user=stored["user"],
            imap_password=stored["password"],
            imap_mailbox=stored["mailbox"],
            imap_mailbox_header=stored["mailbox_header"],
        )

    if not imap_config:
        LOGGER.error("IMAP configuration is required")
        return 1

    try:

        def processor(mail: MailRecord, imap_session: Any) -> None:
            sender, sent_date, subject = _mail_summary_from_record(mail)
            LOGGER.info(
                f"Processing mail id={mail.id} date={sent_date} from={sender} subject={subject}"
            )
            try:
                upload_mail_record(mail, imap_config, imap=imap_session)
            except Exception:
                LOGGER.exception(
                    "Processing failed for mail id=%s date=%s from=%s subject=%s",
                    mail.id,
                    sent_date,
                    sender,
                    subject,
                )
                raise

        with imap_config.with_configured_imap() as imap_session:
            result = iterate_queue(
                queue_config,
                readonly=False,
                processor=processor,
                processor_baton=imap_session,
            )
    except ProcessorAlreadyRunningError:
        LOGGER.warning("Another processor instance is already running; exiting.")
        return 0

    LOGGER.info(
        f"Processed batch: total={result.total}, succeeded={result.succeeded}, "
        f"failed={result.failed}"
    )
    return 0


def _do_queue(queue_config: QueueConfig) -> int:
    terminal_width = shutil.get_terminal_size(fallback=(100, 20)).columns
    id_width = 4
    from_width = 22
    date_width = 19
    mark_width = 20
    error_width = 24

    header = (
        f"{'ID':>{id_width}}  "
        f"{'FROM':<{from_width}}  "
        f"{'QUEUED':<{date_width}}  "
        f"{'LAST TRY':<{mark_width}}  "
        f"{'ERROR':<{error_width}}  "
        "SUBJECT"
    )
    print(_truncate_to_width(header, terminal_width))

    def processor(mail: MailRecord, _: Any) -> None:
        sender, sent_date, subject = _mail_summary_from_record(mail)
        processing_mark = (mail.processing_mark or "").replace("T", " ")[:mark_width]
        processing_error = mail.processing_error or ""
        line = (
            f"{mail.id:>{id_width}}  "
            f"{_truncate_to_width(sender, from_width):<{from_width}}  "
            f"{sent_date:<{date_width}}  "
            f"{_truncate_to_width(processing_mark, mark_width):<{mark_width}}  "
            f"{_truncate_to_width(processing_error, error_width):<{error_width}}  "
            f"{subject}"
        )
        print(_truncate_to_width(line, terminal_width))

    result = iterate_queue(queue_config, readonly=True, processor=processor)
    print(f"\nTotal messages in queue: {result.total}")
    return 0


def _do_config(queue_config: QueueConfig, args: argparse.Namespace) -> int:
    if args.config_command == "list":
        values = list_config_values(queue_config)
        if not values:
            print("No configuration values set.")
            return 0
        for key, value in sorted(values.items()):
            print(f"{key}={'********' if key.lower().endswith('.password') else value}")
        return 0

    if args.config_command == "get":
        value = get_config_value(queue_config, args.key) or ""
        if not value:
            print(f"No value set for '{args.key}'", file=sys.stderr)
            return 1
        print(
            "********" if args.key.lower().endswith(".password") and not args.show_secret else value
        )
        return 0

    if args.config_command == "set":
        set_config_value(queue_config, args.key, args.value)
        value = "********" if args.key.lower().endswith(".password") else args.value
        print(f"Set {args.key}={value}")
        return 0

    if args.config_command == "delete":
        delete_config_value(queue_config, args.key)
        print(f"Deleted {args.key}")
        return 0

    print(f"Unknown config command: {args.config_command}", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    queue_config = build_config(args)
    _configure_logging(level=getattr(logging, args.log_level.upper()))

    if args.command == "ingest":
        return _do_ingest(queue_config)

    if args.command == "pull":
        return _do_pull(queue_config)

    if args.command == "process":
        return _do_process(queue_config)

    if args.command == "queue":
        return _do_queue(queue_config)

    if args.command == "config":
        return _do_config(queue_config, args)

    parser.error(f"Unknown command: {args.command}")
    return 2
