"""Regression tests for the bugs found in the 0.6.2 review."""
from __future__ import annotations

import json
import threading
import time
from unittest import mock

from fakes import BOT_ID, GUILD_ID, OTHER_ID, TOKEN, TRIGGER_CH, RocheTestCase, message
from test_core import run_cli
from test_trace import iso

from roche import config, gateway, journal, poller, rest, triggers
from roche.store import Store


class StatusWriteTest(RocheTestCase):
    def test_threads_writing_the_status_lose_nothing(self):
        errors = []

        def worker(n):
            for i in range(150):
                try:
                    gateway.write_status(**{f"k{n}": i})
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

        ts = [threading.Thread(target=worker, args=(n,)) for n in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        st = json.loads(gateway.status_path().read_text())
        self.assertEqual([st[f"k{n}"] for n in range(3)], [149] * 3)

    def test_atomic_write_from_threads(self):
        path = config.home() / "x.json"
        errors = []

        def worker():
            for _ in range(150):
                try:
                    config.atomic_write(path, "{}")
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

        ts = [threading.Thread(target=worker) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual([p.name for p in config.home().iterdir() if p.suffix == ".tmp"], [])


class RestFirstReadTest(RocheTestCase):
    def test_a_channel_read_for_the_first_time_is_not_answered_late(self):
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        poller.poll(config.load(), client, Store())  # first pass: positions only
        with Store().transaction() as tx:  # the trigger channel was never seen
            tx.state["last_seen"].pop(TRIGGER_CH, None)
        old = message(TRIGGER_CH, OTHER_ID, "3時間前の雑談")
        old["timestamp"] = iso(time.time() - 3 * 3600)
        self.fake.add(old)
        recent = self.fake.add(message(TRIGGER_CH, OTHER_ID, "いまの発言"))
        poller.poll(config.load(), client, Store())
        queued = [it["message_id"] for it in Store().read().queue]
        self.assertEqual(queued, [recent["id"]])

    def test_missed_messages_are_still_late(self):
        m = message(TRIGGER_CH, OTHER_ID, "ただいま")
        m["timestamp"] = iso(time.time() - 3 * 3600)
        item = triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="x",
                               guild_id=GUILD_ID, is_dm=False)
        self.assertTrue(item["late"])


class UpdateNothingNewTest(RocheTestCase):
    def test_apply_with_nothing_new_does_not_restart(self):
        from roche import daemon, updater

        with mock.patch.object(updater, "apply", return_value={"from": "a", "to": "a",
                                                                "changes": 0}), \
                mock.patch.object(daemon, "stop") as stop, \
                mock.patch.object(daemon, "launch") as launch:
            rc, out, _ = run_cli("update", "--apply")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["status"], "up to date")
        stop.assert_not_called()
        launch.assert_not_called()


class ReplyFailedTraceTest(RocheTestCase):
    def test_failed_reply_shows_in_trace(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "hi"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="x",
                        guild_id=GUILD_ID, is_dm=False)
        self.fake.forbid_status = 403
        rc, _, _ = run_cli("reply", m["id"], "hello")
        self.assertEqual(rc, 1)
        t = [t for t in journal.traces() if t["message_id"] == m["id"]][0]
        self.assertTrue(t["outcome"].startswith("reply failed"))
