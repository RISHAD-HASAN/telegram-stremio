# Chain separately playable split parts into one mpv timeline (EDL); nothing is written to disk
import asyncio
import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.request import Request, urlopen

from Backend import db
from Backend.config import Telegram
from Backend.helper.encrypt import decode_string, encode_string
from Backend.helper.personal import addon_token
from Backend.logger import LOGGER

# The Nuvio app brings its own; elsewhere it comes from PATH
FFPROBE = shutil.which("ffprobe", path=getattr(sys, "_MEIPASS", None))

_locks: dict = {}


# True when a part starts with its own MKV/MP4 header; raw byte-split pieces don't
def is_standalone(url: str) -> bool:
    with urlopen(Request(url, headers={"Range": "bytes=0-7"}), timeout=60) as r:
        head = r.read(8)
    return head.startswith(b"\x1a\x45\xdf\xa3") or head[4:8] == b"ftyp"


def _probe(url: str, *args: str) -> dict:
    cmd = [FFPROBE or "ffprobe", "-v", "error", "-of", "json", "-show_data_hash", "md5", *args, url]
    return json.loads(subprocess.run(cmd, capture_output=True, check=True, timeout=180).stdout)


# (where to stop `cur`, where to start `nxt`), or None when they don't overlap
def _seam(cur: str, nxt: str):
    with ThreadPoolExecutor(1) as pool:
        length = pool.submit(_probe, cur, "-show_entries", "format=duration")
        head = _probe(nxt, "-read_intervals", "%+5", "-show_entries", "packet=codec_type,pts_time,data_hash")["packets"]
        duration = float(length.result()["format"]["duration"])
    video = next(p for p in head if p["codec_type"] == "video")
    audio = next((p for p in head if p["codec_type"] == "audio"), video)
    # only the end of `cur` is read, to find where `nxt`'s first frame sits in it: 4 to 11 s before the end is usual
    for back in (15, 60):
        tail = _probe(cur, "-select_streams", "v:0", "-read_intervals", f"{max(duration - back, 0)}%",
                      "-show_entries", "packet=pts_time,data_hash,flags")["packets"]
        at = next((float(p["pts_time"]) for p in reversed(tail) if p.get("data_hash") == video["data_hash"]), None)
        if at is not None:
            # `nxt`'s audio starts a bit after its video, so switch over once it has audio
            a, v = float(audio["pts_time"]), float(video["pts_time"])
            return at + a - v, a
        if any("K" in p["flags"] for p in tail):
            break  # `nxt` begins at the last keyframe before the cut, so reading further back finds nothing
    return None


# One seam per pair of neighbours
def find_seams(urls: list) -> list:
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(_seam, urls, urls[1:]))


# The seams of a split file, or None when its parts only play joined byte by byte.
# Finding them reads up to a minute from Telegram, so they are kept.
async def joins(stream_id: str) -> list | None:
    store = db.dbs["tracking"]["joins"]
    async with _locks.setdefault(stream_id, asyncio.Lock()):
        known = await store.find_one({"_id": stream_id})
        if known:
            return known["seams"]
        parts = (await decode_string(stream_id))["parts"]
        base = f"http://127.0.0.1:{Telegram.PORT}/dl/{addon_token()}"  # ffprobe reads through this server itself
        urls = [f"{base}/{await encode_string(p)}/video.mkv" for p in parts]
        seams = None
        if await asyncio.to_thread(is_standalone, urls[1]):
            try:
                seams = await asyncio.to_thread(find_seams, urls)
            except Exception as e:  # e.g. ffprobe missing: play untrimmed, don't keep
                LOGGER.warning(f"[EDL] joins not trimmed: {e}")
                return [None] * (len(parts) - 1)
        await store.update_one({"_id": stream_id}, {"$set": {"seams": seams}}, upsert=True)
        return seams


def build_edl(urls: list, seams: list) -> str:
    lines, start = ["# mpv EDL v0"], 0.0
    for url, seam in zip(urls, [*seams, None]):
        length = f",{seam[0] - start:.3f}" if seam else ""
        lines.append(f"%{len(url.encode())}%{url},{start:.3f}{length}")
        start = seam[1] if seam else 0.0
    return "\n".join(lines) + "\n"
