# music-pipeline

Takes your Spotify liked songs (exported as CSV with
[Exportify](https://exportify.net)), downloads matching audio from the
Soulseek network through [slskd](https://slskd.org), tags and organizes the
files with [beets](https://beets.io), and drops them into a Jellyfin music
library.

```
Exportify CSV ──► import ──► SQLite queue
                                │
                                ▼
                     worker ──► slskd ──► Soulseek
                                │
                                ▼
                   downloads ──► beets ──► /music ──► Jellyfin
```

- **import** – Exportify CSV → SQLite (`state.db`)
- **fetch** – search slskd, rank candidates, download in parallel, import with beets

Because the liked list is assumed to be static, the workflow is one-shot plus
an optional daily retry:

```bash
docker compose run --rm app pipeline --csv /state/Liked_Songs.csv
docker compose run --rm app retry        # later: retry leftovers
```

## Requirements

- Docker with Compose v2
- A Soulseek account
- Your liked songs exported from Exportify (see below)
- Port `50300/tcp` reachable from the internet (port forward or UPnP) for good
  search results. If you run a VPN, the VPN provider must support inbound
  port forwarding.
- Optional: a Jellyfin API key to trigger library scans

## Getting your liked songs from Exportify

Exportify turns a Spotify playlist into a CSV - no Spotify developer app or
API access needed.

1. Open <https://exportify.net>.
2. Click **Log in with Spotify** and authorize read access to your library.
3. In the playlist list, find **Liked Songs** (Exportify shows your saved
   tracks as a playlist) and click **Export** next to it.
4. Your browser downloads a CSV named after the playlist, e.g.
   `Liked Songs.csv`. Rename it if you like (`Liked_Songs.csv`).
5. Copy it to the machine running the pipeline, into the folder mounted as
   `/state` - in this repo that is `data/state/`:
   ```bash
   cp ~/Downloads/Liked_Songs.csv data/state/
   ```
6. Feed it to the pipeline (see Quick start) - `pipeline --csv
   /state/Liked_Songs.csv`, or `import-csv` first and `fetch` separately.

The importer recognizes the Exportify columns by header name across several
Exportify versions (`Track URI`/`Track ID`, `Track Name`, `Artist Name(s)`,
`Album Artist Name(s)`, `Album Name`, `Release Date`, `Duration (ms)`,
`ISRC`, `Added At`, …), ignores extra columns such as `Genres` or `Tempo`, and
skips local files. To re-export later, repeat the steps - re-importing the same
CSV is idempotent.

## Quick start

```bash
cp .env.example .env      # fill in Soulseek + slskd values
mkdir -p data/music data/downloads data/incomplete data/state
docker compose build app
docker compose up -d slskd
```

Open <http://localhost:5030>, log in, and confirm slskd shows **connected** to
the Soulseek network. Then:

```bash
# put your Exportify CSV in data/state first
docker compose run --rm app pipeline --csv /state/Liked_Songs.csv
```

Progress: `docker logs -f music-fetch` after starting a detached run, or
`docker compose run --rm app status`.

## Configuration

Copy `.env.example` to `.env`. Only the first group is required.

| Variable | Meaning |
| --- | --- |
| `SLSK_USERNAME`, `SLSK_PASSWORD` | Your Soulseek network account |
| `SLSKD_USERNAME`, `SLSKD_PASSWORD` | slskd web UI login |
| `SLSKD_API_KEY` | 16-255 char key the app uses to call slskd |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY` | Optional: trigger a library scan after imports |
| `PUID`, `PGID` | User that owns files written to the volumes |
| `SEARCH_TIMEOUT_S` | Max wait for search results (default 60) |
| `DOWNLOAD_TIMEOUT_S` | Max lifetime of one transfer (default 1800) |
| `QUEUE_TIMEOUT_S` | Max time in a peer's remote queue (default 300) |
| `POLL_INTERVAL_S` | Reconcile interval (default 5) |
| `READY_TIMEOUT_S` | Max wait for slskd to reconnect (default 900) |
| `MAX_PARALLEL_DOWNLOADS` | Transfers kept in flight (default 4) |
| `MAX_ATTEMPTS` | Candidates tried per track before it fails (default 5) |
| `MAX_CANDIDATES` | Candidates kept per search (default 5) |

## Commands

| Command | What it does |
| --- | --- |
| `app import-csv FILE` | Import an Exportify CSV (`-` reads stdin) |
| `app pipeline --csv FILE` | Import the CSV, then download all pending tracks |
| `app fetch` | Download pending tracks only |
| `app retry` | Reset the attempt budget and retry failed tracks |
| `app status` | Counts per state |
| `app backfill-artwork` | Fill in missing/wrong cover.jpg and artist.jpg for the library |
| `app fix-artwork ARTIST` | Rewrite one artist's covers from MusicBrainz/CAA |
| `app tidy-library [--apply]` | Merge split album folders, quarantine conflicts (report-only without `--apply`) |
| `app fetch-lyrics` | Fetch missing .lrc lyrics for the existing library |
| `app sync-artwork` | Embed each album's cover.jpg into every song of that album |
| `app fetch --dry-run --limit 5` | Search and rank without downloading |

`--dry-run` and `--limit N` also work on `pipeline` and `retry`. `-v` before the
subcommand enables debug logging.

## How downloading works

For each track the app searches `Artist Title` on Soulseek (falling back to a
title-only query when the network returns nothing for a name) and scores the
results:

- audio files only; title and artist tokens must match the filename/path
- live/remix/instrumental/karaoke/cover versions are rejected unless the title
  itself says so (English and common Spanish markers)
- duration must be within ~15s when slskd reports it
- FLAC > WAV > 320 kbps MP3 > lower bitrates, with bonuses for free upload
  slots, fast uploaders and short queues

The worker dispatches instead of waiting: up to `MAX_PARALLEL_DOWNLOADS`
transfers run at once (one per peer), while a reconcile loop imports finished
files, requeues failed transfers for another candidate, and cancels transfers
stuck in a peer's queue. Searches stop early once enough candidates are found.
Tracks that exhaust their candidates are marked `failed` and listed in
`report.md`.

When Soulseek has nothing for a track, the Internet Archive (archive.org) is
searched as a fallback: items must match the artist and title, and live or
alternate versions are rejected by the same rules. This mostly helps with
public-domain, netlabel and archive releases - commercial studio tracks are
rarely there.

The queue is durable: state lives in SQLite, slskd keeps its transfers between
runs, and an interrupted run resumes on the next one.

## Jellyfin

`data/music` is the library folder - point Jellyfin's music library at it (or
at the same host path). With `JELLYFIN_URL` and `JELLYFIN_API_KEY` set, a scan
is triggered after each run; otherwise Jellyfin's scheduled scan picks files up.

## Artwork

Each import also writes artwork next to the music:

- `cover.jpg` per album folder - taken from the file's own embedded artwork
  when available (the sharer's rip art is usually the correct release), with
  MusicBrainz/Cover Art Archive and iTunes album lookups as fallbacks.
- `artist.jpg` per artist folder - the artist photo from Wikipedia (English,
  then Spanish), using a descriptive User-Agent as Wikimedia requires.

`app backfill-artwork` re-runs this over the whole library. Embedded art is
normally right, but if an artist's covers are wrong (e.g. a file tagged with a
different single's art), `app fix-artwork "Artist Name"` rewrites them from
MusicBrainz, which is matched by exact release-group title.

New imports also embed the album cover into every song of the album, so all
tracks in a folder carry the same artwork. To apply that to an existing
library (and to create a missing `cover.jpg` from embedded art):

```bash
docker compose run --rm app sync-artwork
```

## Daily retry cron

After the initial pipeline, leftovers are usually tracks whose uploaders were
offline or queued. `retry` exits immediately when nothing is failed:

```cron
0 4 * * * cd /path/to/music && docker compose run --rm app retry >> data/state/retry.log 2>&1
```

Stop the cron once `data/state/report.md` shows no failed tracks.

## Data layout

```
data/music             Jellyfin library (also shared back to Soulseek)
data/downloads         slskd download directory
data/incomplete        slskd partial downloads
data/state             Liked_Songs.csv, report.md, beets cache
state-db volume        state.db (queue) + beets.db (library index)
```

The SQLite databases live in the Docker named volume `music-pipeline_state-db`
because macOS bind mounts (virtiofs) are not reliable for SQLite. Inspect them
with:

```bash
docker compose run --rm app status
docker run --rm -v music-pipeline_state-db:/db alpine sh -c "sqlite3 /db/state.db 'SELECT status, COUNT(*) FROM tracks GROUP BY status'"
```

## Troubleshooting

- **No search results** – check the slskd UI: connected? Is `50300/tcp`
  forwarded? Many users block downloaders who share nothing; slskd shares
  `data/music` read-only, so an empty library limits you.
- **`could not enqueue ... wait timed out`** – slskd's user lookup against the
  Soulseek server is transient; the worker retries the same peer, then moves
  on, and the `retry` pass catches the rest.
- **Wrong version downloaded** – inspect `data/state/report.md`; tune
  `JUNK_TERMS`/scoring in `app/matching.py`.
- **Permission errors** – set `PUID`/`PGID` in `.env` to the owner of `data/`.
- **beets can't identify a track** – the app tags it from the CSV metadata and
  imports it as-is; files beets still refuses stay in `data/downloads` and are
  reported as failed.
- **VPN + Tailscale on the same machine** – the VPN can hijack routes or block
  the Tailscale interface; split-tunnel `100.64.0.0/10` if remote access to the
  server breaks.
