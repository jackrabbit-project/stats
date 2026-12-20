"""Which ASFA clubs are also AKC clubs, for the AKC tag beside their names.

An ASFA club gets its AKC club page (in AKC's Club Search and Directory) only
when it is certainly the same club: the same name in ASFA's club listing
(data/clubs.json) and in AKC's events this season (data/akc.json), or a pair
listed by hand in SAME_CLUBS below. Nothing is guessed, and only clubs whose
AKC ID came with this season's AKC events are linked, so no request is made
to AKC. ASFA's records stay as ASFA publishes them: the tag is a link beside
the name, never a change to it.

Usage:
    python tools/same_clubs.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "data" / "asfa-akc-clubs.json"

# ASFA's name -> AKC's name, for the same club named a little differently.
# Each pair held events in the same town or state for both bodies in 2026.
SAME_CLUBS = {
    "Coursing Hounds of the Mid-Potomac": "Coursing Hounds Association of Mid-Potomac",  # Leesburg, VA
    "Desert Fun Bunch": "Desert Fun Bunch Sighthound Club",  # Black Canyon City and Tonopah, AZ
    "Gazehounds of New England": "Gazehounds of New England Lure Coursing Club",  # GONE: MA, CT
    "OKI Gazehound Organization": "OKI Gazehound Association of Ohio",  # Fairborn, OH
    "St. Louis Area Sighthounds": "St. Louis Area Sighthound Club",  # Sorento, IL
    "Tortoise and Hare Lure Coursers": "Tortoise and Hare Lurecoursers Club",  # Littlestown, PA
    "Utah Sighthounds Racing and Coursing Club": "Utah Sighthound Racing and Coursing Club",  # UT
}


def same_name(name: str) -> str:
    """A club name without its punctuation, "Inc." or "the", for matching."""
    name = name.lower().replace("&", " and ")
    return " ".join(re.sub(r"\b(inc|the)\b|[^a-z0-9 ]", " ", name).split())


def build() -> dict:
    akc = json.loads((ROOT / "data" / "akc.json").read_text(encoding="utf-8"))
    ids = {c["club"]: c["club_id"] for c in akc["rankings"]["clubs"] if c.get("club_id")}
    by_name = {same_name(name): name for name in ids}
    listing = json.loads((ROOT / "data" / "clubs.json").read_text(encoding="utf-8"))["clubs"]
    clubs = {}
    for club in listing:
        akc_name, how = by_name.get(same_name(club["name"])), "same name"
        if akc_name is None and club["name"] in SAME_CLUBS:
            akc_name, how = SAME_CLUBS[club["name"]], "listed"
            if akc_name not in ids:
                continue  # not among this season's AKC clubs
        if akc_name is None:
            continue
        clubs[club["slug"]] = {"asfa": club["name"], "akc": akc_name, "akc_club_id": ids[akc_name], "how": how}
    unknown = sorted(set(SAME_CLUBS) - {c["name"] for c in listing})
    if unknown:
        print(f"  SAME_CLUBS names not in ASFA's club listing: {unknown}")
    return {
        "note": ("ASFA clubs that are also AKC clubs: the same name in ASFA's club listing and AKC's events, "
                 "or a pair listed in tools/same_clubs.py. Built by tools/same_clubs.py."),
        "akc_collected": akc["collected"],
        "club_url": akc["source"].get("club_url"),
        "clubs": dict(sorted(clubs.items())),
    }


def main() -> int:
    out = build()
    old = json.loads(OUTPUT.read_text(encoding="utf-8")) if OUTPUT.exists() else None
    if out != old:
        OUTPUT.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    listed = sum(1 for c in out["clubs"].values() if c["how"] == "listed")
    print(f"ASFA clubs that are also AKC clubs: {len(out['clubs'])} ({listed} listed by hand)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
