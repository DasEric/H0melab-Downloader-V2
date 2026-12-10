"""File names the way Fliks would give them (a port of Fliks' `naming.rs`).

Fliks names a series episode `{Series Title} - S{season:00}E{episode:00} -
{Episode Title} {Quality Full}` in a `Season {season:00}` folder, unless its
Settings → Naming say otherwise. With the option on, the downloader reads
those formats from Fliks and fills them the same way, so a file lands where
and as Fliks itself would have put it. Tokens the downloader cannot know
(quality, release group, codecs) stay empty, as they do in Fliks for an
unknown value.
"""

import re

_TOKEN = re.compile(r"\{[^}]*\}")
_SPACES = re.compile(r"\s{2,}")
_EMPTY_ROUND = re.compile(r"\(\s*\)")
_EMPTY_SQUARE = re.compile(r"\[\s*\]")
_HOSTILE = set('<>:"/\\|?*')
_UNKNOWN = (
    "{Quality Full}",
    "{Quality Title}",
    "{Release Group}",
    "{MediaInfo AudioCodec}",
    "{MediaInfo VideoCodec}",
)


def _sanitize(name):
    name = _TOKEN.sub("", name).replace("undefined", "")
    name = "".join(c for c in name if c not in _HOSTILE and c >= " ")
    name = _SPACES.sub(" ", name)
    name = _EMPTY_ROUND.sub("", name)
    name = _EMPTY_SQUARE.sub("", name)
    name = _SPACES.sub(" ", name)
    return name.strip(". \t\r\n\f\v")


def _fill(fmt, subs):
    """Successive literal replacements in order, then Fliks' clean-up."""
    for token, value in subs:
        fmt = fmt.replace(token, value)
    return _sanitize(fmt)


def _pad2(number):
    return f"{number:02d}"


def _number(value):
    return str(value) if isinstance(value, int) and value else ""


def series_file(fmt, series_title, season, episode, episode_title="", air_date=""):
    return _fill(
        fmt,
        [
            ("{Series Title}", series_title),
            ("{season:00}", _pad2(season)),
            ("{episode:00}", _pad2(episode)),
            ("{Episode Title}", episode_title or ""),
            *[(token, "") for token in _UNKNOWN[:3]],
            ("{Air Date}", air_date or ""),
            *[(token, "") for token in _UNKNOWN[3:]],
        ],
    )


def season_folder(fmt, season):
    return _fill(fmt, [("{season:00}", _pad2(season)), ("{season}", str(season))])


def movie_file(fmt, title, original_title="", year=None, tmdb_id=None):
    return _fill(
        fmt,
        [
            ("{Movie Title}", title),
            ("{Original Title}", original_title or title),
            ("{Release Year}", _number(year)),
            *[(token, "") for token in _UNKNOWN[:3]],
            ("{TMDB Id}", _number(tmdb_id)),
            *[(token, "") for token in _UNKNOWN[3:]],
        ],
    )
