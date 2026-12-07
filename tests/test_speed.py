"""Faster answers: history in the payload, typing from the daemon, the
hook's queue watch, and latency figures."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

from fakes import (BOT_ID, GENERAL, GUILD_ID, OTHER_ID, OWNER_ID, TOKEN, TRIGGER_CH,
                   RocheTestCase, message, start_gateway)
from test_core import run_cli
from test_gateway import GUILD_CREATE, wait_for

from roche import config, gateway, hook, poller, rest, triggers
from roche.store import Store


def typing_posts(fake, cid):
    return [r for r in fake.requests if r["method"] == "POST"
            and r["path"] == f"/channels/{cid}/typing"]


class DaemonSpeedTest(RocheTestCase):
    extra_config = {"history_size": 3}

    def run_daemon(self, script, timeout=15.0):
        async def main():
            async def handler(conn, path):
                await script(conn, gw)

            server, url = await start_gateway(handler)
            gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                                 Store(), TOKEN, gateway_url=url)
            try:
                return await asyncio.wait_for(gw.run_forever(), timeout)
            finally:
                server.close()

        return asyncio.run(main())

    async def login(self, conn):
        await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
        await conn.recv()
        await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
            "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}})
        await conn.send({"op": 0, "s": 2, "t": "GUILD_CREATE", "d": GUILD_CREATE})

    def test_history_from_live_messages_and_typing_until_answered(self):
        lines = [message(GENERAL, OTHER_ID, f"line {i}") for i in range(4)]
        mention = message(GENERAL, OTHER_ID, "<@%s> what do you think?" % BOT_ID,
                          mentions=[BOT_ID])
        result = {}

        async def script(conn, gw):
            await self.login(conn)
            for i, m in enumerate(lines + [mention]):
                self.fake.add(m)
                await conn.send({"op": 0, "s": 3 + i, "t": "MESSAGE_CREATE", "d": m})
            await wait_for(lambda: Store().read().queue)
            await wait_for(lambda: typing_posts(self.fake, GENERAL))
            result["item"] = Store().read().queue[0]
            await asyncio.sleep(1.2)
            with Store().transaction() as tx:   # the worker answers
                tx.settle(mention["id"])
            await asyncio.sleep(9.5)            # the typing loop sees it and ends
            result["typing_posts"] = len(typing_posts(self.fake, GENERAL))
            result["loops"] = dict(gw._typing)
            gw.stop()
            await asyncio.sleep(0.5)

        self.assertEqual(self.run_daemon(script, timeout=30), 0)
        item = result["item"]
        self.assertEqual([h["content"] for h in item["history"]],
                         ["line 1", "line 2", "line 3"])
        self.assertFalse(item["history"][0]["you"])
        self.assertEqual(result["typing_posts"], 1)  # not repeated after the answer
        self.assertEqual(result["loops"], {})
        # Full history was in the buffer: no REST fetch was needed.
        self.assertFalse([r for r in self.fake.requests
                          if r["path"] == f"/channels/{GENERAL}/messages"
                          and r["method"] == "GET" and "before" in r["query"]])

    def test_history_primed_from_rest_when_the_buffer_is_short(self):
        older = [self.fake.add(message(TRIGGER_CH, OTHER_ID, f"old {i}")) for i in range(3)]
        trigger = message(TRIGGER_CH, OWNER_ID, "hello")

        async def script(conn, gw):
            await self.login(conn)
            self.fake.add(trigger)
            await conn.send({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": trigger})
            await wait_for(lambda: Store().read().queue)
            gw.stop()
            await asyncio.sleep(0.5)

        self.run_daemon(script)
        item = Store().read().queue[0]
        self.assertEqual([h["id"] for h in item["history"]], [m["id"] for m in older])

    def test_typing_off(self):
        with Store().transaction():
            pass
        raw = json.loads(config.config_path().read_text())
        raw["typing"] = False
        config.save(raw)
        trigger = message(TRIGGER_CH, OTHER_ID, "hello")

        async def script(conn, gw):
            await self.login(conn)
            await conn.send({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": trigger})
            await wait_for(lambda: Store().read().queue)
            await asyncio.sleep(0.5)
            gw.stop()
            await asyncio.sleep(0.5)

        self.run_daemon(script)
        self.assertEqual(typing_posts(self.fake, TRIGGER_CH), [])


class HookWaitTest(RocheTestCase):
    def test_wakes_as_soon_as_a_trigger_is_queued(self):
        cfg = config.load()
        m = message(TRIGGER_CH, OTHER_ID, "quick!")

        def later():
            time.sleep(0.6)
            triggers.ingest(Store(), cfg, BOT_ID, m, channel_name="Home #roche",
                            guild_id=GUILD_ID, is_dm=False)

        threading.Thread(target=later).start()
        t0 = time.monotonic()
        title, payload = hook.tick(wait=3)
        took = time.monotonic() - t0
        self.assertEqual(payload["items"][0]["message_id"], m["id"])
        self.assertLess(took, 1.5)
        self.assertGreater(took, 0.5)

    def test_gives_up_after_the_wait(self):
        t0 = time.monotonic()
        self.assertIsNone(hook.tick(wait=0.5))
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_payload_carries_persona_and_guide(self):
        persona = Path(self.tmp) / "persona.md"
        persona.write_text("一人称は「わたし」。やわらかい口調。")
        raw = json.loads(config.config_path().read_text())
        raw["persona_file"] = str(persona)
        config.save(raw)
        m = message(TRIGGER_CH, OTHER_ID, "hi")
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False, history=[{"id": "1", "content": "x"}])
        title, payload = hook.tick(wait=0)
        self.assertEqual(payload["persona"], "一人称は「わたし」。やわらかい口調。")
        self.assertIn("Roche reply worker", payload["guide"])
        item = payload["items"][0]
        self.assertEqual(item["history"], [{"id": "1", "content": "x"}])
        for internal in ("lease_until", "queued_at", "woken_at", "wakes", "created_at"):
            self.assertNotIn(internal, item)


class LatencyTest(RocheTestCase):
    def test_reply_records_latency_and_status_summarizes(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "hi"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        hook.tick(wait=0)
        rc, _, err = run_cli("reply", m["id"], "hello")
        self.assertEqual(rc, 0, err)
        row = Store().read().state["latency"][-1]
        self.assertEqual(row["kind"], "channel")
        for key in ("receive", "wake", "worker", "total"):
            self.assertGreaterEqual(row[key], 0)
            self.assertLess(row[key], 10)
        rc, out, _ = run_cli("status")
        lat = json.loads(out)["latency"]
        self.assertEqual(lat["replies"], 1)
        self.assertIn("median", lat["total"])


class RestSpeedTest(RocheTestCase):
    mode = "rest"
    extra_config = {"history_size": 5}

    def test_poll_adds_history_and_typing(self):
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        store = Store()
        self.fake.add(message(TRIGGER_CH, OTHER_ID, "earlier"))
        poller.poll(config.load(), client, store)
        self.fake.add(message(TRIGGER_CH, OTHER_ID, "first"))
        trigger = self.fake.add(message(TRIGGER_CH, OTHER_ID, "second"))
        poller.poll(config.load(), client, store, now=time.time())
        items = {it["message_id"]: it for it in store.read().queue}
        self.assertEqual([h["content"] for h in items[trigger["id"]]["history"]],
                         ["earlier", "first"])
        self.assertEqual(len(typing_posts(self.fake, TRIGGER_CH)), 1)


class OfflineRecoveryTest(RocheTestCase):
    def test_reboot_resets_restart_backoff(self):
        from unittest import mock
        with Store().transaction() as tx:
            tx.state["hook"] = {"restart": {"next": time.time() + 600, "fails": 6,
                                            "boot": "old-boot"}}
        with mock.patch("roche.daemon.boot_id", return_value="new-boot"), \
                mock.patch("roche.daemon.start") as start:
            hook.tick(wait=0)
            start.assert_called_once()
        restart = Store().read().state["hook"]["restart"]
        self.assertEqual((restart["boot"], restart["fails"]), ("new-boot", 1))
        with mock.patch("roche.daemon.boot_id", return_value="new-boot"), \
                mock.patch("roche.daemon.start") as start:
            hook.tick(wait=0)  # same boot: the backoff applies again
            start.assert_not_called()

    def test_start_reasons(self):
        now = 1_000_000.0
        reason, offline, starts = gateway.start_record({}, now, "b1")
        self.assertEqual((reason, offline), ("start", None))
        alive = {"state": "ready", "boot": "b1", "updated": now - 40, "starts": starts}
        reason, offline, starts2 = gateway.start_record(alive, now, "b1")
        self.assertEqual((reason, offline), ("crash", 40))
        reason, offline, _ = gateway.start_record(alive, now + 100, "b2")
        self.assertEqual((reason, offline), ("vm-reboot", 140))
        stopped = dict(alive, state="stopped")
        self.assertEqual(gateway.start_record(stopped, now, "b1")[0], "start")
        self.assertEqual(len(starts2), 2)

    def test_backfilled_and_skewed_latency(self):
        with Store().transaction() as tx:
            t = time.time()
            tx.record_latency({"kind": "mention", "created_at": t + 0.7, "queued_at": t,
                               "woken_at": t + 0.2}, t + 5)
            tx.record_latency({"kind": "mention", "created_at": t - 300, "queued_at": t,
                               "woken_at": t + 0.2, "backfilled": True}, t + 5)
            rows = tx.state["latency"]
        self.assertEqual(rows[0]["receive"], 0)
        from roche import cli
        summary = cli.latency_summary(rows)
        self.assertEqual(summary["replies"], 1)
        self.assertEqual(summary["backfilled"], 1)
        self.assertLess(summary["total"]["p90"], 10)
