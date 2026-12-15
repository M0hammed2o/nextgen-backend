"""Marketing enquiries are NextGen's own data: no tenant (business-plane) code may read them.

Only the contact route, the marketing package and the worker sweep may import the models. The admin
plane (super-admin only) may be added later for the internal sales dashboard.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWED = {
    "backend/app/api/v1/routes_marketing_contact.py",
    "backend/app/marketing/contact.py",
    "backend/app/marketing/mailer.py",
    "backend/app/worker.py",  # send_due_marketing_enquiry_emails sweep only
    "shared/models/mia_email.py",  # platform-plane Mia thread links back to the enquiry it continues (FK only)
    "shared/models/__init__.py",
    "shared/models/marketing_enquiry.py",
    "shared/platform_rls.py",  # names the tables only, to keep their own RLS on rollback; reads no data
}


def test_only_marketing_code_touches_enquiry_tables():
    offenders = []
    for base in ("backend", "shared"):
        for p in (ROOT / base).rglob("*.py"):
            rel = p.relative_to(ROOT).as_posix()
            if rel in ALLOWED or "/migrations/" in rel:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
            if "marketing_enquir" in text or "MarketingEnquiry" in text:
                offenders.append(rel)
    assert offenders == [], f"business-plane code references marketing enquiry data: {offenders}"


def test_enquiry_model_has_no_tenant_column():
    from shared.models.marketing_enquiry import MarketingEnquiry, MarketingEnquiryEvent
    for model in (MarketingEnquiry, MarketingEnquiryEvent):
        assert "business_id" not in model.__table__.columns
