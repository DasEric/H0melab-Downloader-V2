import re
from html import unescape

from ...config import H0MELAB_SEASON_PATTERN, logger
from ..common import run_each
from .episode import AniworldEpisode
from .urls import canonical_url, fetch_html

# One row per episode on a season page
_EPISODE_ROW = re.compile(
    r'<tr\b[^>]*class="[^"]*\bepisode-row\b[^"]*"[^>]*>.*?</tr>', re.DOTALL
)
_ROW_LINK = re.compile(r"(/anime/[^'\"\s]+/staffel-\d+/episode-(\d+))")

# The language chips of a row: dub or sub, and the flag of the language
_LANGUAGE_CHIP = re.compile(
    r'<span class="lang-chip lang-chip--(dub|sub)">.*?#icon-flag-([a-z]+)',
    re.DOTALL,
)
_CHIP_LABELS = {
    ("dub", "german"): "German Dub",
    ("dub", "english"): "English Dub",
    ("sub", "german"): "German Sub",
    ("sub", "english"): "English Sub",
}


def _cell_text(row, css_class):
    match = re.search(
        rf'<(?:strong|span)\b[^>]*class="[^"]*\b{css_class}\b[^"]*"[^>]*>(.*?)</',
        row,
        re.DOTALL,
    )
    return unescape(match.group(1)).strip() if match else ""


class AniworldSeason:
    """
    Represents a single season (or a movie collection) of an AniWorld anime series.

    Parameters:
        url:        Required. The AniWorld URL for this season, e.g.
                    https://aniworld.to/anime/stream/highschool-dxd/staffel-1
                    or
                    https://aniworld.to/anime/stream/highschool-dxd/filme
                    (the site serves the movies as season 0)
        series:     <Parent series object>

    Attributes (Example):
        series:         <AniworldSeries object>
        url:            "https://aniworld.to/anime/stream/highschool-dxd/staffel-1"
        are_movies:     false
        season_number:  1
        episode_count:  12
        episodes:       [<h0melab.models.h0melab_to.episode.AniworldEpisode object at 0x10b2023c0>, [...]]
        _html:          "<!doctype html>[...]"

    Methods:
        download()
        watch()
        syncplay()
    """

    def __init__(self, url, series=None):
        if not self.is_valid_aniworld_season_url(url):
            raise ValueError(f"Invalid AniWorld season URL: {url}")

        self.url = canonical_url(url) or url

        self._series = series

        self.__are_movies = None
        self.__season_number = None
        self.__episode_count = None
        self.__episodes = None
        self.__episode_languages = None

        self.__html = None

    @staticmethod
    def is_valid_aniworld_season_url(url):
        """
        Checks if the URL is a valid AniWorld season URL.
        """

        # https://aniworld.to/anime/stream/highschool-dxd/staffel-1
        # or
        # https://aniworld.to/anime/stream/highschool-dxd/filme

        url = url.strip()

        return bool(H0MELAB_SEASON_PATTERN.match(url))

    @property
    def series(self):
        if self._series is None:
            # Extract series URL from season URL by removing /staffel-X or /filme part
            if self.are_movies:
                series_url = self.url.split("/filme")[0]
            else:
                series_url = self.url.split("/staffel-")[0]
            from .series import AniworldSeries

            self._series = AniworldSeries(series_url)
        return self._series

    @property
    def _html(self):
        if self.__html is None:
            logger.debug(f"fetching ({self.url})...")
            self.__html = fetch_html(self.url)
        return self.__html

    @property
    def are_movies(self):
        if self.__are_movies is None:
            self.__are_movies = self.__check_if_are_movies()
        return self.__are_movies

    @property
    def season_number(self):
        if self.__season_number is None:
            self.__season_number = self.__extract_season_number()
        return self.__season_number

    @property
    def episodes(self):
        if self.__episodes is None:
            self.__episodes = self.__extract_episodes()
        return self.__episodes

    @property
    def episode_count(self):
        if self.__episode_count is None:
            # If episodes are already extracted, use that count
            if self.__episodes is not None:
                self.__episode_count = len(self.__episodes)
            else:
                self.__episode_count = len(self.__rows())
        return self.__episode_count

    @property
    def episode_languages(self):
        """Language badges keyed by episode number, parsed from this page."""
        if self.__episode_languages is None:
            self.__episode_languages = self.__extract_episode_languages()
        return self.__episode_languages

    # -----------------------------
    # Extraction helpers
    # -----------------------------

    def __check_if_are_movies(self):
        """
        Check whether the current URL represents the movie collection page
        of a series on AniWorld.

        A movie collection URL follows this pattern:
            https://aniworld.to/anime/stream/<series>/filme

        Returns:
            bool: True if the URL matches the movie collection pattern,
                otherwise False.
        """
        return (
            re.fullmatch(r"https://aniworld\.to/anime/stream/[^/]+/filme", self.url)
            is not None
        )

    def __extract_season_number(self):
        """
        Extract the season number from the URL.

        Behavior:
        - The movie collection is season 0.
        - If the URL contains a season indicator of the form "staffel-<number>",
        return that number.
        - If no season number can be determined, raise a ValueError.

        Returns:
            int: The extracted season number, or 0 for the movies.

        Raises:
            ValueError: If the URL does not contain a valid season number and the
                        series is not movie-only.
        """
        if self.are_movies:
            return 0

        match = re.search(r"staffel-(\d+)", self.url)
        if match:
            return int(match.group(1))

        raise ValueError(f"Could not extract season number from URL: {self.url}")

    def __rows(self):
        """
        <tr class="episode-row " onclick="window.location='/anime/naruto/staffel-1/episode-1'" >
            <th scope="row" class="text-center fw-semibold episode-number-cell">1</th>
            <td class="fw-medium episode-title-cell">
                <strong class="d-block episode-title-ger" title="Wer ist Naruto?">Wer ist Naruto?</strong>
                <span class="text-white-50 episode-title-eng" title="Enter: Naruto Uzumaki!"> Enter: Naruto Uzumaki! </span>
            </td>
            [...]
            <td class="text-end episode-language-cell"> <span class="lang-chips"> [...] </span> </td>
        </tr>
        """
        return _EPISODE_ROW.findall(self._html)

    def __extract_episodes(self):
        logger.debug("extracting episodes...")

        episodes = []
        seen = set()
        for row in self.__rows():
            link = _ROW_LINK.search(row)
            if not link:
                continue
            url = canonical_url(link.group(1))
            if url is None or url in seen:
                continue
            seen.add(url)

            title_de = _cell_text(row, "episode-title-ger")
            title_en = _cell_text(row, "episode-title-eng")
            # Movies often only carry the English title
            episodes.append(
                AniworldEpisode(
                    series=self.series,
                    season=self,
                    url=url,
                    episode_number=int(link.group(2)),
                    title_de=title_de or title_en or None,
                    title_en=title_en or None,
                )
            )

        return episodes

    def __extract_episode_languages(self):
        """Read the language chips from each episode row without extra requests."""
        languages = {}
        for row in self.__rows():
            link = _ROW_LINK.search(row)
            if not link:
                continue
            labels = tuple(
                _CHIP_LABELS[chip]
                for chip in _LANGUAGE_CHIP.findall(row)
                if chip in _CHIP_LABELS
            )
            if labels:
                languages[int(link.group(2))] = labels
        return languages

    def download(self):
        # One failed episode must not abandon the rest of the batch.
        run_each(self.episodes, "download")

    def watch(self):
        # One failed episode must not abandon the rest of the batch.
        run_each(self.episodes, "watch")

    def syncplay(self):
        # One failed episode must not abandon the rest of the batch.
        run_each(self.episodes, "syncplay")
