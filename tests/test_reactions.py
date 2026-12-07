"""Reactions: the 👀 acknowledgement, reply --react and the policy."""
from __future__ import annotations

import asyncio
import json
import time
import urllib.parse

from fakes import (BOT_ID, GUILD_ID, OTHER_ID, TOKEN, TRIGGER_CH, RocheTestCase, message,
                   start_gateway)
from test_core import run_cli
from test_gateway import GUILD_CREATE, wait_for

from roche import config, gateway, hook, poller, reactions, rest, triggers
from roche.store import Store

EYES = urllib.parse.quote("👀")


def reaction_calls(fake, method=None):
    return [(r["method"], r["path"]) for r in fake.requests
            if "/reactions/" in r["path"] and (method is None or r["method"] == method)]


def set_config(**values):
    raw = json.loads(config.config_path().read_text())
    raw.update(values)
    config.save(raw)


class EmojiTest(RocheTestCase):
    def test_paths(self):
        self.assertEqual(reactions.emoji_path("👍"), urllib.parse.quote("👍"))
        self.assertEqual(reactions.emoji_path("<:roche:123456789>"), "roche:123456789")
        self.assertEqual(reactions.emoji_path("<a:dance:123456789>"), "dance:123456789")

    def test_config_validation(self):
        rc, _, err = run_cli("config", "set", "reactions", "always")
        self.assertEqual(rc, 2)
        self.assertEqual(run_cli("config", "set", "ack_reaction", "")[0], 0)
        self.assertEqual(config.load()["ack_reaction"], "")


class AckTest(RocheTestCase):
    def test_daemon_acks_a_trigger_at_once(self):
        trigger = message(TRIGGER_CH, OTHER_ID, "hello")

        async def main():
            async def handler(conn, path):
                await conn.send({"op": 10, "d": {"heartbeat_interval": 45000}})
                await conn.recv()
                await conn.send({"op": 0, "s": 1, "t": "READY", "d": {
                    "session_id": "s", "user": {"id": BOT_ID, "username": "roche"}}})
                await conn.send({"op": 0, "s": 2, "t": "GUILD_CREATE", "d": GUILD_CREATE})
                await conn.send({"op": 0, "s": 3, "t": "MESSAGE_CREATE", "d": trigger})
                await wait_for(lambda: reaction_calls(self.fake, "PUT"))
                gw.stop()
                await asyncio.sleep(0.3)

            server, url = await start_gateway(handler)
            gw = gateway.Gateway(config.load(), rest.Client(rest.TokenFileAuth(TOKEN)),
                                 Store(), TOKEN, gateway_url=url)
            await asyncio.wait_for(gw.run_forever(), 10)
            server.close()

        asyncio.run(main())
        self.assertEqual(reaction_calls(self.fake, "PUT"),
                         [("PUT", f"/channels/{TRIGGER_CH}/messages/{trigger['id']}"
                                  f"/reactions/{EYES}/@me")])

    def test_rest_poller_acks_too(self):
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        poller.poll(config.load(), client, Store())
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "hi"))
        poller.poll(config.load(), client, Store(), now=time.time())
        self.assertIn(("PUT", f"/channels/{TRIGGER_CH}/messages/{m['id']}"
                              f"/reactions/{EYES}/@me"), reaction_calls(self.fake))

    def test_no_ack_when_off(self):
        set_config(ack_reaction="")
        item = {"channel_id": TRIGGER_CH, "message_id": "123456789"}
        self.assertIsNone(reactions.acknowledge(config.load(), None, item))


class ReplyReactTest(RocheTestCase):
    def queue(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "I passed the exam!"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        return m

    def test_reply_with_reactions_reacts_after_sending(self):
        m = self.queue()
        rc, out, err = run_cli("reply", m["id"], "おめでとう！", "--react", "🎉",
                               "--react", "<:roche:123456789>")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["reactions"], ["🎉", "<:roche:123456789>"])
        kinds = [("post" if r["path"].endswith("/messages") else "react")
                 for r in self.fake.requests if r["method"] in ("POST", "PUT")
                 and r["path"].startswith(f"/channels/{TRIGGER_CH}/messages")]
        self.assertEqual(kinds, ["post", "react", "react"])
        self.assertIn(("PUT", f"/channels/{TRIGGER_CH}/messages/{m['id']}"
                              "/reactions/roche:123456789/@me"), reaction_calls(self.fake))
        self.assertEqual(reaction_calls(self.fake, "DELETE"), [])  # ack kept by default

    def test_ack_removed_when_asked(self):
        set_config(ack_remove=True)
        m = self.queue()
        self.assertEqual(run_cli("reply", m["id"], "ok")[0], 0)
        self.assertEqual(reaction_calls(self.fake, "DELETE"),
                         [("DELETE", f"/channels/{TRIGGER_CH}/messages/{m['id']}"
                                     f"/reactions/{EYES}/@me")])
        m2 = self.queue()
        run_cli("skip", m2["id"], "not for me")
        self.assertEqual(len(reaction_calls(self.fake, "DELETE")), 2)

    def test_too_many_reactions(self):
        m = self.queue()
        argv = ["reply", m["id"], "x"] + sum((["--react", e] for e in "🎉👍😊❤"), [])
        rc, _, err = run_cli(*argv)
        self.assertEqual(rc, 2)
        self.assertIn("at most 3", err)
        self.assertEqual(len(Store().read().queue), 1)

    def test_never_policy_refuses_reactions(self):
        set_config(reactions="never")
        m = self.queue()
        rc, _, err = run_cli("reply", m["id"], "x", "--react", "🎉")
        self.assertEqual(rc, 2)
        self.assertIn("turned off", err)
        self.assertEqual(run_cli("react", m["id"], "🎉")[0], 2)
        self.assertEqual(reaction_calls(self.fake, "PUT"), [])
        self.assertEqual(run_cli("reply", m["id"], "words only")[0], 0)

    def test_payload_tells_the_policy(self):
        set_config(reactions="often")
        self.queue()
        title, payload = hook.tick(wait=0)
        self.assertEqual(payload["reactions"], "often")
        self.assertEqual(payload["ack_reaction"], "👀")


class ArgumentOrderTest(RocheTestCase):
    """Text may come before, between or after the options (the WORKER.md
    examples put options first)."""

    def queue(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "テスト"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        return m

    def test_options_then_stdin(self):
        m = self.queue()
        rc, _, err = run_cli("reply", m["id"], "--react", "💜", "-",
                             stdin="テスト了解〜！ちゃんと届いてるよ💜\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"],
                         "テスト了解〜！ちゃんと届いてるよ💜")
        self.assertTrue(reaction_calls(self.fake, "PUT"))

    def test_options_then_words(self):
        m = self.queue()
        rc, _, err = run_cli("reply", m["id"], "--react", "💜", "テスト了解〜！", "-5度だって")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"], "テスト了解〜！ -5度だって")

    def test_words_around_options(self):
        m = self.queue()
        rc, _, err = run_cli("reply", m["id"], "前半", "--react", "🎉", "後半")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"], "前半 後半")

    def test_unknown_option_still_fails(self):
        m = self.queue()
        with self.assertRaises(SystemExit):
            run_cli("reply", m["id"], "--bogus", "x")
        self.assertEqual(self.fake.posted(), [])

    def test_react_after_reply(self):
        m = self.queue()
        self.assertEqual(run_cli("reply", m["id"], "届いてるよ")[0], 0)
        rc, _, err = run_cli("react", m["id"], "💜")
        self.assertEqual(rc, 0, err)
        self.assertIn(("PUT", f"/channels/{TRIGGER_CH}/messages/{m['id']}"
                              f"/reactions/{urllib.parse.quote('💜')}/@me"),
                      reaction_calls(self.fake))
        self.assertEqual(run_cli("react", "123456789", "💜")[0], 3)  # never a trigger

    def test_worker_md_heredoc_through_bash(self):
        """Exactly as WORKER.md shows it, through bin/roche and bash."""
        import os
        import subprocess
        from fakes import ROOT

        m = self.queue()
        script = (f"{ROOT}/bin/roche reply {m['id']} --react 💜 - <<'EOF'\n"
                  "テスト了解〜！ちゃんと届いてるよ\n"
                  "$HOME や `date` は展開されない\n"
                  "EOF\n")
        res = subprocess.run(["bash", "-c", script], env=dict(os.environ),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"],
                         "テスト了解〜！ちゃんと届いてるよ\n$HOME や `date` は展開されない")
        self.assertTrue(reaction_calls(self.fake, "PUT"))
