# Stripe Payment Audit Checklist

This is the checklist behind a Stripe payment audit for apps built with Lovable, Bolt, Cursor,
Supabase or a similar stack. It answers two questions:

1. **Part A: Can the code, Stripe settings and database lose money?** These are manual and
   semi-automated checks of things a ledger comparison cannot see, such as a secret key in the
   frontend bundle.
2. **Part B: Has money already been lost?** These are the six automated checks run by this
   repository's `reconcile` command, in the same order as "Checks performed" in the HTML report.

Severity levels and check names match the
[reconciliation report](README.md#reconciliation-report) exactly, so the checklist and the
report read as one deliverable.

## Severity levels

| Severity | Meaning | When to fix |
|---|---|---|
| `Critical` | Could ship without payment | Today, before the next shipping batch goes out. |
| `High` | Customers paid, orders are wrong | Within 24 hours. These lead to refund requests and chargebacks. |
| `Medium` | Amounts don't match | This week. The money arrived, but the records show the wrong total. |
| `Low` | Needs a second look | Before shipping. This can be legitimate, but it is often a bug. |

Part A items have a severity based on what a defect can cause, even if no money has been lost
yet. Part B items have a fixed severity per check, the same as in the report.

## Access needed (read-only)

- **Stripe:** a restricted key (`rk_live_...`) with read access to Checkout Sessions,
  PaymentIntents and Charges, plus a "View only" Dashboard seat for webhook settings and
  delivery logs. No secret key (`sk_live_...`) and no write access. `reconciler audit` prints a
  warning if it is given an `sk_live_` key, and refuses a test key for a live audit.
- **Database:** a dedicated read-only Postgres role, or the Supabase SQL editor with the owner
  present. The checklist never writes to the client's database. For Part B, the client (or
  their developer) creates the role and removes it after the audit:

  ```sql
  create role auditor with login password '<long random password>';
  grant usage on schema public to auditor;
  grant select on public.orders to auditor;
  -- needed when the table has RLS enabled (it should, see A4); without it the role sees no rows
  create policy "auditor reads orders" on public.orders for select to auditor using (true);
  -- after the audit (`drop owned by auditor` is refused on Supabase, so revoke explicitly):
  drop policy "auditor reads orders" on public.orders;
  revoke select on public.orders from auditor;
  revoke usage on schema public from auditor;
  drop role auditor;
  ```

  The connection string is passed in `AUDIT_LEDGER_URL`, never on the command line or in
  chat. Through Supabase's Session Pooler the user name is `auditor.<project-ref>`; a plain
  `auditor` is rejected with `no tenant identifier`. `reconciler audit` also enforces read-only on its own side: a read-only session, `BEGIN
  READ ONLY`, a 30 s statement timeout and a 100,000-row limit.
- **Code:** read access to the repository, including Supabase Edge Functions and API routes.

Commands below use [`rg`](https://github.com/BurntSushi/ripgrep) (ripgrep), which skips
`node_modules` and other ignored files. `grep -rn` works too. Run probes such as `curl` and
`stripe trigger` against a staging or preview deployment in test mode, never against
production.

---

## Part A: Code, Stripe & Database Configuration Audit

| ID | Check | Severity |
|---|---|---|
| [A1](#a1-webhook-signature-is-verified-on-the-raw-body) | Webhook signature is verified on the raw body | `Critical` |
| [A2](#a2-orders-are-created-by-the-webhook-not-the-success-page) | Orders are created by the webhook, not the success page | `Critical` |
| [A3](#a3-no-secret-keys-in-the-frontend) | No secret keys in the frontend | `Critical` |
| [A4](#a4-supabase-rls-blocks-client-writes-to-orders-and-payments) | Supabase RLS blocks client writes to orders and payments | `Critical` |
| [A5](#a5-webhook-processing-is-idempotent) | Webhook processing is idempotent | `High` |
| [A6](#a6-failed-webhooks-are-retried-not-swallowed) | Failed webhooks are retried, not swallowed | `High` |
| [A7](#a7-stripe-api-version-is-pinned) | Stripe API version is pinned | `Medium` |
| [A8](#a8-test-mode-is-kept-out-of-live-orders) | Test mode is kept out of live orders | `Critical` |
| [A9](#a9-amount-and-currency-come-from-stripe-not-the-browser) | Amount and currency come from Stripe, not the browser | `Critical` / `Medium` |
| [A10](#a10-refunds-and-disputes-stop-shipping) | Refunds and disputes stop shipping | `Critical` |

### A1. Webhook signature is verified on the raw body

**What we check.** The webhook handler verifies the `Stripe-Signature` header against the exact
raw request body before it reads or trusts any field of the event.

**How we verify.**

```bash
rg -n "constructEvent(Async)?\("
rg -n "req(uest)?\.json\(\)|JSON\.parse\(|express\.json\(|bodyParser\.json\(" supabase/functions app/api pages/api server src
```

Then send an unsigned event to the staging endpoint. Anything other than `400` is a defect:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST "$STAGING_WEBHOOK_URL" \
  -H "Content-Type: application/json" \
  -d '{"id":"evt_probe","type":"checkout.session.completed","data":{"object":{}}}'
```

**Red flag.** No `constructEvent` call at all. The body is parsed (`await req.json()`,
`JSON.parse`, global `express.json()`) before verification, so the signature never matches and
the check ends up commented out or wrapped in a `try/catch` that continues anyway. The probe
returns `200` or `500`. Anyone who finds the URL can then post a fake "payment succeeded" event.

**Severity.** `Critical`

**Fix.** Read the body as text, verify, and only then use the event. Return `400` on failure and
stop.

```ts
// Supabase Edge Function (Deno)
const cryptoProvider = Stripe.createSubtleCryptoProvider();
const body = await req.text();
let event: Stripe.Event;
try {
  event = await stripe.webhooks.constructEventAsync(
    body, req.headers.get("stripe-signature") ?? "",
    Deno.env.get("STRIPE_WEBHOOK_SECRET")!, undefined, cryptoProvider,
  );
} catch {
  return new Response("Invalid signature", { status: 400 });
}
```

In Next.js route handlers use `await req.text()`. In Express, mount
`express.raw({ type: "application/json" })` on the webhook route, before any global
`express.json()`.

**In this repo:** `test_invalid_signature_rejected`,
`test_webhook_signed_garbage_is_400`, [`tests/test_signature.py`](tests/test_signature.py).

### A2. Orders are created by the webhook, not the success page

**What we check.** An order is created and marked paid only after Stripe confirms the payment by
webhook, never because the browser reached `/thank-you` or `/success`.

**How we verify.**

```bash
rg -n "session_id|CHECKOUT_SESSION_ID" src app pages
rg -n "from\(['\"](orders|payments)['\"]\)\.(insert|upsert|update)" src app pages
rg -n "payment_status" supabase/functions app/api pages/api server
```

Then, on staging in test mode, run `stripe trigger checkout.session.completed` without opening
any page and confirm that an order row appears.

**Red flag.** The success page inserts the order or sets `status = 'paid'`. No order appears
after `stripe trigger`. The webhook treats every `checkout.session.completed` as paid without
checking `payment_status`, so delayed payment methods (ACH, some wallets) are shipped before the
money arrives. Customers who close the tab after paying get no order. Anyone can open the success
URL with an old or unpaid `session_id`.

**Severity.** `Critical`

**Fix.** Create or update the order only in the webhook handler. Treat it as paid when
`payment_status` is `paid`, or on `checkout.session.async_payment_succeeded`. Mark it failed on
`checkout.session.async_payment_failed`. The success page only reads the order status and shows
"Processing your payment" until the webhook has run.

**In this repo:** `test_order_created_without_success_page`,
`test_completed_unpaid_async_session_is_unpaid`, `test_async_payment_events`.

### A3. No secret keys in the frontend

**What we check.** Stripe secret and restricted keys, webhook secrets and the Supabase service
role key exist only in server-side environments.

**How we verify.**

```bash
rg -n --hidden "(VITE|NEXT_PUBLIC|REACT_APP|EXPO_PUBLIC)_\w*(SECRET|SERVICE_ROLE|STRIPE_SK)\w*"
rg -n --hidden "sk_(live|test)_[0-9A-Za-z]{8,}|rk_live_[0-9A-Za-z]{8,}|whsec_[0-9A-Za-z]{8,}|sb_secret_"
rg -n "sk_live_|rk_live_|service_role" dist .next/static build 2>/dev/null
git log -p --all | rg -c "sk_live_|rk_live_|whsec_"
```

Also open the deployed site, view the loaded JavaScript in the browser's developer tools, and
search it for `sk_live_` and `service_role`.

**Red flag.** Any match in a `VITE_*` / `NEXT_PUBLIC_*` variable, in the built bundle, or in git
history. Any variable with one of these prefixes is shipped to every visitor's browser.

**Severity.** `Critical`

**Fix.** Roll the exposed key first (Stripe Dashboard → Developers → API keys → Roll key;
Supabase → Project Settings → API Keys). Removing it from the code is not enough, because the old key
is already public. Move secrets to server-only settings (for example `supabase secrets set`) and
use only the publishable key (`pk_live_...`) and the Supabase anon key in the browser. Use
restricted keys with the minimum permissions for background jobs.

### A4. Supabase RLS blocks client writes to orders and payments

**What we check.** Row Level Security is on for every table that holds orders or payments, and
the browser cannot insert or update those rows.

**How we verify.** In the Supabase SQL editor:

```sql
-- 1. Is RLS enabled?
select relname, relrowsecurity
from pg_class
where relnamespace = 'public'::regnamespace
  and relname in ('orders', 'payments', 'order_items');

-- 2. Which policies exist, and for whom?
select tablename, policyname, cmd, roles, qual, with_check
from pg_policies
where schemaname = 'public' and tablename in ('orders', 'payments', 'order_items');

-- 3. What can the browser roles do at all?
select table_name, grantee, privilege_type
from information_schema.role_table_grants
where table_schema = 'public'
  and table_name in ('orders', 'payments', 'order_items')
  and grantee in ('anon', 'authenticated');
```

Supabase → Advisors → Security Advisor also lists tables with RLS disabled.

**Red flag.** `relrowsecurity = false`. An `INSERT`, `UPDATE` or `ALL` policy for `anon` or
`authenticated`, especially with `qual` or `with_check` equal to `true`. An "owner can update
own order" policy also counts: the owner can then set their own order to `paid`.

**Severity.** `Critical`

**Fix.** Enable RLS, allow customers to read only their own orders, and leave all writes to the
webhook, which runs on the server with the service role. Adjust `user_id` to the real column.

```sql
alter table public.orders enable row level security;
drop policy if exists "<open policy name>" on public.orders;
create policy "Customers read their own orders" on public.orders
  for select to authenticated using ((select auth.uid()) = user_id);
revoke insert, update, delete on public.orders from anon, authenticated;
```

### A5. Webhook processing is idempotent

**What we check.** Receiving the same Stripe event twice, or two events for the same payment at
the same time, produces exactly one order and one set of side effects.

**How we verify.**

```bash
rg -n "event\.id" supabase/functions app/api pages/api server
```

```sql
-- Unique constraints on the orders table
select conname, pg_get_constraintdef(oid)
from pg_constraint
where conrelid = 'public.orders'::regclass and contype in ('p', 'u');

-- Duplicates that already exist (adjust the column name)
select stripe_checkout_session_id, count(*)
from public.orders
group by 1
having count(*) > 1;
```

Then resend a delivered event from the Stripe Dashboard (Developers → Webhooks → endpoint →
event → Resend) on staging and check that no second order or email appears.

**Red flag.** No stored `event.id`. No unique constraint on the Checkout Session or
PaymentIntent id. "Select, then insert if missing" logic without a constraint behind it.
Confirmation emails or warehouse calls sent on every delivery.

**Severity.** `High`

**Fix.** Store processed event ids and make the order key unique, in one transaction with the
order write. With supabase-js that means a Postgres function called via `rpc()`, because the
client cannot span several statements in one transaction. Remove existing duplicates before
adding the constraint.

```sql
create table if not exists public.stripe_events (
  id          text primary key,
  type        text not null,
  received_at timestamptz not null default now()
);
alter table public.orders
  add constraint orders_checkout_session_unique unique (stripe_checkout_session_id);
-- In the handler's function: insert into stripe_events ... on conflict (id) do nothing;
-- if no row was inserted, the event was already processed: return 200 and stop.
```

**In this repo:** `test_replayed_event_is_idempotent`,
`test_concurrent_duplicate_deliveries_create_one_order`, `test_concurrent_first_events_converge`.

### A6. Failed webhooks are retried, not swallowed

**What we check.** The handler returns `2xx` only after the order is saved, and returns `5xx` on
failure so Stripe retries the event.

**How we verify.** Stripe Dashboard → Developers → Webhooks → the endpoint → event deliveries,
filtered to failed. Check whether Stripe has emailed about failing deliveries or disabled the
endpoint. In code:

```bash
rg -n -A8 "catch" supabase/functions app/api pages/api server | rg "status: ?200|res\.status\(200\)|new Response\("
```

**Red flag.** A `catch` block that returns `200`. A response sent before the database write
finishes. Slow work (emails, warehouse or CRM calls) inside the request, which causes timeouts.
Failed deliveries in the log with no matching order.

**Severity.** `High`

**Fix.** Save the order first and acknowledge after the commit. On any error return `500`, so
Stripe retries (in live mode, for up to three days). Move emails and third-party calls after the
commit, or to a job that reads saved orders. After the fix, check the Part B
[Paid but no order](#b3-paid-but-no-order) result for the period when deliveries were failing.

**In this repo:** `test_failed_processing_does_not_consume_event`,
`test_consistency_error_is_500_and_retryable`, `test_lost_webhook_is_found_by_reconciliation`.

### A7. Stripe API version is pinned

**What we check.** The code and the webhook endpoint use one known Stripe API version, and
upgrades are deliberate.

**How we verify.**

```bash
rg -n -A4 "new Stripe\("
rg -n "shipping_details|collected_information" supabase/functions app/api pages/api server
```

Stripe Dashboard → Developers → Webhooks → the endpoint shows the API version used for its
event payloads. The account's default version is shown on the Developers (Workbench) overview.

**Red flag.** No `apiVersion` in the client, so the version changes with the installed SDK
release. The webhook endpoint's version differs from the one the code was written for. Code reads
fields that moved in a newer version, for example `session.shipping_details`, which moved to
`collected_information.shipping_details` in `2025-03-31.basil`, so the address silently becomes
`undefined`.

**Severity.** `Medium`

**Fix.** Set `apiVersion` explicitly in the Stripe client and use the same version for the
webhook endpoint. To upgrade, create a second endpoint on the new version, run both while the
handler accepts both payload shapes, then remove the old one.

**In this repo:** `test_shipping_details_basil_api`, `test_shipping_details_legacy_api`. The
reconciliation client sends an explicit `Stripe-Version` header (`STRIPE_API_VERSION`).

### A8. Test mode is kept out of live orders

**What we check.** Each order records whether it came from live or test mode, and test-mode
orders can never reach shipping.

**How we verify.**

```bash
rg -n "livemode" supabase/functions app/api pages/api server
```

```sql
select column_name
from information_schema.columns
where table_schema = 'public' and table_name = 'orders' and column_name = 'livemode';

-- If the column exists:
select livemode, status, count(*) from public.orders group by 1, 2 order by 1, 2;
```

Compare the production environment's keys and webhook secret with Stripe Dashboard →
Developers: production must use `sk_live_` / `pk_live_` and the live endpoint's `whsec_`.

**Red flag.** No `livemode` column and no `event.livemode` check. Test orders in the shipping
list or warehouse export. A test key or test webhook secret in production. A test card payment
(`4242 4242 4242 4242`) costs nothing, so a test order that ships is goods sent without payment.

**Severity.** `Critical`

**Fix.** Store `event.livemode` on every order. Reject events whose mode does not match the
environment. Exclude `livemode = false` from the shipping query at the database level, not only in
the UI.

**In this repo:** `test_test_mode_excluded_from_fulfillment`,
`test_test_mode_order_cannot_be_fulfilled`.

### A9. Amount and currency come from Stripe, not the browser

**What we check.** The price charged is set on the server, and the order stores the amount and
currency Stripe actually charged.

**How we verify.**

```bash
rg -n -B2 -A6 "checkout\.sessions\.create" supabase/functions app/api pages/api server
rg -n "unit_amount|price_data|amount_total|currency" supabase/functions app/api pages/api server src
```

```sql
select currency, count(*) from public.orders group by 1 order by 2 desc;
```

**Red flag.** `unit_amount` or `price` taken from the request body, so the buyer can set their
own price. The order total is saved from the cart in the browser instead of from
`session.amount_total`. Orders with a `null` or unexpected currency.

**Severity.** `Critical` if the browser can set the price Stripe charges. `Medium` if only the
stored order total can be wrong.

**Fix.** Pass Stripe Price IDs, or look prices up on the server; never accept an amount from the
client. In the webhook, save `amount_total` and `currency` from the Checkout Session and compare
the currency with the one the store sells in. Part B check
[Order totals match Stripe](#b5-order-totals-match-stripe) finds the totals that are already
wrong. A currency mismatch with an equal amount is not one of the six automated checks, so the
SQL above covers it.

### A10. Refunds and disputes stop shipping

**What we check.** A refund or a dispute removes the order from the shipping queue before it
ships, including when it arrives after the warehouse has already read the queue.

**How we verify.** Stripe Dashboard → Developers → Webhooks → the endpoint → listened events must
include `charge.refunded` and `charge.dispute.created` (and the two
`checkout.session.async_payment_*` events if delayed payment methods are on).

```bash
rg -n "charge\.refunded|charge\.dispute\.created|async_payment_(succeeded|failed)"
rg -n "for update|status.*(refunded|disputed)" supabase/functions app/api pages/api server
```

Then find the query or export that feeds shipping and check that it excludes refunded and
disputed orders.

**Red flag.** The endpoint does not listen to refund or dispute events. The shipping list is a
UI filter only. A daily CSV export with no re-check when an order is marked shipped. No row lock
between "read the queue" and "mark shipped".

**Severity.** `Critical`

**Fix.** Listen to both events and update the order status. Build the shipping list from a
database view that excludes refunded, disputed, unpaid and test-mode orders. When an order is
marked shipped, re-check its status under a row lock (`select ... for update`) and refuse with
`409` if it changed. Keep partially refunded orders shippable, but flag them for review.

**In this repo:** `test_out_of_order_refund`, `test_refund_cannot_be_shipped_after_queue_read`,
`test_partial_refund_keeps_fulfillment`, `test_not_fulfillable`,
`test_fulfillment_queue_view_matches_domain_predicate`.

---

## Part B: Automated Ledger Reconciliation

Part B compares what Stripe recorded with what the store recorded and lists every difference.
The six checks below are the six rows of "Checks performed" in the HTML report, in the same
order and with the same names.

**How we run it.**

```bash
reconciler reconcile --since 2026-11-01 --until 2026-12-01 --livemode --out-dir reports
```

For a client's own Supabase/Postgres database (nothing deployed, read-only role from
[Access needed](#access-needed-read-only)), map their `orders` table once and run `audit`:

```bash
export STRIPE_API_KEY=rk_live_...
export AUDIT_LEDGER_URL='postgresql://auditor.<project-ref>:<password>@<pooler-host>:5432/postgres?sslmode=require'
reconciler audit --since 2026-11-01 --until 2026-12-01 --livemode \
    --mapping client-orders.toml --out-dir reports
```

The mapping ([`examples/supabase-orders.toml`](examples/supabase-orders.toml)) names the table,
the Stripe id and amount columns (`cents` or `major` units) and which status values mean "paid"
and "waiting to ship".

Both commands write a JSON file and a self-contained HTML report, and exit with code `2` when
anything is found, so a scheduler can raise an alert. For ongoing monitoring,
[`n8n/reconciliation-alert.json`](n8n/README.md) runs the same checks every morning and alerts
Slack and email on findings. The rules shared by all six checks:

- **Stripe side:** Checkout Sessions in `payment` mode, read with a restricted key and an explicit
  `Stripe-Version`, with the latest charge expanded for refunds. Sessions are fetched for the
  audit window plus 24 hours on each side, so orders near the edges are not reported by mistake.
- **Store side:** orders mapped to a neutral shape (`LedgerOrder` in
  [`reconciler/domain/reconcile.py`](reconciler/domain/reconcile.py)): Stripe ids, mode, amount,
  currency, "marked paid" and "in shipping queue". A client's table is read by its own
  `created_at`, with the same 24-hour margin, and a finding is reported only in the window where
  it happened.
- **Matching:** by Checkout Session id, then by PaymentIntent id. Live and test data are never
  compared with each other.
- **Money:** amounts in the currency's smallest unit; an unknown amount counts as `0` at risk,
  never as a guess. Totals are kept per currency and never added across currencies.
- **Counting:** one transaction is one Checkout Session, or one store order Stripe has never seen.
  A transaction with several findings is counted once, at its worst severity. So is its money:
  when findings share a transaction or an order, the amount at risk is counted under the most
  severe one, and the others say where it was counted.
- **Links:** each finding links to its payment in the Stripe Dashboard (`/payments/pi_…`,
  `/test/payments/pi_…` in test mode), using Stripe's PaymentIntent or the one the store
  recorded. A checkout that never created a payment is listed by its `cs_…` id, without a link:
  Dashboard search does not find Checkout Session ids.

**In this repo:** `test_other_mode_ignored`,
`test_match_by_payment_intent_when_session_missing_in_ledger`,
`test_at_risk_is_summed_per_currency_never_across`,
`test_one_payment_with_two_findings_is_one_affected_transaction`,
`test_no_transaction_or_order_is_counted_twice_in_total_at_risk`,
`test_refunded_payment_with_two_queued_orders_counts_one_order`,
`test_finding_links_to_payment_only`,
`test_reconciliation_report_from_postgres_ledger`,
`test_audit_of_a_foreign_ledger_matches_the_reconcile_scenario`,
`test_foreign_ledger_connection_refuses_writes`,
`test_ledger_margin_avoids_false_findings_at_window_edges`,
`test_amounts_are_converted_to_minor_units_exactly`.

| ID | Check | Severity | Amount at risk |
|---|---|---|---|
| [B1](#b1-refunded-orders-waiting-to-ship) | Refunded orders waiting to ship | `Critical` | Full order value |
| [B2](#b2-unpaid-orders-waiting-to-ship) | Unpaid orders waiting to ship | `Critical` | Full order value |
| [B3](#b3-paid-but-no-order) | Paid but no order | `High` | Amount the customer paid |
| [B4](#b4-duplicate-orders) | Duplicate orders | `High` | One payment per extra order |
| [B5](#b5-order-totals-match-stripe) | Order totals match Stripe | `Medium` | The difference |
| [B6](#b6-paid-orders-without-a-stripe-payment) | Paid orders without a Stripe payment | `Low` | Full order value |

### B1. Refunded orders waiting to ship

**What we check.** Fully refunded in Stripe, still in the store's shipping queue.

**How we verify.** For each paid session, the refunded amount on its latest charge is compared
with the session total. A refund of the full amount or more, with a matching order still queued,
is a finding. Partial refunds are not flagged here; the order stays shippable.

**Red flag.** Any finding. If the order ships, the store loses both the product and the money.

**Severity.** `Critical`

**Fix.** Pull the order from the shipping queue today. If it already shipped, contact the
customer about a return. Mark the order as refunded so it can't be queued again. Root cause:
[A10](#a10-refunds-and-disputes-stop-shipping).

**In this repo:** `test_refunded_payment_still_in_queue_detected`,
`test_partially_refunded_payment_in_queue_is_fine`, `test_refunded_in_queue_risks_full_order_value`.

### B2. Unpaid orders waiting to ship

**What we check.** Checkout not paid in Stripe, order queued anyway.

**How we verify.** A session whose `payment_status` is not `paid` (an abandoned checkout, or a
delayed payment that is still pending or failed) is matched to store orders. Any matching order
in the shipping queue is a finding.

**Red flag.** Any finding. Stripe collected nothing for this order.

**Severity.** `Critical`

**Fix.** Put the order on hold and don't ship it. If the customer still wants it, send a new
payment link from Stripe and release the order only after the payment succeeds. Root causes:
[A2](#a2-orders-are-created-by-the-webhook-not-the-success-page),
[A4](#a4-supabase-rls-blocks-client-writes-to-orders-and-payments).

**In this repo:** `test_unpaid_session_in_queue_detected`, `test_unpaid_session_mapped_as_unpaid`,
`test_unpaid_in_queue_risks_order_value_and_falls_back_to_stripe_amount`,
`test_unpaid_order_in_queue_is_counted_once_not_also_as_orphan`.

### B3. Paid but no order

**What we check.** Stripe collected money, the store has no order.

**How we verify.** A paid session created inside the audit window with no matching order, by
either id, is a finding. Sessions from the 24-hour margins are used for matching only.

**Red flag.** Any finding. Nothing will ship, and the customer is likely to ask for a refund or
open a dispute.

**Severity.** `High`

**Fix.** Create the order by hand from the customer and shipping details in Stripe and email the
customer to confirm, or refund the payment if it can't be fulfilled. Check webhook delivery logs
around the payment date. Root causes: [A6](#a6-failed-webhooks-are-retried-not-swallowed),
[A1](#a1-webhook-signature-is-verified-on-the-raw-body),
[A2](#a2-orders-are-created-by-the-webhook-not-the-success-page).

**In this repo:** `test_reconciler_detects_missing_order`, `test_lost_webhook_is_found_by_reconciliation`,
`test_missing_order_outside_window_not_reported`.

### B4. Duplicate orders

**What we check.** More than one order for a single payment.

**How we verify.** All orders matching one paid session, by Checkout Session id or PaymentIntent
id, are counted. More than one is a finding.

**Red flag.** Any finding. The customer could receive several shipments while the store is paid
for one.

**Severity.** `High`

**Fix.** Keep the original order and cancel the extras before they ship. Root cause:
[A5](#a5-webhook-processing-is-idempotent).

**In this repo:** `test_duplicate_orders_detected`,
`test_duplicate_order_risks_one_payment_per_extra_order`.

### B5. Order totals match Stripe

**What we check.** Amount in the store equals the amount Stripe charged.

**How we verify.** For every matched order, the stored total is compared with the session's
`amount_total` in the smallest currency unit. Any difference is a finding.

**Red flag.** Any finding. Revenue reports and any future refund will use the wrong amount.

**Severity.** `Medium`

**Fix.** Update the order total to the amount Stripe charged. Save the final amount from Stripe
on every order, after discounts, tax and shipping. Root cause:
[A9](#a9-amount-and-currency-come-from-stripe-not-the-browser).

**In this repo:** `test_amount_mismatch_detected`, `test_amount_mismatch_risks_absolute_difference`.

### B6. Paid orders without a Stripe payment

**What we check.** Marked paid in the store, no completed payment in Stripe.

**How we verify.** Every order marked paid must match a paid session. An order that matches none
is a finding, unless it is already reported under [B2](#b2-unpaid-orders-waiting-to-ship)
(unpaid and in the shipping queue).

**Red flag.** A finding with no explanation. It can be legitimate (an invoice, cash, a free
replacement), but it often means orders are created on the success page or written from the
browser.

**Severity.** `Low`

**Fix.** Confirm how the order was paid before shipping it. If it was paid outside Stripe, note
that in the store. If not, mark it unpaid. Root causes:
[A2](#a2-orders-are-created-by-the-webhook-not-the-success-page),
[A4](#a4-supabase-rls-blocks-client-writes-to-orders-and-payments).

**In this repo:** `test_orphan_order_detected`,
`test_orphan_order_uses_order_amount_currency_and_date`,
`test_unpaid_session_not_queued_is_still_an_orphan`.

---

## Sample Audit Output

> **Sample.** Everything in this section is illustrative data. It does not describe a real
> client, store or payment.

### What the client receives

1. **Reconciliation report** (HTML, prints to a US Letter PDF): verdict, amount at risk,
   findings grouped by severity with a recommended action and a link to each payment in the
   Stripe Dashboard, and the six checks performed. A JSON copy goes to the developer.
2. **Prioritized fix list**: every Part A and Part B finding, ordered by severity, each with its
   evidence (file and line, query output, or Dashboard path) and a concrete fix.
3. **Re-run after fixes**: the same reconciliation over the same window, expected to read
   "All reconciled".

### Sample report summary

```text
SAMPLE — Report RCN-20261201-090000-LIVE
Window:        Nov 1 – Nov 30, 2026 (UTC) · Live mode
Transactions:  215 checked (214 Stripe payments + 1 store order with no Stripe payment)
Reconciled:    207 of 215 (96.3%)
Issues:        8 (2 Critical · 3 High · 2 Medium · 1 Low)
At risk:       $1,036.10
               Critical $433.50 · High $530.00 · Medium $27.60 · Low $45.00
```

### Sample prioritized fix list

| # | Severity | Item | Sample finding | Fix | Clears |
|---|---|---|---|---|---|
| 1 | `Critical` | B1, B2 | 1 refunded and 1 unpaid order in the shipping queue ($433.50) | Pull both orders from the queue before the next batch | 2 findings |
| 2 | `Critical` | A10 | Shipping export is a daily CSV with no re-check; endpoint does not listen to `charge.refunded` | Subscribe to refund and dispute events; build the export from a view; re-check under a row lock | Root cause of B1 |
| 3 | `Critical` | A2 | `/thank-you` sets `status = 'paid'` without checking `payment_status` | Move order creation to the webhook; success page reads status only | Root cause of B2, B6 |
| 4 | `Critical` | A4 | `orders` has an `UPDATE` policy for `authenticated` with `using (true)` | Drop the policy, revoke writes, keep a read-own-orders policy | Root cause of B2, B6 |
| 5 | `High` | B3 | 2 paid payments with no order ($401.00) | Create the orders from Stripe details or refund | 2 findings |
| 6 | `High` | A6 | `catch` block returns `200`; 2 failed deliveries in the Stripe log | Return `500` on error; acknowledge after the commit | Root cause of B3 |
| 7 | `High` | B4, A5 | 1 payment with 2 orders ($129.00); no unique constraint on the session id | Cancel the extra order; add `stripe_events` and a unique constraint | 1 finding + root cause |
| 8 | `Medium` | B5, A9 | 2 order totals differ from Stripe ($27.60); total saved from the cart | Correct the totals; save `amount_total` from the session | 2 findings + root cause |
| 9 | `Medium` | A7 | No `apiVersion`; endpoint on `2025-03-31.basil`, code reads `session.shipping_details` | Pin the version; read the new address field | Missing addresses |
| 10 | `Low` | B6 | 1 order marked paid with no Stripe payment ($45.00) | Confirm with the owner how it was paid | 1 finding |

---

## Scope limits

The checklist and the automated checks do not cover: subscriptions and Stripe Billing, Stripe
Connect, payouts and balance reconciliation, tax, PCI DSS scope, or payments made without
Checkout (custom PaymentIntent flows are reviewed in Part A only). Most webhook payloads in
this repository's tests are synthetic and built from Stripe's API reference; a smaller set was
recorded from a Stripe sandbox and anonymized. See the [README](README.md#tests).
