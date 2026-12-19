"""Configuration errors must be caught before any API call."""

import pytest

from iptv_sync import config
from iptv_sync import dispatcharr_sync as sync

VALID = """[[playlist]]
name = "One"
enabled = true
first_number = 1
user_agent = "UA"
m3u = "http://example.test"
"""
URL = "https://example.test/live.m3u8?key=a=b&extra=1"


@pytest.mark.parametrize("value", ["1", "1.724", "2.5", "0.001"])
def test_audio_delay_values(value, tmp_path):
    """Read integer and fractional seconds for the exact URL."""
    path = tmp_path / "playlists.toml"
    path.write_text(VALID + f'[playlist.audio_delay]\n"{URL}" = {value}\n')
    assert config.load(path)[0]["audio_delay"] == {URL: float(value)}


@pytest.mark.parametrize("value", ["0", "-1", "2.501", "true", '"1.724"', "[1]", "{}", "nan", "inf"])
def test_invalid_audio_delay_values(value, tmp_path):
    """Reject values outside the numeric range, including booleans."""
    path = tmp_path / "playlists.toml"
    path.write_text(VALID + f'[playlist.audio_delay]\n"{URL}" = {value}\n')
    with pytest.raises(SystemExit) as result:
        config.load(path)
    reason = f"audio_delay.{URL!r} must be a number of seconds above 0 and up to 2.5"
    assert str(result.value) == f"{path}: playlist 1: {reason}"


@pytest.mark.parametrize("key", ["", " ", r"a\nb", "https://example.test/{streamUrl}", "a{", "b}"])
def test_invalid_audio_delay_urls(key, tmp_path):
    """Require a non-empty single line without Dispatcharr placeholder delimiters."""
    path = tmp_path / "playlists.toml"
    path.write_text(VALID + f'[playlist.audio_delay]\n"{key}" = 1\n')
    with pytest.raises(SystemExit, match="must be a non-empty one-line URL without braces"):
        config.load(path)


@pytest.mark.parametrize("seconds", [1, 2])
def test_repeated_audio_delay_url(seconds, tmp_path):
    """Accept equal delays and reject conflicting ones across playlists."""
    path = tmp_path / "playlists.toml"
    first = VALID + f'[playlist.audio_delay]\n"{URL}" = 1.0\n'
    second = VALID.replace('"One"', '"Two"') + f'[playlist.audio_delay]\n"{URL}" = {seconds}\n'
    path.write_text(first + second)
    if seconds == 1:
        assert [p["audio_delay"] for p in config.load(path)] == [{URL: 1}, {URL: 1}]
    else:
        with pytest.raises(SystemExit, match="playlist 2: .* conflicts with an earlier playlist"):
            config.load(path)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "at least one"),
        ("[[playlist]", "invalid TOML"),
        ("oops = 1\n" + VALID, "unknown key 'oops'"),
        (VALID + "visble = true", "unknown key 'visble'"),
        (VALID + VALID, "duplicate playlist 'One'"),
        (VALID.replace("enabled = true", ""), "missing enabled"),
        (VALID.replace("m3u", "mjh"), "missing region"),
        (VALID + 'mjh = "index"', "exactly one"),
        (VALID + 'visible = "false"', "visible must be"),
        (VALID + 'audio_delay = "none"', "audio_delay must be a table"),
        (VALID + '[playlist.epg_by_id]\nx = ["guide"]', "must be [source, channel ID]"),
        (VALID + '[playlist.epg_by_id]\nx = ["guide","id"]', "undeclared source"),
        (VALID + '[playlist.epg_by_name]\nx = ["guide","id"]', "undeclared source"),
    ],
)
def test_invalid_config(text, reason, monkeypatch, tmp_path):
    """Stop with a single diagnostic before opening a connection."""
    path = tmp_path / "playlists.toml"
    path.write_text(text)
    monkeypatch.setattr(sync, "PLAYLISTS_FILE", path)
    monkeypatch.setattr(sync, "DispatcharrAuth", lambda _: pytest.fail("connected before validating"))
    with pytest.raises(SystemExit) as result:
        sync.main()
    assert reason in str(result.value)
    assert len(str(result.value).splitlines()) == 1
