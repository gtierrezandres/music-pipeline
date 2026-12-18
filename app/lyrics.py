"""Lyrics from LRCLIB (https://lrclib.net), free and keyless."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

from config import Config
from db import Database
from models import TrackRow

log = logging.getLogger(__name__)

LRCLIB_BASE_URL = "https://lrclib.net/api"
HEADERS = {"User-Agent": "music-pipeline/1.0 (personal music library tool)"}
# Global spacing between request starts; with several workers this caps the
# request rate while still allowing parallelism (LRCLIB is a free service).
MIN_REQUEST_INTERVAL_S = 0.25

_last_request_at = 0.0
_rate_lock = threading.Lock()


def _throttle() -> None:
    global _last_request_at
    with _rate_lock:
        wait = MIN_REQUEST_INTERVAL_S - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


def _get(path: str, params: dict[str, object]) -> object | None:
    _throttle()
    try:
        response = requests.get(
            f"{LRCLIB_BASE_URL}{path}", params=params, headers=HEADERS, timeout=15
        )
    except requests.RequestException as error:
        log.warning("LRCLIB request failed: %s", error)
        return None
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        log.warning("LRCLIB returned HTTP %d for %s", response.status_code, path)
        return None
    try:
        return response.json()
    except ValueError as error:
        log.warning("could not parse the LRCLIB response: %s", error)
        return None


def _pick_lyrics(data: dict[str, object]) -> str | None:
    synced = data.get("syncedLyrics")
    if isinstance(synced, str) and synced.strip():
        return synced.strip() + "\n"
    plain = data.get("plainLyrics")
    if isinstance(plain, str) and plain.strip():
        return plain.strip() + "\n"
    return None


def fetch_lyrics(track: TrackRow) -> str | None:
    """Synced lyrics when available, plain lyrics otherwise."""
    duration_s = track.duration_ms // 1000
    artist = track.artists[0] if track.artists else track.album_artist
    exact = _get(
        "/get",
        {
            "artist_name": artist,
            "track_name": track.title,
            "album_name": track.album,
            "duration": duration_s,
        },
    )
    if isinstance(exact, dict):
        lyrics = _pick_lyrics(exact)
        if lyrics:
            return lyrics

    # The album/duration may not match exactly: search and accept a close one.
    results = _get("/search", {"artist_name": artist, "track_name": track.title})
    if not isinstance(results, list):
        return None
    for result in results:
        if not isinstance(result, dict):
            continue
        result_duration = result.get("duration")
        if (
            isinstance(result_duration, (int, float))
            and duration_s
            and abs(int(result_duration) - duration_s) > 5
        ):
            continue
        lyrics = _pick_lyrics(result)
        if lyrics:
            return lyrics
    return None


def lyrics_path(audio_path: Path) -> Path:
    return audio_path.with_suffix(".lrc")


def ensure_lyrics(track: TrackRow, audio_path: Path) -> bool:
    """Write a .lrc sidecar next to the track if lyrics can be found."""
    target = lyrics_path(audio_path)
    if target.exists():
        return True
    lyrics = fetch_lyrics(track)
    if lyrics is None:
        log.info("no lyrics found for %s - %s", ", ".join(track.artists), track.title)
        return False
    target.write_text(lyrics, encoding="utf-8")
    log.info("saved lyrics for %s - %s", ", ".join(track.artists), track.title)
    return True


def backfill_lyrics(config: Config, db: Database) -> tuple[int, int]:
    """Fetch lyrics for every imported track that has none yet, in parallel."""
    targets = []
    for track in db.done_tracks_in_order():
        if not track.library_path:
            continue
        path = Path(track.library_path)
        if not path.exists() or lyrics_path(path).exists():
            continue
        targets.append((track, path))

    written = 0
    missing = 0
    with ThreadPoolExecutor(max_workers=config.lyrics_workers) as executor:
        futures = {
            executor.submit(ensure_lyrics, track, path): track for track, path in targets
        }
        for future in as_completed(futures):
            track = futures[future]
            try:
                found = future.result()
            except OSError as error:
                log.warning("could not write lyrics for %s: %s", track.title, error)
                missing += 1
                continue
            if found:
                written += 1
            else:
                missing += 1
    return written, missing
