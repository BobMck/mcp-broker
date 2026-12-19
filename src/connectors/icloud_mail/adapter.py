"""
iCloud Mail MCP Connector

Native connector for the owner's iCloud mailbox over IMAP (imap.mail.me.com:993,
implicit TLS with certificate + hostname verification). auth_mode="none": the
credential is an Apple app-specific password, fetched at call time from GCP Secret
Manager with the VM service account's metadata token and held only in memory —
never written to .env, disk, logs, tool results or error messages.

Draft-only by construction — this connector can never send mail:
- four read tools (list folders, list/search message headers, get one message) plus
  create_draft, whose only write is one IMAP APPEND to the Drafts folder. The owner
  reviews and sends drafts from their own mail app.
- no mail-sending library or host appears anywhere in the broker, and no send, reply,
  forward, flag, move or delete tools exist (tests/test_icloud_mail_connector.py fails
  if that changes).
- every mailbox is opened with EXAMINE (server-enforced read-only session) and
  every fetch uses BODY.PEEK, so reading a message never marks it as read.
- IMAP host/port and the drafts folder are never tool parameters.

No message data is logged: every failure surfaces as a fixed, sanitized message
raised `from None`, so neither server text nor search terms reach the dispatcher's
exception log.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime
import email
import email.policy
import email.utils
import functools
import imaplib
import json
import os
import re
import ssl
import time
from collections.abc import Callable
from email.headerregistry import BaseHeader, HeaderRegistry, UnstructuredHeader
from email.message import EmailMessage, Message, MIMEPart
from html.parser import HTMLParser
from typing import Any, TypeVar

import httpx

from broker.connectors.native import NativeConnector, NativeToolMeta, native_tool
from broker.models.connector_config import ConnectorMeta

T = TypeVar("T")

# === CONSTANTS ===

_IMAP_HOST = "imap.mail.me.com"
_IMAP_PORT = 993
_IMAP_TIMEOUT = 30.0

# Link-local metadata address (same as the gcp connector): the broker runs in a
# docker bridge network where metadata.google.internal may not resolve.
_METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
_SM_ACCESS_URL = "https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access"
_USERNAME_SECRET = "icloud-mail-username"  # noqa: S105 -- a Secret Manager secret name, not a credential
_PASSWORD_SECRET = "icloud-mail-app-password"  # noqa: S105 -- a Secret Manager secret name, not a password

_HTTP_TIMEOUT = 30.0
_HTTP_OK = 200
_TOKEN_SAFETY_WINDOW = 60  # seconds of remaining life below which we refresh
_CREDS_TTL = 3600  # re-read Secret Manager hourly so a rotated password is picked up

_LIMIT_DEFAULT = 20
_LIMIT_MAX = 50
_UID_MAX = 2**32 - 1
_BODY_MAX_CHARS = 50_000
_SUBJECT_MAX_CHARS = 500
_RECIPIENTS_MAX = 50  # per header (To, Cc, Bcc)

_HEADER_FETCH = (
    "(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)])"
)
_FULL_FETCH = "(UID FLAGS RFC822.SIZE BODY.PEEK[])"
_REPLY_FETCH = "(UID BODY.PEEK[HEADER.FIELDS (SUBJECT MESSAGE-ID REFERENCES IN-REPLY-TO)])"
_DRAFT_FLAGS = "(\\Draft \\Seen)"

# Printable ASCII minus `"` and `\`: safe inside an IMAP quoted string with no
# escaping, and blocks CR/LF command injection. iCloud folder names are ASCII
# (modified UTF-7), so the same rule covers mailboxes.
_SAFE_STRING_RE = re.compile(r"[\x20\x21\x23-\x5b\x5d-\x7e]{1,200}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_PROJECT_RE = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_UID_RE = re.compile(rb"\bUID (\d+)")
_SIZE_RE = re.compile(rb"RFC822\.SIZE (\d+)")
_APPENDUID_RE = re.compile(rb"\[APPENDUID \d+ (\d+)\]")
_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (?P<name>.+)')

# Bare ASCII address only: a display name could hide the real recipient on review.
_ADDRESS_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+"
)
_MESSAGE_ID_RE = re.compile(r"<[\x21-\x3b\x3d\x3f-\x7e]{1,900}>")
# Control characters other than tab/CR/LF, and lone surrogates (not encodable as UTF-8).
_UNSAFE_TEXT_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# Text search criteria: tool argument -> IMAP SEARCH key.
_TEXT_CRITERIA = {"sender": "FROM", "recipient": "TO", "subject": "SUBJECT", "body": "BODY"}
_DATE_CRITERIA = {"since": "SINCE", "before": "BEFORE"}
_ALL_CRITERIA = frozenset({*_TEXT_CRITERIA, *_DATE_CRITERIA, "unread"})


class MailToolError(ValueError):
    """A sanitized error whose message is safe for tool results and logs."""


class _LoginFailedError(MailToolError):
    def __init__(self) -> None:
        super().__init__(
            "iCloud login failed — check the app-specific password and username in Secret Manager"
        )


# === VALIDATION (runs before any network traffic) ===


def _safe_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_STRING_RE.fullmatch(value):
        # Never echo the value: validation errors are logged by the dispatcher.
        raise MailToolError(
            f"Invalid {label}: use 1-200 plain ASCII characters without quotes or "
            "backslashes (non-ASCII search isn't supported yet)"
        )
    return value


def _quote(value: str) -> str:
    return f'"{value}"'


def _validate_limit(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _LIMIT_MAX:
        raise MailToolError(f"Invalid limit (expected an integer 1-{_LIMIT_MAX})")
    return limit


def _validate_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise MailToolError(f"Invalid {label} (expected true or false)")
    return value


def _validate_uid(uid: Any) -> int:
    if isinstance(uid, bool) or not isinstance(uid, int) or not 1 <= uid <= _UID_MAX:
        raise MailToolError("Invalid uid (expected a positive integer from list/search results)")
    return uid


def _imap_date(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise MailToolError(f"Invalid {label} date (expected YYYY-MM-DD)")
    try:
        day = datetime.date.fromisoformat(value)
    except ValueError:
        raise MailToolError(f"Invalid {label} date (not a real calendar date)") from None
    # Fixed month names: strftime("%b") is locale-dependent.
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _search_terms(criteria: dict[str, Any]) -> list[str]:
    unknown = set(criteria) - _ALL_CRITERIA
    if unknown:
        raise MailToolError(f"Unknown search criteria: {', '.join(sorted(unknown))}")
    terms: list[str] = []
    for key, imap_key in _TEXT_CRITERIA.items():
        if criteria.get(key) is not None:
            terms += [imap_key, _quote(_safe_string(criteria[key], f"{key} search term"))]
    for key, imap_key in _DATE_CRITERIA.items():
        if criteria.get(key) is not None:
            terms += [imap_key, _imap_date(criteria[key], key)]
    if criteria.get("unread") is not None:
        terms.append("UNSEEN" if _validate_bool(criteria["unread"], "unread") else "SEEN")
    return terms or ["ALL"]


def _validate_addresses(value: Any, label: str) -> list[str]:
    valid = isinstance(value, list) and len(value) <= _RECIPIENTS_MAX
    if not valid or not all(isinstance(a, str) and _ADDRESS_RE.fullmatch(a) for a in value):
        raise MailToolError(
            f"Invalid {label}: use a list of up to {_RECIPIENTS_MAX} plain email addresses, "
            "without display names"
        )
    return value


def _validate_subject(subject: Any) -> str:
    if (
        not isinstance(subject, str)
        or not subject.strip()
        or len(subject) > _SUBJECT_MAX_CHARS
        or subject.splitlines() != [subject]
        or _UNSAFE_TEXT_RE.search(subject)
    ):
        raise MailToolError(
            f"Invalid subject (expected one line of 1-{_SUBJECT_MAX_CHARS} characters)"
        )
    return subject


def _validate_body(body: Any) -> str:
    if not isinstance(body, str) or len(body) > _BODY_MAX_CHARS or _UNSAFE_TEXT_RE.search(body):
        raise MailToolError(
            f"Invalid body (expected plain text up to {_BODY_MAX_CHARS} characters)"
        )
    return body


def _validate_reply_target(value: Any) -> tuple[str, int]:
    if not isinstance(value, dict) or set(value) != {"mailbox", "uid"}:
        raise MailToolError("Invalid in_reply_to (expected an object with mailbox and uid)")
    return _safe_string(value["mailbox"], "in_reply_to mailbox"), _validate_uid(value["uid"])


# === CREDENTIALS (metadata token -> Secret Manager, memory only) ===

_token_cache: dict[str, Any] = {"token": "", "expires_at": 0.0}
_creds_cache: dict[str, Any] = {}


def _project() -> str:
    project = os.environ.get("GCP_PROJECT", "")
    if not _PROJECT_RE.fullmatch(project):
        raise MailToolError("GCP_PROJECT is not configured on the broker")
    return project


async def _metadata_token(client: httpx.AsyncClient) -> str:
    if _token_cache["token"] and time.time() < _token_cache["expires_at"] - _TOKEN_SAFETY_WINDOW:
        return _token_cache["token"]
    response = await client.get(_METADATA_URL, headers={"Metadata-Flavor": "Google"})
    if response.status_code != _HTTP_OK:
        raise MailToolError(f"Metadata server refused a token (HTTP {response.status_code})")
    payload = response.json()
    _token_cache["token"] = payload["access_token"]
    _token_cache["expires_at"] = time.time() + float(payload.get("expires_in", 0))
    return _token_cache["token"]


async def _access_secret(client: httpx.AsyncClient, project: str, name: str, token: str) -> str:
    response = await client.get(
        _SM_ACCESS_URL.format(project=project, name=name),
        headers={"Authorization": f"Bearer {token}"},
    )
    if response.status_code != _HTTP_OK:
        raise MailToolError(f"Secret Manager refused {name} (HTTP {response.status_code})")
    value = base64.b64decode(response.json()["payload"]["data"]).decode("utf-8").strip()
    if not value:
        raise MailToolError(f"Secret {name} is empty")
    return value


async def _credentials() -> tuple[str, str]:
    if _creds_cache and time.time() - _creds_cache["fetched_at"] < _CREDS_TTL:
        return _creds_cache["username"], _creds_cache["password"]
    project = _project()
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            token = await _metadata_token(client)
            username = await _access_secret(client, project, _USERNAME_SECRET, token)
            password = await _access_secret(client, project, _PASSWORD_SECRET, token)
    except httpx.HTTPError:
        raise MailToolError("Could not reach Secret Manager for the iCloud credentials") from None
    _creds_cache.update(username=username, password=password, fetched_at=time.time())
    return username, password


# === IMAP SESSION ===


def _session(username: str, password: str, work: Callable[[imaplib.IMAP4_SSL], T]) -> T:
    """Blocking: connect over verified TLS, log in, run `work`, always log out."""
    conn = imaplib.IMAP4_SSL(
        _IMAP_HOST, _IMAP_PORT, ssl_context=ssl.create_default_context(), timeout=_IMAP_TIMEOUT
    )
    try:
        try:
            conn.login(username, password)
        except imaplib.IMAP4.error:
            raise _LoginFailedError from None
        return work(conn)
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


def _examine(conn: imaplib.IMAP4_SSL, mailbox: str) -> None:
    status, _ = conn.select(_quote(mailbox), readonly=True)  # EXAMINE: read-only session
    if status != "OK":
        raise MailToolError(f"Mailbox not found or not readable: {mailbox}")


async def _with_imap(work: Callable[[imaplib.IMAP4_SSL], T]) -> T:
    username, password = await _credentials()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, functools.partial(_session, username, password, work)
        )
    except _LoginFailedError:
        _creds_cache.clear()  # next call re-reads Secret Manager (e.g. after rotation)
        raise
    except MailToolError:
        raise
    except TimeoutError:
        raise MailToolError("iCloud IMAP timed out") from None
    except ssl.SSLError:
        raise MailToolError("TLS error connecting to iCloud IMAP") from None
    except imaplib.IMAP4.error:
        raise MailToolError("iCloud IMAP request failed") from None
    except OSError:
        raise MailToolError("Could not connect to iCloud IMAP") from None
    except Exception:  # noqa: BLE001 -- any other failure may carry message data; replace it
        raise MailToolError("iCloud mail tool failed while using the mailbox") from None


# === PARSING ===


def _flags(prefix: bytes) -> list[str]:
    return [f.decode("ascii", "replace") for f in imaplib.ParseFlags(prefix)]


def _int_field(pattern: re.Pattern[bytes], prefix: bytes) -> int | None:
    match = pattern.search(prefix)
    return int(match.group(1)) if match else None


def _fetched(data: list[Any]) -> list[tuple[bytes, bytes]]:
    return [item for item in data if isinstance(item, tuple) and len(item) == 2]  # noqa: PLR2004 -- (prefix, payload) pair


def _header(msg: Message, name: str) -> str:
    return str(msg.get(name, ""))


def _summary(prefix: bytes, header_bytes: bytes) -> dict[str, Any]:
    msg = email.message_from_bytes(header_bytes, policy=email.policy.default)
    return {
        "uid": _int_field(_UID_RE, prefix),
        "flags": _flags(prefix),
        "size": _int_field(_SIZE_RE, prefix),
        "date": _header(msg, "Date"),
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "cc": _header(msg, "Cc"),
        "subject": _header(msg, "Subject"),
        "message_id": _header(msg, "Message-ID"),
    }


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    return re.sub(r"\s+", " ", " ".join(extractor.parts)).strip()


def _part_text(part: MIMEPart) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError):  # unknown or wrong charset
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""


def _body(msg: MIMEPart) -> tuple[str, str]:
    part = msg.get_body(preferencelist=("plain",))
    if isinstance(part, MIMEPart):
        return _part_text(part), "text"
    part = msg.get_body(preferencelist=("html",))
    if isinstance(part, MIMEPart):
        return _html_to_text(_part_text(part)), "html_as_text"
    return "", "none"


def _attachments(msg: MIMEPart) -> list[dict[str, Any]]:
    out = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True)
        out.append(
            {
                "filename": part.get_filename(),
                "content_type": part.get_content_type(),
                "size": len(payload) if isinstance(payload, bytes) else 0,
            }
        )
    return out


def _message_detail(prefix: bytes, raw: bytes, mailbox: str) -> dict[str, Any]:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    if not isinstance(msg, MIMEPart):  # policy.default always yields EmailMessage
        raise MailToolError("Could not parse the message")
    body, body_format = _body(msg)
    return {
        **_summary(prefix, raw),
        "mailbox": mailbox,
        "in_reply_to": _header(msg, "In-Reply-To"),
        "body": body[:_BODY_MAX_CHARS],
        "body_format": body_format,
        "truncated": len(body) > _BODY_MAX_CHARS,
        "attachments": _attachments(msg),
    }


def _folder(item: Any) -> dict[str, Any] | None:
    # A name sent as an IMAP literal arrives as (b'(flags) "/" {n}', b'name').
    line, literal = (item[0], item[1]) if isinstance(item, tuple) else (item, None)
    match = _LIST_RE.match(line)
    if not match:
        return None
    name = literal if literal is not None else match.group("name")
    if name.startswith(b'"') and name.endswith(b'"'):
        name = name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
    return {
        "name": name.decode("ascii", "replace"),
        "flags": match.group("flags").decode("ascii", "replace").split(),
    }


# === DRAFTS ===


class _MessageIdsHeader(UnstructuredHeader, BaseHeader):
    """In-Reply-To / References, folded one Message-ID per line.

    The stock folding RFC 2047-encodes any Message-ID longer than a line (typical of
    Outlook), which corrupts the id and breaks threading.
    """

    def fold(self, *, policy: email.policy.Policy) -> str:
        return f"{self.name}: " + f"{policy.linesep} ".join(self.split()) + policy.linesep


_DRAFT_HEADERS = HeaderRegistry()
_DRAFT_HEADERS.map_to_type("in-reply-to", _MessageIdsHeader)
_DRAFT_HEADERS.map_to_type("references", _MessageIdsHeader)
_DRAFT_POLICY = email.policy.default.clone(
    linesep="\r\n", cte_type="7bit", header_factory=_DRAFT_HEADERS
)


def _new_draft(username: str, recipients: dict[str, list[str]], body: str) -> EmailMessage:
    # SETUP.md allows storing just the name part of the address as the IMAP username.
    sender = username if "@" in username else f"{username}@icloud.com"
    draft = EmailMessage(policy=_DRAFT_POLICY)
    draft["From"] = sender
    for header, addresses in recipients.items():
        if addresses:
            draft[header] = ", ".join(addresses)
    draft["Date"] = datetime.datetime.now(datetime.UTC)
    # Explicit domain: the default would put the container's hostname in the id.
    draft["Message-ID"] = email.utils.make_msgid(domain=sender.rpartition("@")[2])
    draft.set_content(body, charset="utf-8")
    return draft


def _reply_subject(original: str) -> str:
    # split() also removes any line break a hostile encoded subject decodes to.
    subject = " ".join(_UNSAFE_TEXT_RE.sub(" ", original).split())
    return subject if subject.lower().startswith("re:") else f"Re: {subject}".rstrip()


def _thread_reply(conn: imaplib.IMAP4_SSL, draft: EmailMessage, mailbox: str, uid: int) -> None:
    """Set Subject, In-Reply-To and References from the message being replied to."""
    _examine(conn, mailbox)
    _, data = conn.uid("FETCH", str(uid), _REPLY_FETCH)
    fetched = _fetched(data or [])
    if not fetched:
        raise MailToolError(f"No message with UID {uid} in that mailbox")
    original = email.message_from_bytes(fetched[0][1], policy=email.policy.default)
    message_ids = _MESSAGE_ID_RE.findall(_header(original, "Message-ID"))
    if not message_ids:
        raise MailToolError(
            "The original has no Message-ID, so a reply can't be threaded. Call again "
            "without in_reply_to to save a standalone draft"
        )
    ancestors = _MESSAGE_ID_RE.findall(
        _header(original, "References") or _header(original, "In-Reply-To")
    )
    draft["Subject"] = _reply_subject(_header(original, "Subject"))
    draft["In-Reply-To"] = message_ids[0]
    draft["References"] = " ".join([*ancestors, message_ids[0]])


# === IMAP OPERATIONS (blocking; run inside _session) ===


def _list_folders(conn: imaplib.IMAP4_SSL) -> list[dict[str, Any]]:
    _, data = conn.list()
    return [f for f in (_folder(item) for item in data if item) if f]


def _summaries(
    conn: imaplib.IMAP4_SSL, mailbox: str, terms: list[str], limit: int
) -> list[dict[str, Any]]:
    _examine(conn, mailbox)
    _, data = conn.uid("SEARCH", *terms)
    uids = (data[0] or b"").split()[-limit:] if data else []
    if not uids:
        return []
    _, fetched = conn.uid("FETCH", b",".join(uids).decode(), _HEADER_FETCH)
    summaries = [_summary(prefix, payload) for prefix, payload in _fetched(fetched)]
    return sorted(summaries, key=lambda s: s["uid"] or 0, reverse=True)


def _get_message(conn: imaplib.IMAP4_SSL, mailbox: str, uid: int) -> dict[str, Any]:
    _examine(conn, mailbox)
    _, data = conn.uid("FETCH", str(uid), _FULL_FETCH)
    fetched = _fetched(data or [])
    if not fetched:
        raise MailToolError(f"No message with UID {uid} in that mailbox")
    prefix, raw = fetched[0]
    return _message_detail(prefix, raw, mailbox)


def _drafts_folder(conn: imaplib.IMAP4_SSL) -> str:
    """The folder flagged \\Drafts, else one named Drafts (iCloud does not flag it)."""
    folders = _list_folders(conn)
    for folder in folders:
        if "\\drafts" in (flag.lower() for flag in folder["flags"]):
            return _safe_string(folder["name"], "drafts folder name")
    if any(folder["name"] == "Drafts" for folder in folders):
        return "Drafts"
    raise MailToolError("No Drafts folder found in the mailbox")


def _create_draft(
    conn: imaplib.IMAP4_SSL, draft: EmailMessage, reply_to: tuple[str, int] | None
) -> dict[str, Any]:
    if reply_to is not None:
        _thread_reply(conn, draft, *reply_to)
    folder = _drafts_folder(conn)
    saved_at = imaplib.Time2Internaldate(time.time())
    try:
        status, data = conn.append(_quote(folder), _DRAFT_FLAGS, saved_at, draft.as_bytes())
    except (OSError, imaplib.IMAP4.abort):
        raise MailToolError(
            "Lost the connection while saving. The draft may already be in Drafts, so "
            "check there before trying again"
        ) from None
    if status != "OK":  # imaplib returns NO instead of raising
        raise MailToolError("iCloud refused to save the draft")
    return {
        "folder": folder,
        "uid": _int_field(_APPENDUID_RE, data[0] or b""),
        "summary": f'Draft saved to {folder} (not sent): "{draft["Subject"]}" to {draft["To"]}',
    }


def _mcp_text_content(payload: Any) -> list[dict[str, Any]]:
    return [{"type": "text", "text": json.dumps(payload, default=str)}]


# === TOOL METADATA ===

_MAILBOX_SCHEMA = {
    "type": "string",
    "description": "Folder name from list_folders, e.g. INBOX, Sent Messages, Archive (default INBOX).",
}
_LIMIT_SCHEMA = {
    "type": "integer",
    "description": f"Max messages to return (1-{_LIMIT_MAX}, default {_LIMIT_DEFAULT}).",
}

_LIST_FOLDERS_META = NativeToolMeta(
    name="list_folders",
    description="List the iCloud mailbox folders (name + IMAP flags such as \\Sent, \\Trash).",
    input_schema={"type": "object", "properties": {}},
)

_LIST_MESSAGES_META = NativeToolMeta(
    name="list_messages",
    description=(
        "List the newest messages in a folder, newest first: uid, flags, date, from, to, "
        "cc, subject. Headers only — use get_message for the body. Read-only: nothing is "
        "marked as read."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "mailbox": _MAILBOX_SCHEMA,
            "limit": _LIMIT_SCHEMA,
            "unread_only": {"type": "boolean", "description": "Only unread messages."},
        },
    },
)

_SEARCH_MESSAGES_META = NativeToolMeta(
    name="search_messages",
    description=(
        "Server-side search in one folder; all given criteria must match. Text criteria "
        "are case-insensitive substring matches (plain ASCII). Returns headers only, "
        "newest first — use get_message for the body."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "mailbox": _MAILBOX_SCHEMA,
            "sender": {"type": "string", "description": "Substring of the From header."},
            "recipient": {"type": "string", "description": "Substring of the To header."},
            "subject": {"type": "string", "description": "Substring of the Subject."},
            "body": {"type": "string", "description": "Substring of the message body."},
            "since": {"type": "string", "description": "On or after this date (YYYY-MM-DD)."},
            "before": {"type": "string", "description": "Before this date (YYYY-MM-DD)."},
            "unread": {"type": "boolean", "description": "true = unread only, false = read only."},
            "limit": _LIMIT_SCHEMA,
        },
    },
)

_GET_MESSAGE_META = NativeToolMeta(
    name="get_message",
    description=(
        "Read one message by uid: headers, text body (HTML-only mail is converted to "
        f"text; capped at {_BODY_MAX_CHARS} characters) and attachment names/types/sizes "
        "(never attachment contents). Read-only: the message is NOT marked as read."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "mailbox": _MAILBOX_SCHEMA,
            "uid": {"type": "integer", "description": "Message uid from list/search results."},
        },
        "required": ["mailbox", "uid"],
    },
)

_ADDRESSES_SCHEMA = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Plain email addresses, e.g. alice@example.com (no display names).",
}

_CREATE_DRAFT_META = NativeToolMeta(
    name="create_draft",
    description=(
        "Save a new plain-text email to the iCloud Drafts folder. This ONLY saves a draft: "
        "it does not and cannot send anything. The owner reviews the draft and sends it "
        "themselves from their mail app. Each call saves another draft; existing drafts "
        "can't be edited or removed. Returns the folder, the new uid and a summary."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "to": _ADDRESSES_SCHEMA,
            "cc": _ADDRESSES_SCHEMA,
            "bcc": _ADDRESSES_SCHEMA,
            "subject": {
                "type": "string",
                "description": (
                    "Subject line. Required unless in_reply_to is given: a reply always "
                    "uses 'Re: <original subject>' so that it threads."
                ),
            },
            "body": {"type": "string", "description": "Plain-text body."},
            "in_reply_to": {
                "type": "object",
                "description": "The message this draft replies to, so it threads in Mail.",
                "properties": {
                    "mailbox": {"type": "string", "description": "Folder the message is in."},
                    "uid": {"type": "integer", "description": "Its uid from list/search results."},
                },
                "required": ["mailbox", "uid"],
            },
        },
        "required": ["to", "body"],
    },
)


# === CONNECTOR ===


class IcloudMailConnector(NativeConnector):
    """iCloud Mail native connector — read the owner's mailbox and save drafts, never send."""

    meta = ConnectorMeta(
        name="icloud_mail",
        display_name="iCloud Mail",
        auth_mode="none",  # credential is an app-specific password from Secret Manager
    )

    @native_tool(_LIST_FOLDERS_META)
    async def list_folders(self, *, access_token: str = "") -> list[dict[str, Any]]:
        return _mcp_text_content(await _with_imap(_list_folders))

    @native_tool(_LIST_MESSAGES_META)
    async def list_messages(
        self,
        *,
        access_token: str = "",
        mailbox: str = "INBOX",
        limit: int = _LIMIT_DEFAULT,
        unread_only: bool = False,
    ) -> list[dict[str, Any]]:
        mailbox = _safe_string(mailbox, "mailbox")
        limit = _validate_limit(limit)
        terms = ["UNSEEN"] if _validate_bool(unread_only, "unread_only") else ["ALL"]
        return _mcp_text_content(
            await _with_imap(lambda conn: _summaries(conn, mailbox, terms, limit))
        )

    @native_tool(_SEARCH_MESSAGES_META)
    async def search_messages(
        self,
        *,
        access_token: str = "",
        mailbox: str = "INBOX",
        limit: int = _LIMIT_DEFAULT,
        **criteria: Any,
    ) -> list[dict[str, Any]]:
        mailbox = _safe_string(mailbox, "mailbox")
        limit = _validate_limit(limit)
        terms = _search_terms(criteria)
        return _mcp_text_content(
            await _with_imap(lambda conn: _summaries(conn, mailbox, terms, limit))
        )

    @native_tool(_GET_MESSAGE_META)
    async def get_message(
        self, *, access_token: str = "", mailbox: str, uid: int
    ) -> list[dict[str, Any]]:
        mailbox = _safe_string(mailbox, "mailbox")
        uid = _validate_uid(uid)
        return _mcp_text_content(await _with_imap(lambda conn: _get_message(conn, mailbox, uid)))

    @native_tool(_CREATE_DRAFT_META)
    async def create_draft(  # noqa: PLR0913 -- one keyword per documented tool argument
        self,
        *,
        access_token: str = "",
        to: list[str],
        body: str,
        subject: str = "",
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        in_reply_to: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        recipients = {
            "To": _validate_addresses(to, "to"),
            "Cc": _validate_addresses(cc or [], "cc"),
            "Bcc": _validate_addresses(bcc or [], "bcc"),
        }
        if not to:
            raise MailToolError("Invalid to: at least one address is required")
        body = _validate_body(body)
        reply_to = None if in_reply_to is None else _validate_reply_target(in_reply_to)
        if reply_to is None:
            subject = _validate_subject(subject)
        username, _ = await _credentials()
        draft = _new_draft(username, recipients, body)
        if reply_to is None:
            draft["Subject"] = subject
        return _mcp_text_content(
            await _with_imap(lambda conn: _create_draft(conn, draft, reply_to))
        )
