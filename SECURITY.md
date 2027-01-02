# Security

Only the newest version on the `master` branch gets fixes.

## Report a problem

Please do not open a public issue. Use
[**Report a vulnerability**](https://github.com/RISHAD-HASAN/telegram-stremio/security/advisories/new) instead; only the
maintainer sees it. Say what an attacker can do and how to repeat it. Leave out your own keys, tokens and links.

## What to know

- The server listens only on its own PC (`127.0.0.1`). Before you set `HOST=0.0.0.0`, change the admin password: it is `admin` until
  you do.
- To reach it over the internet, put it behind a reverse proxy with HTTPS. The limit on wrong logins counts each
  visitor only when the proxy runs on the same machine.
- The add-on link is a secret. Who has it can watch everything that your account or bot can read. A new session secret in Settings
  ends all old links.
- `config.env`, the `data` folder and session files hold logins without extra encryption. If someone may have copied them, end the
  session in Telegram under Settings > Devices and make a new bot token with @BotFather.
