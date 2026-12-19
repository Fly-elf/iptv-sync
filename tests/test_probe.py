"""Stream reachability tests against loopback sockets."""

import asyncio
import socket

from iptv_sync.probe import probe


def test_probe_accepts_http_200(serve) -> None:
    """Treat a successful ranged GET as reachable."""
    requests = []

    def respond(request):
        requests.append(request)
        return 200, {}

    url = serve(respond)
    assert asyncio.run(probe([(url, "Test player")], retry_delay=0)) == [True]
    method, _, headers, _ = requests[0]
    assert method == "GET"
    assert headers["range"] == "bytes=0-2047"
    assert headers["user-agent"] == "Test player"


def test_probe_does_not_retry_http_404(serve) -> None:
    """Treat an HTTP error as final."""
    requests = []

    def respond(request):
        requests.append(request)
        return 404, {}

    url = serve(respond)
    assert asyncio.run(probe([(url, "Test player")], retry_delay=0)) == [False]
    assert len(requests) == 1


def test_probe_handles_connection_refused() -> None:
    """Treat a connection failure as unreachable after retrying."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        assert asyncio.run(probe([(url, "Test player")], timeout=1, retry_delay=0)) == [False]


def test_malformed_stream_url(serve) -> None:
    """A broken IPv6 URL must not cancel other probes."""
    good = serve(lambda _: (200, {}))
    assert asyncio.run(probe([("http://[", "UA"), (good, "UA")], retry_delay=0)) == [False, True]
