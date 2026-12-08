"""The trigger journal, `roche trace`, and late triggers."""
from __future__ import annotations

import json
import time

from fakes import BOT_ID, GUILD_ID, OTHER_ID, TRIGGER_CH, RocheTestCase, message
from test_core import run_cli
from test_reactions import set_config

from roche import config, hook, journal, triggers
from roche.store import Store


def iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(epoch))


def sent_ago(seconds: float, text="ただいま"):
    m = message(TRIGGER_CH, OTHER_ID, text)
    m["timestamp"] = iso(time.time() - seconds)
    return m


def ingest(m, backfilled=False):
    return triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                           guild_id=GUILD_ID, is_dm=False, backfilled=backfilled)


class LateTest(RocheTestCase):
    def test_late_trigger_is_handed_over_marked(self):
        item = ingest(sent_ago(3 * 3600), backfilled=True)
        self.assertTrue(item["late"])
        self.assertEqual(item["late_minutes"], 180)
        _, payload = hook.tick(wait=0)
        self.assertTrue(payload["items"][0]["late"])

    def test_fresh_trigger_is_not_late(self):
        self.assertNotIn("late", ingest(sent_ago(60)))

    def test_too_old_is_journaled_once(self):
        m = sent_ago(13 * 3600)
        self.assertIsNone(ingest(m, backfilled=True))
        self.assertIsNone(ingest(m, backfilled=True))  # seen again by a later backfill
        rows = [r for r in journal.read() if r["message_id"] == m["id"]]
        self.assertEqual([r["event"] for r in rows], ["too-old"])
        self.assertEqual(rows[0]["age"] // 3600, 13)

    def test_late_off(self):
        set_config(late_seconds=0)
        self.assertIsNone(ingest(sent_ago(2 * 3600)))


class JournalTest(RocheTestCase):
    def test_reply_skip_and_expiry_are_traced(self):
        set_config(merge_messages=False)  # three messages from one person
        a = ingest(sent_ago(5, "ねえロチェ"))
        b = ingest(sent_ago(4, "ただいま"))
        c = ingest(sent_ago(3, "おーい"))
        hook.tick(wait=0)
        self.assertEqual(run_cli("reply", a["message_id"], "おかえり")[0], 0)
        run_cli("skip", b["message_id"], "talking", "to", "someone", "else")
        # c: nobody answers; an hour and more later it is dropped
        hook.tick(wait=0, now=time.time() + 3700)
        rows = {t["message_id"]: t for t in journal.traces()}
        self.assertEqual(rows[a["message_id"]]["outcome"], "replied")
        self.assertEqual(rows[b["message_id"]]["outcome"], "skipped: talking to someone else")
        self.assertEqual(rows[c["message_id"]]["outcome"], "dropped: no answer in time")
        self.assertEqual([e["event"] for e in rows[c["message_id"]]["events"]],
                         ["queued", "woken", "expired"])
        self.assertEqual(rows[a["message_id"]]["text"], "ねえロチェ")

        rc, out, _ = run_cli("trace", "5")
        self.assertEqual(rc, 0)
        self.assertIn("=> skipped: talking to someone else", out)
        self.assertIn("=> dropped: no answer in time", out)

    def test_journal_is_private_and_trimmed(self):
        import os
        from unittest import mock

        with mock.patch.object(journal, "TRIM_BYTES", 2000), \
                mock.patch.object(journal, "KEEP_LINES", 5):
            for i in range(40):
                journal.record("queued", str(10 ** 17 + i), text="x" * 30)
        self.assertLessEqual(len(journal.read()), 40)
        self.assertLess(journal.path().stat().st_size, 4000)
        self.assertEqual(os.stat(journal.path()).st_mode & 0o777, 0o600)

    def test_snippet(self):
        self.assertEqual(journal.snippet("a\n b"), "a b")
        self.assertEqual(len(journal.snippet("あ" * 100)), journal.SNIPPET)

    def test_empty_trace(self):
        rc, out, _ = run_cli("trace")
        self.assertEqual(rc, 0)
        self.assertIn("no triggers recorded yet", out)


class RobustIngestTest(RocheTestCase):
    """A trigger must survive trouble on the way into the queue."""

    def test_history_failure_still_queues(self):
        import ssl

        def history():
            raise ssl.SSLError("UNEXPECTED_EOF_WHILE_READING")

        item = triggers.ingest(Store(), config.load(), BOT_ID, sent_ago(5), channel_name="x",
                               guild_id=GUILD_ID, is_dm=False, history=history)
        self.assertIsNotNone(item)
        self.assertEqual(item["history"], [])
        row = [r for r in journal.read() if r["event"] == "queued"][0]
        self.assertIn("SSLError", row["history_error"])

    def test_failed_trigger_stays_unseen(self):
        from unittest import mock

        m = sent_ago(5)
        with mock.patch.object(triggers, "build_item", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                ingest(m)
        self.assertNotIn(TRIGGER_CH, Store().read().state["last_seen"])
        self.assertIsNotNone(ingest(m))  # a backfill or retry takes it then
        self.assertEqual(Store().read().state["last_seen"][TRIGGER_CH], m["id"])

    def test_rest_turns_read_errors_into_discord_errors(self):
        import http.client
        import ssl
        from unittest import mock

        from roche import rest
        from fakes import TOKEN

        client = rest.Client(rest.TokenFileAuth(TOKEN))
        calls = []

        def flaky(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b"{")
            raise ssl.SSLError("UNEXPECTED_EOF_WHILE_READING")

        with mock.patch.object(client._opener, "open", flaky), \
                mock.patch("time.sleep"):
            with self.assertRaises(rest.DiscordError) as cm:
                client.get("/channels/1/messages")
        self.assertEqual(cm.exception.status, 0)
        self.assertEqual(len(calls), 4)  # retried, as GETs are


class GatewayRetryTest(RocheTestCase):
    def test_a_message_that_fails_is_retried_and_the_session_lives(self):
        import asyncio
        from unittest import mock

        from fakes import TOKEN, start_gateway
        from test_gateway import GUILD_CREATE, wait_for

        from roche import gateway, rest

        trigger = message(TRIGGER_CH, OTHER_ID, "休憩しよ〜")
        real = triggers.build_item
        fails = {"n": 0}

        def flaky_build(*a, **k):
            if fails["n"] == 0:
                fails["n"] += 1
                raise RuntimeError("boom")
            return real(*a, **k)

        async def main():
            async def handler(conn, path):
                await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
                await conn.recv()
                await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                    "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}})
                await conn.send({"op": 0, "s": 2, "t": "GUILD_CREATE", "d": GUILD_CREATE})
                await conn.send({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": trigger})
                await wait_for(lambda: Store().read().queue)
                gw.stop()
                await asyncio.sleep(0.3)

            server, url = await start_gateway(handler)
            gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                                 Store(), TOKEN, gateway_url=url)
            with mock.patch.object(triggers, "build_item", flaky_build), \
                    mock.patch.object(gateway, "RETRY_DELAYS", (0.2, 0.2, 0.2)):
                code = await asyncio.wait_for(gw.run_forever(), 10)
            server.close()
            return code

        self.assertEqual(asyncio.run(main()), 0)
        self.assertEqual(Store().read().queue[0]["message_id"], trigger["id"])
        events = [r["event"] for r in journal.read() if r["message_id"] == trigger["id"]]
        self.assertEqual(events, ["error", "queued"])
