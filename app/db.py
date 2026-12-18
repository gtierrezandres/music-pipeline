"""SQLite persistence for Spotify tracks and Soulseek download state."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from models import Candidate, Track, TrackRow

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    spotify_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    artists TEXT NOT NULL,
    album_artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    track_number INTEGER NOT NULL DEFAULT 0,
    disc_number INTEGER NOT NULL DEFAULT 1,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    isrc TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    slsk_username TEXT,
    slsk_filename TEXT,
    slsk_size INTEGER,
    local_path TEXT,
    library_path TEXT,
    error TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spotify_id TEXT NOT NULL,
    username TEXT NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    score REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_track(row: sqlite3.Row) -> TrackRow:
    return TrackRow(
        spotify_id=row["spotify_id"],
        title=row["title"],
        artists=tuple(json.loads(row["artists"])),
        album_artist=row["album_artist"],
        album=row["album"],
        year=row["year"],
        track_number=row["track_number"],
        disc_number=row["disc_number"],
        duration_ms=row["duration_ms"],
        isrc=row["isrc"],
        added_at=row["added_at"],
        position=row["position"],
        status=row["status"],
        attempts=row["attempts"],
        slsk_username=row["slsk_username"],
        slsk_filename=row["slsk_filename"],
        slsk_size=row["slsk_size"],
        local_path=row["local_path"],
        library_path=row["library_path"],
        error=row["error"],
        updated_at=row["updated_at"],
    )


MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("position", "ALTER TABLE tracks ADD COLUMN position INTEGER NOT NULL DEFAULT 0"),
    ("library_path", "ALTER TABLE tracks ADD COLUMN library_path TEXT"),
)


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(SCHEMA)
        self._migrate(path)
        self.connection.commit()

    def _migrate(self, path: Path) -> None:
        existing = {row["name"] for row in self.connection.execute("PRAGMA table_info(tracks)")}
        missing = [(name, sql) for name, sql in MIGRATIONS if name not in existing]
        if not missing:
            return
        backup_path = path.with_name(
            f"{path.name}-backup-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
        )
        backup = sqlite3.connect(backup_path)
        try:
            self.connection.backup(backup)
        finally:
            backup.close()
        log.warning("migrating %s (backup: %s)", path, backup_path)
        for name, sql in missing:
            log.warning("adding column %s", name)
            self.connection.execute(sql)

    def close(self) -> None:
        self.connection.close()

    def insert_track(self, track: Track) -> bool:
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO tracks (
                spotify_id, title, artists, album_artist, album, year,
                track_number, disc_number, duration_ms, isrc, added_at,
                position, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                track.spotify_id,
                track.title,
                json.dumps(list(track.artists)),
                track.album_artist,
                track.album,
                track.year,
                track.track_number,
                track.disc_number,
                track.duration_ms,
                track.isrc,
                track.added_at,
                track.position,
                utc_now(),
            ),
        )
        inserted = cursor.rowcount == 1
        # Keep the queue in sync with the CSV order on re-import, without
        # touching status, attempts or any other state.
        self.connection.execute(
            "UPDATE tracks SET position = ? WHERE spotify_id = ? AND position != ?",
            (track.position, track.spotify_id, track.position),
        )
        self.connection.commit()
        return inserted

    def tracks_by_status(self, statuses: tuple[str, ...], limit: int | None) -> list[TrackRow]:
        placeholders = ", ".join("?" for _ in statuses)
        sql = (
            f"SELECT * FROM tracks WHERE status IN ({placeholders}) "
            "ORDER BY position, added_at, title"
        )
        parameters: list[object] = list(statuses)
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        rows = self.connection.execute(sql, parameters).fetchall()
        return [_row_to_track(row) for row in rows]

    def update_status(self, spotify_id: str, status: str, error: str | None) -> None:
        self.connection.execute(
            "UPDATE tracks SET status = ?, error = ?, updated_at = ? WHERE spotify_id = ?",
            (status, error, utc_now(), spotify_id),
        )
        self.connection.commit()

    def set_library_path(self, spotify_id: str, library_path: str) -> None:
        self.connection.execute(
            "UPDATE tracks SET library_path = ?, updated_at = ? WHERE spotify_id = ?",
            (library_path, utc_now(), spotify_id),
        )
        self.connection.commit()

    def set_library_paths(self, paths: dict[str, str]) -> None:
        if not paths:
            return
        now = utc_now()
        self.connection.executemany(
            "UPDATE tracks SET library_path = ?, updated_at = ? WHERE spotify_id = ?",
            [(path, now, spotify_id) for spotify_id, path in paths.items()],
        )
        self.connection.commit()

    def clear_library_paths(self) -> int:
        cursor = self.connection.execute(
            "UPDATE tracks SET library_path = NULL WHERE library_path IS NOT NULL"
        )
        self.connection.commit()
        return cursor.rowcount

    def done_tracks_in_order(self) -> list[TrackRow]:
        rows = self.connection.execute(
            "SELECT * FROM tracks WHERE status = 'done' ORDER BY position, title"
        ).fetchall()
        return [_row_to_track(row) for row in rows]

    def track_number_hint(self, track: TrackRow) -> int:
        """1-based position of the track within its album, following Spotify order."""
        if not track.album:
            return 0
        rows = self.connection.execute(
            """
            SELECT spotify_id FROM tracks
            WHERE album_artist = ? AND album = ?
            ORDER BY position, title
            """,
            (track.album_artist, track.album),
        ).fetchall()
        ids = [row["spotify_id"] for row in rows]
        if track.spotify_id not in ids:
            return 0
        return ids.index(track.spotify_id) + 1

    def set_transfer(self, spotify_id: str, username: str, filename: str, size: int) -> None:
        self.connection.execute(
            """
            UPDATE tracks
            SET slsk_username = ?, slsk_filename = ?, slsk_size = ?, status = 'downloading', updated_at = ?
            WHERE spotify_id = ?
            """,
            (username, filename, size, utc_now(), spotify_id),
        )
        self.connection.commit()

    def clear_transfer(self, spotify_id: str) -> None:
        self.connection.execute(
            """
            UPDATE tracks
            SET slsk_username = NULL, slsk_filename = NULL, slsk_size = NULL, updated_at = ?
            WHERE spotify_id = ?
            """,
            (utc_now(), spotify_id),
        )
        self.connection.commit()

    def increment_attempts(self, spotify_id: str) -> int:
        self.connection.execute(
            "UPDATE tracks SET attempts = attempts + 1, updated_at = ? WHERE spotify_id = ?",
            (utc_now(), spotify_id),
        )
        self.connection.commit()
        row = self.connection.execute(
            "SELECT attempts FROM tracks WHERE spotify_id = ?", (spotify_id,)
        ).fetchone()
        return int(row["attempts"]) if row else 0

    def reset_attempts(self) -> int:
        cursor = self.connection.execute(
            "UPDATE tracks SET attempts = 0, updated_at = ? WHERE status = 'failed'",
            (utc_now(),),
        )
        self.connection.commit()
        return cursor.rowcount

    def reset_transient_statuses(self) -> int:
        cursor = self.connection.execute(
            """
            UPDATE tracks
            SET status = 'pending', updated_at = ?
            WHERE status IN ('searching', 'importing')
            """,
            (utc_now(),),
        )
        self.connection.commit()
        return cursor.rowcount

    def record_attempt(self, spotify_id: str, candidate: Candidate, outcome: str, detail: str) -> None:
        self.connection.execute(
            """
            INSERT INTO attempts (spotify_id, username, filename, size, score, outcome, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                spotify_id,
                candidate.username,
                candidate.filename,
                candidate.size,
                candidate.score,
                outcome,
                detail,
                utc_now(),
            ),
        )
        self.connection.commit()

    def counts(self) -> dict[str, int]:
        rows = self.connection.execute(
            "SELECT status, COUNT(*) AS total FROM tracks GROUP BY status"
        ).fetchall()
        return {row["status"]: int(row["total"]) for row in rows}

    def failed_tracks(self) -> list[TrackRow]:
        rows = self.connection.execute(
            "SELECT * FROM tracks WHERE status = 'failed' ORDER BY updated_at DESC"
        ).fetchall()
        return [_row_to_track(row) for row in rows]

    def last_attempt_file(self, spotify_id: str) -> tuple[str, str, int] | None:
        row = self.connection.execute(
            """
            SELECT username, filename, size FROM attempts
            WHERE spotify_id = ? ORDER BY id DESC LIMIT 1
            """,
            (spotify_id,),
        ).fetchone()
        if row is None or not row["filename"]:
            return None
        return str(row["username"]), str(row["filename"]), int(row["size"] or 0)
