"""
Cost model for the internal AI sales assistant (Mia). Simulation only: no
provider is called.

1. MEASURED (in simulation): runs every synthetic persona through the real
   dialogue engine and conversation loop, recording connected seconds, TTS
   characters and turns per outcome. Durations come from the synthetic speech
   model (2.5 words/s, an Assumption), so they are simulation measurements, not
   real-call measurements.
2. ESTIMATED: prices those shapes with each cost profile (vendor list prices,
   admin_api/app/sales/costs.py, sourced in docs/SALES_ASSISTANT_COSTS.md).
3. PROJECTED: applies an ASSUMED outbound funnel to get cost per conversation,
   per interested prospect and per confirmed demo. The funnel is a placeholder
   until a pilot measures it; every rate is printed so it can be challenged.

Usage:  ENVIRONMENT=test python scripts/sales_cost_model.py [--json out.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("ENVIRONMENT", "test")

from admin_api.app.sales import costs  # noqa: E402
from admin_api.app.sales.conversation import run_call  # noqa: E402
from admin_api.app.sales.dialogue import LeadContext, MiaEngine  # noqa: E402
from admin_api.app.sales.simulation import PERSONAS  # noqa: E402
from admin_api.app.sales.telephony import MockTelephony, get_speech  # noqa: E402

NOW = datetime(2026, 11, 24, 10, 0, tzinfo=ZoneInfo("Africa/Johannesburg"))

# ASSUMED funnel for a consented B2B list (people who asked to hear from us).
# Placeholders: replace with pilot measurements.
FUNNEL = {
    "no_answer_or_busy": 0.35,
    "voicemail": 0.20,
    "conversation": 0.45,                       # answered by a person
    "of_conversations_interested": 0.35,        # interested, demo requested or confirmed
    "of_conversations_demo_confirmed": 0.15,
}


class _Booker:
    async def check(self, slot):
        ok = slot.weekday() < 5 and 9 <= slot.hour < 17
        return ok, None if ok else "OUTSIDE_DEMO_HOURS", [NOW + timedelta(days=1, hours=1)]

    async def book(self, slot, method):
        return "CONFIRMED"


async def measure():
    shapes = defaultdict(list)
    for p in PERSONAS.values():
        eng = MiaEngine(LeadContext("Synthetic", None, (p.product_hint,) if p.product_hint else (), None,
                                    "EXPRESS_CONSENT", False, False), lambda: NOW)
        stt, tts = get_speech()
        r = await run_call(engine=eng, line=MockTelephony(answer=p.answer, steps=list(p.steps), outage=p.outage), stt=stt,
                           tts=tts, booker=_Booker(), to_e164="+27820000000", call_ref="m", max_call_seconds=480,
                           leave_voicemail=False, handover_number=None, is_mobile=True, recorded=False, clock=lambda: NOW)
        shapes[r.outcome].append(r.usage)
    return shapes


def avg_usage(usages):
    n = len(usages)
    return costs.CallUsage(
        ring_seconds=round(sum(u.ring_seconds for u in usages) / n),
        connected_seconds=round(sum(u.connected_seconds for u in usages) / n),
        tts_chars=round(sum(u.tts_chars for u in usages) / n),
        llm_input_tokens=round(sum(u.llm_input_tokens for u in usages) / n),
        llm_output_tokens=round(sum(u.llm_output_tokens for u in usages) / n),
        is_mobile=True, answered=any(u.answered for u in usages), recorded=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json")
    a = ap.parse_args()
    shapes = asyncio.run(measure())
    conv_outcomes = [o for o in shapes if o not in ("NO_ANSWER", "BUSY", "VOICEMAIL", "PROVIDER_ERROR")]
    conv_usage = avg_usage([u for o in conv_outcomes for u in shapes[o]])
    demo_usage = avg_usage(shapes["DEMO_CONFIRMED"])
    unanswered = avg_usage(shapes["NO_ANSWER"] + shapes["BUSY"])
    voicemail = avg_usage(shapes["VOICEMAIL"])

    print("Mia cost model (simulation; costs ESTIMATED from vendor list prices; funnel ASSUMED)")
    print(f"FX assumption: R{costs.USD_TO_ZAR:.0f} = $1. Prices exclude VAT, hosting and engineering time.\n")
    print("Measured simulated call shapes (averages):")
    for label, u in (("conversation (all answered-by-person outcomes)", conv_usage), ("demo confirmed", demo_usage)):
        print(f"  {label}: {u.connected_seconds}s connected, {u.tts_chars} TTS chars, ~{u.llm_input_tokens // 900} turns")
    print("\nAssumed funnel:", json.dumps(FUNNEL))
    out = {"fx": costs.USD_TO_ZAR, "funnel": FUNNEL, "shapes": {"conversation": conv_usage.__dict__, "demo": demo_usage.__dict__},
           "profiles": {}}
    print(f"\n{'profile':34} {'per conv min':>12} {'per attempt':>12} {'per conversation':>17} {'per interested':>15} {'per demo':>10}")
    for key in costs.PROFILES:
        c_conv = costs.estimate(conv_usage, key).total_cents
        c_un = costs.estimate(unanswered, key).total_cents
        c_vm = costs.estimate(voicemail, key).total_cents
        per_attempt = FUNNEL["no_answer_or_busy"] * c_un + FUNNEL["voicemail"] * c_vm + FUNNEL["conversation"] * c_conv
        per_conv = per_attempt / FUNNEL["conversation"]
        per_int = per_conv / FUNNEL["of_conversations_interested"]
        per_demo = per_conv / FUNNEL["of_conversations_demo_confirmed"]
        minute = costs.estimate(costs.CallUsage(connected_seconds=60, tts_chars=450, llm_input_tokens=6 * 900,
                                                llm_output_tokens=6 * 60, answered=True, is_mobile=True), key)
        per_min = minute.total_cents - round(costs.PROFILES[key].setup_usd_per_call * costs.USD_TO_ZAR * 100)
        print(f"{key:34} {'R%.2f' % (per_min / 100):>12} {'R%.2f' % (per_attempt / 100):>12} {'R%.2f' % (per_conv / 100):>17} "
              f"{'R%.2f' % (per_int / 100):>15} {'R%.2f' % (per_demo / 100):>10}")
        out["profiles"][key] = {"per_conversation_minute_cents": per_min, "per_attempt_cents": round(per_attempt, 1),
                                "per_conversation_cents": round(per_conv, 1), "per_interested_cents": round(per_int, 1),
                                "per_confirmed_demo_cents": round(per_demo, 1)}
    print("\nMonthly illustration (recommended profile, 400 dial attempts/month):")
    rec = out["profiles"]["twilio_deepgram_azure_mini"]
    print(f"  usage ~R{400 * rec['per_attempt_cents'] / 100:.0f}; + fixed: Twilio ZA local number $1.50 (R25.50); "
          f"hosting for a media bridge not included (Unknown until chosen).")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, default=str)


if __name__ == "__main__":
    main()
