# Chain separately playable split parts into one mpv timeline (EDL); nothing is written to disk
import asyncio
import json
import shutil
import struct
import subprocess
import sys
import time as clock
from concurrent.futures import ThreadPoolExecutor
from urllib.request import ProxyHandler, Request, build_opener

from Backend import db
from Backend.config import Telegram
from Backend.helper.encrypt import decode_string, encode_string
from Backend.helper.personal import addon_token
from Backend.logger import LOGGER

# The Nuvio app brings its own; elsewhere it comes from PATH
FFPROBE = shutil.which("ffprobe", path=getattr(sys, "_MEIPASS", None))
SKIP_SECONDS = 10  # how long a resumed film has a gap before its start
SEARCH_DELAY = 60  # seconds before a search with ffprobe: the start of playback gets the connection for itself

ANDROID = hasattr(sys, "getandroidapilevel")

_locks: dict = {}
_searches: dict = {}  # stream id: the running search for its joins
_warming: set = set()
_skipped: dict = {}  # id of a file: (places a resuming player gets empty, until when)
_untrimmed: dict = {}  # stream id: whether it was last opened without its joins
_ahead: set = set()  # ids of the files that may be read far ahead


# Names of MKV elements
EBML, SEGMENT, SEEK_HEAD, CLUSTER = (bytes.fromhex(x) for x in ("1a45dfa3", "18538067", "114d9b74", "1f43b675"))
CUES, ATTACHMENTS, SEEK_ID, SEEK_POSITION = (bytes.fromhex(x) for x in ("1c53bb6b", "1941a469", "53ab", "53ac"))
INFO, TIME_UNIT, DURATION, TRACKS, TRACK = (bytes.fromhex(x) for x in ("1549a966", "2ad7b1", "4489", "1654ae6b", "ae"))
TRACK_NUMBER, TRACK_TYPE, CUE, CUE_TIME, CUE_PLACE = (bytes.fromhex(x) for x in ("d7", "83", "bb", "b3", "b7"))
CUE_TRACK, CUE_CLUSTER, CUE_BLOCK, CLUSTER_TIME = (bytes.fromhex(x) for x in ("f7", "f1", "f0", "e7"))
SIMPLE_BLOCK, BLOCK_GROUP, BLOCK = (bytes.fromhex(x) for x in ("a3", "a0", "a1"))
CODEC, CODEC_PRIVATE = (bytes.fromhex(x) for x in ("86", "63a2"))
VIDEO, AUDIO = 1, 2


_open_own = build_opener(ProxyHandler({})).open  # this server itself, never through the proxy of the system


def _read(url: str, start: int, length: int) -> bytes:
    with _open_own(Request(url, headers={"Range": f"bytes={start}-{start + length - 1}"}), timeout=60) as r:
        return r.read()


# Only for the server to keep it in memory; closing the connection ends the download
def _read_ahead(url: str, start: int, length: int) -> None:
    file_id = url.split("/")[-2]
    if file_id not in _ahead:
        return
    with _open_own(Request(url, headers={"Range": f"bytes={start}-{start + length - 1}"}), timeout=60) as r:
        while file_id in _ahead and r.read(1 << 20):
            pass


# A video that is played gets the connection to itself
def playing(file_id: str) -> None:
    if file_id not in _ahead:
        _ahead.clear()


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


# A video track whose pictures are stills, as a cover is
def _is_still(track: dict) -> bool:
    codec = track.get(CODEC, b"").rstrip(b"\0")
    return codec == b"V_MJPEG" or (codec == b"V_MS/VFW/FOURCC"
                                  and track.get(CODEC_PRIVATE, b"")[16:20].upper() in (b"MPNG", b"MJPG"))


# Where an MKV file has its fonts and other attachments, the entry for them in its table of contents (offset, length),
# its index (offset) and its cover tracks (offset, length). A player reads all of it before the first picture, and the
# fonts can be 45 MB.
def read_layout(head: bytes) -> dict:
    found, base = {"fonts": None, "entry": None, "cues": None, "covers": []}, 0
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
        elif name == TRACKS:
            videos = 0
            for kind, at, inner, stop in _elements(head[content:end]):
                if kind != TRACK or content + stop > len(head):
                    continue
                track = dict(_children(head[content + inner:content + stop]))
                if _number(track.get(TRACK_TYPE, b"")) == VIDEO:
                    if videos and _is_still(track):
                        found["covers"].append([content + at, stop - at])
                    videos += 1
        elif name == ATTACHMENTS:
            found["fonts"] = [start, end - start]
        elif name == CLUSTER:
            break
    return found


# read_layout of a part, also when its fonts begin after read_head, behind a long list of tracks
def _layout(url: str, head: bytes) -> dict:
    layout = read_layout(head)
    if layout["entry"] and not layout["fonts"]:
        start, length = layout["entry"]
        place = dict(_children(_children(head[start:start + length])[0][1]))[SEEK_POSITION]
        at = next(content for name, _, content, _ in _elements(head) if name == SEGMENT) + _number(place)
        if at < 16 << 20:  # else they are at the end of the file
            name, _, _, size = next(_elements(_read(url, at, 16)))
            layout["fonts"] = [at, size] if name == ATTACHMENTS else None
    return layout


# The address of a part without its cover tracks and, if `fonts`, without its fonts
def _hiding(url: str, layout: dict, fonts: bool = True) -> str:
    places = list(layout["covers"])
    if fonts and layout["fonts"]:
        places += filter(None, (layout["entry"], layout["fonts"]))
    hide = ",".join(f"{start}-{length}" for start, length in sorted(places))
    return f"{url}?hide={hide}" if hide else url


# Reads what a player will ask for next, one piece after the other, all at once: the server keeps it in memory for a while
async def _warm(urls: list, layouts: list) -> None:
    spots = [(url, 0, 512 * 1024) for url in urls]
    spots += [(url, layout["cues"], 4 << 20) for url, layout in zip(urls, layouts) if layout["cues"]]
    spots += [(url, sum(layout["fonts"]), 512 * 1024) for url, layout in zip(urls, layouts) if layout["fonts"]]
    await asyncio.gather(*(asyncio.to_thread(_read, *spot) for spot in spots), return_exceptions=True)


def _probe(url: str, *args: str) -> dict:
    # stream_handler knows the server's own reads by this name, so they do not count as playing
    cmd = [FFPROBE or "ffprobe", "-v", "error", "-of", "json", "-show_data_hash", "md5",
           "-user_agent", "Python-urllib", *args, url]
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


def _children(data: bytes) -> list:
    return [(name, data[content:end]) for name, _, content, end in _elements(data)]


def _number(data: bytes) -> int:
    return int.from_bytes(data, "big")


# (seconds per time unit, length in seconds, {track: type}, offset that the index counts from) of an MKV file
def _read_info(head: bytes) -> tuple:
    base, info, types = 0, {}, {}
    for name, _, content, end in _elements(head) if head.startswith(EBML) else ():
        if name == SEGMENT:
            base = content
        elif name == INFO:
            info = dict(_children(head[content:end]))
        elif name == TRACKS:
            tracks = [dict(_children(data)) for kind, data in _children(head[content:end]) if kind == TRACK]
            types = {_number(track[TRACK_NUMBER]): _number(track[TRACK_TYPE]) for track in tracks}
    unit = _number(info.get(TIME_UNIT, b"\x0f\x42\x40")) / 1e9
    return unit, struct.unpack(">f" if len(info[DURATION]) == 4 else ">d", info[DURATION])[0] * unit, types, base


# (type of the track, time, (length, first 64 KiB)) of the frames in `data`, which starts at a cluster or inside one
def _frames(data: bytes, types: dict):
    time = 0
    for name, _, content, end in _elements(data):
        if name == CLUSTER:
            yield from _frames(data[content:end], types)
        elif name == CLUSTER_TIME:
            time = _number(data[content:end])
        elif name in (SIMPLE_BLOCK, BLOCK_GROUP):
            if name == BLOCK_GROUP:
                _, _, at, stop = next(e for e in _elements(data[content:end]) if e[0] == BLOCK)
                content, end = content + at, content + stop
            block = data[content:min(end, content + 65536)]
            if len(block) == min(end - content, 65536):  # else `data` ends too early in this frame
                size = 9 - block[0].bit_length()
                yield (types.get(_number(block[:size]) & (1 << 7 * size) - 1),
                       time + int.from_bytes(block[size:size + 2], "big", signed=True),
                       (end - content, block[size + 3:]))


# Where the pictures of an MKV file start, after its fonts
def _first_cluster(url: str, data: bytes) -> int:
    base = 0
    for _ in range(5):
        after = 0
        for name, start, _, end in _elements(data):
            if name == CLUSTER:
                return base + start
            if name != SEGMENT:
                after = end
        base += after
        data = _read(url, base, 65536)
    raise ValueError("no pictures found")


# (time in seconds, offset of its cluster, offset inside that, type of the track) of the entries in the index of an MKV file
def _index(url: str, head: bytes) -> list:
    unit, _, types, base = _read_info(head)
    index = read_layout(head)["cues"]
    data = _read(url, index, 1 << 20)
    end = next(_elements(data))[3]
    if end > len(data):
        data = _read(url, index, end)
    found = []
    for cue in (_children(data) for name, data in _children(_children(data)[0][1]) if name == CUE):
        time = _number(dict(cue)[CUE_TIME]) * unit
        for place in (dict(_children(data)) for name, data in cue if name == CUE_PLACE):  # one for each track
            found.append((time, base + _number(place[CUE_CLUSTER]), _number(place.get(CUE_BLOCK, b"")),
                          types.get(_number(place[CUE_TRACK]))))
    return found


# When the pictures and the sound of an MKV file end. Its length can be seconds more, up to the end of the last subtitle,
# and the film would stand still for that long.
def _end(url: str, head: bytes, last_cluster: int, duration: float) -> float:
    unit, _, types, _ = _read_info(head)
    index = read_layout(head)["cues"]
    if index < last_cluster:
        return duration  # the index is not behind the pictures, so nobody knows how far to read
    frames = _frames(_read(url, last_cluster, index - last_cluster), types)
    end = max(time for kind, time, _ in frames if kind in (VIDEO, AUDIO)) * unit
    return end if end < duration - 0.5 else duration  # no jump for the length of the last picture


# What _seam finds, for MKV files and without ffprobe: `nxt` begins with a keyframe, and the index of `cur` knows where
# its own keyframes are. That takes a few MB instead of the last minute, and works on Android.
def _mkv_seam(cur: str, nxt: str) -> tuple:
    head, next_head = read_head(cur), read_head(nxt)
    _, duration, types, _ = _read_info(head)
    next_unit, _, next_types, _ = _read_info(next_head)
    first = _first_cluster(nxt, next_head)
    for size in (1 << 20, 8 << 20):  # the first picture can be so big that the audio is not in the first MB
        frames = list(_frames(_read(nxt, first, size), next_types))
        audio = next((time for kind, time, _ in frames if kind == AUDIO), None)
        if audio is not None:
            break
    video, picture = next((time, frame) for kind, time, frame in frames if kind == VIDEO)
    begin = (video if audio is None else audio) * next_unit

    keyframes = [entry[:3] for entry in _index(cur, head) if entry[3] == VIDEO]
    if not keyframes:
        raise ValueError("no pictures in the index")
    for time, cluster, block in reversed(keyframes[-16:]):
        if time < duration - 60:
            break
        content = next(_elements(_read(cur, cluster, 16)))[2]
        kind, _, frame = next(_frames(_read(cur, cluster + content + block, 256 * 1024), types))
        if frame == picture:
            return time + begin - video * next_unit, begin, duration
    return _end(cur, head, keyframes[-1][1], duration), 0.0, duration  # they don't overlap


# One seam per pair of neighbours
def find_seams(urls: list, find=_mkv_seam) -> list:
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(find, urls, urls[1:]))


# The seams of a split file, or None when its parts only play joined byte by byte.
def _store():
    return db.dbs["tracking"]["joins"]


# The parts are read through this server itself
async def _own_urls(stream_id: str) -> list:
    base = f"http://127.0.0.1:{Telegram.PORT}/dl/{addon_token()}"
    decoded = await decode_string(stream_id)
    return [f"{base}/{await encode_string(p)}/video.mkv" for p in decoded.get("parts") or [decoded]]


# Playback does not wait for the joins; they are kept for the next time.
async def _search(stream_id: str, layouts: list) -> None:
    try:
        urls = [_hiding(url, layout) for url, layout in zip(await _own_urls(stream_id), layouts)]
        try:
            seams = await asyncio.to_thread(find_seams, urls)
        except Exception as e:  # e.g. MP4: ffprobe reads up to the last minute of each part
            LOGGER.info(f"[EDL] joins not found in the index: {e!r}")
            await asyncio.sleep(SEARCH_DELAY)
            seams = await asyncio.to_thread(find_seams, urls, _seam)
        await _store().update_one({"_id": stream_id}, {"$set": {"seams": seams, "ends": True}}, upsert=True)
    except Exception as e:  # e.g. ffprobe missing: the next play tries again
        LOGGER.warning(f"[EDL] joins not trimmed: {type(e).__name__}")  # the text of e can have the secret address
    finally:
        del _searches[stream_id]


# (the joins, or None for byte-split pieces of one file, or ... while they are not known; the layouts of the parts)
async def _open(stream_id: str) -> tuple:
    async with _locks.setdefault(stream_id, asyncio.Lock()):
        known = await _store().find_one({"_id": stream_id}) or {}
        own_urls = await _own_urls(stream_id)
        # Older versions did not look for cover tracks ("covers"), and some not for fonts far behind the start
        if known.get("seams", ...) is not None and (
                "layouts" not in known or any("covers" not in layout for layout in known["layouts"])):
            heads = await asyncio.gather(*(asyncio.to_thread(read_head, url) for url in own_urls))
            found = {"seams": None}
            if is_standalone(heads[1]):
                layouts = await asyncio.gather(*(asyncio.to_thread(_layout, *part) for part in zip(own_urls, heads)))
                found = {"layouts": layouts}
            await _store().update_one({"_id": stream_id}, {"$set": found}, upsert=True)
            known |= found
    seams, layouts = known.get("seams", ...), known.get("layouts")
    if seams is not None:
        _keep(_warm(own_urls, layouts))
        # Older versions took the length of a part for the end of its pictures
        old = seams is not ... and "ends" not in known and any(not seam or len(seam) < 3 or seam[0] == seam[2] for seam in seams)
        if (seams is ... or old) and stream_id not in _searches:
            _searches[stream_id] = asyncio.create_task(_search(stream_id, layouts))
    return seams, layouts


def _keep(work) -> None:
    task = asyncio.create_task(work)
    _warming.add(task)
    task.add_done_callback(_warming.discard)


# Reads the start of a file while the user still looks at the list of streams, so that it opens faster
async def _prepare(stream_id: str, at: int | None) -> None:
    try:
        urls = await _own_urls(stream_id)
        ids = {stream_id, *(url.split("/")[-2] for url in urls)}
        _ahead.update(ids)
        _ahead.intersection_update(ids)  # never empty in between: a running read of the same film would stop
        if len(urls) > 1:
            layouts = (await _open(stream_id))[1]
        else:
            layouts = [await asyncio.to_thread(_layout, urls[0], await asyncio.to_thread(read_head, urls[0]))]
            await _warm(urls, layouts)
        if at and at > 0:
            try:
                place = await _place(stream_id, at / 1000)
                if place:
                    url, index, times, _, _ = place
                    clusters = {time: cluster for time, cluster, _, kind in index if kind == VIDEO}
                    # the player starts at one of the last two keyframes; at most 16 MiB
                    last = clusters[times[-1]]
                    start = max(clusters[times[-2:][0]], last - (8 << 20))
                    await asyncio.to_thread(_read_ahead, url, start, last - start + (8 << 20))
            except Exception as e:
                LOGGER.info(f"[EDL] resume place not prepared: {type(e).__name__}")
        if layouts and layouts[0]["fonts"] and not ANDROID:  # up to 45 MB: too much for mobile data
            await asyncio.to_thread(_read_ahead, urls[0], 0, sum(layouts[0]["fonts"]))
    except Exception as e:
        LOGGER.info(f"[EDL] not prepared: {e!r}")


def prepare(stream_id: str, at: int | None = None) -> None:
    _keep(_prepare(stream_id, at))


# The mpv timeline of a split file, or None when its parts are byte-split pieces of one file
async def open_edl(stream_id: str, part_urls: list) -> str | None:
    seams, layouts = await _open(stream_id)
    if seams is None:
        return None
    _untrimmed[stream_id] = seams is ...
    if seams is ...:
        seams = [None] * (len(part_urls) - 1)
    # the parts of a split file carry the same fonts, so the player needs only those of the first one
    sizes = [layout["fonts"] and layout["fonts"][1] for layout in layouts]
    urls = [_hiding(url, layout, fonts=bool(n) and size == sizes[0])
            for n, (url, layout, size) in enumerate(zip(part_urls, layouts, sizes))]
    return build_edl(urls, seams)


# The first bytes of a file and its real size
def _head_and_size(url: str) -> tuple:
    with _open_own(Request(url, headers={"Range": "bytes=0-65535"}), timeout=60) as r:
        return r.read(), int(r.headers["Content-Range"].rsplit("/", 1)[1])


# Is it an MKV file that says it is longer than what is in Telegram?
async def damaged(stream_id: str) -> bool:
    urls = await _own_urls(stream_id)
    parts = []  # [head, size]; pieces without a header of their own belong to the part before them
    for head, size in await asyncio.gather(*(asyncio.to_thread(_head_and_size, url) for url in urls)):
        if parts and not is_standalone(head):
            parts[-1][1] += size
        else:
            parts.append([head, size])
    for head, size in parts:
        for name, start, content, end in _elements(head) if head.startswith(EBML) else ():
            if name == SEGMENT:
                unknown = end - content == (1 << 7 * (content - start - len(SEGMENT))) - 1  # all size bits are one
                if not unknown and end - size > 1 << 20:  # files that play well differ by less
                    return True
                break
    return False


# (address of the part that has `position` (seconds in the whole film), its index, its keyframe times up to there,
# where the part starts in the film, and in itself), or None when that is not known
async def _place(stream_id: str, position: float) -> tuple | None:
    seams = ((await _store().find_one({"_id": stream_id})) or {}).get("seams") or []
    urls = await _own_urls(stream_id)
    if len(urls) != len(seams) + 1:
        return None  # nobody knows yet in which part it is
    begun = begin = 0  # where the part starts in the film, and in itself
    number = 0
    for stop, next_begin, _ in seams:
        if position < begun + stop - begin:
            break
        begun, begin, number = begun + stop - begin, next_begin, number + 1
    url = urls[number]
    index = await asyncio.to_thread(lambda: _index(url, read_head(url)))
    times = [time for time, _, _, kind in index if kind == VIDEO and time <= position - begun + begin]
    return (url, index, times, begun, begin) if times else None


# The last keyframe up to `position` (seconds in the whole film). A player that starts between two keyframes first loads
# everything from the one before, up to 10 s of film. And when a subtitle is picked while it opens, mpv goes back 11 s
# and loads up to 20 s again, so for the first moments that stretch is empty (see skipped).
async def keyframe_before(stream_id: str, position: float) -> float:
    place = await _place(stream_id, position)
    if not place:
        return position
    url, index, times, begun, begin = place
    # mpv looks for subtitles up to 10 s before the 11 s
    first = max((time for time in times if time <= times[-1] - 22), default=0)
    # after going back, mpv sometimes fails to decode up to the second keyframe: it must not be what the user sees
    # The first cluster stays: it is read when the file is opened.
    clusters = sorted({cluster for time, cluster, *_ in index
                       if first <= time <= times[-2:][0] and cluster > index[0][1]})
    gap = [(here, following - here) for here, following in zip(clusters, clusters[1:])]
    _skipped[url.split("/")[-2]] = gap, clock.monotonic() + SKIP_SECONDS
    return begun + max(times[-1] - begin, 0)


# The places (offset, length) of a file that a player which resumes it now gets empty. Each begins where the index points
# to, as a player starts to read there. Going back in the film later loads the real pictures.
def skipped(file_id: str) -> list:
    gap, until = _skipped.get(file_id, ((), 0))
    if clock.monotonic() < until:
        return list(gap)
    _skipped.pop(file_id, None)
    return []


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


# mpv makes a chapter of every part, with the address as its name if there is none. This name is an invisible character,
# by which the Nuvio app knows these chapters and leaves them out (PlayerChapters.kt).
PART_TITLE = "\u2060"


def build_edl(urls: list, seams: list) -> str:
    lines, start = ["# mpv EDL v0"], 0.0
    for url, seam in zip(urls, [*seams, None]):
        length = f",{seam[0] - start:.3f}" if seam else ""
        lines.append(f"%{len(url.encode())}%{url},{start:.3f}{length},title={PART_TITLE}")
        start = seam[1] if seam else 0.0
    return "\n".join(lines) + "\n"
