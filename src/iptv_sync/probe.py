"""Probe IPTV streams concurrently."""

import asyncio
import re
import ssl
from collections import defaultdict
from typing import NamedTuple
from urllib.parse import urlsplit

import aiohttp
import certifi

HEAD = 16384  # bytes read of each answer: enough for an HLS master playlist


class Reach(NamedTuple):
    """What a probe found out about a stream."""

    ok: bool
    separate_audio: bool = False  # an HLS master playlist whose audio is a playlist of its own


async def probe(
    targets: list[tuple[str, str]], per_host: int = 2, limit: int = 64, timeout: float = 10, retry_delay: float = 5
) -> list[Reach]:
    """Reachability (HTTP < 400) and kind of each (url, user_agent), checked concurrently.

    At most `per_host` requests per hostname and `limit` overall run at once (shared servers throttle bursts of new
    connections). A connect timeout on a host that has not answered yet in the pass marks it dead: its queued URLs
    fail without waiting. Network errors get a second pass after `retry_delay`, HTTP errors are final. Certificates are
    verified against certifi, as streamlink (requests) does.

    Example: asyncio.run(probe([("https://…/index.m3u8", "VLC/3.0")])) -> [Reach(ok=True)]
    """
    result: dict[int, Reach | None] = {}
    tls = ssl.create_default_context(cafile=certifi.where())
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0, ssl=tls),
        timeout=aiohttp.ClientTimeout(connect=timeout, sock_read=timeout),
    ) as session:
        await _pass(session, targets, range(len(targets)), result, per_host, limit)
        if retry := [i for i, reach in result.items() if reach is None]:
            await asyncio.sleep(retry_delay)
            await _pass(session, targets, retry, result, per_host, limit)
    return [result[i] or Reach(False) for i in range(len(targets))]


async def _head(response):
    """First bytes of the answer. A stream that stalls after its headers is still a reachable one."""
    data = b""
    try:
        while len(data) < HEAD and (data or b"#EXTM3U").startswith(b"#EXTM3U"):
            if not (chunk := await response.content.read(HEAD - len(data))):
                break
            data += chunk
    except TimeoutError, aiohttp.ClientError:
        pass
    return data


def _separate_audio(data):
    return any(
        re.search(r"TYPE=AUDIO\b.*\bURI=", line) for line in re.findall(r"#EXT-X-MEDIA:.*", data.decode("latin-1"))
    )


async def _pass(session, targets, todo, result, per_host, limit):
    hosts = defaultdict(lambda: asyncio.Semaphore(per_host))
    overall = asyncio.Semaphore(limit)
    dead, alive = set(), set()

    async def check(i):
        url, ua = targets[i]
        try:
            host = urlsplit(url).hostname
        except ValueError:
            result[i] = Reach(False)
            return
        async with hosts[host], overall:
            if host in dead:
                result[i] = None
                return
            try:
                async with session.get(url, headers={"User-Agent": ua, "Range": f"bytes=0-{HEAD - 1}"}) as r:
                    alive.add(host)
                    ok = r.status < 400
                    result[i] = Reach(ok, ok and _separate_audio(await _head(r)))
            except aiohttp.ConnectionTimeoutError:
                if host not in alive:
                    dead.add(host)
                result[i] = None
            except Exception:  # noqa: BLE001 - any failure is just "unreachable", never abort the TaskGroup
                result[i] = None

    async with asyncio.TaskGroup() as tg:
        for i in todo:
            tg.create_task(check(i))
