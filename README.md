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

![The library page in the Night theme, with a demo library of Blender's open films](docs/library.webp)

<sub>A demo library with drawn posters. Yours shows the real posters of your files.</sub>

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

You need an API ID and API hash: log in at [my.telegram.org](https://my.telegram.org), choose **API development tools**, and
create an app with any name. The setup asks for them, and for everything else.

### The quick way

| | Download | Then |
|---|---|---|
| **Windows** | [telegram-stremio-windows.zip](https://github.com/RISHAD-HASAN/telegram-stremio/releases/latest/download/telegram-stremio-windows.zip) | Unpack it and double-click `start.bat` |
| **VPS, Linux, macOS** | [telegram-stremio-linux.zip](https://github.com/RISHAD-HASAN/telegram-stremio/releases/latest/download/telegram-stremio-linux.zip) | Unpack it and run `sh setup.sh`, or use the line below |

**VPS, Linux or macOS.** This line needs no download. The setup installs Docker if it is missing (on macOS, install
[Docker Desktop](https://www.docker.com/products/docker-desktop) first), downloads the
[package](https://github.com/RISHAD-HASAN/telegram-stremio/pkgs/container/telegram-stremio), asks a few questions and starts
the server. With a domain it also sets up HTTPS. The server starts by itself after a reboot.

```bash
sh -c "$(curl -fsSL https://raw.githubusercontent.com/RISHAD-HASAN/telegram-stremio/master/setup.sh)"
```

Run the same line again to update. Your settings are in `~/telegram-stremio`, and your library is kept.

**Windows.** The first start installs what is missing, Python included, and asks the same questions. To update, unpack the new ZIP
over the old folder: your settings and library stay.

Then open <http://127.0.0.1:8000>, or your domain, and log in as `admin`. In login mode the page then asks for your phone number
and Telegram's code. Add your channels under **Settings**, and copy the add-on link on the **Tools** page into Stremio or Nuvio.

### Login mode or bot mode?

| | Login mode | Bot mode |
|---|---|---|
| **Good for** | Starting quickly, for yourself | A VPS, friends, big libraries, and files that arrive all day |
| **Needs** | Your Telegram account | A bot that is an admin of your channels, and two MongoDB databases |
| **New files are added** | At every start, or when you scan | As they arrive |
| **Fill in `config.env`** | `API_ID`, `API_HASH`, `LOGIN_MODE=true` | `API_ID`, `API_HASH`, `BOT_TOKEN`, `DATABASE`, `OWNER_ID` |

> [!IMPORTANT]
> In bot mode, **Duplicate protection** is on from the start: it deletes the second copy of a file **from Telegram**. Turn it off
> in Settings if you want to keep both. In login mode it is off until you turn it on.

<details>
<summary><b>Set up by hand, without Docker</b></summary>
<br>

You need [Python](https://www.python.org/downloads/) 3.11 to 3.13. Download this repository, open a terminal in its folder, and
run these one after another:

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt -c constraints.txt
```

```bash
.venv/bin/python configure.py
```

```bash
.venv/bin/python -m Backend
```

`sample_config.env` explains every setting of `config.env`.

</details>

## Share it with friends

1. Rent a VPS and point a domain to its address. [DuckDNS](https://www.duckdns.org) has free ones. Ports 80 and 443 must be open.
2. Run the setup above on the VPS and enter the domain when it asks. Bot mode suits this best: your own Telegram account stays
   out of it, and more bots can share the work.
3. Open your domain, log in, and send your friends the add-on link from the **Tools** page.

   - **Nuvio:** Settings > Add-ons > Add Add-on, and paste the link.
   - **Stremio:** paste the link into the search field of the add-ons page.

Everyone has the same link, so you cannot shut out only one person: a new session secret in Settings ends the link for all. Every
video also passes through your VPS, so look at how much traffic it may use.

<details>
<summary><b>I already have a web server on the VPS</b></summary>
<br>

Enter no domain in the setup. Let your web server pass the domain on to `127.0.0.1:8000`, and enter `https://your-domain` as the
**Base URL** in Settings. In [Caddy](https://caddyserver.com) that is:

```text
films.example.com {
    encode
    reverse_proxy 127.0.0.1:8000
}
```

</details>

## Questions

<details>
<summary><b>Can I watch on my TV or phone?</b></summary>
<br>

Yes. The server only answers its own PC until you change that: set `HOST=0.0.0.0` in `config.env` (with Docker, change the port in
`compose.yaml` to `"8000:8000"` instead), and enter the PC's address as the base URL in Settings. Stremio itself may ask for an HTTPS address on other devices.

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
