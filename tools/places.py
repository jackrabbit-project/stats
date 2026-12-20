"""Where each town on the AKC and ASFA trials pages is, for their maps.

Every "Town, ST" in data/akc.json (each event's city and state) and in
data/trials.json (each trial's location, with the state trials.py read for
it) is looked up once with OpenStreetMap's Nominatim service and kept in
data/places.json, so a weekly run only asks about towns it has not seen.
Nominatim's usage policy asks for one request a second at most, an
identifying User-Agent and results kept rather than asked for again; all
three are kept here.

Each position is checked against its state's or province's outline from
Natural Earth (tools/data/ne_50m_admin1_us_ca.geojson, public domain), so a
town found in the wrong state is never placed. A town that cannot be placed
is listed under "unplaced", and the pages show its events at the middle of
its state, faded, until it is.

The location text stays exactly as each body printed it on the pages; only
the map reads TOWN_ALIASES, which places a misspelled venue at the town it
names (as trials.py's VENUE_STATES does for a misprinted state).

Usage:
    python tools/places.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "data" / "places.json"
OUTLINES = Path(__file__).resolve().parent / "data" / "ne_50m_admin1_us_ca.geojson"
SEARCH = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "gazehound-stats-places/1.0 (+https://github.com/jackrabbit-project/stats)"
# How far outside its state's outline a town may sit and still count, in
# degrees: Natural Earth's 1:50m outlines cut corners along rivers and coasts.
EDGE = 0.15

# Venues as ASFA's results spell them, placed at the town they name. Only the
# map reads these; the pages print the location as ASFA did.
TOWN_ALIASES = {
    "Drendon, VA": "Dendron, VA",
    "Littlesstown, PA": "Littlestown, PA",
    "Mountainaire, NM": "Mountainair, NM",
    "Toonopah, AZ": "Tonopah, AZ",
    "Waverlly, MN": "Waverly, MN",
    "Whiteburg, GA": "Whitesburg, GA",
}

NOTE = ("Built by tools/places.py for the AKC and ASFA trials maps. Town positions (c) OpenStreetMap "
        "contributors (ODbL), looked up with Nominatim; state and province middles from Natural Earth "
        "(public domain).")


def place_key(town: str, state: str | None) -> str | None:
    """The map's name for a venue: the text before its first comma, with its
    spaces tidied, and the state. The pages compute it the same way."""
    name = " ".join(str(town or "").split(",")[0].split())
    if not name or not state:
        return None
    key = f"{name}, {state}"
    return TOWN_ALIASES.get(key, key)


def load_regions() -> dict[str, dict]:
    """Each US state and Canadian province: name, country, middle, outline rings."""
    regions = {}
    for feature in json.loads(OUTLINES.read_text(encoding="utf-8"))["features"]:
        p = feature["properties"]
        if p.get("adm0_a3") not in ("USA", "CAN"):
            continue
        geometry = feature["geometry"]
        polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
        regions[p["postal"]] = {
            "name": p["name"],
            "country": "us" if p["adm0_a3"] == "USA" else "ca",
            "middle": [round(p["latitude"], 3), round(p["longitude"], 3)],
            "rings": [polygon[0] for polygon in polygons],
        }
    return regions


def _in_ring(lon: float, lat: float, ring: list) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_region(position: list, region: dict) -> bool:
    """Inside the outline, or within EDGE degrees of one of its points."""
    lat, lon = position
    return any(_in_ring(lon, lat, ring) for ring in region["rings"]) or any(
        abs(x - lon) < EDGE and abs(y - lat) < EDGE and ((x - lon) ** 2 + (y - lat) ** 2) ** 0.5 < EDGE
        for ring in region["rings"] for x, y in ring)


def towns_in_data() -> set[str]:
    towns = set()
    akc = ROOT / "data" / "akc.json"
    if akc.exists():
        for e in json.loads(akc.read_text(encoding="utf-8"))["events"]:
            key = place_key(e["city"], e["state"])
            if key:
                towns.add(key)
    trials = ROOT / "data" / "trials.json"
    if trials.exists():
        for t in json.loads(trials.read_text(encoding="utf-8"))["trials"]:
            key = place_key(t["location"], t["state"])
            if key:
                towns.add(key)
    return towns


def look_up(session: requests.Session, town: str, region: dict) -> list | None:
    """The town's position from Nominatim, inside its own state, or None."""
    name = town.rsplit(", ", 1)[0]
    queries = (
        {"city": name, "state": region["name"]},
        {"q": f"{name}, {region['name']}"},
    )
    for query in queries:
        time.sleep(1.1)
        try:
            response = session.get(SEARCH, params={**query, "format": "jsonv2", "limit": 3,
                                                   "countrycodes": region["country"]}, timeout=30)
            response.raise_for_status()
            hits = response.json()
        except (requests.RequestException, ValueError) as error:
            print(f"  {town}: lookup failed ({error})")
            return None
        for hit in hits:
            position = [round(float(hit["lat"]), 3), round(float(hit["lon"]), 3)]
            if in_region(position, region):
                return position
    return None


def main() -> int:
    regions = load_regions()
    old = json.loads(OUTPUT.read_text(encoding="utf-8")) if OUTPUT.exists() else {}
    towns = dict(old.get("towns", {}))
    unplaced = {}
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    looked = 0
    for town in sorted(towns_in_data()):
        state = town.rsplit(", ", 1)[1]
        region = regions.get(state)
        if region is None:
            unplaced[town] = f"{state} is not a US state or Canadian province"
            continue
        if town in towns:
            continue
        looked += 1
        position = look_up(session, town, region)
        if position is None:
            unplaced[town] = f"not found in {region['name']}; shown at its middle"
            continue
        towns[town] = position
    out = {
        "note": NOTE,
        "aliases": dict(sorted(TOWN_ALIASES.items())),
        "towns": dict(sorted(towns.items())),
        "unplaced": dict(sorted(unplaced.items())),
        "middles": {code: regions[code]["middle"] for code in sorted(regions)},
    }
    if out != old:
        OUTPUT.write_text(json.dumps(out, ensure_ascii=False, indent=0, separators=(",", ":")) + "\n",
                          encoding="utf-8")
    print(f"Places: {len(towns)} towns placed ({looked} looked up this run), {len(unplaced)} unplaced"
          + (f": {', '.join(unplaced)}" if unplaced else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
