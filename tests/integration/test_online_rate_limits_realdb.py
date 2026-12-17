"""
Public online-ordering rate limits with MANY customers behind ONE public IP
(souk venue Wi-Fi), real Postgres + real Redis, limiter ENABLED.

Expected load from ~50 customers on one IP: each places one order, then polls
tracking every 10 s (6 polls/min each = ~300/min) and loads the menu. Abuse
protection must remain:
* tracking is limited PER TOKEN (a customer's poll loop), per-IP is only a
  high ceiling, and token guessing (misses) is capped per IP;
* order creation keeps a strict limit per (IP, idempotency key) so a retry
  storm on one key is stopped, while many DIFFERENT customers on one IP pass;
* another IP is never affected.
"""
from __future__ import annotations

import random
import uuid

import httpx
import pytest

from backend.app.core import rbac
from backend.app.core.ratelimit import limiter
from backend.app.db.session import get_db
from backend.app.main import app
from tests.integration.test_online_ordering_realdb import (  # noqa: F401
    _drop, _make_tenant, _order_body, _test_db, shop,
)

pytestmark = pytest.mark.asyncio


def _ip() -> str:
    return f"10.{random.randint(1, 250)}.{random.randint(1, 250)}.{random.randint(1, 250)}"


@pytest.fixture
async def limited():
    """Limiter on for this test only; each test uses its own random client IP."""
    app.dependency_overrides[get_db] = _test_db
    was = limiter.enabled
    limiter.enabled = True
    yield
    limiter.enabled = was
    app.dependency_overrides.clear()


def _client(ip: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(ip, 5000)), base_url="http://test")


async def _place(c, t, **over):
    r = await c.post(f"/v1/online/{t['biz'].slug}/orders", json=_order_body(t, **over))
    return r


class TestVenueWifiOneIp:
    async def test_fifty_customers_one_ip_can_order_and_poll_without_being_blocked(self, limited, shop):
        async with _client(_ip()) as c:
            tokens = []
            for _ in range(50):
                r = await _place(c, shop)
                assert r.status_code == 201, r.text
                tokens.append(r.json()["tracking_token"])
            # 3 polls each = 150 in well under a minute (the old per-IP cap was 120/min).
            for _ in range(3):
                for tok in tokens:
                    r = await c.get(f"/v1/online/track/{tok}")
                    assert r.status_code == 200, r.text

    async def test_menu_and_resolve_tolerate_a_crowd_on_one_ip(self, limited, shop):
        async with _client(_ip()) as c:
            for _ in range(130):  # old cap 120/min per IP
                r = await c.get(f"/v1/online/{shop['biz'].slug}/menu")
                assert r.status_code == 200, r.text


class TestAbuseProtectionStays:
    async def test_one_tracking_token_is_limited_per_token_not_per_ip(self, limited, shop):
        async with _client(_ip()) as c:
            a = (await _place(c, shop)).json()["tracking_token"]
            b = (await _place(c, shop)).json()["tracking_token"]
            codes = [(await c.get(f"/v1/online/track/{a}")).status_code for _ in range(14)]
            assert codes[:12] == [200] * 12 and codes[12:] == [429, 429], codes
            # A neighbour's token on the same IP is untouched.
            assert (await c.get(f"/v1/online/track/{b}")).status_code == 200

    async def test_token_guessing_is_capped_per_ip(self, limited, shop):
        import secrets
        async with _client(_ip()) as c:
            codes = []
            for _ in range(65):
                codes.append((await c.get(f"/v1/online/track/{secrets.token_urlsafe(32)}")).status_code)
            assert codes[:60] == [404] * 60 and 429 in codes[60:], codes
            # ...and a real token from the same IP is also refused while guessing is throttled? No:
            # misses only charge the miss bucket; the per-IP ceiling is separate.

    async def test_order_retry_storm_on_one_idempotency_key_is_stopped(self, limited, shop):
        ip = _ip()
        async with _client(ip) as c:
            body = _order_body(shop)
            codes = [(await c.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)).status_code
                     for _ in range(8)]
            assert codes[:6] == [201] * 6 and codes[6:] == [429, 429], codes
            # A different customer (new key) on the same IP still orders.
            assert (await _place(c, shop)).status_code == 201
        # The same key from another IP is not throttled by this IP's storm.
        async with _client(_ip()) as other:
            assert (await other.post(f"/v1/online/{shop['biz'].slug}/orders", json=body)).status_code == 201

    async def test_a_flooding_ip_is_still_capped(self, limited, shop):
        async with _client(_ip()) as c:
            codes = []
            for _ in range(130):
                r = await c.post(f"/v1/online/{shop['biz'].slug}/orders",
                                 json=_order_body(shop, website="bot"))  # honeypot: cheap 400
                codes.append(r.status_code)
            assert codes.count(429) >= 1 and codes[0] == 400, codes[:3]
