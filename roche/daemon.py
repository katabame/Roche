"""Start, stop and check the gateway daemon from the CLI and the hook."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from roche import config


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
    write_status(state="starting", pid=None, fatal=None, fatal_at=None, disabled=False)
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


def wait_ready(timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    st = status()
    while time.monotonic() < deadline:
        st = status()
        if st.get("state") in ("ready", "fatal"):
            return st
        time.sleep(0.5)
    return st
