"""Library integration: beets imports, fallback tagging and Jellyfin refresh."""

from __future__ import annotations

import logging
import sqlite3
import subprocess
from pathlib import Path

import requests
from mutagen import File as MutagenFile
from mutagen import FileType, MutagenError
from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPOS, TPE1, TPE2, TRCK

from config import Config
from models import TrackRow

log = logging.getLogger(__name__)


def library_has_track(config: Config, track: TrackRow) -> bool:
    if not config.beets_db.exists():
        return False
    artist = track.album_artist or (track.artists[0] if track.artists else "")
    connection = sqlite3.connect(config.beets_db)
    try:
        cursor = connection.execute(
            """
            SELECT 1 FROM items
            WHERE lower(albumartist) = lower(?) AND lower(title) = lower(?)
            LIMIT 1
            """,
            (artist, track.title),
        )
        return cursor.fetchone() is not None
    finally:
        connection.close()


def _run_beets(config: Config, arguments: list[str]) -> subprocess.CompletedProcess[str]:
    command = [
        "beet",
        "-c",
        str(config.beets_config),
        "-d",
        str(config.music_dir),
        "-l",
        str(config.beets_db),
        *arguments,
    ]
    log.debug("running %s", " ".join(command))
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _set_id3_tags(tags: ID3, track: TrackRow) -> None:
    """Formats like WAV/AIFF expose raw ID3 frames even in easy mode."""
    tags["TIT2"] = TIT2(encoding=3, text=track.title)
    tags["TPE1"] = TPE1(encoding=3, text=", ".join(track.artists))
    tags["TPE2"] = TPE2(
        encoding=3,
        text=track.album_artist or (track.artists[0] if track.artists else ""),
    )
    tags["TALB"] = TALB(encoding=3, text=track.album or "Singles")
    if track.year:
        tags["TDRC"] = TDRC(encoding=3, text=track.year)
    if track.track_number:
        tags["TRCK"] = TRCK(encoding=3, text=str(track.track_number))
    if track.disc_number:
        tags["TPOS"] = TPOS(encoding=3, text=str(track.disc_number))


def _set_easy_tags(audio: FileType, track: TrackRow) -> None:
    audio["title"] = [track.title]
    audio["artist"] = [", ".join(track.artists)]
    audio["albumartist"] = [
        track.album_artist or (track.artists[0] if track.artists else "")
    ]
    audio["album"] = [track.album or "Singles"]
    if track.year:
        audio["date"] = [track.year]
    if track.track_number:
        audio["tracknumber"] = [str(track.track_number)]
    if track.disc_number:
        audio["discnumber"] = [str(track.disc_number)]


def tag_with_spotify_metadata(path: Path, track: TrackRow) -> None:
    audio = MutagenFile(path, easy=True)
    if audio is None:
        log.warning("could not read tags from %s", path)
        return
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    if isinstance(tags, ID3) and not isinstance(tags, EasyID3):
        _set_id3_tags(tags, track)
    else:
        _set_easy_tags(audio, track)
    audio.save()


def import_download(config: Config, path: Path, track: TrackRow) -> tuple[bool, str]:
    if library_has_track(config, track):
        path.unlink(missing_ok=True)
        return True, "already in library"

    result = _run_beets(config, ["import", "-q", str(path)])
    if result.returncode != 0:
        log.warning("beets import failed for %s: %s", path, result.stderr.strip())
    if not path.exists():
        return True, "imported by beets"

    try:
        tag_with_spotify_metadata(path, track)
    except (MutagenError, TypeError, ValueError, KeyError) as error:
        log.exception("could not tag %s", path)
        return False, f"could not tag {path.name}: {error}"

    result = _run_beets(config, ["import", "-q", "-A", str(path)])
    if result.returncode != 0:
        return False, f"beets import failed: {result.stderr.strip()[:300]}"
    if not path.exists():
        return True, "imported as-is"
    output = (result.stdout or result.stderr or "").strip().splitlines()
    tail = " / ".join(output[-3:])[:300]
    return False, f"beets left the file in place: {tail}"


def cleanup_empty_dirs(downloads_dir: Path, file_path: Path) -> None:
    parent = file_path.parent
    while parent != downloads_dir and downloads_dir in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def refresh_jellyfin(config: Config) -> None:
    if not config.jellyfin_url or not config.jellyfin_api_key:
        return
    url = f"{config.jellyfin_url.rstrip('/')}/Library/Refresh"
    try:
        response = requests.post(
            url, headers={"X-Emby-Token": config.jellyfin_api_key}, timeout=15
        )
        response.raise_for_status()
        log.info("requested a Jellyfin library scan")
    except requests.RequestException as error:
        log.warning("Jellyfin library scan request failed: %s", error)
