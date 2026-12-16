"""
Knowledge-grounded reply drafts, in professional South African English, always disclosing that Mia is an AI.

Drafts are composed from fixed wording plus knowledge-base lines (knowledge_base.describe_capability). The incoming
email is never copied into the reply beyond the person's first name, so nothing in it can steer what Mia says. No
prices (none are approved), no meeting times except real free slots passed in by the caller, no commitments.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from admin_api.app.sales import knowledge_base as kb

SAST = ZoneInfo("Africa/Johannesburg")
SIGNATURE = ("Kind regards,\nMia\nAI assistant, NextGen Intelligence\n"
             "This email was written by an AI assistant. A member of our team reviews every conversation; reply "
             "\"speak to a person\" at any time, or \"unsubscribe\" and we will not email you again.")


def _first_name(name: str | None) -> str:
    n = (name or "").strip().split(" ")[0]
    return n if n.isalpha() and len(n) <= 30 else "there"


def _when(dt: datetime) -> str:
    local = dt.astimezone(SAST)
    return local.strftime("%A %d %B at %H:%M").replace(" 0", " ")


def product_lines(text: str) -> tuple[str | None, list[str]]:
    key = kb.detect_product(text)
    lines: list[str] = []
    if key:
        p = kb.get_product(key)
        lines.append(f"{p.name}: {p.one_liner}")
        hit = kb.find_capability(key, text)
        if hit:
            lines.append(kb.describe_capability(hit[1]))
    return key, lines


def tail_lines(category: str, *, slots: list[datetime] | None = None, consultation_requested: bool = False) -> list[str]:
    """The fixed closing lines - the only place meeting times ever enter a reply (real free slots from the calendar)."""
    if category == "CONSULTATION_REQUEST" or consultation_requested:
        out = ["We would be glad to set up a free, no-obligation consultation."]
        if slots:
            out.append("These times are currently open (South African time):")
            out += [f"  - {_when(s)}" for s in slots]
            out.append("Please reply with the one that suits you. Nothing is booked until a member of our team "
                       "confirms it with you.")
        else:
            out.append("A member of our team will contact you to agree on a time; nothing is booked until they "
                       "confirm it with you.")
        return out
    if category == "SALES_ENQUIRY":
        return ["A member of our team will follow up with the details that apply to your business. If it helps, "
                "we can also arrange a free consultation."]
    return ["A member of our team will reply to you personally."]


def draft(category: str, *, name: str | None, text: str, prior_outbound: int, slots: list[datetime] | None = None,
          consultation_requested: bool = False) -> tuple[str, str | None]:
    """Returns (body, product_key)."""
    hi = f"Good day {_first_name(name)},"
    key, facts = product_lines(text)
    again = "Thank you for your reply." if prior_outbound else "Thank you for contacting NextGen Intelligence."
    parts = [hi, "", f"{again} I'm Mia, NextGen Intelligence's AI assistant."]
    consult = category == "CONSULTATION_REQUEST" or consultation_requested
    if not consult and category == "SALES_ENQUIRY" and facts:
        parts.append("Here is what I can tell you:")
        parts += [f"  - {f}" for f in facts]
    parts += tail_lines(category, slots=slots, consultation_requested=consultation_requested)
    parts += ["", SIGNATURE]
    return "\n".join(parts), key


def follow_up(name: str | None) -> str:
    return "\n".join([f"Good day {_first_name(name)},", "",
                      "I'm Mia, NextGen Intelligence's AI assistant, following up once on my earlier email in case it "
                      "was missed. If you would still like to hear from us, simply reply and a member of our team will "
                      "take it from there. If not, there is no need to respond and we will not follow up again.",
                      "", SIGNATURE])
