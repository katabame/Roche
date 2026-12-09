"""Scheduled news: at set times the hook queues a "news" item, and the
worker looks up the latest news on the owner's topics with its own tools
and posts it in its own words (or skips when there is nothing new).

Schedule: every ``every_minutes`` (counted from local midnight) inside
``from``-``to``, or at the listed ``times``. A slot is taken once; one
missed by more than GRACE (the VM was down) is skipped, not caught up.
Uses no network here: the worker does the research.
"""
import time

from roche import journal, presence
from roche.initiative import snowflake_at

GRACE = 30 * 60
POSTS_KEPT = 5     # earlier posts shown to the worker, to avoid repeats
POST_SNIPPET = 600


def _minutes(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def _slots(cfg) -> list[int]:
    """Today's slots, in minutes after local midnight."""
    n = cfg["news"]
    if n["times"]:
        return sorted({_minutes(t) for t in n["times"]})
    a, b = _minutes(n["from"]), _minutes(n["to"])
    step = n["every_minutes"]
    return [m for m in range(0, 24 * 60, step) if (a <= m < b if a < b else m >= a or m < b)]


def due_slot(cfg, state: dict, now: float) -> float | None:
    """The time of the slot to post for now, or None."""
    local = presence.local_now(cfg, now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    past = [midnight + m * 60 for m in _slots(cfg) if midnight + m * 60 <= now]
    if not past:
        return None
    slot = past[-1]
    done = (state.get("news") or {}).get("last_slot", 0)
    if slot <= done or now - slot > GRACE:
        return None
    return slot


def channel(cfg) -> str | None:
    n = cfg["news"]
    return n["channel_id"] or (cfg["trigger_channel_ids"][0]
                               if cfg["trigger_channel_ids"] else None)


def maybe_queue(cfg, store, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    n = cfg["news"]
    cid = channel(cfg)
    if not n["enabled"] or not cid:
        return None
    st = store.read().state
    slot = due_slot(cfg, st, now)
    if slot is None:
        return None
    rec = st.get("news") or {}
    info = (st.get("channels") or {}).get(cid) or {}
    item = {"message_id": snowflake_at(now), "channel_id": cid,
            "guild_id": info.get("guild_id"), "channel_name": info.get("name") or cid,
            "kind": "news", "author": {}, "from_owner": False, "content": "",
            "mentions": [], "attachments": [], "reply_to": None, "timestamp": None,
            "history": [], "topics": n["topics"], "max_items": n["max_items"],
            "since": rec.get("last_posted_at"),
            "posted_before": [p["text"] for p in rec.get("posts") or []],
            "created_at": now, "queued_at": now, "lease_until": 0}
    with store.transaction() as tx:
        news = tx.state.setdefault("news", {})
        if news.get("last_slot", 0) >= slot:
            return None  # another hook run took it
        news["last_slot"] = slot
        if any(it["channel_id"] == cid and it["kind"] == "news" for it in tx.queue):
            return None  # the last one is still being written
        tx.enqueue(item)
    journal.record("queued", item["message_id"], kind="news", channel=item["channel_name"],
                   author="(Roche)", text=journal.snippet(n["topics"] or "news"))
    return item


def remember_post(store, text: str, now: float | None = None) -> None:
    """What the worker posted, so the next round does not repeat it."""
    now = time.time() if now is None else now
    with store.transaction() as tx:
        news = tx.state.setdefault("news", {})
        posts = (news.get("posts") or []) + [{"at": now, "text": text[:POST_SNIPPET]}]
        news["posts"] = posts[-POSTS_KEPT:]
        news["last_posted_at"] = now
