# Changelog

## Unreleased

**Security**

- Names of files and subtitles can no longer act as code in the web page.
- A file in Telegram can no longer choose that the browser shows it as a page; only video and audio types are passed on.
- A password with special letters no longer causes an error at login.

**Better**

- Searching for series is almost twice as fast.
- The server starts with every version of Pyrofork, and the package versions that were tested are listed in `constraints.txt`.
- The README explains how to host the server on a VPS and share it with friends.
- More than 6,000 lines that nothing used are gone, with offline tools that could not run, or only looked: `diagnose_library.py`,
  `repair_library.py`, `indexer.py` and `audit_filename_report.py`. `season2mpv.py` lost `--no-filler` and `--watch-order`, which
  did nothing: the server has no such data.

**Fixed**

- The server no longer keeps a record of every stream that was played.

## 5.3.5

- The version before this changelog started.
