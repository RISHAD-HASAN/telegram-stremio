"""Anime franchises for the admin pages, and the franchise playlist.

The handlers here are wired to URLs in Backend/fastapi/main.py, like the ones in
api_routes.py. Detection and ordering live in Backend/helper/franchise.py; stream
links are built by the playlist helpers of api_routes.py, the same ones the per-title
playlist uses.
"""

import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import HTTPException, Response

from Backend import db
from Backend.fastapi.routes.api_routes import (
    episode_tag,
    pick_streams,
    playlist_context,
    playlist_poster,
    playlist_response,
    playlist_stream_lines,
    playlist_subtitles,
)
from Backend.fastapi.routes.stremio_routes import _token_can_view
from Backend.helper import franchise as fr
from Backend.helper.franchise import FranchiseError

PLAYLIST_PATH = "/api/media/playlist/franchise.m3u8"


def _bad_request(error: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(error))


async def _require_franchise(franchise_id: Any) -> Dict[str, Any]:
    if not fr.valid_franchise_id(franchise_id):
        raise HTTPException(status_code=400, detail="Invalid franchise id.")
    franchise = await db.get_franchise(str(franchise_id))
    if not franchise:
        raise HTTPException(status_code=404, detail="Franchise not found.")
    return franchise


def _iso(value: Any) -> Optional[str]:
    try:
        return value.isoformat()
    except AttributeError:
        return value or None


def _curated(franchise: Dict[str, Any]) -> List[str]:
    return [name for name in fr.STORED_ORDERS if fr.stored_order(franchise, name) is not None]


def _summary(franchise: Dict[str, Any]) -> Dict[str, Any]:
    # Stored data: a member list that is not a list, or holds a null, must not
    # break the list, the search or the manifest that all build on this summary
    members = fr.stored_members(franchise)
    return {
        "id": franchise["_id"],
        "name": franchise.get("name") or "",
        "source": franchise.get("source") or "anilist",
        "auto_sync": franchise.get("auto_sync", True) is not False,
        "name_locked": bool(franchise.get("name_locked")),
        "addon_visible": bool(franchise.get("addon_visible")),
        "default_order": franchise.get("default_order") or "recommended",
        "curated": _curated(franchise),
        "titles": len(members),
        "series": sum(1 for m in members if m.get("media_type") == "tv"),
        "movies": sum(1 for m in members if m.get("media_type") == "movie"),
        "not_in_library": len(fr.stored_list(franchise.get("missing"))),
        "has_cycle": bool(franchise.get("has_cycle")),
        "synced_at": _iso(franchise.get("synced_at")),
        "updated_at": _iso(franchise.get("updated_at")),
    }


def playlist_url(franchise_id: str, order: str = "", quality: str = "") -> str:
    url = f"{PLAYLIST_PATH}?franchise_id={quote(str(franchise_id))}"
    if order:
        url += f"&order={quote(order)}"
    if quality:
        url += f"&quality={quote(quality)}"
    return url


def _order_payload(resolved: Dict[str, Any]) -> Dict[str, Any]:
    items = [fr.public_item(item) for item in resolved["items"]]
    return {
        **{k: resolved[k] for k in ("order", "used", "fallback", "curated", "approximate", "estimated_dates", "notice", "entries", "problems", "unplaced")},
        "items": items,
        "count": len(items),
    }


def _title_payload(member: Dict[str, Any], doc: Optional[dict]) -> Dict[str, Any]:
    title = {
        "media_type": member.get("media_type"),
        "tmdb_id": member.get("tmdb_id"),
        "db_index": (doc or {}).get("db_index") or member.get("db_index") or 1,
        "title": (doc or {}).get("title") or member.get("title") or "",
        "exists": doc is not None,
        "year": (doc or {}).get("release_year") or member.get("year"),
        "poster": playlist_poster(doc) if doc else "",
        "anilist_id": member.get("anilist_id"),
        "mal_id": member.get("mal_id"),
        "format": member.get("format"),
        "start_date": member.get("start_date"),
        "manual": bool(member.get("manual")),
        "shared_id": bool(member.get("shared_id")),
    }
    if doc and title["media_type"] == "tv":
        # [season, episode, title, air date, absolute number, files]
        title["episodes"] = [
            [season, episode, record.get("title") or "", fr.air_date(record.get("released")), record.get("absolute_episode"), len(fr.live_streams(record))]
            for season, episode, record in fr.doc_episodes(doc)
        ]
    elif doc:
        title["files"] = len(fr.live_streams(doc))
    return title


async def _detail(franchise: Dict[str, Any], order: Optional[str] = None) -> Dict[str, Any]:
    members = fr.stored_members(franchise)
    docs = await fr.load_docs(db, fr.franchise_refs(franchise))
    try:
        resolved = fr.resolve_order(franchise, order, docs)
    except FranchiseError as e:
        raise _bad_request(e)

    qualities = sorted({q for item in resolved["items"] for q in item["qualities"] if q})
    summary = _summary(franchise)
    # A member that names no library record has no page to render; the rest do
    titles = [
        _title_payload(m, docs.get(ref))
        for m in members
        if (ref := fr._safe_ref(m)) is not None
    ]
    return {
        "franchise": summary,
        "titles": titles,
        "missing": fr.stored_list(franchise.get("missing")),
        "order": _order_payload(resolved),
        "qualities": qualities,
        "playlist_url": playlist_url(summary["id"], resolved["order"]),
        "order_types": [{"id": name, "label": fr.ORDER_LABELS[name], "editable": name in fr.STORED_ORDERS} for name in fr.ORDER_TYPES],
    }


# ----- Reading -----

async def list_franchises_api(query: str = "") -> dict:
    wanted = (query or "").strip().lower()
    found = []
    for franchise in await db.list_franchises():
        if wanted:
            haystack = [franchise.get("name") or ""] + [m.get("title") or "" for m in fr.stored_members(franchise)]
            if not any(wanted in text.lower() for text in haystack):
                continue
        found.append(_summary(franchise))
    return {"franchises": found, "detection": fr.detect_state}


async def get_franchise_api(franchise_id: str, order: Optional[str] = None) -> dict:
    return await _detail(await _require_franchise(franchise_id), order)


# The franchises one library title belongs to (shown on its edit page)
async def media_franchises_api(tmdb_id: int, media_type: str) -> dict:
    try:
        found = fr.franchises_of(await db.list_franchises(), media_type, int(tmdb_id))
    except (FranchiseError, TypeError, ValueError) as e:
        raise _bad_request(e)
    return {"franchises": [{**_summary(f), "playlist_url": playlist_url(f["_id"])} for f in found]}


# What a list of entries would play, without saving it
async def preview_franchise_order_api(franchise_id: str, payload: dict) -> dict:
    franchise = await _require_franchise(franchise_id)
    try:
        entries = fr.normalize_entries((payload or {}).get("entries"))
    except FranchiseError as e:
        raise _bad_request(e)
    docs = await fr.load_docs(db, entries)
    names = {ref: m.get("title") or "" for m in fr.stored_members(franchise) if (ref := fr._safe_ref(m)) is not None}
    items, problems = fr.expand_entries(entries, docs, names)
    return {"entries": entries, "items": [fr.public_item(i) for i in items], "problems": problems, "count": len(items)}


# ----- Editing -----

async def create_franchise_api(payload: dict) -> dict:
    try:
        franchise = fr.new_franchise((payload or {}).get("name"))
    except FranchiseError as e:
        raise _bad_request(e)
    await db.save_franchise(franchise)
    return {"message": "Franchise created.", "franchise": _summary(franchise)}


async def update_franchise_api(franchise_id: str, payload: dict) -> dict:
    franchise = await _require_franchise(franchise_id)
    payload = payload or {}
    try:
        if "name" in payload:
            name = fr.clean_name(payload["name"])
            if name != franchise.get("name"):
                franchise["name"] = name
                franchise["name_locked"] = True
        if "default_order" in payload:
            if payload["default_order"] not in fr.ORDER_TYPES:
                raise FranchiseError("Unknown order.")
            franchise["default_order"] = payload["default_order"]
        for flag in ("addon_visible", "auto_sync", "name_locked"):
            if flag in payload:
                franchise[flag] = bool(payload[flag])
    except FranchiseError as e:
        raise _bad_request(e)
    franchise["updated_at"] = datetime.utcnow()
    await db.save_franchise(franchise)
    return {"message": "Franchise saved.", "franchise": _summary(franchise)}


async def delete_franchise_api(franchise_id: str) -> dict:
    franchise = await _require_franchise(franchise_id)
    await db.delete_franchise(franchise["_id"])
    return {"message": f"'{franchise.get('name')}' was removed. The titles themselves are untouched."}


async def save_franchise_order_api(franchise_id: str, order_type: str, payload: dict) -> dict:
    franchise = await _require_franchise(franchise_id)
    try:
        entries = fr.normalize_entries((payload or {}).get("entries"))
        docs = await fr.load_docs(db, entries)
        unknown = [e for e in entries if not docs.get((e["media_type"], e["tmdb_id"]))]
        known = {ref for m in fr.stored_members(franchise) if (ref := fr._safe_ref(m)) is not None}
        unknown = [e for e in unknown if (e["media_type"], e["tmdb_id"]) not in known]
        if unknown:
            raise FranchiseError(f"{fr.describe_entry(unknown[0])} is not in the library.")
        fr.save_order(franchise, order_type, entries, docs)
    except FranchiseError as e:
        raise _bad_request(e)
    franchise["updated_at"] = datetime.utcnow()
    await db.save_franchise(franchise)
    return {"message": f"{fr.ORDER_LABELS[order_type]} order saved.", **(await _detail(franchise, order_type))}


async def reset_franchise_order_api(franchise_id: str, order_type: str) -> dict:
    franchise = await _require_franchise(franchise_id)
    try:
        fr.reset_order(franchise, order_type)
    except FranchiseError as e:
        raise _bad_request(e)
    franchise["updated_at"] = datetime.utcnow()
    await db.save_franchise(franchise)
    message = "The recommended order is automatic again." if order_type == "recommended" else f"The {order_type} order was cleared."
    return {"message": message, **(await _detail(franchise, order_type))}


async def add_franchise_member_api(franchise_id: str, payload: dict) -> dict:
    franchise = await _require_franchise(franchise_id)
    try:
        docs = await fr.load_docs(db, [payload or {}])
    except Exception as e:
        raise _bad_request(e)
    doc = next(iter(docs.values()), None)
    if not doc:
        raise HTTPException(status_code=404, detail="That title is not in the library.")
    added = fr.add_member(franchise, doc)
    franchise["updated_at"] = datetime.utcnow()
    await db.save_franchise(franchise)
    message = f"'{doc.get('title')}' added." if added else f"'{doc.get('title')}' is already in this franchise."
    return {"message": message, **(await _detail(franchise))}


async def remove_franchise_member_api(franchise_id: str, media_type: str, tmdb_id: int) -> dict:
    franchise = await _require_franchise(franchise_id)
    try:
        fr.remove_member(franchise, media_type, tmdb_id)
    except (FranchiseError, TypeError, ValueError) as e:
        raise _bad_request(e)
    franchise["updated_at"] = datetime.utcnow()
    await db.save_franchise(franchise)
    return {"message": "Title removed from the franchise.", **(await _detail(franchise))}


# ----- AniList -----

async def detect_franchises_api(payload: Optional[dict] = None) -> dict:
    payload = payload or {}
    options: Dict[str, Any] = {"refresh_all": bool(payload.get("refresh"))}
    if payload.get("franchise_id"):
        franchise = await _require_franchise(payload["franchise_id"])
        options = {"refresh_ids": [int(i) for i in fr.stored_list(franchise.get("anilist_ids")) if str(i).isdigit()]}
    started = fr.start_detection(db, **options)
    return {
        "started": started,
        "message": "Reading AniList relations." if started else "A detection is already running.",
        "detection": fr.detect_state,
    }


async def detect_status_api() -> dict:
    return {"detection": fr.detect_state}


# ----- Playlist -----

def _attribute(value: Any) -> str:
    return str(value if value is not None else "").replace('"', "'")


def _viewer_may_play(viewer: Optional[dict], doc: dict) -> bool:
    """A token only gets links for titles its add-on would show; an admin session gets all."""
    if viewer is None:
        return True
    return _token_can_view(doc.get("visibility") or "public", doc.get("allowed_tokens") or [], viewer)


def _stream_for(streams: List[dict], quality: Optional[str]) -> tuple:
    """(file, matched): the file with the wanted quality label, else the usual first file."""
    wanted = str(quality or "").strip().lower()
    if wanted:
        for stream in streams:
            if str(stream.get("quality") or "").strip().lower() == wanted:
                return stream, True
    picked = pick_streams(streams)
    return (picked[0] if picked else None), not wanted


async def export_franchise_m3u_api(
    franchise_id: str,
    order: Optional[str] = None,
    quality: Optional[str] = None,
    token: Optional[str] = None,
    viewer: Optional[dict] = None,
) -> Response:
    """One continuous playlist of a franchise, in the chosen order.

    viewer is the verified token record when the request came with a token, None for
    a signed-in admin.
    """
    franchise = await _require_franchise(franchise_id)
    if viewer is not None and (viewer.get("subscription_expired") or viewer.get("limit_exceeded")):
        raise HTTPException(status_code=403, detail="This access token cannot stream right now.")

    docs = await fr.load_docs(db, fr.franchise_refs(franchise))
    try:
        resolved = fr.resolve_order(franchise, order, docs)
    except FranchiseError as e:
        raise _bad_request(e)

    token, base_url = await playlist_context(token)
    items = [item for item in resolved["items"] if _viewer_may_play(viewer, item["doc"])]
    hidden = len(resolved["items"]) - len(items)
    if not items:
        raise HTTPException(status_code=404, detail="Nothing in this franchise can be played.")

    name = franchise.get("name") or "Franchise"
    label = fr.ORDER_LABELS[resolved["used"]]
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#PLAYLIST:{name} - {label} order"]
    if resolved["notice"]:
        lines.append(f"# {resolved['notice']}")
    if viewer is None:
        # Details name titles; a token gets only what it may see
        for problem in resolved["problems"]:
            lines.append(f"# Left out: {problem['detail']}")
        for title in resolved["unplaced"]:
            lines.append(f"# Not in this saved order: {title['title']}")
    if hidden:
        lines.append(f"# Left out: {hidden} item{'' if hidden == 1 else 's'} this access token may not see.")

    group = _attribute(name)
    width = max(3, len(str(len(items))))
    fallbacks = 0
    written = 0
    for position, item in enumerate(items, start=1):
        doc, record = item["doc"], item["record"]
        stream, matched = _stream_for(fr.live_streams(record), quality)
        if stream is None:
            continue
        if not matched:
            fallbacks += 1
        quality_str = stream.get("quality", "HD")
        name_extra = f" [{quality_str}]" if quality_str else ""
        show_title = doc.get("title") or "Untitled"
        poster_url = playlist_poster(doc)
        number = f"{position:0{width}d}"

        if item["media_type"] == "tv":
            s_num, ep_num = item["season"], item["episode"]
            try:
                season_tag = f"{int(s_num):02d}"
            except (TypeError, ValueError):
                season_tag = str(s_num)
            ep_tag_str = episode_tag(ep_num)
            ep_title = record.get("title") or f"Episode {ep_tag_str}"
            sub_entries = await playlist_subtitles(doc.get("imdb_id") or "", "tv", s_num, ep_num, token, base_url)
            attributes = (
                f'tvg-id="{item["tmdb_id"]}" tvg-name="{_attribute(show_title)} S{season_tag}E{ep_tag_str}" tvg-season="{s_num}" '
                f'tvg-episode="{ep_num}" tvg-logo="{_attribute(poster_url)}" group-title="{group}"'
            )

            def describe(part, attributes=attributes, text=f"{show_title} - S{season_tag}E{ep_tag_str} - {ep_title}", name_extra=name_extra, number=number):
                return attributes, f"{name} - {number} - {text}{part}{name_extra}"
        else:
            sub_entries = await playlist_subtitles(doc.get("imdb_id") or "", "movie", None, None, token, base_url)

            def describe(part, show_title=show_title, poster_url=poster_url, tmdb_id=item["tmdb_id"], name_extra=name_extra, number=number):
                return (
                    f'tvg-id="{tmdb_id}" tvg-name="{_attribute(show_title)}{part}" tvg-logo="{_attribute(poster_url)}" group-title="{group}"',
                    f"{name} - {number} - {show_title}{part}{name_extra}",
                )

        lines.extend(await playlist_stream_lines(stream, token, base_url, sub_entries, describe))
        written += 1

    if quality and fallbacks:
        lines.insert(3, (
            f"# 1 item has no {quality} file; its default file is used." if fallbacks == 1
            else f"# {fallbacks} items have no {quality} file; their default files are used."
        ))

    safe_name = re.sub(r'[\\/*?:"<>|]', "_", name)
    filename_out = f"{safe_name} - {label} order" + (f" [{quality}]" if quality else "") + ".m3u8"
    response = playlist_response(lines, filename_out)
    response.headers["X-Franchise-Order"] = resolved["used"]
    response.headers["X-Franchise-Approximate"] = "1" if resolved["approximate"] else "0"
    response.headers["X-Franchise-Items"] = str(written)
    return response
