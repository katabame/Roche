"""One tick of the Muse hook (hooks/discord-wake.sh -> ``roche hook-tick``).

Every tick (register the hook at 5-10 seconds):

1. gateway mode: if the daemon is not running, start it again (with a
   backoff, and never after a fatal error such as a rejected token, until
   the token file changes). rest mode: poll if ``rest_poll_interval``
   seconds have passed since the last poll.
2. drop triggers older than ``stale_seconds``;
3. lease the open items no live worker owns and print the wake payload.

Prints nothing when there is nothing to do, so the hook stays silent and
costs no tokens. Uses no model and sends nothing to Discord itself.
"""
from __future__ import annotations

import json
import logging
import time

from roche import config, daemon, poller, rest
from roche.store import Store

log = logging.getLogger("roche.hook")

RESTART_BACKOFF = (0, 30, 60, 120, 300, 600)
ALERT_REPEAT = 6 * 3600


def _gateway_alerts(hs: dict, now: float, dry: bool) -> list[str]:
    alerts = []
    restart = hs.setdefault("restart", {"next": 0, "fails": 0})
    if daemon.alive_pid():
        if restart["fails"] and now >= restart["next"]:
            restart.update(next=0, fails=0)
        return alerts
    st = daemon.status()
    if st.get("disabled"):
        return alerts  # stopped on purpose with `roche stop`
    if st.get("state") == "fatal":
        try:
            token_mtime = config.token_path().stat().st_mtime
        except FileNotFoundError:
            token_mtime = 0
        if token_mtime <= (st.get("fatal_at") or 0):
            alerts.append(f"Gateway daemon stopped: {st.get('fatal')}. "
                          "Fix it (see TROUBLESHOOTING in README.md), then run `roche start`.")
            return alerts
    if now < restart["next"] or dry:
        return alerts
    fails = restart["fails"] + 1
    restart.update(fails=fails, next=now + RESTART_BACKOFF[min(fails, len(RESTART_BACKOFF) - 1)])
    try:
        daemon.start()
    except OSError as e:
        alerts.append(f"Could not start the gateway daemon: {e}")
    if fails >= 4:
        alerts.append(f"The gateway daemon keeps stopping ({fails} restarts). "
                      "Read ~/.roche/daemon.log and run `roche doctor`.")
    return alerts


def _rest_alerts(cfg, store: Store, hs: dict, now: float, dry: bool) -> list[str]:
    last = store.read().state.get("last_poll", 0)
    if now - last < cfg["rest_poll_interval"] or dry:
        return []
    try:
        client = rest.Client(rest.make_auth(cfg))
        stats = poller.poll(cfg, client, store, now=now)
    except (rest.DiscordError, rest.AuthError, OSError) as e:
        with store.transaction() as tx:
            tx.state["last_poll"] = now  # back off for one interval
        return [f"REST poll failed: {e}"]
    return stats["errors"]


def tick(*, dry: bool = False, now: float | None = None) -> tuple[str, dict] | None:
    """(wake title, payload), or None to stay silent."""
    now = time.time() if now is None else now
    cfg = config.load()
    store = Store()
    hs = store.read().state.get("hook") or {}

    if cfg.mode == "gateway":
        alerts = _gateway_alerts(hs, now, dry)
    else:
        alerts = _rest_alerts(cfg, store, hs, now, dry)

    with store.transaction() as tx:
        if dry:
            items = [it for it in tx.queue if it.get("lease_until", 0) <= now]
        else:
            tx.drop_stale(cfg["stale_seconds"], now)
            items = tx.lease_open(cfg["lease_seconds"], now)
        # Repeat an alert only every ALERT_REPEAT seconds.
        sent = {k: v for k, v in (hs.get("alerts_sent") or {}).items()
                if now - v < ALERT_REPEAT}
        alerts = [a for a in alerts if a not in sent]
        if not dry:
            sent.update({a: now for a in alerts})
            hs["alerts_sent"] = sent
            hs["last_tick"] = now
            tx.state["hook"] = hs

    if not items and not alerts:
        return None
    payload = {
        "count": len(items),
        "guide": str(config.PACKAGE_DIR / "WORKER.md"),
        "cli": str(config.PACKAGE_DIR / "bin" / "roche"),
        "persona_file": cfg.persona_path(),
        "items": [{k: v for k, v in it.items() if k not in ("lease_until", "queued_at")}
                  for it in items],
        "alerts": alerts,
    }
    if items:
        title = f"Discord: {len(items)} message(s) to answer"
    else:
        title = "Discord connector needs attention"
    return title, payload


def main(dry: bool = False) -> int:
    result = tick(dry=dry)
    if result:
        title, payload = result
        print(title)
        print(json.dumps(payload, ensure_ascii=False))
    return 0
