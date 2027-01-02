"""The questions of the first start. Run: python -m pytest tests"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

import configure

HASH = "0123456789abcdef" * 2
TOKEN = "123456789:" + "A" * 35


def _answer(monkeypatch, *answers):
    left = iter(answers)
    monkeypatch.setattr("builtins.input", lambda question: next(left))


def test_login_mode_needs_four_answers(tmp_path, monkeypatch, capsys):
    _answer(monkeypatch, "12345", HASH, "", "")
    configure.main(str(tmp_path))
    values = dotenv_values(tmp_path / "config.env")
    assert values.pop("ADMIN_PASSWORD") in capsys.readouterr().out
    assert values == {"API_ID": "12345", "API_HASH": HASH, "LOGIN_MODE": "true"}
    assert not (tmp_path / ".env").exists()


def test_wrong_answers_are_asked_again_and_a_domain_turns_https_on(tmp_path, monkeypatch):
    first, second = "mongodb://127.0.0.1:27017/a", "mongodb+srv://u:p%40w@c.example.net/?retryWrites=true&w=majority"
    _answer(
        monkeypatch, "abc", "12345", "short", HASH, "2", "no token", TOKEN, "http://x", first, first, second, "@me", "42",
        "short", "with space 1", "a#b$c'd\"e", "good-password", "https://films.example.com/", "Films.Example.com",
    )
    configure.main(str(tmp_path), "docker")
    assert dotenv_values(tmp_path / "config.env") == {
        "API_ID": "12345", "API_HASH": HASH, "BOT_TOKEN": TOKEN, "DATABASE": f"{first},{second}", "OWNER_ID": "42",
        "ADMIN_PASSWORD": "good-password", "BASE_URL": "https://films.example.com",
    }
    assert dotenv_values(tmp_path / ".env") == {"COMPOSE_PROFILES": "https", "DOMAIN": "films.example.com"}


def test_settings_that_are_there_stay(tmp_path, monkeypatch):
    (tmp_path / "config.env").write_text("API_ID=1\n")
    _answer(monkeypatch)
    configure.main(str(tmp_path), "docker")
    assert (tmp_path / "config.env").read_text() == "API_ID=1\n"


@pytest.mark.skipif(sys.platform != "win32", reason="start.bat is for Windows")
def test_start_bat_sets_everything_up_at_the_first_start(tmp_path):
    home = tmp_path / "a folder"
    (home / "Backend").mkdir(parents=True)
    for name in ("start.bat", "configure.py"):
        shutil.copy(Path(__file__).parent.parent / name, home)
    for name in ("requirements.txt", "constraints.txt", "Backend/__init__.py"):
        (home / name).touch()
    (home / "Backend" / "__main__.py").write_text("import sys; print('runs with', sys.prefix)")
    done = subprocess.run(
        [str(home / "start.bat")], input=f"12345\n{HASH}\n\n\n\n", capture_output=True, text=True, timeout=150,
    )
    assert dotenv_values(home / "config.env")["API_ID"] == "12345", done.stdout + done.stderr
    assert f"runs with {home / '.venv'}" in done.stdout

    def start_again():
        return subprocess.run([str(home / "start.bat")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60).stdout

    assert "Installing the parts" not in start_again()
    (home / "constraints.txt").write_text("# a new version\n")
    assert "Installing the parts" in start_again()
    assert "Installing the parts" not in start_again()
