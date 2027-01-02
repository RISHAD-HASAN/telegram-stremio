<div align="center">

# Telegram Stremio

**Your Telegram channels as a film and series library for Stremio, Nuvio and mpv.**

[![Tests](https://github.com/RISHAD-HASAN/telegram-stremio/actions/workflows/tests.yml/badge.svg)](https://github.com/RISHAD-HASAN/telegram-stremio/actions/workflows/tests.yml)
![Python 3.11 or newer](https://img.shields.io/badge/Python-3.11%2B-3776AB)
[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)

[**Set up**](#set-up) ·
[Questions](#questions) ·
[What is new](CHANGELOG.md) ·
[Report a problem](https://github.com/RISHAD-HASAN/telegram-stremio/issues/new/choose)

![The library page with a demo library of Blender's open films](docs/library.webp)

</div>

---

Host this server on a VPS or your own PC. It reads the names of the files in your Telegram channels, finds their titles and
posters, and gives Stremio or Nuvio one add-on with everything in it. Videos stream straight from Telegram, without downloading
them first.

You run it once, and your friends use the same library: they install one add-on link in Nuvio or Stremio, without an account or
a server of their own.

> [!NOTE]
> The server comes without any films or series. It shows what is in the channels that you add. Use it only for files that you
> may watch and share.

## Features

- **A real library.** File names become films, series and anime with posters, seasons, episodes and specials.
- **One add-on.** Catalogs, search, streams and subtitles for Stremio, Nuvio and other players that take Stremio add-ons.
- **Good with anime.** Titles and episode numbers are checked with Kitsu, TVDB, TMDB and Cinemeta.
- **Split files.** A film in several parts is one stream that plays as one video, and you can jump anywhere in it.
- **A web page for everything.** Correct a title, scan channels, find second copies and dead links, make a backup.
- **Your own style.** Name the streams with AIOStreams templates, and choose where posters come from.
- **Two ways to run it.** With only your own Telegram login, or with bots and MongoDB for big libraries.

## Set up

You need [Python](https://www.python.org/downloads/) 3.11 or newer, and an API ID and API hash: log in at
[my.telegram.org](https://my.telegram.org), choose **API development tools**, and create an app with any name.

### 1. Install

Download this repository, open a terminal in its folder, and run these one after another.

**Windows (PowerShell)**

```powershell
python -m venv .venv
```

```powershell
$env:PYTHONUTF8 = 1; .venv\Scripts\pip install -r requirements.txt -c constraints.txt
```

```powershell
copy sample_config.env config.env
```

**Linux and macOS**

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt -c constraints.txt
```

```bash
cp sample_config.env config.env
```

### 2. Choose how it runs

| | Login mode | Bot mode |
|---|---|---|
| **Good for** | Starting quickly, for yourself | A VPS, friends, big libraries, and files that arrive all day |
| **Needs** | Your Telegram account | A bot that is an admin of your channels, and two MongoDB databases |
| **New files are added** | At every start, or when you scan | As they arrive |
| **Fill in `config.env`** | `API_ID`, `API_HASH`, `LOGIN_MODE=true` | `API_ID`, `API_HASH`, `BOT_TOKEN`, `DATABASE`, `OWNER_ID` |

Set your own `ADMIN_USERNAME` and `ADMIN_PASSWORD` too. They protect the web page.

> [!IMPORTANT]
> In bot mode, **Duplicate protection** is on from the start: it deletes the second copy of a file **from Telegram**. Turn it off
> in Settings if you want to keep both. In login mode it is off until you turn it on.

### 3. Start

On Windows, double-click `start.bat`. On Linux and macOS:

```bash
.venv/bin/python -m Backend
```

Open <http://127.0.0.1:8000> and log in. In login mode the page then asks for your phone number and Telegram's code. Add your
channels under **Settings**, and copy the add-on link on the **Tools** page into Stremio or Nuvio.

## Host it on a VPS and share it

These steps are for Linux, with the server in `/opt/telegram-stremio` and a domain that points to the VPS. Bot mode suits this
best: your own Telegram account stays out of it, and more bots can share the work.

1. Set your own `ADMIN_PASSWORD` in `config.env` before the first start: anyone will be able to open the login page. Later you
   can change it only in Settings.
2. Let the server start by itself. Save this as `/etc/systemd/system/telegram-stremio.service`, with the Linux user that owns
   the folder:

   ```ini
   [Unit]
   After=network-online.target
   Wants=network-online.target

   [Service]
   User=your-user
   WorkingDirectory=/opt/telegram-stremio
   ExecStart=/opt/telegram-stremio/.venv/bin/python -m Backend
   Restart=on-failure
   RestartSec=10

   [Install]
   WantedBy=multi-user.target
   ```

   ```bash
   sudo systemctl enable --now telegram-stremio
   ```

3. Give it HTTPS, which Stremio asks for. With [Caddy](https://caddyserver.com), `/etc/caddy/Caddyfile` needs only this, with your
   own domain:

   ```text
   films.example.com {
       reverse_proxy 127.0.0.1:8000
   }
   ```

   Leave `HOST` out of `config.env`, so that the server can only be reached through Caddy.

4. Open your domain, log in, and enter `https://films.example.com` as the **Base URL** in Settings.
5. Send your friends the add-on link from the **Tools** page.

   - **Nuvio:** Settings > Add-ons > Add Add-on, and paste the link.
   - **Stremio:** paste the link into the search field of the add-ons page.

Everyone has the same link, so you cannot shut out only one person: a new session secret in Settings ends the link for all. Every
video also passes through your VPS, so look at how much traffic it may use.

## Questions

<details>
<summary><b>Can I watch on my TV or phone?</b></summary>
<br>

Yes. The server only answers its own PC until you change that: set `HOST=0.0.0.0` in `config.env`, choose your own admin
password, and enter the PC's address as the base URL in Settings. Stremio itself may ask for an HTTPS address on other devices.

</details>

<details>
<summary><b>How do I start it with Windows, without a window?</b></summary>
<br>

Run `start.bat hidden` at sign-in. It tries again for a few minutes if the internet is not ready yet. `stop.bat` stops the server,
also when it has no window.

</details>

<details>
<summary><b>A file has the wrong title, or is missing.</b></summary>
<br>

Correct it on the **Media** page. To see how the server reads a name, without Telegram or a database:

```bash
python tools/explain.py "Harbor Lights S02E03 720p WEB-DL.mkv"
```

A name with the title and year, or the title and `S01E02`, works best.

</details>

<details>
<summary><b>Someone got my add-on link. What now?</b></summary>
<br>

Anyone who has the link can watch. Change the session secret in Settings: every old link stops working. Then install the add-on
again with the new link.

</details>

<details>
<summary><b>What can the bot do in Telegram?</b></summary>
<br>

It answers only its owner. `/start` sends the add-on link, and `/tidy` counts streams whose file is gone from Telegram.

</details>

<details>
<summary><b>Can I play a whole season in mpv?</b></summary>
<br>

Yes, `season2mpv.py` makes a playlist and opens mpv:

```bash
python season2mpv.py "Caminandes" --season 1
```

</details>

<details>
<summary><b>Where is the log?</b></summary>
<br>

`log.txt` has every detail; the terminal shows the short version. `CONSOLE_LOG_LEVEL=WARNING` in `config.env` shows only problems,
and `NO_COLOR=1` turns colours off.

</details>

## Privacy

- **Everything is yours.** This repository contains no account or key, and no server of this project is involved.
- **Film databases see names.** To find titles and posters, the server sends names and years from your files to them.
- **Keep private:** `config.env`, the `data` folder and session files. Whoever has them can use your Telegram account or bot. More
  in [SECURITY.md](SECURITY.md).

## For developers

| Path | What it is |
|---|---|
| `Backend/pyrofork` | The connection to Telegram, and the bot's commands |
| `Backend/helper` | Scanning, reading names, finding titles, the library, split files |
| `Backend/fastapi` | The add-on, the streams and the web page |
| `tools` | Shows how a file name is read |
| `tests` | The tests; they need no Telegram account |

Help is welcome: start with [CONTRIBUTING.md](CONTRIBUTING.md).

## License and credits

[GPL-3.0](LICENSE). The code started from [weebzone/Telegram-Stremio](https://github.com/weebzone/Telegram-Stremio) and has been
changed a lot since. The connection to Telegram is [Pyrofork](https://github.com/Mayuri-Chan/pyrofork).

This project is not affiliated with Telegram, Stremio, Nuvio or any of the services above.
