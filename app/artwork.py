"""Album and artist artwork: embedded art first, then iTunes/Wikipedia."""

from __future__ import annotations

import base64
import logging
import time
from pathlib import Path

import requests
from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from matching import AUDIO_EXTENSIONS, normalize

log = logging.getLogger(__name__)

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
MUSICBRAINZ_RELEASE_GROUP_URL = "https://musicbrainz.org/ws/2/release-group"
COVER_ART_ARCHIVE_URL = "https://coverartarchive.org/release-group/{mbid}/front-500"
WIKIPEDIA_API_URL = "https://{host}/w/api.php"
WIKIPEDIA_HOSTS = ("en.wikipedia.org", "es.wikipedia.org")
# Wikimedia and some CDNs require a descriptive User-Agent; MusicBrainz
# asks for one with contact information.
HEADERS = {
    "User-Agent": "music-pipeline/1.0 (https://github.com/gtierrezandres/music-pipeline)"
}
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
        if name == "metadata_block_picture":
            try:
                raw = base64.b64decode(tags[key][0])
                return Picture(raw).data
            except (ValueError, IndexError):
                continue
    return None


def _best_itunes_album(
    results: list[dict[str, object]], artist: str, album: str
) -> dict[str, object] | None:
    """The result whose collection really is this album (iTunes search is fuzzy)."""
    album_norm = normalize(album)
    artist_norm = normalize(artist)
    if not album_norm:
        return None
    best: dict[str, object] | None = None
    best_score = 0.0
    for result in results:
        collection = normalize(str(result.get("collectionName") or ""))
        artist_name = normalize(str(result.get("artistName") or ""))
        if not collection or album_norm not in collection:
            continue
        score = 1.0
        if artist_norm and artist_norm.split()[0] in artist_name.split():
            score += 1.0
        if score > best_score:
            best = result
            best_score = score
    return best


def itunes_album_art(artist: str, album: str) -> bytes | None:
    query = f"{artist} {album}".strip()
    if not query:
        return None
    _throttle()
    try:
        response = requests.get(
            ITUNES_SEARCH_URL,
            params={"term": query, "entity": "album", "limit": 10},
            headers=HEADERS,
            timeout=15,
        )
        response.raise_for_status()
        results = response.json().get("results") or []
    except (requests.RequestException, ValueError) as error:
        log.warning("could not look up album artwork for %s: %s", query, error)
        return None
    match = _best_itunes_album(results, artist, album)
    if match is None:
        log.info("no confident iTunes match for %s - %s", artist, album)
        return None
    url = str(match.get("artworkUrl100") or "").replace("100x100bb", "1000x1000bb")
    return _download_image(url, f"album artwork for {artist} - {album}")


def musicbrainz_album_art(artist: str, album: str) -> bytes | None:
    """Front cover from the Cover Art Archive for an exact release-group match."""
    if not artist or not album:
        return None
    params = {
        "query": f'artist:"{artist}" AND releasegroup:"{album}"',
        "fmt": "json",
        "limit": 5,
    }
    response: requests.Response | None = None
    for attempt in range(1, 6):
        _throttle()
        try:
            response = requests.get(
                MUSICBRAINZ_RELEASE_GROUP_URL,
                params=params,
                headers=HEADERS,
                timeout=15,
            )
        except requests.RequestException as error:
            log.warning("could not look up MusicBrainz artwork for %s - %s: %s", artist, album, error)
            return None
        if response.status_code not in (429, 503):
            break
        # MusicBrainz's search service sheds load with 503 + Retry-After.
        retry_after = response.headers.get("Retry-After", "")
        delay = int(retry_after) if retry_after.isdigit() else attempt * 2
        delay = min(max(delay, 2), 30)
        log.warning(
            "MusicBrainz is busy (HTTP %d, attempt %d/5); retrying in %ds",
            response.status_code,
            attempt,
            delay,
        )
        time.sleep(delay)
    if response is None or response.status_code != 200:
        log.warning(
            "could not look up MusicBrainz artwork for %s - %s: HTTP %s",
            artist,
            album,
            response.status_code if response is not None else "unknown",
        )
        return None
    try:
        groups = response.json().get("release-groups") or []
    except ValueError as error:
        log.warning("could not parse MusicBrainz artwork for %s - %s: %s", artist, album, error)
        return None

    album_norm = normalize(album)
    for group in groups:
        title = normalize(str(group.get("title") or ""))
        if not title or album_norm not in title:
            continue
        credits = " ".join(
            str(credit.get("name") or "") for credit in group.get("artist-credit") or []
        )
        if normalize(artist).split()[0] not in normalize(credits).split():
            continue
        mbid = str(group.get("id") or "")
        if not mbid:
            continue
        return _download_image(
            COVER_ART_ARCHIVE_URL.format(mbid=mbid),
            f"Cover Art Archive artwork for {artist} - {album}",
        )
    log.info("no MusicBrainz release-group match for %s - %s", artist, album)
    return None


def image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "image/webp"
    return "image/jpeg"


def _embed_id3(tags: ID3, data: bytes) -> None:
    for key in list(tags.keys()):
        if str(key).startswith("APIC"):
            del tags[key]
    tags.add(
        APIC(
            encoding=3,
            mime=image_mime(data),
            type=3,
            desc="Cover",
            data=data,
        )
    )


def embed_cover(track_path: Path, data: bytes) -> bool:
    """Replace the embedded artwork of an audio file with ``data``."""
    audio = MutagenFile(track_path)
    if audio is None:
        return False

    if isinstance(audio, FLAC):
        audio.clear_pictures()
        picture = Picture()
        picture.data = data
        picture.type = 3
        picture.mime = image_mime(data)
        picture.desc = "Cover"
        audio.add_picture(picture)
    elif isinstance(audio, MP4):
        image_format = (
            MP4Cover.FORMAT_PNG if image_mime(data) == "image/png" else MP4Cover.FORMAT_JPEG
        )
        audio["covr"] = [MP4Cover(data, imageformat=image_format)]
    elif isinstance(audio, (OggVorbis, OggOpus)):
        picture = Picture()
        picture.data = data
        picture.type = 3
        picture.mime = image_mime(data)
        picture.desc = "Cover"
        audio["metadata_block_picture"] = [
            base64.b64encode(picture.write()).decode("ascii")
        ]
    else:
        # MP3, WAV and AIFF store their tags as ID3.
        if audio.tags is None:
            try:
                audio.add_tags()
            except Exception as error:  # noqa: BLE001 - unsupported container
                log.debug("could not add tags to %s: %s", track_path.name, error)
                return False
        if not isinstance(audio.tags, ID3):
            log.debug(
                "unsupported tag type %s for %s", type(audio.tags).__name__, track_path.name
            )
            return False
        _embed_id3(audio.tags, data)

    audio.save()
    return True


def sync_album_artwork(album_dir: Path) -> tuple[int, int, int]:
    """Make every song in an album folder carry the folder's cover.jpg.

    Returns (embedded, already_ok, skipped).
    """
    cover = album_dir / "cover.jpg"
    if not cover.is_file():
        return 0, 0, 0
    data = cover.read_bytes()
    embedded = 0
    already_ok = 0
    skipped = 0
    for entry in sorted(album_dir.iterdir()):
        if not (entry.is_file() and entry.suffix.lower() in AUDIO_EXTENSIONS):
            continue
        current = embedded_cover(entry)
        if current == data:
            already_ok += 1
            continue
        try:
            if embed_cover(entry, data):
                embedded += 1
            else:
                skipped += 1
        except Exception as error:  # noqa: BLE001 - one bad file must not stop the batch
            log.warning("could not embed cover into %s: %s", entry, error)
            skipped += 1
    return embedded, already_ok, skipped


def save_album_cover(album_dir: Path, data: bytes) -> None:
    """Write cover.jpg for an album folder and embed it into all its songs."""
    album_dir.mkdir(parents=True, exist_ok=True)
    (album_dir / "cover.jpg").write_bytes(data)
    sync_album_artwork(album_dir)


def write_album_cover(
    album_dir: Path, track_files: list[Path], artist: str, album: str
) -> str:
    """Write cover.jpg next to the album and embed it into every song.

    Returns the art source used.
    """
    data: bytes | None = None
    source = "none"
    for track_file in track_files:
        data = embedded_cover(track_file)
        if data:
            source = "embedded"
            break

    if data is None:
        data = musicbrainz_album_art(artist, album)
        if data:
            source = "musicbrainz"

    if data is None:
        data = itunes_album_art(artist, album)
        if data:
            source = "itunes"

    if data is None:
        return "none"

    save_album_cover(album_dir, data)
    return source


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
