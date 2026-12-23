"""Assemble parsed snapshots into the single JSON bundle the site loads.

Reads every data/snapshots/*.json produced by parse.py and writes
data/season.json: the current standings, breed percentiles, owner and region
aggregates, and movement since the previous publication.

Leaderboards are deliberately *not* precomputed. The hound list is small enough
to sort in the browser, and one source of truth beats two that can drift.

Usage:
    python tools/build.py
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import timezone, datetime
from difflib import SequenceMatcher
from pathlib import Path

from regions import REGIONS
from season import open_season, snapshot_season

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
OUTPUT = ROOT / "data" / "season.json"
HISTORY = ROOT / "data" / "season-history.json"

SOURCE_URL = "https://www.asfa.org/20/index.htm"

# Registered names corrected at the owner's request while ASFA's Top 20 still
# prints a name ASFA has been asked to fix, keyed by the name as published.
# Applied only while the standings still read that way; once ASFA corrects it
# the entry matches nothing and can go. A one-off exception, not a policy:
# every other name stays exactly as ASFA publishes it. Empty since ASFA's
# standings of November 20, 2026 print "Surrano Archie TCP" themselves (they
# had read "Surrano Archie Provisional TCP").
NAME_CORRECTIONS: dict[str, str] = {}


def load_snapshots() -> list[dict]:
    # ASFA's page starts the new year's standings on its own day; they stay
    # on file, out of the pages, until tools/season.py moves ASFA on.
    paths = [path for path in sorted(SNAPSHOT_DIR.glob("*.json"))
             if snapshot_season(path) <= open_season("asfa")]
    if not paths:
        raise SystemExit("No parsed snapshots. Run tools/parse.py first.")
    snapshots = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    snapshots.sort(key=lambda snap: snap["as_of"])
    return snapshots


def percentile(rank: int, total_competing: int | None) -> float | None:
    """Share of the breed this hound sits at or above, as a "top N%" figure.

    Denominator is the count ASFA publishes for the breed, not the ~20 hounds
    on the list. Ranking 4th of 25 is top 16%; ranking 4th of the 20 shown
    would misleadingly read as top 20%.
    """
    if not total_competing or rank > total_competing:
        return None
    return round(100.0 * rank / total_competing, 1)


def hound_key(dog: dict) -> str:
    """Group key for the same physical hound appearing in more than one section.

    The Singles stake re-ranks hounds that also compete in their breed stake —
    M.Murray's Saluki "Onyx" is the Singles entry "SA Onyx", with the same six
    BIF on both rows. Summing across sections would double-count, so the site
    groups on registered name plus owner and takes the maximum of each stat
    rather than the sum. That is exact if the two rows describe one record and
    conservative if they do not; it can never inflate.
    """
    owner = dog["owners"][0]["key"] if dog["owners"] else ""
    from names import slugify

    return f"{slugify(dog['core_name'])}|{owner}"


def index_by_id(snapshot: dict) -> dict[str, dict]:
    return {
        dog["id"]: dog
        for section in snapshot["sections"]
        for dog in section["dogs"]
    }


def build_movement(current: dict, previous: dict | None) -> dict[str, dict]:
    """Rank and point deltas against the previous publication."""
    if previous is None:
        return {}

    before = index_by_id(previous)
    movement: dict[str, dict] = {}
    for dog_id, dog in index_by_id(current).items():
        prior = before.get(dog_id)
        if prior is None:
            movement[dog_id] = {
                "since": previous["as_of"],
                "new": True,
                "rank_delta": None,
                "points_delta": None,
            }
            continue
        movement[dog_id] = {
            "since": previous["as_of"],
            "new": False,
            # Positive means the hound climbed: rank 5 -> rank 2 is +3.
            "rank_delta": prior["rank"] - dog["rank"],
            "points_delta": dog["points"] - prior["points"],
        }
    return movement


def creditable(dog: dict, stat: str) -> int:
    """BOB and BIF as achievements of the hound, zero where they cannot be won.

    Hounds run alone in the Singles stake, and its winner "shall not be eligible
    to compete in Best of Breed nor in Best in Field" (Running Rules Ch. V
    §5(d)); Ch. V §11 excludes Singles hounds from Best in Field outright. Best
    of Breed is contested between "first placing hounds in all regular stakes of
    each breed" (§10), which the LCI divisions are not.

    ASFA still prints BOB and BIF figures on Singles rows — they are the hound's
    breed-stake record carried across. M.Murray's Saluki "Onyx" shows 6 BOB and
    6 BIF, and the Singles line "SA Onyx" repeats the same two numbers. Counting
    them as Singles achievements would be wrong twice over: it double counts the
    hound, and it credits a stake where the award does not exist.

    The published figures stay untouched in the per-row data, which reproduces
    ASFA's page. This applies only where figures are aggregated or ranked.
    """
    return dog[stat] if dog["is_breed"] else 0


def dedupe_hounds(dogs: list[dict]) -> list[dict]:
    """Collapse multi-section entries to one record per hound.

    Stats are combined with max(), not sum() — see hound_key() for why — and
    BOB/BIF count only from sections that can award them.
    """
    grouped: dict[str, dict] = {}
    for dog in dogs:
        existing = grouped.get(dog["hound_key"])
        if existing is None:
            record = dict(dog)
            record["bob"] = creditable(dog, "bob")
            record["bif"] = creditable(dog, "bif")
            grouped[dog["hound_key"]] = record
            continue
        existing["points"] = max(existing["points"], dog["points"])
        existing["bob"] = max(existing["bob"], creditable(dog, "bob"))
        existing["bif"] = max(existing["bif"], creditable(dog, "bif"))
        if dog["rank"] < existing["rank"]:
            existing["rank"] = dog["rank"]
    return list(grouped.values())


def home_regions(dogs: list[dict]) -> dict[str, list[int]]:
    """Work out where each owner is based, from rows where they are listed first.

    The region on a standings row belongs to the hound's first-listed owner.
    E.& S.Kominek appear under Regions 8, 3, 7 and 1 — but every out-of-region
    row has them co-owning someone else's hound, and every row where they lead
    is Region 7. So an owner appearing in several regions is only evidence of
    two different people when they lead in more than one.

    A name leading in two regions is still one person if the same co-owner
    turns up in both: F.Bennett leads a Region 5 Saluki and a Region 2 Saluki,
    but L.Roberts co-owns both, so that is one syndicate whose hounds live in
    different places, not two people who happen to share a name. K.Sanders
    co-owns with nobody, so the six Region 8 Basenjis and the one Region 1
    Silken Windhound stay separate.
    """
    leading: dict[str, dict[int, set[str]]] = {}
    counts: dict[str, Counter] = {}
    for dog in dogs:
        if not dog["owners"] or dog["region"] is None:
            continue
        key = dog["owners"][0]["key"]
        others = {owner["key"] for owner in dog["owners"][1:]}
        leading.setdefault(key, {}).setdefault(dog["region"], set()).update(others)
        counts.setdefault(key, Counter())[dog["region"]] += 1

    homes: dict[str, list[int]] = {}
    for key, by_region in leading.items():
        regions = sorted(by_region)
        if len(regions) > 1:
            linked = any(
                by_region[a] & by_region[b]
                for i, a in enumerate(regions) for b in regions[i + 1:]
            )
            if linked:
                # One person. Home is where most of their hounds are;
                # ties break on the lower region number, for reproducibility.
                regions = [min(counts[key].items(), key=lambda kv: (-kv[1], kv[0]))[0]]
        homes[key] = regions
    return homes


def owner_identity(key: str, row_region: int | None,
                   homes: dict[str, list[int]]) -> tuple[str, int | None]:
    """Map an owner mention to a specific person.

    Where one name leads in two regions those are two people sharing a name —
    K.Sanders has six Basenjis in Region 8 and one Silken Windhound in Region 1
    — so the name alone is not an identity and the region is appended.
    """
    regions = homes.get(key, [])
    if len(regions) <= 1:
        return key, (regions[0] if regions else None)
    # A split name: place this mention with the person whose region it matches.
    if row_region in regions:
        return f"{key}@{row_region}", row_region
    # A co-owner mention from outside either home region cannot be attributed.
    return f"{key}@?", None


def build_owners(dogs: list[dict], homes: dict[str, list[int]]) -> list[dict]:
    """Aggregate by owning party.

    A co-owned hound counts toward every party named on the row; there is no
    way to apportion it and no reason to try.
    """
    owners: dict[str, dict] = {}
    for dog in dedupe_hounds(dogs):
        for owner in dog["owners"]:
            key, home = owner_identity(owner["key"], dog["region"], homes)
            record = owners.setdefault(key, {
                "key": key,
                "owner_key": owner["key"],
                "name": owner["name"],
                "region": home,
                "names": set(),
                "hounds": 0,
                "points": 0,
                "bob": 0,
                "bif": 0,
                "firsts": 0,
                "breeds": set(),
                "best_rank": None,
                "dog_ids": [],
            })
            record["names"].add(owner["name"])
            record["hounds"] += 1
            record["points"] += dog["points"]
            record["bob"] += dog["bob"]
            record["bif"] += dog["bif"]
            record["firsts"] += 1 if dog["rank"] == 1 else 0
            record["breeds"].add(dog["breed"])
            record["dog_ids"].append(dog["id"])
            best = record["best_rank"]
            record["best_rank"] = dog["rank"] if best is None else min(best, dog["rank"])

    result = []
    for record in owners.values():
        # Prefer the longest spelling seen; it is usually the most complete.
        # Ties break alphabetically rather than on set iteration order, which
        # varies run to run and would otherwise make builds non-reproducible
        # ("Kaije KNLs" and "Kaije Knls" are the same length).
        record["name"] = min(record["names"], key=lambda name: (-len(name), name))
        record["breeds"] = sorted(record["breeds"])
        del record["names"]
        result.append(record)

    result.sort(key=lambda r: (-r["points"], -r["hounds"], r["name"]))
    return result


def absorb_bare_surnames(dogs: list[dict],
                         homes: dict[str, list[int]]) -> dict[str, str]:
    """Fold a surname-only owner mention into its initialed entity.

    ASFA sometimes drops the initials in a crowded co-ownership cell —
    "Hicks/Grant-Beuttler/Beuttler" on a hound whose other rows say
    "J.& K.Hicks" — which manufactures a second owner holding one hound.

    The same happens when a household is written out one person at a time —
    "A.Macarthur/E.Kominek/S.Kominek" beside rows that say "E.& S.Kominek" —
    which manufactures two one-hound owners next to the household. A
    single-initial mention folds into the one household key for that surname
    that names the initial.

    Both are inferences, so both are fenced: only when exactly one candidate
    entity qualifies anywhere in the season, and every region the mention is
    first-listed in is among that entity's home regions. A bare "Sanders"
    would refuse — two entities carry the surname. Every merge is written to
    data/review/owner-merges.csv.
    """
    all_keys = {owner["key"] for dog in dogs for owner in dog["owners"]}
    merges = owner_merges(all_keys, homes)

    if merges:
        for dog in dogs:
            kept, seen = [], set()
            for owner in dog["owners"]:
                if owner["key"] in merges:
                    owner["key"] = merges[owner["key"]]
                # "E.Kominek/S.Kominek" both fold into one household; the
                # hound must count for it once.
                if owner["key"] in seen:
                    continue
                seen.add(owner["key"])
                kept.append(owner)
            dog["owners"] = kept
        review_dir = ROOT / "data" / "review"
        review_dir.mkdir(parents=True, exist_ok=True)
        lines = ["mention_key,merged_into"]
        lines += [f"{key},{merges[key]}" for key in sorted(merges)]
        (review_dir / "owner-merges.csv").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")
    return merges


def owner_initials(key: str) -> list[str]:
    return key.split("|", 1)[1].split(".") if "|" in key else []


def owner_merges(all_keys: set[str], homes: dict[str, list[int]]) -> dict[str, str]:
    """The merge rule on its own, so check.py can restate it independently.

    A bare surname folds into the one initialed key with that surname; a
    single initial folds into the one multi-initial (household) key with
    that surname that lists the initial. Region evidence must agree.
    """
    households = [k for k in all_keys if len(owner_initials(k)) > 1]
    merges: dict[str, str] = {}
    for key in sorted(all_keys):
        surname = key.split("|", 1)[0]
        initials = owner_initials(key)
        if len(initials) > 1:
            continue
        if not initials:
            candidates = [k for k in all_keys
                          if "|" in k and k.split("|", 1)[0] == surname]
        else:
            candidates = [k for k in households
                          if k.split("|", 1)[0] == surname
                          and initials[0] in owner_initials(k)]
        if len(candidates) != 1:
            continue
        target = candidates[0]
        if not set(homes.get(key, [])) <= set(homes.get(target, [])):
            continue
        merges[key] = target
    return merges


def write_owner_split_review(dogs: list[dict], homes: dict[str, list[int]]) -> list[str]:
    """Record every name split into two people, so a wrong split can be spotted.

    Splitting is the safe default — a wrong merge invents a combined record for
    two real people — but a name leading in two regions on one hound each is
    just as likely to be somebody who moved. Those thin cases need human eyes.
    """
    split_keys = {key: regions for key, regions in homes.items() if len(regions) > 1}
    if not split_keys:
        return []

    leading: dict[str, dict[int, list[dict]]] = {}
    for dog in dogs:
        if not dog["owners"]:
            continue
        key = dog["owners"][0]["key"]
        if key in split_keys and dog["region"] is not None:
            leading.setdefault(key, {}).setdefault(dog["region"], []).append(dog)

    review_dir = ROOT / "data" / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    lines = ["owner_key,region,hounds,breeds,example_hound"]
    thin: list[str] = []

    for key in sorted(split_keys):
        for region in sorted(leading.get(key, {})):
            entries = leading[key][region]
            breeds = "|".join(sorted({d["breed"] for d in entries}))
            lines.append(
                f'{key},{region},{len(entries)},{breeds},"{entries[0]["call_name"]}"'
            )
        counts = [len(leading.get(key, {}).get(r, [])) for r in split_keys[key]]
        if max(counts, default=0) <= 1:
            thin.append(f"{key} ({'/'.join(f'R{r}' for r in split_keys[key])})")

    (review_dir / "owner-splits.csv").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")
    return thin


def build_regions(dogs: list[dict]) -> list[dict]:
    """Standings by the owner's region, carrying each region's states.

    The states come from the Constitution (see tools/regions.py). They ride
    along here so the standings table can label a region without waiting on
    data/trials.json, which loads separately and may not load at all.
    """
    regions: dict[int, dict] = {}
    for dog in dedupe_hounds(dogs):
        if dog["region"] is None:
            continue
        definition = REGIONS.get(dog["region"], {})
        record = regions.setdefault(dog["region"], {
            "region": dog["region"],
            "states": definition.get("states", []),
            "note": definition.get("note"),
            "hounds": 0,
            "points": 0, "bob": 0, "bif": 0, "firsts": 0,
        })
        record["hounds"] += 1
        record["points"] += dog["points"]
        record["bob"] += dog["bob"]
        record["bif"] += dog["bif"]
        record["firsts"] += 1 if dog["rank"] == 1 else 0
    return [regions[key] for key in sorted(regions)]


def build(snapshots: list[dict]) -> dict:
    current = snapshots[-1]
    previous = snapshots[-2] if len(snapshots) > 1 else None
    movement = build_movement(current, previous)

    sections = []
    dogs = []
    corrected: set[str] = set()
    for section in current["sections"]:
        sections.append({
            "breed": section["breed"],
            "slug": section["breed_slug"],
            "is_breed": section["is_breed"],
            "total_competing": section["total_competing"],
            "ranked": len(section["dogs"]),
            # Ranks ASFA prints that the points do not give, kept as printed.
            **({"printed_ranks": section["printed_ranks"]} if section.get("printed_ranks") else {}),
        })
        printed = {row["call_name"]: row for row in section.get("printed_ranks", [])}
        for dog in section["dogs"]:
            registered = NAME_CORRECTIONS.get(dog["registered_name"], dog["registered_name"])
            titles = [t.strip(".,") for t in dog["titles_suffix"]]
            if registered != dog["registered_name"]:
                corrected.add(dog["registered_name"])
                titles = [t for t in titles if t in registered.split()]
            dogs.append({
                "id": dog["id"],
                "hound_key": hound_key(dog),
                "breed": section["breed"],
                "breed_slug": section["breed_slug"],
                "is_breed": section["is_breed"],
                "total_competing": section["total_competing"],
                "rank": dog["rank"],
                "call_name": dog["call_name"],
                "registered_name": registered,
                "core_name": dog["core_name"],
                # Earned titles, as suffixes on the registered name. The LCI
                # program is built around them (LCI, LCA, LCC, LCE), so the
                # LCI page counts them.
                "titles": titles,
                "owner_raw": dog["owner_raw"],
                "owners": [dict(owner) for owner in dog["owners"]],
                "region": dog["region"],
                "points": dog["points"],
                "bob": dog["bob"],
                "bif": dog["bif"],
                "provisional": dog["provisional"],
                "percentile": percentile(dog["rank"], section["total_competing"]),
                **({"rank_by_points": printed[dog["call_name"]]["by_points"]}
                   if dog["call_name"] in printed else {}),
                "movement": movement.get(dog["id"]),
            })

    # First pass supplies the region evidence for the surname merge; a second
    # pass rebuilds homes over the merged keys so identities are consistent.
    merges = absorb_bare_surnames(dogs, home_regions(dogs))
    homes = home_regions(dogs)
    thin_splits = write_owner_split_review(dogs, homes)

    # "key" identifies the name; "entity" identifies the person and is what
    # links to a kennel page. The two differ where one name covers two owners
    # in different regions.
    for dog in dogs:
        for owner in dog["owners"]:
            owner["entity"] = owner_identity(
                owner["key"], dog["region"], homes)[0]

    for published in NAME_CORRECTIONS.keys() - corrected:
        print(f"NAME_CORRECTIONS {published!r}: no longer in ASFA's standings; "
              f"the entry can go.")

    unique = dedupe_hounds(dogs)
    stats = {
        # "entries" counts rows as published; a hound ranked in both its breed
        # and the Singles stake appears twice. "hounds" counts individuals.
        "entries": len(dogs),
        "hounds_ranked": len(unique),
        "sections": len(sections),
        "sections_with_hounds": sum(1 for s in sections if s["ranked"]),
        # The Singles stake draws from the breed sections rather than adding
        # new hounds, so it is left out of the population total. Every other
        # section counts a distinct set of hounds.
        "total_competing": sum(
            s["total_competing"] or 0
            for s in sections
            if s["breed"] != "Singles"
        ),
        "points": sum(dog["points"] for dog in unique),
        "bob": sum(dog["bob"] for dog in unique),
        "bif": sum(dog["bif"] for dog in unique),
        "hounds_with_bif": sum(1 for dog in unique if dog["bif"]),
        "owners": 0,   # filled in below, once owners are resolved
    }

    owners = build_owners(dogs, homes)
    stats["owners"] = len(owners)

    return {
        "season": current["season"],
        "as_of": current["as_of"],
        "previous_as_of": previous["as_of"] if previous else None,
        "generated": datetime.now(timezone.utc).date().isoformat(),
        "source_url": SOURCE_URL,
        "snapshots": [snap["as_of"] for snap in snapshots],
        "stats": stats,
        "sections": sections,
        "dogs": dogs,
        "owners": owners,
        "regions": build_regions(dogs),
        "review": {
            "thin_owner_splits": thin_splits,
            "owner_merges": {k: v for k, v in sorted(merges.items())},
        },
    }


def same_name(old: str, new: str) -> bool:
    """Two id stems name the same hound: a spelling fix (nearly the same
    letters: Domiiko / Domiko) or a word added or dropped (every word of the
    shorter name in the longer one, in order: Bakari African Tunde / Bakari
    African Treasure Tunde)."""
    if SequenceMatcher(None, old, new).ratio() >= 0.9:
        return True
    shorter, longer = sorted((old.split("-"), new.split("-")), key=len)
    words = iter(longer)
    return len(shorter) >= 2 and all(word in words for word in shorter)


def renamed(listed: list[dict]) -> dict:
    """{new id: old id} for each hound ASFA re-spelled during the season,
    which changes its id. Linked only when the old name's last listing is
    the update just before the new name's first (so the two never appear
    together), both are in the same breed or division, the points did not
    drop, and the names are nearly the same."""
    first, last = {}, {}
    for i, by_id in enumerate(listed):
        for dog_id in by_id:
            first.setdefault(dog_id, i)
            last[dog_id] = i
    links = {}
    for new, i in first.items():
        if i == 0:
            continue
        stem, breed = new.rsplit("--", 1)
        olds = [old for old, j in last.items()
                if j == i - 1 and old.rsplit("--", 1)[1] == breed
                and listed[i][new][0] >= listed[i - 1][old][0]
                and same_name(old.rsplit("--", 1)[0], stem)]
        if len(olds) == 1 and olds[0] not in links.values():
            links[new] = olds[0]
    return links


def build_history(snapshots: list[dict], bundle: dict) -> dict:
    """Each ranked hound's points and rank at every standings update of the
    season, for the chart on its page: [points, rank] per update, null where
    the hound was not listed. A hound ASFA re-spelled mid-season is followed
    across the change, with the name as ASFA printed it at those updates in
    "printed". ASFA's figures are running totals, but it corrects results:
    where a hound's total is lower than at its update before, the update's
    date and the two totals go in "revised", so a drop is on the record as
    ASFA's and not mistaken for a misreading. Kept apart from season.json so
    only a hound's page loads it."""
    season = [snap for snap in snapshots if snap["season"] == bundle["season"]]
    listed = [{dog["id"]: [dog["points"], dog["rank"], dog["registered_name"]]
               for section in snap["sections"] for dog in section["dogs"]}
              for snap in season]
    links = renamed(listed)
    dates = [snap["as_of"] for snap in season]
    hounds, printed, revised = {}, {}, {}
    for dog in bundle["dogs"]:
        chain = [dog["id"]]
        while chain[-1] in links:
            chain.append(links[chain[-1]])
        series, names = [], []
        for by_id in listed:
            hit = next((dog_id for dog_id in chain if dog_id in by_id), None)
            series.append(by_id[hit][:2] if hit else None)
            names.append(by_id[hit][2] if hit and hit != dog["id"] else None)
        hounds[dog["id"]] = series
        shown = [(when, entry[0]) for when, entry in zip(dates, series) if entry]
        drops = [[when, before, after] for (_, before), (when, after) in zip(shown, shown[1:]) if after < before]
        if drops:
            revised[dog["id"]] = drops
            for when, before, after in drops:
                print(f"season history: ASFA lowered {dog['id']} from {before} to {after} "
                      f"points in its standings of {when}")
        if len(chain) > 1:
            printed[dog["id"]] = names
            print(f"season history: {dog['id']} followed back through "
                  f"{', '.join(chain[1:])} (re-spelled by ASFA)")
    return {
        "season": bundle["season"],
        "snapshots": dates,
        "hounds": hounds,
        "printed": printed,
        "revised": revised,
    }


def main() -> int:
    snapshots = load_snapshots()
    bundle = build(snapshots)
    OUTPUT.write_text(
        json.dumps(bundle, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    HISTORY.write_text(
        json.dumps(build_history(snapshots, bundle), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    size_kb = OUTPUT.stat().st_size / 1024
    stats = bundle["stats"]
    print(
        f"{OUTPUT.relative_to(ROOT)}  {size_kb:.0f} KB\n"
        f"  season {bundle['season']} through {bundle['as_of']}"
        f"  ({len(bundle['snapshots'])} snapshot(s))\n"
        f"  {stats['hounds_ranked']} hounds ranked across "
        f"{stats['sections_with_hounds']} of {stats['sections']} sections\n"
        f"  {stats['points']} points, {stats['bob']} BOB, {stats['bif']} BIF "
        f"held by {stats['hounds_with_bif']} hounds, {stats['owners']} owners"
    )
    thin = bundle["review"]["thin_owner_splits"]
    if thin:
        print(
            f"  {len(thin)} name(s) split on one hound each - check "
            f"data/review/owner-splits.csv in case one is a person who moved:"
        )
        for entry in thin:
            print(f"     {entry}")
    merges = bundle["review"]["owner_merges"]
    if merges:
        print(
            f"  {len(merges)} owner mention(s) folded into their entity - "
            f"see data/review/owner-merges.csv:"
        )
        for bare, target in merges.items():
            print(f"     {bare} -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
