import sys
from datetime import datetime
from logging import CRITICAL, DEBUG, ERROR, INFO, WARNING, Filter, Formatter, StreamHandler, basicConfig, getLogger
from logging.handlers import RotatingFileHandler
from os import getenv, path

import pytz
from dotenv import load_dotenv

DEFAULT_TIMEZONE = "Asia/Kolkata"

# The logger is imported before Backend.config, so config.env is read here too
load_dotenv(path.join(path.dirname(path.dirname(__file__)), "config.env"))


# Time zone for log lines and bot messages: TIMEZONE in config.env, e.g. "Europe/Berlin"
def _load_timezone():
    name = (getenv("TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
    try:
        return pytz.timezone(name), None
    except pytz.UnknownTimeZoneError:
        return pytz.timezone(DEFAULT_TIMEZONE), name


TIMEZONE, _unknown_timezone = _load_timezone()


# Formatter that renders timestamps in the configured time zone
class ZoneFormatter(Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, TIMEZONE)
        return dt.strftime(datefmt or "%d-%b-%y %I:%M:%S %p")


# ---------------------------------------------------------------------------
# Terminal (console) presentation
#
# log.txt keeps the original plain format below, unchanged, so log files
# stay exactly as they have always been for diagnosis. The terminal gets a
# compact line instead:  HH:MM:SS  LEVEL<padded>  message,  with the time
# dimmed and the level coloured (INFO green, WARNING yellow, ERROR red) on
# a real console. Colours are never written to log.txt, and never emitted
# when stdout is not a terminal or NO_COLOR is set.
#
# The terminal also hides per-file / per-request INFO chatter (metadata
# fetching and matching during a scan, stream-request lines, per-bot
# command-setup repeats). Those lines still go to log.txt in full; only
# this handler's filter drops them, and only at INFO level -- warnings and
# errors always show. Set CONSOLE_LOG_LEVEL=WARNING in config.env (or the
# OS environment) to show only warnings/errors in the terminal.
# ---------------------------------------------------------------------------

_RESET = "\033[0m"
_DIM = "\033[90m"
_LEVEL_COLORS = {
    DEBUG: "\033[36m",
    INFO: "\033[32m",
    WARNING: "\033[33m",
    ERROR: "\033[31m",
    CRITICAL: "\033[1;31m",
}


def _enable_windows_vt() -> bool:
    # Legacy Windows consoles need ENABLE_VIRTUAL_TERMINAL_PROCESSING before
    # they render ANSI colours; Windows Terminal / modern conhost may already
    # have it on. Best effort only: any failure just leaves colours off.
    try:
        from ctypes import byref, c_uint32, windll

        kernel32 = windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = c_uint32()
        if not kernel32.GetConsoleMode(handle, byref(mode)):
            return False
        enabled = 0x0004  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        if mode.value & enabled:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | enabled))
    except Exception:
        return False


def _stdout_supports_color() -> bool:
    if getenv("NO_COLOR") is not None:
        return False
    if not sys.stdout.isatty():
        return False
    if sys.platform.startswith("win"):
        return _enable_windows_vt()
    return True


class ConsoleFormatter(ZoneFormatter):
    # Compact terminal line: "11:07:03  INFO     message"
    # (level padded to 7 chars so messages line up; continuation lines of
    # multi-line messages / tracebacks are indented under the message)
    def __init__(self, color=False):
        # format() below builds the whole line itself; ZoneFormatter renders
        # whatever datefmt format() hands it, so the inherited %-format is
        # never used for output
        super().__init__("%(message)s")
        self._color = color

    def format(self, record):
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"
        message = message.replace("\n", "\n" + " " * 19)
        time_text = self.formatTime(record, "%H:%M:%S")
        level = f"{record.levelname:<7}"
        if self._color:
            time_text = f"{_DIM}{time_text}{_RESET}"
            level = f"{_LEVEL_COLORS.get(record.levelno, '')}{level}{_RESET}"
        return f"{time_text}  {level}  {message}"


# INFO lines the terminal skips (they remain in log.txt). Prefixes are the
# per-file metadata lines emitted during scans -- "Fetching ... metadata",
# provider hit/miss/match lines ([ANIME]/[KITSU]/[MOVIE]/[SERIES]/[TVDB],
# Cinemeta/TMDb result lines, per-episode [EP_MAPS] mappings) -- plus
# per-request and per-bot startup repeats. Warnings/errors are never
# filtered (see ConsoleFilter).
_QUIET_PREFIXES = (
    "Fetching TV metadata",
    "Fetching Movie metadata",
    "[ANIME]",
    "[KITSU]",
    "[MOVIE]",
    "[SERIES]",
    "[SPECIAL]",
    "[TITLELESS]",
    "[TVDB]",
    "[SUBTITLE] Stored",
    "[USERBOT] Stream request:",
    "Cinemeta ",
    "TMDb '",
    "Logger initialized",
)
_QUIET_CONTAINS = (
    "existing commands. Deleting them",
    "Bot commands updated successfully.",
)


class ConsoleFilter(Filter):
    def filter(self, record):
        if record.levelno != INFO:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        if message.startswith("[EP_MAPS]"):
            # Keep the one-off dataset load lines, hide per-episode mappings
            return "Downloaded" in message or "loaded:" in message
        if message.startswith(_QUIET_PREFIXES):
            return False
        return not any(part in message for part in _QUIET_CONTAINS)


# Ensure stdout and stderr handle utf-8 cleanly on Windows
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Root logging configuration: log.txt (plain, full detail, original format)
# and the terminal (compact, coloured when supported, quieter).
formatter = ZoneFormatter("[%(asctime)s] [%(levelname)s] - %(message)s", "%d-%b-%y %I:%M:%S %p")
file_handler = RotatingFileHandler("log.txt", maxBytes=5_000_000, backupCount=1, encoding="utf-8", errors="replace")
stream_handler = StreamHandler(sys.stdout)
file_handler.setFormatter(formatter)
stream_handler.setFormatter(ConsoleFormatter(color=_stdout_supports_color()))
stream_handler.addFilter(ConsoleFilter())
_console_levels = {"DEBUG": DEBUG, "INFO": INFO, "WARNING": WARNING, "ERROR": ERROR, "CRITICAL": CRITICAL}
stream_handler.setLevel(_console_levels.get((getenv("CONSOLE_LOG_LEVEL") or "INFO").strip().upper(), INFO))

basicConfig(handlers=[file_handler, stream_handler], level=INFO)

getLogger("httpx").setLevel(ERROR)
getLogger("pyrogram").setLevel(ERROR)
getLogger("pyrogram.session.session").setLevel(WARNING)  # "Waiting for N seconds": Telegram's limits
getLogger("fastapi").setLevel(ERROR)
# The web server's own lines use the format above too (see
# Backend/fastapi/__init__.py: log_config=None, access_log=False)
getLogger("uvicorn").setLevel(INFO)
getLogger("uvicorn.access").setLevel(WARNING)

LOGGER = getLogger(__name__)
LOGGER.setLevel(INFO)
LOGGER.info(f"Logger initialized, time zone {TIMEZONE.zone}.")
if _unknown_timezone:
    LOGGER.warning(f"TIMEZONE \"{_unknown_timezone}\" is not a known time zone name, using {DEFAULT_TIMEZONE}.")
