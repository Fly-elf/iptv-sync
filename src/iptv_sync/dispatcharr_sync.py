"""Configure Dispatcharr and sync its channels with the playlists in playlists.toml (idempotent, safe to run repeatedly).

- Ensures stream profiles, settings and, per playlist, user agent, M3U account and EPG sources (found by name).
- playlists.toml is the source of truth: M3U accounts and XMLTV EPG sources it does not declare are deleted, with their
  streams, the channels left without streams and the channel groups/logos left unused.
- Refreshes each enabled playlist (i.mjh.nz ones are rebuilt and uploaded) and probes its streams.
- Creates a channel for each new reachable stream (number from tvg-chno when free, else from the playlist's first_number);
  same-name streams of the same playlist become failover streams of the existing channel.
- Hides channels of disabled/invisible playlists and channels whose streams are all unreachable; unhides them when that
  changes; deletes channels left without streams.
- Links EPG to channels that have none: tvg-id aliases from build_italy_dvbt, exact tvg-id, epg_by_name, names.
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
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from typing import Any

from iptv_sync import build_italy_dvbt
from iptv_sync.auth import DispatcharrAuth
from iptv_sync.probe import probe

DISPATCHARR = os.environ.get("DISPATCHARR_URL", "http://dispatcharr:9191")
JELLYFIN = os.environ.get("JELLYFIN_URL", "http://jellyfin:8096")
PLAYLISTS_FILE = Path(os.environ.get("IPTV_PLAYLISTS", "/app/playlists.toml"))
XMLTV_DIR = Path(os.environ.get("JELLYFIN_XMLTV_DIR", "/jellyfin-cache/xmltv"))
HLS_PROFILE = (
    "Streamlink best (HLS)",
    "--http-header User-Agent={userAgent} --ffmpeg-fout mpegts --stdout hls://{streamUrl} best",
)
AUTO_PROFILE = ("Streamlink best (auto)", "--ffmpeg-fout mpegts --stdout {streamUrl} best")
FFMPEG_PROFILE = "FFmpeg"
KEYS = {}
DISPATCHARR_AUTH: DispatcharrAuth


def api(
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    base: str = DISPATCHARR,
    files: dict[str, tuple[str, bytes]] | None = None,
) -> Any:
    """Send a JSON request, or multipart when `files` is given."""
    headers = {"Content-Type": "application/json"}
    data = json.dumps(body).encode() if body is not None else None
    if files:
        boundary = uuid.uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, v in body.items()
        ]
        parts += [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode()
            + content
            + b"\r\n"
            for k, (fn, content) in files.items()
        ]
        data = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    auth = DISPATCHARR_AUTH if base == DISPATCHARR else None
    service = "Dispatcharr" if auth is not None else "Jellyfin"
    for attempt in range(2):
        try:
            req = urllib.request.Request(base + path, method=method, data=data, headers=headers)
            header = auth.header if auth is not None else KEYS[base]
            if header is not None:
                req.add_header(*header)
            with urllib.request.urlopen(req, timeout=300) as r:
                res = r.read()
            return json.loads(res) if res else None
        except urllib.error.HTTPError as error:
            error.close()
            if attempt == 0 and error.code == 401 and auth is not None and auth.sign_in():
                continue
            raise SystemExit(f"{service} API {method}: HTTP {error.code}") from None
        except OSError, HTTPException:
            raise SystemExit(f"{service} API {method}: connection error") from None
        except ValueError:
            raise SystemExit(f"{service} API {method}: invalid response") from None


def items(path: str) -> list[dict[str, Any]]:
    """Return all rows of a Dispatcharr list endpoint, following pagination."""
    res = api("GET", path + ("&" if "?" in path else "?") + "page_size=1000")
    if isinstance(res, list):
        return res
    out = res["results"]
    while res.get("next"):
        res = api("GET", res["next"][res["next"].index("/api/") :])
        out += res["results"]
    return out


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
    s = next(o for o in api("GET", "/api/core/settings/") if o["key"] == key)
    if any(s["value"].get(k) != v for k, v in changes.items()):
        api("PATCH", f"/api/core/settings/{s['id']}/", {"value": {**s["value"], **changes}})


def wait(path: str, ids: set[int], what: str, refresh: Callable[[int], Any] | None = None) -> None:
    """Wait until the given M3U accounts / EPG sources finish refreshing.

    `refresh(id)` is called once for each one found never refreshed ("idle", e.g. just re-enabled) or "pending_setup".
    """
    kicked = set()
    for _ in range(180):
        st = {o["id"]: o["status"] for o in items(path) if o["id"] in ids}
        for i in (i for i, s in st.items() if s in ("idle", "pending_setup") and i not in kicked):
            if refresh:
                refresh(i)
            kicked.add(i)
        if all(s in ("success", "error") or (s == "idle" and not refresh) for s in st.values()):
            if bad := [i for i, s in st.items() if s == "error"]:
                print(f"warning: {what} {bad} ended in error")
            return
        time.sleep(5)
    raise SystemExit(f"{what}: timeout {st}")


def fetch(url: str) -> bytes:
    """Download a playlist index and decompress gzip data."""
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=120) as r:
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


def profile_for(url: str, profiles: dict[str, int]) -> int | None:
    """Pick a stream profile override for the URL, if one applies."""
    if re.search(r"youtu|twitch\.tv|\.mpd", url):
        return profiles[AUTO_PROFILE[0]]
    if re.search(r"\.(mp4|wmv)$", url):
        return profiles[FFMPEG_PROFILE]
    return None


def load_playlists() -> list[dict[str, Any]]:
    """Read the playlist configuration and fill in optional defaults."""
    try:
        playlists = tomllib.loads(PLAYLISTS_FILE.read_text()).get("playlist")
    except OSError:
        raise SystemExit(f"{PLAYLISTS_FILE}: cannot read playlists file") from None
    except ValueError:
        raise SystemExit(f"{PLAYLISTS_FILE}: invalid playlists file") from None
    if not playlists:
        raise SystemExit(f"{PLAYLISTS_FILE}: no playlists, refusing to delete every account")
    for p in playlists:
        p.setdefault("visible", True)
        p.setdefault("probe", True)
        p.setdefault("epg", {})
        p.setdefault("epg_by_name", {})
    return playlists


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


def main() -> None:
    """Synchronise the configured playlists and refresh the optional Jellyfin guide."""
    global DISPATCHARR_AUTH
    DISPATCHARR_AUTH = DispatcharrAuth(DISPATCHARR)
    if jf_key := os.environ.get("JELLYFIN_API_KEY"):
        KEYS[JELLYFIN] = ("Authorization", f'MediaBrowser Token="{jf_key}"')
    playlists = load_playlists()

    DISPATCHARR_AUTH.connect()

    # Static configuration.
    for name, params in (HLS_PROFILE, AUTO_PROFILE):
        ensure("/api/core/streamprofiles/", name, {"command": "streamlink", "parameters": params, "is_active": True})
    profiles = {p["name"]: p["id"] for p in items("/api/core/streamprofiles/")}
    setting("stream_settings", default_stream_profile=profiles[HLS_PROFILE[0]])
    setting("system_settings", time_zone="Europe/Rome", preferred_region="it")
    removed_playlists, removed_sources = prune(playlists)

    # Playlists: M3U accounts and EPG sources.
    epg_ids = {}
    for p in playlists:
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
            upload = {"file": (f"{norm(p['name'])}-{int(time.time())}.m3u", mjh_m3u(p))}
            p["account"] = ensure(
                "/api/m3u/accounts/",
                p["name"],
                {k: str(v).lower() if isinstance(v, bool) else v for k, v in body.items()},
                files=upload,
            )
        else:
            p["account"] = next((a for a in items("/api/m3u/accounts/") if a["name"] == p["name"]), None)
        for n, u in p["epg"].items():
            epg_ids[n] = ensure(
                "/api/epg/sources/",
                n,
                {"source_type": "xmltv", "url": u, "refresh_interval": 24, "is_active": p["enabled"]},
            )["id"]

    active = [p for p in playlists if p["enabled"]]
    for p in active:
        api("POST", f"/api/m3u/refresh/{p['account']['id']}/")
    time.sleep(5)
    wait(
        "/api/m3u/accounts/",
        {p["account"]["id"] for p in active},
        "M3U",
        refresh=lambda i: api("POST", f"/api/m3u/refresh/{i}/"),
    )

    # Groups (group-title) found before auto-enabling was set stay disabled and import no streams: enable them, refresh again.
    regroup = []
    for acc in items("/api/m3u/accounts/"):
        if acc["id"] in {p["account"]["id"] for p in active} and (
            off := [g for g in acc["channel_groups"] if not g["enabled"]]
        ):
            api(
                "PATCH",
                f"/api/m3u/accounts/{acc['id']}/group-settings/",
                {
                    "group_settings": [
                        {
                            k: g[k]
                            for k in (
                                "channel_group",
                                "auto_channel_sync",
                                "auto_sync_channel_start",
                                "auto_sync_channel_end",
                                "custom_properties",
                            )
                        }
                        | {"enabled": True}
                        for g in off
                    ]
                },
            )
            api("POST", f"/api/m3u/refresh/{acc['id']}/")
            regroup.append(acc["id"])
    if regroup:
        time.sleep(5)
        wait("/api/m3u/accounts/", set(regroup), "M3U")
    wait(
        "/api/epg/sources/",
        {epg_ids[n] for p in active for n in p["epg"]},
        "EPG",
        refresh=lambda i: api("POST", "/api/epg/import/", {"id": i}),
    )

    # Streams and reachability, probed concurrently across all playlists.
    by_account = {p["account"]["id"]: p for p in playlists if p["account"]}
    streams = {s["id"]: s for s in items("/api/channels/streams/") if s["m3u_account"] in by_account}
    ids = {p["name"]: [sid for sid, s in streams.items() if s["m3u_account"] == p["account"]["id"]] for p in active}
    probed = [(sid, p["user_agent"]) for p in active if p["probe"] for sid in ids[p["name"]]]
    print(f"probing {len(probed)} streams...", flush=True)
    start = time.monotonic()
    res = asyncio.run(probe([(streams[sid]["url"], ua) for sid, ua in probed]))
    up = {sid: True for p in active for sid in ids[p["name"]]} | {sid: ok for (sid, _), ok in zip(probed, res)}
    for p in (p for p in active if p["probe"]):
        ok, n = sum(up[sid] for sid in ids[p["name"]]), len(ids[p["name"]])
        print(f"{p['name']}: {ok}/{n} streams reachable")
        if ok < n / 2:
            raise SystemExit(f"{p['name']}: only {ok}/{n} streams reachable: network problem? channels left untouched")
    print(f"probe done in {time.monotonic() - start:.0f}s", flush=True)

    # Channels. One channel per merge_key across all playlists: its streams are ordered by playlist priority (order in
    # playlists.toml), so the first one plays and the others are fallbacks; name, number and EPG come from the channel's
    # first creator, normally the highest-priority playlist.
    prio = {p["name"]: i for i, p in enumerate(playlists)}

    def playlist_of(sid):
        return by_account[streams[sid]["m3u_account"]] if sid in streams else None

    def stream_rank(sid):
        # Streams of inactive accounts are not listed by the API: keep them last, Dispatcharr skips them anyway.
        return prio[playlist_of(sid)["name"]] if sid in streams else len(playlists)

    def save_streams(ch, ordered):
        if ordered != ch["streams"]:
            ch["streams"] = ordered
            api("PATCH", f"/api/channels/channels/{ch['id']}/", {"streams": ordered})

    channels = items("/api/channels/channels/?visibility_filter=all")
    deleted, merged, failover, hidden, unhidden = [], [], [], [], []
    for ch in [c for c in channels if not c["streams"]]:
        api("DELETE", f"/api/channels/channels/{ch['id']}/")
        channels.remove(ch)
        deleted.append(ch["name"])

    groups = {}
    for ch in channels:
        groups.setdefault(merge_key(ch["name"]), []).append(ch)
    for same in (g for g in groups.values() if len(g) > 1):
        same.sort(key=lambda c: (min(map(stream_rank, c["streams"])), c["channel_number"] or float("inf")))
        keep, *rest = same
        save_streams(keep, keep["streams"] + [sid for c in rest for sid in c["streams"] if sid not in keep["streams"]])
        for c in rest:
            api("DELETE", f"/api/channels/channels/{c['id']}/")
            channels.remove(c)
            merged.append(f"{c['name']} ({c['channel_number']:g}) -> {keep['name']} ({keep['channel_number']:g})")

    used_streams = {sid for c in channels for sid in c["streams"]}
    by_key = {merge_key(c["name"]): c for c in channels}
    used_numbers = {c["channel_number"] for c in channels if c["channel_number"] is not None}
    created, skipped = {}, 0
    for s in sorted(streams.values(), key=lambda s: (stream_rank(s["id"]), s["id"])):
        p = playlist_of(s["id"])
        if s["id"] in used_streams or not p["enabled"]:
            continue
        if not up[s["id"]]:
            skipped += 1
            continue
        name = clean(s["name"])
        if (ch := by_key.get(merge_key(name))) is not None:
            ch.setdefault("added", []).append(s["id"])
            failover.append(f"{name} [{p['name']}]")
            continue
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
        if (pid := profile_for(s["url"], profiles)) is not None:
            ch = api("PATCH", f"/api/channels/channels/{ch['id']}/", {"stream_profile_id": pid})
        channels.append(ch)
        by_key[merge_key(name)] = ch
        created.setdefault(p["name"], []).append(name)

    for ch in channels:
        save_streams(ch, sorted(ch["streams"] + ch.pop("added", []), key=stream_rank))

    # Visibility: a channel is shown when an enabled, visible playlist has a reachable stream for it.
    for ch in channels:
        own = [sid for sid in ch["streams"] if sid in streams]
        if not own:
            continue
        ch["playlist"] = playlist_of(own[0])
        want = not any(up.get(sid) and playlist_of(sid)["enabled"] and playlist_of(sid)["visible"] for sid in own)
        if want != ch["hidden_from_output"]:
            ch["hidden_from_output"] = want
            api("PATCH", f"/api/channels/channels/{ch['id']}/", {"hidden_from_output": want})
            (hidden if want else unhidden).append(ch["name"])

    # Deactivate disabled playlists only now: the API stops listing an inactive account's streams, so their channels must be
    # hidden first (on later runs they are left as they are).
    for p in playlists:
        if not p["enabled"] and p["account"] and p["account"]["is_active"]:
            api("PATCH", f"/api/m3u/accounts/{p['account']['id']}/", {"is_active": False})

    # EPG for channels that have none.
    source_name = {i: n for n, i in epg_ids.items()}
    epgdata = {}
    for d in items("/api/epg/epgdata/"):
        if (src := source_name.get(d["epg_source"])) is not None:
            epgdata[(src, d["tvg_id"])] = d

    def epg_for(ch):
        p, tid = ch["playlist"], ch.get("tvg_id") or ""
        if tid in build_italy_dvbt.OPEN_EPG_FALLBACKS:
            src, eid = build_italy_dvbt.OPEN_EPG_FALLBACKS[tid]
            name = next((n for n, u in p["epg"].items() if u == src), None)
            if (d := epgdata.get((name, eid))) is not None:
                return d["id"]
        if (alias := build_italy_dvbt.EPGSHARE_ALIASES.get(tid)) and (
            d := epgdata.get(("epgshare01 IT1", alias))
        ) is not None:
            return d["id"]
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

    assoc = [
        {"channel_id": c["id"], "epg_data_id": did}
        for c in channels
        if "playlist" in c and c["playlist"]["enabled"] and not c.get("epg_data_id") and (did := epg_for(c))
    ]
    if assoc:
        api("POST", "/api/channels/channels/batch-set-epg/", {"associations": assoc})
    # Sources only parse programmes of mapped channels; new channels get their EPG on creation when the tvg-id matches.
    if assoc or created:
        refresh_ids = {epg_ids[n] for p in active for n in p["epg"]}
        for i in refresh_ids:
            api("POST", "/api/epg/import/", {"id": i})
        time.sleep(5)
        wait("/api/epg/sources/", refresh_ids, "EPG")

    # Groups and logos left unused by removed playlists or deleted channels. Every group is also linked to the locked
    # `custom` account, so groups need include_custom (still only those without channels and provider accounts).
    cleaned = {}
    if removed_playlists or deleted:
        for what, body in (("groups", {"include_custom": True}), ("logos", {})):
            cleaned[what] = api("POST", f"/api/channels/{what}/cleanup/", body)["deleted_count"]

    for label, names in (("removed playlists", removed_playlists), ("removed EPG sources", removed_sources)):
        if names:
            print(f"{label} ({len(names)}): {', '.join(names)}")
    for p in playlists:
        if not p["enabled"]:
            print(f"{p['name']} (disabled): account inactive, its streams are skipped")
            continue
        mine = [c for c in channels if any(playlist_of(sid) is p for sid in c["streams"])]
        first = sum(1 for c in mine if c.get("playlist") is p)
        state = "enabled" if p["visible"] else "enabled, hidden from Jellyfin"
        print(
            f"{p['name']} ({state}): streams in {len(mine)} channels ({first} as main stream, {len(mine) - first} as fallback)"
        )
        if p["name"] in created:
            print(f"  created ({len(created[p['name']])}): {', '.join(created[p['name']])}")
    for label, names in (
        ("merged", merged),
        ("fallback streams added", failover),
        ("deleted", deleted),
        ("hidden", hidden),
        ("unhidden", unhidden),
    ):
        if names:
            print(f"{label} ({len(names)}): {', '.join(names)}")
    print(f"unreachable streams without channel: {skipped}, EPG newly linked: {len(assoc)}")
    if cleaned:
        print(f"unused channel groups deleted: {cleaned['groups']}, unused logos deleted: {cleaned['logos']}")

    if (
        created or merged or failover or deleted or hidden or unhidden or assoc or removed_sources
    ) and JELLYFIN in KEYS:
        # Jellyfin reuses its downloaded XMLTV until it expires: drop it so the refresh sees the new channels and EPG.
        for f in XMLTV_DIR.glob("*.xml"):
            f.unlink()
        task = next(t["Id"] for t in api("GET", "/ScheduledTasks", base=JELLYFIN) if t["Key"] == "RefreshGuide")
        api("POST", f"/ScheduledTasks/Running/{task}", base=JELLYFIN)
        print("Jellyfin: Refresh Guide started")
