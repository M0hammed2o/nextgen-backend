# Contact form and Mia email: configuration, activation and recovery

These steps use the existing Render services only: the API (`nextgen-backend`) and the worker (`nextgen-worker`). No new service is needed.

## 1. Environment variables

Set these on **both** services. The API stores enquiries; the worker sends the emails. Render → service → **Environment** → Add environment variable.

| Name | Value | Secret? | API | Worker |
|---|---|---|---|---|
| `MARKETING_CONTACT_ENABLED` | `false` until activation, then `true` | no | ✔ | ✔ |
| `MARKETING_CONTACT_NOTIFY_TO` | `info@nextgenintelligence.co.za` | no | ✔ | ✔ |
| `MIA_SMTP_HOST` | `smtp.migadu.com` | no | – | ✔ |
| `MIA_SMTP_PORT` | `465` | no | – | ✔ |
| `MIA_SMTP_USERNAME` | `mia@nextgenintelligence.co.za` | no | – | ✔ |
| `MIA_SMTP_PASSWORD` | the mailbox password | **yes** | – | ✔ |
| `MIA_FROM_ADDRESS` | `mia@nextgenintelligence.co.za` | no | – | ✔ |
| `MIA_FROM_NAME` | `Mia, NextGen Intelligence AI assistant` | no | – | ✔ |

The code defaults already match every non-secret value above except the two `MARKETING_CONTACT_*` switches. Setting the others explicitly is optional, but it documents the configuration.

**Setting the password safely:**

1. In Migadu, open the `mia@` mailbox and set or reset its password. Use the generator, and don't reuse a password.
2. Paste it **directly** into Render's Environment page on the **worker** as `MIA_SMTP_PASSWORD`. Never put it in chat, email, a ticket, GitHub or a `.env` file that is committed.
3. Save. Render redeploys the worker.

## 2. Test real SMTP delivery (internal only) before activation

In Render → `nextgen-worker` → **Shell**:

```bash
python tools/send_test_email.py info@nextgenintelligence.co.za
```

The tool refuses any address outside `@nextgenintelligence.co.za`. Expect `sent to …`. In the received email, check that the headers show `spf=pass`, `dkim=pass` and `dmarc=pass` for `mia@nextgenintelligence.co.za`.

## 3. Activation order (after owner approval)

1. Merge PR #13 with `MARKETING_CONTACT_ENABLED=false`. The deploy runs migration `0058a`. Check `/health`, `/ready` and a POS login.
2. Owner approves Privacy 2.1. Publish it, run `npm run build:backend`, sync with `python tools/sync_marketing_site.py <dist>`, then commit and deploy.
3. Run the SMTP test (§2).
4. Set `MARKETING_CONTACT_ENABLED=true` on the API and the worker.
5. Submit one enquiry from the live site using an internal address. Check:
   - the notification reaches `info@`;
   - the acknowledgement reaches the internal address;
   - the row shows `sent`/`sent` (query below).

## 4. Monitoring and recovery of failed emails

Rows with `ack_status`/`notify_status = 'pending'` are retried automatically. The backoff is 1, 2, 4 … minutes, capped at 6 hours, for up to 8 attempts. After that, the status becomes `failed`.

Run these in the Supabase SQL editor. They use no personal data in `WHERE` clauses.

```sql
-- Overview
SELECT ack_status, notify_status, count(*) FROM marketing_enquiries GROUP BY 1, 2;

-- Stuck or failed rows, with the last error (an exception class, no personal data)
SELECT id, created_at, ack_status, notify_status, email_attempts, next_email_attempt_at, last_email_error
FROM marketing_enquiries
WHERE ack_status <> 'sent' OR notify_status <> 'sent'
ORDER BY created_at DESC;

-- Recover: fix the cause first (password, mailbox, Migadu outage), then re-queue failed rows.
-- Only 'failed' rows change, so a sent email is never re-sent.
UPDATE marketing_enquiries
SET ack_status    = CASE WHEN ack_status    = 'failed' THEN 'pending' ELSE ack_status END,
    notify_status = CASE WHEN notify_status = 'failed' THEN 'pending' ELSE notify_status END,
    email_attempts = 0, next_email_attempt_at = now(), last_email_error = ''
WHERE ack_status = 'failed' OR notify_status = 'failed';

-- Audit trail for one enquiry
SELECT event, detail, created_at FROM marketing_enquiry_events WHERE enquiry_id = '<id>' ORDER BY created_at;
```

To stop all sending immediately, set `MARKETING_CONTACT_ENABLED=false` on the worker. Rows stay `pending` and nothing is lost. The same switch on the API makes the form show "temporarily unavailable" with the phone and email details.

## 5. Data isolation

- **No tenant access:** the tables have no `business_id`, and no business-plane code reads them (`tests/test_marketing_data_isolation_unit.py`).
- **Database lockdown:** migration `0058a` enables row-level security with no policies, which denies every non-owner role. It also revokes the `anon` and `authenticated` grants (the Supabase REST roles). A real-database test proves this using Supabase-style default privileges.
- **Platform-wide finding, not caused by this change:** in that same emulation, an existing table (`business_menu_images`) **is** readable by `anon`. Whether the live Supabase project exposes the existing tables depends on its Data API settings, which are unverified. See `KNOWN_BUGS` (Supabase Data API exposure).
