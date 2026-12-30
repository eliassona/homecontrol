"""
Home Assistant WebSocket client: gets state changes PUSHED (milliseconds) instead of polling.

A small asyncio implementation of the parts of RFC 6455 that Home Assistant needs (no extra packages):
handshake, text frames, ping / pong, close. It logs in with the long-lived access token, subscribes to the
"state_changed" events and calls

    await on_state_changed(entity_id, new_state, old_state)

for every change (new_state / old_state are the dicts Home Assistant sends: {"state": ..., "attributes": {...}, ...}).
It reconnects with back-off when the connection drops and calls `await on_connected()` after every (re)connect, so
the owner can re-read the current states (changes during the outage were missed).
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import ssl
import struct
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse

log = logging.getLogger("ha_ws")

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 8 * 1024 * 1024


class WSError(Exception):
    pass


class _Frames:
    def __init__(self, reader, writer):
        self.r, self.w = reader, writer

    @classmethod
    async def connect(cls, host: str, port: int, use_ssl: bool, verify: bool, path: str, timeout: float = 15):
        ctx = None
        if use_ssl:
            ctx = ssl.create_default_context()
            if not verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx), timeout)
        except asyncio.TimeoutError:
            raise WSError(f"timeout connecting to {host}:{port}")
        except OSError as e:
            raise WSError(f"cannot connect to {host}:{port}: {e}")
        key = base64.b64encode(os.urandom(16))
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key.decode()}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        writer.write(req.encode())
        await writer.drain()
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.close()
            raise WSError("no handshake answer from the server")
        lines = head.decode(errors="replace").split("\r\n")
        if " 101 " not in lines[0] + " ":
            writer.close()
            raise WSError("WebSocket upgrade refused: " + lines[0][:80])
        accept = base64.b64encode(hashlib.sha1(key + GUID).digest()).decode()
        if not any(l.lower().startswith("sec-websocket-accept:") and l.split(":", 1)[1].strip() == accept for l in lines):
            writer.close()
            raise WSError("bad Sec-WebSocket-Accept in the handshake")
        return cls(reader, writer)

    async def send(self, opcode: int, payload: bytes = b""):
        mask = os.urandom(4)                       # a client must mask every frame
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)) if payload else b""
        self.w.write(head + mask + body)
        await self.w.drain()

    async def _frame(self):
        b0, b1 = await self.r.readexactly(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", await self.r.readexactly(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", await self.r.readexactly(8))[0]
        if n > MAX_FRAME:
            raise WSError("frame too large")
        mask = await self.r.readexactly(4) if b1 & 0x80 else None
        data = await self.r.readexactly(n) if n else b""
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return bool(b0 & 0x80), b0 & 0x0F, data

    async def recv_text(self, timeout: float) -> Optional[str]:
        """Next complete text message; answers pings, returns None when the server closes."""
        parts = []
        while True:
            fin, op, data = await asyncio.wait_for(self._frame(), timeout)
            if op == 9:                                     # ping
                await self.send(10, data)
            elif op == 10:                                  # pong
                pass
            elif op == 8:                                   # close
                try:
                    await self.send(8, data[:2])
                except Exception:
                    pass
                return None
            elif op in (0, 1, 2):
                parts.append(data)
                if fin:
                    return b"".join(parts).decode("utf-8", errors="replace")

    async def close(self):
        try:
            self.w.close()
            await asyncio.wait_for(self.w.wait_closed(), 3)
        except Exception:
            pass


class HAWebSocket:
    def __init__(self, host: str, token: str,
                 on_state_changed: Callable[[str, Optional[dict], Optional[dict]], Awaitable],
                 on_connected: Optional[Callable[[], Awaitable]] = None, verify_ssl: bool = True,
                 ping_after: float = 60.0):
        u = urlparse(host if "://" in host else "http://" + host)
        self.tls = u.scheme == "https"
        self.host = u.hostname or "localhost"
        self.port = u.port or (443 if self.tls else 80)
        self.base = (u.path or "").rstrip("/")
        self.token = token
        self.cb, self.on_connected = on_state_changed, on_connected
        self.verify = verify_ssl
        self.ping_after = ping_after
        self.connected = False
        self.last_error: Optional[str] = None

    async def run(self):
        delay = 1.0
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = str(e) or type(e).__name__
                log.warning("Home Assistant WebSocket lost: %s — retrying in %.0fs", self.last_error, delay)
            self.connected = False
            await asyncio.sleep(delay)
            delay = 1.0 if self._ok else min(delay * 2, 30.0)

    _ok = False

    async def _session(self):
        self._ok = False
        ws = await _Frames.connect(self.host, self.port, self.tls, self.verify, self.base + "/api/websocket")
        try:
            msg = json.loads(await ws.recv_text(15) or "{}")
            if msg.get("type") != "auth_required":
                raise WSError("unexpected first message: " + str(msg)[:80])
            await ws.send(1, json.dumps({"type": "auth", "access_token": self.token}).encode())
            msg = json.loads(await ws.recv_text(15) or "{}")
            if msg.get("type") != "auth_ok":
                raise WSError("Home Assistant rejected the token: " + str(msg.get("message", msg))[:80])
            await ws.send(1, json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}).encode())
            while True:
                msg = json.loads(await ws.recv_text(15) or "{}")
                if msg.get("id") == 1 and msg.get("type") == "result":
                    if not msg.get("success"):
                        raise WSError("subscribe failed: " + str(msg.get("error"))[:80])
                    break
            self.connected, self._ok, self.last_error = True, True, None
            log.info("Home Assistant WebSocket connected: state changes are pushed")
            if self.on_connected:
                try:
                    await self.on_connected()
                except Exception:
                    log.exception("on_connected failed")
            while True:
                try:
                    text = await ws.recv_text(self.ping_after)
                except asyncio.TimeoutError:               # quiet: check that the other side is still there
                    await ws.send(9, b"hb")
                    text = await ws.recv_text(15)
                if text is None:
                    raise WSError("server closed the connection")
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                ev = msg.get("event") if msg.get("type") == "event" else None
                if ev and ev.get("event_type") == "state_changed":
                    d = ev.get("data") or {}
                    try:
                        await self.cb(d.get("entity_id"), d.get("new_state"), d.get("old_state"))
                    except Exception:
                        log.exception("state change handler failed")
        finally:
            await ws.close()
