"""Site search plumbing shared by the web search API and the Discord bot.

Each site's search returns a slightly different shape, this normalises them all
to title-level results. Native parent-series links are retained, and flat
episode pages are collected under durable source-scoped series anchors.
"""

import re

from ..logger import get_logger
from ..models.mangafire_to.series import search_series as query_mangafire
from ..models.moflix_stream.client import MoflixResponseError
from ..search import (
    query as query_aniworld,
)
from ..search import (
    query_filmo,
    query_filmpalast,
    query_megakino,
    query_moflix,
    query_s_to,
)
from .search_contract import media_type

logger = get_logger(__name__)

SITE_SEARCH = {
    "moflix": query_moflix,
    "aniworld": query_aniworld,
    "sto": query_s_to,
    "megakino": query_megakino,
    "filmpalast": query_filmpalast,
    "filmo": query_filmo,
    "mangafire": query_mangafire,
}

# aniworld/serienstream return relative `/.../<slug>` links, everything else
# returns an absolute `url`. These two also need series-only filtering.
_RELATIVE_SITES = {
    "aniworld": (
        "https://aniworld.to",
        re.compile(r"^/anime/stream/[a-zA-Z0-9\-]+/?$", re.IGNORECASE),
    ),
    "sto": (
        "https://serienstream.to",
        re.compile(r"^/serie/(stream/)?[a-zA-Z0-9\-]+/?$", re.IGNORECASE),
    ),
}

_ABSOLUTE_BASES = {"mangafire": "https://mangafire.to"}

# Sites checked for media requests, in priority order.
SERIES_SITES = (
    "sto",
    "aniworld",
    "megakino",
    "moflix",
)
MOVIE_SITES = ("megakino", "filmpalast", "filmo", "moflix")


class SearchResults(list):
    """Keep list compatibility while exposing provider failures to HTTP clients."""

    def __init__(self, *, error):
        super().__init__()
        self.error = error


def sites_for(media_type):
    return MOVIE_SITES if media_type == "movie" else SERIES_SITES


def _clean_title(value, fallback=""):
    title = value or fallback or "Unknown"
    return title.replace("<em>", "").replace("</em>", "").strip()


def _poster(item):
    for key in ("poster_url", "cover_url", "image", "poster"):
        value = item.get(key)
        if value:
            return value
    return ""


def search(site, keyword):
    """Run one site's search and return normalised [{title, url, poster}]."""
    if site in ("zdf", "dmax"):
        from ..models.broadcasters import DMAXEpisode, ZDFEpisode
        from ..models.broadcasters.collection import is_zdf_collection, zdf_title
        from ..models.broadcasters.dmax import (
            DMAX_COLLECTION_PATTERN,
            DMAXClient,
            dmax_title,
        )
        from ..models.broadcasters.zdf import ZDFClient

        cls = {"zdf": ZDFEpisode, "dmax": DMAXEpisode}[site]
        collection = (site == "zdf" and is_zdf_collection(keyword)) or (
            site == "dmax" and DMAX_COLLECTION_PATTERN.fullmatch(keyword)
        )
        if not keyword.lower().startswith(("http:", "https:")):
            client = {"zdf": ZDFClient, "dmax": DMAXClient}[site]()
            try:
                return client.search(keyword)
            except ValueError as exc:
                return SearchResults(error=str(exc))
            finally:
                client.close()
        if not cls.pattern.fullmatch(keyword) and not collection:
            return SearchResults(error=f"{cls.name}: enter a valid video or show URL")
        try:
            episode = (
                ({"zdf": zdf_title, "dmax": dmax_title}[site])(keyword)
                if collection
                else cls(keyword)
            )
            return [
                {
                    "title": episode.title,
                    "url": keyword,
                    "poster": episode.poster_url,
                    "source": site,
                    "media_type": "movie" if episode.is_movie else "series",
                }
            ]
        except ValueError as exc:
            return SearchResults(error=str(exc))
    query = SITE_SEARCH.get(site)
    if not query:
        return []

    try:
        raw = query(keyword)
    except MoflixResponseError as exc:
        # These messages are written by the client: no URL, title or token in them.
        logger.warning("Search on %s failed: %s", site, exc)
        return SearchResults(error=str(exc))
    except Exception:
        logger.warning("Search on %s failed", site)
        return SearchResults(error=f"Search on {site} failed")
    if raw is None:
        return SearchResults(error=f"Search on {site} returned no valid response")
    if isinstance(raw, dict):
        raw = [raw]

    results = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = item.get("title") or item.get("name")
        if not isinstance(title, str) or not title.strip():
            continue
        url = _resolve_url(site, item)
        if not url:
            continue
        results.append(
            {
                **{
                    key: item[key]
                    for key in (
                        "year",
                        "release_year",
                        "original_title",
                        "alternative_titles",
                        "tmdb_id",
                        "imdb_id",
                        "imdb",
                        "external_ids",
                        "release_date",
                        "series_id",
                        "series_url",
                        "series_title",
                        "series_year",
                        "season_number",
                        "episode_number",
                    )
                    if key in item
                },
                "title": _clean_title(title),
                "url": url,
                "poster": _poster(item),
                "source": site,
                "media_type": media_type(site, {**item, "url": url}),
            }
        )
    from .video_library import group_results

    return group_results(site, results)


def _resolve_url(site, item):
    url = item.get("url")
    if url:
        base = _ABSOLUTE_BASES.get(site)
        if base and not url.startswith("http"):
            return base + url
        return url

    link = item.get("link")
    if not link:
        return None
    base, pattern = _RELATIVE_SITES.get(site, (None, None))
    if base is None:
        return link
    # Skip season/episode links, only series pages belong in results
    return base + link if pattern.match(link) else None


def aggregate(title, media_type, per_site=8, limit=25):
    """Search every site of a media type and return combined, site-tagged hits."""
    combined = []
    for site in sites_for(media_type):
        for item in search(site, title)[:per_site]:
            combined.append({**item, "site": site})
            if len(combined) >= limit:
                return combined
    return combined
