"""Roche speaks first: when the chosen channel has been quiet for a while,
within the allowed hours and at most a few times a day, the hook queues
an "initiative" item, and the worker opens a conversation (or skips).

Never when Roche itself spoke last (no monologue), and never while a
trigger in that channel is still open. Uses no network: the last message
comes from the state the daemon or the poller keeps.
"""
from __future__ import annotations

import time

from roche import journal, presence
from roche.triggers import message_epoch

DISCORD_EPOCH_MS = 1420070400000


def snowflake_at(now: float) -> str:
    """A snowflake-shaped id for this moment (sorts with real messages)."""
    return str((int(now * 1000) - DISCORD_EPOCH_MS) << 22)


def _in_window(cfg, now: float) -> bool:
    ini = cfg["initiative"]
    t = presence.local_now(cfg, now)
    m = t.hour * 60 + t.minute
    a = int(ini["from"][:2]) * 60 + int(ini["from"][3:])
    b = int(ini["to"][:2]) * 60 + int(ini["to"][3:])
    return (a <= m < b) if a < b else (m >= a or m < b)


def channel(cfg) -> str | None:
    ini = cfg["initiative"]
    return ini["channel_id"] or (cfg["trigger_channel_ids"][0]
                                 if cfg["trigger_channel_ids"] else None)


def maybe_start(cfg, store, now: float | None = None) -> dict | None:
    """Queue an initiative item if it is time for one."""
    now = time.time() if now is None else now
    ini = cfg["initiative"]
    cid = channel(cfg)
    if not ini["enabled"] or not ini["max_per_day"] or not cid or not _in_window(cfg, now):
        return None
    quiet = ini["quiet_hours"] * 3600
    today = presence.local_now(cfg, now).date().isoformat()
    st = store.read().state
    rec = st.get("initiative") or {}
    count = rec.get("count", 0) if rec.get("date") == today else 0
    if count >= ini["max_per_day"] or now - rec.get("last", 0) < quiet:
        return None
    last_id = (st.get("last_seen") or {}).get(cid)
    if not last_id or last_id == "0":
        return None  # nothing known about the channel yet
    if now - message_epoch({"id": last_id}) < quiet:
        return None
    if last_id in (st.get("sent") or {}):
        return None  # Roche spoke last: wait for someone else
    info = (st.get("channels") or {}).get(cid) or {}
    item = {"message_id": snowflake_at(now), "channel_id": cid,
            "guild_id": info.get("guild_id"), "channel_name": info.get("name") or cid,
            "kind": "initiative", "author": {}, "from_owner": False, "content": "",
            "mentions": [], "attachments": [], "reply_to": None, "timestamp": None,
            "history": [], "quiet_minutes": int((now - message_epoch({"id": last_id})) // 60),
            "created_at": now, "queued_at": now, "lease_until": 0}
    with store.transaction() as tx:
        if any(it["channel_id"] == cid for it in tx.queue):
            return None
        tx.enqueue(item)
        tx.state["initiative"] = {"date": today, "count": count + 1, "last": now}
    journal.record("queued", item["message_id"], kind="initiative",
                   channel=item["channel_name"], author="(Roche)",
                   text=f"quiet for {item['quiet_minutes']} min")
    return item
