"""Album and artist artwork: embedded art first, then iTunes/Wikipedia."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import requests
from mutagen import File as MutagenFile

log = logging.getLogger(__name__)

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
WIKIPEDIA_API_URL = "https://{host}/w/api.php"
WIKIPEDIA_HOSTS = ("en.wikipedia.org", "es.wikipedia.org")
# Wikimedia and some CDNs require a descriptive User-Agent.
HEADERS = {"User-Agent": "music-pipeline/1.0 (personal music library tool)"}
# Be polite: at most one request per second.
MIN_REQUEST_INTERVAL_S = 1.0

_last_request_at = 0.0


def _throttle() -> None:
    global _last_request_at
    wait = MIN_REQUEST_INTERVAL_S - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def _download_image(url: str, description: str) -> bytes | None:
    if not url:
        return None
    _throttle()
    try:
        image = requests.get(url, headers=HEADERS, timeout=20)
        image.raise_for_status()
        return image.content
    except requests.RequestException as error:
        log.warning("could not download %s: %s", description, error)
        return None


def embedded_cover(track_path: Path) -> bytes | None:
    """The artwork embedded in an audio file, if there is any."""
    audio = MutagenFile(track_path)
    if audio is None:
        return None
    pictures = getattr(audio, "pictures", None)
    if pictures:
        return pictures[0].data
    tags = audio.tags
    if tags is None:
        return None
    for key in tags.keys():
        name = str(key)
        if name.startswith("APIC"):
            return tags[key].data
        if name == "covr":
            return bytes(tags[key][0])
    return None


def _itunes_album_art(artist: str, album: str) -> bytes | None:
    query = f"{artist} {album}".strip()
    if not query:
        return None
    _throttle()
    try:
        response = requests.get(
            ITUNES_SEARCH_URL,
            params={"term": query, "entity": "album", "limit": 1},
            headers=HEADERS,
            timeout=15,
        )
        response.raise_for_status()
        results = response.json().get("results") or []
    except (requests.RequestException, ValueError) as error:
        log.warning("could not look up album artwork for %s: %s", query, error)
        return None
    if not results:
        log.info("no album artwork found for %s", query)
        return None
    url = str(results[0].get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
    return _download_image(url, f"album artwork for {query}")


def write_album_cover(
    album_dir: Path, track_files: list[Path], artist: str, album: str
) -> str:
    """Write cover.jpg next to the album. Returns the art source used."""
    for track_file in track_files:
        data = embedded_cover(track_file)
        if data:
            album_dir.mkdir(parents=True, exist_ok=True)
            (album_dir / "cover.jpg").write_bytes(data)
            return "embedded"

    data = _itunes_album_art(artist, album)
    if data:
        album_dir.mkdir(parents=True, exist_ok=True)
        (album_dir / "cover.jpg").write_bytes(data)
        return "itunes"
    return "none"


def _wikipedia_image_url(host: str, artist_name: str) -> str | None:
    response: requests.Response | None = None
    for attempt in range(1, 4):
        _throttle()
        try:
            response = requests.get(
                WIKIPEDIA_API_URL.format(host=host),
                params={
                    "action": "query",
                    "titles": artist_name,
                    "prop": "pageimages",
                    "piprop": "thumbnail",
                    "pithumbsize": 800,
                    "redirects": 1,
                    "format": "json",
                },
                headers=HEADERS,
                timeout=15,
            )
        except requests.RequestException as error:
            log.warning("could not look up artist artwork for %s: %s", artist_name, error)
            return None
        if response.status_code != 429:
            break
        delay = 5 * attempt
        log.warning(
            "Wikipedia rate limited the artwork lookup for %s (attempt %d/3); retrying in %ds",
            artist_name,
            attempt,
            delay,
        )
        time.sleep(delay)
    if response is None or response.status_code != 200:
        log.warning(
            "could not look up artist artwork for %s: HTTP %s",
            artist_name,
            response.status_code if response is not None else "unknown",
        )
        return None
    try:
        pages = response.json().get("query", {}).get("pages", {})
    except ValueError as error:
        log.warning("could not parse artist artwork for %s: %s", artist_name, error)
        return None
    for page in pages.values():
        source = (page.get("thumbnail") or {}).get("source")
        if source:
            return str(source)
    return None


def ensure_artist_image(artist_dir: Path, artist_name: str) -> bool:
    """Save artist.jpg in the artist folder if it is missing."""
    if not artist_name:
        return False
    target = artist_dir / "artist.jpg"
    if target.exists():
        return True

    url: str | None = None
    for host in WIKIPEDIA_HOSTS:
        url = _wikipedia_image_url(host, artist_name)
        if url:
            break
    if not url:
        log.info("no artist artwork found for %s", artist_name)
        return False

    data = _download_image(url, f"artist artwork for {artist_name}")
    if data is None:
        return False
    artist_dir.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    log.info("saved artist artwork for %s", artist_name)
    return True
