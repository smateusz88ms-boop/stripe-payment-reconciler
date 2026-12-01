"""Webhook use case: verify -> parse -> (claim event + apply change) in one DB transaction.

Processing is synchronous and transactional on purpose. If anything fails, the transaction rolls
back (including the event claim) and the endpoint answers 5xx, so Stripe retries delivery.
A duplicate delivery blocks on the event primary key until the first one commits, then becomes
a no-op. Nothing is ever half-applied.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Sequence
from enum import StrEnum
from uuid import UUID, uuid4

from reconciler.domain.errors import MalformedEventError
from reconciler.domain.events import parse_event, to_change
from reconciler.domain.ports import TransactionFactory
from reconciler.domain.signature import DEFAULT_TOLERANCE_SECONDS, verify_signature
from reconciler.domain.state_machine import apply_change

logger = logging.getLogger(__name__)


class WebhookOutcome(StrEnum):
    PROCESSED = "processed"
    DUPLICATE = "duplicate"
    IGNORED = "ignored"


class WebhookService:
    def __init__(
        self,
        transaction_factory: TransactionFactory,
        webhook_secrets: Sequence[str],
        tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
        clock: Callable[[], float] = time.time,
        id_factory: Callable[[], UUID] = uuid4,
    ) -> None:
        self._transaction = transaction_factory
        self._secrets = tuple(webhook_secrets)
        self._tolerance = tolerance_seconds
        self._clock = clock
        self._id_factory = id_factory

    def handle(self, payload: bytes, signature_header: str | None) -> WebhookOutcome:
        verify_signature(
            payload,
            signature_header,
            self._secrets,
            now=int(self._clock()),
            tolerance_seconds=self._tolerance,
        )
        try:
            raw = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MalformedEventError("Payload is not valid JSON") from exc

        event = parse_event(raw)
        change = to_change(event)

        with self._transaction() as tx:
            if not tx.claim_event(event, raw):
                logger.info("Duplicate event %s (%s)", event.id, event.type)
                return WebhookOutcome.DUPLICATE
            if change is None:
                logger.info("Stored unhandled event %s (%s)", event.id, event.type)
                return WebhookOutcome.IGNORED
            current = tx.find_order_for_update(change.checkout_session_id, change.payment_intent_id)
            updated = apply_change(current, change, self._id_factory)
            tx.save_order(updated)

        logger.info(
            "Processed event %s (%s) -> order %s status=%s",
            event.id,
            event.type,
            updated.id,
            updated.status.value,
        )
        return WebhookOutcome.PROCESSED
