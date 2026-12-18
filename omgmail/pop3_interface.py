import poplib
import ssl
from dataclasses import dataclass

from .db_interface import QueueConfig, has_seen_pop3_mail, stash_pop3_mail


@dataclass(frozen=True)
class OMGMailPOP3Config:
    host: str
    port: int
    user: str
    password: str
    delete_after_pull: bool = False


def pull_mail(queue_config: QueueConfig, config: OMGMailPOP3Config) -> int:
    session = poplib.POP3_SSL(
        config.host, config.port, timeout=60, context=ssl.create_default_context()
    )
    try:
        session.user(config.user)
        session.pass_(config.password)
        _, lines, _ = session.uidl()
        messages: list[tuple[int, bytes]] = []
        numbers: set[int] = set()
        uidls: set[bytes] = set()
        for line in lines:
            parts = line.split()
            if len(parts) != 2 or not parts[0].isdigit():
                raise ValueError("Invalid POP3 UIDL response")
            number, uidl = int(parts[0]), parts[1]
            if number <= 0 or number in numbers or uidl in uidls:
                raise ValueError("Invalid POP3 UIDL response")
            numbers.add(number)
            uidls.add(uidl)
            messages.append((number, uidl))

        queued = 0
        for number, uidl in messages:
            if not has_seen_pop3_mail(queue_config, config.host, config.port, config.user, uidl):
                _, content, _ = session.retr(number)
                raw_message = b"\r\n".join(content) + b"\r\n"
                if stash_pop3_mail(
                    queue_config, config.host, config.port, config.user, uidl, raw_message
                ):
                    queued += 1
            if config.delete_after_pull:
                session.dele(number)
        session.quit()
        return queued
    finally:
        session.close()
