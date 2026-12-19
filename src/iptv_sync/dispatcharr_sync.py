"""Configure Dispatcharr and sync its channels with the playlists in playlists.toml (idempotent, safe to run repeatedly).

- Ensures stream profiles, settings and, per playlist, user agent, M3U account and EPG sources (found by name).
- playlists.toml is the source of truth: M3U accounts and XMLTV EPG sources it does not declare are deleted, with their
  streams, the channels left without streams and the channel groups/logos left unused.
- Checks each enabled index and probes its streams before refreshing. Skips failed playlists.
- Creates a channel for each new reachable stream (number from tvg-chno when free, else from the playlist's first_number);
  same-name streams across playlists become failover streams of the existing channel.
- Waits for separate HLS audio and video playlists to align before starting ffmpeg. Other HLS channels use streamlink.
- Hides channels of disabled/invisible playlists and channels whose streams are all unreachable; unhides them when that
  changes; deletes channels left without streams.
- Links EPG to new or unlinked channels using epg_by_id, normalised tvg-id, epg_by_name and display names.
- Refreshes the Jellyfin guide when channels changed (if JELLYFIN_API_KEY is set).

Environment: DISPATCHARR_API_KEY or DISPATCHARR_USERNAME and DISPATCHARR_PASSWORD, optional JELLYFIN_API_KEY.
DISPATCHARR_URL, JELLYFIN_URL, IPTV_PLAYLISTS and
JELLYFIN_XMLTV_DIR default to the iptv-sync compose service's network and mounts.
    docker compose run --rm iptv-sync      # from the Jellyfin service dir; run by ./update
"""

import asyncio
import gzip
import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any

from iptv_sync import config
from iptv_sync.auth import DispatcharrAuth
from iptv_sync.http import ApiError, request
from iptv_sync.probe import probe

DISPATCHARR = os.environ.get("DISPATCHARR_URL", "http://dispatcharr:9191")
JELLYFIN = os.environ.get("JELLYFIN_URL", "http://jellyfin:8096")
PLAYLISTS_FILE = Path(os.environ.get("IPTV_PLAYLISTS", "/app/playlists.toml"))
XMLTV_DIR = Path(os.environ.get("JELLYFIN_XMLTV_DIR", "/jellyfin-cache/xmltv"))
HLS_PROFILE = (
    "Streamlink best (HLS)",
    "streamlink",
    "--http-header User-Agent={userAgent} --ffmpeg-fout mpegts --stdout hls://{streamUrl} best",
)
AUTO_PROFILE = ("Streamlink best (auto)", "streamlink", "--ffmpeg-fout mpegts --stdout {streamUrl} best")
# Jellyfin drops a track that starts outside its first three seconds of analysis. Give ffmpeg just the best
# variant and its audio once their playlists agree. Dispatcharr runs the launcher inside its own container.
SPLIT_PROFILE = (
    "FFmpeg (separate audio)",
    "python3",
    f"-c {shlex.quote(Path(__file__).with_name('launch.py').read_text(encoding='utf-8'))} {{userAgent}} {{streamUrl}}",
)
FFMPEG_PROFILE = "FFmpeg"
KEYS = {}
DISPATCHARR_AUTH: DispatcharrAuth


def api(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    base: str | None = None,
    files: dict[str, tuple[str, bytes]] | None = None,
) -> Any:
    """Send a JSON request, or multipart when `files` is given."""
    base = base or DISPATCHARR
    auth = DISPATCHARR_AUTH if base == DISPATCHARR else None
    service = "Dispatcharr" if auth else "Jellyfin"
    for attempt in range(2):
        try:
            header = auth.header if auth else KEYS[base]
            return request(base, method, path, header, body, files, service=service)
        except ApiError as error:
            if not attempt and error.status == 401 and auth and auth.sign_in():
                continue
            raise SystemExit(str(error)) from None


def items(path: str) -> list[dict[str, Any]]:
    """Return all rows of a Dispatcharr list endpoint, following pagination."""
    page = path + ("&" if "?" in path else "?") + "page_size=1000"
    seen = set()
    rows = []
    while page:
        if page in seen:
            raise SystemExit(f"Dispatcharr API GET {page}: repeated page")
        seen.add(page)
        res = api("GET", page)
        batch = res.get("results") if isinstance(res, dict) else res
        if not isinstance(batch, list) or not all(isinstance(row, dict) for row in batch):
            raise SystemExit(f"Dispatcharr API GET {page}: expected a list of objects")
        rows.extend(batch)
        if not isinstance(res, dict) or not res.get("next"):
            break
        link = res["next"]
        if not isinstance(link, str) or "/api/" not in link:
            raise SystemExit(f"Dispatcharr API GET {page}: invalid next page")
        page = link[link.index("/api/") :]
    return rows


def ensure(
    path: str, name: str, body: dict[str, Any], files: dict[str, tuple[str, bytes]] | None = None
) -> dict[str, Any]:
    """Create or update the object called `name`."""
    found = next((o for o in items(path) if o["name"] == name), None)
    if found:
        return api("PATCH", f"{path}{found['id']}/", body, files=files)
    return api("POST", path, {"name": name, **body}, files=files)


def setting(key: str, **changes: Any) -> None:
    """Update the requested Dispatcharr settings when their values differ."""
    s = next((o for o in items("/api/core/settings/") if o["key"] == key), None)
    if s is None:
        raise SystemExit(f"Dispatcharr API GET /api/core/settings/: missing {key}")
    if any(s["value"].get(k) != v for k, v in changes.items()):
        api("PATCH", f"/api/core/settings/{s['id']}/", {"value": {**s["value"], **changes}})


def wait(
    path: str,
    ids: set[int],
    what: str,
    refresh: Callable[[int], Any] | None = None,
    *,
    done: set[str] | None = None,
    since: dict[int, Any] | None = None,
) -> set[int]:
    """Wait until the given M3U accounts / EPG sources finish refreshing and return the failed ones.

    `refresh(id)` is called once for each one found never refreshed ("idle", e.g. just re-enabled) or "pending_setup".
    `done` replaces the final statuses. `since` holds the `updated_at` read before the refresh: a "success" that still
    shows it belongs to an earlier one.
    """
    if not ids:
        return set()
    done = done or ({"success", "error"} if refresh else {"success", "error", "idle"})
    since = since or {}
    kicked = set()
    for _ in range(180):
        rows = [o for o in items(path) if o["id"] in ids]
        old = {o["id"] for o in rows if o["id"] in since and o["updated_at"] == since[o["id"]]}
        st = {o["id"]: "waiting" if o["status"] == "success" and o["id"] in old else o["status"] for o in rows}
        for i in (i for i, s in st.items() if s in ("idle", "pending_setup") and i not in kicked):
            if refresh:
                refresh(i)
            kicked.add(i)
        if ids == st.keys() and done.issuperset(st.values()):
            break
        time.sleep(5)
    else:
        if what != "EPG":
            raise SystemExit(f"{what}: timeout {st}")
        print(f"warning: EPG timeout {st}", file=sys.stderr)
    bad = {i for i, status in st.items() if status == "error"}
    if bad and what == "EPG":
        print(f"warning: EPG {sorted(bad)} ended in error", file=sys.stderr)
    return bad


def fetch(url: str, user_agent: str = "Mozilla/5.0") -> bytes:
    """Download a playlist index and decompress gzip data."""
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": user_agent}), timeout=120) as r:
        data = r.read()
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


def mjh_m3u(p: dict[str, Any]) -> bytes:
    """M3U built from an i.mjh.nz channel index, numbered from first_number in the provider's order."""
    channels = json.loads(fetch(p["mjh"]))["regions"][p["region"]]["channels"]
    lines = ["#EXTM3U"]
    for i, (cid, c) in enumerate(sorted(channels.items(), key=lambda kv: kv[1].get("chno") or 0)):
        name = c["name"].replace(",", " ")
        lines += [
            (
                f'#EXTINF:-1 tvg-id="{cid}" tvg-chno="{p["first_number"] + i}" tvg-logo="{c.get("logo", "")}" '
                f'group-title="{c.get("group", "")}",{name}'
            ),
            p["stream"].format(id=cid),
        ]
    return ("\n".join(lines) + "\n").encode()


def clean(name: str) -> str:
    """Remove playlist annotations and tidy spacing in a channel name."""
    name = re.sub(r"[Ⓐ-ⓩ]|\(\d+p\)|\[[^\]]*\]", "", name)
    return re.sub(r"\s+", " ", name).strip()


def norm(s: str) -> str:
    """Keep only lowercase ASCII letters and digits."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def merge_key(name: str) -> str:
    """Return the common key for channel names such as La 7 and La7 HD."""
    return norm(re.sub(r"\s+(italy|hd)$", "", name, flags=re.IGNORECASE))


def name_key(s: str) -> str:
    """Normalise a channel or guide name for EPG matching."""
    return norm(re.sub(r"^it:\s*|\bitaly\b", "", s.lower().replace("`", "'")))


def profile_for(url: str, profiles: dict[str, int], separate_audio: bool = False) -> int | None:
    """Pick a stream profile override for the URL, if one applies."""
    if separate_audio:
        return profiles[SPLIT_PROFILE[0]]
    if re.search(r"youtu|twitch\.tv|\.mpd", url):
        return profiles[AUTO_PROFILE[0]]
    if re.search(r"\.(mp4|wmv)$", url):
        return profiles[FFMPEG_PROFILE]
    return None


def prune(playlists: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Delete undeclared M3U accounts and XMLTV sources, keeping the locked custom account.

    The deletion cascades to streams. The run removes channels left without streams.
    """
    if not playlists:
        raise SystemExit(f"{PLAYLISTS_FILE}: no playlists, refusing to delete every account")
    names = {p["name"] for p in playlists}
    sources = {n for p in playlists for n in p["epg"]}
    accounts = [a for a in items("/api/m3u/accounts/") if not a["locked"] and a["name"] not in names]
    epg = [s for s in items("/api/epg/sources/") if s["source_type"] == "xmltv" and s["name"] not in sources]
    for a in accounts:
        api("DELETE", f"/api/m3u/accounts/{a['id']}/")
    for s in epg:
        api("DELETE", f"/api/epg/sources/{s['id']}/")
    return [a["name"] for a in accounts], [s["name"] for s in epg]


def _split_profile(playlists):
    delays = {url: seconds for p in playlists if p["enabled"] for url, seconds in p["audio_delay"].items()}
    name, command, params = SPLIT_PROFILE
    return name, command, " ".join([params, *(shlex.quote(f"{delays[url]}={url}") for url in sorted(delays))])


def _settings(playlists):
    path = "/api/core/streamprofiles/"
    existing = {p["name"]: p for p in items(path)}
    profiles = {name: p["id"] for name, p in existing.items()}
    for name, command, params in (HLS_PROFILE, AUTO_PROFILE, _split_profile(playlists)):
        body = {"command": command, "parameters": params, "is_active": True}
        if name not in existing:
            profiles[name] = api("POST", path, {"name": name, **body})["id"]
        elif any(existing[name].get(k) != v for k, v in body.items()):
            api("PATCH", f"{path}{profiles[name]}/", body)
    setting("stream_settings", default_stream_profile=profiles[HLS_PROFILE[0]])
    setting("system_settings", time_zone="Europe/Rome", preferred_region="it")
    setting("proxy_settings", new_client_behind_seconds=20)
    return profiles


def _active(playlists):
    return [p for p in playlists if p["enabled"] and "failure" not in p]


def _finish(playlists):
    for p in playlists:
        if "failure" in p:
            print(f"skipped {p['name']}: {p['failure']}", file=sys.stderr)
    raise SystemExit(2 if _active(playlists) else 1)


def _index(p):
    if "mjh" in p:
        data = p["upload"] = mjh_m3u(p)
    else:
        data = fetch(p["m3u"], p["user_agent"])
    urls = []
    pending = False
    for line in data.decode("utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            pending = True
        elif pending and line.startswith(("http", "rtsp", "rtp", "udp")):
            urls.append(line)
            pending = False
    if not urls:
        raise ValueError
    return urls


def _check_targets(p, results):
    ok, n = sum(results), len(results)
    if ok * 2 < n:
        p["failure"] = f"only {ok}/{n} streams reachable"


def _prepare(playlists):
    """Probe the incoming list before a refresh can replace or expire existing streams."""
    targets = []
    for priority, p in enumerate(playlists):
        p["priority"] = priority
        if not p["enabled"]:
            continue
        try:
            urls = _index(p)
        except urllib.error.HTTPError as error:
            error.close()
            p["failure"] = f"index HTTP {error.code}"
        except OSError, HTTPException:
            p["failure"] = "cannot download index"
        except ValueError, KeyError, TypeError, IndexError, AttributeError, EOFError, zlib.error, RecursionError:
            p["failure"] = "invalid playlist index"
        else:
            if p["probe"]:
                targets.extend((url, p["user_agent"]) for url in urls)
                p["urls"] = urls
    print(f"probing {len(targets)} streams...", flush=True)
    results = dict(zip(targets, asyncio.run(probe(targets)))) if targets else {}
    for p in _active(playlists):
        if p["probe"]:
            _check_targets(p, [results[url, p["user_agent"]].ok for url in p.pop("urls")])
    return results


def _account(p):
    ua = next((u for u in items("/api/core/useragents/") if u["user_agent"] == p["user_agent"]), None) or api(
        "POST", "/api/core/useragents/", {"name": p["name"], "user_agent": p["user_agent"], "is_active": True}
    )
    body = {
        "account_type": "STD",
        "user_agent": ua["id"],
        "refresh_interval": 24,
        "hash_key": "name,tvg_id,m3u_id",
        "auto_enable_new_groups_live": True,
    } | ({"is_active": True} if p["enabled"] else {})
    if "m3u" in p:
        p["account"] = ensure("/api/m3u/accounts/", p["name"], {**body, "server_url": p["m3u"]})
    elif p["enabled"]:
        # A fresh file name each time: Dispatcharr deletes the previous file after saving the new one.
        upload = {"file": (f"{norm(p['name'])}-{time.time_ns()}.m3u", p.pop("upload"))}
        p["account"] = ensure(
            "/api/m3u/accounts/",
            p["name"],
            {k: str(v).lower() if isinstance(v, bool) else v for k, v in body.items()},
            files=upload,
        )
    else:
        p["account"] = next((a for a in items("/api/m3u/accounts/") if a["name"] == p["name"]), None)


def _accounts(playlists):
    epg_ids = {}
    existing = {a["name"]: a for a in items("/api/m3u/accounts/")}
    for p in playlists:
        if "failure" in p:
            p["account"] = existing.get(p["name"])
            continue
        p["new"] = p["name"] not in existing
        _account(p)
        for n, u in p["epg"].items():
            epg_ids[n] = ensure(
                "/api/epg/sources/",
                n,
                {"source_type": "xmltv", "url": u, "refresh_interval": 24, "is_active": p["enabled"]},
            )["id"]
    return epg_ids


def _enable_groups(account):
    keys = (
        "channel_group",
        "auto_channel_sync",
        "auto_sync_channel_start",
        "auto_sync_channel_end",
        "custom_properties",
    )
    settings = [{k: g[k] for k in keys} | {"enabled": True} for g in account["channel_groups"] if not g["enabled"]]
    if not settings:
        return False
    api("PATCH", f"/api/m3u/accounts/{account['id']}/group-settings/", {"group_settings": settings})
    return True


def _import_streams(ids, refresh):
    """Refresh the accounts and wait for their own import, not for the result of an earlier one."""
    if not ids:
        return set()
    since = {a["id"]: a["updated_at"] for a in items("/api/m3u/accounts/") if a["id"] in ids}
    for pk in ids:
        refresh(pk)
    time.sleep(5)
    return wait("/api/m3u/accounts/", ids, "M3U", refresh=refresh, since=since)


def _without_streams(ids):
    return ids - {s["m3u_account"] for s in items("/api/channels/streams/")}


def _refresh(active, epg_ids):
    def refresh(pk):
        api("POST", f"/api/m3u/refresh/{pk}/")

    # Dispatcharr imports the groups of a new account by itself: a refresh that overtakes it "succeeds" with no streams.
    new = {p["account"]["id"] for p in active if p["new"]}
    wait("/api/m3u/accounts/", new, "M3U", done={"pending_setup", "success", "error"})
    ids = {p["account"]["id"] for p in active}
    failed = _import_streams(ids, refresh)
    ids -= failed
    regroup = {a["id"] for a in items("/api/m3u/accounts/") if a["id"] in ids and _enable_groups(a)}
    failed |= _import_streams(regroup, refresh)
    empty = _without_streams(ids - failed)
    if empty:
        failed |= _import_streams(empty, refresh)
        empty = _without_streams(empty - failed)
    for p in active:
        if p["account"]["id"] in failed:
            p["failure"] = "M3U account ended in error"
        elif p["account"]["id"] in empty:
            p["failure"] = "no streams imported"
    wait(
        "/api/epg/sources/",
        {epg_ids[n] for p in active for n in p["epg"]},
        "EPG",
        refresh=lambda i: api("POST", "/api/epg/import/", {"id": i}),
    )


def _probe(playlists, results):
    by_account = {p["account"]["id"]: p for p in playlists if p["account"]}
    streams = {s["id"]: s for s in items("/api/channels/streams/") if s["m3u_account"] in by_account}
    owners = {sid: by_account[s["m3u_account"]] for sid, s in streams.items()}
    active = _active(playlists)
    targets = {
        sid: (s["url"], owners[sid]["user_agent"])
        for sid, s in streams.items()
        if owners[sid]["enabled"] and "failure" not in owners[sid] and owners[sid]["probe"]
    }
    missing = [t for t in targets.values() if t not in results]
    if missing:
        results.update(zip(missing, asyncio.run(probe(missing))))
    up = {sid: results[targets[sid]].ok if sid in targets else True for sid in streams}
    separate = {sid for sid, target in targets.items() if results[target].separate_audio}
    for p in active:
        if p["probe"]:
            reachable = [up[sid] for sid in targets if owners[sid] is p]
            print(f"{p['name']}: {sum(reachable)}/{len(reachable)} streams reachable")
            _check_targets(p, reachable)
    return streams, owners, up, separate


def _warn_unused_delays(active, streams, owners, up, separate):
    possible = {
        (s["m3u_account"], s["url"])
        for sid, s in streams.items()
        if sid in separate or not up[sid] or not owners[sid]["probe"]
    }
    unused = {url for p in active for url in p["audio_delay"] if (p["account"]["id"], url) not in possible}
    for url in sorted(unused):
        print(f"audio delay unused: {url}", file=sys.stderr)


@dataclass
class _Changes:
    created: dict[str, list[str]] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    failover: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    unhidden: list[str] = field(default_factory=list)
    skipped: int = 0
    linked: int = 0

    def refresh_needed(self):
        return (
            self.created or self.merged or self.failover or self.deleted or self.hidden or self.unhidden or self.linked
        )


def _save_streams(ch, ordered):
    if ordered != ch["streams"]:
        ch["streams"] = ordered
        api("PATCH", f"/api/channels/channels/{ch['id']}/", {"streams": ordered})


def _merge(channels, stream_rank, protected, changes):
    for ch in [c for c in channels if not c["streams"]]:
        api("DELETE", f"/api/channels/channels/{ch['id']}/")
        channels.remove(ch)
        changes.deleted.append(ch["name"])

    groups = {}
    for ch in channels:
        groups.setdefault(merge_key(ch["name"]), []).append(ch)
    for same in (g for g in groups.values() if len(g) > 1):
        if any(protected.intersection(c["streams"]) for c in same):
            continue
        same.sort(key=lambda c: (min(map(stream_rank, c["streams"])), c["channel_number"] or float("inf")))
        keep, *rest = same
        _save_streams(keep, keep["streams"] + [sid for c in rest for sid in c["streams"] if sid not in keep["streams"]])
        for c in rest:
            api("DELETE", f"/api/channels/channels/{c['id']}/")
            channels.remove(c)
            changes.merged.append(
                f"{c['name']} ({c['channel_number']:g}) -> {keep['name']} ({keep['channel_number']:g})"
            )


def _create(s, p, name, used_numbers):
    try:
        number = float(s.get("stream_chno") or "")
    except ValueError:
        number = None
    if number is None or number in used_numbers:
        number = float(p["first_number"])
        while number in used_numbers:
            number += 1
    ch = api(
        "POST",
        "/api/channels/channels/from-stream/",
        {"stream_id": s["id"], "channel_number": number, "name": name},
    )
    used_numbers.add(number)
    return ch


def _profiles(channels, streams, owners, up, separate, profiles):
    """Give each channel the profile its first working stream needs: a provider can change how it publishes one."""
    for ch in channels:
        main = next((sid for sid in ch["streams"] if sid in owners and "failure" not in owners[sid] and up[sid]), None)
        if main is None:
            continue
        pid = profile_for(streams[main]["url"], profiles, main in separate)
        if pid != ch["stream_profile_id"]:
            api("PATCH", f"/api/channels/channels/{ch['id']}/", {"stream_profile_id": pid})


def _channels(streams, owners, up, changes):
    def stream_rank(sid):
        return owners[sid]["priority"] if sid in owners else float("inf")

    channels = items("/api/channels/channels/?visibility_filter=all")
    protected = {sid for sid, p in owners.items() if "failure" in p}
    _merge(channels, stream_rank, protected, changes)
    used_streams = {sid for c in channels for sid in c["streams"]}
    by_key = {merge_key(c["name"]): c for c in channels}
    used_numbers = {c["channel_number"] for c in channels if c["channel_number"] is not None}
    for s in sorted(streams.values(), key=lambda s: (stream_rank(s["id"]), s["id"])):
        p = owners[s["id"]]
        if s["id"] in used_streams or not p["enabled"] or "failure" in p:
            continue
        if not up[s["id"]]:
            changes.skipped += 1
            continue
        name = clean(s["name"])
        if (ch := by_key.get(merge_key(name))) is not None:
            ch.setdefault("added", []).append(s["id"])
            changes.failover.append(f"{name} [{p['name']}]")
            continue
        ch = _create(s, p, name, used_numbers)
        ch["new"] = True
        channels.append(ch)
        by_key[merge_key(name)] = ch
        changes.created.setdefault(p["name"], []).append(name)

    for ch in channels:
        ids = ch["streams"] + ch.pop("added", [])
        movable = iter(sorted((sid for sid in ids if sid not in protected), key=stream_rank))
        _save_streams(ch, [sid if sid in protected else next(movable) for sid in ids])
    return channels


def _visibility(channels, owners, up, playlists, changes):
    for ch in channels:
        own = [sid for sid in ch["streams"] if sid in owners]
        healthy = [sid for sid in own if "failure" not in owners[sid]]
        if not healthy:
            continue
        if "failure" not in owners[own[0]]:
            ch["playlist"] = owners[own[0]]
        want = not any(up[sid] and owners[sid]["enabled"] and owners[sid]["visible"] for sid in healthy)
        if want and len(healthy) < len(own):
            continue
        if want != ch["hidden_from_output"]:
            ch["hidden_from_output"] = want
            api("PATCH", f"/api/channels/channels/{ch['id']}/", {"hidden_from_output": want})
            (changes.hidden if want else changes.unhidden).append(ch["name"])

    # Deactivate disabled playlists only now: the API stops listing an inactive account's streams, so their channels must be
    # hidden first (on later runs they are left as they are).
    for p in playlists:
        if not p["enabled"] and p["account"] and p["account"]["is_active"]:
            api("PATCH", f"/api/m3u/accounts/{p['account']['id']}/", {"is_active": False})


def _epg_for(ch, epgdata):
    p, tid = ch["playlist"], ch.get("tvg_id") or ""
    if ch.get("epg_data_id") and not ch.get("new"):
        return None
    if (ref := p["epg_by_id"].get(tid)) and (d := epgdata.get(tuple(ref))) is not None:
        return d["id"] if d["id"] != ch.get("epg_data_id") else None
    if ch.get("epg_data_id"):
        return None
    for src in p["epg"]:
        for (s, eid), d in epgdata.items():
            if s == src and tid and norm(eid) == norm(tid):
                return d["id"]
    if (ref := p["epg_by_name"].get(ch["name"])) and (d := epgdata.get(tuple(ref))) is not None:
        return d["id"]
    if p.get("epg_match_names"):
        for src in p["epg"]:
            for (s, _), d in epgdata.items():
                if s == src and name_key(d["name"] or "") == name_key(ch["name"]):
                    return d["id"]
    return None


def _guide(channels, epg_ids, active, changes):
    source_name = {i: n for n, i in epg_ids.items()}
    epgdata = {}
    for d in items("/api/epg/epgdata/"):
        if (src := source_name.get(d["epg_source"])) is not None:
            epgdata[(src, d["tvg_id"])] = d
    assoc = [
        {"channel_id": c["id"], "epg_data_id": did}
        for c in channels
        if "playlist" in c and c["playlist"]["enabled"] and (did := _epg_for(c, epgdata))
    ]
    if assoc:
        api("POST", "/api/channels/channels/batch-set-epg/", {"associations": assoc})
    # Sources only parse programmes of mapped channels; new channels get their EPG on creation when the tvg-id matches.
    refresh_ids = {epg_ids[n] for p in active for n in p["epg"]}
    if refresh_ids and (assoc or changes.created):
        for i in refresh_ids:
            api("POST", "/api/epg/import/", {"id": i})
        time.sleep(5)
        wait("/api/epg/sources/", refresh_ids, "EPG")
    changes.linked = len(assoc)


def _report(playlists, channels, owners, changes, removed_playlists, removed_sources):
    # Groups and logos left unused by removed playlists or deleted channels. Every group is also linked to the locked
    # `custom` account, so groups need include_custom (still only those without channels and provider accounts).
    cleaned = {}
    if removed_playlists or changes.deleted:
        for what, body in (("groups", {"include_custom": True}), ("logos", {})):
            cleaned[what] = api("POST", f"/api/channels/{what}/cleanup/", body)["deleted_count"]

    for label, names in (("removed playlists", removed_playlists), ("removed EPG sources", removed_sources)):
        if names:
            print(f"{label} ({len(names)}): {', '.join(names)}")
    for p in playlists:
        if "failure" in p:
            continue
        if not p["enabled"]:
            print(f"{p['name']} (disabled): account inactive, its streams are skipped")
            continue
        mine = [c for c in channels if any(owners.get(sid) is p for sid in c["streams"])]
        first = sum(1 for c in mine if c.get("playlist") is p)
        state = "enabled" if p["visible"] else "enabled, hidden from Jellyfin"
        print(
            f"{p['name']} ({state}): streams in {len(mine)} channels ({first} as main stream, {len(mine) - first} as fallback)"
        )
        if p["name"] in changes.created:
            print(f"  created ({len(changes.created[p['name']])}): {', '.join(changes.created[p['name']])}")
    for label, names in (
        ("merged", changes.merged),
        ("fallback streams added", changes.failover),
        ("deleted", changes.deleted),
        ("hidden", changes.hidden),
        ("unhidden", changes.unhidden),
    ):
        if names:
            print(f"{label} ({len(names)}): {', '.join(names)}")
    print(f"unreachable streams without channel: {changes.skipped}, EPG newly linked: {changes.linked}")
    if cleaned:
        print(f"unused channel groups deleted: {cleaned['groups']}, unused logos deleted: {cleaned['logos']}")


def _jellyfin():
    # Jellyfin reuses its downloaded XMLTV until it expires: drop it so the refresh sees the new channels and EPG.
    for f in XMLTV_DIR.glob("*.xml"):
        f.unlink()
    task = next(t["Id"] for t in api("GET", "/ScheduledTasks", base=JELLYFIN) if t["Key"] == "RefreshGuide")
    api("POST", f"/ScheduledTasks/Running/{task}", base=JELLYFIN)
    print("Jellyfin: Refresh Guide started")


def main() -> None:
    """Synchronise the configured playlists and refresh the optional Jellyfin guide."""
    global DISPATCHARR_AUTH
    playlists = config.load(PLAYLISTS_FILE)
    DISPATCHARR_AUTH = DispatcharrAuth(DISPATCHARR)
    KEYS.clear()
    if jf_key := os.environ.get("JELLYFIN_API_KEY"):
        KEYS[JELLYFIN] = ("Authorization", f'MediaBrowser Token="{jf_key}"')

    DISPATCHARR_AUTH.connect()
    results = _prepare(playlists)
    if not _active(playlists) and any("failure" in p for p in playlists):
        _finish(playlists)
    profiles = _settings(playlists)
    removed, sources = prune(playlists)
    epg_ids = _accounts(playlists)
    _refresh(_active(playlists), epg_ids)
    streams, owners, up, separate = _probe(playlists, results)
    active = _active(playlists)
    _warn_unused_delays(active, streams, owners, up, separate)
    failed = any("failure" in p for p in playlists)
    if failed and not active:
        _finish(playlists)
    changes = _Changes()
    channels = _channels(streams, owners, up, changes)
    _profiles(channels, streams, owners, up, separate, profiles)
    _visibility(channels, owners, up, playlists, changes)
    _guide(channels, epg_ids, active, changes)
    _report(playlists, channels, owners, changes, removed, sources)
    if (changes.refresh_needed() or sources) and JELLYFIN in KEYS:
        _jellyfin()
    if failed:
        _finish(playlists)
