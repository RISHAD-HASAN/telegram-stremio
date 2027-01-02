"""Priority chains for metadata resolution.

Anime  : Kitsu > TVDB > TMDB > Cinemeta
Movies : TMDB > Cinemeta
Series : TVDB > Cinemeta > TMDB
"""
from __future__ import annotations

from typing import Optional

from Backend.helper.metadata.common import split_default_id, title_similarity, CINEMETA_THRESHOLD, _YEAR_TAG_RE
from Backend.helper.metadata.providers import cinemeta, kitsu, tmdb, tvdb
from Backend.helper.name_cleaning import fold_to_ascii
from Backend.logger import LOGGER


# Movies: TMDB > Cinemeta

async def resolve_movie(
    title: str,
    encoded_string,
    year=None,
    quality=None,
    default_id=None,
) -> Optional[dict]:
    imdb_id, tmdb_id, explicit_imdb, force_tmdb = split_default_id(default_id)

    # Explicit TMDB id
    if tmdb_id and force_tmdb:
        movie = await tmdb.details("movie", tmdb_id)
        if movie:
            return tmdb.build_movie_payload(movie, quality, encoded_string)

    # Explicit IMDb id -> Cinemeta
    if imdb_id and explicit_imdb:
        try:
            detail = await cinemeta.cached_detail(imdb_id, "movie")
            if detail:
                return cinemeta.build_movie_payload(detail, imdb_id, title, quality, encoded_string)
        except Exception as e:
            LOGGER.warning(f"Cinemeta explicit movie fetch failed [{imdb_id}]: {e}")

    # 1) TMDB first
    if not tmdb_id:
        hit = await tmdb.safe_search(title, "movie", year)
        if hit:
            tmdb_id = hit.id
    if tmdb_id:
        movie = await tmdb.details("movie", tmdb_id)
        if movie:
            LOGGER.info(f"[MOVIE] TMDB hit for '{title}' (year={year})")
            return tmdb.build_movie_payload(movie, quality, encoded_string)

    # 2) Cinemeta fallback
    LOGGER.info(f"[MOVIE] TMDB miss for '{title}' -> Cinemeta")
    if not imdb_id:
        imdb_id = await cinemeta.safe_search(title, "movie", year)
    if imdb_id:
        try:
            detail = await cinemeta.cached_detail(imdb_id, "movie")
            if detail:
                sim = title_similarity(title, detail.get("title", ""))
                if sim >= CINEMETA_THRESHOLD or explicit_imdb:
                    return cinemeta.build_movie_payload(detail, imdb_id, title, quality, encoded_string)
                LOGGER.info(
                    f"[MOVIE] Cinemeta title mismatch for '{title}': "
                    f"got '{detail.get('title')}' (sim={sim:.2f})"
                )
        except Exception as e:
            LOGGER.warning(f"Cinemeta movie fetch failed [{title}]: {e}")

    LOGGER.info(f"[MOVIE] No metadata for '{title}' (year={year})")
    return None


# Series: TVDB > Cinemeta > TMDB

async def resolve_series(
    title: str,
    season: int,
    episode: int,
    encoded_string,
    year=None,
    quality=None,
    default_id=None,
) -> Optional[dict]:
    imdb_id, tmdb_id, explicit_imdb, force_tmdb = split_default_id(default_id)

    # Explicit overrides skip the chain
    if tmdb_id and force_tmdb:
        tv = await tmdb.details("tv", tmdb_id)
        if tv:
            ep = await tmdb.episode_details(tmdb_id, season, episode)
            return tmdb.build_tv_payload(tv, ep, season, episode, quality, encoded_string)

    if imdb_id and explicit_imdb:
        try:
            detail = await cinemeta.cached_detail(imdb_id, "tvSeries")
            ep = await cinemeta.cached_season(imdb_id, season, episode)
            if detail:
                return cinemeta.build_tv_payload(
                    detail, ep or {}, imdb_id, title, season, episode, quality, encoded_string
                )
        except Exception as e:
            LOGGER.warning(f"Cinemeta explicit TV fetch failed [{imdb_id}]: {e}")

    # 1) TVDB
    try:
        result = await tvdb.fetch_series_metadata(
            title, season, episode, encoded_string, year=year, quality=quality
        )
        if result:
            LOGGER.info(f"[SERIES] TVDB hit for '{title}' S{season:02d}E{episode:02d}")
            return result
    except Exception as e:
        LOGGER.warning(f"[SERIES] TVDB error for '{title}': {e}")

    # 2) Cinemeta
    LOGGER.info(f"[SERIES] TVDB miss for '{title}' -> Cinemeta")
    if not imdb_id:
        imdb_id = await cinemeta.safe_search(title, "tvSeries", year)
    if imdb_id:
        try:
            detail = await cinemeta.cached_detail(imdb_id, "tvSeries")
            ep = await cinemeta.cached_season(imdb_id, season, episode)
            if detail:
                sim = title_similarity(title, detail.get("title", ""))
                if sim >= CINEMETA_THRESHOLD or explicit_imdb:
                    return cinemeta.build_tv_payload(
                        detail, ep or {}, imdb_id, title, season, episode, quality, encoded_string
                    )
                LOGGER.info(
                    f"[SERIES] Cinemeta title mismatch for '{title}': "
                    f"got '{detail.get('title')}' (sim={sim:.2f})"
                )
        except Exception as e:
            LOGGER.warning(f"Cinemeta TV fetch failed [{title}]: {e}")

    # 3) TMDB
    LOGGER.info(f"[SERIES] Cinemeta miss for '{title}' -> TMDB")
    if not tmdb_id:
        hit = await tmdb.safe_search(title, "tv", year)
        if hit:
            tmdb_id = hit.id
    if tmdb_id:
        tv = await tmdb.details("tv", tmdb_id)
        if tv:
            ep = await tmdb.episode_details(tmdb_id, season, episode)
            return tmdb.build_tv_payload(tv, ep, season, episode, quality, encoded_string)

    LOGGER.info(f"[SERIES] No metadata for '{title}' S{season:02d}E{episode:02d}")
    return None


# Anime: Kitsu > TVDB > TMDB > Cinemeta

async def resolve_anime_tv(
    title: str,
    season,
    episode: int,
    encoded_string,
    year=None,
    quality=None,
    absolute: bool = False,
    episode_title: Optional[str] = None,
    watch_after: Optional[dict] = None,
    special_label: Optional[str] = None,
    release_counter: bool = False,
) -> Optional[dict]:
    """Resolve anime episode metadata.

    absolute=True (or season is None): orphan/absolute numbering
    e.g. "One Piece 1223 720.mkv" -> Kitsu absolute episode 1223.
    """
    absolute = bool(absolute or season is None)
    label = f"E{episode}" if absolute else f"S{int(season):02d}E{int(episode):02d}"

    # 1) Kitsu (native absolute-episode support via ani.zip)
    kitsu_fallback = None
    try:
        special_kwargs = {}
        if not absolute and season is not None and int(season) == 0:
            special_kwargs = {"episode_title": episode_title, "watch_after": watch_after}
            if release_counter:
                special_kwargs["release_counter"] = True
        elif absolute and special_label is not None:
            special_kwargs = {"special_label": special_label}
        result = await kitsu.fetch_anime_tv(
            title, season, episode, encoded_string,
            year=year, quality=quality, absolute=absolute, **special_kwargs,
        )
        if result and result.get("weak_match"):
            # No external id or no such season on the Kitsu entry: try the
            # other providers first and keep this result as a fallback.
            LOGGER.info(f"[ANIME] Kitsu match for '{title}' {label} is weak: {result['weak_match']}")
            kitsu_fallback = result
        elif result:
            LOGGER.info(f"[ANIME] Kitsu hit for '{title}' {label}")
            return result
    except Exception as e:
        LOGGER.warning(f"[ANIME] Kitsu error for '{title}': {e}")

    result = await _resolve_anime_tv_fallbacks(title, season, episode, encoded_string, year, quality, absolute, label)
    if result is None and kitsu_fallback is not None:
        LOGGER.info(f"[ANIME] Using the Kitsu match for '{title}' {label} (no other provider matched)")
        kitsu_fallback.pop("weak_match", None)
        return kitsu_fallback
    return result


# A special's title must fit one season 0 entry this well, and no other as well
SPECIAL_TITLE_MIN = 0.85
SPECIAL_TITLE_MARGIN = 0.03


async def resolve_titled_special(show: str, special_title: str, encoded_string, year=None, quality=None) -> Optional[dict]:
    """Resolve "Show OVA - Episode Title" through the season 0 list of the show.

    The show is resolved first; the title is then matched against the names
    of its specials. None when the show is unknown or no single special fits.
    """
    from Backend.helper.metadata.parse import special_title_score

    try:
        base = await kitsu.fetch_anime_tv(show, 1, 1, encoded_string, year=year, quality=quality)
    except Exception as e:
        LOGGER.warning(f"[SPECIAL] show lookup failed for '{show}': {e}")
        return None
    imdb_id = str((base or {}).get("imdb_id") or "")
    if not base or base.get("weak_match") or not imdb_id.startswith("tt"):
        return None
    try:
        specials = await cinemeta.season_zero_titles(imdb_id)
    except Exception as e:
        LOGGER.warning(f"[SPECIAL] season 0 list failed for '{show}' [{imdb_id}]: {e}")
        return None
    scored = sorted(
        ((special_title_score(special_title, name, base.get("title") or show), number, name) for number, name in specials),
        reverse=True,
    )
    if not scored or scored[0][0] < SPECIAL_TITLE_MIN:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < SPECIAL_TITLE_MARGIN:
        return None
    _, number, name = scored[0]
    try:
        result = await kitsu.fetch_anime_tv(show, 0, number, encoded_string, year=year, quality=quality)
    except Exception as e:
        LOGGER.warning(f"[SPECIAL] '{show}' S00E{number:02d} failed: {e}")
        return None
    if (
        not result
        or result.get("weak_match")
        or result.get("imdb_id") != imdb_id
        or (result.get("season_number"), result.get("episode_number")) != (0, number)
    ):
        return None
    result["episode_title"] = name
    result["special_match"] = "series title"
    LOGGER.info(f"[SPECIAL] '{show}' special '{special_title}' -> S00E{number:02d} '{name}'")
    return result


async def special_on_page(name: str, imdb_id: str, show: str) -> Optional[tuple[int, str]]:
    """(season 0 number, title) on the IMDb page of the special named in a "Show.S00E05.Title" file name.

    None unless exactly one page entry has the same words as the title in the name.
    """
    from Backend.helper.metadata.parse import special_title_score, tmdb_special_title

    title = tmdb_special_title(name)
    if not title or not str(imdb_id or "").startswith("tt"):
        return None
    try:
        specials = await cinemeta.season_zero_titles(imdb_id)
    except Exception as e:
        LOGGER.warning(f"[SPECIAL] season 0 list failed for '{show}' [{imdb_id}]: {e}")
        return None

    def prepare(text):
        return fold_to_ascii(text).replace("&", " and ")

    wanted, show_name = prepare(title), prepare(_YEAR_TAG_RE.sub("", show))  # "Show (2020)" is "Show" on the page
    fits = []
    for number, page_title in specials:
        page = prepare(page_title)
        # The show name can be in front on the page, in the file, or in both (or in none)
        if max(
            special_title_score(wanted, page, show_name),
            special_title_score(page, wanted, show_name),
            special_title_score(wanted, page),
        ) >= 0.999:
            fits.append((number, page_title))
    return fits[0] if len(fits) == 1 else None


async def _resolve_anime_tv_fallbacks(title, season, episode, encoded_string, year, quality, absolute, label):
    # For absolute episodes without a mapped season, use season 1 + absolute number
    # so downstream providers and Stremio still get a valid S/E pair.
    use_season = 1 if absolute else int(season)
    use_episode = int(episode)

    # 2) TVDB
    try:
        result = await tvdb.fetch_series_metadata(
            title, use_season, use_episode, encoded_string, year=year, quality=quality
        )
        if result:
            if absolute:
                result["season_number"] = result.get("season_number") or use_season
                result["episode_number"] = use_episode
                result["absolute_episode"] = use_episode
            LOGGER.info(f"[ANIME] TVDB hit for '{title}' {label}")
            return result
    except Exception as e:
        LOGGER.warning(f"[ANIME] TVDB error for '{title}': {e}")

    # 3) TMDB
    hit = await tmdb.safe_search(title, "tv", year)
    if hit:
        tv = await tmdb.details("tv", hit.id)
        if tv:
            ep = None if absolute else await tmdb.episode_details(hit.id, use_season, use_episode)
            LOGGER.info(f"[ANIME] TMDB hit for '{title}' {label}")
            payload = tmdb.build_tv_payload(tv, ep, use_season, use_episode, quality, encoded_string)
            if absolute:
                payload["absolute_episode"] = use_episode
                if not payload.get("episode_title") or payload["episode_title"].startswith("S"):
                    payload["episode_title"] = f"Episode {use_episode}"
            return payload

    # 4) Cinemeta (least priority)
    imdb_id = await cinemeta.safe_search(title, "tvSeries", year)
    if imdb_id:
        try:
            detail = await cinemeta.cached_detail(imdb_id, "tvSeries")
            ep = {} if absolute else await cinemeta.cached_season(imdb_id, use_season, use_episode)
            if detail:
                LOGGER.info(f"[ANIME] Cinemeta hit for '{title}' {label}")
                payload = cinemeta.build_tv_payload(
                    detail, ep or {}, imdb_id, title, use_season, use_episode, quality, encoded_string
                )
                if absolute:
                    payload["absolute_episode"] = use_episode
                    if not (ep or {}).get("title"):
                        payload["episode_title"] = f"Episode {use_episode}"
                return payload
        except Exception as e:
            LOGGER.warning(f"[ANIME] Cinemeta error for '{title}': {e}")

    LOGGER.info(f"[ANIME] No metadata for '{title}' {label}")
    return None


async def resolve_anime_movie(
    title: str,
    encoded_string,
    year=None,
    quality=None,
) -> Optional[dict]:
    # 1) Kitsu
    try:
        result = await kitsu.fetch_anime_movie(title, encoded_string, year=year, quality=quality)
        if result:
            LOGGER.info(f"[ANIME] Kitsu movie hit for '{title}'")
            return result
    except Exception as e:
        LOGGER.warning(f"[ANIME] Kitsu movie error for '{title}': {e}")

    # 2) TVDB
    try:
        result = await tvdb.fetch_movie_metadata(title, encoded_string, year=year, quality=quality)
        if result:
            LOGGER.info(f"[ANIME] TVDB movie hit for '{title}'")
            return result
    except Exception as e:
        LOGGER.warning(f"[ANIME] TVDB movie error for '{title}': {e}")

    # 3) TMDB
    hit = await tmdb.safe_search(title, "movie", year)
    if hit:
        movie = await tmdb.details("movie", hit.id)
        if movie:
            LOGGER.info(f"[ANIME] TMDB movie hit for '{title}'")
            return tmdb.build_movie_payload(movie, quality, encoded_string)

    # 4) Cinemeta
    imdb_id = await cinemeta.safe_search(title, "movie", year)
    if imdb_id:
        try:
            detail = await cinemeta.cached_detail(imdb_id, "movie")
            if detail:
                LOGGER.info(f"[ANIME] Cinemeta movie hit for '{title}'")
                return cinemeta.build_movie_payload(detail, imdb_id, title, quality, encoded_string)
        except Exception as e:
            LOGGER.warning(f"[ANIME] Cinemeta movie error for '{title}': {e}")

    LOGGER.info(f"[ANIME] No movie metadata for '{title}'")
    return None
