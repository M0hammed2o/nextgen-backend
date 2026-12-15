"""
Per-call cost estimation from measured usage (seconds, characters, tokens).

Rates are vendor list prices researched 2026-11-24 (sources in
docs/SALES_ASSISTANT_COSTS.md); Twilio ZA re-verified 2026-12-15 on twilio.com/en-us/voice/pricing/za:
  from a Twilio-ZA number: SA landline $0.0362/min, SA mobile $0.0499/min (the rates the twilio_* profiles use);
  from a NON-ZA caller ID:  SA landline $0.4725/min, SA mobile $0.3749/min (profile twilio_non_za_caller_id).
(docs/MIA_VOICE_EVALUATION.md's earlier "7.5x too low" finding swapped these two rows; corrected 2026-12-15.)
Everything computed here is an ESTIMATE (cost_basis = "ESTIMATED"); a MEASURED cost can only come from a provider
invoice/usage export, which does not exist yet. FX: R17.61 = $1 (open.er-api.com, 2026-12-15) - refresh with the rates.

Unit: micro-rand (R1 = 1,000,000) so sub-cent speech costs are not lost.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

USD_TO_ZAR = 17.61


@dataclass(frozen=True)
class CostProfile:
    key: str
    label: str
    telephony_usd_per_min_mobile: float
    telephony_usd_per_min_landline: float
    telephony_billing_increment_s: int     # 60 = per started minute, 1 = per second
    setup_usd_per_call: float              # e.g. answering-machine detection
    stt_usd_per_min: float
    tts_usd_per_1m_chars: float
    llm_usd_per_1m_input: float
    llm_usd_per_1m_output: float
    recording_usd_per_min: float = 0.0
    bundled_ai_usd_per_min: float = 0.0    # all-in voice-agent platforms (replaces STT/TTS/LLM), billed per second
    media_stream_usd_per_min: float = 0.0  # audio streaming to the AI (Twilio Media Streams $0.0044, Verified)
    notes: str = ""


PROFILES: dict[str, CostProfile] = {
    "twilio_deepgram_azure_mini": CostProfile(
        key="twilio_deepgram_azure_mini",
        label="Twilio ZA number + Deepgram Nova-3 STT + Azure en-ZA neural TTS + small LLM",
        telephony_usd_per_min_mobile=0.0499, telephony_usd_per_min_landline=0.0362,
        telephony_billing_increment_s=60, setup_usd_per_call=0.0075,
        stt_usd_per_min=0.0048, tts_usd_per_1m_chars=15.0,
        llm_usd_per_1m_input=0.10, llm_usd_per_1m_output=0.50,
        recording_usd_per_min=0.0025, media_stream_usd_per_min=0.0044,
        notes="Recommended evaluation stack: real en-ZA voices, provider-independent parts.",
    ),
    "twilio_azure_en_za_mini": CostProfile(
        key="twilio_azure_en_za_mini",
        label="Twilio ZA number + Azure en-ZA speech recognition + Azure en-ZA neural TTS + small LLM",
        telephony_usd_per_min_mobile=0.0499, telephony_usd_per_min_landline=0.0362,
        telephony_billing_increment_s=60, setup_usd_per_call=0.0075,
        stt_usd_per_min=1.00 / 60, tts_usd_per_1m_chars=15.0,
        llm_usd_per_1m_input=0.10, llm_usd_per_1m_output=0.50,
        recording_usd_per_min=0.0025, media_stream_usd_per_min=0.0044,
        notes="Only stack with a published en-ZA recogniser (Azure); costs more per minute than Deepgram.",
    ),
    "sa_sip_deepgram_azure_mini": CostProfile(
        key="sa_sip_deepgram_azure_mini",
        label="South African SIP trunk (per-second) + Deepgram + Azure en-ZA + small LLM",
        telephony_usd_per_min_mobile=0.52 / USD_TO_ZAR, telephony_usd_per_min_landline=0.26 / USD_TO_ZAR,
        telephony_billing_increment_s=1, setup_usd_per_call=0.0,
        stt_usd_per_min=0.0048, tts_usd_per_1m_chars=15.0,
        llm_usd_per_1m_input=0.10, llm_usd_per_1m_output=0.50,
        notes=("Local SIP rates are Likely (dated rate card). EXCLUDES the trunk fee (~R100/month), self-hosted AMD and "
               "the SIP-to-media bridge NextGen would host and operate: cheaper only once volume spreads those fixed costs."),
    ),
    "twilio_non_za_caller_id": CostProfile(
        key="twilio_non_za_caller_id",
        label="Twilio calling SA from a NON-ZA caller ID + Deepgram + Azure en-ZA + small LLM (what NOT to do)",
        telephony_usd_per_min_mobile=0.3749, telephony_usd_per_min_landline=0.4725,
        telephony_billing_increment_s=60, setup_usd_per_call=0.0075,
        stt_usd_per_min=0.0048, tts_usd_per_1m_chars=15.0,
        llm_usd_per_1m_input=0.10, llm_usd_per_1m_output=0.50,
        recording_usd_per_min=0.0025, media_stream_usd_per_min=0.0044,
        notes="Verified 2026-12-15: about 7.5x the ZA-number mobile rate. Always call SA numbers from a Twilio-ZA number.",
    ),
    "twilio_bundled_voice_agent": CostProfile(
        key="twilio_bundled_voice_agent",
        label="Twilio ZA number + bundled voice-agent platform (Deepgram Voice Agent / ElevenLabs Agents class)",
        telephony_usd_per_min_mobile=0.0499, telephony_usd_per_min_landline=0.0362,
        telephony_billing_increment_s=60, setup_usd_per_call=0.0075,
        stt_usd_per_min=0.0, tts_usd_per_1m_chars=0.0, llm_usd_per_1m_input=0.0, llm_usd_per_1m_output=0.0,
        bundled_ai_usd_per_min=0.08, media_stream_usd_per_min=0.0044,
        notes="Least engineering, highest per-minute cost, more lock-in.",
    ),
}


@dataclass(frozen=True)
class CallUsage:
    ring_seconds: int = 0
    connected_seconds: int = 0
    prospect_speech_seconds: float = 0.0
    tts_chars: int = 0
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    is_mobile: bool = True
    answered: bool = False
    recorded: bool = False


@dataclass(frozen=True)
class CallCost:
    telephony_micro: int
    stt_micro: int
    llm_micro: int
    tts_micro: int
    total_cents: int
    billable_seconds: int
    profile: str


def _micro(usd: float) -> int:
    return int(round(usd * USD_TO_ZAR * 1_000_000))


def estimate(usage: CallUsage, profile_key: str) -> CallCost:
    p = PROFILES.get(profile_key) or PROFILES["twilio_deepgram_azure_mini"]
    inc = p.telephony_billing_increment_s
    billable = (math.ceil(usage.connected_seconds / inc) * inc) if usage.answered and usage.connected_seconds else 0
    rate = p.telephony_usd_per_min_mobile if usage.is_mobile else p.telephony_usd_per_min_landline
    # AMD is charged only when the call is answered (Likely: Twilio's ZA page does not say).
    tel = billable / 60 * rate + (p.setup_usd_per_call if usage.answered else 0.0)
    if usage.answered:
        tel += usage.connected_seconds / 60 * p.media_stream_usd_per_min
    if usage.recorded:
        tel += billable / 60 * p.recording_usd_per_min
    if p.bundled_ai_usd_per_min:
        # Bundled agents bill per second (Deepgram: "no block-based rounding"), not per started minute.
        stt, tts, llm = usage.connected_seconds / 60 * p.bundled_ai_usd_per_min, 0.0, 0.0
    else:
        # STT streams for the whole connected call (billed on audio sent, not speech heard).
        stt = usage.connected_seconds / 60 * p.stt_usd_per_min if usage.answered else 0.0
        tts = usage.tts_chars / 1_000_000 * p.tts_usd_per_1m_chars
        llm = (usage.llm_input_tokens / 1_000_000 * p.llm_usd_per_1m_input
               + usage.llm_output_tokens / 1_000_000 * p.llm_usd_per_1m_output)
    parts = [_micro(tel), _micro(stt), _micro(llm), _micro(tts)]
    return CallCost(*parts, total_cents=int(math.ceil(sum(parts) / 10_000)) if sum(parts) else 0,
                    billable_seconds=billable, profile=p.key)


def profiles_as_dict() -> list[dict]:
    return [p.__dict__ for p in PROFILES.values()]
