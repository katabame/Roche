"""Scheduled news rounds, researched and written by the worker."""
import datetime as dt
import json
import time

from fakes import TRIGGER_CH, GUILD_ID, RocheTestCase
from test_core import cfg_with, run_cli
from test_reactions import set_config

from roche import config, hook, journal, news, report
from roche.store import Store

JST = dt.timezone(dt.timedelta(hours=9))


def at(h, m=0, day=9):
    return dt.datetime(2026, 12, day, h, m, tzinfo=JST).timestamp()


NEWS = {"enabled": True, "channel_id": "", "topics": "宇宙のニュース", "every_minutes": 60,
        "from": "08:00", "to": "23:00", "times": [], "max_items": 3}


class ScheduleTest(RocheTestCase):
    def cfg(self, **over):
        return cfg_with(timezone="+09:00", news=dict(NEWS, **over))

    def test_hourly_inside_the_window(self):
        cfg = self.cfg()
        self.assertEqual(news.due_slot(cfg, {}, at(9, 5)), at(9))
        self.assertIsNone(news.due_slot(cfg, {"news": {"last_slot": at(9)}}, at(9, 40)))
        self.assertIsNone(news.due_slot(cfg, {}, at(23, 30)))   # 23:00 is outside
        self.assertIsNone(news.due_slot(cfg, {}, at(7, 59)))
        self.assertIsNone(news.due_slot(cfg, {}, at(9, 45)))    # missed by > 30 min: skip

    def test_fixed_times(self):
        cfg = self.cfg(times=["07:30", "21:00"])
        self.assertEqual(news.due_slot(cfg, {}, at(7, 31)), at(7, 30))
        self.assertIsNone(news.due_slot(cfg, {}, at(9, 0)))
        self.assertEqual(news.due_slot(cfg, {"news": {"last_slot": at(7, 30)}}, at(21, 10)),
                         at(21))

    def test_validation(self):
        for bad in ({"every_minutes": 5}, {"times": ["25:00"]}, {"max_items": 0},
                    {"topics": "x" * 301}):
            with self.assertRaises(config.ConfigError):
                config.save(dict(config.load_raw(), news=dict(NEWS, **bad)))


class RoundTest(RocheTestCase):
    def setUp(self):
        super().setUp()
        set_config(timezone="+09:00", news=dict(NEWS, every_minutes=15, **{"from": "00:00",
                                                                          "to": "00:00"}))
        with Store().transaction() as tx:
            tx.remember_channel(TRIGGER_CH, "Home #roche", GUILD_ID)

    def test_round_is_posted_once_and_remembered(self):
        _, payload = hook.tick(wait=0)
        item = payload["items"][0]
        self.assertEqual((item["kind"], item["topics"], item["max_items"]),
                         ("news", "宇宙のニュース", 3))
        self.assertEqual((item["since"], item["posted_before"]), (None, []))
        self.assertIsNone(hook.tick(wait=0))  # same slot: not again
        text = "今日の宇宙ニュースだよ！\n・新しい彗星が見つかったって <https://example.org/a>"
        rc, out, err = run_cli("reply", item["message_id"], text)
        self.assertEqual(rc, 0, err)
        body = self.fake.posted()[-1]["body"]
        self.assertNotIn("message_reference", body)
        self.assertEqual(run_cli("react", item["message_id"], "👍")[0], 3)  # nothing to react to
        st = Store().read().state["news"]
        self.assertEqual(st["posts"][0]["text"], text)
        later = time.time() + 15 * 60
        _, payload = hook.tick(wait=0, now=later)
        nxt = payload["items"][0]
        self.assertEqual(nxt["posted_before"], [text])
        self.assertIsNotNone(nxt["since"])

    def test_nothing_new_is_a_skip_and_report_counts_rounds(self):
        _, payload = hook.tick(wait=0)
        mid = payload["items"][0]["message_id"]
        self.assertEqual(run_cli("skip", mid, "no news")[0], 0)
        self.assertEqual(run_cli("remind", mid, "1h", "x")[0], 3)  # settled anyway
        self.assertFalse(Store().read().state["news"].get("posts"))  # a skip posts nothing
        text = report.build(config.load(), time.time() - 3600)
        self.assertIn("📰 ニュース: 1回", text)
        self.assertIn("💬 呼びかけ: 0件", text)
        self.assertEqual(journal.read()[0]["kind"], "news")

    def test_off_by_default(self):
        self.assertFalse(config.DEFAULTS["news"]["enabled"])
        set_config(news=dict(NEWS, enabled=False))
        self.assertIsNone(hook.tick(wait=0))

    def test_owner_sets_it_from_discord(self):
        from fakes import OWNER_ID
        from roche import slash_config

        user = {"id": OWNER_ID}
        slash_config.handle(config.load(), "set", {"setting": "news.times", "value": "09:00,21:00"},
                            user)
        self.assertEqual(config.load()["news"]["times"], ["09:00", "21:00"])
        slash_config.handle(config.load(), "set", {"setting": "news.topics",
                                                   "value": "猫のニュース"}, user)
        self.assertEqual(config.load()["news"]["topics"], "猫のニュース")
