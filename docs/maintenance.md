# Maintenance

Jobs that keep the project healthy. None of them run by themselves; each one
is done by hand and checked by the test workflow.

## Every week

**Advisories.** The `advisories` job of the test workflow runs
`pip-audit -r requirements.txt` every Monday and on every push. A new advisory
turns the job red before it turns into a bug report. Accepted exceptions are
listed in the workflow and explained in [SECURITY.md](../SECURITY.md).

**Dependabot.** `.github/dependabot.yml` bumps the commit pins of the GitHub
Actions weekly. Each bump arrives as a pull request with the test suite as the
check; merge it when the matrix is green. Python packages are deliberately
not bumped automatically, because `requirements.txt` and `uv.lock` have to
change together (below).

## Every month

**Python dependencies.**

```bash
pip install -r requirements-dev.txt
python -m pytest                 # before the change
# change one pin in requirements.txt and pyproject.toml
uv lock --upgrade-package <name> # refresh uv.lock for that package only
python -m pytest
pip-audit -r requirements.txt
```

Start the server once afterwards: one of the pinned packages (guessit,
parse-torrent-title, pyrofork) can change how file names are read without
failing a unit test. `uv sync --locked` in the Docker build fails when the lock
file and `pyproject.toml` disagree, so a forgotten `uv lock` is caught before
the image ships.

**Metadata from the original project.**
`https://github.com/weebzone/Telegram-Stremio` publishes releases now and then.
The histories are unrelated; apply their changes file by file as described in
[architecture.md](architecture.md#common-tasks), never by taking a whole file.
The places that break most often are the Stremio add-on manifest (catalog
names, folder layout), the Nuvio collection artwork (it is loaded from the
original repository over jsDelivr) and the provider APIs.

## Every release

1. Bump the version: `python bump-version.py patch` (or `minor`, `major`).
2. Move the unreleased notes of `CHANGELOG.md` under the new version number.
3. `python -m pytest` and `ruff check .`.
4. Commit, then tag `v<version>` and push the tag:

   ```bash
   git tag -a v5.3.6 -m "v5.3.6"
   git push origin master --follow-tags
   ```

   Running installations compare their version with `Backend/__init__.py`
   on the update branch of their configured source, so the update notice
   appears once the bumped version is on that branch.

A GitHub Release is worth creating from the tag, with the `CHANGELOG.md`
section as its body: it is what a new user sees first, and Docker or a manual
download can attach the source archive there.

## Once, in the repository settings

The code cannot do these:

- **Branch protection on `master`**: require the `pytest (3.11)`,
  `pytest (3.12)`, `pytest (3.13)` and `advisories` checks before merging, and
  disallow force pushes. The test workflow is the only gate today.
- **Dependabot alerts and security updates**: watch the actions pins and the
  Python dependencies from the Security tab.
- **Topics**: `stremio`, `stremio-addon`, `telegram`, `media-server`,
  `python`, `fastapi`, `self-hosted`, `webdav`, `mpv`. Topics are how people
  find a self-hosted project on GitHub search; a repository without them is
  nearly invisible there.
- **About box**: a one-line description, the documentation link and a
  screenshot of the web panel; keep the screenshot in `docs/screenshots/`
  when you add one.
- **Releases**: create them from the tags, latest first. An empty Releases
  page makes a project look abandoned.
- **Wiki off, Discussions on** if questions are expected: issues stay for bugs.
