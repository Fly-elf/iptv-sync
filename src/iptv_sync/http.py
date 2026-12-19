"""Shared JSON transport for Dispatcharr and Jellyfin."""

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from http.client import HTTPException
from typing import Any


class ApiError(Exception):
    """Report a safe diagnostic and retain the status for retry decisions."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Attach the HTTP status when the server responded."""
        super().__init__(message)
        self.status = status


def _excerpt(data, header):
    text = data.decode(errors="replace")
    secrets = [os.getenv(key) for key in ("DISPATCHARR_PASSWORD", "DISPATCHARR_API_KEY", "JELLYFIN_API_KEY")]
    if header:
        secrets.append(header[1].removeprefix("Bearer "))
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]").replace(json.dumps(secret)[1:-1], "[redacted]")
    text = re.sub(r'(?i)("(?:password|access|refresh|token|api_key)"\s*:\s*")[^"]*', r"\1[redacted]", text)
    return " ".join(text[:300].splitlines())


def request(
    base: str,
    method: str,
    path: str,
    header: tuple[str, str] | None = None,
    body: dict[str, Any] | None = None,
    files: dict[str, tuple[str, bytes]] | None = None,
    *,
    timeout: float = 300,
    service: str = "Dispatcharr",
) -> Any:
    """Send an API request. Never include a login response in diagnostics."""
    label = f"{service} API {method} {path}"
    login = path.startswith("/api/accounts/")
    headers = {"Content-Type": "application/json"}
    if header:
        headers[header[0]] = header[1]
    data = json.dumps(body).encode() if body is not None else None
    if files:
        boundary = uuid.uuid4().hex
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, v in (body or {}).items()
        ]
        parts += [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode()
            + content
            + b"\r\n"
            for k, (fn, content) in files.items()
        ]
        data = b"".join(parts) + f"--{boundary}--\r\n".encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    try:
        req = urllib.request.Request(base + path, method=method, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as error:
        with error:
            try:
                raw = b"" if login else error.read(4096)
            except OSError, HTTPException:
                raw = b""
        detail = f": {_excerpt(raw, header)}" if raw else ""
        raise ApiError(f"{label}: HTTP {error.code}{detail}", error.code) from None
    except OSError, HTTPException, ValueError:
        raise ApiError(f"{label}: connection error") from None
    if not raw and (status == 204 or service == "Jellyfin" and method == "POST"):
        return None
    try:
        return json.loads(raw)
    except ValueError, RecursionError:
        detail = "" if login else f": {_excerpt(raw, header)}"
        raise ApiError(f"{label}: HTTP {status}, invalid JSON{detail}", status) from None
