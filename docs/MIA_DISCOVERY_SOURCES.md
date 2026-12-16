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

1. Build the extract on the Mac Mini, following the section below. `osmium` is free software. Commit the resulting JSON, or place it at a path the service can read.

   *Likely:* a few thousand rows, under 2 MB. This has not been measured, because the extract has not been built yet.
2. Set `MIA_RESEARCH_LIVE=true`, `MIA_RESEARCH_DISCOVERY=true` and `MIA_OSM_EXTRACT_PATH=<path>`.
3. On the dashboard, choose the sectors, keep the region set to KZN, and switch research on.

ODbL share-alike applies only if a derived database is used publicly. Mia's research tables are internal, and must not be published.


## Building the KZN extract on the M4 Mac Mini (added 2026-12-16; nothing has been downloaded yet)

**Size, Verified 2026-12-16 with an HTTP HEAD request:** `https://download.geofabrik.de/africa/south-africa-latest.osm.pbf` redirects to `south-africa-261215.osm.pbf`, which is **426,136,797 bytes (about 406 MiB)**. It was last modified 16 Dec 2026. Geofabrik's South Africa page lists **no KwaZulu-Natal sub-extract**, so the national file is downloaded once and KZN is cut out locally. Licence: ODbL 1.0, as stated on the Geofabrik page.

**Storage on the external SSD:** about 0.43 GB for the download plus a few hundred MB of intermediates. That figure is *Likely*: the KZN clip is a fraction of the national file, but it has not been measured. Budget **2 GB free**. Memory: osmium streams the file, and 24 GB is far more than this needs (*Likely*). The download takes a few minutes on a typical fibre line.

```sh
brew install osmium-tool                        # free
cd /Volumes/<SSD>/mia-osm
curl -L -o south-africa.osm.pbf https://download.geofabrik.de/africa/south-africa-latest.osm.pbf
osmium extract -b 28.8,-31.1,32.9,-26.8 south-africa.osm.pbf -o kzn.osm.pbf      # KZN bounding box (research.PROVINCE_BBOX)
osmium tags-filter kzn.osm.pbf <tag list from scripts/mia_osm_extract.py step 2> -o mia-filtered.osm.pbf
osmium export mia-filtered.osm.pbf -f geojsonseq --add-unique-id=type_id -o mia.geojsonseq
python scripts/mia_osm_extract.py mia.geojsonseq mia_osm_extract_kzn.json        # keeps only named businesses with a website
```

The bounding box is a rectangle, so it also catches edges of neighbouring provinces. Mia's area order (Durban, Westville, Pinetown, Umhlanga and Pietermaritzburg, then the rest of KZN) still applies when candidates are drawn.

**How the file reaches production:** production must not depend on the Mac Mini. The Mac Mini only *produces* the file. Recommended: commit `mia_osm_extract_kzn.json` (measure its size first; it is *Likely* under 2 MB) to the private backend repo through a reviewed PR, and set `MIA_OSM_EXTRACT_PATH` to it. Refresh it monthly with a new PR. If the Mac Mini is off, production keeps the last committed extract. The repo must stay private, because publishing the derived data would trigger ODbL share-alike.

**Supplementary sources:**
- Industry associations, public directories and a business's own website are used only as single URLs that a person adds through "Research a website" (`POST /research/companies`). No directory is crawled in bulk unless its terms have been read and allow it.
- Every candidate, from any source, still has to be confirmed by the business's own website.

**Research is not outreach:**
- A discovered business is a research *candidate*, nothing more.
- Promoting a candidate to a lead creates a lead with no lawful basis. Contacting that lead still needs a recorded consent or another lawful basis under POPIA, which the eligibility checks enforce.
- Public contact details never count as consent.
