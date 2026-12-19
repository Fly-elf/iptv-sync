"""Tests for channel names, generated playlists and stream profiles."""

import json
import shlex

import pytest

from iptv_sync import dispatcharr_sync as sync


@pytest.mark.parametrize(
    ("name", "expected"),
    [("La 7", "la7"), ("La7 HD", "la7"), ("Rai 1 iTaLy", "rai1"), ("HD Network", "hdnetwork"), ("IT: Rai-2", "itrai2")],
)
def test_merge_key(name: str, expected: str) -> None:
    """Normalise names and drop trailing country and HD suffixes."""
    assert sync.merge_key(name) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Rai 1 Ⓖ", "Rai 1"),
        ("La 7 (1080p)", "La 7"),
        ("  News [geo]  TV ", "News TV"),
        ("Sport (Live)", "Sport (Live)"),
    ],
)
def test_clean(name: str, expected: str) -> None:
    """Remove playlist annotations and collapse whitespace in display names."""
    assert sync.clean(name) == expected


@pytest.mark.parametrize(
    ("channels", "expected"),
    [
        ({}, "#EXTM3U\n"),
        (
            {
                "news": {"name": "News, 24", "chno": 2, "logo": "https://example.test/logo", "group": "News"},
                "music": {"name": "Music"},
                "sport": {"name": "Sport", "chno": 2},
            },
            (
                "#EXTM3U\n"
                '#EXTINF:-1 tvg-id="music" tvg-chno="100" tvg-logo="" group-title="",Music\n'
                "https://example.test/music.m3u8\n"
                '#EXTINF:-1 tvg-id="news" tvg-chno="101" tvg-logo="https://example.test/logo" group-title="News",News  24\n'
                "https://example.test/news.m3u8\n"
                '#EXTINF:-1 tvg-id="sport" tvg-chno="102" tvg-logo="" group-title="",Sport\n'
                "https://example.test/sport.m3u8\n"
            ),
        ),
    ],
    ids=["empty-region", "provider-order-and-metadata"],
)
def test_mjh_m3u(channels: dict, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Generate an M3U with the selected region, numbering and stream template."""
    index = {"regions": {"it": {"channels": channels}, "uk": {"channels": {"other": {"name": "Other"}}}}}
    monkeypatch.setattr(sync, "fetch", lambda url: json.dumps(index).encode())
    playlist = {
        "mjh": "https://example.test/index.json",
        "region": "it",
        "first_number": 100,
        "stream": "https://example.test/{id}.m3u8",
    }
    assert sync.mjh_m3u(playlist) == expected.encode()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://youtu.be/live", 1),
        ("https://www.twitch.tv/live", 1),
        ("https://example.test/live.mpd?live=1", 1),
        ("https://example.test/video.mp4", 2),
        ("https://example.test/video.wmv", 2),
        ("https://example.test/live.m3u8", None),
        ("https://example.test/video.mp4?live=1", None),
    ],
)
def test_profile_for(url: str, expected: int | None) -> None:
    """Select the configured profile for a stream URL, or use the default."""
    profiles = {sync.AUTO_PROFILE[0]: 1, sync.FFMPEG_PROFILE: 2, sync.SPLIT_PROFILE[0]: 3}
    assert sync.profile_for(url, profiles) == expected
    assert sync.profile_for(url, profiles, separate_audio=True) == 3


def test_split_profile_audio_delays() -> None:
    """Keep the launch arguments and append exact URLs in order from enabled playlists."""
    a = "https://example.test/a.m3u8?key=a=b&view=1"
    b = "https://example.test/b.m3u8"
    playlists = [
        {"enabled": True, "audio_delay": {b: 2, a: 1.724}},
        {"enabled": False, "audio_delay": {"https://example.test/c.m3u8": 1}},
        {"enabled": True, "audio_delay": {b: 2}},
    ]
    name, command, params = sync._split_profile(playlists)
    assert (name, command) == sync.SPLIT_PROFILE[:2]
    assert shlex.split(params) == [*shlex.split(sync.SPLIT_PROFILE[2]), f"1.724={a}", f"2={b}"]
    assert sync._split_profile(playlists[1:2]) == sync.SPLIT_PROFILE
