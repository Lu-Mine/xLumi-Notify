"""Lightweight ThreadingHTTPServer exposing GitHub webhook, unified event API, and health endpoints."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import signal
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .events import AuthError, ForbiddenError, ValidationError, authenticate_admin
from .monitor import MonitorNotFoundError, UnsupportedMonitorEventError
from .projects import ProjectNotFoundError
from .worker import NotifyEngine


logger = logging.getLogger("xlumi_notify.server")

MAX_GITHUB_BODY_BYTES = 512 * 1024
MAX_EVENT_BODY_BYTES = 64 * 1024


class NotifyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], engine: NotifyEngine) -> None:
        self.engine = engine
        super().__init__(server_address, NotifyRequestHandler)


class NotifyRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: NotifyHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _headers_lower(self) -> dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status_code: int, body_html: str) -> None:
        raw = body_html.encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "private, max-age=30" if status_code == 200 else "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self, max_bytes: int) -> bytes | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"error": "content_length_required"})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
            return None
        if length < 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_content_length"})
            return None
        if length > max_bytes:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"error": "payload_too_large", "max_bytes": max_bytes},
            )
            return None
        return self.rfile.read(length)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        if route == "/healthz":
            self._send_json(HTTPStatus.OK, self.server.engine.get_health_payload())
            return

        if route == "/bot/callback":
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if route == "/api/v1/status":
            try:
                authenticate_admin(self._headers_lower(), self.server.engine.config)
            except AuthError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized", "detail": str(exc)})
                return
            qs = parse_qs(parsed.query)
            try:
                limit = max(1, min(100, int(qs.get("limit", ["20"])[0])))
            except ValueError:
                limit = 20
            self._send_json(HTTPStatus.OK, self.server.engine.get_status_payload(limit=limit))
            return

        if route == "/api/v1/projects":
            qs = parse_qs(parsed.query)
            category = qs.get("category", [""])[0].strip() or None
            status_filter = qs.get("status", [""])[0].strip() or None
            try:
                status_code, resp = self.server.engine.handle_project_list(
                    headers=self._headers_lower(),
                    category=category,
                    status=status_filter,
                )
            except AuthError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized", "detail": str(exc)})
                return
            except ForbiddenError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "detail": str(exc)})
                return
            self._send_json(status_code, resp)
            return

        if route.startswith("/r/") and len(route) > 3:
            token = route[3:].strip("/")
            if "/" not in token:
                status_code, html_body = self.server.engine.render_mobile_run_page(token)
                self._send_html(status_code, html_body)
                return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        headers = self._headers_lower()

        if route == "/webhooks/github":
            raw_body = self._read_body(MAX_GITHUB_BODY_BYTES)
            if raw_body is None:
                return
            status_code, resp = self.server.engine.handle_github_webhook(
                event_name=headers.get("x-github-event", ""),
                delivery_id=headers.get("x-github-delivery"),
                signature_header=headers.get("x-hub-signature-256"),
                raw_body=raw_body,
            )
            self._send_json(status_code, resp)
            return

        if route == "/card/callback":
            raw_body = self._read_body(MAX_EVENT_BODY_BYTES)
            if raw_body is None:
                return
            status_code, resp = self.server.engine.handle_card_callback(
                headers=headers,
                raw_body=raw_body,
            )
            self._send_json(status_code, resp)
            return

        if route == "/bot/callback":
            raw_body = self._read_body(MAX_EVENT_BODY_BYTES)
            if raw_body is None:
                return
            status_code, resp = self.server.engine.handle_bot_callback(
                headers=headers,
                raw_body=raw_body,
            )
            self._send_json(status_code, resp)
            return

        if route == "/api/v1/events":
            raw_body = self._read_body(MAX_EVENT_BODY_BYTES)
            if raw_body is None:
                return
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
                return
            try:
                status_code, resp = self.server.engine.handle_unified_event(
                    headers=headers,
                    payload=payload,
                )
            except AuthError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized", "detail": str(exc)})
                return
            except ForbiddenError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "detail": str(exc)})
                return
            except (ValidationError, UnsupportedMonitorEventError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "validation_error", "detail": str(exc)})
                return
            except MonitorNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "monitor_not_found", "detail": str(exc)})
                return
            except Exception:
                logger.exception("Unexpected error in /api/v1/events")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error"})
                return

            self._send_json(status_code, resp)
            return

        if route == "/api/v1/projects":
            raw_body = self._read_body(MAX_EVENT_BODY_BYTES)
            if raw_body is None:
                return
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
                return
            try:
                status_code, resp = self.server.engine.handle_project_register(
                    headers=headers,
                    payload=payload,
                )
            except AuthError as exc:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized", "detail": str(exc)})
                return
            except ForbiddenError as exc:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "detail": str(exc)})
                return
            except ValidationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "validation_error", "detail": str(exc)})
                return
            except Exception:
                logger.exception("Unexpected error in POST /api/v1/projects")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error"})
                return
            self._send_json(status_code, resp)
            return

        if route.startswith("/api/v1/projects/") and route.endswith("/touch"):
            raw_id = route[len("/api/v1/projects/") : -len("/touch")]
            if raw_id and "/" not in raw_id:
                project_id = unquote(raw_id)
                raw_body = self._read_body(MAX_EVENT_BODY_BYTES)
                if raw_body is None:
                    return
                if not raw_body.strip():
                    payload = {}
                else:
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
                        return
                try:
                    status_code, resp = self.server.engine.handle_project_touch(
                        headers=headers,
                        project_id=project_id,
                        payload=payload,
                    )
                except AuthError as exc:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized", "detail": str(exc)})
                    return
                except ForbiddenError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "detail": str(exc)})
                    return
                except ValidationError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "validation_error", "detail": str(exc)})
                    return
                except ProjectNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "project_not_found", "detail": str(exc)})
                    return
                except Exception:
                    logger.exception("Unexpected error in POST /api/v1/projects/{id}/touch")
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error"})
                    return
                self._send_json(status_code, resp)
                return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})


def run_server(engine: NotifyEngine, *, host: str, port: int) -> None:
    """Start background worker and blocking HTTP server with clean signal handling."""
    httpd = NotifyHTTPServer((host, port), engine)
    engine.start_worker()
    logger.info(
        "xLumi Notify listening on http://%s:%d (dingtalk_mode=%s, db=%s)",
        host,
        port,
        engine.config.dingtalk.mode,
        engine.config.db_path,
    )

    shutdown_once = threading.Event()

    def _shutdown_handler(signum: int, _frame: Any) -> None:
        if shutdown_once.is_set():
            return
        shutdown_once.set()
        logger.info("Received signal %s, shutting down...", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown_handler)
            except ValueError:
                pass

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        engine.close()
        logger.info("xLumi Notify stopped cleanly.")
