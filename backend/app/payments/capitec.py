"""
Capitec provider slot -- STUB. Awaiting Capitec's official documentation.

Nothing here is invented: no endpoint, field name, signature scheme or flow has
been supplied by Capitec, so every operation raises NotConfigured and
``check_health`` reports unhealthy. Enabling this provider for a business must
keep failing closed until a real integration replaces this file.

Two DISTINCT Capitec products are candidates; which one (or both) applies is not
yet known and must be confirmed with Capitec before any code is written:

  1. Capitec Pay -- an in-app approval payment product (the customer approves in
     the Capitec app). Needs Capitec's merchant onboarding and API documentation.
  2. Capitec merchant payment links -- a link-based collection product.

Capitec readiness checklist (what is needed from Capitec): see docs/ONLINE_PAYMENTS.md.
"""

from datetime import datetime, timezone

from backend.app.payments.base import (
    NotConfigured,
    PaymentProvider,
    ProviderHealthStatus,
    RefundResult,
)

_MSG = "Capitec is not configured: awaiting Capitec's official API documentation (see docs/ONLINE_PAYMENTS.md)"


class CapitecProvider(PaymentProvider):
    async def create_payment_link(self, order, business, *, amount_cents=None, external_reference=None):
        raise NotConfigured(_MSG)

    async def verify_payment(self, order, business) -> bool:
        raise NotConfigured(_MSG)

    async def handle_webhook(self, payload: dict) -> dict:
        raise NotConfigured(_MSG)

    async def refund_payment(self, order, business, amount_cents: int) -> RefundResult:
        raise NotConfigured(_MSG)

    async def create_online_session(self, business, **kwargs):
        raise NotConfigured(_MSG)

    async def check_health(self, business) -> ProviderHealthStatus:
        # A diagnostic, not a payment operation: report, do not raise.
        return ProviderHealthStatus(healthy=False, provider="CAPITEC",
                                    checked_at=datetime.now(timezone.utc), detail=_MSG)
