"""`roche autostart`: the systemd unit, its install flow and self-healing."""

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest import mock

from fakes import RocheTestCase
from test_core import run_cli

from roche import autostart, config, daemon, gateway, hook
from roche.store import Store


class FakeSystem:
    """Stands in for sudo/systemctl: records commands, performs installs."""

    def __init__(self, sudo_ok=True):
        self.calls: list[list[str]] = []
        self.sudo_ok = sudo_ok
        self.enabled = False

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd[0] == "sudo" and not self.sudo_ok:
            return subprocess.CompletedProcess(cmd, 1, "", "sudo: a password is required")
        args = cmd[2:] if cmd[0] == "sudo" else cmd
        if args[0] == "install":
            Path(args[-1]).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(args[-2], args[-1])
        elif args[0] == "rm":
            Path(args[-1]).unlink(missing_ok=True)
        elif args[:2] == ["systemctl", "enable"]:
            self.enabled = True
        elif args[:2] == ["systemctl", "disable"]:
            self.enabled = False
        elif args[:2] == ["systemctl", "is-enabled"]:
            return subprocess.CompletedProcess(
                cmd, 0, "enabled\n" if self.enabled else "disabled\n", "")
        elif args[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(cmd, 0, "active\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def ran(self, *words):
        return [c for c in self.calls if all(w in c for w in words)]


class UnitTest(RocheTestCase):
    def test_unit_runs_the_daemon_as_this_user(self):
        text = autostart.unit_text()
        self.assertIn(f"ExecStart=/bin/bash {config.PACKAGE_DIR}/bin/roche run-gateway", text)
        self.assertIn(f"Environment=ROCHE_HOME={config.home()}", text)
        self.assertIn("Environment=ROCHE_LAUNCHED_BY=systemd", text)
        self.assertIn("RestartPreventExitStatus=3 4", text)
        self.assertIn("WantedBy=multi-user.target", text)
        self.assertRegex(text, r"\nUser=\S+\n")


class InstallTest(RocheTestCase):
    def test_install_hands_the_daemon_to_systemd(self):
        fake = FakeSystem()
        gateway.write_status(state="ready", pid=111)

        def started():
            gateway.write_status(state="ready", pid=222)

        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(autostart, "start_service", side_effect=started) as svc, \
                mock.patch.object(daemon, "stop") as stop:
            rc, out, err = run_cli("autostart", "install", "--wait", "3")
        self.assertEqual(rc, 0, out + err)
        res = json.loads(out)
        self.assertEqual((res["installed"], res["enabled"], res["pid"]), (True, "enabled", 222))
        stop.assert_called_once_with(disable=False)
        svc.assert_called_once()
        self.assertTrue(autostart.unit_path().exists())
        self.assertTrue(config.load()["autostart"])
        self.assertTrue(fake.ran("sudo", "-n", "systemctl", "daemon-reload"))

        with mock.patch.object(autostart, "_run", fake):
            rc, out, _ = run_cli("autostart", "remove")
        self.assertFalse(autostart.unit_path().exists())
        self.assertFalse(config.load()["autostart"])

    def test_install_without_sudo(self):
        with mock.patch.object(autostart, "_run", FakeSystem(sudo_ok=False)):
            rc, out, _ = run_cli("autostart", "install")
        self.assertEqual(rc, 1)
        self.assertIn("PROBLEM", out)
        self.assertFalse(config.load()["autostart"])

    def test_start_uses_systemd_when_installed(self):
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake):
            autostart.install()
            with mock.patch.object(daemon, "start") as plain:
                daemon.launch()
                plain.assert_not_called()
        self.assertTrue(fake.ran("systemctl", "start", autostart.SERVICE))

    def test_start_without_unit_is_plain(self):
        with mock.patch.object(daemon, "start") as plain:
            daemon.launch()
            plain.assert_called_once()


class HealTest(RocheTestCase):
    extra_config = {"autostart": True}

    def test_hook_reinstalls_a_lost_unit_once_per_boot(self):
        fake = FakeSystem()
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(daemon, "boot_id", return_value="boot-1"), \
                mock.patch.object(daemon, "alive_pid", return_value=4242):
            hook.tick(wait=0)
            self.assertTrue(autostart.unit_path().exists())
            autostart.unit_path().unlink()
            hook.tick(wait=0)          # same boot: not again
            self.assertFalse(autostart.unit_path().exists())
        with mock.patch.object(autostart, "_run", fake), \
                mock.patch.object(daemon, "boot_id", return_value="boot-2"), \
                mock.patch.object(daemon, "alive_pid", return_value=4242):
            hook.tick(wait=0)          # after the next reboot
            self.assertTrue(autostart.unit_path().exists())

    def test_heal_failure_is_reported(self):
        with mock.patch.object(autostart, "_run", FakeSystem(sudo_ok=False)), \
                mock.patch.object(daemon, "alive_pid", return_value=4242):
            title, payload = hook.tick(wait=0)
        self.assertIn("autostart", payload["alerts"][0])


class BootRespectsStopTest(RocheTestCase):
    def test_stopped_daemon_stays_stopped_at_boot(self):
        gateway.write_status(state="stopped", disabled=True)
        os.environ["ROCHE_LAUNCHED_BY"] = "systemd"
        try:
            t0 = time.monotonic()
            self.assertEqual(gateway.run(config.load()), 0)
            self.assertLess(time.monotonic() - t0, 2)
        finally:
            os.environ.pop("ROCHE_LAUNCHED_BY", None)
        log = (Path(self.tmp) / "daemon.log").read_text()
        self.assertIn("stopped on purpose", log)


class CleanStopTest(RocheTestCase):
    def test_stop_while_reconnecting_is_not_a_crash(self):
        """SIGTERM during the reconnect backoff: the next start is a plain start."""
        gateway.write_status(state="reconnecting", pid=os.getpid())

        async def fake_run_forever(self):
            return 0  # stopped during the backoff, outside any session

        with mock.patch.object(gateway.Gateway, "run_forever", fake_run_forever):
            self.assertEqual(gateway.run(config.load()), 0)
        st = daemon.status()
        self.assertEqual(st["state"], "stopped")
        reason, _, _ = gateway.start_record(st, time.time(), st.get("boot"))
        self.assertEqual(reason, "start")


class OfflineTimeTest(RocheTestCase):
    def test_offline_counts_from_the_daemons_own_mark(self):
        """The hook touching the status file (disabled=False) at boot must not
        make a VM reboot look like zero seconds offline."""
        now = time.time()
        prev = {"state": "ready", "boot": "b1", "alive_at": now - 300, "updated": now - 1}
        reason, offline, _ = gateway.start_record(prev, now, "b2")
        self.assertEqual((reason, offline), ("vm-reboot", 300))

    def test_daemon_writes_alive_marks(self):
        async def fake_run_forever(self):
            await asyncio.sleep(0.35)
            return 0

        with mock.patch.object(gateway.Gateway, "run_forever", fake_run_forever), \
                mock.patch.object(gateway, "ALIVE_EVERY", 0.1):
            before = time.time()
            self.assertEqual(gateway.run(config.load()), 0)
        st = daemon.status()
        self.assertGreaterEqual(st["alive_at"], before + 0.3)
        # a later touch by the CLI leaves alive_at alone
        gateway.write_status(disabled=False)
        self.assertEqual(daemon.status()["alive_at"], st["alive_at"])


class StartExplainedTest(RocheTestCase):
    """The 2026-12-08 case: the old VM's daemon stopped at 23:23:02, the new
    VM (up since 23:08) came into use at 23:33:13, Roche started at 23:33:15."""

    def test_offline_split_at_the_hooks_first_run(self):
        t0 = 1_800_000_000.0
        prev = {"state": "stopped", "boot": "old", "alive_at": t0,
                "launch_request": {"by": "hook (autostart unit repaired)", "at": t0 + 611}}
        hook_seen = {"boot": "new", "at": t0 + 611, "vm_uptime": 1489}
        why = gateway.explain_start(prev, t0 + 613, "new", hook_seen, 1490, True)
        self.assertEqual(why, {"launched_by": "systemd, asked by hook (autostart unit repaired)",
                               "vm_uptime": 1490, "hook_first_ran_after_boot": 1489,
                               "offline_before_hook": 611, "offline_after_hook": 2})

    def test_who_started_it(self):
        now = time.time()
        self.assertEqual(gateway.explain_start({}, now, "b", None, 30, True)["launched_by"],
                         "systemd (at boot)")
        old = {"launch_request": {"by": "cli", "at": now - 600}}  # too old to count
        self.assertEqual(gateway.explain_start(old, now, "b", None, 30, False)["launched_by"],
                         "by hand (roche run-gateway)")
        fresh = {"launch_request": {"by": "hook", "at": now - 1}}
        self.assertEqual(gateway.explain_start(fresh, now, "b", None, 30, False)["launched_by"],
                         "hook")

    def test_hook_notes_its_first_run_before_starting_the_daemon(self):
        seen_at_launch = {}

        def launch(by):
            seen_at_launch.update((Store().read().state.get("hook") or {}).get("boot_seen") or {})
            seen_at_launch["by"] = by

        with mock.patch.object(daemon, "boot_id", return_value="new"), \
                mock.patch.object(daemon, "vm_uptime", return_value=1489.4), \
                mock.patch.object(daemon, "alive_pid", return_value=None), \
                mock.patch.object(daemon, "launch", side_effect=launch):
            hook.tick(wait=0)
            first = Store().read().state["hook"]["boot_seen"]
            hook.tick(wait=0, now=time.time() + 60)  # later runs keep the first
        self.assertEqual((seen_at_launch["boot"], seen_at_launch["vm_uptime"],
                          seen_at_launch["by"]), ("new", 1489, "hook"))
        self.assertEqual(Store().read().state["hook"]["boot_seen"], first)

    def test_daemon_records_it_and_status_shows_the_split(self):
        now = time.time()
        gateway.write_status(state="ready", boot="old", alive_at=now - 613,
                             launch_request={"by": "hook", "at": now - 1})
        with Store().transaction() as tx:
            tx.state["hook"] = {"boot_seen": {"boot": "new", "at": now - 2, "vm_uptime": 1489}}

        async def fake_run_forever(self):
            return 0

        with mock.patch.object(gateway, "boot_id", return_value="new"), \
                mock.patch.object(gateway, "vm_uptime", return_value=1490.0), \
                mock.patch.object(gateway.Gateway, "run_forever", fake_run_forever):
            gateway.run(config.load())
        st = daemon.status()
        self.assertNotIn("launch_request", {k for k, v in st.items() if v})
        rc, out, _ = run_cli("status")
        row = json.loads(out)["daemon"]["recent_starts"][-1]
        self.assertEqual(row["reason"], "vm-reboot")
        self.assertIn("切り替え", row["reason_text"])
        self.assertEqual(row["launched_by"], "hook")
        self.assertEqual((row["offline_before_hook"], row["offline_after_hook"]), (611, 2))
        self.assertIn("Muse が VM を使い始めるまで 611 秒", row["offline_split"])
        log = (config.home() / "daemon.log").read_text()
        self.assertIn("611 s until the hook ran on this VM, 2 s for Roche to start", log)
