"""A title already on disk under another folder name keeps that folder.

Found with "Ich und die Walter Boys (2023)": the missing episode was saved to
a second folder, "Ich und die Walter Boys (2023) [imdbid-tt8323628]", because
the naming template had gained the IMDb id since the first download.
"""

from h0melab.models.common import existing_title_folder

TITLE = "Ich und die Walter Boys"
NEW = f"{TITLE} (2023) [imdbid-tt8323628]"


def test_an_existing_folder_without_the_imdb_id_is_reused(tmp_path):
    (tmp_path / f"{TITLE} (2023)").mkdir()
    assert existing_title_folder(tmp_path, NEW, TITLE) == tmp_path / f"{TITLE} (2023)"


def test_the_exact_folder_wins(tmp_path):
    (tmp_path / f"{TITLE} (2023)").mkdir()
    (tmp_path / NEW).mkdir()
    assert existing_title_folder(tmp_path, NEW, TITLE) == tmp_path / NEW


def test_nothing_on_disk_keeps_the_new_name(tmp_path):
    assert existing_title_folder(tmp_path, NEW, TITLE) == tmp_path / NEW


def test_a_missing_download_root_keeps_the_new_name(tmp_path):
    root = tmp_path / "missing"
    assert existing_title_folder(root, NEW, TITLE) == root / NEW


def test_a_folder_with_another_year_is_a_different_title(tmp_path):
    (tmp_path / f"{TITLE} (1999)").mkdir()
    assert existing_title_folder(tmp_path, NEW, TITLE) == tmp_path / NEW


def test_a_folder_with_another_imdb_id_is_a_different_title(tmp_path):
    (tmp_path / f"{TITLE} [imdbid-tt0000001]").mkdir()
    assert existing_title_folder(tmp_path, NEW, TITLE) == tmp_path / NEW


def test_a_longer_title_is_not_claimed(tmp_path):
    (tmp_path / f"{TITLE} Reloaded (2023)").mkdir()
    assert existing_title_folder(tmp_path, NEW, TITLE) == tmp_path / NEW


def test_a_folder_name_without_year_finds_the_decorated_folder(tmp_path):
    (tmp_path / f"{TITLE} (2023) [imdbid-tt8323628]").mkdir()
    assert existing_title_folder(tmp_path, TITLE, TITLE) == tmp_path / NEW


def test_the_matching_imdb_id_beats_a_plain_folder(tmp_path):
    (tmp_path / TITLE).mkdir()
    (tmp_path / f"{TITLE} [imdbid-tt8323628]").mkdir()
    assert (
        existing_title_folder(tmp_path, NEW, TITLE)
        == tmp_path / f"{TITLE} [imdbid-tt8323628]"
    )


def test_candidates_that_cannot_be_told_apart_keep_the_new_name(tmp_path):
    (tmp_path / f"{TITLE} (2023)").mkdir()
    (tmp_path / f"{TITLE} - 2023").mkdir()
    assert existing_title_folder(tmp_path, TITLE, TITLE) == tmp_path / TITLE


def test_a_movie_reuses_its_folder(tmp_path):
    (tmp_path / "Dune (2021) [imdbid-tt1160419]").mkdir()
    assert (
        existing_title_folder(tmp_path, "Dune (2021)", "Dune")
        == tmp_path / "Dune (2021) [imdbid-tt1160419]"
    )


def test_serienstream_episode_lands_in_the_existing_folder(tmp_path, monkeypatch):
    from h0melab.models.s_to.episode import SerienstreamEpisode

    monkeypatch.delenv("H0MELAB_NAMING_TEMPLATE", raising=False)
    (tmp_path / f"{TITLE} (2023)").mkdir()

    class Series:
        title_cleaned = TITLE
        release_year = 2023
        imdb = "tt8323628"

    class Season:
        season_number = 2

    episode = SerienstreamEpisode(
        "https://serienstream.to/serie/example/staffel-2/episode-3",
        series=Series(),
        season=Season(),
        episode_number=3,
        selected_path=str(tmp_path),
        selected_language="German Dub",
    )

    assert episode._folder_path == tmp_path / f"{TITLE} (2023)" / "Season 02"
