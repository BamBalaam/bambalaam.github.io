"""Refresh the OpenStreetMap data used by the Watermailles-Boitsfort map.

The map page (docs/projects/watermailles-boitsfort/index.html) loads data.json
from its own folder, so visitors don't wait ~1 minute for Overpass. Run this
script now and then to refresh that file:

    python scripts/update_watermailles.py

The Overpass query is read from the page itself (its `const QUERY`), and the
output has the same trimmed shape the page's slim() function produces, so the
two stay in sync.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

PAGE_DIR = Path(__file__).resolve().parent.parent / "docs" / "projects" / "watermailles-boitsfort"
PAGE = PAGE_DIR / "index.html"
OUT = PAGE_DIR / "data.json"
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]


def read_query() -> str:
    m = re.search(r"const QUERY = `(.*?)`;", PAGE.read_text(encoding="utf-8"), re.S)
    if not m:
        sys.exit(f"Could not find `const QUERY` in {PAGE}")
    return m.group(1)


def fetch(query: str) -> dict:
    body = urllib.parse.urlencode({"data": query}).encode()
    last = None
    for url in ENDPOINTS:
        print(f"Querying {url} (can take ~1 minute)…", flush=True)
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "watermailles-boitsfort-refresh"})
            with urllib.request.urlopen(req, timeout=240) as res:
                return json.load(res)
        except Exception as e:  # try the next mirror
            print(f"  failed: {e}", flush=True)
            last = e
    sys.exit(f"All Overpass endpoints failed: {last}")


def r6(x: float) -> float:
    return round(x, 6)


def slim(j: dict) -> dict:
    B, A, W = [], [], []
    for el in j.get("elements", []):
        t = el.get("tags", {})
        if el["type"] == "relation" and t.get("boundary") == "administrative":
            for mb in el.get("members", []):
                if mb["type"] == "way" and mb.get("geometry") and mb.get("role") != "inner":
                    B.append([[r6(p["lat"]), r6(p["lon"])] for p in mb["geometry"]])
        elif t.get("addr:housenumber") and t.get("addr:street"):
            c = el if el["type"] == "node" else el.get("center")
            if c:
                A.append([t["addr:street"], t["addr:housenumber"], r6(c["lat"]), r6(c["lon"])])
        elif el["type"] == "way" and t.get("highway") and el.get("geometry"):
            W.append([t.get("name:fr") or t["name"], [[r6(p["lat"]), r6(p["lon"])] for p in el["geometry"]]])
    return {"B": B, "A": A, "W": W, "t": int(time.time() * 1000)}


def main() -> None:
    d = slim(fetch(read_query()))
    if not d["A"]:
        sys.exit("No addresses received; data.json left unchanged.")
    OUT.write_text(json.dumps(d, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size // 1024} KB): {len(d['A'])} addresses, {len(d['W'])} street pieces.")


if __name__ == "__main__":
    main()
