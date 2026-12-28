"""WSGI entry point for Together on a persistent Python web host.

Place this file beside ``server.py`` and point the host's WSGI configuration
at ``application``. The local ``python3 server.py`` command remains available.
"""

from __future__ import annotations

import io
import logging
import os
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

# PythonAnywhere serves the site over HTTPS. Set this before importing server,
# which reads the setting when it creates session cookies.
os.environ["CAMPUS_SECURE_COOKIE"] = "1"

from server import CampusHandler, ROOT, init_db  # noqa: E402


def _database_path() -> Path:
    configured = os.environ.get("CAMPUS_DB_PATH")
    path = Path(configured).expanduser() if configured else ROOT / "data" / "campus.db"
    if not path.is_absolute():
        path = ROOT / path
    return path.resolve()


DB_PATH = _database_path()
init_db(DB_PATH)


class WSGICampusHandler(CampusHandler):
    """Supply the request and response fields used by CampusHandler."""

    def __init__(self, environ: dict):
        self.path = environ.get("PATH_INFO", "/")
        if environ.get("QUERY_STRING"):
            self.path += "?" + environ["QUERY_STRING"]

        self.headers = {
            name[5:].replace("_", "-").title(): value
            for name, value in environ.items()
            if name.startswith("HTTP_")
        }
        for source, header in (
            ("CONTENT_TYPE", "Content-Type"),
            ("CONTENT_LENGTH", "Content-Length"),
        ):
            if source in environ:
                self.headers[header] = environ[source]
        if "Host" not in self.headers:
            host = environ.get("SERVER_NAME", "")
            port = str(environ.get("SERVER_PORT", ""))
            scheme = environ.get("wsgi.url_scheme", "http")
            if port and (scheme, port) not in (("http", "80"), ("https", "443")):
                host += ":" + port
            self.headers["Host"] = host

        self.rfile = environ["wsgi.input"]
        self.wfile = io.BytesIO()
        self.server = SimpleNamespace(db_path=DB_PATH)
        self.status_code: int | None = None
        self.response_headers: list[tuple[str, str]] = []

    def send_response(self, code: int, message: str | None = None) -> None:
        self.status_code = code

    def send_header(self, keyword: str, value: str) -> None:
        self.response_headers.append((keyword, value))

    def end_headers(self) -> None:
        pass

    def log_error(self, format: str, *args) -> None:
        logging.error(format, *args)


def application(environ: dict, start_response: Callable):
    """Serve Together through any PEP 3333-compatible WSGI server."""
    handler = WSGICampusHandler(environ)
    handler._handle(environ.get("REQUEST_METHOD", "GET"))
    if handler.status_code is None:
        raise RuntimeError("The request produced no response")
    status = HTTPStatus(handler.status_code)
    start_response(f"{status.value} {status.phrase}", handler.response_headers)
    return [handler.wfile.getvalue()]
