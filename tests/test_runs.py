"""Run the synchroniser against a stateful HTTP fake."""

import time
from types import SimpleNamespace

import pytest

from iptv_sync import dispatcharr_sync as sync
from tests.fake import CHANNELS, Dispatcharr
from tests.scenarios import NEWS, SPORT, RunScenarios, Site


@pytest.fixture
def site(serve, monkeypatch, tmp_path):
    """Use synchronous imports instead of waiting for background workers."""
    monkeypatch.setenv("DISPATCHARR_API_KEY", "test-key")
    monkeypatch.setattr(sync, "time", SimpleNamespace(sleep=lambda _: None, time_ns=time.time_ns))
    fake = Dispatcharr()
    site = Site(serve(fake), tmp_path / "playlists.toml", monkeypatch)
    site.fake = fake
    site.url = serve(site.serve)
    return site


class TestRuns(RunScenarios):
    """Pin observable channel decisions before refactoring."""


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("http", "index HTTP 404"),
        ("mjh", "invalid playlist index"),
        ("account", "M3U account ended in error"),
        ("probe", "only 0/1 streams reachable"),
    ],
)
def test_failed_playlist_keeps_its_channels_and_streams(site, capsys, failure, reason):
    """Continue with a healthy account and preserve the other one's state."""
    a = site.playlist("One", NEWS)
    before = site.run(a)
    if failure == "http":
        del site.files["/One.m3u"]
    elif failure == "mjh":
        a = a.replace("m3u =", 'region = "it"\nstream = "http://example.test/{id}"\nmjh =')
        site.files["/One.m3u"] = b'{"regions":{}}'
    elif failure == "account":
        site.fake.failed_accounts.add("One")
    else:
        a = site.playlist("One", ("Other", "other", 9))
        del site.files["/One/other.m3u8"]
    a += f'[playlist.audio_delay]\n"{site.url}/missing.m3u8" = 1\n'
    with pytest.raises(SystemExit) as result:
        site.run(a, site.playlist("Two", SPORT))
    assert result.value.code == 2
    assert capsys.readouterr().err.splitlines() == [f"skipped One: {reason}"]
    rows = {c["name"]: c for c in sync.items(CHANNELS + "?visibility_filter=all")}
    assert rows["News"] == before["News"]
    assert "Sport" in rows
    assert {s["name"] for s in sync.items("/api/channels/streams/")} == {"News", "Sport"}


def test_unused_audio_delay(site, capsys):
    """Warn for missing and reachable muxed URLs while leaving a successful run successful."""
    muxed, separate, down, absent = (f"{site.url}/One/{tid}.m3u8" for tid in ("news.it", "sport.it", "down", "absent"))
    section = site.playlist(
        "One",
        NEWS,
        SPORT,
        ("Down", "down", 8),
        extra=f'[playlist.audio_delay]\n"{muxed}" = 1\n"{separate}" = 1\n"{down}" = 1\n"{absent}" = 1\n',
    )
    site.files["/One/sport.it.m3u8"] = b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="it",URI="a.m3u8"\n'
    del site.files["/One/down.m3u8"]
    disabled = site.playlist(
        "Disabled", NEWS, enabled=False, extra=f'[playlist.audio_delay]\n"{site.url}/disabled.m3u8" = 1\n'
    )
    assert set(site.run(section, disabled)) == {"News", "Sport"}
    assert capsys.readouterr().err.splitlines() == [f"audio delay unused: {absent}", f"audio delay unused: {muxed}"]


def test_account_without_streams_is_skipped(site, capsys):
    """Report an import that succeeds with nothing in it instead of an empty playlist."""
    site.fake.empty_accounts.add("One")
    with pytest.raises(SystemExit) as result:
        site.run(site.playlist("One", NEWS), site.playlist("Two", SPORT))
    assert result.value.code == 2
    assert capsys.readouterr().err.splitlines() == ["skipped One: no streams imported"]
    assert [c["name"] for c in sync.items(CHANNELS + "?visibility_filter=all")] == ["Sport"]


def test_waits_for_its_own_import(site):
    """Don't take the success of yesterday's import for the end of a queued one."""
    site.run(site.playlist("One", NEWS))
    site.fake.queued = 3
    assert set(site.run(site.playlist("One", NEWS, SPORT))) == {"News", "Sport"}


@pytest.mark.parametrize(("alias", "expected"), [("alias", "alias"), ("wrong", "news.it"), (None, "news.it")])
def test_guide_alias_precedes_automatic_link(site, alias, expected):
    """Override an automatic exact match on creation, keeping existing links later."""
    site.files["/guide.xml"] = b"""<tv><channel id="news.it"/><channel id="alias"/></tv>"""
    extra = f'[playlist.epg]\nGuide = "{site.url}/guide.xml"'
    if alias:
        extra += f'\n[playlist.epg_by_id]\n"news.it" = ["Guide", "{alias}"]'
    a = site.playlist("One", NEWS, extra=extra)
    row = site.run(a)["News"]
    guide = {d["tvg_id"]: d["id"] for d in sync.items("/api/epg/epgdata/")}
    assert row["epg_data_id"] == guide[expected]
    assert site.run(a)["News"]["epg_data_id"] == guide[expected]
    assert site.writes == []


def test_guide_fallback_order(site):
    """Try normalised IDs before manual names, then optional display names."""
    site.files["/guide.xml"] = b"""<tv><channel id="NewsIT"><display-name>Other</display-name></channel>
    <channel id="football"><display-name>IT: Sport Italy</display-name></channel>
    <channel id="music"><display-name>Radio</display-name></channel></tv>"""
    a = site.playlist(
        "One",
        NEWS,
        SPORT,
        ("Radio", "station", 10),
        extra=f"""
epg_match_names = true
[playlist.epg]
Guide = "{site.url}/guide.xml"
[playlist.epg_by_id]
"news.it" = ["Guide", "missing"]
[playlist.epg_by_name]
News = ["Guide", "music"]
Sport = ["Guide", "music"]
""",
    )
    rows = site.run(a)
    guide = {d["tvg_id"]: d["id"] for d in sync.items("/api/epg/epgdata/")}
    assert rows["News"]["epg_data_id"] == guide["NewsIT"]
    assert rows["Sport"]["epg_data_id"] == rows["Radio"]["epg_data_id"] == guide["music"]
