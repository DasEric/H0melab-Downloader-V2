"""TMDB for Fliks, narrowed to what the downloader's sites have.

The H0melab plugin is the metadata provider of Fliks for movies and series and
relays every TMDB call here (`relay`). Details, seasons, genres, people and
images pass through unchanged; searches and lists answer only titles that an
enabled site offers:

* a search asks TMDB and the sites at once and keeps the TMDB hits a site also
  finds (same title or TMDB id, year within one); a site hit that matches none
  is looked up on TMDB by its own title and joins by TMDB id;
* the lists (trending, popular, upcoming, discover) are built from the sites'
  own showcases (new and popular titles), matched to TMDB a few times a day.

Titles the Fliks library already holds under their TMDB id are left out too:
the plugin's ids are its own, so Fliks could not tell they are there and would
offer them again.
"""

import concurrent.futures
import re
import threading
import time
import unicodedata
from datetime import UTC, datetime

from ..logger import get_logger
from . import fliks, settings_store, tmdb

logger = get_logger(__name__)

SEARCH = re.compile(r"/search/(movie|tv)")
LISTS = {
    "/trending/movie/day": ("movie", "popular"),
    "/trending/movie/week": ("movie", "popular"),
    "/movie/popular": ("movie", "popular"),
    "/movie/upcoming": ("movie", "upcoming"),
    "/discover/movie": ("movie", "discover"),
    "/trending/tv/day": ("tv", "popular"),
    "/trending/tv/week": ("tv", "popular"),
    "/tv/popular": ("tv", "popular"),
    "/tv/on_the_air": ("tv", "popular"),
    "/discover/tv": ("tv", "discover"),
}
PASS_THROUGH = re.compile(
    r"/(?:movie|tv)/\d{1,9}(?:/images)?"
    r"|/tv/\d{1,9}/season/\d{1,4}(?:/images|/episode/\d{1,5}/images)?"
    r"|/genre/(?:movie|tv)/list"
    r"|/person/\d{1,9}"
)
MAX_PARAMS = 20
PAGE_SIZE = 20
# Fliks gives a provider 3 s per search and then leaves it out (metadata rule 10,
# PROVIDER_CUT), the plugin call included. The answer is due after SEARCH_DEADLINE;
# the sites get SITE_SHARE of it, the TMDB lookups of their hits the rest. A site
# or lookup that answers later still fills the caches for the next search.
SEARCH_DEADLINE = 2.4
SITE_SHARE = 1.7
SITE_CACHE_SECONDS = 2 * 3600
# Site hits no TMDB hit matched by title, looked up on TMDB by their own title.
REVERSE_LIMIT = 12
# Every site hit seen (searches, showcases) is remembered and searched locally, so
# a title a slow site found once shows at once.
SEEN_LIMIT = 20000
LIBRARY_CACHE_SECONDS = 2 * 60
POOL_SECONDS = 6 * 3600
MATCH_CACHE_SECONDS = 24 * 3600

_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=16, thread_name_prefix="h0melab-fliks-catalog"
)
_lock = threading.Lock()
_site_cache = {}
_library_cache = {}
_match_cache = {}
_pools = {}
_pool_building = set()
_seen = {}


class RelayError(ValueError):
    """A path or query the relay does not serve; the message is safe to show."""


class Incomplete(RuntimeError):
    """A search found nothing before its deadline while sites were still answering.

    Answered as an error: Fliks keeps an empty answer 10 minutes but not an error, so
    the same search asked again finds what the late sites sent meanwhile.
    """


# ---------------------------------------------------------------------------
# Relay
# ---------------------------------------------------------------------------
def relay(path, params):
    """(status, body, retry_after) of one TMDB call the plugin made."""
    if not isinstance(path, str):
        raise RelayError("path missing")
    params = {
        k: v
        for k, v in params.items()
        if isinstance(k, str) and isinstance(v, str) and k != "api_key"
    }
    if len(params) > MAX_PARAMS or any(len(v) > 500 for v in params.values()):
        raise RelayError("too many or too long parameters")
    if not tmdb.configured():
        raise RelayError("TMDB is not configured in the downloader")
    # `scope=all`: Fliks matching files already on disk (an import); every TMDB hit counts.
    every = params.pop("scope", None) == "all"
    found = SEARCH.fullmatch(path)
    if found and every:
        return tmdb.raw(path, params)
    if found:
        return _search(found.group(1), path, params)
    if path in LISTS:
        kind, name = LISTS[path]
        return 200, _list(kind, name, params), None
    if PASS_THROUGH.fullmatch(path):
        return tmdb.raw(path, params)
    raise RelayError("path not relayed")


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
_BRACKETS = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_YEAR = re.compile(r"[\(\[]\s*((?:19|20)\d\d)\s*[\)\]]")
_NON_WORD = re.compile(r"[^0-9a-z]+")


_SEASON = re.compile(r"\s+(?:(?:staffel|season)\s+\d+|\d+\s+(?:staffel|season))$")
_ARTICLE = re.compile(r"^(?:the|a|an|der|die|das|le|la|les|el|il)\s+")


def norm(value):
    """A title for comparing: lower case, no accents, brackets or punctuation."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKD", value.lower().replace("ß", "ss"))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _BRACKETS.sub(" ", text.replace("&", " and "))
    return _NON_WORD.sub(" ", text).strip()


def variants(value):
    """`norm` of a title, also without a season suffix ("Staffel 2") or a leading article."""
    text = norm(value)
    if not text:
        return set()
    bare = _SEASON.sub("", text)
    found = {text, bare, _ARTICLE.sub("", text), _ARTICLE.sub("", bare)}
    return found - {""}


def search_title(value):
    """A site title as a TMDB search term: no brackets, no season suffix."""
    text = _BRACKETS.sub(" ", value or "")
    text = re.sub(
        r"[\s\-–:]+(?:staffel|season)\s+\d+\s*$|[\s\-–:]+\d+\.?\s+(?:staffel|season)\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return " ".join(text.split())


_SUBTITLE = re.compile(r"\s+[-–]\s+|:\s+")


def main_title(value):
    """The title before a subtitle ("Violent Night - Eine tödliche Bescherung"), else ""."""
    text = search_title(value)
    parts = _SUBTITLE.split(text, maxsplit=1)
    return parts[0].strip() if len(parts) == 2 and norm(parts[0]) else ""


def _pick_main(results, hit, main, kind):
    """The TMDB work named exactly `main`, the site's title without its subtitle.

    Only a title match counts here, and a year the site gives must agree: the
    short title alone is too loose for TMDB's first hit.
    """
    wanted, site_year = variants(main), _site_year(hit)
    for item in results:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if not wanted & _tmdb_titles(item, kind):
            continue
        tmdb_year = _tmdb_year(item, kind)
        if site_year is None or tmdb_year is None or abs(site_year - tmdb_year) <= 1:
            return item
    return None


def _year(value):
    if isinstance(value, int) and not isinstance(value, bool) and 1800 < value < 2200:
        return value
    if isinstance(value, str) and len(value) >= 4 and value[:4].isdigit():
        return int(value[:4])
    return None


def _tmdb_titles(item, kind):
    keys = ("name", "original_name") if kind == "tv" else ("title", "original_title")
    return set().union(*(variants(item.get(k)) for k in keys))


def _tmdb_year(item, kind):
    return _year(item.get("first_air_date" if kind == "tv" else "release_date"))


def _site_titles(hit):
    names = [hit.get("title"), hit.get("original_title")]
    alternatives = hit.get("alternative_titles")
    if isinstance(alternatives, list):
        names.extend(alternatives)
    return set().union(*(variants(name) for name in names))


def _site_year(hit):
    for key in ("year", "release_year", "release_date"):
        year = _year(hit.get(key))
        if year:
            return year
    found = _YEAR.search(hit.get("title") or "")
    return int(found.group(1)) if found else None


def _site_tmdb_id(hit):
    value = hit.get("tmdb_id")
    try:
        return int(value) if value not in (None, "", 0) else None
    except (TypeError, ValueError):
        return None


def matches(item, hit, kind):
    """True when the site hit names the same work as the TMDB item."""
    wanted = "movie" if kind == "movie" else "series"
    if hit.get("media_type") in ("movie", "series") and hit["media_type"] != wanted:
        return False
    site_id = _site_tmdb_id(hit)
    if site_id is not None:
        return site_id == item.get("id")
    if not _tmdb_titles(item, kind) & _site_titles(hit):
        return False
    site_year, tmdb_year = _site_year(hit), _tmdb_year(item, kind)
    return site_year is None or tmdb_year is None or abs(site_year - tmdb_year) <= 1


def _pick(results, hit, kind):
    """The TMDB work a search for the site's own title found for `hit`, or None.

    A title match wins. Otherwise TMDB's first hit counts when its year agrees
    with the site's, or when it is TMDB's only hit and the site names no year:
    TMDB also searches alternative and translated titles, so a title the site
    writes its own way still finds the work.
    """
    items = [i for i in results if isinstance(i, dict) and i.get("id")]
    for item in items:
        if matches(item, hit, kind):
            return item
    if not items:
        return None
    top, site_year = items[0], _site_year(hit)
    tmdb_year = _tmdb_year(top, kind)
    if site_year and tmdb_year:
        return top if abs(site_year - tmdb_year) <= 1 else None
    return top if len(items) == 1 and site_year is None else None


def _as_search_item(details):
    """A TMDB details answer in the shape of a search hit."""
    genres = details.get("genres")
    ids = (
        [g["id"] for g in genres if isinstance(g, dict) and "id" in g]
        if isinstance(genres, list)
        else []
    )
    return {**details, "genre_ids": ids}


def resolve(kind, hit, language):
    """The TMDB search item of a site hit (its TMDB id, else a TMDB search), or None."""
    title = hit.get("title") or hit.get("name")
    site_id = _site_tmdb_id(hit)
    if site_id is None and (not isinstance(title, str) or not norm(title)):
        return None
    wanted = "movie" if kind == "movie" else "series"
    if hit.get("media_type") in ("movie", "series") and hit["media_type"] != wanted:
        return None
    key = (kind, site_id or norm(title), _site_year(hit), language)
    now = time.time()
    with _lock:
        cached = _match_cache.get(key)
    if cached and now - cached[0] < MATCH_CACHE_SECONDS:
        return cached[1]
    try:
        if site_id is not None:
            status, data, _ = tmdb.raw(f"/{kind}/{site_id}", {"language": language})
            item = (
                _as_search_item(data)
                if status == 200 and isinstance(data, dict)
                else None
            )
            if status not in (200, 404):
                return None
        else:
            params = {"query": search_title(title), "language": language}
            status, data, _ = tmdb.raw(f"/search/{kind}", params)
            if status != 200 or not isinstance(data, dict):
                return None
            item = _pick(data.get("results") or [], hit, kind)
            main = main_title(title)
            if item is None and main:
                # A German subtitle TMDB does not list finds nothing as a whole.
                params = {"query": main, "language": language}
                status, data, _ = tmdb.raw(f"/search/{kind}", params)
                if status != 200 or not isinstance(data, dict):
                    return None
                item = _pick_main(data.get("results") or [], hit, main, kind)
    except tmdb.TMDBError as exc:
        logger.warning("TMDB lookup for Fliks failed: %s", exc)
        return None
    with _lock:
        _match_cache[key] = (now, item)
    return item


def relevant(hit, query, kind):
    """True when a site hit's title holds every word of the search (the last one as a prefix)."""
    return _relevant_titles(hit, _site_titles(hit), query, kind)


def _relevant_titles(hit, titles, query, kind):
    wanted = "movie" if kind == "movie" else "series"
    if hit.get("media_type") in ("movie", "series") and hit["media_type"] != wanted:
        return False
    words = norm(query).split()
    if not words:
        return False
    for title in titles:
        have = title.split()
        if all(w in have for w in words[:-1]) and any(
            h.startswith(words[-1]) for h in have
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
def _sites(kind):
    from . import sitesearch

    media_type = "movie" if kind == "movie" else "tv"
    return [
        s for s in sitesearch.sites_for(media_type) if settings_store.site_enabled(s)
    ]


def remember(site, hits):
    """Keep site hits for the local search (`remembered`); the oldest go past SEEN_LIMIT."""
    with _lock:
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            key = (site, hit.get("url") or norm(hit.get("title")))
            _seen.pop(key, None)
            _seen[key] = (hit, _site_titles(hit))
        while len(_seen) > SEEN_LIMIT:
            _seen.pop(next(iter(_seen)))


def remembered(kind, query):
    """Remembered site hits whose title holds the search words."""
    with _lock:
        entries = list(_seen.values())
    return [
        hit for hit, titles in entries if _relevant_titles(hit, titles, query, kind)
    ]


def _site_search(site, query):
    from . import sitesearch

    hits = sitesearch.search(site, query)
    if getattr(hits, "error", None):
        return None
    hits = [{**h, "source": h.get("source") or site} for h in hits]
    with _lock:
        _site_cache[(site, norm(query))] = (time.time(), hits)
    remember(site, hits)
    return hits


def site_hits(kind, query, until):
    """(hits, complete): what the enabled sites of `kind` give for `query` by `until`
    (time.monotonic), and whether every site answered."""
    found, pending = [], []
    now = time.time()
    for site in _sites(kind):
        with _lock:
            cached = _site_cache.get((site, norm(query)))
        if cached and now - cached[0] < SITE_CACHE_SECONDS:
            found.extend(cached[1])
        else:
            pending.append(_executor.submit(_site_search, site, query))
    if not pending:
        return found, True
    done, late = concurrent.futures.wait(
        pending, timeout=max(0.0, until - time.monotonic())
    )
    for future in done:
        try:
            found.extend(future.result() or [])
        except Exception:
            logger.warning("A site search for Fliks failed", exc_info=True)
    return found, not late


def library_ids(kind):
    """TMDB ids in the Fliks library; empty when Fliks cannot be asked."""
    fliks_kind = "movie" if kind == "movie" else "series"
    now = time.time()
    with _lock:
        cached = _library_cache.get(fliks_kind)
    if cached and now - cached[0] < LIBRARY_CACHE_SECONDS:
        return cached[1]
    try:
        ids = fliks.library_tmdb_ids(fliks_kind)
    except fliks.FliksError as exc:
        logger.warning("Fliks library not readable: %s", exc)
        return cached[1] if cached else set()
    with _lock:
        _library_cache[fliks_kind] = (now, ids)
    return ids


def _resolve_all(kind, hits, language, until):
    """(items, complete): `resolve` of several hits at once by `until`; late ones still fill the cache."""
    futures = [_executor.submit(resolve, kind, h, language) for h in hits]
    done, late = concurrent.futures.wait(
        futures, timeout=max(0.0, until - time.monotonic())
    )
    found = []
    for future in futures:
        if future not in done:
            continue
        try:
            item = future.result()
        except Exception:
            logger.warning("A TMDB lookup for Fliks failed", exc_info=True)
            continue
        if item:
            found.append(item)
    return found, not late


def _unique(hits):
    out, keys = [], set()
    for hit in hits:
        key = (hit.get("source"), hit.get("url") or norm(hit.get("title")))
        if key not in keys:
            keys.add(key)
            out.append(hit)
    return out


def _search(kind, path, params):
    """TMDB's hits a site has, then the site hits TMDB's search missed, by SEARCH_DEADLINE.

    TMDB, the sites and the Fliks library are asked at the same time; hits the
    sites gave earlier searches count too. A site hit no TMDB hit matches by
    title is looked up on TMDB itself (by its own title) and compared by TMDB
    id, so a title a site writes differently still shows.
    """
    start = time.monotonic()
    deadline = start + SEARCH_DEADLINE
    query = params.get("query", "")
    asked = _executor.submit(tmdb.raw, path, params)
    library = _executor.submit(library_ids, kind)
    if query.strip():
        live, complete = site_hits(kind, query, start + SITE_SHARE)
        hits = _unique(live + remembered(kind, query))
    else:
        hits, complete = [], True
    try:
        status, data, retry = asked.result(
            timeout=max(0.05, deadline - time.monotonic())
        )
    except concurrent.futures.TimeoutError:
        status, data, retry, complete = 200, {"results": []}, None, False
    if status != 200 or not isinstance(data, dict):
        return status, data, retry
    items = [i for i in data.get("results") or [] if isinstance(i, dict)]
    try:
        owned = (
            library.result(timeout=max(0.05, deadline - time.monotonic()))
            if hits
            else set()
        )
    except concurrent.futures.TimeoutError:
        owned = set()
    kept, seen, used = [], set(), set()
    for item in items:
        matched = {n for n, h in enumerate(hits) if matches(item, h, kind)}
        if matched:
            used |= matched
            if item.get("id") not in owned and item.get("id") not in seen:
                kept.append(item)
                seen.add(item.get("id"))
    rest = [
        h for n, h in enumerate(hits) if n not in used and relevant(h, query, kind)
    ][:REVERSE_LIMIT]
    language = params.get("language") or "de-DE"
    if rest:
        found, resolved = _resolve_all(kind, rest, language, deadline)
        complete = complete and resolved
    else:
        found = []
    for item in found:
        if item.get("id") not in owned and item.get("id") not in seen:
            kept.append(item)
            seen.add(item.get("id"))
    if not kept and not complete:
        raise Incomplete("the downloader's sites are still answering, search again")
    return (
        200,
        {**data, "results": kept, "total_results": len(kept), "total_pages": 1},
        None,
    )


# ---------------------------------------------------------------------------
# Lists
# ---------------------------------------------------------------------------
def _showcases(kind):
    """(site, fetch) of the sites' own new and popular rows."""
    from .. import search as rows

    if kind == "movie":
        table = (
            ("megakino", rows.fetch_popular_movies),
            ("filmpalast", rows.fetch_filmpalast_movies),
            ("filmo", rows.fetch_filmo_movies),
            ("moflix", rows.fetch_moflix_movies),
        )
    else:
        table = (
            ("sto", rows.fetch_new_series),
            ("sto", rows.fetch_popular_series),
            ("aniworld", rows.fetch_new_animes),
            ("aniworld", rows.fetch_popular_animes),
        )
    return [(site, fetch) for site, fetch in table if settings_store.site_enabled(site)]


def build_pool(kind, language):
    """TMDB items of every title in the sites' showcases, without duplicates."""
    pool = {}
    for site, fetch in _showcases(kind):
        try:
            entries = fetch() or []
        except Exception:
            logger.warning("Showcase of %s failed", site, exc_info=True)
            continue
        remember(site, [{**e, "source": site} for e in entries if isinstance(e, dict)])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                item = resolve(kind, entry, language)
            except tmdb.TMDBError as exc:
                logger.warning("TMDB lookup for the Fliks lists failed: %s", exc)
                continue
            if item and item.get("id") not in pool:
                pool[item["id"]] = item
    return list(pool.values())


def _refresh(kind, language):
    try:
        items = build_pool(kind, language)
        with _lock:
            _pools[(kind, language)] = (time.time(), items)
    finally:
        with _lock:
            _pool_building.discard((kind, language))


def pool(kind, language):
    """The cached pool; a stale one is served while a fresh one is built."""
    key = (kind, language)
    with _lock:
        cached = _pools.get(key)
        stale = not cached or time.time() - cached[0] >= POOL_SECONDS
        start = stale and key not in _pool_building
        if start:
            _pool_building.add(key)
    if cached is None:
        if start:
            _refresh(kind, language)
        else:
            # Another request is building the first pool: wait for it.
            for _ in range(600):
                time.sleep(0.1)
                with _lock:
                    if key not in _pool_building:
                        break
        with _lock:
            cached = _pools.get(key)
        return cached[1] if cached else []
    if start:
        threading.Thread(
            target=_refresh, args=key, name="h0melab-fliks-pool", daemon=True
        ).start()
    return cached[1]


def _number(value, cast=float):
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def _discover(items, kind, params):
    genres = {
        g
        for g in (_number(x, int) for x in params.get("with_genres", "").split(","))
        if g
    }
    if genres:
        items = [i for i in items if genres <= set(i.get("genre_ids") or [])]
    vote = _number(params.get("vote_average.gte"))
    if vote:
        items = [i for i in items if (_number(i.get("vote_average")) or 0) >= vote]
    field = "first_air_date" if kind == "tv" else "release_date"
    prefix = "first_air_date" if kind == "tv" else "primary_release_date"
    low, high = params.get(f"{prefix}.gte"), params.get(f"{prefix}.lte")
    if low:
        items = [i for i in items if (i.get(field) or "") >= low]
    if high:
        items = [i for i in items if (i.get(field) or "9999") <= high]
    sort = params.get("sort_by") or "popularity.desc"
    key_name, _, order = sort.partition(".")
    key_name = {"primary_release_date": field, "first_air_date": field}.get(
        key_name, key_name
    )
    if key_name in ("popularity", "vote_average", "vote_count", field):
        items = sorted(
            items,
            key=lambda i: i.get(key_name) or (0 if key_name != field else ""),
            reverse=order != "asc",
        )
    return items


def _list(kind, name, params):
    language = params.get("language") or "de-DE"
    owned = library_ids(kind)
    items = [i for i in pool(kind, language) if i.get("id") not in owned]
    if name == "upcoming":
        today = datetime.now(UTC).date().isoformat()
        items = [i for i in items if (i.get("release_date") or "") > today]
    if name == "discover":
        items = _discover(items, kind, params)
    else:
        items = sorted(items, key=lambda i: i.get("popularity") or 0, reverse=True)
    page = max(1, _number(params.get("page"), int) or 1)
    total_pages = max(1, -(-len(items) // PAGE_SIZE))
    return {
        "page": page,
        "results": items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE],
        "total_pages": total_pages,
        "total_results": len(items),
    }
