# Mia — business discovery sources

Status 2026-12-15. Code: `admin_api/app/sales/research.py` (`OsmDiscoverySource`), `scripts/mia_osm_extract.py`.
Flags (all off): `MIA_RESEARCH_LIVE`, `MIA_RESEARCH_DISCOVERY`, `MIA_OSM_EXTRACT_PATH`, `MIA_OVERPASS_URL`, plus the dashboard switch `research_enabled`.

## How discovery works

1. **Candidates** come from OpenStreetMap: businesses tagged with one of the sector tags (`research.OSM_TAGS`) that publish a **name and a website**.
2. **Search order** is the owner's towns first (Durban, Westville, Pinetown, Umhlanga, Pietermaritzburg), then KwaZulu-Natal as a whole. Other provinces are searched only when they are added to `research_regions` on the dashboard.
3. **Duplicates** already on record (same domain, or same name and city) are dropped **before** any request is made.
4. **Verification:** each remaining candidate's own website is fetched by the existing safe fetcher (robots.txt honoured, public addresses only, 500 KB, 20 s). If the site does not name the business, the candidate is **rejected**. A directory listing is a lead, not a fact.
5. **Recorded:** a company, with two cited sources:
   - `WEBSITE` (verified);
   - `DIRECTORY` (the openstreetmap.org element URL plus the ODbL attribution).

   The confidence score and the recommended offering come from `portfolio.py`.
6. **Never consent.** Every company is recorded as `NO_CONSENT`. Public contact details are not permission to send direct marketing (POPIA s69).
7. **Budget:** every network request (directory query, robots.txt, page) counts against `research_monthly_requests` and `research_per_run`. The daily job runs at 03:15 SAST with a 55 s hard deadline.

## Sources evaluated

| Source | Cost | Automated use allowed? | Decision |
|---|---|---|---|
| OpenStreetMap data via the Geofabrik South Africa extract | Free | **Verified:** ODbL 1.0 permits commercial use with attribution. Mia keeps the data internal and stores the attribution on every listing. | **Default backend.** |
| Public FOSSGIS Overpass servers (`overpass-api.de`) | Free | **Verified, no** (OSM wiki, Overpass API page, read 2026-12-15): "Usage in commercial apps and websites is against the usage policy in pretty much all cases … only allows non-substantial use". | **Refused in code** (`FORBIDDEN_OVERPASS_HOSTS`). |
| Self-hosted or commercial Overpass server | Hosting or subscription | Depends on that server's terms. | Supported through `MIA_OVERPASS_URL`; owner's choice. No purchase made. |
| Businesses' own websites | Free | robots.txt honoured | Used for verification (already built). |
| Google Places / Maps APIs | Paid per request | Unknown: its terms restrict storing results; not checked today | Not used; needs owner approval and a terms review. |
| Yellow Pages SA, Brabys, Snupit and similar directories | Free to browse | Unknown: not checked today; directories commonly prohibit scraping | Not used. |
| CIPC company register | Per-search fees; no free bulk API known | Unknown | Not used. A registry check could later confirm that a company exists. |
| Industry associations (MBA KZN, SAPOA, FASA, Fitness SA …) | Free to browse | Unknown: each member list's terms must be read first | Not used. The owner can add a specific URL through "Research a website". |

## To switch discovery on (owner)

1. Build the extract with the four steps at the top of `scripts/mia_osm_extract.py` (download about 1 GB of free data; `osmium` is free software). Commit the resulting JSON, or place it at a path the service can read.

   *Likely:* a few thousand rows, under 2 MB. This has not been measured, because the extract has not been built yet.
2. Set `MIA_RESEARCH_LIVE=true`, `MIA_RESEARCH_DISCOVERY=true` and `MIA_OSM_EXTRACT_PATH=<path>`.
3. On the dashboard, choose the sectors, keep the region set to KZN, and switch research on.

ODbL share-alike applies only if a derived database is used publicly. Mia's research tables are internal, and must not be published.
