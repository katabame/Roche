"""The worker refreshes the persona now and then."""
import json
import os
import time

from fakes import OTHER_ID, TRIGGER_CH, RocheTestCase, message
from test_core import run_cli
from test_features import queue
from test_reactions import set_config

from roche import config, hook, journal, persona, report
from roche.store import Store

OLD = "一人称は「わたし」\n語尾は「〜だよ」\nお花が好き\n"
NEW = "一人称は「わたし」\n語尾は「〜だよ」\nお花と星が好き\n最近は天体観測にはまっている\n"


class PersonaTest(RocheTestCase):
    def setUp(self):
        super().setUp()
        config.ensure_home()
        self.file = config.home() / "persona.md"
        self.file.write_text(OLD)
        set_config(persona_file=str(self.file))
        old = time.time() - 2 * 86400
        os.utime(self.file, (old, old))

    def task(self, now=None):
        result = hook.tick(wait=0, now=now)
        return result and result[1]["tasks"]

    def test_due_task_in_a_quiet_wake_then_not_again(self):
        title, payload = hook.tick(wait=0)
        self.assertEqual(title, "Discord: time to refresh your persona")
        self.assertEqual(payload["tasks"][0]["kind"], "persona-refresh")
        self.assertEqual(payload["tasks"][0]["last_refreshed_days_ago"], 2)
        self.assertIsNone(hook.tick(wait=0))  # asked: not again for a while
        self.assertTrue(self.task(now=time.time() + persona.ASK_AGAIN + 1))  # not done: again

    def test_never_while_messages_wait(self):
        queue(self.fake.add(message(TRIGGER_CH, OTHER_ID, "やあ")))
        _, payload = hook.tick(wait=0)
        self.assertEqual(payload["tasks"], [])

    def test_set_keeps_history_and_resets_the_clock(self):
        rc, out, err = run_cli("persona", "set", "-", stdin=NEW)
        self.assertEqual(rc, 0, err)
        res = json.loads(out)
        self.assertEqual((res["status"], res["added_lines"], res["removed_lines"]),
                         ("updated", 2, 1))
        self.assertEqual(self.file.read_text(), NEW)
        self.assertEqual(persona.history()[0].read_text(), OLD)
        self.assertIsNone(hook.tick(wait=0))  # refreshed just now
        self.assertTrue(self.task(now=time.time() + 86400 + 1))
        rc, out, _ = run_cli("persona", "restore", "1")
        self.assertEqual(json.loads(out)["status"], "updated")
        self.assertEqual(self.file.read_text(), OLD)
        self.assertEqual(len(persona.history()), 2)

    def test_keep_and_report(self):
        self.assertEqual(run_cli("persona", "keep")[0], 0)
        self.assertIsNone(hook.tick(wait=0))
        run_cli("persona", "set", "-", stdin=NEW)
        text = report.build(config.load(), time.time() - 3600)
        self.assertIn("ペルソナ: 書き直しました（+2 / -1 行）", text)
        self.assertEqual([r["event"] for r in journal.read()], ["persona-kept", "persona-updated"])

    def test_refusals(self):
        self.assertEqual(run_cli("persona", "set", "-", stdin="一行だけ")[0], 2)
        from fakes import TOKEN
        rc, _, err = run_cli("persona", "set", "-", stdin=NEW + f"token {TOKEN}\n")
        self.assertEqual(rc, 2)
        self.assertNotIn(TOKEN, err)
        self.assertEqual(self.file.read_text(), OLD)

    def test_off_and_first_file(self):
        set_config(persona_refresh_days=0)
        self.assertIsNone(hook.tick(wait=0))
        set_config(persona_refresh_days=1, persona_file="")
        self.assertIsNone(hook.tick(wait=0))  # no persona set up: nothing to refresh
        self.file.unlink()
        run_cli("persona", "set", "-", stdin=NEW)
        self.assertEqual(config.load()["persona_file"], str(self.file))
        self.assertEqual(hook.tick(wait=0, now=time.time() + 60), None)
