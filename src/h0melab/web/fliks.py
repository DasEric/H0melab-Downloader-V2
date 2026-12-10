"""Fliks requests: approved Fliks requests are polled and fed into the Seerr pipeline.

Fliks (github.com/fliks-app/fliks) has no download path of its own and sends no
webhook for requests. It does have a REST API with system API keys, so the
downloader asks it on a timer for approved movie and series requests
(`GET /api/requests?status=approved`, header `X-Api-Key`). Each new one becomes
a request of the existing Seerr pipeline: same identity check, source search,
destinations and review flow. Fliks then picks the files up through its watched
library folder and marks the request available on its own.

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

ID_OFFSET = 1_000_000_000
MAX_FLIKS_ID = 2147483647 - ID_OFFSET
DEFAULT_INTERVAL = 120
MIN_INTERVAL, MAX_INTERVAL = 30, 86400
PAGE_SIZE = 100
MAX_PAGES = 20
TIMEOUT = 20
KEY_PATTERN = re.compile(r"fka_[0-9a-f]{64}")

_started = False
_start_lock = threading.Lock()
_run_lock = threading.Lock()
_wake = threading.Event()
_last = {"time": None, "error": "", "added": 0}


class FliksError(RuntimeError):
    """Fliks could not be reached or answered in an unexpected way."""


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def enabled():
    return os.environ.get(ENABLED, "0") == "1"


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
def _get(path, **params):
    url, key = base_url(), os.environ.get(API_KEY, "").strip()
    if not url or not key:
        raise FliksError("Fliks URL and API key are required")
    try:
        response = niquests.get(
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
        raise FliksError("The Fliks API key needs the requests.manage scope")
    if response.status_code != 200:
        raise FliksError(f"Fliks answered HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise FliksError("Fliks answered with invalid JSON") from exc


def test_connection():
    """Version (any key) and one request page (needs requests.manage)."""
    version = _get("/api/system/version")
    _get("/api/requests", status="approved", limit=1)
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
    title = row.get("title") if isinstance(row.get("title"), str) else ""
    user = row.get("user") if isinstance(row.get("user"), dict) else {}
    return {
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
                _queue_id, created = seerr.accept(payload)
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


def ensure_started():
    global _started
    with _start_lock:
        if _started:
            return
        _started = True

    def loop():
        while True:
            if enabled():
                try:
                    sync_once()
                except FliksError as exc:
                    logger.warning("Fliks poll failed: %s", exc)
                except Exception:
                    logger.exception("Fliks poll failed")
            _wake.wait(interval())
            _wake.clear()

    threading.Thread(target=loop, name="h0melab-fliks", daemon=True).start()
