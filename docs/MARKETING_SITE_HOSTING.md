# Marketing website served by the existing backend (no new Render service)

Owner request 2026-12-13: host nextgenintelligence.co.za on the existing Render backend instead of a new service.
Branch `feat/marketing-site-host`. **Not deployed. Off by default.**

## How it works

- `backend/app/marketing_site.py` is the outermost ASGI middleware, added only when `MARKETING_SITE_ENABLED=true`.
- Requests whose `Host` is `nextgenintelligence.co.za` or `www.nextgenintelligence.co.za` are answered from an in-memory copy of `marketing_site/dist`, a production build of the `nextgen-website` repo:
  - `www` returns a 301 to the apex.
  - Clean URLs work (`/about` serves `about.html`). Query strings are kept, which the payment return URLs need.
  - The legacy 301s and security headers come from `dist/hosting.json`, generated from the same source as the website's `render.yaml` and `_headers`.
  - `/assets/*` is cached as immutable, and HTML is gzipped when the client accepts it.
  - Unknown paths get the real 404 page.
  - **The API is not reachable on these hostnames**: `/v1/*`, `/health` and `/docs` return the site's 404, and POST returns 405.
- Every other `Host` passes through untouched: `api.nextgenintelligence.co.za`, `nextgen-backend-l2zx.onrender.com` and Render health checks. API traffic pays one header comparison and nothing else.
- If the build is missing or invalid (no `hosting.json`, or no Content-Security-Policy), the middleware logs an error and passes everything through. The API keeps working.

## Isolation and limits

- HSTS on the marketing host is forced to `max-age=63072000`, the value production sends today. It has no `includeSubDomains`, so it cannot change HTTPS policy for any other subdomain.
- Each client IP is limited to 240 requests per minute on the marketing hosts only (`MARKETING_SITE_RATE_LIMIT_PER_MINUTE`, 0 turns it off). Over the limit, requests get 429 with `Retry-After: 60`. API hosts are never limited here.
- The site never touches the database, Redis, Supabase, the workers or payments.

## Updating the website

```bash
# website repo
npm ci && npm run build:production        # refuses to build if any legal policy is a draft
# backend repo
python tools/sync_marketing_site.py <website>/dist   # refuses staging/noindex/withheld builds or a missing Business Hub tag
python -m pytest tests/test_marketing_site.py -q
git add marketing_site/dist && git commit ...         # then a normal backend deploy
```

Every website update is a backend deploy. That deploy restarts the API and runs `alembic upgrade head`.

## Cutover (each step needs owner approval)

1. In the Render dashboard, check the backend service's instance type, the commit it currently runs, and its custom-domain allowance. If the instance is on the free tier it sleeps when idle, and this plan is not suitable.
2. Merge the branch to backend `main`. This deploys to production with the flag **off**, so behaviour is unchanged. Verify with `/health` and a POS smoke test.
3. Set the env var `MARKETING_SITE_ENABLED=true` (this redeploys). Nothing changes yet, because no traffic arrives with these Host headers.
4. Add the custom domains `nextgenintelligence.co.za` and `www.nextgenintelligence.co.za` to the **backend** service. Test before DNS (likely works; unverified):
   `curl -sk --resolve nextgenintelligence.co.za:443:216.24.57.1 https://nextgenintelligence.co.za/privacy`
5. Change DNS in Vercel DNS (apex and www only):
   - apex: A `64.29.17.1` → `216.24.57.1`
   - www: A `216.198.79.1` → CNAME `nextgen-backend-l2zx.onrender.com`

   Leave `app.`, `api.`, MX, SPF, DKIM and DMARC untouched.
6. Verify with `node scripts/check-hosted.mjs https://nextgenintelligence.co.za --production` in the website repo.
7. Leave the Vercel project in place until the new site has been verified for some days.

**Rollback:** restore the two DNS records above, which sends traffic back to Vercel. Setting `MARKETING_SITE_ENABLED=false` removes the site from the backend.

## Load

- Memory: about 8 MB (the dist plus gzip copies), loaded on the first request.
- CPU: a dictionary lookup and one send per request. Nothing touches the database, Redis or the disk.
- Bandwidth: a first homepage visit is about 150 KB gzip for the HTML and its direct assets; lazy chunks, fonts and images come on top. This counts against the same Render bandwidth allowance as the API.
- The site shares the single uvicorn worker (`WEB_CONCURRENCY=1`) with POS traffic. Static responses are served from memory without blocking, but a heavy crawler burst would compete with POS traffic.
