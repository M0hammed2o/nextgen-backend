"""
Email classification.

RuleClassifier is deterministic, free, and always runs. An optional model classifier (ModelClassifier) may refine
SALES-type categories, but:
  * its answer must be one of CATEGORIES, otherwise it is ignored;
  * it can never REMOVE an escalation or an unsubscribe/bounce decided by the rules (the union is taken);
  * it only ever sees the email through guard.wrap_untrusted().
No model is called unless MIA_LLM provider is configured and approved; the default is the simulated provider,
which returns no opinion.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from admin_api.app.sales.mail.guard import inbound_flags, wrap_untrusted
from admin_api.app.sales.mail.parse import ParsedEmail
from shared.models.mia_email import CATEGORIES

# Always a person, never an automatic answer: sensitive, financial, legal, technical (POPIA/CPA, brief §15).
ESCALATE = {"PRICING", "SUPPORT", "PARTNERSHIP", "LEGAL", "COMPLAINT", "MEETING_RESCHEDULE"}
NO_REPLY = {"UNSUBSCRIBE", "BOUNCE", "AUTO_REPLY", "SPAM"}

_R = lambda p: re.compile(p, re.I)  # noqa: E731
RULES: list[tuple[str, re.Pattern]] = [
    ("UNSUBSCRIBE", _R(r"^\s*(stop|unsubscribe|remove me|opt[ -]?out)\b|\b(unsubscribe|remove me from|take me off|stop (emailing|contacting|sending)|do not (email|contact)|don'?t (email|contact) me|opt[ -]?out)\b")),
    ("LEGAL", _R(r"\b(attorney|lawyer|legal action|lawsuit|summons|POPIA|information regulator|section \d+|data subject|access request|PAIA|breach|tribunal|letter of demand|cease and desist|contract|agreement|terms and conditions|NDA|non-disclosure|SLA|service level|purchase order|liability|indemnit\w*|warrant(y|ies))\b")),
    ("COMPLAINT", _R(r"\b(complain(t|ing)?|unacceptable|disappointed|terrible|worst|refund|scam|spam(med|ming)? me|harass)")),
    ("MEETING_RESCHEDULE", _R(r"\b(reschedul\w*|postpone|move (our|the) (meeting|call|consultation)|cancel (our|the|my) (meeting|call|consultation|appointment)|can'?t make (it|the))\b")),
    ("CONSULTATION_REQUEST", _R(r"\b(consultation|book (a|an) (call|meeting|demo)|schedule (a|an) (call|meeting|demo)|set up (a|an) (call|meeting)|demo|meet(ing)?\b.{0,30}\b(you|your team)|available to (talk|meet)|when can we (talk|meet))")),
    ("PRICING", _R(r"\b(price|pricing|cost|quote|quotation|how much|fees?|subscription|per month|rates?|budget|discount)\b")),
    ("SUPPORT", _R(r"\b(not working|error|bug|broken|can'?t log ?in|login (issue|problem)|password reset|outage|down\b|crash|support ticket|technical (issue|problem))")),
    ("PARTNERSHIP", _R(r"\b(partner(ship)?|reseller|affiliate|collaborat\w+|joint venture|invest(or|ment)?|white[- ]label)\b")),
    ("SPAM", _R(r"\b(SEO services|guest post|backlinks?|crypto|casino|loan offer|lottery|you have won|bitcoin|web design services)\b")),
    ("SALES_ENQUIRY", _R(r"\b(interested|information|more info|tell me more|how does|does it|can (it|your)|looking for|need (a|an|help)|solution|system|software|POS|WhatsApp ordering|procurement|tender|enquir|inquir)")),
]


@dataclass
class Classification:
    category: str
    confidence: float
    escalate: bool
    reasons: list[str] = field(default_factory=list)
    injection_flags: list[str] = field(default_factory=list)
    classifier: str = "RULES"


class ModelClassifier(Protocol):
    name: str

    async def classify(self, prompt: str) -> str | None: ...


class SimulatedModel:
    """No model is called. Returns no opinion; the rules decide."""
    name = "SIMULATED"

    async def classify(self, prompt: str) -> str | None:
        return None


def rule_classify(p: ParsedEmail) -> Classification:
    flags = inbound_flags(p.new_text, p.subject)
    if p.bounce:
        return Classification("BOUNCE", 1.0, False, ["delivery report"], flags)
    if p.auto_reply:
        return Classification("AUTO_REPLY", 0.95, False, ["Auto-Submitted/Precedence header"], flags)
    blob = f"{p.subject}\n{p.new_text}"
    hits = [c for c, pat in RULES if pat.search(blob)]
    cat = hits[0] if hits else "OTHER"
    conf = 0.9 if hits else 0.3
    reasons = [f"matched {c}" for c in hits[:3]] or ["no rule matched"]
    escalate = cat in ESCALATE or cat == "OTHER" or bool(flags) or any(h in ESCALATE for h in hits[1:])
    if flags:
        reasons.append("possible prompt injection: " + ", ".join(flags))
    if p.attachments:
        reasons.append(f"{len(p.attachments)} attachment(s) not read")
    return Classification(cat, conf, escalate, reasons, flags)


async def classify(p: ParsedEmail, model: ModelClassifier | None = None) -> Classification:
    c = rule_classify(p)
    if model is None or c.category in NO_REPLY or c.category in ("LEGAL", "COMPLAINT"):
        return c
    try:
        opinion = await model.classify(wrap_untrusted(f"Subject: {p.subject}\n\n{p.new_text[:4000]}"))
    except Exception:
        opinion = None
    if opinion in CATEGORIES and opinion not in ("BOUNCE",) and opinion != c.category:
        esc = c.escalate or opinion in ESCALATE or opinion == "OTHER"
        return Classification(opinion, 0.8, esc, c.reasons + [f"model: {opinion}"], c.injection_flags, model.name)
    return c
