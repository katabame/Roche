"""Updates of Roche itself, against throwaway git repositories."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import mock

from fakes import BOT_ID, DM_CH, OWNER_ID, RocheTestCase, message
from test_core import run_cli

from roche import config, hook, triggers, updater
from roche.store import Store

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **GIT_ENV})


def write_version(repo: Path, version: str):
    (repo / "roche").mkdir(exist_ok=True)
    (repo / "roche" / "__init__.py").write_text(f'__version__ = "{version}"\n')


class UpdateTestCase(RocheTestCase):
    def setUp(self):
        super().setUp()
        self.dir = Path(tempfile.mkdtemp())
        self.origin = self.dir / "origin.git"
        self.dev = self.dir / "dev"
        self.pkg = self.dir / "pkg"
        sh(self.dir, "git", "init", "-q", "--bare", "-b", "main", str(self.origin))
        sh(self.dir, "git", "clone", "-q", str(self.origin), str(self.dev))
        write_version(self.dev, "0.1.0")
        (self.dev / "bin").mkdir()
        (self.dev / "bin" / "install.sh").write_text("#!/bin/bash\necho INSTALL OK\n")
        sh(self.dev, "git", "add", "-A")
        sh(self.dev, "git", "commit", "-q", "-m", "First")
        sh(self.dev, "git", "push", "-q", "origin", "HEAD:main")
        sh(self.dir, "git", "clone", "-q", str(self.origin), str(self.pkg))
        self.patches = [mock.patch.object(config, "PACKAGE_DIR", self.pkg),
                        mock.patch.dict(os.environ, GIT_ENV)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        subprocess.run(["rm", "-rf", str(self.dir)])
        super().tearDown()

    def release(self, version="0.2.0", subjects=("Add presence", "Fix a crash")):
        for i, s in enumerate(subjects):
            write_version(self.dev, version if i == len(subjects) - 1 else f"{version}rc{i}")
            sh(self.dev, "git", "commit", "-q", "-am", s)
        sh(self.dev, "git", "push", "-q", "origin", "HEAD:main")


class CheckTest(UpdateTestCase):
    def test_nothing_new(self):
        res = updater.check()
        self.assertEqual(res["behind"], 0)
        self.assertIsNone(updater.pending())

    def test_new_version_found_and_told_once(self):
        self.release()
        res = updater.check()
        self.assertEqual((res["behind"], res["version"]), (2, "0.2.0"))
        self.assertEqual(res["subjects"], ["Fix a crash", "Add presence"])
        cfg = config.load()
        alert = updater.muse_alert(cfg)
        self.assertIn("→ 0.2.0", alert)
        self.assertIn("Do not update on your own", alert)
        self.assertIsNone(updater.muse_alert(cfg))  # once per version

        rc, out, err = run_cli("update", "--check", "--notify")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["dm_sent_to"], [OWNER_ID])
        dm = [r for r in self.fake.posted() if r["path"] == f"/channels/{DM_CH}/messages"]
        self.assertEqual(len(dm), 1)
        self.assertIn("「更新して」と返信", dm[0]["body"]["content"])
        run_cli("update", "--check", "--notify")  # same version: no second DM
        self.assertEqual(len([r for r in self.fake.posted()
                              if r["path"] == f"/channels/{DM_CH}/messages"]), 1)

    def test_notify_off(self):
        self.release()
        updater.check()
        raw = json.loads(config.config_path().read_text())
        raw["update_notify"] = "off"
        config.save(raw)
        cfg = config.load()
        self.assertIsNone(updater.muse_alert(cfg))
        self.assertEqual(updater.notify_owners(cfg, None), [])


class ApplyTest(UpdateTestCase):
    def test_apply_fast_forwards_and_reinstalls(self):
        self.release()
        updater.check()
        res = updater.apply()
        self.assertEqual(res["changes"], 2)
        self.assertIn('"0.2.0"', (self.pkg / "roche" / "__init__.py").read_text())
        self.assertIsNone(updater.pending())

    def test_local_changes_need_a_person(self):
        self.release()
        (self.pkg / "roche" / "__init__.py").write_text("# patched by hand\n")
        with self.assertRaises(updater.UpdateError) as cm:
            updater.apply()
        self.assertIn("local changes", str(cm.exception))
        rc, _, err = run_cli("update", "--apply")
        self.assertEqual(rc, 1)
        self.assertIn("update it by hand", err)

    def test_owner_dm_approval_is_checked(self):
        owner_dm = message(DM_CH, OWNER_ID, "更新して")
        owner_dm.pop("guild_id", None)
        triggers.ingest(Store(), config.load(), BOT_ID, owner_dm, channel_name="DM",
                        guild_id=None, is_dm=True)
        with mock.patch.object(updater, "apply", return_value={"from": "a", "to": "b",
                                                                "changes": 1}) as ap:
            self.assertEqual(run_cli("update", "--apply", "--approved-by", "1234567890123")[0], 2)
            ap.assert_not_called()
            rc, out, err = run_cli("update", "--apply", "--approved-by", owner_dm["id"])
            self.assertEqual(rc, 0, err)
            ap.assert_called_once()


class HookTest(UpdateTestCase):
    def test_hook_starts_the_check_in_the_background_and_wakes_muse(self):
        with mock.patch.object(updater, "start_background_check") as bg:
            hook.tick(wait=0)
            bg.assert_called_once()
        updater.write_state(last_check=time.time())
        self.release()
        updater.check()
        with mock.patch.object(updater, "start_background_check") as bg:
            title, payload = hook.tick(wait=0)
            bg.assert_not_called()  # checked within the hour
        self.assertEqual(title, "Discord connector needs attention")
        self.assertTrue(any("0.2.0" in a for a in payload["alerts"]))
        self.assertEqual(payload["update"], {"version": "0.2.0", "changes": 2})
        self.assertIsNone(hook.tick(wait=0))  # told once
