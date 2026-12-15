# Mia: supported provider options and external account requirements

Nothing here has been signed up for, contacted or purchased. Activating any account is an owner decision (authorisation brief: "Do not purchase any services").

## 1. How a provider plugs in

The code is provider-independent:
- Telephony implements `admin_api/app/sales/telephony.OutboundTelephony`: `dial`, `next_event`, `play`, `stop_playback`, `transfer` and `hangup`.
- Speech implements the voice module's `SpeechToText` / `TextToSpeech` protocols.
- Calendars implement `calendar.BaseCalendar`: `busy`, `create_event` and `cancel_event`.

Only mocks exist today. Adding a real adapter also needs the DB `mode` constraint widened in a reviewed migration (pilot plan, gate G5).

## 2. Telephony options

| Option | SA outbound rate | Fit | Requirements | Assessment |
|---|---|---|---|---|
| **Twilio Programmable Voice** (ZA number) | $0.0499/min mobile, $0.0362 landline, per started minute (Verified) | Media Streams to a real-time AI; AMD $0.0075 per call; mature SDKs; handover via `<Dial>` | Twilio account. ZA number regulatory bundle: business registration document, an authorised representative's photo ID, and an address inside the number's area (local) or any SA address (mobile). Toll-free numbers cannot call out. | **Recommended for the pilot**: least engineering, verified pricing, local caller ID. |
| **Twilio Elastic SIP trunking** | $0.0459 / $0.0322 "from Twilio-ZA" (Verified; caller-ID condition Unknown) | Needs our own media server | As above, plus our own SIP/media stack | Later, if volume grows. |
| **Switch Telecom** (SA) | R0.52 mobile / R0.26 national, per second (Likely) | Plain SIP trunk; no developer API found; bridge through Asterisk, LiveKit or Pipecat | SA company, ICASA-licensed provider; written quote needed | Cheapest per minute; most operational work. |
| **Vox, Telkom, Saicom, Euphoria** (SA) | Vox business from 15c/min (Likely); others Unknown | SIP trunks / hosted PBX | Written quotes | Get quotes during the pilot. |
| **CM.com Voice API** | R0.3589 (unit not stated; Unknown) | Streaming to an AI is Unknown; local SIP trunking discontinued June 2024 | SA-registered sender | Not recommended until clarified. |
| **Plivo** | $0.23 to $0.40/min (Verified SIP page) | Works | Account | Too expensive for SA. |
| **Telnyx, Vonage** | ZA rate Unknown | Strong APIs | Account plus SA DID documents | Ask for price sheets. |

The restaurant voice prototype's provider evaluation (`docs/VOICE_ORDERING_PROVIDER_EVALUATION.md`) covers inbound calls and the managed voice platforms (Retell, Vapi, ElevenLabs, OpenAI Realtime). The same Twilio account could serve both, but **keep separate numbers and sub-accounts** so sales campaigns stay separate from customer telephone ordering.

## 3. Speech and language model

| Need | Options | Notes |
|---|---|---|
| STT | Deepgram Nova-3 ($0.0048/min, no en-ZA model); **Azure STT ($1/h, en-ZA supported)**; Google STT (no en-ZA listed) | A/B test on SA-accent recordings in the pilot. |
| TTS (SA English voice) | **Azure Neural en-ZA Leah / Luke ($15 per 1M characters)**; ElevenLabs ($0.04 to $0.08 per 1k characters); Google (no en-ZA voice) | Azure is the only verified native en-ZA voice. |
| LLM (if a model-backed engine is added) | A small, fast model (for example Claude Haiku 5.5 or an OpenAI mini) | It must stay behind ReplyGuard and the KB-only tool layer. |

## 4. Calendars and messaging

| Integration | Requirement | State |
|---|---|---|
| Google Calendar | Google Cloud project, OAuth consent screen, Calendar API scope, per-rep authorisation; tokens encrypted with the existing key | Contract placeholder only; always reports "not connected" |
| Microsoft 365 | Entra ID app registration, Graph `Calendars.ReadWrite`, admin consent | Same |
| E-mail confirmations | A transactional mail provider (none exists in the platform; see DECISION-0018) and SPF/DKIM | Drafts only |
| WhatsApp confirmations | A NextGen-owned WABA number, an approved utility template, and verified WhatsApp consent per lead | Drafts only. **Do not reuse the restaurant tenants' WhatsApp path.** |

## 5. External accounts and approvals needed before a pilot (owner actions)

1. POPIA/CPA attorney review of: the consent wording and evidence, the opening script, recording, retention, and the existing-customer basis.
2. NCC direct-marketer registration (opt-out registry), and a cleansing process.
3. Twilio account plus ZA number regulatory bundle (or an SA SIP provider quote and contract).
4. Speech vendor accounts with DPAs: zero data retention or no training, and cross-border transfer terms (POPIA s72).
5. A Google or Microsoft calendar app registration, if confirmed bookings are wanted.
6. A mail provider and/or a WhatsApp Business number and template, if confirmations are to be sent.
7. Production secrets: `SALES_LOOKUP_HMAC_KEY` (at least 32 random characters); the existing `CREDENTIALS_ENCRYPTION_KEY`.
