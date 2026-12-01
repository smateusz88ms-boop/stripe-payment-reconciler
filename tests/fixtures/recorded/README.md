# Recorded Stripe payloads

Real payloads from a Stripe **sandbox** (test mode), recorded on December 1, 2026 with Stripe
CLI 1.55.17. Used by `tests/test_recorded_payloads.py` and `test_recorded_stripe_payloads_pg`.

| File | How it was produced |
|---|---|
| `2026-11-18.endive/session_without_shipping.json` | `stripe trigger checkout.session.completed` |
| `2026-11-18.endive/dispute_before_session.json` | the same trigger, paid with `tok_createDispute` |
| `2026-11-18.endive/refunds_after_shipping_session.json` | the trigger with shipping address collection, then `stripe refunds create` (partial, then the rest), then `stripe events resend` of the first event |
| `2025-03-31.basil/checkout_sessions_page.json` | `GET /v1/checkout/sessions?expand[]=data.payment_intent.latest_charge` with `Stripe-Version: 2025-03-31.basil` |

Webhook files are JSON arrays of events in the order `stripe listen --forward-to` delivered them.
They are in the account's default API version, which is what an endpoint without a pinned
version receives. Unrelated events from the same runs (`payment_intent.*`, `refund.*`,
`product.*`, ...) were left out, except a few kept on purpose to check they are ignored.

## Anonymization

Apart from the list below, every value is exactly what Stripe sent (re-serialized with sorted
keys).

- Every Stripe id (`evt_`, `cs_test_`, `pi_`, `ch_`, `du_`, `pm_`, `txn_`, `req_`, ...) is
  replaced by `<prefix>Rec<NNNNN>`, consistently across files. Real ids embed part of the
  account id.
- `client_secret` suffixes, `receipt_url`, the Checkout `url`, card `fingerprint`,
  `idempotency_key`, success/cancel URLs and the account's display name are replaced.
- Names, emails and addresses are Stripe's own test-fixture values (`Jenny Rosen`,
  `stripe@example.com`) or made up for the recording (`Jane Buyer`, `1 Market St`).

`test_recorded_fixtures_are_anonymized` fails if a real-looking id, secret or receipt link
appears in these files.
