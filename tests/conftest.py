from __future__ import annotations

import pytest

from reconciler.services.fulfillment import FulfillmentService
from reconciler.services.webhooks import WebhookService
from tests.factories import NOW, SECRET
from tests.fakes import InMemoryTransactionFactory


@pytest.fixture
def store() -> InMemoryTransactionFactory:
    return InMemoryTransactionFactory()


@pytest.fixture
def webhooks(store: InMemoryTransactionFactory) -> WebhookService:
    return WebhookService(store, [SECRET], clock=lambda: float(NOW))


@pytest.fixture
def fulfillment(store: InMemoryTransactionFactory) -> FulfillmentService:
    return FulfillmentService(store)
