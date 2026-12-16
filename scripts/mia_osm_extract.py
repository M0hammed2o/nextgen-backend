"""
Build Mia's local OpenStreetMap discovery extract (MIA_OSM_EXTRACT_PATH) from Geofabrik's free South Africa download.

Data licence: OpenStreetMap data is (c) OpenStreetMap contributors, ODbL 1.0. Commercial use is permitted with
attribution; Mia stores the attribution on every DIRECTORY source row. The extract is used internally only.

Steps (run on any machine with osmium-tool; nothing here is a purchase):
  1. Download  https://download.geofabrik.de/africa/south-africa-latest.osm.pbf
  2. Filter     osmium tags-filter south-africa-latest.osm.pbf \\
                  nwr/craft=builder,roofer,scaffolder nwr/office=construction_company,engineer,security,estate_agent,\\
property_management,logistics,courier,moving_company,company,consulting,accountant,insurance \\
                  nwr/shop=security,wholesale,hardware,trade,doityourself nwr/industrial=warehouse,distributor \\
                  nwr/amenity=restaurant,cafe,fast_food nwr/leisure=fitness_centre nwr/sport=fitness \\
                  -o mia-filtered.osm.pbf
  3. Export     osmium export mia-filtered.osm.pbf -f geojsonseq --add-unique-id=type_id -o mia.geojsonseq
  4. Convert    python scripts/mia_osm_extract.py mia.geojsonseq mia_osm_extract.json
Keeps only elements that have a name, a website and one of Mia's sector tags (admin_api/app/sales/research.OSM_TAGS).
Re-run monthly; OSM data changes.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin_api.app.sales.research import _SITE_KEYS, OSM_ATTRIBUTION, sector_of  # noqa: E402


def _centroid(geom: dict) -> tuple[float, float] | None:
    t, c = geom.get("type"), geom.get("coordinates")
    if not c:
        return None
    if t == "Point":
        return c[1], c[0]
    ring = c[0] if t == "Polygon" else c[0][0] if t == "MultiPolygon" else c if t == "LineString" else None
    if not ring:
        return None
    return sum(p[1] for p in ring) / len(ring), sum(p[0] for p in ring) / len(ring)


def convert(lines) -> list[dict]:
    out = []
    for line in lines:
        line = line.strip().lstrip("\x1e")
        if not line:
            continue
        f = json.loads(line)
        tags = f.get("properties") or {}
        if not tags.get("name") or not any(tags.get(k) for k in _SITE_KEYS) or not sector_of(tags):
            continue
        pt = _centroid(f.get("geometry") or {})
        if pt is None:
            continue
        fid = str(f.get("id") or "n0")
        kind = {"n": "node", "w": "way", "r": "relation", "a": "way"}.get(fid[:1], "node")
        keep = {k: tags[k] for k in ("name", "addr:city", *_SITE_KEYS) if tags.get(k)}
        keep.update({k: v for k, v in tags.items() if k in ("craft", "office", "shop", "industrial", "amenity", "leisure", "sport")})
        out.append({"type": kind, "id": int(fid[1:]) if fid[1:].isdigit() else 0, "lat": round(pt[0], 6),
                    "lon": round(pt[1], 6), "tags": keep})
    return out


def main(src: str, dst: str) -> int:
    with open(src, encoding="utf-8") as f:
        elements = convert(f)
    Path(dst).write_text(json.dumps({"attribution": OSM_ATTRIBUTION, "source": "Geofabrik south-africa-latest.osm.pbf",
                                     "generated_at": datetime.now(timezone.utc).isoformat(), "elements": elements}),
                         encoding="utf-8")
    print(f"{len(elements)} businesses with a name and website written to {dst}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2]))
