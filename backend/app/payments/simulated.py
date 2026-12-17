"""
SIMULATED payment provider -- LOCAL / TEST ONLY.

Lets the online-ordering flow be exercised end to end (hosted checkout page with
success / fail / cancel, signed webhook, authenticated status poll) without any
real provider or network. It refuses to load when ENVIRONMENT=production: the
constructor raises, the registry then returns no provider, and the hosted-checkout /
webhook routes are not mounted (``simulated_enabled()``). Never point a real business
at it; never present its page as a real payment.
"""

import hashlib
import hmac

from backend.app.core.config import get_settings
from backend.app.payments.base import (
    OnlineSession,
    OnlineStatus,
    PaymentProvider,
    ProviderHealthStatus,
    RefundResult,
)

SIGNATURE_HEADER = "X-Simulated-Signature"


class SimulatedProviderForbidden(RuntimeError):
    """Raised when the SIMULATED provider is asked to load in production."""


def simulated_enabled() -> bool:
    return get_settings().ENVIRONMENT != "production"


def _key() -> bytes:
    # Derived, never the raw JWT secret; only meaningful for local/test signing.
    return hashlib.sha256(("simulated-payments:" + get_settings().JWT_SECRET_KEY).encode()).digest()


def sign_body(body: bytes) -> str:
    return hmac.new(_key(), body, hashlib.sha256).hexdigest()


def verify_signature(body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(sign_body(body), signature.strip().lower())


class SimulatedPaymentProvider(PaymentProvider):
    def __init__(self) -> None:
        if not simulated_enabled():
            raise SimulatedProviderForbidden("The SIMULATED payment provider cannot load in production")

    async def create_payment_link(self, order, business, *, amount_cents=None, external_reference=None):
        return None  # the online flow uses create_online_session

    async def create_online_session(self, business, *, reference, amount_cents, currency, return_origin,
                                    public_base_url) -> OnlineSession:
        return OnlineSession(
            redirect_url=f"{public_base_url.rstrip('/')}/v1/online/simulated-checkout/{reference}",
            provider_session_id=f"sim_{reference}")

    async def query_online_status(self, payment, business) -> OnlineStatus | None:
        state = (payment.provider_status or "").upper()
        mapping = {"SUCCESS": "PAID", "FAILED": "FAILED", "CANCELLED": "CANCELLED"}
        if state not in mapping:
            return OnlineStatus(outcome="PENDING")
        return OnlineStatus(outcome=mapping[state], amount_cents=payment.amount_cents, currency=payment.currency,
                            provider_reference=f"SIM-{payment.reference}", event_id=f"poll:{payment.reference}:{state}")

    async def verify_payment(self, order, business) -> bool:
        return False  # never claims paid without a payment row; the poll uses query_online_status

    async def handle_webhook(self, payload: dict) -> dict:
        return {"order_id": payload.get("reference", ""), "paid": payload.get("status") == "SUCCESS",
                "reference": f"SIM-{payload.get('reference', '')}"}

    async def refund_payment(self, order, business, amount_cents: int) -> RefundResult:
        return RefundResult(success=False, status="MANUAL_REQUIRED",
                            error="SIMULATED provider cannot refund; record an external refund")

    async def check_health(self, business) -> ProviderHealthStatus:
        return ProviderHealthStatus.now(healthy=True, provider="SIMULATED", detail="Local/test only provider")
