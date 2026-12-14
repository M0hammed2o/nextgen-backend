# Mia: operational cost model

Every figure here is **ESTIMATED** (vendor list prices, viewed 2026-11-24), **ASSUMED** (funnel and hosting), or **Derived** from those. **Nothing is MEASURED from a real call or a provider invoice**, because none exist. FX is R17 = $1. Prices exclude VAT unless stated.

- Code: `admin_api/app/sales/costs.py`
- Script: `scripts/sales_cost_model.py`
- Output: `docs/SALES_ASSISTANT_COST_MODEL_OUTPUT.txt` and `docs/sales_cost_model_output.json`
- Sources: `docs/SALES_ASSISTANT_RESEARCH_2026-11-24.md` §B

An independent cost review on 2026-11-24 recomputed the figures by a different method (pricing each simulated call separately) and found them within about 7%. It also found gaps, which are now fixed in the model:
- voicemail was priced near zero; it now bills at least one minute plus 15 s of answering-machine detection (Assumption);
- AMD was charged on unanswered calls; it is now charged only on answered calls (Likely);
- the bundled profile rounded to the minute; it is now billed per second, as Deepgram states;
- the SIP landline rate was wrong; it now uses R0.26;
- Twilio Media Streams was missing; $0.0044/min is now included (Verified on Twilio's ZA page).

## 1. Rates used

| Component | Rate | Label |
|---|---|---|
| Twilio Programmable Voice, ZA number → SA mobile / landline | $0.0499 / $0.0362 per min (billing increment: Unknown; modelled per started minute) | Verified (rate) |
| Twilio Media Streams | $0.0044/min | Verified |
| Twilio answering-machine detection | $0.0075 per answered call | Verified (rate); charging only on answered calls is Likely |
| Twilio recording / storage | $0.0025/min / $0.0005 per min per month | Verified (recording is off in Mia) |
| Twilio ZA number | $1.50 per month local, $4.00 mobile | Verified |
| Switch Telecom SIP, per second, mobile / national | R0.52 / R0.26 per min | Likely (rate card dated 2018; Oct 2026 comparison agrees) |
| Deepgram Nova-3 streaming STT | $0.0048/min (promotional) | Verified |
| Azure STT (en-ZA) / Azure Neural TTS (en-ZA) | $1.00 per hour / $15 per 1M characters | Verified (East US meter; SA North price Unknown) |
| Small LLM (Claude Haiku 5.5) | $0.10 in / $0.50 out per 1M tokens | Verified |
| Bundled voice agent | $0.075 to $0.08/min, per second | Verified |

The rule-based engine makes **no** LLM calls. The model still charges 900 input and 60 output tokens per turn, so estimates are not understated if a model-backed engine is added.

## 2. Usage cost per outcome

Inputs:
- **Simulated call shapes:** an average conversation is 77 s and 891 TTS characters; a confirmed-demo call is 128 s.
- **Assumed funnel:** 35% no answer or busy, 20% voicemail, 45% conversation. Of conversations, 35% are interested and 15% confirm a demo.

| Profile | Conversation minute | Per dial attempt | Per conversation | Per interested | Per confirmed demo |
|---|---|---|---|---|---|
| **Twilio ZA + Deepgram + Azure TTS + small LLM** | R1.13 | R1.23 | R2.72 | R7.78 | **R18.16** |
| Twilio ZA + Azure en-ZA STT + Azure TTS + small LLM | R1.34 | R1.35 | R3.01 | R8.59 | R20.04 |
| SA SIP (per second) + Deepgram + Azure + small LLM, **excluding trunk fee, bridge and AMD** | R0.73 | R0.49 | R1.08 | R3.09 | R7.21 |
| Twilio ZA + bundled voice agent | R2.29 | R1.92 | R4.27 | R12.19 | R28.44 |

Add 15% VAT if NextGen can't recover it. Whether NextGen is VAT-registered is Unknown.

## 3. Fixed and human costs dominate at pilot volume

At 400 dial attempts a month (about 27 confirmed demos):

| Line | R per month | Label |
|---|---|---|
| Usage (recommended profile) | ~490 | Derived |
| Twilio ZA number | 25.50 (local) / 68 (mobile) | Verified |
| Media-bridge hosting (2 vCPU VM in an SA region running Pipecat or LiveKit) | 500 to 1,400 | Assumption |
| NCC direct-marketer registration (R2,574 once-off) plus cleansing (R0.12 per record) | ~95 amortised + ~30 | Likely |
| Human review and consent checks (2 to 5 min per conversation at R150 to R350/h) | 900 to 5,300 | Assumption |
| SIP trunk, if chosen | ~100 | Likely |

**Total: about R2,000 to R7,300 a month, roughly R75 to R270 per confirmed demo.** Engineering and pilot time come on top (Unknown). Per-minute provider choice matters far less than the funnel and the human effort.

## 4. Sensitivity (cost per confirmed demo, usage only, recommended profile)

| Change | Per demo |
|---|---|
| Demo rate 5% / 25% (base 15%) | about R53 / R11: **the biggest lever** |
| Call length ×0.5 / ×2 | about R13 / R29 |
| FX R16 / R19 | about R17 / R20 |
| Voicemail 35% | about R20 |

(Derived by the independent cost reviewer's recomputation, then adjusted to the regenerated base.)

## 5. Recommendation

- **Pilot:** Twilio ZA number + streamed STT + Azure en-ZA TTS. Pricing is verified, it needs the least operations work, and it gives a local caller ID.
- **Choose STT on accuracy, not price.** A/B test Deepgram against Azure en-ZA STT on recorded SA-accent calls. Azure costs about R0.30 more per conversation, while the demo rate swings cost per demo fivefold.
- **SA SIP is only cheaper at volume.** Its usage figure excludes the trunk fee, AMD, and the bridge NextGen would have to run. Reconsider it once volume spreads those fixed costs.
- **The bundled agent deserves a fair look for the pilot.** At about 27 demos a month the usage gap is roughly R250, and it saves engineering time.
