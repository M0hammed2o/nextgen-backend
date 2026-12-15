"""
NextGen Intelligence internal AI sales assistant ("Mia").

Isolated admin-plane module: it never reads or writes restaurant tenant data
and is separate from the restaurant voice-ordering channel (backend/app/voice),
from which it reuses only the provider-neutral types (Audio, Transcript,
CallEvent) and the SA phone-number normaliser.

SIMULATION ONLY. There is no live telephony, calendar or messaging adapter in
this package; see docs/SALES_ASSISTANT.md and docs/SALES_ASSISTANT_PILOT_PLAN.md.
"""
