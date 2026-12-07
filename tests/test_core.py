"""Triggers, store, message splitting, the CLI and the REST poller."""
from __future__ import annotations

import io
import json
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from fakes import (BOT_ID, DM_CH, GENERAL, GUILD_ID, OTHER_ID, OWNER_ID, TOKEN,
                   TRIGGER_CH, RocheTestCase, message)

from roche import cli, config, poller, rest, triggers
from roche.store import Store


def run_cli(*argv, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), \
            mock.patch("sys.stdin", io.StringIO(stdin or "")):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def cfg_with(**over):
    base = config._merge(config.DEFAULTS, {"bot_user_id": BOT_ID, "owner_ids": [OWNER_ID],
                                           "trigger_channel_ids": [TRIGGER_CH]})
    return config.Config(config._merge(base, over))


class ClassifyTest(unittest.TestCase):
    def k(self, msg, cfg=None, **kw):
        kw.setdefault("is_dm", False)
        kw.setdefault("guild_id", GUILD_ID)
        return triggers.classify(msg, cfg or cfg_with(), BOT_ID, **kw)

    def test_mention(self):
        self.assertEqual(self.k(message(GENERAL, OTHER_ID, "hi <@%s>" % BOT_ID,
                                        mentions=[BOT_ID])), "mention")

    def test_reply_to_bot(self):
        ref = message(GENERAL, BOT_ID, "earlier", bot=True)
        self.assertEqual(self.k(message(GENERAL, OTHER_ID, "and?", ref=ref)), "reply")

    def test_reply_to_someone_else_is_ignored(self):
        ref = message(GENERAL, OWNER_ID, "earlier")
        self.assertIsNone(self.k(message(GENERAL, OTHER_ID, "and?", ref=ref)))

    def test_trigger_channel_and_threads_in_it(self):
        self.assertEqual(self.k(message(TRIGGER_CH, OTHER_ID, "hello")), "channel")
        self.assertEqual(self.k(message("123456789", OTHER_ID, "x"), parent_id=TRIGGER_CH),
                         "channel")
        self.assertIsNone(self.k(message(GENERAL, OTHER_ID, "hello")))

    def test_dm_policy(self):
        dm_owner = message(DM_CH, OWNER_ID, "hey", guild_id=None)
        dm_other = message(DM_CH, OTHER_ID, "hey", guild_id=None)
        self.assertEqual(self.k(dm_owner, is_dm=True, guild_id=None), "dm")
        self.assertIsNone(self.k(dm_other, is_dm=True, guild_id=None))
        everyone = cfg_with(triggers={"dm": "all"})
        self.assertEqual(self.k(dm_other, everyone, is_dm=True, guild_id=None), "dm")
        off = cfg_with(triggers={"dm": "off"})
        self.assertIsNone(self.k(dm_owner, off, is_dm=True, guild_id=None))

    def test_bots_self_and_webhooks_never_trigger(self):
        self.assertIsNone(self.k(message(TRIGGER_CH, BOT_ID, "me", bot=True)))
        self.assertIsNone(self.k(message(TRIGGER_CH, OTHER_ID, "bot", bot=True,
                                         mentions=[BOT_ID])))
        hook = message(TRIGGER_CH, OTHER_ID, "hook")
        hook["webhook_id"] = "1234567"
        self.assertIsNone(self.k(hook))

    def test_guild_allowlist(self):
        cfg = cfg_with(guild_ids=["123456789"])
        self.assertIsNone(self.k(message(TRIGGER_CH, OTHER_ID, "hi"), cfg))

    def test_toggles(self):
        cfg = cfg_with(triggers={"mention": False, "channel": False})
        self.assertIsNone(self.k(message(GENERAL, OTHER_ID, "<@%s>" % BOT_ID,
                                         mentions=[BOT_ID]), cfg))
        self.assertIsNone(self.k(message(TRIGGER_CH, OTHER_ID, "hi"), cfg))


class StoreTest(RocheTestCase):
    def test_ingest_dedup_lease_and_settle(self):
        cfg = config.load()
        store = Store()
        m = message(TRIGGER_CH, OTHER_ID, "hello")
        kw = dict(channel_name="Home #roche", guild_id=GUILD_ID, is_dm=False)
        item = triggers.ingest(store, cfg, BOT_ID, m, **kw)
        self.assertEqual(item["kind"], "channel")
        self.assertIsNone(triggers.ingest(store, cfg, BOT_ID, m, **kw))  # duplicate
        now = time.time()
        with store.transaction() as tx:
            self.assertEqual(len(tx.lease_open(600, now)), 1)
            self.assertEqual(tx.lease_open(600, now + 1), [])        # leased
            self.assertEqual(len(tx.lease_open(600, now + 601)), 1)  # lease ran out
            tx.settle(m["id"])
        self.assertIsNone(triggers.ingest(store, cfg, BOT_ID, m, **kw))  # handled
        self.assertEqual(store.read().state["last_seen"][TRIGGER_CH], m["id"])

    def test_old_messages_are_not_queued(self):
        cfg = config.load()
        m = message(TRIGGER_CH, OTHER_ID, "old")
        m["timestamp"] = "2020-01-01T00:00:00+00:00"
        self.assertIsNone(triggers.ingest(Store(), cfg, BOT_ID, m, channel_name="x",
                                          guild_id=GUILD_ID, is_dm=False))

    def test_stale_items_dropped(self):
        store = Store()
        with store.transaction() as tx:
            tx.enqueue({"message_id": "123456789", "queued_at": 0})
            self.assertEqual(len(tx.drop_stale(3600, time.time())), 1)
            self.assertEqual(tx.queue, [])
            self.assertIn("123456789", tx.state["handled"])


class SplitTest(unittest.TestCase):
    def test_short(self):
        self.assertEqual(cli.split_message("hi", 4), ["hi"])

    def test_long_splits_on_newlines_and_caps_parts(self):
        text = "\n".join(["x" * 1500] * 6)
        parts = cli.split_message(text, 4)
        self.assertEqual(len(parts), 4)
        self.assertTrue(all(len(p) <= 2000 for p in parts))
        self.assertTrue(parts[-1].endswith("…"))


class ConfigTest(RocheTestCase):
    def test_set_values(self):
        rc, out, _ = run_cli("config", "set", "trigger_channel_ids", "123456789,987654321")
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load()["trigger_channel_ids"], ["123456789", "987654321"])
        run_cli("config", "set", "triggers.dm", "all")
        self.assertEqual(config.load()["triggers"]["dm"], "all")
        rc, _, err = run_cli("config", "set", "triggers.dm", "everyone")
        self.assertEqual(rc, 2)
        rc, _, err = run_cli("config", "set", "nope", "1")
        self.assertEqual(rc, 2)

    def test_gateway_needs_token_file(self):
        rc, _, err = run_cli("config", "set", "auth", "vault")
        self.assertEqual(rc, 2)
        self.assertIn("gateway mode needs auth token-file", err)


class ReplyTest(RocheTestCase):
    def queue_trigger(self, content="hello", channel=TRIGGER_CH):
        m = self.fake.add(message(channel, OTHER_ID, content))
        item = triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                               guild_id=GUILD_ID, is_dm=False)
        self.assertIsNotNone(item)
        return m

    def test_reply_threads_under_the_trigger_once(self):
        m = self.queue_trigger()
        rc, out, err = run_cli("reply", m["id"], "-", stdin="やあ、こんにちは！\n")
        self.assertEqual(rc, 0, err)
        body = self.fake.posted()[-1]["body"]
        self.assertEqual(body["content"], "やあ、こんにちは！")
        self.assertEqual(body["message_reference"]["message_id"], m["id"])
        self.assertEqual(body["allowed_mentions"], {"parse": ["users"], "replied_user": True})
        self.assertTrue(body["enforce_nonce"])
        self.assertEqual(Store().read().queue, [])
        rc, _, err = run_cli("reply", m["id"], "again")
        self.assertEqual(rc, 3)
        self.assertIn("already answered", err)
        self.assertEqual(len(self.fake.posted()), 1)

    def test_reply_refuses_token(self):
        m = self.queue_trigger()
        rc, _, err = run_cli("reply", m["id"], "my token is", TOKEN)
        self.assertEqual(rc, 2)
        self.assertIn("refused", err)
        rc, _, err = run_cli("reply", m["id"], "reversed", TOKEN[::-1])
        self.assertEqual(rc, 2)
        self.assertEqual(self.fake.posted(), [])
        self.assertEqual(len(Store().read().queue), 1)

    def test_context_typing_react_skip(self):
        self.fake.add(message(TRIGGER_CH, OWNER_ID, "before"))
        m = self.queue_trigger()
        rc, out, _ = run_cli("context", m["id"])
        rows = json.loads(out)
        self.assertEqual([r["content"] for r in rows], ["before"])
        self.assertEqual(run_cli("typing", m["id"])[0], 0)
        self.assertEqual(run_cli("react", m["id"], "👍")[0], 0)
        self.assertTrue(any("/reactions/" in r["path"] for r in self.fake.requests))
        rc, out, _ = run_cli("skip", m["id"], "not for me")
        self.assertEqual(json.loads(out)["status"], "skipped")
        self.assertEqual(run_cli("reply", m["id"], "x")[0], 3)

    def test_unknown_item(self):
        self.assertEqual(run_cli("reply", "123456789", "x")[0], 3)


class ConnectTest(RocheTestCase):
    def test_connect_saves_token_and_owner(self):
        import os
        from pathlib import Path
        config.token_path().unlink()
        config.save({"mode": "gateway"})
        self.fake.app_flags = 0
        incoming = Path(self.tmp) / "incoming"
        incoming.write_text("Bot " + TOKEN + "\n")
        rc, out, _ = run_cli("connect", "--token-file", str(incoming))
        self.assertEqual(rc, 0, out)
        self.assertFalse(incoming.exists())
        self.assertEqual(config.token_path().read_text().strip(), TOKEN)
        self.assertEqual(os.stat(config.token_path()).st_mode & 0o777, 0o600)
        cfg = config.load()
        self.assertEqual(cfg["owner_ids"], [OWNER_ID])
        self.assertEqual(cfg["bot_user_id"], BOT_ID)
        self.assertTrue(self.fake.app_flags & (1 << 19))  # intent turned on
        self.assertIn("INVITE: https://discord.com/oauth2/authorize?client_id=", out)
        self.assertNotIn(TOKEN, out)

    def test_wrong_token(self):
        from pathlib import Path
        incoming = Path(self.tmp) / "incoming"
        incoming.write_text("not-the-token")
        rc, out, _ = run_cli("connect", "--token-file", str(incoming))
        self.assertEqual(rc, 2)
        self.assertIn("PROBLEM", out)
        self.assertEqual(config.token_path().read_text().strip(), TOKEN)  # untouched


class PollerTest(RocheTestCase):
    mode = "rest"

    def client(self):
        return rest.Client(rest.TokenFileAuth(TOKEN))

    def test_poll_init_then_new_triggers(self):
        cfg, store = config.load(), Store()
        self.fake.add(message(GENERAL, OTHER_ID, "<@%s> old" % BOT_ID, mentions=[BOT_ID]))
        stats = poller.poll(cfg, self.client(), store, init=True)
        self.assertEqual(stats["queued"], 0)
        self.assertIn(DM_CH, store.read().state["dm_channels"])

        mention = self.fake.add(message(GENERAL, OTHER_ID, "<@%s> hi" % BOT_ID,
                                        mentions=[BOT_ID]))
        chatter = self.fake.add(message(GENERAL, OTHER_ID, "just chatting"))
        in_trigger = self.fake.add(message(TRIGGER_CH, OTHER_ID, "anyone?"))
        dm = self.fake.add(message(DM_CH, OWNER_ID, "psst", guild_id=None))
        stats = poller.poll(cfg, self.client(), store)
        queued = {it["message_id"]: it["kind"] for it in store.read().queue}
        self.assertEqual(queued, {mention["id"]: "mention", in_trigger["id"]: "channel",
                                  dm["id"]: "dm"})
        self.assertNotIn(chatter["id"], queued)
        dm_item = store.read().find(dm["id"])
        self.assertTrue(dm_item["from_owner"])
        self.assertEqual(dm_item["channel_name"], "DM with owner")

        before = len(self.fake.requests)
        poller.poll(cfg, self.client(), store)  # nothing new: no channel fetches
        fetched = [r for r in self.fake.requests[before:]
                   if r["path"] in (f"/channels/{GENERAL}/messages",
                                    f"/channels/{TRIGGER_CH}/messages")]
        self.assertEqual(fetched, [])
        self.assertEqual(stats["errors"], [])


if __name__ == "__main__":
    unittest.main()
