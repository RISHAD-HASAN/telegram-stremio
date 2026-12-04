import asyncio
import logging
import secrets
import sys
from traceback import format_exc

from pyrogram import idle
from starlette.middleware.sessions import SessionMiddleware

from Backend import __version__, db
from Backend.config import Telegram, config_problems, database_problems
from Backend.fastapi import server
from Backend.fastapi.main import app
from Backend.helper import subscription_task_manager
from Backend.helper.link_checker import DeadLinkChecker
from Backend.helper.own_bots import reload_helpers, running_clients, sweep_copies, warm_pools
from Backend.helper.passwords import verify_password
from Backend.helper.pinger import ping
from Backend.helper.pyro import restart_notification, setup_bot_commands
from Backend.helper.scan_manager import dbcheck_manager, duplicate_manager, scan_manager
from Backend.helper.session_auth import get_active_session_string
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
import Backend.pyrofork.bot as botmod
from Backend.pyrofork.bot import StreamBot
from Backend.pyrofork.clients import initialize_clients

loop = asyncio.get_event_loop()


def _asyncio_exception_handler(loop, context):
    exception = context.get("exception")
    # Silence harmless Windows socket close / reset artifacts (WinError 10054 / 10053)
    # when video players (MPV, Stremio, browser) seek or disconnect from video streams
    if isinstance(exception, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    if isinstance(exception, OSError) and getattr(exception, "winerror", None) in (10054, 10053):
        return
    msg = str(context.get("message", ""))
    if "_call_connection_lost" in msg or "ConnectionResetError" in str(exception):
        return
    loop.default_exception_handler(context)


loop.set_exception_handler(_asyncio_exception_handler)

# The web server's task, kept so that shutdown can wait for it
server_task = None

# Longest wait for the web server, and for one Telegram client, at shutdown
SERVER_STOP_SECONDS = 8
CLIENT_STOP_SECONDS = 15


# Boot every subsystem then idle the bot
async def start_services():
    global server_task
    try:
        LOGGER.info(f"Initializing Telegram Stremio v-{__version__}")
        await asyncio.sleep(1.2)

        await db.connect()
        await asyncio.sleep(1.2)

        await SettingsManager.initialize(db)
        app.add_middleware(SessionMiddleware, secret_key=SettingsManager.current().session_secret or secrets.token_hex(32))
        if verify_password("admin", SettingsManager.current().admin_password):
            LOGGER.warning("The web panel still uses the default admin password. Change it under Settings.")
        await asyncio.sleep(0.5)

        await scan_manager.load(db)
        dbcheck_manager.bind_db(db)
        duplicate_manager.bind_db(db)
        await asyncio.sleep(0.3)

        await db.reload_extra_databases(SettingsManager.current().extra_databases)
        await asyncio.sleep(0.5)

        await StreamBot.start()
        StreamBot.username = StreamBot.me.username
        LOGGER.info(f"Bot Client : [@{StreamBot.username}]")
        await asyncio.sleep(1.2)

        if botmod.Userbot is None:
            stored_session = await get_active_session_string()
            if stored_session:
                botmod.build_userbot(stored_session)
                LOGGER.info("Loaded Userbot session from encrypted storage.")

        if botmod.Userbot is not None:
            await botmod.Userbot.start()
            botmod.Userbot.username = botmod.Userbot.me.username
            LOGGER.info(f"Userbot Client : [@{botmod.Userbot.username}]")
        else:
            LOGGER.info("Userbot not configured — running with StreamBot only.")
        await asyncio.sleep(1.2)

        LOGGER.info("Initializing Multi Clients...")
        await initialize_clients()
        from Backend.fastapi.routes.stream_routes import warm_streamers
        warm_streamers()
        LOGGER.info(f"Helper bots: {await reload_helpers()} active")
        loop.create_task(sweep_copies())
        loop.create_task(warm_pools())
        await asyncio.sleep(2)

        await setup_bot_commands(StreamBot)
        await asyncio.sleep(2)

        LOGGER.info('Initializing Telegram Stremio Web Server...')
        await restart_notification()
        server_task = loop.create_task(server.serve())
        loop.create_task(ping())

        link_checker_task = DeadLinkChecker(db, app, check_interval_hours=24)
        loop.create_task(link_checker_task.start())

        await subscription_task_manager.sync(StreamBot)

        LOGGER.info("Telegram Stremio Started Successfully!")
        await idle()
    except Exception:
        LOGGER.error("Error during startup:\n" + format_exc())


# Every Telegram client that is connected, each one once
def _connected_clients() -> list:
    found = {}
    for client in [StreamBot, botmod.Userbot, *botmod.multi_clients.values(), *running_clients()]:
        if client is not None and getattr(client, "is_connected", False):
            found[id(client)] = client
    return list(found.values())


# A client that fails or hangs must not keep the others from stopping
async def _stop_client(client) -> None:
    try:
        await asyncio.wait_for(client.stop(), CLIENT_STOP_SECONDS)
    except (Exception, asyncio.CancelledError) as e:
        LOGGER.warning(f"Telegram client '{getattr(client, 'name', '?')}' did not stop cleanly: {e!r}")


# Web server, then the Telegram clients, then the remaining tasks, then the database
async def stop_services():
    try:
        LOGGER.info("Stopping services...")

        # The web server first, so that no request uses a client that is closing
        if server_task is not None and not server_task.done():
            server.should_exit = True
            await asyncio.wait({server_task}, timeout=SERVER_STOP_SECONDS)

        # The clients while their own worker tasks still run: pyrogram waits
        # for those workers when it stops, and fails if they were cancelled
        await asyncio.gather(*(_stop_client(c) for c in _connected_clients()))

        pending_tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in pending_tasks:
            task.cancel()
        await asyncio.gather(*pending_tasks, return_exceptions=True)

        await db.disconnect()
        LOGGER.info("Services stopped successfully.")
    except Exception:
        LOGGER.error("Error during shutdown:\n" + format_exc())


if __name__ == '__main__':
    problems = config_problems()
    if problems:
        LOGGER.error("The configuration is incomplete:\n" + "\n".join(f"  - {p}" for p in problems))
        LOGGER.error("Copy sample_config.env to config.env, fill in the values and start again.")
        logging.shutdown()
        sys.exit(1)
    if not Telegram.OWNER_ID:
        LOGGER.warning("OWNER_ID is not set: the bot's owner commands will not answer anyone.")

    problems = loop.run_until_complete(database_problems())
    if problems:
        LOGGER.error("MongoDB is not available:\n" + "\n".join(f"  - {p}" for p in problems))
        LOGGER.error("Check that MongoDB is running and that DATABASE in config.env is correct, then start again.")
        logging.shutdown()
        sys.exit(1)

    try:
        loop.run_until_complete(start_services())
    except KeyboardInterrupt:
        LOGGER.info('Service Stopping...')
    except Exception:
        LOGGER.error(format_exc())
    finally:
        loop.run_until_complete(stop_services())
        loop.stop()
        logging.shutdown()
