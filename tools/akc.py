"""Build data/akc.json, the AKC lure coursing entries feed.

The rows come from akc_collect.py: one per AKC lure coursing event of the
year, from AKC's Event Search, with the entry and competitor counts from
that event's results page. By default this collects afresh (every event
from January 1 to today), files the rows under data/akc/raw/<date>.json
when they differ from the newest collection, and rebuilds the feed. Every
figure the site shows (the totals, the by-month table, the trial, club,
state and breed rankings) is computed here from the rows; check.py
re-derives them from the committed collection on its own. The breed table
counts competitors, the starters of each trial's Open, Special and Veteran
stakes; a collection made before the stakes were kept has no breed table.

AKC posts Singles stakes apart from Event Search (akc_singles.py keeps their
counts in data/akc/singles.json). Each sheet is matched to its trial by event
number, or else by date and club, and its starters count in every figure
beside the trial's entries: a trial's entries are its LC trial entries plus
its Singles starters, and the averages, largest trials and rankings follow.
A trial whose Singles AKC has not posted counts its trial entries alone.

Usage:
    python tools/akc.py                     # collect, archive if changed, rebuild
    python tools/akc.py --offline           # rebuild from the newest archived collection
    python tools/akc.py --file PATH         # build from this collection file
    python tools/akc.py --start 2026-01-01 --end 2026-10-09   # collect another period
    python tools/akc.py --force             # archive even if unchanged
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

import requests

from akc_collect import CLUB_URL, EVENT_NUMBER_RE, RAW_DIR, SOURCE_NAME, SOURCE_URL, collect
from akc_singles import RECORD as SINGLES_RECORD
from akc_singles import load_record as load_singles
from akc_singles import update as update_singles
from akc_singles import write_record as write_singles
from events import US_STATES
from racing import DATA, RacingParseError, sha256, today, write_json
from season import last_day, open_season

ORG = "akc"
FEED = DATA / "akc.json"
MONTH_LABELS = ["January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December"]
ROW_FIELDS = ("date", "day", "club", "city", "state", "event_number", "scope", "specialty",
              "trial_entries", "trial_competitors", "test_entries", "test_competitors",
              "total_entries", "results_posted", "url")
COUNT_FIELDS = ("trial_entries", "trial_competitors", "test_entries", "test_competitors", "total_entries")
STAKES = ("Open", "Special", "Veteran")


# -------------------------------------------------------------- collection
def read_collection(path: Path) -> dict:
    """A collection file, checked row by row before anything is built on it."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise RacingParseError(f"{path.name}: not JSON: {error}") from error
    for key in ("collected", "period", "events"):
        if key not in data:
            raise RacingParseError(f"{path.name}: no {key!r}")
    period = data["period"]
    start, end, collected = period.get("start"), period.get("end"), data["collected"]
    for value in (start, end, collected):
        try:
            date.fromisoformat(value)
        except (TypeError, ValueError) as error:
            raise RacingParseError(f"{path.name}: unreadable date {value!r}") from error
    if not start <= end <= collected:
        raise RacingParseError(f"{path.name}: period {start}..{end} and collected {collected} out of order")
    events = data["events"]
    if not isinstance(events, list) or not events:
        raise RacingParseError(f"{path.name}: no event rows")
    seen: set[str] = set()
    for event in events:
        missing = [f for f in ROW_FIELDS if f not in event]
        if missing:
            raise RacingParseError(f"{path.name}: a row lacks {missing}")
        when = event["date"]
        try:
            weekday = date.fromisoformat(when).strftime("%a")
        except (TypeError, ValueError) as error:
            raise RacingParseError(f"{path.name}: unreadable event date {when!r}") from error
        number = str(event["event_number"])
        if not EVENT_NUMBER_RE.match(number):
            raise RacingParseError(f"{when}: unexpected AKC event number {number!r}")
        if number in seen:
            raise RacingParseError(f"event number {number} appears twice")
        seen.add(number)
        if not start <= when <= end:
            raise RacingParseError(f"{number}: {when} is outside the period {start}..{end}")
        if event["day"] != weekday:
            raise RacingParseError(f"{number}: the day says {event['day']!r}, the date is a {weekday}")
        if event["state"] not in US_STATES:
            raise RacingParseError(f"{number}: unknown state {event['state']!r}")
        if not event["club"] or not event["city"]:
            raise RacingParseError(f"{number}: club or city missing")
        for field in COUNT_FIELDS:
            value = event[field]
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise RacingParseError(f"{number}: {field} is {value!r}, not a count")
        scope = event["scope"]
        if scope is not None and not isinstance(scope, str):
            raise RacingParseError(f"{number}: scope {scope!r}")
        if event["specialty"] != (scope is not None and scope.lower() != "all-breed"):
            raise RacingParseError(f"{number}: the specialty flag does not follow the scope {scope!r}")
        if not event["results_posted"]:
            if any(event[f] is not None for f in COUNT_FIELDS):
                raise RacingParseError(f"{number}: counts on an event whose results are not posted")
        else:
            expected_total = (event["trial_entries"] or 0) + (event["test_entries"] or 0)
            if (event["total_entries"] or 0) != expected_total:
                raise RacingParseError(f"{number}: total {event['total_entries']} is not trial + test = {expected_total}")
            if ((event["trial_competitors"] or 0) > (event["trial_entries"] or 0)
                    or (event["test_competitors"] or 0) > (event["test_entries"] or 0)):
                raise RacingParseError(f"{number}: more competitors than entries")
        if number not in str(event["url"]):
            raise RacingParseError(f"{number}: the event link {event['url']} is for another event")
        # Each trial's stakes: [] without trial results, None when they did
        # not add up to AKC's competitor count, else [stake, breed, starters].
        if "trial_stakes" in event:
            stakes = event["trial_stakes"]
            if event["trial_entries"] is None:
                if stakes != []:
                    raise RacingParseError(f"{number}: stakes on an event without trial results")
            elif stakes is not None:
                if not isinstance(stakes, list) or not stakes:
                    raise RacingParseError(f"{number}: trial stakes {stakes!r}")
                for stake in stakes:
                    if (not isinstance(stake, list) or len(stake) != 3 or stake[0] not in STAKES
                            or not isinstance(stake[1], str) or not stake[1].strip()
                            or isinstance(stake[2], bool) or not isinstance(stake[2], int) or stake[2] < 0):
                        raise RacingParseError(f"{number}: unreadable stake {stake!r}")
                if sum(stake[2] for stake in stakes) != event["trial_competitors"]:
                    raise RacingParseError(
                        f"{number}: the stakes' starters do not add up to {event['trial_competitors']} competitors")
    if len({"trial_stakes" in event for event in events}) > 1:
        raise RacingParseError(f"{path.name}: some rows carry trial stakes and some do not")
    # Club IDs, kept since December 2026: a positive whole number or None,
    # and one club name never under two IDs.
    ids: dict[str, int] = {}
    for event in events:
        club_id = event.get("club_id")
        if club_id is None:
            continue
        if isinstance(club_id, bool) or not isinstance(club_id, int) or club_id <= 0:
            raise RacingParseError(f"{event['event_number']}: club ID {club_id!r}")
        if ids.setdefault(event["club"], club_id) != club_id:
            raise RacingParseError(f"{event['club']}: two club IDs, {ids[event['club']]} and {club_id}")
    events.sort(key=lambda e: (e["date"], e["event_number"]))
    return data


# ------------------------------------------------------------------- build
def competition_rank(rows: list[dict], field: str) -> None:
    """RANK() as a spreadsheet does it: ties share a rank, the next rank
    skips. Rows without a value stay unranked."""
    ordered = sorted((r for r in rows if r.get(field) is not None), key=lambda r: -r[field])
    previous = None
    rank = 0
    for position, row in enumerate(ordered, 1):
        if row[field] != previous:
            rank, previous = position, row[field]
        row["rank"] = rank
    for row in rows:
        row.setdefault("rank", None)


def _round(value: float | None, places: int = 3) -> float | None:
    return None if value is None else round(value, places)


def club_key(name: str | None) -> str:
    """A club name for matching: letters only, lower case."""
    return re.sub(r"[^a-z]", "", (name or "").lower())


def attach_singles(events: list[dict], record: dict | None) -> tuple[dict, dict, list]:
    """Each Singles sheet matched to an event with results posted: by the
    event number it prints, or else by its date and the club's name. Returns
    Singles starters and sheets by event number, and the sheets that matched
    no posted event (kept in the feed so none goes missing unseen)."""
    starters: dict[str, int] = {}
    sheets: dict[str, int] = {}
    unmatched: list[dict] = []
    if not record:
        return starters, sheets, unmatched
    by_number = {e["event_number"]: e for e in events}
    for sheet in record["sheets"]:
        event = by_number.get(sheet["event_number"]) if sheet["event_number"] else None
        if event is None:
            key = club_key(sheet["club"])[:12]
            found = [e for e in events
                     if e["date"] == sheet["date"] and key and club_key(e["club"]).startswith(key)]
            event = found[0] if len(found) == 1 else None
        if event is None or not event["results_posted"]:
            unmatched.append({k: sheet[k] for k in ("file", "date", "club", "event_number", "starters")})
            continue
        number = event["event_number"]
        starters[number] = starters.get(number, 0) + sheet["starters"]
        sheets[number] = sheets.get(number, 0) + 1
    return starters, sheets, unmatched


def starters_by_breed(event: dict) -> dict[str, int] | None:
    """Each breed's starters at one event, its Open, Specials and Veterans
    stakes together, most first. None where there is nothing to split: no
    trial results, or results AKC posted without their stakes."""
    totals: dict[str, int] = {}
    for _stake, breed, starters in event.get("trial_stakes") or []:
        if starters:
            totals[breed] = totals.get(breed, 0) + starters
    return dict(sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))) or None


def build(collection: dict, source_file: str, digest: str, singles: dict | None = None,
          singles_digest: str | None = None) -> dict:
    events = collection["events"]
    period = {"start": collection["period"]["start"], "end": collection["period"]["end"]}
    season = int(period["start"][:4])
    single_starters, single_sheets, unmatched = attach_singles(events, singles)

    def singles_of(e: dict) -> int | None:
        return single_starters.get(e["event_number"])

    def entries_of(e: dict) -> int | None:
        """A trial's entries: its LC trial entries and Singles starters."""
        if e["trial_entries"] is None and singles_of(e) is None:
            return None
        return (e["trial_entries"] or 0) + (singles_of(e) or 0)

    posted = [e for e in events if e["results_posted"]]
    held = [e for e in posted if entries_of(e) is not None]
    with_trial = [e for e in posted if e["trial_entries"] is not None]
    trial_sum = sum(e["trial_entries"] or 0 for e in held)
    singles_sum = sum(singles_of(e) or 0 for e in held)
    test_sum = sum(e["test_entries"] or 0 for e in posted)
    stats = {
        "events": len(events),
        "with_results": len(posted),
        "without_results": len(events) - len(posted),
        "events_with_trial": len(held),
        "trial_entries": trial_sum,
        "singles": singles_sum,
        "singles_stakes": sum(single_sheets.values()),
        "singles_trials": len(single_sheets),
        "entries": trial_sum + singles_sum,
        "trial_competitors": sum(e["trial_competitors"] or 0 for e in posted),
        "test_entries": test_sum,
        "test_competitors": sum(e["test_competitors"] or 0 for e in posted),
        "total_entries": trial_sum + singles_sum + test_sum,
        "avg_entries": _round((trial_sum + singles_sum) / len(held)) if held else None,
        # Without Singles, over the trials that posted LC trial entries.
        "avg_trial_entries": (_round(sum(e["trial_entries"] for e in with_trial) / len(with_trial))
                              if with_trial else None),
        "largest_trial": max((entries_of(e) for e in held), default=None),
        "smallest_trial": min((entries_of(e) for e in held), default=None),
        "clubs": len({e["club"] for e in events}),
        "states": len({e["state"] for e in events}),
        "specialties": sum(e["specialty"] for e in events),
    }

    by_month = []
    start, end = period["start"][:7], period["end"][:7]
    year, month = int(start[:4]), int(start[5:7])
    while f"{year:04d}-{month:02d}" <= end:
        key = f"{year:04d}-{month:02d}"
        rows = [e for e in events if e["date"].startswith(key)]
        rows_posted = [e for e in rows if e["results_posted"]]
        rows_held = [e for e in rows_posted if entries_of(e) is not None]
        trial = sum(e["trial_entries"] or 0 for e in rows_held)
        single = sum(singles_of(e) or 0 for e in rows_held)
        tests = sum(e["test_entries"] or 0 for e in rows_posted)
        by_month.append({
            "month": key, "label": MONTH_LABELS[month - 1],
            "events": len(rows), "with_results": len(rows_posted),
            "trial_entries": trial, "singles": single, "test_entries": tests,
            "total_entries": trial + single + tests,
            "avg_entries": _round((trial + single) / len(rows_held)) if rows_held else None,
        })
        month += 1
        if month == 13:
            year, month = year + 1, 1

    trials = [{
        "event_number": e["event_number"], "date": e["date"], "club": e["club"], "club_id": e.get("club_id"), "city": e["city"],
        "state": e["state"], "scope": e["scope"], "trial_entries": e["trial_entries"],
        "singles": singles_of(e), "entries": entries_of(e),
        "trial_competitors": e["trial_competitors"], "test_entries": e["test_entries"],
    } for e in held]
    competition_rank(trials, "entries")
    trials.sort(key=lambda t: (t["rank"], t["date"], t["event_number"]))

    def aggregate(key_field: str) -> list[dict]:
        groups: dict[str, dict] = {}
        for e in events:
            group = groups.setdefault(e[key_field], {
                key_field: e[key_field], "events": 0, "with_results": 0, "trials": 0,
                "trial_entries": 0, "singles": 0, "entries": 0, "largest_trial": None,
                "test_entries": 0, "states": set(),
            })
            group["events"] += 1
            group["states"].add(e["state"])
            if not e["results_posted"]:
                continue
            group["with_results"] += 1
            group["test_entries"] += e["test_entries"] or 0
            entries = entries_of(e)
            if entries is not None:
                group["trials"] += 1
                group["trial_entries"] += e["trial_entries"] or 0
                group["singles"] += singles_of(e) or 0
                group["entries"] += entries
                group["largest_trial"] = max(group["largest_trial"] or 0, entries)
        rows = []
        for group in groups.values():
            group["states"] = sorted(group["states"])
            group["avg_entries"] = (
                _round(group["entries"] / group["trials"]) if group["trials"] else None)
            # Only a club or state with a posted trial has a ranking figure.
            group["_rank_on"] = group["entries"] if group["trials"] else None
            rows.append(group)
        competition_rank(rows, "_rank_on")
        for row in rows:
            del row["_rank_on"]
        rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, -r["events"], r[key_field]))
        return rows

    clubs = aggregate("club")
    club_ids = {e["club"]: e.get("club_id") for e in events}
    for club in clubs:
        del club["events"], club["with_results"]
        club["club_id"] = club_ids[club["club"]]
    states = aggregate("state")
    for state in states:
        del state["states"]

    # Starters by breed: a breed's Open, Special and Veteran starters at
    # each posted trial, together, over the trials it ran in. None for a
    # collection made before the stakes were kept.
    breeds = None
    if all("trial_stakes" in e for e in events):
        groups: dict[str, dict] = {}
        split = [e for e in held if e["trial_stakes"]]
        for e in split:
            at_trial: dict[str, int] = {}
            for stake, breed, starters in e["trial_stakes"]:
                group = groups.setdefault(breed, {"breed": breed, "trials": 0, "competitors": 0, "largest": 0,
                                                  "open": 0, "special": 0, "veteran": 0})
                group[stake.lower()] += starters
                at_trial[breed] = at_trial.get(breed, 0) + starters
            for breed, count in at_trial.items():
                if count:
                    groups[breed]["trials"] += 1
                    groups[breed]["competitors"] += count
                    groups[breed]["largest"] = max(groups[breed]["largest"], count)
        breeds = [group for group in groups.values() if group["competitors"]]
        for group in breeds:
            group["avg_competitors"] = _round(group["competitors"] / group["trials"])
        competition_rank(breeds, "competitors")
        breeds.sort(key=lambda r: (r["rank"], r["breed"]))
        stats["trials_by_breed"] = len(split)
        stats["trials_not_by_breed"] = sum(1 for e in held if e["trial_stakes"] is None)

    return {
        "org": ORG,
        "name": "AKC",
        "program": "lure coursing",
        "season": season,
        "collected": collection["collected"],
        "period": period,
        "generated": today(),
        "source": {"name": SOURCE_NAME, "url": SOURCE_URL, "file": source_file, "sha256": digest,
                   "club_url": CLUB_URL},
        "singles_source": {
            "name": singles["source"]["name"], "url": singles["source"]["url"],
            "read": singles["read"], "sheets": len(singles["sheets"]),
            "through": max((s["date"] for s in singles["sheets"]), default=None),
            "file": SINGLES_RECORD.name, "sha256": singles_digest,
        } if singles else None,
        "singles_unmatched": unmatched,
        "stats": stats,
        "by_month": by_month,
        "rankings": {"trials": trials, "clubs": clubs, "states": states, "breeds": breeds},
        # The stakes stay in the collection; the page shows them only by
        # breed. Each event carries its Singles starters, its entries (LC
        # trial entries and Singles), a total that counts both and tests, and
        # its starters by breed for the map (None where AKC gave no split).
        "events": [{
            **{key: value for key, value in e.items() if key != "trial_stakes"},
            "club_id": e.get("club_id"),
            "singles": singles_of(e),
            "entries": entries_of(e),
            "by_breed": starters_by_breed(e),
            "total_entries": ((e["trial_entries"] or 0) + (singles_of(e) or 0) + (e["test_entries"] or 0)
                              if e["results_posted"] else None),
        } for e in events],
    }


# ----------------------------------------------------------------- archive
def newest_raw() -> Path | None:
    files = sorted(RAW_DIR.glob("*.json"))
    return files[-1] if files else None


def archive(collection: dict, force: bool = False) -> Path:
    """File the collection under its date. Rows identical to the newest
    archived collection are not filed again, so a quiet week changes
    nothing; a changed collection under the same date replaces the file
    with a notice, as the racing snapshots do."""
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    target = RAW_DIR / f"{collection['collected']}.json"
    previous = newest_raw()
    if previous is not None and not force:
        if read_collection(previous)["events"] == collection["events"]:
            print(f"Unchanged since {previous.name} - nothing archived.")
            return previous
    if target.exists():
        print(f"{target.name}: the collection was revised under the same date - replacing it.")
    # LF on every platform: the feed carries the file's sha256, and check.py
    # recomputes it wherever the repo is checked out.
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(collection, indent=1, ensure_ascii=False) + "\n")
    print(f"Archived {target.name}  {len(collection['events'])} events")
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", type=Path, help="build from this collection file instead of collecting")
    parser.add_argument("--offline", action="store_true",
                        help="rebuild from the newest archived collection without collecting")
    parser.add_argument("--start", default=f"{open_season('akc')}-01-01",
                        help="first event date to collect, ISO (default: January 1 of the open season)")
    parser.add_argument("--end", default=last_day("akc"),
                        help="last event date to collect, ISO (default: today, or the open season's December 31)")
    parser.add_argument("--delay", type=float, default=0.5, help="seconds between event pages")
    parser.add_argument("--force", action="store_true", help="archive even if unchanged")
    args = parser.parse_args()

    if args.offline:
        source_path = newest_raw()
        if source_path is None:
            print("No archived collection under data/akc/raw; collect first.", file=sys.stderr)
            return 1
        collection = read_collection(source_path)
    elif args.file:
        source_path = args.file
        collection = read_collection(source_path)
    else:
        try:
            collection = collect(args.start, args.end, delay=args.delay)
        except (requests.RequestException, RacingParseError) as error:
            source_path = newest_raw()
            if source_path is None:
                print(f"Could not collect from AKC and nothing is archived: {error}", file=sys.stderr)
                return 1
            print(f"Could not collect from AKC; rebuilding from {source_path.name}. {error}", file=sys.stderr)
            collection = read_collection(source_path)
        else:
            source_path = archive(collection, force=args.force)
            collection = read_collection(source_path)

    # Singles come from their own AKC page, read after the collection; when
    # it cannot be read the record on file stands.
    season = int(collection["period"]["start"][:4])
    singles = None
    if not args.offline and not args.file:
        try:
            singles = update_singles(season)
            write_singles(singles)
        except (requests.RequestException, RacingParseError) as error:
            print(f"Could not read AKC's Singles results; using the record on file. {error}",
                  file=sys.stderr)
    if singles is None:
        singles = load_singles()
        if singles is not None and singles.get("season") != season:
            singles = None
    singles_digest = sha256(SINGLES_RECORD.read_bytes()) if singles is not None else None

    feed = build(collection, source_path.name, sha256(source_path.read_bytes()),
                 singles, singles_digest)
    size = write_json(FEED, feed)
    stats = feed["stats"]
    print(
        f"AKC entries collected {feed['collected']}: {stats['events']} events "
        f"({stats['with_results']} with results), {stats['trial_entries']:,} LC trial entries "
        f"+ {stats['singles']:,} Singles starters in {stats['singles_stakes']} stakes, "
        f"{stats['test_entries']:,} test entries, average trial {stats['avg_entries']} "
        f"({stats['avg_trial_entries']} without Singles), "
        f"{stats['clubs']} clubs in {stats['states']} states; feed {size:,} bytes"
    )
    if feed["singles_unmatched"]:
        print(f"Singles sheets matching no posted event: {feed['singles_unmatched']}")
    breeds = feed["rankings"]["breeds"]
    if breeds is not None:
        print(f"By breed: {len(breeds)} breeds over {stats['trials_by_breed']} trials"
              + (f"; {stats['trials_not_by_breed']} trials left out, posted without a full list of stakes"
                 if stats["trials_not_by_breed"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
