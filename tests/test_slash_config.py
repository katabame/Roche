"""/roche-config: the owners change settings from Discord."""
import json
import time

from fakes import GUILD_ID, OTHER_ID, OWNER_ID, TRIGGER_CH, GENERAL, RocheTestCase, message
from test_core import run_cli
from test_features import run_gateway
from test_reactions import set_config

from roche import config, initiative, journal, presence, slash, slash_config
from roche.store import Store


def cfg_interaction(sub, user=OWNER_ID, **opts):
    return {"id": initiative.snowflake_at(time.time()), "token": f"tok-{sub}-{user[-2:]}",
            "type": 2, "application_id": "1", "guild_id": GUILD_ID, "channel_id": TRIGGER_CH,
            "member": {"user": {"id": user, "username": "u"}},
            "data": {"name": "roche-config", "options": [
                {"type": 1, "name": sub,
                 "options": [{"name": k, "value": v} for k, v in opts.items()]}]}}


class SlashConfigTest(RocheTestCase):
    def answers(self):
        return [r["body"]["data"]["content"] for r in self.fake.requests
                if r["path"].endswith("/callback")]

    def test_both_commands_are_registered_and_fit_discord_limits(self):
        run_gateway([], lambda: GUILD_ID in self.fake.commands)
        names = [c["name"] for c in self.fake.commands[GUILD_ID]]
        self.assertEqual(names, ["roche", "roche-config"])
        cmd = slash_config.COMMAND
        self.assertEqual(cmd["default_member_permissions"], "0")
        for sub in cmd["options"]:
            for o in sub.get("options") or []:
                self.assertLessEqual(len(o.get("choices") or []), 25)
                for c in o.get("choices") or []:
                    self.assertLessEqual(len(c["name"]), 100)
        for key in slash_config.SETTING_NAMES:  # every setting exists
            slash_config._get(config.DEFAULTS, key)
        self.assertNotIn("owner_ids", slash_config.SETTING_NAMES)
        self.assertFalse(any(k.startswith(("mode", "auth", "guild_ids", "slash_commands"))
                             for k in slash_config.SETTING_NAMES))

    def test_owner_changes_a_setting_and_the_daemon_uses_it(self):
        set_config(trigger_channel_ids=[TRIGGER_CH])
        later = message(GENERAL, OTHER_ID, "こっちでも話せる？")
        gw = run_gateway(
            [("INTERACTION_CREATE", cfg_interaction("set", setting="trigger_channel_ids",
                                                    value=f"{TRIGGER_CH},{GENERAL}")),
             ("MESSAGE_CREATE", later)],
            lambda: Store().read().queue)
        self.assertEqual(config.load()["trigger_channel_ids"], [TRIGGER_CH, GENERAL])
        self.assertIn(GENERAL, gw.cfg["trigger_channel_ids"])  # reloaded, no restart
        self.assertEqual(Store().read().queue[0]["message_id"], later["id"])
        body = [r["body"] for r in self.fake.requests if r["path"].endswith("/callback")][0]
        self.assertEqual(body["data"]["flags"], slash.EPHEMERAL)
        self.assertIn("✅", body["data"]["content"])
        self.assertEqual(journal.read()[0]["event"], "config-set")

    def test_others_are_refused(self):
        run_gateway([("INTERACTION_CREATE",
                      cfg_interaction("set", user=OTHER_ID, setting="reactions", value="never"))],
                    lambda: self.answers())
        self.assertIn("持ち主だけ", self.answers()[0])
        self.assertEqual(config.load()["reactions"], "sometimes")

    def test_bad_values_unknown_settings_and_reset(self):
        cfg = config.load()
        user = {"id": OWNER_ID}
        self.assertIn("⚠️", slash_config.handle(cfg, "set", {"setting": "reactions",
                                                             "value": "always"}, user))
        self.assertEqual(config.load()["reactions"], "sometimes")
        self.assertIn("変えられません", slash_config.handle(
            cfg, "set", {"setting": "owner_ids", "value": OTHER_ID}, user))
        self.assertEqual(config.load()["owner_ids"], [OWNER_ID])
        slash_config.handle(cfg, "set", {"setting": "initiative.enabled", "value": "true"}, user)
        self.assertTrue(config.load()["initiative"]["enabled"])
        self.assertEqual(config.load()["initiative"]["quiet_hours"], 3)  # the rest kept
        slash_config.handle(cfg, "reset", {"setting": "initiative.enabled"}, user)
        self.assertFalse(config.load()["initiative"]["enabled"])
        text = slash_config.handle(config.load(), "show", {}, user)
        self.assertIn("`reactions`: sometimes", text)

    def test_presence(self):
        user = {"id": OWNER_ID}
        text = slash_config.handle(config.load(), "presence",
                                   {"text": "雨の音", "type": "listening", "for": "2h"}, user)
        self.assertIn("Listening to 雨の音", text)
        self.assertEqual(presence.read_mood()["activity"], "雨の音")
        slash_config.handle(config.load(), "presence", {"clear": True}, user)
        self.assertIsNone(presence.read_mood())
        slash_config.handle(config.load(), "presence", {"text": "お昼寝中", "status": "idle"}, user)
        self.assertEqual(config.load()["presence"],
                         {"activity": "お昼寝中", "type": "custom", "status": "idle"})
        self.assertIn("⚠️", slash_config.handle(config.load(), "presence",
                                                {"text": "x", "for": "soon"}, user))

    def test_cli_change_is_picked_up_without_restart(self):
        rc, out, _ = run_cli("config", "set", "reactions", "often")
        self.assertEqual(rc, 0)
        self.assertNotIn("roche restart", out)
