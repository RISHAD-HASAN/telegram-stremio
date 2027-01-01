import time

from Backend.helper.database import library_lock
from Backend.helper.metadata import resolvers
from Backend.helper.metadata.providers import cinemeta
from Backend.helper.name_cleaning import clean_filename
from Backend.helper.subtitles import _strip_language
from Backend.logger import LOGGER


def _season_zero(doc: dict) -> list:
    return next((s["episodes"] for s in doc.get("seasons") or [] if s.get("season_number") == 0), [])


def _text(page: dict) -> dict:
    return {"episode_backdrop": page.get("image") or "", "overview": page.get("plot") or "",
            "released": page.get("released") or ""}


# Moves the files to their target numbers inside doc. Returns how many moved.
def _move_files(doc: dict, targets: dict, pages: dict) -> int:
    season = next((s for s in doc.get("seasons") or [] if s.get("season_number") == 0), None)
    if season is None:
        return 0

    # All are taken out before any is put back, so that files can swap numbers
    moving, lost = [], []
    for episode in season["episodes"]:
        stay = []
        for file in episode.get("telegram") or []:
            target = targets.get(file.get("name"))
            if target and target[0] != episode["episode_number"]:
                moving.append((target, file))
            else:
                stay.append(file)
        if len(stay) != len(episode.get("telegram") or []):
            episode["telegram"] = stay
            lost.append(episode)
    if not moving:
        return 0

    for episode in lost:
        number = episode["episode_number"]
        if not episode["telegram"]:
            season["episodes"].remove(episode)
        # The text may have come from the file that left. "watch after" marks an "N.5" special.
        elif pages.get(number) and "watch after" not in (episode.get("title") or "").lower():
            episode.update(_text(pages[number]), title=pages[number].get("title") or "")

    for (number, title), file in moving:
        episode = next((e for e in season["episodes"] if e["episode_number"] == number), None)
        if episode is None:
            episode = {"episode_number": number, "title": title, **_text(pages.get(number) or {}),
                       "absolute_episode": None, "telegram": []}
            season["episodes"].append(episode)
        files = episode.get("telegram") or []
        if all(f.get("id") != file.get("id") for f in files):
            episode["telegram"] = files + [file]

    season["episodes"].sort(key=lambda e: e["episode_number"])
    return len(moving)


# One show: its files and its automatic subtitles. Returns (files moved, subtitles moved, title still there).
async def _correct_show(db, storage: str, _id) -> tuple:
    collection = db.dbs[storage]["tv"]
    doc = await collection.find_one({"_id": _id})
    if doc is None:
        return 0, 0, False
    imdb_id = doc["imdb_id"]

    # Everything that asks the web happens before the lock
    targets, leaving = {}, set()
    for episode in _season_zero(doc):
        for file in episode.get("telegram") or []:
            name = file.get("name")
            target = await resolvers.special_on_page(clean_filename(name), imdb_id, doc["title"])
            if target:
                targets[name] = target
                if target[0] != episode["episode_number"]:
                    leaving |= {episode["episode_number"], target[0]}
    pages = {n: await cinemeta.cached_season(imdb_id, 0, n) for n in sorted(leaving)}
    # The page lists every target number, so no answer for one means that the request failed
    if any(not pages.get(number, True) for number, _ in targets.values()):
        raise LookupError("no texts for a number that is on the page")

    subtitles = db.dbs["tracking"]["subtitles"]
    wrong = []
    for sub in await subtitles.find({"imdb_id": imdb_id, "season": 0, "source": "auto"}).to_list(None):
        cleaned = clean_filename(_strip_language(sub.get("name")))
        target = await resolvers.special_on_page(cleaned, imdb_id, doc["title"])
        if target and target[0] != sub.get("episode"):
            wrong.append((sub["_id"], target[0]))

    files = 0
    if leaving:
        async with library_lock:
            doc = await collection.find_one({"_id": _id})  # a file may have been added
            if doc is None:
                return 0, 0, False
            files = _move_files(doc, targets, pages)
            if files:
                await collection.replace_one({"_id": _id}, doc)

    for sub_id, number in wrong:
        await subtitles.update_one({"_id": sub_id, "source": "auto"}, {"$set": {"episode": number}})
    return files, len(wrong), True


# Runs once over the library: a TMDB-named special goes to the number its title has on the page
async def correct_special_numbers(db) -> None:
    try:
        state = db.dbs["tracking"]["state"]
        if await state.find_one({"_id": "special_numbers"}):
            return
        files = subtitles = 0
        complete = True
        for i in range(1, db.current_db_index + 1):
            storage = f"storage_{i}"
            shows = await db.dbs[storage]["tv"].find(
                {"imdb_id": {"$regex": "^tt"}, "seasons.season_number": 0}, {"_id": 1}
            ).to_list(None)
            for show in shows:
                try:
                    moved_files, moved_subtitles, found = await _correct_show(db, storage, show["_id"])
                    files += moved_files
                    subtitles += moved_subtitles
                    complete = complete and found
                except Exception as e:
                    complete = False
                    LOGGER.warning(f"[SPECIAL] Could not check the special numbers of a show: {type(e).__name__}")
        if complete and cinemeta.failed_requests == 0:
            await state.update_one({"_id": "special_numbers"}, {"$set": {"at": time.time()}}, upsert=True)
        if files or subtitles:
            LOGGER.info(f"[SPECIAL] Moved {files} file(s) and {subtitles} subtitle(s) to their special numbers")
    except Exception as e:
        LOGGER.warning(f"[SPECIAL] Could not correct the special numbers: {type(e).__name__}")
