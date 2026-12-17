"""
Trusted-proxy client IP (replaces uvicorn's ``--proxy-headers`` + ``--forwarded-allow-ips *``).

With ``--forwarded-allow-ips "*"`` uvicorn takes the LEFTMOST X-Forwarded-For entry, which a
client controls: anyone could pick their own rate-limit bucket (or someone else's). A trusted
proxy APPENDS the address it saw, so the entry the platform proxy added is the one counted from
the RIGHT. ``TRUSTED_PROXY_HOPS`` (default 1) is how many trusted proxies sit in front of the
app; the client IP is the Nth entry from the right. Anything malformed, or a chain shorter than
the trusted hop count, falls back to the socket peer (fail closed: the bucket is shared, never
forgeable).
"""

import ipaddress


def _valid(ip: str) -> bool:
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def resolve_client_ip(peer: str | None, xff: str | None, hops: int) -> str | None:
    if hops <= 0 or not xff:
        return peer
    entries = [e.strip() for e in xff.split(",")]
    if any(not _valid(e) for e in entries) or len(entries) < hops:
        return peer
    return entries[-hops]


class TrustedProxyMiddleware:
    """Pure ASGI: sets scope['client'] from X-Forwarded-For using the rightmost-hop rule."""

    def __init__(self, app, hops: int = 1):
        self.app = app
        self.hops = hops

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket") and self.hops > 0:
            xff = None
            for k, v in scope.get("headers") or []:
                if k == b"x-forwarded-for":
                    xff = v.decode("latin-1")
                    break
            peer = (scope.get("client") or (None, 0))
            ip = resolve_client_ip(peer[0], xff, self.hops)
            if ip:
                scope["client"] = (ip, peer[1] if len(peer) > 1 else 0)
        await self.app(scope, receive, send)
