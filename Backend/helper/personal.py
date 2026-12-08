"""Who is watching: the owner of this installation.

This server has one user. Every route serves the owner, whether or not the URL
carries a token segment, so an add-on that was installed before a link changed
still plays. Routes depend on :func:`resolve_token` for that reason: the token in
the path is decoration, and nothing else may decide who is watching.

There are no access tokens, plans or subscriptions. Keep the server on your own
machine or behind a login you trust: anyone who can reach the port can watch
what is in the library.
"""

from __future__ import annotations

from typing import Optional

from Backend.config import Telegram

# Path segment of the add-on URL. Kept in links that are already installed.
OWNER_TOKEN = "me"


def addon_token() -> str:
    """The token segment the server puts into the links it builds itself."""
    return OWNER_TOKEN


def addon_url(base_url: str) -> str:
    """The add-on manifest URL, from a base URL with or without a trailing slash."""
    base = (base_url or "").rstrip("/")
    return f"{base}/stremio/{addon_token()}/manifest.json"


def owner_token_data() -> dict:
    """The viewer record a route sees: the owner, with no limits and no expiry."""
    return {
        "token": OWNER_TOKEN,
        "name": "Owner",
        "user_id": Telegram.OWNER_ID or None,
        "is_admin": True,
        "expires_at": None,
        "limits": {"daily_limit_gb": 0, "monthly_limit_gb": 0},
        "config": {},
    }


async def resolve_token(token: Optional[str] = None) -> dict:
    """The owner, whoever the URL says.

    A token in the path is never rejected: it is what an add-on installed
    earlier still calls, and denying it would break a player for no gain.
    """
    return owner_token_data()


def is_owner(user_id: Optional[int]) -> bool:
    """Whether a Telegram user is the owner of this installation."""
    if user_id is None or not Telegram.OWNER_ID:
        return False
    try:
        return int(user_id) == int(Telegram.OWNER_ID)
    except (TypeError, ValueError):
        return False
