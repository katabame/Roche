"""Presence: base / schedule / mood, the live update, `roche presence`, reply --presence."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from unittest import mock

from fakes import BOT_ID, GUILD_ID, OTHER_ID, TOKEN, TRIGGER_CH, RocheTestCase, message, \
    start_gateway
from test_core import cfg_with, run_cli
from test_reactions import set_config

from roche import config, gateway, hook, presence, rest, triggers
from roche.store import Store

NIGHT = [{"from": "23:00", "to": "07:00", "status": "idle", "activity": "すやすや…"},
         {"from": "12:00", "to": "13:00", "type": "playing", "activity": "お昼寝ゲーム"}]


def at(hour, minute=0):
    """An epoch second at this time of day in UTC+9."""
    return dt.datetime(2026, 12, 8, hour, minute, tzinfo=dt.timezone(dt.timedelta(hours=9))
                       ).timestamp()


class ModelTest(RocheTestCase):
    def cfg(self, **over):
        return cfg_with(presence_schedule=NIGHT, timezone="+09:00", **over)

    def test_schedule_runs_past_midnight(self):
        cfg = self.cfg()
        self.assertEqual(presence.scheduled(cfg, at(23, 30))["activity"], "すやすや…")
        self.assertEqual(presence.scheduled(cfg, at(3))["activity"], "すやすや…")
        self.assertIsNone(presence.scheduled(cfg, at(7)))  # "to" is exclusive
        self.assertEqual(presence.scheduled(cfg, at(12, 59))["type"], "playing")
        self.assertIsNone(presence.scheduled(cfg, at(18)))

    def test_named_timezone(self):
        cfg = cfg_with(presence_schedule=NIGHT, timezone="Asia/Tokyo")
        self.assertEqual(presence.scheduled(cfg, at(2))["activity"], "すやすや…")

    def test_mood_beats_schedule_beats_base_and_expires(self):
        cfg = self.cfg(presence={"status": "online", "activity": "庭にいるよ"})
        self.assertEqual(presence.effective(cfg, at(18)), (
            {"status": "online", "type": "custom", "activity": "庭にいるよ"}, "base"))
        self.assertEqual(presence.effective(cfg, at(2))[1], "schedule 23:00-07:00")
        presence.set_mood({"activity": "ケーキ焼いてる🍰"}, 3600, by="worker", now=at(1))
        shown, source = presence.effective(cfg, at(1, 30))
        self.assertEqual((shown["activity"], source), ("ケーキ焼いてる🍰", "mood"))
        self.assertEqual(presence.effective(cfg, at(2, 1))[1], "schedule 23:00-07:00")

    def test_payload_shapes(self):
        self.assertEqual(presence.payload({"activity": "やあ"})["activities"],
                         [{"name": "Custom Status", "type": 4, "state": "やあ"}])
        self.assertEqual(presence.payload({"activity": "雨の音", "type": "listening",
                                           "status": "dnd"}),
                         {"since": None, "activities": [{"name": "雨の音", "type": 2}],
                          "status": "dnd", "afk": False})
        self.assertEqual(presence.payload({})["activities"], [])

    def test_validation(self):
        bad = [{"from": "25:00", "to": "07:00"}, {"from": "01:00", "to": "02:00",
                                                  "type": "streaming"}, "x"]
        errors = config.validate(cfg_with(presence_schedule=bad))
        self.assertEqual(len(errors), 3, errors)
        self.assertTrue(config.validate(cfg_with(timezone="Mars/Base")))
        self.assertTrue(config.validate(cfg_with(presence={"activity": "x" * 129})))
        self.assertFalse(config.validate(cfg_with(timezone="-03:30")))

    def test_config_set_schedule_keeps_objects(self):
        rc, _, err = run_cli("config", "set", "presence_schedule", json.dumps(NIGHT))
        self.assertEqual(rc, 0, err)
        self.assertEqual(config.load()["presence_schedule"][0]["activity"], "すやすや…")


class CommandTest(RocheTestCase):
    def test_set_base_and_mood_and_clear(self):
        rc, out, _ = run_cli("presence", "ケーキ焼いてる🍰", "--status", "idle")
        self.assertEqual(rc, 0)
        self.assertEqual(config.load()["presence"],
                         {"status": "idle", "type": "custom", "activity": "ケーキ焼いてる🍰"})
        rc, out, _ = run_cli("presence", "雨の音", "--type", "listening", "--for", "30m")
        res = json.loads(out)
        self.assertEqual((res["source"], res["now"]), ("mood", "idle, Listening to 雨の音"))
        self.assertEqual(config.load()["presence"]["activity"], "ケーキ焼いてる🍰")
        mood = presence.read_mood()
        self.assertAlmostEqual(mood["until"] - time.time(), 1800, delta=5)
        run_cli("presence", "--clear-mood")
        self.assertIsNone(presence.read_mood())
        run_cli("presence", "--status", "dnd")  # keeps the text
        self.assertEqual(config.load()["presence"]["activity"], "ケーキ焼いてる🍰")
        run_cli("presence", "")  # clears the text
        self.assertEqual(config.load()["presence"]["activity"], "")

    def test_bad_duration(self):
        self.assertEqual(run_cli("presence", "x", "--for", "soon")[0], 2)


class ReplyPresenceTest(RocheTestCase):
    def queue(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "ケーキ焼いたよ"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        return m

    def test_reply_sets_a_mood_once_per_gap(self):
        m = self.queue()
        rc, out, err = run_cli("reply", m["id"], "--presence", "ケーキの余韻🍰", "-",
                               stdin="おいしそう！\n")
        self.assertEqual(rc, 0, err)
        res = json.loads(out)
        self.assertEqual(res["presence"], "online, ケーキの余韻🍰")
        self.assertEqual(presence.read_mood()["by"], "worker")
        self.assertAlmostEqual(presence.read_mood()["until"] - time.time(), 7200, delta=5)
        m2 = self.queue()
        rc, out, _ = run_cli("reply", m2["id"], "また？", "--presence", "ケーキ2個目")
        self.assertEqual(rc, 0)
        self.assertIn("presence_skipped", json.loads(out))
        self.assertEqual(presence.read_mood()["activity"], "ケーキの余韻🍰")

    def test_never_refuses_before_sending(self):
        set_config(presence_mood="never")
        m = self.queue()
        rc, _, err = run_cli("reply", m["id"], "x", "--presence", "y")
        self.assertEqual(rc, 2)
        self.assertIn("turned off", err)
        self.assertEqual(self.fake.posted(), [])

    def test_payload_tells_the_worker(self):
        set_config(presence={"status": "online", "activity": "庭にいるよ", "type": "custom"})
        self.queue()
        _, payload = hook.tick(wait=0)
        self.assertEqual(payload["presence_mood"], "sometimes")
        self.assertEqual(payload["presence_now"], "online, 庭にいるよ (base)")


class LiveUpdateTest(RocheTestCase):
    def test_daemon_identifies_with_and_then_updates_presence(self):
        set_config(presence={"status": "idle", "activity": "庭にいるよ", "type": "custom"})
        sent = []

        async def main():
            async def handler(conn, path):
                await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
                sent.append(await conn.recv())
                await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                    "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}})
                await asyncio.to_thread(presence.set_mood, {"activity": "雨の音",
                                                            "type": "listening"},
                                        600, by="user")
                while True:
                    msg = await conn.recv()
                    if msg.get("op") == 3:
                        sent.append(msg)
                        break
                gw.stop()
                await asyncio.sleep(0.3)

            server, url = await start_gateway(handler)
            gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                                 Store(), TOKEN, gateway_url=url)
            with mock.patch.object(gateway, "PRESENCE_CHECK", 0.1), \
                    mock.patch.object(gateway, "PRESENCE_MIN_GAP", 0.0):
                await asyncio.wait_for(gw.run_forever(), 10)
            server.close()

        asyncio.run(main())
        self.assertEqual(sent[0]["d"]["presence"]["status"], "idle")
        self.assertEqual(sent[0]["d"]["presence"]["activities"][0]["state"], "庭にいるよ")
        self.assertEqual(sent[1]["d"]["activities"], [{"name": "雨の音", "type": 2}])
        self.assertEqual(sent[1]["d"]["status"], "online")
        st = json.loads(gateway.status_path().read_text())
        self.assertEqual(st["presence"]["source"], "mood")


class PoolTest(RocheTestCase):
    POOL = ["のんびり中", {"activity": "雨の音", "type": "listening"}, "お庭にいるよ"]

    def cfg(self, **over):
        return cfg_with(presence_pool=self.POOL, presence_pool_minutes=60,
                        presence_schedule=NIGHT, timezone="+09:00", **over)

    def test_empty_status_gets_a_pool_line_that_rotates(self):
        cfg = self.cfg()
        seen = [presence.effective(cfg, at(15) + h * 3600) for h in range(3)]
        self.assertEqual({p["activity"] for p, _ in seen}, {"のんびり中", "雨の音", "お庭にいるよ"})
        self.assertTrue(all(src == "base + pool" for _, src in seen))
        listening = [p for p, _ in seen if p["activity"] == "雨の音"][0]
        self.assertEqual(listening["type"], "listening")
        # same line throughout the hour
        self.assertEqual(presence.effective(cfg, at(15, 1))[0],
                         presence.effective(cfg, at(15, 59))[0])

    def test_text_set_anywhere_wins_and_status_is_kept(self):
        cfg = self.cfg(presence={"status": "online", "activity": "庭にいるよ"})
        self.assertEqual(presence.effective(cfg, at(15)), (
            {"status": "online", "type": "custom", "activity": "庭にいるよ"}, "base"))
        self.assertEqual(presence.effective(cfg, at(2))[0]["activity"], "すやすや…")
        slot_without_text = cfg_with(presence_pool=["のんびり中"], timezone="+09:00",
                                     presence_schedule=[{"from": "00:00", "to": "06:00",
                                                         "status": "idle"}])
        p, src = presence.effective(slot_without_text, at(3))
        self.assertEqual((p["status"], p["activity"], src),
                         ("idle", "のんびり中", "schedule 00:00-06:00 + pool"))

    def test_off_and_empty_pool(self):
        self.assertEqual(presence.effective(self.cfg(presence_always=False), at(15))[0]["activity"], "")
        self.assertEqual(presence.effective(cfg_with(presence_pool=[]), at(15))[0]["activity"], "")

    def test_validation(self):
        self.assertTrue(config.validate(cfg_with(presence_pool=[{"activity": "x", "type": "streaming"}])))
        self.assertTrue(config.validate(cfg_with(presence_pool=["x" * 129])))
        self.assertTrue(config.validate(cfg_with(presence_pool_minutes=1)))
        self.assertFalse(config.validate(cfg_with(presence_pool=self.POOL)))


class ActivityFlagTest(RocheTestCase):
    def test_presence_flags(self):
        run_cli("presence", "--watching", "夕焼け")
        self.assertEqual(config.load()["presence"],
                         {"status": "online", "type": "watching", "activity": "夕焼け"})
        rc, out, _ = run_cli("presence", "--listening", "雨の音", "--for", "1h")
        self.assertEqual(json.loads(out)["now"], "online, Listening to 雨の音")
        self.assertEqual(run_cli("presence", "--playing", "a", "--watching", "b")[0], 2)
        self.assertEqual(run_cli("presence", "text", "--playing", "b")[0], 2)

    def test_reply_flags(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "この曲いいよ"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        rc, out, err = run_cli("reply", m["id"], "--listening", "おすすめされた曲", "-",
                               stdin="聴いてみるね！\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["presence"], "online, Listening to おすすめされた曲")
        self.assertEqual(presence.read_mood()["type"], "listening")
        self.assertEqual(self.fake.posted()[-1]["body"]["content"], "聴いてみるね！")

    def test_reply_two_activities_refused_before_sending(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "x"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        rc, _, _ = run_cli("reply", m["id"], "y", "--presence", "a", "--playing", "b")
        self.assertEqual(rc, 2)
        self.assertEqual(self.fake.posted(), [])

    def test_default_pool_mixes_activities(self):
        kinds = {(x.get("type") if isinstance(x, dict) else "custom")
                 for x in config.DEFAULTS["presence_pool"]}
        self.assertEqual(kinds, {"custom", "listening", "playing", "watching"})
        self.assertFalse(config.validate(config.load()))
