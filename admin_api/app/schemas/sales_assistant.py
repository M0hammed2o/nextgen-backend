"""Request bodies for /admin/sales-assistant. Responses are plain dicts built by
the route module's serialisers (personal data masked in lists)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

_Text2000 = Annotated[str, Field(max_length=2000)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LeadCreate(_Strict):
    business_name: str = Field(min_length=1, max_length=255)
    industry: str | None = Field(default=None, max_length=64)
    city: str | None = Field(default=None, max_length=128)
    area: str | None = Field(default=None, max_length=128)
    website: str | None = Field(default=None, max_length=512)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=255)
    contact_name: str | None = Field(default=None, max_length=255)
    contact_position: str | None = Field(default=None, max_length=128)
    contact_provenance: str | None = Field(default=None, max_length=2000)
    products_of_interest: list[str] = Field(default_factory=list, max_length=5)
    source: str = "MANUAL"
    source_detail: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=5000)
    assigned_admin_user_id: uuid.UUID | None = None


class LeadUpdate(_Strict):
    business_name: str | None = Field(default=None, min_length=1, max_length=255)
    industry: str | None = Field(default=None, max_length=2000)
    city: str | None = Field(default=None, max_length=2000)
    area: str | None = Field(default=None, max_length=2000)
    website: str | None = Field(default=None, max_length=2000)
    phone: str | None = Field(default=None, max_length=2000)
    email: str | None = Field(default=None, max_length=2000)
    contact_name: str | None = Field(default=None, max_length=2000)
    contact_position: str | None = Field(default=None, max_length=2000)
    contact_provenance: str | None = Field(default=None, max_length=2000)
    products_of_interest: list[str] | None = None
    interest_level: str | None = Field(default=None, max_length=2000)
    preferred_meeting_time: str | None = Field(default=None, max_length=2000)
    assigned_admin_user_id: uuid.UUID | None = None
    next_action: str | None = Field(default=None, max_length=2000)
    next_action_at: AwareDatetime | None = None
    follow_up_status: str | None = Field(default=None, max_length=2000)
    status: str | None = Field(default=None, max_length=2000)
    notes: str | None = Field(default=None, max_length=2000)
    source_detail: str | None = Field(default=None, max_length=2000)


class ConsentCreate(_Strict):
    channel: str
    basis: str
    evidence_type: str
    evidence_reference: str = Field(min_length=1, max_length=2000)
    evidence_note: str | None = Field(default=None, max_length=5000)
    obtained_at: AwareDatetime | None = None
    expires_at: AwareDatetime | None = None


class ReasonBody(_Strict):
    reason: str | None = Field(default=None, max_length=2000)


class DoNotContactBody(_Strict):
    reason: str = "OPT_OUT_REQUEST"
    note: str | None = Field(default=None, max_length=2000)


class SuppressionCreate(_Strict):
    phone: str | None = Field(default=None, max_length=2000)
    email: str | None = Field(default=None, max_length=2000)
    reason: str = "OPT_OUT_REQUEST"
    note: str | None = Field(default=None, max_length=2000)


class SimulateCallBody(_Strict):
    persona: str | None = None
    # None = the environment default (MOCK in development/test, NONE everywhere else). MOCK and
    # calendar_fails are refused (422) outside development/test; GOOGLE / MICROSOFT are never connected.
    calendar: str | None = None
    calendar_fails: bool = False
    simulated_at: AwareDatetime | None = None   # simulation clock; eligibility is still checked against it


class SettingsUpdate(_Strict):
    calling_window: dict | None = None
    public_holidays: list[str] | None = None
    daily_call_cap: int | None = Field(default=None, ge=0, le=10000)
    monthly_budget_cap_cents: int | None = Field(default=None, ge=0)
    max_call_seconds: int | None = None
    transcript_retention_days: int | None = None
    unconsented_lead_retention_days: int | None = None
    leave_voicemail: bool | None = None
    follow_up_rules: dict | None = None
    cost_profile: str | None = None


class EmergencyStopBody(_Strict):
    active: bool
    reason: str | None = Field(default=None, max_length=2000)


class CampaignCreate(_Strict):
    name: str = Field(min_length=1, max_length=255)
    product_focus: str | None = None
    mode: str = "SIMULATION"
    max_attempts_per_lead: int = Field(default=2, ge=1, le=3)
    min_hours_between_attempts: int = Field(default=72, ge=24)
    daily_call_cap: int = Field(default=50, ge=0, le=5000)
    budget_cap_cents: int = Field(default=50000, ge=0)


class CampaignLeadsBody(_Strict):
    lead_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)


class CampaignRunBody(_Strict):
    limit: int = Field(default=10, ge=1, le=100)
    simulated_at: AwareDatetime | None = None
    personas: dict[str, str] | None = None   # lead_id -> persona key


class FlagBody(_Strict):
    reason: str = Field(min_length=1, max_length=2000)


class ReviewBody(_Strict):
    decision: str                       # UPHOLD | CORRECT
    corrected_outcome: str | None = None
    note: str | None = Field(default=None, max_length=5000)


class AppointmentCreate(_Strict):
    lead_id: uuid.UUID
    demo_type: str
    start_at: AwareDatetime
    duration_minutes: int = Field(default=30, ge=15, le=120)
    meeting_format: str = "VIDEO"
    contact_method: str | None = None
    assigned_admin_user_id: uuid.UUID | None = None
    calendar: str | None = None
    notes: str | None = Field(default=None, max_length=5000)


class AppointmentAction(_Strict):
    new_start_at: AwareDatetime | None = None
    reason: str | None = Field(default=None, max_length=2000)
    calendar: str | None = None
    calendar_fails: bool = False


class CalendarBlockCreate(_Strict):
    start_at: AwareDatetime
    end_at: AwareDatetime
    label: str | None = Field(default=None, max_length=255)
    admin_user_id: uuid.UUID | None = None


class QualificationUpdate(_Strict):
    """A consultant's manual discovery entry. Every free-text field is stored encrypted."""
    product: str | None = None
    business_type: str | None = Field(default=None, max_length=255)
    business_description: str | None = Field(default=None, max_length=5000)
    current_system: str | None = Field(default=None, max_length=2000)
    problems: list[_Text2000] | None = Field(default=None, max_length=20)
    open_questions: list[_Text2000] | None = Field(default=None, max_length=20)
    decision_maker: bool | None = None
    timeline_bucket: str | None = None            # UNKNOWN | IMMEDIATE | SHORT | LONG
    timeline_text: str | None = Field(default=None, max_length=500)


class HandoffBody(_Strict):
    action: str                                   # ready | claim | release | complete


class NoteCreate(_Strict):
    body: str = Field(min_length=1, max_length=5000)


class MergeBody(_Strict):
    duplicate_id: uuid.UUID          # merged INTO the lead in the path; the duplicate is deleted


class SeedBody(_Strict):
    """The simulation seeding path: the only way to create synthetic test leads."""
    count: int = Field(default=5, ge=1, le=25)
    product: str = "POS"
    with_consent: bool = True      # system-recorded, system-verified SYNTHETIC consent (never for real leads)


class WorkingHoursEntry(_Strict):
    weekday: int = Field(ge=0, le=5)             # 0 = Monday ... 5 = Saturday (SAST)
    start: str = Field(pattern=r"^\d{2}:\d{2}$")   # HH:MM on the 30-minute grid
    end: str = Field(pattern=r"^\d{2}:\d{2}$")


class WorkingHoursBody(_Strict):
    hours: list[WorkingHoursEntry] = Field(max_length=6)   # [] = back to the default Monday-Friday 09:00-17:00
