# Mia voice sales agent: provider and cost evaluation (South Africa)

Date: 2026-12-15. Desk research only. **Nothing was purchased, signed up for or activated, and no one was contacted.**
No number, account, API key or spend cap exists because of this document.

Labels: **Verified** = seen on a current source (accessed 2026-12-15, URL given). **Likely** = strong basis, not confirmed
on a primary page. **Unknown** = not settled; the text says what would settle it. All USD prices exclude VAT unless stated.

## 1. What already exists (build on it, do not rebuild)

- `admin_api/app/sales/telephony.py`: the provider-neutral `OutboundTelephony` protocol and `MockTelephony`, which places no call.
  `get_telephony()` refuses anything else. A live adapter (Twilio or an SA SIP trunk behind a media bridge) would implement this protocol.
- `admin_api/app/sales/voice.py`: `Audio`, `CallEvent`, `Transcript`, `Say`/`Silence`/`Hangup`, `FakeSTT`/`FakeTTS`, and `normalize_number`.
  Real STT and TTS adapters would replace the fakes behind the same interfaces.
- `admin_api/app/sales/costs.py`: `CostProfile` with four profiles: `twilio_deepgram_azure_mini`, `twilio_azure_en_za_mini`,
  `sa_sip_deepgram_azure_mini` and `twilio_bundled_voice_agent`. It also sets `USD_TO_ZAR = 17.0`.
- `admin_api/app/sales/compliance.py`: the legal calling window (weekdays 08:00-20:00, Saturdays 09:00-13:00, no Sundays or public holidays,
  and settings may only narrow it), SA public holidays, a verified VOICE_CALL consent record per lead, a suppression list,
  daily and monthly caps, an emergency stop, and `recording_enabled=False` by default.

**Correction (2026-12-15, Verified at [twilio.com/en-us/voice/pricing/za](https://www.twilio.com/en-us/voice/pricing/za)):** an earlier version of this
document said costs.py understated Twilio mobile calls about 7.5 times. **That was wrong.** Twilio's ZA page splits rates by caller ID:
from a Twilio-ZA number, an SA mobile costs **$0.0499/min** and a landline **$0.0362/min**. From a non-ZA caller ID, a mobile costs $0.3749/min and a
landline $0.4725/min. costs.py's 0.0499 is therefore correct for the intended set-up (a Twilio-ZA number). The non-ZA rates are now
the separate profile `twilio_non_za_caller_id`, and `USD_TO_ZAR` is 17.61 (open.er-api.com, 2026-12-15).
This document records the problem only; costs.py was not edited, because the task allowed changes to this file alone.

## 2. Phone numbers and carriage

| Option | Numbers | Outbound to SA mobile | Outbound to SA landline | Inbound | Label |
|---|---|---|---|---|---|
| Twilio Programmable Voice | Local $1.50/mo, mobile $4.00/mo | $0.0499/min (ZA caller ID); $0.3749/min (non-ZA caller ID) | $0.0362/min (ZA); $0.4725/min (non-ZA) | $0.0107/min | Verified ([twilio.com/voice/pricing/za](https://www.twilio.com/voice/pricing/za)) |
| Twilio Elastic SIP Trunking | n/a | $0.3709/min | $0.0322/min | n/a | Verified ([twilio.com/en-us/sip-trunking/pricing/za](https://www.twilio.com/en-us/sip-trunking/pricing/za)) |
| Switch Telecom (SA SIP trunk) | SA geographic numbers | R0.43-0.49/min; 30 s increments, 60 s minimum | Unknown (rate card undated) | n/a | Likely ([Switch_Telecom_Call_Rates.pdf](https://www.switchtel.co.za/download/Switch_Telecom_Call_Rates.pdf), undated) |
| Switch "unlimited" SIP packages | n/a | Flat fee: R300+VAT for 4 channels, R1,000+VAT for 8 | same | n/a | Likely ([switchtel unlimited VoIP](https://www.switchtel.co.za/?p=5646)); pages disagree with each other. Whether a fair-use policy allows AI or automated calling is Unknown. |
| Telnyx | SA numbers | Unknown | Unknown | Unknown | Unknown: the public pages show no ZA rate. Its rate-card download would settle it. |
| Vonage, Telkom, Vox, Afrihost SIP | n/a | Unknown | Unknown | Unknown | Unknown: no current rate card was found. A written quote would settle it. |

- Twilio is billed per minute, rounded up, and a number is charged monthly from the day it is added. Verified (close.com page above).
- **Regulatory bundle:** Twilio requires a regulatory bundle for ZA numbers (end-user identity and a local SA address).
  This is **Likely** based on Twilio's general Regulatory Compliance programme; the exact ZA document list is **Unknown**, and the ZA regulatory guidelines page in the Twilio Console would settle it.
  ICASA numbering rules apply to whoever provides the number (Likely).
- An SA SIP trunk is not a programmable API. To use one, a media bridge (Asterisk, FreeSWITCH or LiveKit SIP) must be self-hosted and must feed audio to STT and TTS.
  That bridge is a real engineering and operations cost which the per-minute rates do not show (Likely).

## 3. Speech recognition (en-ZA)

| Provider | Price | Streaming | en-ZA | Label |
|---|---|---|---|---|
| Deepgram Nova-3 (monolingual, streaming) | $0.0077/min PAYG; promotional $0.0048/min (reported 2026-11-16, no published end date) | Yes | General English. The SA accent must be tested; no en-ZA model was confirmed. | Likely ([deepgram.com/pricing](https://deepgram.com/pricing); [usagepricing.com capture](https://www.usagepricing.com/blueprint/activity/deepgram-2026-11-16-streaming-stt-promo-returns)). The primary page could not be read. |
| Azure Speech, real-time STT | Billed per hour in 1 s increments; 5 free hours/mo. The $/hour figure was not visible (the page renders "$-"). costs.py assumes $1.00/h. | Yes | en-ZA locale (Likely) | Structure Verified ([azure.microsoft.com/pricing/details/speech](https://azure.microsoft.com/en-us/pricing/details/speech/)); the price is Unknown |
| Google Cloud STT (en-ZA) | Unknown | Yes | en-ZA listed (Likely) | Unknown: the Google STT pricing page would settle it |
| OpenAI gpt-realtime-whisper | $0.017 (units not shown; likely per minute) | Yes | Multilingual | Likely ([developers.openai.com model page](https://developers.openai.com/api/docs/models/gpt-realtime-whisper)) |

Streaming latency (time to a final transcript after the caller stops speaking) is about 200-500 ms for Deepgram and Azure. This is **Likely**, from vendor claims; no measurement has been taken from SA.

## 4. Text-to-speech (en-ZA)

- **Azure neural en-ZA voices:** `en-ZA-LeahNeural` (female) and `en-ZA-LukeNeural` (male). These are **Likely**: the names come from the Azure voice list,
  which was not re-opened today, and the Azure voice gallery would settle it. Neural TTS is billed per 1M characters, with 0.5M characters free per month (Verified, structure only, Azure pricing page above).
  The rate was not visible. costs.py assumes $15/1M characters, which is **Likely** (Azure's long-standing list price).
- **Google en-ZA:** Standard, WaveNet and Neural2 voices are offered (Likely). The price is Unknown.
- **ElevenLabs:** it has no native en-ZA voice. An SA accent would need a voice clone or a library voice (Likely). The per-character price depends on the plan and is Unknown.
  A clone of a real person's voice would also need that person's written consent.
- **Recommendation:** use Azure `en-ZA-LeahNeural` as "Mia". It is a native SA accent, it uses the same billing as the existing profile, and its free tier covers early testing.

## 5. All-in-one realtime versus a pipeline

- **OpenAI Realtime (speech-to-speech):** `gpt-realtime` lists $4 input / $16 output, and `gpt-realtime-mini` lists $0.60 / $2.40 ([model pages](https://developers.openai.com/api/docs/models/gpt-realtime-mini)).
  The units are not shown, and a third party ([heise](https://heise.de/-11170104)) reports audio-token prices of $32/$64 and $10/$20 per 1M tokens.
  **The per-minute cost is Unknown.** Measuring the billed cost of a real 5-minute test session would settle it. OpenAI bills session time per second ([realtime costs guide](https://developers.openai.com/api/docs/guides/realtime-costs)).
  There is no en-ZA voice; the voices are American/neutral (Likely).
- **Bundled agents (Deepgram Voice Agent, ElevenLabs Agents):** costs.py assumes $0.08/min. This is **Likely-stale**, because no current page was confirmed.
- **Pipeline (STT, then LLM, then TTS):** this matches the existing `voice.py` seams. It lets Mia use an SA voice, it can be audited turn by turn (needed for compliance logs), and its cost is lower. The trade-off is that tuning end-of-turn detection and barge-in is more work.
- **Regions:** OpenAI and Deepgram run in the US/EU; Azure Speech has a South Africa North (Johannesburg) region (Likely). Twilio media from SA is handled through an edge (Likely).
  Each round trip from Durban to Frankfurt adds about 160-200 ms (Likely, typical RTT); a hop to Johannesburg is about 15-25 ms (Likely).
  Expected end-to-end response gap: 0.8-1.5 s for a pipeline whose hops go through Frankfurt, and 0.5-1.0 s for realtime S2S. Both ranges are **Likely, unmeasured**.

## 6. Latency budget (pipeline, target 1.2 s at the 95th percentile from end of caller speech to start of Mia's speech)

| Stage | Budget |
|---|---|
| Endpointing / silence detection | 300 ms |
| Final STT result (Deepgram streaming) | 150 ms |
| LLM first token (small model, short prompt, streaming) | 400 ms |
| TTS first audio byte (Azure, streaming) | 150 ms |
| Network (carrier, bridge and cloud, two round trips) | 200 ms |
| **Total** | **1,200 ms** |

All of these figures are planning estimates (Likely). The first owner-approved test calls must measure them.

## 7. Cost model per 5-minute connected call

**Exchange rate:** USD 1 = **ZAR 16.64**. The most recent dated figure found was 2026-10-02 ([exchange-rates.org](https://www.exchange-rates.org/converter/usd-zar)), so it is
**Likely-stale**; a live quote before budgeting would settle it. costs.py uses 17.0, which is conservative.

**Per-call usage assumptions:** 300 s connected. Mia speaks about 2,500 characters (about 375 words over about 2.5 min). The LLM uses about 60k input tokens (about 20 turns × 3k context)
and about 2k output tokens, at $0.10 / $0.50 per 1M (the costs.py "mini" figures, Likely). STT costs $0.0048/min (promotional rate; $0.0077 at the regular rate). Twilio Media Streams costs $0.0044/min, and the AMD setup fee is $0.0075 (both as in costs.py).

Shared AI cost for the pipeline: STT 5 × 0.0048 = 0.0240. TTS 2,500/1M × 15 = 0.0375. LLM 0.060 × 0.10 + 0.002 × 0.50 = 0.0070. **AI subtotal: $0.0685 = R1.14.**

| Stack | Arithmetic (USD unless R) | Per call, mobile | Per call, landline |
|---|---|---|---|
| **A. Twilio ZA + Deepgram + Azure en-ZA + mini LLM** (`twilio_deepgram_azure_mini`) | Mobile: 5×0.0499 = 0.2495 + 0.0075 + 5×0.0044 = 0.022 + 0.0685 = **$0.3475** | **R6.12** | 5×0.0362 = 0.181 + 0.0075 + 0.022 + 0.0685 = $0.279 → **R4.91** |
| **B. SA SIP trunk (Switch rate card) + Deepgram + Azure en-ZA + mini LLM** (`sa_sip_deepgram_azure_mini`) | 5 × R0.49 = R2.45 + R1.21 AI (0.0685 × 17.61) | **R3.66** (plus bridge hosting) | Unknown (the landline rate was not found) |
| **C. SA SIP + OpenAI realtime-mini class**, at the costs.py assumption of $0.08/min | R2.45 + 5×0.08×16.64 = R6.66 | **R9.11** (Unknown basis) | Unknown |

Cross-check for A, mobile: telephony 5 × 0.0499 × 17.61 = R4.39, plus the rest 0.098 × 17.61 = R1.73, totals R6.12. With a non-ZA caller ID the same call would be 5 × 0.3749 + 0.098 = $1.9725 = R34.74. All rand figures use 17.61 (2026-12-15). The monthly table below was written at 16.64 with the wrong Twilio rate; for Stack A, use the per-call figures here instead.

**Monthly cost (all calls to mobiles, which is the worst case for SA SME owners):**

| Stack | Fixed per month | 200 calls | 1,000 calls |
|---|---|---|---|
| A | Mobile number $4 = R67 | 200×32.82 + 67 = **R6,631** | 1,000×32.82 + 67 = **R32,887** |
| B | 4-channel trunk R345 incl. VAT (Likely) | 200×3.59 + 345 = **R1,063** | 1,000×3.59 + 345 = **R3,935** |
| C | R345 | 200×9.11 + 345 = **R2,167** | 1,000×9.11 + 345 = **R9,455** |

Not included: VAT on USD services, bridge or VPS hosting (estimate R300-R1,000/month, Unknown), failed or unanswered attempts (about 6 s each),
and engineering time. Volume check: 1,000 calls × 5 min = 5,000 min/month. Spread over about 22 weekdays × 12 window hours, that is about 0.3 concurrent calls on average, so 4 channels are enough (Derived).

## 8. Compliance (POPIA, CPA, RICA, AI disclosure)

- **POPIA s69 (direct marketing by electronic communication):** this needs the subject's prior consent, or the existing-customer exception, and each communication must offer an opt-out.
  Juristic persons are protected too. compliance.py already enforces a verified VOICE_CALL consent record, and that matches. Whether a live voice call counts as "electronic communication" is
  **Unknown — counsel to confirm**; the code conservatively treats it as covered (Likely the right default).
- **CPA s11 and Regulation 4 (calling times):** these set the right to block contact through a pre-emptive block register, and calling hours of weekdays 08:00-20:00, Saturdays 09:00-13:00, with no Sundays or public holidays.
  compliance.py implements exactly these hours (Verified, in code). Checking the National Opt-Out Register (NCC/DMASA) before each campaign is **not implemented** in the code read.
  It should be added before go-live (Likely required).
- **Recording (RICA s4/s5):** a party to a call may record it, and a third party may record with one party's written consent (Likely).
  POPIA still requires telling the callee. Recording is off by default in code; enabling it should play a disclosure line first ("this call is recorded").
- **AI disclosure:** SA has no AI-specific statute (Likely). However, misleading conduct under CPA s41 and POPIA's openness principle mean Mia must say at the start that she is an AI assistant for NextGen Intelligence.
  She must also offer a human callback. This should be a hard-coded opening line, not something the LLM decides.
- **Caller ID:** the call must show a real callable SA number tied to NextGen; a masked or spoofed number must not be used (Likely; ICASA and the DMASA code).

## 9. Recommendation

**Stack B** (SA SIP trunk + Deepgram Nova-3 + Azure `en-ZA-LeahNeural` + a small LLM, pipelined) is the profile that already exists as `sa_sip_deepgram_azure_mini`.
It costs **about R3.59 per 5-minute call to a mobile**, versus about R6.12 on Twilio with a ZA number. Twilio is simpler to build against; the SA trunk is cheaper and gives a local carrier. It keeps the existing STT/TTS seams, gives Mia a native SA voice and keeps an auditable transcript for every turn.
To prototype first, use Twilio (fast, programmable) only for **landline** test calls at about R4.91 per call, or only to the owner's own phone, and cap spend hard.
Re-evaluate OpenAI Realtime once one test session has been measured; until then its cost is Unknown.
costs.py's Twilio ZA rate (0.0499) is correct. The earlier advice to change it to 0.3749 is withdrawn; that rate applies only to a non-ZA caller ID (`twilio_non_za_caller_id`).

## 10. Owner approvals needed before any live call (in order)

1. Approve this evaluation, and choose between a Stack B trunk and a Twilio prototype, or both.
2. Approve correcting `costs.py` (done 2026-12-15: FX 17.61 and a non-ZA caller-ID profile; the ZA mobile rate stays 0.0499) and adding an opt-out-register check to compliance.
3. Obtain counsel sign-off on POPIA s69 consent wording, the AI disclosure script, the recording notice and opt-out handling.
4. Create the accounts (owner performs this, using company details): carrier (Switch or Twilio), Deepgram, Azure Speech (South Africa North), and the LLM provider. Keys go only into secret storage.
5. Set provider-side spend caps before any key is issued. Suggested: Twilio balance ≤ $20 with auto-recharge off, and Deepgram/Azure budget alerts at R200.
6. Complete the number purchase and the Twilio ZA regulatory bundle, or the SIP number allocation (owner submits company ID and address).
7. Approve the app-side caps: daily_call_cap, the monthly cap, and an emergency-stop test.
8. Approve the first test calls to the owner's own number only, measure latency and billed cost against §6 and §7, and only then approve calls to consented leads.

**Nothing in this list has been done. No account, number, key or payment exists as a result of this work.**


## Inbound calls (added 2026-12-15, mock only)

`run_call(..., inbound=True)` answers through `Telephony.accept()` and never dials. `LeadContext.inbound` makes Mia open with
"thank you for calling NextGen Intelligence. I'm Mia, an AI assistant", the recording notice, and the offer of a person. She then goes straight to discovery.
Caller ID can be spoofed, so Mia never reads back anything from a prior lead on an inbound call. A live SIP adapter must implement
`accept(call_ref)` alongside `dial()`. The provider-neutral contract for both is `telephony.OutboundTelephony`, which now also declares `accept`. No number has been bought, and no real call has been made.
