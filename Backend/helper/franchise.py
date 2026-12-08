"""Anime franchises: the library titles that belong together, and the order to watch them in.

A franchise never copies a movie or a series. It holds ordered *entries* that point at
library records by the ids the library already uses (``media_type`` + ``tmdb_id``, with
``db_index`` as a hint for the storage database). An entry is one of:

    {"kind": "title",   "media_type": "movie", "tmdb_id": 1}                      a whole movie
    {"kind": "title",   "media_type": "tv",    "tmdb_id": 2}                      every regular episode
    {"kind": "episode", "media_type": "tv",    "tmdb_id": 2, "season": 1, "episode": 5}
    {"kind": "range",   "media_type": "tv",    "tmdb_id": 2,
     "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 12}

so "episodes 1-12, Movie A, episodes 13-24" is three entries.

Four orders exist. ``recommended`` is built from AniList relations until an admin saves
their own; ``release`` is worked out from stored air dates every time it is asked for;
``chronological`` and ``custom`` exist only once an admin has curated them. AniList is
read when franchises are detected, never when an order or a playlist is produced.
"""

from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from Backend.helper import watch_order
from Backend.logger import LOGGER

ORDER_TYPES = ("recommended", "release", "chronological", "custom")
STORED_ORDERS = ("recommended", "chronological", "custom")
ENTRY_KINDS = ("title", "episode", "range")
ORDER_LABELS = {
    "recommended": "Recommended",
    "release": "Release",
    "chronological": "Chronological",
    "custom": "Custom",
}

# How long stored AniList relations are trusted before a detection reads them again
RELATIONS_MAX_AGE = timedelta(days=14)
DETECT_MAX_REQUESTS = 200
MAX_ENTRIES = 5000
MAX_NAME_LENGTH = 80

_AIR_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_ID_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_UNKNOWN_DATE = "9999-12-31"

Ref = Tuple[str, int]


class FranchiseError(ValueError):
    """A request that cannot be carried out; the message is safe to show."""


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------

def _number(value: Any, what: str):
    """An episode or season number: an int, or a float for "12.5"."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise FranchiseError(f"{what} must be a number.")
    if number < 0 or number != number or number > 100000:
        raise FranchiseError(f"{what} is out of range.")
    return int(number) if number == int(number) else number


def _media_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in ("tv", "series", "show"):
        return "tv"
    if text == "movie":
        return "movie"
    raise FranchiseError("media_type must be 'movie' or 'tv'.")


def ref_of(item: Dict[str, Any]) -> Ref:
    """The identity of a library record: (media_type, tmdb_id)."""
    return (_media_type(item.get("media_type")), int(item.get("tmdb_id")))


def stored_list(value: Any) -> List[Any]:
    """A stored list field as a list: a document that holds something else gives []."""
    return value if isinstance(value, list) else []


def stored_members(franchise: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The member list of a stored franchise, without the entries that are not objects."""
    return [m for m in stored_list(franchise.get("members")) if isinstance(m, dict)]


def _safe_ref(item: Dict[str, Any]) -> Optional[Ref]:
    """ref_of() for stored data: None instead of an exception on a broken entry."""
    try:
        return ref_of(item)
    except (FranchiseError, TypeError, ValueError):
        return None


def valid_franchise_id(value: Any) -> bool:
    return bool(_ID_SHAPE.match(str(value or "")))


def normalize_entry(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Check one entry and return it in stored form. Raises FranchiseError."""
    if not isinstance(raw, dict):
        raise FranchiseError("Every entry must be an object.")
    media_type = _media_type(raw.get("media_type"))
    try:
        tmdb_id = int(raw.get("tmdb_id"))
    except (TypeError, ValueError):
        raise FranchiseError("Every entry needs the tmdb_id of a library title.")
    try:
        db_index = max(1, int(raw.get("db_index") or 1))
    except (TypeError, ValueError):
        db_index = 1

    kind = str(raw.get("kind") or "title").strip().lower()
    if kind not in ENTRY_KINDS:
        raise FranchiseError(f"Unknown entry kind '{kind}'.")
    if media_type == "movie" and kind != "title":
        raise FranchiseError("A movie can only be added as a whole title.")

    entry: Dict[str, Any] = {"kind": kind, "media_type": media_type, "tmdb_id": tmdb_id, "db_index": db_index}
    if kind == "episode":
        entry["season"] = _number(raw.get("season"), "season")
        entry["episode"] = _number(raw.get("episode"), "episode")
    elif kind == "range":
        start = (_number(raw.get("from_season"), "from_season"), _number(raw.get("from_episode"), "from_episode"))
        end = (_number(raw.get("to_season"), "to_season"), _number(raw.get("to_episode"), "to_episode"))
        if end < start:
            raise FranchiseError("A range must end at or after the episode it starts with.")
        entry.update(from_season=start[0], from_episode=start[1], to_season=end[0], to_episode=end[1])
    note = str(raw.get("note") or "").strip()
    if note:
        entry["note"] = note[:120]
    return entry


def normalize_entries(raw_entries: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_entries, list):
        raise FranchiseError("entries must be a list.")
    if len(raw_entries) > MAX_ENTRIES:
        raise FranchiseError(f"An order can hold at most {MAX_ENTRIES} entries.")
    return [normalize_entry(raw) for raw in raw_entries]


# ---------------------------------------------------------------------------
# Reading library records
# ---------------------------------------------------------------------------

def air_date(value: Any) -> Optional[str]:
    """ "2007-02-15" from a stored air date, or None when there is no real date."""
    found = _AIR_DATE.match(str(value or "").strip())
    if not found:
        return None
    try:
        datetime.strptime(found.group(0), "%Y-%m-%d")
    except ValueError:
        return None
    return found.group(0)


def _episode_rank(season: Any, episode: Any) -> Tuple[float, float]:
    try:
        return (float(season or 0), float(episode or 0))
    except (TypeError, ValueError):
        return (0.0, 0.0)


def doc_episodes(doc: Dict[str, Any], specials: Optional[bool] = None) -> List[Tuple[Any, Any, Dict[str, Any]]]:
    """(season, episode, record) for every episode of a series, in its own order.

    specials: None for all, False for regular seasons only, True for season 0 only.
    """
    found = []
    for season in doc.get("seasons") or []:
        number = season.get("season_number", 1)
        is_special = _episode_rank(number, 0)[0] == 0
        if specials is not None and is_special != specials:
            continue
        for episode in season.get("episodes") or []:
            found.append((number, episode.get("episode_number", 1), episode))
    found.sort(key=lambda row: _episode_rank(row[0], row[1]))
    return found


def live_streams(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The files of a movie or episode, without those the link checker found removed from Telegram."""
    return [s for s in (record.get("telegram") or []) if isinstance(s, dict) and s.get("id") and not s.get("is_dead")]


def _removed_streams(record: Dict[str, Any]) -> int:
    return sum(1 for s in (record.get("telegram") or []) if isinstance(s, dict) and s.get("is_dead"))


def _item(doc: Dict[str, Any], entry_index: int, season=None, episode=None, record: Optional[dict] = None) -> Dict[str, Any]:
    media_type = _media_type(doc.get("media_type") or ("tv" if record is not None else "movie"))
    source = record if record is not None else doc
    streams = live_streams(source)
    return {
        "media_type": media_type,
        "tmdb_id": int(doc.get("tmdb_id")),
        "db_index": int(doc.get("db_index") or 1),
        "title": doc.get("title") or "Untitled",
        "season": season,
        "episode": episode,
        "episode_title": (record or {}).get("title") or "",
        "absolute": (record or {}).get("absolute_episode"),
        "released": air_date((record or {}).get("released") or (record or {}).get("episode_released")),
        "date_estimated": False,
        "qualities": [str(s.get("quality") or "") for s in streams],
        "removed": _removed_streams(source) if not streams else 0,
        "entry": entry_index,
        "doc": doc,
        "record": source,
    }


def item_key(item: Dict[str, Any]) -> Tuple:
    return (item["media_type"], item["tmdb_id"], _episode_rank(item.get("season"), item.get("episode")) if item["media_type"] == "tv" else None)


def public_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """An item without the library records it was read from."""
    return {k: v for k, v in item.items() if k not in ("doc", "record")}


def describe_entry(entry: Dict[str, Any], title: str = "") -> str:
    name = title or f"{entry['media_type']} {entry['tmdb_id']}"
    if entry["kind"] == "episode":
        return f"{name} S{entry['season']}E{entry['episode']}"
    if entry["kind"] == "range":
        return f"{name} S{entry['from_season']}E{entry['from_episode']} to S{entry['to_season']}E{entry['to_episode']}"
    return name


# ---------------------------------------------------------------------------
# Order engine
# ---------------------------------------------------------------------------

def _episodes(count: int) -> str:
    return f"{count} episode{'' if count == 1 else 's'}"


def expand_entries(
    entries: List[Dict[str, Any]],
    docs: Dict[Ref, Optional[dict]],
    names: Optional[Dict[Ref, str]] = None,
) -> Tuple[List[dict], List[dict]]:
    """Turn entries into the playable items they stand for, in order.

    Returns (items, problems). An item that an earlier entry already produced is
    dropped, so a whole-title entry placed after single episodes of that title stands
    for "the rest of it". Entries that add nothing, and titles, episodes or files that
    are gone, are reported.
    """
    items: List[dict] = []
    problems: List[dict] = []
    seen = set()

    def report(kind: str, index: int, detail: str) -> None:
        problems.append({"type": kind, "entry": index, "detail": detail})

    for index, entry in enumerate(entries):
        ref = (entry["media_type"], entry["tmdb_id"])
        doc = docs.get(ref)
        if not doc:
            report("missing_media", index, f"{describe_entry(entry, (names or {}).get(ref) or '')} is no longer in the library.")
            continue
        title = doc.get("title") or "Untitled"

        if entry["media_type"] == "movie":
            produced = [_item(doc, index)]
        else:
            if entry["kind"] == "title":
                rows = doc_episodes(doc, specials=False) or doc_episodes(doc)
            elif entry["kind"] == "episode":
                wanted = _episode_rank(entry["season"], entry["episode"])
                rows = [row for row in doc_episodes(doc) if _episode_rank(row[0], row[1]) == wanted]
            else:
                start = _episode_rank(entry["from_season"], entry["from_episode"])
                end = _episode_rank(entry["to_season"], entry["to_episode"])
                rows = [row for row in doc_episodes(doc) if start <= _episode_rank(row[0], row[1]) <= end]
            if not rows:
                kind = "missing_episode" if entry["kind"] == "episode" else "empty_range"
                report(kind, index, f"{describe_entry(entry, title)} has no episode in the library.")
                continue
            produced = [_item(doc, index, season, episode, record) for season, episode, record in rows]

        without_files = 0
        removed = 0
        repeated = 0
        for item in produced:
            if not item["qualities"]:
                if item["removed"]:
                    removed += 1
                else:
                    without_files += 1
                continue
            key = item_key(item)
            if key in seen:
                repeated += 1
                continue
            seen.add(key)
            items.append(item)
        described = describe_entry(entry, title)
        single = len(produced) == 1
        if without_files:
            report("no_streams", index, f"{described} has no file." if single else f"{described}: {_episodes(without_files)} without a file.")
        if removed:
            report("removed", index, (
                f"{described}: its Telegram message was removed." if single
                else f"{described}: {_episodes(removed)} whose Telegram message was removed."
            ))
        if repeated == len(produced):
            report("duplicate", index, f"{described} is already placed earlier in the order.")
        elif repeated and entry["kind"] != "title":
            # A whole-title entry after single episodes of it means "the rest", which is fine
            report("duplicate", index, f"{described}: {_episodes(repeated)} already placed earlier in the order.")
    return items, problems


def automatic_entries(members: List[Dict[str, Any]], docs: Dict[Ref, Optional[dict]]) -> List[Dict[str, Any]]:
    """The order used until an admin curates one: whole titles in AniList watch order.

    A series' specials (season 0) follow it as their own entry, so they can be moved.
    """
    entries: List[Dict[str, Any]] = []
    placed = set()
    # A stored `members` can be any shape (an old document, a hand edit): read
    # it as a list of objects and nothing else.
    for member in members if isinstance(members, list) else []:
        if not isinstance(member, dict):
            continue
        ref = _safe_ref(member)
        if ref is None or ref in placed:
            continue
        placed.add(ref)
        base = {"media_type": ref[0], "tmdb_id": ref[1], "db_index": int(member.get("db_index") or 1)}
        entries.append({"kind": "title", **base})
        doc = docs.get(ref)
        if ref[0] == "tv" and doc:
            specials = doc_episodes(doc, specials=True)
            if specials and doc_episodes(doc, specials=False):
                entries.append({
                    "kind": "range", **base,
                    "from_season": specials[0][0], "from_episode": specials[0][1],
                    "to_season": specials[-1][0], "to_episode": specials[-1][1],
                    "note": "Specials",
                })
    return entries


def _full_date(value: Any) -> Tuple[Optional[str], bool]:
    """(date, estimated) from "2007-02-15", "2007" or 2007."""
    exact = air_date(value)
    if exact:
        return exact, False
    year = re.match(r"^\s*(\d{4})\b", str(value or ""))
    if year:
        return f"{year.group(1)}-01-01", True
    return None, True


def release_items(members: List[Dict[str, Any]], docs: Dict[Ref, Optional[dict]]) -> Tuple[List[dict], List[dict], int]:
    """Every playable item of the franchise by air date.

    Returns (items, problems, estimated). A movie uses the AniList start date stored
    with the franchise, else the first day of its release year. An episode without an
    air date takes the date of the episode before it (else the one after it, else the
    start of its series) and is counted in ``estimated``; so is everything dated from a
    bare year. Equal dates keep the watch order of the titles, then the episode order,
    so the result never depends on the order records were read in.
    """
    items: List[dict] = []
    problems: List[dict] = []
    placed = set()
    for position, member in enumerate(members):
        ref = _safe_ref(member)
        if ref is None or ref in placed:
            continue
        placed.add(ref)
        doc = docs.get(ref)
        if not doc:
            problems.append({"type": "missing_media", "entry": None,
                             "detail": f"{member.get('title') or ref[1]} is no longer in the library."})
            continue
        start, start_estimated = _full_date(member.get("start_date"))
        if not start:
            start, start_estimated = _full_date(doc.get("release_year"))

        if ref[0] == "movie":
            item = _item(doc, position)
            item["released"], item["date_estimated"] = start, start_estimated or not start
            produced = [item]
        else:
            produced = [_item(doc, position, s, e, record) for s, e, record in doc_episodes(doc)]
            regular = [i for i in produced if _episode_rank(i["season"], 0)[0] != 0]
            last_known = None
            for item in regular:
                if item["released"]:
                    last_known = item["released"]
                elif last_known:
                    item["released"], item["date_estimated"] = last_known, True
            next_known = None
            for item in reversed(regular):
                if item["released"] and not item["date_estimated"]:
                    next_known = item["released"]
                elif not item["released"]:
                    item["released"], item["date_estimated"] = next_known or start, True
            for item in produced:
                if not item["released"]:
                    item["released"], item["date_estimated"] = last_known or start, True

        without_files = 0
        removed = 0
        for item in produced:
            if not item["qualities"]:
                if item["removed"]:
                    removed += 1
                else:
                    without_files += 1
                continue
            item["_rank"] = (
                item["released"] or _UNKNOWN_DATE,
                position,
                _episode_rank(item.get("season") or 10 ** 6, item.get("episode")),
            )
            items.append(item)
        if without_files:
            problems.append({"type": "no_streams", "entry": None,
                             "detail": f"{doc.get('title') or ref[1]}: {_episodes(without_files) if ref[0] == 'tv' else 'the movie is'} without a file."})
        if removed:
            problems.append({"type": "removed", "entry": None,
                             "detail": f"{doc.get('title') or ref[1]}: {_episodes(removed) + ' whose' if ref[0] == 'tv' else 'the'} Telegram message was removed."})

    items.sort(key=lambda i: i["_rank"])
    for item in items:
        item.pop("_rank", None)
    estimated = sum(1 for i in items if i["date_estimated"])
    return items, problems, estimated


def entries_from_items(items: List[dict], docs: Dict[Ref, Optional[dict]]) -> List[Dict[str, Any]]:
    """Fold a list of items back into entries: neighbouring episodes become ranges.

    Each item's ``entry`` is set to the entry that now stands for it.
    """
    entries: List[Dict[str, Any]] = []
    sequences: Dict[Ref, Dict[Tuple, int]] = {}

    def sequence(ref: Ref) -> Dict[Tuple, int]:
        if ref not in sequences:
            doc = docs.get(ref) or {}
            regular = doc_episodes(doc, specials=False)
            specials = doc_episodes(doc, specials=True)
            table = {_episode_rank(s, e): i for i, (s, e, _) in enumerate(regular)}
            # Specials continue far away so they never join a run of regular episodes
            table.update({_episode_rank(s, e): 10 ** 7 + i for i, (s, e, _) in enumerate(specials)})
            sequences[ref] = table
        return sequences[ref]

    run: List[dict] = []

    def flush() -> None:
        if not run:
            return
        first, last = run[0], run[-1]
        base = {"media_type": first["media_type"], "tmdb_id": first["tmdb_id"], "db_index": first["db_index"]}
        for item in run:
            item["entry"] = len(entries)
        if first["media_type"] == "movie":
            entries.append({"kind": "title", **base})
        elif len(run) == 1:
            entries.append({"kind": "episode", **base, "season": first["season"], "episode": first["episode"]})
        else:
            ref = (first["media_type"], first["tmdb_id"])
            regular = [k for k, v in sequence(ref).items() if v < 10 ** 7]
            if regular and len(run) == len(regular) and sequence(ref).get(_episode_rank(first["season"], first["episode"])) == 0:
                entries.append({"kind": "title", **base})
            else:
                entries.append({"kind": "range", **base,
                                "from_season": first["season"], "from_episode": first["episode"],
                                "to_season": last["season"], "to_episode": last["episode"]})
        run.clear()

    for item in items:
        if run:
            previous = run[-1]
            same = (previous["media_type"], previous["tmdb_id"]) == (item["media_type"], item["tmdb_id"])
            follows = False
            if same and item["media_type"] == "tv":
                table = sequence((item["media_type"], item["tmdb_id"]))
                before = table.get(_episode_rank(previous["season"], previous["episode"]))
                after = table.get(_episode_rank(item["season"], item["episode"]))
                follows = before is not None and after is not None and after == before + 1
            if not follows:
                flush()
        run.append(item)
    flush()
    return entries


def stored_order(franchise: Dict[str, Any], order_type: str) -> Optional[List[Dict[str, Any]]]:
    """The entries an admin saved for this order, or None when it was never curated."""
    orders = franchise.get("orders")
    saved = orders.get(order_type) if isinstance(orders, dict) else None
    if isinstance(saved, dict) and isinstance(saved.get("entries"), list):
        return saved["entries"]
    return None


def resolve_order(franchise: Dict[str, Any], order_type: Optional[str], docs: Dict[Ref, Optional[dict]]) -> Dict[str, Any]:
    """The order to play a franchise in.

    ``used`` names the order that was really produced. Asking for an order that was
    never curated falls back to ``recommended`` and says so (``fallback``); a release
    order built on guessed dates says so too (``approximate``).
    """
    requested = str(order_type or "").strip().lower() or "default"
    if requested == "default":
        requested = franchise.get("default_order") or "recommended"
    if requested not in ORDER_TYPES:
        raise FranchiseError(f"Unknown order '{requested}'. Use one of: {', '.join(ORDER_TYPES)}.")

    members = stored_members(franchise)
    result: Dict[str, Any] = {
        "order": requested, "used": requested, "fallback": False, "curated": False,
        "approximate": False, "estimated_dates": 0, "notice": "",
    }

    if requested == "release":
        items, problems, estimated = release_items(members, docs)
        result.update(
            items=items, problems=problems, entries=entries_from_items(items, docs),
            approximate=estimated > 0, estimated_dates=estimated,
        )
        if estimated:
            result["notice"] = (
                f"Approximate: {estimated} of {len(items)} items have no exact air date and were placed by the nearest known date."
            )
    else:
        entries = stored_order(franchise, requested)
        if entries is None and requested != "recommended":
            result.update(used="recommended", fallback=True)
            result["notice"] = f"The {ORDER_LABELS[requested].lower()} order has not been curated; the recommended order is used."
            entries = stored_order(franchise, "recommended")
        if entries is None:
            entries = automatic_entries(members, docs)
        else:
            result["curated"] = True
        names = {}
        for member in members:
            ref = _safe_ref(member)
            if ref is not None:
                names[ref] = member.get("title") or ""
        items, problems = expand_entries(entries, docs, names)
        result.update(items=items, problems=problems, entries=entries)

    # Library titles of the franchise that a curated order does not mention
    mentioned = {(i["media_type"], i["tmdb_id"]) for i in result["entries"]}
    result["unplaced"] = [
        {"media_type": ref[0], "tmdb_id": ref[1], "db_index": m.get("db_index") or 1, "title": m.get("title") or ""}
        for m in members
        if (ref := _safe_ref(m)) is not None and ref not in mentioned and docs.get(ref)
    ] if result["curated"] else []
    return result


def title_sequence(items: Iterable[dict]) -> List[Ref]:
    """The titles of an order, each once, in the order they first appear."""
    seen, found = set(), []
    for item in items:
        ref = (item["media_type"], item["tmdb_id"])
        if ref not in seen:
            seen.add(ref)
            found.append(ref)
    return found


# ---------------------------------------------------------------------------
# The franchise as one series in the Stremio / Nuvio add-on
# ---------------------------------------------------------------------------
#
# A player moves to the next episode only inside one series. To let it run through a
# whole franchise, the add-on also offers each franchise as a single series: every
# stretch of the order that comes from one title is a season, and its items are that
# season's episodes.

ADDON_PREFIX = "tgfr"


def addon_meta_id(franchise_id: Any) -> str:
    return f"{ADDON_PREFIX}:{franchise_id}"


def parse_addon_id(value: Any) -> Optional[Tuple[str, Optional[int], Optional[int]]]:
    """(franchise id, season, episode) of an add-on id, or None when it is not one.

    ``tgfr:<franchise id>`` names the franchise series, ``tgfr:<franchise id>:<s>:<e>``
    one of its episodes.
    """
    parts = str(value or "").split(":")
    if len(parts) not in (2, 4) or parts[0] != ADDON_PREFIX or not valid_franchise_id(parts[1]):
        return None
    if len(parts) == 2:
        return parts[1], None, None
    try:
        season, episode = int(parts[2]), int(parts[3])
    except ValueError:
        return None
    if season < 1 or episode < 1:
        return None
    return parts[1], season, episode


def number_items(items: Iterable[dict]) -> List[Tuple[int, int, dict]]:
    """(season, episode, item) for the franchise series, in order."""
    numbered: List[Tuple[int, int, dict]] = []
    season, episode, previous = 0, 0, None
    for item in items:
        ref = (item["media_type"], item["tmdb_id"])
        if ref != previous:
            season, episode, previous = season + 1, 0, ref
        episode += 1
        numbered.append((season, episode, item))
    return numbered


def title_order(franchise: Dict[str, Any]) -> List[Ref]:
    """The titles of a franchise in the order its default order first reaches them.

    Needs no library read: a saved order is followed, otherwise the stored member
    order (story order from the last detection). Members the order leaves out come last.
    """
    chosen = franchise.get("default_order") or "recommended"
    entries = stored_order(franchise, chosen) if chosen in STORED_ORDERS else None
    if entries is None:
        entries = stored_order(franchise, "recommended") or []
    # A stored member can lack a media_type or tmdb_id (an interrupted detection,
    # a title whose ids changed); it must not stop the whole franchise. Members
    # that cannot name a library record are skipped, not fatal.
    members = [ref for ref in (_safe_ref(m) for m in stored_members(franchise)) if ref]
    known = set(members)
    seen, found = set(), []
    for ref in [ref for ref in (_safe_ref(e) for e in entries) if ref] + members:
        if ref in known and ref not in seen:
            seen.add(ref)
            found.append(ref)
    return found


def franchise_refs(franchise: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every title a franchise refers to: its members and whatever its saved orders name."""
    refs = list(stored_members(franchise))
    for name in STORED_ORDERS:
        refs.extend(stored_order(franchise, name) or [])
    return refs


# ---------------------------------------------------------------------------
# Library access
# ---------------------------------------------------------------------------

async def load_docs(db, refs: Iterable[Dict[str, Any]]) -> Dict[Ref, Optional[dict]]:
    """Library records for entries or members, keyed by (media_type, tmdb_id).

    Tries the storage database the reference names, then every other one, so a
    title that moved between databases is still found. Missing titles map to None.
    """
    wanted: Dict[Ref, int] = {}
    for item in refs:
        try:
            ref = ref_of(item)
        except (FranchiseError, TypeError, ValueError):
            continue
        wanted.setdefault(ref, int(item.get("db_index") or 1))

    docs: Dict[Ref, Optional[dict]] = {ref: None for ref in wanted}
    batch = [{"media_type": ref[0], "tmdb_id": ref[1], "db_index": index} for ref, index in wanted.items()]
    try:
        for doc in await db.get_documents(batch):
            media_type = _media_type(doc.get("media_type") or ("tv" if "seasons" in doc else "movie"))
            ref = (media_type, int(doc.get("tmdb_id")))
            if ref in docs:
                doc.setdefault("db_index", wanted[ref])
                doc["media_type"] = media_type
                docs[ref] = doc
    except Exception as e:
        LOGGER.warning(f"[FRANCHISE] batch read failed, reading one by one: {e}")

    for ref, doc in docs.items():
        if doc is not None:
            continue
        try:
            found = await db.find_media_doc(ref[0], ref[1])
        except Exception:
            found = None
        if found:
            moved, index = found
            moved = dict(moved)
            moved["_id"] = str(moved.get("_id"))
            moved["db_index"] = index
            moved["media_type"] = ref[0]
            docs[ref] = moved
    return docs


def member_from_doc(doc: Dict[str, Any], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What a franchise remembers about a library title."""
    member = {
        "media_type": _media_type(doc.get("media_type")),
        "tmdb_id": int(doc.get("tmdb_id")),
        "db_index": int(doc.get("db_index") or 1),
        "title": doc.get("title") or "Untitled",
        "anilist_id": doc.get("anilist_id"),
        "mal_id": doc.get("mal_id"),
        "year": doc.get("release_year") or doc.get("year"),
    }
    member.update(extra or {})
    return member


# ---------------------------------------------------------------------------
# Detection and synchronisation
# ---------------------------------------------------------------------------

def _overlap(existing: Dict[str, Any], anilist_ids: set, refs: set) -> int:
    own_ids = {int(i) for i in existing.get("anilist_ids") or [] if str(i).isdigit()}
    own_refs = set()
    for member in existing.get("members") or []:
        try:
            own_refs.add(ref_of(member))
        except (FranchiseError, TypeError, ValueError):
            continue
    return len(own_ids & anilist_ids) + len(own_refs & refs)


def merge_detected(
    existing: Optional[Dict[str, Any]],
    detected: Dict[str, Any],
    now: datetime,
    partial: bool = False,
) -> Tuple[Dict[str, Any], bool]:
    """Bring a stored franchise up to date with what AniList says now.

    Saved orders, a name the admin typed, titles the admin added and titles the admin
    removed are all kept. When the detection could not read everything (``partial``),
    no title is dropped: what was there stays. Returns (franchise, changed).
    """
    auto_members: List[Dict[str, Any]] = []
    for member in detected["members"]:
        entries = sorted(member["entries"], key=lambda e: (str(e.get("media_type")), int(e.get("tmdb_id") or 0)))
        for entry in entries:
            auto_members.append(member_from_doc(entry, {
                "anilist_id": member.get("anilist_id") or entry.get("anilist_id"),
                "mal_id": member.get("mal_id") or entry.get("mal_id"),
                "format": member.get("format"),
                "start_date": member.get("start_date"),
                "shared_id": len(entries) > 1,
            }))
    missing = [
        {k: m.get(k) for k in ("anilist_id", "mal_id", "title", "format", "start_date", "episodes")}
        for m in detected["missing"]
    ]

    if existing is None:
        franchise = {
            "_id": detected["id"],
            "name": detected["name"],
            "name_locked": False,
            "source": "anilist",
            "auto_sync": True,
            "addon_visible": False,
            "default_order": "recommended",
            "orders": {},
            "excluded": [],
            "created_at": now,
        }
        before = None
    else:
        franchise = dict(existing)
        before = {k: existing.get(k) for k in ("name", "members", "missing", "anilist_ids", "has_cycle")}

    excluded = {ref for ref in (_safe_ref(x) for x in stored_list(franchise.get("excluded")) if isinstance(x, dict)) if ref}
    members = [m for m in auto_members if _safe_ref(m) not in excluded]
    auto_refs = {ref for ref in (_safe_ref(m) for m in members) if ref}
    for kept in stored_members(franchise):
        if (kept.get("manual") or partial) and _safe_ref(kept) not in auto_refs:
            members.append(kept)
    if partial and existing is not None:
        missing = missing or list(existing.get("missing") or [])

    if not franchise.get("name_locked"):
        franchise["name"] = detected["name"]
    franchise.update(
        members=members,
        missing=missing,
        anilist_ids=list(detected["anilist_ids"]),
        has_cycle=bool(detected.get("has_cycle")),
        synced_at=now,
    )
    changed = before is None or before != {k: franchise.get(k) for k in before}
    if changed:
        franchise["updated_at"] = now
    return franchise, changed


_detect_lock = asyncio.Lock()
detect_state: Dict[str, Any] = {"running": False, "status": "idle", "started_at": None, "finished_at": None, "result": None, "error": None}


async def detect_franchises(
    db,
    *,
    max_requests: int = DETECT_MAX_REQUESTS,
    refresh_ids: Optional[Iterable[int]] = None,
    refresh_all: bool = False,
    fetcher=None,
) -> Dict[str, Any]:
    """Group the anime of the library into franchises through AniList relations.

    Reads AniList only for titles whose relations are not stored yet (or are older
    than RELATIONS_MAX_AGE, or are named in refresh_ids), at most ``max_requests``
    times. Nothing a franchise holds by hand is overwritten.
    """
    async with _detect_lock:
        now = datetime.utcnow()
        titles = await db.list_anime_titles()
        entries = [t for t in titles if t.get("anilist_id") or t.get("mal_id")]
        without_id = [
            {k: t.get(k) for k in ("media_type", "tmdb_id", "db_index", "title")}
            for t in titles if not (t.get("anilist_id") or t.get("mal_id"))
        ]

        if fetcher is None and (refresh_all or refresh_ids):
            # A refresh must reach AniList, not the copy this process still remembers
            from Backend.helper.metadata.providers.anilist import get_anilist_relations

            async def fetcher(anilist_id: int):
                return await get_anilist_relations(anilist_id, fresh=True)

        stale = await db.get_anilist_relations()
        cache = {} if refresh_all else await db.get_anilist_relations(max_age=RELATIONS_MAX_AGE)
        for anilist_id in refresh_ids or []:
            cache.pop(int(anilist_id), None)

        builder = watch_order.WatchOrderBuilder(
            entries, relations_fetcher=fetcher, relations_cache=cache, stale_cache=stale, max_requests=max_requests,
        )
        await builder.fetch_relations()
        if builder.fetched:
            await db.save_anilist_relations(builder.fetched)

        partial = builder.incomplete or bool(builder.failed)
        stored = await db.list_franchises()
        claimed = set()
        created = updated = unchanged = 0
        for detected in builder.franchises(min_library_entries=2):
            ids = set(detected["anilist_ids"])
            refs = set()
            for member in detected["members"]:
                for entry in member["entries"]:
                    ref = _safe_ref(entry)
                    if ref is not None:
                        refs.add(ref)
            best, score = None, 0
            for candidate in stored:
                if candidate["_id"] in claimed:
                    continue
                value = _overlap(candidate, ids, refs)
                if value > score:
                    best, score = candidate, value
            if best is not None:
                claimed.add(best["_id"])
                if best.get("auto_sync", True) is False:
                    unchanged += 1
                    continue
                franchise, changed = merge_detected(best, detected, now, partial=partial)
                if changed:
                    updated += 1
                else:
                    unchanged += 1
            else:
                franchise, _ = merge_detected(None, detected, now)
                taken = {f["_id"] for f in stored} | claimed
                base, suffix = franchise["_id"], 2
                while franchise["_id"] in taken:
                    franchise["_id"] = f"{base}-{suffix}"
                    suffix += 1
                claimed.add(franchise["_id"])
                created += 1
            await db.save_franchise(franchise)

        return {
            "anime_titles": len(titles),
            "with_id": len(entries),
            "without_id": without_id,
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "requests": builder.requests_made,
            "pending": len(builder.pending),
            "failed": sorted(builder.failed),
            "incomplete": builder.incomplete,
        }


async def _run_detection(db, **options) -> None:
    detect_state.update(running=True, status="running", started_at=datetime.utcnow().isoformat(), finished_at=None, result=None, error=None)
    try:
        detect_state["result"] = await detect_franchises(db, **options)
        detect_state["status"] = "done"
    except Exception as e:
        LOGGER.error(f"[FRANCHISE] detection failed: {e}")
        detect_state.update(status="failed", error=str(e))
    finally:
        detect_state.update(running=False, finished_at=datetime.utcnow().isoformat())


def start_detection(db, **options) -> bool:
    """Start a detection in the background. False when one is already running."""
    if detect_state["running"]:
        return False
    detect_state["running"] = True
    asyncio.create_task(_run_detection(db, **options))
    return True


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------

def new_franchise(name: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    """A franchise made by hand. Its id is random, so it never clashes with a detected one."""
    name = clean_name(name)
    now = now or datetime.utcnow()
    return {
        "_id": f"custom-{secrets.token_hex(4)}",
        "name": name,
        "name_locked": True,
        "source": "manual",
        "auto_sync": False,
        "addon_visible": False,
        "default_order": "recommended",
        "orders": {},
        "members": [],
        "missing": [],
        "excluded": [],
        "anilist_ids": [],
        "created_at": now,
        "updated_at": now,
    }


def clean_name(name: Any) -> str:
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text:
        raise FranchiseError("A franchise needs a name.")
    return text[:MAX_NAME_LENGTH]


def add_member(franchise: Dict[str, Any], doc: Dict[str, Any]) -> bool:
    """Add a library title by hand. False when it is already there."""
    ref = ref_of(doc)
    # Stored lists are read through _safe_ref: one broken entry must not make every
    # write to this franchise fail.
    franchise["excluded"] = [x for x in stored_list(franchise.get("excluded"))
                             if not isinstance(x, dict) or _safe_ref(x) != ref]
    members = franchise.setdefault("members", [])
    if not isinstance(members, list):
        members = franchise["members"] = []
    if any(_safe_ref(m) == ref for m in members if isinstance(m, dict)):
        return False
    members.append(member_from_doc(doc, {"manual": True}))
    return True


def remove_member(franchise: Dict[str, Any], media_type: str, tmdb_id: int) -> bool:
    """Take a title out of the franchise and out of its saved orders, and keep it out on later syncs."""
    ref = (_media_type(media_type), int(tmdb_id))
    members = stored_list(franchise.get("members"))
    kept = [m for m in members if not isinstance(m, dict) or _safe_ref(m) != ref]
    removed = len(kept) != len(members)
    franchise["members"] = kept
    excluded = franchise.get("excluded")
    if not isinstance(excluded, list):
        excluded = franchise["excluded"] = []
    # A broken entry stays as it is; it only has to stop the comparison from raising
    if not any(_safe_ref(x) == ref for x in excluded if isinstance(x, dict)):
        excluded.append({"media_type": ref[0], "tmdb_id": ref[1]})
    orders = franchise.get("orders")
    for saved in (orders.values() if isinstance(orders, dict) else []):
        if isinstance(saved, dict) and isinstance(saved.get("entries"), list):
            before = len(saved["entries"])
            saved["entries"] = [e for e in saved["entries"] if (e.get("media_type"), e.get("tmdb_id")) != ref]
            removed = removed or len(saved["entries"]) != before
    return removed


def save_order(franchise: Dict[str, Any], order_type: str, raw_entries: Any, docs: Dict[Ref, Optional[dict]], now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Store a curated order. Titles it names join the franchise."""
    if order_type not in STORED_ORDERS:
        raise FranchiseError("The release order follows air dates and cannot be edited. Save it as recommended or custom instead.")
    entries = normalize_entries(raw_entries)
    for entry in entries:
        ref = (entry["media_type"], entry["tmdb_id"])
        doc = docs.get(ref)
        if doc:
            entry["db_index"] = int(doc.get("db_index") or entry["db_index"])
            add_member(franchise, doc)
    franchise.setdefault("orders", {})[order_type] = {"entries": entries, "updated_at": now or datetime.utcnow()}
    return entries


def reset_order(franchise: Dict[str, Any], order_type: str) -> bool:
    """Forget a curated order. The recommended order goes back to the automatic one."""
    if order_type not in STORED_ORDERS:
        raise FranchiseError("Only curated orders can be reset.")
    return (franchise.setdefault("orders", {}).pop(order_type, None)) is not None


def franchises_of(franchises: Iterable[Dict[str, Any]], media_type: str, tmdb_id: int) -> List[Dict[str, Any]]:
    """The franchises a library title belongs to."""
    ref = (_media_type(media_type), int(tmdb_id))
    found = []
    for franchise in franchises:
        for member in stored_members(franchise):
            if _safe_ref(member) == ref:
                found.append(franchise)
                break
    return found
