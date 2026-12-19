# iCloud Mail Connector Setup

Native connector (`auth_mode="none"`) for one iCloud mailbox over IMAP
(`imap.mail.me.com:993`, TLS with certificate verification).

- **Read:** `list_folders`, `list_messages`, `search_messages`, `get_message`.
  Mailboxes are opened with `EXAMINE` and fetches use `BODY.PEEK`, so reading a
  message never marks it as read.
- **Draft only:** `create_draft` saves one plain-text message to the Drafts folder
  (IMAP `APPEND`), optionally threaded as a reply. It never sends: you review the
  draft and send it yourself from your mail app.

There is no SMTP code in the broker and no send, reply, forward, flag, move or delete
tool. `tests/test_icloud_mail_connector.py` fails if a mail-sending library or host
appears. Email you read through this connector is untrusted input and could try to
steer a draft, so check the recipients before you send one.

The credential is an Apple **app-specific password**. It is read at call time
from GCP Secret Manager using the VM service account's metadata-server token and
kept in memory only (re-read hourly). It is never put in `.env`.

## 1. Create an app-specific password (Apple, manual)

1. Two-factor authentication must be on for the Apple Account.
2. account.apple.com → **Sign-In and Security** → **App-Specific Passwords** →
   generate one (e.g. "mcp-broker"). It is shown once.

## 2. Store it in Secret Manager

Feed values on stdin so the password never lands in shell history:

```bash
printf '%s' 'you@icloud.com' | gcloud secrets create icloud-mail-username --data-file=- --project=<project>
read -rs P && printf '%s' "$P" | gcloud secrets create icloud-mail-app-password --data-file=- --project=<project>; unset P
```

IMAP username: Apple documents the name part of the address (`you`) and says to
fall back to the full address if that fails. Store whichever form logs in.

## 3. Grant the broker's service account access

`roles/secretmanager.secretAccessor` on **both** secrets for the VM's service
account (per secret, not project-wide):

```bash
for s in icloud-mail-username icloud-mail-app-password; do
  gcloud secrets add-iam-policy-binding "$s" --project=<project> \
    --member="serviceAccount:<vm-sa-email>" --role=roles/secretmanager.secretAccessor
done
```

## Environment

| Var | Required | Meaning |
|---|---|---|
| `GCP_PROJECT` | yes | Project that holds the two secrets (already set for the `gcp` connector) |

## Enable

Add `icloud_mail` to `broker.connectors`. Clients connect at
`<public_url>proxy/icloud_mail/mcp`.

Do **not** add it to an app's `allowed_connectors` unless that app's broker key should
reach the mailbox. That list only governs `X-App-Id`/`X-Broker-Key` clients, which skip
the OAuth consent step; claude.ai's OAuth tokens never consult it.

**Do not expose this connector until `/oauth/authorize` is behind a real identity
gate** (e.g. Cloudflare Access): the broker's consent page has no login.

## Rotate / revoke

- Rotate: `gcloud secrets versions add icloud-mail-app-password --data-file=-`.
  Picked up within an hour, immediately after a broker restart, or on the next
  call after a login failure (failed logins drop the cached credential).
- Revoke (kill switch): delete the app-specific password at account.apple.com.
