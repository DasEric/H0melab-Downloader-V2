"""Fliks titles: episodes already there are not loaded again; optional Fliks naming."""

import pytest

from h0melab.web import db, fliks, fliks_naming, seerr, seerr_files

KEY = "fka_" + "a" * 64
SERIES = {"media_type": "tv", "tmdb_id": 73021, "title": "Disenchantment"}
MOVIE = {
    "media_type": "movie",
    "tmdb_id": 157336,
    "title": "Interstellar",
    "original_title": "Interstellar",
    "release_year": 2014,
}


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setenv(fliks.ENABLED, "1")
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)
    monkeypatch.setattr(
        seerr_files.media_targets, "resolve", lambda kind: (1, tmp_path, 0)
    )
    fliks._naming_cache.update(time=0.0, formats=None)
    return tmp_path


def bind(identity, folder):
    fliks.bind_folder(
        {
            "fliks_folder": folder,
            "fliks_request_id": 1,
            "media_type": identity["media_type"],
            "tmdb_id": identity["tmdb_id"],
        }
    )


def entry(identity, season, episode, **extra):
    return {"_seerr_identity": identity, "season": season, "episode": episode, **extra}


def video(path, size=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def fliks_payload(media_id=80):
    return {"source": "fliks", "fliks_media_id": media_id}


# ---------------------------------------------------------------------------
# Existing episodes
# ---------------------------------------------------------------------------
def test_episodes_in_the_folder_count_whatever_their_name(configured, monkeypatch):
    bind(SERIES, "Disenchantment")
    root = configured / "Disenchantment"
    video(root / "Season 1" / "Disenchantment - S01E01 - A Princess.mkv")
    video(root / "Season 1" / "disenchantment.s01e02.1080p.mp4")
    video(root / "Staffel 2" / "Disenchantment S02E01.mkv")
    video(root / "Season 1" / "notes.txt")
    monkeypatch.setattr(fliks, "files_held", lambda *a: set())

    adopted = seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload())

    assert adopted == 2
    assert seerr_files.existing(entry(SERIES, 1, 1))
    assert seerr_files.existing(entry(SERIES, 1, 2))
    assert not seerr_files.existing(entry(SERIES, 1, 3))
    # Season 2 was not requested, so it is left alone.
    assert not seerr_files.existing(entry(SERIES, 2, 1))


def test_empty_files_and_other_folders_do_not_count(configured, monkeypatch):
    bind(SERIES, "Disenchantment")
    video(configured / "Disenchantment" / "Season 01" / "x S01E01.mkv", size=0)
    video(configured / "Other Show" / "Season 01" / "Other S01E02.mkv")
    monkeypatch.setattr(fliks, "files_held", lambda *a: set())

    assert seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload()) == 0
    assert not seerr_files.existing(entry(SERIES, 1, 1))
    assert not seerr_files.existing(entry(SERIES, 1, 2))


def test_an_unbound_title_scans_nothing(configured, monkeypatch):
    video(configured / "Disenchantment" / "Season 01" / "Disenchantment S01E01.mkv")
    monkeypatch.setattr(fliks, "files_held", lambda *a: set())
    assert seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload()) == 0
    assert not seerr_files.existing(entry(SERIES, 1, 1))


def test_episodes_fliks_holds_are_not_loaded_again(configured, monkeypatch):
    calls = []

    def held(media_id, media_type):
        calls.append((media_id, media_type))
        return {(1, 1), (1, 3)}

    monkeypatch.setattr(fliks, "files_held", held)
    seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload(80))

    assert calls == [(80, "tv")]
    assert seerr_files.existing(entry(SERIES, 1, 1)) is True
    assert seerr_files.existing(entry(SERIES, 1, 3)) is True
    assert not seerr_files.existing(entry(SERIES, 1, 2))


def test_fliks_list_is_refreshed_and_kept_when_fliks_is_away(configured, monkeypatch):
    monkeypatch.setattr(fliks, "files_held", lambda *a: {(1, 1), (1, 2)})
    seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload())
    monkeypatch.setattr(fliks, "files_held", lambda *a: {(1, 2)})
    seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload())
    assert not seerr_files.existing(entry(SERIES, 1, 1))
    assert seerr_files.existing(entry(SERIES, 1, 2))

    def away(*a):
        raise fliks.FliksError("Fliks is not reachable")

    monkeypatch.setattr(fliks, "files_held", away)
    seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload())
    assert seerr_files.existing(entry(SERIES, 1, 2))


def test_requests_from_elsewhere_keep_the_strict_rule(configured, monkeypatch):
    """A Seerr title's unknown file is not adopted: it stops for a review instead."""

    def unexpected(*a):
        raise AssertionError("Fliks was asked")

    bind(SERIES, "Disenchantment")
    video(configured / "Disenchantment" / "Season 01" / "Disenchantment S01E01.mkv")
    monkeypatch.setattr(fliks, "files_held", unexpected)
    assert seerr_files.adopt_existing(configured, SERIES, [1], {"source": "seerr"}) == 0
    assert not seerr_files.existing(entry(SERIES, 1, 1))


def test_a_movie_in_its_fliks_folder_counts(configured, monkeypatch):
    bind(MOVIE, "Interstellar (2014)")
    video(configured / "Interstellar (2014)" / "sample.mkv", size=5)
    video(configured / "Interstellar (2014)" / "Interstellar.2014.1080p.mkv", size=50)
    monkeypatch.setattr(fliks, "files_held", lambda *a: set())

    assert seerr_files.adopt_existing(configured, MOVIE, [], fliks_payload(70)) == 1
    found = seerr_files.existing(entry(MOVIE, 0, 0))
    assert found.name == "Interstellar.2014.1080p.mkv"


def test_files_held_reads_the_fliks_media(configured, monkeypatch):
    monkeypatch.setattr(
        fliks,
        "media_details",
        lambda media_id: {
            "seasons": [
                {
                    "seasonNumber": 1,
                    "episodes": [
                        {"episodeNumber": 1, "hasFile": True},
                        {"episodeNumber": 2, "hasFile": False},
                        {"episodeNumber": "3", "hasFile": True},
                    ],
                },
                {
                    "seasonNumber": 2,
                    "episodes": [{"episodeNumber": 1, "hasFile": True}],
                },
                "broken",
            ]
        },
    )
    assert fliks.files_held(80, "tv") == {(1, 1), (2, 1)}
    monkeypatch.setattr(fliks, "media_details", lambda media_id: {"files": [{}]})
    assert fliks.files_held(70, "movie") == {(0, 0)}
    monkeypatch.setattr(fliks, "media_details", lambda media_id: {"files": []})
    assert fliks.files_held(70, "movie") == set()


def test_the_pipeline_skips_what_is_present(configured, monkeypatch):
    """An adopted receipt is what the worker checks before each download."""
    bind(SERIES, "Disenchantment")
    video(configured / "Disenchantment" / "Season 01" / "Disenchantment S01E01.mkv")
    monkeypatch.setattr(fliks, "files_held", lambda *a: set())
    seerr_files.adopt_existing(configured, SERIES, [1], fliks_payload())
    with db.session() as conn:
        rows = conn.execute(
            "SELECT season, episode FROM seerr_files WHERE tmdb_id=?", (73021,)
        ).fetchall()
    assert [tuple(r) for r in rows] == [(1, 1)]


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------
def test_fliks_default_series_name():
    name = fliks_naming.series_file(
        fliks.NAMING_DEFAULTS["naming_series_format"],
        "Disenchantment",
        1,
        2,
        "For Whom the Bell Trolls",
    )
    assert name == "Disenchantment - S01E02 - For Whom the Bell Trolls"


def test_unknown_tokens_and_empty_brackets_disappear():
    name = fliks_naming.series_file(
        "{Series Title} [{Quality Full}] S{season:00}E{episode:00} {Episode Title}? ({Release Group})",
        "What/If",
        3,
        10,
    )
    assert name == "WhatIf S03E10"
    assert fliks_naming.season_folder("Staffel {season}", 2) == "Staffel 2"
    assert fliks_naming.season_folder("Season {season:00}", 2) == "Season 02"
    assert (
        fliks_naming.movie_file(
            "{Movie Title} ({Release Year}) {Quality Full} {TMDB Id}",
            "Interstellar",
            year=2014,
            tmdb_id=157336,
        )
        == "Interstellar (2014) 157336"
    )


def naming_on(monkeypatch, formats=None):
    monkeypatch.setenv(fliks.NAMING, "1")
    monkeypatch.setattr(
        fliks, "naming_formats", lambda: {**fliks.NAMING_DEFAULTS, **(formats or {})}
    )


def test_fliks_series_gets_fliks_names(configured, monkeypatch):
    bind(SERIES, "Disenchantment")
    naming_on(monkeypatch)
    _root, path = seerr_files.output(
        entry(SERIES, 1, 2, episode_title="For Whom the Bell Trolls"), "mkv"
    )
    assert path == (
        configured
        / "Disenchantment"
        / "Season 01"
        / "Disenchantment - S01E02 - For Whom the Bell Trolls.mkv"
    )


def test_custom_fliks_formats_are_followed(configured, monkeypatch):
    bind(SERIES, "Disenchantment")
    naming_on(
        monkeypatch,
        {
            "naming_series_format": "{Series Title} {season:00}x{episode:00}",
            "naming_season_folder_format": "Staffel {season}",
        },
    )
    _root, path = seerr_files.output(entry(SERIES, 2, 5), "mp4")
    assert (
        path == configured / "Disenchantment" / "Staffel 2" / "Disenchantment 02x05.mp4"
    )


def test_fliks_movie_gets_fliks_name(configured, monkeypatch):
    bind(MOVIE, "Interstellar (2014)")
    naming_on(monkeypatch)
    _root, path = seerr_files.output(entry(MOVIE, 0, 0), "mkv")
    assert path == configured / "Interstellar (2014)" / "Interstellar (2014).mkv"


def test_without_the_option_the_old_layout_stays(configured):
    bind(SERIES, "Disenchantment")
    _root, path = seerr_files.output(entry(SERIES, 1, 2), "mkv")
    assert path == (
        configured / "Disenchantment" / "Season 01" / "Disenchantment S01E02.mkv"
    )


def test_titles_not_from_fliks_keep_the_old_layout(configured, monkeypatch):
    naming_on(monkeypatch)
    _root, path = seerr_files.output(entry(SERIES, 1, 2), "mkv")
    assert path.name == "Disenchantment S01E02.mkv"


def test_naming_formats_are_read_from_fliks(configured, monkeypatch):
    asked = []

    class Reply:
        status_code = 200

        def __init__(self, value):
            self.value = value

        def json(self):
            return {"key": "k", "value": self.value}

    values = {
        "naming_series_format": "{Series Title} S{season:00}E{episode:00}",
        "naming_season_folder_format": None,
        "naming_movie_format": "",
    }

    def send(method, path, scope, **params):
        asked.append((method, path, scope))
        return Reply(values[path.rsplit("/", 1)[1]])

    monkeypatch.setattr(fliks, "_send", send)
    formats = fliks.naming_formats()
    assert formats["naming_series_format"] == "{Series Title} S{season:00}E{episode:00}"
    assert formats["naming_season_folder_format"] == "Season {season:00}"
    assert (
        formats["naming_movie_format"] == fliks.NAMING_DEFAULTS["naming_movie_format"]
    )
    assert {scope for _m, _p, scope in asked} == {"settings.access"}
    fliks.naming_formats()
    assert len(asked) == 3  # cached


def test_naming_falls_back_to_the_defaults_without_the_scope(configured, monkeypatch):
    def send(method, path, scope, **params):
        raise fliks.FliksError("The Fliks API key needs the settings.access scope")

    monkeypatch.setattr(fliks, "_send", send)
    assert fliks.naming_formats() == fliks.NAMING_DEFAULTS


def test_the_option_is_a_download_setting(monkeypatch):
    from h0melab.web import settings_store

    monkeypatch.setattr(settings_store, "_persist_settings", lambda updates: None)
    settings_store.update_settings({"fliks_naming": True})
    assert fliks.naming_enabled()
    assert settings_store.read_settings()["fliks_naming"] is True


def test_schema_has_the_fliks_files_table():
    with db.session() as conn:
        seerr.schema(conn)
        columns = [r[1] for r in conn.execute("PRAGMA table_info(seerr_fliks_files)")]
    assert columns == ["media_type", "tmdb_id", "season", "episode"]
