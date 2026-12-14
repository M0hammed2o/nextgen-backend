# Test network policy (BUG-0284)

**Rule: an automated test must never be able to reach an external service** (OpenAI, Meta/WhatsApp Graph API, payment
providers, Supabase, Uber, Xero, any production host). The policy is enforced by code that is on for every pytest run
of this repo, not by convention.

## What is enforced

Implementation: `tests/_netguard.py` (a pytest plugin). Tests of the guard: `tests/test_netguard_policy.py`.

1. **Default-deny network, before DNS.** Refused at the socket layer: `socket.getaddrinfo`, `gethostbyname*`,
   `gethostbyaddr`, `socket.socket.connect/connect_ex/sendto`, `socket.create_connection`, the asyncio loop's
   `getaddrinfo` / `create_connection` / `sock_connect` (selector and Windows proactor, including ConnectEx) and
   `pycares.Channel` (the c-ares resolver aiodns/aiohttp can use, which would otherwise send DNS queries without
   touching `getaddrinfo`). httpx, httpcore/anyio, aiohttp, requests/urllib3, urllib/http.client, asyncpg and
   redis all go through these (each is exercised in `test_netguard_policy.py`). In-process transports (httpx
   `MockTransport`, `ASGITransport`) never open a socket and keep working.
2. **A blocked attempt fails the test, even if the app swallows it.** Each attempt raises `NetworkBlockedError`
   (an `OSError`) at the call, is recorded (host, port, call kind, test id, application call site), and the autouse
   fixture `_netguard_teardown_check` fails the test at teardown listing every attempt. Attempts outside any test
   (import/collection/background thread) fail the session at the end (`pytest_sessionfinish`). `NETGUARD_LOG=<file>`
   additionally appends one line per attempt.
3. **No real credentials in the session.** At import, before any `Settings` object exists, `ENVIRONMENT=test` and
   test/blank values for every provider credential (OpenAI, Meta app secret, WhatsApp token, Stripe, PayFast, Yoco,
   iKhoka, Supabase service key, Xero, Uber Eats prod and sandbox, VAPID, credential-encryption keys, JWT secrets)
   are forced in `os.environ` (environment variables outrank `.env.backend`/`.env.admin` in pydantic-settings), so a
   developer's shell or env file cannot supply them. In addition the session **refuses to start** (exit code 4) if
   the original environment, or any `.env*` file in the working directory or repo root, holds a value that looks real:
   OpenAI-style `sk-...` (32+ chars), Meta `EAA...` tokens, `sb_secret_...`, `sbp_...`, a JWT whose payload says
   `service_role`, Stripe `sk_/rk_ live/test` keys and `whsec_...`, any non-placeholder value in a provider-named
   variable, or a `DATABASE_URL`/`REDIS_URL`/`TEST_*_URL` pointing at a non-loopback host. The message names the
   variable or file, never the value.
4. **Live-model tests need two switches** (below).

## Allow-list

* Always allowed: `127.0.0.0/8`, `::1` (including `::ffff:127.x`), `localhost`, `*.localhost`, Unix-socket paths.
* Anything else only through `TEST_NETWORK_ALLOW`, a comma-separated list of `host`, `host:port` or `[v6]:port`
  (e.g. `TEST_NETWORK_ALLOW=db.ci.internal:5432,10.0.0.7`). A name that is allow-listed has the addresses it resolves
  to allowed for the connect that follows.
* Nothing is allowed implicitly: a non-loopback host in `TEST_DATABASE_URL`, `TEST_REDIS_URL`, `REDIS_URL` or
  `DATABASE_URL` is **not** added to the allow-list (and fails the session start unless it is in `TEST_NETWORK_ALLOW`).

## Wiring (why a subset run cannot bypass it)

* `pytest.ini`: `addopts = -p tests._netguard` and `pythonpath = .`.
* Repo-root `conftest.py`: `pytest_plugins = ["tests._netguard"]` (loaded for any selection under the repo, from any
  working directory).
* `tests/conftest.py`: imports `tests._netguard` (installs the patches) and registers the plugin if `-p no:` removed it.
* `pytest_sessionstart` aborts if the socket layer is not patched.
* Not covered: `--noconftest` combined with `-p no:tests._netguard`, a run that ignores this repo's `pytest.ini`
  (`-c other.ini`), or a test that deliberately un-patches the socket module. CI asserts the guard banner
  (`netguard: 0 external network attempt(s)`) so a silently disabled guard fails the job.

## How to write tests under the policy

* Mock the outside world at the app's seam: `backend.app.bot.whatsapp_sender.*`, `backend.app.llm.provider.get_llm_provider`,
  payment providers via `backend/app/payments/mock_provider.py` (test-only), `httpx.MockTransport`.
* **LLM:** `tests/conftest.py` installs an autouse `OfflineLLMProvider` for every test; any bot message that falls
  through to the LLM gets a deterministic connection-style failure (the same fallback the pipeline took when the real
  client could not connect) with no network attempt. A test that needs a specific reply patches `get_llm_provider`
  (the patch wins).
* Patch a module-level sender **once, outside** `asyncio.gather`. Entering `patch()` inside each concurrent coroutine
  restores stubs out of order and can leave a stub (or the real function) in place for later tests. See
  `tests/integration/test_whatsapp_pipeline_concurrency.py`.
* A guard regression test that provokes a block on purpose calls `tests._netguard.pop_attempts()` after asserting;
  ordinary tests must never call it.

## Live-LLM opt-in

Marker `live_llm`. Such tests are **skipped by default**. They run only when BOTH are given:

```
NEXTGEN_ALLOW_LIVE_LLM=1 OPENAI_API_KEY=<key> python -m pytest -m live_llm tests/<file> -p no:cacheprovider
```

Either switch alone leaves them skipped (and the flag alone also blanks `OPENAI_API_KEY`). Under the opt-in the guard
allows only `api.openai.com`, only while a `live_llm`-marked test is running, and the credential check tolerates
`OPENAI_API_KEY` only (every other provider credential is still refused). The offline LLM stub is not installed for
those tests. No test in the repo is marked `live_llm` today.

## Real-DB tier

`tests/integration` (excluded from default collection by `norecursedirs`) needs `TEST_DATABASE_URL` and
`TEST_REDIS_URL` pointing at loopback services (`docker-compose.test.yml`). `test_wa_hardening_realdb.py` used to
require Redis DB index 4; it now accepts any explicit, non-zero DB index on a loopback host (it only deletes
`botrl:*` keys), so a dedicated per-run index works.

## CI

`.github/workflows/replay-suite.yml`: the test job passes no real secrets (no `secrets.*` anywhere; the former
placeholder `OPENAI_API_KEY: "ci-key"` was removed); the postgres/redis services are on `localhost`; a dedicated step
runs `tests/test_netguard_policy.py` and asserts the guard banner; any external attempt fails the job through the
teardown/session-finish failures above.

## Incident record: BUG-0284 (2026-12-07 / 2026-12-08)

See the incident section at the end of this file (appended by the investigation, evidence as of 2026-12-08).

### What was attempted, from which code path (evidence: reviewers' socket-guard logs, `phase4/gatefinal3` and
`phase4/hybridgate` `netguard_blocked.log`, 17 lines each, identical; and this branch's own guarded runs)

| Host | Attempts per full real-DB run | Test (all in `tests/integration`) | Code path |
|---|---|---|---|
| `api.openai.com:443` | 15 | `test_acceptance_scenarios::test_11_incorrect_or_unavailable_item` (3), `test_bug_0159::test_requirement_9_full_order_flow_half_chicken_chips_buddy` (6), `test_bug_0172::test_full_checkout_after_partial_allocation_persists_correct_order_items` (6) | bot pipeline `_handle_with_llm` -> `get_llm_provider()` -> `OpenAIProvider.complete_with_history` -> `AsyncOpenAI`. The OpenAI client retries a failed connection twice, so 3 lookups = 1 LLM call (5 LLM calls in total). The pipeline's `LLM_CALL_FAILED` fallback swallowed the error, so the tests passed. |
| `graph.facebook.com:443` | 2 | `test_digital_receipts_realdb::TestCashOnCollectionTrigger::test_receipt_sent_exactly_once_on_genuine_collected_transition` and `::test_not_triggered_for_a_paid_order_transitioning_to_collected` (1 each) | `update_order_status` customer notification path, which these tests did not patch (they only patched `send_template_message`). |

Plus, once, a reviewer's own concurrent test let the real `send_text_message` run (overlapping `patch()` inside
`asyncio.gather`): one POST reached Meta with the placeholder token and a fake `phone_number_id`; Meta rejected it
(error 190). Unit and replay suites made no attempts.

Credentials used: none that were real, on the evidence available. `OPENAI_API_KEY` defaults to the empty string
(`backend/app/core/config.py`), the Meta token in tests is the placeholder `test-token` (`tests/conftest.py`
`setdefault`), and the shell environment of the session that investigated this had none of the provider variable
names set (names only checked: openai, whatsapp, meta, stripe, payfast, yoco, supabase, uber, xero, ikhoka,
anthropic, jwt, credentials, database_url, redis_url, environment: no match).

### Could a test run have loaded real credentials?

How settings load: `Settings` (`backend/app/core/config.py`) has `env_file=".env.backend"` and `AdminSettings`
(`admin_api/app/core/config.py`) `env_file=".env.admin"`, both **relative to the process working directory**, and
real environment variables outrank the file. The only other `os.environ` read in application code is
`RENDER_GIT_COMMIT`. The integration tier takes its database from `TEST_DATABASE_URL`, never from `DATABASE_URL`.

Env files that exist (existence and git status only; contents were NOT opened or printed). All four are git-ignored
and untracked:

* `C:/Users/junsm/Downloads/v9/nextgen-backend-v7/nextgen-backend-model1/.env` (0 bytes)
* `C:/Users/junsm/Downloads/v9/nextgen-backend-v7/nextgen-backend-model1/.env.backend` (4024 bytes, last modified 2026-07-24)
* `C:/Users/junsm/Downloads/v9/nextgen-backend-v7/nextgen-backend-model1/.env.admin` (1791 bytes, last modified 2026-07-24)
* `C:/Users/junsm/Downloads/v9/nextgen-backend-v7/nextgen-backend-model1/.env.local` (159 bytes, last modified 2026-10-21)
* `C:/Users/junsm/Downloads/v9/nextgen-backend-v7/backend-marketplace-wt/.env.uber-sandbox` and
  `.env.uber-sandbox-stores` (git-ignored, untracked; not read by either settings class, whose `env_file` names are
  `.env.backend` / `.env.admin`)

No other worktree under `C:/Users/junsm/Downloads/v9/nextgen-backend-v7/` (the other 91 directories checked) has any `.env*` file other than
the committed `*.example` templates.

Conclusion: a test run **from any worktree** could not have loaded `.env.backend`/`.env.admin` (they are not there),
so it used the placeholder/blank defaults. A run with the **main checkout `nextgen-backend-model1` as the working
directory** would have loaded `.env.backend` (and `.env.admin` for admin tests), and whether its values are real is
**Unknown** (not opened, by instruction). Which directory each past run used is not recorded locally except for the
reviewers' scratchpad logs, which name worktree paths. **Owner action:** check whether `.env.backend` holds live
provider keys; if it does, treat any test run started from `nextgen-backend-model1` (before this guard) as having
possibly sent them: the OpenAI path sends `Authorization: Bearer <OPENAI_API_KEY>` to `api.openai.com`, the Meta path
sends the platform token to `graph.facebook.com`. After this change such a run aborts at session start if a real-looking
value is present in the environment or an `.env*` file, and blanks the provider variables regardless.

### Remains Unknown (what would settle it)

* Whether packets actually left the machine in the unguarded runs (DNS or TCP): the guard logs show the application
  *attempted*; unguarded runs have no network capture. Settled by: nothing retroactive; the firewall/DNS logs of the
  machine for the run times, if kept.
* Whether OpenAI bills or counts rejected unauthenticated requests: an empty key should be rejected with 401 before any
  usage is recorded, but this is unconfirmed. Settle by: the OpenAI usage dashboard and API-key/request logs for
  the dates of any full real-DB run before 2026-12-08 (the Phase 3/4 gates of 2026-12-07 at least) (any request with no matching key, or any spike).
* Whether the Meta request was counted against the app: settle by the Meta app's API call logs / "Graph API request
  log" for the dates above, filtering on the placeholder token error 190 and on a `phone_number_id` that is not yours.
* Whether `.env.backend` / `.env.admin` hold live values and were ever the working directory of a test run (above).
* Whether other developer machines or CI ran the offending tests: CI never ran `tests/integration` (excluded by
  `norecursedirs`, no `TEST_DATABASE_URL`), and its `OPENAI_API_KEY: "ci-key"` placeholder has been removed.
