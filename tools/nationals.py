"""Which trials the breed maps leave out: nationals, the ASFA II, the AKC
National, and trials held alongside them.

A national draws a breed from all over the country to one place, so counting
it would make its state look like regular competition and skew the averages.
The maps' breed question ("Where does my breed run most?") leaves these out
and says so; every other figure on the site still counts every trial.

Left out for every breed:
  * a breed's national specialty: for ASFA, the rows ASFA's own schedule marks
    "(National Specialty)" (data/events.json); for AKC, which does not mark
    them, the same club's event within two days of its ASFA national, or an
    event listed by hand with its source in AKC_NATIONALS
  * the ASFA International Invitational and the AKC Lure Coursing National
  * any trial in the same town within two days of either of those two
  * the national clubs' AKC specialties listed in CLUB_SPECIALTIES (Gazehound's
    call: not nationals, but they draw like one)
Left out for one breed only:
  * that breed at a trial in the same town within two days of its national

A national club's other trials still count, and so do the trials beside a
listed specialty.

Usage:
    python tools/nationals.py
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

from same_clubs import same_name

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "data" / "nationals.json"

ASFA_II = "International Invitational"
AKC_NATIONAL = "AKC Lure Coursing National"
NEARBY_DAYS = 2

# AKC event number -> (breed, club, where the club calls it its national).
AKC_NATIONALS = {
    "2026192511": ("Greyhound", "Greyhound Club of America",
                   "https://www.greyhoundclubofamericainc.org/events/2026-national-lure-coursing/"),
    "2026283602": ("Pharaoh Hound", "Pharaoh Hound Club of America",
                   "https://ph-club.org/events/ (2026 PHCA National and Western, July 9-13)"),
    "2026194507": ("Rhodesian Ridgeback", "Rhodesian Ridgeback Club of the United States, Inc.",
                   "https://www.raudogshows.com/wp-content/uploads/RRCUS-2026-CAT-Final.pdf"),
}

# AKC event number -> (breed, the national club, as AKC names it, its short name):
# the three specialties held in Williamston, MI, on June 26, 2026.
CLUB_SPECIALTIES = {
    "2026000702": ("Basenji", "Basenji Club of America, Inc.", "Basenji Club of America"),
    "2026074710": ("Whippet", "American Whippet Club, Inc.", "American Whippet Club"),
    "2026291602": ("Ibizan Hound", "Ibizan Hound Club of the United States", "Ibizan Hound Club of the United States"),
}

# ASFA's schedule codes -> the breed as the results name it.
BREED_CODES = {
    "AH": "Afghan Hound", "AZ": "Azawakh", "Ba": "Basenji", "B": "Borzoi", "CD": "Cirneco dell'Etna",
    "G": "Greyhound", "IB": "Ibizan Hound", "IW": "Irish Wolfhound", "IG": "Italian Greyhound",
    "PH": "Pharaoh Hound", "RR": "Rhodesian Ridgeback", "S": "Saluki", "SD": "Scottish Deerhound",
    "SW": "Silken Windhound", "SL": "Sloughi", "W": "Whippet",
}


def load(name: str) -> dict:
    return json.loads((ROOT / "data" / name).read_text(encoding="utf-8"))


def town(name: str) -> str:
    return " ".join(name.split(",")[0].split()).lower()


def near(a: dict, b: dict) -> bool:
    gap = abs((date.fromisoformat(a["date"]) - date.fromisoformat(b["date"])).days)
    return gap <= NEARBY_DAYS and a["town"] == b["town"] and a["state"] == b["state"]


def build() -> dict:
    trials, akc, schedule = load("trials.json"), load("akc.json"), load("events.json")
    held = [{"body": "asfa", "key": f"{t['date']}|{t['club_slug']}", "date": t["date"], "club": t["club"],
             "town": town(t["location"]), "state": t["state"]} for t in trials["trials"]]
    held += [{"body": "akc", "key": e["event_number"], "date": e["date"], "club": e["club"],
              "town": town(e["city"]), "state": e["state"]} for e in akc["events"]]

    marked = [e for e in schedule["events"] if e["national"] and not e["cancelled"]]
    nationals = []  # (the held row, its breed or None for all breeds, its name)
    for row in held:
        if row["body"] == "asfa" and row["club"] == ASFA_II:
            nationals.append((row, None, "ASFA II"))
            continue
        if row["body"] == "akc" and row["club"] == AKC_NATIONAL:
            nationals.append((row, None, "AKC National"))
            continue
        for e in marked:
            days = abs((date.fromisoformat(row["date"]) - date.fromisoformat(e["start"])).days)
            if same_name(row["club"]) == same_name(e["club"]) and days <= (0 if row["body"] == "asfa" else NEARBY_DAYS):
                breed = BREED_CODES.get(e["type"].split("/")[0])
                nationals.append((row, breed, f"{breed} national" if breed else f"{e['club']} national"))
                break
        else:
            if row["body"] == "akc" and row["key"] in AKC_NATIONALS:
                breed = AKC_NATIONALS[row["key"]][0]
                nationals.append((row, breed, f"{breed} national"))

    out: dict[str, dict] = {"asfa": {}, "akc": {}}
    for row, _breed, name in nationals:
        out[row["body"]][row["key"]] = {"date": row["date"], "club": row["club"], "is": name, "breeds": None}
    for row in held:
        if row["body"] == "akc" and row["key"] in CLUB_SPECIALTIES:
            name = f"{CLUB_SPECIALTIES[row['key']][2]} specialty"
            out["akc"][row["key"]] = {"date": row["date"], "club": row["club"], "is": name, "breeds": None}
    for row in held:
        if row["key"] in out[row["body"]]:
            continue
        for national, breed, name in nationals:
            if not near(row, national):
                continue
            entry = out[row["body"]].setdefault(
                row["key"], {"date": row["date"], "club": row["club"], "with": name, "breeds": []})
            if breed is None:
                entry.update({"with": name, "breeds": None})
            elif entry["breeds"] is not None and breed not in entry["breeds"]:
                entry["breeds"].append(breed)
    return {
        "season": trials["season"],
        "note": ("Trials the breed maps leave out so that nationals do not skew the averages: 'is' names a national or a national club's specialty, "
                 "'with' the national a trial was held alongside; breeds null means every breed. "
                 "Built by tools/nationals.py."),
        "asfa": dict(sorted(out["asfa"].items())),
        "akc": dict(sorted(out["akc"].items(), key=lambda kv: (kv[1]["date"], kv[0]))),
    }


def main() -> int:
    feed = build()
    OUTPUT.write_text(json.dumps(feed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{OUTPUT.relative_to(ROOT)}: {len(feed['asfa'])} ASFA trials and {len(feed['akc'])} AKC events left out of the breed maps")
    for body in ("asfa", "akc"):
        for entry in feed[body].values():
            what = entry.get("is") or f"with the {entry['with']}"
            print(f"  {body.upper():4} {entry['date']} {entry['club']}: {what}"
                  + (f" ({', '.join(entry['breeds'])} only)" if entry["breeds"] else ""))
    # AKC does not mark nationals, so a national club's specialty that is not
    # on the list is named here for a person to look at.
    for e in load("akc.json")["events"]:
        if e["specialty"] and e["event_number"] not in feed["akc"] and (
                "of America" in e["club"] or "of the United States" in e["club"] or e["club"].startswith("American ")):
            print(f"  counted: {e['date']} {e['club']} ({e['scope']}); see AKC_NATIONALS and CLUB_SPECIALTIES")
    return 0


if __name__ == "__main__":
    sys.exit(main())
