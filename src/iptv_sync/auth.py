"""Authenticate to Dispatcharr and wait for its API to become ready."""

import os
import time
from typing import Any

from iptv_sync.http import ApiError, request

_INITIALIZE = "/api/accounts/initialize-superuser/"
_TOKEN = "/api/accounts/token/"
_SETTINGS = "/api/core/settings/"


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
            self._post(_INITIALIZE)
        self.sign_in()

    def sign_in(self) -> bool:
        """Renew a password session and report whether it can be renewed."""
        if self._credentials is None:
            return False
        tokens = self._post(_TOKEN)
        access = tokens.get("access") if isinstance(tokens, dict) else None
        if not isinstance(access, str) or not access:
            raise SystemExit("Dispatcharr login returned no access token")
        self.header = ("Authorization", f"Bearer {access}")
        return True

    def _wait_ready(self, path: str) -> Any:
        deadline = time.monotonic() + 300
        last = ""
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                return request(self._base, "GET", path, self.header, timeout=min(5, remaining))
            except ApiError as error:
                if error.status is not None and not 500 <= error.status < 600:
                    raise SystemExit(str(error)) from None
                last = str(error)
            time.sleep(max(0, min(5, deadline - time.monotonic())))
        raise SystemExit(f"{last} (not ready after 5 minutes)")

    def _post(self, path: str) -> Any:
        try:
            return request(self._base, "POST", path, body=self._credentials, timeout=10)
        except ApiError as error:
            raise SystemExit(str(error)) from None
