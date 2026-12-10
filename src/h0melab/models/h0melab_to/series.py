import re
from html import unescape

from ...config import H0MELAB_SERIES_PATTERN, logger
from ..common import clean_title
from .season import AniworldSeason
from .urls import BASE_URL, canonical_url, fetch_html


def _text(fragment):
    return unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


class AniworldSeries:
    """
    Represents an anime series on AniWorld.

    Parameters:
        url:    Required. Must be a valid AniWorld series URL,
                e.g. https://aniworld.to/anime/stream/highschool-dxd
                (https://aniworld.to/anime/highschool-dxd is accepted too)

    Attributes (Example):
        url:            "https://aniworld.to/anime/stream/highschool-dxd"
        title:          "Highschool DxD"
        title_cleaned:  "Highschool DxD"
        description:    "Oberschüler Issei Hyodo findet einfach keine Freundin [...]"
        genres:         ["Actionkomödie", "Action", "Ecchi", "Harem", "Komödie", "Romanze"]
        release_year:   "2012-2018"
        poster_url:     "https://aniworld.to/media/images/channel/desktop/highschool-dxd-a1b2c3d4?format=jpg"
        directors:      ["Tetsuya Yanagisawa"]
        actors:         ["Yūki Kaji", "Ayana Taketatsu", "Shizuka Itō", ...]
        producer:       "TNK"
        country:        "Japan"
        age_rating:     "16"
        rating:         "94%"
        imdb:           "tt1596341"
        mal_id:         [8074]
        has_movies:     true
        seasons:        [<h0melab.models.h0melab_to.season.AniworldSeason object at 0x10afe5fd0>, [...]]
        season_count:   4
        _html:          "<!doctype html>[...]"

    Methods:
        download()
        watch()
        syncplay()
    """

    def __init__(self, url: str):
        if not self.is_valid_aniworld_series_url(url):
            raise ValueError(f"Invalid AniWorld series URL: {url}")

        self.url = canonical_url(url) or url

        # Extracted from self.html
        self.__title = None
        self.__title_cleaned = None
        self.__description = None
        self.__genres = None
        self.__release_year = None
        self.__poster_url = None
        self.__directors = None
        self.__actors = None
        self.__producer = None
        self.__country = None
        self.__age_rating = None
        self.__rating = None
        self.__imdb = None

        self.__mal_id = None

        self.__has_movies = None

        self.__seasons = None
        self.__season_count = None

        self.__html = None

        logger.debug(f"Initialized {self.url}")

    # -----------------------------
    # STATIC METHODS
    # -----------------------------

    @staticmethod
    def is_valid_aniworld_series_url(url):
        """Checks if the URL is a valid AniWorld series URL."""

        return bool(H0MELAB_SERIES_PATTERN.match(url))

    # -----------------------------
    # PUBLIC PROPERTIES (lazy load)
    # -----------------------------

    @property
    def _html(self):
        if self.__html is None:
            logger.debug(f"fetching ({self.url})...")
            self.__html = fetch_html(self.url)
        return self.__html

    @property
    def title(self):
        if self.__title is None:
            self.__title = self.__extract_title()
        return self.__title

    @property
    def title_cleaned(self):
        if self.__title_cleaned is None:
            self.__title_cleaned = clean_title(self.title)
        return self.__title_cleaned

    @property
    def description(self):
        if self.__description is None:
            self.__description = self.__extract_description()
        return self.__description

    @property
    def genres(self):
        if self.__genres is None:
            self.__genres = self.__extract_genres()
        return self.__genres

    @property
    def release_year(self):
        if self.__release_year is None:
            self.__release_year = self.__extract_release_year()
        return self.__release_year

    @property
    def poster_url(self):
        if self.__poster_url is None:
            self.__poster_url = self.__extract_poster_url()
        return self.__poster_url

    @property
    def directors(self):
        if self.__directors is None:
            self.__directors = self.__people("Regisseur")
        return self.__directors

    @property
    def actors(self):
        if self.__actors is None:
            self.__actors = self.__people("Besetzung")
        return self.__actors

    @property
    def producer(self):
        if self.__producer is None:
            self.__producer = ", ".join(self.__people("Produzent")) or None
        return self.__producer

    @property
    def country(self):
        if self.__country is None:
            self.__country = next(iter(self.__people("Land")), None)
        return self.__country

    @property
    def age_rating(self):
        if self.__age_rating is None:
            self.__age_rating = self.__extract_age_rating()
        return self.__age_rating

    @property
    def rating(self):
        if self.__rating is None:
            self.__rating = self.__extract_rating()
        return self.__rating

    @property
    def imdb(self):
        if self.__imdb is None:
            self.__imdb = self.__extract_imdb()
        return self.__imdb

    @property
    def mal_id(self):
        if self.__mal_id is None:
            self.__mal_id = self.__extract_mal_id()
        return self.__mal_id

    @property
    def has_movies(self):
        if self.__has_movies is None:
            self.__has_movies = self.__extract_movies()
        return self.__has_movies

    @property
    def seasons(self):
        if self.__seasons is None:
            self.__seasons = self.__extract_seasons()
        return self.__seasons

    @property
    def season_count(self):
        if self.__season_count is None:
            self.__season_count = self.__extract_season_count()
        return self.__season_count

    # -----------------------------
    # PRIVATE EXTRACTION FUNCTIONS
    # -----------------------------

    def __hero(self):
        """The header block holding title, poster, year, genres and details."""
        html = self._html
        start = html.find('class="series-hero')
        if start == -1:
            return ""
        end = html.find('id="season-nav"', start)
        return html[start : end if end != -1 else None]

    def __extract_mal_id(self):
        from ...aniskip import get_all_seasons_by_query

        return get_all_seasons_by_query(self.title)

    def __extract_title(self):
        """<h1 class="series-hero__title fw-bold"> Naruto </h1>"""
        match = re.search(
            r'<h1[^>]*class="[^"]*series-hero__title[^"]*"[^>]*>(.*?)</h1>',
            self._html,
            re.DOTALL,
        )
        return _text(match.group(1)) or None if match else None

    def __extract_description(self):
        """<span data-desc-body>Ein riesiges neunschwänziges Fuchsmonster [...]</span>"""
        match = re.search(r"<span data-desc-body>(.*?)</span>", self._html, re.DOTALL)
        return _text(match.group(1)) or None if match else None

    def __extract_genres(self):
        """
        <div class="series-hero__genres" data-genre-list>
            <a href="/genre/fighting-shounen" class="series-genre-tag " >Fighting-Shounen</a>
            <a href="/genre/drama" class="series-genre-tag " hidden data-genre-extra >Drama</a>
        """
        return [
            _text(name)
            for name in re.findall(
                r'<a\b[^>]*class="series-genre-tag[^"]*"[^>]*>(.*?)</a>',
                self.__hero(),
                re.DOTALL,
            )
        ]

    def __extract_release_year(self):
        """
        <p class="series-hero__meta"> <a href="/jahr/2002">2002</a> – <a href="/jahr/2007">2007</a>
        """
        years = re.findall(r'href="(?:https?://[^"/]+)?/jahr/(\d{4})"', self.__hero())
        if not years:
            return None
        if len(years) == 1 or years[0] == years[1]:
            return years[0]
        return f"{years[0]}-{years[1]}"

    def __extract_poster_url(self):
        """<img data-src="/media/images/channel/desktop/naruto-dlge0igr?format=jpg" [...]>"""
        match = re.search(
            r'(?:data-)?src="((?:https?://[^"/]+)?/media/images/channel/[^"]+)"',
            self.__hero(),
        )
        if not match:
            return None
        url = unescape(match.group(1))
        return url if url.startswith("http") else BASE_URL + url

    def __people(self, label):
        """
        <li class="series-group">
            <strong class="me-1">Regisseur:</strong>
            <a href="/regisseur/hayato-date" class="link-light">Hayato Date</a>
        </li>
        """
        match = re.search(
            rf'<li class="series-group">\s*<strong[^>]*>{label}:</strong>(.*?)</li>',
            self._html,
            re.DOTALL,
        )
        if not match:
            return []
        return [
            _text(name) for name in re.findall(r"<a\b[^>]*>(.*?)</a>", match.group(1))
        ]

    def __extract_age_rating(self):
        """<span aria-hidden="true">·</span> FSK 12 <span aria-hidden="true">·</span>"""
        match = re.search(r"FSK (\d{1,2})", self.__hero())
        return match.group(1) if match else None

    def __extract_rating(self):
        """<span class="series-hero__likes" title="94 % von 3.824 Bewertungen mögen die Serie">"""
        match = re.search(r'series-hero__likes[^>]*title="(\d+)\s*%', self.__hero())
        return f"{match.group(1)}%" if match else None

    def __extract_imdb(self):
        """<a href="https://www.imdb.com/title/tt0409591/" target="_blank">IMDb</a>"""
        match = re.search(r"imdb\.com/title/(tt\d+)", self.__hero())
        return match.group(1) if match else None

    def __season_numbers(self):
        """
        <a href="/anime/naruto/staffel-0" class="alphabet-link nav-link " data-season-pill="0" > Filme </a>
        <a href="/anime/naruto/staffel-1" class="alphabet-link nav-link " data-season-pill="1" > 1 </a>
        """
        return sorted(
            {int(n) for n in re.findall(r'data-season-pill="(\d+)"', self._html)}
        )

    def __extract_movies(self):
        """The movies, OVAs and specials sit in season 0, labelled "Filme"."""
        has_movies = 0 in self.__season_numbers()
        logger.debug(f"Has movies: {has_movies}")
        return has_movies

    def __extract_seasons(self):
        """
        Extracts:
          - Staffel-X seasons
          - Optional movie container (season 0, the app's /filme), sorted last
        """
        logger.debug("extracting seasons...")

        seasons = [
            AniworldSeason(f"{self.url}/staffel-{number}", series=self)
            for number in self.__season_numbers()
            if number
        ]
        logger.debug(f"Found {len(seasons)} seasons")

        if self.has_movies:
            seasons.append(AniworldSeason(f"{self.url}/filme", series=self))

        return seasons

    def __extract_season_count(self):
        if self.has_movies:
            return len(self.seasons) - 1

        return len(self.seasons)

    # -----------------------------
    # PUBLIC METHODS
    # -----------------------------

    def download(self):
        # One failed episode must not abandon the rest of the batch.
        for season in self.seasons:
            season.download()

    def watch(self):
        # One failed episode must not abandon the rest of the batch.
        for season in self.seasons:
            season.watch()

    def syncplay(self):
        # One failed episode must not abandon the rest of the batch.
        for season in self.seasons:
            season.syncplay()
