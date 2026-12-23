# Code Jobs Connector Setup

Native connector (`auth_mode="none"`, so there is no OAuth app, redirect URI or scope to
set up). It lets an MCP client hand work to Claude Code on a computer you own, then check
on it, follow it up or cancel it.

The connector only forwards calls to a **job runner**, a small HTTP service you run on that
computer and reach over Tailscale. Every limit belongs in the runner, not here.

## Before you enable it

**Anyone who can call this connector can run code on your computer.** So:

- Put `/oauth/authorize` behind a real identity gate (for example Cloudflare Access) and set
  `broker.oauth.consent_access_gate`. The broker's consent page has no login of its own.
- Do **not** add `code_jobs` to an app's `allowed_connectors`, and give every app a list: an
  empty one means all connectors. That list only governs `X-App-Id`/`X-Broker-Key` clients,
  which skip the OAuth consent step.

## 1. The job runner

The runner must answer `POST <CODE_JOBS_RUNNER_URL>/v1/<tool>`, with the tool's arguments as
a JSON object and an `Authorization: Bearer <token>` header:

- `200` with a JSON object, which is passed to the client as it is.
- `401` when the token is wrong. It must check this before it does anything else, because the
  connector then re-reads the token and tries once more.
- Any other status with `{"error": "<one plain sentence>"}`. The sentence goes to the client
  and may be read aloud, so it must not hold secrets.

It should listen on its Tailscale address only, accept calls only from the broker, and
enforce its own limits: which projects, how long, how much spending, and what may be pushed.

## 2. The token

Create it and store it without it landing in shell history or on screen:

```bash
openssl rand -hex 32 | gcloud secrets create code-jobs-runner-token --data-file=- --project=<project>
```

Give the VM's service account access to this one secret:

```bash
gcloud secrets add-iam-policy-binding code-jobs-runner-token --project=<project> \
  --member="serviceAccount:<vm-sa-email>" --role=roles/secretmanager.secretAccessor
```

Then put the same token on the runner. The connector reads it at call time with the VM
service account's metadata-server token and keeps it in memory only. It never goes in `.env`.

## Environment

| Var | Required | Meaning |
|---|---|---|
| `CODE_JOBS_RUNNER_URL` | yes | `http://<Tailscale IP address>:<port>`. Only a Tailscale address (`100.64.0.0/10`) is accepted, because the token travels over plain HTTP inside the encrypted tailnet |
| `GCP_PROJECT` | yes | Project that holds the secret (already set for the `gcp` connector) |

## Tools

| Tool | Arguments | What it does |
|---|---|---|
| `start_job` | `repo`, `title`, `prompt`, `mode` (`report` or `build`) | Queues a job and returns its `job_id` straight away. The description tells the client to read the repo, mode and a one-sentence summary back to you and get a yes first |
| `job_status` | `job_id` (optional; the most recent job if left out) | How a job is going, worded to be read aloud |
| `list_jobs` | none | The latest jobs and the projects jobs can use |
| `follow_up` | `job_id`, `message` | Sends another message to the same Claude Code session |
| `cancel_job` | `job_id` | Stops a queued or running job |

The read-back is only an instruction to the client. To be asked before each new job, set
`start_job` and `follow_up` to **Always ask** in Claude. **Needs approval** is weaker: when a
chat is in Auto mode, Claude can run those tools without asking.

## Enable

Add `code_jobs` to `broker.connectors`. Clients connect at `<public_url>proxy/code_jobs/mcp`.

## Rotate / revoke

- Rotate: put the new token on the runner, then
  `gcloud secrets versions add code-jobs-runner-token --data-file=-`. The connector picks it
  up on its next call.
- Revoke: stop the runner, or remove `code_jobs` from `broker.connectors` and restart.
