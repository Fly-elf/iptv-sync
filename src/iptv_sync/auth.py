"""Authenticate to Dispatcharr and wait for its API to become ready."""

import json
import os
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from typing import Any

_INITIALIZE = "/api/accounts/initialize-superuser/"
_TOKEN = "/api/accounts/token/"
_SETTINGS = "/api/core/settings/"
_CONNECTION_ERRORS = (OSError, HTTPException)


class DispatcharrAuth:
    """Keep the Dispatcharr API key or the current bearer token for one run."""

    def __init__(self, base: str) -> None:
        """Read authentication settings for the given Dispatcharr URL."""
        self._base = base
        self._credentials = None
        self.header: tuple[str, str] | None = None
        if key := os.environ.get("DISPATCHARR_API_KEY"):
            self.header = ("X-API-Key", key)
        elif password := os.environ.get("DISPATCHARR_PASSWORD"):
            self._credentials = {"username": os.environ.get("DISPATCHARR_USERNAME", "admin"), "password": password}
        else:
            raise SystemExit("Set DISPATCHARR_API_KEY or DISPATCHARR_PASSWORD")

    def connect(self) -> None:
        """Wait for readiness, then bootstrap and sign in when using a password."""
        if self._credentials is None:
            self._wait_ready(_SETTINGS)
            return

        status = self._wait_ready(_INITIALIZE)
        if not isinstance(status, dict) or not isinstance(status.get("superuser_exists"), bool):
            raise SystemExit("Dispatcharr administrator check returned an invalid response")
        if not status["superuser_exists"]:
            self._post(_INITIALIZE, "administrator creation")
        self.sign_in()

    def sign_in(self) -> bool:
        """Renew a password session and report whether it can be renewed."""
        if self._credentials is None:
            return False
        tokens = self._post(_TOKEN, "login")
        access = tokens.get("access") if isinstance(tokens, dict) else None
        if not isinstance(access, str) or not access:
            raise SystemExit("Dispatcharr login returned no access token")
        self.header = ("Authorization", f"Bearer {access}")
        return True

    def _wait_ready(self, path: str) -> Any:
        deadline = time.monotonic() + 300
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                return self._request(path, timeout=min(5, remaining))
            except urllib.error.HTTPError as error:
                error.close()
                if not 500 <= error.code < 600:
                    raise SystemExit(f"Dispatcharr readiness check failed (HTTP {error.code})") from None
            except _CONNECTION_ERRORS:
                pass
            except ValueError:
                raise SystemExit("Dispatcharr readiness check returned an invalid response") from None
            time.sleep(max(0, min(5, deadline - time.monotonic())))
        raise SystemExit("Dispatcharr API not reachable after 5 minutes")

    def _post(self, path: str, operation: str) -> Any:
        try:
            return self._request(path, timeout=10, body=self._credentials)
        except urllib.error.HTTPError as error:
            error.close()
            raise SystemExit(f"Dispatcharr {operation} failed (HTTP {error.code})") from None
        except _CONNECTION_ERRORS:
            raise SystemExit(f"Dispatcharr {operation} failed (connection error)") from None
        except ValueError:
            raise SystemExit(f"Dispatcharr {operation} returned an invalid response") from None

    def _request(self, path: str, timeout: float, body: dict[str, str] | None = None) -> Any:
        headers = {"Content-Type": "application/json"}
        if body is None and self.header is not None:
            headers[self.header[0]] = self.header[1]
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self._base + path, data=data, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
