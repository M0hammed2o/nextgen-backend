"""
Lead qualification: what Mia (or a consultant) learned about a prospect, and a
deterministic, explainable fit score.

Pure functions only (no I/O, no model call): the same inputs always give the same score and
the same reasons, so a consultant can see exactly why a lead is HOT and a reviewer can
re-derive it by hand. Persistence lives in crm.py.

Fit criteria, version "fit-v1" (documented in docs/SALES_ASSISTANT.md section 8; ASSUMPTION:
the weights are a first calibration by the build team, not validated against won/lost deals -
re-weight after the pilot has data, bumping FIT_CRITERIA_VERSION):

    criterion            max  rule
    product_identified    10  a NextGen product was identified for this business
    deliverable_today      5  that product has >= 3 LIVE capabilities in the knowledge base
    decision_maker        20  the person on the call (or a consultant) confirmed they decide
    interest              20  HIGH 20, MEDIUM 10, LOW 3, otherwise 0
    problems              15  one stated problem 8, two or more 15
    current_system        10  a current system was captured 5; "replaceable" (nothing / paper /
                              spreadsheet / manual) +5
    timeline              15  IMMEDIATE (about a month) 15, SHORT (1-3 months) 10, LONG 3
    business_type          5  the business type or industry is known
    ---------------------------------------------------------------------------------------
    total                100  bands: HOT >= 70, WARM 40-69, COLD 1-39

Hard disqualifiers (score 0, band DISQUALIFIED, reason given): the lead opted out, refused,
or is already a customer. A disqualified lead is never queued for a consultant.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from admin_api.app.sales import identity
from admin_api.app.sales import knowledge_base as kb

FIT_CRITERIA_VERSION = "fit-v1"
HOT_AT, WARM_AT = 70, 40

FIT_CRITERIA = [
    {"key": "product_identified", "max": 10, "rule": "A NextGen product was identified for this business."},
    {"key": "deliverable_today", "max": 5, "rule": "That product has at least 3 LIVE capabilities in the knowledge base."},
    {"key": "decision_maker", "max": 20, "rule": "The person confirmed they decide (or run) the business."},
    {"key": "interest", "max": 20, "rule": "Interest level: HIGH 20, MEDIUM 10, LOW 3, otherwise 0."},
    {"key": "problems", "max": 15, "rule": "One stated problem 8; two or more 15."},
    {"key": "current_system", "max": 10, "rule": "A current system was captured 5; a replaceable one (nothing, paper, spreadsheet, manual) +5."},
    {"key": "timeline", "max": 15, "rule": "IMMEDIATE 15, SHORT 10, LONG 3, UNKNOWN 0."},
    {"key": "business_type", "max": 5, "rule": "The business type or industry is known."},
]
DISQUALIFIED_STATUSES = {"NOT_INTERESTED": "Refused further contact", "DO_NOT_CONTACT": "Opted out",
                         "CUSTOMER": "Already a customer"}
REPLACEABLE = re.compile(r"\b(nothing|none|no system|paper|pen and paper|notebook|book|spreadsheet|excel|sheets?|manual(ly)?|"
                         r"by hand|whatsapp group|handwritten|word of mouth|don'?t (use|have) (any|one))\b", re.IGNORECASE)

# Timeline phrases, checked most-urgent first. Volunteered by the prospect only: Mia does not ask.
_TIMELINE = [
    ("IMMEDIATE", re.compile(r"\b(asap|as soon as|urgent(ly)?|immediately|right away|right now|this week|next week|this month|"
                             r"within (a|the next) (week|month)|straight away)\b", re.IGNORECASE)),
    ("SHORT", re.compile(r"\b(next month|few weeks|couple of (weeks|months)|this quarter|next quarter|(two|three|2|3) months|"
                         r"before (the )?(end of (the )?)?(quarter|season|festive|december)|in the new year)\b",
                         re.IGNORECASE)),
    ("LONG", re.compile(r"\b(next year|later this year|end of (the )?year|(four|five|six|4|5|6) months|six months|no rush|"
                        r"eventually|some ?day|not in a hurry|maybe one day|down the line)\b", re.IGNORECASE)),
]


def detect_timeline(text: str | None) -> tuple[str, str | None]:
    """(bucket, matched phrase). UNKNOWN when nothing was said."""
    t = text or ""
    for bucket, rx in _TIMELINE:
        m = rx.search(t)
        if m:
            return bucket, m.group(0)
    return "UNKNOWN", None


@dataclass
class FitInputs:
    product: str | None = None
    decision_maker: bool | None = None
    interest_level: str = "UNKNOWN"
    problems_count: int = 0
    current_system: str | None = None
    timeline_bucket: str = "UNKNOWN"
    business_type_known: bool = False
    do_not_contact: bool = False
    lead_status: str = "NEW"


@dataclass
class FitResult:
    score: int
    band: str
    reasons: list[dict] = field(default_factory=list)
    version: str = FIT_CRITERIA_VERSION

    def as_dict(self) -> dict:
        return {"score": self.score, "band": self.band, "reasons": self.reasons, "criteria_version": self.version}


def _live_capabilities(product_key: str | None) -> int:
    p = kb.PRODUCTS.get(product_key or "")
    return sum(1 for c in p.capabilities if c.status in kb.AVAILABLE_STATUSES) if p else 0


def score_fit(i: FitInputs) -> FitResult:
    if i.do_not_contact or i.lead_status in DISQUALIFIED_STATUSES:
        why = "Opted out" if i.do_not_contact else DISQUALIFIED_STATUSES[i.lead_status]
        return FitResult(0, "DISQUALIFIED", [{"criterion": "disqualified", "points": 0, "max": 0, "detail": why}])

    reasons: list[dict] = []

    def add(key: str, points: int, maximum: int, detail: str) -> int:
        reasons.append({"criterion": key, "points": points, "max": maximum, "detail": detail})
        return points

    total = 0
    known = i.product in kb.PRODUCTS
    total += add("product_identified", 10 if known else 0, 10, f"Product {i.product}" if known else "No product identified")
    live = _live_capabilities(i.product)
    total += add("deliverable_today", 5 if live >= 3 else 0, 5,
                 f"{live} live capabilities" if known else "No product")
    dm = {True: (20, "Decision-maker confirmed"), False: (0, "Spoke to someone who does not decide"),
          None: (0, "Decision-maker not established")}[i.decision_maker]
    total += add("decision_maker", dm[0], 20, dm[1])
    ip = {"HIGH": 20, "MEDIUM": 10, "LOW": 3}.get(i.interest_level, 0)
    total += add("interest", ip, 20, f"Interest {i.interest_level}")
    pp = 15 if i.problems_count >= 2 else 8 if i.problems_count == 1 else 0
    total += add("problems", pp, 15, f"{i.problems_count} problem(s) stated")
    if i.current_system and i.current_system.strip():
        replaceable = bool(REPLACEABLE.search(i.current_system))
        total += add("current_system", 10 if replaceable else 5, 10,
                     "Current system captured (replaceable)" if replaceable else "Current system captured")
    else:
        total += add("current_system", 0, 10, "Current system not captured")
    tl = {"IMMEDIATE": 15, "SHORT": 10, "LONG": 3}.get(i.timeline_bucket, 0)
    total += add("timeline", tl, 15, f"Timeline {i.timeline_bucket}")
    total += add("business_type", 5 if i.business_type_known else 0, 5,
                 "Business type known" if i.business_type_known else "Business type unknown")
    total = max(0, min(100, total))
    band = "HOT" if total >= HOT_AT else "WARM" if total >= WARM_AT else "COLD"
    return FitResult(total, band, reasons)


# ── Encrypted JSON helpers + merging ─────────────────────────────────────────

def enc_list(items: list[str] | None) -> str | None:
    clean = [x.strip() for x in (items or []) if isinstance(x, str) and x.strip()]
    return identity.enc(json.dumps(clean)) if clean else None


def dec_list(value: str | None) -> list[str]:
    raw = identity.dec(value) if value else None
    if not raw:
        return []
    try:
        out = json.loads(raw)
    except ValueError:
        return []
    return [x for x in out if isinstance(x, str)]


def system_flag(text: str | None) -> str | None:
    """CAPTURED / REPLACEABLE / None for a current-system answer (kept after the text itself is purged)."""
    if not text or not text.strip():
        return None
    return "REPLACEABLE" if REPLACEABLE.search(text) else "CAPTURED"


def merge_qualification(rows: list) -> dict:
    """Merge qualification rows (any order) into the lead's current picture: for single values the
    newest non-empty one wins; problems and open questions accumulate (de-duplicated, oldest first)."""
    ordered = sorted(rows, key=lambda r: r.created_at)           # oldest -> newest
    out: dict = {"product": None, "business_type": None, "business_description": None, "current_system": None,
                 "problems": [], "open_questions": [], "decision_maker": None, "timeline_bucket": "UNKNOWN",
                 "timeline_text": None, "sources": [], "problems_count": 0, "current_system_flag": None,
                 "business_type_known": False}
    for r in ordered:
        for field in (getattr(r, "cleared", None) or []):        # an explicit "clear" resets the field before this row's own values
            if field in ("problems", "open_questions"):
                out[field] = []
                if field == "problems":
                    out["problems_count"] = 0
            elif field == "timeline_bucket":
                out["timeline_bucket"] = "UNKNOWN"
            elif field in out:
                out[field] = None
            if field == "current_system":
                out["current_system_flag"] = None
            if field in ("business_type", "business_description"):
                out["business_type_known"] = False
        for key, col in (("business_type", "business_type_enc"), ("business_description", "business_description_enc"),
                         ("current_system", "current_system_enc"), ("timeline_text", "timeline_text_enc")):
            v = identity.dec(getattr(r, col)) if getattr(r, col) else None
            if v:
                out[key] = v
        # The fit score is computed from these STRUCTURED facts, which survive the retention redaction of the text, so the score
        # is identical before and after a purge: problems = the most any single entry stated (the same problem raised on two
        # calls is not counted twice); current system = the NEWEST answer's flag (the same rule as the text).
        pc = getattr(r, "problems_count", None)
        out["problems_count"] = max(out["problems_count"], pc if pc is not None else len(dec_list(getattr(r, "problems_enc", None))))
        flag = getattr(r, "current_system_flag", None)
        if flag is None and getattr(r, "current_system_enc", None):
            flag = system_flag(identity.dec(r.current_system_enc))
        if flag:
            out["current_system_flag"] = flag
        out["business_type_known"] = out["business_type_known"] or bool(getattr(r, "business_type_known", False)) or any(
            getattr(r, c, None) for c in ("business_type_enc", "business_description_enc"))
        if r.product:
            out["product"] = r.product
        if r.decision_maker is not None:
            out["decision_maker"] = r.decision_maker
        if r.timeline_bucket and r.timeline_bucket != "UNKNOWN":
            out["timeline_bucket"] = r.timeline_bucket
        for key, col in (("problems", "problems_enc"), ("open_questions", "open_questions_enc")):
            for item in dec_list(getattr(r, col)):
                if item not in out[key]:
                    out[key].append(item)
        out["sources"].append({"id": str(r.id), "source": r.source, "call_id": str(r.call_id) if r.call_id else None,
                               "created_at": r.created_at.isoformat() if r.created_at else None})
    return out


def fit_inputs_from(merged: dict, *, interest_level: str, do_not_contact: bool, lead_status: str, industry: str | None) -> FitInputs:
    flag = merged.get("current_system_flag")
    system = ("manual" if flag == "REPLACEABLE" else "captured") if flag else None
    return FitInputs(
        product=merged["product"], decision_maker=merged["decision_maker"], interest_level=interest_level,
        problems_count=merged["problems_count"], current_system=system,
        timeline_bucket=merged["timeline_bucket"],
        business_type_known=bool(merged["business_type"] or merged["business_description"] or industry
                                 or merged.get("business_type_known")),
        do_not_contact=do_not_contact, lead_status=lead_status,
    )
