"""Embeds for what Roche itself sends."""
import time

from fakes import OTHER_ID, TOKEN, TRIGGER_CH, RocheTestCase, message, shown
from test_core import cfg_with
from test_features import queue

from roche import config, embeds, reminders, report, rest
from roche.store import Store


class EmbedTest(RocheTestCase):
    def test_limits(self):
        e = embeds.make("t" * 300, "d" * 5000,
                        fields=[embeds.field("n", "v" * 2000) for _ in range(30)],
                        footer="f" * 3000)
        self.assertEqual(len(e["title"]), embeds.TITLE)
        self.assertEqual(len(e["fields"]), embeds.FIELDS)
        self.assertTrue(all(len(f["value"]) <= embeds.FIELD_VALUE for f in e["fields"]))
        self.assertLessEqual(len(e["footer"]["text"]), embeds.FOOTER)
        self.assertEqual(embeds.field("x", "")["value"], "-")  # Discord refuses empty values

    def test_text_form(self):
        e = embeds.make("題", "本文", fields=[embeds.field("項目", "値")], footer="足")
        self.assertEqual(embeds.to_text(e), "題\n本文\n・項目: 値\n足")

    def test_falls_back_to_text_without_embed_links(self):
        self.fake.no_embeds = True
        m = queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "x")))
        reminders.add(Store(), config.load(), Store().read().find(m["message_id"]), "1m",
                      "時間だよ")
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        self.assertEqual(len(reminders.fire_due(client, Store(), now=time.time() + 120)), 1)
        body = self.fake.posted()[-1]["body"]
        self.assertNotIn("embeds", body)
        self.assertTrue(body["content"].startswith(f"<@{OTHER_ID}>\n"))
        self.assertIn("時間だよ", body["content"])
        self.assertEqual(body["allowed_mentions"], {"parse": [], "users": [OTHER_ID]})

    def test_other_errors_are_not_retried_as_text(self):
        self.fake.forbid_status = 500
        client = rest.Client(rest.TokenFileAuth(TOKEN))
        with self.assertRaises(rest.DiscordError):
            embeds.send(client, TRIGGER_CH, embeds.make("x"))

    def test_report_turns_yellow_when_something_was_lost(self):
        from roche import journal

        journal.record("expired", "1")
        e = report.build_embed(cfg_with(), time.time() - 3600)
        self.assertEqual(e["color"], embeds.COLORS["warn"])
        self.assertIn("期限切れ 1", shown({"embeds": [e]}))
