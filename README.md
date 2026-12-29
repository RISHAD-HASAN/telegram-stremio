# Telegram Stremio

Personal Telegram-to-Stremio bridge: files you leech with your bots into your
Telegram channels are indexed, enriched with metadata (TMDB / TVDB / AniList /
Cinemeta), and served to Stremio/Nuvio/mpv as streamable catalogs with
HTTP-range seeking. Large files stream in 1 MiB pieces straight from Telegram
(mid-file seeks use 512 KiB pieces so the first frame lands faster); multi-part
files can play as one continuous stream.

No account, key or library is in this repository; everyone uses their own.

## Run

1. Python 3.11+ on Windows.
2. `pip install -r requirements.txt` (once; into the venv `start.bat` uses).
3. Copy `sample_config.env` to `config.env` and fill it in, or keep your existing one (bot token, API id/hash,
   MongoDB URIs — two comma-separated, tracking DB first).
4. Double-click `start.bat`. Existing Telegram sessions continue to work.
   `start.bat hidden` is for Windows startup (it retries until the internet is up);
   `stop.bat` stops the server, also when it has no window.
   The web UI is at `http://127.0.0.1:8000/` — log in with `ADMIN_USERNAME` /
   `ADMIN_PASSWORD` from `config.env` (default `admin` / `admin`; change it
   under Settings → Admin Authentication).

### Without a bot and MongoDB (login mode)

Set only `LOGIN_MODE=true`, `API_ID` and `API_HASH` in `config.env`; a bot token
or database is ignored. The web page then asks you to log in to Telegram with your phone
number, and your own account scans and streams. Add the IDs of the channels and groups that
have your files under Settings; they are scanned for new files at every start. Extra bot tokens are
optional and only speed up streaming. The library and the login are in
the `data` folder (`DATA_DIR` moves it): do not share that folder. Your account
never posts messages, and duplicate protection, which deletes files from
Telegram, is off until you turn it on in Settings.

The server accepts connections from this PC only. To play from other devices,
set `HOST=0.0.0.0` in `config.env` and set the base URL to this PC's address.
Add-on and stream links carry a secret token: anyone who has a link can watch,
and changing the session secret replaces every link.

The bot commands are `/start` (addon link) and `/tidy` (count dead streams; remove them on the Tools page).
New files arriving in your channels are indexed automatically; edits and
deletions in Telegram are handled too.

## Tests

`pip install pytest mongomock_motor`, then `python -m pytest tests`.

## Removed during cleanup (2026-12-26)

- The **Admin** nav option/page (`/admin/dashboard`) only. The rest of the
  web UI is kept: login, Home dashboard, Media, Tools, Settings, backup,
  themes/PWA. (An earlier build removed the whole panel by mistake; this is
  corrected.)
- Custom catalogs, anime Franchises, Global Search across chats, Nyaa batch
  resolver, targeted range scan, gap reconciliation (`/missing`), consolidate
  tool, new-content announcements.
- Automated Sync & Virtual Library: AniList/Jellyfin/Emby sync, NFO export,
  WebDAV filesystem, Cloudflare Worker streaming mode, HTTP/MediaFlow proxy
  URL rewriting.
- Version checker, keep-alive pinger, self-updater (`update.py`), broken
  `install.bat` (use `pip install -r requirements.txt`).
- Dead multi-user records code. (Jinja2 + python-multipart are required again
  for the web UI login/forms; aiohttp is only a transitive dependency now.)
- Individual "(Part 1/2)" stream entries for split files — only the
  "(Continuous)" stream is listed now (byte-split parts play as one joined
  file everywhere; standalone-header parts play via mpv EDL).

Built-in Stremio catalogs (latest/top/search per media type), metadata,
streaming, EDL continuous playback, subtitles and thumbnails are unchanged.

## Offline tools (`tools/`)

`indexer.py` (offline library indexer), `diagnose_library.py`,
`repair_library.py`, `audit_filename_report.py`, `explain.py` — run them from
inside the `tools/` folder. Root helpers: `dump_tg_filenames.py`,
`season2mpv.py` (mpv playlist generator).

## Notes

- Original project backed up separately (`tg-stremio-original-backup.zip`)
  before this cleanup; Telegram session files were not copied into this
  cleaned tree — use your existing sessions/config as-is.

- Terminal output is the short version (`HH:MM:SS  LEVEL  message`,
  coloured on a real console). Per-file metadata detail during scans
  and per-request lines are hidden from the terminal but still written
  in full to `log.txt`. Set `NO_COLOR=1` to turn terminal colours off,
  or `CONSOLE_LOG_LEVEL=WARNING` in `config.env` to show only
  warnings/errors in the terminal.

## License and credits

GPL-3.0, see `LICENSE`. The server started from
[weebzone/Telegram-Stremio](https://github.com/weebzone/Telegram-Stremio). This project is not affiliated with it, or with Telegram.
