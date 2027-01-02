# Changelog

## Unreleased

**Security**

- Names of files and subtitles can no longer act as code in the web page.
- A file in Telegram can no longer choose that the browser shows it as a page; only video and audio types are passed on.
- A password with special letters no longer causes an error at login.

**Better**

- Searching for series is almost twice as fast.
- The server starts with every version of Pyrofork, and the package versions that were tested are listed in `constraints.txt`.
- About 2,500 lines that nothing used are gone, with two offline tools that could not run: `diagnose_library.py` and `repair_library.py`.

**Fixed**

- The server no longer keeps a record of every stream that was played.

## 5.3.5

- The version before this changelog started.
