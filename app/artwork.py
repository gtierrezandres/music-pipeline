"""Artist artwork via the Deezer API (no API key required)."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

DEEZER_SEARCH_URL = "https://api.deezer.com/search/artist"
# Deezer allows ~50 requests per 5 seconds; stay far below that.
MIN_REQUEST_INTERVAL_S = 1.0

_last_request_at = 0.0


def _throttle() -> None:
    global _last_request_at
    wait = MIN_REQUEST_INTERVAL_S - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def ensure_artist_image(artist_dir: Path, artist_name: str) -> bool:
    """Save artist.jpg in the artist folder if it is missing."""
    if not artist_name:
        return False
    target = artist_dir / "artist.jpg"
    if target.exists():
        return True

    _throttle()
    try:
        response = requests.get(
            DEEZER_SEARCH_URL, params={"q": artist_name, "limit": 1}, timeout=15
        )
        response.raise_for_status()
        results = response.json().get("data") or []
    except (requests.RequestException, ValueError) as error:
        log.warning("could not look up artist artwork for %s: %s", artist_name, error)
        return False

    if not results:
        log.info("no artist artwork found for %s", artist_name)
        return False

    artwork_url = str(results[0].get("picture_xl") or results[0].get("picture_big") or "")
    if not artwork_url:
        return False

    _throttle()
    try:
        image = requests.get(artwork_url, timeout=20)
        image.raise_for_status()
    except requests.RequestException as error:
        log.warning("could not download artist artwork for %s: %s", artist_name, error)
        return False

    artist_dir.mkdir(parents=True, exist_ok=True)
    target.write_bytes(image.content)
    log.info("saved artist artwork for %s", artist_name)
    return True
