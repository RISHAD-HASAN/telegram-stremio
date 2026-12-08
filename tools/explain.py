#!/usr/bin/env python3
"""Explain how a file name would be indexed.

Runs the same cleaning and planning code the server uses, without Telegram,
without a provider and without the database:

    python tools/explain.py "Harbor Lights S02E03 720p WEB-DL.mkv"
    python tools/explain.py --json explain.json "Show - 27 [1080p].mkv" "..."
    python tools/explain.py --file names.txt      # one name per line

The output is the routing plan: title, year, season, episode, absolute
episode, quality, part number, and the reason a name would be skipped. This is
the "why is this file not indexed?" question, answered offline.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from Backend.helper.metadata.plan import plan_media  # noqa: E402
from Backend.helper.name_cleaning import clean_filename  # noqa: E402

_SKIP_REASONS = {
    "no_title": "no title could be read from the name",
    "title_missing": "the name has no title for the show it belongs to",
    "extra": "the name looks like a trailer, sample or bonus clip",
    "unnamed_extra": "the name is an unlabelled extra",
    "combined_no_season": "a multi-episode file with no season number",
}


def explain(name: str) -> dict:
    """Cleaned name, routing plan and a human-readable summary for one file."""
    cleaned = clean_filename(name)
    plan = plan_media(cleaned)
    return {"input": name, "cleaned": cleaned, "plan": plan, "summary": _summary(cleaned, plan)}


def _summary(cleaned: str, plan: dict) -> list[str]:
    lines = [f"cleaned name: {cleaned}"]
    skip = plan.get("skip")
    if skip:
        lines.append(f"skipped: {_SKIP_REASONS.get(skip, skip)}")
        return lines

    kind = plan.get("kind")
    title = plan.get("title") or "(no title)"
    lines.append(f"title: {title}")

    year = plan.get("year")
    if year:
        lines.append(f"year: {year}")

    if kind == "tv":
        season = plan.get("season")
        episode = plan.get("episode")
        if plan.get("absolute"):
            lines.append(f"episode {episode}, absolute (the season comes from the provider)")
        elif season is None:
            lines.append(f"episode {episode}, no season in the name")
        else:
            lines.append(f"episode {episode} of season {season}")
    else:
        lines.append(f"kind: {kind or 'unknown'}")

    if plan.get("episode_title"):
        lines.append(f"episode title: {plan['episode_title']}")
    if plan.get("part_number"):
        lines.append(f"part {plan['part_number']} of a split release")
    if plan.get("special_label"):
        lines.append(f"special: {plan['special_label']}")
    if plan.get("quality"):
        lines.append(f"quality: {plan['quality']}")
    if plan.get("watch_after"):
        lines.append(f"watch after: {plan['watch_after'].get('title')}")

    lines.append("would be indexed" if kind else "would be skipped: unknown media type")
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Show how the server reads a file name (offline).",
    )
    parser.add_argument("names", nargs="*", help="file names or captions")
    parser.add_argument("--file", help="read one name per line from this file")
    parser.add_argument("--json", metavar="PATH", help="also write the result as JSON")
    args = parser.parse_args(argv)

    names = list(args.names)
    if args.file:
        with open(args.file, encoding="utf-8", errors="replace") as handle:
            names += [line.strip() for line in handle if line.strip()]
    if not names:
        parser.error("give at least one name, or use --file")

    results = [explain(name) for name in names]

    for index, result in enumerate(results):
        if index:
            print()
        print(result["input"])
        for line in result["summary"]:
            print(f"  {line}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=2, ensure_ascii=False, default=str)
        print(f"\nwrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
