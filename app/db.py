"""SQLite persistence for Spotify tracks and Soulseek download state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from models import Candidate, Track, TrackRow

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
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    slsk_username TEXT,
    slsk_filename TEXT,
    slsk_size INTEGER,
    local_path TEXT,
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
        status=row["status"],
        attempts=row["attempts"],
        slsk_username=row["slsk_username"],
        slsk_filename=row["slsk_filename"],
        slsk_size=row["slsk_size"],
        local_path=row["local_path"],
        error=row["error"],
        updated_at=row["updated_at"],
    )


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(SCHEMA)
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def insert_track(self, track: Track) -> bool:
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO tracks (
                spotify_id, title, artists, album_artist, album, year,
                track_number, disc_number, duration_ms, isrc, added_at,
                status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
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
                utc_now(),
            ),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    def tracks_by_status(self, statuses: tuple[str, ...], limit: int | None) -> list[TrackRow]:
        placeholders = ", ".join("?" for _ in statuses)
        sql = f"SELECT * FROM tracks WHERE status IN ({placeholders}) ORDER BY added_at, title"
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

    def set_local_path(self, spotify_id: str, local_path: str) -> None:
        self.connection.execute(
            "UPDATE tracks SET local_path = ?, updated_at = ? WHERE spotify_id = ?",
            (local_path, utc_now(), spotify_id),
        )
        self.connection.commit()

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
