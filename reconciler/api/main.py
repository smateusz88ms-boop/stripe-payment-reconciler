"""HTTP layer. Run with: uvicorn reconciler.api.main:create_app --factory"""

from __future__ import annotations

import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from reconciler.config import Settings
from reconciler.domain.errors import (
    ConsistencyError,
    MalformedEventError,
    NotFulfillableError,
    OrderNotFoundError,
    SignatureVerificationError,
)
from reconciler.domain.models import Order
from reconciler.domain.ports import PaymentsSource, TransactionFactory
from reconciler.domain.state_machine import fulfillment_block_reason
from reconciler.reporting import render_html
from reconciler.services.fulfillment import FulfillmentService
from reconciler.services.reconciliation import ReconciliationService, TransactionLedgerSource
from reconciler.services.webhooks import WebhookService

logger = logging.getLogger(__name__)

MAX_WEBHOOK_BODY_BYTES = 512 * 1024


def order_to_dict(order: Order) -> dict[str, Any]:
    s = order.shipping
    return {
        "id": str(order.id),
        "status": order.status.value,
        "livemode": order.livemode,
        "checkout_session_id": order.checkout_session_id,
        "payment_intent_id": order.payment_intent_id,
        "currency": order.currency,
        "amount_total": order.amount_total,
        "amount_refunded": order.amount_refunded,
        "customer_email": order.customer_email,
        "shipping": None
        if s is None
        else {
            "name": s.name,
            "line1": s.line1,
            "line2": s.line2,
            "city": s.city,
            "state": s.state,
            "postal_code": s.postal_code,
            "country": s.country,
        },
        "fulfilled_at": order.fulfilled_at.isoformat() if order.fulfilled_at else None,
        "fulfillment_block_reason": fulfillment_block_reason(order),
    }


def require_admin(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    token: str | None = request.app.state.settings.admin_api_token
    if token is None:
        raise HTTPException(status_code=503, detail="Admin API disabled (ADMIN_API_TOKEN unset)")
    scheme, _, value = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        value.encode("utf-8"), token.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


AdminDep = Annotated[None, Depends(require_admin)]


def _parse_utc(value: str, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{name} must be ISO 8601") from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def create_app(
    settings: Settings | None = None,
    transaction_factory: TransactionFactory | None = None,
    payments_source: PaymentsSource | None = None,
) -> FastAPI:
    resolved_settings = settings if settings is not None else Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = None
        factory = transaction_factory
        if factory is None:
            from reconciler.adapters.postgres import PostgresTransactionFactory, create_pool

            pool = await run_in_threadpool(create_pool, resolved_settings.database_url)
            factory = PostgresTransactionFactory(pool)

        source = payments_source
        if source is None and resolved_settings.stripe_api_key:
            from reconciler.adapters.stripe_api import StripeReadClient

            source = StripeReadClient(
                resolved_settings.stripe_api_key, resolved_settings.stripe_api_version
            ).payments

        app.state.webhooks = WebhookService(
            factory,
            resolved_settings.webhook_secrets,
            tolerance_seconds=resolved_settings.webhook_tolerance_seconds,
        )
        app.state.fulfillment = FulfillmentService(factory)
        app.state.reconciliation = (
            ReconciliationService(
                TransactionLedgerSource(factory),
                source,
                business_name=resolved_settings.report_business_name,
            )
            if source is not None
            else None
        )
        try:
            yield
        finally:
            if pool is not None:
                await run_in_threadpool(pool.close)

    app = FastAPI(title="Stripe Payment Reconciler", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved_settings

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/stripe")
    async def stripe_webhook(request: Request) -> JSONResponse:
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > MAX_WEBHOOK_BODY_BYTES:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)
        payload = await request.body()
        if len(payload) > MAX_WEBHOOK_BODY_BYTES:
            return JSONResponse({"error": "payload_too_large"}, status_code=413)

        service: WebhookService = request.app.state.webhooks
        try:
            outcome = await run_in_threadpool(
                service.handle, payload, request.headers.get("stripe-signature")
            )
        except SignatureVerificationError as exc:
            logger.warning("Rejected webhook: %s", exc)
            return JSONResponse({"error": "invalid_signature"}, status_code=400)
        except MalformedEventError as exc:
            logger.warning("Malformed webhook: %s", exc)
            return JSONResponse({"error": "malformed_event"}, status_code=400)
        except ConsistencyError:
            # 5xx keeps the event visible as failing in the Stripe dashboard and retried.
            logger.exception("Consistency error while processing webhook")
            return JSONResponse({"error": "consistency_error"}, status_code=500)
        except Exception:
            logger.exception("Unexpected error while processing webhook")
            return JSONResponse({"error": "internal_error"}, status_code=500)
        return JSONResponse({"status": outcome.value})

    @app.get("/fulfillment-queue")
    def fulfillment_queue(
        request: Request, _: AdminDep, limit: Annotated[int, Query(ge=1, le=1000)] = 100
    ) -> dict[str, Any]:
        service: FulfillmentService = request.app.state.fulfillment
        orders = service.queue(limit)
        return {"count": len(orders), "orders": [order_to_dict(o) for o in orders]}

    @app.post("/orders/{order_id}/fulfill")
    def fulfill_order(request: Request, order_id: UUID, _: AdminDep) -> dict[str, Any]:
        service: FulfillmentService = request.app.state.fulfillment
        try:
            order = service.mark_fulfilled(order_id)
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Order not found") from exc
        except NotFulfillableError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return order_to_dict(order)

    @app.get("/reconciliation", response_model=None)
    def reconciliation(
        request: Request,
        _: AdminDep,
        since: Annotated[str, Query(description="ISO 8601, UTC if no offset")],
        until: Annotated[str, Query(description="ISO 8601, UTC if no offset")],
        livemode: bool | None = None,
        format: Annotated[str, Query(pattern="^(json|html)$")] = "json",
    ) -> dict[str, Any] | HTMLResponse:
        service: ReconciliationService | None = request.app.state.reconciliation
        if service is None:
            raise HTTPException(
                status_code=503, detail="Reconciliation disabled (STRIPE_API_KEY unset)"
            )
        mode = livemode if livemode is not None else request.app.state.settings.reconcile_livemode
        try:
            report = service.run(_parse_utc(since, "since"), _parse_utc(until, "until"), mode)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if format == "html":
            return HTMLResponse(render_html(report))
        return report.to_dict()

    return app
