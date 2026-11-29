"""iCloud Mail native connector — read-only IMAP, Secret Manager creds, validation, no leaks."""

from __future__ import annotations

import base64
import imaplib
import json
import ssl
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


# === FAKE IMAP SERVER (records every command) ===


class FakeIMAP:
    commands: list[tuple[Any, ...]] = []
    messages: dict[int, tuple[str, bytes]] = {}
    folders: list[Any] = []
    connect_error: BaseException | None = None
    login_error: BaseException | None = None
    search_error: BaseException | None = None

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


async def test_exactly_the_read_tools_are_registered(connector) -> None:
    result = await connector.handle_mcp_request(
        method="tools/list", params={}, request_id=1, access_token=""
    )
    tools = result["result"]["tools"]
    assert sorted(t["name"] for t in tools) == [
        "get_message",
        "list_folders",
        "list_messages",
        "search_messages",
    ]
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


@pytest.mark.parametrize(
    "name", ["send_message", "delete_message", "move_message", "mark_read", "create_draft"]
)
async def test_write_tools_do_not_exist(connector, name: str) -> None:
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


async def test_every_session_is_read_only(connector) -> None:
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
