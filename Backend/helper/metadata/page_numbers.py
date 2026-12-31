"""Find the file for an episode number of the page that Nuvio shows.

The library has the numbers of the IMDb page. Nuvio takes the episode list from
its first add-on with the title. That is often the Nuvio Catalog, which has the
seasons of TMDB: there "Solo Leveling" is one season of 25 episodes, and
season 2 of "Bleach" is Thousand-Year Blood War.
"""
from __future__ import annotations

import re
from bisect import bisect_left
from datetime import date
from typing import List, Optional

from rapidfuzz import fuzz

from Backend.helper.metadata.common import IMDB_CACHE, cached_call
from Backend.helper.metadata.providers import cinemeta

NUVIO_CATALOG_URL = "https://catalog.nuvio.tv"

# Seasons that IMDb, and so the library, lists as a show of their own
OWN_IMDB_PAGE = {("tt0434665", 17): "tt14986406"}  # Bleach: Thousand-Year Blood War

# Sources disagree on an air date by some weeks at most
_NEAR_DAYS = 45

_matches: dict = {}

_PLACEHOLDER_RE = re.compile(r"s\d+e\d+|(?:episode|ep) \d+")


async def _nuvio_page(imdb_id: str) -> List[dict]:
    """The regular episodes of a series in the Nuvio Catalog, in order. Empty when it does not have the series."""
    async def _produce():
        data = await cinemeta._fetch_json(f"{NUVIO_CATALOG_URL}/meta/series/{imdb_id}.json")
        if data is None:  # an unknown series has an empty page; do not remember an outage as one
            raise ConnectionError("no answer")
        videos = (data.get("meta") or {}).get("videos") or []
        return sorted((v for v in videos if v.get("season") and v.get("episode")), key=lambda v: (v["season"], v["episode"]))

    return await cached_call(IMDB_CACHE, f"nuvio_page::{imdb_id}", "nuvio_page", _produce)


def _day(released) -> Optional[int]:
    try:
        return date.fromisoformat(str(released)[:10]).toordinal()
    except ValueError:
        return None


def _same_title(a, b, alike=85) -> bool:
    a, b = (re.sub(r"\W+", " ", str(t or "").lower()).strip().removeprefix("the ") for t in (a, b))
    return bool(a and b) and not _PLACEHOLDER_RE.fullmatch(a) and fuzz.ratio(a, b) >= alike


def _name_has_title(name, title) -> bool:
    name, title = (f" {re.sub(r'[^a-z0-9]+', ' ', str(t or '').lower()).strip()} " for t in (name, title))
    return len(title) > 10 and not _PLACEHOLDER_RE.fullmatch(title.strip()) and title in name


def match_page(page: List[dict], files: List[dict], imdb_page: List[tuple]) -> List[Optional[dict]]:
    """The entry of `files` for each episode of the page, or None. No two episodes get the same one."""
    regular = [f for f in files if f["season"]]
    own = {(f["season"], f["episode"]): f for f in regular if f["imdb_id"] == regular[0]["imdb_id"]}
    days = sorted((day, n) for n, f in enumerate(regular) if (day := _day(f["released"])) is not None)
    found = [match_episode(v, i, regular, own, days, imdb_page) for i, v in enumerate(page)]
    places = [own.get(e[:2]) for e in imdb_page[:len(page)]] + [None] * (len(page) - len(imdb_page))
    used = {id(f) for f in found if f}

    claims: dict = {}
    for i, f in enumerate(found):
        if f:
            claims.setdefault(id(f), []).append(i)
    for rivals in (c for c in claims.values() if len(c) > 1):
        file = found[rivals[0]]
        away = [i for i in rivals if places[i] is not file]
        if len(away) < len(rivals) and all(places[i] and id(places[i]) not in used for i in away):
            # A title is misplaced in one of the sources: the order of the episodes is right
            for i in away:
                found[i] = places[i]
                used.add(id(places[i]))
            continue
        keeper = next((i for i in rivals if _same_title(file["title"], page[i].get("title"))), rivals[0])
        for i in rivals:
            if i != keeper:
                found[i] = None

    for i, wanted in enumerate(page):
        if found[i]:
            continue
        # Its air date may be wrong, or it is a special in the library
        found[i] = next((
            f for f in files if id(f) not in used and (
                _same_title(f["title"], wanted.get("title"), alike=90) if f["season"]
                else _name_has_title(f["name"], wanted.get("title"))
            )
        ), None)
        if found[i]:
            used.add(id(found[i]))
    return found


def _matched(imdb_id: str, page: List[dict], files: List[dict], imdb_page: List[tuple]) -> List[Optional[dict]]:
    """match_page, remembered for the show: a long one takes a quarter of a second, and every episode asks."""
    asked = (page, files, imdb_page)
    if imdb_id not in _matches or _matches[imdb_id][0] != asked:
        _matches[imdb_id] = asked, match_page(*asked)
    return _matches[imdb_id][1]


def match_episode(
    wanted: dict, position: int, files: List[dict], own: dict, days: List[tuple], imdb_page: List[tuple],
) -> Optional[dict]:
    """The entry of `files` that is the wanted page episode, or None.

    `files` has dicts with imdb_id, season, episode, title and released, without specials; those of the series itself
    come first. `own` has the latter by (season, episode), and `days` is the sorted (air day, index in `files`).
    """
    same_number = own.get((wanted["season"], wanted["episode"]))
    same_place = own.get(imdb_page[position][:2]) if position < len(imdb_page) else None

    wanted_day = _day(wanted.get("released"))

    def gap(f):
        day = _day(f["released"])
        return None if day is None or wanted_day is None else abs(day - wanted_day)

    # Titles come back in later seasons ("Parting"), so the air date must be near as well
    # A show can have over a thousand episodes, so only the days around are looked at
    around = [] if wanted_day is None else days[
        bisect_left(days, (wanted_day - _NEAR_DAYS,)):bisect_left(days, (wanted_day + _NEAR_DAYS + 1,))
    ]
    near = [files[n] for _, n in sorted((abs(day - wanted_day), n) for day, n in around)]
    for f in (same_number, same_place):
        if f and _same_title(f["title"], wanted.get("title")):
            return f
    for f in near:
        if _same_title(f["title"], wanted.get("title"), alike=90):
            return f
    for f in (same_number, same_place):
        if f and gap(f) in (0, 1):
            return f
    same_day = [f for f in near if gap(f) <= 1]
    if len(same_day) == 1:
        return same_day[0]
    if same_number and same_number is same_place:
        return same_number
    for f in (same_place, same_number):
        if f and (gap(f) is None or gap(f) <= _NEAR_DAYS):
            return f
    return None


async def _library_files(db, imdb_id: str) -> List[dict]:
    files = []
    for tt in [imdb_id, *(own for (show, _), own in OWN_IMDB_PAGE.items() if show == imdb_id)]:
        show = await db.get_media_details(imdb_id=tt) or {}
        files += [
            {"imdb_id": tt, "season": s["season_number"], "episode": e["episode_number"],
             "title": e.get("title"), "released": e.get("released"),
             "name": " ".join(str(q.get("name") or "") for q in e.get("telegram") or [])}
            for s in show.get("seasons") or [] for e in s.get("episodes") or []
        ]
    return files


async def library_number(db, imdb_id: str, season: int, episode: int) -> Optional[tuple]:
    """(IMDb id, season, episode) of the library for an episode of the page, or None when the library lacks it."""
    asked = (imdb_id, season, episode)
    page = await _nuvio_page(imdb_id) if season else []
    position = next((i for i, v in enumerate(page) if (v["season"], v["episode"]) == (season, episode)), None)
    if position is None:
        return asked
    files = await _library_files(db, imdb_id)
    if not files:
        return asked
    found = _matched(imdb_id, page, files, await cinemeta.regular_episodes(imdb_id))[position]
    return (found["imdb_id"], found["season"], found["episode"]) if found else None


async def not_on_page(db, imdb_id: str, numbers: set) -> set:
    """Those of the library's (season, episode) numbers that no episode of the page leads to, such as specials."""
    page = await _nuvio_page(imdb_id)
    missing = numbers - {(v["season"], v["episode"]) for v in page}
    if not page:
        return missing
    files = await _library_files(db, imdb_id)
    imdb_page = await cinemeta.regular_episodes(imdb_id)
    for found in _matched(imdb_id, page, files, imdb_page):
        if found and found["imdb_id"] == imdb_id:
            missing.discard((found["season"], found["episode"]))
    return missing
