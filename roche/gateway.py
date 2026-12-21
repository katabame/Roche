"""The resident Gateway daemon (gateway mode).

Holds one Discord Gateway session: identifies (or resumes), heartbeats,
and turns MESSAGE_CREATE events into queue items through
``triggers.ingest``. It never posts replies itself; the worker answers
through the CLI. After a fresh login it backfills, over REST, the
channels whose last message is newer than the last one it saw, so
messages sent while it was down are not lost.

Close codes after which reconnecting cannot help (4004 token rejected,
4010-4014 shard / version / intents) stop the daemon with a ``fatal``
status that the hook reports instead of restarting in a loop.
"""

import asyncio
import collections
import contextlib
import json
import logging
import os
import random
import signal
import time

from roche import (config, emojis, journal, netenv, presence, reactions, reminders, rest,
                   slash, slash_config, triggers)
from roche.daemon import boot_id, status as daemon_status, vm_uptime
from roche.store import Store
from roche.wsclient import ConnectionClosed, HandshakeError, WebSocket

log = logging.getLogger("roche.gateway")

GUILDS = 1 << 0
GUILD_EXPRESSIONS = 1 << 3          # emoji updates
GUILD_MESSAGES = 1 << 9
GUILD_MESSAGE_TYPING = 1 << 11      # to wait while a person is still typing
DIRECT_MESSAGES = 1 << 12
DIRECT_MESSAGE_TYPING = 1 << 14
MESSAGE_CONTENT = 1 << 15
GUILD_MESSAGE_REACTIONS = 1 << 10   # reactions to Roche's messages (feedback)
DIRECT_MESSAGE_REACTIONS = 1 << 13
INTENTS = (GUILDS | GUILD_EXPRESSIONS | GUILD_MESSAGES | GUILD_MESSAGE_TYPING
           | DIRECT_MESSAGES | DIRECT_MESSAGE_TYPING | MESSAGE_CONTENT
           | GUILD_MESSAGE_REACTIONS | DIRECT_MESSAGE_REACTIONS)
REMINDER_CHECK = 10.0  # seconds between looks for due reminders

FATAL_CLOSE = {
    4004: "Discord rejected the bot token (reset it and run `roche connect` again)",
    4010: "invalid shard",
    4011: "sharding required (the bot is in too many servers for one session)",
    4012: "invalid API version",
    4013: "invalid intents",
    4014: ("disallowed intents: turn on MESSAGE CONTENT INTENT in the Developer "
           "Portal (Bot page) or run `roche connect` again"),
}
FRESH_SESSION_CLOSE = {4007, 4009}  # cannot resume; identify again
TEXT_CHANNEL_TYPES = {0, 5, 10, 11, 12, 15}
DEFAULT_GATEWAY = "wss://gateway.discord.gg"
ALIVE_EVERY = 30.0  # seconds between the daemon's "still alive" marks
RETRY_DELAYS = (5.0, 30.0, 120.0)  # seconds before taking a failed message again
PRESENCE_CHECK = 3.0     # seconds between looks at mood / schedule / config
PRESENCE_MIN_GAP = 15.0  # seconds between two presence updates
_UNSET = object()
BACKFILL_PAGES = 3


class Fatal(Exception):
    pass


class Reconnect(Exception):
    def __init__(self, resume: bool):
        self.resume = resume


def status_path():
    return config.home() / "daemon.json"


def write_status(**fields) -> None:
    """Merge ``fields`` into daemon.json. The daemon (two threads), the
    hook and the CLI all write it: hold a lock across read and write so
    no update is lost."""
    import fcntl

    config.ensure_home()
    with open(config.home() / "daemon.json.lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            cur = json.loads(status_path().read_text())
        except (FileNotFoundError, ValueError):
            cur = {}
        cur.update(fields, updated=time.time())
        config.atomic_write(status_path(), json.dumps(cur, ensure_ascii=False))


class Gateway:
    def __init__(self, cfg, client: rest.Client, store: Store, token: str,
                 gateway_url: str | None = None):
        self.cfg = cfg
        self.client = client
        self.store = store
        self.token = token
        self.gateway_url = gateway_url or os.environ.get("ROCHE_GATEWAY_URL")
        self.bot_id = cfg["bot_user_id"]
        self.session_id = None
        self.resume_url = None
        self.seq = None
        self.channels: dict[str, dict] = {}   # id -> {name, guild_id, parent_id}
        self.guild_names: dict[str, str] = {}
        self._acked = True
        self._stop = asyncio.Event()
        # Recent messages per channel (compact rows), for each trigger's
        # history. A channel is "primed" once filled from REST.
        self.recent: dict[str, collections.deque] = {}
        self.primed: set[str] = set()
        self._typing: dict[str, asyncio.Future] = {}
        self.route = _UNSET  # the proxy URL (or None: direct) that last worked
        self.net_source = None  # where the proxy settings that work came from (netenv)
        self.presence_sent: dict | None = None
        self._retries: dict[str, int] = {}
        self._tasks: set[asyncio.Task] = set()  # side tasks, kept from the GC
        try:
            self._config_mtime = config.config_path().stat().st_mtime
        except OSError:
            self._config_mtime = None
        self.app_id = cfg["application_id"] or None

    # -- lifecycle --------------------------------------------------------
    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> int:
        backoff = 1.0
        resume = False
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                await self._session(resume)
                return 0
            except Fatal as e:
                log.error("FATAL: %s", e)
                write_status(state="fatal", fatal=str(e), fatal_at=time.time())
                return 3
            except Reconnect as r:
                resume = r.resume and bool(self.session_id)
            except (ConnectionClosed, HandshakeError, OSError, TimeoutError,
                    rest.DiscordError) as e:
                log.warning("gateway connection lost: %s", e)
                resume = bool(self.session_id)
            except Exception:  # noqa: BLE001 - reconnect rather than die (and lose events)
                log.exception("unexpected error in the gateway session; reconnecting")
                resume = bool(self.session_id)
            if not resume:
                self.session_id = self.resume_url = self.seq = None
            write_status(state="reconnecting")
            if time.monotonic() - started > 60:
                backoff = 1.0
            delay = min(backoff, 60) * (0.5 + random.random())
            backoff = min(backoff * 2, 60)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._stop.wait()
        return 0

    async def _url(self, resume: bool) -> str:
        if resume and self.resume_url:
            base = self.resume_url
        elif self.gateway_url:
            base = self.gateway_url
        else:
            try:
                info = await asyncio.to_thread(self.client.get, "/gateway/bot")
                base = info["url"]
            except rest.DiscordError as e:
                if e.status in (401, 403):
                    raise
                log.warning("could not ask Discord for the gateway URL (%s); using %s",
                            e, DEFAULT_GATEWAY)
                base = DEFAULT_GATEWAY
        return base.rstrip("/") + "/?v=10&encoding=json"

    async def _connect(self, url: str) -> WebSocket:
        """Open the websocket through the environment's proxy or directly,
        trying the route that worked last time first, then the other."""
        import urllib.parse

        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if netenv.FOLLOW:
            # The proxy's credentials may have changed since the last
            # connection: take settings that get through (netenv.choose).
            port = parts.port or (443 if parts.scheme in ("wss", "https") else 80)
            source = await asyncio.to_thread(netenv.choose, host, self.net_source, port)
            if source and source != self.net_source:
                log.info("proxy settings: using those from %s", source)
                self.net_source = source
                await asyncio.to_thread(write_status, proxy_source=source)
        proxy = netenv.proxy_for(host)
        routes = [proxy, None] if proxy else [None]
        if self.route in routes:
            routes.remove(self.route)
            routes.insert(0, self.route)
        last = None
        for route in routes:
            try:
                ws = await WebSocket.connect(url, proxy=route)
            except (OSError, HandshakeError, TimeoutError) as e:
                log.warning("gateway connect (%s) failed: %s", netenv.mask(route), e)
                last = e
                continue
            if route != self.route:
                log.info("gateway connected (%s)", netenv.mask(route))
            self.route = route
            return ws
        raise last

    async def _session(self, resume: bool) -> None:
        ws = await self._connect(await self._url(resume))
        hb_task = pres_task = None
        stop_task = asyncio.create_task(self._stop.wait())
        try:
            async with asyncio.timeout(20):
                hello = json.loads(await ws.recv())
            if hello.get("op") != 10:
                raise Reconnect(resume=False)
            interval = hello["d"]["heartbeat_interval"] / 1000
            self._acked = True
            hb_task = asyncio.create_task(self._heartbeat(ws, interval))
            if resume and self.session_id and self.seq is not None:
                await ws.send(json.dumps({"op": 6, "d": {
                    "token": self.token, "session_id": self.session_id, "seq": self.seq}}))
            else:
                await ws.send(json.dumps({"op": 2, "d": self._identify()}))
            write_status(state="connecting", pid=os.getpid())
            pres_task = asyncio.create_task(self._presence_loop(ws))
            while True:
                recv_task = asyncio.create_task(ws.recv())
                done, _ = await asyncio.wait({recv_task, stop_task, hb_task},
                                             return_when=asyncio.FIRST_COMPLETED)
                if stop_task in done:
                    recv_task.cancel()
                    await ws.close(1000)
                    write_status(state="stopped")
                    return
                if hb_task in done:
                    recv_task.cancel()
                    hb_task.result()  # raises Reconnect
                await self._handle(ws, json.loads(recv_task.result()))
        except ConnectionClosed as e:
            if e.code in FATAL_CLOSE:
                raise Fatal(f"{FATAL_CLOSE[e.code]} (close {e.code})") from None
            if e.code in FRESH_SESSION_CLOSE:
                raise Reconnect(resume=False) from None
            raise Reconnect(resume=True) from None
        finally:
            stop_task.cancel()
            if hb_task:
                hb_task.cancel()
            if pres_task:
                pres_task.cancel()
            if not ws.closed:
                await ws.close(4000)  # not 1000: keep the session resumable

    def _current_presence(self) -> tuple[dict, str]:
        """The presence to show; the config is read again, so `roche presence`
        and `roche config set` apply without a restart."""
        try:
            cfg = config.load()
        except config.ConfigError:
            cfg = self.cfg
        return presence.effective(cfg)

    def _identify(self) -> dict:
        pres, source = self._current_presence()
        self.presence_sent = pres
        write_status(presence={**pres, "source": source})
        return {
            "token": self.token,
            "intents": INTENTS,
            "properties": {"os": "linux", "browser": "roche", "device": "roche"},
            "presence": presence.payload(pres),
        }

    async def _presence_loop(self, ws: WebSocket) -> None:
        """Send a presence update when mood, schedule or config change it.
        At most one update per PRESENCE_MIN_GAP seconds (Discord limits them)."""
        last = 0.0
        while True:
            await asyncio.sleep(PRESENCE_CHECK)
            try:
                pres, source = await asyncio.to_thread(self._current_presence)
            except Exception:  # noqa: BLE001 - keep the loop for the next look
                log.exception("could not work out the presence")
                await asyncio.sleep(60)
                continue
            if pres == self.presence_sent or time.monotonic() - last < PRESENCE_MIN_GAP:
                continue
            await ws.send(json.dumps({"op": 3, "d": presence.payload(pres)}))
            last = time.monotonic()
            self.presence_sent = pres
            write_status(presence={**pres, "source": source})
            log.info("presence: %s (%s)", presence.describe(pres), source)

    async def _heartbeat(self, ws: WebSocket, interval: float) -> None:
        await asyncio.sleep(interval * random.random())
        while True:
            if not self._acked:
                log.warning("heartbeat not acknowledged; reconnecting")
                raise Reconnect(resume=True)
            self._acked = False
            await ws.send(json.dumps({"op": 1, "d": self.seq}))
            await asyncio.sleep(interval)

    # -- events -----------------------------------------------------------
    async def _handle(self, ws: WebSocket, msg: dict) -> None:
        op = msg.get("op")
        if msg.get("s") is not None:
            self.seq = msg["s"]
        match op:
            case 11:  # heartbeat ACK
                self._acked = True
                write_status(state="ready" if self.session_id else "connecting")
            case 1:  # heartbeat request
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
            case 7:  # reconnect
                raise Reconnect(resume=True)
            case 9:  # invalid session
                await asyncio.sleep(1 + 4 * random.random())
                raise Reconnect(resume=bool(msg.get("d")))
            case 0:  # dispatch
                await self._dispatch(msg.get("t"), msg.get("d") or {})

    def _reload_config(self) -> None:
        """Pick up a changed config.json (from `roche config set` or
        /roche-config) without a restart; a broken one is ignored."""
        try:
            mtime = config.config_path().stat().st_mtime
        except OSError:
            return
        if mtime == self._config_mtime:
            return
        self._config_mtime = mtime
        try:
            self.cfg = config.load()
        except config.ConfigError as e:
            log.warning("config.json not reloaded: %s", e)
            return
        log.info("settings reloaded")

    async def _dispatch(self, event: str, d: dict) -> None:
        self._reload_config()
        match event:
            case "READY":
                self.session_id = d["session_id"]
                self.resume_url = d.get("resume_gateway_url")
                user = d.get("user") or {}
                self.bot_id = str(user.get("id", self.bot_id))
                self.app_id = str((d.get("application") or {}).get("id") or self.app_id or "") or None
                log.info("ready as %s (%s), %d servers", user.get("username"), self.bot_id,
                         len(d.get("guilds") or []))
                write_status(state="ready", pid=os.getpid(), since=time.time(),
                             user={"id": self.bot_id, "username": user.get("username")})
                self._spawn(self._backfill_dms())
            case "RESUMED":
                log.info("session resumed")
                write_status(state="ready")
            case "GUILD_CREATE":
                gid = str(d["id"])
                self.guild_names[gid] = d.get("name", gid)
                chans = (d.get("channels") or []) + (d.get("threads") or [])
                for c in chans:
                    self._remember_channel(c, gid)
                if not self.cfg["guild_ids"] or gid in self.cfg["guild_ids"]:
                    self._spawn(self._backfill(gid, chans))
                    # In event order (not spawned), so a later GUILD_EMOJIS_UPDATE
                    # can never be overwritten by this older list.
                    await asyncio.to_thread(emojis.save, self.store, gid, d.get("emojis") or [])
                    if self.cfg["slash_commands"]:
                        self._spawn(self._register_slash(gid))
            case "GUILD_EMOJIS_UPDATE":
                await asyncio.to_thread(emojis.save, self.store, str(d.get("guild_id")),
                                        d.get("emojis") or [])
            case "TYPING_START":
                await asyncio.to_thread(self._note_typing, str(d.get("channel_id")),
                                        str(d.get("user_id")))
            case "INTERACTION_CREATE":
                await self._interaction(d)
            case "CHANNEL_CREATE" | "CHANNEL_UPDATE" | "THREAD_CREATE" | "THREAD_UPDATE":
                if d.get("guild_id"):
                    self._remember_channel(d, str(d["guild_id"]))
            case "GUILD_DELETE":
                self.guild_names.pop(str(d.get("id")), None)
            case "MESSAGE_CREATE":
                await self._message(d)
            case "MESSAGE_REACTION_ADD" | "MESSAGE_REACTION_REMOVE":
                if self.cfg["reaction_feedback"]:
                    from roche import feedback

                    await asyncio.to_thread(feedback.react, d, self.bot_id,
                                            event == "MESSAGE_REACTION_ADD")

    # -- a person still typing: hold their trigger to answer them once ----
    def _note_typing(self, cid: str, uid: str) -> None:
        key = f"{cid}:{uid}"
        snap = self.store.read()
        if not any(it["channel_id"] == cid and (it.get("author") or {}).get("id") == uid
                   for it in snap.queue):
            return  # nothing of theirs waits: nothing to hold
        now = time.time()
        with self.store.transaction() as tx:
            typing = tx.state.setdefault("typing", {})
            for k in [k for k, t in typing.items() if now - t > 60]:
                del typing[k]
            typing[key] = now

    # -- /roche -----------------------------------------------------------
    async def _register_slash(self, gid: str) -> None:
        if not self.app_id:
            return
        want = f"{slash.command_hash()}:{self.app_id}"
        if (self.store.read().state.get("slash") or {}).get(gid) == want:
            return
        try:
            await asyncio.to_thread(slash.register, self.client, self.app_id, gid)
        except rest.DiscordError as e:
            log.info("could not register /roche in %s: %s", gid, e)
            return

        def done():
            with self.store.transaction() as tx:
                tx.state.setdefault("slash", {})[gid] = want
        await asyncio.to_thread(done)
        log.info("registered /roche in %s", gid)

    async def _interaction(self, d: dict) -> None:
        sub, opts, user = slash.parse(d)
        if sub is None:
            return
        gid = str(d.get("guild_id") or "") or None
        try:
            if self.cfg["guild_ids"] and gid not in self.cfg["guild_ids"]:
                await asyncio.to_thread(slash.say_privately, self.client, d,
                                        "このサーバーでは使えません。")
            elif sub == "status":
                text = await asyncio.to_thread(slash.status_embed, self.cfg, self.store.read())
                await asyncio.to_thread(slash.say_privately, self.client, d, text)
            elif sub == "reminders":
                text = slash.reminders_embed(self.store.read().state, str(user.get("id")))
                await asyncio.to_thread(slash.say_privately, self.client, d, text)
            elif sub in ("talk", "button"):
                await asyncio.to_thread(self._take_interaction, d, sub, opts, user, gid)
            elif sub == "config:page":
                await asyncio.to_thread(self._send_page, d, user)
            elif sub == "complete:config":
                choices = slash_config.suggest(self.cfg, user, opts.get("typed"))
                await asyncio.to_thread(slash.suggestions, self.client, d, choices)
            elif sub.startswith("config:"):
                opts = {**opts, "_channel_id": str(d.get("channel_id") or "")}
                text = await asyncio.to_thread(slash_config.handle, self.cfg,
                                               sub.removeprefix("config:"), opts, user)
                await asyncio.to_thread(slash.say_privately, self.client, d, text)
                self._reload_config()
        except rest.DiscordError as e:
            log.info("could not answer /roche %s: %s", sub, e)

    def _send_page(self, d: dict, user: dict) -> None:
        """/roche-config page: the status page, privately, as an HTML file."""
        from roche import embeds, statuspage

        if not self.cfg.is_owner(str(user.get("id") or "")):
            slash.say_privately(self.client, d, embeds.make(
                None, "🔒 状況ページは Roche の持ち主だけが見られます。", color="bad"))
            return
        html = statuspage.build(self.cfg)
        slash.say_privately(self.client, d, "📊 Roche の状況ページです。ブラウザで開いてください。",
                            files=[(statuspage.FILENAME, html.encode(), "text/html")])

    REFUSED_TEXT = {
        "muted": "今はお休み中です（ミュート）。また後で話しかけてね。",
        "capped": "今日はもうたくさんお話ししたので、また明日ね。",
        "flood": "ちょっと速すぎるかも。少し待ってからもう一度どうぞ。",
        "suspicious": "その内容には応えられません。",
    }

    def _take_interaction(self, d: dict, sub: str, opts: dict, user: dict,
                          gid: str | None) -> None:
        """/roche talk or a pressed button: queue it as an item answered
        through the interaction (Discord shows "thinking..." meanwhile)."""
        from roche import guard

        cid = str(d.get("channel_id"))
        name, _, is_dm = self._where(cid, gid, user)
        now = time.time()
        if sub == "button":
            content = f"[pressed the button] {opts['label']}"
        else:
            content = str(opts.get("message") or "")
        msg = {"id": d["id"], "channel_id": cid, "author": user, "content": content}
        kind = "slash" if sub == "talk" else "button"
        item = triggers.build_item(msg, self.cfg, kind, channel_name=name,
                                   guild_id=gid, now=now, history=list(self.recent.get(cid) or []))
        if sub == "button":
            item["button"] = opts["label"]
            item["reply_to"] = {"message_id": opts["message_id"],
                                "author": {"id": self.bot_id, "name": "you", "username": "",
                                           "bot": True},
                                "content": opts["message_content"]}
        item["interaction_token"] = d["token"]
        item["application_id"] = self.app_id or str(d.get("application_id"))
        uid = str(user.get("id") or "")
        with self.store.transaction() as tx:
            dup = sub == "button" and any(
                it.get("kind") == "button" and (it.get("author") or {}).get("id") == uid
                and (it.get("reply_to") or {}).get("message_id") == opts["message_id"]
                for it in tx.queue)
            refused = None if dup else guard.admit(self.cfg, tx.state, item, now)
        if dup:
            slash.acknowledge(self.client, d)  # pressed again while the first is answered
            return
        if refused:
            slash.say_privately(self.client, d, self.REFUSED_TEXT.get(refused, "今は答えられません。"))
            journal.record(refused, d["id"], kind=kind, channel=name,
                           author=triggers._author(msg), text=journal.snippet(content))
            return
        slash.defer(self.client, d)  # first: the answer edits this message
        with self.store.transaction() as tx:
            tx.enqueue(item)
            tx.remember_channel(cid, name, gid)
        journal.record("queued", d["id"], kind=kind, channel=name,
                       author=triggers._author(msg), text=journal.snippet(content),
                       suspicious=item.get("suspicious"))
        log.info("queued %s %s in %s", kind, d["id"], cid)

    def _spawn(self, coro) -> None:
        async def guarded():
            try:
                await coro
            except Exception:  # noqa: BLE001 - a side task must never kill the session
                log.exception("background task failed")
        task = asyncio.create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _remember_channel(self, c: dict, gid: str) -> None:
        self.channels[str(c["id"])] = {
            "name": c.get("name") or str(c["id"]),
            "guild_id": gid,
            "parent_id": str(c["parent_id"]) if c.get("parent_id") else None,
            "thread": c.get("type") in (10, 11, 12),
        }

    def _where(self, channel_id: str, guild_id: str | None, author: dict):
        """(channel_name, parent_id, is_dm)"""
        if not guild_id:
            name = author.get("global_name") or author.get("username") or "?"
            return f"DM with {name}", None, True
        info = self.channels.get(channel_id) or {}
        gname = self.guild_names.get(guild_id, guild_id)
        return f"{gname} #{info.get('name', channel_id)}", info.get("parent_id"), False

    async def _message(self, m: dict, *, guild_id: str | None = None,
                       backfill: bool = False) -> None:
        gid = str(m.get("guild_id") or guild_id or "") or None
        cid = str(m["channel_id"])
        author = m.get("author") or {}
        name, parent, is_dm = self._where(cid, gid, author)
        if is_dm and str(author.get("id")) != self.bot_id and not author.get("bot"):
            await asyncio.to_thread(self._remember_dm, cid, author)
        size = self.cfg["history_size"]
        buf = self.recent.setdefault(cid, collections.deque(maxlen=max(size, 1)))
        before = [r for r in buf if r["id"] != str(m["id"])]
        if len(before) == len(buf):  # a retry has it already
            buf.append(triggers.compact(m, self.bot_id))

        def history():
            # Called only for a trigger. A channel heard only since the
            # daemon started may be missing older lines: fill it once.
            if not size or cid in self.primed or len(before) >= size:
                return before
            try:
                rows = self.client.get(f"/channels/{cid}/messages",
                                       before=str(m["id"]), limit=size) or []
            except rest.DiscordError:
                return before
            self.primed.add(cid)
            older = [triggers.compact(x, self.bot_id)
                     for x in sorted(rows, key=lambda x: int(x["id"]))]
            merged = {r["id"]: r for r in older + before}
            rows = sorted(merged.values(), key=lambda r: int(r["id"]))[-size:]
            buf.clear()
            buf.extend(rows + [triggers.compact(m, self.bot_id)])
            return rows

        try:
            item = await asyncio.to_thread(
                triggers.ingest, self.store, self.cfg, self.bot_id, m,
                channel_name=name, guild_id=gid, is_dm=is_dm, parent_id=parent,
                history=history, backfilled=backfill,
                in_thread=bool((self.channels.get(cid) or {}).get("thread")))
        except Exception as e:  # noqa: BLE001 - one message must not end the session
            log.exception("could not take message %s in %s", m.get("id"), cid)
            attempt = self._retries.get(str(m["id"]), 0)
            journal.record("error", m["id"], error=f"{type(e).__name__}: {e}"[:160],
                           attempt=attempt + 1)
            if attempt < len(RETRY_DELAYS):
                self._retries[str(m["id"])] = attempt + 1
                self._spawn(self._retry(m, gid, RETRY_DELAYS[attempt]))
            return
        if item:
            log.info("queued %s %s in %s", item["kind"], item["message_id"], cid)
            self._start_typing(cid)
            if self.cfg["ack_reaction"]:
                self._spawn(self._ack(item))

    async def _retry(self, m: dict, gid: str | None, delay: float) -> None:
        await asyncio.sleep(delay)
        await self._message(m, guild_id=gid, backfill=True)

    async def _ack(self, item: dict) -> None:
        err = await asyncio.to_thread(reactions.acknowledge, self.cfg, self.client, item)
        if err:
            log.info("%s on %s", err, item["message_id"])

    # -- typing while the worker drafts -----------------------------------
    def _start_typing(self, cid: str) -> None:
        if not self.cfg["typing"] or cid in self._typing:
            return
        self._typing[cid] = asyncio.create_task(self._typing_loop(cid))

    def _channel_waiting(self, cid: str) -> bool:
        return any(it["channel_id"] == cid for it in self.store.read().queue)

    async def _typing_loop(self, cid: str) -> None:
        """Keep "typing..." up (Discord shows it ~10 s per call) while a
        trigger in the channel is open, for at most typing_max_seconds.
        Discord clears it by itself when the reply arrives."""
        deadline = time.monotonic() + self.cfg["typing_max_seconds"]
        try:
            while time.monotonic() < deadline:
                if not await asyncio.to_thread(self._channel_waiting, cid):
                    return
                try:
                    await asyncio.to_thread(self.client.post, f"/channels/{cid}/typing")
                except rest.DiscordError as e:
                    log.info("typing refused in %s: HTTP %s", cid, e.status)
                    return
                for _ in range(8):
                    await asyncio.sleep(1)
                    if not await asyncio.to_thread(self._channel_waiting, cid):
                        return
        except Exception:  # noqa: BLE001 - typing must never hurt the session
            log.exception("typing loop failed")
        finally:
            self._typing.pop(cid, None)

    def _remember_dm(self, channel_id: str, author: dict) -> None:
        with self.store.transaction() as tx:
            tx.state["dm_channels"][channel_id] = {
                "user_id": str(author.get("id")),
                "name": author.get("global_name") or author.get("username") or ""}

    # -- backfill (messages sent while the daemon was away) --------------
    async def _backfill(self, gid: str, chans: list[dict]) -> None:
        last_seen = self.store.read().state["last_seen"]
        todo, fresh = [], {}
        for c in chans:
            cid, lm = str(c["id"]), c.get("last_message_id")
            if c.get("type") not in TEXT_CHANNEL_TYPES:
                continue
            if not lm:
                if cid not in last_seen:
                    fresh[cid] = "0"  # empty: its first message gets backfilled
                continue
            if cid not in last_seen:
                fresh[cid] = str(lm)
            elif int(lm) > int(last_seen[cid]):
                todo.append(cid)
        if fresh:
            def record():
                with self.store.transaction() as tx:
                    for cid, lm in fresh.items():
                        tx.mark_seen(cid, lm)
            await asyncio.to_thread(record)
        for cid in todo:
            await self._backfill_channel(cid, last_seen[cid], gid)

    async def _backfill_dms(self) -> None:
        st = self.store.read().state
        for cid in list(st["dm_channels"])[:20]:
            if cid in st["last_seen"]:
                await self._backfill_channel(cid, st["last_seen"][cid], None)

    async def _backfill_channel(self, cid: str, after: str, gid: str | None) -> None:
        try:
            msgs = await asyncio.to_thread(fetch_after, self.client, cid, after)
        except rest.DiscordError as e:
            log.info("backfill skipped for %s: HTTP %s", cid, e.status)
            return
        for m in msgs:
            await self._message(m, guild_id=gid, backfill=True)
        if msgs:
            log.info("backfilled %d message(s) in %s", len(msgs), cid)


def fetch_after(client: rest.Client, channel_id: str, after: str | None,
                pages: int = BACKFILL_PAGES) -> list[dict]:
    """Messages newer than ``after``, oldest first (at most pages*100).
    With ``after`` None: the 50 most recent."""
    if after is None:
        recent = client.get(f"/channels/{channel_id}/messages", limit=50) or []
        return sorted(recent, key=lambda m: int(m["id"]))
    out: list[dict] = []
    for _ in range(pages):
        batch = client.get(f"/channels/{channel_id}/messages", after=after, limit=100) or []
        if not batch:
            break
        batch.sort(key=lambda m: int(m["id"]))
        out += batch
        after = batch[-1]["id"]
        if len(batch) < 100:
            break
    return out


def start_record(prev: dict, now: float, boot: str):
    """(reason, seconds offline or None, updated start history) for a
    daemon starting now, from the last daemon's status."""
    if prev.get("boot") and boot and prev["boot"] != boot:
        reason = "vm-reboot"
    elif not prev or prev.get("state") in ("stopped", "starting", "fatal", None):
        reason = "start"
    else:
        reason = "crash"  # the last daemon died without stopping
    # alive_at is written only by the daemon itself (every ALIVE_EVERY s);
    # "updated" also moves when the hook or the CLI touch the file.
    last_alive = prev.get("alive_at") or prev.get("updated") or 0
    offline = round(now - last_alive) if last_alive and reason != "start" else None
    starts = (prev.get("starts") or [])[-19:] + [
        {"at": round(now), "reason": reason, "offline_seconds": offline}]
    return reason, offline, starts


REASON_TEXT = {
    "vm-reboot": "VM の再起動、または Muse による別の VM への切り替え",
    "crash": "前のデーモンが止まらずに終わっていた（異常終了）",
    "start": "通常の起動（roche start / restart、hook など）",
}
LAUNCH_REQUEST_FRESH = 120  # seconds a "who asked" note stays meaningful


def explain_start(prev: dict, now: float, boot: str, hook_seen: dict | None,
                  up: float | None, by_systemd: bool) -> dict:
    """Who started this daemon, and where an offline time went: before
    the hook first ran on this VM (Muse bringing it into use) and after
    (Roche starting)."""
    req = prev.get("launch_request") or {}
    asked = req.get("by") if now - (req.get("at") or 0) < LAUNCH_REQUEST_FRESH else None
    if by_systemd:
        launched_by = f"systemd, asked by {asked}" if asked else "systemd (at boot)"
    else:
        launched_by = asked or "by hand (roche run-gateway)"
    out = {"launched_by": launched_by, "vm_uptime": round(up) if up is not None else None}
    if hook_seen and hook_seen.get("boot") == boot:
        out["hook_first_ran_after_boot"] = hook_seen.get("vm_uptime")
        last_alive = prev.get("alive_at") or prev.get("updated") or 0
        if prev.get("boot") and prev["boot"] != boot and last_alive:
            out["offline_before_hook"] = max(0, round(hook_seen["at"] - last_alive))
            out["offline_after_hook"] = max(0, round(now - hook_seen["at"]))
    return out


def run(cfg) -> int:
    """Entry point of ``roche run-gateway`` (foreground)."""
    import fcntl
    from logging.handlers import RotatingFileHandler

    home = config.ensure_home()
    handler = RotatingFileHandler(home / "daemon.log", maxBytes=1 << 20, backupCount=3)
    # Always UTC: the daemon is started from places with different TZ.
    fmt = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
    fmt.converter = time.gmtime
    handler.setFormatter(fmt)
    root = logging.getLogger("roche")
    root.addHandler(handler)
    if os.environ.get("ROCHE_LOG_STDERR"):
        root.addHandler(logging.StreamHandler())
    root.setLevel(logging.INFO)

    from roche import autostart

    if autostart.launched_by_systemd() and daemon_status().get("disabled"):
        log.info("not starting at boot: stopped on purpose with `roche stop`")
        return 0

    lock = open(home / "daemon.lock", "a+")
    for _ in range(50):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(0.1)
    else:
        log.error("another gateway daemon is running")
        return 4

    netenv.start_following()
    source = netenv.choose("discord.com")
    if source:
        log.info("proxy settings: using those from %s", source)
    token = rest.read_token_file()
    client = rest.Client(rest.TokenFileAuth(token))
    store = Store(home)
    now = time.time()
    boot = boot_id()
    prev = daemon_status()
    reason, offline, starts = start_record(prev, now, boot)
    up = vm_uptime()
    hook_seen = ((store.read().state.get("hook") or {}).get("boot_seen"))
    why = explain_start(prev, now, boot, hook_seen, up, autostart.launched_by_systemd())
    starts[-1].update(why)
    write_status(state="starting", pid=os.getpid(), started=now, boot=boot,
                 fatal=None, fatal_at=None, starts=starts, launch_request=None)
    gw = Gateway(cfg, client, store, token)
    gw.net_source = source

    async def main() -> int:
        loop = asyncio.get_running_loop()
        def on_signal(sig):
            log.info("received %s: stopping", signal.Signals(sig).name)
            gw.stop()

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, on_signal, sig)

        async def alive():
            while True:
                await asyncio.to_thread(write_status, alive_at=time.time())
                await asyncio.sleep(ALIVE_EVERY)

        async def remind():
            while True:
                await asyncio.sleep(REMINDER_CHECK)
                try:
                    for line in await asyncio.to_thread(reminders.fire_due, client, store):
                        log.info("reminder %s", line)
                except Exception:  # noqa: BLE001 - keep looking
                    log.exception("reminders failed")

        marker = asyncio.create_task(alive())
        reminder_task = asyncio.create_task(remind())
        try:
            return await gw.run_forever()
        finally:
            marker.cancel()
            reminder_task.cancel()

    details = [f"pid {os.getpid()}", reason, why["launched_by"]]
    if up is not None:
        details.append(f"VM up {up:.0f} s")
    if why.get("hook_first_ran_after_boot") is not None:
        details.append(f"hook first ran {why['hook_first_ran_after_boot']} s after boot")
    if offline is not None:
        details.append(f"offline ~{offline} s")
        if "offline_before_hook" in why:
            details.append(f"{why['offline_before_hook']} s until the hook ran on this VM, "
                           f"{why['offline_after_hook']} s for Roche to start")
    log.info("gateway daemon starting (%s)", ", ".join(details))
    code = asyncio.run(main())
    if code == 0:
        # Also when stopped while waiting to reconnect, outside a session:
        # the next start must not take this for a crash.
        write_status(state="stopped", alive_at=time.time())
    log.info("gateway daemon exiting with %d", code)
    return code
