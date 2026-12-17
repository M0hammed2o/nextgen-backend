# Seed / QA fixture credentials (security checklist A4)

The seed and QA scripts no longer carry default passwords or PINs. The previous defaults were published in this repository and must be treated as compromised: do not reuse them anywhere.

Each script reads its credentials from the environment via `scripts/_seed_safety.py::required_fixture_credential`. A variable that is missing or shorter than its minimum makes the script exit with code 2 and name the variable (never the value). Scripts print "password set from $VAR" and never echo a credential. Importing a script has no side effects; the check runs when `seed()` starts, after the local-database guard.

| Script | Variables (minimum length) |
|---|---|
| `scripts/seed.py` | `NEXTGEN_SEED_DEMO_SUPER_ADMIN_PASSWORD` (16), `NEXTGEN_SEED_DEMO_OWNER_PASSWORD` (12), `NEXTGEN_SEED_DEMO_MANAGER_PASSWORD` (12), `NEXTGEN_SEED_DEMO_CASHIER_PIN` (4) |
| `scripts/seed_whatsapp_only_qa.py` | `NEXTGEN_SEED_WHATSAPP_ONLY_QA_SUPER_ADMIN_PASSWORD` (16), `..._WA_OWNER_PASSWORD` (12), `..._WA_MANAGER_PASSWORD` (12), `..._POS_OWNER_PASSWORD` (12), `..._WA_STAFF_PIN` (4), `..._POS_STAFF_PIN` (4) |
| `scripts/seed_split_payments_e2e.py` | `NEXTGEN_SEED_SPLIT_PAYMENTS_E2E_OWNER_PASSWORD` (12), `..._MANAGER_PASSWORD` (12), `..._CASHIER_PIN` (4) |
| `scripts/seed_split_payments_e2e_tenant_b.py` | `NEXTGEN_SEED_SPLIT_PAYMENTS_E2E_TENANT_B_OWNER_PASSWORD` (12), `..._TENANT_B_CASHIER_PIN` (4) |

Pick your own values and set them before running a script (and before any Playwright suite that logs in as these accounts, which must read the same values from its own environment). Example (bash):

    export NEXTGEN_SEED_DEMO_SUPER_ADMIN_PASSWORD="$(openssl rand -base64 24)"

Wrappers that call these scripts (for example `start-nextgen-testing.ps1`) must export the variables first.
