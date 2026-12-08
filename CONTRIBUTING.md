# Contributing

Bug reports and pull requests are welcome.

## Reporting a bug

Open an issue and include:

- the version (first line of the log, or the dashboard),
- how the server is installed (Python version and operating system, or Docker),
- what you did, what you expected and what happened,
- the relevant part of the log.

For indexing problems, the exact file name or caption matters more than
anything else. Remove bot tokens, database URIs and channel IDs before
posting. Security problems go through [SECURITY.md](SECURITY.md), not the
issue tracker.

## Changing the code

```bash
git clone https://github.com/RISHAD-HASAN/telegram-stremio.git
cd telegram-stremio
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest                 # ~30 s, no MongoDB, no Telegram
ruff check .                     # the lint step of CI
python -m pytest --cov=Backend   # coverage report (terminal)
```

The tests run without MongoDB, Telegram or network access. Four tests call
live metadata APIs; they are marked `network` and skipped by default
(`pytest -m network` runs only those). `uv` is optional: `uv sync --locked
--group dev` creates the same environment from `uv.lock`, which is what the
Docker image installs.
[docs/architecture.md](docs/architecture.md) explains the layout and points
out the modules that need care; [docs/maintenance.md](docs/maintenance.md)
lists the jobs that have to be done regularly (dependencies, advisories,
releases, the metadata stack of the original project).

Guidelines:

- Keep a pull request to one topic.
- Add or adjust a test when you change how file names are parsed or matched.
  Use invented titles in tests, not names from a real channel.
- Do not commit `config.env`, session files, logs, database exports or
  anything else from a running installation. `.gitignore` covers the usual
  ones.
- Existing behaviour that users rely on (settings, URLs, bot commands, the
  database layout) should keep working. Say so in the pull request when a
  change is not backwards compatible.
- Update the documentation and `CHANGELOG.md` when behaviour changes.
- Follow the style of the surrounding code. Comments describe what the code
  does, not how it came about.
- Do not add a dependency for something the standard library or an existing
  pin does. A new runtime dependency means `requirements.txt`, `pyproject.toml`
  and `uv.lock` change together (see [docs/maintenance.md](docs/maintenance.md)).
- Catch the narrowest exception you can. A bare `except Exception` hides the
  reason a stream failed and turns a bug into a wrong result; if it is really
  the right thing, log it with context.

## Where to start

Good first contributions, roughly in order of size:

1. **Tests for an untested module.** Coverage is around 35% overall;
   `helper/task_manager.py`, `helper/zip_stream.py`, `helper/watch_order.py`
   and `helper/requests_manager.py` have almost none.
2. **A lint rule.** `pyproject.toml` currently enables only `F` and `E9`.
   `ruff check --select B` (bugbear: loop variables captured by closures,
   `zip` without `strict`, function calls in default arguments) reports about
   150 findings; fixing one module at a time and widening the rule is welcome.
3. **A bug from the issue tracker** labelled `good first issue`.

## Licence

The project is licensed under GPL-3.0. Contributions are accepted under the
same licence.
