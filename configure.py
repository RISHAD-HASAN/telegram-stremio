"""Asks for what only you can know and writes config.env. start.bat and setup.sh run this at the first start."""

import re
import secrets
import sys
from pathlib import Path

# config.env is read by python-dotenv and by Docker: these characters mean something to one of them
PLAIN = r"[^\s#$'\"`\\]"


def ask(question: str, pattern: str, hint: str, default: str | None = None) -> str:
    while True:
        answer = input(f"{question}: ").strip()
        if not answer and default is not None:
            return default
        if re.fullmatch(pattern, answer):
            return answer
        print(f"  {hint}")


def questions(docker: bool) -> tuple[dict, str]:
    """The lines of config.env, and the domain (Docker only)."""
    print("\nTelegram Stremio: a few questions, then it starts.\n")
    print("1) Log in at https://my.telegram.org, choose 'API development tools' and create an app with any name.")
    values = {
        "API_ID": ask("   API ID", r"\d{1,12}", "The API ID is a number."),
        "API_HASH": ask("   API hash", r"[0-9a-fA-F]{32}", "The API hash has 32 letters and digits."),
    }
    print("\n2) How should it read your channels?")
    print("   1 = with your own Telegram account: quick, nothing else needed")
    print("   2 = with a bot and two MongoDB databases: for big libraries, new files appear at once")
    if ask("   1 or 2 [1]", "[12]", "Type 1 or 2.", "1") == "1":
        values["LOGIN_MODE"] = "true"
    else:
        address = rf"mongodb(\+srv)?://(?:(?!,){PLAIN})+"
        values["BOT_TOKEN"] = ask("   Bot token from @BotFather", r"\d+:[\w-]{30,}", "It looks like 123456789:ABC...")
        first = ask("   First MongoDB address", address, "It starts with mongodb:// or mongodb+srv://")
        second = first
        while second == first:
            second = ask("   Second MongoDB address, another one", address, "It starts with mongodb:// or mongodb+srv://")
        values["DATABASE"] = f"{first},{second}"
        values["OWNER_ID"] = ask("   Your numeric Telegram ID (ask @userinfobot)", r"\d{1,15}", "The ID is a number.")
    print("\n3) The login of the web page. The user name is admin.")
    made = secrets.token_urlsafe(12)
    values["ADMIN_PASSWORD"] = ask("   Password, or Enter to get a good one", PLAIN + "{8,}",
                                   "At least 8 characters, without spaces, quotes and # $ ` \\", made)
    if values["ADMIN_PASSWORD"] == made:
        print(f"   Your password: {made}   Write it down.")
    domain = ""
    if docker:
        print("\n4) A domain that points to this machine gives you HTTPS, for friends and other devices.")
        print("   No domain? https://www.duckdns.org has free ones. Without one, only this machine can open the server.")
        domain = ask("   Domain, or Enter for none", r"(?i)([a-z0-9-]+\.)+[a-z][a-z0-9-]+", "Only the name, like films.example.com",
                     "").lower()
        if domain:
            values["BASE_URL"] = f"https://{domain}"
    return values, domain


def write(path: Path, values: dict) -> None:
    path.touch(mode=0o600)
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8", newline="\n")


def main(folder: str = ".", docker: str = "") -> None:
    config = Path(folder) / "config.env"
    if config.exists():
        print(f"{config} is already there and stays as it is.")
        return
    values, domain = questions(bool(docker))
    if domain:  # read by compose.yaml
        write(Path(folder) / ".env", {"COMPOSE_PROFILES": "https", "DOMAIN": domain})
    write(config, values)
    print("\nSaved in config.env. Keep that file private.\n")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nStopped. Nothing was saved.")
