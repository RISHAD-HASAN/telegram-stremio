"""Token resolution for the Stremio add-on URL.

Two modes share every route:

* token mode (default) — the add-on URL carries an access token and
  :func:`verify_token` checks it, its expiry, subscription and data limits.
* personal mode (``PERSONAL=true``) — there are no tokens. The add-on URL uses
  the fixed word ``me`` (``/stremio/me/manifest.json``), and whoever reaches
  the server is the owner. Point this at one machine or keep it behind a
  private network: in this mode the add-on URLs are the library, and anyone
  who can reach the port can watch.

Routes depend on :func:`resolve_token`, never on the token in the path, so the
two modes cannot drift apart.
"""

from __future__ import annotations

from fastapi import HTTPException

from Backend.config import Telegram
from Backend.helper.settings_manager import SettingsManager

# Path segment used instead of a token in personal mode
PERSONAL_TOKEN = "me"


def personal_mode() -> bool:
    """True when this installation serves the owner without tokens."""
    return bool(Telegram.PERSONAL)


def addon_token() -> str:
    """The token segment of the add-on URL for this installation."""
    return PERSONAL_TOKEN if personal_mode() else ""


def addon_url(base_url: str, token: str = "") -> str:
    """The manifest URL a player is given, without a trailing slash on base.

    On a personal server the token segment is always ``me``. Otherwise it is the
    token the caller names, or a bare manifest path when it names none (the
    settings page has no single token to show).
    """
    base = (base_url or "").rstrip("/")
    if personal_mode():
        return f"{base}/stremio/{addon_token()}/manifest.json"
    if not token:
        return f"{base}/stremio/manifest.json"
    return f"{base}/stremio/{token}/manifest.json"


def _owner_token_data() -> dict:
    """Token-shaped data for the owner: no limits, no expiry, admin."""
    usage = {"total_bytes": 0}
    return {
        "token": PERSONAL_TOKEN,
        "name": "Owner",
        "user_id": Telegram.OWNER_ID or None,
        "is_admin": True,
        "subscription_exempt": True,
        "expires_at": None,
        "limits": {"daily_limit_gb": 0, "monthly_limit_gb": 0},
        "usage": usage,
        "limit_exceeded": None,
        "limit_video": None,
        "subscription_expired": False,
        "config": {},
    }


async def resolve_token(token: str | None = None) -> dict:
    """Validate the token that a player sent, or return the owner in personal mode.

    In personal mode the ``me`` word (or any token, so an old installed link
    keeps working) resolves to the owner.
    """
    if personal_mode():
        return _owner_token_data()

    from Backend.fastapi.security.tokens import verify_token

    if not token:
        raise HTTPException(status_code=401, detail="Invalid or expired API token")
    return await verify_token(token)


def token_for_broadcast() -> str | None:
    """Token to put into links the server makes for itself (playlists, .strm files).

    In personal mode that is the fixed word; otherwise the first token in the
    database, as before.
    """
    if personal_mode():
        return PERSONAL_TOKEN
    return None


def hide_shared_pages() -> bool:
    """Whether the token, plan and request pages should be hidden.

    Personal installations rarely want them; the value can still be overridden
    per installation through the ``hide_shared_pages`` setting.
    """
    try:
        configured = SettingsManager.current().hide_shared_pages
    except Exception:
        configured = None
    if configured is None:
        return personal_mode()
    return bool(configured)
