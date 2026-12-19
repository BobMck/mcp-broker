"""iCloud Mail native connector — read tools + draft-only write, creds, validation, no leaks."""

from __future__ import annotations

import ast
import base64
import email
import email.policy
import imaplib
import json
import re
import ssl
from pathlib import Path
from typing import Any

import pytest

import connectors.icloud_mail.adapter as ic_adapter
from broker.connectors.registry import ConnectorRegistry

USER = "bob-sentinel-user@icloud.com"
PASS = "abcd-efgh-ijkl-mnop"
PROJECT = "bob-mcp-project-2026"
METADATA_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
SM_BASE = f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/secrets"

RAW_PLAIN = (
    b"From: Alice Example <alice@example.com>\r\n"
    b"To: Bob <bob@icloud.com>\r\n"
    b"Subject: =?utf-8?q?Invoice_=E2=82=AC42?=\r\n"
    b"Date: Mon, 23 Nov 2026 10:00:00 +0000\r\n"
    b"Message-ID: <m1@example.com>\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="b1"\r\n'
    b"\r\n"
    b"--b1\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\n"
    b"Hello Bob, BODY_SENTINEL here.\r\n"
    b"--b1\r\n"
    b"Content-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="invoice.pdf"\r\n'
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n"
    b"JVBERi0xLjQK\r\n"
    b"--b1--\r\n"
)

RAW_HTML = (
    b"From: News <news@example.com>\r\n"
    b"Subject: Weekly\r\n"
    b"MIME-Version: 1.0\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n"
    b"\r\n"
    b"<html><head><style>.x{color:red}</style><script>alert(1)</script></head>"
    b"<body><p>Hello <b>HTML_SENTINEL</b></p></body></html>\r\n"
)

READ_ONLY_COMMANDS = {"CONNECT", "LOGIN", "LIST", "EXAMINE", "UID", "LOGOUT"}

# What iCloud really returns (observed 2026-12-19): Drafts carries no \\Drafts flag.
ICLOUD_FOLDERS = [
    b'() "/" "Archive"',
    b'(\\Noinferiors) "/" "INBOX"',
    b'(\\Trash) "/" "Deleted Messages"',
    b'(\\Sent) "/" "Sent Messages"',
    b'() "/" "Drafts"',
]
APPENDED = ("OK", [b"[APPENDUID 1700000000 4242] APPEND completed"])
# Long enough that Python's stock header folding would mangle it (typical of Outlook).
OUTLOOK_ID = (
    "<AM0PR04MB5123A1B2C3D4E5F60718293A4B5C6D7E8F9@AM0PR04MB5123.eurprd04.prod.outlook.com>"
)


# === FAKE IMAP SERVER (records every command) ===


class FakeIMAP:
    commands: list[tuple[Any, ...]] = []
    messages: dict[int, tuple[str, bytes]] = {}
    folders: list[Any] = []
    connect_error: BaseException | None = None
    login_error: BaseException | None = None
    search_error: BaseException | None = None
    append_result: tuple[str, list[bytes]] | BaseException = APPENDED

    def __init__(self, host: str, port: int, *, ssl_context: Any = None, timeout: Any = None):
        FakeIMAP.commands.append(
            ("CONNECT", host, port, isinstance(ssl_context, ssl.SSLContext), timeout)
        )
        if FakeIMAP.connect_error is not None:
            raise FakeIMAP.connect_error

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        FakeIMAP.commands.append(("LOGIN", user, password))
        if FakeIMAP.login_error is not None:
            raise FakeIMAP.login_error
        return "OK", [b"LOGIN completed"]

    def list(self) -> tuple[str, list[Any]]:
        FakeIMAP.commands.append(("LIST",))
        return "OK", FakeIMAP.folders

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        FakeIMAP.commands.append(("EXAMINE" if readonly else "SELECT", mailbox))
        if mailbox not in ('"INBOX"', '"Sent Messages"'):
            return "NO", [b"Mailbox does not exist"]
        return "OK", [str(len(FakeIMAP.messages)).encode()]

    def uid(self, command: str, *args: str) -> tuple[str, list[Any]]:
        FakeIMAP.commands.append(("UID", command, *args))
        if command == "SEARCH":
            if FakeIMAP.search_error is not None:
                raise FakeIMAP.search_error
            uids = sorted(FakeIMAP.messages)
            if "UNSEEN" in args:
                uids = [u for u in uids if "\\Seen" not in FakeIMAP.messages[u][0]]
            return "OK", [" ".join(str(u) for u in uids).encode()]
        if command == "FETCH":
            return "OK", self._fetch(args[0], args[1])
        raise AssertionError(f"unexpected UID command {command}")

    def _fetch(self, uid_set: str, spec: str) -> list[Any]:
        out: list[Any] = []
        for uid in (int(u) for u in uid_set.split(",")):
            if uid not in FakeIMAP.messages:
                continue
            flags, raw = FakeIMAP.messages[uid]
            if "HEADER.FIELDS" in spec:
                payload, item = (
                    raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
                    "BODY[HEADER.FIELDS (...)]",
                )
            else:
                payload, item = raw, "BODY[]"
            prefix = (
                f"{uid} (UID {uid} FLAGS ({flags}) RFC822.SIZE {len(raw)} {item} {{{len(payload)}}}"
            )
            out += [(prefix.encode(), payload), b")"]
        return out or [None]

    def append(
        self, mailbox: str, flags: str, date_time: Any, message: bytes
    ) -> tuple[str, list[bytes]]:
        FakeIMAP.commands.append(("APPEND", mailbox, flags, message))
        if isinstance(FakeIMAP.append_result, BaseException):
            raise FakeIMAP.append_result
        return FakeIMAP.append_result

    def logout(self) -> tuple[str, list[bytes]]:
        FakeIMAP.commands.append(("LOGOUT",))
        return "BYE", [b"logging out"]


# === FAKE HTTPX (metadata server + Secret Manager) ===


class FakeResponse:
    def __init__(self, status_code: int, payload: Any):
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class FakeAsyncClient:
    calls: list[str] = []
    status: dict[str, int] = {}

    def __init__(self, **_: Any) -> None: ...

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, *_: Any) -> bool:
        return False

    async def get(self, url: str, **_: Any) -> FakeResponse:
        FakeAsyncClient.calls.append(url)
        status = FakeAsyncClient.status.get(url, 200)
        if url == METADATA_URL:
            return FakeResponse(status, {"access_token": "ya29.fake", "expires_in": 3600})
        values = {
            f"{SM_BASE}/icloud-mail-username/versions/latest:access": USER,
            f"{SM_BASE}/icloud-mail-app-password/versions/latest:access": PASS + "\n",
        }
        data = base64.b64encode(values[url].encode()).decode()
        return FakeResponse(status, {"payload": {"data": data}})


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch):
    FakeIMAP.commands = []
    FakeIMAP.messages = {1: ("\\Seen", RAW_HTML), 2: ("", RAW_PLAIN)}
    FakeIMAP.folders = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Sent) "/" "Sent Messages"',
        (b'(\\HasNoChildren) "/" {7}', b"Archive"),
    ]
    FakeIMAP.connect_error = FakeIMAP.login_error = FakeIMAP.search_error = None
    FakeIMAP.append_result = APPENDED
    FakeAsyncClient.calls = []
    FakeAsyncClient.status = {}
    monkeypatch.setattr(ic_adapter.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(ic_adapter.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setenv("GCP_PROJECT", PROJECT)
    ic_adapter._token_cache.update(token="", expires_at=0.0)
    ic_adapter._creds_cache.clear()


@pytest.fixture
def connector():
    instance = ConnectorRegistry.get("icloud_mail")
    if instance is None:  # another test module cleared the registry
        ConnectorRegistry.auto_register(ic_adapter.IcloudMailConnector)
        instance = ConnectorRegistry.get("icloud_mail")
    assert instance is not None
    return instance


DRAFT: dict[str, Any] = {
    "to": ["carol@example.com"],
    "subject": "Lunch on Friday",
    "body": "Hi Carol,\n\nFriday works.\n",
}


def _payload(content: list[dict[str, Any]]) -> Any:
    return json.loads(content[0]["text"])


async def _call(connector, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return await connector.handle_mcp_request(
        method="tools/call",
        params={"name": name, "arguments": arguments},
        request_id=1,
        access_token="",
    )


# === REGISTRATION + TOOL SURFACE ===


def test_registers_as_native_no_oauth(connector) -> None:
    assert connector.meta.name == "icloud_mail"
    assert connector.meta.auth_mode == "none"
    assert connector.meta.is_native


async def test_exactly_the_specified_tools_are_registered(connector) -> None:
    result = await connector.handle_mcp_request(
        method="tools/list", params={}, request_id=1, access_token=""
    )
    tools = result["result"]["tools"]
    assert sorted(t["name"] for t in tools) == [
        "create_draft",
        "get_message",
        "list_folders",
        "list_messages",
        "search_messages",
    ]
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


@pytest.mark.parametrize(
    "name",
    [
        "send_message",
        "send_draft",
        "reply",
        "forward",
        "delete_message",
        "move_message",
        "mark_read",
        "update_draft",
    ],
)
async def test_send_and_mutating_tools_do_not_exist(connector, name: str) -> None:
    result = await _call(connector, name, {})
    assert result["error"]["message"] == f"Unknown tool: {name}"
    assert FakeIMAP.commands == []


# === BEHAVIOUR ===


async def test_list_folders_connects_with_tls_and_secret_manager_creds(connector) -> None:
    folders = _payload(await connector.list_folders(access_token=""))
    assert folders == [
        {"name": "INBOX", "flags": ["\\HasNoChildren"]},
        {"name": "Sent Messages", "flags": ["\\HasNoChildren", "\\Sent"]},
        {"name": "Archive", "flags": ["\\HasNoChildren"]},
    ]
    assert FakeIMAP.commands[0] == ("CONNECT", "imap.mail.me.com", 993, True, 30.0)
    assert FakeIMAP.commands[1] == ("LOGIN", USER, PASS)  # trailing newline stripped
    assert FakeIMAP.commands[-1] == ("LOGOUT",)


async def test_list_messages_newest_first_headers_only(connector) -> None:
    messages = _payload(await connector.list_messages(access_token=""))
    assert [m["uid"] for m in messages] == [2, 1]
    assert messages[0] == {
        "uid": 2,
        "flags": [],
        "size": len(RAW_PLAIN),
        "date": "Mon, 23 Nov 2026 10:00:00 +0000",
        "from": "Alice Example <alice@example.com>",
        "to": "Bob <bob@icloud.com>",
        "cc": "",
        "subject": "Invoice €42",
        "message_id": "<m1@example.com>",
    }
    assert ("EXAMINE", '"INBOX"') in FakeIMAP.commands
    assert ("UID", "SEARCH", "ALL") in FakeIMAP.commands
    fetch = next(c for c in FakeIMAP.commands if c[:2] == ("UID", "FETCH"))
    assert fetch[2] == "1,2"
    assert "BODY.PEEK[HEADER.FIELDS" in fetch[3]


async def test_list_messages_limit_and_unread(connector) -> None:
    messages = _payload(await connector.list_messages(access_token="", limit=1))
    assert [m["uid"] for m in messages] == [2]
    unread = _payload(await connector.list_messages(access_token="", unread_only=True))
    assert [m["uid"] for m in unread] == [2]
    assert ("UID", "SEARCH", "UNSEEN") in FakeIMAP.commands


async def test_search_builds_quoted_criteria(connector) -> None:
    await connector.search_messages(
        access_token="",
        mailbox="Sent Messages",
        sender="alice",
        subject="invoice 42",
        since="2026-11-01",
        before="2026-12-01",
        unread=False,
    )
    assert ("EXAMINE", '"Sent Messages"') in FakeIMAP.commands
    assert (
        "UID", "SEARCH",
        "FROM", '"alice"', "SUBJECT", '"invoice 42"',
        "SINCE", "01-Nov-2026", "BEFORE", "01-Dec-2026", "SEEN",
    ) in FakeIMAP.commands  # fmt: skip


async def test_get_message_returns_text_body_and_attachment_metadata(connector) -> None:
    message = _payload(await connector.get_message(access_token="", mailbox="INBOX", uid=2))
    assert message["subject"] == "Invoice €42"
    assert (
        message["body"] == "Hello Bob, BODY_SENTINEL here."
    )  # CRLF before a boundary is the boundary's
    assert message["body_format"] == "text"
    assert message["truncated"] is False
    assert message["flags"] == []  # still unread
    assert message["attachments"] == [
        {"filename": "invoice.pdf", "content_type": "application/pdf", "size": 9}
    ]
    assert "JVBERi0" not in json.dumps(message)  # never attachment bytes
    fetch = next(c for c in FakeIMAP.commands if c[:2] == ("UID", "FETCH"))
    assert fetch[2:] == ("2", "(UID FLAGS RFC822.SIZE BODY.PEEK[])")


async def test_get_message_html_only_is_converted_to_text(connector) -> None:
    message = _payload(await connector.get_message(access_token="", mailbox="INBOX", uid=1))
    assert message["body"] == "Hello HTML_SENTINEL"
    assert message["body_format"] == "html_as_text"


async def test_get_message_body_is_truncated(connector) -> None:
    FakeIMAP.messages[3] = ("", b"Subject: big\r\n\r\n" + b"x" * 60_000)
    message = _payload(await connector.get_message(access_token="", mailbox="INBOX", uid=3))
    assert len(message["body"]) == 50_000
    assert message["truncated"] is True


async def test_get_message_unknown_uid(connector) -> None:
    with pytest.raises(ValueError, match="No message with UID 99"):
        await connector.get_message(access_token="", mailbox="INBOX", uid=99)


async def test_unknown_mailbox_is_a_readable_error(connector) -> None:
    with pytest.raises(ValueError, match="Mailbox not found"):
        await connector.list_messages(access_token="", mailbox="Nope")


async def test_read_tools_only_issue_read_only_commands(connector) -> None:
    await connector.list_folders(access_token="")
    await connector.list_messages(access_token="", unread_only=True)
    await connector.search_messages(access_token="", body="hello")
    await connector.get_message(access_token="", mailbox="INBOX", uid=2)
    assert {c[0] for c in FakeIMAP.commands} <= READ_ONLY_COMMANDS
    for command in FakeIMAP.commands:
        if command[:2] == ("UID", "FETCH"):
            assert "BODY.PEEK[" in command[3]
            assert "BODY[" not in command[3]
        if command[0] == "UID":
            assert command[1] in {"SEARCH", "FETCH"}


# === CREATE DRAFT ===


async def _draft(connector, **overrides: Any) -> tuple[dict[str, Any], bytes]:
    """Create a draft against iCloud's real folder list; return (tool result, saved bytes)."""
    FakeIMAP.folders = ICLOUD_FOLDERS
    result = _payload(await connector.create_draft(access_token="", **(DRAFT | overrides)))
    appends = [c for c in FakeIMAP.commands if c[0] == "APPEND"]
    assert len(appends) == 1
    return result, appends[0][3]


def _parsed(raw: bytes) -> Any:
    return email.message_from_bytes(raw, policy=email.policy.default)


def _original(uid: int, *headers: str) -> None:
    """Put a message in the fake mailbox to reply to."""
    FakeIMAP.messages[uid] = ("", "\r\n".join([*headers, "", "ORIGINAL_BODY"]).encode())


async def test_create_draft_saves_a_complete_message_and_returns_its_uid(connector) -> None:
    result, raw = await _draft(
        connector,
        to=["carol@example.com", "dan@example.com"],
        cc=["erin@example.com"],
        bcc=["frank@example.com"],
        subject="Grüße – Friday",
        body="Hällo Carol,\n\n\tsee you Friday 🎉\n",
    )
    assert result == {
        "folder": "Drafts",
        "uid": 4242,
        "summary": 'Draft saved to Drafts (not sent): "Grüße – Friday" '
        "to carol@example.com, dan@example.com",
    }
    msg = _parsed(raw)
    assert msg["From"] == USER
    assert msg["To"] == "carol@example.com, dan@example.com"
    assert msg["Cc"] == "erin@example.com"
    assert msg["Bcc"] == "frank@example.com"  # kept, so Mail shows it when reviewing
    assert msg["Subject"] == "Grüße – Friday"
    assert msg["Date"].datetime.tzinfo is not None
    assert re.fullmatch(r"<[^<>@\s]+@icloud\.com>", msg["Message-ID"])  # not the container's name
    assert msg.get_content_type() == "text/plain"
    assert msg.get_content_charset() == "utf-8"
    assert msg.get_content() == "Hällo Carol,\r\n\r\n\tsee you Friday 🎉\r\n"
    assert msg["In-Reply-To"] is None
    assert msg["References"] is None
    assert not msg.defects


async def test_create_draft_only_lists_folders_and_appends_once_to_drafts(connector) -> None:
    await _draft(connector)
    assert [c[0] for c in FakeIMAP.commands] == ["CONNECT", "LOGIN", "LIST", "APPEND", "LOGOUT"]
    append = next(c for c in FakeIMAP.commands if c[0] == "APPEND")
    assert append[1:3] == ('"Drafts"', "(\\Draft \\Seen)")


async def test_reply_reads_headers_only_then_appends(connector) -> None:
    await _draft(connector, in_reply_to={"mailbox": "INBOX", "uid": 2})
    assert [c[0] for c in FakeIMAP.commands] == [
        "CONNECT", "LOGIN", "EXAMINE", "UID", "LIST", "APPEND", "LOGOUT",
    ]  # fmt: skip
    fetch = next(c for c in FakeIMAP.commands if c[0] == "UID")
    assert fetch[1:3] == ("FETCH", "2")
    assert "BODY.PEEK[HEADER.FIELDS" in fetch[3]  # never the body, never marks it read


async def test_drafts_folder_prefers_the_special_use_flag(connector) -> None:
    FakeIMAP.folders = [b'() "/" "Drafts"', b'(\\HasNoChildren \\Drafts) "/" "Entw&APw-rfe"']
    result = _payload(await connector.create_draft(access_token="", **DRAFT))
    assert result["folder"] == "Entw&APw-rfe"
    assert any(c[:2] == ("APPEND", '"Entw&APw-rfe"') for c in FakeIMAP.commands)


async def test_missing_drafts_folder_is_an_error_not_a_new_folder(connector) -> None:
    with pytest.raises(ValueError, match="No Drafts folder"):
        await connector.create_draft(access_token="", **DRAFT)  # default fixture has none
    assert not any(c[0] == "APPEND" for c in FakeIMAP.commands)


async def test_reply_threads_under_the_original(connector) -> None:
    _original(
        7,
        "Subject: Project plan",
        f"Message-ID: {OUTLOOK_ID}",
        "References: <root@example.com>",
        " <second@example.com>",
        "In-Reply-To: <second@example.com>",
    )
    result, raw = await _draft(
        connector, subject="ignored for replies", in_reply_to={"mailbox": "INBOX", "uid": 7}
    )
    msg = _parsed(raw)
    assert msg["Subject"] == "Re: Project plan"
    assert '"Re: Project plan"' in result["summary"]
    assert msg["In-Reply-To"] == OUTLOOK_ID
    assert msg["References"] == f"<root@example.com> <second@example.com> {OUTLOOK_ID}"


async def test_long_message_ids_survive_byte_for_byte(connector) -> None:
    # Python's stock folding turns a long id into =?utf-8?q?=3CAM0PR...?=, which breaks threading.
    ancestors = [OUTLOOK_ID.replace("AM0", f"A{n:02d}") for n in range(30)]
    _original(
        7, "Subject: Hi", f"Message-ID: {OUTLOOK_ID}", "References: " + "\r\n ".join(ancestors)
    )
    _, raw = await _draft(connector, in_reply_to={"mailbox": "INBOX", "uid": 7})
    head = raw.split(b"\r\n\r\n", 1)[0]
    assert b"\r\nIn-Reply-To: " + OUTLOOK_ID.encode() + b"\r\n" in head
    assert b"=?utf-8?" not in head
    assert re.findall(rb"<[^<>]+>", head.split(b"\r\nReferences: ", 1)[1])[:31] == [
        i.encode() for i in [*ancestors, OUTLOOK_ID]
    ]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Subject: Plan", "Re: Plan"),
        ("Subject: Re: Plan", "Re: Plan"),
        ("Subject: RE: Plan", "RE: Plan"),
        ("Subject: Research", "Re: Research"),
        ("Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=", "Re: Grüße"),
        ("Subject: =?utf-8?q?a=0D=0ABcc=3A_evil=40example=2Ecom?=", "Re: a Bcc: evil@example.com"),
        ("X-No-Subject: 1", "Re:"),
    ],
)
async def test_reply_subject(connector, header: str, expected: str) -> None:
    _original(7, header, "Message-ID: <m7@example.com>")
    _, raw = await _draft(connector, in_reply_to={"mailbox": "INBOX", "uid": 7})
    msg = _parsed(raw)
    assert msg["Subject"] == expected
    assert msg["Bcc"] is None  # a hostile original cannot add a recipient


async def test_reply_without_references_falls_back_to_in_reply_to(connector) -> None:
    _original(7, "Subject: x", "Message-ID: <m7@example.com>", "In-Reply-To: <m6@example.com>")
    _, raw = await _draft(connector, in_reply_to={"mailbox": "INBOX", "uid": 7})
    assert _parsed(raw)["References"] == "<m6@example.com> <m7@example.com>"


@pytest.mark.parametrize(
    ("uid", "message"), [(99, "No message with UID 99"), (8, "has no Message-ID")]
)
async def test_unthreadable_reply_is_an_error_and_saves_nothing(
    connector, uid: int, message: str
) -> None:
    _original(8, "Subject: no id here")
    FakeIMAP.folders = ICLOUD_FOLDERS
    with pytest.raises(ValueError, match=message):
        await connector.create_draft(
            access_token="", **DRAFT, in_reply_to={"mailbox": "INBOX", "uid": uid}
        )
    assert not any(c[0] == "APPEND" for c in FakeIMAP.commands)


@pytest.mark.parametrize("body", ["x" * 3000, "é" * 3000, "a\nb\r\nc\rd", ".\nFrom me\n", ""])
async def test_saved_bytes_are_valid_rfc5322(connector, body: str) -> None:
    long_address = "a" * 60 + "@" + "b" * 60 + ".example.com"
    _, raw = await _draft(
        connector, body=body, to=[long_address] * 20, subject="ü" * 200 + " " + "w" * 250
    )
    assert b"\n" not in raw.replace(b"\r\n", b"")  # CRLF only
    assert b"\r" not in raw.replace(b"\r\n", b"")
    assert max(len(line) for line in raw.split(b"\r\n")) <= 998
    assert raw.isascii()
    msg = _parsed(raw)
    assert [a.addr_spec for a in msg["To"].addresses] == [long_address] * 20
    assert msg["Subject"] == "ü" * 200 + " " + "w" * 250
    assert msg.get_content().splitlines() == (body.splitlines() or [""])


async def test_name_only_username_still_gives_a_full_from_address(connector, monkeypatch) -> None:
    async def name_only() -> tuple[str, str]:
        return "bob-sentinel-user", PASS

    monkeypatch.setattr(ic_adapter, "_credentials", name_only)
    _, raw = await _draft(connector)
    assert _parsed(raw)["From"] == USER


async def test_missing_appenduid_returns_a_null_uid(connector) -> None:
    FakeIMAP.append_result = ("OK", [b"APPEND completed"])
    result, _ = await _draft(connector)
    assert result["uid"] is None
    assert result["folder"] == "Drafts"


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (("NO", [b"[OVERQUOTA] BODY_SENTINEL"]), "iCloud refused to save the draft"),
        (TimeoutError("BODY_SENTINEL"), "may already be in Drafts"),
        (imaplib.IMAP4.abort("BODY_SENTINEL"), "may already be in Drafts"),
        (imaplib.IMAP4.error("BODY_SENTINEL"), "iCloud IMAP request failed"),
    ],
)
async def test_failed_append_is_reported_and_never_retried(connector, outcome, message) -> None:
    FakeIMAP.folders = ICLOUD_FOLDERS
    FakeIMAP.append_result = outcome
    with pytest.raises(ValueError, match=message) as excinfo:
        await connector.create_draft(access_token="", **DRAFT)
    assert "BODY_SENTINEL" not in str(excinfo.value)
    assert sum(c[0] == "APPEND" for c in FakeIMAP.commands) == 1


async def test_draft_content_never_reaches_the_logs(connector, caplog) -> None:
    secret = {
        "to": ["recipient-sentinel@example.com"],
        "subject": "SUBJECT-SENTINEL",
        "body": "DRAFT-BODY-SENTINEL",
    }
    failures = []
    with caplog.at_level("DEBUG"):
        FakeIMAP.folders = ICLOUD_FOLDERS
        saved = await _call(connector, "create_draft", secret)
        assert "isError" not in saved["result"]
        FakeIMAP.append_result = ("NO", [b"rejected: DRAFT-BODY-SENTINEL"])
        failures.append(await _call(connector, "create_draft", secret))
        for bad in (
            {"to": ["recipient-sentinel"]},
            {"subject": "SUBJECT-SENTINEL\n"},
            {"body": "DRAFT-BODY-SENTINEL\x00"},
        ):
            failures.append(await _call(connector, "create_draft", secret | bad))
    assert "Tool create_draft failed" in caplog.text  # failures are logged, so checks bite
    assert all(f["result"]["isError"] for f in failures)
    for leak in (USER, PASS, "recipient-sentinel", "SUBJECT-SENTINEL", "DRAFT-BODY-SENTINEL"):
        assert leak not in caplog.text
        assert leak not in json.dumps(failures)


async def test_create_draft_description_says_it_never_sends(connector) -> None:
    result = await connector.handle_mcp_request(
        method="tools/list", params={}, request_id=1, access_token=""
    )
    tool = next(t for t in result["result"]["tools"] if t["name"] == "create_draft")
    assert "ONLY saves a draft" in tool["description"]
    assert "cannot send" in tool["description"]
    assert tool["inputSchema"]["required"] == ["to", "body"]


# === NO-SENDING GUARD ===
#
# The connector must never gain a way to send mail. Two independent checks: nothing in
# the broker's source may mention the sending protocol or a sendmail binary (library, host
# or policy name), and the connector may import only modules on this reviewed list, so a
# third-party sending client or a subprocess call fails here too.

SRC = Path(ic_adapter.__file__).parents[2]
SENDING = re.compile(r"smtp|sendmail", re.IGNORECASE)
ALLOWED_IMPORTS = {
    "__future__", "asyncio", "base64", "broker", "collections", "contextlib", "datetime",
    "email", "functools", "html", "httpx", "imaplib", "json", "os", "re", "ssl", "time", "typing",
}  # fmt: skip


def _unreviewed_imports(source: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module or ".")
    return {m for m in modules if m.split(".")[0] not in ALLOWED_IMPORTS}


def test_no_mail_sending_code_anywhere_in_the_broker() -> None:
    files = list(SRC.rglob("*.py"))
    assert len(files) > 20  # the scan really covers the source tree
    offenders = [str(f.relative_to(SRC)) for f in files if SENDING.search(f.read_text("utf-8"))]
    assert offenders == []


def test_connector_imports_only_reviewed_modules() -> None:
    for file in (SRC / "connectors/icloud_mail").rglob("*.py"):
        assert _unreviewed_imports(file.read_text("utf-8")) == set(), file.name


@pytest.mark.parametrize(
    "source",
    [
        "import smtplib",
        "from aiosmtplib import send",
        'HOST = "smtp.mail.me.com"',
        "email.policy.SMTP",
    ],
)
def test_the_sending_guard_catches_offenders(source: str) -> None:
    assert SENDING.search(source)


@pytest.mark.parametrize(
    "source", ["import smtplib", "import sendgrid", "import subprocess", "from . import x"]
)
def test_the_import_guard_catches_offenders(source: str) -> None:
    assert _unreviewed_imports(source)


# === VALIDATION (rejected before any IMAP or Secret Manager traffic) ===


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("list_messages", {"mailbox": 'INBOX" (FLAGS'}),
        ("list_messages", {"mailbox": "INBOX\r\nA1 DELETE INBOX"}),
        ("list_messages", {"mailbox": ""}),
        ("list_messages", {"limit": 0}),
        ("list_messages", {"limit": 51}),
        ("list_messages", {"limit": True}),
        ("list_messages", {"unread_only": "yes"}),
        ("search_messages", {"subject": "x\r\nA1 EXPUNGE"}),
        ("search_messages", {"sender": "Müller"}),
        ("search_messages", {"subject": 'a"b'}),
        ("search_messages", {"since": "2026-13-01"}),
        ("search_messages", {"unread": "true"}),
        ("search_messages", {"cc": "alice"}),
        ("get_message", {"mailbox": "INBOX", "uid": True}),
        ("get_message", {"mailbox": "INBOX", "uid": 0}),
        ("get_message", {"mailbox": "INBOX", "uid": "5"}),
        ("create_draft", DRAFT | {"to": []}),
        ("create_draft", DRAFT | {"to": "carol@example.com"}),
        ("create_draft", DRAFT | {"to": ["not-an-address"]}),
        ("create_draft", DRAFT | {"to": ["carol@example.com\r\nBcc: evil@example.com"]}),
        ("create_draft", DRAFT | {"to": ["boss@example.com <evil@example.com>"]}),
        ("create_draft", DRAFT | {"to": ["carol@example.com, evil@example.com"]}),
        ("create_draft", DRAFT | {"to": ["carol@example.com"] * 51}),
        ("create_draft", DRAFT | {"cc": ["müller@example.com"]}),
        ("create_draft", DRAFT | {"bcc": [None]}),
        ("create_draft", DRAFT | {"subject": ""}),
        ("create_draft", DRAFT | {"subject": "Hi\r\nBcc: evil@example.com"}),
        ("create_draft", DRAFT | {"subject": "Hi\n"}),
        ("create_draft", DRAFT | {"subject": "Hi\u2028there"}),
        ("create_draft", DRAFT | {"subject": "x" * 501}),
        ("create_draft", DRAFT | {"body": 5}),
        ("create_draft", DRAFT | {"body": "nul\x00byte"}),
        ("create_draft", DRAFT | {"body": "\ud800"}),
        ("create_draft", DRAFT | {"body": "x" * 50_001}),
        ("create_draft", DRAFT | {"in_reply_to": "INBOX/2"}),
        ("create_draft", DRAFT | {"in_reply_to": {"mailbox": "INBOX"}}),
        ("create_draft", DRAFT | {"in_reply_to": {"mailbox": 'INBOX" x', "uid": 2}}),
        ("create_draft", DRAFT | {"in_reply_to": {"mailbox": "INBOX", "uid": True}}),
    ],
)
async def test_invalid_input_rejected_before_any_traffic(
    connector, tool: str, arguments: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        await getattr(connector, tool)(access_token="", **arguments)
    assert FakeIMAP.commands == []
    assert FakeAsyncClient.calls == []


# === CREDENTIALS ===


async def test_credentials_are_fetched_once_and_cached(connector) -> None:
    await connector.list_folders(access_token="")
    await connector.list_folders(access_token="")
    assert FakeAsyncClient.calls == [
        METADATA_URL,
        f"{SM_BASE}/icloud-mail-username/versions/latest:access",
        f"{SM_BASE}/icloud-mail-app-password/versions/latest:access",
    ]


async def test_secret_manager_refusal_is_sanitized(connector) -> None:
    FakeAsyncClient.status[f"{SM_BASE}/icloud-mail-app-password/versions/latest:access"] = 403
    with pytest.raises(
        ValueError, match=r"Secret Manager refused icloud-mail-app-password \(HTTP 403\)"
    ):
        await connector.list_folders(access_token="")
    assert FakeIMAP.commands == []


async def test_missing_project_is_a_readable_error(connector, monkeypatch) -> None:
    monkeypatch.delenv("GCP_PROJECT")
    with pytest.raises(ValueError, match="GCP_PROJECT is not configured"):
        await connector.list_folders(access_token="")


async def test_login_failure_is_sanitized_and_drops_cached_creds(connector) -> None:
    FakeIMAP.login_error = imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] {USER} {PASS}")
    with pytest.raises(ValueError, match="iCloud login failed") as excinfo:
        await connector.list_folders(access_token="")
    assert USER not in str(excinfo.value)
    assert PASS not in str(excinfo.value)
    FakeIMAP.login_error = None
    await connector.list_folders(access_token="")
    assert FakeAsyncClient.calls.count(METADATA_URL) == 1  # token still cached
    assert len(FakeAsyncClient.calls) == 5  # both secrets re-fetched after the failure


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (TimeoutError("timed out"), "iCloud IMAP timed out"),
        (ssl.SSLError("bad cert"), "TLS error connecting to iCloud IMAP"),
        (OSError(f"refused {PASS}"), "Could not connect to iCloud IMAP"),
        (imaplib.IMAP4.abort(f"socket error {PASS}"), "iCloud IMAP request failed"),
    ],
)
async def test_transport_errors_are_sanitized(connector, error, message: str) -> None:
    FakeIMAP.connect_error = error
    with pytest.raises(ValueError, match=message) as excinfo:
        await connector.list_folders(access_token="")
    assert PASS not in str(excinfo.value)


async def test_no_credentials_or_mail_content_in_logs(connector, caplog) -> None:
    term = "SEARCHTERM-SENTINEL"
    failures = []
    with caplog.at_level("DEBUG"):
        # Successful reads: their content must not be logged anywhere.
        await _call(connector, "get_message", {"mailbox": "INBOX", "uid": 2})
        await _call(connector, "get_message", {"mailbox": "INBOX", "uid": 1})
        await _call(connector, "list_messages", {})
        # Failures: these are logged by the dispatcher, so sanitization must hold.
        FakeIMAP.search_error = imaplib.IMAP4.error(f'SEARCH BAD "{term}"')
        failures.append(await _call(connector, "search_messages", {"subject": term}))
        failures.append(await _call(connector, "search_messages", {"subject": term + "\r\n"}))
        FakeIMAP.login_error = imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] {USER} {PASS}")
        failures.append(await _call(connector, "list_folders", {}))
        FakeIMAP.connect_error = OSError(f"connect failed for {USER}")
        failures.append(await _call(connector, "list_folders", {}))
    assert "Tool search_messages failed" in caplog.text  # failures are logged, so checks bite
    assert all(f["result"]["isError"] for f in failures)
    for leak in (
        USER,
        PASS,
        term,
        "BODY_SENTINEL",
        "HTML_SENTINEL",
        "Invoice",
        "alice@example.com",
    ):
        assert leak not in caplog.text
        assert leak not in json.dumps(failures)
