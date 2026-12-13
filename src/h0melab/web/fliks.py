"""Fliks requests: approved Fliks requests are polled and fed into the Seerr pipeline.

Fliks (github.com/fliks-app/fliks) has no download path of its own and sends no
webhook for requests. It does have a REST API with system API keys, so the
downloader asks it on a timer for approved movie and series requests
(`GET /api/requests?status=approved`, header `X-Api-Key`). Each new one becomes
a request of the existing Seerr pipeline: same identity check, source search,
destinations and review flow.

Files go into the folder Fliks already chose for the title (`media.folderName`),
movies included, and after each finished file the downloader asks Fliks to
rescan that one title (`POST /api/media/{id}/rescan`, scope `media.edit`). Fliks
then imports the file and marks the request available without waiting for its
own library watch.

Fliks ids live in their own range of `seerr_requests.request_id`
(`ID_OFFSET` + Fliks id), so they can never collide with Seerr request ids.
"""

import os
import re
import threading
import time
from urllib.parse import urlsplit

import niquests

from ..logger import get_logger
from . import db

logger = get_logger(__name__)

ENABLED = "H0MELAB_FLIKS_ENABLED"
URL = "H0MELAB_FLIKS_URL"
API_KEY = "H0MELAB_FLIKS_API_KEY"
INTERVAL = "H0MELAB_FLIKS_INTERVAL"
# With the H0melab plugin installed in Fliks, Fliks asks for downloads itself
# (`fliks_plugin.py`) and the request poller below stands down.
PLUGIN = "H0MELAB_FLIKS_PLUGIN"
# Name Fliks' files the way Fliks' own naming settings would (Settings → Naming).
NAMING = "H0MELAB_FLIKS_NAMING"

ID_OFFSET = 1_000_000_000
MAX_FLIKS_ID = 2147483647 - ID_OFFSET
DEFAULT_INTERVAL = 30
MIN_INTERVAL, MAX_INTERVAL = 10, 86400
# A series finishes episode after episode: one rescan once the download is done
# (or has gone quiet for a few minutes), not one per file. Fliks refuses a rescan
# while one of the title still runs, and that includes its "Import abschließen",
# which waits for every new file's analysis and can take an hour on a busy
# server: ask again with a growing pause instead of every few seconds.
RESCAN_DELAY = 180
RESCAN_FINISHED_DELAY = 5
RESCAN_RETRY = 60
RESCAN_RETRY_MAX = 900
RESCAN_GIVE_UP = 3 * 3600
PAGE_SIZE = 100
MAX_PAGES = 20
TIMEOUT = 20
KEY_PATTERN = re.compile(r"fka_[0-9a-f]{64}")

_started = False
_start_lock = threading.Lock()
_run_lock = threading.Lock()
_wake = threading.Event()
_last = {"time": None, "error": "", "added": 0}
_rescan_lock = threading.Lock()
_rescans = {}


class FliksError(RuntimeError):
    """Fliks could not be reached or answered in an unexpected way."""


class NotLinkedYet(ValueError):
    """Fliks approved the request but has not created its media row yet."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def enabled():
    return os.environ.get(ENABLED, "0") == "1"


def plugin_mode():
    return os.environ.get(PLUGIN, "0") == "1"


def naming_enabled():
    return os.environ.get(NAMING, "0") == "1"


def base_url():
    return os.environ.get(URL, "").strip().rstrip("/")


def interval():
    try:
        value = int(os.environ.get(INTERVAL, DEFAULT_INTERVAL))
    except ValueError:
        return DEFAULT_INTERVAL
    return min(max(value, MIN_INTERVAL), MAX_INTERVAL)


def settings():
    return {
        "enabled": enabled(),
        "plugin": plugin_mode(),
        "url": base_url(),
        "key_set": bool(os.environ.get(API_KEY, "").strip()),
        "interval": interval(),
        "interval_min": MIN_INTERVAL,
        "interval_max": MAX_INTERVAL,
    }


def collect_settings(payload, updates):
    from .settings_store import SECRET_PLACEHOLDER, SettingsError

    if not isinstance(payload, dict):
        raise SettingsError("fliks must be an object")
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise SettingsError("fliks.enabled must be a boolean")
        updates[ENABLED] = "1" if payload["enabled"] else "0"
    if "plugin" in payload:
        if not isinstance(payload["plugin"], bool):
            raise SettingsError("fliks.plugin must be a boolean")
        updates[PLUGIN] = "1" if payload["plugin"] else "0"
    if "url" in payload:
        value = payload["url"]
        if not isinstance(value, str) or any(
            ord(c) < 32 or ord(c) == 127 for c in value
        ):
            raise SettingsError("Invalid Fliks URL")
        value = value.strip()
        if value:
            try:
                parts = urlsplit(value)
                valid = (
                    parts.scheme in ("http", "https")
                    and parts.hostname
                    and not (
                        parts.username
                        or parts.password
                        or parts.query
                        or parts.fragment
                    )
                )
                _ = parts.port
            except ValueError:
                valid = False
            if not valid:
                raise SettingsError(
                    "Fliks URL must be HTTP(S), without credentials, query or fragment"
                )
        updates[URL] = value.rstrip("/")
    if "api_key" in payload:
        value = payload["api_key"]
        if not isinstance(value, str):
            raise SettingsError("Invalid Fliks API key")
        value = value.strip()
        if value != SECRET_PLACEHOLDER:
            if value and not KEY_PATTERN.fullmatch(value):
                raise SettingsError(
                    "A Fliks API key starts with fka_ followed by 64 hex characters"
                )
            updates[API_KEY] = value
    if "interval" in payload:
        value = payload["interval"]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not (MIN_INTERVAL <= value <= MAX_INTERVAL)
        ):
            raise SettingsError(
                f"fliks.interval must be between {MIN_INTERVAL} and {MAX_INTERVAL} seconds"
            )
        updates[INTERVAL] = str(value)
    if updates.get(ENABLED, os.environ.get(ENABLED)) == "1":
        if not updates.get(URL, base_url()):
            raise SettingsError("Enter the Fliks URL before enabling")
        if not updates.get(API_KEY, os.environ.get(API_KEY, "").strip()):
            raise SettingsError("Enter a Fliks API key before enabling")


# ---------------------------------------------------------------------------
# Fliks API
# ---------------------------------------------------------------------------
def _send(method, path, scope, **params):
    url, key = base_url(), os.environ.get(API_KEY, "").strip()
    if not url or not key:
        raise FliksError("Fliks URL and API key are required")
    try:
        response = niquests.request(
            method,
            url + path,
            params=params or None,
            headers={"X-Api-Key": key, "Accept": "application/json"},
            timeout=TIMEOUT,
            allow_redirects=False,
        )
    except Exception as exc:
        raise FliksError("Fliks is not reachable") from exc
    if response.status_code == 401:
        raise FliksError("Fliks rejected the API key")
    if response.status_code == 403:
        raise FliksError(f"The Fliks API key needs the {scope} scope")
    return response


def _get(path, **params):
    response = _send("GET", path, "requests.manage", **params)
    if response.status_code != 200:
        raise FliksError(f"Fliks answered HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise FliksError("Fliks answered with invalid JSON") from exc


def rescan(media_id):
    """Ask Fliks to read one title's folder again. True when it started, False when busy."""
    response = _send("POST", f"/api/media/{media_id}/rescan", "media.edit")
    if response.status_code == 409:
        return False
    if response.status_code not in (200, 201, 202, 204):
        raise FliksError(f"Fliks answered HTTP {response.status_code} to the rescan")
    return True


def media_details(media_id):
    """`GET /api/media/{id}`: the title with its seasons, episodes and files (media.read)."""
    response = _send("GET", f"/api/media/{media_id}", "media.read")
    if response.status_code == 404:
        raise FliksError(f"Fliks has no media #{media_id}")
    if response.status_code != 200:
        raise FliksError(f"Fliks answered HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise FliksError("Fliks answered with invalid JSON") from exc
    if not isinstance(data, dict):
        raise FliksError("Fliks answered with an unexpected media")
    return data


# Fliks' defaults (`naming.rs`), used for a format it does not store or will not tell.
NAMING_DEFAULTS = {
    "naming_series_format": "{Series Title} - S{season:00}E{episode:00} - {Episode Title} {Quality Full}",
    "naming_season_folder_format": "Season {season:00}",
    "naming_movie_format": "{Movie Title} ({Release Year}) {Quality Full}",
}
NAMING_CACHE_SECONDS = 600
_naming_cache = {"time": 0.0, "formats": None}
_naming_lock = threading.Lock()


def naming_formats():
    """Fliks' file and season folder formats (`GET /api/settings/{key}`, settings.access).

    Read at most every ten minutes. Without the scope, or with Fliks away, the
    defaults stand in, so a download never waits on this.
    """
    with _naming_lock:
        cached = _naming_cache["formats"]
        if cached and time.time() - _naming_cache["time"] < NAMING_CACHE_SECONDS:
            return dict(cached)
    formats = dict(NAMING_DEFAULTS)
    try:
        for key in NAMING_DEFAULTS:
            response = _send("GET", f"/api/settings/{key}", "settings.access")
            if response.status_code != 200:
                raise FliksError(f"Fliks answered HTTP {response.status_code}")
            data = response.json()
            value = data.get("value") if isinstance(data, dict) else None
            if isinstance(value, str) and value.strip() and len(value) <= 500:
                formats[key] = value
    except (FliksError, ValueError) as exc:
        logger.warning("Fliks naming formats unavailable, using its defaults: %s", exc)
        # Ask again in a minute rather than keep the defaults for the full ten.
        with _naming_lock:
            _naming_cache.update(
                time=time.time() - NAMING_CACHE_SECONDS + 60,
                formats=dict(NAMING_DEFAULTS),
            )
        return dict(NAMING_DEFAULTS)
    with _naming_lock:
        _naming_cache.update(time=time.time(), formats=formats)
    return dict(formats)


def files_held(media_id, media_type):
    """What Fliks already holds a file for: {(season, episode)}, a movie as {(0, 0)}."""
    details = media_details(media_id)
    if media_type == "movie":
        files = details.get("files") or []
        return {(0, 0)} if any(isinstance(f, dict) for f in files) else set()
    held = set()
    for row in details.get("seasons") or []:
        if not isinstance(row, dict) or type(row.get("seasonNumber")) is not int:
            continue
        for episode in row.get("episodes") or []:
            if (
                isinstance(episode, dict)
                and episode.get("hasFile") is True
                and type(episode.get("episodeNumber")) is int
            ):
                held.add((row["seasonNumber"], episode["episodeNumber"]))
    return held


def library_tmdb_ids(kind):
    """TMDB ids of every movie or series (`kind`) the Fliks library holds (media.read)."""
    response = _send("GET", "/api/media", "media.read", type=kind, limit=0)
    if response.status_code != 200:
        raise FliksError(f"Fliks answered HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise FliksError("Fliks answered with invalid JSON") from exc
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise FliksError("Fliks answered with an unexpected media list")
    return {
        row["tmdbId"]
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("tmdbId"), int)
        and not isinstance(row.get("tmdbId"), bool)
    }


def library_series():
    """Every series of the Fliks library: [{"id", "title"}] by title (media.read)."""
    response = _send("GET", "/api/media", "media.read", type="series", limit=0)
    if response.status_code != 200:
        raise FliksError(f"Fliks answered HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise FliksError("Fliks answered with invalid JSON") from exc
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise FliksError("Fliks answered with an unexpected media list")
    found = [
        {"id": row["id"], "title": str(row.get("title") or f"#{row['id']}")[:300]}
        for row in rows
        if isinstance(row, dict) and _int(row.get("id")) is not None
    ]
    return sorted(found, key=lambda row: row["title"].casefold())


def test_connection():
    """Version (any key), then the rights the chosen mode needs.

    Poller: one request page (requests.manage). Plugin: a media read (media.read).
    Both: rescan rights (media.edit). Fliks checks the scope before it looks the
    media up, so an id that cannot exist is 403 without the scope and 404 with it:
    nothing is read or scanned.
    """
    version = _get("/api/system/version")
    if plugin_mode():
        response = _send("GET", "/api/media/2147483647", "media.read")
        if response.status_code not in (400, 404):
            raise FliksError(
                f"Fliks answered HTTP {response.status_code} to the media check"
            )
    else:
        _get("/api/requests", status="approved", limit=1)
    response = _send("POST", "/api/media/2147483647/rescan", "media.edit")
    if response.status_code not in (400, 404):
        raise FliksError(
            f"Fliks answered HTTP {response.status_code} to the rescan check"
        )
    if isinstance(version, dict):
        return str(version.get("version") or version.get("server") or "")[:80]
    return ""


def approved_requests():
    rows, page = [], 1
    while page <= MAX_PAGES:
        data = _get("/api/requests", status="approved", page=page, limit=PAGE_SIZE)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise FliksError("Fliks answered with an unexpected request list")
        rows.extend(row for row in data["data"] if isinstance(row, dict))
        total = data.get("total")
        if not data["data"] or not isinstance(total, int) or len(rows) >= total:
            break
        page += 1
    return rows


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------
def request_id(fliks_id):
    return ID_OFFSET + fliks_id


def _int(value, minimum=1, maximum=2147483647):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if minimum <= value <= maximum else None


def to_payload(row, resolve_seasons=None):
    """A Fliks request row as a Seerr-pipeline payload, or None when it is not ours.

    `resolve_seasons(tmdb_id)` lists the seasons of a whole-series request; Fliks
    stores `seasons` empty or null when every season is wanted.
    """
    fliks_id = _int(row.get("id"), 1, MAX_FLIKS_ID)
    kind = {"movie": "movie", "series": "tv"}.get(row.get("mediaType"))
    tmdb_id = _int(row.get("tmdbId"))
    if fliks_id is None or kind is None or row.get("kind", "add") != "add":
        return None
    if tmdb_id is None:
        raise ValueError("Fliks request has no TMDB id")
    seasons = []
    if kind == "tv":
        raw = row.get("seasons") or []
        if not isinstance(raw, list) or len(raw) > 100:
            raise ValueError("Invalid requested seasons")
        parsed = [_int(v, 0, 10000) for v in raw]
        if None in parsed:
            raise ValueError("Invalid requested seasons")
        seasons = sorted(set(parsed))
        if not seasons:
            if resolve_seasons is None:
                raise ValueError("Whole-series request needs its seasons")
            seasons = resolve_seasons(tmdb_id)
            if not seasons:
                raise ValueError("TMDB lists no seasons for this series")
    media = row.get("media") if isinstance(row.get("media"), dict) else {}
    media_id = _int(row.get("mediaId")) or _int(media.get("id"))
    if media_id is None:
        # An auto-approved request is committed before its media row: next poll.
        raise NotLinkedYet("Fliks has not created the media of this request yet")
    title = row.get("title") if isinstance(row.get("title"), str) else ""
    user = row.get("user") if isinstance(row.get("user"), dict) else {}
    return {
        "fliks_media_id": media_id,
        "fliks_folder": _folder(media.get("folderName")),
        "event": "FLIKS_APPROVED",
        "source": "fliks",
        "fliks_request_id": fliks_id,
        "request_key": f"fliks:{fliks_id}",
        "request_id": request_id(fliks_id),
        "media_type": kind,
        "tmdb_id": tmdb_id,
        "imdb_id": None,
        "tvdb_id": None,
        "seasons": seasons,
        "original_title": None,
        "release_year": None,
        "release_date": None,
        "title": title.strip()[:300],
        "requested_by": str(user.get("username") or "")[:200],
    }


def _folder(value):
    """Fliks' folder for the title when it is one plain, portable name, else None."""
    from ..models.common.library_layout import safe_component

    if not isinstance(value, str) or not value or len(value) > 200:
        return None
    return value if safe_component(value, "", max_length=200) == value else None


def bind_folder(payload):
    """Let the Seerr layout use Fliks' folder name, so Fliks' rescan finds the files.

    A title the downloader already bound (an earlier Seerr request) keeps its folder.
    """
    from . import seerr

    folder = payload.get("fliks_folder")
    if not folder:
        return False
    with db.session() as conn:
        seerr.schema(conn)
        inserted = conn.execute(
            "INSERT OR IGNORE INTO seerr_media(media_type,tmdb_id,imdb_id,folder,own_folder) "
            "VALUES (?,?,NULL,?,1)",
            (payload["media_type"], payload["tmdb_id"], folder),
        ).rowcount
    if not inserted:
        logger.info(
            "Fliks request #%s keeps the folder already bound to TMDB %s",
            payload["fliks_request_id"],
            payload["tmdb_id"],
        )
    return bool(inserted)


def _whole_series_seasons(tmdb_id):
    """Regular seasons that have episodes; specials (season 0) are left out, as in Fliks."""
    from . import tmdb

    if not tmdb.configured():
        raise ValueError("TMDB is needed to expand a whole-series request")
    identity = tmdb.identity_details("tv", tmdb_id)
    return sorted(
        row["season_number"]
        for row in identity["seasons"]
        if row["season_number"] > 0 and (row.get("episode_count") or 0) > 0
    )


def _known(request_ids):
    from . import seerr

    if not request_ids:
        return set()
    with db.session() as conn:
        seerr.schema(conn)
        rows = conn.execute(
            f"SELECT request_id FROM seerr_requests WHERE request_id IN ({','.join('?' * len(request_ids))})",
            tuple(request_ids),
        ).fetchall()
    return {row["request_id"] for row in rows}


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------
def sync_once():
    """Accept every approved Fliks request not seen before. Returns the number added."""
    from . import seerr

    if not _run_lock.acquire(blocking=False):
        return 0
    try:
        rows = approved_requests()
        ids = [_int(row.get("id"), 1, MAX_FLIKS_ID) for row in rows]
        known = _known([request_id(i) for i in ids if i is not None])
        added = 0
        for row, fliks_id in zip(rows, ids):
            if fliks_id is None or request_id(fliks_id) in known:
                continue
            try:
                payload = to_payload(row, _whole_series_seasons)
                if payload is None:
                    continue
                bind_folder(payload)
                _queue_id, created = seerr.accept(payload)
            except NotLinkedYet:
                continue
            except Exception as exc:
                # Stays approved in Fliks, so the next poll tries again.
                logger.warning("Fliks request #%s skipped: %s", fliks_id, exc)
                continue
            if created:
                added += 1
                logger.info("Fliks request #%s queued: %s", fliks_id, payload["title"])
        _last.update(time=time.time(), error="", added=added)
        return added
    except FliksError as exc:
        _last.update(time=time.time(), error=str(exc))
        raise
    finally:
        _run_lock.release()


def status():
    return {
        **settings(),
        "last_poll": _last["time"],
        "last_error": _last["error"],
        "last_added": _last["added"],
    }


def wake():
    _wake.set()


# ---------------------------------------------------------------------------
# Rescan after downloads
# ---------------------------------------------------------------------------
def _fliks_media_of(item):
    """The Fliks media id of a finished Seerr-pipeline queue item, else None."""
    if item.get("source") != "seerr" or not enabled():
        return None
    from . import seerr

    payload = seerr.get_request(queue_id=item["id"])["payload"]
    if payload.get("source") == "fliks" and payload.get("fliks_media_id"):
        return payload["fliks_media_id"]
    return None


def after_download(item):
    """Called by the worker for each finished file of a Seerr-pipeline queue item.

    Only (re)arms a quiet-period timer: the rescan itself follows the whole
    download (`after_finish`) or a few quiet minutes, whichever comes first.
    """
    try:
        media_id = _fliks_media_of(item)
        if media_id:
            schedule_rescan(media_id)
    except Exception:
        # A rescan is a convenience: it must never fail the finished download.
        logger.exception("Could not schedule the Fliks rescan")


def after_finish(item):
    """The queue item is done: one rescan of its title now."""
    try:
        media_id = _fliks_media_of(item)
        if media_id:
            schedule_rescan(media_id, delay=RESCAN_FINISHED_DELAY)
    except Exception:
        logger.exception("Could not schedule the Fliks rescan")


def schedule_rescan(media_id, delay=None):
    """(Re)start the quiet-period timer of one title; the last file wins.

    A title already waiting for Fliks to finish a running rescan keeps that
    wait: the retry covers every file that finished meanwhile.
    """
    with _rescan_lock:
        old = _rescans.get(media_id)
        if old is not None and old[1] is not None:
            return
        _start_timer(media_id, RESCAN_DELAY if delay is None else delay, None)


def _start_timer(media_id, delay, busy_since):
    """Caller holds `_rescan_lock`. `busy_since`: when Fliks first said busy, else None."""
    old = _rescans.pop(media_id, None)
    if old is not None:
        old[0].cancel()
    timer = threading.Timer(delay, _run_rescan, args=(media_id, busy_since))
    timer.daemon = True
    _rescans[media_id] = (timer, busy_since)
    timer.start()


def retry_delay(busy_since, now):
    """Wait as long again as Fliks has been busy so far: one minute up to 15."""
    return min(max(RESCAN_RETRY, now - busy_since), RESCAN_RETRY_MAX)


def _run_rescan(media_id, busy_since=None):
    with _rescan_lock:
        _rescans.pop(media_id, None)
    try:
        started = rescan(media_id)
    except FliksError as exc:
        logger.warning("Fliks rescan of media #%s failed: %s", media_id, exc)
        return
    if started:
        logger.info("Fliks rescan of media #%s requested", media_id)
        return
    now = time.time()
    since = busy_since or now
    if now - since >= RESCAN_GIVE_UP:
        logger.warning("Fliks stayed busy; media #%s was not rescanned", media_id)
        return
    # A scan of this title is still running: it may have missed the newest file.
    with _rescan_lock:
        if media_id not in _rescans:
            _start_timer(media_id, retry_delay(since, now), since)


def ensure_started():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True

    def loop():
        while True:
            # In plugin mode Fliks hands its requests over itself: polling them
            # as well would queue every title twice.
            if enabled() and not plugin_mode():
                try:
                    sync_once()
                except FliksError as exc:
                    logger.warning("Fliks poll failed: %s", exc)
                except Exception:
                    logger.exception("Fliks poll failed")
            _wake.wait(interval())
            _wake.clear()

    threading.Thread(target=loop, name="h0melab-fliks", daemon=True).start()
