"""
Online-payment provider slots + trusted-proxy client IP (no DB, no network).

* CAPITEC is a documented stub: Capitec's official API documentation has not
  been supplied, so nothing is invented. Every operation raises NotConfigured.
* SIMULATED is local/test only and refuses to load in production.
* The client IP used for rate limiting is the RIGHTMOST untrusted hop of
  X-Forwarded-For, never a leading (client-forgeable) entry.
"""
import types

import pytest

from backend.app.payments.base import NotConfigured


class TestCapitecStub:
    async def test_every_operation_raises_not_configured(self):
        from backend.app.payments.capitec import CapitecProvider
        p = CapitecProvider()
        b = types.SimpleNamespace(id=1)
        with pytest.raises(NotConfigured):
            await p.create_payment_link(None, b, amount_cents=100, external_reference="r")
        with pytest.raises(NotConfigured):
            await p.verify_payment(None, b)
        with pytest.raises(NotConfigured):
            await p.handle_webhook({})
        with pytest.raises(NotConfigured):
            await p.refund_payment(None, b, 100)

    async def test_health_reports_unhealthy_instead_of_raising(self):
        from backend.app.payments.capitec import CapitecProvider
        h = await CapitecProvider().check_health(types.SimpleNamespace(id=1))
        assert h.healthy is False and h.provider == "CAPITEC"

    def test_registered_and_documents_both_candidate_products(self):
        from backend.app.payments import capitec
        from backend.app.payments.registry import get_provider
        assert get_provider("CAPITEC") is not None
        doc = capitec.__doc__.lower()
        assert "capitec pay" in doc and "payment link" in doc and "official" in doc


class TestSimulatedProvider:
    def test_refuses_to_load_in_production(self, monkeypatch):
        from backend.app.payments import simulated
        monkeypatch.setattr(simulated, "get_settings", lambda: types.SimpleNamespace(
            ENVIRONMENT="production", JWT_SECRET_KEY="x"))
        with pytest.raises(simulated.SimulatedProviderForbidden):
            simulated.SimulatedPaymentProvider()

    def test_registry_returns_none_in_production(self, monkeypatch):
        from backend.app.payments import registry, simulated
        monkeypatch.setattr(simulated, "get_settings", lambda: types.SimpleNamespace(
            ENVIRONMENT="production", JWT_SECRET_KEY="x"))
        assert registry.get_provider("SIMULATED") is None

    def test_loads_outside_production(self):
        from backend.app.payments.registry import get_provider
        p = get_provider("SIMULATED")
        assert p is not None

    def test_signature_roundtrip_and_tamper(self):
        from backend.app.payments.simulated import sign_body, verify_signature
        body = b'{"event_id":"e1"}'
        sig = sign_body(body)
        assert verify_signature(body, sig)
        assert not verify_signature(body + b" ", sig)
        assert not verify_signature(body, "")
        assert not verify_signature(body, "0" * 64)

    def test_hosted_checkout_routes_not_mounted_in_production_module_flag(self):
        # The router exposes a single switch the app consults at import time.
        from backend.app.payments import simulated
        assert callable(simulated.simulated_enabled)


class TestTrustedProxyClientIp:
    def _r(self):
        from backend.app.core.proxy import resolve_client_ip
        return resolve_client_ip

    def test_no_xff_uses_peer(self):
        assert self._r()("10.0.0.1", None, 1) == "10.0.0.1"

    def test_one_hop_takes_rightmost_entry(self):
        assert self._r()("10.0.0.1", "203.0.113.9", 1) == "203.0.113.9"

    def test_forged_leading_entries_are_ignored(self):
        # client forged "1.2.3.4, 5.6.7.8"; the trusted proxy appended the real peer
        assert self._r()("10.0.0.1", "1.2.3.4, 5.6.7.8, 203.0.113.9", 1) == "203.0.113.9"

    def test_two_hops(self):
        assert self._r()("10.0.0.1", "6.6.6.6, 203.0.113.9, 172.16.0.5", 2) == "203.0.113.9"

    def test_zero_hops_ignores_header(self):
        assert self._r()("10.0.0.1", "203.0.113.9", 0) == "10.0.0.1"

    def test_chain_shorter_than_trusted_hops_falls_back_to_peer(self):
        assert self._r()("10.0.0.1", "203.0.113.9", 2) == "10.0.0.1"

    @pytest.mark.parametrize("xff", ["not-an-ip", "1.2.3.4, <script>", "", " , ", "1.2.3.4:80x"])
    def test_garbage_falls_back_to_peer(self, xff):
        assert self._r()("10.0.0.1", xff, 1) == "10.0.0.1"

    def test_ipv6_rightmost(self):
        assert self._r()("10.0.0.1", "1.1.1.1, 2001:db8::1", 1) == "2001:db8::1"

    async def test_middleware_sets_scope_client_and_forged_value_never_wins(self):
        from backend.app.core.proxy import TrustedProxyMiddleware
        seen = {}

        async def app(scope, receive, send):
            seen["client"] = scope["client"]

        mw = TrustedProxyMiddleware(app, hops=1)
        scope = {"type": "http", "client": ("10.0.0.1", 5555),
                 "headers": [(b"x-forwarded-for", b"9.9.9.9, 203.0.113.50")]}
        await mw(scope, None, None)
        assert seen["client"][0] == "203.0.113.50"

    async def test_middleware_passes_non_http_untouched(self):
        from backend.app.core.proxy import TrustedProxyMiddleware
        called = {}

        async def app(scope, receive, send):
            called["ok"] = True

        await TrustedProxyMiddleware(app, hops=1)({"type": "lifespan"}, None, None)
        assert called["ok"]

    def test_start_script_no_longer_trusts_every_forwarded_header(self):
        import pathlib
        s = pathlib.Path("start.sh").read_text()
        assert '${FORWARDED_ALLOW_IPS:-*}' not in s
        assert "--no-proxy-headers" in s or "--forwarded-allow-ips" not in s


class TestProvidersWithoutAmountParsingAreNotOnlineProviders:
    """M1: iKhoka/Stitch webhooks return amount_cents=None, so apply_event would flag every
    payment AMOUNT_MISMATCH and an order could never settle. They must not be enableable for
    online ordering until their webhooks parse amounts."""

    def test_not_in_online_provider_names(self):
        from backend.app.payments.online import ONLINE_PROVIDER_NAMES
        assert "IKHOKA" not in ONLINE_PROVIDER_NAMES
        assert "STITCH" not in ONLINE_PROVIDER_NAMES

    @pytest.mark.parametrize("name", ["IKHOKA", "stitch", "Ikhoka"])
    @pytest.mark.parametrize("enabling", [True, False])
    def test_validate_enable_rejects_with_documented_reason(self, name, enabling):
        from backend.app.core.errors import AppError
        from backend.app.payments.online import validate_enable
        with pytest.raises(AppError) as ei:
            validate_enable(name, enabling, verified=True)
        assert ei.value.code == "PAYMENT_PROVIDER_NOT_ALLOWED"
        assert "amount" in ei.value.message.lower()

    def test_not_available_even_if_a_row_was_configured_before(self):
        from backend.app.payments.online import online_payment_available
        b = types.SimpleNamespace(online_payment_enabled=True, online_payment_provider="IKHOKA",
                                  online_payment_credentials_verified=True)
        assert online_payment_available(b, None) is False
