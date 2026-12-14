"""
Send ONE test email through Mia's SMTP settings to an authorised INTERNAL address.

Run it in the Render Shell of the API or the worker service, where the env vars are already set.
The password is read from MIA_SMTP_PASSWORD and is never accepted as an argument or printed.

    python tools/send_test_email.py info@nextgenintelligence.co.za

It refuses any recipient outside @nextgenintelligence.co.za, so it cannot email a customer.
"""

from __future__ import annotations

import asyncio
import sys
from email.utils import formataddr, make_msgid
from email.message import EmailMessage

INTERNAL_DOMAIN = "@nextgenintelligence.co.za"


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].lower().endswith(INTERNAL_DOMAIN):
        print(f"usage: python tools/send_test_email.py <address{INTERNAL_DOMAIN}>  (internal addresses only)")
        return 2
    from backend.app.core.config import get_settings
    from backend.app.marketing.mailer import send_email, smtp_configured

    s = get_settings()
    if not smtp_configured(s):
        print("MIA_SMTP_USERNAME / MIA_SMTP_PASSWORD / MIA_FROM_ADDRESS not set on this service.")
        return 1
    msg = EmailMessage()
    msg["From"] = formataddr((s.MIA_FROM_NAME, s.MIA_FROM_ADDRESS))
    msg["To"] = sys.argv[1]
    msg["Subject"] = "Mia SMTP test | NextGen Intelligence"
    msg["Message-ID"] = make_msgid(domain=s.MIA_FROM_ADDRESS.split("@")[-1])
    msg.set_content(
        "This is a test message from Mia's outbound mail configuration (tools/send_test_email.py).\n"
        f"SMTP host: {s.MIA_SMTP_HOST}:{s.MIA_SMTP_PORT}\nFrom: {s.MIA_FROM_ADDRESS}\n\n"
        "Check in the received message's headers that SPF, DKIM and DMARC all pass.\n"
    )
    try:
        asyncio.run(send_email(s, msg))
    except Exception as exc:  # report the class only; never echo server responses that may contain the login
        print(f"FAILED: {type(exc).__name__}")
        return 1
    print(f"sent to {sys.argv[1]} from {s.MIA_FROM_ADDRESS} via {s.MIA_SMTP_HOST}:{s.MIA_SMTP_PORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
