#!/usr/bin/env python3
# dump_tg_filenames.py — dump every file name + caption from Telegram channels. No indexing, no DB writes.
# Splits the ID range across ALL your logins: BOT_TOKEN + the app's extra bot tokens (+ user session if asked).
# Put next to config.env. Extra bot tokens / auth channels are read from the app's settings in MongoDB.
#
#   python dump_tg_filenames.py                      # all bots, channels = AUTH_CHANNEL
#   python dump_tg_filenames.py --app-session        # all bots + your user login (stop the app first)
#   python dump_tg_filenames.py -1001234567890       # explicit channel id(s)
#
# Output: filenames.txt, one name per line (caption, else file name — same rule as the live scan). Rewritten each run.
#   --full also writes tg_dump.jsonl (message ids), which only dump_thumbs.py needs.
# Bot logins are cached in tool_sessions/ (keep that folder private).
import argparse, asyncio, json, os, re
from dotenv import load_dotenv
from pyrogram import Client
from pyrogram.errors import FloodWait

BATCH, DELAY, PROBE = 200, 0.5, "🔄"
HERE = os.path.dirname(os.path.abspath(__file__))


def mongo(collection, _id):
    from pymongo import MongoClient
    uri = [u.strip() for u in os.environ["DATABASE"].split(",") if u.strip()][0]
    return MongoClient(uri, serverSelectionTimeoutMS=8000)["dbFyvio"][collection].find_one({"_id": _id}) or {}


def app_session():
    # user login saved by the app: state/user_session, base62 + zlib encoded
    import zlib
    n = 0
    for ch in mongo("state", "user_session")["session"]:
        n = n * 62 + "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ".index(ch)
    return json.loads(zlib.decompress(n.to_bytes((n.bit_length() + 7) // 8, "big")))


def settings():
    try:
        return mongo("settings", "app_settings")
    except Exception as e:
        print("MongoDB settings not readable, using config.env only:", type(e).__name__)
        return {}


def channel_ids(cli):
    # CLI > AUTH_CHANNEL > app settings; bare ids get the -100 prefix
    chans = cli or [c.strip() for c in os.environ.get("AUTH_CHANNEL", "").split(",") if c.strip()] \
        or [str(c).strip() for c in settings().get("auth_channels") or []]
    if not chans:
        raise SystemExit("no channel: pass a channel id or set AUTH_CHANNEL in config.env")
    return [int(c if c.startswith("-100") else "-100" + c.lstrip("-")) for c in chans]


async def retry(fn, *a, **k):
    while True:
        try:
            return await fn(*a, **k)
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)


async def open_clients(chats, use_user, session=None):
    # returns [(client, is_user)] — only logins that start AND can read every channel
    tokens = [os.environ.get("BOT_TOKEN", "")] + list(settings().get("multi_tokens") or [])
    tokens = list(dict.fromkeys(t.strip() for t in tokens if t and t.strip()))  # unique
    logins = [(f"bot{t.split(':')[0]}", {"bot_token": t}, False) for t in tokens]
    if session or use_user or not tokens:
        logins.append(("user", {"session_string": session or app_session(), "in_memory": True}, True))
    os.makedirs(os.path.join(HERE, "tool_sessions"), exist_ok=True)
    out = []
    for name, kw, is_user in logins:
        c = Client(name, api_id=int(os.environ["API_ID"]), api_hash=os.environ["API_HASH"],
                   workdir=os.path.join(HERE, "tool_sessions"), no_updates=True, sleep_threshold=100, **kw)
        try:
            await c.start()
            if is_user:  # a fresh user session must see its dialogs before it can resolve a channel id
                async for _ in c.get_dialogs():
                    pass
            for chat in chats:
                await c.get_chat(chat)
            out.append((c, is_user))
        except Exception as e:
            print(f"skipping {name}: {type(e).__name__}: {e}")
            if c.is_connected:
                await c.stop()
    if not out:
        raise SystemExit("no usable login (is the bot an admin in the channel?)")
    print(f"using {len(out)} login(s)")
    return out


async def last_id(c, chat, is_user):
    if is_user:
        async for m in c.get_chat_history(chat, limit=1):
            return m.id
    probe = await retry(c.send_message, chat, PROBE)  # bots: post + delete a probe msg, like ScanManager
    await c.delete_messages(chat, probe.id)
    return probe.id


def rec(m, chat_int):
    kind = next((k for k in ("video", "document", "animation", "audio") if getattr(m, k, None)), None)
    if not kind:
        return None
    f = getattr(m, kind)
    return {
        "chat_id": chat_int, "msg_id": m.id, "kind": kind,
        "file_name": getattr(f, "file_name", None) or "", "caption": m.caption or "",
        "mime": getattr(f, "mime_type", None) or "", "size": getattr(f, "file_size", 0) or 0,
        "width": getattr(f, "width", 0) or 0, "height": getattr(f, "height", 0) or 0,
        "duration": getattr(f, "duration", 0) or 0, "date": m.date.isoformat() if m.date else "",
    }


async def dump_channel(clients, chat, a):
    chat_int = int(str(chat).replace("-100", ""))
    end = a.end_id or await last_id(clients[0][0], chat, clients[0][1])
    q = asyncio.Queue()
    for i in range(a.start_id, end + 1, BATCH):
        q.put_nowait(i)
    done = {}

    async def worker(c):
        while not q.empty():
            i = q.get_nowait()
            try:
                msgs = await retry(c.get_messages, chat, list(range(i, min(i + BATCH, end + 1))))
            except Exception as e:  # this login failed: give the batch back to the others
                q.put_nowait(i)
                print("login dropped:", type(e).__name__, e)
                return
            done[i] = [r for r in (rec(m, chat_int) for m in msgs if m and not m.empty) if r]
            await asyncio.sleep(DELAY)

    await asyncio.gather(*(worker(c) for c, _ in clients))
    if not q.empty():
        raise SystemExit("scan incomplete, nothing written; run again")
    return [r for i in sorted(done) for r in done[i]]  # message order


def name_of(r):
    # videos only (incl. .mkv.001 split parts); caption first, else file name
    name = re.sub(r"\s+", " ", r["caption"] or r["file_name"]).strip()
    video = r["kind"] == "video" or r["mime"].startswith("video/") or re.search(r"(?i)\.(mkv|mp4)\.\d{3}$", name)
    return name if video else ""


async def main():
    load_dotenv(os.path.join(HERE, "config.env"))
    ap = argparse.ArgumentParser()
    ap.add_argument("channels", nargs="*", help="channel ids (default: AUTH_CHANNEL)")
    ap.add_argument("--app-session", action="store_true", help="also use the app's user login (stop the app first)")
    ap.add_argument("--session", help="also use this user string session")
    ap.add_argument("--out", default="filenames.txt")
    ap.add_argument("--full", action="store_true", help="also write tg_dump.jsonl (needed by dump_thumbs.py)")
    ap.add_argument("--start-id", type=int, default=1)
    ap.add_argument("--end-id", type=int, default=0, help="skip the probe; scan up to this id")
    a = ap.parse_args()
    chats = channel_ids(a.channels)
    clients = await open_clients(chats, a.app_session, a.session)
    try:
        recs = [r for chat in chats for r in await dump_channel(clients, chat, a)]
    finally:
        for c, _ in clients:
            await c.stop()
    names = [n for n in map(name_of, recs) if n]
    with open(a.out, "w", encoding="utf-8") as f:
        f.write("".join(n + "\n" for n in names))
    if a.full:
        with open("tg_dump.jsonl", "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
    print(f"{len(names)} names -> {a.out}")


if __name__ == "__main__":
    asyncio.run(main())
