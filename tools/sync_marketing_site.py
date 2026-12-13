"""
Copy a PRODUCTION build of the marketing website into marketing_site/dist (served by
backend/app/marketing_site.py when MARKETING_SITE_ENABLED=true).

    # in the nextgen-website repo:  npm ci && npm run build:production
    python tools/sync_marketing_site.py ../../nextgen-site-v2/nextgen-intelligence-site-main/dist

Refuses staging/withheld builds (noindex, robots "Disallow: /", legal holding notices), so a
non-production website can never be shipped through the backend by accident.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

DEST = Path(__file__).resolve().parent.parent / "marketing_site" / "dist"


def check(src: Path) -> list[str]:
    problems = []
    for name in ("index.html", "404.html", "hosting.json", "robots.txt", "sitemap.xml", "privacy.html", "terms.html", "data-deletion.html"):
        if not (src / name).is_file():
            problems.append(f"missing {name}")
    if problems:
        return problems
    index = (src / "index.html").read_text(encoding="utf-8")
    if 'content="noindex' in index:
        problems.append("index.html is noindex (staging build)")
    if (src / "robots.txt").read_text(encoding="utf-8").startswith("# Staging"):
        problems.append("robots.txt blocks all crawlers (staging build)")
    if "not published on this preview" in (src / "privacy.html").read_text(encoding="utf-8"):
        problems.append("legal policies are withheld (staging build)")
    if 'name="business-profile-verification"' not in index:
        problems.append("Business Hub verification tag missing")
    if "Content-Security-Policy" not in json.dumps(json.loads((src / "hosting.json").read_text(encoding="utf-8"))):
        problems.append("hosting.json has no security headers")
    return problems


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    src = Path(sys.argv[1]).resolve()
    problems = check(src)
    if problems:
        print("REFUSED:", *problems, sep="\n  - ")
        return 1
    if DEST.exists():
        shutil.rmtree(DEST)
    shutil.copytree(src, DEST)
    n = sum(1 for p in DEST.rglob("*") if p.is_file())
    print(f"synced {n} files to {DEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
