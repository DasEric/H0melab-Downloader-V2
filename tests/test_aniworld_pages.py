"""AniWorld's redesigned pages, parsed offline from trimmed copies of the markup.

The site dropped "/stream" from its series links and moved the movies from
/filme/film-N to season 0. The app keeps the old URLs as the identity of a
title, so these also pin the mapping between the two forms.
"""

from types import SimpleNamespace

import pytest
from niquests import HTTPError

from h0melab.config import GLOBAL_SESSION, Audio, Subtitles
from h0melab.models.common import common
from h0melab.models.h0melab_to import AniworldEpisode, AniworldSeason, AniworldSeries
from h0melab.models.h0melab_to.urls import canonical_url, fetch_html, page_url

SERIES = "https://aniworld.to/anime/stream/naruto"


@pytest.mark.parametrize(
    "app_url,site_url",
    [
        (SERIES, "https://aniworld.to/anime/naruto"),
        (f"{SERIES}/staffel-2", "https://aniworld.to/anime/naruto/staffel-2"),
        (
            f"{SERIES}/staffel-2/episode-7",
            "https://aniworld.to/anime/naruto/staffel-2/episode-7",
        ),
        (f"{SERIES}/filme", "https://aniworld.to/anime/naruto/staffel-0"),
        (
            f"{SERIES}/filme/film-3",
            "https://aniworld.to/anime/naruto/staffel-0/episode-3",
        ),
    ],
)
def test_app_and_site_urls_map_both_ways(app_url, site_url):
    assert page_url(app_url) == site_url
    assert canonical_url(site_url) == app_url
    assert canonical_url(app_url) == app_url


def test_relative_links_map_to_app_urls():
    assert canonical_url("/anime/naruto/staffel-1/episode-1") == (
        f"{SERIES}/staffel-1/episode-1"
    )
    assert canonical_url("/genre/action") is None


def test_models_accept_the_new_links_and_keep_the_app_url():
    assert AniworldSeries("https://aniworld.to/anime/naruto").url == SERIES
    assert (
        AniworldSeason("https://aniworld.to/anime/naruto/staffel-0").url
        == f"{SERIES}/filme"
    )
    episode = AniworldEpisode("https://aniworld.to/anime/naruto/staffel-0/episode-2")
    assert episode.url == f"{SERIES}/filme/film-2"
    assert episode.is_movie is True


SERIES_PAGE = """
<div class="series-hero mb-3 mb-lg-0">
  <div class="series-hero__poster"><picture>
    <img data-src="/media/images/channel/desktop/naruto-dlge0igr?format=jpg"
         src="data:image/gif;base64,R0lGODlhAQABAIAAAP" alt="Naruto" class="img-fluid w-100">
  </picture></div>
  <div class="series-hero__head text-light">
    <h1 class="series-hero__title fw-bold"> Naruto &amp; Friends </h1>
    <p class="series-hero__meta"> <a href="/jahr/2002">2002</a> – <a href="/jahr/2007">2007</a>
      <span aria-hidden="true">·</span> FSK 12 <span aria-hidden="true">·</span>
      <a href="https://www.imdb.com/title/tt0409591/" target="_blank">IMDb</a>
      <span class="series-hero__likes text-nowrap"
            title="94 % von 3.824 Bewertungen mögen die Serie"></span></p>
    <div class="series-hero__genres" data-genre-list>
      <a href="/genre/action" class="series-genre-tag series-genre-tag--wide" >Action</a>
      <a href="/genre/komodie" class="series-genre-tag " hidden data-genre-extra >Komödie</a>
    </div>
  </div>
  <div class="series-details" data-desc>
    <p class="series-desc" data-desc-text>
      <span data-desc-body>Ein riesiges Fuchsmonster greift das Dorf an.</span></p>
    <ul class="list-unstyled d-flex flex-wrap">
      <li class="series-group"> <strong class="me-1">Regisseur:</strong>
        <a href="/regisseur/hayato-date" class="link-light">Hayato Date</a> </li>
      <li class="series-group"> <strong class="me-1">Produzent:</strong>
        <a href="/produzent/pierrot" class="link-light">Pierrot</a>,
        <a href="/produzent/sound-box" class="link-light">Sound Box</a> </li>
      <li class="series-group"> <strong class="me-1">Besetzung:</strong>
        <a href="/schauspieler/junko-takeuchi" class="link-light">Junko Takeuchi</a> </li>
      <li class="series-group"> <strong class="me-1">Land:</strong>
        <a href="/land/japan" class="link-light">Japan</a> </li>
    </ul>
  </div>
</div>
<nav class="mb-2" id="season-nav"><ul class="nav list-items-nav">
  <li><a href="/anime/naruto/staffel-0" class="alphabet-link nav-link " data-season-pill="0" > Filme </a></li>
  <li><a href="/anime/naruto/staffel-1" class="alphabet-link nav-link is-current " data-season-pill="1" > 1 </a></li>
  <li><a href="/anime/naruto/staffel-2" class="alphabet-link nav-link " data-season-pill="2" > 2 </a></li>
</ul></nav>
"""


def test_series_details_are_read_off_the_hero():
    series = AniworldSeries(SERIES)
    series._AniworldSeries__html = SERIES_PAGE
    assert series.title == "Naruto & Friends"
    assert series.description == "Ein riesiges Fuchsmonster greift das Dorf an."
    assert series.genres == ["Action", "Komödie"]
    assert series.release_year == "2002-2007"
    assert series.poster_url == (
        "https://aniworld.to/media/images/channel/desktop/naruto-dlge0igr?format=jpg"
    )
    assert series.directors == ["Hayato Date"]
    assert series.producer == "Pierrot, Sound Box"
    assert series.actors == ["Junko Takeuchi"]
    assert series.country == "Japan"
    assert series.age_rating == "12"
    assert series.rating == "94%"
    assert series.imdb == "tt0409591"


def test_season_zero_is_the_movie_collection_listed_last():
    series = AniworldSeries(SERIES)
    series._AniworldSeries__html = SERIES_PAGE
    assert series.has_movies is True
    assert [season.url for season in series.seasons] == [
        f"{SERIES}/staffel-1",
        f"{SERIES}/staffel-2",
        f"{SERIES}/filme",
    ]
    assert series.seasons[-1].are_movies is True
    assert series.season_count == 2


SEASON_PAGE = """
<table class="table episode-table"><tbody>
<tr class="episode-row " onclick="window.location='/anime/naruto/staffel-1/episode-1'" >
  <th scope="row" class="text-center fw-semibold episode-number-cell">1</th>
  <td class="fw-medium episode-title-cell">
    <strong class="d-block episode-title-ger" title="Wer ist Naruto?">Wer ist Naruto?</strong>
    <span class="text-white-50 episode-title-eng" title="Enter: Naruto Uzumaki!"> Enter: Naruto Uzumaki! </span>
  </td>
</tr>
<tr class="episode-row " onclick="window.location='/anime/naruto/staffel-1/episode-2'" >
  <th scope="row" class="text-center fw-semibold episode-number-cell">2</th>
  <td class="fw-medium episode-title-cell">
    <strong class="d-block episode-title-ger" title=""></strong>
    <span class="text-white-50 episode-title-eng" title="It&#039;s Kakashi"> It&#039;s Kakashi </span>
  </td>
</tr>
</tbody></table>
"""


def test_season_rows_become_episodes():
    season = AniworldSeason(f"{SERIES}/staffel-1", series=AniworldSeries(SERIES))
    season._AniworldSeason__html = SEASON_PAGE
    assert season.episode_count == 2
    first, second = season.episodes
    assert first.url == f"{SERIES}/staffel-1/episode-1"
    assert first.episode_number == 1
    assert (first.title_de, first.title_en) == (
        "Wer ist Naruto?",
        "Enter: Naruto Uzumaki!",
    )
    # Without a German title the English one stands in, unescaped
    assert (second.title_de, second.title_en) == ("It's Kakashi", "It's Kakashi")


def test_movie_rows_keep_the_film_urls():
    season = AniworldSeason(f"{SERIES}/filme", series=AniworldSeries(SERIES))
    season._AniworldSeason__html = SEASON_PAGE.replace("staffel-1", "staffel-0")
    assert [episode.url for episode in season.episodes] == [
        f"{SERIES}/filme/film-1",
        f"{SERIES}/filme/film-2",
    ]


EPISODE_PAGE = """
<h1 class="episode-title">
  <span class="episode-title__context"> Naruto · Staffel 1 · Episode 1 </span>
  <span class="episode-title__main"> Wer ist Naruto? </span>
</h1>
<span class="episode-title__alt">Enter: Naruto Uzumaki! [Episode 001]</span>
<ul class="dropdown-menu hb-menu">
  <li class="hb-host-li" data-track-key="de" data-hb-link-id="1">
    <button type="button" class="link-box dropdown-item hb-item hb-host-item"
      data-link-id="1" data-play-url="/r?t=voe-de&amp;x=1" data-auto-embed="1"
      data-provider-name="VOE" data-language-label="Deutsch · Synchron"
      data-track-key="de" data-language-id="1"></button></li>
  <li class="hb-host-li" data-track-key="ja+de" data-hb-link-id="2">
    <button type="button" class="link-box dropdown-item hb-item hb-host-item"
      data-link-id="2" data-play-url="/r?t=filemoon-desub" data-auto-embed="1"
      data-provider-name="Filemoon" data-language-label="Deutsch · Untertitel"
      data-track-key="ja+de" data-language-id="3"></button></li>
  <li class="hb-host-li" data-track-key="ja+en" data-hb-link-id="3">
    <button type="button" class="link-box dropdown-item hb-item hb-host-item"
      data-link-id="3" data-play-url="/r?t=voe-ensub" data-auto-embed="1"
      data-provider-name="VOE" data-language-label="Englisch · Untertitel"
      data-track-key="ja+en" data-language-id="2"></button></li>
</ul>
"""


def test_episode_titles_and_hosters_are_read_off_the_page():
    episode = AniworldEpisode(f"{SERIES}/staffel-1/episode-1")
    episode._AniworldEpisode__html = EPISODE_PAGE
    assert episode.title_de == "Wer ist Naruto?"
    assert episode.title_en == "Enter: Naruto Uzumaki! [Episode 001]"
    assert episode.provider_data._data == {
        (Audio.GERMAN, Subtitles.NONE): {"VOE": "https://aniworld.to/r?t=voe-de&x=1"},
        (Audio.JAPANESE, Subtitles.GERMAN): {
            "Filemoon": "https://aniworld.to/r?t=filemoon-desub"
        },
        (Audio.JAPANESE, Subtitles.ENGLISH): {
            "VOE": "https://aniworld.to/r?t=voe-ensub"
        },
    }
    assert episode.provider_link("German Dub", "VOE") == (
        "https://aniworld.to/r?t=voe-de&x=1"
    )


# What AniWorld's hoster links answer while DDoS-Guard checks the visitor.
BROWSER_CHECK_PAGE = """<!doctype html><html><head><title>DDoS-Guard</title>
<script defer="defer" src="/.well-known/ddos-guard/js-challenge/index.js"></script>
</head><body data-ddg-origin="true"></body></html>"""


@pytest.fixture
def refused(monkeypatch):
    """Let every AniWorld request answer 403 with the given page."""

    def setup(html):
        calls = []

        def refuse():
            raise HTTPError("403 Client Error: Forbidden")

        def get(url, **kwargs):
            calls.append(url)
            return SimpleNamespace(url=url, text=html, raise_for_status=refuse)

        monkeypatch.setattr(GLOBAL_SESSION, "get", get)
        return calls

    return setup


def _episode_with_hosters():
    episode = AniworldEpisode(
        f"{SERIES}/staffel-1/episode-1",
        selected_language="German Dub",
        selected_provider="VOE",
    )
    episode._AniworldEpisode__html = EPISODE_PAGE
    return episode


def test_the_browser_check_is_named_when_the_browser_cannot_resolve_it(
    refused, monkeypatch
):
    refused(BROWSER_CHECK_PAGE)
    # The browser can't follow the /r redirect (e.g. timed out): keep it None.
    monkeypatch.setattr(
        "h0melab.playwright.captcha.resolve_aniworld_redirect", lambda url: None
    )
    with pytest.raises(common.BrowserCheckError, match="aniworld.to") as caught:
        _ = _episode_with_hosters().provider_url
    assert caught.value.site == "aniworld.to"
    assert "/r?t=" not in str(caught.value)

    with pytest.raises(common.BrowserCheckError):
        fetch_html(SERIES)


def test_the_r_redirect_is_resolved_in_a_browser(refused, monkeypatch):
    """The /r redirect is DDoS-Guard-gated, so it is followed in a real browser
    and the provider URL it lands on becomes the provider_url."""
    refused(BROWSER_CHECK_PAGE)
    provider = "https://michelewrongrise.com/e/yz4e7onadtqb"
    seen = []

    def fake_resolve(url):
        seen.append(url)
        return provider

    monkeypatch.setattr(
        "h0melab.playwright.captcha.resolve_aniworld_redirect", fake_resolve
    )

    assert _episode_with_hosters().provider_url == provider
    # It was handed the /r redirect for the selected provider to follow.
    assert seen == ["https://aniworld.to/r?t=voe-de&x=1"]


def test_any_other_403_stays_an_http_error(refused):
    refused("<h1>Forbidden</h1>")
    with pytest.raises(HTTPError):
        _ = _episode_with_hosters().provider_url


def test_the_browser_check_ends_the_download_after_one_request(
    refused, monkeypatch, tmp_path
):
    calls = refused(BROWSER_CHECK_PAGE)
    monkeypatch.setattr(
        "h0melab.playwright.captcha.resolve_aniworld_redirect", lambda url: None
    )
    episode = _episode_with_hosters()
    episode._series = SimpleNamespace(
        title_cleaned="Naruto", release_year="2002", imdb="tt0409591"
    )
    episode._season = SimpleNamespace(season_number=1)
    episode.selected_path = str(tmp_path)
    monkeypatch.setattr(common.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        common, "_get_provider_attempt_order", lambda _: ("VOE", "Filemoon")
    )
    with pytest.raises(common.BrowserCheckError):
        episode.download()
    assert calls == ["https://aniworld.to/r?t=voe-de&x=1"]


def test_failure_messages_leave_out_the_signed_part_of_a_link():
    link = "https://aniworld.to/r?t=eyJpdiI6Ijk3%3D%3D"
    message = common._build_provider_failure_message(
        "Download", {"VOE": f"403 for url: {link}", "Vidmoly": f"403 for url: {link}"}
    )
    assert message == (
        "Download failed for all providers. VOE: 403 for url: https://aniworld.to/r; "
        "Vidmoly: 403 for url: https://aniworld.to/r"
    )
