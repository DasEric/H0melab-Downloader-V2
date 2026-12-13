"""Renumber a series' older files the way Fliks counts its episodes (TMDB).

Fliks reads `S03E17` from a file name and looks that episode up on TMDB. Files
from another source often count differently: One Piece on TMDB numbers its
episodes through all seasons (season 3 is episodes 78-91), while most files
count from 1 in every season; other series split their seasons differently, so
a file's number points to another episode. Fliks then misses episodes the
library has, and its sweep asks the downloader for them again and again.

This module only proposes what it can tell for sure, and changes nothing until
the user confirms the preview:
- a file whose episode title (in the file name) names exactly one TMDB episode,
  in German or English, gets that episode's number;
- a file whose number TMDB does not have, in a season TMDB numbers through
  (first episode above 1, no gaps), gets its place in that season: the ninth
  file of One Piece season 2 becomes episode 70.
Every other file keeps its name. Only the `SxxEyy` in a name changes (and the
season folder, when the season does): titles and quality tags stay. Nothing is
deleted or overwritten; afterwards Fliks rescans the series.
"""

import glob
import hashlib
import json
import os
import re
import shutil
from pathlib import Path

from ..logger import get_logger
from . import (
    db,
    fliks,
    fliks_naming,
    media_files,
    media_targets,
    seerr,
    seerr_files,
    tmdb,
)
from .fliks_catalog import norm

logger = get_logger(__name__)

# `S03E17` like Fliks reads it; four digits for long anime (One Piece E1156).
EPISODE = re.compile(
    r"(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,4})(?![0-9])", re.IGNORECASE
)
SEASON_FOLDER = re.compile(r"^(?:season|staffel|s)[ ._-]*(\d{1,3})$", re.IGNORECASE)
QUALITY = re.compile(
    r"(?<![a-z0-9])(?:hdtv|web-?dl|webrip|blu-?ray|bdrip|brrip|dvd(?:rip)?|sdtv|"
    r"raw-hd|unknown|\d{3,4}p)(?![a-z]).*$",
    re.IGNORECASE,
)
TAG = re.compile(r"\[[^\]]*\]")
# TMDB's stand-in names ("Episode 5", "Folge 5") say nothing about the episode.
GENERIC = re.compile(r"^(?:episode|episodio|folge)\s*\d+$")
STAGE = ".h0melab-renumber-"


class RenumberError(ValueError):
    pass


def _file_title(name, match):
    """The episode title after `SxxEyy` in a file name, compared like titles are."""
    rest = TAG.sub(" ", Path(name).stem[match.end() :]).strip(" ._-")
    return norm(QUALITY.sub("", rest))


def _series(media_id):
    """(Fliks' title, TMDB id, library root, series folder) of one Fliks series."""
    details = fliks.media_details(media_id)
    tmdb_id = details.get("tmdbId")
    if type(tmdb_id) is not int or tmdb_id <= 0:
        raise RenumberError("Fliks knows no TMDB id for this series")
    folder = fliks._folder(details.get("folderName"))
    if not folder:
        raise RenumberError("Fliks gives this series no usable folder")
    target = media_targets.resolve("series")
    if not target:
        raise RenumberError("The series destination is not configured")
    root = Path(target[1])
    directory = root / folder
    if directory.is_symlink() or not directory.is_dir():
        raise RenumberError(f"The folder {folder} is not in the series destination")
    title = details.get("title") if isinstance(details.get("title"), str) else folder
    return title, tmdb_id, root, directory


def _episodes(tmdb_id):
    """{(season, episode): {"name", "titles"}} for every season TMDB lists."""
    identity = tmdb.identity_details("tv", tmdb_id)
    slots = {}
    for row in identity["seasons"]:
        number = row["season_number"]
        for language in ("de-DE", "en-US"):
            for episode in tmdb.season_details(tmdb_id, number, language)["episodes"]:
                slot = slots.setdefault(
                    (number, episode["episode_number"]), {"name": "", "titles": set()}
                )
                name = (
                    episode.get("name") if isinstance(episode.get("name"), str) else ""
                )
                slot["name"] = slot["name"] or name
                if norm(name) and not GENERIC.match(norm(name)):
                    slot["titles"].add(norm(name))
    return slots


def _through_numbered(slots):
    """{season: first episode} of seasons TMDB numbers through the whole series."""
    numbers = {}
    for season, episode in slots:
        numbers.setdefault(season, []).append(episode)
    return {
        season: (min(found), len(found))
        for season, found in numbers.items()
        if min(found) > 1 and max(found) - min(found) + 1 == len(found)
    }


def _season_folder(season):
    name = fliks_naming.season_folder(
        fliks.naming_formats()["naming_season_folder_format"], season
    )
    return name or f"Season {season:02d}"


def _new_path(directory, path, match, season, episode):
    name = path.name
    name = (
        name[: match.start(1)]
        + f"{season:02d}"
        + name[match.end(1) : match.start(2)]
        + f"{episode:02d}"
        + name[match.end(2) :]
    )
    parent = path.parent
    old_season = int(match.group(1))
    folder = SEASON_FOLDER.match(parent.name)
    if (
        season != old_season
        and parent != directory
        and folder
        and int(folder.group(1)) == old_season
    ):
        parent = parent.parent / _season_folder(season)
    return parent / name


def _relative(directory, path):
    return path.relative_to(directory).as_posix()


def plan(media_id):
    """What renaming would do for one Fliks series; changes nothing."""
    title, tmdb_id, root, directory = _series(media_id)
    slots = _episodes(tmdb_id)
    by_title = {}
    for slot, episode in slots.items():
        for name in episode["titles"]:
            by_title.setdefault(name, set()).add(slot)
    through = _through_numbered(slots)

    files = []
    for path in seerr_files._videos(root, directory):
        if path.name.startswith(STAGE):
            continue
        match = EPISODE.search(path.name)
        if match:
            files.append((path, match, (int(match.group(1)), int(match.group(2)))))

    changes, unmatched, unchanged = [], [], []
    for path, match, slot in files:
        name = _file_title(path.name, match)
        target, reason = None, None
        if name and len(by_title.get(name, ())) == 1:
            target, reason = next(iter(by_title[name])), "title"
        elif slot in slots:
            target = slot
        elif slot[0] in through and 1 <= slot[1] <= through[slot[0]][1]:
            target, reason = (slot[0], through[slot[0]][0] + slot[1] - 1), "through"
        if target is None:
            unmatched.append(_relative(directory, path))
        elif target == slot:
            unchanged.append((path, slot, bool(name)))
        else:
            changes.append(
                {
                    "path": path,
                    "new": _new_path(directory, path, match, *target),
                    "slot": slot,
                    "target": target,
                    "reason": reason,
                    "titled": bool(name),
                }
            )

    sources = {change["path"] for change in changes}
    planned, conflicts = set(), []
    for change in changes:
        new = change["new"]
        if new in planned or (new.exists() and new not in sources):
            conflicts.append(_relative(directory, change["path"]))
            change["skip"] = True
            continue
        planned.add(new)
    changes = [change for change in changes if not change.get("skip")]

    # A file without a title keeps its number even when its titled twin (the
    # same episode from another source, probably) moves: worth a look.
    moved = {c["slot"] for c in changes if c["titled"]}
    titled = {slot for _path, slot, has_title in unchanged if has_title}
    check = [
        _relative(directory, path)
        for path, slot, has_title in unchanged
        if not has_title and slot in moved and slot not in titled
    ]

    rows = [
        {
            "from": _relative(directory, change["path"]),
            "to": _relative(directory, change["new"]),
            "reason": change["reason"],
            "episode": slots[change["target"]]["name"],
        }
        for change in changes
    ]
    rows.sort(key=lambda row: row["from"])
    token = hashlib.sha256(
        json.dumps([[row["from"], row["to"]] for row in rows]).encode()
    ).hexdigest()
    return {
        "media_id": media_id,
        "title": title,
        "tmdb_id": tmdb_id,
        "folder": directory.name,
        "files": len(files),
        "unchanged": len(unchanged),
        "changes": rows,
        "unmatched": sorted(unmatched),
        "conflicts": sorted(conflicts),
        "check": sorted(check),
        "token": token,
    }


def _move_sidecars(source, target):
    for sidecar in sorted(source.parent.glob(glob.escape(source.stem) + ".*")):
        if (
            sidecar.suffix.lower() not in seerr_files.SIDECAR_SUFFIXES
            or not sidecar.is_file()
        ):
            continue
        destination = target.with_name(target.stem + sidecar.name[len(source.stem) :])
        if destination.exists():
            continue
        try:
            shutil.move(str(sidecar), str(destination))
        except OSError:
            continue


def _follow(source, target, slot):
    """The downloader's own records follow a renamed file."""
    stat = target.stat()
    with db.session() as conn:
        seerr.schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE OR IGNORE seerr_files SET season=?, episode=?, path=?, size=?, "
            "mtime_ns=? WHERE path=?",
            (*slot, str(target), stat.st_size, stat.st_mtime_ns, str(source)),
        )
        conn.execute("DELETE FROM seerr_files WHERE path=?", (str(source),))
    seerr_files._forget_output(source, target)


def apply(media_id, token):
    """Rename what the confirmed preview showed; `token` is that preview's.

    Two steps, so one file can take a name another one is leaving: first every
    file gets a hidden stage name, then its new name. A file whose new name is
    taken meanwhile goes back to its old one.
    """
    current = plan(media_id)
    if current["token"] != token:
        raise RenumberError("The files changed since the preview: check it again")
    if not current["changes"]:
        return {"renamed": 0, "failed": []}
    _title, tmdb_id, root, directory = _series(media_id)
    staged, failed = [], []
    for index, row in enumerate(current["changes"]):
        source = directory / row["from"]
        stage = source.with_name(f"{STAGE}{index}-{source.name}")
        try:
            media_files.checked_path(root, source)
            with media_files.file_operation(source):
                if stage.exists():
                    raise OSError("stage name taken")
                os.rename(source, stage)
        except (OSError, ValueError) as exc:
            logger.warning("Could not rename %s: %s", source, exc)
            failed.append(row["from"])
            continue
        staged.append((row, source, stage))

    renamed, old_folders = 0, set()
    for row, source, stage in staged:
        target = directory / row["to"]
        match = EPISODE.search(target.name)
        slot = (int(match.group(1)), int(match.group(2)))
        try:
            media_files.checked_path(root, target)
            with media_files.file_operation(target):
                if target.exists():
                    raise OSError("the new name is taken")
                target.parent.mkdir(parents=True, exist_ok=True)
                os.rename(stage, target)
        except (OSError, ValueError) as exc:
            logger.warning("Could not rename %s: %s", source, exc)
            failed.append(row["from"])
            try:
                if not source.exists():
                    os.rename(stage, source)
            except OSError:
                logger.exception("%s stays at %s", source, stage)
            continue
        _move_sidecars(source, target)
        _follow(source, target, slot)
        if source.parent != directory and source.parent != target.parent:
            old_folders.add(source.parent)
        renamed += 1
        logger.info("Renamed for Fliks: %s -> %s", source, target)
    for folder in old_folders:
        seerr_files._drop_empty(folder)

    if renamed:
        from . import fliks_plugin

        with db.session() as conn:
            fliks_plugin.schema(conn)
            # What looked missing may be there now: let the sweep ask at once.
            conn.execute(
                "DELETE FROM fliks_unavailable WHERE media_type='tv' AND tmdb_id=?",
                (tmdb_id,),
            )
        fliks.schedule_rescan(media_id, delay=fliks.RESCAN_FINISHED_DELAY)
    return {"renamed": renamed, "failed": sorted(failed)}
