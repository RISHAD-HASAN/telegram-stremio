"""Watch-order organization for anime franchises.

Groups resolved anime entries by franchise (using AniList relations) and
assigns a sequential watch_order_index within each group.

Unknown stays unknown: if no AniList relations are available, watch_order_group
and watch_order_index are None.

Titles are only ever joined through AniList relations, never through names
that look alike. A franchise is named after an AniList id that belongs to it
(``anilist-20``), so the name does not depend on the order the library is read.
"""

from __future__ import annotations

import logging
from collections import defaultdict, deque
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

LOGGER = logging.getLogger("TelegramStremio.WatchOrder")

# Try to import AniList provider; fall back to None if Backend stack unavailable
try:
    from Backend.helper.metadata.providers import anilist as _anilist
    _ANILIST_AVAILABLE = True
except Exception:
    _anilist = None
    _ANILIST_AVAILABLE = False

# Relation types that define watch order direction
_PREQUEL_TYPES = {"PREQUEL"}
_SEQUEL_TYPES = {"SEQUEL"}

# Relations that make two titles part of one franchise
MEMBERSHIP_RELATIONS = frozenset({
    "PREQUEL", "SEQUEL", "PARENT", "SIDE_STORY", "SUMMARY",
    "ALTERNATIVE", "SPIN_OFF", "COMPILATION", "CONTAINS",
})
# A title that is not in the library is only looked up when it sits on the main line
CHAIN_RELATIONS = frozenset({"PREQUEL", "SEQUEL", "PARENT"})
# "OTHER" covers specials and shorts; such a title joins a franchise only as a
# leaf, and only when everything it is linked to belongs to that one franchise.
# "CHARACTER" (crossovers), "ADAPTATION" and "SOURCE" (manga, novels) never join.
LEAF_RELATIONS = frozenset({"OTHER"})
# Music videos are listed as anime on AniList
_SKIPPED_FORMATS = frozenset({"MUSIC"})

DEFAULT_MAX_REQUESTS = 150
DEFAULT_EXPAND_DEPTH = 6

Key = Tuple[str, str]
RelationsFetcher = Callable[[int], Awaitable[Optional[List[Dict[str, Any]]]]]


def _anime_key(entry: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Return a stable (id_type, id_value) key for an entry."""
    anilist_id = entry.get("anilist_id")
    mal_id = entry.get("mal_id")
    if anilist_id:
        return ("anilist", str(anilist_id))
    if mal_id:
        return ("mal", str(mal_id))
    return None


def _entry_title(entry: Dict[str, Any]) -> str:
    """Get a display title for an entry."""
    return entry.get("title") or entry.get("title_english") or "Unknown"


def _entry_year(entry: Dict[str, Any]) -> Optional[int]:
    """Get the year for an entry."""
    y = entry.get("year") or entry.get("season_year")
    if y is not None:
        try:
            return int(y)
        except (TypeError, ValueError):
            return None
    return None


def _entry_season(entry: Dict[str, Any]) -> Optional[int]:
    """Get the season number for an entry."""
    s = entry.get("season_number")
    if s is not None:
        try:
            return int(s)
        except (TypeError, ValueError):
            return None
    return None


def _date_tuple(value: Any) -> Optional[Tuple[int, int, int]]:
    """A (year, month, day) tuple from "2007-02-15", {"year": 2007, ...} or 2007."""
    if not value:
        return None
    if isinstance(value, dict):
        year = value.get("year")
        if not year:
            return None
        return (int(year), int(value.get("month") or 99), int(value.get("day") or 99))
    if isinstance(value, int):
        return (value, 99, 99)
    parts = str(value).strip()[:10].split("-")
    try:
        year = int(parts[0])
    except (ValueError, IndexError):
        return None
    numbers = [year]
    for part in parts[1:3]:
        try:
            numbers.append(int(part))
        except ValueError:
            numbers.append(99)
    while len(numbers) < 3:
        numbers.append(99)
    return (numbers[0], numbers[1], numbers[2])


def date_text(value: Any) -> Optional[str]:
    """ "2007-02-15" for a full date, "2007" when only the year is known, else None."""
    found = _date_tuple(value)
    if not found:
        return None
    year, month, day = found
    if month == 99 or day == 99:
        return f"{year:04d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


def franchise_id_for(keys) -> Optional[str]:
    """The stable id of a franchise: its smallest AniList id, else its smallest MAL id."""
    for kind, prefix in (("anilist", "anilist"), ("mal", "mal")):
        numbers = sorted(int(value) for k, value in keys if k == kind and str(value).isdigit())
        if numbers:
            return f"{prefix}-{numbers[0]}"
    return None


class WatchOrderBuilder:
    """Builds watch-order groups from resolved anime entries and AniList relations.

    relations_fetcher: ``async (anilist_id) -> list | None``; defaults to the AniList
        provider. ``None`` means "could not be read" and is tried again next time.
    relations_cache: relations already known (``{anilist_id: [relation, ...]}``); a
        cached title costs no request.
    stale_cache: older relations, used only for a title that could not be read now
        (request limit reached, or AniList did not answer).
    max_requests: most lookups one run may make; what is left over is in ``pending``.
    expand_depth: how many titles outside the library may be walked along the
        prequel / sequel line to connect two library titles.
    """

    def __init__(
        self,
        entries: List[Dict[str, Any]],
        *,
        relations_fetcher: Optional[RelationsFetcher] = None,
        relations_cache: Optional[Dict[int, List[Dict[str, Any]]]] = None,
        stale_cache: Optional[Dict[int, List[Dict[str, Any]]]] = None,
        max_requests: Optional[int] = DEFAULT_MAX_REQUESTS,
        expand_depth: int = DEFAULT_EXPAND_DEPTH,
    ):
        # Library entries come from the database: read them as a list of objects
        # and skip the rest, so one broken document cannot stop the scan.
        self.entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
        self._fetcher = relations_fetcher
        self._cache = relations_cache if relations_cache is not None else {}
        self._stale = stale_cache if stale_cache is not None else {}
        self.max_requests = max_requests
        self.expand_depth = max(0, int(expand_depth))
        # key -> entry index (the last entry with that key; kept for older callers)
        self._key_to_index: Dict[Key, int] = {}
        # key -> every entry with that key (two library titles can share an id)
        self._key_to_entries: Dict[Key, List[Dict[str, Any]]] = defaultdict(list)
        for i, entry in enumerate(self.entries):
            key = _anime_key(entry)
            if key:
                self._key_to_index[key] = i
                self._key_to_entries[key].append(entry)
        # key -> set of neighbor keys (franchise graph)
        self._graph: Dict[Key, Set[Key]] = defaultdict(set)
        # links that only attach a leaf (see LEAF_RELATIONS)
        self._leaf_links: Dict[Key, Set[Key]] = defaultdict(set)
        # ordering edges (directed): (before_key, after_key)
        self._order_edges: List[Tuple[Key, Key]] = []
        # what AniList says about a title, library or not
        self._nodes: Dict[Key, Dict[str, Any]] = {}
        # a MAL-only library entry is known under its AniList id once a relation names both
        self._aliases: Dict[Key, Key] = {}
        self._alias_sources: Dict[Key, List[Key]] = defaultdict(list)
        self.requests_made = 0
        self.fetched: Dict[int, List[Dict[str, Any]]] = {}
        self.pending: Set[int] = set()
        self.failed: Set[int] = set()
        self.stale_used: Set[int] = set()

    @property
    def incomplete(self) -> bool:
        """True when the request limit stopped the run before every title was read."""
        return bool(self.pending)

    def _canonical(self, key: Key) -> Key:
        return self._aliases.get(key, key)

    def add_relations(self, anilist_id: int, relations: List[Dict[str, Any]]) -> List[Tuple[int, str]]:
        """Record the relations of one title. Returns the (id, relation) pairs that joined the graph."""
        source_key: Key = ("anilist", str(anilist_id))
        joined: List[Tuple[int, str]] = []
        for rel in relations or []:
            # AniList answers come straight from JSON: one entry that is not an
            # object must not abort the whole library scan
            if not isinstance(rel, dict):
                continue
            rel_type = rel.get("relation_type")
            rel_id = rel.get("anilist_id")
            if not isinstance(rel_type, str) or not rel_id:
                continue
            try:
                int(rel_id)
            except (TypeError, ValueError):
                continue
            # Manga and novels are related works, not something to watch
            if (rel.get("type") or "ANIME") != "ANIME":
                continue
            if (rel.get("format") or "") in _SKIPPED_FORMATS:
                continue
            target_key: Key = ("anilist", str(rel_id))
            if target_key == source_key:
                continue

            if rel_type in MEMBERSHIP_RELATIONS or rel_type in LEAF_RELATIONS:
                info = self._nodes.setdefault(target_key, {})
                for field in ("title", "format", "episodes", "season_year", "start_date", "mal_id"):
                    if rel.get(field) not in (None, "") and info.get(field) in (None, ""):
                        info[field] = rel.get(field)
                mal_key: Key = ("mal", str(rel.get("mal_id")))
                if rel.get("mal_id") and mal_key not in self._aliases:
                    self._aliases[mal_key] = target_key
                    self._alias_sources[target_key].append(mal_key)

            if rel_type in LEAF_RELATIONS:
                self._leaf_links[source_key].add(target_key)
                self._leaf_links[target_key].add(source_key)
                continue
            if rel_type not in MEMBERSHIP_RELATIONS:
                continue

            # Add to franchise graph (undirected for component detection)
            self._graph[source_key].add(target_key)
            self._graph[target_key].add(source_key)
            joined.append((int(rel_id), rel_type))

            # AniList names the role of the related title: on Shippuden, the edge to
            # Naruto reads PREQUEL. So a PREQUEL target comes before the source.
            if rel_type in _PREQUEL_TYPES:
                self._order_edges.append((target_key, source_key))
            elif rel_type in _SEQUEL_TYPES:
                self._order_edges.append((source_key, target_key))
        return joined

    async def fetch_relations(self) -> None:
        """Read AniList relations for the library and for the titles that connect it."""
        fetcher = self._fetcher
        if fetcher is None and _ANILIST_AVAILABLE and _anilist:
            fetcher = _anilist.get_anilist_relations
        if fetcher is None and not self._cache and not self._stale:
            LOGGER.debug("[WatchOrder] AniList provider unavailable; skipping relations fetch")
            return

        library_ids: List[int] = []
        for entry in self.entries:
            try:
                value = int(entry.get("anilist_id") or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                library_ids.append(value)
        library = set(library_ids)

        queue = deque((anilist_id, 0) for anilist_id in sorted(library))
        seen: Set[int] = set(library)
        while queue:
            anilist_id, depth = queue.popleft()
            if anilist_id in self._cache:
                relations = self._cache[anilist_id]
            else:
                relations = None
                if fetcher is None:
                    pass
                elif self.max_requests is not None and self.requests_made >= self.max_requests:
                    self.pending.add(anilist_id)
                else:
                    self.requests_made += 1
                    try:
                        relations = await fetcher(int(anilist_id))
                    except Exception as e:
                        LOGGER.debug(f"[WatchOrder] Relations fetch failed for anilist_id {anilist_id}: {e}")
                        relations = None
                    if relations is None:
                        self.failed.add(anilist_id)
                    else:
                        self.fetched[anilist_id] = relations
                if relations is None:
                    # Better an older answer than a franchise that falls apart
                    relations = self._stale.get(anilist_id)
                    if relations is None:
                        continue
                    self.pending.discard(anilist_id)
                    self.failed.discard(anilist_id)
                    self.stale_used.add(anilist_id)

            for rel_id, rel_type in self.add_relations(anilist_id, relations or []):
                if rel_id in seen or rel_id in library:
                    continue
                if rel_type in CHAIN_RELATIONS and depth < self.expand_depth:
                    seen.add(rel_id)
                    queue.append((rel_id, depth + 1))

    def _connected_components(self) -> List[Set[Key]]:
        """Find connected components in the franchise graph."""
        nodes: Set[Key] = set(self._graph)
        for node, linked in self._leaf_links.items():
            nodes.add(node)
            nodes.update(linked)
        for key in self._key_to_entries:
            if self._canonical(key) in self._graph or self._canonical(key) in self._leaf_links:
                nodes.add(self._canonical(key))

        visited: Set[Key] = set()
        components: List[Set[Key]] = []
        for node in sorted(nodes, key=_key_rank):
            if node in visited:
                continue
            component: Set[Key] = set()
            queue = deque([node])
            visited.add(node)
            while queue:
                current = queue.popleft()
                component.add(current)
                for neighbor in sorted(self._graph.get(current, set()), key=_key_rank):
                    if neighbor not in visited:
                        visited.add(neighbor)
                        queue.append(neighbor)
            components.append(component)

        # A title linked only as "other" joins the single franchise it points at
        owner: Dict[Key, int] = {}
        for index, component in enumerate(components):
            for node in component:
                owner[node] = index
        absorbed: Set[int] = set()
        for index, component in enumerate(components):
            if len(component) != 1:
                continue
            node = next(iter(component))
            targets = {owner[n] for n in self._leaf_links.get(node, set()) if n in owner}
            targets = {t for t in targets if t != index and len(components[t]) > 1}
            if len(targets) == 1:
                components[targets.pop()].add(node)
                absorbed.add(index)
        return [c for i, c in enumerate(components) if i not in absorbed]

    def _node_info(self, key: Key) -> Dict[str, Any]:
        """Title, format and start date of a title, from the library entry and from AniList."""
        info = dict(self._nodes.get(key) or {})
        entries = self._entries_for(key)
        if entries:
            entry = entries[0]
            info["title"] = _entry_title(entry) if _entry_title(entry) != "Unknown" else (info.get("title") or "Unknown")
            for field in ("format", "start_date"):
                if entry.get(field):
                    info[field] = entry[field]
            if _entry_year(entry) and not info.get("season_year"):
                info["season_year"] = _entry_year(entry)
        return info

    def _entries_for(self, key: Key) -> List[Dict[str, Any]]:
        found = list(self._key_to_entries.get(key, []))
        for alias in self._alias_sources.get(key, []):
            found.extend(self._key_to_entries.get(alias, []))
        return found

    def _sort_key(self, key: Key) -> Tuple:
        info = self._node_info(key)
        when = _date_tuple(info.get("start_date")) or _date_tuple(info.get("season_year"))
        # A title with no date at all keeps the old rule: it sorts first
        return (when or (0, 0, 0), str(info.get("title") or "Unknown").lower(), _key_rank(key))

    def _topological_sort(self, component: Set[Key]) -> List[Key]:
        """Topologically sort a component using prequel/sequel edges.

        Falls back to the start date and title for ties.
        """
        return self._sorted_component(component)[0]

    def _sorted_component(self, component: Set[Key]) -> Tuple[List[Key], bool]:
        """The component in watch order, and whether its prequel/sequel edges loop."""
        in_degree: Dict[Key, int] = {node: 0 for node in component}
        adj: Dict[Key, List[Key]] = {node: [] for node in component}

        for before, after in sorted(set(self._order_edges)):
            if before in component and after in component and before != after:
                adj[before].append(after)
                in_degree[after] += 1

        # Kahn's algorithm with start-date tie-breaking
        ready = sorted((node for node in component if in_degree[node] == 0), key=self._sort_key)
        placed: Set[Key] = set()
        result: List[Key] = []
        has_cycle = False

        while len(result) < len(component):
            if not ready:
                # Only a loop leaves titles waiting on each other: start it at its earliest title
                has_cycle = True
                waiting = sorted((n for n in component if n not in placed), key=self._sort_key)
                ready = [waiting[0]]
            node = ready.pop(0)
            if node in placed:
                continue
            placed.add(node)
            result.append(node)
            for neighbor in adj[node]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] <= 0 and neighbor not in placed and neighbor not in ready:
                    ready.append(neighbor)
            ready.sort(key=self._sort_key)

        return result, has_cycle

    def franchises(self, min_library_entries: int = 2) -> List[Dict[str, Any]]:
        """Every franchise with at least ``min_library_entries`` library titles.

        Each franchise lists its library titles in watch order (``members``) and
        the titles AniList knows that the library does not hold (``missing``).
        """
        found: List[Dict[str, Any]] = []
        for component in self._connected_components():
            ordered, has_cycle = self._sorted_component(component)
            members: List[Dict[str, Any]] = []
            missing: List[Dict[str, Any]] = []
            for key in ordered:
                info = self._node_info(key)
                entries = self._entries_for(key)
                described = {
                    "key": key,
                    "anilist_id": int(key[1]) if key[0] == "anilist" and key[1].isdigit() else None,
                    "mal_id": info.get("mal_id") if key[0] == "anilist" else (int(key[1]) if key[1].isdigit() else None),
                    "title": info.get("title") or "Unknown",
                    "format": info.get("format"),
                    "start_date": date_text(info.get("start_date")) or date_text(info.get("season_year")),
                    "episodes": info.get("episodes"),
                }
                if entries:
                    members.append({**described, "entries": entries})
                else:
                    missing.append(described)
            if len(members) < max(1, min_library_entries):
                continue
            franchise_id = franchise_id_for(component)
            if not franchise_id:
                continue
            found.append({
                "id": franchise_id,
                "name": members[0]["title"] if members else "Unknown",
                "keys": sorted(component, key=_key_rank),
                "anilist_ids": sorted(int(v) for k, v in component if k == "anilist" and v.isdigit()),
                "members": members,
                "missing": missing,
                "has_cycle": has_cycle,
                "duplicates": [m for m in members if len(m["entries"]) > 1],
            })
        found.sort(key=lambda f: _key_rank((f["id"].split("-")[0], f["id"].split("-")[1])))
        return found

    def build(self) -> Dict[Key, Dict[str, Any]]:
        """Assign watch_order_group and watch_order_index to each entry key.

        Returns a dict mapping entry key -> {"watch_order_group": str, "watch_order_index": int}.
        Entries not in any franchise group are not included.
        """
        assignments: Dict[Key, Dict[str, Any]] = {}
        for franchise in self.franchises(min_library_entries=2):
            for order_idx, member in enumerate(franchise["members"], start=1):
                for entry in member["entries"]:
                    key = _anime_key(entry)
                    if key:
                        assignments[key] = {
                            "watch_order_group": franchise["id"],
                            "watch_order_index": order_idx,
                        }
        return assignments

    async def run(self) -> Dict[Key, Dict[str, Any]]:
        """Fetch relations and build watch-order assignments."""
        await self.fetch_relations()
        return self.build()


def _key_rank(key: Key) -> Tuple:
    """Sort keys by kind, then by number (so anilist 9 comes before anilist 10)."""
    kind, value = key
    return (kind, int(value) if str(value).isdigit() else 0, str(value))


async def assign_watch_order(entries: List[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Convenience function: build and run watch-order assignment."""
    builder = WatchOrderBuilder(entries)
    return await builder.run()


def apply_watch_order(
    payload: Dict[str, Any],
    assignments: Dict[Tuple[str, str], Dict[str, Any]],
) -> Dict[str, Any]:
    """Apply watch_order_group and watch_order_index to a payload.

    Purely additive: only sets fields if the entry's key is in assignments.
    Never overwrites existing values.
    """
    key = _anime_key(payload)
    if not key:
        return payload

    assignment = assignments.get(key)
    if not assignment:
        return payload

    if payload.get("watch_order_group") is None:
        payload["watch_order_group"] = assignment.get("watch_order_group")
    if payload.get("watch_order_index") is None:
        payload["watch_order_index"] = assignment.get("watch_order_index")

    return payload
