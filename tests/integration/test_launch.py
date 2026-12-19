"""Measure the first audio and video timestamps with Dispatcharr's own ffmpeg and ffprobe."""

import json
import shlex
import subprocess
import time

import pytest

from iptv_sync.dispatcharr_sync import SPLIT_PROFILE
from tests.integration.conftest import HOST, _docker

pytestmark = pytest.mark.integration
MASTER = b"""#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Tone",DEFAULT=YES,URI="audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=500000,AUDIO="a"
video.m3u8
"""
AGENT = "Test player"
PREVIOUS = (
    "ffmpeg -analyzeduration 20M -probesize 100M -user_agent {userAgent} -allowed_segment_extensions ALL "
    "-extension_picky 0 -i {streamUrl} -sn -dn -c copy -f mpegts pipe:1"
)


@pytest.fixture(scope="module")
def hls(dispatcharr_container, tmp_path_factory):
    """Generate two-second segments once and copy them out for the host's HTTP server."""
    directory = tmp_path_factory.mktemp("hls")
    container = dispatcharr_container
    _docker("exec", container, "mkdir", "/tmp/hls")
    command = (
        "ffmpeg -v error -f lavfi -i testsrc2=size=160x90:rate=25:duration=24 "
        "-f lavfi -i sine=sample_rate=48000:duration=24 "
        "-map 0:v -map 1:a -c:v libx264 -preset ultrafast -g 50 -sc_threshold 0 -c:a aac "
        "-f hls -hls_time 2 -hls_list_size 0 -var_stream_map 'v:0,name:video a:0,name:audio' /tmp/hls/%v.m3u8"
    )
    _docker("exec", container, *shlex.split(command))
    _docker("cp", f"{container}:/tmp/hls/.", str(directory))
    return {path.name: path.read_bytes() for path in directory.iterdir()}


# Hide the latest segments of one playlist until it catches up. Once playback starts, publish the rest
# with ENDLIST so even ffmpeg's long analysis can finish without waiting for a real-time broadcast.
def _live(files, lag, seconds):
    start = None
    playing = False

    def respond(request):
        nonlocal start, playing
        name = request[1].lstrip("/")
        if name == "master.m3u8":
            start = time.monotonic()
            return 200, MASTER
        if name not in files:
            return 404, b""
        if name.endswith(".ts"):
            playing = True
        if playing:
            return 200, files[name]
        behind = lag if name == "audio.m3u8" else -lag
        drop = max(0, behind) if time.monotonic() - start < seconds else 0
        parts = files[name].split(b"#EXTINF:")
        return 200, b"#EXTINF:".join(parts[: 1 + 8 - drop])

    return respond


def _starts(container, command):
    data = subprocess.run(["docker", "exec", container, *command], capture_output=True, check=True, timeout=30)
    probe = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time", "-of", "json", "pipe:0"]
    result = subprocess.run(
        ["docker", "exec", "-i", container, *probe], input=data.stdout, capture_output=True, check=True, timeout=10
    )
    return {s["codec_type"]: float(s["start_time"]) for s in json.loads(result.stdout)["streams"]}


@pytest.mark.parametrize(
    ("lag", "seconds", "previous"),
    [(0, 0, False), (1, 30, False), (-1, 30, False), (2, 3, False), (-2, 3, False), (2, 3, True)],
)
def test_first_timestamps(dispatcharr_container, serve, hls, lag, seconds, previous) -> None:
    """Reproduce the two-segment gap and check that the launcher starts with both tracks."""
    base = serve(_live(hls, lag, seconds), "0.0.0.0").replace("127.0.0.1", HOST)
    command = shlex.split(PREVIOUS) if previous else [SPLIT_PROFILE[1], *shlex.split(SPLIT_PROFILE[2])]
    command[command.index("{userAgent}")] = AGENT
    command[command.index("{streamUrl}")] = base + "/master.m3u8"
    starts = _starts(dispatcharr_container, command)
    gap = starts["audio"] - starts["video"]
    if previous:
        assert gap < -2.5
    else:
        assert abs(gap) < 0.5


def test_audio_delay_timestamps(dispatcharr_container, serve, hls) -> None:
    """Shift the first audio timestamp by the configured delay and leave video in place."""

    def starts(delay):
        base = serve(_live(hls, 0, 0), "0.0.0.0").replace("127.0.0.1", HOST)
        url = base + "/master.m3u8"
        command = [SPLIT_PROFILE[1], *shlex.split(SPLIT_PROFILE[2])[:2], AGENT, url]
        if delay:
            command.append(f"{delay}={url}")
        return _starts(dispatcharr_container, command)

    before, after = starts(0), starts(1.724)
    assert after["audio"] - before["audio"] == pytest.approx(1.724, abs=0.1)
    assert after["video"] == before["video"]
