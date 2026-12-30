"""The downloader side of the H0melab plugin for Fliks.

With the plugin installed, Fliks itself decides when a title is wanted (an
approved request, a monitored series) and asks every download provider for it:

1. `search`: which sources the downloader would use for a movie or a season,
   ranked the way the Seerr pipeline ranks them (SerienStream first for series,
   MegaKino first for movies, then the rest).
2. `grab`: Fliks picked one; the downloader queues it as a request of the Seerr
   pipeline, so identity check, fallbacks and the library layout stay the same.
3. `transfers`: the plugin polls this list every few seconds and reports it to
   Fliks (`queue.set`), which drives the Search → Download → Import timeline.

Once a transfer finished, the downloader asks Fliks to rescan the title and
then reads the title back from Fliks: only when Fliks holds the files is the
transfer `imported`, which lets the plugin tell Fliks so and the request
becomes available at once. Every call comes from the plugin with a downloader
API key; nothing here talks to the plugin.
"""

import concurrent.futures
import copy
import json
import re
import threading
import time

from ..logger import get_logger
from . import db, fliks, seerr

logger = get_logger(__name__)

# seerr_requests.request_id of a plugin transfer: REQUEST_OFFSET + transfer id.
# The request poller uses 1e9 + Fliks request id, so the ranges never meet.
REQUEST_OFFSET = 1_500_000_000
MAX_TRANSFER_ID = 2147483647 - REQUEST_OFFSET
SEARCH_CACHE_SECONDS = 30 * 60
# The plugin gives up after 120 s; answer before that.
SEARCH_WAIT_SECONDS = 100
IMPORT_CHECK_SECONDS = 15
# A season can take Fliks a while to read, longer while it still analyses earlier
# imports and refuses the rescan: past this, the import is reported failed.
IMPORT_TIMEOUT_SECONDS = 3 * 3600
# Finished transfers stay in the list this long, so the plugin sees how they ended.
KEEP_FINISHED_SECONDS = 24 * 3600
# Fliks' own sweep asks again and again for what it misses. A title the sites
# could not serve finds nothing for this long, so the sweep stops grabbing it.
# The sweep runs every 12 hours: a day keeps the next run from just missing it.
UNAVAILABLE_SECONDS = 24 * 3600
# The pipeline's verdicts that mean "the sites have none of the missing files".
NOTHING_ON_SITES = (
    "No enabled site offers the requested episodes",
    "No matching source found on any enabled site",
)
REF_PATTERN = re.compile(r"h0melab-(\d{1,10})")
METHODS = ("auto", "manual", "rss")
ANNOUNCED = ("imported", "failed")

_search_cache = {}
_search_lock = threading.Lock()
_searches = {}
_search_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="h0melab-fliks-search"
)


class PluginError(ValueError):
    """A request the plugin may correct; the message is safe to show."""


class SearchRunning(RuntimeError):
    """The sites are still being searched; asking again picks up that search."""


class UnknownTransfer(PluginError):
    """No transfer has this ref."""


class InFlight(PluginError):
    """A download of the same title and season is already under way."""


class NothingNew(PluginError):
    """The sites lately had none of the missing files of this title."""


def schema(conn):
    seerr.schema(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS fliks_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        media_id INTEGER NOT NULL, media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL,
        season INTEGER, title TEXT NOT NULL DEFAULT '', source_name TEXT NOT NULL DEFAULT '',
        method TEXT NOT NULL DEFAULT 'auto', created REAL NOT NULL,
        announced TEXT NOT NULL DEFAULT '', import_since REAL NOT NULL DEFAULT 0,
        import_checked REAL NOT NULL DEFAULT 0, import_state TEXT NOT NULL DEFAULT '',
        import_error TEXT NOT NULL DEFAULT '')""")
    # season -1: a movie.
    conn.execute("""CREATE TABLE IF NOT EXISTS fliks_unavailable (
        media_type TEXT NOT NULL, tmdb_id INTEGER NOT NULL, season INTEGER NOT NULL,
        until REAL NOT NULL, PRIMARY KEY (media_type, tmdb_id, season))""")


def enabled():
    return fliks.enabled() and fliks.plugin_mode()


def ref_of(transfer_id):
    return f"h0melab-{transfer_id}"


def transfer_id(ref):
    match = REF_PATTERN.fullmatch(ref or "") if isinstance(ref, str) else None
    if not match or not 1 <= int(match.group(1)) <= MAX_TRANSFER_ID:
        raise UnknownTransfer("Unknown transfer")
    return int(match.group(1))


def unavailable(kind, tmdb_id, season):
    """True while the sites lately had none of the missing files of this title."""
    with db.session() as conn:
        schema(conn)
        row = conn.execute(
            "SELECT until FROM fliks_unavailable WHERE media_type=? AND tmdb_id=? AND season=?",
            (kind, tmdb_id, -1 if season is None else season),
        ).fetchone()
    return row is not None and row["until"] > time.time()


def nothing_on_sites(item, request, message):
    """An automatic Fliks grab the sites cannot serve ends quietly.

    Fliks' sweep grabs every season it misses episodes of, also those the sites
    do not have (no German dub yet, an episode no site lists). Such a grab leaves
    no paused entry in the queue: the transfer fails with the reason, which Fliks
    shows, and the title finds nothing for a while. A release picked by hand in
    Fliks stays for a review, as before. Returns True when the grab was ended.
    """
    payload = request["payload"]
    if payload.get("event") != "FLIKS_PLUGIN_GRAB" or message not in NOTHING_ON_SITES:
        return False
    tid = payload.get("fliks_request_id")
    with db.session() as conn:
        schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        transfer = conn.execute(
            "SELECT method FROM fliks_transfers WHERE id=?", (tid,)
        ).fetchone()
        if transfer is None or transfer["method"] == "manual":
            return False
        removed = conn.execute(
            "DELETE FROM download_queue WHERE id=? AND status IN ('queued','running') "
            "AND cancel_requested=0 AND pause_requested=0",
            (item["id"],),
        ).rowcount
        if not removed:
            # Cancelled or paused meanwhile: the user's action stands.
            return False
        conn.execute(
            "UPDATE seerr_requests SET status='failed',error=?,updated=? WHERE request_id=?",
            (message, time.time(), request["request_id"]),
        )
        season = (payload.get("seasons") or [None])[0]
        conn.execute(
            "INSERT OR REPLACE INTO fliks_unavailable(media_type,tmdb_id,season,until) "
            "VALUES (?,?,?,?)",
            (
                payload["media_type"],
                payload["tmdb_id"],
                -1 if season is None else season,
                time.time() + UNAVAILABLE_SECONDS,
            ),
        )
    logger.info(
        "Fliks transfer %s: %s; not in the queue, found again in %d h",
        ref_of(tid),
        message,
        UNAVAILABLE_SECONDS // 3600,
    )
    return True


def _int(value, label, minimum=1, maximum=2147483647):
    if isinstance(value, bool):
        raise PluginError(f"Invalid {label}")
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        raise PluginError(f"Invalid {label}") from None
    if str(number) != str(value).strip() or not minimum <= number <= maximum:
        raise PluginError(f"Invalid {label}")
    return number


def _kind(value):
    kind = {"movie": "movie", "series": "tv", "tv": "tv"}.get(value)
    if kind is None:
        raise PluginError("media_type must be movie or series")
    return kind


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def _find(kind, tmdb_id):
    """(identity, ranked hits) of a title, and keeps them for the next search."""
    from . import tmdb

    identity = tmdb.identity_details(kind, tmdb_id)
    ranked, _hits = _ask_sites(kind, tmdb_id, identity)
    return identity, ranked


def _ask_sites(kind, tmdb_id, identity):
    """(ranked hits, all hits) of a title, kept for its other seasons."""
    from . import seerr_matching
    from .seerr_processing import candidates

    hits = candidates(identity)
    ranked = seerr_matching.rank_candidates(identity, hits)
    now = time.time()
    with _search_lock:
        for key, kept in list(_search_cache.items()):
            if now - kept[0] >= SEARCH_CACHE_SECONDS:
                del _search_cache[key]
        _search_cache[(kind, tmdb_id)] = (now, identity, ranked, hits)
    return ranked, hits


def site_hits(identity):
    """The search hits the pipeline checks a grab against.

    One search opens the page of every hit on every site. Fliks' sweep grabs each
    missing season on its own, right after it searched the title, so asking again
    per season only makes the sites refuse. A search that could not read a site
    or a hit is not reused: the check is the second chance.
    """
    kind, tmdb_id = identity["media_type"], identity["tmdb_id"]
    with _search_lock:
        cached = _search_cache.get((kind, tmdb_id))
    if (
        cached
        and time.time() - cached[0] < SEARCH_CACHE_SECONDS
        and not getattr(cached[3], "incomplete", False)
        and not any(hit.get("metadata_error") for hit in cached[3])
    ):
        hits = cached[3]
    else:
        _ranked, hits = _ask_sites(kind, tmdb_id, identity)
    return copy.deepcopy(hits)


def _find_shared(kind, tmdb_id):
    """`_find`, once per title at a time and waited for SEARCH_WAIT_SECONDS at most.

    Fliks asks again for a title that took too long. Joining the running search
    keeps those repeats from piling up until no server thread is left.
    """
    key = (kind, tmdb_id)
    with _search_lock:
        future = _searches.get(key)
        if future is None or future.done():
            future = _searches[key] = _search_executor.submit(_find, kind, tmdb_id)
    done, _ = concurrent.futures.wait([future], timeout=SEARCH_WAIT_SECONDS)
    if not done:
        raise SearchRunning("The sites are still being searched, try again later")
    with _search_lock:
        if _searches.get(key) is future:
            del _searches[key]
    return future.result()


def search(media_type, tmdb_id, season=None):
    """The sources the pipeline would take for this title, best first.

    One entry per usable site page; an empty list means no enabled site has it.
    A season that TMDB does not list for the series finds nothing.
    """
    from . import media, seerr_matching, tmdb

    kind = _kind(media_type)
    tmdb_id = _int(tmdb_id, "TMDB id")
    if season is not None:
        season = _int(season, "season", 0, 10000)
    if kind == "movie":
        season = None
    if unavailable(kind, tmdb_id, season):
        return []
    if not tmdb.configured():
        raise PluginError("TMDB is not configured in the downloader")
    key = (kind, tmdb_id)
    with _search_lock:
        cached = _search_cache.get(key)
    if cached and time.time() - cached[0] < SEARCH_CACHE_SECONDS:
        identity, ranked = cached[1], cached[2]
    else:
        identity, ranked = _find_shared(kind, tmdb_id)
    if season is not None and season not in {
        row["season_number"] for row in identity.get("seasons") or []
    }:
        return []
    results = []
    for position, hit in enumerate(ranked):
        site = hit.get("source") or ""
        label = media.SITE_LABELS.get(site, site or "?")
        year = identity.get("release_year")
        name = identity["title"] + (f" ({year})" if year else "")
        if season is not None:
            name += f" S{season:02d}"
        results.append(
            {
                "url": hit["url"],
                "title": f"{name} [{label}]",
                "site": site,
                "site_label": label,
                "rank": len(ranked) - position,
                "eligible": bool(
                    seerr_matching.assess_candidate(identity, hit)["eligible"]
                ),
            }
        )
    return results


# ---------------------------------------------------------------------------
# Grab
# ---------------------------------------------------------------------------
def _cached_hit(kind, tmdb_id, url):
    """The search hit behind a release Fliks offered, while the search is fresh."""
    if not url:
        return None
    with _search_lock:
        cached = _search_cache.get((kind, tmdb_id))
    if not cached or time.time() - cached[0] >= SEARCH_CACHE_SECONDS:
        return None
    return next((dict(h) for h in cached[2] if h.get("url") == url), None)


def _open_transfer(conn, media_id, season):
    rows = conn.execute(
        "SELECT t.id, r.status, q.status AS queue_status FROM fliks_transfers t "
        "LEFT JOIN seerr_requests r ON r.request_id = ? + t.id "
        "LEFT JOIN download_queue q ON q.id = r.queue_id "
        "WHERE t.media_id = ? AND t.season IS ?",
        (REQUEST_OFFSET, media_id, season),
    ).fetchall()
    for row in rows:
        if row["status"] not in (
            "completed",
            "already_present",
            "cancelled",
            "failed",
        ) and (row["queue_status"] not in ("cancelled", "failed", "completed")):
            return row["id"]
    return None


def grab(data):
    """Queue one title (a movie, or one season of a series) for Fliks. Returns the ref."""
    if not isinstance(data, dict):
        raise PluginError("Body must be an object")
    media_id = _int(data.get("media_id"), "media id")
    kind = _kind(data.get("media_type"))
    tmdb_id = _int(data.get("tmdb_id"), "TMDB id")
    season = None
    if kind == "tv":
        season = _int(data.get("season"), "season", 0, 10000)
    title = data.get("title") if isinstance(data.get("title"), str) else ""
    url = data.get("url") if isinstance(data.get("url"), str) else ""
    method = data.get("method") if data.get("method") in METHODS else "auto"
    source = data.get("source_name") if isinstance(data.get("source_name"), str) else ""
    if method != "manual" and unavailable(kind, tmdb_id, season):
        raise NothingNew("The sites lately had none of the missing files")
    folder = None
    try:
        folder = fliks._folder(fliks.media_details(media_id).get("folderName"))
    except fliks.FliksError as exc:
        # The plain layout still works; Fliks then reads the files on its own watch.
        logger.warning("Fliks folder of media #%s unknown: %s", media_id, exc)
    now = time.time()
    with db.session() as conn:
        schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        if _open_transfer(conn, media_id, season) is not None:
            raise InFlight("This title is already being downloaded")
        transfer = conn.execute(
            "INSERT INTO fliks_transfers(media_id,media_type,tmdb_id,season,title,source_name,method,created) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (media_id, kind, tmdb_id, season, title[:300], source[:200], method, now),
        ).lastrowid
    ref = ref_of(transfer)
    payload = {
        "event": "FLIKS_PLUGIN_GRAB",
        "source": "fliks",
        "fliks_transfer": ref,
        "fliks_request_id": transfer,
        "fliks_media_id": media_id,
        "fliks_folder": folder,
        # The queue takes a release picked by hand as a download from the start;
        # everything else is a check until files are found (db._FLIKS_CHECK).
        "request_key": f"fliks-{'pick' if method == 'manual' else 'plugin'}:{ref}",
        "request_id": REQUEST_OFFSET + transfer,
        "media_type": kind,
        "tmdb_id": tmdb_id,
        "imdb_id": None,
        "tvdb_id": None,
        "seasons": [season] if season is not None else [],
        "original_title": None,
        "release_year": None,
        "release_date": None,
        "title": title[:300],
        "requested_by": "Fliks",
    }
    try:
        fliks.bind_folder(payload)
        queue_id, _created = seerr.accept(payload)
    except Exception:
        with db.session() as conn:
            conn.execute("DELETE FROM fliks_transfers WHERE id=?", (transfer,))
        raise
    hit = _cached_hit(kind, tmdb_id, url) if method == "manual" else None
    if hit is not None:
        # A site the user picked in Fliks' release dialog wins over the ranking,
        # as an administrator's choice on the Seerr page does. The pipeline checks
        # the choice against the stored search evidence, so that goes along.
        seerr.update(
            payload["request_id"],
            candidates=[hit],
            selected_url=url,
            review_reason="Chosen in Fliks",
        )
    logger.info("Fliks transfer %s queued as download #%s: %s", ref, queue_id, title)
    return ref


# ---------------------------------------------------------------------------
# Transfers
# ---------------------------------------------------------------------------
def _progress(queue):
    """0..1 of a transfer: bytes when known, else finished files plus the running one.

    The running file's share comes from the worker's live progress (the same the
    queue page shows), so a movie does not sit at 0 % until it is complete.
    """
    if not queue:
        return 0.0
    if queue["total_bytes"]:
        return min(1.0, queue["current_bytes"] / queue["total_bytes"])
    total = queue["total_episodes"] or 1
    done = queue["current_episode"] or 0
    partial = 0.0
    if queue["status"] == "running":
        from ..models.common.common import get_ffmpeg_progress

        live = get_ffmpeg_progress()
        if live.get("active") and str(live.get("queue_id")) == str(queue["id"]):
            try:
                partial = min(max(float(live.get("percent") or 0) / 100, 0.0), 1.0)
            except (TypeError, ValueError):
                partial = 0.0
    return min(1.0, (done + partial) / total)


def _error_text(request, queue):
    if request and request["error"]:
        return request["error"]
    try:
        errors = json.loads(queue["errors"]) if queue and queue["errors"] else []
    except ValueError:
        errors = []
    for error in reversed(errors if isinstance(errors, list) else []):
        if isinstance(error, dict) and error.get("error"):
            return str(error["error"])
    return None


def _state(transfer, request, queue):
    """Fliks queue state and error text of one transfer, before the import check."""
    status = request["status"] if request else ""
    queue_status = queue["status"] if queue else ""
    if status in ("completed", "already_present"):
        return "importing", None
    if status == "cancelled" or queue_status == "cancelled":
        return "failed", "Cancelled in the downloader"
    if status == "failed" or queue_status == "failed":
        return "failed", _error_text(request, queue) or "Download failed"
    if status in ("manual_review", "partial"):
        reason = _error_text(request, queue) or "Waiting for a review in the downloader"
        return "paused", reason
    if status == "paused" or (queue and queue["pause_requested"]):
        return "paused", None
    if queue_status == "running":
        return "active", None
    return "queued", None


def _fliks_has_files(transfer):
    """True once Fliks lists the files of this transfer (all we downloaded for the season)."""
    details = fliks.media_details(transfer["media_id"])
    if transfer["media_type"] == "movie":
        return any(isinstance(f, dict) for f in details.get("files") or [])
    season = transfer["season"]
    have = {
        episode.get("episodeNumber")
        for row in details.get("seasons") or []
        if isinstance(row, dict) and row.get("seasonNumber") == season
        for episode in row.get("episodes") or []
        if isinstance(episode, dict) and episode.get("hasFile") is True
    }
    with db.session() as conn:
        expected = conn.execute(
            "SELECT COUNT(DISTINCT episode) FROM seerr_files "
            "WHERE media_type='tv' AND tmdb_id=? AND season=?",
            (transfer["tmdb_id"], season),
        ).fetchone()[0]
    return len(have) >= max(1, expected)


def _check_import(transfer):
    """importing → imported once Fliks holds the files; import-failed after the timeout."""
    now = time.time()
    if transfer["import_state"] in ("imported", "import-failed"):
        return transfer["import_state"], transfer["import_error"] or None
    since = transfer["import_since"] or now
    fields = {}
    if not transfer["import_since"]:
        fields["import_since"] = since
        fliks.schedule_rescan(transfer["media_id"], delay=0)
    state, error = "importing", None
    if now - transfer["import_checked"] >= IMPORT_CHECK_SECONDS:
        fields["import_checked"] = now
        try:
            if _fliks_has_files(transfer):
                state = "imported"
        except fliks.FliksError as exc:
            logger.warning(
                "Fliks import check of %s failed: %s", ref_of(transfer["id"]), exc
            )
        if state != "imported" and now - since >= IMPORT_TIMEOUT_SECONDS:
            state, error = "import-failed", "Fliks did not pick up the downloaded files"
        if state != "importing":
            fields.update(import_state=state, import_error=error or "")
    if fields:
        with db.session() as conn:
            conn.execute(
                "UPDATE fliks_transfers SET "
                + ",".join(f"{k}=?" for k in fields)
                + " WHERE id=?",
                (*fields.values(), transfer["id"]),
            )
    return state, error


def transfers():
    """Every transfer Fliks should show: the open ones and the recently finished ones."""
    cutoff = time.time() - KEEP_FINISHED_SECONDS
    with db.session() as conn:
        schema(conn)
        rows = conn.execute(
            "SELECT t.*, r.status AS r_status, r.error AS r_error, r.queue_id AS r_queue "
            "FROM fliks_transfers t LEFT JOIN seerr_requests r ON r.request_id = ? + t.id "
            "ORDER BY t.id",
            (REQUEST_OFFSET,),
        ).fetchall()
        queues = {
            row["id"]: row
            for row in conn.execute(
                "SELECT id,status,pause_requested,current_episode,total_episodes,"
                "current_bytes,total_bytes,errors FROM download_queue WHERE id IN "
                "(SELECT r.queue_id FROM seerr_requests r JOIN fliks_transfers t "
                "ON r.request_id = ? + t.id)",
                (REQUEST_OFFSET,),
            ).fetchall()
        }
    result = []
    for row in rows:
        transfer = dict(row)
        request = (
            {"status": row["r_status"], "error": row["r_error"]}
            if row["r_status"] is not None
            else None
        )
        queue = queues.get(row["r_queue"])
        state, error = _state(transfer, request, queue)
        if state == "importing":
            state, error = _check_import(transfer)
        finished = state in ("imported", "failed")
        if finished and transfer["announced"] == state and transfer["created"] < cutoff:
            continue
        result.append(
            {
                "ref": ref_of(transfer["id"]),
                "media_id": transfer["media_id"],
                "media_type": "movie"
                if transfer["media_type"] == "movie"
                else "series",
                "season": transfer["season"],
                "title": transfer["title"] or f"TMDB {transfer['tmdb_id']}",
                "source_name": transfer["source_name"] or "H0melab Downloader",
                "method": transfer["method"],
                "state": state,
                "progress": 1.0
                if state in ("importing", "imported")
                else _progress(queue),
                "size_bytes": (queue["total_bytes"] or None) if queue else None,
                "error": error,
                "announced": transfer["announced"] or None,
            }
        )
    return result


def announced(ref, state):
    """The plugin told Fliks how the transfer ended; it is not told twice."""
    if state not in ANNOUNCED:
        raise PluginError("state must be imported or failed")
    with db.session() as conn:
        schema(conn)
        changed = conn.execute(
            "UPDATE fliks_transfers SET announced=? WHERE id=?",
            (state, transfer_id(ref)),
        ).rowcount
    if not changed:
        raise UnknownTransfer("Unknown transfer")


def _queue_id(ref):
    with db.session() as conn:
        schema(conn)
        row = conn.execute(
            "SELECT queue_id FROM seerr_requests WHERE request_id=?",
            (REQUEST_OFFSET + transfer_id(ref),),
        ).fetchone()
    if row is None:
        raise UnknownTransfer("Unknown transfer")
    return row["queue_id"]


def remove(ref):
    """Fliks' queue action: stop the download for good."""
    ok, message = db.cancel_queue_item(_queue_id(ref), force=True)
    if not ok and message != "Only queued or running items can be cancelled":
        raise PluginError(message or "Could not cancel")


def pause(ref):
    ok, message = db.pause_queue_item(_queue_id(ref))
    if not ok:
        raise PluginError(message or "Could not pause")


def resume(ref):
    ok, message = db.resume_queue_item(_queue_id(ref))
    if not ok:
        raise PluginError(message or "Could not resume")


def retry_import(ref):
    """Fliks' queue action on import-failed: rescan and wait for the files again."""
    tid = transfer_id(ref)
    with db.session() as conn:
        schema(conn)
        row = conn.execute(
            "SELECT media_id FROM fliks_transfers WHERE id=?", (tid,)
        ).fetchone()
        if row is None:
            raise UnknownTransfer("Unknown transfer")
        conn.execute(
            "UPDATE fliks_transfers SET import_state='',import_error='',import_since=0,"
            "import_checked=0,announced=CASE WHEN announced='imported' THEN announced ELSE '' END "
            "WHERE id=?",
            (tid,),
        )
