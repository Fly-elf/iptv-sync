"""Start ffmpeg on the best HLS variant and its separate audio once their live playlists agree.

Dispatcharr runs this source with python3 -c, followed by the user agent, stream URL and optional seconds=URL pairs.
ffmpeg starts three segments from each playlist's end and only corrects a gap of one.
When run as a file, drop the script directory so its sibling http.py cannot shadow the standard library.
"""

import os
import re
import signal
import sys
import time

if __name__ == "__main__" and "__file__" in globals() and not sys.flags.safe_path:
    sys.path.pop(0)

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urljoin
from urllib.request import Request, urlopen

# Dispatcharr gives a process 8 s to send its first bytes, ffmpeg needs 1 to 2 of them.
REQUEST = 3  # seconds for one answer
WAIT = 4  # seconds for the playlists to agree


def _fetch(agent, url):
    with urlopen(Request(url, headers={"User-Agent": agent}), timeout=REQUEST) as reply:
        lines = reply.read().decode("utf-8-sig").splitlines()
        if lines[0] != "#EXTM3U":
            raise ValueError
        return reply.url, lines


def _attributes(line):
    return {k: v.strip('"') for k, v in re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line)}


def _master(base, lines):
    variants, tracks = [], []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _attributes(line)
            if "RESOLUTION" not in attrs and re.fullmatch(r"(?:mp4a[.\d]*|ac-3|ec-3|opus)", attrs.get("CODECS", "")):
                continue
            variants.append((int(attrs["BANDWIDTH"]), line, lines[i + 1], attrs))
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = _attributes(line)
            if attrs["TYPE"] == "AUDIO" and attrs.get("URI"):
                tracks.append((line, attrs))

    _, info, uri, variant = max(variants, key=lambda v: v[0])
    group = (t for t in tracks if t[1]["GROUP-ID"] == variant["AUDIO"])
    track, attrs = max(group, key=lambda t: t[1].get("DEFAULT") == "YES")
    if not uri or uri.startswith("#"):
        raise ValueError
    video, audio = urljoin(base, uri), urljoin(base, attrs["URI"])
    track = track.replace(f'URI="{attrs["URI"]}"', f'URI="{audio}"')
    return f"#EXTM3U\n{track}\n{info}\n{video}\n", (video, audio)


def _end(lines):
    sequence = next((int(s.partition(":")[2]) for s in lines if s.startswith("#EXT-X-MEDIA-SEQUENCE:")), 0)
    segments = sum(s.startswith("#EXTINF:") for s in lines)
    if not segments or segments != sum(bool(s) and not s.startswith("#") for s in lines):
        raise ValueError
    return sequence + segments


def _wait(ends):
    before = start = time.monotonic()
    while before < start + WAIT:
        video, audio = ends()
        gap = abs(video - audio)
        now = time.monotonic()
        if not gap or (before == start and gap > 4) or (now - start >= 1.5 and gap == 1):
            return
        time.sleep(max(0, min(before + 0.5, start + WAIT) - now))
        before = time.monotonic()


# Socket timeouts alone do not bound DNS, redirects or attempts on several dead addresses.
# On failure exec replaces even a stuck worker. On success join both threads before forking.
def _prepare(agent, url):
    def end(address):
        return _end(_fetch(agent, address)[1])

    pool = ThreadPoolExecutor(2)
    master, urls = _master(*pool.submit(_fetch, agent, url).result(timeout=REQUEST))
    _wait(lambda: pool.map(end, urls, timeout=REQUEST))
    pool.shutdown()
    return master.encode()


class _Master(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response_only(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(self.server.master)))
        self.end_headers()
        self.wfile.write(self.server.master)


# A grandchild serves one request so ffmpeg has no child to reap and inherits neither the socket nor a timer.
def _serve(master):
    with HTTPServer(("127.0.0.1", 0), _Master) as server:
        server.master = master
        if child := os.fork():
            if os.waitpid(child, 0)[1]:
                raise OSError
            return f"http://127.0.0.1:{server.server_port}/master.m3u8"
        try:
            if os.fork():
                os._exit(0)
            os.close(1)
            os.close(2)
            signal.alarm(10)
            server.handle_request()
            os._exit(0)
        finally:
            os._exit(1)


def _main(agent, url, *delays):
    audio = []
    for delay in delays:
        seconds, _, address = delay.partition("=")
        if address == url:
            audio = ["-bsf:a", f"setts=ts=TS+{seconds}/TB"]
            break
    try:
        url = _serve(_prepare(agent, url))
        options = []
    except Exception as error:  # noqa: BLE001 - any launcher failure must leave playback to ffmpeg
        print(f"launch: {type(error).__name__}, using original stream", file=sys.stderr)
        options = ["-analyzeduration", "20M", "-probesize", "100M"]
    args = ["-user_agent", agent, "-allowed_segment_extensions", "ALL", "-extension_picky", "0", "-i", url]
    os.execvp("ffmpeg", ["ffmpeg", *options, *args, "-sn", "-dn", "-c", "copy", *audio, "-f", "mpegts", "pipe:1"])


if __name__ == "__main__":
    _main(*sys.argv[1:])
