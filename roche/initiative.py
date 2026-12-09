"""Roche speaks first: when the chosen channel has been quiet for a while,
within the allowed hours and at most a few times a day, the hook queues
an "initiative" item, and the worker opens a conversation (or skips).

Never when the last message is Roche's own opener that nobody answered
(no monologue), and never while a trigger in that channel is still open.
Roche's ordinary replies do not count: in a channel where Roche answers
everyone, its reply is usually the last message. Uses no network: the last message
comes from the state the daemon or the poller keeps.
"""

import time

from roche import journal, presence
from roche.triggers import message_epoch

DISCORD_EPOCH_MS = 1420070400000
OPENERS_KEPT = 20  # ids of Roche's recent openers


def snowflake_at(now: float) -> str:
    """A snowflake-shaped id for this moment (sorts with real messages)."""
    return str((int(now * 1000) - DISCORD_EPOCH_MS) << 22)


def own_item(state: dict, cid: str, kind: str, now: float, **extra) -> dict:
    """A queue item for something Roche starts itself (initiative, news,
    events, routines, apologies) in channel ``cid``."""
    info = (state.get("channels") or {}).get(cid) or {}
    dm = (state.get("dm_channels") or {}).get(cid)
    name = info.get("name") or (f"DM with {dm.get('name') or dm.get('user_id')}" if dm else cid)
    item = {"message_id": snowflake_at(now), "channel_id": cid,
            "guild_id": info.get("guild_id"), "channel_name": name,
            "kind": kind, "author": {}, "from_owner": False, "content": "",
            "mentions": [], "attachments": [], "reply_to": None, "timestamp": None,
            "history": [], "created_at": now, "queued_at": now, "lease_until": 0}
    item.update(extra)
    return item


def enqueue_own(tx, item: dict) -> bool:
    """Queue ``item`` under a free id (several may be made in one moment)."""
    mid = int(item["message_id"])
    while tx.is_known(str(mid)):
        mid += 1
    item["message_id"] = str(mid)
    return tx.enqueue(item)


def remember_opener(store, message_ids: list[str]) -> None:
    """The messages Roche sent to open a conversation (from `roche reply`)."""
    with store.transaction() as tx:
        kept = tx.state.get("initiative_sent") or []
        tx.state["initiative_sent"] = (kept + [str(m) for m in message_ids])[-OPENERS_KEPT:]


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
    if last_id in (st.get("initiative_sent") or []):
        return None  # Roche's last opener is still unanswered: no monologue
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
