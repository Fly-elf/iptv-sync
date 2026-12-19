"""Configuration errors must be caught before any API call."""

import pytest

from iptv_sync import dispatcharr_sync as sync

VALID = """[[playlist]]
name = "One"
enabled = true
first_number = 1
user_agent = "UA"
m3u = "http://example.test"
"""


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
