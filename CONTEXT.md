# Project context — Telegram Stremio

A complete orientation document for this repository: what it is, how it is put
together, where every piece lives, and what a newcomer (or an agent) needs to
know before changing anything. It is written against commit `a862718` (the merge
of PR #4, version `5.3.5`).

Everything below was read from the code in this checkout, not from the upstream
project. Function and constant names, paths and counts are from the files
themselves; the prose around them is a summary. The authoritative user-facing
documentation stays in `README.md` and `docs/`.

---

## 1. What this project is

A single-process media server that turns **Telegram channels into a streaming
library**:

- A PyroFork bot watches the channel(s) you configure. Every new video or
  document is parsed, matched against a metadata provider, and written into
  MongoDB.
- The same process serves a **Stremio / Nuvio add-on** (`/stremio/<token>/…`),
  byte-range **stream endpoints** that pull file chunks out of Telegram on
  demand (`/dl/…`), a **WebDAV** share, M3U/`.strm`/`.nfo` exports, and an
  **admin web panel** with a login.
- MongoDB is the only persistent state besides the Pyrogram session files.
  There is a *tracking* database plus one or more *storage* databases.

Version: `__version__ = "5.3.5"` in `Backend/__init__.py` and
`pyproject.toml` (`bump-version.py` keeps them plus `uv.lock` in sync).

### The one-owner model (important)

This fork is **personal-only**. It is not a multi-tenant service.

| Fact | Where it lives |
| --- | --- |
| The add-on token segment is the literal `me` | `OWNER_TOKEN` in `Backend/helper/personal.py` |
| `addon_url(base)` → `<base>/stremio/me/manifest.json` | `helper/personal.py` |
| **Any** token in a path resolves to the owner | `resolve_token()` ignores its argument and returns `owner_token_data()` |
| The owner record has no expiry and no limits | `owner_token_data()` |
| `/start` answers only `OWNER_ID` | `pyrofork/plugins/start.py` via `is_owner()` |

Consequences worth remembering:

- A token in a URL is **decoration**. `/stremio/abc/...`, `/dl/whatever/...`
  and `/webdav/x/...` all serve the same library. This is deliberate: links
  installed before the conversion keep working.
- There are no tokens, plans, subscriptions, payments, content requests, or
  per-user bots anywhere in `Backend/`. The corresponding modules, templates
  and settings keys were deleted in PR #4 (see §12).
- Visibility is binary and per-title: `public` (listed in catalogs) or
  `owner` (hidden from catalogs but still playable by id).
- **Anyone who can reach the port can watch.** That is stated in `README.md`
  and in `helper/personal.py`; the panel login and the bot's `/start` are the
  only gates, and neither protects streaming.

---

## 2. Repository layout

173 tracked files, ~51,200 lines of Python.

```
Backend/
  __init__.py            version, shared state (db, StartTime, MANUAL_SESSION,
                         USE_DEFAULT_ID), import-time environment check
  __main__.py            entry point: boot order (see §5)
  config.py              Telegram config class (env → attributes)
  logger.py              LOGGER, TZ-aware timestamps
  fastapi/
    __init__.py          uvicorn Config/Server (host 0.0.0.0, PORT)
    main.py              FastAPI app, middleware, all route wiring (986 lines)
    themes.py            three panel themes: ink, paper (default), night
    routes/
      api_routes.py      admin JSON endpoint implementations (3237 lines)
      stremio_routes.py  the add-on itself (2328 lines)
      stream_routes.py   byte streaming, thumbs, subtitles, stats
      webdav_routes.py   WebDAV surface + Basic auth
      cf_routes.py       two signed Worker endpoints
      franchise_routes.py franchise JSON payload helpers
      template_routes.py page handlers returning Jinja templates
    security/credentials.py  verify_credentials / require_auth / session
    templates/           11 Jinja pages (base, login, dashboard,
                         admin_dashboard, media_management, media_edit,
                         custom_catalogs, franchises, settings, tools,
                         stremio_configure)
    static/placeholder.svg
  helper/
    database.py          the whole Mongo layer (2721 lines)
    custom_dl.py         ByteStreamer: chunk reads, prefetch, recent cache
    virtual_dl.py        parts/zip virtual files
    zip_stream.py        ZIP reader over Telegram parts
    stream_container.py  Matroska/WebM probing for correct MIME
    stream_formatter.py  stream name/description templating (1674 lines)
    metadata/            parse → plan → providers → resolvers
      parse.py           name parsing (1047 lines)
      plan.py            pure routing decision, no I/O
      entry.py           metadata() — the main entry point
      providers/         tmdb, tvdb, cinemeta, kitsu, anilist, jikan,
                         episode_lookup
      resolvers.py       priority chains per media kind
      common.py          caches, scoring, ID helpers, API_SEMAPHORE
      episode_maps.py    anime absolute→S/E mapping fallbacks
    scan_manager.py      ScanManager, DbCheckManager, DuplicateManager (1180)
    franchise.py         anime franchise entries and four watch orders (1039)
    auto_catalog.py      the 25 "auto" catalogs (language / smart / OTT)
    auto_sync.py         debounced AniList + export background sync
    settings_manager.py  _DEFAULTS, Settings snapshot, SettingsManager
    personal.py          the owner model (see §1)
    ... (see §3 for the rest)
  pyrofork/
    bot.py               StreamBot, multi_clients, Userbot, work_loads
    clients.py           initialize_clients(), client/DC bookkeeping
    plugins/start.py     /start (owner only)
    plugins/receiver.py  channel ingestion + /scan_files /resolve_nyaa /tidy
    plugins/...          /missing lives with gap_filler plumbing
  tests/test_quality_checker.py
tests/                   32 files, 1174 passing
tools/                   9 offline library tools (no bot, no Telegram)
docs/                    7 user/maintainer documents
season2mpv.py            standalone mpv client (stdlib only)
update.py                self-updater run by start.sh
bump-version.py          raises the version in 3 places
start.sh / start.bat / install.bat
Dockerfile / docker-compose.yaml / render.yaml / heroku.yml
sample_config.env        the template for config.env
```

### Why `main.py` holds so many routes

`api_routes.py`, `franchise_routes.py` and `template_routes.py` export **plain
coroutine functions**, not `APIRouter`s. `main.py` imports them and registers
each one with `@app.get/@app.post/...`, adding `Depends(require_auth)` there.
So "where is this endpoint declared?" is always `main.py`; "what does it do?"
is in `api_routes.py`. Only four routers are mounted with `include_router`:
`stream_router`, `stremio_router`, `webdav_router`, `cf_router`.

Route totals (counted with a regex over `^@app.|^@router.`):
`main.py` 138, `stremio_routes.py` 14, `webdav_routes.py` 11,
`stream_routes.py` 6, `cf_routes.py` 2 → **171 route decorators**.

`docs_url`, `redoc_url` and `openapi_url` are all `None`: the generated OpenAPI
document would list every admin route, so it is not served.

---

## 3. The helper modules, one line each

| Module | Responsibility |
| --- | --- |
| `analytics.py` | Stream-start analytics: IP lookup, UA parsing, `record_stream_start`, activity pages |
| `announcer.py` | Posts "new content" messages to the announcement channel |
| `auto_catalog.py` | Definitions of the 25 auto catalogs and the TMDB classification that fills them |
| `auto_sync.py` | Debounced background AniList metadata + Jellyfin export sync (`schedule_auto_sync`) |
| `backup.py` | Settings/catalog export & import (`.json`, zlib); secrets excluded |
| `bounded.py` | Dict-like container that evicts the oldest entry — used for caches |
| `caption_helper.py` | Nyaa/torrent batch caption and tagging assistant |
| `cf_live.py` | Applies live-stream reports coming from the Cloudflare Worker |
| `cf_stream.py` | Worker URL building, HMAC request signing/verification, `cf_enabled()` |
| `custom_dl.py` | `ByteStreamer`: ranged chunk reads, prefetch window, recent-chunk cache |
| `database.py` | Every Mongo read/write; clients keyed `tracking` + `storage_N` |
| `encrypt.py` | zlib + base62 encoding of the media id (`encode_string`/`decode_string`) |
| `exceptions.py` | `InvalidHash`, `FileNotFound` |
| `fanart.py` | Fanart.tv poster/backdrop lookups and shuffle |
| `franchise.py` | Franchise entries (`title`/`episode`/`range`) and the four orders |
| `gap_filler.py` | `/missing` machinery: find gaps, search, fill |
| `global_search.py` | Userbot chat search for missing episodes, with name validation |
| `health.py` | Database, bot, TMDB and base-URL checks behind `/api/admin/health` |
| `jellyfin_sync.py` | Writes `.strm` + `.nfo` tree for Jellyfin/Emby/Kodi |
| `link_checker.py` | `DeadLinkChecker`, 24 h sweep of indexed streams |
| `manual_add.py` | Manual Upload Session and Telegram-link parsing |
| `metadata/` | Name cleaning → plan → provider lookups → normalized document |
| `modal.py` | Pydantic schemas: `QualityPart`, `QualityDetail`, `Episode`, `Season`, `TVShowSchema`, `MovieSchema` |
| `name_cleaning.py` | Emoji/watermark/channel-tag removal; shared with `tools/` |
| `nfo_generator.py` | XML for `movie.nfo`, `tvshow.nfo`, `season.nfo`, episode NFO |
| `nyaa_resolver.py` | `resolve_nyaa` batch ingestion from nyaa.si manifests |
| `passwords.py` | PBKDF2 hashing/verification of the panel password |
| `personal.py` | The one-owner model (§1) |
| `pinger.py` | MTProto keep-alive pings every 5 min across media sessions |
| `pyro.py` | Bot command list, `setup_bot_commands`, restart notification, filename helpers |
| `quality_checker.py` | Source-tiered quality hierarchy; decides replace vs. keep |
| `release_identity.py` | "Same episode or film?" test used by Replace Mode's delete |
| `scan_manager.py` | `ScanManager`, `DbCheckManager`, `DuplicateManager` singletons |
| `session_auth.py` | Telegram user-session sign-in, encrypted storage of the string |
| `settings_manager.py` | `_DEFAULTS` (~60 keys), immutable `Settings`, `SettingsManager` |
| `skip_channel.py` | Copies unindexable files to the skip channel with a note |
| `split_files.py` | Split-archive/part detection, combined-episode range parsing |
| `stream_container.py` | EBML/Matroska probing to pick the right video MIME type |
| `stream_formatter.py` | The stream-name template engine and its 7 presets |
| `subtitles.py` | Subtitle ingestion and lookup |
| `task_manager.py` | FloodWait-aware task helpers |
| `version_check.py` | Upstream version check fed by `PROJECT_REPO`/`PROJECT_BRANCH` |
| `virtual_dl.py` | Streams multi-part and zip-backing files as one body |
| `watch_order.py` | AniList-relation grouping and `watch_order_index` assignment |
| `webdav_fs.py` | Read-only virtual filesystem for WebDAV |
| `zip_stream.py` | Minimal ZIP central-directory reader over Telegram parts |

---

## 4. Configuration

Two layers.

### 4.1 Environment / `config.env` (`Backend/config.py`)

Read at import time into the class `Telegram`. `sample_config.env` is the
template; on Windows `start.bat` copies it to `config.env` if missing.

| Key | Meaning |
| --- | --- |
| `API_ID`, `API_HASH` | Telegram app credentials (my.telegram.org) |
| `BOT_TOKEN` | Main bot |
| `DATABASE` | Comma-separated URIs: tracking first, then storage 1..N (**minimum 2**) |
| `OWNER_ID` | The single Telegram user the bot answers; without it, nobody |
| `PORT` | Web port (default 8000) |
| `TIMEZONE` | IANA name for log/Bot message timestamps |
| `BASE_URL` | Address players use; no trailing slash |
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | First-start panel login (default `admin`/`admin`) |
| `AUTH_CHANNEL` | Comma-separated channel IDs to index |
| `TMDB_API`, `TVDB_API` | Optional metadata keys |
| `REPLACE_MODE`, `DUPLICATE_PROTECTION`, `HIDE_CATALOG` | First-start defaults |
| `UPSTREAM_REPO`, `UPSTREAM_BRANCH` | Self-update source |
| `HTTP_Proxy_URL` | Optional proxying of stream URLs — note the mixed casing |
| `SHOW_ProxyAndNonProxyBoth` | Also mixed casing; emits two stream URLs |
| `WEBDAV_USER`, `WEBDAV_PASSWORD` | First-start WebDAV Basic credentials |

`config_problems()` and `database_problems()` produce the "server will not
start" messages. `database_problems()` pings **only the first two URIs** and
never prints a URI.

### 4.2 The database (`settings` collection, `_id: "app_settings"`)

`SettingsManager.initialize()` seeds from env **once**, then the Settings page
is authoritative. `_DEFAULTS` in `helper/settings_manager.py` is the full key
list; highlights:

- General: `replace_mode`, `duplicate_protection`, `hide_catalog`,
  `catalog_name` (≤40 chars via `clean_catalog_name`), `base_url`
- Channels: `auth_channels`, `anime_channels`, `manual_channels`,
  `channel_titles`, `skip_channel`, `announcement_channel`, `global_search`,
  `global_search_channels`
- Metadata: `tmdb_api`, `tvdb_api`, `anilist_token`, `anilist_auto_sync`
- Admin: `admin_username`, `admin_password` (PBKDF2 hash), `session_secret`
- Streaming: `default_streaming` (`bots`/`userbot`), `multi_tokens`,
  `http_proxy_url`, `show_proxy_and_non_proxy_both`, `mediaflow_proxy`
- Cloudflare: `cf_stream_url`, `cf_stream_secret`, `cf_stream_mode`
  (`off` / `both` / `cloudflare`, default `off`)
- Posters: `better_poster*`, `rpdb_*`, `spatial_poster*`, `fanart_*`
- Formatter: `stream_formatter` (preset key), `formatter_name`,
  `formatter_description`
- Export: `jellyfin_auto_sync`, `jellyfin_sync_dir` (default
  `./jellyfin_library`)
- Storage: `extra_databases`

`Settings` is an immutable snapshot (`__slots__ = ("_d",)`) with one property
per key; code reads `SettingsManager.current().<key>`. `SettingsManager` keeps
one process-wide instance and rebuilds it when settings are saved.

Dev-only note: `pyproject.toml` pins `fastapi>=0.165.0`. From that line on,
`app.routes` no longer lists routes added through `include_router`, so a route
count read from `app.routes` is **not** a health check. `tests/test_access_control.py`
walks the routers instead.

---

## 5. Startup and shutdown

`python -m Backend` → `Backend/__main__.py`. **Always run from the repository
root**: template and static directories are relative paths
(`Backend/fastapi/templates`).

`Backend/__init__.py` runs an import-time guard before anything else: Python
≥3.11 and nine required packages must be importable, otherwise it exits with
"Missing Python packages: …". It then sets `now`, `StartTime`, `db`,
`USE_DEFAULT_ID`, `MANUAL_SESSION` and `__version__`.

`start_services()` order (with small `asyncio.sleep` gaps between steps):

1. `db.connect()` — requires ≥2 URIs; opens `tracking` + `storage_N` clients;
   creates the `state/db_index` document and reads `current_index`;
   `ensure_indexes()`.
2. `SettingsManager.initialize(db)`.
3. `app.add_middleware(SessionMiddleware, …)` — the secret is
   `session_secret` or a random one. This must happen at runtime, which is why
   tests that exercise the panel have to install `SessionMiddleware`
   themselves.
4. Warn if the panel password is still `admin`.
5. `scan_manager.load(db)`, `dbcheck_manager.bind_db(db)`,
   `duplicate_manager.bind_db(db)`.
6. `db.reload_extra_databases(extra_databases)`.
7. `StreamBot.start()`; log its `@username`.
8. Load the encrypted user session and start `Userbot` if stored.
9. `initialize_clients()` (extra bots), `warm_streamers()`.
10. `setup_bot_commands(StreamBot)`.
11. `restart_notification()`, then `server.serve()` as a task, `ping()`.
12. `DeadLinkChecker(db, app, check_interval_hours=24).start()`.
13. `idle()`.

A custom loop exception handler (`_asyncio_exception_handler`) swallows
`ConnectionResetError` / `ConnectionAbortedError` / `BrokenPipeError` and
WinError 10054/10053 — players disconnecting mid-stream is normal, not an
error.

Shutdown waits at most `SERVER_STOP_SECONDS = 8` for the server and
`CLIENT_STOP_SECONDS = 15` per Telegram client.

Also on the uvicorn side: `Backend/fastapi/__init__.py` binds `0.0.0.0:PORT`,
`timeout_keep_alive=60`, `timeout_graceful_shutdown=5`.

The FastAPI `lifespan` starts two background tasks: `decay_client_failures()`
(decays per-client streaming failure scores) and `version_check_loop()`.

---

## 6. Data model

### 6.1 Tracking database (`dbs["tracking"]`)

| Collection | Contents |
| --- | --- |
| `settings` | Single doc `_id: "app_settings"` (see §4.2) |
| `state` | `_id: "db_index"` → `{current_index}`; `_id: "catalog_order"` → `{order: [...]}`; also hidden-catalog state |
| `custom_catalogs` | Curated catalogs. Indexes: `(updated_at desc)`, `(items.tmdb_id, items.media_type)` |
| `franchises` | Ordered entries pointing at library titles. Index: `(members.tmdb_id, members.media_type)` |
| `subtitles` | One doc per subtitle file. Unique index `(chat_id, msg_id)`; secondary `(imdb_id, season, episode)`. Stale `stream_id`-keyed indexes are dropped on connect |
| `anilist_relations` | Cached AniList franchise relations (trusted 14 days) |
| `announced` | What the announcer already posted |
| `stream_analytics`, `user_activity` | Analytics written by `analytics.py` |
| `users` | Legacy per-user records; only read by user-activity aggregation |

Orphaned collections from before PR #4 (`api_tokens`, `sub_plans`, request
collections) may still exist in a deployed database. Nothing reads or writes
them.

### 6.2 Storage databases (`dbs["storage_1"] …`)

Two collections: `movie` and `tv`.

Indexes created by `ensure_indexes()` on each storage DB:
`tmdb_id`, `imdb_id`, `kitsu_id`,
`telegram.id` / `seasons.episodes.telegram.id`,
`telegram.parts.msg_id` / `seasons.episodes.telegram.parts.msg_id`,
and `title`, `title_english`, `original_title`,
`telegram.name` / `seasons.episodes.telegram.name`.

`current_db_index` decides which storage database new writes go to;
`extra_databases` appends more at runtime (`reload_extra_databases`).

### 6.3 Document shape (`helper/modal.py`)

`TVShowSchema`: `tmdb_id`, `imdb_id`, `kitsu_id`, `db_index`, `title`,
`title_english`, `original_title`, `genres`, `description`, `rating`,
`release_year`, `release_year_end`, `poster`, `backdrop`, `logo`, `cast`,
`runtime`, `media_type`, `updated_on`, `seasons`, `is_anime`,
`original_language`, `origin_country`, `production_countries`,
`watch_providers`, `auto_tags`, `auto_catalog`, plus `visibility`.

`MovieSchema` is the same minus `seasons`.

`Season` → `Episode(episode_number, title, telegram: [QualityDetail])`.
`QualityDetail(quality, id, name, size, group_key, parts)` and
`QualityPart(part_number, chat_id, msg_id, size_bytes)`.

`META_PROJECTION = {"telegram": 0, "seasons": 0}` is used for catalog/metadata
queries that do not need file references — the fast path.

The stream id is a base62/zlib encoding of `{chat_id, msg_id}` (or a parts
payload) produced by `helper/encrypt.encode_string`. It is opaque to players
and decodes without a database lookup, which is why `/dl/<id>` works for
arbitrary old links.

---

## 7. The ingestion path

`pyrofork/plugins/receiver.py`:

1. `@Client.on_message((filters.channel | filters.group) & (filters.document | filters.video))`
   → `file_receive_handler`.
2. Skip channel check, repost check (`/missing` reposts must keep their entry).
3. **Manual channel + personal session** → `_handle_personal_session` (straight
   onto the chosen title, in arrival order).
4. **Manual channel otherwise** → only proceeds during a real TMDB/IMDb
   session; **other channels** → must be in `AUTH_CHANNEL`.
5. Subtitle files branch off to `ingest_subtitle`.
6. `_is_supported_media` filters; unsupported files get "> Not supported".
7. Quality hint from video/animation width, height, size, duration.
8. `metadata(clean_filename(title), channel, msg_id, override_id, season_hint,
   quality_hint)` — with a retry on the raw `file_name` when the caption was
   used as the title and matching failed.
9. Failure → `route_to_skip_channel` (or delete, if `delete_on_metadata_fail`).
10. Success → title finalized, `encode_string`, thumbnail applied, then
    `file_queue.put(...)`.

`process_file()` drains the queue **under `db_lock`** (serialized inserts) and
calls `db.insert_media(...)`. On success it triggers
`start_single_media_catalog_sync`, `announce_new_media` and
`schedule_auto_sync(delay_seconds=4.0)`. A duplicate-skipped insert deletes the
duplicate message from the channel.

Related handlers in the same file: `file_edited_handler` (re-index only when
an override ID is present), `file_deleted_handler` (purge), plus the commands
`/scan_files`, `/resolve_nyaa`, `/tidy`.

### Filename → document (`helper/metadata/`)

The pipeline is deliberately split so it can be tested and reused offline:

```
clean_filename()        (helper/pyro.py, uses name_cleaning.py)
        ↓
plan_media()            (metadata/plan.py) — pure, no I/O
        ↓                   returns: skip reason, kind, title, season, episode,
        ↓                   absolute, year, quality, combined, split_key,
        ↓                   part_number, episode_title, watch_after,
        ↓                   special_label / special_counter / special_show
        ↓
metadata()              (metadata/entry.py) — runs the plan against providers
        ↓
db.insert_media()       (helper/database.py)
```

`plan_media()` also serves `tools/explain.py` and `tools/indexer.py`, which is
why it must stay free of network and database calls.

Provider chains (`metadata/resolvers.py`, `metadata/__init__.py`):

- Anime: Kitsu → TVDB → TMDB → Cinemeta
- Movies: TMDB → Cinemeta
- Series: TVDB → Cinemeta → TMDB

Every provider call goes through `cached_call` with in-process caches
(search/details/episodes/mappings) and `API_SEMAPHORE` (max 12 concurrent);
identical concurrent lookups share one in-flight Future.

Anime absolute numbering falls back through `metadata/episode_maps.py`
(Anime-Lists XML, then anibridge mappings), and `zstandard` is optional there.

### Replace Mode and duplicates

`quality_checker.py` compares an incoming file with what is already indexed.
Since v1.2 the **source is a hard hierarchy** (disc > web > tv/rip > screener >
cam); codec/audio/HDR only break ties inside a tier. So a CAM rip can never
replace a WEB-DL, no matter how rich its tags. Token matching is
word-boundary-aware, so `384Kbps` is not `4K`, `Infinity` is not `nf`, `DVDRip`
is not `DV`.

When Replace Mode deletes the old post, `release_identity.py` first confirms
both names parse to the same episode/film. Anything unclear counts as
different, so both files are kept.

---

## 8. Serving a stream

### 8.1 Stream list (`GET /stremio/{token}/stream/{media_type}/{id}.json`)

`stremio_routes.get_stream` (line ~2133) builds one entry per quality:

1. `format_stream_details()` produces the default name/title from the filename,
   quality and size — unless a formatter preset is configured, in which case
   `format_stream(settings, filename, size_bytes, …)` renders the template.
2. URL selection:
   - Cloudflare Worker URL when `cf_enabled()` (mode `both` adds it *beside*
     the direct URL with a `(Cloudflare)` suffix; mode `cloudflare` makes it
     the only one);
   - otherwise the proxy URL when `http_proxy_url` is set, optionally emitting
     both `(Proxy)` and `(Direct)` when `show_proxy_and_non_proxy_both`;
   - multi-part files additionally get one stream per part.
3. `behaviorHints.bingeGroup` keeps autoplay of the next episode on the same
   quality *and* route; `behaviorHints.filename` lets subtitle add-ons match.
4. Combined-episode files get a label (`Full`, `E01-E02`) appended if missing.

### 8.2 Formatter presets (`helper/stream_formatter.py`)

`PRESETS` keys: `torrentio`, `torbox`, `gdrive`, `lightgdrive`,
`minimalisticgdrive`, `prism`, `tamtaro`. `default` means "use the built-in
format" (`format_stream` returns `None`). A custom name + description template
is used when the preset key is unknown/`default` and `formatter_name` /
`formatter_description` are set.

The template language supports `{stream.size::sbytes}`, `{?…?}` conditionals,
`::exists`, `::join(' / ')`, `::upper`, `::translate(...)`, comparisons with
alternatives (`::=2160p["4K"||"no"]`) and `tools.removeLine`. Rendering never
raises into the response: failures log a warning and fall back to `None`
(built-in format). The module's `__main__` block asserts the parser against a
realistic Dune release name and prints every preset.

### 8.3 Byte streaming (`fastapi/routes/stream_routes.py` + `helper/custom_dl.py`)

`/dl/{token}/{id}/{name}` (GET and HEAD) is the entry point:

- `decode_string(id)` → either `{chat_id, msg_id}`, a `parts` payload, or a
  `global` payload; `zip` flag selects the zip readers.
- Dispatch: `media_streamer`, `virtual_media_streamer`, `db_zip_media_streamer`,
  `global_media_streamer`, `global_virtual_media_streamer`,
  `global_zip_media_streamer`.
- `range_to_chunk_args(start, end, chunk_size=1 MiB)` maps a byte range onto
  Telegram's 1 MiB chunk grid (`offset`, `first_part_cut`, `last_part_cut`,
  `part_count`).
- `HEAD` returns headers only, never opening a stream.

Client selection: `select_best_client(target_dc)` scores each client as
`work_loads[i] + 3 * client_failures[i]`, preferring clients in the file's data
centre; `decay_client_failures()` bleeds failures down over time.
`_db_client()` prefers the Userbot when `default_streaming == "userbot"` and the
bot pool is idle, falling back to bots on failure.

`ByteStreamer` (`custom_dl.py`): `ACTIVE_STREAMS`, `RECENT_STREAMS`
(deque of 20), `STALE_STREAM_IDLE=180`, recent-chunk cache of 64 MiB / 45 s,
`_CONTAINER_PROBE_BYTES=4096`, prefetch window, and
`_MULTI_READ_AHEAD_CHUNKS=16` concurrent read-ahead on multi-part files.
`prefetch_stream()` and `run_speed_test()` live here.

Other stream-surface routes: `/thumb/{id}` (public, 24 h cache),
`/sub/{token}/{id}/{name}` (whole subtitle in memory, 24 h cache),
`/stream/stats` and `/stream/stats/{stream_id}` (admin only).

`Cloudflare` mode exists because Telegram rate-limits the host: the Worker does
the Telegram reads and streams to the player. `cf_routes.py` exposes the two
signed endpoints the Worker calls (`/api/cf/config`, `/api/cf/usage`,
HMAC over method+path+body+x-cf-time with `cf_stream_secret`).

---

## 9. Route surfaces

### 9.1 Panel pages (`Depends(require_auth)`)

| Path | Template |
| --- | --- |
| `/` | `dashboard.html` |
| `/media/manage`, `/media/edit` | `media_management.html`, `media_edit.html` |
| `/catalogs` | `custom_catalogs.html` |
| `/franchises` | `franchises.html` |
| `/admin/dashboard` | `admin_dashboard.html` |
| `/admin/tools` | `tools.html` |
| `/admin/settings` | `settings.html` |
| `/login` (GET/POST), `/logout`, `/set-theme` | `login.html`, `base.html` |
| `/status` | JSON `{status, version}` — public, used by HEALTHCHECK |
| `/manifest.webmanifest`, `/pwa-icon.svg`, `/sw.js` | PWA assets |
| `/open/{app_name}/{media_type}/{content_id}` | deep link into Stremio/Nuvio |

The nav rail in `base.html` is `('/media/manage','Media'), ('/catalogs',
'Catalogs'), ('/admin/dashboard','Admin'), ('/franchises','Franchises'),
('/admin/tools','Tools'), ('/admin/settings','Settings')`. Themes: `ink`
(dark), `paper` (default, light), `night` (dark).

Security headers are added by `SettleHeadersMiddleware` on every response,
streaming included: `X-Frame-Options: SAMEORIGIN`,
`X-Content-Type-Options: nosniff`,
`Referrer-Policy: strict-origin-when-cross-origin`,
`Permissions-Policy: geolocation=(), microphone=(), camera=()`.
No CSP, because templates load Tailwind, fonts and Font Awesome from CDNs.
CORS is `allow_origins=["*"]` with `allow_credentials=False`, so players on
other origins work while the same-origin panel keeps its cookie.

### 9.2 Stremio add-on (`APIRouter(prefix="/stremio")`)

```
GET /{token}/manifest.json
GET /{token}/nuvio-collection.json
GET /{token}/nuvio-discover-collection.json
GET /{token}/nuvio-ott-collection.json
GET /{token}/nuvio-explore-collection.json     } same handler
GET /{token}/nuvio-franchises-collection.json  }
GET /{token}/nuvio-spotlight-collection.json
GET /{token}/catalog/{media_type}/{id}.json
GET /{token}/catalog/{media_type}/{id}/{extra:path}.json
GET /{token}/meta/{media_type}/{id}.json
GET /{token}/subtitles/{media_type}/{id}.json
GET /{token}/subtitles/{media_type}/{id}/{extra:path}.json
GET /{token}/stream/{media_type}/{id}.json
GET /{token}/configure
```

Manifest facts: `id: "telegram.media"`, types
`["movie","series","anime","other"]`, `idPrefixes: ["tt","tg","kitsu","tmdb"]`,
`behaviorHints.configurable = true`. With `hide_catalog` set, resources drop to
`["stream","subtitles"]` and catalogs to `[]`. Otherwise the four built-in
catalog ids are `latest_movies` / `top_movies` / `latest_series` /
`top_series`, named from `library_catalog_names()` (honours `catalog_name`,
"… Popular"), each with `genre`/`skip`/`search` extras. Custom catalogs append
as `custom_<ObjectId>` for each media type they contain, franchises as
`_franchise_catalogs(...)`, then the whole list is sorted by the saved catalog
order and filtered by the hidden-catalog set.

`/configure` is a standalone page (`stremio_configure.html`) showing the
manifest URL and a `web.stremio.com` install link.

### 9.3 Streaming, WebDAV, Cloudflare

```
GET  /thumb/{id}                       public, 24h cache
GET  /sub/{token}/{id}/{name}
GET  /dl/{token}/{id}/{name}           + HEAD
GET  /stream/stats[/{stream_id}]       admin

PROPFIND /webdav/{token}[/{path:path}]
GET      /webdav/{token}[/{path:path}]
OPTIONS  /webdav/{token}[/{path:path}]
HEAD     /webdav/{token}[/{path:path}]
PUT/DELETE /webdav/{token}[/{path:path}]   gated (read-only share)
POST     /webdav/{token}/refresh

GET  /api/cf/config    signed
POST /api/cf/usage     signed
```

WebDAV auth: `_webdav_credentials()` prefers live Settings values and falls
back to `config.env`; when both user and password are empty, Basic auth is
**disabled** and the token alone grants access. Comparison uses
`secrets.compare_digest`. The virtual filesystem (`helper/webdav_fs.py`) is:

```
/ Movies/Title (Year)/Title (Year) - 1080p.mkv | Title (Year).nfo | poster.jpg
/ TV Shows/Show (Year)/tvshow.nfo | Season 01/season.nfo | …S01E01….mkv | ….nfo
```

Hrefs are absolute because many Android WebDAV clients break on relative paths.

### 9.4 Admin JSON API (`main.py` → `api_routes.py`)

`main.py` declares 138 routes: 19 distinct HTML/asset/PWA addresses (`/`,
`/login`, `/logout`, `/status`, `/set-theme`, `/open/…`, `/sw.js`,
`/manifest.webmanifest`, `/pwa-icon.svg`, the seven panel pages,
`/media/playlist/m3u`, `/media/playlist/franchise.m3u`) plus 102 distinct
`/api/...` paths (some with two methods). Grouped roughly:

- **Media**: `/api/media/list|update|delete|delete-quality|delete-tv-season|
  delete-tv-episode|delete-tv-quality`, `/api/media/rescan/search|apply`,
  `/api/media/manual-add` (+`/catalogs`, `/resolve-meta`),
  `/api/media/resolve-telegram`, subtitles (`/api/media/subtitles/…`),
  playlists (`/api/media/playlist/m3u`, `.m3u8`, `franchise.m3u`, `franchise.m3u8`),
  plus open aliases `/media/playlist/m3u`, `/media/playlist/franchise.m3u`
- **Catalogs**: `/api/custom-catalogs` CRUD, `…/{id}/items`,
  `…/search-media`, `…/media-visibility`, `/api/custom-catalogs-order`,
  `…/auto-sync` (+`/settings`, `/status`)
- **Franchises**: `/api/franchises` CRUD, `/by-media`, `/detect` + `/detect/status`,
  `…/{id}/preview`, `…/{id}/titles[/{media_type}/{tmdb_id}]`,
  `…/{id}/orders/{order_type}` (PUT/DELETE)
- **Tools**: `/api/admin/tools/scan/{start,range,cancel,reset,status}`,
  `dbcheck/*`, `duplicates/*`, `gap/{check,apply}`, `bot-admin/*`,
  `channels`, `manual-session` (+`/search`), `caption-helper`,
  `consolidate-multiparts`, `anime/bulk-sync`, `dead-links/purge`
- **System**: `/api/admin/stats`, `system-stats`, `user-activity`,
  `stream-analytics`, `dead-links`, `health` (+`/report`), `logs`
  (+`/download`), `version`, `setup-status`, `restart`, `clear-cache`,
  `clear-analytics`, `/api/system/{stats,workloads,speedtest}`
- **Settings & backup**: `/api/admin/settings` (GET/PUT), `cf-test`,
  `formatter-preview`, `settings/session/*` (send-code, verify-code,
  verify-password, disconnect, reconnect, GET, DELETE),
  `/api/admin/backup/{export,import,library}`

`api_routes.py` functions are plain coroutines; `main.py` wraps each with
`Depends(require_auth)`.

Franchise data helpers live in `routes/franchise_routes.py`:
`list_franchises_api`, `get_franchise_api`, `media_franchises_api`,
`preview_franchise_order_api`, `create/update/delete`, `save/reset order`,
`add/remove member`, plus `playlist_url()`.

### 9.5 Statistics and health

- `/api/system/stats`, `/api/system/workloads`, `/api/admin/stats` — library
  counts, per-client workload, top titles.
- `/api/admin/health` runs `helper/health.py`: databases, bots, TMDB, base URL.
- `/api/admin/setup-status` returns the five-item first-run checklist (TMDB key,
  TVDB key, auth channel, base URL, password changed).
- `/api/admin/logs` / `/logs/download` serve `log.txt`.
- `/api/admin/version` reads `helper/version_check.get_version_status()`.
- The dashboard shows the update notice, live streams per client, and the
  Cloudflare-reported streams as well.

---

## 10. Catalogs and franchises

### 10.1 Auto catalogs (`helper/auto_catalog.py`)

25 definitions in `AUTO_CATALOG_DEFINITIONS`, each `{key, name, group}`:

- **Language**: bollywood, hollywood, anime, kdrama, bengali, south_indian,
  tamil, telugu, malayalam, kannada, japanese, korean
- **Smart**: top_rated, latest_releases
- **OTT**: netflix, prime_video, hotstar, apple_tv, hulu, hbo, jiocinema,
  zee5, sonyliv, mx_player, crunchyroll

Filled from TMDB `details`, `watch/providers` and language; `_LANGUAGE_CATALOGS`
and `_PROVIDER_ALIASES` do the mapping. `_settings_state` stores which keys are
enabled in `state`; `has_auto_catalog_settings` / `get_auto_catalog_settings` /
`update_auto_catalog_settings` are the API. Sync is debounced
(`_auto_sync_lock`, `_auto_sync_task`, `INSTANT_SYNC_CONCURRENCY = 3`).

### 10.2 Custom catalogs

Stored in `custom_catalogs` with `items`, `visibility` (`public`/`owner`),
`exclusive`, `searchable`, and an optional `auto_key` linking an item back to
an auto catalog. Setting catalog visibility cascades to every title in it.
`get_custom_catalogs(slim=True)` projects only `{media_type, visibility}` per
item — that is what the manifest needs.

### 10.3 Franchises (`helper/franchise.py`)

A franchise never copies media; it holds ordered **entries** pointing at
library records by `media_type` + `tmdb_id` (+ `db_index` hint):

```python
{"kind": "title",   "media_type": "movie", "tmdb_id": 1}
{"kind": "title",   "media_type": "tv",    "tmdb_id": 2}          # all regular eps
{"kind": "episode", "media_type": "tv",    "tmdb_id": 2, "season": 1, "episode": 5}
{"kind": "range",   "media_type": "tv",    "tmdb_id": 2,
 "from_season": 1, "from_episode": 1, "to_season": 1, "to_episode": 12}
```

`ORDER_TYPES = ("recommended", "release", "chronological", "custom")`;
`STORED_ORDERS` omits `release` because it is recomputed from air dates on
every request. `recommended` is built from AniList relations until an admin
saves their own. Limits: `RELATIONS_MAX_AGE = 14 days`,
`DETECT_MAX_REQUESTS = 200`, `MAX_ENTRIES = 5000`, `MAX_NAME_LENGTH = 80`.
A franchise shown in the add-on becomes one synthetic series (each title run is
a season), with watched marks separate from the individual titles.

---

## 11. Bot, tools, clients

### 11.1 Bot commands (`helper/pyro.py`, `plugins/`)

The menu is registered by `setup_bot_commands` (`helper/pyro.py`), which deletes
whatever commands were there first. Only `start.py` and `receiver.py` register
handlers; everything is `filters.private`, `group=10` for `/start` and
`group=11` for the rest, and every handler re-checks `Telegram.OWNER_ID`
(except `/start`, which uses `is_owner()`).

| Command (aliases) | Handler | What it does |
| --- | --- | --- |
| `/start` | `plugins/start.py` | Owner only; replies with the add-on link |
| `/scan_files` (`scanfiles`) | `plugins/receiver.py:382` | Index a message range, a channel + range, or one/two message links |
| `/resolve_nyaa` (`nyaa_resolve`, `resolvenyaa`) | `plugins/receiver.py:452` | Index batch files matching a nyaa.si torrent file list |
| `/tidy` | `plugins/receiver.py:565` | Check every indexed stream, remove dead ones, clean empty entries |
| `/missing` (`find_missing`) | `plugins/receiver.py:608` | List gaps; `find` searches the user session; `fill` (optionally `sorted`) copies matches in. Guarded by `_missing_lock` |
| `/sync_all` (`syncall`, `sync`) | `plugins/receiver.py:723` | AniList sync + Jellyfin export now |

`/missing find` and `/missing fill` need a Telegram **user session**
(Settings → Telegram User Session).

### 11.2 Offline tools (`tools/`)

Documented in `docs/library-tools.md`. They read `DATABASE` from the env or
`config.env`, need no bot and no Telegram, and can run from any directory.

| Tool | Writes |
| --- | --- |
| `explain.py` | nothing — prints the routing plan for a filename (the "why wasn't this indexed?" answer) |
| `dump_all_filenames.py` | nothing — the export other tools start from |
| `diagnose_library.py` | nothing — finds misfiled files, writes `diagnose_output/` |
| `indexer.py`, `indexer_gap.py` | nothing — `--apply` is switched off |
| `repair_library.py`, `reindex_full_pipeline.py` | nothing — `--apply` is switched off |
| `nyaa_resolve.py`, `nyaa_repair.py` | with `--apply`: the quality label of existing streams, after writing `nyaa_fix_backup_*` |

`apply_to_mongodb()` would need `encode_string()` stream ids, message ids,
old-entry removal, the correct storage DB and a backup. Until that exists,
`--apply` stays off. Stop the server (or stop indexing) before applying.

### 11.3 Players and clients

- **Stremio / Nuvio**: install `https://<host>/stremio/me/manifest.json`.
  Nuvio additionally reads the `nuvio-*collection.json` files.
- **mpv**: `season2mpv.py` — standard library only, Python 3.10+, builds an
  ordered playlist (seasons, episode ranges, `--list`, `--start N`,
  `--no-filler`, `--watch-order`, `--addon`) and attaches subtitles.
- **M3U**: `/api/media/playlist/m3u` and family; the franchise page offers a
  single playlist of the whole franchise.
- **Jellyfin / Emby / Kodi**: `jellyfin_sync.py` writes `.strm` + `.nfo` into
  `jellyfin_sync_dir` (default `./jellyfin_library`), optionally on every sync.
- **WebDAV**: `/webdav/me/`, read-only.

---

## 12. History: how the personal-only conversion happened (PR #4)

The starting point upstream was a multi-user service: access tokens with
daily/monthly limits, plans, subscriptions with payment approval, a public
content-request page, and streaming through users' own bots via helper bots.

PR #4 (`arena/0bd0c485-telegram-stremio` → `master`, merged as `a862718`,
**9 commits**) removed that layer:

```
2c5fd42 Add a personal server mode (PERSONAL=true)
3fce429 Add browser security headers to every response
c8ad112 Hide the shared pages on a personal server, and read damaged stored d…
bba6231 Share the byte-range arithmetic between the two streamers
0ef01e6 Guard the bot-count readers, and add a container health check
2c8d503 Add the test suite, CI, and the documentation for it
7e2f35d Fix the add-on URL, two franchise-panel crashes and the shared-pages …
49eeb1b Serve one owner and delete the access-token layer
f2a92fb Document the one-owner server and cover it with tests
```

The first four commits built a `PERSONAL=true` mode (a flag that hid the shared
pages). `49eeb1b` then deleted the layer instead of hiding it, and `f2a92fb`
finished the docs and tests. Nothing named "personal mode" survives in the
code: there is no flag, only the one-owner model.

**Deleted (11 files)**

- `Backend/fastapi/security/tokens.py`
- `Backend/fastapi/templates/access_manage.html`
- `Backend/fastapi/templates/request_public.html`
- `Backend/fastapi/templates/requests_manage.html`
- `Backend/fastapi/templates/subscriptions_manage.html`
- `Backend/helper/own_bots.py`
- `Backend/helper/requests_manager.py`
- `Backend/helper/subscription_task_manager.py`
- `Backend/helper/utils.py`
- `Backend/pyrofork/plugins/group_security.py`
- `Backend/pyrofork/plugins/subscription.py`

Tests `test_personal_mode.py` and `test_shared_pages.py` were also removed
(they tested the flag and the hidden pages).

**Added**: `helper/personal.py` (`OWNER_TOKEN = "me"`, `addon_token`,
`addon_url`, `owner_token_data`, `resolve_token`, `is_owner`),
`tests/test_owner_identity.py` (27 assertions) pinning the model,
`tests/test_access_control.py` walking every router, the GitHub
workflow/templates, `CONTRIBUTING.md`, `docs/architecture.md`,
`docs/maintenance.md`, `requirements-dev.txt`, `bump-version.py`.

**Settings keys removed**: the `PERSONAL`-mode flag, `SUBSCRIPTION`,
`SUBSCRIPTION_GROUP_ID`, `APPROVER_IDS`, `hide_shared_pages`, `helper_tokens`.

**Behaviour now**
- `resolve_token(token)` returns the owner for **any** token, so old installed
  links keep working.
- `/start` answers only `OWNER_ID`; anyone else is silently ignored.
- Catalogs mark items `public` (listed) or `owner` (hidden but playable).
- The panel keeps its login.
- No tokens, plans, subscriptions, payments, requests, or own-bots remain
  anywhere in `Backend/`.

**Verification at merge time**: 1174 tests passed (4 deselected),
`ruff check .` clean, CI green on Python 3.11 / 3.12 / 3.13. An ASGI smoke
over `/`, `/media/manage`, `/catalogs`, `/franchises`, `/admin/dashboard`,
`/admin/tools`, `/admin/settings` returned 200 for all seven.

**Known leftovers after the conversion** (found while writing this document —
they are real, reproducible, and unfixed):
- `docs/usage.md` still has a **"Subscriptions"** section and a **"Users' own
  bots"** section describing helper bots and per-user streaming.
- `docs/usage.md`'s panel table still lists **Access** ("Tokens and users …
  revoke") and **Requests** (`/request`) rows; neither page exists.
- `docs/usage.md` says "Each token is a separate login; make one per person on
  the Access page" and, under franchises, "Choose a token…".
- `docs/troubleshooting.md` has "**A token stopped working** … Check it on the
  Access page", which can no longer happen.
- Orphaned Mongo collections (`api_tokens`, `sub_plans`, request collections)
  may remain in an existing database; nothing reads them.

---

## 13. Testing, linting, CI

```bash
pip install -r requirements-dev.txt      # or: uv sync --group dev
python -m pytest -q                      # 1174 passed, 4 deselected
ruff check .                             # F and E9 only
python -m compileall -q Backend tools tests update.py season2mpv.py bump-version.py
```

`pytest` config (`pyproject.toml`): `asyncio_mode = "auto"`,
`testpaths = ["tests", "Backend/tests"]`, `pythonpath = [".", "tools"]`,
`addopts = "-m 'not network'"`. The `network` marker covers live
TMDB/AniList/Jikan/nyaa calls and is off by default, so the suite needs no
internet, MongoDB or Telegram.

`ruff` is `line-length = 130`, `target-version = "py311"`, `select = ["F","E9"]`.
The comment in `pyproject.toml` names `ruff check --select B` as good
contributor work.

Coverage is collected only on Python 3.13 in CI (`--cov=Backend`, templates and
entry points omitted).

`tests/` (32 test modules; plus `tests/manual/_support.py` and three manual
checkers: `check_filler.py`, `check_indexer.py`, `check_watch_order.py`): `test_access_control.py` walks the routers and asks every GET
address without a login; `test_server.py` is the big integration file (1254
lines); `test_dependency_pins.py` fails when `requirements.txt` and `uv.lock`
disagree; `test_owner_identity.py` pins the owner model;
`test_updater.py` covers `update.py`'s safety checks.

CI (`.github/workflows/tests.yml`): 3.11/3.12/3.13 matrix, actions pinned to
commit SHAs, `fetch-depth: 0` for the coverage diff, plus a separate
`advisories` job on `pip-audit`. Also runs weekly (Mondays 05:00 UTC) so new
advisories surface without a push. No secrets, `permissions: contents: read`.

`requirements.txt` pins direct dependencies exactly; `uv.lock` records the same
versions and the dev group (`pytest`, `pytest-cov`, `pytest-asyncio`, `ruff`,
`pip-audit`).

---

## 14. Conventions in this codebase

- **Comments explain *why*.** Nearly every non-obvious function has a one-line
  `#` comment above it stating the reason it exists, in plain language. Match
  that style; do not add `"""` docstrings to small helpers.
- **Pure logic is separated from I/O.** `plan.py`, `name_cleaning.py`,
  `release_identity.py`, `quality_checker.py`, `split_files.py` and
  `watch_order.py` are importable without a database, a bot or network — that
  is what makes `tools/` possible.
- **Errors that must not break a response are caught and logged.** The
  formatter returns `None` on failure; catalog assembly wraps Mongo reads in
  `try/except` and falls back to the built-in list.
- **Serialized writes.** Insert paths take `db_lock`; `ScanManager`,
  `DbCheckManager` and `DuplicateManager` are singletons bound to `db` at boot.
- **Relative paths from the repo root.** Templates and static are resolved
  relative to the CWD.
- **Bounds everywhere.** Caches use `helper/bounded.py`, recent streams are a
  20-item deque, franchise entries cap at 5000, catalog names at 40 chars.

---

## 15. Known limits and hard-to-change modules

From `docs/architecture.md` (still accurate):

- Absolute episode numbers beyond the last provider season fall back to season 1.
- `Show E001-E167.mkv` ranges are not split into episodes.
- Split-cour second halves keep the first half's season numbering when the
  provider lists them as one season.
- Titled specials match English special names only.
- A show no provider lists can still be matched to a title with a similar name
  through the Cinemeta fallback (seen at score 0.75 with an invented name). An
  ID in the caption prevents it.
- Extras rules read the name without bracketed tags: `Show Movie OVA 1080p.mkv`
  is indexed as a film, `Show Movie OVA [1080p].mkv` is skipped correctly.
- `Show OP 01.mkv` is read as an episode of "Show OP".
- `tools/indexer.py --apply` is off (see §11.2).
- `asyncio.get_event_loop()` at import time and `datetime.utcnow()` are
  deprecated but still work on 3.11–3.13.

Modules to treat carefully: `metadata/{plan,parse,episode_maps}.py` (small
changes move real files — pin behaviour in `test_name_pipeline.py`,
`test_episode_resolution.py`, `test_special_placement.py`,
`test_title_matching.py` first), `custom_dl.py` + `clients.py` (streaming
performance, only testable against real Telegram), `database.py` (large, holds
the replace/delete paths), and `update.py` (resets a deployed folder to another
repository's code).

---

## 16. Documentation map

| File | Audience / content |
| --- | --- |
| `README.md` | What it is, features, requirements, installation, first-run, config table, "A server for one person", examples, tests |
| `docs/installation.md` | Linux/macOS, Windows, Docker, hosting platforms, optional packages, reachability, updating, checks |
| `docs/configuration.md` | Required keys, read-at-every-start keys, first-start values, the Settings page card by card, password reset, external services |
| `docs/usage.md` | Channels and roles, naming files, when a match is wrong, bot commands, panel pages, players, franchises, WebDAV, exports, backups |
| `docs/architecture.md` | Code layout, overview, entry points, start-up order, indexing and streaming flows, database, settings, external APIs, modules needing care, known limits, dev setup, common tasks |
| `docs/troubleshooting.md` | Startup, bot, indexing, playback, panel, reporting a problem |
| `docs/maintenance.md` | Weekly, monthly, per-release and one-time repository settings |
| `docs/library-tools.md` | The offline tools in `tools/`, what each writes |
| `CHANGELOG.md` | Current cycle plus history, including the one-owner change |
| `CONTRIBUTING.md`, `SECURITY.md` | Workflow; security policy and what is in scope |
| `CONTEXT.md` (this file) | The whole system in one place, including the leftovers in §12 |

---

## 17. Commands cheat sheet

```bash
# run the server (from the repo root)
python -m Backend
./start.sh                      # updater, then server
start.bat                       # Windows: creates config.env, prefers .venv
docker compose up -d --build

# quality gates
ruff check .
python -m pytest -q
python -m pytest -q -m network  # live provider calls (needs internet + keys)

# offline inspection
python tools/explain.py "Show S02E03 720p WEB-DL.mkv"
python tools/dump_all_filenames.py
python tools/indexer.py --dump filenames_report.txt --parse-only

# playback from a shell
python season2mpv.py "Show Name" --season 2

# github
gh pr view 4 --json state,mergeCommit,mergedAt
```

---

## 18. Where to start on the next task

- **Fixing the stale docs** (§12): `docs/usage.md` (Subscriptions, Users' own
  bots, the Access and Requests rows, "each token is a separate login",
  "choose a token") and `docs/troubleshooting.md` ("A token stopped working").
  These are the last visible traces of the removed multi-user layer.
- **Anything touching names/indexing**: reproduce with
  `python tools/explain.py "<name>"` first, then add a case to the matching
  test file before changing a rule.
- **Anything touching streaming**: `stream_routes.py` dispatch →
  `custom_dl.py` `ByteStreamer` → client selection; `tests/test_stream_range.py`
  and `test_custom_dl_stream.py` cover the parts that can run offline.
- **Anything touching routes**: remember endpoints are declared in `main.py`
  and implemented in `routes/api_routes.py`; `test_access_control.py` will
  catch an unauthenticated GET.
- **Panel work**: `templates/base.html` holds the nav, theme switch and the
  command palette; `set-theme` and `helper/passwords.py` are the auth edges.
