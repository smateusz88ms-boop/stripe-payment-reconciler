# n8n workflows

Two ready-to-import workflows that run the reconciler on a schedule. Both call the reconciler's
HTTP API, keep every secret in n8n credentials, and are imported inactive.

| File | Runs | Does |
|---|---|---|
| [`reconciliation-alert.json`](reconciliation-alert.json) | daily at 07:00 | Reconciles the previous full UTC day. On findings: urgent Slack message + email with the HTML report attached. |
| [`fulfillment-ready.json`](fulfillment-ready.json) | every 5 minutes | Pulls `GET /fulfillment-queue`, hands each order to the warehouse, then `POST /orders/{id}/fulfill`. A `409` raises an urgent Slack alert. |

**Verified on `n8nio/n8n:2.49.9`** (the `stable` tag on Dec 1, 2026). Both files were imported
with the n8n CLI, exported again with identical nodes and connections, and executed on that
version against a stub of the reconciler API: findings and all-clear reports, an empty queue, and
`200`, `409` and `500` fulfill responses. Slack and SMTP delivery were replaced by capture nodes,
so they were not exercised against a real workspace or mail server.

## Import

In the n8n editor: **Workflows → Import from File**, once per file. Or with the CLI:

```bash
n8n import:workflow --input=reconciliation-alert.json
n8n import:workflow --input=fulfillment-ready.json
```

To repeat the import check in a throwaway container (no ports published, removed on exit):

```bash
docker run --rm --network none -v "$PWD/n8n":/w:ro --entrypoint sh n8nio/n8n:2.49.9 -c \
  'n8n import:workflow --input=/w/reconciliation-alert.json &&
   n8n import:workflow --input=/w/fulfillment-ready.json'
```

## Set up

1. **Settings node.** Each workflow starts with a node named **Settings** that holds every value
   you need to change. The shipped values are placeholders on `example.com`.

   | Field | Workflow | Example |
   |---|---|---|
   | `reconcilerBaseUrl` | both | `https://reconciler.your-domain.com` (no trailing path) |
   | `slackChannel` | both | `#payments-alerts` |
   | `lookbackDays` | alert | `1` = yesterday (UTC); `7` = the last seven full days |
   | `alertEmailTo` | alert | `finance@your-domain.com` (comma-separate several) |
   | `alertEmailFrom` | alert | an address your SMTP server may send from |
   | `batchSize` | fulfillment | `25` orders per run (API maximum `1000`) |

2. **Credentials.** None are included in the exports; select them on the nodes after import.

   | Credential type | Used by | Value |
   |---|---|---|
   | Bearer Auth | every HTTP Request node | the reconciler's `ADMIN_API_TOKEN` |
   | Slack API | **Post to Slack**, **Alert on Slack** | bot token with `chat:write`; invite the bot to the channel |
   | SMTP | **Email report** | your mail server or provider |

3. **Warehouse step.** In `fulfillment-ready.json`, replace the **Send to warehouse** placeholder
   (a No Operation node) with your warehouse, 3PL or shipping-label step.
4. **Error workflow.** If the reconciler is down or rejects the token, the HTTP node fails the
   execution. Set an error workflow under **Workflow settings** so that failure alerts too.
5. Activate the workflows.

### Environment variables instead of the Settings node

On self-hosted n8n you can replace a Settings value with an expression such as
`{{ $env.RECONCILER_BASE_URL }}`. n8n 2.x blocks `$env` in workflows by default; allow it with
`N8N_BLOCK_ENV_ACCESS_IN_NODE=false`. Suggested names: `RECONCILER_BASE_URL`,
`RECONCILER_SLACK_CHANNEL`, `RECONCILER_ALERT_EMAIL_TO`, `RECONCILER_ALERT_EMAIL_FROM`. n8n Cloud
does not offer environment variables, so the shipped workflows use the Settings node.

## Reconciliation alert

1. `GET /reconciliation?since=…&until=…&format=json` for the previous `lookbackDays` full UTC days.
   Live or test mode follows the reconciler's `RECONCILE_LIVEMODE`.
2. If `ok` is `true`, the run ends quietly.
3. Otherwise **Build alert** writes the Slack message: issue count and amount at risk, counts and
   amounts per severity, the advice for the worst severity, and the first five findings, each
   linked to its payment in the Stripe Dashboard (a checkout with no payment is shown by its
   `cs_…` id, unlinked). Severity labels, finding titles and money formatting match the HTML
   report.
4. The HTML report for the same window and mode is downloaded and emailed as
   `stripe-reconciliation-<date>-live.html`, with a summary table in the email body. This is a
   second reconciliation run, so it reads Stripe again. Slack is posted first, so the alert does
   not depend on the download.

Values from the API (store name, ids) are escaped for Slack and HTML before they are sent.

## Shipping paid orders (pull model)

Every 5 minutes the workflow reads up to `batchSize` orders from `GET /fulfillment-queue`, which
only lists live, paid, not refunded orders with a shipping address. For each order:

1. **Send to warehouse** (your step).
2. `POST /orders/{id}/fulfill`. The reconciler locks the order row and checks it again.
3. **Check result** routes on the HTTP status:

| Status | Meaning | What happens |
|---|---|---|
| `2xx` | Order marked fulfilled | Nothing else; it leaves the queue. |
| `409 Conflict` | A refund, dispute or other change landed after the queue was read (or the order is already fulfilled) | Urgent Slack alert: **"Stop this shipment"**, with the reason returned by the API, the amount and a link to the payment in the Stripe Dashboard (`/test/` for test-mode orders). The order is not marked fulfilled. |
| anything else | The update failed (`401`, `404`, `5xx`) | Slack alert. The order stays in the queue and is handed to the warehouse again on the next run, so fix the cause or hold it there. |

Make your warehouse step safe to repeat for the same order id: a failed update or an overlapping
run hands the same order over again. If your warehouse ships the moment it receives an order,
swap the two steps (fulfill first, then hand off) so that a `409` means the order was never sent,
and adjust the alert text in **Build Slack alert**.
