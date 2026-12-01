# Stripe Payment Reconciler

![CI](https://github.com/smateusz88ms-boop/stripe-payment-reconciler/actions/workflows/ci.yml/badge.svg)

**Proves that every Stripe payment has exactly one correct order, and that refunded,
disputed or test-mode orders never reach your shipping queue.**

Typical symptoms this prevents in Stripe + Supabase / Lovable / no-code stacks:

- a customer paid, closed the tab before the "thank you" page, and the order was never created;
- Stripe retried a webhook and the customer got two shipments;
- an order was refunded, but it still went out to the warehouse;
- test purchases ended up in the fulfillment export.

The full audit, including the code, Stripe and Supabase configuration checks this tool cannot
see on its own, is in [AUDIT_CHECKLIST.md](AUDIT_CHECKLIST.md).

## Failure modes handled

Each row is backed by a named test.

| Failure mode | Behaviour | Test |
|---|---|---|
| Stripe delivers the same event 3× | one order, later deliveries reported as `duplicate` | `test_replayed_event_is_idempotent`, `test_concurrent_duplicate_deliveries_create_one_order` |
| `charge.refunded` arrives before `checkout.session.completed` | final status `refunded`, never queued | `test_out_of_order_refund`, `test_final_status_is_independent_of_delivery_order` |
| Forged / missing / stale signature | `400`, nothing written | `test_invalid_signature_rejected`, `test_signature.py` |
| Test-mode payment | stored, never fulfillable | `test_test_mode_excluded_from_fulfillment` |
| Buyer closes the tab after paying | order created from the webhook | `test_order_created_without_success_page` |
| Partial refund | stays in queue, flagged `partially_refunded` | `test_partial_refund_keeps_fulfillment` |
| Refund lands between "queue read" and "mark shipped" | shipping refused (`409`) | `test_refund_cannot_be_shipped_after_queue_read` |
| Webhook endpoint was down, event never processed | reconciliation reports `missing_order` | `test_lost_webhook_is_found_by_reconciliation` |
| Stripe API `2025-03-31.basil` moved `shipping_details` | both payload shapes parsed | `test_shipping_details_basil_api`, `test_shipping_details_legacy_api` |
| Processing fails mid-way | full rollback, Stripe retry is processed (not swallowed) | `test_failed_processing_does_not_consume_event` |
| Two first events for one order race | DB unique constraint + retry converge to one order | `test_concurrent_first_events_converge` |
| Real Stripe delivery: `charge.dispute.created` before `checkout.session.completed` | final status `disputed`, never queued (recorded sandbox payloads) | `test_recorded_dispute_arrives_before_session`, `test_recorded_stripe_payloads_pg` |

## Architecture

```mermaid
flowchart LR
    S[Stripe] -- signed webhook --> W[POST /webhooks/stripe]
    W --> V{signature<br/>verified?}
    V -- no --> R400[400]
    V -- yes --> TX[(one DB transaction:<br/>claim event id + merge order facts)]
    TX --> Q[[fulfillment_queue view<br/>live, paid, not refunded, has address]]
    NF[n8n: ship paid orders<br/>every 5 min] -->|"GET /fulfillment-queue"| Q
    NF --> WH[warehouse / 3PL]
    NF -->|"POST /orders/:id/fulfill<br/>row lock + re-check"| TX
    NF -.->|"409: refunded after read"| SL[Slack alert]
    C[reconcile CLI / API] -- read-only restricted key --> SA[Stripe API]
    C --> TX
    C --> REP[JSON + HTML report<br/>exit code 2 on findings]
    NR[n8n: daily alert] -->|"GET /reconciliation"| C
    NR -.->|findings| SL
    NR -.->|HTML report| EM[email]
```

Layers: `domain/` (pure, no I/O) → `services/` (use cases) → `adapters/` (PostgreSQL, Stripe HTTP) → `api/`, `cli.py`.

### Design decisions

- **Status is derived, never set.** An order stores facts (amounts, payment state, dispute state,
  ship time). `derive_status()` is a pure function of those facts, and every merge is monotonic
  (`max`, precedence, newest observation). The final status does not depend on event delivery order;
  a test checks every permutation.
- **Synchronous, transactional processing.** Event claim (`INSERT … ON CONFLICT DO NOTHING` on the
  event id) and order update share one transaction. On any error the whole transaction rolls back
  and the endpoint returns `5xx`, so Stripe retries. A queue-based "ack first, process later" design
  would add a failure mode without benefit at this write volume.
- **Shipping eligibility enforced twice:** by the domain (`mark_fulfilled` guard under a row lock)
  and by the database (`fulfillment_queue` view + `CHECK` constraints). An integration test asserts
  that the view and the domain predicate agree.
- **No Stripe SDK in the hot path.** Signature verification follows Stripe's documented v1 scheme
  and supports several secrets at once (secret rolling). The reconciliation client pins the
  `Stripe-Version` header explicitly.

## Quick start

```bash
docker compose up -d db
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env && set -a && . ./.env && set +a
reconciler migrate
uvicorn reconciler.api.main:create_app --factory --port 8000

# second terminal: forward test-mode events and set STRIPE_WEBHOOK_SECRETS to the printed whsec_
stripe listen --forward-to localhost:8000/webhooks/stripe
stripe trigger checkout.session.completed

reconciler reconcile --since 2026-11-01 --until 2026-12-01 --out-dir reports
```

## Reconciliation report

`reconcile` writes a JSON file and a self-contained HTML report (no external assets, prints to a
US Letter PDF). Each finding has a severity, an amount at risk and a plain-English recommended
action:

| Severity | Findings | Amount at risk |
|---|---|---|
| Critical | refunded or unpaid order still queued for shipping | order value |
| High | paid in Stripe with no order; one payment with several orders | amount paid; one payment per extra order |
| Medium | order total differs from the Stripe charge | the difference |
| Low | order marked paid with no Stripe payment | order value |

Amounts at risk are totalled per currency and never added across currencies. A payment or order
with several findings is counted once, under its most severe finding; the other findings name
where the amount was counted. An unpaid order in the shipping queue is reported as critical
only, not again as an order without a payment.

Links open the payment (`/payments/pi_…`) in the Stripe Dashboard, under `/test/` for test-mode
reports, using Stripe's PaymentIntent or, when Stripe has none, the one the store recorded. A
checkout that never created a payment is listed by its `cs_…` id without a link: Dashboard
search does not find Checkout Session ids. Set `REPORT_BUSINESS_NAME` to put the store's name on
the report.

## Auditing a client's database

`reconciler audit` runs the same six checks against a client's own Supabase/Postgres orders
table, without deploying anything. It only reads, and writes the same JSON and HTML report
(`audit-<timestamp>.*`). It needs a Stripe key and a database URL, nothing else.

```bash
export STRIPE_API_KEY=rk_live_...     # restricted key, read-only
# Supabase Session Pooler: the user name carries the project ref
export AUDIT_LEDGER_URL='postgresql://auditor.<project-ref>:<password>@<pooler-host>:5432/postgres?sslmode=require'
reconciler audit --since 2026-11-01 --until 2026-12-01 --livemode \
    --mapping examples/supabase-orders.toml --out-dir reports
```

- **Mapping.** Without `--mapping`, the audit expects a typical Lovable/Supabase table
  (`public.orders` with `stripe_session_id`, `amount` in cents, `status`, `created_at`).
  [`examples/supabase-orders.toml`](examples/supabase-orders.toml) documents every option:
  schema and table, column names, amounts in `cents` or `major` units (converted with `Decimal`),
  and which `status` values mean "paid" or "waiting to ship". The rules are not SQL: just
  `column = ["value", ...]`, `"is null"` or `"is not null"`, combined with AND.
- **Read-only, twice.** The session has `default_transaction_read_only = on` and every query
  runs in `BEGIN READ ONLY`. There is one parameterized `SELECT`, table and column names are
  quoted identifiers, `statement_timeout` is 30 s, and a window with more than 100,000 orders
  stops with a clear error.
- **Secrets.** Use `AUDIT_LEDGER_URL` rather than `--ledger-url` (the flag wins if both are
  given) so the password stays out of shell history. URL parameters such as `sslmode=require`
  are kept. The password is masked in all output. A full `sk_live_` key works but prints a
  warning; a test key in a `--livemode` audit (or the reverse) is refused.
- **Window edges.** A client's `created_at` is not Stripe's timestamp, so orders are read with
  the same 24-hour margin as Stripe. A finding is reported only in the window where it happened.

Give the audit its own Postgres role, read-only on the orders table. If the table has row level
security (Supabase tables should, see
[A4](AUDIT_CHECKLIST.md#a4-supabase-rls-blocks-client-writes-to-orders-and-payments)), the role
also needs a select policy. Without one it sees an empty table, so every payment would be
reported as "Paid but no order". The CLI warns when that happens.

```sql
create role auditor with login password '<long random password>';
grant usage on schema public to auditor;
grant select on public.orders to auditor;
create policy "auditor reads orders" on public.orders for select to auditor using (true);
-- after the audit (on Supabase, `drop owned by auditor` is refused: `postgres` is not a superuser):
drop policy "auditor reads orders" on public.orders;
revoke select on public.orders from auditor;
revoke usage on schema public from auditor;
drop role auditor;
```

Through Supabase's Session Pooler (`<region>.pooler.supabase.com:5432`) the role
logs in as `auditor.<project-ref>`, the same way `postgres` becomes `postgres.<project-ref>` in
the dashboard's pooler string. A plain `auditor` is rejected with `no tenant identifier`.

## n8n workflows

[`n8n/`](n8n/) has two importable workflows, verified on `n8nio/n8n:2.49.9`:

- **`reconciliation-alert.json`**: reconciles the previous UTC day every morning. On findings it
  posts an urgent Slack message (counts, amount at risk per severity, Stripe links) and emails the
  HTML report.
- **`fulfillment-ready.json`**: the pull model. Every 5 minutes it reads `GET /fulfillment-queue`,
  hands each order to the warehouse, then calls `POST /orders/{id}/fulfill`. If a refund or
  dispute landed in between, the API answers `409` and Slack gets a "Stop this shipment" alert.

The exports contain no credentials or instance URLs: the admin token, Slack and SMTP live in n8n
credentials, everything else in one Settings node. Setup steps are in
[n8n/README.md](n8n/README.md).

## Tests

```bash
ruff check .                             # lint
pytest                                   # unit + API (in-memory adapter)
TEST_DATABASE_URL=postgresql://reconciler:reconciler@localhost:5432/reconciler pytest -m integration
```

CI runs `ruff check .` and the full suite against PostgreSQL 16, and fails if integration tests
are skipped. `tests/test_readme.py` fails if a test named in the failure-mode table above is
renamed or removed; `tests/test_audit_checklist.py` does the same for
[AUDIT_CHECKLIST.md](AUDIT_CHECKLIST.md) and checks its Part B against the report template.
`tests/test_n8n_workflows.py` checks the n8n exports: valid graphs, no secrets or private URLs,
every HTTP call matches a FastAPI route, and alert wording matches the report.
`reconciler audit` is tested against a Supabase-like table in its own schema: same findings as
`reconcile` on the same data, writes refused, row limit, timeout, hostile identifiers and ids.

Most webhook payloads in the tests are synthetic: `tests/factories.py` builds them by hand
following Stripe's API reference and signs them with Stripe's documented v1 scheme.
`tests/fixtures/recorded/` adds real payloads recorded from a Stripe sandbox and anonymized:
three webhook sequences in the order Stripe delivered them (API version `2026-11-18.endive`) and
one `GET /v1/checkout/sessions` page as `StripeReadClient` reads it (`2025-03-31.basil`).
`tests/test_recorded_payloads.py` and `test_recorded_stripe_payloads_pg` replay them, re-signed.

### Verified on live accounts

Beyond the 325 automated tests (run against a local PostgreSQL 16), the tool was checked end to
end on December 1, 2026:

- **Stripe sandbox, real webhooks.** `uvicorn` + `stripe listen --forward-to` (Stripe CLI
  1.55.17) with `stripe trigger checkout.session.completed` and `charge.refunded`, a session
  paid with the dispute test card (`charge.dispute.created`), a session with shipping address
  collection, partial and full refunds, and `stripe events resend`. Every delivery got `200`;
  orders ended `paid`, `partially_refunded` → `refunded`, and `disputed` (the dispute arrived
  before its session); the resent event was a no-op. Events came in the account's default API
  version (`2026-11-18.endive`), not the `basil` version the API client pins, and parsed the same.
- **Stripe API.** `StripeReadClient` listed the sandbox's sessions with the expanded latest
  charge, on both `2025-03-31.basil` and `2026-11-18.endive`, with correct refunded amounts.
- **Supabase.** `reconciler audit` against a real project (PostgreSQL 17) through the Session
  Pooler with `sslmode=require` (TLS confirmed), using the role and policy SQL above on a test
  table with RLS enabled. The pooler kept `default_transaction_read_only` and
  `statement_timeout`; inserts were refused both by the read-only transaction and by the role's
  grants; without the policy the role saw 0 rows and the CLI warned. Rows seeded against the
  sandbox's payments produced all six finding types, with `dashboard.stripe.com/test/...` links.
  The test table, policy and role were removed afterwards.

- **Dashboard links.** Opened in a signed-in browser on the sandbox: `/test/payments/pi_…`
  showed the disputed payment (Stripe redirects `/test/...` to the active sandbox's
  `/acct_…/test/...`). A `/test/search?query=cs_…` link returned "No search results found", so
  reports no longer link Checkout Session ids.

Not verified: live-mode keys and payments, Supabase's direct (non-pooler) connection, the
transaction pooler (port 6543), and Slack/SMTP delivery from the n8n workflows.

## HTTP API

| Method | Path | Auth |
|---|---|---|
| `POST` | `/webhooks/stripe` | Stripe signature |
| `GET` | `/fulfillment-queue?limit=100` | `Bearer ADMIN_API_TOKEN` |
| `POST` | `/orders/{id}/fulfill` | `Bearer ADMIN_API_TOKEN` |
| `GET` | `/reconciliation?since=…&until=…&format=json\|html` | `Bearer ADMIN_API_TOKEN` |
| `GET` | `/health` | none |
