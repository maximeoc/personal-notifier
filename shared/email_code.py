"""Reads, over IMAP, the verification code a platform e-mails during a login.

Used by monitors/peerberry_monitor.py: from an IP PeerBerry does not know (every
GitHub runner), the login does not return an access_token but an identifier, and a
6-digit code is e-mailed to the account's address. That code is then POSTed back,
so a CI run can log in without anyone typing it.

Configuration (env vars; the SMTP ones are already GitHub secrets for the notification
e-mails, so a Gmail "app password" that serves SMTP also serves IMAP and nothing new is
needed when the platform's code lands in the same mailbox as SMTP_USER):
    IMAP_HOST      default: SMTP_HOST with its "smtp" prefix turned into "imap"
                   (smtp.gmail.com -> imap.gmail.com)
    IMAP_PORT      default 993 (IMAP over SSL)
    IMAP_USER      default SMTP_USER
    IMAP_PASSWORD  default SMTP_PASSWORD
    IMAP_FOLDERS   default "INBOX" (comma separated, e.g. "INBOX,[Gmail]/Spam")
Empty values count as unset (an undefined GitHub secret is passed as "").

Never logs the code nor any e-mail content. Messages are opened with BODY.PEEK, so
they are not marked as read.
"""

import email
import html
import imaplib
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parsedate_to_datetime

log = logging.getLogger("email_code")

# A code is 6 standalone digits. Preferred: the ones right after the word "code";
# otherwise the first 6-digit number that is neither part of a longer token nor a
# CSS colour ("#123456").
_CODE_AFTER_WORD = re.compile(r"\bcode\b\D{0,80}?(?<![\w#])(\d{6})(?![\w])", re.IGNORECASE | re.DOTALL)
_CODE_ANY = re.compile(r"(?<![\w#.,])(\d{6})(?![\w])")


class EmailCodeError(RuntimeError):
    """The code could not be read (IMAP not configured, unreachable, or no matching e-mail in time)."""


def _env(name: str) -> str | None:
    return (os.environ.get(name) or "").strip() or None


def _imap_host() -> str | None:
    host = _env("IMAP_HOST")
    if host:
        return host
    smtp_host = _env("SMTP_HOST")
    if smtp_host and smtp_host.lower().startswith("smtp"):
        return "imap" + smtp_host[len("smtp"):]
    return None


def config() -> dict | None:
    """IMAP settings from the environment, or None if any of host/user/password is missing."""
    host, user, password = _imap_host(), _env("IMAP_USER") or _env("SMTP_USER"), _env("IMAP_PASSWORD") or _env("SMTP_PASSWORD")
    if not (host and user and password):
        return None
    return {"host": host, "port": int(_env("IMAP_PORT") or 993), "user": user, "password": password}


def is_configured() -> bool:
    return config() is not None


def _message_text(msg: Message) -> str:
    """Plain text of a message: text/plain parts if any, else the text/html parts stripped of tags."""
    plain, rich = [], []
    for part in msg.walk():
        if part.get_content_maintype() != "text":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        (plain if part.get_content_subtype() == "plain" else rich).append(text)
    if plain:
        return "\n".join(plain)
    stripped = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", "\n".join(rich))
    return html.unescape(re.sub(r"(?s)<[^>]+>", " ", stripped))


def extract_code(text: str) -> str | None:
    """The 6-digit verification code in `text`, or None."""
    match = _CODE_AFTER_WORD.search(text) or _CODE_ANY.search(text)
    return match.group(1) if match else None


def _message_date(msg: Message) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(msg["Date"])
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _search_folder(conn: imaplib.IMAP4_SSL, folder: str, sender: str, not_before: datetime) -> str | None:
    """Code of the newest message from `sender` sent at or after `not_before`, in `folder`."""
    status, _ = conn.select(f'"{folder}"', readonly=True)
    if status != "OK":
        log.warning("IMAP folder %r could not be opened - skipping it.", folder)
        return None
    since = (not_before - timedelta(days=1)).strftime("%d-%b-%Y")
    status, data = conn.uid("SEARCH", None, "FROM", f'"{sender}"', "SINCE", since)
    if status != "OK" or not data or not data[0]:
        return None
    for uid in reversed(data[0].split()):
        status, fetched = conn.uid("FETCH", uid, "(BODY.PEEK[])")
        if status != "OK" or not fetched or not isinstance(fetched[0], tuple):
            continue
        msg = email.message_from_bytes(fetched[0][1])
        sent_at = _message_date(msg)
        if sent_at is None or sent_at < not_before:
            continue
        code = extract_code(_message_text(msg))
        if code:
            return code
    return None


def fetch_latest_code(sender: str, not_before: datetime, timeout: float = 150.0, poll_interval: float = 5.0) -> str:
    """Poll the mailbox until an e-mail from `sender` (substring of the From header) sent at
    or after `not_before` (timezone-aware) contains a 6-digit code, and return it.
    Raises EmailCodeError on missing configuration, IMAP failure or timeout."""
    settings = config()
    if settings is None:
        raise EmailCodeError(
            "PeerBerry asks for an e-mailed code but no IMAP access is configured: set IMAP_HOST/IMAP_USER/IMAP_PASSWORD "
            "(or SMTP_HOST/SMTP_USER/SMTP_PASSWORD, reused by default) to the mailbox that receives PeerBerry's e-mails."
        )
    folders = [f.strip() for f in (_env("IMAP_FOLDERS") or "INBOX").split(",") if f.strip()]
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            conn = imaplib.IMAP4_SSL(settings["host"], settings["port"], timeout=30)
            try:
                conn.login(settings["user"], settings["password"])
                for folder in folders:
                    code = _search_folder(conn, folder, sender, not_before)
                    if code:
                        log.info("Verification code found in %r (poll %d).", folder, attempt)
                        return code
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
        except (imaplib.IMAP4.error, OSError) as exc:
            raise EmailCodeError(f"IMAP access to {settings['host']} failed: {type(exc).__name__}: {exc}") from exc
        if time.monotonic() + poll_interval > deadline:
            raise EmailCodeError(f"No e-mail from {sender!r} with a verification code arrived within {timeout:.0f}s.")
        time.sleep(poll_interval)
