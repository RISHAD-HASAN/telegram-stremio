# Contributing

Bug reports, ideas and pull requests are welcome.

Never post your API hash, login code, bot token, database address, phone number or add-on link. Report a security problem
[in private](SECURITY.md).

## Change the code

1. Install the server as the [README](README.md#set-up) says, then the tools for the tests:

   ```bash
   .venv/bin/pip install pytest pytest-xdist ruff -c constraints.txt
   ```

   On Windows, the programs are in `.venv\Scripts` instead of `.venv/bin`.

2. Make the change, with a test that fails without it.
3. Run the same checks as GitHub:

   ```bash
   .venv/bin/python -m pytest tests -n auto
   ```

   ```bash
   .venv/bin/ruff check --select F --ignore F811 Backend tests tools configure.py season2mpv.py dump_tg_filenames.py
   ```

4. Open a pull request. One topic per pull request, and say what a user notices.

The tests need no Telegram account or database. Some run only on Windows.

By contributing you agree that your work is published under the [GPL-3.0](LICENSE).
