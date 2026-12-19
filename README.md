# iptv-sync

Synchronises [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) channels with `playlists.toml` and can refresh
the Jellyfin guide. Each run refreshes playlists, probes streams and merges same-name channels with fallbacks in
playlist order. It deletes undeclared M3U accounts and XMLTV sources, except Dispatcharr's locked `custom` account.

HLS channels whose audio is a separate playlist play through ffmpeg, the others through streamlink.
For separate audio, a launcher waits up to four seconds for the best variant and its audio to align so Jellyfin
can detect both tracks at startup.
Viewers who join a running channel start 20 seconds behind live to keep enough buffered data between segments.

## Usage

Run `ghcr.io/fly-elf/iptv-sync:0.5.0` once per sync. The image supports amd64 and arm64, an arbitrary UID and a
read-only root filesystem. Mount `playlists.toml` read-only and use a writable XMLTV cache mount if Jellyfin cache
clearing is enabled.

Run `docker compose run --rm iptv-sync` from the existing Jellyfin Compose project to use its local build.

### Nightly runs

`dispatcharr-sync` validates the whole file before contacting Dispatcharr. It skips an enabled playlist when its
index cannot be downloaded or parsed, its M3U account reports an error, or fewer than half its probed streams
respond. It writes one `skipped <name>: <reason>` line to stderr per failure. A failed XMLTV import only warns.

| Exit | Result |
|------|--------|
| 0 | Sync complete, including runs with no changes |
| 1 | Invalid configuration, service failure or all enabled playlists skipped |
| 2 | Some playlists skipped and the others synced |

The sync checks incoming streams before refreshing accounts. It leaves skipped channels alone and keeps skipped
streams in place on shared channels. A failed playlist alone cannot hide a shared channel. Dispatcharr manages
its own stream expiry and background refreshes independently.

### Playlist options

The [Free-TV Italy example](examples/playlists.toml) lists all guide aliases. Each playlist can define its own.

```toml
[playlist.epg]
"open-epg italy" = "https://www.open-epg.com/files/italy.xml.gz"

[playlist.epg_by_id]
"TV2000.va" = ["open-epg italy", "TV2000.it"]

[playlist.audio_delay]
"https://example.com/RAI2/Live.m3u8" = 1.724
```

For new or unlinked channels the sync tries `epg_by_id`, the normalised `tvg-id`, `epg_by_name`, then display names
if `epg_match_names = true`. A missing guide ID falls through to the next rule. Both tables must name a source in
that playlist's `epg` table. There are no built-in aliases.

The optional `[playlist.audio_delay]` table delays separate audio by more than 0 and up to 2.5 seconds per exact M3U
stream URL, with no transcoding.

### Environment

Set either a Dispatcharr API key or a password. Password login creates the first administrator when needed.

| Variable | Default or purpose |
|----------|--------------------|
| `DISPATCHARR_API_KEY` | Takes precedence when both credentials are set |
| `DISPATCHARR_USERNAME` | `admin` |
| `DISPATCHARR_PASSWORD` | Password for the Dispatcharr account |
| `DISPATCHARR_URL` | `http://dispatcharr:9191` |
| `IPTV_PLAYLISTS` | `/app/playlists.toml` |
| `JELLYFIN_API_KEY` | Optional, enables guide refresh when channels change |
| `JELLYFIN_URL` | `http://jellyfin:8096` |
| `JELLYFIN_XMLTV_DIR` | `/jellyfin-cache/xmltv` |

## Development

To check a Dispatcharr upgrade, set `VERSION` in `tests/integration/conftest.py` and run
`uv run pytest -m integration` with Docker. This checks the API fields and channel lifecycle in a disposable
container. The default suite uses a local HTTP fake.

```sh
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run pytest

# run against the local containers
set -a; . ~/Programming/Containers/Jellyfin/.env; set +a
DISPATCHARR_URL=http://localhost:9191 JELLYFIN_URL=http://localhost:8096 \
IPTV_PLAYLISTS=~/Programming/Containers/Jellyfin/iptv/playlists.toml \
uv run dispatcharr-sync
```

## Release

Set the version in `pyproject.toml`, run `uv lock` and commit the release. Create and push a matching Git tag, such
as `v0.5.0`. After the checks pass, GitHub Actions publishes `ghcr.io/fly-elf/iptv-sync:0.5.0`.
