"""Plain data structures shared by the pipeline modules."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Track:
    spotify_id: str
    title: str
    artists: tuple[str, ...]
    album_artist: str
    album: str
    year: str
    track_number: int
    disc_number: int
    duration_ms: int
    isrc: str
    added_at: str
    position: int


@dataclass(frozen=True)
class TrackRow:
    spotify_id: str
    title: str
    artists: tuple[str, ...]
    album_artist: str
    album: str
    year: str
    track_number: int
    disc_number: int
    duration_ms: int
    isrc: str
    added_at: str
    position: int
    status: str
    attempts: int
    slsk_username: str | None
    slsk_filename: str | None
    slsk_size: int | None
    local_path: str | None
    library_path: str | None
    error: str | None
    updated_at: str


@dataclass(frozen=True)
class Candidate:
    username: str
    filename: str
    size: int
    extension: str
    bitrate: int | None
    length_s: int | None
    score: float


@dataclass(frozen=True)
class ReconcileResult:
    done: int
    failed: int
    requeued: list[TrackRow]


@dataclass(frozen=True)
class ExportSummary:
    seen: int
    inserted: int
    skipped_local: int


@dataclass
class FetchSummary:
    done: int
    failed: int
    skipped: int
