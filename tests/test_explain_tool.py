"""`tools/explain.py`: show how a file name is read, step by step.

The tool is offline: it uses the server's own cleaning and planning code and
never contacts a metadata provider or the database.
"""


from tools.explain import explain, main

EPISODE = "Harbor Lights S02E03 720p WEB-DL.mkv"
ABSOLUTE = "[Group] Harbor Lights - 27 [1080p].mkv"
MOVIE = "The Long Road (2019) 1080p BluRay.mkv"
SPLIT = "Demon Slayer Infinity Castle Part 1.mkv"


def test_an_episode_yields_title_season_episode_and_quality():
    result = explain(EPISODE)
    assert result["cleaned"] == EPISODE
    assert result["plan"]["kind"] == "tv"
    assert result["plan"]["title"] == "Harbor Lights"
    assert result["plan"]["season"] == 2
    assert result["plan"]["episode"] == 3
    assert result["plan"]["quality"] == "720p"
    assert result["plan"]["skip"] is None


def test_an_absolute_number_is_marked_as_such():
    plan = explain(ABSOLUTE)["plan"]
    assert plan["episode"] == 27
    assert plan["absolute"] is True
    assert plan["quality"] == "1080p"


def test_a_movie_keeps_its_year():
    plan = explain(MOVIE)["plan"]
    assert plan["kind"] == "movie"
    assert plan["title"] == "The Long Road"
    assert plan["year"] == 2019


def test_a_split_release_keeps_the_part_number():
    plan = explain(SPLIT)["plan"]
    assert plan["part_number"] == 1
    assert plan["title"] == "Demon Slayer Infinity Castle"


def test_a_resolution_is_never_read_as_an_episode():
    """'1920x1080' used to become S19E20; the guards in parse.py keep it out."""
    plan = explain("1920x1080 garbage name.mkv")["plan"]
    assert plan["season"] is None
    assert plan["episode"] is None


def test_the_explanation_says_what_will_happen():
    result = explain(EPISODE)
    assert any("episode 3" in line for line in result["summary"])
    assert any("Harbor Lights" in line for line in result["summary"])


def test_main_prints_and_writes_json(tmp_path, capsys):
    out = tmp_path / "explain.json"
    code = main([EPISODE, "--json", str(out)])
    printed = capsys.readouterr().out
    assert code == 0
    assert "Harbor Lights" in printed
    assert out.exists()
    assert "\"episode\": 3" in out.read_text()


def test_main_reports_a_name_that_cannot_be_read(tmp_path):
    code = main(["--json", str(tmp_path / "x.json"), "..."])
    assert code == 0
