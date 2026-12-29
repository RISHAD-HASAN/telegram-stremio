"""A stored poster address is served in a form that still loads. Run: python -m pytest tests"""

import pytest

from Backend.helper.metadata import resolve_cover_url

SIGNED = "https://kitsu-production-media.s3.us-west-002.backblazeb2.com/anime/47988/poster_image/ab12.jpg"


@pytest.mark.parametrize("stored, served", [
    (SIGNED + "?X-Amz-Expires=900&X-Amz-Signature=ff", "https://media.kitsu.app/anime/47988/poster_image/ab12.jpg"),
    ("https://image.tmdb.org/t/p/w500/a.jpg?x=1", "https://image.tmdb.org/t/p/w500/a.jpg?x=1"),
    ("", ""),
    (None, ""),
])
def test_cover_url(stored, served):
    assert resolve_cover_url(stored) == served
