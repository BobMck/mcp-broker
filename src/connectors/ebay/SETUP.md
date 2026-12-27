# eBay UK Connector Setup

Native connector (`auth_mode="none"`) for public eBay UK data.

| Tool | eBay API | Scope |
|---|---|---|
| `search_listings` | Browse `item_summary/search` | `https://api.ebay.com/oauth/api_scope` |
| `get_listing` | Browse `get_item_by_legacy_id`, `get_items_by_item_group` | same |
| `suggest_category` | Taxonomy, and Sell Metadata for conditions | same |

It uses an **app token** (client credentials) with eBay's basic scope only. There is no eBay
sign-in, redirect URI or refresh token, so the connector cannot see or change an eBay account.
There is no buying, bidding, listing or messaging code, and
`tests/test_ebay_connector.py` fails if a tool or eBay path is added without updating it.

## Before you use it

- eBay's Buy API requirements say production use needs eBay's approval. Test your keys first.
- Read eBay's [API License Agreement](https://developer.ebay.com/join/api-license-agreement).
  It limits passing data from its "Restricted APIs" to AI tools and bans training AI on eBay
  content. None of the APIs above was labelled restricted in December 2026.
- eBay UK's business seller policy says only business sellers may use third-party tools and
  APIs. Ask eBay before adding tools that use a private seller's account.

## 1. Get production keys (eBay, manual)

1. developer.ebay.com, **Application Keys**: create a **Production** keyset.
2. eBay keeps new production keys switched off until you subscribe to, or opt out of, its
   account deletion notices, and marks them "Non Compliant". This connector stores no eBay
   data, so you can opt out: under **Alerts & Notifications**, choose Production and "Marketplace
   Account Deletion", then turn on "Exempted from Marketplace Account Deletion".

## 2. Store them in Secret Manager

Feed the values on stdin so they never reach shell history:

```bash
for s in ebay-client-id ebay-client-secret; do
  read -rsp "$s: " V && echo
  printf '%s' "$V" | gcloud secrets create "$s" --data-file=- --project=<project>
  unset V
done
```

`ebay-client-id` is the App ID and `ebay-client-secret` is the Cert ID.

## 3. Grant the broker's service account access

`roles/secretmanager.secretAccessor` on **both** secrets for the VM's service account (per
secret, not project-wide).

## Environment

| Var | Required | Meaning |
|---|---|---|
| `GCP_PROJECT` | yes | Project that holds the two secrets (already set for the `gcp` connector) |

## Enable

Add `ebay` to `broker.connectors`. Clients connect at `<public_url>proxy/ebay/mcp`.

## Limits and data

- **4,000 eBay calls a day**, counting tokens and retries. The count resets at midnight UTC. It
  is kept in `data/ebay/usage.db`: one date and one number, nothing from eBay.
- **Process-local state:** the app token is held in memory per process, and the count is a local
  file. With several replicas, each one has its own count.
- **Postage in a search can be for Click & Collect:** eBay sends only its lowest figure there, and
  home delivery can cost more. `get_listing` shows the delivery price.
- **Offers:** `accepts_offers` comes from eBay's `buyingOptions` and is `unknown` when eBay sends
  none. eBay reads several buying options as "any of these", so `offers_only` checks each result
  after the search. Pages can be short, and `total_found` is eBay's estimate before that. Nothing
  here can send an offer.
- **Personal data:** seller usernames, legal details and addresses are never copied. Emails,
  phone numbers and full UK postcodes are removed from seller text by pattern, and the seller's
  username is removed from descriptions. Some can still appear: a name or street, a UK phone
  number with fewer than 11 digits, or a postcode that reads like a measurement (`M6 5FT`).
- **Postcode:** sent to eBay only when a search includes one.

## Errors

| Message | Meaning |
|---|---|
| "eBay refused the keys" | Wrong keys, or the account deletion exemption is not set |
| "The keys lack this permission, or this API needs eBay's approval" | HTTP 403; the eBay error number is included |
| "eBay's own call limit is used up" | HTTP 429 |

## Rotate / revoke

- Rotate: add a new version of each secret. It is used when the current app token runs out
  (within two hours), or straight away after a broker restart.
- Revoke: reset the Cert ID on eBay's Application Keys page.
