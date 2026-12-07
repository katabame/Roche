"""``roche autostart``: start the gateway daemon at VM boot with systemd.

The Muse VM has systemd as PID 1 but no user bus and no cron, so the
daemon is registered as a system service that runs as the current user,
through passwordless ``sudo -n``. Without it the daemon only comes back
when the Muse hook first runs after a reboot.

The service and the hook share the daemon safely: only one daemon can
hold ``daemon.lock`` (a second exits with 4, which systemd does not
retry), a fatal error exits with 3 (not retried either), and a daemon
stopped with ``roche stop`` stays stopped across reboots.
"""
from __future__ import annotations

import getpass
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from roche import config, netenv

SERVICE = "roche.service"
UNIT_DIR = "/etc/systemd/system"
LAUNCHED_BY_ENV = "ROCHE_LAUNCHED_BY"


class AutostartError(Exception):
    pass


def unit_path() -> Path:
    return Path(os.environ.get("ROCHE_UNIT_DIR") or UNIT_DIR) / SERVICE


def unit_text() -> str:
    pkg = config.PACKAGE_DIR
    user = getpass.getuser()
    home = Path.home()
    return f"""# Installed by `roche autostart install`. Remove with `roche autostart remove`.
[Unit]
Description=Roche: Muse <-> Discord gateway daemon
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User={user}
WorkingDirectory={config.home()}
Environment=HOME={home}
Environment=ROCHE_HOME={config.home()}
Environment=ROCHE_PYTHON={sys.executable}
Environment={LAUNCHED_BY_ENV}=systemd
# Proxy and CA settings copied from the Muse shell / hook (mode 600).
EnvironmentFile=-{netenv.env_path()}
ExecStart=/bin/bash {pkg}/bin/roche run-gateway
Restart=on-failure
RestartSec=5
# 3: fatal (token rejected, intents off), 4: another daemon already runs.
RestartPreventExitStatus=3 4
KillSignal=SIGTERM
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
"""


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def _sudo(*args: str) -> str:
    res = _run(["sudo", "-n", *args])
    if res.returncode != 0:
        raise AutostartError(f"`sudo {' '.join(args)}` failed: "
                             f"{(res.stderr or res.stdout).strip()[:300]}")
    return res.stdout


def install() -> None:
    """Write the unit and the network settings of the calling shell,
    enable it for boot. Does not start it."""
    snap = netenv.snapshot()
    if snap:
        netenv.write_env_file(snap)
    with tempfile.NamedTemporaryFile("w", suffix=".service", delete=False) as f:
        f.write(unit_text())
        tmp = f.name
    try:
        _sudo("install", "-m", "644", tmp, str(unit_path()))
    finally:
        os.unlink(tmp)
    _sudo("systemctl", "daemon-reload")
    _sudo("systemctl", "enable", SERVICE)


def start_service() -> None:
    _sudo("systemctl", "start", SERVICE)


def restart_service() -> None:
    _sudo("systemctl", "restart", SERVICE)


def remove() -> None:
    """Disable and delete the unit. A running daemon keeps running; the
    hook looks after it again."""
    if unit_path().exists():
        _run(["sudo", "-n", "systemctl", "disable", SERVICE])
        _sudo("rm", "-f", str(unit_path()))
        _sudo("systemctl", "daemon-reload")


def state() -> dict:
    def ask(*args):
        res = _run(["systemctl", *args, SERVICE])
        return res.stdout.strip() or res.stderr.strip()[:100]

    installed = unit_path().exists()
    return {
        "installed": installed,
        "unit": str(unit_path()),
        "enabled": ask("is-enabled") if installed else None,
        "active": ask("is-active") if installed else None,
    }


def launched_by_systemd() -> bool:
    return os.environ.get(LAUNCHED_BY_ENV) == "systemd"
