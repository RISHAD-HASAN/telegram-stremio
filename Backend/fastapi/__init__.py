import socket

import uvicorn

from Backend.config import Telegram
from Backend.fastapi.main import app

# Uvicorn server bound to the FastAPI app
Port = Telegram.PORT
config = uvicorn.Config(
    app=app,
    host=Telegram.HOST,
    port=Port,
    loop="auto",
    http="auto",
    timeout_keep_alive=60,
    timeout_graceful_shutdown=5,
    # Uvicorn's own lines go through Backend.logger (log.txt + the
    # compact terminal formatter) instead of uvicorn's separate format,
    # and per-request access lines are off entirely.
    log_config=None,
    access_log=False,
)
server = uvicorn.Server(config)


# Opens the web server's port; raises OSError when another copy already has it
def open_port() -> socket.socket:
    family = socket.AF_INET6 if ":" in Telegram.HOST else socket.AF_INET
    return socket.create_server((Telegram.HOST, Telegram.PORT), family=family)
