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
SEARCH_DELAY = 60  # seconds: the start of playback gets the connection for itself

_locks: dict = {}
_searches: dict = {}  # stream id: the running search for its joins
_warming: set = set()
_untrimmed: dict = {}  # stream id: whether it was last opened without its joins


# Names of MKV elements
EBML, SEGMENT, SEEK_HEAD, CLUSTER = (bytes.fromhex(x) for x in ("1a45dfa3", "18538067", "114d9b74", "1f43b675"))
CUES, ATTACHMENTS, SEEK_ID, SEEK_POSITION = (bytes.fromhex(x) for x in ("1c53bb6b", "1941a469", "53ab", "53ac"))


def _read(url: str, start: int, length: int) -> bytes:
    with urlopen(Request(url, headers={"Range": f"bytes={start}-{start + length - 1}"}), timeout=60) as r:
        return r.read()


# The start of a part, with everything an MKV file has before its first picture except long fonts
def read_head(url: str) -> bytes:
    return _read(url, 0, 512 * 1024)


# True when a part starts with its own MKV/MP4 header; raw byte-split pieces don't
def is_standalone(head: bytes) -> bool:
    return head.startswith(EBML) or head[4:8] == b"ftyp"


# (name, offset, offset of the content, offset after it) of the MKV elements that begin in `data`
def _elements(data: bytes):
    at = 0
    try:
        while at < len(data):
            size_at = at + 9 - data[at].bit_length()
            content = size_at + 9 - data[size_at].bit_length()
            if content > len(data):
                return
            size = int.from_bytes(data[size_at:content], "big") & ((1 << 7 * (content - size_at)) - 1)
            yield data[at:size_at], at, content, content + size
            at = content if data[at:size_at] == SEGMENT else content + size  # look inside the segment
    except IndexError:
        return


# Where an MKV file has its fonts and other attachments, the entry for them in its table of contents (offset, length),
# and its index (offset). A player reads all of it before the first picture, and the fonts can be 45 MB.
def read_layout(head: bytes) -> dict:
    found, base = {"fonts": None, "entry": None, "cues": None}, 0
    for name, start, content, end in _elements(head) if head.startswith(EBML) else ():
        if name == SEGMENT:
            base = content
        elif name == SEEK_HEAD:
            for _, entry_start, entry, entry_end in _elements(head[content:end]):
                seek = {n: head[content + entry + a:content + entry + b]
                        for n, _, a, b in _elements(head[content + entry:content + entry_end])}
                if seek.get(SEEK_ID) == CUES:
                    found["cues"] = base + int.from_bytes(seek.get(SEEK_POSITION, b""), "big")
                elif seek.get(SEEK_ID) == ATTACHMENTS:
                    found["entry"] = [content + entry_start, entry_end - entry_start]
        elif name == ATTACHMENTS:
            found["fonts"] = [start, end - start]
        elif name == CLUSTER:
            break
    return found


def _without_fonts(url: str, layout: dict) -> str:
    places = [f"{start}-{length}" for start, length in filter(None, (layout["entry"], layout["fonts"]))]
    return f"{url}?hide={','.join(places)}" if layout["fonts"] else url


# Reads what a player will ask for next, one piece after the other, all at once: the server keeps it in memory for a while
async def _warm(urls: list, layouts: list) -> None:
    spots = [(url, layout["cues"], 4 << 20) for url, layout in zip(urls, layouts) if layout["cues"]]
    spots += [(url, sum(layout["fonts"]), 512 * 1024) for url, layout in zip(urls, layouts) if layout["fonts"]]
    await asyncio.gather(*(asyncio.to_thread(_read, *spot) for spot in spots), return_exceptions=True)


def _probe(url: str, *args: str) -> dict:
    cmd = [FFPROBE or "ffprobe", "-v", "error", "-of", "json", "-show_data_hash", "md5", *args, url]
    return json.loads(subprocess.run(cmd, capture_output=True, check=True, timeout=180).stdout)


# (where to stop `cur`, where to start `nxt`, how long `cur` is)
def _seam(cur: str, nxt: str) -> tuple:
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
            return at + a - v, a, duration
        if any("K" in p["flags"] for p in tail):
            break  # `nxt` begins at the last keyframe before the cut, so reading further back finds nothing
    return duration, 0.0, duration  # they don't overlap


# One seam per pair of neighbours
def find_seams(urls: list) -> list:
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(_seam, urls, urls[1:]))


# The seams of a split file, or None when its parts only play joined byte by byte.
def _store():
    return db.dbs["tracking"]["joins"]


# ffprobe reads through this server itself
async def _own_urls(stream_id: str) -> list:
    base = f"http://127.0.0.1:{Telegram.PORT}/dl/{addon_token()}"
    return [f"{base}/{await encode_string(p)}/video.mkv" for p in (await decode_string(stream_id))["parts"]]


# Finding the joins reads for up to a minute from Telegram, so playback starts without them and they are kept.
async def _search(stream_id: str, layouts: list) -> None:
    await asyncio.sleep(SEARCH_DELAY)
    try:
        urls = [_without_fonts(url, layout) for url, layout in zip(await _own_urls(stream_id), layouts)]
        seams = await asyncio.to_thread(find_seams, urls)
        await _store().update_one({"_id": stream_id}, {"$set": {"seams": seams}}, upsert=True)
    except Exception as e:  # e.g. ffprobe missing: the next play tries again
        LOGGER.warning(f"[EDL] joins not trimmed: {e}")
    finally:
        del _searches[stream_id]


# The mpv timeline of a split file, or None when its parts are byte-split pieces of one file
async def open_edl(stream_id: str, part_urls: list) -> str | None:
    async with _locks.setdefault(stream_id, asyncio.Lock()):
        known = await _store().find_one({"_id": stream_id}) or {}
        own_urls = await _own_urls(stream_id)
        if "layouts" not in known and known.get("seams", ...) is not None:
            heads = await asyncio.gather(*(asyncio.to_thread(read_head, url) for url in own_urls))
            found = {"layouts": [read_layout(head) for head in heads]} if is_standalone(heads[1]) else {"seams": None}
            await _store().update_one({"_id": stream_id}, {"$set": found}, upsert=True)
            known |= found
    seams, layouts = known.get("seams", ...), known.get("layouts")
    if seams is None:
        return None
    task = asyncio.create_task(_warm(own_urls, layouts))
    _warming.add(task)
    task.add_done_callback(_warming.discard)
    _untrimmed[stream_id] = seams is ...
    if seams is ...:
        seams = [None] * (len(part_urls) - 1)
        if stream_id not in _searches:
            _searches[stream_id] = asyncio.create_task(_search(stream_id, layouts))
    # the parts of a split file carry the same fonts, so the player needs only those of the first one
    sizes = [layout["fonts"] and layout["fonts"][1] for layout in layouts]
    urls = [_without_fonts(url, layout) if n and size == sizes[0] else url
            for n, (url, layout, size) in enumerate(zip(part_urls, layouts, sizes))]
    return build_edl(urls, seams)


# What plays twice in a file that was opened before its joins were found (ms): [start, end, where the same pictures
# come again]. None while it is not opened yet or the joins are being searched.
async def jumps(stream_id: str) -> list | None:
    if stream_id in _searches or stream_id not in _untrimmed:
        return None
    known = await _store().find_one({"_id": stream_id}) or {}
    if not _untrimmed[stream_id] or not known.get("seams"):
        return []
    found, start = [], 0.0
    for stop, begin, duration in known["seams"]:
        if stop < duration:
            found.append([round((start + at) * 1000) for at in (stop, duration, duration + begin)])
        start += duration
    return found


def build_edl(urls: list, seams: list) -> str:
    lines, start = ["# mpv EDL v0"], 0.0
    for n, (url, seam) in enumerate(zip(urls, [*seams, None]), 1):
        length = f",{seam[0] - start:.3f}" if seam else ""
        lines.append(f"%{len(url.encode())}%{url},{start:.3f}{length},title=Part {n}")  # players show the address without it
        start = seam[1] if seam else 0.0
    return "\n".join(lines) + "\n"
