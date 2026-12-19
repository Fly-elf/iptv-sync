"""Whole runs shared by the fake and container suites."""

import shlex

import pytest

from iptv_sync import dispatcharr_sync as sync
from tests.fake import ACCOUNTS, CHANNELS, GUIDE, SOURCES, STREAMS

PROFILES = "/api/core/streamprofiles/"
SETTINGS = "/api/core/settings/"


class Site:
    """Serve changeable provider data and run the synchroniser against a chosen API."""

    def __init__(self, base, config, monkeypatch):
        """Record writes to channels, profiles and settings, including transient changes."""
        self.files = {}
        self.config = config
        self.writes = []
        request = sync.api

        def record(method, path, *args, **kwargs):
            if method != "GET" and path.startswith((CHANNELS, PROFILES, SETTINGS)):
                self.writes.append((method, path))
            return request(method, path, *args, **kwargs)

        monkeypatch.setattr(sync, "api", record)
        monkeypatch.setattr(sync, "DISPATCHARR", base)
        monkeypatch.setattr(sync, "PLAYLISTS_FILE", config)
        monkeypatch.delenv("JELLYFIN_API_KEY", raising=False)

    def serve(self, request):
        """Return playlists, XMLTV files and live streams."""
        path = request[1]
        return (200, self.files[path]) if path in self.files else (404, b"missing")

    def playlist(self, name, *stations, enabled=True, visible=True, extra=""):
        """Create a playlist and its TOML section."""
        lines = ["#EXTM3U"]
        for title, tid, number in stations:
            path = f"/{name}/{tid}.m3u8"
            self.files[path] = b"#EXTM3U\n"
            lines += [f'#EXTINF:-1 tvg-id="{tid}" tvg-chno="{number}" group-title="TV",{title}', self.url + path]
        self.files[f"/{name}.m3u"] = ("\n".join(lines) + "\n").encode()
        return f"""
[[playlist]]
name = "{name}"
enabled = {str(enabled).lower()}
visible = {str(visible).lower()}
first_number = 100
user_agent = "TestPlayer/1"
m3u = "{self.url}/{name}.m3u"
{extra}
"""

    def run(self, *sections):
        """Run with fresh configuration and return all channels, including hidden ones."""
        self.config.write_text("".join(sections))
        self.writes.clear()
        sync.main()
        rows = sync.items(CHANNELS + "?visibility_filter=all")
        assert len(rows) == len({row["name"] for row in rows})
        return {row["name"]: row for row in rows}

    def accounts(self):
        """Get provider accounts by name."""
        return {row["name"]: row for row in sync.items(ACCOUNTS)}


NEWS = ("News", "news.it", 7)
SPORT = ("Sport", "sport.it", "")


class RunScenarios:
    """Exercise the same changes through each backend."""

    def test_empty_start_and_repeat(self, site):
        """Use tvg-chno and first_number and leave channels alone on the next run."""
        a = site.playlist("One", NEWS, SPORT)
        channels = site.run(a)
        assert {k: c["channel_number"] for k, c in channels.items()} == {"News": 7, "Sport": 100}
        assert all(not c["hidden_from_output"] for c in channels.values())
        again = site.run(a)
        assert {k: c["id"] for k, c in again.items()} == {k: c["id"] for k, c in channels.items()}
        assert site.writes == []

    def test_separate_audio_profile(self, site):
        """Use ffmpeg for a channel with separate audio, also when its provider changes format later."""
        a = site.playlist("One", NEWS, SPORT)
        split = b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="it",URI="a.m3u8"\n'
        site.files["/One/news.it.m3u8"] = split
        rows = site.run(a)
        name, command, params = sync.SPLIT_PROFILE
        ffmpeg = next(p["id"] for p in sync.items(PROFILES) if p["name"] == name)
        assert (rows["News"]["stream_profile_id"], rows["Sport"]["stream_profile_id"]) == (ffmpeg, None)
        profile_path = f"{PROFILES}{ffmpeg}/"
        sync.api("PATCH", profile_path, {"command": "ffmpeg", "parameters": "-i {streamUrl}"})
        site.run(a)
        restored = next(p for p in sync.items(PROFILES) if p["id"] == ffmpeg)
        assert (restored["command"], restored["parameters"]) == (command, params)
        assert site.writes == [("PATCH", profile_path)]
        site.files["/One/news.it.m3u8"], site.files["/One/sport.it.m3u8"] = b"#EXTM3U\n", split
        rows = site.run(a)
        assert (rows["News"]["stream_profile_id"], rows["Sport"]["stream_profile_id"]) == (None, ffmpeg)

    def test_audio_delay_and_proxy_settings(self, site):
        """Store and remove the delay, preserving the other proxy keys and keeping repeats quiet."""
        name, _, params = sync.SPLIT_PROFILE

        def profile():
            return next(p for p in sync.items(PROFILES) if p["name"] == name)

        def proxy():
            return next(s["value"] for s in sync.items(SETTINGS) if s["key"] == "proxy_settings")

        before = proxy()
        section = site.playlist("One", NEWS)
        path = "/One/news.it.m3u8"
        site.files[path] = b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="it",URI="a.m3u8"\n'
        url = site.url + path
        delayed = section + f'[playlist.audio_delay]\n"{url}" = 1.724\n'
        site.run(delayed)
        stored = profile()
        assert shlex.split(stored["parameters"]) == [*shlex.split(params), f"1.724={url}"]
        assert proxy() == {**before, "new_client_behind_seconds": 20}
        site.run(delayed)
        assert site.writes == []
        site.run(section)
        assert profile()["parameters"] == params
        assert site.writes == [("PATCH", f"{PROFILES}{stored['id']}/")]

    def test_playlist_order(self, site):
        """Put the first playlist first, even when the fallback was imported earlier."""
        a = site.playlist("One", NEWS)
        b = site.playlist("Two", ("News HD", "mirror", 20))
        site.run(b)
        channels = site.run(a, b)
        assert list(channels) == ["News HD"]
        streams = {s["id"]: s["tvg_id"] for s in sync.items(STREAMS)}
        assert [streams[i] for i in channels["News HD"]["streams"]] == ["news.it", "mirror"]

    def test_recovery(self, site):
        """Hide at exactly half reachable and show again after recovery."""
        a = site.playlist("One", NEWS, SPORT)
        site.run(a)
        data = site.files.pop("/One/news.it.m3u8")
        rows = site.run(a)
        assert rows["News"]["hidden_from_output"] and not rows["Sport"]["hidden_from_output"]
        site.files["/One/news.it.m3u8"] = data
        assert not site.run(a)["News"]["hidden_from_output"]

    def test_stream_removed(self, site):
        """Remove an empty channel once Dispatcharr expires its last stream."""
        site.run(site.playlist("One", NEWS, SPORT))
        pk = site.accounts()["One"]["id"]
        sync.api("PATCH", f"{ACCOUNTS}{pk}/", {"stale_stream_days": 0})
        assert list(site.run(site.playlist("One", SPORT))) == ["Sport"]

    def test_disabled_and_invisible(self, site):
        """Hide both and only deactivate the disabled account."""
        site.run(site.playlist("One", NEWS), site.playlist("Two", SPORT))
        rows = site.run(site.playlist("One", NEWS, enabled=False), site.playlist("Two", SPORT, visible=False))
        assert set(rows) == {"News", "Sport"}
        assert all(c["hidden_from_output"] for c in rows.values())
        accounts = site.accounts()
        assert not accounts["One"]["is_active"] and accounts["Two"]["is_active"]

    def test_prune(self, site):
        """Keep the locked account and remove an undeclared account and its orphan."""
        a = site.playlist("One", NEWS)
        site.run(a, site.playlist("Two", SPORT))
        assert list(site.run(a)) == ["News"]
        accounts = site.accounts()
        assert "Two" not in accounts and accounts["custom"]["locked"]

    def test_guide(self, site):
        """Match a normalised ID and a manual name fallback."""
        site.files["/guide.xml"] = b"""<?xml version="1.0" encoding="UTF-8"?>
<tv><channel id="NewsIT"><display-name>News</display-name></channel>
<channel id="other"><display-name>Football</display-name></channel>
<programme channel="NewsIT" start="20300101000000 +0000" stop="20300101010000 +0000"><title>News</title></programme>
<programme channel="other" start="20300101000000 +0000" stop="20300101010000 +0000"><title>Cup</title></programme></tv>"""
        a = site.playlist(
            "One",
            NEWS,
            SPORT,
            extra=f"""
[playlist.epg]
Guide = "{site.url}/guide.xml"
[playlist.epg_by_name]
Sport = ["Guide", "other"]
""",
        )
        rows = site.run(a)
        guide = {d["tvg_id"]: d["id"] for d in sync.items(GUIDE)}
        assert rows["News"]["epg_data_id"] == guide["NewsIT"]
        assert rows["Sport"]["epg_data_id"] == guide["other"]

    def test_partial_run(self, site, capsys):
        """Keep a failed primary in place and sync the healthy playlist."""
        a = site.playlist("One", NEWS)
        b = site.playlist("Two", NEWS, SPORT)
        before = site.run(a, b)["News"]
        del site.files["/One/news.it.m3u8"]
        b = site.playlist("Two", NEWS, SPORT, ("Music", "music", 8))
        del site.files["/Two/news.it.m3u8"]
        with pytest.raises(SystemExit) as result:
            site.run(b, a)
        assert result.value.code == 2
        assert capsys.readouterr().err.splitlines() == ["skipped One: only 0/1 streams reachable"]
        rows = {c["name"]: c for c in sync.items(CHANNELS + "?visibility_filter=all")}
        assert rows["News"]["streams"] == before["streams"]
        assert not rows["News"]["hidden_from_output"]
        assert "Music" in rows

    def test_settings_and_provider_fields(self, site):
        """Check settings, profile selection, account groups, stream IDs and guide references."""
        site.files["/tv.xml"] = b"""<?xml version="1.0"?>
    <tv><channel id="news.it"><display-name>News</display-name></channel>
    <channel id="alias"><display-name>Regional</display-name></channel>
    <programme channel="news.it" start="20300101000000 +0000" stop="20300101010000 +0000"><title>News</title></programme>
    <programme channel="alias" start="20300101000000 +0000" stop="20300101010000 +0000"><title>Local</title></programme></tv>"""
        section = site.playlist(
            "Provider",
            NEWS,
            extra=f"""
    [playlist.epg]
    Regional = "{site.url}/tv.xml"
    [playlist.epg_by_id]
    "news.it" = ["Regional", "alias"]
    """,
        )
        site.files["/Provider.m3u"] = site.files["/Provider.m3u"].replace(b".m3u8", b".mp4")
        site.files["/Provider/news.it.mp4"] = b"media"
        channel = site.run(section)["News"]
        profiles = {p["name"]: p for p in sync.items("/api/core/streamprofiles/")}
        for name, command, params in (sync.AUTO_PROFILE, sync.HLS_PROFILE, sync.SPLIT_PROFILE):
            profile = profiles[name]
            assert profile["command"] == command and profile["parameters"] == params and profile["is_active"]
        assert channel["stream_profile_id"] == profiles["FFmpeg"]["id"]
        settings = {s["key"]: s for s in sync.api("GET", "/api/core/settings/")}
        assert settings["system_settings"]["value"]["time_zone"] == "Europe/Rome"
        assert settings["system_settings"]["value"]["preferred_region"] == "it"
        assert settings["stream_settings"]["value"]["default_stream_profile"] == profiles[sync.HLS_PROFILE[0]]["id"]
        assert all(settings[key]["id"] for key in ("system_settings", "stream_settings"))
        account = site.accounts()["Provider"]
        agents = {a["id"]: a for a in sync.items("/api/core/useragents/")}
        assert agents[account["user_agent"]]["user_agent"] == "TestPlayer/1"
        assert account["is_active"] and not account["locked"]
        assert account["status"] == "success" and account["account_type"] == "STD"
        assert account["server_url"] == f"{site.url}/Provider.m3u"
        assert account["hash_key"] == "name,tvg_id,m3u_id"
        assert account["refresh_interval"] == 24 and account["auto_enable_new_groups_live"]
        assert account["channel_groups"]
        for group in account["channel_groups"]:
            assert {
                "channel_group",
                "auto_channel_sync",
                "auto_sync_channel_start",
                "auto_sync_channel_end",
                "custom_properties",
            } <= group.keys()
            assert group["enabled"]
        (stream,) = [s for s in sync.items(STREAMS) if s["m3u_account"] == account["id"]]
        assert stream["url"] == f"{site.url}/Provider/news.it.mp4"
        assert stream["stream_chno"] == channel["channel_number"] == 7
        assert stream["name"] == channel["name"] == "News"
        assert stream["tvg_id"] == channel["tvg_id"] == "news.it"
        assert channel["id"] and channel["streams"] == [stream["id"]] and not channel["hidden_from_output"]
        (source,) = [s for s in sync.items(SOURCES) if s["name"] == "Regional"]
        assert source["source_type"] == "xmltv" and source["status"] == "success"
        assert source["is_active"] and source["refresh_interval"] == 24 and source["url"] == site.url + "/tv.xml"
        (data,) = [d for d in sync.items(GUIDE) if d["id"] == channel["epg_data_id"]]
        assert data["epg_source"] == source["id"] and data["tvg_id"] == "alias" and data["name"] == "Regional"

    def test_index_upload(self, site):
        """Import and then replace a generated M3U via multipart."""
        site.files["/index.json"] = b'{"regions":{"it":{"channels":{"one":{"name":"One","group":"TV"}}}}}'
        section = f"""[[playlist]]
    name = "Index"
    enabled = true
    first_number = 200
    user_agent = "TestPlayer/1"
    probe = false
    mjh = "{site.url}/index.json"
    region = "it"
    stream = "{site.url}/{{id}}.m3u8"
    """
        assert site.run(section)["One"]["channel_number"] == 200
        assert site.accounts()["Index"]["file_path"]
        site.files["/index.json"] = b'{"regions":{"it":{"channels":{"two":{"name":"Two","group":"TV"}}}}}'
        assert "Two" in site.run(section)

    def test_all_skipped(self, site, capsys):
        """Print each failure and exit 1 when no playlist works."""
        a = site.playlist("One", NEWS)
        b = site.playlist("Two", SPORT)
        site.files.clear()
        with pytest.raises(SystemExit) as result:
            site.run(a, b)
        assert result.value.code == 1
        assert capsys.readouterr().err.splitlines() == ["skipped One: index HTTP 404", "skipped Two: index HTTP 404"]
        assert not site.writes

    def test_bad_guide_is_a_warning(self, site, capsys):
        """Create the channels even if the XMLTV import fails."""
        a = site.playlist("One", NEWS, extra=f'[playlist.epg]\nGuide = "{site.url}/missing.xml"')
        assert "News" in site.run(a)
        assert "warning: EPG" in capsys.readouterr().err

    def test_reenable_groups(self, site):
        """Refresh again after enabling an existing group that had stopped importing."""
        site.run(site.playlist("One", NEWS))
        account = site.accounts()["One"]
        sync.api(
            "PATCH",
            f"/api/m3u/accounts/{account['id']}/group-settings/",
            {"group_settings": [{**group, "enabled": False} for group in account["channel_groups"]]},
        )
        assert "Sport" in site.run(site.playlist("One", NEWS, SPORT))
