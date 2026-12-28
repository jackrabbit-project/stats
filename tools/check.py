"""Independently verify data/season.json against the archived snapshots.

build.py and this script derive the same numbers by different routes. If they
disagree, one of them has a bug — which is the point.

Usage:
    python tools/check.py                              # everything
    python tools/check.py --only wra,notra-whippets    # just these racing programs
    python tools/check.py --skip wra,notra-whippets    # everything but these

The weekly refresh checks the beta whippet programs on their own, so a
whippet guide that fails holds back only its own files.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from season import OPEN

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
SEASON = ROOT / "data" / "season.json"

PAGE_ENCODING = "cp1252"


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.checks = 0

    def expect(self, condition: bool, message: str) -> None:
        self.checks += 1
        if not condition:
            self.failures.append(message)

    def report(self) -> int:
        if self.failures:
            print(f"FAILED - {len(self.failures)} of {self.checks} checks:\n")
            for failure in self.failures:
                print(f"  - {failure}")
            return 1
        print(f"All {self.checks} checks passed.")
        return 0


def count_html_rows(path: Path) -> tuple[int, int]:
    """Count data rows and sections straight out of the HTML, ignoring parse.py.

    Deliberately crude: if the careful parser silently drops rows, a crude count
    is what catches it.
    """
    html = path.read_bytes().decode(PAGE_ENCODING)
    # Back up to the opening <tr of the first header row, or its own row is
    # left without a start tag and goes uncounted.
    marker = html.find('class="tableheader"')
    body = html[html.rfind("<tr", 0, marker):]
    # Split on every row tag, opening or closing, rather than matching
    # <tr>...</tr> pairs: ASFA sometimes leaves a hound's eight cells between
    # a header's </tr> and the next <tr>, with no row tag of their own, and a
    # browser still shows them as a row. The pair match skipped those rows,
    # exactly as parse.py did, so the check could not catch it.
    rows = re.split(r"</?tr\b[^>]*>", body, flags=re.IGNORECASE)

    sections = data_rows = 0
    for row in rows:
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
        if len(cells) != 8:
            continue
        text = [re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip() for c in cells]
        if "total competing" in " ".join(text).lower():
            sections += 1
        elif any(text):
            data_rows += 1
    return sections, data_rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify the published data.")
    parser.add_argument("--only", default="",
                        help="comma-separated racing programs to check on their own")
    parser.add_argument("--skip", default="",
                        help="comma-separated racing programs to leave out")
    args = parser.parse_args()
    only = [org for org in args.only.split(",") if org]
    skip = {org for org in args.skip.split(",") if org}
    known = [*RACING, "cwa", "nlcc"]
    unknown = sorted((set(only) | skip) - set(known))
    if unknown:
        print(f"Unknown program(s): {', '.join(unknown)}; "
              f"known: {', '.join(known)}", file=sys.stderr)
        return 2
    if only:
        check = Checker()
        for org in only:
            if org == "cwa":
                check_cwa(check)
            elif org == "nlcc":
                check_nlcc(check)
            else:
                check_racing(check, org)
        return check.report()

    if not SEASON.exists():
        print("data/season.json missing. Run tools/build.py first.", file=sys.stderr)
        return 1

    season = json.loads(SEASON.read_text(encoding="utf-8"))
    check = Checker()
    dogs = season["dogs"]

    # 1. Row counts survive the round trip from raw HTML to season.json.
    latest_html = SNAPSHOT_DIR / f"{season['as_of']}.html"
    html_sections, html_rows = count_html_rows(latest_html)
    check.expect(
        html_sections == len(season["sections"]),
        f"section count: HTML has {html_sections}, season.json has "
        f"{len(season['sections'])}",
    )
    check.expect(
        html_rows == season["stats"]["entries"],
        f"entry count: HTML has {html_rows}, season.json has "
        f"{season['stats']['entries']}",
    )

    # 2. Every hound belongs to a declared section, and section counts add up.
    by_section: dict[str, int] = {}
    for dog in dogs:
        by_section[dog["breed_slug"]] = by_section.get(dog["breed_slug"], 0) + 1
    for section in season["sections"]:
        check.expect(
            by_section.get(section["slug"], 0) == section["ranked"],
            f"{section['breed']}: section says {section['ranked']} ranked, "
            f"dogs list has {by_section.get(section['slug'], 0)}",
        )
        if section["total_competing"] is not None:
            check.expect(
                section["ranked"] <= section["total_competing"],
                f"{section['breed']}: {section['ranked']} ranked exceeds "
                f"{section['total_competing']} competing",
            )

    # 3. Percentiles are consistent with rank and the published denominator.
    for dog in dogs:
        if dog["percentile"] is None:
            check.expect(
                not dog["total_competing"] or dog["rank"] > dog["total_competing"],
                f"{dog['call_name']} ({dog['breed']}): percentile is null but "
                f"rank {dog['rank']} of {dog['total_competing']} is computable",
            )
            continue
        expected = round(100.0 * dog["rank"] / dog["total_competing"], 1)
        check.expect(
            dog["percentile"] == expected,
            f"{dog['call_name']} ({dog['breed']}): percentile "
            f"{dog['percentile']} != {expected}",
        )
        check.expect(
            0 < dog["percentile"] <= 100,
            f"{dog['call_name']} ({dog['breed']}): percentile out of range",
        )

    # 4. Rank 1 is always the best percentile within its section.
    for section in season["sections"]:
        members = [d for d in dogs if d["breed_slug"] == section["slug"]]
        scored = [d for d in members if d["percentile"] is not None]
        if scored:
            best = min(scored, key=lambda d: d["percentile"])
            check.expect(
                best["rank"] == 1,
                f"{section['breed']}: best percentile belongs to rank "
                f"{best['rank']}, not rank 1",
            )

    # 5. Season totals equal a naive re-sum over deduplicated hounds.
    # BOB and BIF cannot be won in the Singles stake or the LCI divisions
    # (Running Rules Ch. V §5(d), §10, §11), so they are credited only from
    # breed sections - see creditable() in build.py.
    def credit(dog: dict, stat: str) -> int:
        return dog[stat] if dog["is_breed"] else 0

    seen: dict[str, dict] = {}
    for dog in dogs:
        existing = seen.get(dog["hound_key"])
        if existing is None:
            record = dict(dog)
            record["bob"] = credit(dog, "bob")
            record["bif"] = credit(dog, "bif")
            seen[dog["hound_key"]] = record
        else:
            existing["points"] = max(existing["points"], dog["points"])
            existing["bob"] = max(existing["bob"], credit(dog, "bob"))
            existing["bif"] = max(existing["bif"], credit(dog, "bif"))
    unique = list(seen.values())

    # No aggregate may carry a BOB or BIF from a section that cannot award one.
    breed_only = {
        stat: sum(d[stat] for d in dogs if d["is_breed"]) for stat in ("bob", "bif")
    }
    for stat in ("bob", "bif"):
        check.expect(
            season["stats"][stat] == breed_only[stat],
            f"stats.{stat} is {season['stats'][stat]} but breed sections hold "
            f"{breed_only[stat]} - a non-breed section is being credited",
        )
    for region in season["regions"]:
        for stat in ("bob", "bif"):
            expected = sum(
                credit(d, stat) for d in unique if d["region"] == region["region"]
            )
            check.expect(
                region[stat] == expected,
                f"region {region['region']}: {stat} is {region[stat]}, "
                f"breed-only re-sum says {expected}",
            )

    for stat in ("points", "bob", "bif"):
        total = sum(d[stat] for d in unique)
        check.expect(
            season["stats"][stat] == total,
            f"stats.{stat}: season.json says {season['stats'][stat]}, "
            f"re-sum says {total}",
        )
    check.expect(
        season["stats"]["hounds_ranked"] == len(unique),
        f"stats.hounds_ranked: {season['stats']['hounds_ranked']} != {len(unique)}",
    )

    # 6. Owner aggregates match a re-sum, and no hound is double counted.
    owner_totals: dict[str, dict] = {}
    for dog in unique:
        for owner in dog["owners"]:
            # Aggregate by person ("entity"), not by name ("key") - one name
            # can cover two owners in different regions.
            record = owner_totals.setdefault(
                owner["entity"], {"hounds": 0, "points": 0, "bob": 0, "bif": 0}
            )
            record["hounds"] += 1
            for stat in ("points", "bob", "bif"):
                record[stat] += dog[stat]

    check.expect(
        len(owner_totals) == len(season["owners"]),
        f"owner count: {len(season['owners'])} in season.json, "
        f"{len(owner_totals)} recomputed",
    )
    for owner in season["owners"]:
        expected = owner_totals.get(owner["key"])
        if expected is None:
            check.expect(False, f"owner {owner['key']} not found in re-sum")
            continue
        for stat in ("hounds", "points", "bob", "bif"):
            check.expect(
                owner[stat] == expected[stat],
                f"owner {owner['name']}: {stat} is {owner[stat]}, "
                f"re-sum says {expected[stat]}",
            )

    # 7. Movement matches a direct diff of the two newest snapshots.
    if season["previous_as_of"]:
        prev = json.loads(
            (SNAPSHOT_DIR / f"{season['previous_as_of']}.json").read_text("utf-8")
        )
        before = {
            d["id"]: d for s in prev["sections"] for d in s["dogs"]
        }
        for dog in dogs:
            movement = dog["movement"]
            check.expect(movement is not None, f"{dog['id']}: movement missing")
            if movement is None:
                continue
            prior = before.get(dog["id"])
            if prior is None:
                check.expect(
                    movement["new"], f"{dog['id']}: absent before but not flagged new"
                )
            else:
                check.expect(
                    movement["rank_delta"] == prior["rank"] - dog["rank"],
                    f"{dog['id']}: rank_delta {movement['rank_delta']} != "
                    f"{prior['rank'] - dog['rank']}",
                )
                check.expect(
                    movement["points_delta"] == dog["points"] - prior["points"],
                    f"{dog['id']}: points_delta mismatch",
                )
    else:
        check.expect(
            all(d["movement"] is None for d in dogs),
            "only one snapshot exists but movement data is present",
        )

    # 8. Ids are unique.
    ids = [d["id"] for d in dogs]
    check.expect(len(ids) == len(set(ids)), "duplicate dog ids in season.json")

    # 9. Owner identity: one entity never spans two home regions, every owner
    #    mention on a hound resolves to a real owner record, and a split name
    #    really does have distinct regions.
    by_entity = {owner["key"]: owner for owner in season["owners"]}
    for dog in dogs:
        for owner in dog["owners"]:
            check.expect(
                owner["entity"] in by_entity,
                f"{dog['id']}: owner entity {owner['entity']} has no owner record",
            )
    for owner in season["owners"]:
        member_regions = {
            dog["region"]
            for dog in dogs
            for mention in dog["owners"]
            if mention["entity"] == owner["key"] and dog["region"] is not None
        }
        if owner["region"] is not None:
            check.expect(
                owner["region"] in member_regions or not member_regions,
                f"owner {owner['name']} is Region {owner['region']} but their "
                f"hounds carry {sorted(member_regions)}",
            )

    split_names: dict[str, list] = {}
    for owner in season["owners"]:
        split_names.setdefault(owner["owner_key"], []).append(owner)
    for owner_key, entities in split_names.items():
        if len(entities) == 1:
            continue
        regions = [e["region"] for e in entities]
        check.expect(
            len(regions) == len(set(regions)),
            f"{owner_key} is split into entities sharing a region: {regions}",
        )

    # 10. Owner merges (a bare surname into its initialed entity, a single
    #     initial into its household), re-derived from the raw snapshot where
    #     the pre-merge keys survive. The recorded merge set must equal a
    #     fresh computation of the rule — nothing merged that should not be,
    #     nothing left unmerged that qualifies.
    merges = season["review"].get("owner_merges", {})
    snap_path = ROOT / "data" / "snapshots" / f"{season['as_of']}.json"
    snapshot = json.loads(snap_path.read_text(encoding="utf-8"))
    raw_keys: set[str] = set()
    first_listed: dict[str, set] = {}
    for sec in snapshot["sections"]:
        for dog in sec["dogs"]:
            if not dog["owners"]:
                continue
            raw_keys.update(m["key"] for m in dog["owners"])
            if dog.get("region") is not None:
                first_listed.setdefault(
                    dog["owners"][0]["key"], set()).add(dog["region"])
    def initials_of(key: str) -> list[str]:
        return key.split("|", 1)[1].split(".") if "|" in key else []

    expected: dict[str, str] = {}
    for key in sorted(raw_keys):
        surname = key.split("|", 1)[0]
        initials = initials_of(key)
        if len(initials) > 1:
            continue
        if not initials:
            rivals = [k for k in raw_keys
                      if "|" in k and k.split("|", 1)[0] == surname]
        else:
            rivals = [k for k in raw_keys
                      if len(initials_of(k)) > 1 and k.split("|", 1)[0] == surname
                      and initials[0] in initials_of(k)]
        if len(rivals) == 1 and first_listed.get(key, set()) <= \
                first_listed.get(rivals[0], set()):
            expected[key] = rivals[0]
    check.expect(
        merges == expected,
        f"owner merges disagree with re-derivation: "
        f"recorded {merges}, expected {expected}",
    )
    merged_away = set(merges)
    check.expect(
        not any(m["key"] in merged_away for d in dogs for m in d["owners"]),
        "a merged owner key survived into season.json",
    )
    check.expect(
        all(len({m["key"] for m in d["owners"]}) == len(d["owners"]) for d in dogs),
        "a hound lists the same owner entity twice",
    )

    # The points history behind each hound's chart: one [points, rank] per
    # standings update of the season (null where unlisted), re-read from the
    # parsed snapshots, the last one this standings' own figures.
    history_path = ROOT / "data" / "season-history.json"
    check.expect(history_path.exists(), "data/season-history.json missing; run tools/build.py")
    if history_path.exists():
        history = json.loads(history_path.read_text(encoding="utf-8"))
        parsed = sorted((json.loads(p.read_text(encoding="utf-8"))
                         for p in (ROOT / "data" / "snapshots").glob("*.json")),
                        key=lambda snap: snap["as_of"])
        parsed = [snap for snap in parsed if snap["season"] == season["season"]]
        check.expect(history["snapshots"] == [snap["as_of"] for snap in parsed],
                     "season-history.json: its updates are not the season's snapshots")
        check.expect(set(history["hounds"]) == {d["id"] for d in dogs},
                     "season-history.json: its hounds are not the ranked hounds")
        listed = [{dog["id"]: [dog["points"], dog["rank"]]
                   for section in snap["sections"] for dog in section["dogs"]} for snap in parsed]
        # A re-spelled hound: at each update before its current name, the
        # name ASFA printed then, found in the same breed, under an id that
        # never appears alongside or after the current one.
        by_name = [{(dog["id"].rsplit("--", 1)[1], dog["registered_name"]): dog["id"]
                    for section in snap["sections"] for dog in section["dogs"]} for snap in parsed]
        printed = history.get("printed", {})
        check.expect(set(printed) <= set(history["hounds"]),
                     "season-history.json: a printed name for a hound it does not list")
        check.expect(set(history.get("revised", {})) <= set(history["hounds"]),
                     "season-history.json: a lowered total for a hound it does not list")
        for d in dogs:
            series = history["hounds"].get(d["id"], [])
            names = printed.get(d["id"]) or [None] * len(parsed)
            breed = d["id"].rsplit("--", 1)[1]
            expected, old_ids = [], set()
            for i, by_id in enumerate(listed):
                old = by_name[i].get((breed, names[i])) if names[i] else None
                if old:
                    old_ids.add(old)
                expected.append(by_id.get(old) if old else by_id.get(d["id"]))
            check.expect(series == expected,
                         f"season-history.json: {d['id']} disagrees with the snapshots")
            check.expect(bool(series) and series[-1] == [d["points"], d["rank"]],
                         f"season-history.json: {d['id']}'s last update is not its current standing")
            if any(names):
                current_from = next(i for i, by_id in enumerate(listed) if d["id"] in by_id)
                check.expect(d["id"] not in old_ids and all(
                    old not in listed[i] for old in old_ids for i in range(current_from, len(listed))),
                    f"season-history.json: {d['id']} is joined to a name still listed beside it")
                check.expect(all(names[i] is None for i in range(current_from, len(listed))),
                             f"season-history.json: {d['id']} has a printed name after its current one")
            # ASFA's totals run up through the season, but ASFA corrects
            # results: a total lower than at the update before is ASFA's
            # revision (the series above is already held to the archived
            # pages) and must be on the record in "revised", date and both
            # totals. Never across a re-spelling, where a drop would mean two
            # different hounds were joined.
            shown = [(history["snapshots"][i], entry[0], names[i]) for i, entry in enumerate(series) if entry]
            drops = [[when, before, after]
                     for (_, before, _), (when, after, _) in zip(shown, shown[1:]) if after < before]
            check.expect(history.get("revised", {}).get(d["id"], []) == drops,
                         f"season-history.json: {d['id']}'s lowered totals {drops} are not what "
                         f"'revised' records ({history.get('revised', {}).get(d['id'])})")
            check.expect(not any(after < before and (old_name is None) != (new_name is None)
                                 for (_, before, old_name), (_, after, new_name) in zip(shown, shown[1:])),
                         f"season-history.json: {d['id']}'s total drops where its name changes")

    check_trials(check)
    check_season(check)
    check_events(check)
    check_akc(check)
    check_places(check)
    check_same_clubs(check)
    check_nationals(check)
    check_participation(check)
    check_titles(check)
    for org in RACING:
        if org not in skip:
            check_racing(check, org)
    check_singles(check)
    if "cwa" not in skip:
        check_cwa(check)
    if "nlcc" not in skip:
        check_nlcc(check)
    return check.report()


def check_nlcc(check: Checker) -> None:
    """Verify data/nlcc.json against the newest NLCC snapshot: every hound
    and meeting as the records keep them, each win percentage the records'
    own wins over courses, the ranking and totals re-derived, and nothing
    personal in the feed."""
    import datetime as dt

    path = ROOT / "data" / "nlcc.json"
    snapshot_dir = ROOT / "data" / "nlcc" / "snapshots"
    if not path.exists():
        check.expect(False, "data/nlcc.json missing - run tools/nlcc.py")
        return
    feed = json.loads(path.read_text(encoding="utf-8"))
    snapshots = sorted(snapshot_dir.glob("*.json"))
    check.expect(bool(snapshots), "nlcc: no snapshot under data/nlcc/snapshots")
    if not snapshots:
        return
    check.expect(feed["snapshots"] == [p.stem for p in snapshots], "nlcc: feed.snapshots does not list the snapshots")
    snapshot = json.loads(snapshots[-1].read_text(encoding="utf-8"))
    check.expect(feed["as_of"] == snapshot["as_of"] == snapshots[-1].stem,
                 "nlcc: the feed is not built from the newest snapshot")
    check.expect(feed["meetings"] == snapshot["meetings"], "nlcc: meetings differ from the snapshot")
    fields = ("breed", "call_name", "first_meeting", "meets", "latest_meeting",
              "courses", "wins", "losses", "draws", "win_pct")
    check.expect([{k: d[k] for k in fields} for d in feed["dogs"]] == snapshot["dogs"],
                 "nlcc: hounds differ from the snapshot")

    as_of = dt.date.fromisoformat(feed["as_of"])
    codes = {m["code"]: m["date"] for m in feed["meetings"]}
    check.expect(len(codes) == len(feed["meetings"]), "nlcc: a meeting number repeats")
    for m in feed["meetings"]:
        check.expect(re.fullmatch(r"\d{4}-\d{2}", m["code"]) is not None and m["date"]
                     and m["date"][:4] in (m["code"][:4], str(int(m["code"][:4]) + 1))
                     and dt.date.fromisoformat(m["date"]) <= as_of,
                     f"nlcc: meeting {m['code']} dated {m['date']}")
    min_courses = feed["min_courses"]
    ids = set()
    for d in feed["dogs"]:
        label = f"nlcc: {d['call_name']} ({d['breed']})"
        check.expect(d["id"] not in ids, f"{label}: id {d['id']} repeats")
        ids.add(d["id"])
        check.expect(d["latest_meeting"] is None or d["latest_meeting"] in codes,
                     f"{label}: latest meeting {d['latest_meeting']} is not a meeting")
        check.expect(d["latest_date"] == codes.get(d["latest_meeting"]), f"{label}: latest date")
        check.expect(d["first_meeting"] is None or dt.date.fromisoformat(d["first_meeting"]) <= as_of,
                     f"{label}: first meeting after the records")
        if d["courses"]:
            check.expect(d["win_pct"] is not None and abs(d["win_pct"] - (d["wins"] or 0) / d["courses"]) < 1e-6,
                         f"{label}: win % {d['win_pct']} is not wins over courses")
        else:
            check.expect(d["win_pct"] in (None, 0), f"{label}: win % without courses")

    # The ranking: hounds with min_courses courses or more, by win
    # percentage as shown, ties sharing a rank.
    eligible = [d for d in feed["dogs"] if (d["courses"] or 0) >= min_courses and d["win_pct"] is not None]
    shown = sorted({round(d["win_pct"], 6) for d in eligible}, reverse=True)
    for d in feed["dogs"]:
        if d in eligible:
            expected = 1 + sum(1 for e in eligible if round(e["win_pct"], 6) > round(d["win_pct"], 6))
            check.expect(d["rank"] == expected, f"nlcc: {d['call_name']} ranked {d['rank']}, expected {expected}")
            in_breed = 1 + sum(1 for e in eligible if e["breed"] == d["breed"]
                               and round(e["win_pct"], 6) > round(d["win_pct"], 6))
            check.expect(d["rank_breed"] == in_breed,
                         f"nlcc: {d['call_name']} ranked {d['rank_breed']} in {d['breed']}, expected {in_breed}")
        else:
            check.expect(d["rank"] is None and d["rank_breed"] is None,
                         f"nlcc: {d['call_name']} ranked with {d['courses']} courses")
    check.expect(bool(shown) or not eligible, "nlcc: no ranking")

    by_breed = {}
    for d in feed["dogs"]:
        b = by_breed.setdefault(d["breed"], {"hounds": 0, "ranked": 0, "leaders": []})
        b["hounds"] += 1
        b["ranked"] += d in eligible
        if d["rank_breed"] == 1:
            b["leaders"].append(d["id"])
    check.expect([b["breed"] for b in feed["breeds"]] == sorted(by_breed), "nlcc: breeds out of order")
    for b in feed["breeds"]:
        expected = by_breed.get(b["breed"], {})
        check.expect(all(b[k] == expected.get(k) for k in ("hounds", "ranked", "leaders"))
                     and "win_pct" not in b,
                     f"nlcc: breed {b['breed']} totals")
    stats = feed["stats"]
    check.expect(stats["hounds"] == len(feed["dogs"]) and stats["breeds"] == len(by_breed)
                 and stats["meetings"] == len(feed["meetings"])
                 and stats["clubs"] == len({m["club"] for m in feed["meetings"]})
                 and stats["courses"] == sum(d["courses"] or 0 for d in feed["dogs"])
                 and stats["wins"] == sum(d["wins"] or 0 for d in feed["dogs"])
                 and stats["hounds_ranked"] == len(eligible),
                 "nlcc: stats disagree with the hounds and meetings")
    body = path.read_text(encoding="utf-8")
    for name, pattern in (("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
                          ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}|\b\d{3}[-.]\d{3}[-.]\d{4}\b")):
        check.expect(not re.search(pattern, body), f"nlcc: the feed carries an {name}")


_TRIAL_HEADING_RE = re.compile(r"([A-Z][A-Za-z&.,' -]+?)\s+([A-Z][a-z]{2} \d{2}, \d{4})\s+[^:]*$")


def copied_trial_blocks(raw_dir: Path, months: list[str]) -> dict[str, set[int]]:
    """Results blocks that are a copy of a trial an earlier month's page
    already gives, by month, as indexes into the page split at "Entry: N".

    ASFA sometimes leaves a trial's results on a second page (the October
    31, 2026 trials sit at the foot of November's page as well as on
    October's). A trial counts once: on a later page, a block headed with
    the club, date and Entry of a block on an earlier page is the copy.
    """
    copies: dict[str, set[int]] = {}
    earlier: set[tuple[str, str, str]] = set()
    for month in months:
        page = raw_dir / f"{month}.html"
        copies[month] = set()
        if not page.exists():
            continue
        flat = page.read_bytes().decode("cp1252", errors="replace")
        flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", flat).replace("&nbsp;", " "))
        parts = re.split(r"Entry:\s*(\d+)", flat)
        here: set[tuple[str, str, str]] = set()
        for idx in range(1, len(parts) - 1, 2):
            if "Judge" not in parts[idx + 1]:
                continue
            head = _TRIAL_HEADING_RE.search(parts[idx - 1][-160:])
            if not head:
                continue
            key = (" ".join(head.group(1).upper().split()[-3:]), head.group(2), parts[idx])
            if key in earlier:
                copies[month].add(idx)
            else:
                here.add(key)
        earlier |= here
    return copies


class PageLabels(HTMLParser):
    """Where "#label" links land on a page, by a browser's rule: the first
    element with that id, else the first <a name>. A text link
    ("#label:~:text=words,-following words") lands on the words instead."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.words: list[str] = []
        self.ids: dict[str, int] = {}
        self.names: dict[str, int] = {}
        self.unread = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.unread = tag in ("script", "style")
        found = dict(attrs)
        if found.get("id"):
            self.ids.setdefault(found["id"], len(self.words))
        if tag == "a" and found.get("name"):
            self.names.setdefault(found["name"], len(self.words))

    def handle_endtag(self, tag):
        self.unread = False

    def handle_data(self, data):
        if not self.unread:
            self.words.extend(data.split())

    def lands(self, fragment: str) -> str | None:
        """The text a reader sees from where the link lands."""
        label, _, directive = fragment.partition(":~:text=")
        if directive:
            words, _, following = directive.partition(",-")
            wanted = f"{unquote(words)} {unquote(following)}".split()
            hits = [i for i in range(len(self.words)) if self.words[i:i + len(wanted)] == wanted]
            if len(hits) != 1:
                return None
            # The words close the heading; the trial's date opens it.
            start = next((i for i in range(hits[0], max(hits[0] - 40, 0), -1)
                          if re.fullmatch(r"[A-Z][a-z]{2}", self.words[i])
                          and re.fullmatch(r"\d{2},", self.words[i + 1])), None)
        else:
            start = self.ids.get(unquote(label), self.names.get(unquote(label)))
        return None if start is None else " ".join(self.words[start:start + 60])


def check_trial_breakdowns(check: Checker, trials: dict, raw_dir: Path) -> None:
    """The trials page's figures: each trial's link to its own results, its
    entries by stake, and the season by month, state, stake and club, all
    re-derived here from the trial rows and the archived pages."""
    from datetime import date

    from trials import SECTION_PROGRAM, SECTIONS, section_name

    rows = trials["trials"]

    # Each trial's link opens at its own results: what a reader sees where a
    # browser lands is headed with the trial's date and Entry figure.
    month_pages: dict[str, PageLabels] = {}
    unlinked = 0
    for row in rows:
        month = row["date"][:7]
        url, _, fragment = row.get("results_url", "").partition("#")
        named = f"{row['date']} {row['club_raw']}"
        check.expect(url == f"https://www.asfa.org/trial/index{month[5:7]}{month[2:4]}.html",
                     f"{named}: results link {row.get('results_url')!r}")
        if month not in month_pages:
            page = raw_dir / f"{month}.html"
            month_pages[month] = PageLabels(
                page.read_bytes().decode("cp1252", errors="replace") if page.exists() else "")
        if not fragment:
            # No label on ASFA's page reaches this trial; the link opens the
            # month's page at its list of trials.
            unlinked += 1
            continue
        heading = month_pages[month].lands(fragment)
        when = date.fromisoformat(row["date"]).strftime("%b %d, %Y")
        entry = re.search(r"Entry:\s*(\d+)", heading or "")
        # A trial whose flights outnumber ASFA's printed Entry counts the
        # hounds listed and keeps the printed figure as entry_printed.
        printed = row.get("entry_printed", row["entries"])
        dated = re.search(r"[A-Z][a-z]{2} \d{2}, \d{4}", heading or "")
        check.expect(
            dated is not None and dated.group(0) == when and entry is not None and int(entry.group(1)) == printed,
            f"{named}: '#{fragment}' opens at {(heading or 'nothing')[:90]!r}, not {when} with Entry {printed}")
        if "entry_printed" in row:
            check.expect(
                row["entries"] > row["entry_printed"] and row["by_program"]["absent"] == 0,
                f"{named}: entries {row['entries']} kept over printed "
                f"{row['entry_printed']} without more hounds in the flights")
    if unlinked:
        print(f"  {unlinked} trial link(s) open the month's page, not the trial: ASFA's page has no label for them")

    # No two trials open at the same results.
    for link, count in Counter(row["results_url"] for row in rows if "#" in row["results_url"]).items():
        check.expect(count == 1, f"{count} trials link to {link}")

    # Each trial's stakes add up to its program split.
    for row in rows:
        by_breed = row.get("by_breed", {})
        check.expect(all(isinstance(v, int) and v > 0 for v in by_breed.values()),
                     f"{row['date']} {row['club_raw']}: stake counts {by_breed}")
        for program in ("breed", "singles", "lci"):
            total = sum(v for k, v in by_breed.items() if SECTION_PROGRAM.get(k, "breed") == program)
            check.expect(total == row["by_program"][program],
                         f"{row['date']} {row['club_raw']}: {program} stakes sum to {total}, "
                         f"the program split says {row['by_program'][program]}")
    check.expect(
        trials["unmatched_sections"] == sorted({k for r in rows for k in r["by_breed"]} - set(SECTIONS)),
        f"unmatched_sections {trials['unmatched_sections']} is not the stakes outside ASFA's list")

    # The season by stake, re-derived by the Entry-split route: the flat page
    # cut at its Entry: markers, each heading resolved to its stake.
    token_re = re.compile(
        r"(LCI (?:LARGE|SMALL|SIGHTHOUND MIX))"
        r"|([A-Z][A-Z &().'-]{2,40}?)\s+Judges?:"
        r"|Flight [A-Z]\((\d+)")
    derived: dict[str, int] = {}
    copies = copied_trial_blocks(raw_dir, trials["months"])
    for month in trials["months"]:
        page = raw_dir / f"{month}.html"
        if not page.exists():
            continue
        flat = page.read_bytes().decode("cp1252", errors="replace")
        flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", flat).replace("&nbsp;", " "))
        parts = re.split(r"Entry:\s*(\d+)", flat)
        for idx in range(1, len(parts) - 1, 2):
            block = parts[idx + 1]
            if "Judge" not in block or idx in copies[month]:
                continue
            stake = None
            tokens = list(token_re.finditer(block))
            for k, token in enumerate(tokens):
                lci, header, flight = token.groups()
                if lci or header:
                    stake = section_name(lci or header)
                elif flight and stake:
                    stop = tokens[k + 1].start() if k + 1 < len(tokens) else len(block)
                    placed = len(re.findall(r"(?:^|\s)\d{1,2}\.\s", block[token.end():stop]))
                    derived[stake] = derived.get(stake, 0) + max(int(flight), placed)
    listed = {b["breed"]: b for b in trials["by_breed"]}
    check.expect(set(listed) == set(derived),
                 f"by_breed lists {sorted(set(listed) ^ set(derived))} differently from the Entry-split re-derivation")
    for name, entries in derived.items():
        if name in listed:
            check.expect(listed[name]["entries"] == entries,
                         f"by_breed {name}: trials.json says {listed[name]['entries']}, Entry-split says {entries}")

    def ranks_ok(items: list[dict], field: str, label: str) -> None:
        values = sorted((i[field] for i in items), reverse=True)
        for item in items:
            want = values.index(item[field]) + 1
            check.expect(item["rank"] == want, f"{label}: rank {item['rank']} for {item[field]}, want {want}")

    # The season by stake, by month, by state and by club, from the rows.
    stakes: dict[str, list[int]] = {}
    for row in rows:
        for name, n in row["by_breed"].items():
            stakes.setdefault(name, []).append(n)
    for name, counts in stakes.items():
        b = listed.get(name)
        check.expect(
            b is not None and (b["trials"], b["entries"], b["largest"]) == (len(counts), sum(counts), max(counts))
            and b["average_entry"] == round(sum(counts) / len(counts), 1)
            and b["program"] == SECTION_PROGRAM.get(name, "breed") and b["known"] == (name in SECTIONS),
            f"by_breed {name}: {b} does not re-derive from the trial rows")
    ranks_ok(trials["by_breed"], "entries", "by_breed")

    check.expect([m["month"] for m in trials["by_month"]] == trials["months"],
                 "by_month does not cover the published months")
    for m in trials["by_month"]:
        in_month = [r for r in rows if r["date"].startswith(m["month"])]
        entries = sum(r["entries"] for r in in_month)
        want = (len(in_month), entries, *(sum(r["by_program"][p] for r in in_month) for p in ("breed", "singles", "lci", "absent")))
        got = (m["trials"], m["entries"], m["breed"], m["singles"], m["lci"], m["absent"])
        check.expect(want == got, f"by_month {m['month']}: {got}, re-derived {want}")
        check.expect(m["average_entry"] == (round(entries / len(in_month), 1) if in_month else None),
                     f"by_month {m['month']} average {m['average_entry']}")

    from events import US_STATES

    states: dict = {}
    for row in rows:
        check.expect(
            row["state"] is None or row["state"] in US_STATES or row["location"].endswith("CAN"),
            f"{row['date']} {row['club_raw']}: state {row['state']!r} from {row['location']!r}")
        states.setdefault(row["state"], []).append(row)
    check.expect(len(states) == len(trials["by_state"]), "by_state lists a different set of states")
    for s in trials["by_state"]:
        mine = states.get(s["state"], [])
        entries = sum(r["entries"] for r in mine)
        want = (len(mine), entries, max((r["entries"] for r in mine), default=0), len({r["club_slug"] for r in mine}))
        check.expect((s["trials"], s["entries"], s["largest"], s["clubs"]) == want
                     and mine and s["average_entry"] == round(entries / len(mine), 1),
                     f"by_state {s['state']}: {s} re-derives as {want}")
    ranks_ok(trials["by_state"], "entries", "by_state")

    clubs: dict = {}
    for row in rows:
        clubs.setdefault(row["club_slug"], []).append(row["entries"])
    for c in trials["by_club"]:
        mine = clubs.get(c["slug"], [])
        check.expect(
            mine and (c["trials"], c["entries"], c["largest"]) == (len(mine), sum(mine), max(mine))
            and c["average_entry"] == round(sum(mine) / len(mine), 1),
            f"by_club {c['club']}: {c} does not re-derive from the trial rows")
    ranks_ok(trials["by_club"], "entries", "by_club")


def check_trials(check: Checker) -> None:
    """Verify data/trials.json against the archived monthly pages."""
    path = ROOT / "data" / "trials.json"
    if not path.exists():
        check.expect(False, "data/trials.json missing - run tools/trials.py")
        return

    trials = json.loads(path.read_text(encoding="utf-8"))
    rows = trials["trials"]

    # Crude count straight out of the raw HTML, independent of trials.py.
    # Every trial has an "Entry: N" in the summary table and again atop its
    # results block, so a page's trials are its Entry markers less its
    # summary rows: right even where the summary table is another month's
    # (October 2026 opened with September's), and each page's trials are
    # the ones dated in its month.
    raw_dir = ROOT / "data" / "trials" / "raw"
    # A trial ASFA also left on a later month's page counts once, where it
    # first appears.
    copies = copied_trial_blocks(raw_dir, trials["months"])
    counted = 0
    for month in trials["months"]:
        page = raw_dir / f"{month}.html"
        if not page.exists():
            check.expect(False, f"archived page missing: {page.name}")
            continue
        html = page.read_bytes().decode("cp1252", errors="replace")
        summary = 0
        for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.DOTALL | re.I):
            if not re.search(r'href="#R\d[^"]*"', tr):  # typos too ("#R1-")
                continue
            cells = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.DOTALL | re.I)
            if len(cells) == 2 and re.search(r"Entry:\s*\d+", cells[1]):
                summary += 1
        flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html).replace("&nbsp;", " "))
        blocks = len(re.findall(r"Entry:\s*\d+", flat)) - summary - len(copies[month])
        counted += blocks
        dated = sum(1 for r in rows if r["date"].startswith(month))
        check.expect(blocks == dated,
                     f"{month}: {blocks} results blocks on the archived page, {dated} trials dated that month")
    check.expect(
        counted == len(rows),
        f"trial count: raw HTML has {counted}, trials.json has {len(rows)}",
    )

    check.expect(
        trials["stats"]["entries"] == sum(r["entries"] for r in rows),
        "trials stats.entries does not match a re-sum of the trial rows",
    )

    # Region and club aggregates must re-sum exactly.
    for bucket, key in (("by_region", "region"), ("by_club", "club_slug")):
        totals: dict = {}
        for row in rows:
            totals[row[key]] = totals.get(row[key], 0) + row["entries"]
        for entry in trials[bucket]:
            lookup = entry["region"] if bucket == "by_region" else entry["slug"]
            check.expect(
                entry["entries"] == totals.get(lookup),
                f"{bucket} {lookup}: {entry['entries']} != re-sum "
                f"{totals.get(lookup)}",
            )

    # Program split: each trial's flights plus its absentees equal its Entry
    # figure, and the season totals re-derive by a different route — splitting
    # the flat page at its Entry: markers instead of the detail anchors
    # trials.py walks.
    derived = {"breed": 0, "singles": 0, "lci": 0}
    token_re = re.compile(
        r"(LCI (?:LARGE|SMALL|SIGHTHOUND MIX))"
        r"|([A-Z][A-Z &().'-]{2,40}?)\s+Judges?:"
        r"|Flight [A-Z]\((\d+)")
    for month in trials["months"]:
        page = raw_dir / f"{month}.html"
        if not page.exists():
            continue
        flat = page.read_bytes().decode("cp1252", errors="replace")
        flat = re.sub(r"<[^>]+>", " ", flat).replace("&nbsp;", " ")
        flat = re.sub(r"\s+", " ", flat)
        parts = re.split(r"Entry:\s*(\d+)", flat)
        for idx in range(1, len(parts) - 1, 2):
            block = parts[idx + 1]
            if "Judge" not in block or idx in copies[month]:
                continue
            program = "breed"
            tokens = list(token_re.finditer(block))
            for k, token in enumerate(tokens):
                lci, header, flight = token.groups()
                if lci:
                    program = "lci"
                elif header:
                    program = ("singles" if "SINGLE" in header
                               else "lci" if "LCI" in header else "breed")
                elif flight:
                    # A flight is never smaller than the placings under it
                    # (ASFA once printed "(0)" above a first place).
                    stop = (tokens[k + 1].start() if k + 1 < len(tokens)
                            else len(block))
                    placed = len(re.findall(r"(?:^|\s)\d{1,2}\.\s",
                                            block[token.end():stop]))
                    derived[program] += max(int(flight), placed)
    for key in ("breed", "singles", "lci"):
        check.expect(
            trials["stats"]["by_program"][key] == derived[key],
            f"by_program.{key}: trials.json says "
            f"{trials['stats']['by_program'][key]}, Entry-split re-derivation "
            f"says {derived[key]}",
        )
    for row in rows:
        split = row["by_program"]
        check.expect(
            all(v >= 0 for v in split.values())
            and sum(split.values()) == row["entries"],
            f"{row['date']} {row['club_raw']}: program split {split} does not "
            f"reconcile with Entry {row['entries']}",
        )
    for key in ("breed", "singles", "lci", "absent"):
        check.expect(
            trials["stats"]["by_program"][key]
            == sum(r["by_program"][key] for r in rows),
            f"stats.by_program.{key} does not re-sum from the trial rows",
        )

    check_trial_breakdowns(check, trials, raw_dir)

    # Every trial is either assigned a region or openly unassigned.
    for row in rows:
        if row["region"] is None:
            check.expect(
                row["club_raw"] in trials["unmatched_clubs"],
                f"{row['club_raw']} has no region but is not listed as unmatched",
            )
        else:
            check.expect(
                1 <= row["region"] <= 10,
                f"{row['club_raw']}: region {row['region']} out of range",
            )

    # The club listing must carry no liaison contact data.
    clubs_path = ROOT / "data" / "clubs.json"
    if clubs_path.exists():
        text = clubs_path.read_text(encoding="utf-8")
        for label, pattern in (
            ("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
            ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}"),
            ("street address", r"\b\d+\s+\w+\s+(?:Street|St|Road|Rd|Drive|Dr|"
                              r"Avenue|Ave|Lane|Ln|Court|Ct|Place|Pl|Circle)\b"),
        ):
            found = re.findall(pattern, text, re.IGNORECASE)
            # The source_url and note field legitimately contain neither.
            check.expect(
                not found,
                f"data/clubs.json contains a {label}: {found[:2]} - the club "
                f"listing's contact columns must never be extracted",
            )


def check_events(check: Checker) -> None:
    """Verify data/events.json against the archived schedule page."""
    path = ROOT / "data" / "events.json"
    if not path.exists():
        check.expect(False, "data/events.json missing - run tools/events.py")
        return

    feed = json.loads(path.read_text(encoding="utf-8"))
    events = feed["events"]

    # Crude row count straight from the newest archived page: 13-cell rows whose
    # day cells hold at least one number, skipping the weekday header strips.
    raw_dir = ROOT / "data" / "events" / "raw"
    pages = sorted(raw_dir.glob("*.html"))
    if not pages:
        check.expect(False, "no archived schedule page under data/events/raw/")
        return
    html = pages[-1].read_bytes().decode("cp1252", errors="replace")
    counted = 0
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.DOTALL | re.I):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.DOTALL | re.I)
        if len(cells) != 13:
            continue
        days = [re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip()
                for c in cells[0:7]]
        days = [d for d in days if d]
        if days and all(re.fullmatch(r"\d{1,2}", d) for d in days):
            counted += 1
    check.expect(
        counted == len(events),
        f"event count: raw HTML has {counted}, events.json has {len(events)}",
    )

    check.expect(
        feed["stats"]["events"] == len(events)
        and feed["stats"]["cancelled"] == sum(1 for e in events if e["cancelled"])
        and feed["stats"]["with_premium"] == sum(1 for e in events if e["premium_url"]),
        "events stats do not re-sum from the rows",
    )

    iso = re.compile(r"\d{4}-\d{2}-\d{2}$")
    for event in events:
        tag = f"{event['start']} {event['initials']}"
        check.expect(
            bool(iso.match(event["start"])) and bool(iso.match(event["end"]))
            and event["start"] <= event["end"],
            f"{tag}: bad date range {event['start']}..{event['end']}",
        )
        check.expect(
            event["region"] is None or 1 <= event["region"] <= 10,
            f"{tag}: region {event['region']} out of range",
        )
        check.expect(
            event["state"] is None or re.fullmatch(r"[A-Z]{2}", event["state"]) is not None,
            f"{tag}: state {event['state']!r} is not a 2-letter code",
        )
        check.expect(
            event["premium_url"] is None
            or event["premium_url"].startswith("https://www.asfa.org/"),
            f"{tag}: premium URL off-site: {event['premium_url']}",
        )
        check.expect(
            event["club"] != "" and event["initials"] != "",
            f"{tag}: empty club",
        )

    # An inferred premium is only legitimate when a same-club, same-state
    # neighbour within one day carries that exact URL natively.
    from datetime import date as _date
    for event in events:
        if not event.get("premium_inferred"):
            continue
        tag = f"{event['start']} {event['initials']}"
        native = [
            s for s in events
            if s is not event
            and s["initials"] == event["initials"]
            and s["state"] == event["state"]
            and s["premium_url"] == event["premium_url"]
            and not s.get("premium_inferred")
            and (
                abs((_date.fromisoformat(s["start"])
                     - _date.fromisoformat(event["end"])).days) <= 1
                or abs((_date.fromisoformat(event["start"])
                        - _date.fromisoformat(s["end"])).days) <= 1
            )
        ]
        check.expect(
            bool(native),
            f"{tag}: inferred premium has no adjacent native source",
        )

    # Every unmatched abbreviation must still appear as its own club name -
    # shown as published, never guessed into a different club.
    names = {e["initials"]: e["club"] for e in events}
    for initials in feed["unmatched_initials"]:
        check.expect(
            names.get(initials) == initials,
            f"unmatched {initials} was renamed to {names.get(initials)!r}",
        )

    # The privacy rule extends to the schedule feed.
    text = path.read_text(encoding="utf-8")
    for label, pattern in (
        ("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
        ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}"),
    ):
        found = re.findall(pattern, text, re.IGNORECASE)
        check.expect(
            not found,
            f"data/events.json contains a {label}: {found[:2]}",
        )


def _akc_rank(rows: list[dict], field: str) -> None:
    """RANK() as a spreadsheet does it: ties share a rank, the next skips."""
    ordered = sorted((r for r in rows if r.get(field) is not None), key=lambda r: -r[field])
    previous, rank = None, 0
    for position, row in enumerate(ordered, 1):
        if row[field] != previous:
            rank, previous = position, row[field]
        row["_rank"] = rank
    for row in rows:
        row.setdefault("_rank", None)


def check_places(check: Checker) -> None:
    """data/places.json, the maps' town positions: every town on the AKC and
    ASFA trials pages placed or listed as unplaced, every position inside
    its own state's or province's outline, the aliases and state middles
    the ones tools/places.py holds."""
    import re as _re

    from places import TOWN_ALIASES, in_region, load_regions, towns_in_data

    path = ROOT / "data" / "places.json"
    if not path.exists():
        check.expect(False, "data/places.json missing - run tools/places.py")
        return
    places = json.loads(path.read_text(encoding="utf-8"))
    regions = load_regions()
    check.expect(places.get("aliases") == dict(sorted(TOWN_ALIASES.items())),
                 "places: the aliases are not tools/places.py's TOWN_ALIASES")
    check.expect(all(a.rsplit(", ", 1)[1] == b.rsplit(", ", 1)[1] for a, b in TOWN_ALIASES.items()),
                 "places: an alias moves a venue to another state")
    check.expect(places.get("middles") == {code: regions[code]["middle"] for code in sorted(regions)},
                 "places: the state middles are not Natural Earth's")
    for town, position in places.get("towns", {}).items():
        state = town.rsplit(", ", 1)[-1]
        ok = (_re.match(r"^[^,]+, [A-Z]{2}$", town) and state in regions and isinstance(position, list)
              and len(position) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in position))
        check.expect(bool(ok), f"places: unreadable town {town!r}: {position!r}")
        if ok:
            check.expect(in_region(position, regions[state]), f"places: {town} at {position} is outside {state}")
    used = towns_in_data()
    missing = sorted(used - set(places.get("towns", {})))
    check.expect(sorted(places.get("unplaced", {})) == missing,
                 f"places: towns not placed {missing}, listed as unplaced {sorted(places.get('unplaced', {}))}"
                 " - run tools/places.py")


def check_same_clubs(check: Checker) -> None:
    """data/asfa-akc-clubs.json, the AKC tags beside ASFA clubs: rebuilt from
    ASFA's club listing and the AKC feed, and each AKC ID the one AKC's
    events carry for that club."""
    from same_clubs import SAME_CLUBS, build, same_name

    path = ROOT / "data" / "asfa-akc-clubs.json"
    if not path.exists():
        check.expect(False, "data/asfa-akc-clubs.json missing - run tools/same_clubs.py")
        return
    same = json.loads(path.read_text(encoding="utf-8"))
    check.expect(same == build(), "asfa-akc-clubs.json is not what tools/same_clubs.py builds from the current data")
    akc = json.loads((ROOT / "data" / "akc.json").read_text(encoding="utf-8"))
    ids = {c["club"]: c.get("club_id") for c in akc["rankings"]["clubs"]}
    listing = {c["slug"]: c["name"] for c in json.loads((ROOT / "data" / "clubs.json").read_text(encoding="utf-8"))["clubs"]}
    check.expect(same.get("club_url") == akc["source"].get("club_url") and same.get("akc_collected") == akc["collected"],
                 "asfa-akc-clubs.json: its club page address or AKC date is not the AKC feed's")
    linked = [c["akc"] for c in same.get("clubs", {}).values()]
    check.expect(len(linked) == len(set(linked)), "asfa-akc-clubs.json: an AKC club is linked to two ASFA clubs")
    for slug, club in same.get("clubs", {}).items():
        check.expect(listing.get(slug) == club["asfa"], f"asfa-akc-clubs.json: {slug} is not {club['asfa']} in ASFA's listing")
        check.expect(ids.get(club["akc"]) == club["akc_club_id"] and isinstance(club["akc_club_id"], int),
                     f"asfa-akc-clubs.json: {club['asfa']}: AKC ID {club['akc_club_id']}, AKC's events {ids.get(club['akc'])}")
        check.expect((club["how"] == "same name" and same_name(club["asfa"]) == same_name(club["akc"]))
                     or (club["how"] == "listed" and SAME_CLUBS.get(club["asfa"]) == club["akc"]),
                     f"asfa-akc-clubs.json: {club['asfa']} -> {club['akc']} is neither the same name nor listed")


def check_nationals(check: Checker) -> None:
    """data/nationals.json, the trials the breed maps leave out: rebuilt from
    the current data, and checked against the feeds by another route: every
    held national on ASFA's schedule, the II and the AKC National are on it,
    each AKC event listed by hand is that club's, and nothing else is."""
    from nationals import AKC_NATIONALS, CLUB_SPECIALTIES, build

    path = ROOT / "data" / "nationals.json"
    if not path.exists():
        check.expect(False, "data/nationals.json missing - run tools/nationals.py")
        return
    left = json.loads(path.read_text(encoding="utf-8"))
    check.expect(left == build(), "nationals.json is not what tools/nationals.py builds from the current data")
    trials = json.loads((ROOT / "data" / "trials.json").read_text(encoding="utf-8"))
    events = {e["event_number"]: e for e in json.loads((ROOT / "data" / "akc.json").read_text(encoding="utf-8"))["events"]}
    held = {f"{t['date']}|{t['club_slug']}": t for t in trials["trials"]}
    check.expect(len(held) == len(trials["trials"]), "nationals: two ASFA trials share a date and club, so the map cannot tell them apart")
    check.expect(set(left["asfa"]) <= set(held) and set(left["akc"]) <= set(events), "nationals.json names a trial the feeds do not have")
    for e in json.loads((ROOT / "data" / "events.json").read_text(encoding="utf-8"))["events"]:
        if e["national"] and not e["cancelled"]:
            for key, t in held.items():
                if t["date"] == e["start"] and t["club"] == e["club"]:
                    check.expect(bool(left["asfa"].get(key, {}).get("is")), f"nationals: {t['date']} {t['club']} is counted, ASFA's schedule marks it a national")
    for key, t in held.items():
        entry = left["asfa"].get(key)
        if re.search(r"international invitational|national specialty", f"{t['club_raw']} {t['note']}", re.I):
            check.expect(bool(entry and entry.get("is")), f"nationals: {t['date']} {t['club']} ({t['note']}) is counted in the breed maps")
        check.expect(entry is None or bool(entry.get("is")) != bool(entry.get("with")), f"nationals: {key} is neither a national nor beside one")
    for number, e in events.items():
        if e["club"] == "AKC Lure Coursing National":
            check.expect(left["akc"].get(number, {}).get("is") == "AKC National", f"nationals: the AKC National {number} is counted")
    for number, (breed, club, _source) in AKC_NATIONALS.items():
        if number in events:
            check.expect(events[number]["club"] == club and (events[number]["scope"] or "").startswith(breed),
                         f"nationals: AKC {number} is {events[number]['club']} ({events[number]['scope']}), not {club}'s {breed} national")
    for number, (breed, club, _short) in CLUB_SPECIALTIES.items():
        if number in events:
            check.expect(events[number]["club"] == club and events[number]["scope"] == f"{breed} specialty"
                         and left["akc"].get(number, {}).get("breeds", 0) is None,
                         f"nationals: AKC {number} is {events[number]['club']} ({events[number]['scope']}), not {club}'s {breed} specialty left out")


def check_participation(check: Checker) -> None:
    """data/participation.json is kept by hand, once a year. The figures the
    page draws must be the ones read from the reports it names: ASFA's total,
    and for AKC the newest book that covers the year."""
    path = ROOT / "data" / "participation.json"
    if not path.exists():
        check.expect(False, "data/participation.json missing")
        return
    feed = json.loads(path.read_text(encoding="utf-8"))
    rows = feed["years"]
    years = [row["year"] for row in rows]
    check.expect(years == list(range(years[0], years[0] + len(years))),
                 "participation: the years are not one unbroken run")
    asfa = feed["asfa_source"]
    check.expect(asfa["url"].startswith("https://www.asfa.org/"), "participation: ASFA's report is not on asfa.org")
    check.expect(sorted(map(int, asfa["entries"])) == years, "participation: ASFA's report does not cover every year shown")
    books = feed["akc_books"]
    check.expect([b["book"] for b in books] == sorted({b["book"] for b in books}),
                 "participation: AKC's books are repeated or out of order")
    newest: dict[tuple[str, int], int] = {}
    for book in books:
        check.expect(re.match(r"https://(www|images)\.akc\.org/.+\.pdf$", book["url"]) is not None,
                     f"participation: AKC's {book['book']} book is not a PDF on akc.org")
        for field, series in (("lure_coursing_trials", "akc"), ("fast_cat", "fcat")):
            for year, value in book[field].items():
                check.expect(int(year) in (book["book"], book["book"] - 1),
                             f"participation: AKC's {book['book']} book cannot give {year}")
                newest[series, int(year)] = value
    for row in rows:
        year = row["year"]
        check.expect(row["asfa"] == asfa["entries"].get(str(year)),
                     f"participation: ASFA {year} shows {row['asfa']}, its report {asfa['entries'].get(str(year))}")
        for series in ("akc", "fcat"):
            check.expect(row[series] == newest.get((series, year)),
                         f"participation: {series} {year} shows {row[series]}, AKC's newest book {newest.get((series, year))}")
        check.expect(row["asfa"] and row["akc"], f"participation: {year} lacks a lure coursing figure")
        lci = asfa["lci_entries"].get(str(year))
        check.expect(lci is None or 0 < lci < row["asfa"], f"participation: ASFA {year} LCI entries are not part of the total")
    first = next((row["year"] for row in rows if row["fcat"]), None)
    check.expect(first is not None and all(row["fcat"] for row in rows if row["year"] >= first),
                 "participation: Fast CAT has a gap after its first year")

    # Events held, from the same reports; AOK9's are its sprint and oval meet
    # numbers, the highest each year in each guide, added together.
    events = feed["events"]
    check.expect([row["year"] for row in events] == years, "participation: events do not cover the years entries do")
    held: dict[tuple[str, int], int] = {}
    for book in books:
        for field, series in (("lure_coursing_trials_held", "akc"), ("fast_cat_events", "fcat")):
            for year, value in book[field].items():
                check.expect(int(year) in (book["book"], book["book"] - 1),
                             f"participation: AKC's {book['book']} book cannot give {year}'s events")
                held[series, int(year)] = value
    # AOK9: all its programs from the years its calendar is at hand; before
    # that its sprint and oval guides' highest meet numbers.
    guides = {guide["sport"]: guide["highest_meet_number"] for guide in feed["aok9_source"]["guides"]}
    calendars = feed["aok9_source"]["calendars"]
    check.expect(set(guides) == {"sprint", "oval"} and set(guides["sprint"]) == set(guides["oval"]),
                 "participation: AOK9's sprint and oval guides do not cover the same years")
    check.expect(max(map(int, guides["sprint"])) + 1 == min(map(int, calendars)),
                 "participation: AOK9's calendars do not take over where its guides stop")
    for numbers in guides.values():
        for year, value in numbers.items():
            held["aok9", int(year)] = held.get(("aok9", int(year)), 0) + value
    for year, counted in calendars.items():
        held["aok9", int(year)] = counted["sprint"] + counted["oval"] + counted["lure_coursing"]
    for row in events:
        year = row["year"]
        check.expect(row["asfa"] == asfa["trials"].get(str(year)), f"participation: ASFA trials {year} differ from its report")
        for series in ("akc", "fcat", "aok9"):
            check.expect(row[series] == held.get((series, year)),
                         f"participation: {series} {year} shows {row[series]} events, its source {held.get((series, year))}")
    for series in ("asfa", "akc", "fcat", "aok9"):
        shown = [row[series] is not None for row in events]
        check.expect(shown[-1] and shown == sorted(shown), f"participation: {series} events have a gap after their first year")

    # The year still running: its figures are the ones its sources give, each
    # through a day in that year, and it never stands beside its own full year.
    now = feed.get("so_far")
    if now:
        check.expect(now["year"] == years[-1] + 1, "participation: the year so far does not follow the last full year")
        for series in ("asfa", "akc", "fcat", "aok9"):
            check.expect(now[series]["through"][:4] == str(now["year"]) and now[series]["through"] <= feed["checked"],
                         f"participation: {series} so far runs through {now[series]['through']}")
        check.expect(now["entries"] == {"asfa": now["asfa"]["entries"], "akc": now["akc"]["dogs"], "fcat": None},
                     "participation: entries so far differ from their sources")
        check.expect(now["events"] == {"asfa": now["asfa"]["trials"], "akc": now["akc"]["trials"], "fcat": now["fcat"]["events"],
                                       "aok9": now["aok9"]["sprint"] + now["aok9"]["oval"] + now["aok9"]["lure_coursing"]},
                     "participation: events so far differ from their sources")
        check.expect(now["akc"]["dogs"] <= now["akc"]["trial_entries"], "participation: more AKC dogs competed than were entered")
        # Counting the last full year the same way must land within 2% of
        # what the body published, or the two are not the same measure.
        same, last_entries, last_events = now["same_count"], rows[-1], events[-1]
        check.expect(same["year"] == years[-1], "participation: the like-for-like count is not of the last full year")
        for name, value, published in (("ASFA trials", same["asfa_trials"], last_events["asfa"]),
                                       ("ASFA entries", same["asfa_entries"], last_entries["asfa"]),
                                       ("AKC trials", same["akc_trials"], last_events["akc"]),
                                       ("AKC dogs", same["akc_dogs"], last_entries["akc"]),
                                       ("Fast CAT events", same["fcat_events"], last_events["fcat"])):
            check.expect(abs(value - published) <= 0.02 * published,
                         f"participation: {name} counted the way {now['year']} is come to {value}, published {published}")


def check_akc(check: Checker) -> None:
    """Verify data/akc.json against the committed AKC collection it names:
    every row compared field by field, every figure re-derived from the
    rows, and both files grepped for anything personal."""
    import hashlib
    from datetime import date as _date

    from events import US_STATES

    path = ROOT / "data" / "akc.json"
    if not path.exists():
        check.expect(False, "data/akc.json missing - run tools/akc.py")
        return
    feed = json.loads(path.read_text(encoding="utf-8"))
    raw = ROOT / "data" / "akc" / "raw" / feed["source"]["file"]
    check.expect(raw.exists() and raw.suffix == ".json", f"akc: {feed['source']['file']} is not a collection under data/akc/raw")
    if not raw.exists() or raw.suffix != ".json":
        return
    check.expect(
        hashlib.sha256(raw.read_bytes()).hexdigest() == feed["source"]["sha256"],
        "akc: the feed's sha256 is not the committed collection's",
    )
    collection = json.loads(raw.read_text(encoding="utf-8"))

    # Singles: AKC's separate Singles sheets, matched to their trials here
    # on their own: by the event number a sheet prints, else by its date and
    # the club's name, and only to events with results posted.
    singles_path = ROOT / "data" / "akc" / "singles.json"
    singles_by_event: dict[str, int] = {}
    singles_sheets: dict[str, int] = {}
    singles_unmatched: list[dict] = []
    singles_source = feed.get("singles_source")
    singles_blob = None
    if singles_source is None:
        check.expect(feed.get("singles_unmatched") == [], "akc: unmatched Singles without a Singles record")
    else:
        check.expect(singles_path.exists(), "akc: the feed names a Singles record that is not committed")
    if singles_source is not None and singles_path.exists():
        singles_blob = singles_path.read_bytes()
        check.expect(hashlib.sha256(singles_blob).hexdigest() == singles_source["sha256"],
                     "akc: the Singles record's sha256 is not the feed's")
        record = json.loads(singles_blob.decode("utf-8"))
        sheets = record["sheets"]
        season = feed["season"]
        check.expect(record.get("season") == season, f"akc: Singles record for {record.get('season')}, feed {season}")
        check.expect(
            (singles_source["sheets"], singles_source["through"], singles_source["read"])
            == (len(sheets), max((s["date"] for s in sheets), default=None), record["read"]),
            "akc: singles_source does not describe the Singles record",
        )
        urls = [s["url"] for s in sheets]
        check.expect(len(set(urls)) == len(urls), "akc: a Singles sheet is listed twice")
        check.expect(sheets == sorted(sheets, key=lambda s: (s["date"], s["file"])), "akc: Singles sheets out of date order")
        for s in sheets:
            check.expect(
                set(s) == {"file", "url", "club", "event_number", "date", "starters"}
                and re.fullmatch(r"https://www\.akc\.org/wp-content/uploads/\d{4}/\d{2}/[^/]+\.pdf", s["url"] or "") is not None
                and s["url"].rsplit("/", 1)[-1] == s["file"]
                and type(s["starters"]) is int and s["starters"] >= 1
                and re.fullmatch(rf"{season}-\d\d-\d\d", s["date"] or "") is not None
                and (s["event_number"] is None or re.fullmatch(r"20\d{8}", s["event_number"]) is not None),
                f"akc Singles sheet {s.get('file')}: {s}",
            )
        raw_by_number = {r["event_number"]: r for r in collection["events"]}
        letters = lambda text: re.sub(r"[^a-z]", "", (text or "").lower())
        for s in sheets:
            r = raw_by_number.get(s["event_number"]) if s["event_number"] else None
            if r is None:
                prefix = letters(s["club"])[:12]
                same = [x for x in collection["events"]
                        if x["date"] == s["date"] and prefix and letters(x["club"]).startswith(prefix)]
                r = same[0] if len(same) == 1 else None
            if r is None or not r["results_posted"]:
                singles_unmatched.append({k: s[k] for k in ("file", "date", "club", "event_number", "starters")})
                continue
            singles_by_event[r["event_number"]] = singles_by_event.get(r["event_number"], 0) + s["starters"]
            singles_sheets[r["event_number"]] = singles_sheets.get(r["event_number"], 0) + 1
        check.expect(feed["singles_unmatched"] == singles_unmatched,
                     f"akc: unmatched Singles sheets: feed {feed['singles_unmatched']}, re-derived {singles_unmatched}")

    def _entries(trial, single):
        return None if trial is None and single is None else (trial or 0) + (single or 0)

    rows = [{
        "date": r["date"], "day": r["day"], "club": r["club"], "city": r["city"], "state": r["state"],
        "number": r["event_number"], "scope": r["scope"], "club_id": r.get("club_id"),
        "trial": r["trial_entries"], "trial_c": r["trial_competitors"], "test": r["test_entries"],
        "test_c": r["test_competitors"], "total": r["total_entries"], "posted": r["results_posted"],
        "link": r["url"], "single": singles_by_event.get(r["event_number"]),
        "entries": _entries(r["trial_entries"], singles_by_event.get(r["event_number"])),
    } for r in collection["events"]]
    events = feed["events"]
    stats = feed["stats"]
    check.expect(
        len(rows) == len(events) == stats["events"],
        f"akc: collection has {len(rows)} rows, feed {len(events)} events, stats.events {stats['events']}",
    )
    check.expect(
        feed["collected"] == collection["collected"] and feed["period"] == collection["period"],
        "akc: the feed's period or collected date is not the collection's",
    )
    by_number = {e["event_number"]: e for e in events}
    check.expect(len(by_number) == len(events), "akc: duplicate event numbers in the feed")
    period = feed["period"]
    check.expect(
        period["start"] <= period["end"] <= feed["collected"] <= feed["generated"],
        f"akc: period {period['start']}..{period['end']}, collected {feed['collected']}, generated {feed['generated']} out of order",
    )
    check.expect(
        [e["event_number"] for e in events]
        == [e["event_number"] for e in sorted(events, key=lambda e: (e["date"], e["event_number"]))],
        "akc: events are not sorted by date then event number",
    )
    for row in rows:
        e = by_number.get(row["number"])
        check.expect(e is not None, f"akc: collected event {row['number']} missing from the feed")
        if e is None:
            continue
        check.expect(
            (e["date"], e["day"], e["club"], e["city"], e["state"], e["scope"], e["results_posted"], e["url"])
            == (row["date"], row["day"], row["club"], row["city"], row["state"], row["scope"], row["posted"], row["link"]),
            f"akc {row['number']}: identity fields differ from the collection",
        )
        # The club's AKC ID: the collection's, a positive whole number or none.
        check.expect(e.get("club_id") == row["club_id"]
                     and (row["club_id"] is None or (type(row["club_id"]) is int and row["club_id"] > 0)),
                     f"akc {row['number']}: club ID {e.get('club_id')!r}, collection {row['club_id']!r}")
        for key, field in (("trial_entries", "trial"), ("trial_competitors", "trial_c"),
                           ("test_entries", "test"), ("test_competitors", "test_c"),
                           ("singles", "single"), ("entries", "entries")):
            check.expect(e[key] == row[field], f"akc {row['number']} {key}: feed {e[key]}, re-derived {row[field]}")
        # The collection's total is trial + test; the feed's adds the Singles.
        want_total = row["total"] + (row["single"] or 0) if row["posted"] else None
        check.expect(e["total_entries"] == want_total,
                     f"akc {row['number']} total_entries: feed {e['total_entries']}, re-derived {want_total}")
        check.expect(period["start"] <= e["date"] <= period["end"], f"akc {row['number']}: {e['date']} outside the period")
        check.expect(_date.fromisoformat(e["date"]).strftime("%a") == e["day"], f"akc {row['number']}: day {e['day']} is not the date's weekday")
        check.expect(e["state"] in US_STATES, f"akc {row['number']}: state {e['state']}")
        check.expect(re.fullmatch(r"20\d{8}", e["event_number"]) is not None, f"akc: event number {e['event_number']}")
        check.expect(e["specialty"] == (e["scope"] is not None and e["scope"].lower() != "all-breed"), f"akc {row['number']}: specialty flag")
        if not e["results_posted"]:
            check.expect(all(e[k] is None for k in ("trial_entries", "trial_competitors", "test_entries", "test_competitors", "total_entries")),
                         f"akc {row['number']}: counts on an unposted event")
        else:
            check.expect(any(e[k] is not None for k in ("trial_entries", "test_entries")), f"akc {row['number']}: posted but no counts")
            check.expect((e["total_entries"] or 0) == (e["trial_entries"] or 0) + (e["singles"] or 0) + (e["test_entries"] or 0),
                         f"akc {row['number']}: total is not trial + Singles + test")
            check.expect((e["trial_competitors"] or 0) <= (e["trial_entries"] or 0) and (e["test_competitors"] or 0) <= (e["test_entries"] or 0),
                         f"akc {row['number']}: more competitors than entries")
        host = re.match(r"https://([^/]+)/", e["url"])
        check.expect(host is not None and (host.group(1) == "akc.org" or host.group(1).endswith(".akc.org")) and e["event_number"] in e["url"],
                     f"akc {row['number']}: event link {e['url']}")

    # Totals, re-derived from the collected rows alone.
    posted = [r for r in rows if r["posted"]]
    held = [r for r in posted if r["entries"] is not None]
    with_trial = [r for r in posted if r["trial"] is not None]
    entries_sum = sum(r["entries"] for r in held)
    tests_sum = sum(r["test"] or 0 for r in posted)
    want = {
        "events": len(rows), "with_results": len(posted), "without_results": len(rows) - len(posted),
        "events_with_trial": len(held),
        "trial_entries": sum(r["trial"] or 0 for r in held),
        "singles": sum(r["single"] or 0 for r in held),
        "singles_stakes": sum(singles_sheets.values()),
        "singles_trials": len(singles_sheets),
        "entries": entries_sum,
        "trial_competitors": sum(r["trial_c"] or 0 for r in posted),
        "test_entries": tests_sum,
        "test_competitors": sum(r["test_c"] or 0 for r in posted),
        "total_entries": entries_sum + tests_sum,
        "largest_trial": max(r["entries"] for r in held) if held else None,
        "smallest_trial": min(r["entries"] for r in held) if held else None,
        "clubs": len({r["club"] for r in rows}), "states": len({r["state"] for r in rows}),
        "specialties": sum(1 for r in rows if r["scope"] and r["scope"].lower() != "all-breed"),
    }
    for key, value in want.items():
        check.expect(stats.get(key) == value, f"akc stats.{key}: feed {stats.get(key)}, re-derived {value}")
    for key, avg in (("avg_entries", entries_sum / len(held) if held else None),
                     ("avg_trial_entries", sum(r["trial"] for r in with_trial) / len(with_trial) if with_trial else None)):
        check.expect((avg is None and stats[key] is None) or (avg is not None and stats[key] is not None and abs(stats[key] - avg) < 0.001),
                     f"akc stats.{key}: feed {stats[key]}, re-derived {avg}")

    # By month, re-derived; the table must cover the period month by month.
    months = []
    year, month = int(period["start"][:4]), int(period["start"][5:7])
    while f"{year:04d}-{month:02d}" <= period["end"][:7]:
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:
            year, month = year + 1, 1
    check.expect([row["month"] for row in feed["by_month"]] == months, f"akc by_month covers {[r['month'] for r in feed['by_month']]}, the period is {months}")
    for row in feed["by_month"]:
        in_month = [r for r in rows if r["date"].startswith(row["month"])]
        in_posted = [r for r in in_month if r["posted"]]
        in_held = [r for r in in_posted if r["entries"] is not None]
        trial = sum(r["trial"] or 0 for r in in_held)
        single = sum(r["single"] or 0 for r in in_held)
        tests = sum(r["test"] or 0 for r in in_posted)
        mine = (len(in_month), len(in_posted), trial, single, tests, trial + single + tests)
        theirs = (row["events"], row["with_results"], row["trial_entries"], row["singles"],
                  row["test_entries"], row["total_entries"])
        check.expect(mine == theirs, f"akc by_month {row['month']}: feed {theirs}, re-derived {mine}")
        avg_m = (trial + single) / len(in_held) if in_held else None
        check.expect((avg_m is None and row["avg_entries"] is None) or (avg_m is not None and row["avg_entries"] is not None and abs(avg_m - row["avg_entries"]) < 0.001),
                     f"akc by_month {row['month']} average: feed {row['avg_entries']}, re-derived {avg_m}")

    # Rankings: trials by entries, clubs and states by their posted trial entries.
    trial_rows = [dict(r) for r in held]
    _akc_rank(trial_rows, "entries")
    want_trials = {(r["date"], r["club"], r["trial"], r["single"], r["entries"]): r["_rank"] for r in trial_rows}
    got_trials = {(t["date"], t["club"], t["trial_entries"], t["singles"], t["entries"]): t["rank"]
                  for t in feed["rankings"]["trials"]}
    check.expect(want_trials == got_trials, f"akc trial ranking differs from the re-derivation ({len(want_trials)} vs {len(got_trials)} rows)")
    ranked = [t["rank"] for t in feed["rankings"]["trials"]]
    check.expect(ranked == sorted(ranked), "akc trial ranking is not in rank order")

    def grouped(key):
        groups = {}
        for r in rows:
            g = groups.setdefault(r[key], {"n": 0, "trials": 0, "trial": 0, "single": 0, "entries": 0,
                                           "largest": None, "tests": 0})
            g["n"] += 1
            if not r["posted"]:
                continue
            g["tests"] += r["test"] or 0
            if r["entries"] is not None:
                g["trials"] += 1
                g["trial"] += r["trial"] or 0
                g["single"] += r["single"] or 0
                g["entries"] += r["entries"]
                g["largest"] = max(g["largest"] or 0, r["entries"])
        out = [{key: k, **g, "_on": g["entries"] if g["trials"] else None} for k, g in groups.items()]
        _akc_rank(out, "_on")
        return {o[key]: o for o in out}

    # One AKC ID per club, the same in the events, the trials and the clubs,
    # and its page in AKC's Club Search by that ID.
    ids_by_club: dict = {}
    for r in rows:
        ids_by_club.setdefault(r["club"], set()).add(r["club_id"])
    check.expect(all(len(v) == 1 for v in ids_by_club.values()),
                 f"akc: clubs under more than one ID: {[k for k, v in ids_by_club.items() if len(v) > 1][:3]}")
    for c in feed["rankings"]["clubs"]:
        check.expect({c.get("club_id")} == ids_by_club.get(c["club"]), f"akc club {c['club']}: ID {c.get('club_id')}")
    for t in feed["rankings"]["trials"]:
        check.expect({t.get("club_id")} == ids_by_club.get(t["club"]), f"akc trial {t['event_number']}: club ID {t.get('club_id')}")
    if any(r["club_id"] for r in rows):
        check.expect(feed["source"].get("club_url") == "https://www.apps.akc.org/club-search/#/details?id={id}",
                     f"akc: club page address {feed['source'].get('club_url')!r}")

    for label, key in (("clubs", "club"), ("states", "state")):
        want_groups = grouped(key)
        got = {g[key]: g for g in feed["rankings"][label]}
        check.expect(set(want_groups) == set(got), f"akc {label} ranking lists {sorted(set(got) ^ set(want_groups))[:5]}")
        for name, w in want_groups.items():
            g = got.get(name)
            if g is None:
                continue
            avg_g = w["entries"] / w["trials"] if w["trials"] else None
            check.expect(
                (g["rank"], g["trials"], g["trial_entries"], g["singles"], g["entries"], g["largest_trial"], g["test_entries"])
                == (w["_rank"], w["trials"], w["trial"], w["single"], w["entries"], w["largest"], w["tests"])
                and ((avg_g is None and g["avg_entries"] is None) or (avg_g is not None and g["avg_entries"] is not None and abs(avg_g - g["avg_entries"]) < 0.001)),
                f"akc {label} ranking {name}: feed {g}, re-derived {w}",
            )

    # Starters by breed, re-derived from each trial's stakes in the
    # collection: a trial's stakes add up to its competitors, and a breed's
    # figures are its starters over the trials it ran in.
    raw_events = collection["events"]
    with_stakes = ["trial_stakes" in r for r in raw_events]
    got_breeds = feed["rankings"].get("breeds")
    if not any(with_stakes):
        check.expect(got_breeds is None, "akc: a breed table from a collection without stakes")
    else:
        check.expect(all(with_stakes), "akc: some collected rows lack trial_stakes")
        sums: dict[str, dict] = {}
        split = unsplit = 0
        for r in raw_events:
            stakes = r.get("trial_stakes")
            if not r["results_posted"] or r["trial_entries"] is None:
                check.expect(stakes == [], f"akc {r['event_number']}: stakes on an event without trial results")
                continue
            if stakes is None:
                unsplit += 1
                continue
            split += 1
            check.expect(all(s[0] in ("Open", "Special", "Veteran") and type(s[2]) is int and s[2] >= 0 and s[1] for s in stakes),
                         f"akc {r['event_number']}: stake rows {stakes[:3]}")
            check.expect(sum(s[2] for s in stakes) == r["trial_competitors"],
                         f"akc {r['event_number']}: stakes add up to {sum(s[2] for s in stakes)}, competitors {r['trial_competitors']}")
            per_breed: dict[str, int] = {}
            for _stake, breed, starters in stakes:
                per_breed[breed] = per_breed.get(breed, 0) + starters
            for breed, count in per_breed.items():
                if count:
                    w = sums.setdefault(breed, {"trials": 0, "competitors": 0, "largest": 0})
                    w["trials"] += 1
                    w["competitors"] += count
                    w["largest"] = max(w["largest"], count)
        want_rows = [{"breed": b, **w} for b, w in sums.items()]
        _akc_rank(want_rows, "competitors")
        want_breeds = {w["breed"]: w for w in want_rows}
        got = {g["breed"]: g for g in (got_breeds or [])}
        # The map's figures: each event's starters by breed are its stakes'.
        for r in raw_events:
            want_split: dict[str, int] = {}
            for _stake, breed, starters in r.get("trial_stakes") or []:
                want_split[breed] = want_split.get(breed, 0) + starters
            want_split = {breed: count for breed, count in want_split.items() if count}
            shown = by_number.get(r["event_number"], {}).get("by_breed")
            check.expect(shown == (want_split or None),
                         f"akc {r['event_number']}: starters by breed {shown}, re-derived {want_split}")
        check.expect(set(want_breeds) == set(got), f"akc breed table lists {sorted(set(want_breeds) ^ set(got))[:5]}")
        for breed, w in want_breeds.items():
            g = got.get(breed)
            if g is None:
                continue
            check.expect(
                (g["rank"], g["trials"], g["competitors"], g["largest"]) == (w["_rank"], w["trials"], w["competitors"], w["largest"])
                and abs(g["avg_competitors"] - w["competitors"] / w["trials"]) < 0.001
                and g["open"] + g["special"] + g["veteran"] == g["competitors"],
                f"akc breed {breed}: feed {g}, re-derived {w}",
            )
        ranks = [g["rank"] for g in (got_breeds or [])]
        check.expect(ranks == sorted(ranks), "akc breed table is not in rank order")
        check.expect(
            sum(w["competitors"] for w in want_breeds.values())
            == sum(r["trial_competitors"] for r in raw_events if r.get("trial_stakes")),
            "akc: the breeds' competitors do not add up to the split trials' competitors",
        )
        check.expect(
            (stats.get("trials_by_breed"), stats.get("trials_not_by_breed")) == (split, unsplit),
            f"akc trials by breed: feed {(stats.get('trials_by_breed'), stats.get('trials_not_by_breed'))}, re-derived {(split, unsplit)}",
        )

    # The privacy rule covers the feed and the committed collection.
    for label, pattern in (
        ("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
        ("phone number", r"\(?\d{3}\)?[-. ]\d{3}[-. ]\d{4}"),
        ("street address", r"\b\d{1,5}\s+\w+\s+(St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Way|Ct|Court)\b"),
    ):
        blobs = [("data/akc.json", path.read_text(encoding="utf-8")), (f"data/akc/raw/{raw.name}", raw.read_text(encoding="utf-8"))]
        if singles_blob is not None:
            blobs.append(("data/akc/singles.json", singles_blob.decode("utf-8")))
        for name, blob in blobs:
            found = re.findall(pattern, blob, re.IGNORECASE)
            check.expect(not found, f"{name} contains a {label}: {found[:2]}")

def check_titles(check: Checker) -> None:
    """Verify data/titles.json against the archived title listing."""
    path = ROOT / "data" / "titles.json"
    if not path.exists():
        check.expect(False, "data/titles.json missing - run tools/titles.py")
        return

    feed = json.loads(path.read_text(encoding="utf-8"))
    rows = feed["titles"]
    season = feed["season"]

    raw_path = ROOT / "data" / "titles" / "raw" / f"{feed['as_of']}.html"
    if not raw_path.exists():
        check.expect(False, f"archived title page missing: {raw_path.name}")
        return

    # Crude count straight out of the raw page, independent of titles.py: a
    # titled hound cannot have been *born* this season (hounds enter at a
    # year old), so every mention of the season year is an earned date -
    # except the navigation's "{year} ASFA II" link and the page's own
    # "through {date}, {year}" coverage line.
    text = raw_path.read_bytes().decode("cp1252", errors="replace")
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text,
                  flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text).replace("&nbsp;", " ")
    text = re.sub(r"\s+", " ", text)
    counted = len(re.findall(rf"\b{season}\b", text))
    counted += len(re.findall(rf"\b\d{{1,2}}-[A-Za-z]{{3,9}}-{season % 100}\b", text))
    # "Mar 28 26" (two-digit year) and "Jun 282026" (no space before the
    # year) both hide the season from the whole-word count above.
    counted += len(re.findall(
        rf"\b[A-Za-z]{{3,9}}\.?\s*\d{{1,2}}[,.]?\s+{season % 100}\b", text))
    counted += len(re.findall(rf"\b[A-Za-z]{{3,9}}\.?\s*\d{{1,2}}{season}\b", text))
    counted -= len(re.findall(rf"{season}\s*ASFA\s*II\b", text))
    counted -= len(re.findall(
        rf"through\s+[A-Za-z]{{3,9}}\.?\s*\d{{1,2}},?\s+{season}", text))
    # A date ASFA printed incompletely and the site reads by a correction
    # (titles.DATE_CORRECTIONS) hides from the counts above: each such row
    # must carry the printed text, that text must be on the page and must
    # not read as a date of its own.
    from titles import parse_date as _title_date
    for row in rows:
        if "date_printed" in row:
            counted += 1
            check.expect(row["date_printed"] in text and _title_date(row["date_printed"]) is None,
                         f"{row['call_name']}: date_printed {row['date_printed']!r} is not an unreadable date on the page")
    check.expect(
        counted == len(rows),
        f"title count: raw page has {counted} season dates, titles.json has "
        f"{len(rows)}",
    )

    # Stats re-sum from the rows.
    from collections import Counter as _Counter
    stats = feed["stats"]
    check.expect(stats["total"] == len(rows), "titles stats.total mismatch")
    # Titles ASFA lists with a date after its own "through" line.
    later = [row["date"] for row in rows if row["date"] > feed["as_of"]]
    check.expect(
        feed.get("after_coverage") == {"count": len(later), "latest": max(later) if later else None},
        f"titles after_coverage {feed.get('after_coverage')} is not the {len(later)} rows dated after {feed['as_of']}")
    for bucket, key in (("by_program", "program"), ("by_title", "title_abbr"),
                        ("by_section", "section")):
        check.expect(
            stats[bucket] == dict(_Counter(r[key] for r in rows)),
            f"titles stats.{bucket} does not re-sum from the rows",
        )
    check.expect(
        stats["matched_to_profiles"] == sum(1 for r in rows if r["dog_id"]),
        "titles stats.matched_to_profiles mismatch",
    )

    # Program, section and title must tell one story per row, and dates must
    # sit inside the season and the page's stated coverage.
    lci_abbrs = {"LCI", "LCC", "VLCC", "LCA", "LCE"}
    for row in rows:
        tag = f"{row['call_name']} ({row['section']})"
        base = row["title_abbr"].rstrip("0123456789")
        expected_program = ("lci" if base in lci_abbrs
                            else "singles" if base in ("TCP", "CPX")
                            else "breed")
        check.expect(row["program"] == expected_program,
                     f"{tag}: program {row['program']} != {expected_program}")
        if expected_program == "lci":
            check.expect(row["section"].startswith("LCI"),
                         f"{tag}: LCI title outside an LCI section")
        elif expected_program == "singles":
            check.expect(row["section"] == "Singles",
                         f"{tag}: Singles title outside the Singles section")
        else:
            check.expect(
                not row["section"].startswith("LCI")
                and row["section"] != "Singles",
                f"{tag}: breed title inside {row['section']}")
        # ASFA's listing can run ahead of the "through" date it states for
        # itself (December 2026: "through November 20" over five titles
        # dated November 22). Such rows are kept as listed and counted in
        # after_coverage; no title is dated after the day the page was read.
        check.expect(
            row["date"].startswith(f"{season}-") and row["date"] <= feed["generated"],
            f"{tag}: date {row['date']} outside the season or after the page was read")
        check.expect(bool(row["registered_name"]), f"{tag}: empty registered name")

    # No record parsed twice, and every profile link points at a real hound.
    keys = [(r["section"], r["title_abbr"], r["registered_raw"]) for r in rows]
    check.expect(len(keys) == len(set(keys)), "duplicate title rows parsed")
    season_ids = {
        d["id"] for d in json.loads(SEASON.read_text(encoding="utf-8"))["dogs"]
    }
    for row in rows:
        if row["dog_id"] is not None:
            check.expect(row["dog_id"] in season_ids,
                         f"{row['call_name']}: dog_id {row['dog_id']} not in season.json")

    # The privacy rule extends to the titles feed.
    body = path.read_text(encoding="utf-8")
    for label, pattern in (
        ("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
        ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}"),
    ):
        found = re.findall(pattern, body, re.IGNORECASE)
        check.expect(
            not found,
            f"data/titles.json contains a {label}: {found[:2]}",
        )


RACING = {
    # Everything a re-derivation needs, restated here rather than imported
    # from tools/racing.py: two routes to the same numbers is the point.
    "lgra": {
        "waves": ["wave"],
        "meet_streams": ["meets"],
        "champion": [("titled_grc", "grc", lambda row: (row["grc"] or 0) >= 12)],
        "supreme": [("ngrc", "sgrc")],
        "career_ranks": [("ngrc", "rank_career")],
        "owner_sums": ["ytd", "ngrc"],
        "owner_best": "wave",
        "wave_agreement": 0.98,
        "expected_sections": {
            "A": "AFGHAN", "AZ": "AZAWAKH", "B": "BORZOI", "BA": "BASENJI",
            "C": "CIRNECO DELL'ETNA", "CP": "CHART POLSKI", "G": "GREYHOUND",
            "I": "IBIZAN HOUND", "IG": "ITALIAN GREYHOUND", "IW": "IRISH WOLFHOUND",
            "M": "MAGYAR AGAR", "P": "PHARAOH HOUND",
            "PM": "PORTUGUESE PODENGO MEDIO", "PPP": "PORTUGUESE PODENGO PEQUENO",
            "R": "RHODESIAN RIDGEBACK", "S": "SALUKI", "SD": "SCOTTISH DEERHOUND",
            "SL": "SLOUGHI", "SW": "SILKEN WINDHOUND",
        },
    },
    "aok9": {
        "waves": ["bwave", "mwave"],
        "meet_streams": ["meets_breed", "meets_mixed"],
        # Sprint Rule Book 3.0 §5.2 (BRC), §5.3 (MRC: 12 points from both
        # columns, at least 2 MRC) and the 12-point TRC the guide's names record.
        "champion": [
            ("titled_brc", "brc", lambda row: (row["brc"] or 0) >= 12),
            ("titled_mrc", "mrc", lambda row: (row["brc"] or 0) + (row["mrc"] or 0) >= 12
             and (row["mrc"] or 0) >= 2),
            ("titled_trc", "trc", lambda row: (row["trc"] or 0) >= 12),
        ],
        "supreme": [("nbrc", "sbrc"), ("nmrc", "smrc"), ("trc", "strc")],
        "career_ranks": [("nbrc", "rank_career_breed"), ("nmrc", "rank_career_mixed")],
        "owner_sums": ["ytd", "nbrc", "nmrc"],
        "owner_best": "bwave",
        # AOK9's registrar overrides the arithmetic far more often than
        # LGRA's (published figures with no score listed, older rows not
        # recomputed); 85% agreement is what the guide actually shows.
        "wave_agreement": 0.85,
        "expected_sections": None,
    },
    "notra": {
        # Other Breeds only. NOTRA Rules (Feb 2025) 7.4: ORC at 12 ORC points;
        # 7.5: SORC at every 30 lifetime National points; 7.3: JOR after four
        # completed meets, SOR after six legs.
        "waves": ["wave"],
        "meet_streams": ["meets"],
        # Meets are dated, not coded: the code is the date cell as typed, and
        # one meet can be typed two ways (1/3/2026 and 3/1/2026, March 1).
        "dated_meets": True,
        "champion": [
            ("titled_orc", "orc", lambda row: (row["orc"] or 0) >= 12),
            ("titled_jor", "jor", lambda row: (row["jor"] or 0) >= 4),
            ("titled_sor", "sor", lambda row: (row["sor"] or 0) >= 6),
        ],
        "supreme": [("lftm", "sorc")],
        "career_ranks": [("lftm", "rank_career")],
        "owner_sums": ["ytd", "lftm"],
        "owner_best": "wave",
        # The recorder's published WAVEs follow the rule for most hounds with
        # meets listed; inactive hounds keep a WAVE after their meets are gone.
        "wave_agreement": 0.80,
        "expected_sections": None,
        # Meets are dates the recorder types; a typo (year 2206) is kept as
        # text and counts as undated, more often than a coded scheme allows.
        "undecoded_share": 0.02,
        "earliest_year": 1992,
    },
    "wra": {
        # 2026 WRA Rule Book. The report dates no meet and prints no number:
        # ids are the call name, slugged; the average is rule 5.2's plain
        # mean, on the active list only (the inactive list keeps averages
        # with no meets behind them); grades on the active list follow the
        # 5.2 bands but for whippets reduced for a year without a completed
        # meet; titles are the Registrar's Point Records, checked apart.
        "waves": ["avg"],
        "meet_streams": ["meets"],
        "champion": [],
        "supreme": [],
        "career_ranks": [("lftm", "rank_career")],
        "owner_sums": ["ytd", "lftm"],
        "owner_best": "avg",
        "wave_rule": "mean",
        "wave_scope": "active",
        "wave_agreement": 0.99,
        "grades": {"field": "grade", "bands": [(15, "A"), (10, "B"), (4, "C")], "floor": "D",
                   "min_share": 0.99, "active_only": True, "extra": ("F",)},
        "expected_sections": None,
        "id_pattern": r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
        "undated_meets": True,
        # The last meet per dog comes from WRA's Meets Run by Dog page, kept
        # in data/wra/meets-run.json; racing this year is a last meet in the
        # season.
        "last_raced_file": "data/wra/meets-run.json",
        "meets_run_unmatched_max": 3,
        "undecoded_share": 1.0,
    },
    "notra-whippets": {
        # NOTRA Rules (Feb 2025) for whippets: scores out of 29, grades on the
        # four-program bands of 4.2.2 (15.2 / 11 / 7.6, read at two places),
        # ORC at 15 ORC points (5.3), the SORC from the recorder's title
        # record (5.4 turns on sex, which the guide omits), OTR-only #n meets
        # listed but never graded (2.2.3). Pre-2022 codes the key no longer
        # lists stay undated.
        "waves": ["wave"],
        "meet_streams": ["meets"],
        "champion": [("titled_orc", "orc", lambda row: (row["orc"] or 0) >= 15)],
        "supreme": [],
        "career_ranks": [("lftm", "rank_career")],
        "owner_sums": ["ytd", "lftm"],
        "owner_best": "wave",
        "wave_rule": "recorder",
        "wave_agreement": 0.95,
        # The October 14, 2026 guide added 6847 Swirl-S at the foot of the
        # sheet with a WAVE of 8 and a blank grade cell.
        "grades": {"field": "grade", "bands": [(15.2, "A"), (11, "B"), (7.6, "C")], "floor": "D",
                   "min_share": 0.99, "round": 2, "ungraded_max": 2},
        "expected_sections": None,
        # PEND: a whippet waiting for its number (December 23, 2026 guide).
        "id_pattern": r"^(\d+|PEND(-\d+)?)$",
        "undecoded_share": 0.03,
        "earliest_year": 2010,
    },
}

# LGRA year letters, enumerated rather than computed: A..Z then AA..AZ.
_LGRA_LETTERS = [chr(c) for c in range(ord("A"), ord("Z") + 1)]
_LGRA_LETTERS += ["A" + chr(c) for c in range(ord("A"), ord("Z") + 1)]
LGRA_YEARS = {letters: 1995 + index for index, letters in enumerate(_LGRA_LETTERS)}


def _racing_wave(meets: list[list]) -> float | None:
    """[(m1) + 0.7 (m2) + 0.5 (m3)] / 2.2 over complete meets, written as a loop."""
    scores = [(row[3], row[4]) for row in meets if row[3] is not None]
    if not scores:
        return None
    complete = [score for score, done in scores if done]
    if not complete:
        return sum(score for score, _ in scores) / len(scores)
    total = weight_sum = 0.0
    for score, weight in zip(complete[:3], (1.0, 0.7, 0.5)):
        total += score * weight
        weight_sum += weight
    return total / weight_sum


def _wra_average(meets: list[list]) -> float:
    """WRA rule 5.2: the mean of the completed meets among the last three;
    with none completed, of the incomplete ones; with no meet at all, 0."""
    completed = [meet[3] for meet in meets if meet[4] and meet[3] is not None]
    pool = completed or [meet[3] for meet in meets if meet[3] is not None]
    return sum(pool) / len(pool) if pool else 0.0


def _whippet_wave(meets: list[list]) -> float:
    """NOTRA's whippet WAVE as the recorder keeps it: OTR-only meets (column
    8 false) never count; N and F are completed (column 4); with nothing
    completed, the plain mean of the scratches only when all three slots are
    graded meets, else 0."""
    graded = [meet for meet in meets if meet[8]]
    completed = [meet[3] for meet in graded if meet[4] and meet[3] is not None]
    if completed:
        total = weight_sum = 0.0
        for score, weight in zip(completed[:3], (1.0, 0.7, 0.5)):
            total += score * weight
            weight_sum += weight
        return total / weight_sum
    if len(graded) == 3 and all(meet[3] is not None for meet in graded):
        return sum(meet[3] for meet in graded) / 3
    return 0.0


_WAVE_RULES = {"weighted": _racing_wave, "mean": _wra_average, "recorder": _whippet_wave}

_ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII",
          "XIV", "XV", "XVI", "XVII", "XVIII", "XIX", "XX"]


def _check_wra_titles(check: Checker, label: str, rows: list[dict], feed: dict) -> None:
    """WRA's titles are the Registrar's Point Records, not the report's points
    columns: each CR ladder runs CR, CRX, CRX-II without a gap; WRChX levels
    likewise; no title is dated after the records themselves; titled{} and
    the stats count exactly what is listed; and only matched whippets carry
    the records' figures."""
    stats = feed["stats"]
    records_date = feed["records_date"]
    season = str(feed["season"])
    for row in rows:
        listed = row["titles_record"] or []
        titles = [title for title, _ in listed]
        ladder = [title for title in titles if title.startswith("CR")]
        expected = (["CR", "CRX"] + [f"CRX-{_ROMAN[n]}" for n in range(2, len(ladder))])[:len(ladder)]
        check.expect(ladder == expected, f"{label}: {row['id']} CR titles {ladder} skip a level")
        excellent = [title for title in titles if title.startswith("WRChX")]
        expected_x = (["WRChX"] + [f"WRChX-{_ROMAN[n]}" for n in range(2, len(excellent) + 1)])
        check.expect(excellent == expected_x[:len(excellent)],
                     f"{label}: {row['id']} WRChX titles {excellent} skip a level")
        check.expect(row["titled"] == {"cr": len(ladder), "wrch": "WRCh" in titles,
                                       "wrchx": len(excellent)},
                     f"{label}: {row['id']} titled {row['titled']} disagrees with its titles")
        check.expect(all(when is None or when <= records_date for _, when in listed),
                     f"{label}: {row['id']} has a title dated after the Point Records")
        check.expect(row["in_records"] or not listed,
                     f"{label}: {row['id']} carries titles without a Point Records row")
        check.expect(row["cr_points"] == (row["cr_record"] if row["in_records"] else row["cr"]),
                     f"{label}: {row['id']} cr_points is not the Registrar's figure")
        if not row["in_records"]:
            check.expect(row["cr_record"] is None and row["wrch"] is None and row["nat_record"] is None,
                         f"{label}: {row['id']} has Point Records figures but no row there")
    check.expect(stats["titled_cr"] == sum(row["titled"]["cr"] > 0 for row in rows),
                 f"{label}: stats.titled_cr is not the count of CR titles listed")
    check.expect(stats["titled_wrch"] == sum(bool(row["titled"]["wrch"]) for row in rows),
                 f"{label}: stats.titled_wrch is not the count of WRCh titles listed")
    check.expect(stats["titled_wrchx"] == sum(row["titled"]["wrchx"] > 0 for row in rows),
                 f"{label}: stats.titled_wrchx is not the count of WRChX titles listed")
    check.expect(
        stats["wrch_this_year"] == sum(
            any(title == "WRCh" and (when or "").startswith(season) for title, when in row["titles_record"] or [])
            for row in rows),
        f"{label}: stats.wrch_this_year disagrees with the WRCh dates")
    active = [row for row in rows if row["active"]]
    matched = [row for row in active if row["in_records"]]
    check.expect(len(matched) >= 0.6 * len(active),
                 f"{label}: only {len(matched)} of {len(active)} active whippets found in the Point Records")
    check.expect(stats["records_unmatched_active"] == len(active) - len(matched),
                 f"{label}: stats.records_unmatched_active disagrees with the registry")
    check.expect(sorted(feed["unmatched_records"]) == sorted(row["call_name"] for row in active
                                                              if not row["in_records"]),
                 f"{label}: unmatched_records disagrees with the registry")
    check.expect(stats["hounds_dii"] == sum(bool(row["dii"]) for row in active),
                 f"{label}: stats.hounds_dii is not the count of active DII whippets")
    check.expect(all(row["avg"] == 0 and not row["meets"] for row in active if row["grade"] == "F"),
                 f"{label}: an F grade on a whippet with an average or meets")


def _racing_rank(rows: list[dict], field: str) -> dict[str, int | None]:
    """Competition ranking, ties share, zero and missing unranked."""
    ranked = sorted(
        (row for row in rows if (row.get(field) or 0) > 0),
        key=lambda row: -row[field],
    )
    result: dict[str, int | None] = {row["id"]: None for row in rows}
    last_value, last_rank = None, 0
    for position, row in enumerate(ranked, 1):
        if row[field] != last_value:
            last_value, last_rank = row[field], position
        result[row["id"]] = last_rank
    return result


def guides_through(snapshot_dir: Path, season: int) -> list[str]:
    """The dates of the archived guides of a season and those before it, by
    the season each file states."""
    stems = []
    for path in sorted(snapshot_dir.glob("*.json")):
        stated = re.search(r'"season":\s*(\d{4})', path.read_text(encoding="utf-8"))
        if stated and int(stated.group(1)) <= season:
            stems.append(path.stem)
    return stems


def check_guide_season(check: Checker, label: str, org: str, feed: dict, snapshot_dir: Path) -> None:
    """The season shown is one tools/season.py has open, and a guide dated
    after its season's December 31 really is that season's: its points for the
    year add up to no less than nine tenths of the last guide dated inside
    the season (registrars correct a point here and there, but a column that
    was started over falls to almost nothing)."""
    season = feed["season"]
    check.expect(season <= OPEN[org], f"{label}: shows {season}, but tools/season.py has {OPEN[org]} open")
    dated = int(feed["guide_date"][:4])
    check.expect(dated in (season, season + 1), f"{label}: a guide of {feed['guide_date']} under season {season}")
    inside = [stem for stem in feed["snapshots"] if stem[:4] == str(season)]
    if dated > season and inside and org != "wra":   # WRA's report names its season itself
        def total(stem: str) -> float:
            snap = json.loads((snapshot_dir / f"{stem}.json").read_text(encoding="utf-8"))
            return sum(dog.get("ytd") or 0 for section in snap["sections"] for dog in section["dogs"])
        now, before = total(feed["guide_date"]), total(inside[-1])
        check.expect(now >= 0.9 * before,
                     f"{label}: the guide of {feed['guide_date']} has {now:g} points for the year against "
                     f"{before:g} on {inside[-1]}; it has started a new year and is not {season}'s")


def check_season(check: Checker) -> None:
    """ASFA's and AKC's pages show the season tools/season.py has open, and
    nothing on them is dated outside it."""
    def feed(name: str) -> dict:
        return json.loads((ROOT / "data" / f"{name}.json").read_text(encoding="utf-8"))

    standings, titles, trials, akc = feed("season"), feed("titles"), feed("trials"), feed("akc")
    check.expect(standings["season"] <= OPEN["asfa"], f"season.json: {standings['season']} is not open")
    check.expect(standings["as_of"][:4] == str(standings["season"]),
                 f"season.json: standings through {standings['as_of']} under season {standings['season']}")
    for name, data in (("titles", titles), ("trials", trials), ("akc", akc)):
        check.expect(data["season"] == OPEN[name], f"{name}.json: {data['season']}, but {OPEN[name]} is open")
    check.expect(all(row["date"][:4] == str(titles["season"]) for row in titles["titles"]),
                 "titles.json: a title of another year")
    check.expect(all(row["date"][:4] == str(trials["season"]) for row in trials["trials"]),
                 "trials.json: a trial of another year")
    year = str(akc["season"])
    check.expect(akc["period"]["start"][:4] == year and akc["period"]["end"][:4] == year,
                 f"akc.json: the period {akc['period']['start']} to {akc['period']['end']} leaves {year}")
    # The Singles are matched to the AKC events, and the AOK9 Singles to the
    # sprint guide's dogs, so each pair is one season.
    sprint, singles = feed("aok9"), feed("aok9-singles")
    check.expect(sprint["season"] == singles["season"],
                 f"AOK9 shows {sprint['season']} and its Singles {singles['season']}")


def check_racing(check: Checker, org: str) -> None:
    """Re-derive data/<org>.json and its registry from the archived snapshot."""
    import datetime as dt

    spec = RACING[org]
    feed_path = ROOT / "data" / f"{org}.json"
    registry_path = ROOT / "data" / f"{org}-registry.json"
    snapshot_dir = ROOT / "data" / org / "snapshots"
    check.expect(feed_path.exists() and registry_path.exists(),
                 f"{org}: feed or registry missing; run tools/{org}.py")
    if not (feed_path.exists() and registry_path.exists()):
        return
    feed = json.loads(feed_path.read_text(encoding="utf-8"))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    columns = registry["columns"]
    rows = [dict(zip(columns, row)) for row in registry["rows"]]
    by_id = {row["id"]: row for row in rows}
    stats = feed["stats"]
    season = feed["season"]
    label = feed["name"]

    snapshot_path = snapshot_dir / f"{feed['guide_date']}.json"
    check.expect(snapshot_path.exists(), f"{label}: snapshot {snapshot_path.name} missing")
    snapshot = (json.loads(snapshot_path.read_text(encoding="utf-8"))
                if snapshot_path.exists() else None)
    check.expect(feed["snapshots"] == guides_through(snapshot_dir, season),
                 f"{label}: feed.snapshots does not list the archived snapshots")
    check_guide_season(check, label, org, feed, snapshot_dir)

    # 1. Counts survive snapshot -> registry -> feed, and every hound sits
    #    under the breed header its registration prefix expects.
    if snapshot:
        snapshot_ids = [dog["id"] for section in snapshot["sections"] for dog in section["dogs"]]
        check.expect(len(snapshot_ids) == len(rows) == stats["hounds_registry"],
                     f"{label}: registry {len(rows)} vs snapshot {len(snapshot_ids)} "
                     f"vs stats {stats['hounds_registry']}")
        check.expect(set(snapshot_ids) == set(by_id),
                     f"{label}: registry ids differ from the snapshot")
        expected_sections = spec["expected_sections"]
        if expected_sections:
            for section in snapshot["sections"]:
                prefixes = {dog["prefix"] for dog in section["dogs"]}
                check.expect(
                    all(expected_sections.get(p) == section["breed_raw"] for p in prefixes),
                    f"{label}: {sorted(prefixes)} filed under {section['breed_raw']!r}",
                )
            check.expect(
                {s["breed_raw"] for s in snapshot["sections"]} == set(expected_sections.values()),
                f"{label}: the guide's breed headers changed",
            )
        else:
            homes: dict[str, set[str]] = {}
            for section in snapshot["sections"]:
                for dog in section["dogs"]:
                    homes.setdefault(dog["prefix"], set()).add(section["breed_raw"])
            check.expect(all(len(v) == 1 for v in homes.values()),
                         f"{label}: a registration prefix appears under two breeds")
    check.expect(len(set(by_id)) == len(rows), f"{label}: duplicate ids in the registry")
    # NOTRA re-uses a number with a letter (SW-225A) and lists hounds still
    # waiting for one as FTE or PEND.
    id_pattern = spec.get("id_pattern", r"^[A-Z]{1,8}-(\d+[A-Z]?|FTE|PEND)(-\d+)?$")
    check.expect(all(re.match(id_pattern, row["id"]) for row in rows),
                 f"{label}: an id does not match {id_pattern}")
    duplicates = [row for row in rows if row.get("duplicate_of")]
    check.expect(all(row["id"].startswith(row["duplicate_of"] + "-") for row in duplicates),
                 f"{label}: a duplicate_of does not match its id")
    check.expect(len(duplicates) == stats["hounds_duplicate_numbers"],
                 f"{label}: stats.hounds_duplicate_numbers is {stats['hounds_duplicate_numbers']}, "
                 f"registry has {len(duplicates)}")

    sections = feed["sections"]
    check.expect(stats["breeds"] == len(sections), f"{label}: stats.breeds != len(sections)")
    check.expect(sum(s["registry"] for s in sections) == len(rows),
                 f"{label}: section registry counts do not sum to the registry")
    by_slug: dict[str, list[dict]] = {}
    for row in rows:
        by_slug.setdefault(row["breed_slug"], []).append(row)
    check.expect({s["slug"] for s in sections} == set(by_slug),
                 f"{label}: section slugs differ from the registry's breed slugs")

    # 2. The feed is the active subset, and agrees with the registry.
    active_rows = [row for row in rows if row["active"]]
    check.expect(len(feed["dogs"]) == len(active_rows) == stats["hounds_active"],
                 f"{label}: feed dogs {len(feed['dogs'])} vs active registry rows "
                 f"{len(active_rows)} vs stats {stats['hounds_active']}")
    shared = ["call_name", "registered_name", "owner_raw", "ytd", "rank_breed",
              "rank_all", "last_raced"] + spec["waves"]
    for dog in feed["dogs"]:
        row = by_id.get(dog["id"])
        check.expect(row is not None and all(dog.get(f) == row.get(f) for f in shared),
                     f"{label}: {dog['id']} differs between feed and registry")
    check.expect(stats["hounds_ytd"] == sum((row["ytd"] or 0) > 0 for row in rows),
                 f"{label}: stats.hounds_ytd is not the count of hounds with points")
    # last_raced is the newest listed meet's date, or None when a meet from
    # the same year or later carries only an undated code (AOK9's 2025-S67):
    # the pages then show that year instead of an older date.
    last_raced_file = spec.get("last_raced_file")
    page: dict[str, str] = {}
    if last_raced_file:
        run_path = ROOT / last_raced_file
        check.expect(run_path.exists(), f"{label}: {last_raced_file} missing")
        if run_path.exists():
            run = json.loads(run_path.read_text(encoding="utf-8"))
            page = {r["call_name"]: r["last_meet"] for r in run["rows"]}
            by_call = {row["call_name"]: row for row in rows}
            check.expect(len(page) == len(run["rows"]), f"{label}: {last_raced_file} repeats a call name")
            check.expect(all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", when) and when <= run["fetched"]
                             for when in page.values()),
                         f"{label}: a last meet in {last_raced_file} is malformed or after its fetch")
            # A dog can reach the page before the guide lists it (WRA's
            # "showtime", first raced October 24, 2026, on the page two days
            # later with no registered name); a few such names are kept in
            # the feed's meets_run_unmatched, more would be a broken join.
            unlisted = sorted(name for name in page if name not in by_call)
            check.expect(len(unlisted) <= spec.get("meets_run_unmatched_max", 0),
                         f"{label}: {last_raced_file} names {len(unlisted)} dogs the guide does not list: {unlisted[:5]}")
            check.expect(all(by_call[name]["active"] for name in page if name in by_call),
                         f"{label}: {last_raced_file} names a dog not on the active list")
            check.expect(feed.get("meets_run_date") == run["fetched"]
                         and feed.get("meets_run_unmatched") == unlisted,
                         f"{label}: the feed's Meets Run by Dog date or join disagrees with the file")
            check.expect(stats.get("raced_two_years") == len(page) - len(unlisted),
                         f"{label}: stats.raced_two_years is not the guide's dogs on the Meets Run page")
            body = run_path.read_text(encoding="utf-8")
            check.expect(not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+|\(\d{3}\)\s*\d{3}-\d{4}", body),
                         f"{label}: {last_raced_file} carries contact details")
    for row in rows:
        if last_raced_file:
            check.expect(row["last_raced"] == page.get(row["call_name"]),
                         f"{label}: {row['id']} last_raced {row['last_raced']} is not its Meets Run date")
            continue
        listed = [meet for stream in spec["meet_streams"] for meet in row[stream]]
        dated = [meet[2] for meet in listed if meet[2]]
        undated_years = [meet[1] for meet in listed if meet[1] and not meet[2]]
        expected = max(dated) if dated else None
        if expected and undated_years and max(undated_years) >= int(expected[:4]):
            expected = None
        check.expect(row["last_raced"] == expected,
                     f"{label}: {row['id']} last_raced {row['last_raced']} "
                     f"!= {expected} from its listed meets")
    if spec.get("undated_meets"):
        # WRA's report dates no meet: racing this year is a last meet in the
        # season on the Meets Run by Dog page, and every dog with points this
        # year must have one.
        raced = [row for row in rows if (row["last_raced"] or "").startswith(str(season))]
        check.expect(stats["hounds_raced"] == len(raced) and stats["breeds_raced"] == (1 if raced else 0),
                     f"{label}: stats.hounds_raced {stats['hounds_raced']} vs {len(raced)} re-counted")
        check.expect(all((row["last_raced"] or "").startswith(str(season))
                         for row in rows if (row["ytd"] or 0) > 0),
                     f"{label}: a dog with points this year has no meet this year on the Meets Run page")
        check.expect(stats["hounds_ytd"] <= stats["hounds_raced"] <= stats["hounds_active"],
                     f"{label}: points {stats['hounds_ytd']} / raced {stats['hounds_raced']} / "
                     f"active {stats['hounds_active']} are out of order")
    else:
        raced = [row for row in rows
                 if any(meet[1] == season for stream in spec["meet_streams"] for meet in row[stream])]
        check.expect(stats["hounds_raced"] == len(raced),
                     f"{label}: stats.hounds_raced {stats['hounds_raced']} vs {len(raced)} re-counted")
        check.expect(stats["breeds_raced"] == len({row["breed_slug"] for row in raced}),
                     f"{label}: stats.breeds_raced disagrees with a re-count")
        check.expect(stats["hounds_ytd"] <= stats["hounds_raced"] <= stats["hounds_active"],
                     f"{label}: points {stats['hounds_ytd']} / raced {stats['hounds_raced']} / "
                     f"active {stats['hounds_active']} are out of order")
    for section in sections:
        members = by_slug.get(section["slug"], [])
        check.expect(section["registry"] == len(members)
                     and section["active"] == sum(bool(m["active"]) for m in members)
                     and section["ytd"] == sum((m["ytd"] or 0) > 0 for m in members),
                     f"{label}: section counts wrong for {section['breed']}")

    # 3. Standings: competition ranking on this season's points, per breed
    #    and overall, and on career points.
    for slug, members in by_slug.items():
        expected = _racing_rank(members, "ytd")
        check.expect(all(m["rank_breed"] == expected[m["id"]] for m in members),
                     f"{label}: breed standings disagree for {slug}")
        leaders = sorted((m for m in members if m["rank_breed"] == 1),
                         key=lambda m: m["call_name"])
        section = next(s for s in sections if s["slug"] == slug)
        check.expect(
            (section["leader"] or {}).get("id") == (leaders[0]["id"] if leaders else None),
            f"{label}: section leader wrong for {slug}",
        )
    expected_all = _racing_rank(rows, "ytd")
    check.expect(all(row["rank_all"] == expected_all[row["id"]] for row in rows),
                 f"{label}: all-breed standings disagree")
    check.expect(any(row["rank_all"] == 1 for row in rows) == (stats["hounds_ytd"] > 0),
                 f"{label}: nobody ranked first although hounds have points")
    for field, key in spec["career_ranks"]:
        expected_career = _racing_rank(rows, field)
        check.expect(all(row[key] == expected_career[row["id"]] for row in rows),
                     f"{label}: career standings ({key}) disagree")

    # 4. WAVE arithmetic, with the registrar's overrides tolerated in bulk
    #    but flagged one by one; grades follow the bands.
    wave_of = _WAVE_RULES[spec.get("wave_rule", "weighted")]
    for wave_field, stream in zip(spec["waves"], spec["meet_streams"]):
        rated = [row for row in rows if row[wave_field] is not None
                 and (spec.get("wave_scope") != "active" or row["active"])]
        agree = 0
        for row in rated:
            computed = wave_of(row[stream])
            if computed is not None and abs(computed - row[wave_field]) <= 0.01:
                agree += 1
        share = agree / max(1, len(rated))
        check.expect(share >= spec["wave_agreement"],
                     f"{label}: {wave_field} agrees with the rule for only {share:.1%}")
        for dog in feed["dogs"]:
            computed = wave_of(by_id[dog["id"]][stream])
            matches = (dog[wave_field] is not None and computed is not None
                       and abs(computed - dog[wave_field]) <= 0.01)
            check.expect(dog[f"{wave_field}_matches"] == matches,
                         f"{label}: {dog['id']} {wave_field}_matches flag is wrong")
        grades = spec.get("grades")
        if grades:
            # Grades as the officer prints them: on the program's own bands
            # for all but a handful the rules move (an idle year, say).
            field = grades["field"]
            scope = [row for row in rows if row["active"]] if grades.get("active_only") else rows

            def band(value: float) -> str:
                read = round(value, grades.get("round", 6))
                return next((letter for floor, letter in grades["bands"] if read >= floor),
                            grades["floor"])

            banded = [row for row in scope if row[field] in ("A", "B", "C", "D")
                      and row[wave_field] is not None]
            agree = sum(band(row[wave_field]) == row[field] for row in banded)
            check.expect(agree >= grades["min_share"] * len(banded),
                         f"{label}: grades follow the bands for only {agree} of {len(banded)}")
            allowed = {"A", "B", "C", "D", *grades.get("extra", ())}
            check.expect(all(row[field] in allowed or row[field] is None for row in scope),
                         f"{label}: a grade outside {sorted(allowed)}")
            # A figure the officer left ungraded stays blank, as printed; more
            # than a few would mean the grade column was misread.
            ungraded = [row["id"] for row in scope
                        if row[field] is None and row[wave_field] is not None]
            check.expect(len(ungraded) <= grades.get("ungraded_max", 0),
                         f"{label}: {len(ungraded)} with a {wave_field} but no grade: {ungraded[:5]}")
        else:
            grade_field = {"wave": "grade", "bwave": "bgrade", "mwave": "mgrade"}[wave_field]
            for row in rows:
                value = row[wave_field]
                expected = (None if value is None else "A" if value >= 11 else "B" if value >= 8
                            else "C" if value >= 5.5 else "D")
                check.expect(row[grade_field] == expected,
                             f"{label}: {row['id']} grade {row[grade_field]} for WAVE {value}")

    # 5. Meet codes decode to plausible years and, where the scheme gives
    #    one, dates. LGRA numbered meets sequentially before 2012 and by
    #    day of the year since; AOK9 numbers them sequentially and dates
    #    only its oldest rows.
    guide_date = dt.date.fromisoformat(feed["guide_date"])
    listed = undecoded = weekend = dated = 0
    this_year: set[str] = set()
    for row in rows:
        for stream in spec["meet_streams"]:
            for code, year, when, _score, _complete in (meet[:5] for meet in row[stream]):
                listed += 1
                if year is None:
                    undecoded += 1
                    continue
                check.expect(spec.get("earliest_year", 1995) <= year <= season,
                             f"{label}: meet {code} year {year} out of range")
                if year == season:
                    this_year.add(when if spec.get("dated_meets") and when else code)
                if org == "lgra":
                    match = re.match(r"^([A-Z]{1,2})(\d{1,3})", code)
                    check.expect(bool(match) and LGRA_YEARS.get(match.group(1)) == year,
                                 f"{label}: meet {code} year {year} does not match its letters")
                    check.expect((when is not None) == (year >= 2012),
                                 f"{label}: meet {code} dated {when} for year {year}")
                if when is None:
                    continue
                dated += 1
                day = dt.date.fromisoformat(when)
                check.expect(day.year == year, f"{label}: meet {code} date {when} is not in {year}")
                check.expect(day <= guide_date, f"{label}: meet {code} dated after the guide")
                if org == "lgra":
                    check.expect(day.timetuple().tm_yday == int(match.group(2)),
                                 f"{label}: meet {code} decodes to {when}, not its own day number")
                    weekend += day.weekday() >= 5
    check.expect(listed == stats["meets_listed"] and undecoded == stats["meets_undecoded"],
                 f"{label}: meet counts {listed}/{undecoded} vs stats "
                 f"{stats['meets_listed']}/{stats['meets_undecoded']}")
    check.expect(undecoded <= max(5, listed * spec.get("undecoded_share", 0.002)),
                 f"{label}: {undecoded} undecodable meet codes of {listed}")
    if org == "lgra":
        check.expect(weekend / max(1, dated) >= 0.85,
                     f"{label}: only {weekend / max(1, dated):.0%} of dated meets fall on a weekend")
    if spec.get("undated_meets"):
        # Counted from WRA's meet list (verified meets of the season up to
        # the report's date), which the snapshot keeps.
        meet_dates = (snapshot or {}).get("meet_dates", [])
        check.expect(len(meet_dates) == stats["meets_this_year"],
                     f"{label}: meets this year {stats['meets_this_year']} vs {len(meet_dates)} listed")
        check.expect(all(day.startswith(str(season)) and day <= feed["guide_date"] for day in meet_dates),
                     f"{label}: a verified meet outside the season or after the report")
    else:
        check.expect(len(this_year) == stats["meets_this_year"],
                     f"{label}: meets this year {len(this_year)} vs stats {stats['meets_this_year']}")

    # 6. Titles follow the points columns.
    for stat_key, flag, earned in spec["champion"]:
        check.expect(stats[stat_key] == sum(earned(row) for row in rows),
                     f"{label}: stats.{stat_key} is not the count of hounds the {flag} rule titles")
        for dog in feed["dogs"]:
            check.expect(dog["titled"][flag] == earned(dog),
                         f"{label}: {dog['id']} titled.{flag} disagrees with the points columns")
    if org == "aok9":
        check.expect(
            stats["titled_champion"] == sum(
                (row["brc"] or 0) >= 12
                or ((row["brc"] or 0) + (row["mrc"] or 0) >= 12 and (row["mrc"] or 0) >= 2)
                for row in rows),
            f"{label}: stats.titled_champion is not the count of dogs with a BRC or MRC")
    if org == "wra":
        _check_wra_titles(check, label, rows, feed)
    if org == "notra-whippets":
        # The SORC turns on sex (5.4), which the guide does not print: it is
        # the recorder's title record, and only an ORC holder can have one.
        for row in rows:
            record = row["title_record"] or {}
            check.expect(row["titled"]["sorc"] == bool(record.get("sorc")),
                         f"{label}: {row['id']} titled.sorc disagrees with the title record")
            # A cell naming a title needs the 15 points; a stray cell (SQUIRREL's
            # holds a misplaced meet code) names none and is left as written.
            names_title = bool(record.get("orc_meet") or record.get("orc_date") or record.get("sorc"))
            check.expect(not names_title or (row["orc"] or 0) >= 15,
                         f"{label}: {row['id']} has a title record without 15 ORC points")
        check.expect(stats["titled_sorc"] == sum(bool(row["titled"]["sorc"]) for row in rows),
                     f"{label}: stats.titled_sorc is not the count of SORC records")
        check.expect(stats["hounds_restricted"] == sum(bool(row["restricted"]) for row in rows),
                     f"{label}: stats.hounds_restricted disagrees with the registry")
        for row in rows:
            years = [meet[1] for meet in row["meets"] if meet[1]]
            check.expect(row["last_year"] == (max(years) if years else None),
                         f"{label}: {row['id']} last_year is wrong")
    for field, flag in spec["supreme"]:
        for dog in feed["dogs"]:
            level = int((dog[field] or 0) // 30)
            check.expect(dog["titled"][flag] == level,
                         f"{label}: {dog['id']} titled.{flag} != {field} // 30")
    if org == "lgra":
        named = [dog for dog in feed["dogs"]
                 if any(re.match(r"^S?GRC\d*$", t, re.IGNORECASE) for t in dog["titles"])]
        agree = sum((dog["grc"] or 0) >= 12 for dog in named)
        check.expect(agree >= 0.95 * len(named),
                     f"{label}: {len(named) - agree} hounds carry GRC in their name "
                     f"without 12 points")

    # 7. Owners re-summed over the active hounds, one row per surname per breed.
    expected_owners: dict[str, dict] = {}
    for dog in feed["dogs"]:
        for party in dog["owners"]:
            entry = expected_owners.setdefault(
                f"{party['key']}|{dog['breed_slug']}",
                {"hounds": 0, "best": None, **{f: 0.0 for f in spec["owner_sums"]}})
            entry["hounds"] += 1
            for f in spec["owner_sums"]:
                entry[f] += dog.get(f) or 0
            best = dog.get(spec["owner_best"])
            if best is not None:
                entry["best"] = best if entry["best"] is None else max(entry["best"], best)
    check.expect(len(feed["owners"]) == len(expected_owners) == stats["owners_active"],
                 f"{label}: owner count {len(feed['owners'])} vs {len(expected_owners)}")
    for owner in feed["owners"]:
        expected = expected_owners.get(owner["key"])
        check.expect(owner["key"] == f"{owner['surname_key']}|{owner['breed_slug']}"
                     and owner["breeds"] == [owner["breed"]],
                     f"{label}: owner {owner['key']} is not one surname within one breed")
        check.expect(
            expected is not None and owner["hounds"] == expected["hounds"]
            and all(abs(owner[f] - expected[f]) < 0.001 for f in spec["owner_sums"])
            and owner[f"best_{spec['owner_best']}"] == expected["best"],
            f"{label}: owner {owner['key']} aggregates disagree",
        )

    # 8. Movement against the previous snapshot, or none at all.
    previous = feed["previous_guide_date"]
    if previous is None:
        check.expect(all(dog["movement"] is None for dog in feed["dogs"]),
                     f"{label}: movement present without a previous guide")
        check.expect(feed["titles_since_previous"] == [],
                     f"{label}: titles_since_previous without a previous guide")
    else:
        prior = json.loads((snapshot_dir / f"{previous}.json").read_text(encoding="utf-8"))
        prior_ids = {dog["id"]: dog for section in prior["sections"] for dog in section["dogs"]}
        for dog in feed["dogs"]:
            move = dog["movement"]
            before = prior_ids.get(dog["id"])
            check.expect(move is not None and move["since"] == previous
                         and move["new"] == (before is None),
                         f"{label}: {dog['id']} movement.new is wrong")
            if before is not None and move:
                expected_delta = (round(dog["ytd"] - before["ytd"], 3)
                                  if dog["ytd"] is not None and before["ytd"] is not None
                                  else None)
                check.expect(move["ytd_delta"] == expected_delta,
                             f"{label}: {dog['id']} ytd_delta disagrees")

    # 8b. The hub's "What's new": titles measured against the newest guide on
    # file at least 28 days older than this one (the oldest when none is),
    # each row a hound in this feed, none listed twice. Titles only build up,
    # so everything new since the previous guide is new since an older one
    # too, and from the same guide the two lists are the same.
    from datetime import date as _date, timedelta as _timedelta
    recent = feed.get("titles_recent")
    on_file = feed["snapshots"]
    if len(on_file) < 2:
        check.expect(recent is None, f"{label}: titles_recent with one guide on file")
    else:
        cutoff = (_date.fromisoformat(feed["guide_date"]) - _timedelta(days=28)).isoformat()
        older = [day for day in on_file[:-1] if day <= cutoff]
        check.expect(recent is not None and recent["since"] == (older[-1] if older else on_file[0]),
                     f"{label}: titles_recent is not measured from the guide 28 days back")
        rows = (recent or {}).get("titles", [])
        by_id = {dog["id"]: dog for dog in feed["dogs"]}
        for row in rows:
            dog = by_id.get(row["id"])
            check.expect(dog is not None and dog.get("active", True)
                         and (row["call_name"], row["breed"]) == (dog["call_name"], dog["breed"]),
                         f"{label}: titles_recent {row['id']} is not a hound in the feed")
        found = {(row["id"], row["title"]) for row in rows}
        check.expect(len(found) == len(rows), f"{label}: titles_recent lists a title twice")
        since_previous = {(row["id"], row["title"]) for row in feed["titles_since_previous"]}
        if recent and previous and recent["since"] == previous:
            check.expect(found == since_previous,
                         f"{label}: titles_recent and titles_since_previous differ from the same guide")
        elif recent and previous and recent["since"] < previous:
            check.expect(since_previous <= found,
                         f"{label}: titles new since the previous guide missing from titles_recent: "
                         f"{sorted(since_previous - found)[:3]}")

    # 9. Nothing personal beyond names travels into the published data.
    for path in (feed_path, registry_path, snapshot_path):
        if not path.exists():
            continue
        body = path.read_text(encoding="utf-8")
        for name, pattern in (
            ("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
            ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}"),
            ("street address",
             r"\b\d{2,5}\s+\w+\s+(?:Ave|Avenue|St|Street|Rd|Road|Dr|Drive|Ln|Lane)\b"),
        ):
            found = re.findall(pattern, body, re.IGNORECASE)
            check.expect(not found, f"{label}: {path.name} contains a {name}: {found[:2]}")


def _competition_places(points: list[float]) -> list[int]:
    """Places for a list already sorted by points, high first: ties share a
    place and the next place skips (CWA's own rule for its standings)."""
    places, last, place = [], None, 0
    for position, value in enumerate(points, 1):
        if value != last:
            last, place = value, position
        places.append(place)
    return places


def check_cwa(check: Checker) -> None:
    """data/cwa.json and data/cwa-registry.json against the newest snapshot
    under data/cwa/snapshots: the grading guides row for row (averages by
    CWA's rule, grades by its bands, racing this year), the standings as CWA
    charts them (places by its tie rule, each chart's own date), the
    all-time list with sex from CWA's dog and bitch lists, and every title
    row, ineligible ones flagged and left out of the counts."""
    import datetime as dt

    feed_path = ROOT / "data" / "cwa.json"
    registry_path = ROOT / "data" / "cwa-registry.json"
    snapshot_dir = ROOT / "data" / "cwa" / "snapshots"
    label = "CWA"
    check.expect(feed_path.exists() and registry_path.exists(),
                 f"{label}: data/cwa.json or data/cwa-registry.json missing; run tools/cwa.py")
    if not (feed_path.exists() and registry_path.exists()):
        return
    feed = json.loads(feed_path.read_text(encoding="utf-8"))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    stats = feed["stats"]
    check.expect(feed["snapshots"] == guides_through(snapshot_dir, feed["season"]),
                 f"{label}: feed.snapshots does not list the archived snapshots")
    check.expect(feed["season"] <= OPEN["cwa"],
                 f"{label}: shows {feed['season']}, but tools/season.py has {OPEN['cwa']} open")
    snapshot_path = snapshot_dir / f"{feed['guide_date']}.json"
    check.expect(snapshot_path.exists(), f"{label}: snapshot {snapshot_path.name} missing")
    if not snapshot_path.exists():
        return
    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
    season = snap["season"]

    # 1. The grading guides, row for row, with what the site derives.
    columns = feed["whippet_columns"]
    check.expect(registry["columns"] == columns, f"{label}: registry and feed columns differ")
    current = [dict(zip(columns, row)) for row in feed["whippets"]]
    others = [dict(zip(columns, row)) for row in registry["rows"]]
    archived = [w for w in others if w["on"] == "archive"]
    list_only = [w for w in others if w["on"] == "lists"]
    check.expect(len(archived) + len(list_only) == len(others), f"{label}: a registry row is neither archive nor list-only")
    ids = [w["id"] for w in current + others]
    check.expect(len(set(ids)) == len(ids), f"{label}: a whippet id repeats")
    id_set = set(ids)
    raw_keys = ("cwa_no", "call_name", "registered_name", "owner_raw", "grade", "avg", "dpc_points",
                "dpc_status", "hc", "arx_points", "arx_status", "narx", "trp_meets", "trp_status",
                "dq", "dq_date", "meets", "pr_points", "year_last_run", "never_raced", "completed_meets")
    for where, rows in (("current", current), ("archive", archived)):
        kept = snap["guide"][where]["rows"]
        check.expect(Counter(json.dumps([w[k] for k in raw_keys]) for w in rows)
                     == Counter(json.dumps([row[k] for k in raw_keys]) for row in kept),
                     f"{label}: the {where} guide rows differ from the snapshot")
    for w in current + archived:
        check.expect(w["on"] in ("current", "archive"), f"{label}: {w['id']} sits on {w['on']}")
        base = w["duplicate_of"] or w["id"]
        check.expect(w["id"] == base or re.fullmatch(re.escape(base) + r"-\d+", w["id"]),
                     f"{label}: {w['id']} does not follow its number {base}")
        if w["cwa_no"] and re.fullmatch(r"[0-9A-Za-z]+", w["cwa_no"]):
            check.expect(base == w["cwa_no"], f"{label}: {w['id']} is not keyed by its CWA number {w['cwa_no']}")
        listed = [meet[2] for meet in w["meets"] if meet[2] is not None]
        mean = sum(listed) / len(listed) if listed else 0.0
        check.expect(abs(w["avg_computed"] - mean) <= 1e-6,
                     f"{label}: {w['id']} avg_computed {w['avg_computed']} is not its meets' mean")
        dated = [meet[0] for meet in w["meets"] if meet[0]]
        check.expect(w["last_raced"] == (max(dated) if dated else None), f"{label}: {w['id']} last_raced is wrong")
        check.expect(all(day <= dt.date.today().isoformat() for day in dated),
                     f"{label}: {w['id']} has a meet after today")
    shared = sum(w["duplicate_of"] is not None for w in archived)
    check.expect(stats["archive_listed"] == len(archived) and stats["archive_shared_numbers"] == shared
                 and stats["list_only"] == len(list_only) and stats["whippets_current"] == len(current),
                 f"{label}: guide counts disagree")
    # A whippet whose last run is in a later year still ran this season when
    # one of the meets the guide lists for it says so.
    ran = [w for w in current if w["year_last_run"] == season
           or ((w["year_last_run"] or 0) > season and any(str(meet[0])[:4] == str(season) for meet in w["meets"]))]
    check.expect(stats["raced_this_year"] == len(ran)
                 and stats["never_raced"] == sum(bool(w["never_raced"]) for w in current),
                 f"{label}: racing this year or never raced disagrees")
    # CWA's rule: the average of the last three completed meets; grades A 15
    # and up, B 10, C 5, D below, FTE before the first meet, a grade dropped
    # for a year idle. The published figures govern; most follow the rule.
    with_meets = [w for w in current if w["meets"] and w["avg"] is not None]
    agree = sum(abs(w["avg"] - w["avg_computed"]) <= 0.01 for w in with_meets)
    check.expect(abs(stats["avg_agreement"] - round(agree / max(1, len(with_meets)), 4)) < 1e-9
                 and agree >= 0.95 * len(with_meets),
                 f"{label}: averages follow CWA's rule for {agree} of {len(with_meets)}")

    def band(value: float) -> str:
        return "A" if value >= 15 else "B" if value >= 10 else "C" if value >= 5 else "D"

    graded = [w for w in current if w["grade"] in ("A", "B", "C", "D") and w["avg"] is not None]
    in_band = sum(band(round(w["avg"], 1)) == w["grade"] for w in graded)
    check.expect(in_band >= 0.85 * len(graded), f"{label}: grades follow the bands for only {in_band} of {len(graded)}")
    check.expect(stats["grades_current"] == dict(sorted(Counter(w["grade"] or "" for w in current).items())),
                 f"{label}: the grade counts disagree")

    # 2. Standings: CWA's rows, in place order, places by its tie rule.
    check.expect(set(feed["standings"]) == {"racing", "high_combined"},
                 f"{label}: standings carry {sorted(feed['standings'])}, not racing and High Combined")
    for kind, chart in feed["standings"].items():
        kept = snap["standings"][kind]
        rows = chart["rows"]
        check.expect([{k: v for k, v in row.items() if k != "dog"} for row in rows] == kept["rows"],
                     f"{label}: {kind} rows differ from the snapshot")
        points = [row["points"] for row in rows]
        check.expect(points == sorted(points, reverse=True), f"{label}: {kind} is not in points order")
        # Ties share a place, or the chart numbers its rows straight down, as
        # CWA's final 2026 racing standings do. Either is shown as printed.
        check.expect([row["place"] for row in rows] in (_competition_places(points), list(range(1, len(rows) + 1))),
                     f"{label}: {kind} places neither share ties nor number the rows straight down")
        check.expect(chart["as_of"] == kept["as_of"] and chart["as_of"] <= feed["guide_date"]
                     and chart["as_of"].startswith(str(season)),
                     f"{label}: {kind} date {chart['as_of']} is off")
        # Final only when CWA's own heading says so, and then for the whole year.
        check.expect(chart["final"] == ("final" in chart["label"].lower()) == stats[f"{kind}_final"]
                     and (not chart["final"] or chart["as_of"] == f"{season}-12-31"),
                     f"{label}: {kind} is marked final {chart['final']}, CWA's heading reads {chart['label']!r}")
        for row in rows:
            check.expect(row["dog"] in id_set, f"{label}: {kind} row {row['call_name']} has no whippet")
    check.expect(feed["guide_date"] == max([c["as_of"] for c in feed["standings"].values()] + [stats["guide_updated"]]),
                 f"{label}: the snapshot date is not the newest of the guide's and the charts' dates")
    racing = feed["standings"]["racing"]["rows"]
    top = min(racing, key=lambda row: (row["place"], row["call_name"])) if racing else None
    check.expect(stats["leader"] == ({"dog": top["dog"], "call_name": top["call_name"], "points": top["points"]}
                                     if top else None), f"{label}: the leader is not racing's first place")
    check.expect(stats["racing_listed"] == len(racing)
                 and stats["high_combined_listed"] == len(feed["standings"]["high_combined"]["rows"]),
                 f"{label}: standings counts disagree")

    # 3. All-time: the whole list, and each whippet's sex from CWA's own
    #    dog and bitch lists.
    listed = snap["all_time"]
    rows = feed["all_time"]["rows"]
    check.expect([{k: row[k] for k in ("place", "name", "owners", "points")} for row in rows]
                 == listed["all"]["rows"], f"{label}: the all-time rows differ from the snapshot")
    dog_names = {row["name"] for row in listed["dogs"]["rows"]}
    bitch_names = {row["name"] for row in listed["bitches"]["rows"]}
    check.expect(not (dog_names & bitch_names), f"{label}: a whippet is on both the dog and bitch lists")
    for row in rows:
        expected = "dog" if row["name"] in dog_names else "bitch" if row["name"] in bitch_names else None
        check.expect(row["sex"] in (expected, None) and (expected is None or row["sex"] == expected),
                     f"{label}: {row['name']} sex {row['sex']} vs the lists' {expected}")
        check.expect(row["dog"] in id_set, f"{label}: all-time row {row['name']} has no whippet")
    points = [row["points"] for row in rows]
    check.expect(points == sorted(points, reverse=True) and all(p >= 50 for p in points),
                 f"{label}: the all-time list is out of order or under 50 points")
    check.expect(stats["all_time_listed"] == len(rows), f"{label}: stats.all_time_listed is wrong")

    # 4. Titles: every row of every sheet, unpacked by the feed's own columns.
    titles = [dict(zip(feed["title_columns"], row)) for row in feed["titles"]]
    from_snapshot = Counter((code, row["title"], row["name"], row["earned"], row["year"], row["status"])
                            for code, sheet in snap["titles"].items() for row in sheet["rows"])
    in_feed = Counter((row["base"], row["title"], row["name"], row["earned"], row["year"], row["status"])
                      for row in titles)
    check.expect(from_snapshot == in_feed, f"{label}: title rows differ from the snapshot")
    today = dt.date.today().isoformat()
    used: set[str] = set()
    for row in titles:
        check.expect(row["status"] in (None, "ineligible"), f"{label}: unknown status {row['status']}")
        check.expect(row["earned"] is None or (row["earned"] <= today and row["earned"][:4] == str(row["year"])),
                     f"{label}: {row['base']} {row['name']} earned {row['earned']} / {row['year']}")
        check.expect(row["year"] is None or 1991 <= row["year"] <= season,
                     f"{label}: {row['base']} {row['name']} year {row['year']} out of range")
        check.expect(row["title"].startswith(row["base"]), f"{label}: level {row['title']} under {row['base']}")
        check.expect(row["dog"] in id_set, f"{label}: title row {row['name']} has no whippet")
        used.add(row["dog"])
    used |= {row["dog"] for row in rows} | {row["dog"] for chart in feed["standings"].values() for row in chart["rows"]}
    check.expect({w["id"] for w in list_only} <= used, f"{label}: a list-only whippet is on no list")
    awarded = [row for row in titles if row["status"] is None]
    check.expect(stats["titles_total"] == len(awarded)
                 and stats["titles_ineligible"] == len(titles) - len(awarded),
                 f"{label}: title totals disagree")
    this_year = Counter(row["base"] for row in awarded if row["year"] == season)
    check.expect(stats["titles_this_year"] == sum(this_year.values())
                 and stats["titles_this_year_by_base"] == dict(this_year),
                 f"{label}: titles this year disagree")
    for code, key in (("ARX", "arx_total"), ("TRP", "trp_total"), ("DPC", "dpc_total")):
        check.expect(stats[key] == sum(row["base"] == code for row in awarded), f"{label}: stats.{key} is wrong")

    # 5. Nothing personal beyond names: CWA's pages carry a contact address.
    for path in (feed_path, registry_path, snapshot_path):
        body = path.read_text(encoding="utf-8")
        for name, pattern in (("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
                              ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}")):
            found = re.findall(pattern, body)
            check.expect(not found, f"{label}: {path.name} contains a {name}: {found[:2]}")


def _singles_same_dog(singles: dict, sprint: dict) -> bool:
    """The number matched; the call names or the registered names agree."""
    norm = lambda text: re.sub(r"[^a-z0-9]", "", (text or "").lower())
    a, b = norm(singles["call_name"]), norm(sprint["call_name"])
    if a and b and (a.startswith(b) or b.startswith(a)):
        return True
    ra, rb = norm(singles["registered_name"])[:15], norm(sprint["registered_name"])[:15]
    return bool(ra) and ra == rb


def check_singles(check: Checker) -> None:
    """Re-derive data/aok9-singles.json from its snapshot and the sprint registry."""
    import datetime as dt

    feed_path = ROOT / "data" / "aok9-singles.json"
    snapshot_dir = ROOT / "data" / "aok9-singles" / "snapshots"
    registry_path = ROOT / "data" / "aok9-registry.json"
    sprint_path = ROOT / "data" / "aok9.json"
    check.expect(feed_path.exists(), "AOK9 Singles: feed missing; run tools/aok9_singles.py")
    if not (feed_path.exists() and registry_path.exists() and sprint_path.exists()):
        return
    feed = json.loads(feed_path.read_text(encoding="utf-8"))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    sprint = json.loads(sprint_path.read_text(encoding="utf-8"))
    rows = [dict(zip(registry["columns"], row)) for row in registry["rows"]]
    by_id = {row["id"]: row for row in rows}
    label = feed["name"]
    season = feed["season"]
    stats = feed["stats"]
    dogs = feed["dogs"]

    snapshot_path = snapshot_dir / f"{feed['guide_date']}.json"
    check.expect(snapshot_path.exists(), f"{label}: snapshot {snapshot_path.name} missing")
    check.expect(feed["snapshots"] == guides_through(snapshot_dir, season),
                 f"{label}: feed.snapshots does not list the archived snapshots")
    check_guide_season(check, label, "aok9-singles", feed, snapshot_dir)
    snapshot = (json.loads(snapshot_path.read_text(encoding="utf-8"))
                if snapshot_path.exists() else None)

    # 1. Every snapshot row is one dog in the feed, on a page of its own.
    if snapshot:
        snap_dogs = [dog for section in snapshot["sections"] for dog in section["dogs"]]
        check.expect(len(snap_dogs) == len(dogs) == stats["dogs_listed"],
                     f"{label}: {len(dogs)} dogs vs {len(snap_dogs)} in the snapshot "
                     f"vs stats {stats['dogs_listed']}")
        check.expect(
            sorted(d["reg"] for d in dogs)
            == sorted(dog.get("duplicate_of") or dog["id"] for dog in snap_dogs),
            f"{label}: registration numbers differ from the snapshot")
        homes: dict[str, set[str]] = {}
        for section in snapshot["sections"]:
            for dog in section["dogs"]:
                homes.setdefault(dog["prefix"], set()).add(section["breed_raw"])
        check.expect(all(len(v) == 1 for v in homes.values()),
                     f"{label}: a registration prefix appears under two breeds")
        check.expect(
            stats["dogs_duplicate_numbers"] == sum("duplicate_of" in dog for dog in snap_dogs),
            f"{label}: stats.dogs_duplicate_numbers disagrees with the snapshot")
    ids = [d["id"] for d in dogs]
    check.expect(len(set(ids)) == len(ids), f"{label}: two dogs share a page id")
    check.expect(all(re.match(r"^[A-Z]{1,8}-\d+(-\d+)?(-S\d*)?$", i) for i in ids),
                 f"{label}: a page id does not look like PREFIX-NUMBER")

    # 2. The join to the sprint registry: a Singles dog takes its sprint twin's
    #    page, found by number with the names agreeing or, where the two sheets
    #    number the dog differently, by breed, whole registered name, owner and
    #    call name together. A number the sprint guide gives another dog is
    #    never reused.
    norm = lambda text: re.sub(r"[^a-z0-9]", "", (text or "").lower())
    same_identity = lambda a, b: (
        a["breed_slug"] == b["breed_slug"] and norm(a["registered_name"])
        and norm(a["registered_name"]) == norm(b["registered_name"])
        and norm(a["owner_raw"]) == norm(b["owner_raw"])
        and norm(a["call_name"]) and norm(b["call_name"])
        and (norm(a["call_name"]).startswith(norm(b["call_name"]))
             or norm(b["call_name"]).startswith(norm(a["call_name"]))))
    for d in dogs:
        candidates = [row for row in rows
                      if row["id"] == d["reg"] or re.fullmatch(re.escape(d["reg"]) + r"-\d+", row["id"])]
        twins = [row for row in candidates if _singles_same_dog(d, row)]
        if d["sprint"]:
            row = by_id.get(d["id"])
            if d.get("joined_by") == "name":
                check.expect(row is not None and same_identity(d, row) and not twins,
                             f"{label}: {d['id']} is joined by name without an exact identity match")
            else:
                check.expect(d.get("joined_by") == "number" and row is not None
                             and any(t["id"] == row["id"] for t in twins),
                             f"{label}: {d['id']} is joined to a sprint row whose names disagree")
            if row is not None:
                racing = bool(row["meets_breed"] or row["meets_mixed"]) or any(
                    (row[f] or 0) > 0 for f in ("brc", "nbrc", "mrc", "nmrc", "trc", "ytd"))
                check.expect(d["sprint_racing"] == racing,
                             f"{label}: {d['id']} sprint_racing is wrong")
                check.expect(d["breed_slug"] == row["breed_slug"],
                             f"{label}: {d['id']} breed differs from its sprint row")
        else:
            check.expect(not twins and not any(same_identity(d, row) for row in rows),
                         f"{label}: {d['id']} has a sprint twin it did not take")
            check.expect(d["id"] not in by_id,
                         f"{label}: {d['id']} reuses the page of a different sprint dog")
            check.expect(not d["sprint_racing"], f"{label}: {d['id']} sprint_racing without a twin")

    #    A dog in both sheets carries every title the sprint guide writes after
    #    its name. Where the Singles records give the name bare, the dog takes
    #    the sprint guide's name, but only as the same dog: one registration
    #    number, the same owner and call name, and the Singles name (as the
    #    snapshot has it) followed by nothing but titles.
    tidy = lambda name: re.sub(r"\s+", " ", re.sub(r"[‘’`]", "'", name or "")).strip()
    title_word = lambda word: re.fullmatch(r"[A-Z]{2,6}\d*(-S)?", word) is not None
    def trailing_titles(name: str | None) -> list[str]:
        words = tidy(name).split()
        titles = []
        while words and title_word(words[-1]):
            titles.insert(0, words.pop())
        return titles
    snap_names = ({dog.get("duplicate_of") or dog["id"]: dog["registered_raw"]
                   for section in snapshot["sections"] for dog in section["dogs"]}
                  if snapshot else {})
    for d in dogs:
        row = by_id.get(d["id"]) if d["sprint"] else None
        if row is not None:
            shown = tidy(d["registered_name"]).split()
            check.expect(all(t in shown for t in trailing_titles(row["registered_name"])),
                         f"{label}: {d['id']} leaves off titles its sprint-guide name carries")
        if d.get("singles_name"):
            # The Singles name less the titles it carries; each of those must
            # still be in the sprint guide's name, or be raised there (BRC to
            # SBRC: RenneR, WH-37, November 10, 2026).
            own = trailing_titles(d["singles_name"])
            words = tidy(d["singles_name"]).split()
            bare = " ".join(words[:len(words) - len(own)])
            added = tidy(row["registered_name"])[len(bare):].split() if row else []
            check.expect(row is not None and d.get("joined_by") == "number" and d["reg"] == row["id"]
                         and norm(d["owner_raw"]) == norm(row["owner_raw"])
                         and norm(d["call_name"]) == norm(row["call_name"])
                         and d["registered_name"] == row["registered_name"]
                         and tidy(row["registered_name"]).startswith(bare + " ")
                         and all(title_word(w) for w in added)
                         and all(any(t == mine or t.endswith(mine) for t in added) for mine in own),
                         f"{label}: {d['id']} took a sprint-guide name without being the same dog "
                         f"under the same name plus titles")
            if snapshot:
                check.expect(tidy(snap_names.get(d["reg"])).startswith(bare),
                             f"{label}: {d['id']} singles_name is not the snapshot's name")

    # 3. The average is the plain mean of the listed runs; titles follow the
    #    points columns under Singles Racing Rule Book 1.0 ch. V.
    rated = [d for d in dogs if d["average"] is not None]
    agree = 0
    for d in dogs:
        times = [m[3] for m in d["meets"] if m[3] is not None and m[3] > 0]
        computed = sum(times) / len(times) if times else None
        matches = (d["average"] is not None and computed is not None
                   and abs(computed - d["average"]) <= 0.01)
        check.expect(d["average_matches"] == matches, f"{label}: {d['id']} average_matches is wrong")
        agree += matches
        check.expect(d["average"] is None or d["average"] > 0,
                     f"{label}: {d['id']} publishes a zero average as a time")
        sbc, smc = d["sbc"] or 0, d["smc"] or 0
        expected = {
            "sbc": sbc >= 12,
            "smc": sbc + smc >= 12 and smc >= 2,
            "supreme_breed": int((d["nsbc"] or 0) // 30),
            "supreme_mixed": int((d["nsmc"] or 0) // 30),
            "turtle": (d["turtle"] or 0) >= 12,
            "supreme_turtle": int((d["turtle"] or 0) // 30),
        }
        check.expect(d["titled"] == expected, f"{label}: {d['id']} titles disagree with its points")
    share = agree / max(1, len(rated))
    check.expect(share >= 0.95, f"{label}: the average matches its runs for only {share:.1%}")
    check.expect(stats["average_agreement"] == round(share, 4),
                 f"{label}: stats.average_agreement is {stats['average_agreement']}, re-derived {share:.4f}")
    for key, flag in (("titled_sbc", "sbc"), ("titled_smc", "smc"), ("titled_turtle", "turtle")):
        check.expect(stats[key] == sum(bool(d["titled"][flag]) for d in dogs),
                     f"{label}: stats.{key} is not the count of dogs so titled")
    check.expect(stats["titled_any"] == sum(any(d["titled"].values()) for d in dogs),
                 f"{label}: stats.titled_any disagrees")

    # 4. Activity, runs and meets.
    guide_date = dt.date.fromisoformat(feed["guide_date"])
    undecoded = 0
    for d in dogs:
        years = [m[1] for m in d["meets"] if m[1] is not None]
        undecoded += sum(m[1] is None for m in d["meets"])
        check.expect(d["last_year"] == (max(years) if years else None),
                     f"{label}: {d['id']} last_year is wrong")
        dated = [m[2] for m in d["meets"] if m[2]]
        undated_years = [m[1] for m in d["meets"] if m[1] and not m[2]]
        expected = max(dated) if dated else None
        if expected and undated_years and max(undated_years) >= int(expected[:4]):
            expected = None
        check.expect(d["last_raced"] == expected,
                     f"{label}: {d['id']} last_raced {d['last_raced']} != {expected}")
        # The listed runs are the three fastest, so points this year also
        # count as racing this year.
        check.expect(d["raced"] == ((season in years) or (d["ytd"] or 0) > 0),
                     f"{label}: {d['id']} raced flag is wrong")
        active = (d["ytd"] or 0) > 0 or (d["last_year"] is not None and d["last_year"] >= season - 1)
        check.expect(d["active"] == active, f"{label}: {d['id']} active flag is wrong")
        for code, year, when, _time in d["meets"]:
            if year is None:
                continue
            check.expect(1995 <= year <= season, f"{label}: meet {code} year {year} out of range")
            if when:
                day = dt.date.fromisoformat(when)
                check.expect(day.year == year and day <= guide_date,
                             f"{label}: meet {code} dated {when} out of place")
    check.expect(stats["meets_listed"] == sum(len(d["meets"]) for d in dogs)
                 and stats["meets_undecoded"] == undecoded,
                 f"{label}: meet counts disagree with the stats")
    check.expect(undecoded <= max(5, 0.01 * stats["meets_listed"]),
                 f"{label}: {undecoded} undecodable meet codes")
    raced = [d for d in dogs if d["raced"]]
    check.expect(stats["dogs_active"] == sum(d["active"] for d in dogs)
                 and stats["dogs_raced"] == len(raced)
                 and stats["breeds_raced"] == len({d["breed_slug"] for d in raced})
                 and stats["dogs_ytd"] == sum((d["ytd"] or 0) > 0 for d in dogs)
                 and stats["singles_only_active"] == sum(d["active"] and not d["sprint_racing"]
                                                         for d in dogs),
                 f"{label}: activity counts disagree with a re-count")
    for section in feed["sections"]:
        members = [d for d in dogs if d["breed_slug"] == section["slug"]]
        check.expect(section["listed"] == len(members)
                     and section["active"] == sum(d["active"] for d in members)
                     and section["raced"] == sum(d["raced"] for d in members)
                     and section["ytd"] == sum((d["ytd"] or 0) > 0 for d in members),
                     f"{label}: section counts wrong for {section['breed']}")
    check.expect(sum(s["listed"] for s in feed["sections"]) == len(dogs),
                 f"{label}: section counts do not sum to the dogs listed")

    # 5. Singles runs at the sprint meets, so it joins the AOK9 totals: the
    #    union of both sheets' racers, breeds and meets this season. Built
    #    against the sprint feed on disk, never a stale one.
    combined = feed["combined"]
    check.expect(combined["sprint_guide_date"] == sprint["guide_date"],
                 f"{label}: built against the sprint guide of {combined['sprint_guide_date']}, "
                 f"the feed on disk is {sprint['guide_date']}; re-run tools/aok9_singles.py")
    sprint_raced = {row["id"]: row["breed_slug"] for row in rows
                    if any(m[1] == season for m in row["meets_breed"] + row["meets_mixed"])}
    racing = {**sprint_raced, **{d["id"]: d["breed_slug"] for d in raced}}
    meets = ({m[0] for row in rows for m in row["meets_breed"] + row["meets_mixed"] if m[1] == season}
             | {m[0] for d in dogs for m in d["meets"] if m[1] == season})
    check.expect(combined["dogs_raced"] == len(racing)
                 and combined["breeds_raced"] == len(set(racing.values()))
                 and combined["meets_this_year"] == len(meets),
                 f"{label}: combined totals disagree with a re-count")
    check.expect(combined["dogs_raced"] >= sprint["stats"]["hounds_raced"]
                 and combined["meets_this_year"] >= sprint["stats"]["meets_this_year"],
                 f"{label}: combining with Singles lowered a sprint total")

    # 6. The sheet's first rows carry the registrar's email and street
    #    address; none of it may reach the published data.
    for path in (feed_path, snapshot_path):
        if not path.exists():
            continue
        body = path.read_text(encoding="utf-8")
        for name, pattern in (
            ("email address", r"[\w.+-]+@[\w-]+\.[\w.]+"),
            ("phone number", r"\(\d{3}\)\s*\d{3}-\d{4}"),
            ("street address",
             r"\b\d{2,5}\s+\w+\s+(?:Ave|Avenue|St|Street|Rd|Road|Dr|Drive|Ln|Lane|Way|Blvd|Court|Ct)\b"),
        ):
            found = re.findall(pattern, body, re.IGNORECASE)
            check.expect(not found, f"{label}: {path.name} contains a {name}: {found[:2]}")


if __name__ == "__main__":
    sys.exit(main())
