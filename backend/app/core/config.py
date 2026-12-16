"""
Application settings — loaded from .env.backend (or container env vars).

Model 1 Architecture:
  ONE Meta App → ONE WABA → ONE platform System User Access Token.
  Token lives here in env. NOT stored per-business in DB.
  Each business is identified only by its phone_number_id.
"""

from functools import lru_cache
from urllib.parse import urlparse

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# ── Environment allow-list ───────────────────────────────────────────────────
# ENVIRONMENT has NO default (see the Settings field below) — a deployment
# that forgets to set it must fail at boot, not silently fall back to
# "development" and skip every secret/signature check (this exact gap let a
# production deploy run unvalidated once — see KNOWN_BUGS.md BUG-0014).
# "test" exists only so the pytest suite (tests/conftest.py) can declare an
# explicit, intentional non-production value distinct from "development" —
# it is treated identically to "development" for secret-validation purposes.
VALID_ENVIRONMENTS = {"development", "staging", "production", "test"}


def _validate_environment_value(value: str) -> str:
    if value not in VALID_ENVIRONMENTS:
        raise ValueError(
            f"ENVIRONMENT must be one of {sorted(VALID_ENVIRONMENTS)}, got {value!r}. "
            "Every deployed service (backend, admin_api, worker) must set "
            "ENVIRONMENT explicitly — there is no default."
        )
    return value


def _looks_like_placeholder(value: str) -> bool:
    """
    Broader placeholder detection than an exact-string match.

    A real incident showed the gap in exact matching: JWT_SECRET_KEY was set
    to "CHANGE-ME-generate-a-strong-random-string" in production — clearly a
    never-rotated placeholder, but not equal to the one literal string this
    check used to look for ("CHANGE-ME-IN-PRODUCTION"), so it silently passed.
    Catch anything placeholder-shaped by substring/length instead of relying
    on one exact value.

    Shared by backend/app/main.py and admin_api/app/main.py so both planes
    apply the exact same placeholder-detection logic — see DECISIONS.md.
    """
    if not value:
        return True
    lowered = value.lower()
    if any(marker in lowered for marker in ("change-me", "change_me", "your-", "your_", "example", "replace-me")):
        return True
    # A real secrets.token_urlsafe(64)/Fernet key is comfortably over 32 chars;
    # anything shorter is suspicious for a value that's supposed to be a
    # high-entropy signing key.
    if len(value) < 32:
        return True
    return False


def _points_at_loopback_or_is_invalid(value: object) -> bool:
    """
    True if `value` is not a usable, non-local connection URL.

    Used ONLY to decide pass/fail for DATABASE_URL/REDIS_URL at production/
    staging boot — this function's return value must NEVER be combined with
    `value` itself in a log line or error message. Both settings carry
    credentials (postgresql+asyncpg://user:password@host/db,
    redis://:password@host/db); interpolating the url into a "helpful"
    error message is exactly the class of mistake BUG-0085 was (a safety
    check that itself leaks PII/secrets into logs).

    Deliberately does NOT validate anything beyond "is the host missing or a
    loopback address" — no scheme/port/driver/credential-presence checking.
    A fuller URL validator is out of scope for what this is actually guarding
    against: `Settings.DATABASE_URL`/`REDIS_URL` both default to a literal
    `localhost` connection string (see below), so a production/staging
    deploy that forgot to set the real value would otherwise boot
    successfully against nothing and fail only at first query/cache use. See
    DECISIONS.md for why an explicitly-set loopback value is rejected
    identically to the unset-and-defaulted case rather than trying to tell
    the two apart.
    """
    if not isinstance(value, str) or not value:
        return True
    try:
        host = urlparse(value).hostname
    except ValueError:
        return True
    if not host:
        return True
    return host.lower() in {"localhost", "127.0.0.1", "::1"}


# Redis key the ARQ worker heartbeats to (see backend/app/worker.py) and that
# GET /ready reads to detect a hung/crashed worker process.
WORKER_HEARTBEAT_REDIS_KEY = "worker:heartbeat"


class Settings(BaseSettings):
    """Backend (data plane) settings."""

    model_config = SettingsConfigDict(
        env_file=".env.backend",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # ── App ──────────────────────────────────────────────────────────────
    APP_NAME: str = "NextGen Backend"
    APP_VERSION: str = "1.0.0"
    # Controls /docs, /redoc, and the root logging level. Deliberately does
    # NOT control SQLAlchemy statement echo any more — see SQL_ECHO_ENABLED
    # below and KNOWN_BUGS.md BUG-0085.
    DEBUG: bool = False
    # SQLAlchemy engine `echo` — logs every SQL statement AND its bound
    # parameters verbatim, which includes real customer PII (e.g.
    # DigitalReceipt.phone_number_e164, Customer.wa_id/phone_number) whenever
    # a query touches a table holding it. Deliberately its OWN flag, decoupled
    # from DEBUG (which also gates /docs and log verbosity and has no
    # PII-leak implications on its own) — see KNOWN_BUGS.md BUG-0085, found
    # 2026-09-22 when DEBUG=true on a staging stack echoed two synthetic
    # customer phone numbers into plaintext logs.
    # Defaults OFF everywhere, including local development — safe to flip on
    # locally when actually debugging a query; refused outright in
    # staging/production by _validate_production_secrets() in
    # backend/app/main.py (and mirrored in admin_api/app/main.py, since both
    # processes share the same engine object constructed from THIS settings
    # instance) regardless of who forgets to leave it off.
    SQL_ECHO_ENABLED: bool = False
    # REQUIRED — no default. See VALID_ENVIRONMENTS above for why.
    ENVIRONMENT: str
    API_V1_PREFIX: str = "/v1"
    # Marketing website served from this process for these Host headers only (backend/app/marketing_site.py).
    # Off by default. First host is canonical; the others 301 to it. The API is never reachable on them.
    MARKETING_SITE_ENABLED: bool = False
    MARKETING_SITE_HOSTS: str = "nextgenintelligence.co.za,www.nextgenintelligence.co.za"
    MARKETING_SITE_ROOT: str = "/app/marketing_site/dist"
    MARKETING_SITE_RATE_LIMIT_PER_MINUTE: int = 240  # per client IP, marketing hosts only; 0 = off

    # ── Website contact form (backend/app/marketing/) ─────────────────────
    # POST https://nextgenintelligence.co.za/api/contact is forwarded by the marketing router to
    # /v1/marketing/contact. Off by default: returns 503 not_configured.
    MARKETING_CONTACT_ENABLED: bool = False
    MARKETING_CONTACT_ALLOWED_ORIGINS: str = "https://nextgenintelligence.co.za,https://www.nextgenintelligence.co.za"
    MARKETING_CONTACT_RATE_LIMIT: str = "5/minute;20/day"
    MARKETING_CONTACT_NOTIFY_TO: str = "info@nextgenintelligence.co.za"
    # Reply-To on the customer acknowledgement: Mia's mailbox, so replies join her threaded conversation history
    # (owner decision 2026-12-15). Founder notifications still go to MARKETING_CONTACT_NOTIFY_TO.
    MARKETING_ACK_REPLY_TO: str = "mia@nextgenintelligence.co.za"
    TURNSTILE_SECRET_KEY: str = ""  # optional Cloudflare Turnstile; when set, a valid token is required

    # Mia outbound mail (Migadu SMTP). Blank username/password = emails stay queued (pending), never lost.
    MIA_SMTP_HOST: str = "smtp.migadu.com"
    MIA_SMTP_PORT: int = 465
    MIA_SMTP_USERNAME: str = ""
    MIA_SMTP_PASSWORD: str = ""
    MIA_FROM_ADDRESS: str = "mia@nextgenintelligence.co.za"
    MIA_FROM_NAME: str = "Mia, NextGen Intelligence AI assistant"
    # Mia email management (admin_api/app/sales/mail). Off by default. MIA_EMAIL_ENABLED lets the worker run the
    # cycle; MIA_EMAIL_LIVE switches from the simulated mailbox/sender to real IMAP/SMTP (needs the owner's approval
    # and the mailbox password). Replies are drafts a person approves unless the category is listed in
    # MIA_AUTO_SEND_CATEGORIES (empty = nothing is sent without approval).
    MIA_EMAIL_ENABLED: bool = False
    MIA_EMAIL_LIVE: bool = False
    MIA_IMAP_HOST: str = "imap.migadu.com"
    MIA_IMAP_PORT: int = 993
    MIA_IMAP_USERNAME: str = ""
    MIA_IMAP_PASSWORD: str = ""
    MIA_AUTO_SEND_CATEGORIES: str = ""
    # Internal pilot: when set (comma-separated addresses and/or @domains), a LIVE sender delivers customer-facing mail
    # ONLY to these recipients; anything else is cancelled at send time. Founder notifications are unaffected.
    MIA_PILOT_RECIPIENTS: str = ""
    # LIVE e-mail campaigns (campaign_mail.py, 0058h): needs this AND MIA_EMAIL_LIVE, plus a super-admin authorisation
    # of each campaign's exact copy, plus the final pre-send check. Off until the owner approves a live campaign.
    MIA_CAMPAIGNS_LIVE: bool = False
    MIA_FOLLOW_UP_DAYS: int = 3
    MIA_DAILY_SUMMARY_HOUR: int = 7
    MIA_CONSULTATION_REP_ID: str = ""
    # Free-consultation length and the gap kept clear before and after it (admin_api/app/sales/consultations.py).
    # Working hours come from the rep's sales_rep_working_hours (default Mon-Fri 09:00-17:00 SAST).
    MIA_CONSULTATION_MINUTES: int = 30
    MIA_CONSULTATION_BUFFER_MINUTES: int = 15
    # Lead research (admin_api/app/sales/research). Simulated source unless MIA_RESEARCH_LIVE: then only URLs the
    # owner submits are fetched (robots.txt honoured, size/time bounded); no search API, no purchased lists.
    MIA_RESEARCH_LIVE: bool = False
    # Automated discovery (needs MIA_RESEARCH_LIVE too): candidates from OpenStreetMap data (ODbL), each verified on its
    # own website. Data from MIA_OSM_EXTRACT_PATH (built by scripts/mia_osm_extract.py from Geofabrik's free download)
    # or MIA_OVERPASS_URL (a server the owner runs or pays for; the public FOSSGIS servers are refused - their policy
    # excludes commercial use). Off until the owner approves; see docs/MIA_DISCOVERY_SOURCES.md.
    MIA_RESEARCH_DISCOVERY: bool = False
    MIA_OSM_EXTRACT_PATH: str = ""
    MIA_OVERPASS_URL: str = ""
    # Mia's model provider: "none" (rules only, default), "openai" (reuses OPENAI_API_KEY), "local" (an
    # OpenAI-compatible endpoint such as Ollama on the owner's Mac Mini; optional, never required - any failure
    # falls back to rules). Budget and rate limit live in mia_controls (dashboard).
    MIA_LLM_PROVIDER: str = "none"
    MIA_LLM_MODEL: str = "gpt-4o-mini"
    MIA_LLM_LOCAL_URL: str = ""
    MIA_LLM_LOCAL_MODEL: str = "llama3.1:8b"
    MIA_LLM_TIMEOUT_SECONDS: int = 12
    # Generative reply drafting (admin_api/app/sales/mail/compose_ai.py). Needs a provider AND an AI budget > 0 on the
    # dashboard. Model-written drafts are always held for a person's approval.
    MIA_LLM_DRAFTING: bool = False

    # ── NextGen internal AI sales assistant "Mia" (docs/SALES_ASSISTANT.md) ─
    # OFF by default: every /admin/sales-assistant route answers 404 until on.
    # Simulation only: there is no live telephony, calendar or messaging
    # adapter in the code base, and the DB refuses non-SIMULATION campaigns.
    SALES_ASSISTANT_ENABLED: bool = False
    # Key for the HMAC used to de-duplicate and suppress phone numbers / e-mails
    # without storing them in clear. Required (>= 32 chars) outside
    # development/test: the sales routes refuse to run without it there.
    SALES_LOOKUP_HMAC_KEY: str = ""
    # Identifier stored next to every hash made with the current key (sales_leads / sales_suppressions
    # .hmac_key_id), so a key rotation can find what still needs re-hashing. Change it WITH the key.
    SALES_LOOKUP_HMAC_KEY_ID: str = "v1"
    # During a rotation only: the previous key and its id. Look-ups (suppression, de-dupe) try both keys,
    # new hashes use the current key. Procedure: docs/SALES_ASSISTANT_COMPLIANCE.md section 7.
    SALES_LOOKUP_HMAC_KEY_PREVIOUS: str = ""
    SALES_LOOKUP_HMAC_KEY_PREVIOUS_ID: str = ""
    ALLOWED_ORIGINS: str = "https://nextgenintelligence.co.za,https://app.nextgenintelligence.co.za,https://staff.nextgenintelligence.co.za,https://admin.nextgenintelligence.co.za,http://localhost:3000,http://localhost:3001,http://localhost:5173,http://localhost:5174,http://localhost:5175"

    # ── Database ─────────────────────────────────────────────────────────
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/nextgen"
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 10

    # ── Redis ────────────────────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"
    # Shared across every Redis use in this process: rate limiting and
    # idempotency keys (both short-lived — borrowed and returned within a
    # single request) AND backend/app/realtime/sse.py's live-order pubsub,
    # which holds ONE connection for the entire duration of each connected
    # SSE client's session (can be hours — the Manager Dashboard opens this
    # stream app-wide, so ordinary open browser tabs alone consume slots
    # here, independent of any bug). The old value (20) was sized as if
    # every use were short-lived and never accounted for the long-lived SSE
    # case; see KNOWN_BUGS.md BUG-0110. Bumped to give a small restaurant's
    # worth of concurrent staff/manager sessions real headroom — this is a
    # judgement call, not a measured capacity figure; revisit with real
    # concurrent-SSE-session telemetry once available.
    REDIS_MAX_CONNECTIONS: int = 50
    # BlockingConnectionPool (see get_redis()) makes a caller WAIT up to this
    # many seconds for a connection to free up when the pool is momentarily
    # exhausted, instead of raising ConnectionError the instant the last
    # slot is taken. Most of this pool's uses (rate limiting, idempotency)
    # return their connection within milliseconds, so a short wait lets a
    # brief burst resolve itself instead of hard-failing an unrelated
    # request. Still eventually raises ConnectionError if the pool stays
    # exhausted longer than this.
    REDIS_POOL_BLOCKING_TIMEOUT_SECONDS: float = 3.0

    # ── JWT ───────────────────────────────────────────────────────────────
    JWT_SECRET_KEY: str = "CHANGE-ME-IN-PRODUCTION"
    # Separate signing secret for admin-plane (SUPER_ADMIN) tokens.
    # MUST differ from JWT_SECRET_KEY in production — a leak of the business
    # API secret must not allow forging admin tokens.
    JWT_ADMIN_SECRET_KEY: str = "CHANGE-ME-IN-PRODUCTION"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    # STAFF tokens expire faster: a deactivated till user must lose access
    # within minutes, not half an hour.
    STAFF_ACCESS_TOKEN_EXPIRE_MINUTES: int = 10
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    # ── Credential encryption (payment provider keys at rest) ────────────
    # Fernet key — generate with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Empty = credentials stored as-is (development only; production startup
    # validation requires this to be set).
    CREDENTIALS_ENCRYPTION_KEY: str = ""
    # Optional comma-separated list of PREVIOUSLY-used Fernet keys — decrypt
    # only, never used to encrypt new values. Set this to the old primary key
    # when rotating CREDENTIALS_ENCRYPTION_KEY so already-encrypted rows
    # (payment credentials, and — Wave 0A/Milestone C — per-business WhatsApp
    # tokens on whatsapp_connections) keep decrypting. See
    # backend/app/core/crypto.py module docstring for the rotation model.
    CREDENTIALS_ENCRYPTION_KEYS_OLD: str = ""

    # ── Meta / WhatsApp (Model 1: single WABA, platform token) ───────────
    META_API_BASE_URL: str = "https://graph.facebook.com"
    META_API_VERSION: str = "v22.0"
    META_VERIFY_TOKEN: str = "CHANGE-ME"
    META_APP_SECRET: str = "CHANGE-ME"
    WHATSAPP_DEFAULT_ACCESS_TOKEN: str = "CHANGE-ME"
    WHATSAPP_WEBHOOK_PATH: str = "/v1/webhook/meta"

    # ── Meta / WhatsApp Embedded Signup (Wave 0A / Milestone C /
    #    DECISION-0022: customer-owned WhatsApp, additive to Model 1 above) ──
    # Both OPTIONAL — when either is unset, GET /business/whatsapp/connection/config
    # reports {"available": false, ...} rather than crashing boot. Public
    # identifiers only (safe to send to the frontend to launch FB.login);
    # the actual secret exchanged for a token is META_APP_SECRET above,
    # which never leaves the backend.
    META_APP_ID: str = ""
    META_ES_CONFIG_ID: str = ""

    # ── SaaS billing provider selection ──────────────────────────────────
    # Which BillingProvider (backend/app/billing/provider_base.py) actively
    # handles NextGen's own subscription billing of tenants. Stripe remains
    # fully implemented and is the default; PayFast is implemented but
    # unverified against live credentials (see KNOWN_BUGS.md). Switching is
    # a config change, never a code change — see backend/app/billing/registry.py.
    BILLING_PROVIDER: str = "STRIPE"  # STRIPE | PAYFAST

    # Set false to defer NextGen's own SaaS subscription billing entirely
    # (e.g. while a chosen provider's real merchant credentials aren't
    # configured yet) without weakening any OTHER production secret check.
    # Only skips the BILLING_PROVIDER-specific secret requirement in
    # _validate_production_secrets() — every other guard (JWT, credentials
    # encryption, Meta/WhatsApp) still applies in full. The billing routes
    # themselves (checkout/portal/cancel) are unaffected by this flag and
    # will simply error if invoked without real provider credentials, which
    # is the correct, honest behaviour while billing is deliberately deferred.
    BILLING_ENABLED: bool = True

    # NextGen's OWN PayFast merchant account for SaaS billing — distinct
    # from Business.payment_api_key/etc., which are each *tenant's own*
    # PayFast credentials for their customers' payments.
    PAYFAST_BILLING_MERCHANT_ID: str = ""
    PAYFAST_BILLING_MERCHANT_KEY: str = ""
    PAYFAST_BILLING_PASSPHRASE: str = ""

    # ── Stripe (NextGen's own SaaS subscription billing of tenants —
    #    distinct from the customer-facing payment providers below, which
    #    are how a tenant's own customers pay the tenant) ─────────────────
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    # One Stripe recurring Price ID per self-service plan tier. ENTERPRISE
    # is deliberately excluded — per PRODUCT_ROADMAP.md's packaging section,
    # Enterprise is sales-assisted/custom-contract, never self-service Checkout.
    STRIPE_PRICE_ID_STARTER: str = ""
    STRIPE_PRICE_ID_GROWTH: str = ""
    # Where Stripe Checkout/Billing Portal send the owner back to afterward.
    BILLING_SUCCESS_URL: str = "https://app.nextgenintelligence.co.za/settings/billing?checkout=success"
    BILLING_CANCEL_URL: str = "https://app.nextgenintelligence.co.za/settings/billing?checkout=cancelled"
    BILLING_PORTAL_RETURN_URL: str = "https://app.nextgenintelligence.co.za/settings/billing"

    # ── LLM ──────────────────────────────────────────────────────────────
    OPENAI_API_KEY: str = ""
    LLM_DEFAULT_MODEL: str = "gpt-4o-mini"
    LLM_MAX_TOKENS: int = 500
    LLM_TEMPERATURE: float = 0.3

    # ── Supabase Storage (for assets) ────────────────────────────────────
    SUPABASE_URL: str = ""
    SUPABASE_SERVICE_KEY: str = ""
    SUPABASE_STORAGE_BUCKET: str = "nextgen-assets"

    # ── Payment providers ─────────────────────────────────────────────────
    # Public URL of this API — used by payment providers to POST webhooks back.
    # Must be the live, reachable API host. The old default here
    # (nextgen-api.onrender.com) went dead at some point and was never
    # updated — iKhoka/PayFast kept getting told to call back to a 503,
    # so a real customer payment succeeded on the provider's side but never
    # reached this backend to mark the order paid. Confirm this still
    # resolves (`curl <value>/health` should return 200) if it's ever
    # overridden via env var.
    BACKEND_PUBLIC_URL: str = "https://api.nextgenintelligence.co.za"
    # Where to redirect customers after a successful or cancelled payment.
    PAYMENT_RETURN_URL: str = "https://nextgenintelligence.co.za/payment/success"
    PAYMENT_CANCEL_URL: str = "https://nextgenintelligence.co.za/payment/cancelled"

    # ── Web Push (VAPID) ──────────────────────────────────────────────────
    # Generate keys once with:
    #   python -c "from py_vapid import Vapid; import base64; v=Vapid(); v.generate_keys();
    #     print('VAPID_PRIVATE_KEY=' + base64.b64encode(v.private_pem()).decode());
    #     print('VAPID_PUBLIC_KEY=' + v.public_key.serialize().decode())"
    # Store VAPID_PRIVATE_KEY as the base64-encoded PEM string.
    # Store VAPID_PUBLIC_KEY as the raw base64url string (sent to browsers as applicationServerKey).
    VAPID_PRIVATE_KEY: str = ""
    VAPID_PUBLIC_KEY: str = ""
    VAPID_CONTACT_EMAIL: str = "mailto:admin@nextgenintelligence.co.za"

    # ── Rate Limiting ────────────────────────────────────────────────────
    RATE_LIMIT_ENABLED: bool = True
    LOGIN_RATE_LIMIT_PER_MINUTE: int = 5
    PIN_RATE_LIMIT_PER_MINUTE: int = 10
    REFRESH_RATE_LIMIT_PER_MINUTE: int = 30
    ACCOUNT_LOCKOUT_ATTEMPTS: int = 5
    ACCOUNT_LOCKOUT_MINUTES: int = 30
    CUSTOMER_MESSAGE_RATE_PER_MINUTE: int = 10
    # WhatsApp Embedded Signup connect flow (Wave 0A / Milestone C) — each
    # call burns a ~30s-TTL Meta authorization code and hits several Graph
    # endpoints, so this is deliberately low, matching LOGIN's sensitivity.
    WHATSAPP_CONNECT_RATE_LIMIT_PER_MINUTE: int = 5
    WHATSAPP_TEST_MESSAGE_RATE_LIMIT_PER_MINUTE: int = 5

    # ── WhatsApp Embedded Signup connect-flow anti-CSRF state (gate hardening
    #    pass, 2026-09-22 — see backend/app/whatsapp/connect_state.py) ──────
    # How long a POST /start-minted state token remains valid/single-use in
    # Redis before POST /exchange must be called with it. 10 minutes is
    # generous for a user completing Meta's own Embedded Signup popup
    # (Business verification selection, WABA/number picking, permissions
    # screen) without leaving the window open so long a stale tab could
    # replay it long after the attempt was abandoned.
    WHATSAPP_CONNECT_STATE_TTL_SECONDS: int = 600

    # ── Commercial / sales-onboarding (Wave 0A) ───────────────────────────
    # Trial policy. `trial_ends_at` is computed at trial-start time from
    # TRIAL_DEFAULT_DAYS and never recomputed on read — see
    # backend/app/billing/account_status.py.
    TRIAL_DEFAULT_DAYS: int = 14
    # Cap on an ONBOARDER's own cumulative trial extensions for a single
    # business (Business.trial_extension_days_total). SUPER_ADMIN is
    # unlimited. See POST /admin/businesses/{id}/trial/extend.
    ONBOARDER_MAX_TRIAL_EXTENSION_DAYS: int = 14
    # Days after trial_ends_at before the hourly suspension cron auto-
    # suspends an expired, unconverted trial (suspended_reason=TRIAL_EXPIRED).
    TRIAL_EXPIRY_GRACE_DAYS: int = 3

    # NextGen's own VAT registration — governs whether a commercial invoice
    # is titled "INVOICE" (not registered) or "TAX INVOICE" (registered,
    # with a VAT number and VAT line). Distinct from Business.vat_registered/
    # vat_number, which describe each TENANT's own VAT status for their
    # customer-facing receipts.
    NEXTGEN_VAT_REGISTERED: bool = False
    NEXTGEN_VAT_NUMBER: str = ""
    NEXTGEN_VAT_RATE_BPS: int = 1500

    # NextGen's own supplier/banking details for commercial (EFT/cash)
    # invoices issued to restaurant clients — printed ONLY inside an issued
    # invoice PDF, never in any settings/config API response or log line.
    # Issuing a commercial invoice is refused (409 INVOICING_NOT_CONFIGURED)
    # while NEXTGEN_LEGAL_NAME or any NEXTGEN_BANK_* value below is unset.
    NEXTGEN_LEGAL_NAME: str = ""
    NEXTGEN_TRADING_NAME: str = ""
    NEXTGEN_REGISTRATION_NUMBER: str = ""
    NEXTGEN_ADDRESS: str = ""
    NEXTGEN_CONTACT_EMAIL: str = ""
    NEXTGEN_CONTACT_PHONE: str = ""
    NEXTGEN_BANK_NAME: str = ""
    NEXTGEN_BANK_ACCOUNT_NAME: str = ""
    NEXTGEN_BANK_ACCOUNT_NUMBER: str = ""
    NEXTGEN_BANK_BRANCH_CODE: str = ""
    NEXTGEN_BANK_ACCOUNT_TYPE: str = ""
    NEXTGEN_INVOICE_PAYMENT_TERMS_DAYS: int = 7

    # ── Readiness ────────────────────────────────────────────────────────
    # GET /ready reports the ARQ worker's heartbeat as "stale" whenever it's
    # missing/expired. Whether that alone should flip the whole endpoint to
    # 503 is configurable: a deployment that truly has no worker process
    # (e.g. a POS-only install with WhatsApp processing intentionally not
    # running) can set this false. Default true — the worker is required by
    # every deployment today.
    READY_REQUIRES_WORKER: bool = True

    # ── Digital receipts (Commercial V1 gate, 2026-09-22) ─────────────────
    # See backend/app/receipts/whatsapp_receipt.py::send_digital_receipt()
    # and backend/app/api/v1/routes_receipt_public.py.
    #
    # RECEIPT_WHATSAPP_TEMPLATE_NAME/_LANGUAGE are PLATFORM DEFAULTS, used
    # unless Business.whatsapp_receipt_template_name/_language overrides
    # them. "nextgen_receipt_ready" is a PLACEHOLDER name — it must be
    # replaced with a template name that is ACTUALLY approved by Meta for
    # whichever WABA is actually sending (the platform WABA, or a specific
    # business's own customer-owned connection) before any real send using
    # it can succeed. Configure per business via the two Business columns
    # above when a tenant's own WABA needs a differently-named/localised one.
    RECEIPT_WHATSAPP_TEMPLATE_NAME: str = "nextgen_receipt_ready"
    RECEIPT_WHATSAPP_TEMPLATE_LANGUAGE: str = "en_US"
    # POS Pay-by-Link (migration 0055) — same PLACEHOLDER-name caveat as
    # RECEIPT_WHATSAPP_TEMPLATE_NAME above applies here: whether this
    # template is actually Meta-approved for any given WABA is unverified.
    # Per-business override: Business.whatsapp_payment_link_template_name/_language.
    POS_PAYMENT_LINK_TEMPLATE_NAME: str = "nextgen_pos_payment_request"
    POS_PAYMENT_LINK_TEMPLATE_LANGUAGE: str = "en_US"
    # Per-IP rate limit on the public, unauthenticated GET /v1/r/{token}
    # receipt page (backend/app/core/ratelimit.py). Generous enough for a
    # real customer refreshing the page a few times; the primary defence
    # against token-guessing is the token's own ~256 bits of entropy (see
    # backend/app/receipts/token.py) — this is defence in depth, not the
    # only protection.
    RECEIPT_PUBLIC_RATE_LIMIT_PER_MINUTE: int = 30

    # ── Delivery marketplace integrations (Uber Eats live API) ────────────
    # Platform-wide app credentials (Uber issues ONE client_id/secret per
    # NextGen app registration, not per restaurant) — distinct from each
    # tenant's own DeliveryConnection.provisioning_token_encrypted, which is
    # a per-merchant authorization_code-grant token wiped after activation.
    UBER_EATS_CLIENT_ID: str = ""
    UBER_EATS_CLIENT_SECRET: str = ""
    # Sandbox hosts, confirmed from Uber's docs: test-api.uber.com /
    # sandbox-auth.uber.com. BUG-0094 (KNOWN_BUGS.md): UBER_EATS_ENVIRONMENT
    # is NOT actually wired to these defaults — grep-confirmed it is read by
    # nothing anywhere in this codebase. A staging/sandbox deployment MUST
    # set these two URLs explicitly; leaving only UBER_EATS_ENVIRONMENT set
    # to "sandbox" silently keeps talking to PRODUCTION Uber.
    UBER_EATS_API_BASE_URL: str = "https://api.uber.com"
    UBER_EATS_AUTH_BASE_URL: str = "https://auth.uber.com"
    # production | sandbox. NOT itself read by the webhook's environment
    # gate (BUG-0094) — the REAL gate is `_find_misconfiguration()` in
    # order_service.py, which compares the inbound webhook's own reported
    # `X-Environment` header against `DeliveryConnection.environment` (a
    # per-connection DB value, not this global setting) and — also per
    # BUG-0094 — currently passes when that header is absent rather than
    # failing closed. That specific change was evaluated and NOT made in
    # the 2026-09-23 remediation pass: Uber's own docs do not confirm this
    # header is reliably sent on every delivery, so flipping it to fail-
    # closed risks silently denying every genuine production order instead
    # of closing a narrow gap — a materially worse outcome. Revisit only
    # once the header's real-world presence is confirmed against live
    # traffic or Uber's own webhook reference.
    UBER_EATS_ENVIRONMENT: str = "production"
    # Platform-wide kill switch, independent of any tenant's own
    # uber_eats_enabled entitlement — lets ops pull the plug on ALL Uber
    # Eats webhook processing (e.g. during an incident) without a DB change.
    #
    # DEFAULTS TO FALSE, deliberately (changed 2026-09-24, BUG-0109).
    # It previously defaulted to True, which made the 0051 release candidate
    # refuse to boot in production: _validate_production_secrets() requires
    # UBER_EATS_CLIENT_SECRET/CLIENT_ID whenever this is on, and NextGen has
    # no Uber credentials because Uber has not approved us as a partner yet
    # (docs/UBER_EATS_INTEGRATION_2026-10.md §3). A feature that cannot
    # legally operate until a third party approves it must not be on by
    # default, and a deployment must not depend on someone remembering to
    # set an opt-out — the same reasoning applied to SQL_ECHO_ENABLED above.
    # Turn this on explicitly, per environment, once Uber access exists.
    UBER_EATS_WEBHOOK_ENABLED: bool = False
    # Per-IP rate limit on POST /v1/webhook/delivery/{provider} — fixed
    # scope regardless of {provider} value, see BUG-0077 and
    # routes_delivery_webhook.py's module docstring. Generous relative to
    # the auth-endpoint limits above since this is provider-server traffic,
    # not end-user traffic, but still bounded.
    DELIVERY_WEBHOOK_RATE_LIMIT_PER_MINUTE: int = 120

    # How long staff have to accept/deny a delivery order before the
    # watchdog cron auto-denies it. Deliberately UNDER Uber's real 11.5-
    # minute (690s) deadline, so our own denial (with a clear reason code
    # and audit trail) always wins the race against Uber's silent
    # auto-cancel — see backend/app/worker.py::delivery_accept_deadline_watchdog.
    DELIVERY_ACCEPT_DEADLINE_SECONDS: int = 600
    # Extra buffer the watchdog waits past accept_deadline_at before acting,
    # so a delivery order that's genuinely mid-processing (worker briefly
    # slow, not stuck) isn't denied on the very first cron tick after its
    # deadline technically passed.
    DELIVERY_DEADLINE_GRACE_SECONDS: int = 90

    # Retention (design doc §3 — the first table on this platform with a
    # defined retention policy): delivery_webhook_events.raw_payload_json is
    # redacted (cleared, payload_redacted_at stamped) after this many days,
    # and the row itself is deleted after the second, longer window. No
    # cron wiring these values into an actual sweep job exists in this
    # change — see TODO.md.
    DELIVERY_WEBHOOK_EVENT_REDACT_AFTER_DAYS: int = 30
    DELIVERY_WEBHOOK_EVENT_DELETE_AFTER_DAYS: int = 400

    @field_validator("ENVIRONMENT")
    @classmethod
    def _check_environment(cls, value: str) -> str:
        return _validate_environment_value(value)


@lru_cache
def get_settings() -> Settings:
    return Settings()
