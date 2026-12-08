"""A minimal asyncio WebSocket client (RFC 6455), standard library only.

Enough for the Discord Gateway with ``encoding=json`` and no transport
compression: text frames (possibly fragmented), ping/pong and close.
Keeping it in-house means the daemon runs on a stock Python 3 with no pip.
"""

import asyncio
import base64
import hashlib
import os
import ssl
import struct
import urllib.parse
from typing import Self

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 8, 9, 10


class ConnectionClosed(Exception):
    def __init__(self, code: int | None, reason: str = ""):
        self.code = code
        self.reason = reason
        super().__init__(f"websocket closed: {code} {reason}".strip())


class HandshakeError(Exception):
    pass


def _mask(data: bytes, key: bytes) -> bytes:
    if not data:
        return data
    n = len(data)
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes, *, mask: bool = True, fin: bool = True) -> bytes:
    head = bytearray([(0x80 if fin else 0) | opcode])
    n = len(payload)
    mbit = 0x80 if mask else 0
    if n < 126:
        head.append(mbit | n)
    elif n < 1 << 16:
        head.append(mbit | 126)
        head += struct.pack("!H", n)
    else:
        head.append(mbit | 127)
        head += struct.pack("!Q", n)
    if mask:
        key = os.urandom(4)
        return bytes(head) + key + _mask(payload, key)
    return bytes(head) + payload


async def read_frame(reader: asyncio.StreamReader, max_size: int):
    """(fin, opcode, payload) of the next frame."""
    b0, b1 = await reader.readexactly(2)
    fin, opcode = bool(b0 & 0x80), b0 & 0x0F
    masked, n = bool(b1 & 0x80), b1 & 0x7F
    if n == 126:
        (n,) = struct.unpack("!H", await reader.readexactly(2))
    elif n == 127:
        (n,) = struct.unpack("!Q", await reader.readexactly(8))
    if n > max_size:
        raise ConnectionClosed(1009, "frame too large")
    key = await reader.readexactly(4) if masked else None
    payload = await reader.readexactly(n) if n else b""
    if key:
        payload = _mask(payload, key)
    return fin, opcode, payload


class WebSocket:
    def __init__(self, reader, writer, max_size: int):
        self._reader = reader
        self._writer = writer
        self._max_size = max_size
        self._send_lock = asyncio.Lock()
        self._close_sent = False
        self.closed = False

    @classmethod
    async def connect(cls, url: str, *, max_size: int = 1 << 24,
                      timeout: float = 20.0, proxy: str | None = None) -> Self:
        """``proxy``: an http:// proxy URL to tunnel through (CONNECT)."""
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("ws", "wss"):
            raise HandshakeError(f"not a websocket url: {url}")
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        ctx = ssl.create_default_context() if secure else None
        sni = u.hostname if secure else None
        if proxy:
            from roche.netenv import connect_tunnel
            sock = await asyncio.to_thread(connect_tunnel, proxy, u.hostname, port, timeout)
            opening = asyncio.open_connection(sock=sock, ssl=ctx, server_hostname=sni,
                                              limit=1 << 20)
        else:
            opening = asyncio.open_connection(u.hostname, port, ssl=ctx,
                                              server_hostname=sni, limit=1 << 20)
        async with asyncio.timeout(timeout):
            reader, writer = await opening
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        host = u.hostname if u.port is None else f"{u.hostname}:{u.port}"
        writer.write((
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\nUser-Agent: roche\r\n\r\n").encode())
        await writer.drain()
        try:
            async with asyncio.timeout(timeout):
                head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as e:
            writer.close()
            raise HandshakeError("bad handshake response") from e
        lines = head.decode("latin-1").split("\r\n")
        if not lines[0].startswith("HTTP/1.1 101"):
            writer.close()
            raise HandshakeError(f"handshake refused: {lines[0]}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != want:
            writer.close()
            raise HandshakeError("bad Sec-WebSocket-Accept")
        return cls(reader, writer, max_size)

    async def _send(self, opcode: int, payload: bytes) -> None:
        async with self._send_lock:
            self._writer.write(encode_frame(opcode, payload))
            await self._writer.drain()

    async def send(self, text: str) -> None:
        if self.closed:
            raise ConnectionClosed(None, "already closed")
        await self._send(OP_TEXT, text.encode("utf-8"))

    async def recv(self) -> str:
        parts: list[bytes] = []
        size = 0
        while True:
            try:
                fin, opcode, payload = await read_frame(self._reader, self._max_size)
            except (asyncio.IncompleteReadError, ConnectionError) as e:
                self.closed = True
                raise ConnectionClosed(1006, "connection lost") from e
            if opcode == OP_PING:
                await self._send(OP_PONG, payload)
                continue
            if opcode == OP_PONG:
                continue
            if opcode == OP_CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                reason = payload[2:].decode("utf-8", "replace")
                if not self._close_sent:
                    try:
                        self._close_sent = True
                        await self._send(OP_CLOSE, payload[:2])
                    except (ConnectionError, RuntimeError):
                        pass
                self.closed = True
                self._writer.close()
                raise ConnectionClosed(code, reason)
            if opcode in (OP_TEXT, OP_BINARY, OP_CONT):
                parts.append(payload)
                size += len(payload)
                if size > self._max_size:
                    raise ConnectionClosed(1009, "message too large")
                if fin:
                    return b"".join(parts).decode("utf-8")
                continue
            raise ConnectionClosed(1002, f"unknown opcode {opcode}")

    async def close(self, code: int = 1000) -> None:
        if not self.closed and not self._close_sent:
            self._close_sent = True
            try:
                await self._send(OP_CLOSE, struct.pack("!H", code))
            except (ConnectionError, RuntimeError):
                pass
        self.closed = True
        try:
            self._writer.close()
            async with asyncio.timeout(2):
                await self._writer.wait_closed()
        except (TimeoutError, ConnectionError, ssl.SSLError, OSError):
            pass
