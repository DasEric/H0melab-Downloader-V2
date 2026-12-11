"""TMDB-bound output layout and identity receipts; existing files never overwritten."""

import glob
import os
import re
import shutil
import time
from pathlib import Path

from ..logger import get_logger
from . import db, media_files, media_targets, seerr
from .seerr_matching import IdentityReviewRequired
from .video_library import safe_component

logger = get_logger(__name__)

VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".webm"}
# `S01E05` as Fliks reads it from a file name; a range keeps only its first episode.
EPISODE_NAME = re.compile(
    r"(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?![0-9])", re.IGNORECASE
)
MAX_FOLDER_DEPTH = 3
MAX_FOLDER_FILES = 5000
MAX_ROOT_ENTRIES = 20000
SIDECAR_SUFFIXES = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".nfo"}
# `Title (2019) [imdbid-tt123]` as the downloader and other tools name folders.
FOLDER_TAG = re.compile(r"\s*\[(imdbid|tmdbid|tvdbid)-([^\]]*)\]", re.IGNORECASE)
FOLDER_YEAR = re.compile(r"\s*\((\d{4})\)\s*$")


def folder(identity):
    with db.session() as conn:
        seerr.schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT folder FROM seerr_media WHERE media_type=? AND tmdb_id=?",
            (identity["media_type"], identity["tmdb_id"]),
        ).fetchone()
        if old:
            return old[0]
        name = safe_component(identity["title"], "", max_length=100)
        if not name:
            raise ValueError("Verified title has no usable filename")
        if identity["media_type"] == "movie" and identity.get("release_year"):
            name += f" ({identity['release_year']})"
        collision = conn.execute(
            "SELECT tmdb_id FROM seerr_media WHERE media_type=? AND folder=?",
            (identity["media_type"], name),
        ).fetchone()
        if collision:
            name += f" [tmdbid-{identity['tmdb_id']}]"
        conn.execute(
            "INSERT INTO seerr_media(media_type,tmdb_id,imdb_id,folder) VALUES (?,?,?,?)",
            (
                identity["media_type"],
                identity["tmdb_id"],
                identity.get("imdb_id"),
                name,
            ),
        )
        return name


def own_folder(identity):
    """True when the movie was bound to a folder of its own (a Fliks request)."""
    with db.session() as conn:
        seerr.schema(conn)
        row = conn.execute(
            "SELECT own_folder FROM seerr_media WHERE media_type=? AND tmdb_id=?",
            (identity["media_type"], identity["tmdb_id"]),
        ).fetchone()
    return bool(row and row[0])


def bound_folder(identity):
    """The folder bound to this title, or None; never binds one."""
    with db.session() as conn:
        seerr.schema(conn)
        row = conn.execute(
            "SELECT folder FROM seerr_media WHERE media_type=? AND tmdb_id=?",
            (identity["media_type"], identity["tmdb_id"]),
        ).fetchone()
    return row[0] if row else None


def _videos(root, directory):
    """Video files below the title's folder, without links, at most three levels deep."""
    root, directory = Path(root), Path(directory)
    try:
        media_files.checked_path(root, directory / "probe")
    except ValueError:
        return []
    if not directory.is_dir():
        return []
    found = []
    for current, folders, files in os.walk(directory, followlinks=False):
        depth = len(Path(current).relative_to(directory).parts)
        folders[:] = sorted(folders) if depth < MAX_FOLDER_DEPTH else []
        for name in sorted(files):
            if Path(name).suffix.lower() not in VIDEO_SUFFIXES:
                continue
            try:
                path = media_files.checked_path(root, Path(current) / name)
                if path.stat().st_size > 0:
                    found.append(path)
            except (OSError, ValueError):
                continue
            if len(found) >= MAX_FOLDER_FILES:
                return found
    return found


def adopt_existing(root, identity, seasons, payload, episodes=None):
    """Count what a Fliks title already has as done, so only what is missing loads.

    Three sources, all bound to this one title:
    - files in Fliks' folder for it, recognised by their `S01E05` the way Fliks
      reads them, whatever their full name;
    - the episodes Fliks itself reports as held, wherever their files live;
    - files in an older folder of the same title (an earlier download with the
      downloader's own layout, a language folder, another download root). Fliks
      only sees its own folder, so these are moved into it under the name the
      downloader gives a new file there.
    Other requests keep the strict rule: an unknown file at the target stops for
    a review. `episodes` maps (season, episode) to TMDB's episode (name,
    air_date) for the file names. Returns how many files were adopted.
    """
    media_id = payload.get("fliks_media_id")
    if payload.get("source") != "fliks" or not media_id:
        return 0
    adopted = 0
    name = bound_folder(identity)
    if name:
        adopted = _adopt_folder(root, Path(root) / name, identity, seasons)
    _remember_fliks_files(identity, media_id)
    if name and identity["media_type"] == "tv":
        adopted += _move_from_older_folders(
            root, Path(root) / name, identity, seasons, episodes or {}
        )
    return adopted


def _folder_matches(name, identity):
    """True when a folder name names this title; ids win over the title text."""
    from .seerr_matching import _aliases, _text

    tags = {kind.lower(): value.strip() for kind, value in FOLDER_TAG.findall(name)}
    if "tmdbid" in tags:
        return tags["tmdbid"] == str(identity["tmdb_id"])
    if "imdbid" in tags:
        return bool(identity.get("imdb_id")) and tags["imdbid"] == identity["imdb_id"]
    if tags:
        return False  # an id we cannot check
    rest = FOLDER_TAG.sub("", name).strip()
    year = FOLDER_YEAR.search(rest)
    if year:
        wanted = identity.get("release_year")
        if not isinstance(wanted, int) or abs(int(year.group(1)) - wanted) > 1:
            return False
        rest = rest[: year.start()]
        titles = _aliases(identity)
    else:
        # Without a year only the main titles count, not every alternative one.
        titles = {
            _text(identity.get(field)) for field in ("title", "original_title")
        } - {""}
    return bool(_text(rest)) and _text(rest) in titles


def _older_folders(target_root, own, identity):
    """Folders of this title outside Fliks' one, in every place downloads went."""
    from . import paths

    bases = []
    for root in [Path(target_root)] + [
        Path(root) for _name, _id, root in paths.download_roots()
    ]:
        bases.append(root)
        bases.extend(root / folder for folder in paths.ALL_LANG_FOLDERS)
    with db.session() as conn:
        seerr.schema(conn)
        others = {
            row[0]
            for row in conn.execute(
                "SELECT folder FROM seerr_media WHERE media_type=? AND tmdb_id!=?",
                (identity["media_type"], identity["tmdb_id"]),
            )
        }
    found, seen = [], set()
    own_key = os.path.normcase(str(Path(own).absolute()))
    for base in bases:
        key = os.path.normcase(str(base.absolute()))
        if key in seen:
            continue
        seen.add(key)
        try:
            entries = sorted(base.iterdir())[:MAX_ROOT_ENTRIES]
        except OSError:
            continue
        for folder in entries:
            folder_key = os.path.normcase(str(folder.absolute()))
            if (
                folder_key == own_key
                or folder_key in seen
                or folder.name in others  # bound to another title
                or folder.is_symlink()
                or not folder.is_dir()
                or not _folder_matches(folder.name, identity)
            ):
                continue
            seen.add(folder_key)
            found.append((base, folder))
    return found


def _move_from_older_folders(target_root, own, identity, seasons, episodes):
    moved = 0
    for base, folder in _older_folders(target_root, own, identity):
        for path in _videos(base, folder):
            match = EPISODE_NAME.search(path.name)
            if not match:
                continue
            season, number = int(match.group(1)), int(match.group(2))
            if season not in seasons or number < 1:
                continue
            tmdb_episode = episodes.get((season, number)) or {}
            entry = {
                "_seerr_identity": identity,
                "season": season,
                "episode": number,
                "episode_title": tmdb_episode.get("name") or "",
                "air_date": tmdb_episode.get("air_date") or "",
            }
            if existing(entry):
                continue
            if _move_in(entry, path):
                moved += 1
        _drop_empty(folder)
    return moved


def _move_in(entry, source):
    """Move an older file of this episode into Fliks' folder; never over a file."""
    extension = source.suffix.lstrip(".").lower()
    try:
        _root, target = output(entry, extension)
        with media_files.file_operation(target):
            if target.exists():
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            record(entry, target)
    except (OSError, ValueError) as exc:
        logger.warning("Could not move %s into the Fliks folder: %s", source, exc)
        return False
    for sidecar in sorted(source.parent.glob(glob.escape(source.stem) + ".*")):
        if sidecar.suffix.lower() not in SIDECAR_SUFFIXES or not sidecar.is_file():
            continue
        destination = target.with_name(target.stem + sidecar.name[len(source.stem) :])
        if destination.exists():
            continue
        try:
            shutil.move(str(sidecar), str(destination))
        except OSError:
            continue
    _forget_output(source, target)
    logger.info("Moved into the Fliks folder: %s -> %s", source, target)
    return True


def _forget_output(source, target):
    """The downloader's own registry follows the file to its new place."""
    with db.session() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='video_outputs'"
        ).fetchone():
            return
        conn.execute(
            "UPDATE OR IGNORE video_outputs SET path=? WHERE path=?",
            (
                os.path.normcase(str(Path(target).absolute())),
                os.path.normcase(str(Path(source).absolute())),
            ),
        )


def _drop_empty(folder):
    """Remove folders the moves left empty, the title's old folder last."""
    for current, _folders, _files in sorted(
        os.walk(folder, followlinks=False), key=lambda row: -len(row[0])
    ):
        try:
            os.rmdir(current)
        except OSError:
            continue  # not empty, or not ours to remove


def _adopt_folder(root, directory, identity, seasons):
    movie = identity["media_type"] == "movie"
    if movie and not own_folder(identity):
        return 0  # a movie without a folder of its own is one exact file name
    files = _videos(root, directory)
    if movie:
        entry = {"_seerr_identity": identity, "season": 0, "episode": 0}
        if not files or existing(entry):
            return 0
        return int(_adopt(entry, max(files, key=lambda path: path.stat().st_size)))
    adopted = 0
    for path in files:
        match = EPISODE_NAME.search(path.name)
        if not match:
            continue
        season, number = int(match.group(1)), int(match.group(2))
        if season not in seasons or number < 1:
            continue
        entry = {"_seerr_identity": identity, "season": season, "episode": number}
        if not existing(entry) and _adopt(entry, path):
            adopted += 1
    return adopted


def _adopt(entry, path):
    try:
        record(entry, path)
    except (OSError, ValueError):
        return False
    logger.info(
        "Already present, not downloaded again: S%02dE%02d %s",
        entry["season"],
        entry["episode"],
        path.name,
    )
    return True


def _remember_fliks_files(identity, media_id):
    from . import fliks

    try:
        held = fliks.files_held(media_id, identity["media_type"])
    except fliks.FliksError as exc:
        # Without an answer the last known list stands; the folder check still ran.
        logger.warning("Fliks file list of media #%s unknown: %s", media_id, exc)
        return
    kind, tmdb_id = identity["media_type"], identity["tmdb_id"]
    with db.session() as conn:
        seerr.schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM seerr_fliks_files WHERE media_type=? AND tmdb_id=?",
            (kind, tmdb_id),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO seerr_fliks_files VALUES (?,?,?,?)",
            [(kind, tmdb_id, season, episode) for season, episode in sorted(held)],
        )


def output(entry, extension):
    identity = entry["_seerr_identity"]
    if not isinstance(extension, str) or not extension.isalnum() or len(extension) > 8:
        raise ValueError("Invalid video file extension")
    target = media_targets.resolve(
        "movie" if identity["media_type"] == "movie" else "series"
    )
    if not target:
        raise ValueError("Media destinations are not configured")
    root = target[1]
    name = folder(identity)
    fliks_name = _fliks_name(entry, name)
    if fliks_name is not None:
        path = root / name / f"{fliks_name}.{extension}"
    elif identity["media_type"] == "movie":
        path = root / (name + "." + extension)
        if own_folder(identity):
            path = root / name / (name + "." + extension)
    else:
        path = (
            root
            / name
            / f"Season {entry['season']:02d}"
            / f"{name} S{entry['season']:02d}E{entry['episode']:02d}.{extension}"
        )
    return root, media_files.checked_path(root, path)


def _fliks_name(entry, name):
    """`Season 01/<file>` (series) or `<file>` (movie) in Fliks' naming, else None.

    Only for a title bound to Fliks' folder and with the option on; a name the
    formats leave empty falls back to the downloader's own layout.
    """
    from . import fliks, fliks_naming

    identity = entry["_seerr_identity"]
    if not (fliks.naming_enabled() and own_folder(identity)):
        return None
    formats = fliks.naming_formats()
    if identity["media_type"] == "movie":
        file_name = fliks_naming.movie_file(
            formats["naming_movie_format"],
            identity["title"],
            identity.get("original_title") or "",
            identity.get("release_year"),
            identity.get("tmdb_id"),
        )
        parts = [file_name]
    else:
        file_name = fliks_naming.series_file(
            formats["naming_series_format"],
            identity["title"],
            entry["season"],
            entry["episode"],
            entry.get("episode_title") or "",
            entry.get("air_date") or "",
        )
        season = fliks_naming.season_folder(
            formats["naming_season_folder_format"], entry["season"]
        )
        parts = [season, file_name] if season else [file_name]
    parts = [safe_component(part, "", max_length=180) for part in parts]
    if not all(parts):
        return None
    return "/".join(parts)


def key(entry):
    identity = entry["_seerr_identity"]
    return (
        identity["media_type"],
        identity["tmdb_id"],
        entry["season"],
        entry["episode"],
    )


def existing(entry):
    with db.session() as conn:
        seerr.schema(conn)
        rows = conn.execute(
            "SELECT * FROM seerr_files WHERE media_type=? AND tmdb_id=? AND season=? AND episode=?",
            key(entry),
        ).fetchall()
    for row in rows:
        path = Path(row["path"])
        try:
            path = media_files.checked_path(path.parent, path)
            stat = path.stat()
            if (
                stat.st_size == row["size"]
                and stat.st_mtime_ns == row["mtime_ns"]
                and stat.st_size > 0
            ):
                return path
        except (OSError, ValueError):
            continue
    with db.session() as conn:
        held = conn.execute(
            "SELECT 1 FROM seerr_fliks_files WHERE media_type=? AND tmdb_id=? "
            "AND season=? AND episode=?",
            key(entry),
        ).fetchone()
    # Fliks holds this one already, wherever its file lives: never load it again.
    return True if held else None


def record(entry, path):
    path = media_files.checked_path(Path(path).parent, path)
    stat = path.stat()
    if not path.is_file() or stat.st_size <= 0:
        raise ValueError("Download did not produce a finished media file")
    with db.session() as conn:
        seerr.schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO seerr_files VALUES (?,?,?,?,?,?,?)",
            (*key(entry), str(path), stat.st_size, stat.st_mtime_ns),
        )


def download(item, entry, episode, *, source_request=None):
    identity = entry["_seerr_identity"]
    from . import video_library

    fresh = video_library.identity_for_episode(episode, entry["url"])
    expected_kind = "movie" if identity["media_type"] == "movie" else "series"
    if not fresh or fresh.get("media_type") != expected_kind:
        raise IdentityReviewRequired(
            "Provider media type is not confirmed before download"
        )
    if expected_kind == "series" and any(
        fresh.get(k) != entry.get("source_" + k, entry[k])
        for k in ("season", "episode")
    ):
        raise IdentityReviewRequired(
            "Provider episode numbering changed before download"
        )
    for field, attributes in (
        ("tmdb_id", ("tmdb_id",)),
        ("imdb_id", ("imdb_id", "imdb")),
    ):
        for attribute in attributes:
            value = getattr(episode, attribute, None)
            if value not in (None, "") and value != identity.get(field):
                raise IdentityReviewRequired(
                    "Provider external identity changed before download"
                )
    # A proven existing copy remains available even after destination changes;
    # no media is moved and no redundant copy is downloaded.
    if existing(entry):
        return True
    from . import seerr_matching

    request = seerr.get_request(queue_id=item["id"])
    request = source_request or request
    seerr_matching.revalidate_selection(identity, request)
    if expected_kind == "series":
        seerr_matching.revalidate_episode_source(identity, request, entry)
    from .seerr_processing import stopped

    if stopped(item):
        return None
    root, path = output(entry, getattr(episode, "_file_extension", "mkv") or "mkv")
    episode._seerr_output = path
    episode.selected_path = str(root)
    with media_files.file_operation(path):
        if existing(entry):
            return True
        if path.exists():
            raise IdentityReviewRequired(
                "Existing output has no matching identity receipt; manual review required"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        episode.download()
        if episode._episode_path != path:
            raise ValueError("Provider changed the verified output path")
        record(entry, path)
    request = seerr.get_request(queue_id=item["id"])
    seerr.notify(
        request["request_id"],
        f"episode_completed:{entry['season']}:{entry['episode']}",
        identity["title"],
    )
    return False


def finish(item, status, all_existing=False):
    request = seerr.get_request(queue_id=item["id"])
    final = "already_present" if status == "completed" and all_existing else status
    details = ""
    if status == "completed" and request["episode_review"].get("pending"):
        final = "partial"
        details = "Verified episodes finished; outstanding episodes require a later retry or manual review"
    if status == "failed":
        details = "One or more downloads failed; completed identity receipts are retained for retry"
    with db.session() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT status,force_cancelled FROM download_queue WHERE id=?",
            (item["id"],),
        ).fetchone()
        if current is None:
            return
        if current["status"] == "cancelled" or current["force_cancelled"]:
            status = final = "cancelled"
            details = ""
        conn.execute(
            "UPDATE download_queue SET status=?,pause_requested=?,"
            "completed_at=CASE WHEN ? THEN NULL ELSE datetime('now') END WHERE id=?",
            (
                "queued" if final == "partial" else status,
                int(final == "partial"),
                int(final == "partial"),
                item["id"],
            ),
        )
        conn.execute(
            "UPDATE seerr_requests SET status=?,error=?,updated=? WHERE request_id=?",
            (final, details, time.time(), request["request_id"]),
        )
    seerr.notify(request["request_id"], final, item["title"])
    if final in ("completed", "already_present", "partial"):
        from . import fliks

        fliks.after_finish(item)
