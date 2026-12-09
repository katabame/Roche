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


class NewsChannel(RocheTestCase):
    def setUp(self):
        super().setUp()
        set_config(timezone="+09:00", news=dict(NEWS, every_minutes=15, **{"from": "00:00",
                                                                          "to": "00:00"}))
        with Store().transaction() as tx:
            tx.remember_channel(TRIGGER_CH, "Home #roche", GUILD_ID)


class RoundTest(NewsChannel):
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


H3 = ("・JAXAのH3ロケット6号機が打ち上げに成功、準天頂衛星みちびきを軌道に投入した "
      "<https://www.example.jp/news/h3?utm_source=x>")
H3_AGAIN = ("・H3ロケット6号機の打ち上げが成功し、みちびき後継機が予定の軌道に入ったとJAXAが発表 "
            "<https://other.example.com/space/123>")
ARTEMIS = "・NASAのアルテミス2がケネディ宇宙センターで最終リハーサルを終えた <https://nasa.example/a2>"


class RepeatTest(NewsChannel):
    def post_round(self, text, now, *extra):
        _, payload = hook.tick(wait=0, now=now)
        item = payload["items"][0]
        return item, run_cli("reply", item["message_id"], *extra, text)

    def test_stories_are_split_from_a_post(self):
        text = ("今日の宇宙ニュースだよ！\n" + H3 + "\n\n"
                "・アルテミス2の最終リハーサルが無事に終わったって。来年の打ち上げが楽しみ\n"
                "<https://nasa.example/a2/>")
        got = news.stories(text)
        self.assertEqual([s["url"] for s in got], ["example.jp/news/h3", "nasa.example/a2"])
        self.assertTrue(got[0]["text"].startswith("JAXAのH3"))
        self.assertIn("アルテミス2", got[1]["text"])  # the link alone joins the line before

    def test_same_event_from_another_source_is_refused(self):
        now = time.time()
        item, (rc, out, err) = self.post_round("宇宙ニュース！\n" + H3, now)
        self.assertEqual(rc, 0, err)
        nxt, (rc, out, _) = self.post_round("続きのニュース！\n" + H3_AGAIN + "\n" + ARTEMIS,
                                            now + 15 * 60)
        self.assertEqual(nxt["posted_stories"][0]["url"], "example.jp/news/h3")
        self.assertEqual(rc, 1)
        res = json.loads(out)
        self.assertEqual(res["status"], "refused")
        self.assertEqual(len(res["repeats"]), 1)
        self.assertEqual(len(self.fake.posted()), 1)  # nothing sent
        self.assertIsNotNone(Store().read().find(nxt["message_id"]))  # still open
        self.assertEqual(journal.traces()[-1]["outcome"],
                         "refused: repeats a story already posted")
        # Another story instead: sent.
        rc, _, err = run_cli("reply", nxt["message_id"], "続きのニュース！\n" + ARTEMIS)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(Store().read().state["news"]["stories"]), 2)

    def test_same_link_and_followup(self):
        now = time.time()
        self.post_round("宇宙ニュース！\n" + H3, now)
        relink = "・全然違う書き方の見出し <https://example.jp/news/h3/#top>"
        nxt, (rc, _, _) = self.post_round(relink, now + 15 * 60)
        self.assertEqual(rc, 1)
        rc, _, err = run_cli("reply", nxt["message_id"], "--followup", relink)
        self.assertEqual(rc, 0, err)

    def test_news_check(self):
        now = time.time()
        self.post_round("宇宙ニュース！\n" + H3, now)
        rc, out, _ = run_cli("news-check", "H3ロケット6号機の打ち上げ成功、みちびきが軌道へ")
        res = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertTrue(res["similar"])
        rc, out, _ = run_cli("news-check", "x", "--url", "http://example.jp/news/h3")
        self.assertTrue(json.loads(out)["posted_already"])
        rc, out, _ = run_cli("news-check", "アルテミス2の最終リハーサル")
        self.assertEqual(json.loads(out)["similar"], [])
        self.assertEqual(run_cli("news-check")[0], 2)

    def test_old_stories_are_forgotten(self):
        rec = {"stories": [{"at": 0, "text": "古い話", "url": "a.example"}]}
        news.remember_post(Store(), "new <https://b.example>")
        with Store().transaction() as tx:
            tx.state["news"]["stories"] = rec["stories"] + tx.state["news"]["stories"]
        news.remember_post(Store(), "more <https://c.example>")
        urls = [s["url"] for s in Store().read().state["news"]["stories"]]
        self.assertEqual(urls, ["b.example", "c.example"])
