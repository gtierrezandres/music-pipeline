"""Library integration: beets imports, fallback tagging and Jellyfin refresh."""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import requests
from mutagen import File as MutagenFile
from mutagen import FileType, MutagenError
from mutagen.easyid3 import EasyID3
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPOS, TPE1, TPE2, TRCK

from artwork import (
    ensure_artist_image,
    itunes_album_art,
    musicbrainz_album_art,
    sync_album_artwork,
    write_album_cover,
)
from config import Config
from db import Database
from matching import AUDIO_EXTENSIONS, normalize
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


def resolve_library_paths(config: Config, tracks: list[TrackRow]) -> dict[str, Path]:
    """Final paths for several tracks, using a single beets DB connection."""
    if not config.beets_db.exists() or not tracks:
        return {}
    connection = sqlite3.connect(config.beets_db)
    resolved: dict[str, Path] = {}
    try:
        for track in tracks:
            artist = track.album_artist or (track.artists[0] if track.artists else "")
            row = connection.execute(
                """
                SELECT path FROM items
                WHERE lower(albumartist) = lower(?) AND lower(title) = lower(?)
                ORDER BY id DESC LIMIT 1
                """,
                (artist, track.title),
            ).fetchone()
            if row is None or not row[0]:
                continue
            stored = row[0].decode("utf-8") if isinstance(row[0], bytes) else str(row[0])
            resolved[track.spotify_id] = config.music_dir / stored
    finally:
        connection.close()
    return resolved


def library_path(config: Config, track: TrackRow) -> Path | None:
    """Final path of the track in the beets library, if it was imported."""
    return resolve_library_paths(config, [track]).get(track.spotify_id)


def _set_id3_tags(tags: ID3, track: TrackRow, track_number: int) -> None:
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
    if track_number > 0 and "TRCK" not in tags:
        tags["TRCK"] = TRCK(encoding=3, text=str(track_number))
    if track.disc_number:
        tags["TPOS"] = TPOS(encoding=3, text=str(track.disc_number))


def _set_easy_tags(audio: FileType, track: TrackRow, track_number: int) -> None:
    audio["title"] = [track.title]
    audio["artist"] = [", ".join(track.artists)]
    audio["albumartist"] = [
        track.album_artist or (track.artists[0] if track.artists else "")
    ]
    audio["album"] = [track.album or "Singles"]
    if track.year:
        audio["date"] = [track.year]
    if track_number > 0 and not audio.get("tracknumber"):
        audio["tracknumber"] = [str(track_number)]
    if track.disc_number:
        audio["discnumber"] = [str(track.disc_number)]


def tag_with_spotify_metadata(path: Path, track: TrackRow, track_number: int) -> None:
    audio = MutagenFile(path, easy=True)
    if audio is None:
        log.warning("could not read tags from %s", path)
        return
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    if isinstance(tags, ID3) and not isinstance(tags, EasyID3):
        _set_id3_tags(tags, track, track_number)
    else:
        _set_easy_tags(audio, track, track_number)
    audio.save()


def import_download(
    config: Config, path: Path, track: TrackRow, track_number: int
) -> tuple[bool, str]:
    if library_has_track(config, track):
        path.unlink(missing_ok=True)
        return True, "already in library"

    try:
        tag_with_spotify_metadata(path, track, track_number)
    except (MutagenError, TypeError, ValueError, KeyError) as error:
        log.exception("could not tag %s", path)
        return False, f"could not tag {path.name}: {error}"

    # Import as-is so the Spotify naming from the CSV is preserved instead of
    # being replaced with MusicBrainz metadata.
    result = _run_beets(config, ["import", "-q", "-A", str(path)])
    if result.returncode != 0:
        return False, f"beets import failed: {result.stderr.strip()[:300]}"
    if not path.exists():
        return True, "imported"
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


def fix_artist_artwork(config: Config, db: Database, artist_name: str) -> tuple[int, int]:
    """Rewrite one artist's covers from MusicBrainz/CAA, ignoring embedded art."""
    albums: dict[Path, str] = {}
    for track in db.done_tracks_in_order():
        if not track.library_path:
            continue
        artist = track.album_artist or (track.artists[0] if track.artists else "")
        if artist.lower() != artist_name.lower():
            continue
        albums.setdefault(Path(track.library_path).parent, track.album)

    covers = 0
    for album_dir, album in sorted(albums.items()):
        data = musicbrainz_album_art(artist_name, album)
        source = "musicbrainz"
        if not data:
            data = itunes_album_art(artist_name, album)
            source = "itunes"
        if data:
            album_dir.mkdir(parents=True, exist_ok=True)
            (album_dir / "cover.jpg").write_bytes(data)
            covers += 1
            embedded, already_ok, skipped = sync_album_artwork(album_dir)
            log.info(
                "cover.jpg for %s (%s); embedded into %d file(s), %d already ok, %d skipped",
                album,
                source,
                embedded,
                already_ok,
                skipped,
            )
        else:
            log.info("no artwork found for %s - %s", artist_name, album)

    artists = 0
    for artist_dir in {album_dir.parent for album_dir in albums}:
        existed = (artist_dir / "artist.jpg").exists()
        if ensure_artist_image(artist_dir, artist_name) and not existed:
            artists += 1
    return covers, artists


def sync_library_artwork(config: Config, db: Database) -> tuple[int, int, int]:
    """Make every song carry its album folder's cover.jpg.

    Album folders without a cover.jpg get one from their embedded art (or a
    verified web lookup) first. Returns (embedded, already_ok, skipped).
    """
    tracks_by_dir: dict[Path, TrackRow] = {}
    for track in db.done_tracks_in_order():
        if track.library_path:
            tracks_by_dir.setdefault(Path(track.library_path).parent, track)

    album_dirs: set[Path] = set(tracks_by_dir)
    if config.music_dir.exists():
        for directory in config.music_dir.rglob("*"):
            if directory.is_dir() and any(
                entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS
                for entry in directory.iterdir()
            ):
                album_dirs.add(directory)

    embedded = 0
    already_ok = 0
    skipped = 0
    for album_dir in sorted(album_dirs):
        if not album_dir.is_dir():
            continue
        if not (album_dir / "cover.jpg").is_file():
            audio_files = [
                entry
                for entry in sorted(album_dir.iterdir())
                if entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS
            ]
            if not audio_files:
                continue
            track = tracks_by_dir.get(album_dir)
            artist = (
                (track.album_artist or (track.artists[0] if track.artists else ""))
                if track
                else album_dir.parent.name
            )
            album = track.album if track else album_dir.name
            source = write_album_cover(album_dir, audio_files, artist, album)
            if source == "none":
                skipped += len(audio_files)
                continue
            log.info("created missing cover.jpg for %s (%s)", album_dir.name, source)
        e, a, s = sync_album_artwork(album_dir)
        embedded += e
        already_ok += a
        skipped += s
        if e or s:
            log.info(
                "embedded cover into %d file(s) in %s (%d skipped)",
                e,
                album_dir.name,
                s,
            )
    return embedded, already_ok, skipped


def backfill_artwork(config: Config, db: Database) -> tuple[int, int]:
    """Fill in missing cover.jpg/artist.jpg for everything in the library.

    Existing cover.jpg files are replaced when embedded art or a verified web
    match is available, since text-matched web art is often wrong.
    """
    covers = 0
    artists = 0
    seen_albums: set[Path] = set()
    seen_artists: set[Path] = set()
    for track in db.done_tracks_in_order():
        if not track.library_path:
            continue
        path = Path(track.library_path)
        album_dir = path.parent
        artist_name = track.album_artist or (track.artists[0] if track.artists else "")

        if album_dir not in seen_albums:
            seen_albums.add(album_dir)
            audio_files = [
                entry
                for entry in sorted(album_dir.iterdir())
                if entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS
            ]
            source = write_album_cover(album_dir, audio_files or [path], artist_name, track.album)
            if source != "none":
                covers += 1
                embedded, already_ok, skipped = sync_album_artwork(album_dir)
                log.info(
                    "cover.jpg for %s (%s); embedded into %d file(s), %d already ok, %d skipped",
                    album_dir.name,
                    source,
                    embedded,
                    already_ok,
                    skipped,
                )

        artist_dir = album_dir.parent
        if artist_dir not in seen_artists:
            seen_artists.add(artist_dir)
            if not (artist_dir / "artist.jpg").exists():
                if ensure_artist_image(artist_dir, artist_name):
                    artists += 1
    return covers, artists


def write_playlist(config: Config, db: Database) -> Path:
    """Write the Jellyfin playlist in the original Spotify order."""
    lines = ["#EXTM3U"]
    seen: set[str] = set()
    for track in db.done_tracks_in_order():
        if not track.library_path or track.library_path in seen:
            continue
        path = Path(track.library_path)
        if config.music_dir.exists() and not path.is_file():
            continue  # removed from the library by hand
        seen.add(track.library_path)
        try:
            relative = path.relative_to(config.music_dir)
        except ValueError:
            relative = path
        lines.append(
            f"#EXTINF:{track.duration_ms // 1000},{', '.join(track.artists)} - {track.title}"
        )
        lines.append(str(relative))
    playlist = config.music_dir / f"{config.playlist_name}.m3u"
    playlist.parent.mkdir(parents=True, exist_ok=True)
    playlist.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return playlist


def backfill_library_paths(config: Config, db: Database) -> int:
    """Record final paths for tracks imported before library tracking existed."""
    missing = [track for track in db.done_tracks_in_order() if not track.library_path]
    resolved = resolve_library_paths(config, missing)
    if not resolved:
        return 0
    db.set_library_paths({spotify_id: str(path) for spotify_id, path in resolved.items()})
    log.info("backfilled library paths for %d track(s)", len(resolved))
    return len(resolved)


def _stored_path(value: object) -> Path:
    text = value.decode("utf-8") if isinstance(value, bytes) else str(value)
    return Path(text)


def _album_key(album: str) -> str:
    stripped = re.sub(r"\s*[\(\[]\s*(19|20)\d\d\s*[\)\]]\s*$", "", album or "").strip()
    return normalize(stripped)


def _quality(config: Config, row: sqlite3.Row) -> tuple[int, int]:
    path = config.music_dir / _stored_path(row["path"])
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return (int(row["bitrate"] or 0), size)


def _quote_query(value: str) -> str:
    return '"' + value.replace('"', '\\"') + '"'


_YEAR_SUFFIX = re.compile(r"\s*[\(\[]\s*(19|20)\d\d\s*[\)\]]\s*$")


def _cleanup_merged_folders(config: Config) -> int:
    """Remove folders left behind by a merge, moving stray art into the target."""
    removed = 0
    quarantine_root = config.state_dir / "quarantine" / "leftovers"
    folders = sorted(
        (path for path in config.music_dir.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for folder in folders:
        if folder == config.music_dir:
            continue
        entries = list(folder.iterdir())
        if any(entry.suffix.lower() in AUDIO_EXTENSIONS for entry in entries):
            continue
        target = folder.with_name(_YEAR_SUFFIX.sub("", folder.name))
        if target != folder and target.is_dir():
            for entry in entries:
                destination = target / entry.name
                if not destination.exists():
                    entry.replace(destination)
                else:
                    backup = quarantine_root / folder.relative_to(config.music_dir) / entry.name
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(entry), str(backup))
            entries = list(folder.iterdir())
        if not entries:
            folder.rmdir()
            removed += 1
    return removed


def tidy_library(config: Config, db: Database, apply_changes: bool) -> tuple[int, int]:
    """Merge duplicate album folders (same artist, album with/without a year)."""
    connection = sqlite3.connect(config.beets_db)
    connection.row_factory = sqlite3.Row
    try:
        items = connection.execute(
            "SELECT id, albumartist, album, title, track, path, bitrate FROM items"
        ).fetchall()

        groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for item in items:
            key = (normalize(item["albumartist"]), _album_key(item["album"]))
            groups.setdefault(key, []).append(item)

        duplicates = {
            key: rows
            for key, rows in groups.items()
            if len({_stored_path(row["path"]).parent for row in rows}) > 1
        }

        # Unify the album tag across a group so the folders actually merge.
        retags: list[tuple[str, str, str]] = []
        for rows in duplicates.values():
            variants: dict[str, int] = {}
            for row in rows:
                variants[row["album"]] = variants.get(row["album"], 0) + 1

            def rank(value: str) -> tuple[int, int]:
                has_year = bool(re.search(r"[\(\[]\s*(19|20)\d\d\s*[\)\]]\s*$", value))
                return (1 if has_year else 0, -variants[value])

            canonical = sorted(variants, key=rank)[0]
            artist = rows[0]["albumartist"]
            for variant in variants:
                if variant != canonical:
                    retags.append((artist, variant, canonical))

        # The same track in two copies of an album: keep the best one.
        losers: list[sqlite3.Row] = []
        for rows in duplicates.values():
            best: dict[tuple[int, str], sqlite3.Row] = {}
            for row in rows:
                track_key = (int(row["track"] or 0), normalize(row["title"]))
                current = best.get(track_key)
                if current is None or _quality(config, row) > _quality(config, current):
                    if current is not None:
                        losers.append(current)
                    best[track_key] = row
                else:
                    losers.append(row)

        print(f"duplicate album groups: {len(duplicates)}")
        print(f"album tag variants to unify: {len(retags)}")
        print(f"conflicting copies to quarantine: {len(losers)}")
        for key, rows in sorted(duplicates.items())[:12]:
            folders = sorted({str(_stored_path(row["path"]).parent) for row in rows})
            print(f"  {key[1][:32] or '?'}: {len(folders)} folders, {len(rows)} files")

        if not apply_changes:
            print("report only; rerun with --apply to merge and quarantine")
            return len(duplicates), len(losers)

        for artist, old_album, new_album in retags:
            result = _run_beets(
                config,
                [
                    "modify",
                    "-y",
                    "-M",
                    f"album={new_album}",
                    f"albumartist:{_quote_query(artist)}",
                    f"album:{_quote_query(old_album)}",
                ],
            )
            if result.returncode != 0:
                log.warning(
                    "beet modify failed for %s - %s: %s",
                    artist,
                    old_album,
                    result.stderr.strip()[:200],
                )

        quarantine_root = config.state_dir / "quarantine"
        quarantined = 0
        for row in losers:
            relative = _stored_path(row["path"])
            source = config.music_dir / relative
            if not source.exists():
                continue
            destination = quarantine_root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.replace(destination)
            connection.execute("DELETE FROM items WHERE id = ?", (row["id"],))
            quarantined += 1
        connection.commit()
    finally:
        connection.close()

    result = _run_beets(config, ["move"])
    if result.returncode != 0:
        log.warning("beet move failed: %s", result.stderr.strip()[:300])

    removed = _cleanup_merged_folders(config)
    log.info("removed %d leftover folder(s) after the merge", removed)

    db.clear_library_paths()
    backfill_library_paths(config, db)
    write_playlist(config, db)
    refresh_jellyfin(config)
    return len(duplicates), quarantined
