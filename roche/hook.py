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

import json
import logging
import time

from roche import config, daemon, poller, rest
from roche.store import INTERNAL_FIELDS, Store

PERSONA_LIMIT = 12000
POLL_STEP = 0.2

log = logging.getLogger("roche.hook")

RESTART_BACKOFF = (0, 30, 60, 120, 300, 600)
ALERT_REPEAT = 6 * 3600


def _note_boot(store: Store, hs: dict, now: float) -> None:
    """Remember when the hook first ran on this VM (boot), at once: the
    daemon it may start in a moment reads it to tell how long Muse took to
    bring the VM into use, apart from how long Roche took to start."""
    boot = daemon.boot_id()
    if not boot or (hs.get("boot_seen") or {}).get("boot") == boot:
        return
    up = daemon.vm_uptime()
    rec = {"boot": boot, "at": now, "vm_uptime": round(up) if up is not None else None}
    hs["boot_seen"] = rec
    with store.transaction() as tx:
        tx.state.setdefault("hook", {})["boot_seen"] = rec
    log.info("first hook run on this VM, %s s after it booted", rec["vm_uptime"])


def _gateway_alerts(hs: dict, now: float, dry: bool) -> list[str]:
    alerts = []
    restart = hs.setdefault("restart", {"next": 0, "fails": 0})
    boot = daemon.boot_id()
    if boot and restart.get("boot") != boot:
        # The VM was restarted: whatever backoff the last boot built up,
        # bring the daemon back on this very run.
        restart.update(next=0, fails=0, boot=boot)
    alerts += _heal_autostart(hs, boot, dry)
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
        daemon.launch(by="hook")
    except OSError as e:
        alerts.append(f"Could not start the gateway daemon: {e}")
    if fails >= 4:
        alerts.append(f"The gateway daemon keeps stopping ({fails} restarts). "
                      "Read ~/.roche/daemon.log and run `roche doctor`.")
    return alerts


def _update_alerts(cfg, dry: bool) -> list[str]:
    """Start the hourly look for a new Roche (in the background: the hook
    never waits on git), and tell Muse once about one that was found."""
    from roche import updater

    try:
        if not dry and updater.due(cfg):
            updater.start_background_check()
        alert = updater.muse_alert(cfg, dry=dry)
    except Exception as e:  # noqa: BLE001 - never block a wake on this
        log.info("update check skipped: %s", e)
        return []
    return [alert] if alert else []


DOCTOR_EVERY = 24 * 3600


def _own_jobs(cfg, store: Store, now: float) -> None:
    """What Roche starts by itself: never while muted or past the daily
    wake limit."""
    from roche import events, guard, initiative, missed, news, routines

    why = guard.paused(cfg, store.read().state, now)
    if why:
        return
    for name, job in (("initiative", initiative.maybe_start), ("news", news.maybe_queue),
                      ("routines", routines.maybe_queue), ("events", events.maybe_queue),
                      ("missed", missed.maybe_queue)):
        try:
            if job(cfg, store, now):
                log.info("queued: %s", name)
        except Exception as e:  # noqa: BLE001 - one job must not stop the others
            log.info("%s skipped: %s", name, e)


def _side_jobs(cfg, store: Store, now: float) -> None:
    """Things the hook starts besides waking the worker; none may block it."""
    from roche import later, report, stats

    _own_jobs(cfg, store, now)
    try:  # promised answers: past the wake limit too (later waits out a mute itself)
        if later.maybe_queue(cfg, store, now):
            log.info("queued: later")
    except Exception as e:  # noqa: BLE001
        log.info("later skipped: %s", e)
    try:
        if report.due(cfg, store.read().state, now):
            report.mark_sent(cfg, store, now)  # marked first: never twice
            daemon.spawn_cli("report", "--send", "--since-mark")
    except Exception as e:  # noqa: BLE001
        log.info("daily report skipped: %s", e)
    try:
        period = report.summary_due(cfg, store.read().state, now)
        if period:
            report.mark_summary(cfg, store, period, now)
            daemon.spawn_cli("report", "--send", "--period", period)
    except Exception as e:  # noqa: BLE001
        log.info("summary report skipped: %s", e)
    try:
        stats.maybe_roll(cfg, store, now)
    except Exception as e:  # noqa: BLE001
        log.info("stats skipped: %s", e)
    try:
        from roche import statuspush

        if statuspush.due(cfg, store.read().state, now):
            statuspush.mark_spawned(store, now)  # marked first: one push at a time
            daemon.spawn_cli("status-page", "--push")
    except Exception as e:  # noqa: BLE001
        log.info("status push skipped: %s", e)
    try:
        st = store.read().state
        doc = st.get("doctor") or {}
        ran_before = (st.get("hook") or {}).get("last_tick")  # else doctor says "no hook"
        if cfg["doctor_daily"] and ran_before and now - doc.get("spawned", 0) >= DOCTOR_EVERY:
            with store.transaction() as tx:
                tx.state.setdefault("doctor", {})["spawned"] = now
            daemon.spawn_cli("doctor", "--save")
    except Exception as e:  # noqa: BLE001
        log.info("daily doctor skipped: %s", e)
    if cfg.mode != "gateway":  # the daemon fires them in gateway mode
        from roche import reminders

        try:
            if any(r["at"] <= now for r in store.read().state.get("reminders") or []):
                reminders.fire_due(rest.Client(rest.make_auth(cfg)), store, now)
        except Exception as e:  # noqa: BLE001
            log.info("reminders skipped: %s", e)


def _pending_update() -> dict | None:
    from roche import updater

    try:
        p = updater.pending()
    except Exception:  # noqa: BLE001
        return None
    return {"version": p["version"], "changes": p["behind"]} if p else None


def _with_memory(cfg, items: list[dict]) -> list[dict]:
    """Each item gets the channel's recap and notes about its people."""
    if not cfg["memory"] or not items:
        return items
    from roche import memory

    try:
        mem = memory.read()
        return [it | memory.for_item(cfg, mem, it) for it in items]
    except Exception as e:  # noqa: BLE001 - a wake never fails for memory
        log.info("memory skipped: %s", e)
        return items


def _thread_hint(cfg, item: dict) -> bool:
    """A long back-and-forth between Roche and this person alone, in a
    server channel that is not a thread yet."""
    th = cfg["threads"]
    if not th["enabled"] or item.get("kind") not in ("mention", "reply", "channel") \
            or not item.get("guild_id") or item.get("thread_parent_id"):
        return False
    uid = str((item.get("author") or {}).get("id") or "")
    run = 1  # the trigger itself
    for h in reversed(item.get("history") or []):
        if h.get("you") or h.get("author_id") == uid:
            run += 1
        else:
            break
    return run >= th["after_messages"]


def _with_context(cfg, items: list[dict]) -> list[dict]:
    """Each item gets its channel's style and, for a long talk, a thread hint."""
    styles = cfg["channel_styles"]
    for it in items:
        style = styles.get(it["channel_id"]) or styles.get(it.get("thread_parent_id") or "")
        if style:
            it["channel_style"] = style
        if _thread_hint(cfg, it):
            it["suggest_thread"] = True
    return items


def _limits(cfg, store: Store, now: float) -> dict | None:
    from roche import guard

    st = store.read().state
    out = {}
    if cfg["daily_wake_limit"]:
        out.update(wakes_today=guard.wakes_today(cfg, st, now),
                   daily_wake_limit=cfg["daily_wake_limit"])
    until = guard.muted_until(st, now)
    if until:
        out["muted_minutes_left"] = int((until - now) // 60) + 1
    return out or None


def _emojis(store: Store, items: list[dict]) -> dict:
    from roche import emojis

    try:
        return emojis.for_items(store.read().state, items)
    except Exception:  # noqa: BLE001
        return {}


def _presence_now(cfg) -> str:
    from roche import presence

    try:
        pres, source = presence.effective(cfg)
    except Exception:  # noqa: BLE001 - never block a wake on this
        return ""
    return f"{presence.describe(pres)} ({source})"


def _heal_autostart(hs: dict, boot: str, dry: bool) -> list[str]:
    """Keep the autostart service in shape, from the hook's environment:
    re-install a lost or outdated unit (once per boot and unit version),
    and keep ``$ROCHE_HOME/env`` in step with the proxy settings this
    hook runs with; restart a service that is not connected when they
    changed."""
    import hashlib

    from roche import autostart, netenv

    try:
        wanted = config.load()["autostart"]
    except config.ConfigError:
        return []
    if not wanted or dry:
        return []
    alerts = []
    env_changed = False
    snap = netenv.snapshot()
    if snap:
        try:
            netenv.remember("hook")
            # The hook's proxy credentials change every few seconds: only
            # a different proxy (or CA) is a change worth acting on. The
            # daemon picks working credentials itself (netenv.choose).
            saved = netenv.read_env_file()
            if not saved or netenv.shape(saved) != netenv.shape(snap):
                env_changed = netenv.write_env_file(snap)
        except OSError as e:
            alerts.append(f"Could not save the network settings for autostart: {e}")
    path = autostart.unit_path()
    want_text = autostart.unit_text()
    current = path.read_text() if path.exists() else None
    if current != want_text:
        key = f"{boot}:{hashlib.sha256(want_text.encode()).hexdigest()[:12]}"
        if hs.get("autostart_healed") != key:
            hs["autostart_healed"] = key
            try:
                daemon.note_launch("hook (autostart unit repaired)")
                autostart.install()
                log.info("installed the autostart unit again")
                env_changed = True
            except (autostart.AutostartError, OSError) as e:
                alerts.append(f"Could not re-install the autostart unit: {e}. "
                              "Run `roche autostart install`, or "
                              "`roche config set autostart false`.")
                return alerts
    if env_changed and path.exists() and daemon.status().get("state") != "ready" \
            and time.time() - hs.get("env_restart_at", 0) > 600:
        hs["env_restart_at"] = time.time()  # never a restart loop
        try:
            daemon.note_launch("hook (network settings changed)")
            autostart.restart_service()
        except autostart.AutostartError as e:
            alerts.append(f"Could not restart roche.service: {e}")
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


def _read(path: str, limit: int) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read(limit)
    except OSError:
        return ""


def tick(*, dry: bool = False, now: float | None = None,
         wait: float | None = None) -> tuple[str, dict] | None:
    """(wake title, payload), or None to stay silent.

    ``wait``: keep watching the queue this many seconds when it is empty
    (default: hook_wait_seconds in gateway mode, 0 otherwise)."""
    fixed_now = now
    now = time.time() if now is None else now
    cfg = config.load()
    if wait is None:
        wait = cfg["hook_wait_seconds"] if cfg.mode == "gateway" and not dry else 0
    deadline = time.monotonic() + wait
    store = Store()
    hs = store.read().state.get("hook") or {}
    if not dry:
        _note_boot(store, hs, now)

    if cfg.mode == "gateway":
        alerts = _gateway_alerts(hs, now, dry)
    else:
        alerts = _rest_alerts(cfg, store, hs, now, dry)
    alerts += _update_alerts(cfg, dry)
    if not dry:
        _side_jobs(cfg, store, now)

    while True:
        with store.transaction() as tx:
            if dry:
                items = [it for it in tx.queue if it.get("lease_until", 0) <= now]
            else:
                tx.drop_stale(cfg["stale_seconds"], now, keep_missed=cfg["missed_apology"])
                items = tx.lease_open(cfg["lease_seconds"], now, cfg)
                if items:
                    from roche import guard

                    guard.count_wake(cfg, tx, now)
        if items or alerts or time.monotonic() >= deadline:
            break
        # Nothing yet: watch the queue (cheap, lock-free reads) until
        # something arrives or the wait is over.
        while time.monotonic() < deadline:
            time.sleep(POLL_STEP)
            now = time.time() if fixed_now is None else fixed_now
            if store.read().has_open(now, cfg):
                break

    with store.transaction() as tx:
        # Repeat an alert only every ALERT_REPEAT seconds.
        sent = {k: v for k, v in (hs.get("alerts_sent") or {}).items()
                if now - v < ALERT_REPEAT}
        alerts = [a for a in alerts if a not in sent]
        if not dry:
            sent.update({a: now for a in alerts})
            hs["alerts_sent"] = sent
            hs["last_tick"] = now
            tx.state["hook"] = hs

    tasks = []
    if not items:  # only in a quiet moment: never slow a reply down
        from roche import persona

        try:
            task = persona.refresh_task(cfg, store, now, dry=dry)
        except Exception as e:  # noqa: BLE001
            log.info("persona refresh skipped: %s", e)
            task = None
        if task:
            tasks.append(task)
    if not items and not alerts and not tasks:
        return None
    guide_file = config.PACKAGE_DIR / "WORKER.md"
    payload = {
        "count": len(items),
        "cli": str(config.PACKAGE_DIR / "bin" / "roche"),
        "items": _with_context(cfg, _with_memory(
            cfg, [{k: v for k, v in it.items() if k not in INTERNAL_FIELDS} for it in items])),
        # The daily wake limit and a mute, when set.
        "limits": _limits(cfg, store, now),
        "alerts": alerts,
        # Work besides messages (a persona refresh), in quiet wakes only.
        "tasks": tasks,
        # How freely to add reactions (often / sometimes / never).
        "reactions": cfg["reactions"],
        "ack_reaction": cfg["ack_reaction"],
        # How freely to change the presence to fit the mood, and what shows now.
        "presence_mood": cfg["presence_mood"] if cfg["mode"] == "gateway" else "never",
        "presence_now": _presence_now(cfg),
        # A new Roche waiting for a person's yes (or null).
        "update": _pending_update(),
        # The servers' custom emoji, for replies and reactions.
        "emojis": _emojis(store, items),
        # Everything the worker needs, so it reads no file before replying.
        "persona": _read(cfg.persona_path(), PERSONA_LIMIT),
        "persona_file": cfg.persona_path(),
        "guide": _read(str(guide_file), 64000),
        "guide_file": str(guide_file),
    }
    if items:
        title = f"Discord: {len(items)} message(s) to answer"
    elif tasks and not alerts:
        title = "Discord: time to refresh your persona"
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
