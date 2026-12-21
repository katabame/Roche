"""Start, stop and check the gateway daemon from the CLI and the hook."""

import json
import os
import signal
import subprocess
import sys
import time

from roche import config


def boot_id() -> str:
    """Changes on every (re)boot of the VM."""
    try:
        return open("/proc/sys/kernel/random/boot_id").read().strip()
    except OSError:
        return ""


def vm_uptime() -> float | None:
    try:
        return float(open("/proc/uptime").read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def status() -> dict:
    try:
        return json.loads((config.home() / "daemon.json").read_text())
    except (FileNotFoundError, ValueError):
        return {}


def alive_pid() -> int | None:
    """The running daemon's pid, or None."""
    pid = status().get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    try:
        cmdline = open(f"/proc/{pid}/cmdline", "rb").read()
    except OSError:
        return pid  # no /proc: trust the live pid
    return pid if b"run-gateway" in cmdline else None


def start() -> int:
    """Start ``roche run-gateway`` fully detached (own session, no inherited
    stdio), so a hook timeout that kills its caller cannot take it down."""
    from roche.gateway import write_status

    home = config.ensure_home()
    # Keep the last daemon's state: the new one reads it to tell a crash
    # or a VM reboot from a plain start (gateway.start_record).
    write_status(disabled=False)
    out = open(home / "daemon.out", "ab")
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; sys.path[0] = sys.argv.pop(1); "
         "from roche.cli import main; sys.exit(main(sys.argv[1:]))",
         str(config.PACKAGE_DIR), "run-gateway"],
        stdin=subprocess.DEVNULL, stdout=out, stderr=out,
        start_new_session=True, close_fds=True, cwd=str(home))
    out.close()
    return proc.pid


def spawn_cli(*args: str) -> None:
    """Run ``roche <args>`` detached in the background (the hook never
    waits on the network for it)."""
    subprocess.Popen(
        [sys.executable, "-c",
         "import sys; sys.path[0] = sys.argv.pop(1); "
         "from roche.cli import main; sys.exit(main(sys.argv[1:]))",
         str(config.PACKAGE_DIR), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True, env={**os.environ, "ROCHE_SPAWNED": "1"})


def note_launch(by: str) -> None:
    """Say who is starting the daemon; the new daemon puts it in its start
    record (systemd cannot tell it whether the hook or a person asked)."""
    from roche.gateway import write_status

    write_status(launch_request={"by": by, "at": time.time()})


def launch(by: str = "cli") -> None:
    """Start the daemon under systemd when the autostart unit is installed
    (so systemd keeps supervising it), else detached from the caller."""
    from roche import autostart
    from roche.gateway import write_status

    note_launch(by)
    if autostart.unit_path().exists():
        write_status(disabled=False)
        try:
            autostart.start_service()
            return
        except autostart.AutostartError:
            pass  # fall back to a plain start
    start()


def wait_new(old_pid: int | None, timeout: float = 30.0) -> dict:
    """The status once a daemon other than ``old_pid`` is connected or
    has given up."""
    deadline = time.monotonic() + timeout
    st = status()
    while time.monotonic() < deadline:
        st = status()
        pid = st.get("pid")
        if pid and pid != old_pid and st.get("state") in ("ready", "fatal"):
            return st
        time.sleep(0.3)
    return st


def stop(timeout: float = 10.0, disable: bool = True) -> bool:
    """Stop the daemon. With ``disable`` the hook stops restarting it
    until the next ``roche start``."""
    from roche.gateway import write_status

    if disable:
        write_status(disabled=True)
    pid = alive_pid()
    if pid is None:
        return False
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if alive_pid() is None:
            return True
        time.sleep(0.2)
    os.kill(pid, signal.SIGKILL)
    return True
