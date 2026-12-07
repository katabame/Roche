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
