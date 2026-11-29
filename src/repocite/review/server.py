"""Local HTTP server for human Markdown review, annotation, and feedback export."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlsplit

from repocite.core.common import RepoCiteError
from repocite.core.gaps import analyze_gaps
from repocite.core.workspace import Workspace
from repocite.review.store import (
    add_annotation,
    delete_annotation,
    get_review_state,
    load_feedback,
    resolve_doc_path,
    set_decision,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_TTL_SECONDS = 3 * 3600
MAX_BODY_BYTES = 1_048_576


def resolve_port(port: int | None = None) -> int:
    if port is not None:
        if not 0 <= port <= 65535:
            raise RepoCiteError(f"Port must be between 0 and 65535, got {port}")
        return port
    env_port = os.environ.get("REPOCITE_REVIEW_PORT", "").strip()
    if env_port:
        try:
            parsed = int(env_port)
        except ValueError as exc:
            raise RepoCiteError(f"Invalid REPOCITE_REVIEW_PORT: {env_port!r}") from exc
        if not 1 <= parsed <= 65535:
            raise RepoCiteError(f"REPOCITE_REVIEW_PORT must be 1..65535, got {parsed}")
        return parsed
    return DEFAULT_PORT


def resolve_ttl(ttl_seconds: int | None = None) -> int:
    if ttl_seconds is not None:
        if ttl_seconds < 0:
            raise RepoCiteError(f"TTL must be >= 0 seconds, got {ttl_seconds}")
        return ttl_seconds
    env_ttl = os.environ.get("REPOCITE_REVIEW_TTL_SECONDS", "").strip()
    if env_ttl:
        try:
            parsed = int(env_ttl)
        except ValueError as exc:
            raise RepoCiteError(f"Invalid REPOCITE_REVIEW_TTL_SECONDS: {env_ttl!r}") from exc
        if parsed < 0:
            raise RepoCiteError(f"REPOCITE_REVIEW_TTL_SECONDS must be >= 0, got {parsed}")
        return parsed
    return DEFAULT_TTL_SECONDS


class ReviewHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    ttl_seconds: float | None = None
    expires_at: str | None = None


class ReviewHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, workspace: Workspace, ui_html: bytes, **kwargs) -> None:
        self.workspace = workspace
        self.ui_html = ui_html
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args) -> None:
        return

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _read_json_body(self) -> dict:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError as exc:
            raise RepoCiteError("Invalid Content-Length header") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise RepoCiteError("Request payload size out of bounds")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RepoCiteError(f"Invalid JSON request body: {exc}") from exc
        if not isinstance(data, dict):
            raise RepoCiteError("JSON request body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        try:
            if parsed.path in {"/", "/index.html"}:
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", self.ui_html)
                return
            if parsed.path == "/api/state":
                self._send_json(HTTPStatus.OK, get_review_state(self.workspace))
                return
            if parsed.path == "/api/doc":
                params = parse_qs(parsed.query)
                doc_key = (params.get("key") or [""])[0]
                if not doc_key:
                    raise RepoCiteError("Missing 'key' query parameter")
                info, path = resolve_doc_path(self.workspace, doc_key)
                markdown = path.read_text(encoding="utf-8")
                feedback = load_feedback(self.workspace)
                doc_state = (feedback.get("documents") or {}).get(doc_key) or {}
                anns = [a for a in feedback.get("annotations", []) if a.get("doc_key") == doc_key]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "doc": info,
                        "markdown": markdown,
                        "lines": markdown.splitlines(),
                        "decision": doc_state.get("decision", "pending"),
                        "summary": doc_state.get("summary", ""),
                        "annotations": anns,
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {parsed.path}"})
        except RepoCiteError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        try:
            body = self._read_json_body()
            if parsed.path == "/api/annotations":
                item, _ = add_annotation(
                    self.workspace,
                    doc_key=str(body.get("doc_key", "")),
                    quote=str(body.get("quote", "")),
                    comment=str(body.get("comment", "")),
                    tag=str(body.get("tag", "fix")),
                    section=body.get("section"),
                    line_start=body.get("line_start"),
                    line_end=body.get("line_end"),
                )
                self._send_json(
                    HTTPStatus.CREATED,
                    {"annotation": item, "state": get_review_state(self.workspace)},
                )
                return
            if parsed.path == "/api/decision":
                set_decision(
                    self.workspace,
                    doc_key=str(body.get("doc_key", "")),
                    decision=str(body.get("decision", "pending")),
                    summary=str(body.get("summary", "")),
                )
                self._send_json(HTTPStatus.OK, {"state": get_review_state(self.workspace)})
                return
            if parsed.path == "/api/refresh-competitors":
                threshold = int(body.get("low_star_threshold", 50))
                analyze_gaps(
                    self.workspace,
                    fetch_competitors=True,
                    low_star_threshold=threshold,
                )
                self._send_json(HTTPStatus.OK, {"state": get_review_state(self.workspace)})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {parsed.path}"})
        except (RepoCiteError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        try:
            prefix = "/api/annotations/"
            if parsed.path.startswith(prefix):
                ann_id = parsed.path[len(prefix) :].strip("/")
                if not ann_id:
                    raise RepoCiteError("Missing annotation id")
                delete_annotation(self.workspace, ann_id)
                self._send_json(HTTPStatus.OK, {"state": get_review_state(self.workspace)})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {parsed.path}"})
        except RepoCiteError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_server(
    workspace: Workspace, host: str = DEFAULT_HOST, port: int | None = None
) -> ReviewHTTPServer:
    resolved_port = resolve_port(port)
    ui_html = files("repocite").joinpath("review/ui.html").read_bytes()
    handler = partial(ReviewHandler, workspace=workspace, ui_html=ui_html)
    try:
        return ReviewHTTPServer((host, resolved_port), handler)
    except OSError as exc:
        raise RepoCiteError(f"Cannot bind review server on {host}:{resolved_port}: {exc}") from exc


def serve_with_ttl(
    server: ReviewHTTPServer, ttl_seconds: float | None = DEFAULT_TTL_SECONDS
) -> bool:
    """Serve until interrupted or ttl_seconds elapses (<= 0 disables auto-shutdown)."""
    ttl = float(ttl_seconds) if ttl_seconds is not None else 0.0
    if ttl < 0:
        raise RepoCiteError(f"TTL must be >= 0 seconds, got {ttl_seconds}")
    expired_event = threading.Event()
    timer: threading.Timer | None = None
    server.ttl_seconds = ttl if ttl > 0 else None
    server.expires_at = (
        (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat(timespec="seconds")
        if ttl > 0
        else None
    )
    if ttl > 0:

        def _expire() -> None:
            expired_event.set()
            server.shutdown()

        timer = threading.Timer(ttl, _expire)
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if timer is not None:
            timer.cancel()
        server.server_close()
    return expired_event.is_set()
