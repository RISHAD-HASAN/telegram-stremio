import json

from fastapi import APIRouter, HTTPException, Request

from Backend.config import Telegram
from Backend.helper.analytics import record_stream_start
from Backend.helper.cf_live import apply_report
from Backend.helper.cf_stream import verify_worker_request
from Backend.helper.session_auth import get_active_session_string
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

router = APIRouter(tags=["Cloudflare"])


# Only the Cloudflare Worker (holding the shared secret) may call these routes
async def _verified_body(request: Request) -> tuple:
    body = await request.body()
    signed = (request.method, request.url.path, body, request.headers.get("x-cf-time", ""), request.headers.get("x-cf-sig", ""))
    if verify_worker_request(*signed):
        return body, None
    raise HTTPException(status_code=401, detail="Bad signature")


# Telegram credentials the Worker needs to stream: API app, bot pool, optional userbot
@router.get("/api/cf/config")
async def cf_config(request: Request):
    await _verified_body(request)
    tokens = [Telegram.BOT_TOKEN, *SettingsManager.current().multi_tokens]
    try:
        user_session = await get_active_session_string() or ""
    except Exception as e:
        LOGGER.warning(f"[CF] Could not load userbot session: {e}")
        user_session = ""
    return {
        "api_id": Telegram.API_ID,
        "api_hash": Telegram.API_HASH,
        "bots": [t for t in dict.fromkeys(tokens) if t],
        "user_session": user_session,
    }


# Stream-start analytics and live streams reported by the Worker
@router.post("/api/cf/usage")
async def cf_usage(request: Request):
    body, _ = await _verified_body(request)
    data = json.loads(body or b"{}")
    for start in data.get("starts") or []:
        token = str(start.get("token") or "")
        if not token:
            continue
        await record_stream_start(token, "Owner", str(start.get("ip") or ""), str(start.get("ua") or ""))
    # Live streams, so the dashboard shows Cloudflare streams too
    if isinstance(data.get("streams"), list) and data.get("member"):
        try:
            await apply_report(str(data["member"]), data.get("client_index"), data.get("dc"), data["streams"])
        except Exception as e:
            LOGGER.error(f"[CF] Live stream report failed: {e}")
    return {"ok": True}
