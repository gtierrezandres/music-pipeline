"""Candidate query building, filtering and ranking for Soulseek search results."""

from __future__ import annotations

import math
import re
import unicodedata
from pathlib import PurePosixPath
from typing import Any

from models import Candidate, Track, TrackRow

LOSSLESS_EXTENSIONS = frozenset({".flac", ".wav", ".aiff", ".aif", ".ape", ".wv"})
LOSSY_EXTENSIONS = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".opus"})
AUDIO_EXTENSIONS = LOSSLESS_EXTENSIONS | LOSSY_EXTENSIONS

STOPWORDS = frozenset(
    {"the", "a", "an", "and", "of", "to", "in", "on", "for", "with", "from", "feat", "ft", "vs"}
)

JUNK_TERMS = (
    "live",
    "remix",
    "instrumental",
    "karaoke",
    "cover",
    "demo",
    "acoustic",
    "sped up",
    "nightcore",
    "8d",
    "reprise",
    "tribute",
    # common non-English markers for live/alternate versions
    "en vivo",
    "ao vivo",
    "en directo",
    "en concert",
    "concert",
    "acustico",
    "acústico",
)

_REMOVE_BRACKETS = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_REMOVE_EDITION = re.compile(
    r"\s*[-–]\s*(remaster(ed)?|deluxe|expanded|anniversary|special edition|mono|stereo|"
    r"radio edit|single version)\b.*$",
    re.IGNORECASE,
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def significant_tokens(text: str) -> set[str]:
    return {
        token
        for token in normalize(text).split()
        if token not in STOPWORDS and (len(token) > 1 or token.isdigit())
    }


def clean_title(title: str) -> str:
    cleaned = _REMOVE_EDITION.sub("", title)
    cleaned = _REMOVE_BRACKETS.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip() or title


def build_query(track: Track | TrackRow) -> str:
    artist = track.artists[0] if track.artists else track.album_artist
    return f"{artist} {clean_title(track.title)}"


def _extension(file_data: dict[str, Any], filename: str) -> str:
    raw = str(file_data.get("extension") or "").lower().lstrip(".")
    if raw:
        return f".{raw}"
    return PurePosixPath(filename.replace("\\", "/")).suffix.lower()


def _artist_matches(name: str, tokens: set[str]) -> bool:
    parts = [
        token
        for token in normalize(name).split()
        if token not in STOPWORDS and (len(token) > 1 or token.isdigit())
    ]
    if not parts:
        return False
    hits = set(parts) & tokens
    # The first significant word is usually the distinctive part of the name
    # ("Foo" Fighters, Tyler the Creator); require it plus half of the rest.
    if parts[0] not in hits:
        return False
    return len(hits) >= max(1, math.ceil(len(parts) / 2))


def _contains_term(text: str, term: str) -> bool:
    if " " in term:
        return term in text
    return term in text.split()


def _normalize_bitrate(bitrate: Any) -> int | None:
    if not isinstance(bitrate, (int, float)) or not bitrate:
        return None
    value = int(bitrate)
    if value > 10000:
        value = value // 1000
    return value


def score_candidate(
    track: Track | TrackRow, response: dict[str, Any], file_data: dict[str, Any]
) -> Candidate | None:
    filename = str(file_data.get("filename") or "")
    extension = _extension(file_data, filename)
    if extension not in AUDIO_EXTENSIONS:
        return None

    path_norm = normalize(filename)
    tokens = set(path_norm.split())

    title_tokens = significant_tokens(track.title)
    if not title_tokens:
        return None
    title_hits = len(title_tokens & tokens) / len(title_tokens)
    if title_hits < 0.75:
        return None

    artist_names = (*track.artists, track.album_artist)
    if not any(_artist_matches(name, tokens) for name in artist_names if name):
        return None

    title_norm = normalize(track.title)
    for term in JUNK_TERMS:
        if _contains_term(path_norm, term) and not _contains_term(title_norm, term):
            return None

    length_s: int | None = None
    raw_length = file_data.get("length")
    if isinstance(raw_length, (int, float)) and raw_length:
        length_s = int(raw_length)

    delta_s: float | None = None
    if length_s is not None and track.duration_ms > 0:
        delta_s = abs(length_s * 1000 - track.duration_ms) / 1000
        if delta_s > 15:
            return None

    bitrate = _normalize_bitrate(file_data.get("bitRate"))
    score = 0.0
    if extension in LOSSLESS_EXTENSIONS:
        score += 50
    elif extension == ".mp3":
        if bitrate is None:
            score += 10
        elif bitrate >= 320:
            score += 30
        elif bitrate >= 256:
            score += 24
        elif bitrate >= 192:
            score += 16
        else:
            score += 5
    elif extension in LOSSY_EXTENSIONS:
        score += 25 if (bitrate or 0) >= 256 else 15

    if delta_s is not None and delta_s <= 3:
        score += 10
    if response.get("hasFreeUploadSlot"):
        score += 10
    score -= min(int(response.get("queueLength") or 0), 20) * 0.5
    score += min(int(response.get("uploadSpeed") or 0) / 1_000_000, 5)
    score += title_hits * 5

    raw_size = file_data.get("size")
    return Candidate(
        username=str(response.get("username") or ""),
        filename=filename,
        size=int(raw_size) if isinstance(raw_size, (int, float)) else 0,
        extension=extension,
        bitrate=bitrate,
        length_s=length_s,
        score=round(score, 2),
    )


def collect_candidates(
    track: Track | TrackRow, search: dict[str, Any], limit: int
) -> list[Candidate]:
    candidates: list[Candidate] = []
    seen: set[tuple[str, str]] = set()
    for response in search.get("responses") or []:
        for file_data in response.get("files") or []:
            candidate = score_candidate(track, response, file_data)
            if candidate is None:
                continue
            key = (candidate.username, candidate.filename)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(candidate)
    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    return candidates[:limit]
