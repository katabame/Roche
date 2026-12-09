"""Memory between wakes: channel recaps and notes about people."""
import json
import os
import stat
import time

from fakes import DM_CH, OTHER_ID, OWNER_ID, TRIGGER_CH, RocheTestCase, message
from test_core import run_cli
from test_features import queue
from test_reactions import set_config

from roche import config, hook, memory
from roche.store import Store

THIRD_ID = "900000000000000004"


def payload_item(mid):
    _, payload = hook.tick(wait=0)
    return [it for it in payload["items"] if it["message_id"] == mid][0]


class RecapTest(RocheTestCase):
    def test_recap_reaches_the_next_wake_in_that_channel_only(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "週末に引っ越すんだ")))
        hook.tick(wait=0)
        rc, out, err = run_cli("reply", a["message_id"], "手伝えることある？", "--recap",
                               "user03 が週末に引っ越す話。段ボールがまだ足りない")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["recap"], "kept")
        b = queue(self.fake.add(message(TRIGGER_CH, OWNER_ID, "何の話だっけ")))
        item = payload_item(b["message_id"])
        self.assertIn("引っ越す", item["recap"]["text"])
        self.assertEqual(item["recap"]["minutes_ago"], 0)
        dm = queue(self.fake.add(message(DM_CH, OWNER_ID, "やあ", guild_id=None)), is_dm=True)
        self.assertNotIn("recap", payload_item(dm["message_id"]))

    def test_recap_replaced_and_expires(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        memory.set_recap(Store().read().find(a["message_id"]), "古い流れ", now=time.time() - 8 * 86400)
        self.assertNotIn("recap", payload_item(a["message_id"]))  # older than 7 days
        run_cli("skip", a["message_id"], "reacted", "--recap", "新しい流れ")
        self.assertEqual(memory.read()["recaps"][TRIGGER_CH]["text"], "新しい流れ")

    def test_file_is_private(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        run_cli("skip", a["message_id"], "--recap", "流れ")
        self.assertEqual(stat.S_IMODE(os.stat(memory.path()).st_mode), 0o600)


class NotesTest(RocheTestCase):
    def test_notes_about_the_author_come_back(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "うちの猫がね")))
        rc, out, err = run_cli("reply", a["message_id"], "猫ちゃん！", "--note", "猫を飼っている",
                               "--note", "ミーちゃんと呼んでほしい")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(json.loads(out)["notes"]), 2)
        b = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "ただいま")))
        notes = payload_item(b["message_id"])["notes"][OTHER_ID]["notes"]
        self.assertEqual([n["text"] for n in notes], ["猫を飼っている", "ミーちゃんと呼んでほしい"])

    def test_note_about_others_only_if_in_the_conversation(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x", mentions=[OWNER_ID])))
        self.assertEqual(run_cli("skip", a["message_id"], "--note-about", OWNER_ID,
                                 "料理が得意")[0], 0)
        b = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "y")))
        rc, _, err = run_cli("skip", b["message_id"], "--note-about", THIRD_ID, "x")
        self.assertEqual(rc, 2)
        self.assertIn("not in this conversation", err)
        self.assertIsNotNone(Store().read().find(b["message_id"]))  # not skipped

    def test_dm_notes_stay_in_that_dm(self):
        dm = queue(self.fake.add(message(DM_CH, OWNER_ID, "実は転職するんだ", guild_id=None)),
                   is_dm=True)
        run_cli("reply", dm["message_id"], "そうなんだ", "--note", "転職を考えている（内緒）")
        server = queue(self.fake.add(message(TRIGGER_CH, OWNER_ID, "おはよう")))
        self.assertNotIn("notes", payload_item(server["message_id"]))
        dm2 = queue(self.fake.add(message(DM_CH, OWNER_ID, "続きだけど", guild_id=None)),
                    is_dm=True)
        self.assertIn("notes", payload_item(dm2["message_id"]))

    def test_limits_dedupe_and_secrets(self):
        set_config(memory_notes_max=2)
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        item = Store().read().find(a["message_id"])
        cfg = config.load()
        for t in ("一", "二", "二", "三"):
            memory.add_notes(cfg, item, [(OTHER_ID, t)])
        self.assertEqual([n["text"] for n in memory.read()["people"][OTHER_ID]["notes"]],
                         ["二", "三"])
        self.assertEqual(run_cli("skip", a["message_id"], "--note", "x" * 201)[0], 2)
        from fakes import TOKEN
        rc, _, err = run_cli("skip", a["message_id"], "--note", f"token {TOKEN}")
        self.assertEqual(rc, 2)
        self.assertNotIn(TOKEN, err)

    def test_off(self):
        set_config(memory=False)
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        self.assertEqual(run_cli("reply", a["message_id"], "y", "--recap", "z")[0], 2)
        self.assertEqual(self.fake.posted(), [])


class ForgetTest(RocheTestCase):
    def test_forget_me_and_owner_commands(self):
        a = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x", mentions=[OWNER_ID])))
        run_cli("skip", a["message_id"], "--note", "猫好き", "--note-about", OWNER_ID, "料理上手",
                "--recap", "流れ")
        shown = json.loads(run_cli("memory")[1])
        self.assertEqual({p["user_id"] for p in shown["people"]}, {OTHER_ID, OWNER_ID})
        b = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "私のこと忘れて")))
        rc, out, _ = run_cli("reply", b["message_id"], "わかった、忘れるね", "--forget-me")
        self.assertEqual(json.loads(out)["forgotten"], 1)
        people = memory.read()["people"]
        self.assertNotIn(OTHER_ID, people)
        self.assertIn(OWNER_ID, people)  # said in public, about someone else: kept
        nid = people[OWNER_ID]["notes"][0]["id"]
        self.assertEqual(run_cli("memory", "forget", "--user", OWNER_ID, "--note", nid)[0], 0)
        self.assertEqual(run_cli("memory", "forget", "--channel", TRIGGER_CH)[0], 0)
        self.assertEqual(memory.read(), {"recaps": {}, "people": {}, "events": []})

    def test_forget_me_takes_their_private_words_about_others(self):
        dm = queue(self.fake.add(message(DM_CH, OWNER_ID, "x", guild_id=None,
                                         mentions=[OTHER_ID])), is_dm=True)
        run_cli("skip", dm["message_id"], "--note-about", OTHER_ID, "持ち主の妹")
        self.assertEqual(memory.forget_person(OWNER_ID), 1)
        self.assertEqual(memory.read()["people"], {})

    def test_broken_file_is_set_aside(self):
        config.ensure_home()
        memory.path().write_text("{broken")
        self.assertEqual(memory.read(), {"recaps": {}, "people": {}, "events": []})
        self.assertTrue(list(config.home().glob("memory.bad-*")))
