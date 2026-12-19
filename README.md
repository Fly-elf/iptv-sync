# iptv-sync

Synchronises [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) channels with `playlists.toml` and can refresh
the Jellyfin guide. Each run refreshes playlists, probes streams and merges same-name channels with fallbacks in
playlist order. It deletes undeclared M3U accounts and XMLTV sources, except Dispatcharr's locked `custom` account.

## Usage

Run `ghcr.io/fly-elf/iptv-sync:0.2.0` once per sync. The image supports amd64 and arm64, an arbitrary UID and a
read-only root filesystem. Mount `playlists.toml` read-only and use a writable XMLTV cache mount if Jellyfin cache
clearing is enabled.

Run `docker compose run --rm iptv-sync` from the existing Jellyfin Compose project to use its local build.

### Commands

| Entry point        | Module                         | Purpose                                                        |
|--------------------|--------------------------------|----------------------------------------------------------------|
| `dispatcharr-sync` | `iptv_sync.dispatcharr_sync`   | the sync (container entry point)                               |
| `build-italy-dvbt` | `iptv_sync.build_italy_dvbt` | Regenerates `italy_dvbt.m3u8` in the optional output directory and prints the guide URLs |

Use `https://www.open-epg.com/files/italy.xml.gz` in `playlists.toml` for the Open EPG Italian guide.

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
as `v0.2.0`. After the checks pass, GitHub Actions publishes `ghcr.io/fly-elf/iptv-sync:0.2.0`.
