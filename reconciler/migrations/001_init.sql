-- 001_init: events log, orders, fulfillment queue view.

CREATE TABLE IF NOT EXISTS stripe_events (
    id                 text        PRIMARY KEY CHECK (id LIKE 'evt\_%'),
    type               text        NOT NULL,
    livemode           boolean     NOT NULL,
    stripe_created     bigint      NOT NULL,
    api_version        text,
    payload            jsonb       NOT NULL,
    received_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS stripe_events_type_created_idx
    ON stripe_events (type, stripe_created);

CREATE TABLE IF NOT EXISTS orders (
    id                   uuid        PRIMARY KEY,
    livemode             boolean     NOT NULL,
    checkout_session_id  text        UNIQUE,
    payment_intent_id    text        UNIQUE,
    stripe_created       bigint,
    currency             text,
    amount_total         bigint      CHECK (amount_total IS NULL OR amount_total >= 0),
    amount_refunded      bigint      NOT NULL DEFAULT 0 CHECK (amount_refunded >= 0),
    payment_state        text        NOT NULL CHECK (payment_state IN ('unpaid', 'failed', 'paid')),
    dispute_status       text,
    dispute_observed_at  bigint,
    customer_email       text,
    shipping_name        text,
    shipping_line1       text,
    shipping_line2       text,
    shipping_city        text,
    shipping_state       text,
    shipping_postal_code text,
    shipping_country     text,
    fulfilled_at         timestamptz,
    status               text        NOT NULL CHECK (status IN (
                             'pending', 'paid', 'partially_refunded', 'refunded',
                             'disputed', 'failed', 'fulfilled')),
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT orders_has_stripe_reference
        CHECK (checkout_session_id IS NOT NULL OR payment_intent_id IS NOT NULL),
    -- A shipped order can later become refunded/disputed; nothing else may carry fulfilled_at.
    CONSTRAINT orders_fulfilled_consistency
        CHECK ((status <> 'fulfilled' OR fulfilled_at IS NOT NULL)
           AND (fulfilled_at IS NULL OR status IN ('fulfilled', 'refunded', 'disputed')))
);

CREATE INDEX IF NOT EXISTS orders_livemode_created_idx ON orders (livemode, stripe_created);

-- Second line of defence: shipping eligibility is enforced by the database, not by UI filters.
CREATE OR REPLACE VIEW fulfillment_queue AS
SELECT *
FROM orders
WHERE livemode = true
  AND status IN ('paid', 'partially_refunded')
  AND fulfilled_at IS NULL
  AND shipping_line1 IS NOT NULL
  AND shipping_city IS NOT NULL
  AND shipping_postal_code IS NOT NULL
  AND shipping_country IS NOT NULL;
