import time
from typing import ClassVar

import pytest

from h0melab.web import fliks, fliks_catalog, settings_store, sitesearch, tmdb

KEY = "fka_" + "a" * 64

INTERSTELLAR = {
    "id": 157336,
    "title": "Interstellar",
    "original_title": "Interstellar",
    "release_date": "2014-11-05",
    "popularity": 80.0,
    "vote_average": 8.4,
    "genre_ids": [12, 18, 878],
}
INCEPTION = {
    "id": 27205,
    "title": "Inception",
    "original_title": "Inception",
    "release_date": "2010-07-15",
    "popularity": 60.0,
    "vote_average": 8.3,
    "genre_ids": [28, 878],
}
UNKNOWN = {
    "id": 1,
    "title": "Nowhere To Be Found",
    "original_title": "Nowhere To Be Found",
    "release_date": "2020-01-01",
    "popularity": 99.0,
}
DARK = {
    "id": 70523,
    "name": "Dark",
    "original_name": "Dark",
    "first_air_date": "2017-12-01",
    "popularity": 50.0,
}


@pytest.fixture(autouse=True)
def clean_caches():
    for cache in (
        fliks_catalog._site_cache,
        fliks_catalog._library_cache,
        fliks_catalog._match_cache,
        fliks_catalog._pools,
        fliks_catalog._pool_building,
        fliks_catalog._seen,
    ):
        cache.clear()
    yield


@pytest.fixture
def setup(monkeypatch):
    """TMDB, the sites and the Fliks library from memory; returns the TMDB calls."""
    monkeypatch.setenv(fliks.ENABLED, "1")
    monkeypatch.setenv(fliks.PLUGIN, "1")
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)
    monkeypatch.setattr(tmdb, "configured", lambda: True)
    monkeypatch.setattr(settings_store, "site_enabled", lambda site: True)
    monkeypatch.setattr(fliks, "library_tmdb_ids", lambda kind: set())
    calls = []
    answers = {
        "/search/movie": [INTERSTELLAR, INCEPTION, UNKNOWN],
        "/search/tv": [DARK],
    }

    def raw(path, params):
        calls.append((path, dict(params)))
        if path.startswith("/search/"):
            query = fliks_catalog.norm(params.get("query"))
            hits = [
                i
                for i in answers[path]
                if not query
                or query in fliks_catalog.norm(i.get("title") or i.get("name"))
                or query == "space"
            ]
            return 200, {"page": 1, "results": hits, "total_results": len(hits)}, None
        return 200, {"id": 1, "path": path}, None

    monkeypatch.setattr(tmdb, "raw", raw)
    return calls


def sites(monkeypatch, table):
    """`table`: site -> list of hits, for every query."""

    def search(site, keyword):
        return list(table.get(site, []))

    monkeypatch.setattr(sitesearch, "search", search)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
def test_titles_are_compared_loosely():
    assert fliks_catalog.norm("Die Tribute von Panem – Mockingjay (2014)") == (
        "die tribute von panem mockingjay"
    )
    assert fliks_catalog.norm("Fast & Furious") == "fast and furious"
    assert fliks_catalog.norm("Straße") == "strasse"
    assert fliks_catalog.norm("Amélie") == "amelie"


@pytest.mark.parametrize(
    "hit,expected",
    [
        ({"title": "Interstellar"}, True),
        ({"title": "Interstellar (2014)"}, True),
        ({"title": "Interstellar", "year": 2015}, True),
        ({"title": "Interstellar", "year": 2016}, False),
        ({"title": "Interstellar", "media_type": "series"}, False),
        ({"title": "Something", "tmdb_id": 157336}, True),
        ({"title": "Interstellar", "tmdb_id": 99}, False),
        ({"title": "Andere", "alternative_titles": ["Interstellar"]}, True),
        ({"title": "Interstellar 2"}, False),
    ],
)
def test_site_hits_match_tmdb_items(hit, expected):
    assert fliks_catalog.matches(INTERSTELLAR, hit, "movie") is expected


def test_series_match_by_name():
    assert fliks_catalog.matches(DARK, {"title": "Dark", "media_type": "series"}, "tv")
    assert not fliks_catalog.matches(
        DARK, {"title": "Dark", "media_type": "movie"}, "tv"
    )


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def test_search_keeps_only_what_a_site_has(setup, monkeypatch):
    sites(monkeypatch, {"megakino": [{"title": "Interstellar (2014)"}]})
    status, body, _ = fliks_catalog.relay(
        "/search/movie", {"query": "space", "language": "de-DE"}
    )
    assert status == 200
    assert [i["id"] for i in body["results"]] == [157336]
    assert body["total_results"] == 1


def test_search_asks_every_enabled_site_of_the_kind(setup, monkeypatch):
    asked = []

    def search(site, keyword):
        asked.append((site, keyword))
        return []

    monkeypatch.setattr(sitesearch, "search", search)
    monkeypatch.setattr(settings_store, "site_enabled", lambda site: site != "filmo")
    fliks_catalog.relay("/search/movie", {"query": "space"})
    assert sorted(asked) == sorted(
        (site, "space") for site in sitesearch.MOVIE_SITES if site != "filmo"
    )


def test_site_answers_are_cached(setup, monkeypatch):
    asked = []

    def search(site, keyword):
        asked.append(site)
        return [{"title": "Interstellar"}]

    monkeypatch.setattr(sitesearch, "search", search)
    fliks_catalog.relay("/search/movie", {"query": "space"})
    fliks_catalog.relay("/search/movie", {"query": "Space"})
    assert len(asked) == len(sitesearch.MOVIE_SITES)


def test_failed_site_is_not_cached(setup, monkeypatch):
    monkeypatch.setattr(
        sitesearch, "search", lambda site, keyword: sitesearch.SearchResults(error="x")
    )
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "space"})
    assert body["results"] == []
    assert fliks_catalog._site_cache == {}


def test_slow_site_does_not_hold_the_search(setup, monkeypatch):
    monkeypatch.setattr(fliks_catalog, "SITE_SHARE", 0.2)

    def search(site, keyword):
        if site == "megakino":
            time.sleep(1)
            return [{"title": "Inception"}]
        return [{"title": "Interstellar"}] if site == "filmpalast" else []

    monkeypatch.setattr(sitesearch, "search", search)
    started = time.time()
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "space"})
    assert time.time() - started < 0.9
    assert [i["id"] for i in body["results"]] == [157336]


def test_titles_in_the_fliks_library_are_left_out(setup, monkeypatch):
    sites(
        monkeypatch, {"megakino": [{"title": "Interstellar"}, {"title": "Inception"}]}
    )
    monkeypatch.setattr(fliks, "library_tmdb_ids", lambda kind: {157336})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "space"})
    assert [i["id"] for i in body["results"]] == [27205]


def test_unreadable_library_keeps_the_search_working(setup, monkeypatch):
    sites(monkeypatch, {"megakino": [{"title": "Interstellar"}]})

    def broken(kind):
        raise fliks.FliksError("Fliks is not reachable")

    monkeypatch.setattr(fliks, "library_tmdb_ids", broken)
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "space"})
    assert [i["id"] for i in body["results"]] == [157336]


def test_series_search_uses_the_series_sites(setup, monkeypatch):
    sites(monkeypatch, {"sto": [{"title": "Dark", "media_type": "series"}]})
    _, body, _ = fliks_catalog.relay("/search/tv", {"query": "dark"})
    assert [i["id"] for i in body["results"]] == [70523]


def test_an_import_match_gets_every_tmdb_hit(setup, monkeypatch):
    asked = []

    def search(site, keyword):
        asked.append(site)
        return []

    monkeypatch.setattr(sitesearch, "search", search)
    monkeypatch.setattr(fliks, "library_tmdb_ids", lambda kind: {157336})
    status, body, _ = fliks_catalog.relay(
        "/search/movie", {"query": "space", "scope": "all", "language": "de-DE"}
    )
    assert status == 200
    assert [i["id"] for i in body["results"]] == [157336, 27205, 1]
    assert asked == []
    assert setup[-1] == ("/search/movie", {"query": "space", "language": "de-DE"})


def test_scope_all_does_not_open_other_paths(setup):
    with pytest.raises(fliks_catalog.RelayError):
        fliks_catalog.relay("/account", {"scope": "all"})


def test_tmdb_errors_pass_through(setup, monkeypatch):
    monkeypatch.setattr(tmdb, "raw", lambda path, params: (429, {"x": 1}, "3"))
    assert fliks_catalog.relay("/search/movie", {"query": "x"}) == (429, {"x": 1}, "3")


# ---------------------------------------------------------------------------
# Site hits looked up on TMDB (match by TMDB id)
# ---------------------------------------------------------------------------
PIRATES = {
    "id": 22,
    "title": "Fluch der Karibik",
    "original_title": "Pirates of the Caribbean: The Curse of the Black Pearl",
    "release_date": "2003-07-09",
}
HOBBIT = {
    "id": 49051,
    "title": "Der Hobbit: Eine unerwartete Reise",
    "original_title": "The Hobbit: An Unexpected Journey",
    "release_date": "2012-12-12",
}
OTHER = {"id": 5, "title": "Something Else", "release_date": "1999-01-01"}


def tmdb_answers(monkeypatch, table, calls=None):
    """`table`: TMDB search term -> results; details by `/movie/<id>` keys."""

    def raw(path, params):
        if calls is not None:
            calls.append((path, params.get("query")))
        if path.startswith("/search/"):
            results = table.get(params.get("query"), [])
            return 200, {"page": 1, "results": results}, None
        if path in table:
            return 200, table[path], None
        return 404, {"status_code": 34}, None

    monkeypatch.setattr(tmdb, "raw", raw)


@pytest.mark.parametrize(
    "site,tmdb_title",
    [
        ("Dark - Staffel 1", "Dark"),
        ("Dark Matter - Der Zeitenläufer - 2 Staffel", "Dark Matter: Der Zeitenläufer"),
        ("The Office", "Office"),
        ("Die Schöne und das Biest", "Schöne und das Biest"),
    ],
)
def test_title_variants_match(site, tmdb_title):
    item = {"id": 9, "name": tmdb_title, "original_name": "x"}
    assert fliks_catalog.matches(item, {"title": site}, "tv")


def test_search_title_drops_brackets_and_season():
    assert fliks_catalog.search_title("Dark (2017) - Staffel 2") == "Dark"
    assert fliks_catalog.search_title("Dark Hearts - 1. Staffel") == "Dark Hearts"
    assert fliks_catalog.search_title("Interstellar [HD]") == "Interstellar"


def test_a_site_hit_tmdb_search_missed_is_found_by_its_own_title(setup, monkeypatch):
    sites(monkeypatch, {"moflix": [{"title": "Fluch der Karibik", "year": 2003}]})
    tmdb_answers(monkeypatch, {"fluch": [], "Fluch der Karibik": [PIRATES]})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "fluch"})
    assert [i["id"] for i in body["results"]] == [22]


def test_a_title_written_differently_joins_by_year(setup, monkeypatch):
    sites(monkeypatch, {"megakino": [{"title": "Der Hobbit 1", "year": 2012}]})
    tmdb_answers(monkeypatch, {"hobbit": [], "Der Hobbit 1": [HOBBIT, OTHER]})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "hobbit"})
    assert [i["id"] for i in body["results"]] == [49051]


def test_a_wrong_year_is_not_joined(setup, monkeypatch):
    sites(monkeypatch, {"megakino": [{"title": "Der Hobbit 1", "year": 1977}]})
    tmdb_answers(monkeypatch, {"Der Hobbit 1": [HOBBIT]})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "hobbit"})
    assert body["results"] == []


def test_an_unsure_lookup_without_year_is_not_joined(setup, monkeypatch):
    sites(monkeypatch, {"megakino": [{"title": "Der Hobbit 1"}]})
    tmdb_answers(monkeypatch, {"Der Hobbit 1": [HOBBIT, OTHER]})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "hobbit"})
    assert body["results"] == []


def test_a_single_tmdb_answer_is_joined(setup, monkeypatch):
    sites(monkeypatch, {"megakino": [{"title": "Der Hobbit 1"}]})
    tmdb_answers(monkeypatch, {"Der Hobbit 1": [HOBBIT]})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "hobbit"})
    assert [i["id"] for i in body["results"]] == [49051]


def test_a_site_tmdb_id_is_read_from_tmdb(setup, monkeypatch):
    sites(monkeypatch, {"moflix": [{"title": "Egal", "tmdb_id": 22}]})
    details = {**PIRATES, "genres": [{"id": 12, "name": "Abenteuer"}]}
    tmdb_answers(monkeypatch, {"/movie/22": details})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "egal"})
    assert [i["id"] for i in body["results"]] == [22]
    assert body["results"][0]["genre_ids"] == [12]


def test_unrelated_site_hits_are_not_looked_up(setup, monkeypatch):
    calls = []
    sites(monkeypatch, {"megakino": [{"title": "Batman"}, {"title": "Dark City"}]})
    tmdb_answers(monkeypatch, {"Dark City": [OTHER | {"title": "Dark City"}]}, calls)
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "dark"})
    assert [i["id"] for i in body["results"]] == [5]
    assert ("/search/movie", "Batman") not in calls


def test_last_word_counts_as_prefix(setup, monkeypatch):
    sites(monkeypatch, {"moflix": [{"title": "Fluch der Karibik", "year": 2003}]})
    tmdb_answers(monkeypatch, {"Fluch der Karibik": [PIRATES]})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "fluch der kar"})
    assert [i["id"] for i in body["results"]] == [22]


def test_looked_up_titles_leave_out_the_library(setup, monkeypatch):
    sites(monkeypatch, {"moflix": [{"title": "Fluch der Karibik", "year": 2003}]})
    tmdb_answers(monkeypatch, {"Fluch der Karibik": [PIRATES]})
    monkeypatch.setattr(fliks, "library_tmdb_ids", lambda kind: {22})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "fluch"})
    assert body["results"] == []


def test_lookups_are_cached_and_capped(setup, monkeypatch):
    calls = []
    monkeypatch.setattr(fliks_catalog, "REVERSE_LIMIT", 2)
    hits = [{"title": f"Fluch {n}"} for n in range(5)]
    sites(monkeypatch, {"moflix": hits})
    tmdb_answers(monkeypatch, {}, calls)
    fliks_catalog.relay("/search/movie", {"query": "fluch"})
    fliks_catalog._site_cache.clear()
    fliks_catalog.relay("/search/movie", {"query": "fluch"})
    lookups = [c for c in calls if c[1] != "fluch"]
    assert lookups == [("/search/movie", "Fluch 0"), ("/search/movie", "Fluch 1")]


def test_tmdb_and_sites_are_asked_at_once(setup, monkeypatch):
    def slow_raw(path, params):
        time.sleep(0.4)
        return 200, {"results": [INTERSTELLAR]}, None

    def slow_site(site, keyword):
        time.sleep(0.4)
        return [{"title": "Interstellar"}]

    monkeypatch.setattr(tmdb, "raw", slow_raw)
    monkeypatch.setattr(sitesearch, "search", slow_site)
    started = time.time()
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "interstellar"})
    assert time.time() - started < 0.75
    assert [i["id"] for i in body["results"]] == [157336]


def test_the_same_work_shows_once(setup, monkeypatch):
    sites(
        monkeypatch,
        {
            "megakino": [{"title": "Interstellar"}],
            "moflix": [{"title": "Interstellar", "year": 2014}],
            "filmo": [{"title": "Interstellar (HD)"}],
        },
    )
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "interstellar"})
    assert [i["id"] for i in body["results"]] == [157336]


# ---------------------------------------------------------------------------
# Within Fliks' 3 s cut
# ---------------------------------------------------------------------------
def test_search_answers_within_the_deadline(setup, monkeypatch):
    monkeypatch.setattr(fliks_catalog, "SITE_SHARE", 0.2)
    monkeypatch.setattr(fliks_catalog, "SEARCH_DEADLINE", 0.4)

    def search(site, keyword):
        if site == "filmpalast":
            return [{"title": "Interstellar"}]
        time.sleep(1.5)
        return [{"title": "Fluch der Karibik", "year": 2003}]

    def raw(path, params):
        if params.get("query") == "Fluch der Karibik":
            time.sleep(1.5)
        return 200, {"results": [INTERSTELLAR]}, None

    monkeypatch.setattr(sitesearch, "search", search)
    monkeypatch.setattr(tmdb, "raw", raw)
    started = time.time()
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "space"})
    assert time.time() - started < 0.7
    assert [i["id"] for i in body["results"]] == [157336]


def test_a_slow_tmdb_does_not_pass_the_deadline(setup, monkeypatch):
    monkeypatch.setattr(fliks_catalog, "SEARCH_DEADLINE", 0.3)
    sites(monkeypatch, {"megakino": [{"title": "Interstellar"}]})

    def raw(path, params):
        time.sleep(1)
        return 200, {"results": [INTERSTELLAR]}, None

    monkeypatch.setattr(tmdb, "raw", raw)
    started = time.time()
    with pytest.raises(fliks_catalog.Incomplete):
        fliks_catalog.relay("/search/movie", {"query": "interstellar"})
    assert time.time() - started < 0.6


def test_nothing_yet_from_a_slow_site_is_not_an_empty_answer(setup, monkeypatch):
    monkeypatch.setattr(fliks_catalog, "SITE_SHARE", 0.1)
    monkeypatch.setattr(fliks_catalog, "SEARCH_DEADLINE", 0.2)

    def search(site, keyword):
        time.sleep(0.5 if site == "megakino" else 0)
        return [{"title": "Interstellar"}] if site == "megakino" else []

    monkeypatch.setattr(sitesearch, "search", search)
    with pytest.raises(fliks_catalog.Incomplete):
        fliks_catalog.relay("/search/movie", {"query": "interstellar"})
    time.sleep(0.6)
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "interstellar"})
    assert [i["id"] for i in body["results"]] == [157336]


def test_nothing_found_by_every_site_is_an_empty_answer(setup, monkeypatch):
    sites(monkeypatch, {})
    _, body, _ = fliks_catalog.relay("/search/movie", {"query": "interstellar"})
    assert body["results"] == []


def test_hits_of_earlier_searches_count(setup, monkeypatch):
    sites(monkeypatch, {"sto": [{"title": "Dark", "media_type": "series"}]})
    fliks_catalog.relay("/search/tv", {"query": "da"})
    sites(monkeypatch, {})
    _, body, _ = fliks_catalog.relay("/search/tv", {"query": "dark"})
    assert [i["id"] for i in body["results"]] == [70523]


def test_showcase_titles_are_searchable(setup, showcases, monkeypatch):
    fliks_catalog.relay("/trending/tv/week", {"language": "de-DE"})
    sites(monkeypatch, {})
    _, body, _ = fliks_catalog.relay("/search/tv", {"query": "dark"})
    assert [i["id"] for i in body["results"]] == [70523]


def test_remembered_hits_are_capped(monkeypatch):
    monkeypatch.setattr(fliks_catalog, "SEEN_LIMIT", 2)
    fliks_catalog.remember(
        "sto", [{"title": "A", "url": "a"}, {"title": "B", "url": "b"}]
    )
    fliks_catalog.remember("sto", [{"title": "C", "url": "c"}])
    assert [k[1] for k in fliks_catalog._seen] == ["b", "c"]


def test_incomplete_search_is_never_repeated_by_fliks(client, setup, monkeypatch):
    def broken(path, params):
        raise fliks_catalog.Incomplete("still answering")

    monkeypatch.setattr(fliks_catalog, "relay", broken)
    response = client.get(f"{URL}?path=/search/tv&query=dark")
    assert response.status_code == 425


# ---------------------------------------------------------------------------
# Pass-through
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        "/movie/157336",
        "/tv/1399",
        "/tv/1399/season/2",
        "/movie/157336/images",
        "/tv/1399/season/2/images",
        "/tv/1399/season/2/episode/3/images",
        "/genre/movie/list",
        "/person/525",
    ],
)
def test_details_pass_through(setup, path):
    status, body, _ = fliks_catalog.relay(path, {"language": "de-DE", "api_key": "x"})
    assert status == 200 and body["path"] == path
    assert setup[-1] == (path, {"language": "de-DE"})


@pytest.mark.parametrize(
    "path",
    [
        "/find/tt0816692",
        "/person/525/combined_credits",
        "/movie/157336/recommendations",
        "/account",
        "/movie/../account",
        None,
    ],
)
def test_other_paths_are_refused(setup, path):
    with pytest.raises(fliks_catalog.RelayError):
        fliks_catalog.relay(path, {})


def test_relay_needs_tmdb(setup, monkeypatch):
    monkeypatch.setattr(tmdb, "configured", lambda: False)
    with pytest.raises(fliks_catalog.RelayError, match="TMDB"):
        fliks_catalog.relay("/movie/1", {})


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------
@pytest.fixture
def showcases(monkeypatch):
    rows = {
        "movie": [
            (
                "megakino",
                lambda: [{"title": "Interstellar (2014)"}, {"title": "Inception"}],
            ),
            (
                "filmpalast",
                lambda: [{"title": "Interstellar"}, {"title": "Unbekannt XYZ"}],
            ),
        ],
        "tv": [("sto", lambda: [{"title": "Dark"}])],
    }
    monkeypatch.setattr(fliks_catalog, "_showcases", lambda kind: rows[kind])
    return rows


def test_lists_hold_the_sites_showcases(setup, showcases):
    status, body, _ = fliks_catalog.relay("/movie/popular", {"language": "de-DE"})
    assert status == 200
    assert [i["id"] for i in body["results"]] == [157336, 27205]
    assert body["total_results"] == 2


def test_series_lists(setup, showcases):
    _, body, _ = fliks_catalog.relay("/trending/tv/week", {"language": "de-DE"})
    assert [i["id"] for i in body["results"]] == [70523]


def test_showcase_titles_are_matched_once(setup, showcases):
    fliks_catalog.relay("/movie/popular", {"language": "de-DE"})
    searches = [c for c in setup if c[0] == "/search/movie"]
    fliks_catalog._pools.clear()
    fliks_catalog.relay("/movie/popular", {"language": "de-DE"})
    assert [c for c in setup if c[0] == "/search/movie"] == searches
    assert {c[1]["query"] for c in searches} == {
        "Interstellar",
        "Inception",
        "Unbekannt XYZ",
    }


def test_lists_leave_out_the_library(setup, showcases, monkeypatch):
    monkeypatch.setattr(fliks, "library_tmdb_ids", lambda kind: {27205})
    _, body, _ = fliks_catalog.relay("/movie/popular", {"language": "de-DE"})
    assert [i["id"] for i in body["results"]] == [157336]


def test_discover_filters_and_sorts(setup, showcases):
    _, body, _ = fliks_catalog.relay(
        "/discover/movie", {"with_genres": "28,878", "sort_by": "popularity.desc"}
    )
    assert [i["id"] for i in body["results"]] == [27205]
    _, body, _ = fliks_catalog.relay(
        "/discover/movie", {"primary_release_date.gte": "2012-01-01"}
    )
    assert [i["id"] for i in body["results"]] == [157336]
    _, body, _ = fliks_catalog.relay(
        "/discover/movie", {"sort_by": "primary_release_date.asc"}
    )
    assert [i["id"] for i in body["results"]] == [27205, 157336]
    _, body, _ = fliks_catalog.relay("/discover/movie", {"vote_average.gte": "8.35"})
    assert [i["id"] for i in body["results"]] == [157336]


def test_upcoming_only_lists_unreleased_movies(setup, showcases):
    _, body, _ = fliks_catalog.relay("/movie/upcoming", {})
    assert body["results"] == []


def test_lists_are_paged(setup, showcases, monkeypatch):
    monkeypatch.setattr(fliks_catalog, "PAGE_SIZE", 1)
    _, first, _ = fliks_catalog.relay("/movie/popular", {"page": "1"})
    _, second, _ = fliks_catalog.relay("/movie/popular", {"page": "2"})
    assert [i["id"] for i in first["results"]] == [157336]
    assert [i["id"] for i in second["results"]] == [27205]
    assert first["total_pages"] == 2


def test_stale_pool_is_served_while_rebuilt(setup, showcases, monkeypatch):
    fliks_catalog._pools[("movie", "de-DE")] = (0, [INCEPTION])
    started = []
    monkeypatch.setattr(
        fliks_catalog.threading,
        "Thread",
        lambda **kw: type("T", (), {"start": lambda self: started.append(kw)})(),
    )
    _, body, _ = fliks_catalog.relay("/movie/popular", {"language": "de-DE"})
    assert [i["id"] for i in body["results"]] == [27205]
    assert started and started[0]["args"] == ("movie", "de-DE")


def test_a_broken_showcase_does_not_empty_the_list(setup, monkeypatch):
    def broken():
        raise RuntimeError("site down")

    monkeypatch.setattr(
        fliks_catalog,
        "_showcases",
        lambda kind: [
            ("megakino", broken),
            ("filmpalast", lambda: [{"title": "Inception"}]),
        ],
    )
    _, body, _ = fliks_catalog.relay("/movie/popular", {})
    assert [i["id"] for i in body["results"]] == [27205]


# ---------------------------------------------------------------------------
# Fliks library and TMDB relay helpers
# ---------------------------------------------------------------------------
def test_library_ids_read_every_media(setup, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv(fliks.URL, "http://fliks:4848")
    monkeypatch.setenv(fliks.API_KEY, KEY)
    sent = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {"tmdbId": 1},
                    {"tmdbId": None},
                    {"tmdbId": True},
                    {"x": 1},
                    {"tmdbId": 7},
                ],
                "total": 5,
            }

    def fake_request(method, url, **kwargs):
        sent.update(method=method, url=url, params=kwargs.get("params"))
        return Response()

    monkeypatch.setattr(fliks.niquests, "request", fake_request)
    assert fliks.library_tmdb_ids("movie") == {1, 7}
    assert sent["url"] == "http://fliks:4848/api/media"
    assert sent["params"] == {"type": "movie", "limit": 0}


def test_tmdb_raw_keeps_the_status(monkeypatch):
    monkeypatch.setenv(settings_store.TMDB_KEY, "abc")

    class Response:
        status_code = 404
        headers: ClassVar = {"Retry-After": None}

        def json(self):
            return {"status_message": "not found"}

    seen = {}

    def fake_get(url, params=None, **kwargs):
        seen.update(url=url, params=params)
        return Response()

    monkeypatch.setattr(tmdb.requests, "get", fake_get)
    assert tmdb.raw("/movie/1", {"language": "de-DE"}) == (
        404,
        {"status_message": "not found"},
        None,
    )
    assert seen["url"].endswith("/3/movie/1")
    assert seen["params"] == {"language": "de-DE", "api_key": "abc"}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
URL = "/api/integrations/fliks/plugin/tmdb"


def test_relay_over_http(client, setup):
    response = client.get(f"{URL}?path=/movie/157336&language=de-DE")
    assert response.status_code == 200
    assert response.get_json()["path"] == "/movie/157336"


@pytest.mark.parametrize(("status", "answered"), [(429, 425), (503, 425), (404, 404)])
def test_relay_keeps_the_status_unless_fliks_would_repeat_it(
    client, setup, monkeypatch, status, answered
):
    monkeypatch.setattr(tmdb, "raw", lambda path, params: (status, {"x": 1}, "4"))
    response = client.get(f"{URL}?path=/movie/1")
    assert response.status_code == answered
    assert "Retry-After" not in response.headers


def test_an_unreachable_tmdb_is_never_repeated_by_fliks(client, setup, monkeypatch):
    def down(path, params):
        raise tmdb.TMDBTransientError("TMDB request failed")

    monkeypatch.setattr(tmdb, "raw", down)
    assert client.get(f"{URL}?path=/movie/1").status_code == 425


def test_relay_refuses_other_paths_over_http(client, setup):
    assert client.get(f"{URL}?path=/account").status_code == 400


def test_relay_needs_plugin_mode(client, setup, monkeypatch):
    monkeypatch.setenv(fliks.PLUGIN, "0")
    assert client.get(f"{URL}?path=/movie/1").status_code == 409


VIOLENT_NIGHT = {
    "id": 899112,
    "title": "Violent Night",
    "original_title": "Violent Night",
    "release_date": "2022-11-30",
    "popularity": 40.0,
}
VIOLENT_NIGHTS = {
    "id": 5,
    "title": "Violent Nights",
    "original_title": "Violent Nights",
    "release_date": "2010-01-01",
    "popularity": 1.0,
}


def test_main_title_drops_a_subtitle():
    assert (
        fliks_catalog.main_title("Violent Night - Eine Tödliche Bescherung")
        == "Violent Night"
    )
    assert fliks_catalog.main_title("Mission: Impossible") == "Mission"
    assert fliks_catalog.main_title("Interstellar") == ""
    assert fliks_catalog.main_title("Dark - Staffel 2") == ""


def test_a_site_title_with_a_german_subtitle_is_found(setup, monkeypatch):
    """TMDB lists the film as "Violent Night"; MegaKino adds its German subtitle."""
    queries = []

    def raw(path, params):
        queries.append(params.get("query"))
        query = fliks_catalog.norm(params.get("query"))
        hits = [
            i
            for i in (VIOLENT_NIGHTS, VIOLENT_NIGHT)
            if query and query in fliks_catalog.norm(i["title"])
        ]
        return 200, {"page": 1, "results": hits, "total_results": len(hits)}, None

    monkeypatch.setattr(tmdb, "raw", raw)
    sites(
        monkeypatch,
        {"megakino": [{"title": "Violent Night - Eine Tödliche Bescherung"}]},
    )
    _, body, _ = fliks_catalog.relay(
        "/search/movie", {"query": "Violent Night - Eine Tödliche Bescherung"}
    )
    assert [i["id"] for i in body["results"]] == [899112]
    assert "Violent Night" in queries


def test_the_short_title_needs_a_year_that_agrees(setup, monkeypatch):
    monkeypatch.setattr(
        tmdb,
        "raw",
        lambda path, params: (
            200,
            {"results": [VIOLENT_NIGHT] if params["query"] == "Violent Night" else []},
            None,
        ),
    )
    hit = {"title": "Violent Night - Eine Tödliche Bescherung", "year": 1999}
    assert fliks_catalog.resolve("movie", hit, "de-DE") is None
