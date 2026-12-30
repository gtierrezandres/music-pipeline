"""Command line entry point for the Exportify CSV -> Soulseek -> Jellyfin pipeline."""

from __future__ import annotations

import argparse
import logging
import sys

from config import load_config, require_slskd
from csv_import import import_exportify_csv
from db import Database
from library import (
    backfill_artwork,
    fix_artist_artwork,
    sync_library_artwork,
    tidy_library,
    write_playlist,
)
from lyrics import backfill_lyrics
from slsk_fetch import run_fetch
from slskd_client import SlskdClient


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="music-fetcher",
        description="Exportify CSV -> Soulseek -> Jellyfin pipeline",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    import_csv = sub.add_parser("import-csv", help="import an Exportify CSV of liked songs")
    import_csv.add_argument("source", help="CSV file path, or - to read stdin")

    fetch = sub.add_parser("fetch", help="download new (pending) tracks from Soulseek")
    fetch.add_argument("--dry-run", action="store_true", help="search and rank, but do not download")
    fetch.add_argument("--limit", type=int, default=None, help="process at most N tracks")

    retry = sub.add_parser("retry", help="retry previously failed tracks (suitable for cron)")
    retry.add_argument("--dry-run", action="store_true", help="search and rank, but do not download")
    retry.add_argument("--limit", type=int, default=None, help="process at most N tracks")

    pipeline = sub.add_parser("pipeline", help="import a CSV, then download pending tracks")
    pipeline.add_argument(
        "--csv",
        metavar="PATH",
        required=True,
        help="Exportify CSV to import (use - for stdin)",
    )
    pipeline.add_argument("--dry-run", action="store_true", help="search and rank, but do not download")
    pipeline.add_argument("--limit", type=int, default=None, help="process at most N tracks")

    sub.add_parser("status", help="show track counts by state")
    sub.add_parser(
        "backfill-artwork",
        help="fetch missing cover/artist artwork for the existing library",
    )
    fix_artwork = sub.add_parser(
        "fix-artwork",
        help="rewrite an artist's covers from MusicBrainz (when embedded art is wrong)",
    )
    fix_artwork.add_argument(
        "artists",
        nargs="+",
        metavar="ARTIST",
        help="one or more artist names, e.g. 'Bad Bunny' 'Frank Ocean'",
    )
    tidy = sub.add_parser(
        "tidy-library",
        help="merge duplicate album folders and quarantine conflicting copies",
    )
    tidy.add_argument(
        "--apply",
        action="store_true",
        help="actually move files (default: report only)",
    )
    sub.add_parser("fetch-lyrics", help="fetch missing .lrc lyrics for the existing library")
    sub.add_parser(
        "sync-artwork",
        help="embed each album's cover.jpg into every song of that album",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config()

    db = Database(config.db_dir / "state.db")
    try:
        if args.command == "import-csv":
            summary = import_exportify_csv(config, db, args.source)
            playlist = write_playlist(config, db)
            print(
                f"CSV imported: {summary.seen} tracks read, "
                f"{summary.inserted} new, {summary.skipped_local} skipped; "
                f"playlist rewritten at {playlist}"
            )
            return 0

        if args.command == "status":
            counts = db.counts()
            if not counts:
                print("No tracks yet. Run `import-csv` or `pipeline` first.")
            for status in sorted(counts):
                print(f"{status}: {counts[status]}")
            return 0

        if args.command == "backfill-artwork":
            covers, artists = backfill_artwork(config, db)
            print(f"cover.jpg written for {covers} album(s), artist.jpg for {artists} artist(s)")
            return 0

        if args.command == "fix-artwork":
            for artist in args.artists:
                covers, artists = fix_artist_artwork(config, db, artist)
                print(
                    f"{artist}: cover.jpg rewritten for {covers} album(s), "
                    f"artist.jpg for {artists} artist(s)"
                )
            return 0

        if args.command == "tidy-library":
            groups, quarantined = tidy_library(config, db, args.apply)
            if args.apply:
                print(f"merged {groups} duplicate album group(s), quarantined {quarantined} file(s)")
            return 0

        if args.command == "fetch-lyrics":
            written, missing = backfill_lyrics(config, db)
            print(f"lyrics written for {written} track(s), not found for {missing}")
            return 0

        if args.command == "sync-artwork":
            embedded, already_ok, skipped = sync_library_artwork(config, db)
            playlist = write_playlist(config, db)
            print(
                f"embedded cover art into {embedded} file(s), {already_ok} already up to date, "
                f"{skipped} skipped; playlist rewritten at {playlist}"
            )
            return 0

        slskd = SlskdClient(config.slskd_url, require_slskd(config), 30)

        if args.command == "pipeline":
            summary = import_exportify_csv(config, db, args.csv)
            print(
                f"CSV imported: {summary.seen} tracks read, "
                f"{summary.inserted} new, {summary.skipped_local} skipped"
            )
            run_fetch(
                config,
                db,
                slskd,
                statuses=("pending",),
                dry_run=args.dry_run,
                limit=args.limit,
            )
            return 0

        if args.command == "fetch":
            run_fetch(
                config,
                db,
                slskd,
                statuses=("pending",),
                dry_run=args.dry_run,
                limit=args.limit,
            )
            return 0

        if args.command == "retry":
            if not args.dry_run:
                reset = db.reset_attempts()
                logging.getLogger(__name__).info(
                    "reset the attempt budget for %d failed tracks", reset
                )
            run_fetch(
                config,
                db,
                slskd,
                statuses=("failed",),
                dry_run=args.dry_run,
                limit=args.limit,
            )
            return 0
    finally:
        db.close()

    return 1


if __name__ == "__main__":
    sys.exit(main())
