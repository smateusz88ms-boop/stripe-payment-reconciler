class DomainError(Exception):
    """Base class for domain errors."""


class SignatureVerificationError(DomainError):
    """Stripe-Signature header missing, malformed, stale or not matching any secret."""


class MalformedEventError(DomainError):
    """Verified payload is not a well-formed Stripe event."""


class ConsistencyError(DomainError):
    """Stored facts contradict an incoming change (e.g. livemode mismatch, ambiguous match)."""


class NotFulfillableError(DomainError):
    """Order cannot be marked as fulfilled in its current state."""


class OrderNotFoundError(DomainError):
    """Order with the given id does not exist."""
