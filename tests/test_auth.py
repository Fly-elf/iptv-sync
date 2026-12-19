"""Dispatcharr authentication tests using real HTTP requests."""

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from iptv_sync import dispatcharr_sync as sync
from iptv_sync.auth import DispatcharrAuth

INITIALIZE = "/api/accounts/initialize-superuser/"
TOKEN = "/api/accounts/token/"
SETTINGS = "/api/core/settings/"
PASSWORD = "example-test-password"
KEY = "example-test-key"


@pytest.fixture(autouse=True)
def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use known credentials independently of the caller's environment."""
    monkeypatch.delenv("DISPATCHARR_API_KEY", raising=False)
    monkeypatch.delenv("DISPATCHARR_USERNAME", raising=False)
    monkeypatch.setenv("DISPATCHARR_PASSWORD", PASSWORD)
    monkeypatch.setenv("no_proxy", "127.0.0.1")


@pytest.fixture
def dispatcharr(serve, monkeypatch: pytest.MonkeyPatch) -> Callable:
    """Serve scripted responses and record the actual requests in order."""

    def start(*responses: tuple[int, Any]) -> tuple[str, list]:
        replies = iter(responses)
        requests = []

        def respond(request):
            requests.append(request)
            return next(replies, (500, {"error": "Unexpected request"}))

        url = serve(respond)
        monkeypatch.setattr(sync, "DISPATCHARR", url)
        return url, requests

    return start


def _connect(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    auth = DispatcharrAuth(url)
    monkeypatch.setattr(sync, "DISPATCHARR_AUTH", auth, raising=False)
    auth.connect()


def _routes(requests: list) -> list[tuple[str, str]]:
    return [(method, path) for method, path, _, _ in requests]


def test_creates_first_administrator_before_login(dispatcharr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Create the initial admin using the default username, then use a bearer token."""
    url, requests = dispatcharr(
        (200, {"superuser_exists": False}),
        (200, {"superuser_exists": True}),
        (200, {"access": "first"}),
        (200, []),
    )
    _connect(url, monkeypatch)
    assert sync.api("GET", SETTINGS, base=url) == []
    assert _routes(requests) == [("GET", INITIALIZE), ("POST", INITIALIZE), ("POST", TOKEN), ("GET", SETTINGS)]
    assert requests[1][3] == requests[2][3] == {"username": "admin", "password": PASSWORD}
    assert requests[3][2]["authorization"] == "Bearer first"


def test_signs_in_as_existing_administrator(dispatcharr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the configured username and skip administrator creation."""
    monkeypatch.setenv("DISPATCHARR_USERNAME", "operator")
    url, requests = dispatcharr((200, {"superuser_exists": True}), (200, {"access": "first"}))
    _connect(url, monkeypatch)
    assert _routes(requests) == [("GET", INITIALIZE), ("POST", TOKEN)]
    assert requests[1][3] == {"username": "operator", "password": PASSWORD}


def test_refused_login_exits_once_without_echoing_credentials(dispatcharr, tmp_path: Path) -> None:
    """Emit one safe stderr line and exit 1 after the first refused login."""
    url, requests = dispatcharr((200, {"superuser_exists": True}), (401, {"detail": PASSWORD}))
    playlists = tmp_path / "playlists.toml"
    playlists.write_text(
        '[[playlist]]\nname = "Test"\nenabled = true\nuser_agent = "UA"\nfirst_number = 1\nm3u = "http://example.test"\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-c", "from iptv_sync.dispatcharr_sync import main; main()"],
        env={**os.environ, "DISPATCHARR_URL": url, "IPTV_PLAYLISTS": str(playlists)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Dispatcharr API POST /api/accounts/token/: HTTP 401\n"
    assert _routes(requests) == [("GET", INITIALIZE), ("POST", TOKEN)]


def test_expired_token_repeats_request_with_new_token(dispatcharr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replay the same API request once after password login issues a new token."""
    url, requests = dispatcharr(
        (200, {"superuser_exists": True}),
        (200, {"access": "old"}),
        (401, {}),
        (200, {"access": "new"}),
        (200, {"ok": True}),
    )
    _connect(url, monkeypatch)
    assert sync.api("POST", SETTINGS, {"value": True}, base=url) == {"ok": True}
    assert _routes(requests) == [
        ("GET", INITIALIZE),
        ("POST", TOKEN),
        ("POST", SETTINGS),
        ("POST", TOKEN),
        ("POST", SETTINGS),
    ]
    assert requests[2][2]["authorization"] == "Bearer old"
    assert requests[4][2]["authorization"] == "Bearer new"
    assert requests[2][3] == requests[4][3] == {"value": True}


def test_repeated_401_fails_without_another_login(dispatcharr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Surface the retried request's 401 without leaking the response body."""
    url, requests = dispatcharr(
        (200, {"superuser_exists": True}),
        (200, {"access": "old"}),
        (401, {}),
        (200, {"access": "renewed-token"}),
        (401, {"detail": "renewed-token"}),
    )
    _connect(url, monkeypatch)
    with pytest.raises(
        SystemExit, match=r'^Dispatcharr API GET /api/core/settings/: HTTP 401: {"detail": "\[redacted\]"}$'
    ):
        sync.api("GET", SETTINGS, base=url)
    assert _routes(requests) == [
        ("GET", INITIALIZE),
        ("POST", TOKEN),
        ("GET", SETTINGS),
        ("POST", TOKEN),
        ("GET", SETTINGS),
    ]


@pytest.mark.parametrize("password", [None, PASSWORD], ids=["key-only", "key-takes-precedence"])
def test_api_key_authentication(dispatcharr, monkeypatch: pytest.MonkeyPatch, password: str | None) -> None:
    """Use the API key for readiness and API calls, including when a password is set."""
    if password is None:
        monkeypatch.delenv("DISPATCHARR_PASSWORD")
    monkeypatch.setenv("DISPATCHARR_API_KEY", KEY)
    url, requests = dispatcharr((200, []), (200, []))
    _connect(url, monkeypatch)
    assert sync.api("GET", SETTINGS, base=url) == []
    assert _routes(requests) == [("GET", SETTINGS), ("GET", SETTINGS)]
    assert [headers["x-api-key"] for _, _, headers, _ in requests] == [KEY, KEY]
    assert all("authorization" not in headers for _, _, headers, _ in requests)


def test_retries_startup_502(dispatcharr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Wait through a proxy's 502 before signing in."""
    url, requests = dispatcharr((502, {}), (200, {"superuser_exists": True}), (200, {"access": "first"}))
    _connect(url, monkeypatch)
    assert _routes(requests) == [("GET", INITIALIZE), ("GET", INITIALIZE), ("POST", TOKEN)]


def test_readiness_4xx_is_final(dispatcharr, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the readiness check on a 4xx without retrying."""
    url, requests = dispatcharr((403, {"detail": PASSWORD}))
    with pytest.raises(SystemExit, match=r"^Dispatcharr API GET /api/accounts/initialize-superuser/: HTTP 403$"):
        _connect(url, monkeypatch)
    assert _routes(requests) == [("GET", INITIALIZE)]


@pytest.mark.parametrize("status", [200, 400, 503])
def test_response_excerpt(dispatcharr, monkeypatch, status):
    """Include the operation and at most 300 characters on a single line."""
    url, _ = dispatcharr((200, {"superuser_exists": True}), (200, {"access": "abc"}), (status, b"bad\n" + b"x" * 500))
    _connect(url, monkeypatch)
    with pytest.raises(SystemExit) as result:
        sync.api("PATCH", SETTINGS, {})
    message = str(result.value)
    assert message.startswith(f"Dispatcharr API PATCH {SETTINGS}: HTTP {status}")
    assert message.endswith("bad " + "x" * 296)
    assert len(message.splitlines()) == 1


def test_invalid_login_json_is_private(dispatcharr, monkeypatch):
    """Hide a malformed response that echoes credentials."""
    url, _ = dispatcharr((200, {"superuser_exists": True}), (200, PASSWORD.encode()))
    with pytest.raises(SystemExit) as result:
        _connect(url, monkeypatch)
    assert str(result.value) == f"Dispatcharr API POST {TOKEN}: HTTP 200, invalid JSON"


def test_invalid_list_response(dispatcharr, monkeypatch):
    """Stop before applying changes when a list endpoint returns the wrong JSON shape."""
    url, _ = dispatcharr((200, {"superuser_exists": True}), (200, {"access": "abc"}), (200, {"unexpected": True}))
    _connect(url, monkeypatch)
    with pytest.raises(SystemExit, match="expected a list"):
        sync.items("/api/channels/streams/")
