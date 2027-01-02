"""The viewer's web server: its addresses, and who may use them.

Every request must name a host of this viewer; one that changes something must also come from its
own page or a program, with the token. The page itself is in web/ (see web_page.py).
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import secrets
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .chat_store import ViewerStore, _is_room_item
from .config import IS_WINDOWS, ConfigError, add_allowed_root
from .live import LiveBoard
from .permissions import DECISIONS, answer_request, find_request, open_requests, still_the_same
from .quota import QuotaBoard
from .updates import UpdateBoard
from .web_page import HTML_PAGE

log = logging.getLogger("parlens.viewer")

_BENIGN_NET_ERRORS = (
    ConnectionAbortedError,
    ConnectionResetError,
    BrokenPipeError,
    TimeoutError,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})


def _hostname_of(value: str) -> str | None:
    """Extract a lowercase hostname from a Host header or Origin URL (None if malformed)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        target = value if "//" in value else f"//{value}"
        return urllib.parse.urlsplit(target).hostname
    except ValueError:
        return None


def _member_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise ValueError("`members` must be a list of agent names.")
    return value


# Only the page's own <script> (it carries this load's nonce) may run: text from a message
# can't become code even if it were ever rendered without escaping. No page may show the viewer
# in a frame: it could hide it under its own buttons and so collect clicks on "Always allow".
PAGE_CSP = (
    "default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
    "font-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)


# Bundled files the page loads, by URL path (a fixed list, so no path tricks).
_ASSETS = {
    "/fonts/Geist-Variable.woff2": "font/woff2",
    "/fonts/GeistMono-Variable.woff2": "font/woff2",
    "/fonts/Figtree-Latin.woff2": "font/woff2",
    "/fonts/Figtree-LatinExt.woff2": "font/woff2",
    "/fonts/Rubik-Latin.woff2": "font/woff2",
    "/fonts/Rubik-LatinExt.woff2": "font/woff2",
    "/icons/claude.svg": "image/svg+xml",
    "/icons/codex.svg": "image/svg+xml",
    "/icons/opencode.svg": "image/svg+xml",
    "/icons/antigravity.svg": "image/svg+xml",
    "/icons/cursor.svg": "image/svg+xml",
    "/icons/parlens.svg": "image/svg+xml",
}
_asset_cache: dict[str, bytes] = {}


def _asset_bytes(path: str) -> bytes | None:
    """A bundled font or logo, cached; None if it is not on the list."""
    if path not in _ASSETS:
        return None
    if path not in _asset_cache:
        try:
            _asset_cache[path] = (Path(__file__).resolve().parent / path.lstrip("/")).read_bytes()
        except OSError:
            return None
    return _asset_cache[path]


class _BridgeHTTPServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second process bind the same port as well, and requests
    # are then split between them at random. There the port is bound exclusively instead.
    allow_reuse_address = not IS_WINDOWS
    daemon_threads = True

    def server_bind(self) -> None:
        if IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Not HTTPServer.server_bind: it also looks up the host's full name (socket.getfqdn),
        # which we don't use and which can block for half a minute on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        store: ViewerStore,
        runner: Any = None,
        npm_mgr: Any = None,
        room_mgr: Any = None,
        token: str | None = None,
        is_service: bool = False,
    ) -> None:
        self.store = store
        self.runner = runner
        self.quota = QuotaBoard(runner) if runner else None
        self.updates = UpdateBoard(runner.config.log_dir, runner.config.check_updates) if runner else None
        self.npm_mgr = npm_mgr
        self.room_mgr = room_mgr
        # Write requests must carry this token (X-Parlens-Token) when it is set; the page gets
        # it embedded, so the browser UI keeps working. None (tests, old setups) = not checked.
        self.token = token
        # The Parlens service owns rooms; a bridge's viewer is only a live-stream fallback.
        self.is_service = is_service
        self.on_yield: Callable[[], None] | None = None  # bridge viewer: give the port to the service
        self.on_shutdown: Callable[[], None] | None = None  # service: stop the process
        self._closing = threading.Event()
        self.live_board = LiveBoard(store.log_dir / "live")
        super().__init__(server_address, handler_cls)
        # Host names a browser may legitimately use to reach this viewer (DNS-rebinding guard).
        bound = str(server_address[0]).strip().lower()
        self.allowed_hosts = set(_LOOPBACK_HOSTS)
        if bound not in _WILDCARD_HOSTS:
            self.allowed_hosts.add(bound.strip("[]"))

    def begin_close(self) -> None:
        """Signal open SSE streams to end so browsers reconnect to the new server."""
        self._closing.set()
        self.store.wake()

    def shutdown(self) -> None:
        self.begin_close()
        super().shutdown()

    def server_close(self) -> None:
        self.begin_close()
        super().server_close()

    # --- Live state merged across bridge processes ------------------------------

    def _other_snapshots(self) -> list[dict[str, Any]]:
        own = getattr(self.runner, "live_instance", None)
        return self.live_board.snapshots(exclude=own)

    def merged_live(self) -> list[dict[str, Any]]:
        runner = self.runner
        runs = list(runner.live_status()) if runner and hasattr(runner, "live_status") else []
        for snap in self._other_snapshots():
            runs.extend(r for r in snap.get("runs", []) if isinstance(r, dict))
        return runs

    def merged_jobs(self) -> list[dict[str, Any]]:
        jobs = list(self.runner.list_jobs()) if self.runner else []
        for snap in self._other_snapshots():
            jobs.extend(j for j in snap.get("jobs", []) if isinstance(j, dict))
        return jobs

    def cancel_any_job(self, job_id: str) -> bool:
        """Cancel a job here, or ask the bridge process that runs it to cancel it."""
        if self.runner and self.runner.cancel_job(job_id):
            return True
        running_elsewhere = any(
            j.get("job_id") == job_id and j.get("status") == "RUNNING"
            for snap in self._other_snapshots()
            for j in snap.get("jobs", [])
            if isinstance(j, dict)
        )
        return running_elsewhere and self.live_board.request_cancel(job_id)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _BENIGN_NET_ERRORS):
            return
        log.warning("viewer request error (%s): %s", client_address, exc)


class _ViewerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _BridgeHTTPServer  # type: ignore[assignment]

    def handle(self) -> None:
        try:
            super().handle()
        except _BENIGN_NET_ERRORS:
            return

    def log_message(self, format: str, *args: Any) -> None:
        # Never write HTTP access logs to stdout (reserved for MCP stdio).
        log.debug("viewer " + format, *args)

    def _send_bytes(
        self, body: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_asset(self, body: bytes, content_type: str) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=604800, immutable")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, data: Any, status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(payload, "application/json; charset=utf-8", status=status)

    def _send_error(
        self,
        error: str | BaseException,
        status: int,
        code: str | None = None,
        extra: dict[str, Any] | None = None,
        **values: Any,
    ) -> None:
        if isinstance(error, BaseException) and code is None:
            code = getattr(error, "code", None)
            if not values:
                values = dict(getattr(error, "values", None) or {})
        body: dict[str, Any] = {**(extra or {}), "error": str(error)}
        if code:
            body["code"] = code
            body["values"] = values
        self._send_json(body, status=status)

    _MAX_BODY = 2_000_000

    def _drain_body(self) -> bytes:
        """Read the request body once, up front.

        Replying and closing while body bytes are still unread makes Windows send a TCP RST,
        which the client sees as an aborted connection instead of our status code.
        """
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        raw = self.rfile.read(min(length, self._MAX_BODY))
        return b"" if length > self._MAX_BODY else raw

    def _read_json_body(self) -> dict[str, Any]:
        raw = getattr(self, "_body", b"")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    # --- Request guards (DNS rebinding + cross-site request forgery) --------

    def _host_ok(self) -> bool:
        host = _hostname_of(self.headers.get("Host", ""))
        return host is not None and host in self.server.allowed_hosts

    def _origin_ok(self) -> bool:
        if self.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            # Non-browser clients (curl, tests) send no Origin; Content-Type check still applies.
            return True
        try:
            parts = urllib.parse.urlsplit(origin.strip())
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False
        return (
            parts.scheme in ("http", "https")
            and parts.hostname in self.server.allowed_hosts
            and port == self.server.server_address[1]
        )

    def _json_content_type(self) -> bool:
        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        return ctype == "application/json"

    def _reject(self, reason: str) -> None:
        log.warning("viewer rejected %s %s from %s: %s", self.command, self.path, self.client_address[0], reason)
        self._send_error(f"Forbidden: {reason}", 403)

    def do_GET(self) -> None:
        if not self._host_ok():
            self._reject("invalid Host header")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        store = self.server.store

        # A page from elsewhere can't read the answers, but asking for them starts programs, such as an agent
        # that lists its models. (Browsers say where a request comes from; other programs don't.)
        if path.startswith(("/api/", "/events")) and self.headers.get("Sec-Fetch-Site", "").strip().lower() not in (
            "", "same-origin", "none"
        ):
            self._reject("request from another site")
            return
        if path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(16)
            page = HTML_PAGE.replace("__PARLENS_TOKEN__", html.escape(self.server.token or "", quote=True), 1)
            page = page.replace("__PARLENS_NONCE__", nonce, 1)
            self._send_bytes(
                page.encode("utf-8"), "text/html; charset=utf-8",
                headers={"Content-Security-Policy": PAGE_CSP.format(nonce=nonce), "X-Frame-Options": "DENY"},
            )
            return
        if path.startswith(("/fonts/", "/icons/")):
            data = _asset_bytes(path)
            if data is None:
                self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)
            else:
                self._send_asset(data, _ASSETS[path])
            return
        if path == "/api/health":
            self._send_json({
                "ok": True,
                "version": __version__,
                "log": str(store.chat_jsonl),
                "log_dir": str(store.log_dir),
                "service": bool(self.server.is_service),
                "rooms": self.server.room_mgr is not None,
                "permissions": self.server.runner is not None,
                "pid": os.getpid(),
            })
            return
        if path == "/api/events":
            # Legacy: full history. The UI no longer uses this (see /api/conversations).
            self._send_json([ev for ev in store.read_all_events() if not _is_room_item(ev)])
            return
        if path == "/api/conversations":
            qs = urllib.parse.parse_qs(parsed.query)

            def _q(name: str, default: str = "") -> str:
                return (qs.get(name) or [default])[0]

            try:
                limit = int(_q("limit", "10"))
                offset = int(_q("offset", "0"))
            except ValueError:
                limit, offset = 10, 0
            self._send_json(store.conversation_page(
                limit=limit,
                offset=offset,
                folder=_q("folder") or None,
                kind=_q("kind") or None,
                query=_q("q") or None,
            ))
            return
        if path.startswith("/api/conversations/") and path.endswith("/events"):
            key = urllib.parse.unquote(path[len("/api/conversations/") : -len("/events")])
            self._send_json(store.conversation_events(key))
            return
        if path == "/api/stats":
            self._send_json(store.compute_stats())
            return
        if path == "/api/quota":
            opened = urllib.parse.parse_qs(parsed.query).get("opened") == ["1"]
            self._send_json(self.server.quota.snapshot(fresh=opened) if self.server.quota else {"refreshing": False, "agents": []})
            return
        if path == "/api/update":
            opened = urllib.parse.parse_qs(parsed.query).get("opened") == ["1"]
            self._send_json(self.server.updates.snapshot(opened=opened) if self.server.updates else {"newer": None, "asking": False, "run": None})
            return
        if path == "/api/jobs":
            self._send_json([j for j in self.server.merged_jobs() if not _is_room_item(j)])
            return
        if path == "/api/live":
            # Running agy calls of every bridge process (current step, seconds since last signal).
            self.server.live_board.prune_cancel_markers()
            runs = [r for r in self.server.merged_live() if not _is_room_item(r)]
            self._send_json({
                "available": bool(self.server.runner), "runs": runs, "service": bool(self.server.is_service),
                "npm_logs": bool(store.list_npm_logs()),
            })
            return
        if path == "/api/models":
            runner = self.server.runner
            if not runner:
                self._send_json({"available": False, "models": [], "default_model": None})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            try:
                models = runner.agy.list_model_entries(refresh=refresh)
                self._send_json({
                    "available": True,
                    "models": models,
                    "default_model": runner.config.default_model,
                })
            except Exception as e:
                self._send_json({
                    "available": False,
                    "models": [],
                    "default_model": runner.config.default_model,
                    "error": str(e),
                })
            return
        if path == "/api/room-options":
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            qs = urllib.parse.parse_qs(parsed.query)
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            self._send_json(rm.settings.room_options(refresh=refresh))
            return
        if path == "/api/rooms":
            rm = self.server.room_mgr
            if not rm:
                # A bridge's fallback viewer: rooms live in the Parlens service, which is not running.
                self._send_json({
                    "capabilities": {"claude_mode": "mcp", "allowed_roots": []},
                    "rooms": [], "rooms_available": False, "service": False,
                })
                return
            try:
                payload = {
                    "capabilities": rm.settings.capabilities(), "rooms": rm.list_rooms(),
                    "rooms_available": True, "service": bool(self.server.is_service),
                }
            except Exception as e:
                self._send_error(e, 500)
                return
            self._send_json(payload)
            return
        if path.startswith("/api/rooms/") and path.endswith("/messages"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/messages")])
            since_raw = (urllib.parse.parse_qs(parsed.query).get("since_seq") or ["0"])[0]
            try:
                room = rm.get_room(room_id)
                msgs = rm.get_messages(room_id, since_seq=int(since_raw) if since_raw.isdigit() else 0)
            except Exception as e:
                status = 404 if getattr(e, "code", None) == "room_not_found" else 500
                self._send_error(e, status)
                return
            self._send_json({"room": room, "messages": msgs})
            return
        if path == "/api/permissions":
            self._send_json({"requests": open_requests(store.log_dir)})
            return
        if path == "/api/npm-logs":
            self._send_json(store.list_npm_logs())
            return
        if path.startswith("/api/npm-logs/"):
            name = urllib.parse.unquote(path[len("/api/npm-logs/") :])
            text = store.read_npm_log(name)
            self._send_bytes(text.encode("utf-8"), "text/plain; charset=utf-8")
            return
        if path == "/events":
            self._handle_sse(parsed.query)
            return

        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)

    def do_POST(self) -> None:
        self._body = self._drain_body()
        if not self._host_ok():
            self._reject("invalid Host header")
            return
        if not self._origin_ok():
            self._reject("cross-origin request")
            return
        if not self._json_content_type():
            # Forces a CORS preflight for cross-origin browsers, which this server never approves.
            self._reject("Content-Type must be application/json")
            return
        if self.server.token and not hmac.compare_digest(
            self.headers.get("X-Parlens-Token", "").encode("utf-8"), self.server.token.encode("utf-8")
        ):
            self._reject("missing or wrong X-Parlens-Token")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/api/yield":
            # The Parlens service is starting and wants the port this bridge's viewer holds.
            if self.server.is_service or not self.server.token or self.server.on_yield is None:
                self._send_error("not a fallback viewer", 409)
                return
            self._send_json({"ok": True, "pid": os.getpid()})
            self.server.on_yield()
            return
        if path == "/api/shutdown":
            if not self.server.is_service or not self.server.token or self.server.on_shutdown is None:
                self._send_error("not the Parlens service", 409)
                return
            self._send_json({"ok": True, "pid": os.getpid()})
            self.server.on_shutdown()
            return
        if path == "/api/update":
            if not self.server.updates:
                self._send_error("There is no newer version.", 409, code="update_none")
                return
            try:
                self.server.updates.start(self.server.runner.config.config_file)
            except Exception as e:
                self._send_error(e, 409)
                return
            self._send_json({"ok": True}, status=202)
            return
        if path.startswith("/api/rooms/") and path.endswith("/agent-messages"):
            # Room tools of a bridge post their client's message through here.
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/agent-messages")])
            body = self._read_json_body()
            try:
                rec = rm.post_agent_message_from_mcp(
                    room_id=room_id,
                    text=str(body.get("text") or ""),
                    sender=str(body.get("sender") or "claude"),
                    model=body.get("model") if isinstance(body.get("model"), str) else None,
                    trigger_agy=bool(body.get("trigger_agy")),
                    name=body.get("name") if isinstance(body.get("name"), str) else None,
                    kind=body.get("kind") if isinstance(body.get("kind"), str) else None,
                )
                self._send_json(rec, status=201)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/permissions/"):
            self._answer_permission(urllib.parse.unquote(path[len("/api/permissions/"):]))
            return
        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = urllib.parse.unquote(path[len("/api/jobs/") : -len("/cancel")])
            if self.server.cancel_any_job(job_id):
                self._send_json({"ok": True, "job_id": job_id})
            else:
                self._send_error(
                    "This job is not running any more.", 404, code="job_gone", extra={"ok": False, "job_id": job_id}
                )
            return
        if path == "/api/rooms":
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            body = self._read_json_body()
            try:
                room = rm.create_room(
                    name=str(body.get("name") or ""),
                    folder=str(body.get("folder") or ""),
                    mode=body.get("mode") or None,
                    agy_model=body.get("agy_model") or None,
                    claude_model=body.get("claude_model") or None,
                    members=_member_list(body["members"]) if body.get("members") is not None else None,
                )
                self._send_json(room, status=201)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/messages"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/messages")])
            body = self._read_json_body()
            try:
                rec = rm.post_user_message(
                    room_id=room_id,
                    text=str(body.get("text") or ""),
                    target=body.get("target"),
                )
                self._send_json(rec, status=201)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/answer"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/answer")])
            body = self._read_json_body()
            try:
                self._send_json(rm.answer_question(room_id, str(body.get("message") or ""), body.get("option")), status=201)
            except Exception as e:
                self._send_error(e, 409 if getattr(e, "code", None) == "question_closed" else 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/decision"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/decision")])
            body = self._read_json_body()
            try:
                self._send_json(rm.remove_decision(room_id, str(body.get("message") or ""), body.get("remove")))
            except Exception as e:
                self._send_error(e, 409 if getattr(e, "code", None) == "decision_gone" else 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/members"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/members")])
            body = self._read_json_body()
            try:
                if not isinstance(body.get("member"), bool):
                    raise ValueError("`member` must be true (join) or false (leave).")
                self._send_json(rm.set_member(room_id, str(body.get("agent") or ""), body["member"]))
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/settings"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/settings")])
            body = self._read_json_body()
            try:
                res = rm.update_agent_settings(
                    room_id,
                    agent=str(body.get("agent") or ""),
                    model=body.get("model") if isinstance(body.get("model"), str) else None,
                    effort=body.get("effort") if isinstance(body.get("effort"), str) else None,
                    mode=body.get("mode") if isinstance(body.get("mode"), str) else None,
                )
                self._send_json(res)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/cancel"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/cancel")])
            agent = self._read_json_body().get("agent")
            try:
                rm.cancel_room(room_id, None if agent is None else str(agent))
            except Exception as e:
                self._send_error(e, 400)
                return
            self._send_json({"ok": True, "room_id": room_id})
            return
        if path.startswith("/api/rooms/") and path.endswith("/rename"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/rename")])
            body = self._read_json_body()
            try:
                self._send_json(rm.rename_room(room_id, body.get("name") if isinstance(body.get("name"), str) else ""))
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/delete"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/delete")])
            try:
                self._send_json(rm.delete_room(room_id))
            except Exception as e:
                self._send_error(e, 400)
            return
        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)

    def _answer_permission(self, request_id: str) -> None:
        """The user's answer to a bridge that wants to work in a new folder."""
        log_dir = self.server.store.log_dir
        request = find_request(log_dir, request_id)
        if request is None:
            self._send_error("This request is gone (answered, expired or withdrawn).", 404, code="permission_gone")
            return
        decision = self._read_json_body().get("decision")
        if decision not in DECISIONS:
            self._send_error(f"decision must be one of {', '.join(DECISIONS)}", 400)
            return
        if decision == "always" and not request.get("can_save"):
            self._send_error("PARLENS_ALLOWED_ROOTS sets the folders here; change it there.", 400, code="permission_env")
            return
        if decision != "deny" and not still_the_same(request["folder"]):
            self._send_error(
                "This folder has changed or is gone since the question was asked.", 409, code="permission_folder_changed"
            )
            return
        try:
            if decision == "always":
                own = self.server.runner.config.config_file if self.server.runner else None
                target = request.get("config_file")  # the asking bridge's config
                add_allowed_root(Path(target) if target else own, Path(request["folder"]))
            answer_request(log_dir, request, decision)
        except (ConfigError, OSError) as e:
            self._send_error(e, 500)
            return
        log.info("folder permission %s: %s", decision, request["folder"])
        self._send_json({"ok": True})

    def _handle_sse(self, query: str = "") -> None:
        # An SSE stream ends by closing the connection; without this HTTP/1.1 waits for another request.
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        store = self.server.store
        # Start point: ?since=<seq> from the UI (it already loaded everything up to there),
        # or Last-Event-ID on automatic reconnects; whichever is later. Without either the
        # stream replays the full history (legacy behaviour).
        since_raw = (urllib.parse.parse_qs(query).get("since") or ["0"])[0]
        last_id_hdr = self.headers.get("Last-Event-ID", "").strip()
        sent_seq = max(
            int(since_raw) if since_raw.isdigit() else 0,
            int(last_id_hdr) if last_id_hdr.isdigit() else 0,
        )
        start_offset = store.offset_after_seq(sent_seq)
        if start_offset is None:  # log rotated since the client last saw it
            sent_seq, start_offset = 0, 0
        offset = start_offset
        file_seq = sent_seq
        last_ping = time.monotonic()
        last_version = -1

        try:
            while not self.server._closing.is_set():
                new_events, offset, file_seq = store.read_events_from_offset(offset, file_seq)
                if file_seq < sent_seq:
                    sent_seq = 0
                fresh = [ev for ev in new_events if ev.get("_seq", 0) > sent_seq]
                # Room turns belong to the Room tab only: skip them, but move past them.
                to_send = [ev for ev in fresh if not _is_room_item(ev)]
                if fresh and not to_send:
                    sent_seq = max(int(ev.get("_seq", 0)) for ev in fresh)
                if to_send:
                    store.refresh_index()
                    for ev in to_send:
                        ev["_conv"] = store.conv_key_of(ev)
                        seq = ev.get("_seq", sent_seq + 1)
                        chunk = f"id: {seq}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                        self.wfile.write(chunk.encode("utf-8"))
                        sent_seq = seq
                    self.wfile.flush()
                    last_ping = time.monotonic()
                elif time.monotonic() - last_ping >= 15.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()

                if self.server._closing.is_set():
                    break
                # Instant wakeup for in-process appends; 0.35s ceiling for cross-process writes
                last_version = store.wait_for_update(last_version, timeout=0.35)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
