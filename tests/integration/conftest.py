"""A disposable Dispatcharr instance with HTTP fixtures reachable from Docker."""

import secrets
import socket
import subprocess
import uuid

import pytest

from iptv_sync import dispatcharr_sync as sync
from iptv_sync.auth import DispatcharrAuth
from iptv_sync.http import request
from tests.fake import ACCOUNTS, CHANNELS, SOURCES
from tests.scenarios import Site

VERSION = "0.34.1"
HOST = "host.docker.internal"


def _docker(*args, timeout=30, check=True):
    return subprocess.run(
        ["docker", *args], check=check, timeout=timeout, text=True, stdout=subprocess.PIPE
    ).stdout.strip()


@pytest.fixture(scope="session")
def dispatcharr_container():
    """Share one disposable container between the API and playback tests."""
    name = f"iptv-sync-test-{uuid.uuid4().hex}"
    try:
        _docker(
            "run",
            "--detach",
            "--rm",
            "--name",
            name,
            "--add-host",
            f"{HOST}:host-gateway",
            "--publish",
            "127.0.0.1::9191",
            "--volume",
            "/data",
            f"ghcr.io/dispatcharr/dispatcharr:{VERSION}",
            timeout=600,
        )
        yield name
    finally:
        _docker("rm", "--force", "--volumes", name, check=False)


@pytest.fixture(scope="session")
def dispatcharr(dispatcharr_container):
    """Bootstrap once, including password login, then avoid the login rate limit."""
    base = "http://" + _docker("port", dispatcharr_container, "9191/tcp")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("no_proxy", f"127.0.0.1,{HOST}")
        env.delenv("DISPATCHARR_API_KEY", raising=False)
        env.setenv("DISPATCHARR_USERNAME", "admin")
        env.setenv("DISPATCHARR_PASSWORD", secrets.token_urlsafe(32))
        auth = DispatcharrAuth(base)
        auth.connect()
        result = request(base, "POST", "/api/accounts/api-keys/generate/", auth.header, {}, timeout=15)
        env.setenv("DISPATCHARR_API_KEY", result["key"])
        yield base


@pytest.fixture
def site(dispatcharr, serve, tmp_path, monkeypatch):
    """Use Docker's gateway inside the container and loopback for the host's own probes."""
    resolve = socket.getaddrinfo

    def local(host, *args, **kwargs):
        return resolve("127.0.0.1" if host == HOST else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local)
    site = Site(dispatcharr, tmp_path / "playlists.toml", monkeypatch)
    site.url = serve(site.serve, "0.0.0.0").replace("127.0.0.1", HOST)
    auth = DispatcharrAuth(dispatcharr)
    monkeypatch.setattr(sync, "DISPATCHARR_AUTH", auth, raising=False)
    for row in sync.items(CHANNELS + "?visibility_filter=all"):
        sync.api("DELETE", f"{CHANNELS}{row['id']}/")
    for row in sync.items(ACCOUNTS):
        if not row["locked"]:
            sync.api("DELETE", f"{ACCOUNTS}{row['id']}/")
    for row in sync.items(SOURCES):
        if row["source_type"] == "xmltv":
            sync.api("DELETE", f"{SOURCES}{row['id']}/")
    return site
