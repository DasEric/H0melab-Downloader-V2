import os
import re
from collections import defaultdict
from html import unescape
from pathlib import Path

from ...config import (
    H0MELAB_EPISODE_PATTERN,
    LANG_KEY_MAP,
    LANG_LABELS,
    NAMING_TEMPLATE,
    build_provider_attempt_order,
    logger,
)
from ...extractors import provider_functions
from ..common import ProviderData, check_downloaded, existing_title_folder
from ..common.common import BrowserCheckError
from ..common.common import (
    download as episode_download,
)
from ..common.common import (
    syncplay as episode_syncplay,
)
from ..common.common import (
    watch as episode_watch,
)
from .urls import absolute_url, canonical_url, fetch_html, get

# One hoster link of the episode page, e.g.
# <button type="button" class="link-box dropdown-item hb-item hb-host-item"
#     data-link-id="2626179" data-play-url="/r?t=eyJpdiI6..." data-auto-embed="1"
#     data-provider-name="VOE" data-language-label="Deutsch · Synchron"
#     data-track-key="de" data-language-id="1">
_HOSTER_LINK = re.compile(r"<button\b[^>]*\bdata-play-url=[^>]*>", re.DOTALL)
_ATTRIBUTE = re.compile(r'(data-[\w-]+)="([^"]*)"')


class AniworldEpisode:
    """
    Represents a single episode (or movie entry) of an AniWorld anime series.

    Parameters:
        url:                Required. The AniWorld URL for this episode, e.g.,
                            https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1
        series:             The parent series object.
        season:             The parent season object this episode belongs to.
        episode_number:     Optional. The episode index within the season; generated when creating a season object.
        title_de:           Optional. The German episode title; generated when creating a season object.
        title_en:           Optional. The English episode title; generated when creating a season object.
        selected_path:      Optional. The chosen path; provided in cases such as using a menu.
        selected_language:  Optional. The chosen language; provided in cases such as using a menu.
        selected_provider:  Optional. The chosen provider; provided in cases such as using a menu.

    Attributes (Example):
        url:                    "https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1"
        series:                 <AniworldSeries object>
        season:                 <AniworldSeason object>

        title_de:               "Ich habe endlich eine Freundin!"
        title_en:               "I Got a Girlfriend!"
        episode_number:         1
        provider_data:          ProviderData({(<Audio.GERMAN: 'German'>, <Subtitles.NONE: 'None'>): {'VOE': 'https://aniworld.to/r?t=eyJpdiI6...', 'Filemoon': 'https://aniworld.to/r?t=eyJpdiI6...'}, (<Audio.JAPANESE: 'Japanese'>, <Subtitles.GERMAN: 'German'>): {'VOE': 'https://aniworld.to/r?t=eyJpdiI6...'}})

        selected_path:          "/Users/phoenixthrush/Downloads"
        selected_language:      "German Dub"
        selected_provider:      "VOE"

        redirect_url:           "https://aniworld.to/r?t=eyJpdiI6..."
        provider_url:           "https://voe.sx/e/brrfb6svahr0"
        stream_url:             "https://cdn-9hkqbevdlsunmsrc.edgeon-bandwidth.com/engine/hls2-c/01/11265/brrfb6svahr0_,n,l,.urlset/master.m3u8?t=7H-ROabLHNhRW7YUk7ukuV3gtpx-WPTn0Lhl9ZYwqkk&s=1768754148&e=14400&f=56328906&node=j9A3uKlh9EJIvaW3p3v65VuzDBUEiinc24sqRscdXcg=&i=185.213&sp=2500&asn=39351&q=n,l&rq=F2b2aGFqiQE6hVBHR3zxjsqBxOeHRuB3Setre8LO"

        self._base_folder:      /Users/phoenixthrush/Downloads/Highschool DxD (2012-2018) [imdbid-tt2230051]
        self._folder_path:      /Users/phoenixthrush/Downloads/Highschool DxD (2012-2018) [imdbid-tt2230051]/Season 01
        self._file_name:        Highschool DxD S01E01
        self._file_extension:   mkv
        self._episode_path:     /Users/phoenixthrush/Downloads/Highschool DxD (2012-2018) [imdbid-tt2230051]/Season 01/Highschool DxD S01E01.mkv

        is_movie                false
        is_downloaded           {'exists': False, 'video_langs': set(), 'audio_langs': set()}

        skip_times:             {'found': True, 'results': [{'interval': {'start_time': 123.014, 'end_time': 213.014}, 'skip_type': 'op', 'skip_id': '1fd0d19a-4332-479e-9e3d-03e9b293db6a', 'episode_length': 1422.0416}, {'interval': {'start_time': 1187.09, 'end_time': 1277.09}, 'skip_type': 'ed', 'skip_id': '17a28c6e-5104-4142-9334-b57dbd024425', 'episode_length': 1422.0416}]}

        _html:                  "<!doctype html>[...]"

    Methods:
        download()
        watch()
        syncplay()

        provider_link(language=None, provider=None)  # <Audio.GERMAN: 'German'>, <Subtitles.NONE: 'None'>)
    """

    def __init__(
        self,
        url=None,
        series=None,
        season=None,
        episode_number=None,
        title_de=None,
        title_en=None,
        selected_path=None,
        selected_language=None,
        selected_provider=None,
    ):
        if not self.is_valid_aniworld_episode_url(url):
            raise ValueError(f"Invalid AniWorld episode URL: {url}")

        self.url = canonical_url(url) or url
        self._series = series
        self._season = season

        self.__title_de = title_de
        self.__title_en = title_en
        self.__episode_number = episode_number

        self.__selected_path_param = selected_path
        self.__selected_language_param = selected_language
        self.__selected_provider_param = selected_provider

        self.__provider_data = None

        self.__selected_path = None
        self.__selected_language = None
        self.__selected_provider = None

        self.__redirect_url = None
        self.__provider_url = None

        # https://jellyfin.org/docs/general/server/media/shows/#organization
        self.__base_folder = None
        self.__folder_path = None
        self.__file_name = None
        self.__file_extension = None
        self.__episode_path = None

        self.__is_movie = None
        self.__is_downloaded = None

        self.__skip_times = None

        self.__html = None

    @staticmethod
    def is_valid_aniworld_episode_url(url):
        """
        Checks if the URL is a valid AniWorld episode URL.
        """

        # https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1
        # or
        # https://aniworld.to/anime/stream/highschool-dxd/filme/film-1

        url = url.strip()

        return bool(H0MELAB_EPISODE_PATTERN.match(url))

    @property
    def redirect_url(self):
        if self.__redirect_url is None:
            link = self.provider_link(self.selected_language, self.selected_provider)
            if link is None:
                raise ValueError(
                    f"Language '{self.selected_language}' with provider "
                    f"'{self.selected_provider}' is not available for "
                    f"episode: {self.url}"
                )
            self.__redirect_url = link
        return self.__redirect_url

    @property
    def provider_url(self):
        if self.__provider_url is None:
            from urllib.parse import urlparse

            try:
                provider_url = get(self.redirect_url).url
            except BrowserCheckError:
                # Only the /r redirect is gated by DDoS-Guard (the pages are
                # served fine), and its per-request check can't be cleared with
                # cookies — so follow the redirect in a real browser instead.
                provider_url = self.__resolve_redirect_in_browser()
                if not provider_url:
                    raise
            parsed_provider = urlparse((provider_url or "").strip())
            redirect_netloc = urlparse(self.redirect_url).netloc
            if (
                not parsed_provider.scheme
                or not parsed_provider.netloc
                or parsed_provider.netloc == redirect_netloc
            ):
                raise ValueError(
                    f"Failed to resolve provider URL for {self.selected_provider} "
                    f"from redirect {self.redirect_url}"
                )
            self.__provider_url = provider_url
        return self.__provider_url

    def __resolve_redirect_in_browser(self):
        """Resolve the DDoS-Guard-gated /r redirect in a real browser and return
        the provider URL it lands on (None if it could not be resolved)."""
        from ...playwright.captcha import resolve_aniworld_redirect

        return resolve_aniworld_redirect(self.redirect_url)

    @property
    def stream_url(self):
        try:
            stream_url = provider_functions[
                f"get_direct_link_from_{self.selected_provider.lower()}"
            ](self.provider_url)
        except KeyError:
            raise ValueError(
                f"The provider '{self.selected_provider}' is not yet implemented."
            )

        return stream_url

    # TODO: add this into a common base class
    @property
    def _base_folder(self):
        if self.__base_folder is None:
            naming_template = os.getenv("H0MELAB_NAMING_TEMPLATE", NAMING_TEMPLATE)
            parts = naming_template.split("/")
            if len(parts) <= 1:
                self.__base_folder = Path(self.selected_path)
            else:
                folder_str = parts[0].format(
                    title=self.series.title_cleaned,
                    year=self.series.release_year,
                    imdbid=self.series.imdb,
                    season=f"{self.season.season_number:02d}",
                    episode=f"{self.episode_number:03d}",
                    language=self.selected_language,
                    resolution=getattr(self, "_resolution", "unknown"),
                )
                self.__base_folder = existing_title_folder(
                    self.selected_path, folder_str, self.series.title_cleaned
                )
        return self.__base_folder

    @property
    def _folder_path(self):
        if self.__folder_path is None:
            naming_template = os.getenv("H0MELAB_NAMING_TEMPLATE", NAMING_TEMPLATE)
            parts = naming_template.split("/")
            if len(parts) <= 2:
                # No season subfolder (template is "file" or "folder/file")
                self.__folder_path = self._base_folder
            else:
                folder_str = parts[1].format(
                    title=self.series.title_cleaned,
                    year=self.series.release_year,
                    imdbid=self.series.imdb,
                    season=f"{self.season.season_number:02d}",
                    episode=f"{self.episode_number:03d}",
                    language=self.selected_language,
                    resolution=getattr(self, "_resolution", "unknown"),
                )
                self.__folder_path = self._base_folder / folder_str
        return self.__folder_path

    @property
    def _file_name(self):
        if self.__file_name is None:
            naming_template = os.getenv("H0MELAB_NAMING_TEMPLATE", NAMING_TEMPLATE)
            try:
                file_template = naming_template.split("/")[-1]
            except IndexError:
                file_template = f"{self.series.title_cleaned} S{self.season.season_number:02d}E{self.episode_number:03d}.mkv"

            # Remove extension
            if "." in file_template:
                file_template = ".".join(file_template.split(".")[:-1])

            # Replace %style% with {style} for compatibility
            file_template = file_template.replace("%title%", "{title}")
            file_template = file_template.replace("%year%", "{year}")
            file_template = file_template.replace("%imdbid%", "{imdbid}")
            file_template = file_template.replace("%season%", "{season}")
            file_template = file_template.replace("%episode%", "{episode}")
            file_template = file_template.replace("%language%", "{language}")
            file_template = file_template.replace("%resolution%", "{resolution}")

            self.__file_name = file_template.format(
                title=self.series.title_cleaned,
                year=self.series.release_year,
                imdbid=self.series.imdb,
                season=f"{self.season.season_number:02d}",
                episode=f"{self.episode_number:03d}",
                language=self.selected_language,
                resolution=getattr(self, "_resolution", "unknown"),
            )
        return self.__file_name

    @property
    def _file_extension(self):
        if self.__file_extension is None:
            naming_template = os.getenv("H0MELAB_NAMING_TEMPLATE", NAMING_TEMPLATE)
            try:
                file_part = naming_template.split("/")[-1]
                if "." in file_part:
                    ext = file_part.rsplit(".", 1)[-1]
                    self.__file_extension = ext if ext else "mkv"
                else:
                    self.__file_extension = "mkv"
            except IndexError:
                self.__file_extension = "mkv"
        return self.__file_extension

    @property
    def _episode_path(self):
        from ...web.media_files import routed_episode_path

        if (routed := routed_episode_path(self)) is not None:
            return routed
        if self.__episode_path is None:
            self.__episode_path = (
                self._folder_path / f"{self._file_name}.{self._file_extension}"
            )
        from ...web.media_files import episode_path

        return episode_path(self, self.__episode_path)

    # END

    @property
    def title_de(self):
        if self.__title_de is None:
            self.__title_de = self.__extract_title_de()
        return self.__title_de

    @property
    def title_en(self):
        if self.__title_en is None:
            self.__title_en = self.__extract_title_en()
        return self.__title_en

    @property
    def episode_number(self):
        if self.__episode_number is None:
            self.__episode_number = self.__extract_episode_number()
        return self.__episode_number

    @property
    def season(self):
        if self._season is None:
            from .season import AniworldSeason

            if self.is_movie:
                # https://aniworld.to/anime/stream/masamune-kuns-revenge/filme
                movie_match = re.search(
                    r"^(https://aniworld\.to/anime/stream/[^/]+/filme)",
                    self.url,
                )
                if not movie_match:
                    raise ValueError(
                        f"Could not extract movie season from URL: {self.url}"
                    )
                season_url = movie_match.group(1)
            else:
                # https://aniworld.to/anime/stream/masamune-kuns-revenge/staffel-1
                season_match = re.search(
                    r"^(https://aniworld\.to/anime/stream/[^/]+/staffel-\d+)",
                    self.url,
                )
                if not season_match:
                    raise ValueError(f"Could not extract season from URL: {self.url}")
                season_url = season_match.group(1)

            self._season = AniworldSeason(season_url, series=self._series)

        return self._season

    @property
    def series(self):
        if self._series is None:
            from .series import AniworldSeries
            # Example URLs:
            # https://aniworld.to/anime/stream/highschool-dxd/staffel-1/episode-1
            # https://aniworld.to/anime/stream/highschool-dxd/filme/film-1

            # Regex to match up to /stream/<series-name>
            match = re.match(r"(https://aniworld\.to/anime/stream/[^/]+)", self.url)
            if match:
                series_url = match.group(1)
            else:
                # fallback to full URL if regex fails
                series_url = self.url

            self._series = AniworldSeries(series_url)

        return self._series

    @property
    def _html(self):
        if self.__html is None:
            logger.debug(f"fetching ({self.url})...")
            self.__html = fetch_html(self.url)
        return self.__html

    @property
    def provider_data(self):
        if self.__provider_data is None:
            raw = self.__extract_provider_data()
            self.__provider_data = ProviderData(raw)
        return self.__provider_data

    # Load Configuration Values

    @property
    def selected_path(self):
        if self.__selected_path is None:
            raw_path = self.__selected_path_param or os.getenv(
                "H0MELAB_DOWNLOAD_PATH", str(Path.home() / "Downloads")
            )

            path = Path(raw_path).expanduser()

            if not path.is_absolute():
                path = Path.home() / path

            self.__selected_path = str(path)
        return self.__selected_path

    @selected_path.setter
    def selected_path(self, value):
        self.__selected_path_param = value
        self.__selected_path = None
        self.__base_folder = None
        self.__folder_path = None
        self.__episode_path = None

    @property
    def selected_language(self):
        if self.__selected_language is None:
            self.__selected_language = self.__selected_language_param or os.getenv(
                "H0MELAB_LANGUAGE", "German Dub"
            )
        return self.__selected_language

    @selected_language.setter
    def selected_language(self, value):
        self.__selected_language_param = value
        self.__selected_language = None
        self.__redirect_url = None
        self.__provider_url = None
        self.__is_downloaded = None
        self.__base_folder = None
        self.__folder_path = None
        self.__episode_path = None
        self.__file_name = None

    @property
    def selected_provider(self):
        if self.__selected_provider is None:
            self.__selected_provider = self.__selected_provider_param or os.getenv(
                "H0MELAB_PROVIDER", "VOE"
            )
        return self.__selected_provider

    @selected_provider.setter
    def selected_provider(self, value):
        self.__selected_provider_param = value
        self.__selected_provider = None
        self.__redirect_url = None
        self.__provider_url = None

    ###

    @property
    def is_movie(self):
        if self.__is_movie is None:
            self.__is_movie = self.__extract_is_movie()
        return self.__is_movie

    @property
    def is_downloaded(self):
        if self.__is_downloaded is None:
            self.__is_downloaded = check_downloaded(self._episode_path)
        return self.__is_downloaded

    @property
    def skip_times(self):
        if self.__skip_times is None:
            self.__skip_times = self.__extract_skip_times()
        return self.__skip_times

    def __extract_episode_number(self):
        """
        Extract episode number.

        Returns:
            int: Episode number if found, otherwise None.
        """

        match = re.search(r"\d+(?!.*\d)", self.url)
        return int(match.group()) if match else None

    def __extract_title_de(self):
        """
        Extract German title from the episode page.

        Returns:
            str or None: German title if found, otherwise None.
        """

        # <span class="episode-title__main"> Wer ist Naruto? </span>
        return self.__title_span("episode-title__main")

    def __title_span(self, css_class):
        html = self._html
        if not html:
            return None

        match = re.search(rf'<span[^>]*class="{css_class}"[^>]*>([^<]*)', html)
        if match:
            return unescape(match.group(1)).strip() or None

        return None

    def __extract_title_en(self):
        """
        Extract English title from the episode page.

        Returns:
            str or None: English title if found, otherwise None.
        """

        # <span class="episode-title__alt">Enter: Naruto Uzumaki! [Episode 001]</span>
        return self.__title_span("episode-title__alt")

    def provider_link(self, language=None, provider=None):
        """
        Get the provider URL for a given language and provider name.

        Args:
            language: tuple (Audio, Subtitles) or str. Defaults to self.selected_language.
            provider: str, provider name. Defaults to self.selected_provider.

        Returns:
            str URL if found, else None
        """
        if language is None:
            language = self.selected_language
        language = self._normalize_language(language)
        if provider is None:
            provider = self.selected_provider

        provider_dict = self.__provider_dict_for_language(language)
        if not provider_dict:
            return None
        return provider_dict.get(provider)

    def available_providers(self, language=None):
        if language is None:
            language = self.selected_language
        language = self._normalize_language(language)
        provider_dict = self.__provider_dict_for_language(language)
        return tuple(provider_dict.keys()) if provider_dict else ()

    def provider_attempt_order(self):
        return build_provider_attempt_order(
            self.selected_provider,
            self.available_providers(),
        )

    def _normalize_language(self, language):
        if isinstance(language, tuple) and len(language) == 2:
            return language

        if isinstance(language, str):
            key = next((k for k, v in LANG_LABELS.items() if v == language), None)
            if key is not None:
                return LANG_KEY_MAP[key]

        raise ValueError(f"Unsupported AniWorld language selection: {language}")

    def __provider_dict_for_language(self, language):
        if not (isinstance(language, tuple) and len(language) == 2):
            return None

        for key in self.provider_data._data:
            if key[0].value == language[0].value and key[1].value == language[1].value:
                return self.provider_data._data[key]

        provider_dict = self.provider_data.get(language)
        return provider_dict or None

    # Episode actions are implemented in h0melab.models.common.common
    download = episode_download
    watch = episode_watch
    syncplay = episode_syncplay

    # -----------------------------
    # Extraction helpers
    # -----------------------------

    # TODO: extract thumbnail lazy loaded too
    def __extract_provider_data(self):
        """
        Extract provider links grouped by (Audio, Subtitles).

        Returns:
            dict[(Audio, Subtitles)][provider_name]

        The hoster buttons carry the language as data-language-id, which uses
        the same keys as LANG_KEY_MAP (1 German Dub, 2 English Sub, ...).
        """

        result = defaultdict(dict)

        for tag in _HOSTER_LINK.findall(self._html):
            attributes = dict(_ATTRIBUTE.findall(tag))
            language = LANG_KEY_MAP.get(attributes.get("data-language-id"))
            provider = unescape(attributes.get("data-provider-name", "")).strip()
            href = unescape(attributes.get("data-play-url", "")).strip()
            if language is None or not provider or not href:
                continue
            result[language].setdefault(provider, absolute_url(href))

        return dict(result)

    def __extract_is_movie(self):
        """
        Determine whether the current URL points to a movie page.

        Returns:
            bool: True if the URL matches the movie pattern, otherwise False.
        """
        pattern = r"^https://aniworld\.to/anime/stream/[^/]+/filme/film-\d+/?$"
        return re.match(pattern, self.url) is not None

    def __extract_skip_times(self):
        if self.is_movie:
            return None

        from ...aniskip import get_skip_times

        mal_id = self.series.mal_id
        logger.debug(f"Fetching MAL IDs for series: {mal_id}")

        season_number = self.season.season_number - 1
        logger.debug(f"Using season number: {season_number + 1}")

        episode_number = self.episode_number
        logger.debug(f"Using episode number: {episode_number}")

        return get_skip_times(mal_id[season_number], episode_number)
