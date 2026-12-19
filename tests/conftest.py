"""Loopback HTTP fixtures for API and stream tests."""

import json
from collections.abc import Callable, Iterator
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

import pytest

Request = tuple[str, str, dict[str, str], Any]
Responder = Callable[[Request], tuple[int, Any]]


def _body(data, content_type):
    if not data:
        return None
    if not content_type.startswith("multipart/form-data"):
        return json.loads(data)
    msg = BytesParser(policy=policy.default).parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + data)
    fields = {}
    for part in msg.iter_parts():
        key = part.get_param("name", header="Content-Disposition")
        if filename := part.get_filename():
            fields["file_path"] = "/data/uploads/m3us/" + filename
            fields[key] = part.get_content().decode()
        else:
            fields[key] = part.get_content()
    return fields


@pytest.fixture
def serve() -> Iterator[Callable[[Responder], str]]:
    """Start an HTTP server that sends the given responder's JSON replies."""
    servers = []

    def start(respond: Responder, host: str = "127.0.0.1") -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._respond()

            def do_POST(self) -> None:
                self._respond()

            do_PATCH = do_DELETE = do_POST  # noqa: N815

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _respond(self) -> None:
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                headers = {name.lower(): value for name, value in self.headers.items()}
                status, body = respond((self.command, self.path, headers, _body(data, headers.get("content-type", ""))))
                payload = body if isinstance(body, bytes) else json.dumps(body).encode()
                if status == 204:
                    payload = b""
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", body)
                mime = {".xml": "application/xml", ".m3u": "audio/x-mpegurl", ".m3u8": "application/vnd.apple.mpegurl"}
                self.send_header("Content-Type", mime.get(self.path[self.path.rfind(".") :], "application/json"))
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer((host, 0), Handler)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}"

    yield start

    for server, thread in servers:
        server.shutdown()
        server.server_close()
        thread.join()
