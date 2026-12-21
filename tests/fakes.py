"""A fake Discord (REST + Gateway) for tests. Standard library only."""

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
from datetime import datetime, timezone
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from roche import wsclient  # noqa: E402

BOT_ID = "900000000000000001"
OWNER_ID = "900000000000000002"
OTHER_ID = "900000000000000003"
GUILD_ID = "900000000000000010"
GENERAL = "900000000000000020"
TRIGGER_CH = "900000000000000021"
DM_CH = "900000000000000030"
BOT_ROLE = "900000000000000040"
# A made-up token, assembled at run time so secret scanners do not
# mistake the source for a real one.
TOKEN = ".".join(["MTIzNDU2Nzg5MDEy" + "MzQ1Njc4OQ", "GaB" + "cDe",
                  "abcdefghijklmnopqrstuvwxyz" + "0123456789AB"])

_next_id = [910000000000000000]


def new_id() -> str:
    _next_id[0] += 1000
    return str(_next_id[0])


def message(channel_id, author_id, content, *, bot=False, mentions=(), ref=None,
            guild_id=GUILD_ID, mid=None):
    m = {
        "id": mid or new_id(), "channel_id": channel_id, "type": 19 if ref else 0,
        "author": {"id": author_id, "username": f"user{author_id[-2:]}", "bot": bot},
        "content": content,
        "mentions": [{"id": u, "username": f"user{u[-2:]}"} for u in mentions],
        "attachments": [],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if ref:
        m["referenced_message"] = ref
    if guild_id:
        m["guild_id"] = guild_id
    return m


def shown(body: dict) -> str:
    """What a person sees of a message or interaction body: text and embeds."""
    from roche import embeds

    body = body.get("data", body)
    parts = [body.get("content") or ""]
    parts += [embeds.to_text(e) for e in body.get("embeds") or []]
    return "\n".join(p for p in parts if p)


class FakeDiscord:
    """REST routes over in-memory channels."""

    def __init__(self):
        self.requests: list[dict] = []
        self.messages: dict[str, list[dict]] = {GENERAL: [], TRIGGER_CH: [], DM_CH: []}
        self.app_flags = 1 << 19
        self.token = TOKEN
        self.gateway_url = ""
        self.lock = threading.Lock()
        # Permissions of @everyone and the bot's role, and channel overwrites.
        self.everyone_perms = (1 << 10) | (1 << 11) | (1 << 16)
        self.bot_role_perms = (1 << 15) | (1 << 6)  # Attach Files, Add Reactions
        self.overwrites: dict[str, list] = {}
        self.forbid_status = None  # e.g. 403 to refuse uploads
        self.no_embeds = False  # the bot may not embed links in this server
        self.emojis = [{"id": "900000000000000090", "name": "roche_smile"},
                       {"id": "900000000000000091", "name": "dance", "animated": True}]
        self.commands: dict[str, list] = {}
        self.interaction_messages: dict[str, dict] = {}  # token -> the response
        self.threads: dict[str, dict] = {}

    # helpers
    def add(self, m: dict) -> dict:
        with self.lock:
            self.messages.setdefault(m["channel_id"], []).append(m)
        return m

    def posted(self):
        return [r for r in self.requests if r["method"] == "POST"
                and r["path"].endswith("/messages")]

    def route(self, method, path, query, body, auth):
        if auth != f"Bot {self.token}":
            return 401, {"message": "401: Unauthorized", "code": 0}
        if path == "/users/@me":
            return 200, {"id": BOT_ID, "username": "roche", "bot": True}
        if path == "/applications/@me" and method == "GET":
            return 200, {"id": BOT_ID, "flags": self.app_flags,
                         "owner": {"id": OWNER_ID, "username": "owner"}}
        if path == "/applications/@me" and method == "PATCH":
            self.app_flags = body["flags"]
            return 200, {"id": BOT_ID, "flags": self.app_flags}
        if path == "/gateway/bot":
            return 200, {"url": self.gateway_url, "shards": 1}
        if path == "/users/@me/guilds":
            return 200, [{"id": GUILD_ID, "name": "Home"}]
        if path == f"/guilds/{GUILD_ID}/channels":
            out = []
            for cid, name in ((GENERAL, "general"), (TRIGGER_CH, "roche")):
                msgs = self.messages.get(cid) or []
                out.append({"id": cid, "name": name, "type": 0,
                            "last_message_id": msgs[-1]["id"] if msgs else None})
            return 200, out
        if path == f"/guilds/{GUILD_ID}":
            return 200, {"id": GUILD_ID, "name": "Home", "owner_id": OWNER_ID, "roles": [
                {"id": GUILD_ID, "permissions": str(self.everyone_perms)},
                {"id": BOT_ROLE, "permissions": str(self.bot_role_perms)}]}
        if path == f"/guilds/{GUILD_ID}/members/{BOT_ID}":
            return 200, {"user": {"id": BOT_ID}, "roles": [BOT_ROLE]}
        if path == f"/guilds/{GUILD_ID}/threads/active":
            return 200, {"threads": []}
        if path == "/users/@me/channels" and method == "POST":
            return 200, {"id": DM_CH, "type": 1,
                         "recipients": [{"id": body["recipient_id"], "username": "owner"}]}
        m = re.fullmatch(r"/channels/(\d+)/messages", path)
        if m and method == "GET":
            msgs = sorted(self.messages.get(m[1], []), key=lambda x: int(x["id"]))
            if "after" in query:
                msgs = [x for x in msgs if int(x["id"]) > int(query["after"])]
                msgs = msgs[:int(query.get("limit", 50))]
            elif "before" in query:
                msgs = [x for x in msgs if int(x["id"]) < int(query["before"])]
                msgs = msgs[-int(query.get("limit", 50)):]
            else:
                msgs = msgs[-int(query.get("limit", 50)):]
            return 200, list(reversed(msgs))
        if m and method == "POST":
            if m[1] not in self.messages:
                return 404, {"message": "Unknown Channel", "code": 10003}
            if self.forbid_status or (self.no_embeds and body.get("embeds")):
                return self.forbid_status or 403, {"message": "Missing Permissions",
                                                   "code": 50013}
            sent = message(m[1], BOT_ID, body["content"], bot=True)
            if body.get("components"):
                sent["components"] = body["components"]
            self.add(sent)
            return 200, sent
        th = re.fullmatch(r"/channels/(\d+)/messages/(\d+)/threads", path)
        if th and method == "POST":
            if self.forbid_status:
                return self.forbid_status, {"message": "Missing Permissions", "code": 50013}
            tid = new_id()
            self.messages[tid] = []
            self.threads[tid] = {"id": tid, "type": 11, "name": body["name"],
                                 "parent_id": th[1], "from": th[2]}
            return 201, self.threads[tid]
        one = re.fullmatch(r"/channels/(\d+)/messages/(\d+)", path)
        if one:
            msgs = self.messages.get(one[1], [])
            found = next((x for x in msgs if x["id"] == one[2]), None)
            if not found:
                return 404, {"message": "Unknown Message", "code": 10008}
            if method == "GET":
                return 200, found
            if method == "PATCH":
                found["content"] = body["content"]
                return 200, found
            if method == "DELETE":
                msgs.remove(found)
                return 204, None
        if re.fullmatch(r"/interactions/\d+/[^/]+/callback", path) and method == "POST":
            return 204, None
        hook = re.fullmatch(r"/webhooks/(\d+)/([^/]+)(/messages/@original)?", path)
        if hook:
            tok = hook[2]
            if method == "DELETE":
                self.interaction_messages.pop(tok, None)
                return 204, None
            sent = message(TRIGGER_CH, BOT_ID, (body or {}).get("content", ""), bot=True)
            if body and body.get("poll"):
                sent["poll"] = body["poll"]
            if body and body.get("components"):
                sent["components"] = body["components"]
            if hook[3]:
                self.interaction_messages[tok] = sent
            self.add(sent)
            return 200, sent
        cmds = re.fullmatch(r"/applications/(\d+)/guilds/(\d+)/commands", path)
        if cmds and method == "PUT":
            self.commands[cmds[2]] = body
            return 200, body
        if path == f"/guilds/{GUILD_ID}/emojis":
            return 200, self.emojis
        if re.fullmatch(r"/channels/\d+/typing", path):
            return 204, None
        if re.fullmatch(r"/channels/\d+/messages/\d+/reactions/.+/@me", path):
            return 204, None
        if re.fullmatch(r"/channels/\d+", path):
            cid = path.split("/")[-1]
            return 200, {"id": cid, "name": "roche", "type": 0, "guild_id": GUILD_ID,
                         "permission_overwrites": self.overwrites.get(cid, [])}
        return 404, {"message": "Unknown route"}


def parse_multipart(ctype: str, raw: bytes):
    """(payload_json, [{name, filename, content_type, content}])"""
    from email.parser import BytesParser
    from email.policy import HTTP

    msg = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: {ctype}\r\n\r\n".encode() + raw)
    payload, files = None, []
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        content = part.get_payload(decode=True)
        if name == "payload_json":
            payload = json.loads(content)
        else:
            files.append({"name": name, "filename": part.get_filename(),
                          "content_type": part.get_content_type(), "content": content})
    return payload, files


def start_rest(fake: FakeDiscord):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _do(self):
            u = urllib.parse.urlsplit(self.path)
            path = u.path.removeprefix("/api/v10")
            query = dict(urllib.parse.parse_qsl(u.query))
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            ctype = self.headers.get("Content-Type") or ""
            files = []
            if ctype.startswith("multipart/form-data"):
                body, files = parse_multipart(ctype, raw)
            else:
                body = json.loads(raw) if raw else None
            fake.requests.append({"method": self.command, "path": path,
                                  "query": query, "body": body, "files": files})
            status, payload = fake.route(self.command, path, query, body,
                                         self.headers.get("Authorization"))
            raw = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/api/v10"


class FakeGatewayConn:
    """Server side of one websocket connection."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def send(self, obj):
        self.writer.write(wsclient.encode_frame(wsclient.OP_TEXT,
                                                json.dumps(obj).encode(), mask=False))
        await self.writer.drain()

    async def recv(self):
        while True:
            fin, op, payload = await wsclient.read_frame(self.reader, 1 << 24)
            if op == wsclient.OP_CLOSE:
                raise wsclient.ConnectionClosed(
                    struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005)
            if op == wsclient.OP_TEXT:
                return json.loads(payload)

    async def close(self, code):
        self.writer.write(wsclient.encode_frame(wsclient.OP_CLOSE, struct.pack("!H", code),
                                                mask=False))
        await self.writer.drain()
        self.writer.close()


async def start_gateway(handler):
    """A websocket server; ``handler(conn, path)`` runs per connection."""

    async def on_conn(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        path = lines[0].split(" ")[1]
        key = next(l.split(":", 1)[1].strip() for l in lines
                   if l.lower().startswith("sec-websocket-key"))
        accept = base64.b64encode(hashlib.sha1((key + wsclient.GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        await writer.drain()
        try:
            await handler(FakeGatewayConn(reader, writer), path)
        except (wsclient.ConnectionClosed, asyncio.IncompleteReadError, ConnectionError):
            pass

    server = await asyncio.start_server(on_conn, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


class RocheTestCase(unittest.TestCase):
    """A private ROCHE_HOME, a running fake REST API and a saved config."""

    mode = "gateway"
    extra_config: dict = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="roche-test-")
        self.env_backup = {k: os.environ.get(k) for k in
                           ("ROCHE_HOME", "ROCHE_API_BASE", "ROCHE_GATEWAY_URL",
                            "ROCHE_UNIT_DIR", "ROCHE_LAUNCHED_BY")}
        os.environ["ROCHE_HOME"] = self.tmp
        os.environ["ROCHE_UNIT_DIR"] = os.path.join(self.tmp, "units")
        os.environ.pop("ROCHE_LAUNCHED_BY", None)
        # Never let a test reach the real sudo or systemctl.
        from unittest import mock
        self._no_system = mock.patch(
            "roche.autostart._run",
            side_effect=AssertionError("test tried to run sudo/systemctl"))
        self._no_system.start()
        self.addCleanup(self._no_system.stop)
        # Nor GitHub: the hook's hourly update check stays off the network.
        self._no_update = mock.patch("roche.updater.start_background_check")
        self._no_update.start()
        self.addCleanup(self._no_update.stop)
        # Nor any other detached `roche ...` (the daily report).
        self.spawned = mock.patch("roche.daemon.spawn_cli")
        self.spawn_cli = self.spawned.start()
        self.addCleanup(self.spawned.stop)
        self.fake = FakeDiscord()
        self.server, base = start_rest(self.fake)
        os.environ["ROCHE_API_BASE"] = base
        from roche import config
        cfg = {"mode": self.mode, "auth": "token-file", "bot_user_id": BOT_ID,
               "application_id": BOT_ID, "owner_ids": [OWNER_ID],
               "trigger_channel_ids": [TRIGGER_CH]}
        cfg.update(self.extra_config)
        config.save(cfg)
        config.atomic_write(config.token_path(), TOKEN + "\n")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for k, v in self.env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)


async def start_connect_proxy(log: list, *, refuse: bool = False, password: str | None = None):
    """An HTTP proxy that only does CONNECT, recording each request head.
    With ``password``, only Basic credentials with it get through (407)."""

    async def pipe(r, w):
        try:
            while data := await r.read(65536):
                w.write(data)
                await w.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            w.close()

    async def on_conn(reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        log.append(head)
        target = head.split(" ")[1]
        if refuse or not head.startswith("CONNECT "):
            writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        if password is not None:
            import base64

            ok = any(line.lower().startswith("proxy-authorization: basic ")
                     and base64.b64decode(line.split()[-1]).decode().endswith(":" + password)
                     for line in head.split("\r\n"))
            if not ok:
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                await writer.drain()
                writer.close()
                return
        host, port = target.rsplit(":", 1)
        up_r, up_w = await asyncio.open_connection(host, int(port))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))

    server = await asyncio.start_server(on_conn, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
