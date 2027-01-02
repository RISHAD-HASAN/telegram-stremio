"""Who may watch: everyone who has the add-on link.

There is one link for the owner and their friends. Every add-on and stream URL carries a secret token
segment, derived from the session secret, and a URL without it is refused.
Changing the session secret therefore changes every link: reinstall the add-on.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Optional

from fastapi import HTTPException

from Backend.config import Telegram
from Backend.helper.settings_manager import SettingsManager

# How the owner is named in viewer records. Not a credential.
OWNER_TOKEN = "me"


def addon_token() -> str:
    """The secret token segment of every add-on and stream URL."""
    secret = SettingsManager.current().session_secret
    if not secret:  # an empty key would make the token guessable
        raise HTTPException(status_code=503, detail="Settings are not loaded yet")
    return hmac.new(secret.encode(), b"addon", hashlib.sha256).hexdigest()[:32]


def token_matches(token: Optional[str]) -> bool:
    return hmac.compare_digest((token or "").encode(), addon_token().encode())


def addon_url(base_url: str) -> str:
    """The add-on manifest URL, from a base URL with or without a trailing slash."""
    base = (base_url or "").rstrip("/")
    return f"{base}/stremio/{addon_token()}/manifest.json"


def owner_token_data() -> dict:
    """The viewer record a route sees, with no limits and no expiry."""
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
    """The owner, if the URL carries the secret token."""
    if not token_matches(token):
        raise HTTPException(status_code=403, detail="Invalid link. Reinstall the add-on.")
    return owner_token_data()


def is_owner(user_id: Optional[int]) -> bool:
    """Whether a Telegram user is the owner of this installation."""
    if user_id is None or not Telegram.OWNER_ID:
        return False
    try:
        return int(user_id) == int(Telegram.OWNER_ID)
    except (TypeError, ValueError):
        return False
