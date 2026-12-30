"""SQLite storage for the web UI: users, download queue and custom paths."""

import json
import os
import random
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

from ..config import H0MELAB_CONFIG_DIR
from ..logger import get_logger

logger = get_logger(__name__)

DB_PATH = H0MELAB_CONFIG_DIR / "h0melab.db"
LEGACY_DB_PATH = H0MELAB_CONFIG_DIR / "aniworld.db"

QUEUE_STATUSES = ("queued", "running", "completed", "failed", "cancelled")


# ---------------------------------------------------------------------------
# Connection handling
# ---------------------------------------------------------------------------
# sqlite locks the whole file on write. Several threads touch the DB (request
# handlers, the queue worker, the discord bot), so every statement retries with
# a backoff instead of blowing up on "database is locked".
def _retry(func, *args, **kwargs):
    delay = 0.1
    for attempt in range(15):
        try:
            return func(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            busy = "locked" in str(exc).lower() or "busy" in str(exc).lower()
            if not busy or attempt == 14:
                raise
            time.sleep(delay + random.uniform(0, 0.05))
            delay = min(delay * 2, 5.0)


class _Cursor(sqlite3.Cursor):
    def execute(self, *args, **kwargs):
        return _retry(super().execute, *args, **kwargs)

    def executemany(self, *args, **kwargs):
        return _retry(super().executemany, *args, **kwargs)


class _Connection(sqlite3.Connection):
    def cursor(self, factory=_Cursor):
        return super().cursor(factory=factory)

    def execute(self, *args, **kwargs):
        return self.cursor().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self.cursor().executemany(*args, **kwargs)

    def commit(self):
        return _retry(super().commit)


def get_db():
    H0MELAB_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists() and LEGACY_DB_PATH.exists():
        # SQLite's backup API also includes committed WAL data. Keep the old
        # file as a rollback copy instead of renaming or deleting it.
        source = sqlite3.connect(str(LEGACY_DB_PATH), timeout=60.0)
        target = sqlite3.connect(str(DB_PATH), timeout=60.0)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
    conn = sqlite3.connect(str(DB_PATH), timeout=60.0, factory=_Connection)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=60000;")
    except sqlite3.Error:
        pass
    return conn


class _Session:
    """Context manager that commits on success and always closes."""

    def __enter__(self):
        self.conn = get_db()
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.conn.commit()
        finally:
            self.conn.close()
        return False


def session():
    return _Session()


def _rows(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _row(conn, sql, params=()):
    found = conn.execute(sql, params).fetchone()
    return dict(found) if found else None


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'user')),
        auth_method TEXT NOT NULL DEFAULT 'local',
        sso_subject TEXT,
        sso_issuer TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_sso_identity ON users (sso_issuer, sso_subject)
    WHERE sso_issuer IS NOT NULL AND sso_subject IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS custom_paths (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        path TEXT NOT NULL,
        default_sites TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS download_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        series_url TEXT NOT NULL,
        episodes TEXT NOT NULL,
        total_episodes INTEGER NOT NULL,
        language TEXT NOT NULL,
        subtitle_language TEXT NOT NULL DEFAULT 'none',
        provider TEXT NOT NULL,
        active_provider TEXT,
        username TEXT,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK(status IN ('queued','running','completed','failed','cancelled')),
        position INTEGER NOT NULL DEFAULT 0,
        current_episode INTEGER NOT NULL DEFAULT 0,
        current_url TEXT,
        errors TEXT NOT NULL DEFAULT '[]',
        custom_path_id INTEGER,
        source TEXT NOT NULL DEFAULT 'manual',
        captcha_url TEXT,
        discord_user_id TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        force_cancelled INTEGER NOT NULL DEFAULT 0,
        pause_requested INTEGER NOT NULL DEFAULT 0,
        paused_at TEXT,
        paused_seconds INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        started_at TEXT,
        completed_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_queue_status ON download_queue (status, position)",
    """
    CREATE TABLE IF NOT EXISTS autosync_exclusions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        series_url TEXT NOT NULL UNIQUE,
        title TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS autosync_series (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        series_url TEXT NOT NULL,
        site TEXT NOT NULL CHECK(site IN ('aniworld','sto')),
        title TEXT NOT NULL,
        language TEXT NOT NULL,
        subtitle_language TEXT NOT NULL DEFAULT 'none',
        provider TEXT NOT NULL,
        custom_path_id INTEGER,
        baseline_episodes TEXT NOT NULL DEFAULT '[]',
        enabled INTEGER NOT NULL DEFAULT 1,
        last_checked_at TEXT,
        last_error TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_autosync_series_copy
    ON autosync_series (series_url, language, COALESCE(custom_path_id, -1))
    """,
    """
    CREATE TABLE IF NOT EXISTS autosync_state (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS api_keys (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        key_hash TEXT NOT NULL UNIQUE,
        prefix TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT 'write' CHECK(scope IN ('read', 'write', 'admin')),
        created_by TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        last_used_at TEXT,
        expires_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_api_key_hash ON api_keys (key_hash)",
    """
    CREATE TABLE IF NOT EXISTS upcoming_movies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tmdb_id INTEGER NOT NULL UNIQUE,
        title TEXT NOT NULL,
        original_title TEXT NOT NULL DEFAULT '',
        release_date TEXT NOT NULL,
        release_year INTEGER NOT NULL,
        poster_path TEXT,
        overview TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT 'German Dub',
        provider TEXT NOT NULL DEFAULT 'VOE',
        custom_path_id INTEGER,
        status TEXT NOT NULL DEFAULT 'waiting',
        matched_url TEXT,
        queue_id INTEGER,
        last_checked_at TEXT,
        last_message TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_upcoming_status ON upcoming_movies (status, release_date)",
    """
    CREATE TABLE IF NOT EXISTS upcoming_state (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS upcoming_media (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        media_type TEXT NOT NULL DEFAULT 'movie'
            CHECK(media_type IN ('movie','tv')),
        tmdb_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        original_title TEXT NOT NULL DEFAULT '',
        release_date TEXT NOT NULL DEFAULT '',
        release_year INTEGER NOT NULL DEFAULT 0,
        poster_path TEXT,
        overview TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT 'German Dub',
        provider TEXT NOT NULL DEFAULT 'VOE',
        custom_path_id INTEGER,
        status TEXT NOT NULL DEFAULT 'waiting',
        matched_url TEXT,
        queue_id INTEGER,
        last_checked_at TEXT,
        last_message TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        UNIQUE(media_type, tmdb_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_upcoming_media_status ON upcoming_media (status, release_date)",
)

# Columns added after the first release. Older databases get them via ALTER.
_MIGRATIONS = {
    "users": {
        "auth_method": "TEXT NOT NULL DEFAULT 'local'",
        "sso_subject": "TEXT",
        "sso_issuer": "TEXT",
    },
    "custom_paths": {"default_sites": "TEXT NOT NULL DEFAULT ''"},
    "download_queue": {
        "position": "INTEGER NOT NULL DEFAULT 0",
        "custom_path_id": "INTEGER",
        "source": "TEXT NOT NULL DEFAULT 'manual'",
        "captcha_url": "TEXT",
        "discord_user_id": "TEXT",
        "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
        "force_cancelled": "INTEGER NOT NULL DEFAULT 0",
        "pause_requested": "INTEGER NOT NULL DEFAULT 0",
        "paused_at": "TEXT",
        "paused_seconds": "INTEGER NOT NULL DEFAULT 0",
        "started_at": "TEXT",
        "active_provider": "TEXT",
        "subtitle_language": "TEXT NOT NULL DEFAULT 'none'",
        "media_kind": "TEXT NOT NULL DEFAULT 'video'",
        "source_site": "TEXT",
        "transfer_kind": "TEXT NOT NULL DEFAULT 'stream'",
        "current_bytes": "INTEGER NOT NULL DEFAULT 0",
        "total_bytes": "INTEGER NOT NULL DEFAULT 0",
        "payload_version": "INTEGER NOT NULL DEFAULT 1",
        "request_key": "TEXT",
        "not_before": "REAL NOT NULL DEFAULT 0",
    },
    "autosync_series": {"subtitle_language": "TEXT NOT NULL DEFAULT 'none'"},
}

_initialized = False


def init_db():
    """Create the schema and run column migrations. Safe to call repeatedly."""
    global _initialized
    if _initialized:
        return
    with session() as conn:
        for statement in _SCHEMA:
            conn.execute(statement)
        for table, columns in _MIGRATIONS.items():
            existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for column, spec in columns.items():
                if column not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
        conn.execute("UPDATE download_queue SET position = id WHERE position = 0")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_request_key ON download_queue(request_key) WHERE request_key IS NOT NULL"
        )
        # v5 stored movie-only watchlist rows in upcoming_movies. Copying with
        # the original id keeps every existing bookmark and queue relation.
        migrated = conn.execute(
            "SELECT value FROM upcoming_state WHERE key = 'v2_media_migrated'"
        ).fetchone()
        if not migrated:
            conn.execute(
                """
                INSERT OR IGNORE INTO upcoming_media
                    (id, media_type, tmdb_id, title, original_title, release_date,
                     release_year, poster_path, overview, language, provider,
                     custom_path_id, status, matched_url, queue_id,
                     last_checked_at, last_message, created_at)
                SELECT id, 'movie', tmdb_id, title, original_title, release_date,
                       release_year, poster_path, overview, language, provider,
                       custom_path_id, status, matched_url, queue_id,
                       last_checked_at, last_message, created_at
                FROM upcoming_movies
                """
            )
            conn.execute(
                "INSERT INTO upcoming_state(key, value) VALUES ('v2_media_migrated', datetime('now'))"
            )
        from .legacy_migration import restore_connector_integration

        restore_connector_integration(conn)
    _initialized = True
    _bootstrap_admin()


def _bootstrap_admin():
    """Create the admin account from env vars when the user table is empty."""
    if has_any_admin():
        return
    username = os.environ.get("H0MELAB_WEB_ADMIN_USER", "").strip()
    password = os.environ.get("H0MELAB_WEB_ADMIN_PASS", "").strip()
    if username and password:
        create_user(username, password, role="admin")
        logger.info("Created admin user '%s' from environment", username)


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
def has_any_admin():
    with session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin'"
        ).fetchone()
        return row["n"] > 0


def create_user(username, password, role="user"):
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
            (username, generate_password_hash(password), role),
        )
        return cur.lastrowid


def verify_user(username, password):
    with session() as conn:
        user = _row(
            conn,
            "SELECT * FROM users WHERE username = ? AND auth_method = 'local'",
            (username,),
        )
    if not user or not check_password_hash(user["password_hash"], password):
        return None
    return {"id": user["id"], "username": user["username"], "role": user["role"]}


def find_or_create_sso_user(
    subject, issuer, username, admin_user=None, admin_subject=None
):
    """Look up an SSO identity, creating the account on first login."""
    is_admin = bool(
        (admin_subject and admin_subject == subject)
        or (admin_user and admin_user == username)
    )
    with session() as conn:
        user = _row(
            conn,
            "SELECT * FROM users WHERE sso_issuer = ? AND sso_subject = ?",
            (issuer, subject),
        )
        if user:
            if is_admin and user["role"] != "admin":
                conn.execute(
                    "UPDATE users SET role = 'admin' WHERE id = ?", (user["id"],)
                )
                user["role"] = "admin"
            return {
                "id": user["id"],
                "username": user["username"],
                "role": user["role"],
            }

        # First login: make sure the display name does not collide.
        name = username
        suffix = 1
        while _row(conn, "SELECT id FROM users WHERE username = ?", (name,)):
            suffix += 1
            name = f"{username}-{suffix}"

        role = "admin" if is_admin or not has_any_admin() else "user"
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, role, auth_method, sso_subject, sso_issuer) "
            "VALUES (?, '', ?, 'sso', ?, ?)",
            (name, role, subject, issuer),
        )
        return {"id": cur.lastrowid, "username": name, "role": role}


def get_user(user_id):
    with session() as conn:
        return _row(
            conn,
            "SELECT id, username, role, auth_method FROM users WHERE id = ?",
            (user_id,),
        )


def list_users():
    with session() as conn:
        return _rows(
            conn,
            "SELECT id, username, role, auth_method, created_at FROM users ORDER BY id",
        )


def delete_user(user_id):
    with session() as conn:
        user = _row(conn, "SELECT role FROM users WHERE id = ?", (user_id,))
        if not user:
            return False, "User not found"
        if user["role"] == "admin" and _last_admin(conn):
            return False, "Cannot delete the last admin"
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return True, None


def update_user_role(user_id, role):
    if role not in ("admin", "user"):
        return False, "Invalid role"
    with session() as conn:
        user = _row(conn, "SELECT role FROM users WHERE id = ?", (user_id,))
        if not user:
            return False, "User not found"
        if user["role"] == "admin" and role != "admin" and _last_admin(conn):
            return False, "Cannot demote the last admin"
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    return True, None


def _last_admin(conn):
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM users WHERE role = 'admin'"
    ).fetchone()
    return row["n"] <= 1


# ---------------------------------------------------------------------------
# Custom paths
# ---------------------------------------------------------------------------
def get_custom_paths():
    with session() as conn:
        return _rows(conn, "SELECT * FROM custom_paths ORDER BY name COLLATE NOCASE")


def get_custom_path(path_id):
    if not path_id:
        return None
    with session() as conn:
        return _row(conn, "SELECT * FROM custom_paths WHERE id = ?", (path_id,))


def add_custom_path(name, path, default_sites=""):
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO custom_paths (name, path, default_sites) VALUES (?, ?, ?)",
            (name, path, default_sites),
        )
        return cur.lastrowid


def update_custom_path(path_id, name=None, path=None, default_sites=None):
    fields = {"name": name, "path": path, "default_sites": default_sites}
    fields = {k: v for k, v in fields.items() if v is not None}
    if not fields:
        return
    assignments = ", ".join(f"{k} = ?" for k in fields)
    with session() as conn:
        conn.execute(
            f"UPDATE custom_paths SET {assignments} WHERE id = ?",
            (*fields.values(), path_id),
        )


def remove_custom_path(path_id):
    with session() as conn:
        conn.execute("DELETE FROM custom_paths WHERE id = ?", (path_id,))


# ---------------------------------------------------------------------------
# Download queue
# ---------------------------------------------------------------------------
def add_to_queue(
    title,
    series_url,
    episodes,
    language,
    provider,
    subtitle_language="none",
    username=None,
    custom_path_id=None,
    source="manual",
    discord_user_id=None,
    media_kind="video",
    source_site=None,
    transfer_kind="stream",
    payload_version=1,
    request_key=None,
    active_request_key=False,
):
    with session() as conn:
        # BEGIN IMMEDIATE serializes the lookup and insert across worker processes.
        if request_key:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id,status FROM download_queue WHERE request_key = ?",
                (request_key,),
            ).fetchone()
            if existing:
                if active_request_key and existing["status"] in (
                    "completed",
                    "failed",
                    "cancelled",
                ):
                    conn.execute(
                        "UPDATE download_queue SET request_key=NULL WHERE id=?",
                        (existing["id"],),
                    )
                else:
                    return existing["id"]
        cur = conn.execute(
            "INSERT INTO download_queue "
            "(title, series_url, episodes, total_episodes, language, subtitle_language, provider, username, "
            " custom_path_id, source, discord_user_id, media_kind, source_site, transfer_kind, payload_version, request_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                title,
                series_url,
                json.dumps(episodes),
                len(episodes),
                language,
                subtitle_language,
                provider,
                username,
                custom_path_id,
                source,
                discord_user_id,
                media_kind,
                source_site,
                transfer_kind,
                payload_version,
                request_key,
            ),
        )
        queue_id = cur.lastrowid
        # position starts as the row id so new items land at the back
        conn.execute(
            "UPDATE download_queue SET position = ? WHERE id = ?", (queue_id, queue_id)
        )
        return queue_id


def list_upcoming_movies():
    with session() as conn:
        return _rows(conn, "SELECT * FROM upcoming_media ORDER BY release_date, id")


def get_upcoming_movie(movie_id):
    with session() as conn:
        row = conn.execute(
            "SELECT * FROM upcoming_media WHERE id = ?", (movie_id,)
        ).fetchone()
        return dict(row) if row else None


def add_upcoming_movie(
    movie, language="German Dub", provider="VOE", custom_path_id=None
):
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO upcoming_media (media_type,tmdb_id,title,original_title,release_date,release_year,poster_path,overview,language,provider,custom_path_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                movie.get("media_type", "movie"),
                movie["tmdb_id"],
                movie["title"],
                movie.get("original_title", ""),
                movie["release_date"],
                movie["release_year"],
                movie.get("poster_path"),
                movie.get("overview", ""),
                language,
                provider,
                custom_path_id,
            ),
        )
        return cur.lastrowid


def update_upcoming_movie(movie_id, **fields):
    allowed = {
        "status",
        "matched_url",
        "queue_id",
        "last_checked_at",
        "last_message",
        "language",
        "provider",
        "custom_path_id",
    }
    values = {key: value for key, value in fields.items() if key in allowed}
    if not values:
        return
    with session() as conn:
        conn.execute(
            f"UPDATE upcoming_media SET {', '.join(f'{key} = ?' for key in values)} WHERE id = ?",
            (*values.values(), movie_id),
        )


def delete_upcoming_movie(movie_id):
    with session() as conn:
        conn.execute("DELETE FROM upcoming_media WHERE id = ?", (movie_id,))


def upcoming_state_get(key):
    with session() as conn:
        row = conn.execute(
            "SELECT value FROM upcoming_state WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None


def upcoming_state_set(key, value):
    with session() as conn:
        conn.execute(
            "INSERT INTO upcoming_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def finish_upcoming_queue(queue_id, queue_status):
    status = "downloaded" if queue_status == "completed" else "error"
    message = (
        "Download completed" if status == "downloaded" else "Queued download failed"
    )
    with session() as conn:
        conn.execute(
            "UPDATE upcoming_media SET status = ?, last_message = ? WHERE queue_id = ?",
            (status, message, queue_id),
        )


# How long the item has been downloading, NULL until it starts. Both timestamps
# come from sqlite, so this stays right no matter what clock the browser has.
# strftime('%s') gives whole seconds, julianday would be a float that rounds down.
_DURATION_SQL = (
    "CASE WHEN started_at IS NULL THEN NULL ELSE MAX(0, "
    "CAST(strftime('%s', COALESCE(completed_at, 'now')) AS INTEGER) - "
    "CAST(strftime('%s', started_at) AS INTEGER) - paused_seconds - "
    "CASE WHEN paused_at IS NULL THEN 0 ELSE MAX(0, "
    "CAST(strftime('%s', COALESCE(completed_at, 'now')) AS INTEGER) - "
    "CAST(strftime('%s', paused_at) AS INTEGER)) END) END AS duration_seconds"
)


# What is downloading right now goes on top and stays there. Then what is
# waiting, in the order it will be worked through, so moving items still makes
# sense. Everything that is done sits underneath, newest first, because that is
# the one you just watched finish.
_QUEUE_ORDER = (
    "ORDER BY CASE WHEN status = 'running' THEN 0 "
    "WHEN status = 'queued' AND pause_requested = 0 THEN 1 "
    "WHEN status = 'queued' THEN 2 ELSE 3 END, "
    "CASE WHEN status IN ('running', 'queued') THEN position END ASC, "
    "completed_at DESC, id DESC"
)


def get_queue():
    with session() as conn:
        return _rows(
            conn,
            f"SELECT *, {_DURATION_SQL} FROM download_queue {_QUEUE_ORDER}",
        )


# Sort orders the queue page offers. "smart" is the default the list has always
# used; the rest are plain and always tiebreak on id so paging cannot repeat or
# drop a row when two rows share a timestamp.
_QUEUE_SORTS = {
    "smart": _QUEUE_ORDER,
    "newest": "ORDER BY created_at DESC, id DESC",
    "oldest": "ORDER BY created_at ASC, id ASC",
    "title": "ORDER BY title COLLATE NOCASE ASC, id ASC",
}

_QUEUE_STATUSES = ("queued", "running", "completed", "failed", "cancelled")

# Filters that are not a single status value.
_STATUS_GROUPS = {
    "active": ("queued", "running"),
    "finished": ("completed", "failed", "cancelled"),
}

# Everything except `episodes`, which is a JSON blob of every episode URL in the
# item. The list never shows it and it is by far the biggest column, so the page
# asks for the row without it.
_QUEUE_SLIM_COLUMNS = (
    "id, title, series_url, total_episodes, language, subtitle_language, provider, active_provider, "
    "username, status, "
    "position, current_episode, current_url, errors, custom_path_id, source, "
    "captcha_url, discord_user_id, cancel_requested, force_cancelled, "
    "pause_requested, paused_at, paused_seconds, current_bytes, total_bytes, "
    "created_at, started_at, completed_at"
)


# A title Fliks asked for by itself, until the pipeline knows what the sites have
# of it. Fliks' sweep asks for every season it misses episodes of, dozens at once,
# and most end here without a file. They are questions, not downloads: every real
# download goes first, and the queue page names them in one line and lists them
# once there is something to load, or once they wait for the user (paused for a
# review). A release picked by hand in Fliks has another key and is a download.
_FLIKS_CHECK = (
    "(source = 'seerr' AND COALESCE(request_key, '') LIKE 'fliks-plugin:%' "
    "AND total_episodes = 0 AND status IN ('queued', 'running') "
    "AND pause_requested = 0 AND cancel_requested = 0)"
)


def fliks_checks():
    """The titles Fliks asked for that are still being looked up, in queue order."""
    with session() as conn:
        return _rows(
            conn,
            f"SELECT title, COUNT(*) AS count FROM download_queue WHERE {_FLIKS_CHECK} "
            "GROUP BY title ORDER BY MIN(position), MIN(id)",
        )


def _queue_filter(status=None, search=None):
    """WHERE clause and params shared by the page query and its count."""
    clauses = [f"NOT {_FLIKS_CHECK}"]
    params = []

    if status:
        if status == "paused":
            clauses.append("status = 'queued' AND pause_requested = 1")
        elif status == "queued":
            clauses.append("status = 'queued' AND pause_requested = 0")
        else:
            wanted = _STATUS_GROUPS.get(status, (status,))
            clauses.append(f"status IN ({','.join('?' * len(wanted))})")
            params.extend(wanted)

    if search:
        clauses.append("title LIKE ? ESCAPE '\\'")
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")

    return f"WHERE {' AND '.join(clauses)}", params


def get_queue_page(status=None, search=None, sort="smart", limit=25, offset=0):
    """One page of the queue, plus how many rows the filter matches in total.

    The total is what the pager needs to know how many pages there are, and it
    has to be counted under the same filter, not the whole table.
    """
    order = _QUEUE_SORTS.get(sort or "smart", _QUEUE_ORDER)
    where, params = _queue_filter(status, search)
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    with session() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) AS n FROM download_queue {where}", params
        ).fetchone()["n"]
        items = _rows(
            conn,
            f"SELECT {_QUEUE_SLIM_COLUMNS}, {_DURATION_SQL} FROM download_queue "
            f"{where} {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
    return items, total


def queue_counts():
    """How many rows sit in each status, for the nav badge and the filter chips."""
    with session() as conn:
        rows = conn.execute(
            "SELECT status, pause_requested, COUNT(*) AS n FROM download_queue "
            f"WHERE NOT {_FLIKS_CHECK} GROUP BY status, pause_requested"
        ).fetchall()

    counts = {status: 0 for status in _QUEUE_STATUSES}
    counts["paused"] = 0
    for row in rows:
        if row["status"] == "queued" and row["pause_requested"]:
            counts["paused"] += row["n"]
        else:
            counts[row["status"]] += row["n"]
    counts["active"] = counts["queued"] + counts["running"] + counts["paused"]
    counts["finished"] = counts["completed"] + counts["failed"] + counts["cancelled"]
    counts["all"] = counts["active"] + counts["finished"]
    return counts


def is_series_queued_or_running(series_url):
    """Stops AutoSync queueing a series that is still working through the queue."""
    with session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM download_queue "
            "WHERE series_url = ? AND status IN ('queued','running')",
            (series_url,),
        ).fetchone()
        return row["n"] > 0


def is_copy_queued_or_running(series_url, language, custom_path_id=None):
    """Same, but for one copy of a series rather than the series as a whole.

    Someone can hold the same show twice, in two languages or two libraries, and
    each copy is downloaded separately. Blocking on the series alone would let
    the first copy queued in a run silence every other copy of it.
    """
    with session() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM download_queue "
            "WHERE series_url = ? AND language = ? "
            "AND custom_path_id IS ? AND status IN ('queued','running')",
            (series_url, language, custom_path_id),
        ).fetchone()
        return row["n"] > 0


def get_queue_item(queue_id):
    with session() as conn:
        return _row(conn, "SELECT * FROM download_queue WHERE id = ?", (queue_id,))


def get_running():
    with session() as conn:
        return _row(
            conn, "SELECT * FROM download_queue WHERE status = 'running' LIMIT 1"
        )


def get_next_queued():
    with session() as conn:
        return _row(
            conn,
            "SELECT * FROM download_queue WHERE status = 'queued' AND pause_requested = 0 AND not_before<=CAST(strftime('%s','now') AS REAL) "
            f"ORDER BY {_FLIKS_CHECK}, position ASC, id ASC LIMIT 1",
        )


def yield_to_download(queue_id):
    """Put a running Fliks check back when a real download waits; True if it was."""
    with session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return bool(
            conn.execute(
                "UPDATE download_queue SET status='queued',started_at=NULL "
                f"WHERE id=? AND status='running' AND {_FLIKS_CHECK} "
                "AND EXISTS (SELECT 1 FROM download_queue WHERE status='queued' "
                "AND pause_requested=0 AND not_before<=CAST(strftime('%s','now') AS REAL) "
                f"AND NOT {_FLIKS_CHECK})",
                (queue_id,),
            ).rowcount
        )


def claim_next_queued():
    """Serialize busy-check and claim across all connections/processes."""
    with session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM download_queue WHERE status='running' LIMIT 1"
        ).fetchone():
            return None
        item = _row(
            conn,
            "SELECT * FROM download_queue WHERE status='queued' AND pause_requested=0 AND not_before<=CAST(strftime('%s','now') AS REAL) "
            f"ORDER BY {_FLIKS_CHECK},position ASC,id ASC LIMIT 1",
        )
        if item is None:
            return None
        conn.execute(
            "UPDATE download_queue SET status='running',started_at=datetime('now'), "
            "completed_at=NULL WHERE id=?",
            (item["id"],),
        )
        return _row(conn, "SELECT * FROM download_queue WHERE id=?", (item["id"],))


def set_queue_status(queue_id, status):
    if status not in QUEUE_STATUSES:
        raise ValueError(f"Invalid queue status: {status}")
    done = status in ("completed", "failed", "cancelled")
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET status = ?, "
            "started_at = CASE WHEN ? THEN datetime('now') ELSE started_at END, "
            "completed_at = CASE WHEN ? THEN datetime('now') ELSE completed_at END "
            "WHERE id = ?",
            (status, 1 if status == "running" else 0, 1 if done else 0, queue_id),
        )


def update_queue_progress(queue_id, current_episode, current_url):
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET current_episode = ?, current_url = ? WHERE id = ?",
            (current_episode, current_url, queue_id),
        )


def update_queue_bytes(queue_id, current_bytes, total_bytes=0):
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET current_bytes = ?, total_bytes = ? WHERE id = ?",
            (max(0, int(current_bytes)), max(0, int(total_bytes or 0)), queue_id),
        )


def update_queue_provider(queue_id, provider):
    """Publish the provider currently serving a running queue item."""
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET active_provider = ? WHERE id = ?",
            (provider, queue_id),
        )


def update_queue_errors(queue_id, errors):
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET errors = ? WHERE id = ?",
            (json.dumps(errors), queue_id),
        )


def cancel_queue_item(queue_id, force=False):
    """Ask a download to stop.

    A running item keeps its status until the worker actually stops, so the
    episode being written finishes first. Force sets the flag the downloader
    polls, which kills ffmpeg mid episode. Nothing is running for a queued
    item, so that one is cancelled straight away.
    """
    with session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        item = _row(
            conn,
            "SELECT status, cancel_requested, pause_requested, source FROM download_queue WHERE id = ?",
            (queue_id,),
        )
        if not item:
            return False, "Item not found"
        if item["status"] not in ("queued", "running"):
            return False, "Only queued or running items can be cancelled"

        if item["status"] == "queued":
            conn.execute(
                "UPDATE download_queue SET status = 'cancelled', cancel_requested = 1, "
                "force_cancelled = ?, pause_requested = 0, "
                "paused_seconds = paused_seconds + CASE WHEN paused_at IS NULL THEN 0 "
                "ELSE MAX(0, CAST(strftime('%s', 'now') AS INTEGER) - "
                "CAST(strftime('%s', paused_at) AS INTEGER)) END, paused_at = NULL, "
                "completed_at = datetime('now') WHERE id = ?",
                (1 if force else 0, queue_id),
            )
        elif force:
            # Marked cancelled right away so it cannot sit in limbo when the
            # worker is stuck somewhere that never reads the flag. The flag
            # still kills ffmpeg, and the worker setting it again is harmless.
            conn.execute(
                "UPDATE download_queue SET status = 'cancelled', cancel_requested = 1, "
                "force_cancelled = 1, pause_requested = 0, paused_at = NULL, "
                "completed_at = datetime('now') WHERE id = ?",
                (queue_id,),
            )
        else:
            conn.execute(
                "UPDATE download_queue SET cancel_requested = 1, pause_requested = 0, "
                "paused_at = NULL WHERE id = ?",
                (queue_id,),
            )
        if item["source"] == "seerr" and (item["status"] == "queued" or force):
            conn.execute(
                "UPDATE seerr_requests SET status='cancelled',updated=? WHERE queue_id=?",
                (time.time(), queue_id),
            )
    return True, None


def is_queue_force_cancelled(queue_id):
    """Polled from the ffmpeg progress loop so a force cancel lands mid episode."""
    with session() as conn:
        row = _row(
            conn,
            "SELECT force_cancelled FROM download_queue WHERE id = ?",
            (queue_id,),
        )
    return bool(row and row["force_cancelled"])


def cancel_flags(queue_id):
    """Return (cancelled, force) for the running worker to poll."""
    with session() as conn:
        item = _row(
            conn,
            "SELECT cancel_requested, force_cancelled FROM download_queue WHERE id = ?",
            (queue_id,),
        )
    if not item:
        return False, False
    return bool(item["cancel_requested"]), bool(item["force_cancelled"])


def queue_control_flags(queue_id):
    """Return cancellation and pause flags for an active transfer."""
    with session() as conn:
        item = _row(
            conn,
            "SELECT cancel_requested, force_cancelled, pause_requested "
            "FROM download_queue WHERE id = ?",
            (queue_id,),
        )
    if not item:
        return False, False, False
    return (
        bool(item["cancel_requested"]),
        bool(item["force_cancelled"]),
        bool(item["pause_requested"]),
    )


def pause_queue_item(queue_id):
    """Pause a queued item now or ask a running transfer to stop resumably."""
    with session() as conn:
        item = _row(conn, "SELECT status FROM download_queue WHERE id = ?", (queue_id,))
        if not item:
            return False, "Item not found"
        if item["status"] not in ("queued", "running"):
            return False, "Only queued or running items can be paused"
        if item["status"] == "queued":
            conn.execute(
                "UPDATE download_queue SET pause_requested = 1, "
                "paused_at = COALESCE(paused_at, datetime('now')) WHERE id = ?",
                (queue_id,),
            )
        else:
            conn.execute(
                "UPDATE download_queue SET pause_requested = 1 WHERE id = ?",
                (queue_id,),
            )
    return True, None


def finish_pause(queue_id):
    """Commit the worker's transition from running to paused."""
    with session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute(
            "UPDATE download_queue SET status = 'queued', pause_requested = 1, "
            "paused_at = COALESCE(paused_at, datetime('now')), captcha_url = NULL, "
            "active_provider = NULL WHERE id = ? "
            "AND status IN ('queued','running') AND cancel_requested=0",
            (queue_id,),
        ).rowcount
        if not changed:
            return

        item = conn.execute(
            "SELECT source FROM download_queue WHERE id=?", (queue_id,)
        ).fetchone()
        if item and item["source"] == "seerr":
            conn.execute(
                "UPDATE seerr_requests SET status='paused',updated=? WHERE queue_id=?",
                (time.time(), queue_id),
            )


def resume_queue_item(queue_id):
    """Make a paused item claimable without discarding completed progress."""
    with session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        item = _row(
            conn,
            "SELECT status, pause_requested, source FROM download_queue WHERE id = ?",
            (queue_id,),
        )
        if not item:
            return False, "Item not found"
        if item["status"] != "queued" or not item["pause_requested"]:
            return False, "Only paused items can be resumed"
        conn.execute(
            "UPDATE download_queue SET pause_requested = 0, "
            "paused_seconds = paused_seconds + CASE WHEN paused_at IS NULL THEN 0 "
            "ELSE MAX(0, CAST(strftime('%s', 'now') AS INTEGER) - "
            "CAST(strftime('%s', paused_at) AS INTEGER)) END, paused_at = NULL "
            "WHERE id = ?",
            (queue_id,),
        )
        if item["source"] == "seerr":
            conn.execute(
                "UPDATE seerr_requests SET status='waiting',updated=? "
                "WHERE queue_id=? AND status='paused'",
                (time.time(), queue_id),
            )
    return True, None


def requeue_item(queue_id):
    with session() as conn:
        item = _row(conn, "SELECT status FROM download_queue WHERE id = ?", (queue_id,))
        if not item or item["status"] not in ("failed", "cancelled"):
            return False
        conn.execute(
            "UPDATE download_queue SET status = 'queued', errors = '[]', "
            "current_episode = 0, current_url = NULL, started_at = NULL, "
            "completed_at = NULL, cancel_requested = 0, force_cancelled = 0, "
            "pause_requested = 0, paused_at = NULL, paused_seconds = 0, "
            "captcha_url = NULL, active_provider = NULL WHERE id = ?",
            (queue_id,),
        )
    return True


def remove_from_queue(queue_id):
    with session() as conn:
        item = _row(conn, "SELECT status FROM download_queue WHERE id = ?", (queue_id,))
        if not item:
            return False, "Item not found"
        if item["status"] == "running":
            return False, "Cancel the item before removing it"
        conn.execute("DELETE FROM download_queue WHERE id = ?", (queue_id,))
    return True, None


def move_queue_item(queue_id, direction):
    """Swap a queued item with its neighbour so users can reorder the queue."""
    if direction not in ("up", "down"):
        return False, "direction must be 'up' or 'down'"
    with session() as conn:
        item = _row(
            conn,
            "SELECT id, position, status, pause_requested FROM download_queue WHERE id = ?",
            (queue_id,),
        )
        if not item:
            return False, "Item not found"
        if item["status"] != "queued" or item.get("pause_requested"):
            return False, "Only queued items can be moved"

        comparison, order = ("<", "DESC") if direction == "up" else (">", "ASC")
        neighbour = _row(
            conn,
            # Fliks' checks are not in the list, so an item never swaps with one.
            f"SELECT id, position FROM download_queue WHERE status = 'queued' "
            f"AND NOT {_FLIKS_CHECK} "
            f"AND position {comparison} ? ORDER BY position {order} LIMIT 1",
            (item["position"],),
        )
        if not neighbour:
            return False, "Already at the end of the queue"

        conn.execute(
            "UPDATE download_queue SET position = ? WHERE id = ?",
            (neighbour["position"], item["id"]),
        )
        conn.execute(
            "UPDATE download_queue SET position = ? WHERE id = ?",
            (item["position"], neighbour["id"]),
        )
    return True, None


def clear_completed():
    with session() as conn:
        conn.execute(
            "DELETE FROM download_queue WHERE status IN ('completed','failed','cancelled')"
        )


@contextmanager
def worker_ownership():
    """Hold the sole worker lease until close/process death, not a wall-clock TTL.

    The lock file is deliberately never unlinked: replacing its inode would let
    a second process acquire a different lock for the same database.
    """
    lock_path = Path(DB_PATH).resolve().with_suffix(".worker.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    acquired = False
    try:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError:
            pass
        yield acquired
    finally:
        if acquired:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def reset_stale_running():
    """Recover only when no other process owns the download worker."""
    with worker_ownership() as acquired:
        if not acquired:
            return False
        _reset_stale_running_owned()
        return True


def _reset_stale_running_owned():
    """Requeue items left 'running' by a previous process that died."""
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET status='cancelled', completed_at=datetime('now'), "
            "captcha_url=NULL WHERE status='running' AND (cancel_requested=1 OR force_cancelled=1)"
        )
        # Request state must agree even when the process died before finish().
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "seerr_requests" in tables:
            conn.execute(
                "UPDATE seerr_requests SET status='cancelled',updated=? WHERE queue_id IN "
                "(SELECT id FROM download_queue WHERE source='seerr' AND status='cancelled')",
                (time.time(),),
            )
        if "seerr_requests" in tables:
            conn.execute(
                "UPDATE seerr_requests SET status=CASE WHEN queue_id IN "
                "(SELECT id FROM download_queue WHERE pause_requested=1) THEN 'paused' ELSE 'waiting' END, "
                "updated=? WHERE queue_id IN "
                "(SELECT id FROM download_queue WHERE source='seerr' AND status='running') "
                "AND status IN ('received','waiting','checking','downloading','paused')",
                (time.time(),),
            )
        conn.execute(
            "UPDATE download_queue SET status = 'queued', captcha_url = NULL, "
            "paused_at = COALESCE(paused_at, datetime('now')) "
            "WHERE status = 'running' AND pause_requested = 1"
        )
        conn.execute(
            "UPDATE download_queue SET status = 'queued', captcha_url = NULL, "
            "started_at = NULL, cancel_requested = 0, force_cancelled = 0 "
            "WHERE status = 'running'"
        )
        conn.execute("UPDATE download_queue SET captcha_url = NULL")


def set_captcha_url(queue_id, url):
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET captcha_url = ? WHERE id = ?", (url, queue_id)
        )


def clear_captcha_url(queue_id):
    with session() as conn:
        conn.execute(
            "UPDATE download_queue SET captcha_url = NULL WHERE id = ?", (queue_id,)
        )


# ---------------------------------------------------------------------------
# AutoSync
# ---------------------------------------------------------------------------
def get_autosync_series():
    """Every explicitly tracked series, including a friendly path label."""
    with session() as conn:
        return _rows(
            conn,
            "SELECT s.*, p.name AS custom_path_name "
            "FROM autosync_series AS s "
            "LEFT JOIN custom_paths AS p ON p.id = s.custom_path_id "
            "ORDER BY s.title COLLATE NOCASE, s.language COLLATE NOCASE, s.id",
        )


def get_autosync_series_item(series_id):
    with session() as conn:
        return _row(
            conn,
            "SELECT s.*, p.name AS custom_path_name "
            "FROM autosync_series AS s "
            "LEFT JOIN custom_paths AS p ON p.id = s.custom_path_id "
            "WHERE s.id = ?",
            (series_id,),
        )


def find_autosync_series(series_url, language, custom_path_id=None):
    """Find the subscription represented by one modal checkbox."""
    with session() as conn:
        return _row(
            conn,
            "SELECT s.*, p.name AS custom_path_name "
            "FROM autosync_series AS s "
            "LEFT JOIN custom_paths AS p ON p.id = s.custom_path_id "
            "WHERE s.series_url = ? AND s.language = ? "
            "AND s.custom_path_id IS ?",
            (series_url, language, custom_path_id),
        )


def add_autosync_series(
    *,
    series_url,
    site,
    title,
    language,
    provider,
    subtitle_language="none",
    custom_path_id=None,
    baseline_episodes=None,
):
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO autosync_series "
            "(series_url, site, title, language, subtitle_language, provider, custom_path_id, "
            " baseline_episodes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                series_url,
                site,
                title,
                language,
                subtitle_language,
                provider,
                custom_path_id,
                json.dumps(baseline_episodes or []),
            ),
        )
        return cur.lastrowid


def update_autosync_series(series_id, **values):
    allowed = {
        "language",
        "provider",
        "subtitle_language",
        "custom_path_id",
        "baseline_episodes",
        "enabled",
        "last_checked_at",
        "last_error",
        "title",
    }
    fields = []
    params = []
    for key, value in values.items():
        if key not in allowed:
            raise ValueError(f"Unsupported Auto-Sync field: {key}")
        fields.append(f"{key} = ?")
        params.append(json.dumps(value) if key == "baseline_episodes" else value)
    if not fields:
        return False
    params.append(series_id)
    with session() as conn:
        cur = conn.execute(
            f"UPDATE autosync_series SET {', '.join(fields)} WHERE id = ?",
            params,
        )
        return cur.rowcount > 0


def remove_autosync_series(series_id):
    with session() as conn:
        cur = conn.execute("DELETE FROM autosync_series WHERE id = ?", (series_id,))
        return cur.rowcount > 0


def get_autosync_exclusions():
    with session() as conn:
        return _rows(
            conn, "SELECT * FROM autosync_exclusions ORDER BY title COLLATE NOCASE"
        )


def excluded_series_urls():
    with session() as conn:
        rows = conn.execute("SELECT series_url FROM autosync_exclusions").fetchall()
        return {row["series_url"] for row in rows}


def is_autosync_excluded(series_url):
    with session() as conn:
        return (
            _row(
                conn,
                "SELECT id FROM autosync_exclusions WHERE series_url = ?",
                (series_url,),
            )
            is not None
        )


def add_autosync_exclusion(series_url, title=""):
    with session() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO autosync_exclusions (series_url, title) VALUES (?, ?)",
            (series_url, title),
        )


def remove_autosync_exclusion(series_url=None, exclusion_id=None):
    with session() as conn:
        if exclusion_id is not None:
            conn.execute(
                "DELETE FROM autosync_exclusions WHERE id = ?", (exclusion_id,)
            )
        elif series_url is not None:
            conn.execute(
                "DELETE FROM autosync_exclusions WHERE series_url = ?", (series_url,)
            )


def get_autosync_state():
    with session() as conn:
        rows = conn.execute("SELECT key, value FROM autosync_state").fetchall()
        return {row["key"]: row["value"] for row in rows}


def set_autosync_state(**values):
    with session() as conn:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO autosync_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, None if value is None else str(value)),
            )


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------
# Only the hash is stored, so a leaked database does not hand out working keys.
def create_api_key(name, key_hash, prefix, scope, created_by=None, expires_days=None):
    # Expiry is computed by sqlite so it matches the datetime('now') check below
    offset = f"+{int(expires_days)} days" if expires_days else None
    with session() as conn:
        cur = conn.execute(
            "INSERT INTO api_keys (name, key_hash, prefix, scope, created_by, expires_at) "
            "VALUES (?, ?, ?, ?, ?, "
            "CASE WHEN ? IS NULL THEN NULL ELSE datetime('now', ?) END)",
            (name, key_hash, prefix, scope, created_by, offset, offset),
        )
        return cur.lastrowid


def list_api_keys():
    with session() as conn:
        return _rows(
            conn,
            "SELECT id, name, prefix, scope, created_by, created_at, last_used_at, "
            "expires_at, (expires_at IS NOT NULL AND expires_at <= datetime('now')) "
            "AS expired FROM api_keys ORDER BY id",
        )


def verify_api_key(key_hash):
    with session() as conn:
        return _row(
            conn,
            "SELECT id, name, scope FROM api_keys WHERE key_hash = ? "
            "AND (expires_at IS NULL OR expires_at > datetime('now'))",
            (key_hash,),
        )


def touch_api_key(key_id):
    """Record usage. Runs on every API call, so it writes once a minute at most."""
    with session() as conn:
        conn.execute(
            "UPDATE api_keys SET last_used_at = datetime('now') WHERE id = ? AND "
            "(last_used_at IS NULL OR last_used_at < datetime('now', '-60 seconds'))",
            (key_id,),
        )


def delete_api_key(key_id):
    with session() as conn:
        cur = conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
        return cur.rowcount > 0
