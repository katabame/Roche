"""The gateway daemon against a fake Discord Gateway, and the hook."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import unittest
from pathlib import Path

from fakes import (BOT_ID, DM_CH, GENERAL, GUILD_ID, OTHER_ID, OWNER_ID, ROOT, TOKEN,
                   TRIGGER_CH, RocheTestCase, message, start_gateway)

from roche import config, gateway, hook, rest, wsclient
from roche.store import Store

GUILD_CREATE = {
    "id": GUILD_ID, "name": "Home",
    "channels": [{"id": GENERAL, "name": "general", "type": 0},
                 {"id": TRIGGER_CH, "name": "roche", "type": 0}],
    "threads": [],
}


async def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return False


class GatewayTest(RocheTestCase):
    def run_gateway(self, script, timeout=10.0):
        """Run the daemon against ``script(conn, path, n)`` (n = connection
        number); return (exit code, the gateway object, connection log)."""
        conns = []

        async def main():
            async def handler(conn, path):
                conns.append(path)
                await script(conn, path, len(conns), gw)

            server, url = await start_gateway(handler)
            cfg = config.load()
            client = rest.Client(rest.TokenFileAuth(TOKEN))
            gw = gateway.Gateway(cfg, client, Store(), TOKEN, gateway_url=url)
            try:
                return await asyncio.wait_for(gw.run_forever(), timeout), gw
            finally:
                server.close()

        code, gw = asyncio.run(main())
        return code, gw, conns

    def test_identify_queue_resume_and_stop(self):
        seen = {}

        async def script(conn, path, n, gw):
            await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
            first = await conn.recv()
            if n == 1:
                seen["identify"] = first
                await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                    "session_id": "sess", "resume_gateway_url": None,
                    "user": {"id": BOT_ID, "username": "roche"}, "guilds": []}})
                await conn.send({"op": 0, "s": 2, "t": "GUILD_CREATE", "d": GUILD_CREATE})
                await conn.send({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": message(
                    GENERAL, OTHER_ID, "<@%s> hi" % BOT_ID, mentions=[BOT_ID])})
                await conn.send({"op": 0, "s": 4, "t": "MESSAGE_CREATE", "d": message(
                    GENERAL, OTHER_ID, "chatter")})
                await conn.send({"op": 0, "s": 5, "t": "MESSAGE_CREATE", "d": message(
                    DM_CH, OWNER_ID, "dm from owner", guild_id=None)})
                await conn.send({"op": 0, "s": 6, "t": "MESSAGE_CREATE", "d": message(
                    DM_CH, OTHER_ID, "dm from stranger", guild_id=None)})
                await wait_for(lambda: len(Store().read().queue) >= 2)
                await conn.send({"op": 7, "d": None})  # please reconnect
                await asyncio.sleep(1)
            else:
                seen["resume"] = first
                await conn.send({"op": 0, "s": 7, "t": "RESUMED", "d": {}})
                await conn.send({"op": 0, "s": 8, "t": "MESSAGE_CREATE", "d": message(
                    TRIGGER_CH, OTHER_ID, "in the bot's channel")})
                await wait_for(lambda: len(Store().read().queue) >= 3)
                gw.stop()
                await asyncio.sleep(1)

        code, gw, conns = self.run_gateway(script)
        self.assertEqual(code, 0)
        ident = seen["identify"]
        self.assertEqual(ident["op"], 2)
        self.assertEqual(ident["d"]["token"], TOKEN)
        self.assertEqual(ident["d"]["intents"], gateway.INTENTS)
        self.assertEqual(seen["resume"]["op"], 6)
        self.assertEqual(seen["resume"]["d"], {"token": TOKEN, "session_id": "sess", "seq": 6})
        queue = Store().read().queue
        self.assertEqual([it["kind"] for it in queue], ["mention", "dm", "channel"])
        self.assertEqual(queue[0]["channel_name"], "Home #general")
        self.assertEqual(queue[1]["channel_name"], "DM with user02")
        self.assertIn(DM_CH, Store().read().state["dm_channels"])

    def test_token_rejected_is_fatal(self):
        async def script(conn, path, n, gw):
            await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
            await conn.recv()
            await conn.close(4004)

        code, _, conns = self.run_gateway(script)
        self.assertEqual(code, 3)
        self.assertEqual(len(conns), 1)  # no retry loop
        st = json.loads((Path(self.tmp) / "daemon.json").read_text())
        self.assertEqual(st["state"], "fatal")
        self.assertIn("token", st["fatal"])

    def test_backfill_after_downtime(self):
        # The daemon saw GENERAL up to `old`; a mention arrived while it was down.
        old = self.fake.add(message(GENERAL, OTHER_ID, "before"))
        with Store().transaction() as tx:
            tx.mark_seen(GENERAL, old["id"])
        missed = self.fake.add(message(GENERAL, OTHER_ID, "<@%s> while you were out" % BOT_ID,
                                       mentions=[BOT_ID]))
        gc = json.loads(json.dumps(GUILD_CREATE))
        gc["channels"][0]["last_message_id"] = missed["id"]

        async def script(conn, path, n, gw):
            await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
            await conn.recv()
            await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}})
            await conn.send({"op": 0, "s": 2, "t": "GUILD_CREATE", "d": gc})
            await wait_for(lambda: Store().read().queue)
            gw.stop()
            await asyncio.sleep(1)

        code, _, _ = self.run_gateway(script)
        self.assertEqual(code, 0)
        self.assertEqual([it["message_id"] for it in Store().read().queue], [missed["id"]])
        # The empty trigger channel was recorded so its first message is not lost.
        self.assertEqual(Store().read().state["last_seen"][TRIGGER_CH], "0")

    def test_heartbeat_and_fragmented_frames(self):
        got = {}

        async def script(conn, path, n, gw):
            await conn.send({"op": 10, "d": {"heartbeat_interval": 50}})
            await conn.recv()  # identify
            got["hb"] = await conn.recv()
            await conn.send({"op": 11})
            # A READY split across two frames, with a ping in between.
            raw = json.dumps({"op": 0, "s": 1, "t": "READY", "d": {
                "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}}).encode()
            conn.writer.write(wsclient.encode_frame(wsclient.OP_TEXT, raw[:10], mask=False,
                                                    fin=False))
            conn.writer.write(wsclient.encode_frame(wsclient.OP_PING, b"x", mask=False))
            conn.writer.write(wsclient.encode_frame(wsclient.OP_CONT, raw[10:], mask=False))
            await conn.writer.drain()
            await wait_for(lambda: gw.session_id == "s")
            got["session"] = gw.session_id
            gw.stop()
            await asyncio.sleep(1)

        code, _, _ = self.run_gateway(script)
        self.assertEqual(code, 0)
        self.assertEqual(got["hb"]["op"], 1)
        self.assertEqual(got["session"], "s")


class HookTest(RocheTestCase):
    mode = "rest"

    def test_rest_tick_wakes_once_per_lease(self):
        now = time.time()
        self.assertIsNone(hook.tick(now=now))  # first pass records positions
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "hello?"))
        title, payload = hook.tick(now=now + 31)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"][0]["message_id"], m["id"])
        self.assertTrue(payload["guide_file"].endswith("WORKER.md"))
        self.assertIn("Roche reply worker", payload["guide"])
        self.assertNotIn("lease_until", payload["items"][0])
        self.assertIsNone(hook.tick(now=now + 40))   # leased to the woken worker
        title, payload = hook.tick(now=now + 31 + 601)
        self.assertEqual(payload["count"], 1)        # lease ran out: handed out again

    def test_dry_run_changes_nothing(self):
        now = time.time()
        hook.tick(now=now)
        self.fake.add(message(TRIGGER_CH, OTHER_ID, "hello?"))
        self.assertIsNone(hook.tick(now=now + 31, dry=True))  # dry never polls
        self.assertEqual(Store().read().queue, [])

    def test_hook_script_with_fake_runtime(self):
        now = time.time()
        hook.tick(now=now)
        with Store().transaction() as tx:
            tx.state["last_poll"] = 0  # poll on the next tick
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "hello from the hook"))
        runtime = Path(self.tmp) / "runtime.sh"
        runtime.write_text(
            'silent() { echo "SILENT: $1"; exit 0; }\n'
            'wake() { echo "WAKE: $1"; echo "$2"; exit 0; }\n'
            'log() { echo "LOG: $1 $2" >&2; }\n')
        env = dict(os.environ, HATCH_HOOK_RUNTIME=str(runtime))
        res = subprocess.run(["bash", str(ROOT / "hooks" / "discord-wake.sh")],
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], "WAKE: Discord: 1 message(s) to answer")
        self.assertEqual(json.loads(lines[1])["items"][0]["message_id"], m["id"])
        res = subprocess.run(["bash", str(ROOT / "hooks" / "discord-wake.sh")],
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(res.stdout.strip(), "SILENT: no new Discord triggers")


class GatewayHookTest(RocheTestCase):
    def test_fatal_daemon_is_reported_not_restarted(self):
        gateway.write_status(state="fatal", fatal="Discord rejected the bot token",
                             fatal_at=time.time() + 5, pid=None)
        title, payload = hook.tick()
        self.assertEqual(payload["count"], 0)
        self.assertIn("rejected the bot token", payload["alerts"][0])
        self.assertIsNone(hook.tick(wait=0))  # the same alert is not repeated at once

    def test_stopped_on_purpose_is_not_restarted(self):
        from unittest import mock
        gateway.write_status(state="stopped", pid=None, disabled=True)
        with mock.patch("roche.daemon.start") as start:
            self.assertIsNone(hook.tick(wait=0))
            start.assert_not_called()
        gateway.write_status(disabled=False)
        with mock.patch("roche.daemon.start") as start:
            hook.tick(wait=0)
            start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
