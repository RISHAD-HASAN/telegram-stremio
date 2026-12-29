from os import getenv, path

from dotenv import load_dotenv

load_dotenv(path.join(path.dirname(path.dirname(__file__)), "config.env"))

# Home of this project: default source for the version check and the updater
PROJECT_REPO = "https://github.com/RISHAD-HASAN/telegram-stremio"
PROJECT_BRANCH = "master"


def _int_env(key: str, default: int = 0) -> int:
    try:
        return int((getenv(key) or "").strip())
    except ValueError:
        return default


# Environment-backed configuration
class Telegram:
    # Required: Telegram clients
    API_ID              = _int_env("API_ID")
    API_HASH            = getenv("API_HASH", "")
    BOT_TOKEN           = getenv("BOT_TOKEN", "")

    # Required: Database URIs
    DATABASE = [db.strip() for db in (getenv("DATABASE") or "").split(",") if db.strip()]

    # Login mode: no bot and no MongoDB. The user's own Telegram login does the
    # bots' work, and the library is two files in DATA_DIR. It is an explicit switch
    # because a DATABASE or BOT_TOKEN can also come from Windows' own variables.
    LOGIN_MODE = getenv("LOGIN_MODE", "").strip().lower() == "true"
    DATA_DIR   = getenv("DATA_DIR", "").strip() or path.join(path.dirname(path.dirname(__file__)), "data")
    # Set by the Nuvio app that runs this server hidden: its requests carry the key
    # instead of a panel login, and the server stops when the app does.
    APP_KEY    = getenv("APP_KEY", "").strip()
    if LOGIN_MODE:
        DATABASE = [path.join(DATA_DIR, "tracking.db"), path.join(DATA_DIR, "library.db")]

    # Required: Server
    PORT     = _int_env("PORT", 8000)
    # This PC only. Set HOST=0.0.0.0 to let other devices connect (also set BASE_URL to this PC's address).
    HOST     = getenv("HOST", "").strip() or "127.0.0.1"
    OWNER_ID = _int_env("OWNER_ID")

    # Read/Write via SettingsManager
    REPLACE_MODE                  = getenv("REPLACE_MODE", "false").lower() == "true"
    # It deletes the second copy from Telegram, so in login mode the user has to turn it on
    DUPLICATE_PROTECTION          = getenv("DUPLICATE_PROTECTION", "false" if LOGIN_MODE else "true").lower() == "true"
    HIDE_CATALOG                  = getenv("HIDE_CATALOG", "false").lower() == "true"
    AUTH_CHANNEL                  = [c.strip() for c in (getenv("AUTH_CHANNEL") or "").split(",") if c.strip()]
    TMDB_API                      = getenv("TMDB_API", "")
    TVDB_API                       = getenv("TVDB_API", "")
    BASE_URL                      = getenv("BASE_URL", "").rstrip("/")
    ADMIN_USERNAME                = getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD                = getenv("ADMIN_PASSWORD", "admin")
    HTTP_PROXY_URL                = getenv("HTTP_Proxy_URL", "")

    # WebDAV (optional env fallback; prefer Settings page)


# Required settings that are missing or unusable, as messages for the person setting up
def config_problems() -> list[str]:
    problems = []
    if not Telegram.API_ID:
        problems.append("API_ID is missing or not a number. Get it from https://my.telegram.org.")
    if not Telegram.API_HASH:
        problems.append("API_HASH is missing. Get it from https://my.telegram.org.")
    if Telegram.LOGIN_MODE:
        return problems
    if not Telegram.BOT_TOKEN:
        problems.append("BOT_TOKEN is missing. Create a bot with @BotFather and paste its token.")
    if len(Telegram.DATABASE) < 2:
        problems.append(
            "DATABASE needs two MongoDB URIs separated by a comma: the tracking database first, then a storage database."
        )
    return problems


# Why a configured MongoDB URI cannot be used, in words that never include the URI
def _database_failure(exc: Exception) -> str:
    name = type(exc).__name__
    if name in ("InvalidURI", "ConfigurationError"):
        return "the URI is not valid"
    if name == "OperationFailure":
        return "the server rejected the user name or password"
    if name == "ServerSelectionTimeoutError":
        return "no answer from the server"
    return name


# Ping the tracking database and the first storage database before anything else starts
async def database_problems(timeout_ms: int = 8000) -> list[str]:
    if Telegram.LOGIN_MODE:
        return []
    from motor.motor_asyncio import AsyncIOMotorClient

    problems = []
    for index, uri in enumerate(Telegram.DATABASE[:2]):
        label = "tracking database (first URI)" if index == 0 else "storage database (second URI)"
        client = None
        try:
            client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=timeout_ms)
            await client.admin.command("ping")
        except Exception as exc:
            problems.append(f"The {label} cannot be reached: {_database_failure(exc)}.")
        finally:
            if client is not None:
                client.close()
    return problems
