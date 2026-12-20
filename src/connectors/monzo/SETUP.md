# Monzo Connector Setup

Native connector (`auth_mode="none"`) for **your own** Monzo account. Monzo's developer API
is not for public apps: you may only connect your own account, or a few people you
explicitly allow. This connector allows exactly one Monzo user, the first to log in.

**Read tools:** `list_accounts`, `get_balance`, `list_pots`, `list_transactions`,
`spending_summary`, `budget_status`, `list_uncovered_transactions`.

**Money tools:** `move_to_pot`, `move_from_pot` and `cover_transaction`, between your current
account and your own pots only. Nothing here can pay anyone else. They are off until you add
`moves` to `monzo.yaml` (step 4), and they act straight away, with no confirmation step.
`cover_transaction` pays your current account back for one payment; it also needs `covers`.

## How it handles credentials

| What | Where |
|---|---|
| Client ID and secret | Secret Manager: `monzo-client-id`, `monzo-client-secret`. Read when needed, never in `.env` |
| Refresh token | Secret Manager: `monzo-refresh-token`. Each refresh adds a version, then destroys the older ones |
| Access token | Memory only. A restart fetches a new one with the refresh token |
| Transactions, and which payments are covered | `data/monzo/monzo.db` (SQLite, mode 600) |
| Every move, refusal, failure and dry run | `data/monzo/audit.jsonl` (mode 600, only ever appended to) |

With a destroy delay set on `monzo-refresh-token` (below), "destroy" disables a version at
once and deletes it when the delay ends. Google bills disabled versions, so don't leave
them to pile up.

**Run one broker instance only.** The access token, pending logins and the lock around
refreshes belong to one process, and the history is a local file. This holds even with the
Firestore store backend, which lets the rest of the broker run on several.

## 1. Create the Monzo client

At [developers.monzo.com](https://developers.monzo.com), create an OAuth client:

- **Confidentiality:** Confidential. Other clients get no refresh token.
- **Redirect URL:** `<public_url>monzo/callback`, for example `https://mcp.example.com/monzo/callback`

## 2. Store the secrets

```bash
P="--project=<project>"
SA="serviceAccount:<vm-sa-email>"
read -r  V && printf '%s' "$V" | gcloud secrets create monzo-client-id     --data-file=- $P; unset V
read -rs V && printf '%s' "$V" | gcloud secrets create monzo-client-secret --data-file=- $P; unset V
gcloud secrets create monzo-refresh-token --version-destroy-ttl=86400s $P   # stays empty until you log in

for S in monzo-client-id monzo-client-secret monzo-refresh-token; do
  gcloud secrets add-iam-policy-binding "$S" --member="$SA" --role=roles/secretmanager.secretAccessor $P
done
gcloud secrets add-iam-policy-binding monzo-refresh-token --member="$SA" \
  --role=roles/secretmanager.secretVersionManager $P
```

In zsh, write `${=P}` instead of `$P`.

## 3. Protect the login pages

`/monzo/login`, `/monzo/callback` and `/monzo/status` skip the broker key, because a browser
can't send one. They need a Cloudflare Access login instead, and the broker checks it:

1. Add `<your-domain>/monzo/*` to the Access application that covers `/oauth/authorize`, so
   both share one AUD tag.
2. Set `broker.oauth.consent_access_gate` in `settings.yaml`. Without it, these pages refuse
   everyone.

## 4. Write `monzo.yaml`

It sits next to `settings.yaml` (`/app/monzo.yaml` in the container, mounted read-only). It
is personal data, so keep it out of this repository. Amounts are in pence.

```yaml
salary:
  description_contains: EXAMPLE EMPLOYER   # the payment that starts each budget month
  min_amount_pence: 100000                 # ignores smaller payments, such as expenses
# current_account_id: acc_...              # only if you have two personal accounts
budget:
  - name: Bills
    monthly_pence: 50000
    pot_id: pot_...                        # from list_pots
    categories: [bills]                    # Monzo categories that count towards this line
  - name: Weekly spending
    monthly_pence: 40000
    weekly_pence: 9000                     # moved to the main account every Monday
    pot_id: pot_...
    categories: [groceries, eating_out]
  - name: Emergency
    target_pence: 300000
    pot_id: pot_...
  - name: Float
    monthly_pence: 20000
    main_account: true                     # held in the main account, not a pot
```

To turn on the money tools, add:

```yaml
moves:
  max_transfer_pence: 10000
  max_daily_pence: 20000                   # in and out added together, per UK day
  min_main_balance_pence: 5000             # a move into a pot must leave at least this much
  allowed_pots: [pot_..., pot_...]         # every pot the tools may touch
  never_withdraw: [pot_...]                # deposit-only; must also be in allowed_pots
```

To pay the current account back from pots, also add:

```yaml
covers:
  never: [example streaming, example bank]   # payments no pot ever pays back
  pots:                                      # the first pot that matches wins
    - pot_id: pot_...                        # fuel: before the shop's own rule
      merchants: [example shop pay at pump]
      merchant_codes: ["5541", "5542"]       # card networks' shop types (MCC), in quotes
    - pot_id: pot_...                        # food
      merchants: [example shop]
      categories: [groceries]                # only when no merchant rule matches
```

Names are matched as whole words in the merchant, payee or description, ignoring case and
apostrophes. Use the text Monzo shows in `list_transactions`, which is often cut short. Each
pot must be in `allowed_pots` and not in `never_withdraw`.

The file is read on every call. With a Docker mount of this single file, recreate the
container after replacing it: the mount keeps showing the old one. A mistake in the file
stops `budget_status` and the money tools, and the error names the field.

### How moves stay safe

- **Limits:** today's total is read back from the audit log, so a restart doesn't reset it.
- **Minimum balance:** a move into a pot is refused if it would leave less than
  `min_main_balance_pence` in the main account. The balance is read just before the move, so a
  card payment at the same moment can still take it lower.
- **No audit log, no move:** if the log can't be read or written, the move is refused. To stop
  the broker editing its own log, make it append-only on the host:
  `sudo chattr +a data/monzo/audit.jsonl`.
- **Lost replies:** if Monzo doesn't answer, the tool says the money may or may not have moved.
  Check the balances first. If it hasn't moved, ask for the same move again. Within 24 hours
  of the last try that reuses the same `dedupe_id`, which Monzo's docs say is carried out
  once. They don't say how long Monzo remembers it.

### How covers stay safe

- **What can be covered:** settled card payments and Direct Debits out of the current account,
  up to 7 days old. Bank transfers, Monzo Flex, refunds and the `never` list can't be.
- **Once each:** the payment is claimed in the database before Monzo is asked. If Monzo's
  answer is lost, only the same cover can be repeated.
- **Already paid back:** a payment is refused if its exact amount also came back from a pot
  (for example, by hand in the app), from Flex, or as a full refund. Partial refunds aren't
  noticed. Two payments of the same amount need two amounts back.
- **`dry_run: true`** runs every check, writes a `dry_run` line to the audit log and moves
  nothing.
- **Nothing covers payments by itself.** Someone has to ask for each one.

Going back to a version without covers stops every money tool once the log holds a cover or a
dry run: older versions refuse to move money when they can't read a line.

## 5. Enable and log in

1. Add `monzo` to `broker.connectors`. Leave it out of each app's `allowed_connectors`
   unless a broker-key client really needs your bank data. Clients that connect over OAuth
   don't use that list.
2. Open `<public_url>monzo/login`, log in with Monzo, then **approve access in the Monzo app
   straight away**. Full history is only available for 5 minutes after a login.
3. Connect your MCP client to `<public_url>proxy/monzo/mcp`.

## What the Monzo API can't do

- Create, rename, edit or delete pots, or move money between two pots directly.
- Withdraw from a pot with added security. That only works in the app.
- Return transactions older than 90 days, except in the 5 minutes after a login.
- Savings pots, pot goals and the locked flag are undocumented. `list_pots` shows
  `not provided` when Monzo leaves a field out.

## Fix or revoke

- **"Log in again":** open `/monzo/login`. Anything missing from the history is downloaded then.
- **Change the Monzo user:** delete `data/monzo/monzo.db` and log in.
- **Revoke:** delete the client at developers.monzo.com, and destroy the enabled version of
  `monzo-refresh-token`.
