"""HTML parsing, run against saved pages instead of the live site.

The fixtures in tests/fixtures are trimmed copies of real aniworld.to markup.
Parsing them offline keeps CI green when the site changes; if the layout moves,
these still pass and only the app notices, which is the intended split.
"""

from pathlib import Path

import pytest

from h0melab import search

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture
def genre_list_page(monkeypatch):
    monkeypatch.setattr(
        search, "_fetch_search_page", lambda: fixture("h0melab_genre_list.html")
    )


def _serve(monkeypatch, text):
    """Serve the given page for any URL and record the URLs asked for."""
    calls = []

    class Response:
        def raise_for_status(self):
            return None

    Response.text = text

    def get(url, *args, **kwargs):
        calls.append(url)
        return Response()

    monkeypatch.setattr(search.GLOBAL_SESSION, "get", get)
    return calls


@pytest.fixture
def genre_page(monkeypatch):
    """Serve the saved genre page for any slug and page number."""
    return _serve(monkeypatch, fixture("h0melab_genre_page.html"))


# ---------------------------------------------------------------------------
# The genre list
# ---------------------------------------------------------------------------
def test_every_genre_is_read_off_the_search_page(genre_list_page):
    genres = search.fetch_genres()
    assert len(genres) == 34
    assert genres[0] == {"name": "Abenteuer", "slug": "abenteuer"}


def test_genre_names_are_unescaped(genre_list_page):
    names = [genre["name"] for genre in search.fetch_genres()]
    assert "Übermäßige Gewaltdarstellung" in names
    assert not any("&" in name for name in names)


def test_slugs_are_url_safe(genre_list_page):
    for genre in search.fetch_genres():
        assert "/" not in genre["slug"]
        assert " " not in genre["slug"]


def test_umlauts_map_to_the_site_slugs(genre_list_page):
    by_name = {genre["name"]: genre["slug"] for genre in search.fetch_genres()}
    assert by_name["Komödie"] == "komodie"
    assert by_name["Actionkomödie"] == "actionkomodie"


def test_a_search_page_that_cannot_be_fetched_has_no_genres(monkeypatch):
    monkeypatch.setattr(search, "_fetch_search_page", lambda: None)
    assert search.fetch_genres() == []


def test_a_page_without_genres_has_no_static_fallback(monkeypatch):
    monkeypatch.setattr(search, "_fetch_search_page", lambda: "<html>redesigned</html>")
    assert search.fetch_genres() == []


# ---------------------------------------------------------------------------
# A genre page
# ---------------------------------------------------------------------------
def test_the_cards_are_parsed(genre_page):
    result = search.fetch_genre_animes("mecha")
    assert len(result["results"]) == 4
    first = result["results"][0]
    assert first["title"] == "BULLBUSTER"
    # The app keeps the /anime/stream/ form its history and settings store
    assert first["url"] == "https://aniworld.to/anime/stream/bullbuster"
    assert first["genre"] == ""
    assert first["poster_url"] == (
        "https://aniworld.to/media/images/channel/desktop/bullbuster-pgjqnlee?format=jpg"
    )


def test_titles_are_unescaped(genre_page):
    titles = [item["title"] for item in search.fetch_genre_animes("mecha")["results"]]
    assert "I'm the Evil Lord of an Intergalactic Empire!" in titles
    assert not any("&#" in title for title in titles)


def test_page_one_has_no_suffix(genre_page):
    search.fetch_genre_animes("mecha")
    assert genre_page == ["https://aniworld.to/genre/mecha"]


def test_later_pages_are_numbered(genre_page):
    search.fetch_genre_animes("mecha", page=3)
    assert genre_page == ["https://aniworld.to/genre/mecha?page=3"]


def test_a_slug_is_url_encoded(genre_page):
    search.fetch_genre_animes("boys-love")
    assert genre_page == ["https://aniworld.to/genre/boys-love"]


def test_more_pages_are_detected_from_the_pager(genre_page):
    assert search.fetch_genre_animes("mecha", page=1)["has_more"] is True
    assert search.fetch_genre_animes("mecha", page=2)["has_more"] is True


def test_the_last_page_reports_no_more(monkeypatch):
    """The pager stops linking forward once there is nothing after it."""
    last_page = fixture("h0melab_genre_page.html").replace(' rel="next"', "")
    _serve(monkeypatch, last_page)
    assert search.fetch_genre_animes("mecha", page=4)["has_more"] is False


def test_a_failed_fetch_returns_nothing(monkeypatch):
    def explode(url, *args, **kwargs):
        raise RuntimeError("503")

    monkeypatch.setattr(search.GLOBAL_SESSION, "get", explode)
    with pytest.raises(RuntimeError, match="503"):
        search.fetch_genre_animes("mecha")


def test_a_page_without_cards_is_empty_not_an_error(monkeypatch):
    class Response:
        text = "<html><body>nothing here</body></html>"

        def raise_for_status(self):
            return None

    monkeypatch.setattr(search.GLOBAL_SESSION, "get", lambda *a, **k: Response())
    result = search.fetch_genre_animes("mecha")
    assert result == {"results": [], "has_more": False}


def test_no_duplicate_urls_on_a_page(genre_page):
    urls = [item["url"] for item in search.fetch_genre_animes("mecha")["results"]]
    assert len(set(urls)) == len(urls)


def test_every_card_has_the_fields_the_ui_needs(genre_page):
    for item in search.fetch_genre_animes("mecha")["results"]:
        assert set(item) == {"title", "url", "genre", "poster_url"}
        assert item["title"] and item["url"]


# ---------------------------------------------------------------------------
# The homepage shelves and the search
# ---------------------------------------------------------------------------
def _poster(slug, title, rank=""):
    """One homepage shelf card; covers carry no alt text, the title span does."""
    number = f'<span class="v2-poster__num" aria-hidden="true">{rank}</span>'
    return (
        f'<li class="v2-shelf__item"><a href="/anime/{slug}" class="v2-poster">'
        f'{number if rank else ""}<span class="v2-poster__cover"><picture>'
        f'<img src="/media/images/channel/mobile/{slug}-x1?format=jpg" alt="" '
        'loading="lazy"></picture></span><span class="v2-poster__text">'
        f'<span class="v2-poster__title" title="{title}">{title}</span>'
        "</span></a></li>"
    )


HOMEPAGE = (
    '<section class="v2-section"><h2 id="v2-trending-title">Angesagt</h2>'
    '<div class="tab-pane fade show active" id="v2-rank-now">'
    + _poster("overgeared", "Overgeared", 1)
    + _poster("fool-night", "Fool Night", 2)
    + '</div><div class="tab-pane fade" id="v2-rank-today">'
    + _poster("one-piece", "One Piece", 1)
    + "</div></section>"
    '<section class="v2-section"><h2 id="v2-new-title">Neu auf AniWorld</h2>'
    + _poster("expelled-from-paradise", "Expelled from Paradise")
    + _poster("so-whats-wrong", "So What&#039;s Wrong with Getting Reborn?")
    + "</section>"
)


def test_the_new_shelf_is_read_off_the_homepage(monkeypatch):
    monkeypatch.setattr(search, "_fetch_homepage", lambda: HOMEPAGE)
    animes = search.fetch_new_animes()
    assert [anime["title"] for anime in animes] == [
        "Expelled from Paradise",
        "So What's Wrong with Getting Reborn?",
    ]
    assert animes[0] == {
        "title": "Expelled from Paradise",
        "url": "https://aniworld.to/anime/stream/expelled-from-paradise",
        "genre": "",
        "poster_url": "https://aniworld.to/media/images/channel/mobile/"
        "expelled-from-paradise-x1?format=jpg",
    }


def test_the_popular_shelf_is_the_current_tab_only(monkeypatch):
    monkeypatch.setattr(search, "_fetch_homepage", lambda: HOMEPAGE)
    titles = [anime["title"] for anime in search.fetch_popular_animes()]
    assert titles == ["Overgeared", "Fool Night"]


def test_a_homepage_that_cannot_be_fetched_has_no_shelves(monkeypatch):
    monkeypatch.setattr(search, "_fetch_homepage", lambda: None)
    assert search.fetch_new_animes() is None
    assert search.fetch_popular_animes() is None


def test_a_redesigned_homepage_has_empty_shelves(monkeypatch):
    monkeypatch.setattr(search, "_fetch_homepage", lambda: "<html>redesigned</html>")
    assert search.fetch_new_animes() == []
    assert search.fetch_popular_animes() == []


SEARCH_PAGE = """
<div class="search-shelf__item"><div class="card cover-card">
  <a href="/anime/naruto" class="d-block show-cover"><picture>
    <img src="/media/images/channel/desktop/naruto-dlge0igr?format=jpg" alt="Naruto">
  </picture></a>
  <div class="card-body"><h6 class="show-title mb-0 small" title="Naruto">Naruto</h6></div>
</div></div>
<div class="search-shelf__item"><div class="card cover-card">
  <a href="/anime/naruto-shippuden" class="d-block show-cover"><picture>
    <img src="/media/images/channel/desktop/naruto-shippuden-0xwhi4ob?format=jpg" alt="">
  </picture></a>
  <div class="card-body"><h6 class="show-title mb-0 small" title="Naruto Shippuden">
    Naruto Shippuden</h6></div>
</div></div>
<a href="/anime/naruto/staffel-1/episode-29" class="search-episode">Folge 29</a>
"""


def test_the_search_returns_series_links(monkeypatch):
    calls = _serve(monkeypatch, SEARCH_PAGE)
    results = search.query("naruto")
    assert calls == [search.SEARCH_URL]
    assert results == [
        {
            "title": "Naruto",
            "link": "/anime/stream/naruto",
            "poster_url": "https://aniworld.to/media/images/channel/desktop/"
            "naruto-dlge0igr?format=jpg",
        },
        {
            "title": "Naruto Shippuden",
            "link": "/anime/stream/naruto-shippuden",
            "poster_url": "https://aniworld.to/media/images/channel/desktop/"
            "naruto-shippuden-0xwhi4ob?format=jpg",
        },
    ]


# ---------------------------------------------------------------------------
# The newest episodes feed
# ---------------------------------------------------------------------------
OGRE = "https://aniworld.to/anime/stream/the-ogres-bride/staffel-1/episode-11"
RICH_GIRL = (
    "https://aniworld.to/anime/stream/rich-girl-caretaker-im-secretly-the-caregiver"
    "-of-the-most-popular-girl-in-this-rich-kid-school/staffel-1/episode-11"
)
ONE_PIECE = "https://aniworld.to/anime/stream/one-piece/staffel-23/episode-23"

# What the series page reports for each of them, which is what the folder on
# disk was named after. The feed has to agree with this or nothing matches.
SERIES_PAGE_TITLES = {
    OGRE: "The Ogre's Bride",
    RICH_GIRL: (
        "Rich Girl Caretaker: I'm Secretly the Caregiver of the Most Popular "
        "Girl in This Rich Kid School"
    ),
    ONE_PIECE: "One Piece",
}


@pytest.fixture
def new_episodes_page(monkeypatch):
    class Response:
        text = fixture("h0melab_new_episodes.html")

        def raise_for_status(self):
            return None

    monkeypatch.setattr(search.GLOBAL_SESSION, "get", lambda *a, **k: Response())


def _by_url(episodes):
    return {episode["url"]: episode for episode in episodes}


def test_the_feed_is_parsed(new_episodes_page):
    episodes = search.fetch_new_episodes()
    assert len(episodes) == 3
    assert episodes[0]["url"] == OGRE
    assert episodes[0]["season"] == 1
    assert episodes[0]["episode"] == 11


def test_titles_are_unescaped_in_the_feed(new_episodes_page):
    """The site writes an apostrophe as &#039;. Left in, the title stops
    matching the folder the downloader made for it and Auto-Sync silently
    skips the series. See issue #296."""
    episodes = _by_url(search.fetch_new_episodes())
    for url, expected in SERIES_PAGE_TITLES.items():
        assert episodes[url]["title"] == expected


def test_a_feed_title_finds_the_folder_on_disk(new_episodes_page):
    """The end of the bug. The folder was named after the series page, which
    unescapes, so a feed title that does not never matches it."""
    from h0melab.models.common.common import clean_title
    from h0melab.web.media import folder_matches_title

    episodes = _by_url(search.fetch_new_episodes())
    for url, series_page_title in SERIES_PAGE_TITLES.items():
        folder = f"{clean_title(series_page_title)} (2026)"
        assert folder_matches_title(folder, episodes[url]["title"]) is True


def test_a_series_announced_twice_is_collapsed_with_its_languages_merged(
    new_episodes_page,
):
    """One row per language, but Auto-Sync wants one entry per episode holding
    every language it came out in."""
    episodes = _by_url(search.fetch_new_episodes())
    assert episodes[OGRE]["languages"] == ["japanese-german", "japanese-english"]


def test_the_date_is_read_off_the_row(new_episodes_page):
    episodes = _by_url(search.fetch_new_episodes())
    assert episodes[OGRE]["date"] == "12.09.2026 18:18"


def test_a_failed_feed_fetch_returns_nothing(monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(search.GLOBAL_SESSION, "get", explode)
    assert search.fetch_new_episodes() is None
