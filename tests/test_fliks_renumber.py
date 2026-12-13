"""Renaming older files to Fliks' (TMDB's) episode numbers."""

import pytest

from h0melab.web import db, fliks, fliks_plugin, fliks_renumber, seerr, tmdb

KEY = "fka_" + "a" * 64
MEDIA_ID = 7


def seasons(spec):
    """{season: {episode: (German name, English name)}} as TMDB answers it."""

    def details(tmdb_id, number, language="de-DE"):
        episodes = [
            {
                "episode_number": episode,
                "season_number": number,
                "name": names[0 if language == "de-DE" else 1],
            }
            for episode, names in spec[number].items()
        ]
        return {"season_number": number, "episodes": episodes}

    return details


@pytest.fixture
def series(monkeypatch, tmp_path):
    """A Fliks series in `<tmp>/Show`; returns a function that sets TMDB's seasons."""
    monkeypatch.setenv(fliks.ENABLED, "1")
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)
    root = tmp_path / "library"
    (root / "Show").mkdir(parents=True)
    monkeypatch.setattr(
        fliks_renumber.media_targets, "resolve", lambda kind: (1, root, 0)
    )
    monkeypatch.setattr(
        fliks,
        "media_details",
        lambda media_id: {"tmdbId": 99, "folderName": "Show", "title": "Show"},
    )
    monkeypatch.setattr(fliks, "naming_formats", lambda: dict(fliks.NAMING_DEFAULTS))
    rescans = []
    monkeypatch.setattr(
        fliks, "schedule_rescan", lambda media_id, delay=None: rescans.append(media_id)
    )

    def tmdb_has(spec):
        monkeypatch.setattr(
            tmdb,
            "identity_details",
            lambda kind, tmdb_id: {"seasons": [{"season_number": n} for n in spec]},
        )
        monkeypatch.setattr(tmdb, "season_details", seasons(spec))

    tmdb_has.root = root / "Show"
    tmdb_has.rescans = rescans
    return tmdb_has


def video(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"x" * 10)
    return path


def numbered(first, count, prefix="E"):
    return {
        first + i: (f"Folge {first + i}", f"{prefix}{first + i}") for i in range(count)
    }


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------
def test_seasons_numbered_through_get_their_tmdb_number(series):
    """One Piece: TMDB's season 2 is episodes 62-77, the files count from 1."""
    series({1: numbered(1, 61), 2: numbered(62, 16)})
    video(series.root / "Season 01", "One Piece - S01E05 - DVD.mp4")
    video(series.root / "Season 02", "One Piece - S02E09 - DVD.mp4")
    video(series.root / "Season 02", "One Piece - S02E16 - DVD.mp4")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert plan["unchanged"] == 1
    assert [(row["from"], row["to"], row["reason"]) for row in plan["changes"]] == [
        (
            "Season 02/One Piece - S02E09 - DVD.mp4",
            "Season 02/One Piece - S02E70 - DVD.mp4",
            "through",
        ),
        (
            "Season 02/One Piece - S02E16 - DVD.mp4",
            "Season 02/One Piece - S02E77 - DVD.mp4",
            "through",
        ),
    ]


def test_an_episode_title_moves_a_file_to_its_tmdb_season(series):
    """Seasons cut differently: the title names TMDB's season 3 episode 17."""
    series(
        {
            3: {
                16: ("x", "When a Stan Loves a Woman"),
                17: ("Lass die Leute reden", "I Can't Stan You"),
            },
            4: {1: ("Urlaub", "The Vacation Goo")},
        }
    )
    video(series.root / "Season 04", "Dad - S04E01 - I Can't Stan You HDTV-720p.mp4")
    video(series.root / "Season 04", "Dad - S04E02 - The Vacation Goo HDTV-720p.mp4")
    video(series.root / "Season 03", "Dad - S03E16 - When a Stan Loves a Woman DVD.mp4")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert [(row["from"], row["to"], row["episode"]) for row in plan["changes"]] == [
        (
            "Season 04/Dad - S04E01 - I Can't Stan You HDTV-720p.mp4",
            "Season 03/Dad - S03E17 - I Can't Stan You HDTV-720p.mp4",
            "Lass die Leute reden",
        ),
        (
            "Season 04/Dad - S04E02 - The Vacation Goo HDTV-720p.mp4",
            "Season 04/Dad - S04E01 - The Vacation Goo HDTV-720p.mp4",
            "Urlaub",
        ),
    ]
    assert plan["unchanged"] == 1


def test_german_titles_count_too(series):
    series({1: {1: ("Der Anfang", "The Start"), 2: ("Das Ende", "The End")}})
    video(series.root / "Season 01", "Show S01E01 - Das Ende.mkv")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert plan["changes"][0]["to"] == "Season 01/Show S01E02 - Das Ende.mkv"


def test_a_title_tmdb_uses_twice_decides_nothing(series):
    series({1: {1: ("Pilot", "Pilot"), 5: ("Pilot", "Pilot")}})
    video(series.root / "Season 01", "Show - S01E01 - Pilot.mkv")
    video(series.root / "Season 01", "Show - S01E05 - Pilot.mkv")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert plan["changes"] == []
    assert plan["unchanged"] == 2


def test_numbers_tmdb_does_not_know_stay_as_they_are(series):
    """Season 1 starts at 1 on TMDB too: an episode 30 of 20 has no place."""
    series({1: numbered(1, 20)})
    video(series.root / "Season 01", "Show S01E30.mkv")
    video(series.root / "Season 09", "Show S09E01.mkv")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert plan["changes"] == []
    assert plan["unmatched"] == [
        "Season 01/Show S01E30.mkv",
        "Season 09/Show S09E01.mkv",
    ]


def test_a_name_already_taken_is_left_alone(series):
    series({2: numbered(62, 16)})
    video(series.root / "Season 02", "One Piece - S02E01 - DVD.mp4")
    video(series.root / "Season 02", "One Piece - S02E62 - DVD.mp4")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert plan["changes"] == []
    assert plan["conflicts"] == ["Season 02/One Piece - S02E01 - DVD.mp4"]


def test_a_titleless_twin_of_a_moved_file_is_shown_for_a_look(series):
    series({3: {17: ("x", "I Can't Stan You")}, 4: {1: ("y", "The Vacation Goo")}})
    video(series.root / "Season 04", "Dad - S04E01 - I Can't Stan You.mp4")
    video(series.root / "Season 04", "Dad S04E01.mp4")

    plan = fliks_renumber.plan(MEDIA_ID)

    assert plan["check"] == ["Season 04/Dad S04E01.mp4"]
    assert len(plan["changes"]) == 1


# ---------------------------------------------------------------------------
# Renaming
# ---------------------------------------------------------------------------
def test_renaming_follows_the_preview_and_asks_fliks_to_rescan(series):
    series({2: numbered(62, 16), 3: {17: ("x", "I Can't Stan You")}})
    old = video(series.root / "Season 02", "One Piece - S02E09 - DVD.mp4")
    (series.root / "Season 02" / "One Piece - S02E09 - DVD.de.srt").write_text("1")
    moved = video(series.root / "Season 04", "Dad - S04E01 - I Can't Stan You.mp4")
    with db.session() as conn:
        seerr.schema(conn)
        conn.execute("INSERT INTO seerr_files VALUES ('tv',99,2,9,?,10,1)", (str(old),))
        fliks_plugin.schema(conn)
        conn.execute("INSERT INTO fliks_unavailable VALUES ('tv',99,2,9e12)")
    plan = fliks_renumber.plan(MEDIA_ID)

    done = fliks_renumber.apply(MEDIA_ID, plan["token"])

    assert done == {"renamed": 2, "failed": []}
    new = series.root / "Season 02" / "One Piece - S02E70 - DVD.mp4"
    assert new.is_file() and not old.exists()
    assert (series.root / "Season 02" / "One Piece - S02E70 - DVD.de.srt").is_file()
    assert (series.root / "Season 03" / "Dad - S03E17 - I Can't Stan You.mp4").is_file()
    assert not moved.exists()
    assert not (series.root / "Season 04").exists()  # left empty, removed
    with db.session() as conn:
        rows = conn.execute("SELECT season, episode, path FROM seerr_files").fetchall()
        blocked = conn.execute("SELECT COUNT(*) FROM fliks_unavailable").fetchone()[0]
    assert [tuple(row) for row in rows] == [(2, 70, str(new))]
    assert blocked == 0
    assert series.rescans == [MEDIA_ID]
    assert fliks_renumber.plan(MEDIA_ID)["changes"] == []


def test_files_changed_since_the_preview_are_not_renamed(series):
    series({2: numbered(62, 16)})
    old = video(series.root / "Season 02", "One Piece - S02E09 - DVD.mp4")
    plan = fliks_renumber.plan(MEDIA_ID)
    video(series.root / "Season 02", "One Piece - S02E10 - DVD.mp4")

    with pytest.raises(fliks_renumber.RenumberError):
        fliks_renumber.apply(MEDIA_ID, plan["token"])

    assert old.exists()
    assert series.rescans == []


def test_nothing_to_rename_changes_nothing(series):
    series({1: numbered(1, 5)})
    video(series.root / "Season 01", "Show S01E01.mkv")
    plan = fliks_renumber.plan(MEDIA_ID)

    assert fliks_renumber.apply(MEDIA_ID, plan["token"]) == {"renamed": 0, "failed": []}
    assert series.rescans == []


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def test_the_api_previews_and_renames(series, client):
    series({2: numbered(62, 16)})
    video(series.root / "Season 02", "One Piece - S02E09 - DVD.mp4")

    plan = client.get(f"/api/integrations/fliks/renumber/{MEDIA_ID}").get_json()
    assert len(plan["changes"]) == 1

    stale = client.post(
        f"/api/integrations/fliks/renumber/{MEDIA_ID}", json={"token": "x"}
    )
    assert stale.status_code == 400

    done = client.post(
        f"/api/integrations/fliks/renumber/{MEDIA_ID}", json={"token": plan["token"]}
    )
    assert done.get_json() == {"renamed": 1, "failed": []}


def test_the_api_needs_fliks(client):
    assert client.get("/api/integrations/fliks/renumber/1").status_code == 400
