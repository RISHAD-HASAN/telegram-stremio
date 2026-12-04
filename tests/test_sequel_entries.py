"""A sequel listed under its own name keeps its own episodes.

"Noragami Aragoto - 05" is stored as season 1 of the Kitsu entry "Noragami
Aragoto", whose ani.zip episodes carry the TVDB season 2. The numeric keys
count from the start of that entry, so key "5" is the right episode. Upstream
commit 43ec937 refused that entry because its season is not the one asked
for, and the episode then took the title and thumbnail of season 1 episode 5.
"""

from Backend.helper.metadata.providers.kitsu import _find_anizip_episode

ARAGOTO = {
    str(n): {"episode": str(n), "seasonNumber": 2, "episodeNumber": n, "absoluteEpisodeNumber": 12 + n,
             "title": {"en": f"Aragoto {n}"}}
    for n in range(1, 14)
}


def test_sequel_entry_asked_as_its_own_first_season():
    found = _find_anizip_episode(ARAGOTO, 1, 5, absolute=False)

    assert found["title"]["en"] == "Aragoto 5"


def test_sequel_entry_asked_without_a_season():
    found = _find_anizip_episode(ARAGOTO, None, 5, absolute=False)

    assert found["title"]["en"] == "Aragoto 5"
