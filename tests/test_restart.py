"""The Restart button stops the app cleanly and start.bat starts it again, also without a window. Run: python -m pytest tests"""

import asyncio
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import Backend
import Backend.fastapi as web
from Backend.config import Telegram
from Backend.fastapi.routes import api_routes


def test_button_stops_like_ctrl_c(monkeypatch):
    sent = []
    monkeypatch.setattr(Backend, "RESTART_REQUESTED", False)
    monkeypatch.setattr(signal, "raise_signal", sent.append)
    asyncio.run(api_routes._perform_restart(delay=0))
    assert sent == [signal.SIGINT] and Backend.RESTART_REQUESTED


def _stand_in(home, code):
    (home / "Backend").mkdir(parents=True)
    for name in ("start.bat", "stop.bat"):
        shutil.copy(Path(__file__).parent.parent / name, home)
    (home / "config.env").touch()
    (home / "Backend" / "__init__.py").touch()  # a full package, so that the real app can never run in its place
    (home / "Backend" / "__main__.py").write_text(code)


@pytest.mark.skipif(sys.platform != "win32", reason="start.bat is for Windows")
@pytest.mark.parametrize("code, starts", [(42, 2), (0, 1), (1, 1)])
def test_start_bat_starts_again_only_when_asked(tmp_path, code, starts):
    home = tmp_path / "a folder"  # the real path has a space too
    # A stand-in app: ends with `code` the first time and with 0 after that
    _stand_in(home, (
        "import sys, pathlib\n"
        "f = pathlib.Path('starts'); n = len(f.read_text()) if f.exists() else 0\n"
        f"f.write_text('x' * (n + 1)); sys.exit({code} if n == 0 else 0)\n"
    ))
    done = subprocess.run([str(home / "start.bat")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert len((home / "starts").read_text()) == starts
    assert "Server stopped" in done.stdout


def test_second_copy_cannot_take_the_port(monkeypatch):
    monkeypatch.setattr(Telegram, "HOST", "127.0.0.1")
    monkeypatch.setattr(Telegram, "PORT", 0)
    with web.open_port() as first:
        monkeypatch.setattr(Telegram, "PORT", first.getsockname()[1])
        with pytest.raises(OSError):
            web.open_port()


@pytest.mark.skipif(sys.platform != "win32", reason="start.bat is for Windows")
def test_hidden_start_tries_again_and_stop_bat_ends_it(tmp_path):
    home = tmp_path / "a folder"
    # Fails the first time (no internet yet), then keeps running
    _stand_in(home, (
        "import pathlib, sys, time\n"
        "f = pathlib.Path('starts'); n = len(f.read_text()) if f.exists() else 0\n"
        "f.write_text('x' * (n + 1))\n"
        "if n == 0: sys.exit(1)\n"
        "while True: pathlib.Path('alive').write_text(str(time.time())); time.sleep(0.2)\n"
    ))
    hidden = subprocess.Popen(f'conhost.exe --headless "{home / "start.bat"}" hidden')
    try:
        for _ in range(80):
            if (home / "alive").exists():
                break
            time.sleep(0.5)
        assert (home / "starts").read_text() == "xx"
    finally:
        done = subprocess.run([str(home / "stop.bat")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert "Server stopped" in done.stdout
    hidden.wait(timeout=10)
    last = (home / "alive").read_text()
    time.sleep(1)
    assert (home / "alive").read_text() == last
    again = subprocess.run([str(home / "stop.bat")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert "not running" in again.stdout
