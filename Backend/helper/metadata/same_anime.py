"""Which ids are the same anime.

Add-ons number anime in their own way: AniSync has an entry for each season
("kitsu:46474", or "mal:52991" in another row), other catalogs have one IMDb
id for the whole show. Nuvio saves what was watched under the id it saw.
Its own search has TMDB ids, also for titles that are not anime.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Dict, List

from Backend.helper.metadata import episode_maps
from Backend.helper.metadata.episode_maps import _map_through_ranges
from Backend.helper.metadata.page_numbers import _nuvio_page, match_page
from Backend.helper.metadata.providers import cinemeta
from Backend.logger import LOGGER

IDS_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-mini.json"
_ID_FIELDS = {"kitsu": "kitsu_id", "mal": "mal_id", "anilist": "anilist_id"}

_entries: List[dict] = []
_entries_loaded_at = 0.0
_entries_lock = asyncio.Lock()


async def _load_entries() -> List[dict]:
    """[{"ids": ["kitsu:1", "mal:1", ...], "imdb": ["tt1"], "movie": False}, ...]"""
    global _entries, _entries_loaded_at
    async with _entries_lock:
        if _entries and time.time() - _entries_loaded_at < episode_maps._TTL_SECONDS:
            return _entries
        raw = episode_maps._read_disk("anime-list-mini.json")
        if raw is None:
            try:
                resp = await (await episode_maps._get_client()).get(IDS_URL)
                resp.raise_for_status()
                raw = resp.content
                episode_maps._write_disk("anime-list-mini.json", raw)
            except Exception as e:
                LOGGER.warning(f"[SAME_ANIME] id list download failed: {e}")
        if raw:
            _entries = [
                {
                    "ids": [f"{name}:{row[key]}" for name, key in _ID_FIELDS.items() if row.get(key)],
                    "imdb": row.get("imdb_id") or [],
                    "movie": row.get("type") == "MOVIE",
                }
                for row in json.loads(raw) if any(row.get(key) for key in _ID_FIELDS.values())
            ]
            _entries_loaded_at = time.time()
        return _entries


def _with_new_seasons(page: List[dict], imdb_page: List[tuple]) -> List[dict]:
    """The page with the seasons that IMDb has after its last one: the app adds those from the library."""
    if not page:
        return page
    last_season = max(v["season"] for v in page)
    last_day = max(str(v.get("released") or "")[:10] for v in page)
    return page + [
        {"season": s, "episode": e, "released": day, "title": title}
        for s, e, day, title in imdb_page if s > last_season and day > last_day
    ]


def _page_places(page: List[dict], imdb_page: List[tuple]) -> Dict[str, dict]:
    """{"tmdb_show": {(season, episode): place on the page}, "tvdb_show": {...}}

    The Nuvio Catalog has the seasons of TMDB, and IMDb those of TVDB.
    """
    places = [(v["season"], v["episode"]) for v in page]
    episodes = [
        {"imdb_id": None, "season": s, "episode": e, "released": day, "title": title, "name": title}
        for s, e, day, title in imdb_page
    ]
    found = match_page(page, episodes, imdb_page) if episodes else []
    return {
        "tmdb_show": {place: place for place in places},
        "tvdb_show": {(e["season"], e["episode"]): place for place, e in zip(places, found) if e},
    }


def _targets(entry: dict, maps: dict) -> dict:
    return next((maps[i] for i in entry["ids"] if i.startswith(("mal:", "anilist:")) and i in maps), {})


def _episode_numbers(targets: dict, places: Dict[str, dict], own: set) -> Dict[int, tuple]:
    """{number in the entry: place on the page}, without those on which the sources disagree.

    `own` has the known ids of the show, such as "tmdb_show:209867".
    """
    found: Dict[int, set] = {}
    for target, ranges in targets.items():
        kind, show_id, scope = episode_maps._descriptor_parts(target)
        # A spin-off can have the IMDb id of the main show, but not its TMDB or TVDB id
        foreign = f"{kind}:{show_id}" not in own and any(i.startswith(f"{kind}:") for i in own)
        if foreign or not places.get(kind) or not re.fullmatch(r"s\d+", scope or ""):
            continue
        for n in range(1, len(places[kind]) + 1):
            number = _map_through_ranges(n, ranges)
            place = places[kind].get((int(scope[1:]), number)) if number else None
            if place:
                found.setdefault(n, set()).add(place)
    return {n: next(iter(found[n])) for n in found if len(found[n]) == 1}


async def same_anime(ids: List[str]) -> dict:
    """The entries and shows behind the given ids.

    {"entries": [{"ids": ["kitsu:1", "mal:1"], "show": "tt1", "episodes": [[number, season, episode], ...]}],
     "shows": {"tt1": [[season, episode], ...]}, "tmdb": {"tt1": "tmdb:1"}}

    Episodes that did not air yet are left out. An entry that is a movie has no episodes, and all its ids.
    Raises ConnectionError without the id lists or a page: the app then keeps the links it has.
    """
    wanted = set(ids)
    entries = await _load_entries()
    maps = await episode_maps.ensure_anibridge()
    if not entries or not maps:
        raise ConnectionError("the anime id lists did not load")
    shows = {tt for e in entries if wanted & {*e["ids"], *e["imdb"]} for tt in e["imdb"]}
    shows |= {i for i in wanted if i.startswith("tt")}
    related = [e for e in entries if wanted & set(e["ids"]) or shows & set(e["imdb"])]
    now = datetime.now(timezone.utc).isoformat()
    limit = asyncio.Semaphore(8)
    tmdb: Dict[str, str] = {}

    async def load(tt):
        async with limit:
            imdb_page = await cinemeta.regular_episodes(tt)
            page = await _nuvio_page(tt)
            if page:
                page = _with_new_seasons(page, imdb_page)
                places = _page_places(page, imdb_page)
            else:
                page = [{"season": s, "episode": e, "released": day} for s, e, day, _ in imdb_page]
                places = {"tvdb_show": {e[:2]: e[:2] for e in imdb_page}}
            if page:
                tvdb_id, tmdb_id = await cinemeta.series_ids(tt)
            else:
                tvdb_id, tmdb_id = None, (await cinemeta.cached_detail(tt, "movie") or {}).get("moviedb_id")
            # Now and then the id is wrong: then no entry of the show has it
            used = {t.rpartition(":")[0] for e in related if tt in e["imdb"] for t in _targets(e, maps)}
            own = used & {f"tvdb_show:{tvdb_id}", f"tmdb_show:{tmdb_id}"}
            if page and f"tmdb_show:{tmdb_id}" not in own and any(i.startswith("tmdb_show:") for i in used):
                tmdb_id = None
            if tmdb_id:
                tmdb[tt] = f"tmdb:{tmdb_id}"
            return tt, (page, places, own)

    pages = dict(await asyncio.gather(*(load(tt) for tt in shows)))
    aired = {
        tt: {(v["season"], v["episode"]) for v in page if v.get("released") and v["released"] <= now}
        for tt, (page, *_) in pages.items()
    }

    films = {tt: [tt, tmdb[tt]] for tt, (page, *_) in pages.items() if not page and tt in tmdb}
    result = []
    for entry in related:
        tt = next((tt for tt in entry["imdb"] if tt in pages), None)
        page, places, own = pages.get(tt, ([], {}, set()))
        linked = {"ids": list(entry["ids"]), "show": None, "episodes": []}
        if page and not entry["movie"]:
            linked["show"] = tt
            numbers = _episode_numbers(_targets(entry, maps), places, own)
            linked["episodes"] = [[n, *place] for n, place in sorted(numbers.items())]
        elif tt and not page and entry["movie"] and sum(tt in e["imdb"] for e in related) == 1:
            linked["ids"] += films.pop(tt, [tt])
        result.append(linked)

    # An episode that two numbers lead to is wrong for one of them, and nothing says for which
    claims = Counter((e["show"], season, episode) for e in result for _, season, episode in e["episodes"])
    for e in result:
        e["episodes"] = [
            [n, season, episode] for n, season, episode in e["episodes"]
            if claims[e["show"], season, episode] == 1 and (season, episode) in aired[e["show"]]
        ]
    result = [e for e in result if len(e["ids"]) > 1 or e["episodes"]]
    result += [{"ids": ids, "show": None, "episodes": []} for _, ids in sorted(films.items())]
    aired = {tt: sorted(a) for tt, a in aired.items() if a}
    return {"entries": result, "shows": aired, "tmdb": {tt: i for tt, i in tmdb.items() if tt in aired}}


async def mal_video_ids(video_ids: List[str]) -> Dict[str, str]:
    """{video id: "mal:<id>:<episode>"} for the video ids ("tt1:2:3") that are known. The numbers are those of the page."""
    found = await episode_maps.mal_video_ids(video_ids)
    try:
        links = await same_anime([v.partition(":")[0] for v in video_ids if v.startswith("tt") and ":" in v])
    except ConnectionError:
        return found
    linked = [e for e in links["entries"] if e["episodes"]]
    shows = {e["show"] for e in linked}
    # The other map has TVDB's seasons: season 2 of "Bleach" on the page is another anime there
    found = {v: mal for v, mal in found.items() if v.partition(":")[0] not in shows}
    for e in linked:
        mal = next((i for i in e["ids"] if i.startswith("mal:")), None)
        if mal:
            found |= {f"{e['show']}:{season}:{episode}": f"{mal}:{n}" for n, season, episode in e["episodes"]}
    return {v: found[v] for v in video_ids if v in found}
