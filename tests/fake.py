"""Stateful subset of Dispatcharr's HTTP API used by whole-run tests."""

import copy
import re
import urllib.request
import xml.etree.ElementTree as ET
from itertools import count, pairwise
from urllib.parse import urlsplit

ACCOUNTS = "/api/m3u/accounts/"
CHANNELS = "/api/channels/channels/"
STREAMS = "/api/channels/streams/"
SOURCES = "/api/epg/sources/"
GUIDE = "/api/epg/epgdata/"


class Dispatcharr:
    """Import local fixtures synchronously and retain API rows between runs."""

    def __init__(self) -> None:
        """Seed the locked account, settings and built-in profile."""
        self.rows = {
            path: {}
            for path in (
                ACCOUNTS,
                CHANNELS,
                STREAMS,
                SOURCES,
                GUIDE,
                "/api/core/settings/",
                "/api/core/streamprofiles/",
                "/api/core/useragents/",
            )
        }
        self.uploads = {}
        self.failed_accounts = set()
        self.empty_accounts = set()
        self.importing = set()
        self.queued = 0  # account listings answered before the next refresh starts
        self.waiting = []
        self.ids = count(1)
        self._add(ACCOUNTS, name="custom", locked=True, is_active=True, channel_groups=[], status="idle")
        self._add("/api/core/streamprofiles/", name="FFmpeg")
        for key in ("stream_settings", "system_settings"):
            self._add("/api/core/settings/", key=key, value={})
        self._add(
            "/api/core/settings/",
            key="proxy_settings",
            value={
                "buffering_timeout": 15,
                "buffering_speed": 1.0,
                "redis_chunk_ttl": 60,
                "channel_shutdown_delay": 0,
                "channel_init_grace_period": 60,
                "channel_client_wait_period": 5,
            },
        )

    def _add(self, path, **fields):
        pk = next(self.ids)
        self.rows[path][pk] = row = dict(id=pk, **fields)
        return row

    def _delete(self, path, pk):
        del self.rows[path][pk]
        if path == ACCOUNTS:
            for stream in list(self.rows[STREAMS].values()):
                if stream["m3u_account"] == pk:
                    self._delete(STREAMS, stream["id"])
        if path == STREAMS:
            for channel in self.rows[CHANNELS].values():
                if pk in channel["streams"]:
                    channel["streams"].remove(pk)

    def _import_groups(self, account):
        """Link the groups, as the task Dispatcharr starts on creation."""
        self.importing.discard(account["id"])
        account["status"] = "pending_setup"
        account["channel_groups"] = [
            {
                "channel_group": group,
                "enabled": account["auto_enable_new_groups_live"],
                "auto_channel_sync": False,
                "auto_sync_channel_start": None,
                "auto_sync_channel_end": None,
                "custom_properties": {},
            }
            for group in (1, 2)
        ]

    def _refresh(self, account):
        if account["name"] in self.failed_accounts:
            account["status"] = "error"
            return
        pk = account["id"]
        account["updated_at"] = next(self.ids)
        if pk in self.importing or account["name"] in self.empty_accounts:
            # The real service reports success and no streams when a refresh overtakes the import of the groups.
            self._import_groups(account)
            account["status"] = "success"
            return
        existing = {(s["name"], s["tvg_id"]): s for s in self.rows[STREAMS].values() if s["m3u_account"] == pk}
        try:
            if account.get("file_path"):
                lines = self.uploads[account["file_path"]].splitlines()
            else:
                with urllib.request.urlopen(account["server_url"], timeout=3) as response:
                    lines = response.read().decode().splitlines()
        except OSError:
            account["status"] = "error"
            return
        if not account["channel_groups"][0]["enabled"]:
            account["status"] = "success"
            return
        for line, url in pairwise(lines):
            if not line.startswith("#EXTINF"):
                continue
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', line))
            name, tid = line.split(",", 1)[1], attrs["tvg-id"]
            stream = existing.pop((name, tid), None) or self._add(STREAMS, m3u_account=pk, name=name, tvg_id=tid)
            stream.update(url=url, stream_chno=float(attrs["tvg-chno"]) if attrs.get("tvg-chno") else None)
        if account["stale_stream_days"] == 0:
            for stream in existing.values():
                self._delete(STREAMS, stream["id"])
        account["status"] = "success"

    def _import(self, source):
        try:
            with urllib.request.urlopen(source["url"], timeout=3) as response:
                channels = ET.parse(response).findall("channel")
        except OSError, ET.ParseError:
            source["status"] = "error"
            return
        for ch in channels:
            tid = ch.get("id")
            if not any(d["epg_source"] == source["id"] and d["tvg_id"] == tid for d in self.rows[GUIDE].values()):
                self._add(GUIDE, epg_source=source["id"], tvg_id=tid, name=ch.findtext("display-name"))
        source["status"] = "success"

    def _list(self, path):
        rows = list(self.rows[path].values())
        if path == STREAMS:
            rows = [s for s in rows if self.rows[ACCOUNTS][s["m3u_account"]]["is_active"]]
        if path in (STREAMS, CHANNELS):
            page = {"count": len(rows), "next": None, "previous": None, "results": rows}
            if path == CHANNELS:
                page["has_unassigned_epg_channels"] = any(not c["epg_data_id"] for c in rows)
            return page
        return rows

    def __call__(self, request):
        """Respond to requests sent by the sync."""
        method, url, _, body = request
        path = urlsplit(url).path
        if method == "GET" and path in self.rows:
            if path == ACCOUNTS and self.waiting:
                self.queued -= 1
                while self.queued <= 0 and self.waiting:
                    self._refresh(self.rows[ACCOUNTS][self.waiting.pop()])
            answer = 200, copy.deepcopy(self._list(path))
            for pk in list(self.importing) if path == ACCOUNTS else ():
                self._import_groups(self.rows[ACCOUNTS][pk])
            return answer
        if match := re.fullmatch(r"/api/m3u/refresh/(\d+)/", path):
            pk = int(match[1])
            if self.queued > 0:
                self.waiting.append(pk)
            else:
                self._refresh(self.rows[ACCOUNTS][pk])
            return 202, {"success": True, "message": f"M3U account {pk} refresh initiated."}
        if path == "/api/epg/import/":
            self._import(self.rows[SOURCES][body["id"]])
            return 202, {"success": True, "message": "EPG data refresh initiated."}
        if path == CHANNELS + "from-stream/":
            stream = self.rows[STREAMS][body["stream_id"]]
            tid = stream["tvg_id"]
            guide = next((d["id"] for d in self.rows[GUIDE].values() if d["tvg_id"] == tid), None)
            return 201, self._add(
                CHANNELS,
                name=body["name"],
                channel_number=body["channel_number"],
                streams=[stream["id"]],
                tvg_id=tid,
                epg_data_id=guide,
                hidden_from_output=False,
                stream_profile_id=None,
            )
        if path == CHANNELS + "batch-set-epg/":
            for pair in body["associations"]:
                self.rows[CHANNELS][pair["channel_id"]]["epg_data_id"] = pair["epg_data_id"]
            return 200, {"success": True, "channels_updated": len(body["associations"]), "programs_refreshed": 0}
        if path in ("/api/channels/groups/cleanup/", "/api/channels/logos/cleanup/"):
            return 200, {"deleted_count": 0}
        if match := re.fullmatch(r"/api/m3u/accounts/(\d+)/group-settings/", path):
            self.rows[ACCOUNTS][int(match[1])]["channel_groups"] = body["group_settings"]
            return 200, {"message": "Group settings updated successfully"}
        if body and "file" in body:
            self.uploads[body["file_path"]] = body.pop("file")
            body["user_agent"] = int(body["user_agent"])
            body["refresh_interval"] = int(body["refresh_interval"])
            for key in ("auto_enable_new_groups_live", "is_active"):
                body[key] = body[key] == "true"
        if method == "POST" and path in self.rows:
            if path == ACCOUNTS:
                body.update(locked=False, channel_groups=[], status="idle", stale_stream_days=7, updated_at=None)
                body.setdefault("is_active", True)
            if path == SOURCES:
                body["status"] = "idle"
            row = self._add(path, **body)
            if path == ACCOUNTS:
                self.importing.add(row["id"])
            return 201, row
        if match := re.fullmatch(r"(.+/)(\d+)/", path):
            table, pk = match[1], int(match[2])
            if method == "DELETE":
                self._delete(table, pk)
                return (200, {"deleted_channels": 0}) if table == ACCOUNTS else (204, None)
            if method == "PATCH":
                row = self.rows[table][pk]
                row.update(body)
                return 200, row
        return 404, {"detail": path}
