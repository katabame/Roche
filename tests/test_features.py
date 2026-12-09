"""0.7.0 features: merging, emoji, edit/delete, reminders, initiative,
daily report, /roche, polls."""

import asyncio
import datetime as dt
import json
import time
from unittest import mock

from fakes import (shown, BOT_ID, DM_CH, GENERAL, GUILD_ID, OTHER_ID, OWNER_ID, TOKEN, TRIGGER_CH,
                   RocheTestCase, message, start_gateway)
from test_core import cfg_with, run_cli
from test_gateway import GUILD_CREATE, wait_for
from test_reactions import set_config

from roche import (config, emojis, gateway, hook, initiative, journal, poller, reminders,
                   report, rest, slash, triggers)
from roche.store import Store

JST = dt.timezone(dt.timedelta(hours=9))


def queue(m, kind_channel=TRIGGER_CH, is_dm=False):
    return triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                           guild_id=None if is_dm else GUILD_ID, is_dm=is_dm)


def run_gateway(events, until, cfg=None, extra=None):
    """Run the daemon against a fake gateway that sends ``events`` after
    READY and GUILD_CREATE, until ``until()``; returns the Gateway."""
    holder = {}

    async def main():
        async def handler(conn, path):
            await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
            await conn.recv()
            await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                "session_id": "s", "user": {"id": BOT_ID, "username": "roche"},
                "application": {"id": BOT_ID}}})
            await conn.send({"op": 0, "s": 2, "t": "GUILD_CREATE", "d": {
                **GUILD_CREATE, "emojis": [{"id": "900000000000000090", "name": "roche_smile"}]}})
            for i, (t, d) in enumerate(events):
                await conn.send({"op": 0, "s": 3 + i, "t": t, "d": d})
            await wait_for(until, 8)
            holder["gw"].stop()
            await asyncio.sleep(0.3)

        server, url = await start_gateway(handler)
        gw = gateway.Gateway(cfg or config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                             Store(), TOKEN, gateway_url=url)
        holder["gw"] = gw
        await asyncio.wait_for(gw.run_forever(), 15)
        server.close()

    asyncio.run(main())
    return holder["gw"]


# -- 1. several messages, one answer ----------------------------------------------
class MergeTest(RocheTestCase):
    def test_messages_in_a_row_are_answered_once(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "ねえ")))
        b = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "今日さ")))
        c = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "ケーキ焼いたの")))
        other = queue(self.fake.add(message(TRIGGER_CH, OWNER_ID, "いいね")))
        _, payload = hook.tick(wait=0)
        ids = [it["message_id"] for it in payload["items"]]
        self.assertEqual(sorted(ids), sorted([c["message_id"], other["message_id"]]))
        mine = [it for it in payload["items"] if it["message_id"] == c["message_id"]][0]
        self.assertEqual([e["content"] for e in mine["earlier"]], ["ねえ", "今日さ"])
        self.assertEqual(run_cli("reply", a["message_id"], "x")[0], 3)  # folded away
        events = [r["event"] for r in journal.read() if r["message_id"] == b["message_id"]]
        self.assertEqual(events, ["queued", "merged"])

    def test_wait_while_the_person_is_typing(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "ねえ")))
        now = time.time()
        with Store().transaction() as tx:
            tx.state["typing"] = {f"{TRIGGER_CH}:{OTHER_ID}": now}
        self.assertIsNone(hook.tick(wait=0, now=now))  # held
        self.assertEqual(Store().read().queue[0]["lease_until"], 0)
        _, payload = hook.tick(wait=0, now=now + 11)  # stopped typing
        self.assertEqual(payload["items"][0]["message_id"], a["message_id"])

    def test_typing_holds_at_most_merge_hold_seconds(self):
        queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "ねえ")))
        start = Store().read().queue[0]["queued_at"]
        with Store().transaction() as tx:
            tx.state["typing"] = {f"{TRIGGER_CH}:{OTHER_ID}": start + 14}
        self.assertIsNone(hook.tick(wait=0, now=start + 14.5))
        self.assertIsNotNone(hook.tick(wait=0, now=start + 15.5))

    def test_off(self):
        set_config(merge_messages=False)
        queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "ねえ")))
        queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "今日さ")))
        _, payload = hook.tick(wait=0)
        self.assertEqual(payload["count"], 2)

    def test_daemon_records_typing_only_for_waiting_people(self):
        trigger = message(TRIGGER_CH, OTHER_ID, "ねえ")
        run_gateway([("TYPING_START", {"channel_id": GENERAL, "user_id": OWNER_ID}),
                     ("MESSAGE_CREATE", trigger),
                     ("TYPING_START", {"channel_id": TRIGGER_CH, "user_id": OTHER_ID})],
                    lambda: (Store().read().state.get("typing") or {}))
        typing = Store().read().state["typing"]
        self.assertIn(f"{TRIGGER_CH}:{OTHER_ID}", typing)
        self.assertNotIn(f"{GENERAL}:{OWNER_ID}", typing)  # nothing of theirs waits


# -- 3. custom emoji ---------------------------------------------------------------
class EmojiTest(RocheTestCase):
    def test_tags(self):
        self.assertEqual(emojis.tags([{"id": "1", "name": "a"}, {"id": "2", "name": "b",
                                                                 "animated": True},
                                      {"id": "3", "name": "c", "available": False}]),
                         ["<:a:1>", "<a:b:2>"])

    def test_daemon_keeps_them_and_the_payload_has_them(self):
        trigger = message(TRIGGER_CH, OTHER_ID, "絵文字ある？")
        run_gateway([("MESSAGE_CREATE", trigger),
                     ("GUILD_EMOJIS_UPDATE", {"guild_id": GUILD_ID, "emojis": [
                         {"id": "900000000000000090", "name": "roche_smile"},
                         {"id": "900000000000000092", "name": "new_one"}]})],
                    lambda: len((Store().read().state.get("emojis") or {}).get(GUILD_ID, [])) == 2)
        _, payload = hook.tick(wait=0)
        self.assertEqual(payload["emojis"][GUILD_ID],
                         ["<:roche_smile:900000000000000090>", "<:new_one:900000000000000092>"])

    def test_rest_poller_fetches_them(self):
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        poller.poll(config.load(), client, Store())
        self.assertEqual(Store().read().state["emojis"][GUILD_ID],
                         ["<:roche_smile:900000000000000090>", "<a:dance:900000000000000091>"])


# -- 4. edit / delete --------------------------------------------------------------
class EditDeleteTest(RocheTestCase):
    def test_edit_and_delete_own_message(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "明日何曜日？")))
        out = json.loads(run_cli("reply", m["message_id"], "水曜日だよ")[1])
        mine = out["message_ids"][0]
        rc, _, err = run_cli("edit", mine, "木曜日だった、ごめん！")
        self.assertEqual(rc, 0, err)
        msg = [x for x in self.fake.messages[TRIGGER_CH] if x["id"] == mine][0]
        self.assertEqual(msg["content"], "木曜日だった、ごめん！")
        self.assertEqual(run_cli("delete", mine)[0], 0)
        self.assertFalse([x for x in self.fake.messages[TRIGGER_CH] if x["id"] == mine])

    def test_never_someone_elses(self):
        theirs = self.fake.add(message(TRIGGER_CH, OTHER_ID, "消さないで"))
        self.assertEqual(run_cli("delete", theirs["id"])[0], 2)  # unknown: not Roche's
        rc, _, err = run_cli("delete", theirs["id"], "--channel", TRIGGER_CH)
        self.assertEqual(rc, 2)
        self.assertIn("only edits or deletes its own", err)
        self.assertTrue([x for x in self.fake.messages[TRIGGER_CH] if x["id"] == theirs["id"]])


# -- 5. reminders -----------------------------------------------------------------
class ReminderTest(RocheTestCase):
    def cfg(self):
        return cfg_with(timezone="+09:00")

    def test_parse_when(self):
        now = dt.datetime(2026, 12, 8, 23, 0, tzinfo=JST).timestamp()
        cfg = self.cfg()

        def at(text):
            return dt.datetime.fromtimestamp(reminders.parse_when(text, cfg, now), JST)

        self.assertEqual(reminders.parse_when("30m", cfg, now), now + 1800)
        self.assertEqual(reminders.parse_when("+2h", cfg, now), now + 7200)
        self.assertEqual(at("07:30").strftime("%m-%d %H:%M"), "12-09 07:30")  # passed today
        self.assertEqual(at("23:30").strftime("%m-%d %H:%M"), "12-08 23:30")
        self.assertEqual(at("明日 9:00").strftime("%m-%d %H:%M"), "12-09 09:00")
        self.assertEqual(at("tomorrow 21:00").strftime("%m-%d %H:%M"), "12-09 21:00")
        self.assertEqual(at("2026-12-24 18:00").strftime("%m-%d %H:%M"), "12-24 18:00")
        with self.assertRaises(reminders.ReminderError):
            reminders.parse_when("いつか", cfg, now)

    def test_set_with_a_reply_and_fire(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "30分後に教えて")))
        rc, out, err = run_cli("reply", m["message_id"], "まかせて！", "--remind", "30m",
                               "--remind-text", "30分たったよ〜")
        self.assertEqual(rc, 0, err)
        self.assertIn("reminder", json.loads(out))
        rem = Store().read().state["reminders"][0]
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        self.assertEqual(reminders.fire_due(client, Store(), now=rem["at"] - 1), [])
        self.assertEqual(reminders.fire_due(client, Store(), now=rem["at"] + 5), [f"{rem['id']} sent"])
        post = self.fake.posted()[-1]["body"]
        self.assertEqual(post["content"], f"<@{OTHER_ID}>")
        self.assertEqual(post["embeds"][0]["description"], "30分たったよ〜")
        self.assertEqual(post["allowed_mentions"], {"parse": [], "users": [OTHER_ID]})
        self.assertEqual(Store().read().state["reminders"], [])

    def test_late_and_gone_channel(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        rem = reminders.add(Store(), config.load(), Store().read().find(m["message_id"]),
                            "10m", "時間だよ")
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        reminders.fire_due(client, Store(), now=rem["at"] + 600)
        self.assertIn("（10分遅れ）", shown(self.fake.posted()[-1]["body"]))
        rem2 = reminders.add(Store(), config.load(), {**Store().read().find(m["message_id"]),
                                                      "channel_id": "900000000000009999"},
                             "10m", "x")
        self.assertEqual(reminders.fire_due(client, Store(), now=rem2["at"] + 1),
                         [f"{rem2['id']} dropped: HTTP 404"])

    def test_limits_list_and_cancel(self):
        set_config(reminders_max_per_user=2)
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        self.assertEqual(run_cli("remind", m["message_id"], "1h", "一つ目")[0], 0)
        self.assertEqual(run_cli("remind", m["message_id"], "2h", "二つ目")[0], 0)
        rc, _, err = run_cli("remind", m["message_id"], "3h", "三つ目")
        self.assertEqual(rc, 2)
        self.assertEqual(run_cli("remind", m["message_id"], "400d", "x")[0], 2)
        listed = json.loads(run_cli("reminders")[1])
        self.assertEqual([r["text"] for r in listed], ["一つ目", "二つ目"])
        self.assertEqual(run_cli("reminders", "--cancel", listed[0]["id"])[0], 0)
        self.assertEqual(len(json.loads(run_cli("reminders")[1])), 1)

    def test_bad_remind_refused_before_sending(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        rc, _, _ = run_cli("reply", m["message_id"], "ok", "--remind", "someday",
                           "--remind-text", "x")
        self.assertEqual(rc, 2)
        self.assertEqual(self.fake.posted(), [])

    def test_daemon_fires_them(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        rem = reminders.add(Store(), config.load(), Store().read().find(m["message_id"]),
                            "1m", "はい時間")
        with Store().transaction() as tx:
            tx.state["reminders"][0]["at"] = time.time() - 1
        with mock.patch.object(gateway, "REMINDER_CHECK", 0.1), \
                mock.patch.object(gateway.Gateway, "run_forever",
                                  lambda self: asyncio.sleep(1, result=0)):
            gateway.run(config.load())
        self.assertIn("はい時間", shown(self.fake.posted()[-1]["body"]))
        self.assertEqual(rem["id"][0], "r")


# -- 6. speaking first ---------------------------------------------------------------
class InitiativeTest(RocheTestCase):
    def setUp(self):
        super().setUp()
        set_config(initiative={"enabled": True, "channel_id": "", "quiet_hours": 3,
                               "from": "00:00", "to": "00:00", "max_per_day": 2},
                   timezone="+09:00")

    def quiet_for(self, hours, *, by_roche=False, opener=False):
        last = initiative.snowflake_at(time.time() - hours * 3600)
        with Store().transaction() as tx:
            tx.state["last_seen"][TRIGGER_CH] = last
            tx.remember_channel(TRIGGER_CH, "Home #roche", GUILD_ID)
            if by_roche:
                tx.remember_sent(TRIGGER_CH, [last])
        if opener:
            initiative.remember_opener(Store(), [last])

    def test_quiet_channel_gets_an_opener(self):
        self.quiet_for(4)
        _, payload = hook.tick(wait=0)
        item = payload["items"][0]
        self.assertEqual((item["kind"], item["channel_name"]), ("initiative", "Home #roche"))
        self.assertGreaterEqual(item["quiet_minutes"], 239)
        rc, out, err = run_cli("reply", item["message_id"], "みんな元気？")
        self.assertEqual(rc, 0, err)
        body = self.fake.posted()[-1]["body"]
        self.assertNotIn("message_reference", body)
        self.assertEqual(run_cli("react", item["message_id"], "👍")[0], 3)  # settled
        self.assertIsNone(hook.tick(wait=0))  # not again within quiet_hours

    def test_not_when_busy_or_roche_spoke_last_or_limit(self):
        self.quiet_for(1)
        self.assertIsNone(initiative.maybe_start(config.load(), Store()))
        self.quiet_for(5, by_roche=True, opener=True)  # an opener nobody answered
        self.assertIsNone(initiative.maybe_start(config.load(), Store()))
        set_config(initiative={"enabled": True, "channel_id": "", "quiet_hours": 3,
                               "from": "00:00", "to": "00:00", "max_per_day": 0})
        self.quiet_for(5)
        self.assertIsNone(initiative.maybe_start(config.load(), Store()))

    def test_after_roches_ordinary_reply(self):
        """In a channel where Roche answers everyone, its reply is the last
        message: that must not keep it from opening a new conversation."""
        self.quiet_for(4, by_roche=True)
        self.assertIsNotNone(initiative.maybe_start(config.load(), Store()))

    def test_no_second_opener_until_someone_answers(self):
        self.quiet_for(4)
        _, payload = hook.tick(wait=0)
        item = payload["items"][0]
        out = json.loads(run_cli("reply", item["message_id"], "誰かいる？")[1])
        opener = out["message_ids"][0]
        self.assertEqual(Store().read().state["initiative_sent"], [opener])
        later = time.time() + 4 * 3600
        with Store().transaction() as tx:  # hours later, still Roche's opener last
            tx.state["last_seen"][TRIGGER_CH] = opener
        self.assertIsNone(initiative.maybe_start(config.load(), Store(), now=later))
        with Store().transaction() as tx:  # someone answered, then it went quiet
            tx.state["last_seen"][TRIGGER_CH] = str(int(opener) + (1 << 22))
        self.assertIsNotNone(initiative.maybe_start(config.load(), Store(), now=later))

    def test_only_inside_the_hours(self):
        cfg = cfg_with(timezone="+09:00", initiative={
            "enabled": True, "channel_id": "", "quiet_hours": 3, "from": "09:00",
            "to": "22:00", "max_per_day": 2})
        self.assertFalse(initiative._in_window(
            cfg, dt.datetime(2026, 12, 8, 23, 30, tzinfo=JST).timestamp()))
        self.assertTrue(initiative._in_window(
            cfg, dt.datetime(2026, 12, 8, 12, 0, tzinfo=JST).timestamp()))

    def test_off_by_default(self):
        self.assertFalse(config.DEFAULTS["initiative"]["enabled"])


# -- 7. daily report ---------------------------------------------------------------
class ReportTest(RocheTestCase):
    def test_due_once_a_day_in_the_window(self):
        cfg = cfg_with(timezone="+09:00", daily_report={"enabled": True, "time": "22:00"})
        at = dt.datetime(2026, 12, 8, 22, 5, tzinfo=JST).timestamp()
        self.assertFalse(report.due(cfg, {}, at - 3600))
        self.assertTrue(report.due(cfg, {}, at))
        self.assertFalse(report.due(cfg, {"report": {"date": "2026-12-08"}}, at))
        self.assertFalse(report.due(cfg, {}, at + 4 * 3600))  # too late: skip the day

    def test_hook_starts_it_once(self):
        set_config(timezone="+09:00", daily_report={"enabled": True, "time": "00:00"})
        with mock.patch.object(report, "due", side_effect=[True, False]):
            hook.tick(wait=0)
            hook.tick(wait=0)
        reports = [c for c in self.spawn_cli.call_args_list if c.args[0] == "report"]
        self.assertEqual(reports, [mock.call("report", "--send", "--since-mark")])

    def test_text_and_send(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "やあ")))
        b = queue(self.fake.add(message(TRIGGER_CH, OWNER_ID, "ありがと")))
        hook.tick(wait=0)
        run_cli("reply", a["message_id"], "やあ！")
        run_cli("skip", b["message_id"], "reacted")
        text = report.build(config.load(), time.time() - 3600)
        for line in ("呼びかけ: 2件", "返信: 1件", "リアクションだけ: 1件", "見送り: 0件",
                     "取りこぼし: なし"):
            self.assertIn(line, text)
        rc, out, _ = run_cli("report", "--send")
        self.assertEqual(json.loads(out)["to"], [OWNER_ID])
        dm = [r for r in self.fake.posted() if r["path"] == f"/channels/{DM_CH}/messages"]
        self.assertIn("Roche の日報", dm[-1]["body"]["embeds"][0]["title"])


# -- 8. /roche ---------------------------------------------------------------------
def interaction(sub, **opts):
    return {"id": str(int(initiative.snowflake_at(time.time()))), "token": "tok-" + sub,
            "type": 2, "application_id": BOT_ID, "guild_id": GUILD_ID,
            "channel_id": TRIGGER_CH,
            "member": {"user": {"id": OTHER_ID, "username": "user03"}},
            "data": {"name": "roche", "options": [
                {"type": 1, "name": sub,
                 "options": [{"name": k, "value": v} for k, v in opts.items()]}]}}


class SlashTest(RocheTestCase):
    def callbacks(self):
        return [r for r in self.fake.requests if r["path"].endswith("/callback")]

    def test_registered_and_talk_is_answered_through_the_interaction(self):
        talk = interaction("talk", message="今日の天気は？")
        run_gateway([("INTERACTION_CREATE", talk)], lambda: Store().read().queue)
        self.assertEqual(self.fake.commands[GUILD_ID][0]["name"], "roche")
        self.assertEqual(self.callbacks()[0]["body"], {"type": 5})
        item = Store().read().queue[0]
        self.assertEqual((item["kind"], item["content"]), ("slash", "今日の天気は？"))
        _, payload = hook.tick(wait=0)
        self.assertNotIn("interaction_token", payload["items"][0])
        rc, out, err = run_cli("reply", item["message_id"], "晴れだよ☀️")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.interaction_messages["tok-talk"]["content"], "晴れだよ☀️")
        rc, _, _ = run_cli("reply", item["message_id"], "x", "--react", "👍")
        self.assertEqual(rc, 3)  # already answered

    def test_status_and_reminders_are_private(self):
        run_gateway([("INTERACTION_CREATE", interaction("status")),
                     ("INTERACTION_CREATE", interaction("reminders"))],
                    lambda: len(self.callbacks()) >= 2)
        bodies = [r["body"] for r in self.callbacks()]
        self.assertTrue(all(b["type"] == 4 and b["data"]["flags"] == 64 for b in bodies))
        self.assertIn("Roche の様子", shown(bodies[0]))
        self.assertIn("ありません", shown(bodies[1]))

    def test_expired_interaction_falls_back_to_a_mention(self):
        item = triggers.build_item({"id": interaction("talk")["id"], "channel_id": TRIGGER_CH,
                                    "author": {"id": OTHER_ID}, "content": "hi"},
                                   config.load(), "slash", channel_name="x",
                                   guild_id=GUILD_ID, now=time.time() - 20 * 60)
        item.update(interaction_token="old", application_id=BOT_ID)
        with Store().transaction() as tx:
            tx.enqueue(item)
        rc, _, err = run_cli("reply", item["message_id"], "遅くなってごめん")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"],
                         f"<@{OTHER_ID}> 遅くなってごめん")

    def test_skip_removes_thinking(self):
        item = triggers.build_item({"id": interaction("talk")["id"], "channel_id": TRIGGER_CH,
                                    "author": {"id": OTHER_ID}, "content": "hi"},
                                   config.load(), "slash", channel_name="x",
                                   guild_id=GUILD_ID, now=time.time())
        item.update(interaction_token="tok-x", application_id=BOT_ID)
        with Store().transaction() as tx:
            tx.enqueue(item)
        run_cli("skip", item["message_id"], "nothing to say")
        self.assertTrue([r for r in self.fake.requests if r["method"] == "DELETE"
                         and r["path"].endswith("/tok-x/messages/@original")])

    def test_cli_install(self):
        rc, out, _ = run_cli("slash", "install")
        self.assertEqual((rc, json.loads(out)["guilds"]), (0, [GUILD_ID]))


# -- 9. polls ----------------------------------------------------------------------
class PollTest(RocheTestCase):
    def test_reply_with_a_poll(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "どっちがいい？")))
        rc, out, err = run_cli("reply", m["message_id"], "投票にしよう！", "--poll", "どっちにする？",
                               "--option", "ケーキ", "--option", "プリン", "--poll-hours", "6")
        self.assertEqual(rc, 0, err)
        poll = self.fake.posted()[-1]["body"]["poll"]
        self.assertEqual(poll["question"]["text"], "どっちにする？")
        self.assertEqual([a["poll_media"]["text"] for a in poll["answers"]], ["ケーキ", "プリン"])
        self.assertEqual((poll["duration"], poll["allow_multiselect"]), (6, False))

    def test_poll_without_text_and_validation(self):
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        self.assertEqual(run_cli("reply", m["message_id"], "--poll", "Q", "--option", "a")[0], 2)
        self.assertEqual(run_cli("reply", m["message_id"], "--poll", "Q", "--option", "a",
                                 "--option", "b" * 56)[0], 2)
        self.assertEqual(self.fake.posted(), [])
        rc, _, err = run_cli("reply", m["message_id"], "--poll", "Q", "--option", "a",
                             "--option", "b")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"], "")
