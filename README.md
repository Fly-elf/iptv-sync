# iptv-sync

Keeps [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr) channels in sync with a set of IPTV playlists and
refreshes the Jellyfin guide. Runs as a one-off container in the Jellyfin compose project
(`~/Programming/Containers/Jellyfin`, service `iptv-sync`).

Each run is idempotent and also works on an empty Dispatcharr:

1. ensures stream profiles, settings, user agents, one M3U account and its EPG sources per playlist; M3U accounts and
   XMLTV EPG sources not declared in `playlists.toml` are deleted (except Dispatcharr's locked `custom` account), with
   their streams, the channels left without streams and the channel groups/logos left unused;
2. refreshes the playlists (i.mjh.nz ones are built from the channel index and uploaded);
3. probes every stream concurrently (`probe = false` skips a playlist);
4. merges same-name channels across playlists (extra streams become fallbacks, in playlist order), creates channels for
   new reachable streams, hides channels with no reachable stream in an enabled, visible playlist, deletes channels
   left without streams;
5. links missing EPG, clears Jellyfin's cached XMLTV and starts Refresh Guide.

## Usage

```sh
# from ~/Programming/Containers/Jellyfin
docker compose run --rm iptv-sync                  # sync (also run by ./update)
docker compose --profile sync build iptv-sync      # rebuild after changing this project
```

Playlists are declared in `Jellyfin/iptv/playlists.toml` (format documented at the top of the file), bind-mounted
read-only: editing it needs no rebuild.

### Commands

| Entry point        | Module                         | Purpose                                                        |
|--------------------|--------------------------------|----------------------------------------------------------------|
| `dispatcharr-sync` | `iptv_sync.dispatcharr_sync`   | the sync (container entry point)                               |
| `build-italy-dvbt` | `iptv_sync.build_italy_dvbt`   | `build-italy-dvbt [out_dir]`: regenerates `italy_dvbt.m3u8`; its tvg-id → EPG alias tables are used by the sync |

### Environment

| Variable              | Default (container)          |
|-----------------------|------------------------------|
| `DISPATCHARR_API_KEY` | required                     |
| `JELLYFIN_API_KEY`    | optional: no guide refresh without it |
| `DISPATCHARR_URL`     | `http://dispatcharr:9191`    |
| `JELLYFIN_URL`        | `http://jellyfin:8096`       |
| `IPTV_PLAYLISTS`      | `/app/playlists.toml`        |
| `JELLYFIN_XMLTV_DIR`  | `/jellyfin-cache/xmltv`      |

## Development

```sh
uv sync
uv run ruff check src

# run against the local containers
set -a; . ~/Programming/Containers/Jellyfin/.env; set +a
DISPATCHARR_URL=http://localhost:9191 JELLYFIN_URL=http://localhost:8096 \
IPTV_PLAYLISTS=~/Programming/Containers/Jellyfin/iptv/playlists.toml \
uv run dispatcharr-sync
```

Outside the container the XMLTV cache dir does not exist, so Jellyfin's cached guide is not cleared.

Dependencies are pinned in `uv.lock`: `uv lock --upgrade`, then rebuild. The compose `build --pull` in `./update` only
refreshes the base image.

## Probe

`probe.probe([(url, user_agent), ...]) -> list[bool]` (`src/iptv_sync/probe.py`):

- ranged GET (`bytes=0-2047`), HTTP < 400 means reachable, HTTP errors are final;
- at most 2 requests per host and 64 overall (shared servers throttle bursts of new connections);
- a connect timeout on a host that has not answered yet marks it dead for the pass, so its other URLs fail at once
  instead of waiting 10 s each;
- network errors get a second pass after 5 s;
- certificates are verified against certifi, like streamlink.

A full sync (~1000 streams) takes about 40 s, mostly the 10 s timeouts of dead hosts.
