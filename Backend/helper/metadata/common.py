"""Shared helpers for metadata providers and resolvers."""
from __future__ import annotations

import asyncio
import re
import time
from difflib import SequenceMatcher
from typing import Dict, Optional
from urllib.parse import quote

from rapidfuzz import fuzz

# Match thresholds
CINEMETA_THRESHOLD = 0.60
TMDB_THRESHOLD = 0.55
TVDB_THRESHOLD = 0.55
KITSU_THRESHOLD = 0.55
STRONG_MATCH = 0.92
ALT_TITLE_LOOKUPS = 5

# Combined-file constants (Specials season)
COMBINED_SEASON = 0
COMBINED_EPISODE_BASE = 1000

GRADIENT_COVER_BASE = "https://gradient-cover-api.vercel.app"
KITSU_SIGNED_BASE = "https://kitsu-production-media.s3.us-west-002.backblazeb2.com/"

API_SEMAPHORE = asyncio.Semaphore(12)

class _LRUDict(dict):
    """Memory-bounded dictionary that evicts oldest entries to prevent RAM creep."""
    caches: list = []

    def __init__(self, maxsize: int = 3000, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.caches.append(self)
        self._maxsize = maxsize

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if len(self) > self._maxsize:
            try:
                first_key = next(iter(self))
                self.pop(first_key, None)
            except (StopIteration, RuntimeError):
                pass

# Shared caches (bounded to keep memory footprint lean)
IMDB_CACHE: dict = _LRUDict(maxsize=3000)
TMDB_SEARCH_CACHE: dict = _LRUDict(maxsize=3000)
TMDB_DETAILS_CACHE: dict = _LRUDict(maxsize=3000)
EPISODE_CACHE: dict = _LRUDict(maxsize=3000)
ALT_TITLES_CACHE: dict = _LRUDict(maxsize=3000)
TVDB_CACHE: dict = _LRUDict(maxsize=3000)
KITSU_CACHE: dict = _LRUDict(maxsize=3000)

_INFLIGHT: Dict[tuple, asyncio.Future] = {}

# Providers also answer empty on a timeout or "too many requests", so empty results expire
EMPTY_RESULT_SECONDS = 600
_EMPTY_SINCE: dict = _LRUDict(maxsize=3000)  # (ns, key) -> time.monotonic()


# A lookup that failed without internet is cached as "no such title"
def forget_lookups() -> None:
    for cache in _LRUDict.caches:
        cache.clear()


_APOSTROPHE_RE = re.compile(r"['\u2018\u2019`\u00B4]")
_SYMBOL_STRIP_RE = re.compile(r"[&.\-:]+")
_HTML_RE = re.compile(r"<[^>]+>")


async def cached_call(store: dict, key, ns: str, producer):
    flight_key = (ns, key)
    if key in store:
        value = store[key]
        if value not in (None, {}, []):
            return value
        since = _EMPTY_SINCE.get(flight_key)
        if since is not None and time.monotonic() - since < EMPTY_RESULT_SECONDS:
            return value
    fut = _INFLIGHT.get(flight_key)
    if fut is not None:
        # A cancelled waiter must not cancel the future the others wait on
        return await asyncio.shield(fut)
    fut = asyncio.get_running_loop().create_future()
    _INFLIGHT[flight_key] = fut
    try:
        result = await producer()
    except BaseException as e:
        _INFLIGHT.pop(flight_key, None)
        if not fut.done():
            fut.set_exception(e if isinstance(e, Exception) else ConnectionError("lookup was cancelled"))
            fut.exception()
        raise
    store[key] = result
    if result in (None, {}, []):
        _EMPTY_SINCE[flight_key] = time.monotonic()
    _INFLIGHT.pop(flight_key, None)
    if not fut.done():
        fut.set_result(result)
    return result


def strip_html(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", _HTML_RE.sub(" ", text)).strip()


def normalize_title(title: str) -> str:
    if not title:
        return ""
    t = title.lower().strip()
    t = re.sub(r"^\b(the|a|an)\b\s+", "", t)
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def fuzzy_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    try:
        set_ratio = fuzz.token_set_ratio(a, b) / 100.0
        sort_ratio = fuzz.token_sort_ratio(a, b) / 100.0
        a_tokens, b_tokens = a.split(), b.split()
        coverage = (
            min(len(a_tokens), len(b_tokens)) / max(len(a_tokens), len(b_tokens))
            if a_tokens and b_tokens
            else 0.0
        )
        return max(sort_ratio, set_ratio * coverage)
    except Exception:
        return SequenceMatcher(None, a, b).ratio()


# Score cap for titles without a common word. Lower than every provider
# threshold.
UNRELATED_TITLE_CAP = 0.45


def _shares_a_word(n1: str, n2: str) -> bool:
    """True if two normalised titles share a word, or differ only in spacing
    or by a small typo ("Mushishi" / "Mushi-Shi")."""
    if set(n1.split()) & set(n2.split()):
        return True
    c1, c2 = n1.replace(" ", ""), n2.replace(" ", "")
    if not c1 or not c2:
        return False
    try:
        return fuzz.ratio(c1, c2) >= 80
    except Exception:
        return SequenceMatcher(None, c1, c2).ratio() >= 0.80


def title_similarity(t1: str, t2: str) -> float:
    n1, n2 = normalize_title(t1), normalize_title(t2)
    if not (n1 and n2):
        return 0.0
    score = fuzzy_ratio(n1, n2)
    # Character overlap alone is not enough: short titles reach 0.6 against
    # unrelated one-word aliases.
    if score > UNRELATED_TITLE_CAP and not _shares_a_word(n1, n2):
        return UNRELATED_TITLE_CAP
    return score


def year_from_str(year_val) -> int:
    if not year_val:
        return 0
    m = re.search(r"(\d{4})", str(year_val))
    return int(m.group(1)) if m else 0


def strip_symbols(text: str) -> str:
    if not text:
        return ""
    text = _APOSTROPHE_RE.sub("", text)
    text = _SYMBOL_STRIP_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


_YEAR_TAG_RE = re.compile(r"\s*\(((?:19|20)\d{2})\)\s*$")


def score_candidate(
    query_title: str,
    query_year: Optional[int],
    result_title: str,
    result_year: int,
    year_reliable: bool = True,
    year_lower_bound: bool = False,
) -> float:
    # Providers disambiguate remakes as "Title (2025)". Drop the tag when the
    # query asks for that year; without a year the bare title keeps priority.
    tagged = _YEAR_TAG_RE.search(str(result_title or ""))
    if tagged and query_year and str(query_year) == tagged.group(1):
        bare = str(result_title)[: tagged.start()].strip()
        if bare:
            result_title = bare
            if not result_year:
                result_year = int(tagged.group(1))
    score = title_similarity(query_title, result_title)
    if score < 0.5:
        return score

    if query_year and result_year:
        if year_lower_bound:
            if int(query_year) >= result_year and score >= 0.80:
                score += 0.15 / (1 + (int(query_year) - result_year) * 0.1)
            return score
        diff = abs(int(query_year) - result_year)
        if year_reliable:
            if diff > 2:
                score = max(0.0, score - 0.10 * (diff - 2))
            elif score >= 0.80:
                if diff == 0:
                    score = min(1.0, score + 0.20)
                elif diff == 1:
                    score = min(1.0, score + 0.07)
        elif diff == 0 and score >= 0.80:
            score = min(1.0, score + 0.05)
    elif query_year and year_reliable and not year_lower_bound:
        score = max(0.0, score - 0.20)
    return score


def collect_title_aliases(*groups) -> list:
    """Flatten title / alias fields from provider payloads into unique strings."""
    out: list = []
    seen: set = set()
    for group in groups:
        if group is None:
            continue
        if isinstance(group, str):
            items = [group]
        elif isinstance(group, dict):
            # translations / titles maps: use all values
            items = list(group.values())
        elif isinstance(group, (list, tuple, set)):
            items = []
            for x in group:
                if isinstance(x, dict):
                    # TVDB-style {"name": "..."} or {"title": "..."}
                    items.append(x.get("name") or x.get("title") or x.get("alias") or "")
                else:
                    items.append(x)
        else:
            items = [str(group)]
        for raw in items:
            t = str(raw or "").strip()
            if not t:
                continue
            key = t.lower()
            if key not in seen:
                seen.add(key)
                out.append(t)
            # Add prefix before colon or dash for multi-part/subtitled anime titles
            # e.g. "Yuusha Kei ni Shosu: Choubatsu Yuusha 9004-tai Keimu Kiroku" -> "Yuusha Kei ni Shosu"
            if ":" in t:
                prefix = t.split(":", 1)[0].strip()
                if prefix and prefix.lower() not in seen:
                    seen.add(prefix.lower())
                    out.append(prefix)
            if " - " in t:
                prefix = t.split(" - ", 1)[0].strip()
                if prefix and prefix.lower() not in seen:
                    seen.add(prefix.lower())
                    out.append(prefix)
    return out


def score_candidate_aliases(
    query_title: str,
    query_year: Optional[int],
    primary_title: str,
    result_year: int,
    aliases=None,
    year_reliable: bool = True,
    year_lower_bound: bool = False,
    weak_aliases=None,
) -> float:
    """Score a candidate on its primary title plus aliases and take the best score.

    aliases are real titles (translations, official alternative names).
    weak_aliases are abbreviations, slugs and similar second-hand names that
    can match unrelated shows, so they are never allowed a perfect score.
    """
    direct = [primary_title] + list(aliases or [])
    titles = collect_title_aliases(primary_title, aliases, list(weak_aliases or []))
    if not titles:
        return 0.0
    best = 0.0
    for t in titles:
        s = score_candidate(
            query_title, query_year, t, result_year,
            year_reliable=year_reliable,
            year_lower_bound=year_lower_bound,
        )
        # Subtitle prefixes ("Naruto" out of "Naruto: Shippuden") and weak
        # aliases get capped at 0.92 so a canonical exact match wins over a
        # spinoff or a show that merely happens to share an abbreviation.
        is_direct = any(t.lower() == str(d).lower() for d in direct if d)
        if not is_direct and s > 0.92:
            s = 0.92
        # No early exit: a later alias can be the exact match.
        if s > best:
            best = s
    return best


def build_query_variants(title: str, year: Optional[int] = None) -> list:
    variants = [title]
    if year:
        variants.append(f"{title} {year}")
    stripped = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", title)).strip()
    if stripped and stripped.lower() != title.lower():
        variants.append(stripped)
        if year:
            variants.append(f"{stripped} {year}")
    no_article = re.sub(r"^\b(the|a|an)\b\s+", "", title, flags=re.IGNORECASE).strip()
    if no_article and no_article.lower() != title.lower():
        variants.append(no_article)
    seen: set = set()
    ordered = []
    for v in variants:
        key = v.lower()
        if v and key not in seen:
            seen.add(key)
            ordered.append(v)
    return ordered


def first(value):
    return value[0] if isinstance(value, list) else value


def format_runtime(minutes) -> str:
    return f"{minutes} min" if minutes else ""


def gradient_cover_path(title: str, portrait: bool = False) -> str:
    path = f"/api/image?text={quote((title or 'Media').strip() or 'Media')}&badge="
    return f"{path}&orientation=portrait" if portrait else path


def resolve_cover_url(value: str) -> str:
    value = str(value or "")
    # Kitsu sometimes hands out a signed address that expires; the same path on its media host does not.
    if value.startswith(KITSU_SIGNED_BASE):
        return "https://media.kitsu.app/" + value[len(KITSU_SIGNED_BASE):].split("?")[0]
    idx = value.find("/api/image?")
    return f"{GRADIENT_COVER_BASE}{value[idx:]}" if idx != -1 else value


def format_tmdb_image(path: str, size="w500") -> str:
    return f"https://image.tmdb.org/t/p/{size}{path}" if path else ""


def format_imdb_images(imdb_id: str) -> dict:
    if not imdb_id:
        return {"poster": "", "backdrop": "", "logo": ""}
    return {
        "poster": f"https://images.metahub.space/poster/small/{imdb_id}/img",
        "backdrop": f"https://images.metahub.space/background/medium/{imdb_id}/img",
        "logo": f"https://images.metahub.space/logo/medium/{imdb_id}/img",
    }


def extract_default_id(text: str) -> str | None:
    if not text:
        return None
    bare_imdb = re.search(r"\b(tt\d{7,10})\b", text)
    if bare_imdb:
        return bare_imdb.group(1)
    imdb_url = re.search(r"/title/(tt\d+)", text)
    if imdb_url:
        return imdb_url.group(1)
    tmdb_url = re.search(r"/(?:movie|tv)/(\d+)", text)
    if tmdb_url:
        return tmdb_url.group(1)
    return None


# The id in a pasted link plus the kind a TMDB link names ("movie" or "tv").
# An IMDb id does not say its kind, so that comes back as None.
def extract_id_link(text: str) -> tuple:
    default_id = extract_default_id(text)
    if not default_id or default_id.startswith("tt"):
        return default_id, None
    kind = re.search(r"/(movie|tv)/\d+", text)
    return default_id, kind.group(1) if kind else None


def split_default_id(default_id) -> tuple:
    """Returns (imdb_id, tmdb_id, explicit_imdb, use_tmdb)."""
    if not default_id:
        return None, None, False, False
    value = str(default_id).strip()
    if value.startswith("tt"):
        return value, None, True, False
    if value.isdigit():
        return None, int(value), False, True
    return None, None, False, False


def empty_payload_base() -> dict:
    return {
        "tmdb_id": None,
        "imdb_id": None,
        "title": "",
        "year": 0,
        "rate": 0,
        "description": "",
        "poster": "",
        "backdrop": "",
        "logo": "",
        "cast": [],
        "runtime": "",
        "genres": [],
        "original_language": None,
        "origin_country": [],
    }


def ensure_media_ids(payload: dict, *, seed: str = "") -> dict:
    """Guarantee usable integer tmdb_id and string imdb_id for DB / Stremio / admin UI.

    - Real provider IDs are kept when present.
    - Missing tmdb_id -> negative synthetic id (same pattern as manual/custom titles).
    - Missing imdb_id -> ``tg{abs(tmdb_id)}`` so Stremio idPrefixes (tt|tg) still work.
    """
    if not isinstance(payload, dict):
        return payload

    tmdb = payload.get("tmdb_id")
    try:
        if tmdb is not None and str(tmdb).strip().lower() not in ("", "null", "none"):
            tmdb = int(tmdb)
        else:
            tmdb = None
    except (TypeError, ValueError):
        tmdb = None

    imdb = payload.get("imdb_id")
    if imdb is not None:
        imdb = str(imdb).strip()
        if imdb.lower() in ("", "null", "none"):
            imdb = None
        elif imdb.isdigit():
            imdb = f"tt{imdb}"
    else:
        imdb = None

    if tmdb is None:
        # Stable-ish synthetic id from available seeds so re-index merges
        import hashlib
        base = (
            seed
            or imdb
            or str(payload.get("kitsu_id") or "")
            or str(payload.get("tvdb_id") or "")
            or str(payload.get("title") or "")
            or "unknown"
        )
        digest = int(hashlib.md5(base.encode("utf-8")).hexdigest()[:8], 16)
        tmdb = -(digest % 1_000_000_000 + 1)

    if not imdb:
        imdb = f"tg{abs(int(tmdb))}"

    payload["tmdb_id"] = int(tmdb)
    payload["imdb_id"] = imdb
    return payload


def coerce_int_id(value, default=None):
    """Parse query/path tmdb_id that may arrive as 'null' / '' / None."""
    if value is None:
        return default
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s or s.lower() in ("null", "none", "undefined"):
        return default
    try:
        return int(float(s))  # tolerate "123.0"
    except (TypeError, ValueError):
        return default


def logo_from_imdb(imdb_id: str | None) -> str:
    """Metahub clearlogo built from an IMDb id (used when providers lack logos)."""
    if not imdb_id:
        return ""
    iid = str(imdb_id).strip()
    if not iid.startswith("tt"):
        iid = f"tt{iid}" if iid.isdigit() else iid
    return f"https://images.metahub.space/logo/medium/{iid}/img"


def normalize_rating(value) -> float:
    """Clamp provider scores into a 0–10 star-style rating.

    TVDB ``score`` is often a popularity rank (hundreds/thousands); those
    must not surface as 953.4-style ratings.
    """
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if v <= 0:
        return 0.0
    if v <= 10:
        return round(v, 1)
    if v <= 100:
        # percentage-style (e.g. 82.5 -> 8.3)
        return round(v / 10.0, 1)
    # Popularity / rank scores, not a star rating
    return 0.0


def parse_year_range(start=None, end=None) -> tuple:
    """Return (start_year:int|0, end_year:int|None) from provider fields."""
    def _y(val):
        if val is None or val == "":
            return None
        if isinstance(val, int):
            return val if val > 0 else None
        m = re.search(r"(19|20)\d{2}", str(val))
        return int(m.group(0)) if m else None

    s = _y(start)
    e = _y(end)
    if s and e and e < s:
        s, e = e, s
    if s and e and e == s:
        e = None
    return s or 0, e
