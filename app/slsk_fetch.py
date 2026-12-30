"""Soulseek download worker: search, rank, dispatch, import, retry.

Downloads are dispatched to slskd rather than awaited one at a time: up to
``max_parallel_downloads`` transfers are kept in flight while a reconcile loop
imports completed files, requeues failed ones and cancels stuck transfers.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from artwork import ensure_artist_image, sync_album_artwork, write_album_cover
from config import Config
from db import Database, utc_now
from internet_archive import download as archive_download
from library import (
    backfill_library_paths,
    cleanup_empty_dirs,
    import_download,
    library_has_track,
    library_path,
    refresh_jellyfin,
    write_playlist,
)
from lyrics import ensure_lyrics
from matching import build_query, clean_title, collect_candidates
from models import Candidate, FetchSummary, ReconcileResult, TrackRow
from slskd_client import (
    SlskdClient,
    SlskdError,
    SlskdUnavailableError,
    classify_transfer_state,
    is_remotely_queued,
)

log = logging.getLogger(__name__)

FAILED_TRANSFER_STATES = frozenset({"errored", "rejected", "timedout", "cancelled"})
CONNECTIVITY_STATUS_CODES = frozenset({0, 409, 502, 503, 504})
# One transfer per peer at a time: simultaneous requests make the Soulseek
# server's user lookups time out. Deferred tracks are retried after this delay.
DEFER_COOLDOWN_S = 300

# The user-address lookup behind an enqueue times out transiently (slskd waits
# 5s for the Soulseek server); retry the same candidate before giving up on it.
ENQUEUE_RETRIES = 3
ENQUEUE_RETRY_DELAY_S = 10


def find_downloaded_file(
    downloads_dir: Path, remote_filename: str, expected_size: int | None
) -> Path | None:
    relative = PurePosixPath(remote_filename.replace("\\", "/").lstrip("/"))
    direct = downloads_dir / relative
    if direct.is_file() and (expected_size is None or direct.stat().st_size == expected_size):
        return direct
    matches = sorted(downloads_dir.rglob(relative.name))
    if expected_size is not None:
        sized = [match for match in matches if match.stat().st_size == expected_size]
        if sized:
            matches = sized
    return matches[0] if matches else None


def _age_seconds(timestamp: str) -> float | None:
    try:
        then = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds()


def _count(value: object) -> int:
    """slskd returns the enqueued/failed transfers as lists, or counts."""
    if isinstance(value, (list, tuple)):
        return len(value)
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def _finish_track(config: Config, db: Database, track: TrackRow, path: Path) -> bool:
    db.update_status(track.spotify_id, "importing", None)
    track_number = track.track_number or db.track_number_hint(track)
    imported, detail = import_download(config, path, track, track_number)
    cleanup_empty_dirs(config.downloads_dir, path)
    if imported:
        final_path = library_path(config, track)
        if final_path is not None:
            db.set_library_path(track.spotify_id, str(final_path))
            artist_name = track.album_artist or (track.artists[0] if track.artists else "")
            if (final_path.parent / "cover.jpg").is_file():
                # The album already has a cover: make this new song match it.
                sync_album_artwork(final_path.parent)
            else:
                source = write_album_cover(
                    final_path.parent, [final_path], artist_name, track.album
                )
                if source == "none":
                    log.debug("no cover art found for %s", final_path.parent.name)
                else:
                    # Every song in the album shares the album's cover art.
                    sync_album_artwork(final_path.parent)
            ensure_artist_image(final_path.parent.parent, artist_name)
            ensure_lyrics(track, final_path)
        db.update_status(track.spotify_id, "done", None)
        log.info("imported %s - %s (%s)", ", ".join(track.artists), track.title, detail)
        write_playlist(config, db)
        return True
    db.update_status(track.spotify_id, "failed", detail)
    log.error("could not import %s: %s", path, detail)
    return False


def _requeue_or_fail(
    config: Config, db: Database, track: TrackRow, reason: str
) -> str:
    """Give the track another candidate unless its attempt budget is spent."""
    attempts = db.increment_attempts(track.spotify_id)
    if attempts >= config.max_attempts:
        db.update_status(track.spotify_id, "failed", reason)
        log.warning(
            "%s - %s: %s (attempts exhausted)",
            ", ".join(track.artists),
            track.title,
            reason,
        )
        return "failed"
    db.update_status(track.spotify_id, "pending", reason)
    log.info(
        "%s - %s: %s; requeueing for another candidate",
        ", ".join(track.artists),
        track.title,
        reason,
    )
    return "requeued"


def _reconcile_active(
    config: Config,
    db: Database,
    slskd: SlskdClient,
    tried: dict[str, set[tuple[str, str]]],
) -> ReconcileResult:
    done = 0
    failed = 0
    requeued: list[TrackRow] = []
    active = db.tracks_by_status(("downloading",), None)
    if not active:
        return ReconcileResult(done=0, failed=0, requeued=[])
    log.debug("reconciling %d in-flight transfers", len(active))

    for track in active:
        if not track.slsk_username or not track.slsk_filename:
            db.update_status(track.spotify_id, "failed", "missing transfer reference")
            failed += 1
            continue

        transfer = slskd.find_transfer(track.slsk_username, track.slsk_filename)
        if transfer is None:
            path = find_downloaded_file(
                config.downloads_dir, track.slsk_filename, track.slsk_size
            )
            if path is None:
                db.update_status(
                    track.spotify_id, "failed", "transfer disappeared before completion"
                )
                failed += 1
            elif _finish_track(config, db, track, path):
                done += 1
            else:
                failed += 1
            continue

        kind = classify_transfer_state(transfer.get("state"))
        transfer_id = str(transfer.get("id") or "")

        if kind == "succeeded":
            path = find_downloaded_file(
                config.downloads_dir, track.slsk_filename, track.slsk_size
            )
            if path is None:
                db.update_status(
                    track.spotify_id, "failed", "transfer succeeded but the file was not found on disk"
                )
                failed += 1
            elif _finish_track(config, db, track, path):
                done += 1
            else:
                failed += 1
        elif kind in FAILED_TRANSFER_STATES:
            if transfer_id:
                slskd.cancel_download(track.slsk_username, transfer_id)
            tried.setdefault(track.spotify_id, set()).add(
                (track.slsk_username, track.slsk_filename)
            )
            db.clear_transfer(track.spotify_id)
            outcome = _requeue_or_fail(config, db, track, f"transfer ended {kind}")
            if outcome == "failed":
                failed += 1
            else:
                requeued.append(track)
        else:
            age = _age_seconds(track.updated_at)
            remote_queued = is_remotely_queued(transfer.get("state"))
            timed_out = age is not None and (
                (remote_queued and age > config.queue_timeout_s)
                or age > config.download_timeout_s
            )
            if timed_out:
                if transfer_id:
                    slskd.cancel_download(track.slsk_username, transfer_id)
                tried.setdefault(track.spotify_id, set()).add(
                    (track.slsk_username, track.slsk_filename)
                )
                db.clear_transfer(track.spotify_id)
                reason = "stuck in the remote queue" if remote_queued else "transfer timed out"
                outcome = _requeue_or_fail(config, db, track, reason)
                if outcome == "failed":
                    failed += 1
                else:
                    requeued.append(track)
            # Otherwise the transfer is still progressing: leave it alone.

    return ReconcileResult(done=done, failed=failed, requeued=requeued)


def _search_candidates(
    config: Config, slskd: SlskdClient, track: TrackRow, query: str
) -> list[Candidate]:
    log.info("searching: %s", query)
    try:
        search_id = slskd.start_search(query, config.search_timeout_s)
    except SlskdError as error:
        if error.status_code not in CONNECTIVITY_STATUS_CODES:
            raise
        log.warning("search %r failed (%s); waiting for slskd to reconnect", query, error)
        slskd.wait_until_ready(config.ready_timeout_s, config.poll_interval_s)
        try:
            search_id = slskd.start_search(query, config.search_timeout_s)
        except SlskdError as retry_error:
            raise SlskdUnavailableError(
                f"could not start search {query!r}: {retry_error}", retry_error.status_code
            ) from retry_error

    # Poll while the search runs and stop as soon as enough candidates arrive;
    # waiting for the full timeout is only needed for rare tracks.
    deadline = time.monotonic() + config.search_timeout_s + 10
    candidates: list[Candidate] = []
    try:
        while time.monotonic() < deadline:
            search = slskd.get_search(search_id)
            candidates = collect_candidates(track, search, config.max_candidates)
            if len(candidates) >= config.max_candidates:
                log.debug("enough candidates for %r; stopping the search early", query)
                break
            state = str(search.get("state") or "").lower()
            if (
                "completed" in state
                or "cancelled" in state
                or "timedout" in state
                or "timed_out" in state
            ):
                break
            time.sleep(2)
    finally:
        try:
            slskd.delete_search(search_id)
        except SlskdError as error:
            log.warning("could not delete search %s: %s", search_id, error)

    log.info(
        "%s - %s [%s]: %d matching candidates",
        ", ".join(track.artists),
        track.title,
        query,
        len(candidates),
    )
    return candidates


def _search_with_fallback(
    config: Config, slskd: SlskdClient, track: TrackRow
) -> list[Candidate]:
    candidates = _search_candidates(config, slskd, track, build_query(track))
    if candidates:
        return candidates
    title_query = clean_title(track.title)
    if title_query and title_query != build_query(track):
        log.info("no candidates for the full query, retrying with a title-only query: %s", title_query)
        return _search_candidates(config, slskd, track, title_query)
    return candidates


def _enqueue_with_retries(
    slskd: SlskdClient, candidate: Candidate
) -> tuple[dict[str, object] | None, str | None]:
    """Enqueue one file, retrying slskd's transient user lookup timeouts."""
    last_error: str | None = None
    for attempt_number in range(1, ENQUEUE_RETRIES + 1):
        try:
            enqueued = slskd.enqueue(candidate.username, [(candidate.filename, candidate.size)])
        except SlskdError as error:
            last_error = str(error)
            if error.status_code == 500 and attempt_number < ENQUEUE_RETRIES:
                log.warning(
                    "enqueue attempt %d/%d timed out for %s; retrying in %ss",
                    attempt_number,
                    ENQUEUE_RETRIES,
                    candidate.username,
                    ENQUEUE_RETRY_DELAY_S,
                )
                time.sleep(ENQUEUE_RETRY_DELAY_S)
                continue
            return None, last_error
        if _count(enqueued.get("enqueued")) < 1:
            return enqueued, f"slskd did not enqueue the file: {enqueued}"
        return enqueued, None
    return None, last_error


def _try_internet_archive(config: Config, db: Database, track: TrackRow) -> str | None:
    """Download from archive.org when Soulseek has nothing. None if unavailable."""
    path = archive_download(track, config.downloads_dir)
    if path is None:
        return None
    pseudo = Candidate(
        username="Internet Archive",
        filename=path.name,
        size=path.stat().st_size,
        extension=path.suffix,
        bitrate=None,
        length_s=None,
        score=0.0,
    )
    db.record_attempt(track.spotify_id, pseudo, "downloaded", str(path))
    log.info(
        "%s - %s: using Internet Archive fallback",
        ", ".join(track.artists),
        track.title,
    )
    return "done" if _finish_track(config, db, track, path) else "failed"


def _dispatch_track(
    config: Config,
    db: Database,
    slskd: SlskdClient,
    track: TrackRow,
    tried: set[tuple[str, str]],
    busy_users: set[str],
) -> str:
    if track.attempts >= config.max_attempts:
        db.update_status(
            track.spotify_id, "failed", f"max attempts ({config.max_attempts}) reached"
        )
        return "failed"

    if library_has_track(config, track):
        db.update_status(track.spotify_id, "done", None)
        return "done"

    # Recovery: a previous run may have downloaded the file but never imported
    # it. Prefer the recorded transfer, then the last attempted candidate.
    remote: tuple[str, int | None] | None = None
    if track.slsk_filename:
        remote = (track.slsk_filename, track.slsk_size)
    else:
        last_attempt = db.last_attempt_file(track.spotify_id)
        if last_attempt is not None:
            remote = (last_attempt[1], last_attempt[2] or None)
    if remote is not None:
        path = find_downloaded_file(config.downloads_dir, remote[0], remote[1])
        if path is not None:
            log.info(
                "found an already downloaded file for %s - %s; importing it",
                ", ".join(track.artists),
                track.title,
            )
            return "done" if _finish_track(config, db, track, path) else "failed"

    candidates = _search_with_fallback(config, slskd, track)
    if not candidates:
        archive = _try_internet_archive(config, db, track)
        if archive is not None:
            return archive
        db.update_status(track.spotify_id, "failed", "no matching candidates")
        return "failed"

    fresh = [c for c in candidates if (c.username, c.filename) not in tried]
    if fresh and all(candidate.username in busy_users for candidate in fresh):
        log.info(
            "%s - %s: all candidate peers already have a transfer in flight; deferring",
            ", ".join(track.artists),
            track.title,
        )
        return "deferred"

    for candidate in fresh:
        if candidate.username in busy_users:
            continue
        key = (candidate.username, candidate.filename)
        tried.add(key)
        db.record_attempt(track.spotify_id, candidate, "selected", "")
        _enqueued, error = _enqueue_with_retries(slskd, candidate)
        if error is not None:
            db.record_attempt(track.spotify_id, candidate, "enqueue-failed", error)
            db.increment_attempts(track.spotify_id)
            log.warning(
                "could not enqueue %s from %s: %s; trying the next candidate",
                candidate.filename,
                candidate.username,
                error,
            )
            continue

        db.set_transfer(track.spotify_id, candidate.username, candidate.filename, candidate.size)
        busy_users.add(candidate.username)
        log.info("downloading: %s from %s", candidate.filename, candidate.username)
        return "dispatched"

    archive = _try_internet_archive(config, db, track)
    if archive is not None:
        return archive

    db.update_status(track.spotify_id, "failed", "all candidates exhausted")
    log.warning(
        "%s - %s: all candidates exhausted, marking failed", ", ".join(track.artists), track.title
    )
    return "failed"


def _dry_run_track(config: Config, slskd: SlskdClient, track: TrackRow) -> str:
    candidates = _search_with_fallback(config, slskd, track)
    if not candidates:
        return "failed"
    best = candidates[0]
    print(
        f"[dry-run] {', '.join(track.artists)} - {track.title} -> "
        f"{best.username}: {best.filename} ({best.extension}, score {best.score})"
    )
    return "skipped"


def write_report(config: Config, db: Database) -> Path:
    counts = db.counts()
    failed = db.failed_tracks()
    lines = [
        f"# Soulseek fetch report - {utc_now()}",
        "",
        (
            f"Done: {counts.get('done', 0)} · Failed: {counts.get('failed', 0)} · "
            f"Pending: {counts.get('pending', 0)} · In flight: {counts.get('downloading', 0)}"
        ),
        "",
        "## Failed tracks",
        "",
    ]
    if failed:
        lines.extend(["| Artist | Title | Reason |", "| --- | --- | --- |"])
        for track in failed:
            lines.append(
                f"| {', '.join(track.artists)} | {track.title} | {track.error or ''} |"
            )
    else:
        lines.append("None.")
    path = config.state_dir / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run_fetch(
    config: Config,
    db: Database,
    slskd: SlskdClient,
    statuses: tuple[str, ...],
    dry_run: bool,
    limit: int | None,
) -> FetchSummary:
    db.reset_transient_statuses()
    summary = FetchSummary(done=0, failed=0, skipped=0)
    queue = db.tracks_by_status(statuses, limit)
    log.info(
        "processing %d track(s) with status %s%s",
        len(queue),
        ", ".join(statuses),
        " (dry run)" if dry_run else "",
    )

    if dry_run:
        for track in queue:
            outcome = _dry_run_track(config, slskd, track)
            if outcome == "failed":
                summary.failed += 1
            else:
                summary.skipped += 1
    else:
        tried: dict[str, set[tuple[str, str]]] = {}
        parked: list[tuple[float, TrackRow]] = []
        stop = False
        backfill_library_paths(config, db)
        while not stop:
            try:
                result = _reconcile_active(config, db, slskd, tried)
            except SlskdError as error:
                log.warning("slskd error while reconciling (%s); waiting for it to come back", error)
                try:
                    slskd.wait_until_ready(config.ready_timeout_s, config.poll_interval_s)
                except SlskdUnavailableError as unavailable:
                    log.error("slskd is unavailable, stopping this run: %s", unavailable)
                    break
                continue
            summary.done += result.done
            summary.failed += result.failed
            queue.extend(result.requeued)

            now = time.monotonic()
            still_parked: list[tuple[float, TrackRow]] = []
            for wake_at, parked_track in parked:
                if wake_at <= now:
                    queue.append(parked_track)
                else:
                    still_parked.append((wake_at, parked_track))
            parked = still_parked

            active = db.tracks_by_status(("downloading",), None)
            busy_users = {row.slsk_username for row in active if row.slsk_username}
            in_flight = len(active)
            while in_flight < config.max_parallel_downloads and queue:
                track = queue.pop(0)
                try:
                    outcome = _dispatch_track(
                        config,
                        db,
                        slskd,
                        track,
                        tried.setdefault(track.spotify_id, set()),
                        busy_users,
                    )
                except SlskdUnavailableError as error:
                    log.error("slskd is unavailable, stopping this run: %s", error)
                    queue.insert(0, track)
                    stop = True
                    break
                except SlskdError as error:
                    log.error(
                        "slskd error while processing %s - %s: %s",
                        ", ".join(track.artists),
                        track.title,
                        error,
                    )
                    summary.skipped += 1
                    continue
                if outcome == "dispatched":
                    in_flight += 1
                elif outcome == "deferred":
                    parked.append((time.monotonic() + DEFER_COOLDOWN_S, track))
                elif outcome == "done":
                    summary.done += 1
                elif outcome == "failed":
                    summary.failed += 1
                else:
                    summary.skipped += 1

            if not stop and not queue and in_flight == 0 and not parked:
                break
            if not stop:
                time.sleep(config.poll_interval_s)

        refresh_jellyfin(config)
        write_playlist(config, db)

    report_path = write_report(config, db)
    print(
        f"Done: {summary.done} · Failed: {summary.failed} · "
        f"Skipped: {summary.skipped} · Report: {report_path}"
    )
    return summary
