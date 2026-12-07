"""Zero-dependency stdlib DingTalk Stream mode WebSocket client for bot messages."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import ssl
import struct
import threading
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit

logger = logging.getLogger("xlumi_notify.bot_stream")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BOT_CALLBACK_TOPIC = "/v1.0/im/bot/messages/get"


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed while reading")
        buf.extend(chunk)
    return bytes(buf)


class _MinimalWebSocket:
    """Minimal RFC 6455 client WebSocket over Python stdlib socket + ssl."""

    def __init__(self, url: str, timeout: float = 65.0) -> None:
        parsed = urlsplit(url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"Unsupported WebSocket scheme: {parsed.scheme!r}")
        use_tls = parsed.scheme == "wss"
        host = parsed.hostname or ""
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=15.0)
        if use_tls:
            ctx = ssl.create_default_context()
            self._sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self._sock = raw_sock
        self._sock.settimeout(timeout)
        self._send_lock = threading.Lock()

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = host if (port == (443 if use_tls else 80)) else f"{host}:{port}"
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"\r\n"
        ).encode("ascii")
        self._sock.sendall(handshake)

        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = self._sock.recv(1024)
            if not chunk:
                raise ConnectionError("WebSocket closed during handshake")
            header_buf.extend(chunk)
            if len(header_buf) > 16384:
                raise ConnectionError("WebSocket handshake header too large")

        header_end = header_buf.index(b"\r\n\r\n")
        header_text = header_buf[:header_end].decode("iso-8859-1", errors="replace")
        self._leftover = bytes(header_buf[header_end + 4 :])
        lines = header_text.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError(f"WebSocket handshake rejected: {lines[0] if lines else 'empty'}")

        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        accept_ok = False
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept" and v.strip() == expected_accept:
                    accept_ok = True
                    break
        if not accept_ok:
            raise ConnectionError("WebSocket Sec-WebSocket-Accept mismatch")

    def _read_bytes(self, n: int) -> bytes:
        if self._leftover:
            if len(self._leftover) >= n:
                out = self._leftover[:n]
                self._leftover = self._leftover[n:]
                return out
            prefix = self._leftover
            self._leftover = b""
            return prefix + _recv_exact(self._sock, n - len(prefix))
        return _recv_exact(self._sock, n)

    def send_frame(self, opcode: int, payload: bytes) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode("utf-8"))

    def send_pong(self, payload: bytes) -> None:
        self.send_frame(0xA, payload)

    def send_ping(self, payload: bytes = b"") -> None:
        self.send_frame(0x9, payload)

    def recv_text(self) -> str | None:
        """Read next complete text message, automatically handling ping/pong/close."""
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_bytes(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_bytes(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_bytes(8))[0]
            mask_key = self._read_bytes(4) if masked else b""
            data = self._read_bytes(length) if length > 0 else b""
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))

            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping
                self.send_pong(data)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self.send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


def open_stream_connection(
    *,
    api_base: str,
    client_id: str,
    client_secret: str,
    timeout_seconds: float = 10.0,
) -> tuple[str, str]:
    """Call DingTalk /v1.0/gateway/connections/open and return (endpoint, ticket)."""
    body = {
        "clientId": client_id,
        "clientSecret": client_secret,
        "subscriptions": [
            {"type": "CALLBACK", "topic": BOT_CALLBACK_TOPIC},
        ],
        "ua": "xlumi-notify/1.0",
    }
    req = urllib.request.Request(
        f"{api_base.rstrip('/')}/v1.0/gateway/connections/open",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        parsed = json.loads(resp.read().decode("utf-8"))
    endpoint = str(parsed.get("endpoint") or "").strip()
    ticket = str(parsed.get("ticket") or "").strip()
    if not endpoint or not ticket:
        raise RuntimeError(f"Invalid DingTalk stream open response: {parsed!r}")
    return (endpoint, ticket)


class DingTalkStreamRunner:
    """Background daemon that maintains a DingTalk Stream WebSocket connection."""

    def __init__(
        self,
        *,
        api_base: str,
        client_id: str,
        client_secret: str,
        on_bot_message: Callable[[dict[str, Any]], None],
    ) -> None:
        self._api_base = api_base
        self._client_id = client_id
        self._client_secret = client_secret
        self._on_bot_message = on_bot_message
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: _MinimalWebSocket | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_forever,
            name="xlumi-dingtalk-stream",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        ws = self._ws
        if ws is not None:
            ws.close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _run_forever(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            ws: _MinimalWebSocket | None = None
            try:
                endpoint, ticket = open_stream_connection(
                    api_base=self._api_base,
                    client_id=self._client_id,
                    client_secret=self._client_secret,
                )
                sep = "&" if "?" in endpoint else "?"
                ws = _MinimalWebSocket(f"{endpoint}{sep}ticket={ticket}", timeout=65.0)
                self._ws = ws
                backoff = 2.0
                logger.info("Connected to DingTalk Stream gateway")
                self._read_loop(ws)
            except Exception as exc:
                if not self._stop_event.is_set():
                    logger.warning("DingTalk Stream disconnected (%s); reconnecting in %.1fs", exc, backoff)
            finally:
                self._ws = None
                if ws is not None:
                    ws.close()
            self._stop_event.wait(backoff)
            backoff = min(backoff * 2.0, 30.0)

    def _read_loop(self, ws: _MinimalWebSocket) -> None:
        while not self._stop_event.is_set():
            try:
                raw = ws.recv_text()
            except socket.timeout:
                ws.send_ping(b"hb")
                continue
            if raw is None:
                return
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict):
                continue

            frame_type = str(frame.get("type") or "").upper()
            headers = frame.get("headers") or {}
            topic = str(headers.get("topic") or "")
            msg_id = str(headers.get("messageId") or "")
            raw_data = frame.get("data")

            if frame_type == "SYSTEM":
                if topic == "ping":
                    ack = {
                        "code": 200,
                        "headers": {"contentType": "application/json", "messageId": msg_id},
                        "message": "OK",
                        "data": raw_data if isinstance(raw_data, str) else json.dumps(raw_data or {}),
                    }
                    ws.send_text(json.dumps(ack))
                elif topic == "disconnect":
                    logger.info("DingTalk Stream requested graceful disconnect")
                    return
                continue

            if frame_type == "CALLBACK":
                ack = {
                    "code": 200,
                    "headers": {"contentType": "application/json", "messageId": msg_id},
                    "message": "OK",
                    "data": json.dumps({"status": "SUCCESS"}),
                }
                ws.send_text(json.dumps(ack))
                if topic == BOT_CALLBACK_TOPIC:
                    payload = raw_data
                    if isinstance(raw_data, str):
                        try:
                            payload = json.loads(raw_data)
                        except json.JSONDecodeError:
                            continue
                    if isinstance(payload, dict):
                        try:
                            self._on_bot_message(payload)
                        except Exception:
                            logger.exception("Error dispatching DingTalk Stream bot message")
