"""Posts at set times: a morning greeting, a quiz of the day, a look back
at the week. Each routine in ``routines`` names a time, the days (empty:
every day), a channel and, in words, what to post; at that time the hook
queues a "routine" item and the worker writes the post (or skips).

A routine runs at most once a day; one missed by more than GRACE (the VM
was down) waits for the next day. Uses no network.
"""
import time

from roche import journal, presence
from roche.config import WEEKDAYS

GRACE = 30 * 60


def _channel(cfg, r: dict) -> str | None:
    return r.get("channel_id") or (cfg["trigger_channel_ids"][0]
                                   if cfg["trigger_channel_ids"] else None)


def due(cfg, state: dict, now: float) -> list[dict]:
    local = presence.local_now(cfg, now)
    today = local.date().isoformat()
    day = WEEKDAYS[local.weekday()]
    done = state.get("routines") or {}
    out = []
    for r in cfg["routines"]:
        if r.get("days") and day not in r["days"]:
            continue
        at = local.replace(hour=int(r["time"][:2]), minute=int(r["time"][3:]),
                           second=0, microsecond=0).timestamp()
        if 0 <= now - at <= GRACE and done.get(r["name"]) != today and _channel(cfg, r):
            out.append(r)
    return out


def maybe_queue(cfg, store, now: float | None = None) -> list[dict]:
    from roche.initiative import enqueue_own, own_item

    now = time.time() if now is None else now
    if not cfg["routines"]:
        return []
    st = store.read().state
    todo = due(cfg, st, now)
    if not todo:
        return []
    today = presence.local_now(cfg, now).date().isoformat()
    items = []
    with store.transaction() as tx:
        done = tx.state.setdefault("routines", {})
        for r in todo:
            if done.get(r["name"]) == today:
                continue  # another hook run took it
            done[r["name"]] = today
            item = own_item(tx.state, _channel(cfg, r), "routine", now,
                            routine={"name": r["name"], "prompt": r["prompt"],
                                     "time": r["time"]})
            if enqueue_own(tx, item):
                items.append(item)
        for name in [n for n in done if n not in {r["name"] for r in cfg["routines"]}]:
            del done[name]
    for item in items:
        journal.record("queued", item["message_id"], kind="routine",
                       channel=item["channel_name"], author="(Roche)",
                       text=journal.snippet(item["routine"]["name"]))
    return items
