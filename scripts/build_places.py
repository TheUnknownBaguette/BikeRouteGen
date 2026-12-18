"""Rebuild windroute/data/places.tsv.gz from a GeoNames `cities500.txt`.

GeoNames (https://www.geonames.org/, CC BY 4.0) publishes every populated place
worldwide with 500+ people as `cities500.zip` at
https://download.geonames.org/export/dump/. Unzip it, then:

    python scripts/build_places.py path/to/cities500.txt

The output keeps only what route naming needs - name, lat, lng (4 dp), population,
country code - one place per line, tab-separated, gzipped. Neighbourhoods
(PPLX) and historical / abandoned / destroyed places are dropped: a route should be
named after a town you can ride to, not a district or a ghost.
"""
from __future__ import annotations

import gzip
import sys
from pathlib import Path

SKIP_CODES = {"PPLX", "PPLH", "PPLQ", "PPLW"}
OUT = Path(__file__).resolve().parent.parent / "windroute" / "data" / "places.tsv.gz"


def main(src: str) -> None:
    rows = []
    with open(src, encoding="utf-8") as fh:
        for line in fh:
            f = line.rstrip("\n").split("\t")
            if len(f) < 15 or f[7] in SKIP_CODES:
                continue
            name = f[1].strip()
            if not name or "\t" in name:
                continue
            rows.append(f"{name}\t{float(f[4]):.4f}\t{float(f[5]):.4f}\t"
                        f"{int(f[14] or 0)}\t{f[8]}\n")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT, "wt", encoding="utf-8", compresslevel=9) as out:
        out.write("".join(rows))
    print(f"{len(rows)} places -> {OUT} ({OUT.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main(sys.argv[1])
