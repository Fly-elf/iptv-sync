"""Stream reachability tests against loopback sockets."""

import asyncio
import socket

import pytest

from iptv_sync.probe import HEAD, Reach, probe


def test_probe_accepts_http_200(serve) -> None:
    """Treat a successful ranged GET as reachable."""
    requests = []

    def respond(request):
        requests.append(request)
        return 200, {}

    url = serve(respond)
    assert asyncio.run(probe([(url, "Test player")], retry_delay=0)) == [Reach(True)]
    method, _, headers, _ = requests[0]
    assert method == "GET"
    assert headers["range"] == "bytes=0-16383"
    assert headers["user-agent"] == "Test player"


def test_probe_does_not_retry_http_404(serve) -> None:
    """Treat an HTTP error as final."""
    requests = []

    def respond(request):
        requests.append(request)
        return 404, {}

    url = serve(respond)
    assert asyncio.run(probe([(url, "Test player")], retry_delay=0)) == [Reach(False)]
    assert len(requests) == 1


def test_probe_handles_connection_refused() -> None:
    """Treat a connection failure as unreachable after retrying."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        assert asyncio.run(probe([(url, "Test player")], timeout=1, retry_delay=0)) == [Reach(False)]


def test_malformed_stream_url(serve) -> None:
    """A broken IPv6 URL must not cancel other probes."""
    good = serve(lambda _: (200, {}))
    assert asyncio.run(probe([("http://[", "UA"), (good, "UA")], retry_delay=0)) == [Reach(False), Reach(True)]


AUDIO = b'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Italiano",URI="audio.m3u8"\n'


@pytest.mark.parametrize(
    ("body", "separate"),
    [
        (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n" + AUDIO, True),
        (b"#EXTM3U\n" + b"#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n" * 100 + AUDIO, True),
        (b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="In the video"\n', False),
        (b'#EXTM3U\n#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s",NAME="IT",URI="s.m3u8"\n', False),
        (b"G" * (HEAD * 4) + AUDIO, False),
        (b"", False),
    ],
)
def test_probe_recognises_audio_in_its_own_playlist(serve, body, separate) -> None:
    """Tell the HLS master playlists whose audio has to be muxed in from everything else."""
    url = serve(lambda _: (200, body))
    assert asyncio.run(probe([(url, "Test player")], retry_delay=0)) == [Reach(True, separate)]


def test_probe_accepts_a_stream_that_stalls_after_its_headers() -> None:
    """Keep a live stream reachable when its body does not come in time."""

    async def run():
        async def stall(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\n\r\n#EXTM3U\n")
            await writer.drain()
            await reader.read()
            writer.close()

        async with await asyncio.start_server(stall, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            return await probe([(f"http://127.0.0.1:{port}/", "Test player")], timeout=0.3, retry_delay=0)

    assert asyncio.run(run()) == [Reach(True)]
