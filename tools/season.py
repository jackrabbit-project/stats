"""The season each program's pages show, changed by hand and never by the clock.

A season does not end on December 31. ASFA's final standings, LGRA's year-end
lists, CWA's year-end standings, late trial results and AKC's Singles sheets
all come out in the weeks and months after it, so a collector that read the
year off the calendar would drop an unfinished season on January 1 and put
empty tables in its place.

Every collector asks this file instead. While a program stands at 2026 its
tool goes on collecting 2026. A standings page or guide that has already
started the next year is archived with the rest and left out of the pages,
so nothing published in the meantime is lost.

To move a program on, once its first numbers of the new year are out and its
old year is complete, change its line below and run its tool.

Usage:
    python tools/season.py    # which season each program shows, and what waits
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"

# The racing programs are named by their folder under data/.
OPEN = {
    "asfa": 2026,            # the Top 20 standings
    "titles": 2026,          # ASFA titles
    "trials": 2026,          # ASFA trials and their entries
    "akc": 2026,             # AKC events, with the Singles sheets
    "lgra": 2026,
    "aok9": 2026,
    "aok9-singles": 2026,    # joined to the sprint guide: moves with aok9
    "notra": 2026,
    "notra-whippets": 2026,
    "wra": 2026,
    "cwa": 2026,
}
if OPEN["aok9-singles"] != OPEN["aok9"]:
    raise SystemExit("tools/season.py: AOK9 and AOK9 Singles share a season; move them together")

SEASON_RE = re.compile(r'"season":\s*(\d{4})')


def open_season(program: str) -> int:
    return OPEN[program]


def last_day(program: str, today: date | None = None) -> str:
    """The last day to collect for a program's season, ISO: today, or
    December 31 once the year is over."""
    today = today or datetime.now(timezone.utc).date()
    return min(today, date(OPEN[program], 12, 31)).isoformat()


def snapshot_season(path: Path) -> int:
    """The season a snapshot file states, read without parsing the file (an
    LGRA guide is 7,000 rows, and the season is among its first keys)."""
    match = SEASON_RE.search(path.read_text(encoding="utf-8"))
    if not match:
        raise SystemExit(f"{path.name} states no season")
    return int(match.group(1))


def notice(text: str) -> None:
    """Say it, and as a warning on the run's page when GitHub is running."""
    print(f"::warning::{text}" if os.environ.get("GITHUB_ACTIONS") else text)


def waiting(program: str) -> list[Path]:
    """Archived standings or guides of a season later than the one shown."""
    folder = DATA / "snapshots" if program == "asfa" else DATA / program / "snapshots"
    return [path for path in sorted(folder.glob("*.json")) if snapshot_season(path) > OPEN[program]]


def main() -> int:
    feeds = {"asfa": "season"}
    for program, season in OPEN.items():
        feed = json.loads((DATA / f"{feeds.get(program, program)}.json").read_text(encoding="utf-8"))
        dated = feed.get("guide_date") or feed.get("collected") or feed.get("as_of")
        print(f"{program:15s} open for {season}, showing {feed['season']}, as of {dated}")
        later = waiting(program)
        if later:
            notice(f"{program}: {len(later)} of a later season on file and not shown "
                   f"({', '.join(path.stem for path in later)}); the pages stay on {season} "
                   f"until tools/season.py moves on")
    return 0


if __name__ == "__main__":
    sys.exit(main())
