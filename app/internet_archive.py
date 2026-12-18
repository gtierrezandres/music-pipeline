"""Fallback downloads from the Internet Archive (archive.org)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from matching import (
    AUDIO_EXTENSIONS,
    JUNK_TERMS,
    _contains_term,
    artist_matches,
    normalize,
    significant_tokens,
)
from models import TrackRow

log = logging.getLogger(__name__)

SEARCH_URL = "https://archive.org/advancedsearch.php"
METADATA_URL = "https://archive.org/metadata/{identifier}"
DOWNLOAD_URL = "https://archive.org/download/{identifier}/{name}"
HEADERS = {"User-Agent": "music-pipeline/1.0 (personal music library tool)"}
MIN_REQUEST_INTERVAL_S = 1.0

_last_request_at = 0.0


def _throttle() -> None:
    global _last_request_at
    wait = MIN_REQUEST_INTERVAL_S - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def _get_json(url: str, params: list[tuple[str, str]] | dict[str, str] | None) -> Any:
    _throttle()
    try:
        response = requests.get(url, params=params, headers=HEADERS, timeout=30)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as error:
        log.warning("Internet Archive request failed for %s: %s", url, error)
        return None


def search_items(artist: str, title: str, rows: int) -> list[dict[str, Any]]:
    query = f'mediatype:audio AND creator:("{artist}") AND title:("{title}")'
    params = [
        ("q", query),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "creator"),
        ("rows", str(rows)),
        ("output", "json"),
    ]
    data = _get_json(SEARCH_URL, params)
    if not isinstance(data, dict):
        return []
    docs = (data.get("response") or {}).get("docs") or []
    return [doc for doc in docs if isinstance(doc, dict)]


def _creator_text(creator: object) -> str:
    if isinstance(creator, list):
        return " ".join(str(entry) for entry in creator)
    return str(creator or "")


def _item_is_plausible(track: TrackRow, item: dict[str, Any]) -> bool:
    item_title = str(item.get("title") or "")
    combined = normalize(f"{item_title} {_creator_text(item.get('creator'))}")
    if not combined:
        return False

    title_tokens = significant_tokens(track.title)
    if not title_tokens:
        return False
    tokens = set(combined.split())
    if len(title_tokens & tokens) / len(title_tokens) < 0.75:
        return False

    artist_names = (*track.artists, track.album_artist)
    if not any(artist_matches(name, tokens) for name in artist_names if name):
        return False

    title_norm = normalize(track.title)
    for term in JUNK_TERMS:
        if _contains_term(combined, term) and not _contains_term(title_norm, term):
            return False
    return True


def _audio_files(identifier: str) -> list[dict[str, Any]]:
    metadata = _get_json(METADATA_URL.format(identifier=quote(identifier)), None)
    if not isinstance(metadata, dict):
        return []
    files = metadata.get("files") or []
    audio: list[dict[str, Any]] = []
    for file_data in files:
        if not isinstance(file_data, dict):
            continue
        name = str(file_data.get("name") or "")
        if Path(name).suffix.lower() in AUDIO_EXTENSIONS:
            audio.append(file_data)
    return audio


def find_download(track: TrackRow) -> tuple[str, str, int] | None:
    """Best (identifier, filename, size) on the Internet Archive, if any."""
    artist = track.artists[0] if track.artists else track.album_artist
    for item in search_items(artist, track.title, 10):
        identifier = str(item.get("identifier") or "")
        if not identifier or not _item_is_plausible(track, item):
            continue
        title_tokens = significant_tokens(track.title)
        best: tuple[int, str, int] | None = None
        for file_data in _audio_files(identifier):
            name = str(file_data.get("name") or "")
            file_tokens = set(normalize(name).split())
            hits = len(title_tokens & file_tokens)
            size = int(file_data.get("size") or 0) if str(file_data.get("size") or "").isdigit() else 0
            if best is None or hits > best[0]:
                best = (hits, name, size)
        if best is not None and best[0] > 0:
            return identifier, best[1], best[2]
    return None


def download(track: TrackRow, destination_root: Path) -> Path | None:
    """Download a matching file into destination_root, or return None."""
    found = find_download(track)
    if found is None:
        return None
    identifier, filename, size = found
    target = destination_root / "Internet Archive" / identifier / filename
    if target.exists() and (size == 0 or target.stat().st_size == size):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    url = DOWNLOAD_URL.format(identifier=quote(identifier), name=quote(filename))
    _throttle()
    try:
        with requests.get(url, headers=HEADERS, stream=True, timeout=120) as response:
            response.raise_for_status()
            with target.open("wb") as handle:
                for chunk in response.iter_content(chunk_size=1 << 16):
                    handle.write(chunk)
    except requests.RequestException as error:
        log.warning("could not download %s from the Internet Archive: %s", filename, error)
        target.unlink(missing_ok=True)
        return None
    log.info("downloaded %s from the Internet Archive (%s)", filename, identifier)
    return target
