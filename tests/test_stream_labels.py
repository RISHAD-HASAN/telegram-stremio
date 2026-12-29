"""What a stream is called in the source list. Run: python -m pytest tests"""

import pytest

from Backend.helper.stream_formatter import build_parse_value, format_stream, parse_filename

RAZE = "[Raze] Witch Hat Atelier S01E01 The Magic That Started Everything [Dual-Audio].mkv"


def test_the_library_knows_the_quality_a_name_does_not_have():
    name, text = format_stream("prism", RAZE, 987863449, resolution="1080p")
    assert name == "🚀 FHD" and "🏷️ Raze" in text and "🗣️ Dual Audio" in text


@pytest.mark.parametrize("name, stored, shown", [
    ("Naruto Shippuden - 144 [720p].mkv", "720p", "720p"),  # episode 144, not 144p
    ("Show.S01E01.1080p.WEB-DL.mkv", "HD", "1080p"),  # HD means that nothing is known
    ("Show.S01E01.1080p.WEB-DL.mkv", None, "1080p"),
    ("Show S01E01.mkv", "HD", None),
])
def test_the_resolution(name, stored, shown):
    assert build_parse_value(name, 1, resolution=stored)["stream"]["resolution"] == shown


@pytest.mark.parametrize("name, group", [
    (RAZE, "Raze"),
    ("Cyberpunk.Edgerunners.S01E06.1080p.BluRay.Dual-Audio.Opus5.1.x265-YURASUKA.mkv", "YURASUKA"),
    ("Bleach (2004) - S10E01 - 190 - Hueco Mundo [BD][FLAC][DUAL][HEVC 10bit]-DBD-Raws.mkv", "DBD-Raws"),
    ("Fullmetal Alchemist - Brotherhood - S01E01 - Fullmetal Alchemist Bluray-1080p Remux.mkv", None),
    ("Show.S01E01.1080p.Dual-Audio.mkv", None),
    ("Spider-Man.mkv", None),
])
def test_the_release_group(name, group):
    assert parse_filename(name)["releaseGroup"] == group
