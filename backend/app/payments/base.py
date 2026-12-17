"""
Abstract PaymentProvider interface.

All payment providers implement this contract. The order flow (and now the
POS payment step) never depends on a specific provider — it calls the
interface via `backend/app/payments/registry.py::get_provider`.

Adding a new provider: implement this interface in a new module, register it
in `registry.py`'s `_PROVIDERS` dict. Nothing else in the codebase (POS,
order routes, settings) needs to change — this is the whole point of the
framework, not a per-provider special case.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone


class NotConfigured(Exception):
    """A provider slot exists but has no real integration behind it (yet).

    Raised instead of guessing: an unconfigured provider must never return a
    plausible-looking link, status or refund result."""


@dataclass
class OnlineSession:
    """Result of creating a hosted-checkout session for an online (public storefront) order."""
    redirect_url: str | None
    provider_session_id: str | None = None


@dataclass
class OnlineStatus:
    """A provider's own server-side answer about one payment (authenticated status poll).

    outcome: PAID | FAILED | CANCELLED | PENDING. amount/currency are what the provider
    says it collected; they are verified against the server-held amount before anything is
    marked paid."""
    outcome: str
    amount_cents: int | None = None
    currency: str | None = None
    provider_reference: str | None = None
    event_id: str | None = None


@dataclass
class RefundResult:
    """
    Outcome of a refund attempt.

    status:
      COMPLETED       — the provider confirmed the refund immediately
      PENDING         — the provider accepted the refund request; confirmation
                         will arrive later (webhook, in providers that support one)
      MANUAL_REQUIRED — this provider has no refund API (e.g. Direct EFT) —
                         a human must action the actual money movement themselves;
                         this is a correct, expected outcome, not a failure
      FAILED          — the provider rejected or errored on the refund request
    """
    success: bool
    status: str
    provider_reference: str | None = None
    error: str | None = None


@dataclass
class ProviderHealthStatus:
    """
    Result of a lightweight readiness check for a business's configured
    provider — "is this provider correctly configured and reachable," not a
    full test transaction (which would move real money or require a sandbox
    account most tenants won't have).
    """
    healthy: bool
    provider: str
    checked_at: datetime
    detail: str | None = None

    @classmethod
    def now(cls, healthy: bool, provider: str, detail: str | None = None) -> "ProviderHealthStatus":
        return cls(healthy=healthy, provider=provider, checked_at=datetime.now(timezone.utc), detail=detail)


def resolve_amount_and_reference(
    order, amount_cents: int | None, external_reference: str | None,
) -> tuple[int, str]:
    """
    Shared helper for create_payment_link implementations.

    When `order` is given (the existing WhatsApp-order payment flow),
    amount_cents/external_reference default to order.total_cents/str(order.id)
    exactly as every provider did before this parameter existed — that
    flow's output is unaffected, byte-for-byte, whether or not the caller
    passes these kwargs explicitly.

    When `order` is None (the POS Pay-by-Link intent path — a payment link
    created before any order exists), both amount_cents and
    external_reference are mandatory, since there is no order to derive a
    fallback from. Raises ValueError if either is missing in that case.
    """
    if order is None:
        if amount_cents is None or external_reference is None:
            raise ValueError(
                "create_payment_link: amount_cents and external_reference are "
                "both required when order is None"
            )
        return amount_cents, external_reference
    return (
        amount_cents if amount_cents is not None else order.total_cents,
        external_reference if external_reference is not None else str(order.id),
    )


class PaymentProvider(ABC):
    """Base interface for all payment providers."""

    @abstractmethod
    async def create_payment_link(
        self,
        order,
        business,
        *,
        amount_cents: int | None = None,
        external_reference: str | None = None,
    ) -> str | None:
        """
        Generate a payment link for the given order, or — when `order` is
        None — for a standalone amount/reference supplied directly by the
        caller (the POS Pay-by-Link intent path, where a payment link is
        created before any order exists).

        order: Order | None. When None, amount_cents and external_reference
        MUST both be supplied (implementations should use
        `resolve_amount_and_reference()` above, which raises ValueError
        otherwise). When an order is given and these kwargs are omitted,
        they default to order.total_cents/str(order.id) exactly as before
        this parameter was introduced.

        Returns:
            URL string on success, None if provider unavailable.
        """

    @abstractmethod
    async def verify_payment(self, order, business) -> bool:
        """
        Query the provider to check whether this order has been paid.

        Returns:
            True if payment confirmed, False otherwise.
        """

    @abstractmethod
    async def handle_webhook(self, payload: dict) -> dict:
        """
        Process an inbound webhook from the provider.

        Returns:
            Dict with keys: order_id (str), paid (bool), reference (str | None).
        """

    @abstractmethod
    async def refund_payment(self, order, business, amount_cents: int) -> RefundResult:
        """
        Refund all or part of a paid order.

        amount_cents may be less than order.total_cents for a partial refund
        (a provider that doesn't support partial refunds should return
        RefundResult(success=False, status="FAILED", error="...") rather than
        silently refunding the full amount).
        """

    async def create_online_session(
        self, business, *, reference: str, amount_cents: int, currency: str,
        return_origin: str, public_base_url: str,
    ) -> OnlineSession:
        """Create a hosted-checkout session for the public storefront.

        Default: the provider's ordinary payment link for a standalone amount, tagged
        ``online_pay:<reference>`` so the provider's webhook can be routed back to the
        online-payment state machine. Providers with a richer API override this."""
        url = await self.create_payment_link(
            None, business, amount_cents=amount_cents, external_reference=f"online_pay:{reference}")
        return OnlineSession(redirect_url=url)

    async def query_online_status(self, payment, business) -> OnlineStatus | None:
        """Authenticated server-to-server status check. None = this provider does not support
        it (the poll then never marks anything paid; only a verified webhook can)."""
        return None

    @abstractmethod
    async def check_health(self, business) -> ProviderHealthStatus:
        """
        Lightweight readiness check: are this business's credentials present
        and well-formed for this provider? This is a configuration check, not
        a live API ping — verifying real connectivity requires a sandbox
        account most tenants don't have, and is a natural follow-up once a
        specific provider's live credentials are available to test against.
        """
