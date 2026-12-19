"""HLS selection, live edge polling and the process Dispatcharr starts."""

import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

from iptv_sync import launch
from iptv_sync.dispatcharr_sync import SPLIT_PROFILE

SOURCE = Path(launch.__file__)
AGENT = "Test player/1.0"
TRACK = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="main",NAME="Italian, stereo",URI="it,2.m3u8"'
INFO = '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=10,BANDWIDTH=100,AUDIO="main",CODECS="avc1.42e01e,mp4a.40.2"'
MASTER = f"#EXTM3U\n{TRACK}\n{INFO}\nvideo.m3u8\n"
MEDIA = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:42\n#EXTINF:2,\n42.ts\n"


def test_profile_preserves_source() -> None:
    """Dispatcharr splits before substituting placeholders in each argument."""
    name, command, params = SPLIT_PROFILE
    source = SOURCE.read_text()
    assert (name, command) == ("FFmpeg (separate audio)", "python3")
    assert shlex.split(params) == ["-c", source, "{userAgent}", "{streamUrl}"]
    for token in ("{streamUrl}", "{userAgent}", "{channelId}", "{channelName}", "{tvgId}"):
        assert token not in source


@pytest.mark.parametrize("default", [True, False])
def test_best_variant_and_its_audio(default) -> None:
    """Prefer the default in the selected group, otherwise the first external track."""
    other = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="main",NAME="English",URI="https://media.test/en"'
    if default:
        other += ",DEFAULT=YES"
    lines = [
        "#EXTM3U",
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="low",DEFAULT=YES,URI="/low"',
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="main",NAME="Muxed"',
        TRACK,
        other,
        '#EXT-X-STREAM-INF:AVERAGE-BANDWIDTH=500,BANDWIDTH=90,AUDIO="low"',
        "low.m3u8",
        INFO,
        "../video.m3u8",
        '#EXT-X-STREAM-INF:BANDWIDTH=200,CODECS="mp4a.40.2"',
        "radio.m3u8",
    ]
    text, (video, audio) = launch._master("https://media.test/live/index", lines)
    assert video == "https://media.test/video.m3u8"
    assert audio == ("https://media.test/en" if default else "https://media.test/live/it,2.m3u8")
    expected = other if default else TRACK.replace("it,2.m3u8", audio)
    assert text == f"#EXTM3U\n{expected}\n{INFO}\n{video}\n"


@pytest.mark.parametrize("lines", [[INFO, "video"], [TRACK, "#EXT-X-STREAM-INF:BANDWIDTH=1", "video"]])
def test_no_separate_audio(lines) -> None:
    """Require a link between the variant and a separate audio playlist."""
    with pytest.raises((ValueError, KeyError)):
        launch._master("https://media.test/", lines)


def test_playlist_end() -> None:
    """Count complete segments from the first sequence number, which defaults to zero."""
    lines = MEDIA.decode().splitlines() + ["#EXTINF:2,", "43.ts", '#EXT-X-PART:DURATION=1,URI="44.ts"']
    assert launch._end(lines) == 44
    assert launch._end(lines[2:]) == 2


@pytest.mark.parametrize(
    ("gaps", "seconds"),
    [([0], 0), ([-1], 1.5), ([2, 2, 0], 1), ([2], launch.WAIT), ([-5], 0), ([4, 5, 0], 1)],
)
def test_wait_for_matching_ends(monkeypatch, gaps, seconds) -> None:
    """Only the first sample can establish unrelated numbering."""
    samples = []
    clock = 0

    def sleep(delay):
        nonlocal clock
        clock += delay

    def ends():
        samples.append(clock)
        return 42, 42 + (gaps.pop(0) if len(gaps) > 1 else gaps[0])

    monkeypatch.setattr(launch, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    launch._wait(ends)
    assert clock == seconds
    assert samples == [i / 2 for i in range(min(launch.WAIT * 2, int(seconds * 2) + 1))]


@pytest.fixture
def run_launcher(tmp_path, monkeypatch):
    """Replace ffmpeg with a reporter in a new process group, as in live_proxy."""
    fake = tmp_path / "ffmpeg"
    fake.write_text(f"""#!{sys.executable}
import json, os, sys
from urllib.request import urlopen

body = None
if "-analyzeduration" not in sys.argv:
    with urlopen(sys.argv[sys.argv.index("-i") + 1], timeout=2) as reply:
        body = reply.read().decode()
print(json.dumps([os.getpid(), sys.argv[1:], body]))
""")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    def run(url, *, profile=False):
        command = shlex.split(SPLIT_PROFILE[2])[:2] if profile else [SOURCE]
        with subprocess.Popen(
            [sys.executable, *command, AGENT, url],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as process:
            try:
                output, error = process.communicate(timeout=6)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, 9)
                raise
        assert process.returncode == 0
        pid, args, body = json.loads(output)
        assert pid == process.pid
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
        return args, body, error

    return run


def _args(url):
    return [
        "-user_agent",
        AGENT,
        "-allowed_segment_extensions",
        "ALL",
        "-extension_picky",
        "0",
        "-i",
        url,
        "-sn",
        "-dn",
        "-c",
        "copy",
        "-f",
        "mpegts",
        "pipe:1",
    ]


@pytest.mark.parametrize("aligned", [True, False])
@pytest.mark.parametrize("match", [True, False, None], ids=["matching", "non-matching", "no-delay"])
def test_audio_delay_command(monkeypatch, aligned, match) -> None:
    """Match the original URL and delay only audio on either launcher path."""
    url = "https://example.test/live.m3u8?key=a=b&view=1"
    master = "http://127.0.0.1:1234/master.m3u8"
    calls = []

    def prepare(*_):
        if not aligned:
            raise ValueError
        return MASTER.encode()

    monkeypatch.setattr(launch, "_prepare", prepare)
    monkeypatch.setattr(launch, "_serve", lambda _: master)
    monkeypatch.setattr(launch.os, "execvp", lambda *args: calls.append(args))
    delays = [] if match is None else [f"1.724={url if match else url + '0'}"]
    launch._main(AGENT, url, *delays)

    args = _args(master if aligned else url)
    if match:
        args[-3:-3] = ["-bsf:a", "setts=ts=TS+1.724/TB"]
    if not aligned:
        args[:0] = ["-analyzeduration", "20M", "-probesize", "100M"]
    assert calls == [("ffmpeg", ["ffmpeg", *args])]


def test_launch(serve, run_launcher) -> None:
    """Follow redirects, check both playlists concurrently and serve the reduced master just once."""
    requests = {}
    both = Barrier(2, timeout=2)

    def respond(request):
        _, path, headers, _ = request
        requests[path] = headers["user-agent"]
        if path == "/start":
            return 302, "/live/master.m3u8"
        if path == "/live/master.m3u8":
            return 200, (MASTER + "#EXT-X-STREAM-INF:BANDWIDTH=9\nlow.m3u8\n").encode()
        both.wait()
        return 200, MEDIA

    base = serve(respond)
    args, body, error = run_launcher(base + "/start", profile=True)
    assert not error
    assert requests == dict.fromkeys(["/start", "/live/master.m3u8", "/live/video.m3u8", "/live/it,2.m3u8"], AGENT)
    local = args[args.index("-i") + 1]
    assert local.startswith("http://127.0.0.1:")
    assert args == _args(local)
    assert body == MASTER.replace("it,2", f"{base}/live/it,2").replace("video.m3u8", f"{base}/live/video.m3u8")
    with pytest.raises(OSError):
        urlopen(local, timeout=1)


@pytest.mark.parametrize("failure", ["media", "muxed", "http", "bad audio", "stall"])
def test_fallback(serve, run_launcher, failure) -> None:
    """A failed or stalled request hands the original stream to ffmpeg without logging credentials."""

    def respond(request):
        if request[1] != "/start?secret":
            return 200, b"invalid" if request[1].endswith("it,2.m3u8") else MEDIA
        return {
            "media": (200, MEDIA),
            "muxed": (200, MASTER.replace(TRACK, "").encode()),
            "http": (503, b""),
            "bad audio": (200, MASTER.encode()),
        }[failure]

    with socket.socket() as stalled:
        stalled.bind(("127.0.0.1", 0))
        stalled.listen()
        base = f"http://127.0.0.1:{stalled.getsockname()[1]}" if failure == "stall" else serve(respond)
        url = base + "/start?secret"
        start = time.monotonic()
        args, body, error = run_launcher(url)
        if failure == "stall":
            assert launch.REQUEST <= time.monotonic() - start < launch.REQUEST + 2
    assert args == ["-analyzeduration", "20M", "-probesize", "100M", *_args(url)]
    assert body is None
    assert len(error.splitlines()) == 1
    assert "secret" not in error and base not in error and AGENT not in error
