import asyncio
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote, unquote

import PTN
from fastapi import APIRouter, Depends, HTTPException, Request

from Backend import __version__, db
from Backend.config import Telegram
from Backend.helper.database import META_PROJECTION
from Backend.helper.auto_catalog import catalog_sort_key
from Backend.helper.bounded import BoundedDict
from Backend.helper.analytics import client_ip_from, record_client
from Backend.helper.edl import prepare
from Backend.helper.personal import addon_token, addon_url, resolve_token
from Backend.helper.encrypt import encode_string
from Backend.helper.fanart import fanart_artwork
from Backend.helper.metadata.providers.cinemeta import get_detail, get_season
from Backend.helper.metadata.page_numbers import library_number, not_on_page
from Backend.helper.metadata import resolve_cover_url, COMBINED_SEASON, COMBINED_EPISODE_BASE, tmdb_api_key, get_tmdb_client, format_tmdb_image
from Backend.helper.split_files import parse_combined_episodes, combined_name_key
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.stream_formatter import format_stream
from Backend.helper.subtitles import get_subtitles_for, stremio_subtitle_entries
from Backend.logger import LOGGER

router = APIRouter(prefix="/stremio", tags=["Stremio Addon"])

# Addon configuration
ADDON_NAME = "Telegram"
ADDON_VERSION = __version__
PAGE_SIZE = 15

async def _external_meta_for_id(id: str, parsed: dict, media_type: str) -> Optional[dict]:
    """Resolve basic metadata from TMDB or Cinemeta when an item is not in the database.
    This prevents Stremio/Nuvio from crashing with 'Could not load details' on un-cached items."""
    try:
        tmdb_id = parsed.get("tmdb_id")
        if tmdb_id is not None and tmdb_api_key():
            client = get_tmdb_client()
            is_movie = media_type == "movie" or parsed.get("tmdb_media_type") == "movie"
            target = client.movie(tmdb_id) if is_movie else client.tv(tmdb_id)
            item = await target.details(append_to_response="images,credits,external_ids")
            if not item:
                return None

            name = getattr(item, "title", None) if is_movie else getattr(item, "name", None)
            name = name or getattr(item, "original_title", None) or getattr(item, "original_name", None) or ""

            rel_date = getattr(item, "release_date", None) if is_movie else getattr(item, "first_air_date", None)
            year_str = str(rel_date.year) if (rel_date and getattr(rel_date, "year", None)) else ""

            ext_ids = getattr(item, "external_ids", None)
            external_imdb = getattr(ext_ids, "imdb_id", None) if ext_ids else None

            images = getattr(item, "images", None)
            logo_url = ""
            if images and getattr(images, "logos", None):
                for l in images.logos:
                    if getattr(l, "iso_639_1", None) == "en" and getattr(l, "file_path", None):
                        logo_url = format_tmdb_image(l.file_path, "w300")
                        break
                if not logo_url and images.logos and getattr(images.logos[0], "file_path", None):
                    logo_url = format_tmdb_image(images.logos[0].file_path, "w300")

            genres = [getattr(g, "name", "") for g in (getattr(item, "genres", None) or []) if getattr(g, "name", None)]
            runtime = getattr(item, "runtime", "") if is_movie else ""
            if not runtime and not is_movie:
                r_list = getattr(item, "episode_run_time", None) or []
                runtime = str(r_list[0]) if r_list else ""

            credits_data = getattr(item, "credits", None)
            cast_list = []
            if credits_data and getattr(credits_data, "cast", None):
                cast_list = [getattr(c, "name", "") for c in credits_data.cast[:10] if getattr(c, "name", None)]

            meta_id = id
            videos = []
            if not is_movie:
                seasons = getattr(item, "seasons", None) or []
                last = getattr(item, "last_episode_to_air", None)
                last_aired = (
                    (getattr(last, "season_number", 0) or 0, getattr(last, "episode_number", 0) or 0)
                    if last else None
                )
                for s in seasons:
                    s_num = getattr(s, "season_number", 0)
                    if s_num == 0:
                        continue
                    air = getattr(s, "air_date", None)
                    released = f"{str(air)[:10]}T00:00:00.000Z" if air else None
                    ep_count = getattr(s, "episode_count", 0) or 0
                    for ep in range(1, ep_count + 1):
                        if last_aired and (s_num, ep) > last_aired:
                            break
                        video = {
                            "id": f"{meta_id}:{s_num}:{ep}",
                            "title": f"Episode {ep}",
                            "season": s_num,
                            "episode": ep,
                        }
                        if released:
                            video["released"] = released
                        videos.append(video)

            return {
                "id": meta_id,
                "type": "movie" if is_movie else "series",
                "name": name,
                "description": getattr(item, "overview", "") or "",
                "year": year_str,
                "releaseInfo": year_str,
                "poster": format_tmdb_image(getattr(item, "poster_path", None), "w500"),
                "background": format_tmdb_image(getattr(item, "backdrop_path", None), "original"),
                "logo": logo_url,
                "genres": genres,
                "imdbRating": str(round(getattr(item, "vote_average", 0), 1)) if getattr(item, "vote_average", None) else "",
                "imdb_id": external_imdb or "",
                "moviedb_id": tmdb_id,
                "cast": cast_list,
                "runtime": str(runtime) if runtime else "",
                "videos": videos,
            }

        imdb_id = parsed.get("imdb_id")
        if imdb_id and imdb_id.startswith("tt"):
            external = await get_detail(imdb_id, "movie" if media_type == "movie" else "series")
            if external and external.get("title"):
                release = external.get("releaseDetailed") or {}
                year = release.get("year") or ""
                return {
                    "id": imdb_id,
                    "type": "movie" if media_type == "movie" else "series",
                    "name": external.get("title") or "",
                    "description": external.get("plot") or "",
                    "year": str(year) if year else "",
                    "releaseInfo": str(year) if year else "",
                    "poster": external.get("poster") or "",
                    "background": external.get("background") or "",
                    "logo": external.get("logo") or "",
                    "genres": external.get("genre") or [],
                    "imdbRating": str((external.get("rating") or {}).get("star") or ""),
                    "imdb_id": imdb_id,
                    "moviedb_id": external.get("moviedb_id") or "",
                    "cast": external.get("cast") or [],
                    "runtime": external.get("runtime") or "",
                    "videos": external.get("videos") or [],
                }
    except Exception as exc:
        LOGGER.warning(f"[EXTERNAL META] Failed to resolve fallback meta for {id}: {exc}")
    return None

_EXTERNAL_META_CACHE = BoundedDict(500)
_EXTERNAL_META_TTL = 6 * 3600


async def _cached_external_meta(id: str, parsed: dict, media_type: str) -> Optional[dict]:
    key = (id, media_type)
    hit = _EXTERNAL_META_CACHE.get(key)
    if hit and time.time() - hit[0] < _EXTERNAL_META_TTL:
        return hit[1]
    meta = await _external_meta_for_id(id, parsed, media_type)
    if meta:
        _EXTERNAL_META_CACHE[key] = (time.time(), meta)
    return meta


# The owner is the only viewer: every title in the library is theirs to watch,
# whatever visibility it was given when shared installs existed. "Owner only"
# is still honoured, because a title hidden from the add-on is hidden from the
# catalogs and the meta and stream answers too - it stays reachable in the
# panel, the playlists and the WebDAV share.
def _visible(doc: dict) -> bool:
    return (doc.get("visibility") or "public") != "owner"


def _visibility_query() -> dict:
    """Mongo filter for listing queries: the owner-only titles stay out."""
    return {"visibility": {"$ne": "owner"}}


# Hide titles locked to a single catalog from default listings / search
def _not_exclusive_clause(allow_searchable: bool = False) -> dict:
    ors = [{"exclusive_catalog_id": {"$exists": False}}, {"exclusive_catalog_id": None}]
    if allow_searchable:
        ors.append({"exclusive_searchable": True})
    return {"$or": ors}


# Combine non-empty Mongo filters under a single $and
def _merge_filters(*filters) -> dict:
    parts = [f for f in filters if f]
    if not parts:
        return {}
    return parts[0] if len(parts) == 1 else {"$and": parts}


def _parse_stremio_id(id: str):
    parts = id.split(":")
    prefix = parts[0].lower() if parts else ""
    is_kitsu = prefix == "kitsu"
    is_tmdb = prefix == "tmdb"
    imdb_id = None
    kitsu_id = None
    tmdb_id = None
    tmdb_media_type = None
    season_num = None
    episode_num = None
    absolute_episode = None

    if is_kitsu:
        try:
            kitsu_id = int(parts[1]) if len(parts) > 1 else None
        except (TypeError, ValueError):
            kitsu_id = None
        if len(parts) == 3:
            try:
                absolute_episode = int(parts[2])
            except (TypeError, ValueError):
                absolute_episode = None
            episode_num = absolute_episode
        elif len(parts) >= 4:
            try:
                season_num = int(parts[2]) if parts[2] not in ("", "null", "None") else None
            except (TypeError, ValueError):
                season_num = None
            try:
                episode_num = int(parts[3]) if parts[3] not in ("", "null", "None") else None
            except (TypeError, ValueError):
                episode_num = None
            if season_num is None and episode_num is not None:
                absolute_episode = episode_num
    elif is_tmdb:
        # Supports tmdb:movie:<id>, tmdb:tv:<id>, tmdb:<id>, and tmdb:<id>:<season>:<ep>
        id_index = 1
        if len(parts) > 2 and parts[1].lower() in ("movie", "tv", "series"):
            tmdb_media_type = "movie" if parts[1].lower() == "movie" else "tv"
            id_index = 2
        try:
            tmdb_id = int(parts[id_index]) if len(parts) > id_index else None
        except (TypeError, ValueError):
            tmdb_id = None
        trailing = parts[id_index + 1:]
        if len(trailing) >= 2:
            try:
                season_num = int(trailing[0]) if trailing[0] not in ("", "null", "None") else None
            except (TypeError, ValueError):
                season_num = None
            try:
                episode_num = int(trailing[1]) if trailing[1] not in ("", "null", "None") else None
            except (TypeError, ValueError):
                episode_num = None
        elif len(trailing) == 1:
            try:
                episode_num = int(trailing[0])
            except (TypeError, ValueError):
                episode_num = None
    else:
        imdb_id = parts[0] if parts else id
        try:
            season_num = int(parts[1]) if len(parts) > 1 and parts[1] not in ("", "null", "None") else None
        except (TypeError, ValueError):
            season_num = None
        try:
            episode_num = int(parts[2]) if len(parts) > 2 and parts[2] not in ("", "null", "None") else None
        except (TypeError, ValueError):
            episode_num = None

    return {
        "imdb_id": imdb_id,
        "kitsu_id": kitsu_id,
        "tmdb_id": tmdb_id,
        "tmdb_media_type": tmdb_media_type,
        "season_num": season_num,
        "episode_num": episode_num,
        "absolute_episode": absolute_episode,
        "is_kitsu": is_kitsu,
        "is_tmdb": is_tmdb,
    }


async def _title_allowed(imdb_id: str = None, kitsu_id: int = None, tmdb_id: int = None, media_type: str = None) -> bool:
    doc = await db.get_media_details(
        imdb_id=imdb_id, kitsu_id=kitsu_id, tmdb_id=tmdb_id, media_type=media_type,
        projection={"visibility": 1},
    )
    return _visible(doc) if doc else True


# Available catalog genres
GENRES = [
    "Action", "Adventure", "Animation", "Biography", "Comedy",
    "Crime", "Documentary", "Drama", "Family", "Fantasy",
    "History", "Horror", "Music", "Mystery", "Romance",
    "Sci-Fi", "Sport", "Thriller", "War", "Western"
]


# Turn a stored image reference into an absolute URL for Stremio clients.
# Rebinds gradient covers and app-served /thumb paths to the current hosts.
def _abs_media_url(value: str) -> str:
    value = resolve_cover_url(value)
    idx = value.find("/thumb/")
    return f"{SettingsManager.current().base_url}{value[idx:]}?k={addon_token()}" if idx != -1 else value


BETTERPOSTER_DEFAULT = "https://btttr.cc/poster/imdb/poster-default/{imdb_id}.jpg"
RPDB_FREE = "https://api.ratingposterdb.com/t0-free-rpdb/imdb/poster-default/{imdb_id}.jpg"


def _poster_url(imdb_id: str, fallback: str, media_type: str = "movie") -> str:
    settings = SettingsManager.current()
    if imdb_id:
        if settings.spatial_poster_enabled and settings.spatial_poster:
            return settings.spatial_poster.replace("{type}", media_type).replace("{imdb_id}", str(imdb_id))
        if settings.better_poster_enabled:
            template = settings.better_poster or BETTERPOSTER_DEFAULT
            return template.replace("{imdb_id}", str(imdb_id))
        if settings.rpdb_enabled:
            key = settings.rpdb_api_key
            template = (
                f"https://api.ratingposterdb.com/{key}/imdb/poster-default/{{imdb_id}}.jpg"
                if key else RPDB_FREE
            )
            return template.replace("{imdb_id}", str(imdb_id))
    return _abs_media_url(fallback)


async def _apply_fanart(meta: dict, item: dict) -> None:
    if not SettingsManager.current().fanart_enabled:
        return
    try:
        art = await fanart_artwork(item.get("imdb_id"), item.get("tmdb_id"), item.get("media_type"))
    except Exception as e:
        LOGGER.warning(f"[FANART] artwork lookup failed for {item.get('imdb_id')}: {e}")
        return
    if art.get("poster"):
        meta["poster"] = art["poster"]
    if art.get("logo"):
        meta["logo"] = art["logo"]
    if art.get("background"):
        meta["background"] = art["background"]


def _year_label(item: dict) -> str:
    """Single year or range for Stremio releaseInfo (e.g. 1999-2024)."""
    start = item.get("release_year")
    end = item.get("release_year_end")
    if not start:
        return ""
    try:
        start_i = int(start)
    except (TypeError, ValueError):
        return str(start)
    if end:
        try:
            end_i = int(end)
            if end_i > start_i:
                return f"{start_i}-{end_i}"
        except (TypeError, ValueError):
            pass
    return str(start_i)


# Map an internal media item into a Stremio meta object
def _display_title(item: dict) -> str:
    """Prefer English title when available, else canonical title."""
    eng = (item.get("title_english") or "").strip()
    title = (item.get("title") or "").strip()
    if eng and eng.lower() != title.lower():
        return eng
    return eng or title or "Unknown"


def _safe_moviedb_id(item: dict):
    """Never emit null/None for moviedb_id (breaks some Stremio clients)."""
    v = item.get("tmdb_id")
    if v is None or str(v).strip().lower() in ("", "null", "none"):
        return ""
    try:
        return int(v)
    except (TypeError, ValueError):
        return str(v)


def convert_to_stremio_meta(item: dict) -> dict:
    media_type = "series" if item.get("media_type") == "tv" else "movie"
    imdb = item.get("imdb_id") or ""
    meta = {
        "id": imdb,
        "type": media_type,
        "name": _display_title(item),
        "poster": _poster_url(imdb, item.get("poster"), media_type),
        "logo": item.get("logo") or "",
        "year": _year_label(item) or item.get("release_year") or "",
        "releaseInfo": _year_label(item) or "",
        "imdb_id": imdb,
        "moviedb_id": _safe_moviedb_id(item),
        "background": _abs_media_url(item.get("backdrop")),
        "genres": item.get("genres") or [],
        "imdbRating": str(item.get("rating") or "") if item.get("rating") not in (None, "") else "",
        "description": item.get("description") or "",
        "cast": item.get("cast") or [],
        "runtime": item.get("runtime") or "",
    }
    return meta


NO_EPISODE_IMAGE = "https://raw.githubusercontent.com/weebzone/Colab-Tools/refs/heads/main/no_episode_backdrop.png"
_AIR_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


# The stored air date of an episode, or None when there is none.
# An invented date reads as a real one: Nuvio shows it on the episode and, when it is
# recent, marks the next episode as newly released on every visit.
def episode_air_date(episode: dict) -> Optional[str]:
    value = str(episode.get("released") or episode.get("episode_released") or "").strip()
    found = _AIR_DATE.match(value)
    if not found:
        return None
    try:
        datetime.strptime(found.group(0), "%Y-%m-%d")
    except ValueError:
        return None
    return value


# Format a movie release date as an ISO string, or None
def format_released_date(media):
    year = media.get("release_year")
    if year:
        try:
            y = int(str(year)[:4])
            return datetime(y, 1, 1).isoformat() + "Z"
        except Exception:
            return None
    return None


# Build a Stremio stream display name/title from a filename
def format_stream_details(filename: str, quality: str, size: str, is_split: bool = False) -> tuple[str, str]:
    size_emoji = "📦" if is_split else "💾"
    try:
        parsed = PTN.parse(filename)
    except Exception as e:
        # The file still plays; only the label is plainer
        LOGGER.debug(f"[STREAM LABEL] {filename!r} not parsed: {e}")
        return (f"Telegram {quality}", f"📁 {filename}\n{size_emoji} {size}")

    codec_parts = []
    if parsed.get("codec"):
        codec_parts.append(f"🎥 {parsed.get('codec')}")
    if parsed.get("bitDepth"):
        codec_parts.append(f"🌈 {parsed.get('bitDepth')}bit")
    if parsed.get("audio"):
        codec_parts.append(f"🔊 {parsed.get('audio')}")
    if parsed.get("encoder"):
        codec_parts.append(f"👤 {parsed.get('encoder')}")

    codec_info = " ".join(codec_parts) if codec_parts else ""

    resolution = parsed.get("resolution", quality)
    quality_type = parsed.get("quality", "")
    stream_name = f"Telegram {resolution} {quality_type}".strip()

    stream_title_parts = [
        f"📁 {filename}",
        f"{size_emoji} {size}",
    ]
    if codec_info:
        stream_title_parts.append(codec_info)

    stream_title = "\n".join(stream_title_parts)
    return (stream_name, stream_title)


def parse_size_to_bytes(size_str: str) -> int:
    if not size_str:
        return 0
    match = re.match(r"([\d.]+)\s*([A-Za-z]+)", size_str.strip())
    if not match:
        return 0
    value, unit = float(match.group(1)), match.group(2).upper()
    multipliers = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
    return int(value * multipliers.get(unit, 1))


def get_resolution_priority(stream_name: str) -> int:
    lowered = stream_name.lower()
    # A height number beats the words: "480p HDRip" is 480p, not "hd".
    # Other heights ("576p", "540p", "480i", "1440p") go to the nearest tier.
    height_m = re.search(r"(?<!\d)(?:(2160|1080|720|480|360)p|(\d{3,4})[pi](?:\d{2,3})?(?![a-z0-9]))", lowered)
    if height_m:
        height = int(height_m.group(1) or height_m.group(2))
        if height >= 2000:
            return 2160
        if height >= 1000:
            return 1080
        if height >= 650:
            return 720
        if height >= 400:
            return 480
        return 360
    for word, value in (("4k", 2160), ("uhd", 2160), ("fhd", 1080), ("hd", 720), ("sd", 480)):
        if word in lowered:
            return value
    return 1



# Canonical quality label used by per-token quality filtering
def stream_res_label(stream_name: str) -> str:
    return {2160: "4K", 1080: "1080p", 720: "720p", 480: "480p", 360: "360p"}.get(
        get_resolution_priority(stream_name), "other"
    )


# Names of the two built-in catalogs: (newest first, best rated first).
# Nuvio and Stremio title a home row "<catalog name> - Movie" without the addon's name,
# so the name says whose library it is ("Popular - Movie" is also Cinemeta's). With a
# name of the admin's own (Settings > Catalog Name) the first catalog is that name alone.
def library_catalog_names() -> tuple[str, str]:
    own = SettingsManager.current().catalog_name
    if own:
        return own, f"{own} Popular"
    return f"{ADDON_NAME} Recently Added", f"{ADDON_NAME} Popular"


# ---------------------------------------------------------------------------
@router.get("/{token}/manifest.json")
async def get_manifest(token: str, token_data: dict = Depends(resolve_token)):
    if SettingsManager.current().hide_catalog:
        resources = ["stream", "subtitles"]
        catalogs = []
    else:
        resources = ["catalog", "meta", "stream", "subtitles"]
        latest_name, top_name = library_catalog_names()
        catalogs = [
            {
                "type": "movie",
                "id": "latest_movies",
                "name": latest_name,
                "extra": [
                    {"name": "genre", "isRequired": False, "options": GENRES},
                    {"name": "skip"}
                ],
                "extraSupported": ["genre", "skip"]
            },
            {
                "type": "movie",
                "id": "top_movies",
                "name": top_name,
                "extra": [
                    {"name": "genre", "isRequired": False, "options": GENRES},
                    {"name": "skip"},
                    {"name": "search", "isRequired": False}
                ],
                "extraSupported": ["genre", "skip", "search"]
            },
            {
                "type": "series",
                "id": "latest_series",
                "name": latest_name,
                "extra": [
                    {"name": "genre", "isRequired": False, "options": GENRES},
                    {"name": "skip"}
                ],
                "extraSupported": ["genre", "skip"]
            },
            {
                "type": "series",
                "id": "top_series",
                "name": top_name,
                "extra": [
                    {"name": "genre", "isRequired": False, "options": GENRES},
                    {"name": "skip"},
                    {"name": "search", "isRequired": False}
                ],
                "extraSupported": ["genre", "skip", "search"]
            }
        ]



    addon_name = ADDON_NAME
    addon_desc = "Streams movies and series from your Telegram."
    addon_version = ADDON_VERSION

    return {
        "id": "telegram.media",
        "version": addon_version,
        "name": addon_name,
        "logo": "https://i.postimg.cc/XqWnmDXr/Picsart-25-10-09-08-09-45-867.png",
        "description": addon_desc,
        "types": ["movie", "series", "anime", "other"],
        "resources": resources,
        "catalogs": catalogs,
        "idPrefixes": ["tt", "tg", "kitsu", "tmdb"],
        "behaviorHints": {
            "configurable": True,
            "configurationRequired": False
        },
        "config": [
            {
                "key": "manifest_url",
                "title": "Your Addon URL (copy to reinstall)",
                "type": "text",
                "default": addon_url(SettingsManager.current().base_url)
            }
        ]
    }


async def build_nuvio_collection_data(token: str, collection_type: str = "full", token_data: Optional[dict] = None) -> list:
    addon_id = "telegram.media"

    # Map catalog names to catalog IDs for this token, separated by media type
    catalog_movies_map = {}
    catalog_series_map = {}
    auto_key_movies_map = {}
    auto_key_series_map = {}


    # Helper to get catalog ID for movies and series only if they actually have content
    def get_cat_id(name_query: str, auto_key: str = "", media_type: str = "movie", fallback: Optional[str] = None, strict: bool = True):
        cmap = catalog_movies_map if media_type == "movie" else catalog_series_map
        amap = auto_key_movies_map if media_type == "movie" else auto_key_series_map
        if auto_key and auto_key.lower() in amap:
            return amap[auto_key.lower()]
        for name, cid in cmap.items():
            if name_query.lower() in name:
                return cid
        return None if strict else fallback

    hotstar_movie = get_cat_id("hotstar", "auto_hotstar", "movie", strict=True)
    hotstar_series = get_cat_id("hotstar", "auto_hotstar", "series", strict=True)
    netflix_movie = get_cat_id("netflix", "auto_netflix", "movie", strict=True)
    netflix_series = get_cat_id("netflix", "auto_netflix", "series", strict=True)
    prime_movie = get_cat_id("prime", "auto_prime_video", "movie", strict=True)
    prime_series = get_cat_id("prime", "auto_prime_video", "series", strict=True)
    apple_movie = get_cat_id("apple", "auto_apple_tv", "movie", strict=True)
    apple_series = get_cat_id("apple", "auto_apple_tv", "series", strict=True)
    hbo_movie = get_cat_id("hbo", "auto_hbo", "movie", strict=True)
    hbo_series = get_cat_id("hbo", "auto_hbo", "series", strict=True)
    hulu_movie = get_cat_id("hulu", "auto_hulu", "movie", strict=True)
    hulu_series = get_cat_id("hulu", "auto_hulu", "series", strict=True)
    sony_movie = get_cat_id("sony", "auto_sonyliv", "movie", strict=True)
    sony_series = get_cat_id("sony", "auto_sonyliv", "series", strict=True)
    zee5_movie = get_cat_id("zee", "auto_zee5", "movie", strict=True)
    zee5_series = get_cat_id("zee", "auto_zee5", "series", strict=True)
    crunchyroll_movie = get_cat_id("crunchyroll", "auto_crunchyroll", "movie", strict=True)
    crunchyroll_series = get_cat_id("crunchyroll", "auto_crunchyroll", "series", strict=True)
    bollywood_movie = get_cat_id("bollywood", "auto_bollywood", "movie", strict=True)
    bollywood_series = get_cat_id("bollywood", "auto_bollywood", "series", strict=True)
    south_indian_movie = get_cat_id("south indian", "auto_south_indian", "movie", strict=True)
    south_indian_series = get_cat_id("south indian", "auto_south_indian", "series", strict=True)
    kdrama_movie = get_cat_id("korean", "auto_korean", "movie", strict=True)
    kdrama_series = get_cat_id("k-drama", "auto_kdrama", "series", strict=True) or get_cat_id("korean", "auto_korean", "series", strict=True)
    anime_movie = get_cat_id("anime", "auto_anime", "movie", strict=True)
    anime_series = get_cat_id("anime", "auto_anime", "series", strict=True)
    latest_releases_movie = get_cat_id("latest releases", "auto_latest_releases", "movie", strict=True)
    latest_releases_series = get_cat_id("latest releases", "auto_latest_releases", "series", strict=True)

    K_IMG = "https://raw.githubusercontent.com/Kaoxt/The-Kollection/main/images"
    NUVIO_CDN = "https://cdn.jsdelivr.net/gh/weebzone/Telegram-Stremio@master/assets/nuvio"

    # =========================================================================
    # 01 ✦ DISCOVER COLLECTION (TMDB Global Trends + Local Addon Fallback)
    # =========================================================================
    discover_collection = {
        "id": "collection-discover-main",
        "title": "Discover",
        "folders": [
            {
                "id": "folder-discover-trending",
                "title": "Trending Now",
                "sources": [
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": "trending_movies"},
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": "trending_series"},
                    {"title": "Trending Movies", "sortBy": "popularity.desc", "provider": "tmdb", "mediaType": "MOVIE", "tmdbSourceType": "DISCOVER"},
                    {"title": "Trending TV Series", "sortBy": "popularity.desc", "provider": "tmdb", "mediaType": "TV", "tmdbSourceType": "DISCOVER"}
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{K_IMG}/Discover/Trending/logo.webp",
                "coverImageUrl": f"{K_IMG}/Discover/Trending/cover.webp",
                "heroBackdropUrl": f"{K_IMG}/Discover/Trending/backdrop.webp",
                "catalogSources": [
                    {"type": "movie", "addonId": addon_id, "catalogId": "trending_movies"},
                    {"type": "series", "addonId": addon_id, "catalogId": "trending_series"}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-discover-latest-releases",
                "title": "Latest Releases",
                "sources": [
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": latest_releases_movie},
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": latest_releases_series}
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{K_IMG}/Discover/Premieres/logo.webp",
                "coverImageUrl": f"{K_IMG}/Discover/Premieres/cover.webp",
                "heroBackdropUrl": f"{K_IMG}/Discover/Premieres/backdrop.webp",
                "catalogSources": [
                    {"type": "movie", "addonId": addon_id, "catalogId": latest_releases_movie},
                    {"type": "series", "addonId": addon_id, "catalogId": latest_releases_series}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-discover-popular",
                "title": "Popular Hits",
                "sources": [
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": "top_movies"},
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": "top_series"},
                    {"title": "Popular Movies", "sortBy": "popularity.desc", "provider": "tmdb", "mediaType": "MOVIE", "tmdbSourceType": "DISCOVER"},
                    {"title": "Popular Series", "sortBy": "popularity.desc", "provider": "tmdb", "mediaType": "TV", "tmdbSourceType": "DISCOVER"}
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{K_IMG}/Discover/Popular/logo.webp",
                "coverImageUrl": f"{K_IMG}/Discover/Popular/cover.webp",
                "heroBackdropUrl": f"{K_IMG}/Discover/Popular/backdrop.webp",
                "catalogSources": [
                    {"type": "movie", "addonId": addon_id, "catalogId": "top_movies"},
                    {"type": "series", "addonId": addon_id, "catalogId": "top_series"}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-discover-latest",
                "title": "Recently Added",
                "sources": [
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": "latest_movies"},
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": "latest_series"},
                    {
                        "title": "Latest Released Movies",
                        "sortBy": "primary_release_date.desc",
                        "filters": {
                            "voteCountGte": 15,
                            "releaseDateGte": (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d"),
                            "releaseDateLte": datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        },
                        "provider": "tmdb",
                        "mediaType": "MOVIE",
                        "tmdbSourceType": "DISCOVER"
                    },
                    {
                        "title": "New TV Series Episodes",
                        "sortBy": "first_air_date.desc",
                        "filters": {
                            "voteCountGte": 10,
                            "releaseDateGte": (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d"),
                            "releaseDateLte": datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        },
                        "provider": "tmdb",
                        "mediaType": "TV",
                        "tmdbSourceType": "DISCOVER"
                    }
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{NUVIO_CDN}/RecentlyAdded_logo.webp",
                "coverImageUrl": f"{NUVIO_CDN}/RecentlyAdded_cover.webp",
                "heroBackdropUrl": f"{NUVIO_CDN}/RecentlyAdded_backdrop.webp",
                "catalogSources": [
                    {"type": "movie", "addonId": addon_id, "catalogId": "latest_movies"},
                    {"type": "series", "addonId": addon_id, "catalogId": "latest_series"}
                ],
                "focusGifEnabled": False
            }
        ],
        "pinToTop": True,
        "viewMode": "TABBED_GRID",
        "showAllTab": True,
        "focusGlowEnabled": True
    }

    # =========================================================================
    # 02 ✦ STREAMING PLATFORMS (OTT Hubs)
    # =========================================================================
    ott_collection = {
        "id": "collection-erfs5gwk-community",
        "title": "Streaming Platforms",
        "folders": [
          {
            "id": "folder-WFGY1XPD",
            "title": "Netflix",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": netflix_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": netflix_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/Netflix/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/Netflix.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/Netflix.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": netflix_movie},
              {"type": "series", "addonId": addon_id, "catalogId": netflix_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-AT8KYHZO",
            "title": "Prime Video",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": prime_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": prime_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/Prime/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/PrimeVideo.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/PrimeVideo.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": prime_movie},
              {"type": "series", "addonId": addon_id, "catalogId": prime_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-8ZBZOMW9",
            "title": "JioHotstar",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": hotstar_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": hotstar_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/Disney+/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/JioHotstar.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/JioHotstar.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": hotstar_movie},
              {"type": "series", "addonId": addon_id, "catalogId": hotstar_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-IQTF27K8",
            "title": "Apple TV",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": apple_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": apple_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/Apple%20TV/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/AppleTV.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/AppleTV.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": apple_movie},
              {"type": "series", "addonId": addon_id, "catalogId": apple_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-OA4T8NYO",
            "title": "HBO Max",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": hbo_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": hbo_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/HBO%20Max/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/HBOMax.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/HBOMax.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": hbo_movie},
              {"type": "series", "addonId": addon_id, "catalogId": hbo_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-LN9SPMQN",
            "title": "Hulu",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": hulu_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": hulu_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/Hulu/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/hulu.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/hulu.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": hulu_movie},
              {"type": "series", "addonId": addon_id, "catalogId": hulu_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-ZEE5-OTT",
            "title": "ZEE5",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": zee5_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": zee5_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": "https://cdn.jsdelivr.net/gh/luckynumb3rs/stremio-perfect-setup/collections/streaming/title/zee5.webp",
            "coverImageUrl": f"{NUVIO_CDN}/Zee5.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/Zee5.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": zee5_movie},
              {"type": "series", "addonId": addon_id, "catalogId": zee5_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "folder-SONY-OTT",
            "title": "SonyLIV",
            "sources": [
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": sony_movie},
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": sony_series}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Studios/Sony%20Pictures/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/SonyLiv.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/SonyLiv.webp",
            "catalogSources": [
              {"type": "movie", "addonId": addon_id, "catalogId": sony_movie},
              {"type": "series", "addonId": addon_id, "catalogId": sony_series}
            ],
            "focusGifEnabled": False
          },
          {
            "id": "85a10640-79f2-435f-9d63-348e921e37f4",
            "title": "Crunchyroll",
            "sources": [
              {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": crunchyroll_series},
              {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": crunchyroll_movie}
            ],
            "hideTitle": False,
            "tileShape": "landscape",
            "focusGifUrl": "",
            "titleLogoUrl": f"{K_IMG}/Streaming%20Platforms/Crunchyroll/logo.webp",
            "coverImageUrl": f"{NUVIO_CDN}/Crunchyroll.webp",
            "heroBackdropUrl": f"{NUVIO_CDN}/Crunchyroll.webp",
            "catalogSources": [
              {"type": "series", "addonId": addon_id, "catalogId": crunchyroll_series},
              {"type": "movie", "addonId": addon_id, "catalogId": crunchyroll_movie}
            ],
            "focusGifEnabled": False
          }
        ],
        "pinToTop": True,
        "viewMode": "TABBED_GRID",
        "showAllTab": True,
        "focusGlowEnabled": True
    }

    # Sanitize OTT folders: keep only those with active sources and strip any null catalogIds
    cleaned_ott_folders = []
    for f in ott_collection.get("folders") or []:
        sources = [s for s in f.get("sources") or [] if s.get("catalogId")]
        catalog_sources = [cs for cs in f.get("catalogSources") or [] if cs.get("catalogId")]
        if sources:
            folder_copy = dict(f)
            folder_copy["sources"] = sources
            folder_copy["catalogSources"] = catalog_sources
            cleaned_ott_folders.append(folder_copy)
    ott_collection["folders"] = cleaned_ott_folders

    # =========================================================================
    # 03 ✦ FRANCHISES & UNIVERSES (Curated Sagas - Kaoxt The-Kollection)
    # =========================================================================
    franchise_folders = []

    # =========================================================================
    # 04 ✦ REGIONAL & SPOTLIGHT (Languages + Seasonal)
    # =========================================================================
    spotlight_collection = {
        "id": "collection-spotlight-regional",
        "title": "Regional & Spotlight",
        "folders": [
            {
                "id": "folder-bollywood-hindi",
                "title": "Bollywood 🇮🇳",
                "sources": [
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": bollywood_movie},
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": bollywood_series},
                    {
                        "title": "Top Bollywood Hits",
                        "sortBy": "popularity.desc",
                        "filters": {"withOriginalLanguage": "hi"},
                        "provider": "tmdb",
                        "mediaType": "MOVIE",
                        "tmdbSourceType": "DISCOVER"
                    }
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{NUVIO_CDN}/Bollywood_logo.webp",
                "coverImageUrl": f"{NUVIO_CDN}/Bollywood_cover.webp",
                "heroBackdropUrl": f"{NUVIO_CDN}/Bollywood_backdrop.webp",
                "catalogSources": [
                    {"type": "movie", "addonId": addon_id, "catalogId": bollywood_movie},
                    {"type": "series", "addonId": addon_id, "catalogId": bollywood_series}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-south-indian",
                "title": "South Indian Cinema",
                "sources": [
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": south_indian_movie},
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": south_indian_series},
                    {
                        "title": "South Indian Blockbusters",
                        "sortBy": "popularity.desc",
                        "filters": {"withOriginalLanguage": "te|ta|ml|kn"},
                        "provider": "tmdb",
                        "mediaType": "MOVIE",
                        "tmdbSourceType": "DISCOVER"
                    }
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{NUVIO_CDN}/SouthIndian_logo.webp",
                "coverImageUrl": f"{NUVIO_CDN}/SouthIndian_cover.webp",
                "heroBackdropUrl": f"{NUVIO_CDN}/SouthIndian_backdrop.webp",
                "catalogSources": [
                    {"type": "movie", "addonId": addon_id, "catalogId": south_indian_movie},
                    {"type": "series", "addonId": addon_id, "catalogId": south_indian_series}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-anime-spotlight",
                "title": "Anime Spotlight 🇯🇵",
                "sources": [
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": anime_series},
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": anime_movie},
                    {
                        "title": "Trending Anime Series",
                        "sortBy": "popularity.desc",
                        "filters": {
                            "withGenres": "16",
                            "voteCountGte": 60,
                            "withoutKeywords": "198385|378816|155477|256466|329280|570|1817|15078|13059|195669|325693|360629|284535|356759|337946",
                            "withOriginalLanguage": "ja"
                        },
                        "provider": "tmdb",
                        "mediaType": "TV",
                        "tmdbSourceType": "DISCOVER"
                    },
                    {
                        "title": "Trending Anime Films",
                        "sortBy": "popularity.desc",
                        "filters": {
                            "withGenres": "16",
                            "voteCountGte": 120,
                            "withoutKeywords": "198385|378816|155477|256466|329280|570|1817|15078|13059|195669|325693|360629|284535|356759|337946",
                            "withOriginalLanguage": "ja"
                        },
                        "provider": "tmdb",
                        "mediaType": "MOVIE",
                        "tmdbSourceType": "DISCOVER"
                    }
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{K_IMG}/Anime/Popular/logo.webp",
                "coverImageUrl": f"{K_IMG}/Anime/Popular/cover.webp",
                "heroBackdropUrl": f"{K_IMG}/Anime/Popular/backdrop.webp",
                "catalogSources": [
                    {"type": "series", "addonId": addon_id, "catalogId": anime_series},
                    {"type": "movie", "addonId": addon_id, "catalogId": anime_movie}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-kdrama-korean",
                "title": "K-Drama & Korean Waves 🇰🇷",
                "sources": [
                    {"type": "series", "addonId": addon_id, "provider": "addon", "catalogId": kdrama_series},
                    {"type": "movie", "addonId": addon_id, "provider": "addon", "catalogId": kdrama_movie},
                    {
                        "title": "Trending K-Dramas",
                        "sortBy": "popularity.desc",
                        "filters": {"withOriginalLanguage": "ko"},
                        "provider": "tmdb",
                        "mediaType": "TV",
                        "tmdbSourceType": "DISCOVER"
                    },
                    {
                        "title": "Top Korean Cinema",
                        "sortBy": "vote_average.desc",
                        "filters": {"withOriginalLanguage": "ko", "voteCountGte": 200},
                        "provider": "tmdb",
                        "mediaType": "MOVIE",
                        "tmdbSourceType": "DISCOVER"
                    }
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{NUVIO_CDN}/KDrama_logo.webp",
                "coverImageUrl": f"{NUVIO_CDN}/KDrama_cover.webp",
                "heroBackdropUrl": f"{NUVIO_CDN}/KDrama_backdrop.webp",
                "catalogSources": [
                    {"type": "series", "addonId": addon_id, "catalogId": kdrama_series},
                    {"type": "movie", "addonId": addon_id, "catalogId": kdrama_movie}
                ],
                "focusGifEnabled": False
            },
            {
                "id": "folder-seasonal-holidays",
                "title": "Seasonal & Holiday Specials 🎃 🎄",
                "sources": [
                    {"title": "Christmas Holiday Collection", "sortBy": "rank", "sortHow": "asc", "provider": "trakt", "mediaType": "MOVIE", "traktListId": 20735298},
                    {"title": "Halloween & Spooky Season", "sortBy": "released", "sortHow": "desc", "provider": "trakt", "mediaType": "MOVIE", "traktListId": 3877179},
                    {"title": "Valentine's Day (Romance & Date Night)", "sortBy": "popularity.desc", "filters": {"withGenres": "10749", "voteCountGte": 150}, "provider": "tmdb", "mediaType": "MOVIE", "tmdbSourceType": "DISCOVER"},
                    {"title": "Summer Blockbusters & Popcorn Hits", "sortBy": "popularity.desc", "filters": {"withGenres": "28|12", "voteCountGte": 300}, "provider": "tmdb", "mediaType": "MOVIE", "tmdbSourceType": "DISCOVER"}
                ],
                "hideTitle": False,
                "tileShape": "landscape",
                "focusGifUrl": "",
                "titleLogoUrl": f"{NUVIO_CDN}/Seasonal_logo.webp",
                "coverImageUrl": f"{NUVIO_CDN}/Seasonal_cover.webp",
                "heroBackdropUrl": f"{NUVIO_CDN}/Seasonal_backdrop.webp",
                "catalogSources": [],
                "focusGifEnabled": False
            }
        ],
        "pinToTop": True,
        "viewMode": "TABBED_GRID",
        "showAllTab": True,
        "focusGlowEnabled": True
    }

    # Nuvio looks every source up in the installed addon's manifest and shows
    # "Addon not found" for one that is not there. Keep only the catalogs this
    # token's manifest lists (a hidden catalog, or one that was never listed, goes).
    listed = None
    try:
        manifest = await get_manifest(token, token_data or {})
        listed = {(c.get("type"), c.get("id")) for c in manifest.get("catalogs") or []}
    except Exception as e:
        LOGGER.warning(f"[NUVIO] could not read the catalog list for the collection: {e}")

    def _in_manifest(source: dict) -> bool:
        return bool(source.get("catalogId")) and (
            listed is None or (source.get("type"), source.get("catalogId")) in listed
        )

    def _sanitize_collection(coll: dict) -> dict:
        cleaned_folders = []
        for f in coll.get("folders") or []:
            sources = [
                s for s in (f.get("sources") or [])
                if s.get("provider") == "addon" and _in_manifest(s)
            ]
            if not sources:
                continue
            folder_copy = dict(f)
            folder_copy["sources"] = sources
            folder_copy["catalogSources"] = [
                cs for cs in (f.get("catalogSources") or [])
                if _in_manifest(cs)
            ]
            cleaned_folders.append(folder_copy)
        coll_copy = dict(coll)
        coll_copy["folders"] = cleaned_folders
        return coll_copy

    by_type = {
        "discover": [discover_collection],
        "ott": [ott_collection],
        "franchises": [],
        "spotlight": [spotlight_collection],
    }
    collections = by_type.get(collection_type, [discover_collection, ott_collection, spotlight_collection])
    return [c for c in map(_sanitize_collection, collections) if c["folders"]]


# Dynamic Nuvio Collection JSON for this token
@router.get("/{token}/nuvio-collection.json")
async def get_nuvio_collection(token: str, token_data: dict = Depends(resolve_token)):
    return await build_nuvio_collection_data(token, "full", token_data)


@router.get("/{token}/nuvio-discover-collection.json")
async def get_nuvio_discover_collection(token: str, token_data: dict = Depends(resolve_token)):
    return await build_nuvio_collection_data(token, "discover", token_data)


@router.get("/{token}/nuvio-ott-collection.json")
async def get_nuvio_ott_collection(token: str, token_data: dict = Depends(resolve_token)):
    return await build_nuvio_collection_data(token, "ott", token_data)


@router.get("/{token}/nuvio-spotlight-collection.json")
async def get_nuvio_spotlight_collection(token: str, token_data: dict = Depends(resolve_token)):
    return await build_nuvio_collection_data(token, "spotlight", token_data)


# Catalog listing (latest/popular/custom, with genre/search/skip)
@router.get("/{token}/catalog/{media_type}/{id}/{extra:path}.json")
@router.get("/{token}/catalog/{media_type}/{id}.json")
async def get_catalog(token: str, media_type: str, id: str, extra: Optional[str] = None, token_data: dict = Depends(resolve_token)):
    if SettingsManager.current().hide_catalog:
        raise HTTPException(status_code=404, detail="Catalog disabled")

    if media_type not in ["movie", "series"]:
        raise HTTPException(status_code=404, detail="Invalid catalog type")

    if {id, f"{id}::{media_type}"} & set(await db.get_hidden_catalogs()):
        return {"metas": []}

    genre_filter = None
    search_query = None
    stremio_skip = 0

    if extra:
        params = extra.replace("&", "/").split("/")
        for param in params:
            if param.startswith("genre="):
                genre_filter = unquote(param.removeprefix("genre="))
            elif param.startswith("search="):
                search_query = unquote(param.removeprefix("search="))
            elif param.startswith("skip="):
                try:
                    stremio_skip = int(param.removeprefix("skip="))
                except ValueError:
                    stremio_skip = 0

    page = (stremio_skip // PAGE_SIZE) + 1

    try:
        if search_query:
            search_results = await db.search_documents(
                query=search_query, page=page, page_size=PAGE_SIZE,
                extra_filter=_merge_filters(_visibility_query(), _not_exclusive_clause(allow_searchable=True)),
                media_type="tv" if media_type == "series" else "movie",
            )
            all_items = search_results.get("results", [])
            db_media_type = "tv" if media_type == "series" else "movie"
            items = [item for item in all_items if item.get("media_type") == db_media_type]
        else:
            if "latest" in id:
                sort_params = [("updated_on", "desc")]
            elif "top" in id:
                sort_params = [("rating", "desc")]
            else:
                sort_params = [("updated_on", "desc")]

            vis_filter = _merge_filters(_visibility_query(), _not_exclusive_clause())
            if media_type == "movie":
                data = await db.sort_movies(sort_params, page, PAGE_SIZE, genre_filter=genre_filter, extra_filter=vis_filter, projection=META_PROJECTION)
                items = data.get("movies", [])
            else:
                data = await db.sort_tv_shows(sort_params, page, PAGE_SIZE, genre_filter=genre_filter, extra_filter=vis_filter, projection=META_PROJECTION)
                items = data.get("tv_shows", [])
    except Exception as e:
        # A catalog that cannot be built shows as empty instead of failing the
        # add-on, but the log line is what makes the cause findable.
        LOGGER.error(f"[CATALOG] {media_type}/{id} could not be listed: {e}")
        return {"metas": []}

    metas = [convert_to_stremio_meta(item) for item in items]
    if SettingsManager.current().fanart_enabled:
        await asyncio.gather(*(_apply_fanart(m, it) for m, it in zip(metas, items)))
    return {"metas": metas}


@router.get("/{token}/meta/{media_type}/{id}.json")
async def get_meta(token: str, media_type: str, id: str, token_data: dict = Depends(resolve_token)):
    if SettingsManager.current().hide_catalog:
        raise HTTPException(status_code=404, detail="Catalog disabled")

    parsed = _parse_stremio_id(id)
    imdb_id = parsed["imdb_id"] if not parsed["is_kitsu"] and not parsed["is_tmdb"] else None
    kitsu_id = parsed["kitsu_id"]
    tmdb_id = parsed["tmdb_id"]

    media = await db.get_media_details(
        imdb_id=imdb_id, kitsu_id=kitsu_id, tmdb_id=tmdb_id, media_type=media_type,
        projection={"telegram": 0, "seasons.episodes.telegram": 0},
    )
    if not media:
        fallback_meta = await _cached_external_meta(id, parsed, media_type)
        return {"meta": fallback_meta or {}}

    if not _visible(media):
        return {"meta": {}}

    meta_id = id
    if parsed["is_kitsu"] and kitsu_id is not None:
        meta_id = f"kitsu:{kitsu_id}"
    elif parsed.get("is_tmdb") and tmdb_id is not None:
        meta_id = f"tmdb:{'movie' if (parsed.get('tmdb_media_type') or ('movie' if media_type == 'movie' else 'tv')) == 'movie' else 'tv'}:{tmdb_id}"
    elif media.get("imdb_id"):
        meta_id = media.get("imdb_id")

    meta_obj = {
        "id": meta_id,
        "type": "series" if media.get("media_type") == "tv" else "movie",
        "name": _display_title(media),
        "description": media.get("description") or "",
        "year": _year_label(media) or (str(media.get("release_year")) if media.get("release_year") else ""),
        "imdbRating": str(media.get("rating") or "") if media.get("rating") not in (None, "") else "",
        "genres": media.get("genres") or [],
        "poster": _poster_url(
            media.get("imdb_id") or imdb_id, media.get("poster"),
            "series" if media.get("media_type") == "tv" else "movie",
        ),
        "logo": media.get("logo") or "",
        "background": _abs_media_url(media.get("backdrop")),
        "imdb_id": media.get("imdb_id") or (id if not parsed["is_kitsu"] and not parsed.get("is_tmdb") else ""),
        "releaseInfo": _year_label(media) or "",
        "moviedb_id": _safe_moviedb_id(media),
        "cast": media.get("cast") or [],
        "runtime": media.get("runtime") or "",
    }

    await _apply_fanart(meta_obj, media)

    if media.get("media_type") == "movie":
        released_date = format_released_date(media)
        if released_date:
            meta_obj["released"] = released_date

    if media_type == "series":
        videos = []
        # An episode without a still of its own shows the series' picture
        series_image = meta_obj.get("background") or NO_EPISODE_IMAGE
        seasons = media.get("seasons") or []

        def _snum(s):
            try:
                return int(s.get("season_number"))
            except (TypeError, ValueError):
                return 0

        def _enum(e):
            try:
                return int(e.get("episode_number"))
            except (TypeError, ValueError):
                return 0

        for season in sorted(seasons, key=_snum):
            s_num = _snum(season)
            episodes = season.get("episodes") or []
            for episode in sorted(episodes, key=_enum):
                e_num = _enum(episode)
                if not episodes:
                    continue
                abs_ep = episode.get("absolute_episode")
                if parsed["is_kitsu"] and kitsu_id is not None:
                    if abs_ep is not None:
                        episode_id = f"kitsu:{kitsu_id}:{abs_ep}"
                    else:
                        episode_id = f"kitsu:{kitsu_id}:{s_num}:{e_num}"
                else:
                    episode_id = f"{meta_id}:{s_num}:{e_num}"
                ep_title = (
                    episode.get("title")
                    or episode.get("episode_title")
                    or (f"E{e_num:02d}" if s_num != 0 else f"Combined {e_num}")
                )
                video = {
                    "id": episode_id,
                    "title": ep_title,
                    "season": s_num,
                    "episode": e_num,
                    "overview": (
                        episode.get("overview")
                        or episode.get("episode_overview")
                        or "No description available for this episode yet."
                    ),
                    "thumbnail": _abs_media_url(
                        episode.get("episode_backdrop") or episode.get("thumbnail")
                    ) or series_image,
                    "imdb_id": episode.get("imdb_id") or media.get("imdb_id") or ("" if parsed.get("is_tmdb") or parsed["is_kitsu"] else id),
                }
                air_date = episode_air_date(episode)
                if air_date:
                    video["released"] = air_date
                videos.append(video)
        meta_obj["videos"] = videos
        if not videos:
            LOGGER.warning(f"[META] series {id} has no episode entries in DB")
    return {"meta": meta_obj}


# Nuvio Telegram: the episodes that the page in Nuvio does not list (specials, missing seasons), for Nuvio to add
@router.get("/{token}/unlisted/series/{id}.json")
async def get_unlisted(token: str, id: str, token_data: dict = Depends(resolve_token)):
    if not await db.get_media_details(imdb_id=id):  # get_meta answers with an outside page then
        return {"meta": {}}
    meta = (await get_meta(token, "series", id, token_data))["meta"]
    videos = meta.get("videos") or []
    try:
        numbers = await not_on_page(db, id, {(v["season"], v["episode"]) for v in videos})
    except ConnectionError as e:
        raise HTTPException(503, str(e)) from e
    return {"meta": {**meta, "videos": [v for v in videos if (v["season"], v["episode"]) in numbers]}}


# Nuvio Telegram: the number a file has in the library, for an episode number of the page in Nuvio.
# shortcut: Cinemeta before the Nuvio Catalog in Nuvio's add-on list gives the few numbers that both
# pages use for different episodes ("Bleach" S02E01) the wrong file, ask Nuvio for its order when that happens.
async def _file_number(imdb_id, season, episode) -> tuple:
    if not Telegram.LOGIN_MODE or not str(imdb_id).startswith("tt") or not season or not episode or season == COMBINED_SEASON:
        return imdb_id, season, episode
    try:
        # Not in the library: a number that no episode has
        return await library_number(db, imdb_id, season, episode) or (imdb_id, season, -1)
    except Exception as e:
        LOGGER.warning(f"Could not compare {imdb_id} S{season}E{episode} with the Nuvio Catalog: {e}")
        return imdb_id, season, episode


# Subtitles for a title/episode, sourced from subtitle files in the channels
@router.get("/{token}/subtitles/{media_type}/{id}/{extra:path}.json")
@router.get("/{token}/subtitles/{media_type}/{id}.json")
async def get_subtitles(token: str, media_type: str, id: str, extra: Optional[str] = None, token_data: dict = Depends(resolve_token)):
    try:
        parts = id.split(":")
        imdb_id = parts[0]
        season = int(parts[1]) if len(parts) > 1 else None
        episode = int(parts[2]) if len(parts) > 2 else None
        imdb_id, season, episode = await _file_number(imdb_id, season, episode)
    except (ValueError, IndexError):
        return {"subtitles": []}

    db_media_type = "tv" if media_type == "series" else "movie"
    subs = await get_subtitles_for(imdb_id, db_media_type, season, episode)
    if not subs:
        return {"subtitles": []}
    return {"subtitles": stremio_subtitle_entries(subs, token, SettingsManager.current().base_url)}


# Autoplay of the next episode keeps the same quality and route (Cloudflare/Proxy/Direct)
def _binge_group(quality: str, suffix: str = "") -> str:
    route = suffix.strip("() ").lower()
    return f"telegram-stremio-{quality}" + (f"-{route}" if route else "")


# Hints for the player: the autoplay group, and the file name subtitle addons match on
def _stream_hints(group: str, filename: str = "") -> dict:
    hints = {"bingeGroup": group}
    if filename:
        hints["filename"] = filename
    return hints


# Resolve playable streams for a title (Telegram library or Global Search)
@router.get("/{token}/stream/{media_type}/{id}.json")
async def get_streams(
    token: str,
    media_type: str,
    id: str,
    request: Request,
    token_data: dict = Depends(resolve_token),
    at: int | None = None,  # resume position in ms
):
    # Capture the real app/device from the addon-protocol UA (not the spoofed video UA)
    asyncio.create_task(record_client(
        token,
        token_data.get("name") if token_data else None,
        client_ip_from(request),
        request.headers.get("user-agent", ""),
    ))

    try:
        parsed = _parse_stremio_id(id)
        imdb_id = parsed["imdb_id"]
        kitsu_id = parsed["kitsu_id"]
        season_num = parsed["season_num"]
        episode_num = parsed["episode_num"]
        absolute_episode = parsed["absolute_episode"]
        is_kitsu = parsed["is_kitsu"]
        tmdb_id = parsed.get("tmdb_id")
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Invalid Stremio ID format")

    if is_kitsu and kitsu_id is None:
        raise HTTPException(status_code=400, detail="Invalid Kitsu ID format")

    if not await _title_allowed(
        imdb_id=imdb_id,
        kitsu_id=kitsu_id,
        tmdb_id=tmdb_id,
        media_type=media_type,
    ):
        return {"streams": []}

    file_imdb_id, file_season, file_episode = await _file_number(imdb_id, season_num, episode_num)
    media_details = await db.get_media_details(
        imdb_id=file_imdb_id,
        season_number=file_season,
        episode_number=file_episode,
        kitsu_id=kitsu_id,
        tmdb_id=tmdb_id,
        media_type=media_type,
        absolute_episode=absolute_episode,
    )

    streams = []

    is_combined = season_num == COMBINED_SEASON and episode_num is not None and episode_num >= COMBINED_EPISODE_BASE

    if media_details and "telegram" in media_details:
        fmt_meta = {
            "queryType": media_type, "type": media_type, "isAnime": bool(media_details.get("is_anime")),
            "title": media_details.get("title"), "year": media_details.get("release_year"),
            "season": season_num, "episode": episode_num,
        }
        # Own-bot streaming was a per-user feature; this server uses its own bots
        via = None
        for quality in media_details.get("telegram", []):
            numbers = {p.get("part_number") or 0 for p in quality.get("parts") or []}
            if len(numbers) > 1 and (min(numbers) > 1 or max(numbers) - min(numbers) >= len(numbers)):
                continue  # a part is missing at the start or in the middle
            if quality.get("id") and not quality.get("is_dead"):
                filename = quality.get("name", "")
                quality_str = quality.get("quality", "HD")
                size = quality.get("size", "")
                size_bytes = parse_size_to_bytes(size)

                combined = parse_combined_episodes(filename) if is_combined else None
                episode_start = combined.get("start") or 0 if combined else 0
                name_key = combined_name_key(filename) if combined else ""

                can_join = len(quality.get("parts") or []) > 1 and not str(quality.get("group_key", "")).endswith(".zip")
                # Its own player joins the parts of every file, so the app needs no second link and no word about parts
                in_app = can_join and bool(Telegram.APP_KEY)
                is_split = bool(quality.get("group_key")) and not in_app

                stream_name, stream_title = format_stream_details(filename, quality_str, size, is_split=is_split)

                sort_name = stream_name
                original_url = f"{SettingsManager.current().base_url}/{'edl' if in_app else 'dl'}/{token}/{quality.get('id')}/video.mkv"

                # The loop variables are bound explicitly: without it every
                # closure would read the last file of the loop (ruff B023).
                def add(suffix, url, proxied=False, *, stream_name=stream_name, stream_title=stream_title,
                        filename=filename, size_bytes=size_bytes, combined=combined,
                        episode_start=episode_start, name_key=name_key, sort_name=sort_name,
                        is_split=is_split, fmt_meta=fmt_meta, quality_str=quality_str):
                    name, title = stream_name, stream_title
                    custom = format_stream(
                        SettingsManager.current(), filename, size_bytes, addon_name=ADDON_NAME, proxied=proxied,
                        is_split=is_split, meta=fmt_meta, resolution=quality_str,
                    )
                    if custom:
                        name, title = custom
                    if combined:
                        label = "Full" if combined.get("start") is None else f"E{combined['start']:02d}-E{combined['end']:02d}"
                        if label.lower() not in name.lower():
                            name = f"{name} {label}"
                    streams.append({"name": f"{name} {suffix}".strip(), "title": title, "url": url, "size_bytes": size_bytes,
                                    "episode_start": episode_start, "name_key": name_key, "sort_name": sort_name,
                                    "behaviorHints": _stream_hints(_binge_group(quality_str, suffix), filename)})

                add("", original_url)

                if can_join and not in_app:
                    # one seamless timeline over the parts (libmpv players); +1 sorts it first
                    streams.append({"name": f"{stream_name} (Continuous)", "title": stream_title, "url": f"{SettingsManager.current().base_url}/edl/{token}/{quality.get('id')}/video.mkv", "size_bytes": size_bytes + 1, "episode_start": episode_start, "name_key": name_key, "sort_name": sort_name, "behaviorHints": _stream_hints(_binge_group(quality_str, "continuous"), filename)})
    if not streams:
        return {"streams": []}

    ascending = False
    if is_combined:
        streams.sort(key=lambda s: s.get("episode_start", 0))
        streams.sort(key=lambda s: s.get("name_key", ""))
        streams.sort(key=lambda s: get_resolution_priority(s.get("sort_name", s.get("name", ""))), reverse=not ascending)
    else:
        streams.sort(
            key=lambda s: (get_resolution_priority(s.get("sort_name", s.get("name", ""))), s.get("size_bytes", 0)),
            reverse=not ascending
        )
    name_count: dict = {}
    for s in streams:
        name_count[s["name"]] = name_count.get(s["name"], 0) + 1

    seen: dict = {}
    for s in streams:
        if name_count[s["name"]] > 1 and SettingsManager.current().stream_formatter == "default":
            seen[s["name"]] = seen.get(s["name"], 0) + 1
            s["name"] = f"{s['name']} ({seen[s['name']]})"
    prepare(streams[0]["url"].split("/")[-2], at)
    return {"streams": streams}

