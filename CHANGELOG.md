# Changelog

Notable changes in this repository. Version numbers follow the project this
code started from,
[weebzone/Telegram-Stremio](https://github.com/weebzone/Telegram-Stremio); a
release here contains the release of that project with the same number plus
the changes listed, so the two can be compared.

## Unreleased

Changes to the add-on for Stremio and Nuvio, after a comparison with the
upstream add-on code, to Rescan Metadata, and a review of upstream and its
451 forks for work published after 5.3.5.

### From forks

- Playback, from the fork of Aravind Sivan (`aravindsivan-dev`), four commits
  kept under his name: every piece read from Telegram is checked for its
  length; a refreshed file reference must still point at the same file;
  pieces read in the last 45 seconds are reused (up to 64 MiB), so
  overlapping seeks of a player do not fetch them twice; a `HEAD` request is
  answered without opening a stream; the title lookup no longer delays the
  first bytes; a split upload that is a Matroska or WebM video is announced
  as video, not as an archive part; the dashboard shows playback through a
  Cloudflare Worker; a usage limit counts only the current day or month.
- Settings > Cloudflare has a Test connection button, from the fork of
  `micasa96`: one signed request tells whether the Worker answers and
  accepts the secret. Nothing is saved.
- Not taken: upstream commit 43ec937 ("Prioritize Cinemeta for episode
  metadata retrieval"). In this code it gave a sequel listed under its own
  name the title and thumbnail of the same episode number of season 1
  (12 of 30 live lookups, see `tests/test_sequel_entries.py`).

### Added

- Rescan Metadata accepts a link to a page of the other kind: a TMDb movie
  page for an entry stored as a series, or a series page for a film. The
  entry takes the title, artwork and description of that page, keeps its
  episodes and files, and gets a local ID. An IMDb ID is tried as a film and
  as a series.
- Streams carry `behaviorHints.bingeGroup`, so autoplay of the next episode
  stays on the same quality and route (direct, proxy or Cloudflare), and
  `behaviorHints.filename`, which subtitle add-ons use to match the release.
- Settings > Catalog Name: a name of your own for the library's catalog in
  Stremio and Nuvio (at most 40 characters). The catalog of the newest
  uploads carries that name for films and for series; the rating-sorted
  catalog carries the name followed by "Popular". Empty keeps the built-in
  names. The catalog IDs do not change, so the row order and the hidden rows
  set in the app stay as they are.
- Franchises (new page in the panel): anime that belong together, found
  through the relations AniList lists between titles (prequel, sequel, side
  story, spin-off and the like). Similar names alone never group two titles.
  Titles outside the library connect two that are in it and are listed as
  "not in the library". AniList is read only by "Find franchises" and after
  a library sync, at most once per title in 14 days; opening a franchise or
  a playlist never calls it. Finding franchises again keeps what was done
  by hand (a saved order, a typed name, titles added, titles removed), and
  drops no title when AniList could not be read completely.
- Four orders per franchise. Recommended is the story order from AniList
  until you save your own; Release sorts every episode and movie by air date
  and says how many dates it had to estimate; Chronological and Custom exist
  once you save them, and fall back to Recommended, saying so, until then.
  A saved order is a list of whole titles, episode ranges and single
  episodes, so a movie can sit between two episodes. The editor shows what
  the order will play before it is saved and reports entries that add
  nothing, episodes without a file, and titles the order leaves out.
- One playlist for a whole franchise:
  `/api/media/playlist/franchise.m3u8?franchise_id=...&order=...&quality=...`.
  It uses the same links, subtitles and split-file handling as the per-title
  playlist. With `token=` it lists only what that token may see; without one
  it needs an admin session. Files the link checker found removed from
  Telegram are left out.
- A franchise switched on with "Show in the add-on" appears in Stremio and
  Nuvio as one series holding the whole franchise in its default order, so
  "next episode" runs from one title into the next, and as a "Franchises"
  catalog that lists its titles in watch order. The Nuvio collection
  "Franchises & Universes" gets a folder per franchise. Nothing is shown
  until a franchise is switched on.

### Changed

- Catalog pages, the details page and the permission check no longer load
  the file lists of every title they touch. A catalog row reads the title
  data only; the details page reads the episodes without their files.
- A search in Stremio or Nuvio asks the database only for the type of the
  row it fills (films or series), so a page of results is a full page.
- The preview picture cache, the stream title cache, the file reference cache
  and the two caches of the usage statistics have a size limit. Before, they
  grew for as long as the server ran.
- The poster service template `{type}` receives `series` for series. Before,
  it always received `movie`.
- The four built-in catalogs are named "Telegram Recently Added" and
  "Telegram Popular". Nuvio and Stremio title a home row with the catalog
  name and the type only ("Popular - Movie"), which did not tell the rows of
  this add-on from those of another. The catalog IDs are unchanged.
- The watch-order group written by `tools/indexer.py` is now named after the
  lowest AniList id of the franchise (`anilist-20`), so it stays the same
  from run to run; it used to be a running number.
- A failed AniList relations request is no longer remembered until the next
  restart; the next run asks again.

### Removed

- The repository holds only what is needed to install and run the server.
  The test suite, the GitHub Actions and Dependabot configuration, the issue
  and pull request templates, `CONTRIBUTING.md`, `docs/architecture.md`,
  `requirements-dev.txt` and `bump-version.py` are no longer part of it.

### Fixed

- Found by comparing the add-on's answers with what the Nuvio app reads
  (`tests/test_nuvio_client.py`):
  - An episode without a known air date was sent with yesterday's date.
    Nuvio showed that date on the episode and, once the previous episode was
    watched more than a day ago, marked the next one "New episode" in
    Continue Watching. Such an episode is now sent without a date.
  - An episode without a still of its own was sent with a "no image"
    placeholder, which Nuvio also used for its Continue Watching card. It
    now gets the picture of the series; the placeholder remains for a series
    that has none.
  - The Nuvio collection files named catalogs that the add-on does not list:
    "Trending Now", and any catalog hidden on the Catalogs page or for the
    token. Nuvio opens such a folder tab with "Addon not found". A
    collection file now names only catalogs of the token's manifest.
- Rescan Metadata read the number in a TMDb movie link as a series number
  when the entry was a series, and the other way round, and answered "No
  matches found." The link is now looked up as the page it names.
- Stopping the server with Ctrl+C ended in a `CancelledError` traceback and
  left the Telegram clients and the database connection open. The web server
  now stops first, then every Telegram client, then the remaining tasks.
- A helper bot that Telegram refused at start-up stopped the whole server
  with `TypeError: cannot unpack non-iterable NoneType object` (upstream
  issue 164). The bot is now left out and the others carry on.
- A request that never played (a `HEAD`, or a player that dropped the
  connection before the first bytes) stayed counted as a running stream on
  its bot, still so after two minutes in a test. The least busy bot is
  chosen by that count.
- Two usage reports at a change of day could reset each other's count. The
  rollover and the count are now one database update; a MongoDB older than
  4.2, which cannot do that, falls back to the separate steps.

## 5.3.5

The previous version published in this repository was 5.0.5.

### Upstream

- Brought up to upstream release 5.3.5. This includes, among other things,
  Cloudflare Worker streaming, users' own bots with helper bots, the stream
  formatter and the Render blueprint. See the upstream repository for its
  release notes.
- Not taken from upstream: the Trending catalogs fed by TMDB, the search
  inside custom catalogs, catalog links by `auto_` key, the Tag files button
  and the donation entry in the stream list.

### Added

- `/missing`: lists the episodes missing from indexed shows; `find` searches
  the chats of the user session for them, `fill` copies them into the channel,
  `fill sorted` keeps the channel in episode order.
- `/resolve_nyaa` and the Batch Topic & Range Resolver: index a range of
  batch-release files using the file list of a nyaa.si torrent.
- `/sync_all`: AniList metadata sync and `.strm` / `.nfo` export for Jellyfin,
  Emby and Kodi, also available as automatic sync.
- Episode lookup by episode title for uploads whose file name has no show
  title.
- Watch-order grouping and filler flags for anime (AniList, Jikan).
- Offline library tools in `tools/`, including `dump_all_filenames.py`, which
  the other tools expected but which was missing from the tree.
- `TIMEZONE` setting for log lines and bot messages.
- Start-up checks: missing Python packages, an unsupported Python version,
  missing required settings and an unreachable MongoDB are reported in plain
  words and the server exits with code 1.
- Documentation under `docs/`, `CONTRIBUTING.md`, `SECURITY.md`, a test
  workflow for GitHub Actions and issue and pull request templates.

### Changed

- File names are cleaned and planned in dedicated modules
  (`helper/name_cleaning.py`, `helper/metadata/plan.py`) before the provider
  lookup.
- Absolute episode numbers are mapped into later seasons using the provider's
  season list instead of being filed under season 1.
- Specials: numbered specials (`SP1`, `OVA 2`) map to the n-th full-length
  special; specials with a title in the name are matched by that title;
  creditless openings and endings are skipped.
- Duplicate handling identifies a release by more than its title
  (`helper/release_identity.py`), so different resolutions of the same
  episode are kept side by side.
- `update.py` does nothing unless an update source is configured and never
  modifies an ordinary git checkout. Before, it deleted the `.git` directory
  of the folder it was run in.
- The Restart App button works without `uv` by falling back to the running
  Python interpreter.
- The default update source and the User-Agent sent to the anime APIs name
  this repository.
- The library scripts moved from the repository root to `tools/`, and the
  three standalone check scripts to `tests/manual/`. Commands change from
  `python indexer.py` to `python tools/indexer.py`. They can be started from
  any directory and write their reports to the current one.
- `--apply` of `tools/indexer.py`, `tools/repair_library.py` and
  `tools/reindex_full_pipeline.py` is switched off. These tools now only
  report. The write path stored streams under an identifier the server cannot
  decode, kept the wrongly filed entry, wrote to every storage database and
  took its backup after the change. `--apply` of the two nyaa tools is not
  affected.
- Path arguments of the library tools accept absolute Windows paths and `~`.
- `sample_config.env` lists every setting that is read, with the required
  ones first.
- `SETUP.md` was replaced by `docs/installation.md`.

### Security

- aiohttp, FastAPI, Starlette and python-multipart raised to the releases
  that close the advisories published for the earlier pins (request, Range
  and form parsing). `uv.lock`, which the Docker image installs from, had
  fallen behind `requirements.txt` and is aligned with it again; a test keeps
  the two in step.
- The generated API pages `/docs`, `/redoc` and `/openapi.json`, which listed
  every admin route to anyone, are no longer served.
- Cross-origin answers no longer carry `Access-Control-Allow-Credentials`.
  Players and Stremio Web still reach the add-on from other origins.
- The self-update has no source until one is entered. Before, a settings
  record without one fell back to this repository.
- The Docker build installs exactly what `uv.lock` records instead of
  resolving the dependencies again during the build.
- The test workflow pins its actions to commits, checks the dependencies for
  advisories on every push and weekly, and has read-only permissions.
  Dependabot keeps the action pins current.

### Fixed

- The page shown after too many failed sign-in attempts was built with a call
  form that newer Starlette releases no longer accept.
- The M3U playlist export answered without a login and, when called without a
  token, wrote the first access token in the database into the playlist. It
  now requires an admin session or a valid token.
- `/stream/stats` listed the files currently being streamed without a login.
- `/open/<app>/<type>/<id>` inserted its path parameter into the page without
  checking it.
- With MongoDB unreachable, the server used to log a successful connection and
  start with default settings, including the default admin login.
- `tools/diagnose_library.py` called a database method that does not exist and
  could not run. It now also stops when a storage database cannot be read,
  where a partial comparison would have reported every file as missing.
- `tools/reindex_full_pipeline.py` started its second step with an option that
  step does not accept, so a dry run always ended in an error.
- The bot menu listed `/set`, which has no handler, and missed `/sync_all`.
- `bump-version.py --help` ended in a traceback.
- `.dockerignore` misspelled the season2mpv configuration file.

### Removed

- `USER_SESSION_STRING` from the configuration template. It was not read; the
  user session is set up on the Settings page.
- The committed episode map cache under
  `Backend/helper/metadata/.episode_maps_cache/` (14 MB). It is downloaded on
  first use and is now ignored by git.
- `Backend/helper/custom_filter.py`, which nothing imported, and
  `Backend/tests/test_quality_standalone.py`.
