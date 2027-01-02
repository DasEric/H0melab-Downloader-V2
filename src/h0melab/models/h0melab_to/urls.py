"""AniWorld URL forms.

AniWorld moved its series from /anime/stream/<slug> to /anime/<slug> and its
movies from /filme/film-N to /staffel-0/episode-N. The app keeps the old form
as the identity of a title, since download history, settings and Auto-Sync
store it, so links read off the site are mapped back to it and every request
goes to the new form.
"""

import re

from niquests import HTTPError

try:
    from ...config import GLOBAL_SESSION
except ImportError:
    from h0melab.config import GLOBAL_SESSION

from ..common.common import BrowserCheckError

BASE_URL = "https://aniworld.to"

_PATH = re.compile(
    r"^(?:https?://(?:www\.)?aniworld\.to)?/anime/(?:stream/)?(?P<slug>[A-Za-z0-9-]+)"
    r"(?:/(?P<season>staffel-\d+|filme)(?:/(?P<episode>episode-\d+|film-\d+))?)?/?$",
    re.IGNORECASE,
)


def _parts(url):
    match = _PATH.match((url or "").strip())
    if not match:
        return None
    slug, season, episode = match.group("slug", "season", "episode")
    if season:
        season = season.lower()
        season = 0 if season == "filme" else int(season.split("-")[1])
    if episode:
        episode = int(episode.split("-")[1])
    return slug, season, episode


def canonical_url(url):
    """The app's URL for an AniWorld link, or None if it is no title link."""
    parts = _parts(url)
    if parts is None:
        return None
    slug, season, episode = parts
    result = f"{BASE_URL}/anime/stream/{slug}"
    if season == 0:
        result += "/filme"
        if episode is not None:
            result += f"/film-{episode}"
    elif season is not None:
        result += f"/staffel-{season}"
        if episode is not None:
            result += f"/episode-{episode}"
    return result


def page_url(url):
    """The URL the site serves an app URL at today."""
    parts = _parts(url)
    if parts is None:
        return url
    slug, season, episode = parts
    result = f"{BASE_URL}/anime/{slug}"
    if season is not None:
        result += f"/staffel-{season}"
        if episode is not None:
            result += f"/episode-{episode}"
    return result


def absolute_url(href):
    return href if href.startswith("http") else BASE_URL + href


def get(url):
    """Load one AniWorld URL, naming the browser check if that is what answers.

    Pages (series/season/episode) are served straight to the session once
    DDoS-Guard's cookies are set, so only the /r?t=... redirect trips the check
    in practice. That case is resolved in a real browser one level up, in
    AniworldEpisode.provider_url, which catches the BrowserCheckError raised
    here; anything else the check fronts is reported to the user.
    """
    response = GLOBAL_SESSION.get(url, timeout=15)
    try:
        response.raise_for_status()
    except HTTPError:
        if "/.well-known/ddos-guard/" in (response.text or ""):
            raise BrowserCheckError("aniworld.to") from None
        raise
    return response


def fetch_html(url):
    return get(page_url(url)).text
