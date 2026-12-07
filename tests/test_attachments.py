"""Sending files (reply/post/dm --file) and the permission checks."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fakes import (BOT_ID, BOT_ROLE, GUILD_ID, OTHER_ID, TOKEN, TRIGGER_CH, RocheTestCase,
                   message, parse_multipart)
from test_core import run_cli

from roche import cli, config, perms, rest, triggers
from roche.store import Store

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00fake image bytes\r\n--not-a-boundary\r\n" * 20


class MultipartTest(unittest.TestCase):
    def test_round_trip(self):
        data, ctype = rest.encode_multipart({"content": "hi"},
                                            [("a.png", PNG, "image/png"),
                                             ('we"ird.pdf', b"%PDF", "application/pdf")])
        payload, files = parse_multipart(ctype, data)
        self.assertEqual(payload["content"], "hi")
        self.assertEqual(payload["attachments"], [{"id": 0, "filename": "a.png"},
                                                  {"id": 1, "filename": 'we"ird.pdf'}])
        self.assertEqual([f["name"] for f in files], ["files[0]", "files[1]"])
        self.assertEqual(files[0]["content"], PNG)
        self.assertEqual(files[0]["content_type"], "image/png")
        self.assertEqual(files[1]["filename"], "we_ird.pdf")


class AttachTest(RocheTestCase):
    def setUp(self):
        super().setUp()
        self.media = Path(tempfile.mkdtemp(prefix="roche-media-"))
        self.png = self.media / "cat.png"
        self.png.write_bytes(PNG)

    def tearDown(self):
        shutil.rmtree(self.media, ignore_errors=True)
        super().tearDown()

    def queue_trigger(self):
        m = self.fake.add(message(TRIGGER_CH, OTHER_ID, "draw me a cat"))
        triggers.ingest(Store(), config.load(), BOT_ID, m, channel_name="Home #roche",
                        guild_id=GUILD_ID, is_dm=False)
        return m

    def test_reply_with_image(self):
        m = self.queue_trigger()
        rc, out, err = run_cli("reply", m["id"], "はい、猫です", "--file", str(self.png))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["files"], ["cat.png"])
        req = self.fake.posted()[-1]
        self.assertEqual(req["body"]["content"], "はい、猫です")
        self.assertEqual(req["body"]["message_reference"]["message_id"], m["id"])
        self.assertEqual(req["body"]["attachments"], [{"id": 0, "filename": "cat.png"}])
        self.assertEqual(req["body"]["allowed_mentions"]["parse"], ["users"])
        self.assertEqual(req["files"][0]["content"], PNG)
        self.assertEqual(req["files"][0]["content_type"], "image/png")
        self.assertEqual(Store().read().queue, [])

    def test_files_only_reply_does_not_wait_for_stdin(self):
        m = self.queue_trigger()
        with mock.patch("sys.stdin.read", side_effect=AssertionError("read stdin")):
            rc, out, err = run_cli("reply", m["id"], "--file", str(self.png))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.fake.posted()[-1]["body"]["content"], "")

    def test_long_text_keeps_files_on_first_message(self):
        m = self.queue_trigger()
        rc, _, err = run_cli("reply", m["id"], "-", "--file", str(self.png),
                             stdin="\n".join(["あ" * 1500] * 2))
        self.assertEqual(rc, 0, err)
        posts = self.fake.posted()
        self.assertEqual(len(posts), 2)
        self.assertEqual(len(posts[0]["files"]), 1)
        self.assertEqual(posts[1]["files"], [])

    def test_post_and_dm_with_files(self):
        rc, _, err = run_cli("post", TRIGGER_CH, "--file", str(self.png))
        self.assertEqual(rc, 0, err)
        rc, _, err = run_cli("dm", OTHER_ID, "見て", "--file", str(self.png))
        self.assertEqual(rc, 0, err)
        self.assertTrue(all(p["files"] for p in self.fake.posted()))

    def test_refusals(self):
        m = self.queue_trigger()
        cases = []
        txt = self.media / "notes.txt"
        txt.write_text("hello")
        cases.append(([str(txt)], "only images"))
        inside = Path(self.tmp) / "leak.png"  # $ROCHE_HOME
        inside.write_bytes(PNG)
        cases.append(([str(inside)], "never attached"))
        link = self.media / "innocent.png"
        link.symlink_to(config.token_path())
        cases.append(([str(link)], "only images"))  # resolves to "token"
        link2 = self.media / "innocent2.png"
        link2.symlink_to(inside)
        cases.append(([str(link2)], "never attached"))
        secret = self.media / "secret.png"
        secret.write_bytes(PNG + TOKEN.encode())
        cases.append(([str(secret)], "bot token"))
        cases.append(([str(self.media / "missing.png")], "no such file"))
        cases.append(([str(self.png)] * 11, "at most 10"))
        for paths, why in cases:
            argv = ["reply", m["id"], "x"]
            for pth in paths:
                argv += ["--file", pth]
            rc, _, err = run_cli(*argv)
            self.assertEqual(rc, 2, (paths, err))
            self.assertIn(why, err)
        with mock.patch.object(cli, "MAX_FILE_BYTES", 10):
            rc, _, err = run_cli("reply", m["id"], "x", "--file", str(self.png))
            self.assertEqual(rc, 2)
            self.assertIn("limit", err)
        self.assertEqual(self.fake.posted(), [])
        self.assertEqual(len(Store().read().queue), 1)

    def test_missing_permission_hint(self):
        m = self.queue_trigger()
        self.fake.forbid_status = 403
        rc, out, _ = run_cli("reply", m["id"], "x", "--file", str(self.png))
        self.assertEqual(rc, 1)
        res = json.loads(out)
        self.assertEqual(res["status"], "failed")
        self.assertIn("Attach Files", res["hint"])
        self.assertEqual(len(Store().read().queue), 1)  # still open: nothing was sent

    def test_invite_asks_for_attach_files(self):
        self.assertTrue(cli.INVITE_PERMISSIONS & perms.ATTACH_FILES)


class PermissionTest(unittest.TestCase):
    guild = {"id": GUILD_ID, "owner_id": "1", "roles": [
        {"id": GUILD_ID, "permissions": str(perms.VIEW_CHANNEL | perms.SEND_MESSAGES)},
        {"id": BOT_ROLE, "permissions": str(perms.ATTACH_FILES | perms.ADD_REACTIONS)}]}
    member = {"roles": [BOT_ROLE]}

    def test_base_and_overwrites(self):
        base = perms.base_permissions(self.guild, self.member, BOT_ID)
        self.assertEqual(perms.missing(base), ["Read Message History"])
        ch = {"permission_overwrites": [
            {"id": GUILD_ID, "type": 0, "allow": str(perms.READ_MESSAGE_HISTORY), "deny": "0"},
            {"id": BOT_ROLE, "type": 0, "allow": "0", "deny": str(perms.ATTACH_FILES)}]}
        p = perms.channel_permissions(base, GUILD_ID, self.member, BOT_ID, ch)
        self.assertEqual(perms.missing(p), ["Attach Files"])
        ch["permission_overwrites"].append(
            {"id": BOT_ID, "type": 1, "allow": str(perms.ATTACH_FILES), "deny": "0"})
        p = perms.channel_permissions(base, GUILD_ID, self.member, BOT_ID, ch)
        self.assertEqual(perms.missing(p), [])

    def test_administrator(self):
        g = json.loads(json.dumps(self.guild))
        g["roles"][1]["permissions"] = str(perms.ADMINISTRATOR)
        base = perms.base_permissions(g, self.member, BOT_ID)
        ch = {"permission_overwrites": [{"id": GUILD_ID, "allow": "0", "deny": str(perms.ALL)}]}
        self.assertEqual(perms.missing(perms.channel_permissions(
            base, GUILD_ID, self.member, BOT_ID, ch)), [])


class DoctorPermissionTest(RocheTestCase):
    def doctor_lines(self):
        rc, out, _ = run_cli("doctor")
        return out.splitlines()

    def test_all_permissions(self):
        lines = self.doctor_lines()
        self.assertIn("OK: in Home the bot may read, post, react and attach files", lines)
        self.assertIn("OK: trigger channel #roche is visible", lines)

    def test_role_without_attach_files(self):
        self.fake.bot_role_perms = 0
        lines = self.doctor_lines()
        self.assertTrue(any(l.startswith("PROBLEM: in Home the bot's role lacks Attach Files")
                            for l in lines), lines)

    def test_channel_denies_attach_files(self):
        self.fake.overwrites[TRIGGER_CH] = [
            {"id": BOT_ROLE, "type": 0, "allow": "0", "deny": str(perms.ATTACH_FILES)}]
        lines = self.doctor_lines()
        self.assertTrue(any(l.startswith("PROBLEM: in #roche the bot lacks Attach Files")
                            for l in lines), lines)


if __name__ == "__main__":
    unittest.main()
