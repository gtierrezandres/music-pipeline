"""Environment-driven configuration for the music pipeline."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    slskd_url: str
    slskd_api_key: str | None
    music_dir: Path
    downloads_dir: Path
    state_dir: Path
    db_dir: Path
    beets_config: Path
    beets_db: Path
    playlist_name: str
    jellyfin_url: str | None
    jellyfin_api_key: str | None
    search_timeout_s: int
    download_timeout_s: int
    queue_timeout_s: int
    poll_interval_s: int
    ready_timeout_s: int
    max_attempts: int
    max_candidates: int
    max_parallel_downloads: int
    lyrics_workers: int


def _env(name: str, default: str | None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    return int(raw)


def load_config() -> Config:
    state_dir = Path(_env("STATE_DIR", "/state") or "/state")
    db_dir = Path(_env("DB_DIR", str(state_dir)) or str(state_dir))
    return Config(
        slskd_url=_env("SLSKD_URL", "http://slskd:5030") or "http://slskd:5030",
        slskd_api_key=_env("SLSKD_API_KEY", None),
        music_dir=Path(_env("MUSIC_DIR", "/music") or "/music"),
        downloads_dir=Path(_env("DOWNLOADS_DIR", "/downloads") or "/downloads"),
        state_dir=state_dir,
        db_dir=db_dir,
        beets_config=Path(_env("BEETS_CONFIG", str(Path(__file__).parent / "beets_config.yaml")) or ""),
        beets_db=db_dir / "beets.db",
        playlist_name=_env("PLAYLIST_NAME", "Liked Songs") or "Liked Songs",
        jellyfin_url=_env("JELLYFIN_URL", None),
        jellyfin_api_key=_env("JELLYFIN_API_KEY", None),
        search_timeout_s=_env_int("SEARCH_TIMEOUT_S", 60),
        download_timeout_s=_env_int("DOWNLOAD_TIMEOUT_S", 1800),
        queue_timeout_s=_env_int("QUEUE_TIMEOUT_S", 300),
        poll_interval_s=_env_int("POLL_INTERVAL_S", 5),
        ready_timeout_s=_env_int("READY_TIMEOUT_S", 900),
        max_attempts=_env_int("MAX_ATTEMPTS", 5),
        max_candidates=_env_int("MAX_CANDIDATES", 5),
        max_parallel_downloads=_env_int("MAX_PARALLEL_DOWNLOADS", 4),
        lyrics_workers=_env_int("LYRICS_WORKERS", 4),
    )


def require_slskd(config: Config) -> str:
    if not config.slskd_api_key:
        raise SystemExit("SLSKD_API_KEY must be set (see .env.example)")
    return config.slskd_api_key
