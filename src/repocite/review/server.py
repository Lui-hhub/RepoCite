"""Local HTTP server for human Markdown review, annotation, and feedback export."""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from repocite.core.common import RepoCiteError, now, read_json, write_json
from repocite.core.gaps import analyze_gaps
from repocite.core.workspace import Workspace
from repocite.review.store import (
    add_annotation,
    delete_annotation,
    ensure_review_docs,
    get_review_state,
    load_feedback,
    resolve_doc_path,
    set_decision,
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_TTL_SECONDS = 3 * 3600
MAX_BODY_BYTES = 1_048_576


def _connect_host(host: str) -> str:
    return "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host


def review_state_dir() -> Path:
    base = Path(os.environ.get("REPOCITE_CONFIG_HOME", Path.home() / ".repocite"))
    directory = base / "review_servers"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def state_file_for_port(port: int) -> Path:
    return review_state_dir() / f"port_{port}.json"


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

    def __init__(self, server_address, RequestHandlerClass, *, workspace: Workspace) -> None:
        self.workspace = workspace
        self.token = secrets.token_hex(16)
        self.ttl_seconds: float | None = None
        self.expires_at: str | None = None
        super().__init__(server_address, RequestHandlerClass)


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
            if parsed.path == "/api/shutdown":
                token = str(body.get("token", ""))
                expected = getattr(self.server, "token", "")
                if not expected or not secrets.compare_digest(token, expected):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid shutdown token"})
                    return
                self._send_json(HTTPStatus.OK, {"status": "shutting_down"})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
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


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_looks_like_repocite(pid: int) -> bool:
    proc_cmd = Path(f"/proc/{pid}/cmdline")
    if not proc_cmd.is_file():
        return True
    try:
        cmdline = proc_cmd.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
    except OSError:
        return False
    return "repocite" in cmdline


def stop_existing_server(host: str, port: int, *, timeout: float = 3.0) -> bool:
    """Stop a previously registered RepoCite review server on the given port."""
    if port <= 0:
        return False
    state_path = state_file_for_port(port)
    if not state_path.is_file():
        return False
    try:
        record = read_json(state_path)
    except RepoCiteError:
        state_path.unlink(missing_ok=True)
        return False

    pid = int(record.get("pid") or 0)
    token = str(record.get("token") or "")
    target_host = _connect_host(str(record.get("host") or host))
    url = f"http://{target_host}:{port}/"
    stopped = False

    if token:
        try:
            resp = httpx.post(f"{url}api/shutdown", json={"token": token}, timeout=1.5)
            if resp.status_code == 200:
                stopped = True
        except httpx.HTTPError:
            pass

    deadline = time.monotonic() + timeout
    while pid and _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)

    if pid and pid != os.getpid() and _pid_alive(pid) and _pid_looks_like_repocite(pid):
        with suppress(OSError):
            os.kill(pid, signal.SIGTERM)
            stopped = True
        sig_deadline = time.monotonic() + 1.5
        while _pid_alive(pid) and time.monotonic() < sig_deadline:
            time.sleep(0.05)

    if not pid or not _pid_alive(pid):
        state_path.unlink(missing_ok=True)
    return stopped


def create_server(
    workspace: Workspace, host: str = DEFAULT_HOST, port: int | None = None
) -> ReviewHTTPServer:
    resolved_port = resolve_port(port)
    ui_html = files("repocite").joinpath("review/ui.html").read_bytes()
    handler = partial(ReviewHandler, workspace=workspace, ui_html=ui_html)
    try:
        return ReviewHTTPServer((host, resolved_port), handler, workspace=workspace)
    except OSError as exc:
        raise RepoCiteError(f"Cannot bind review server on {host}:{resolved_port}: {exc}") from exc


def serve_with_ttl(
    server: ReviewHTTPServer,
    ttl_seconds: float | None = DEFAULT_TTL_SECONDS,
    *,
    ready_file: Path | None = None,
) -> bool:
    """Serve until interrupted, shut down via token, or ttl_seconds elapses."""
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
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{_connect_host(str(actual_host))}:{actual_port}/"
    state_path = state_file_for_port(int(actual_port))
    state_record = {
        "pid": os.getpid(),
        "host": str(actual_host),
        "port": int(actual_port),
        "url": url,
        "run_id": server.workspace.run_id,
        "workspace": str(server.workspace.root),
        "token": server.token,
        "started_at": now(),
        "ttl_seconds": server.ttl_seconds,
        "expires_at": server.expires_at,
    }
    write_json(state_path, state_record)
    with suppress(OSError):
        state_path.chmod(0o600)
    if ready_file is not None:
        write_json(ready_file, state_record)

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
        if state_path.is_file():
            with suppress(RepoCiteError, OSError):
                if read_json(state_path).get("token") == server.token:
                    state_path.unlink(missing_ok=True)
    return expired_event.is_set()


def launch_background_review(
    workspace: Workspace,
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    ttl_seconds: int | None = None,
    replace_existing: bool = True,
    startup_timeout: float = 8.0,
) -> dict:
    """Start the review server in a detached background process and wait until ready."""
    ensure_review_docs(workspace)
    resolved_port = resolve_port(port)
    resolved_ttl = resolve_ttl(ttl_seconds)
    replaced = (
        stop_existing_server(host, resolved_port)
        if (replace_existing and resolved_port > 0)
        else False
    )
    log_path = workspace.artifact("review_server.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="repocite-review-") as tmp_dir:
        ready_path = Path(tmp_dir) / "ready.json"
        env = {**os.environ, "REPOCITE_REVIEW_READY_FILE": str(ready_path)}
        cmd = [
            sys.executable,
            "-m",
            "repocite.cli",
            "--workspace",
            str(workspace.root),
            "review",
            "--run",
            workspace.run_id,
            "--host",
            host,
            "--port",
            str(resolved_port),
            "--ttl",
            str(resolved_ttl),
            "--foreground",
            "--no-replace",
        ]
        with log_path.open("w", encoding="utf-8") as log_handle:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                start_new_session=True,
            )

        deadline = time.monotonic() + startup_timeout
        info = None
        while time.monotonic() < deadline:
            if ready_path.is_file():
                with suppress(RepoCiteError, OSError):
                    candidate = read_json(ready_path)
                    if candidate.get("url"):
                        info = candidate
                        break
            if proc.poll() is not None:
                break
            time.sleep(0.05)

        if info is None:
            if proc.poll() is None:
                with suppress(OSError):
                    proc.terminate()
            tail = (
                log_path.read_text(encoding="utf-8", errors="replace")[-1000:]
                if log_path.is_file()
                else ""
            )
            raise RepoCiteError(f"Review server failed to start: {tail.strip() or 'timeout'}")

        probe_ok = False
        while time.monotonic() < deadline:
            try:
                resp = httpx.get(f"{info['url']}api/state", timeout=1.0)
                if resp.status_code == 200:
                    probe_ok = True
                    break
            except httpx.HTTPError:
                time.sleep(0.05)
        if not probe_ok:
            raise RepoCiteError(f"Review server bound {info['url']} but did not become ready")

    return {
        "url": info["url"],
        "pid": info["pid"],
        "host": info["host"],
        "port": info["port"],
        "ttl_seconds": resolved_ttl,
        "expires_at": info["expires_at"],
        "replaced_previous": replaced,
        "log_path": str(log_path),
        "feedback_md": str(workspace.artifact("review_feedback.md")),
        "feedback_json": str(workspace.artifact("review_feedback.json")),
    }
