"""Import an Exportify CSV export of Spotify liked songs into the database."""

from __future__ import annotations

import csv
import logging
import re
import sys
from pathlib import Path
from typing import IO, Any

from config import Config
from db import Database
from models import ExportSummary, Track

log = logging.getLogger(__name__)

# Exportify's column names have changed across versions; map aliases to fields.
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "track_id": ("track uri", "track id", "spotify track id"),
    "title": ("track name", "title"),
    "artists": ("artist name(s)", "artist name", "artists"),
    "album_artist": ("album artist name(s)", "album artist name", "album artist"),
    "album": ("album name", "album"),
    "release_date": ("album release date", "release date"),
    "disc_number": ("disc number",),
    "track_number": ("track number",),
    "duration_ms": ("track duration (ms)", "duration (ms)", "duration ms", "track duration"),
    "isrc": ("isrc",),
    "added_at": ("added at", "added date"),
}


def _canonical_columns(fieldnames: list[str] | None) -> dict[str, str]:
    normalized = {(name or "").strip().lower(): name for name in fieldnames or []}
    columns: dict[str, str] = {}
    for field, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in normalized:
                columns[field] = normalized[alias]
                break
    return columns


def _split_names(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in re.split(r"\s*;\s*", value) if part.strip())


def _track_id(value: str) -> str | None:
    raw = value.strip()
    if not raw or raw.startswith("spotify:local:"):
        return None
    if raw.startswith("spotify:track:"):
        return raw.rsplit(":", 1)[-1] or None
    if "open.spotify.com" in raw:
        path = raw.split("?", 1)[0].rstrip("/")
        return path.rsplit("/", 1)[-1] or None
    return raw


def _as_int(value: str, default: int) -> int:
    try:
        return int(float(value.strip()))
    except (AttributeError, ValueError):
        return default


def _row_to_track(row: dict[str, Any], columns: dict[str, str], position: int) -> Track | None:
    spotify_id = _track_id(str(row.get(columns["track_id"], "")))
    title = str(row.get(columns["title"], "")).strip()
    if spotify_id is None or not title:
        return None
    artists = _split_names(str(row.get(columns.get("artists", ""), "")))
    album_artists = _split_names(str(row.get(columns.get("album_artist", ""), "")))
    album_artist = album_artists[0] if album_artists else (artists[0] if artists else "")
    release_date = str(row.get(columns.get("release_date", ""), "")).strip()
    year = release_date[:4] if release_date[:4].isdigit() else ""
    return Track(
        spotify_id=spotify_id,
        title=title,
        artists=artists,
        album_artist=album_artist,
        album=str(row.get(columns.get("album", ""), "")).strip(),
        year=year,
        track_number=_as_int(str(row.get(columns.get("track_number", ""), "")), 0),
        disc_number=_as_int(str(row.get(columns.get("disc_number", ""), "")), 1),
        duration_ms=_as_int(str(row.get(columns.get("duration_ms", ""), "")), 0),
        isrc=str(row.get(columns.get("isrc", ""), "")).strip(),
        added_at=str(row.get(columns.get("added_at", ""), "")).strip(),
        position=position,
    )


def _open_source(source: str) -> IO[str]:
    if source == "-":
        return sys.stdin
    return Path(source).open(encoding="utf-8-sig", newline="")


def import_exportify_csv(config: Config, db: Database, source: str) -> ExportSummary:
    stream = _open_source(source)
    seen = 0
    inserted = 0
    skipped = 0
    try:
        reader = csv.DictReader(stream)
        columns = _canonical_columns(reader.fieldnames)
        if "track_id" not in columns or "title" not in columns:
            raise SystemExit(
                "CSV is missing a track id or title column; "
                f"found headers: {reader.fieldnames}"
            )
        for position, row in enumerate(reader):
            track = _row_to_track(row, columns, position)
            if track is None:
                skipped += 1
                continue
            seen += 1
            if db.insert_track(track):
                inserted += 1
    finally:
        if source != "-":
            stream.close()

    log.info("CSV import finished: %d tracks read, %d new, %d skipped", seen, inserted, skipped)
    return ExportSummary(seen=seen, inserted=inserted, skipped_local=skipped)
