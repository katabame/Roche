"""Answer later: "let me look that up and get back to you".

For a question that needs research or time, the worker first replies
briefly and adds ``--later <when> --later-note "<what to do>"``. At that
time the hook hands the question back as a "later" item: the original
message, what the worker said, and its note. The worker's answer then
replies to the original message (or mentions the person when there was
none, as for /roche talk).

A promise to a person: it waits out a mute (it is not dropped) and is
not held back by the daily wake limit. At most PER_CHANNEL waiting per
channel and KEEP in all; between MIN_DELAY and MAX_DELAY ahead.
"""
import time

from roche import journal
from roche.store import NO_MESSAGE_KINDS

MIN_DELAY = 60
MAX_DELAY = 24 * 3600
PER_CHANNEL = 5
KEEP = 50
NOTE_LIMIT = 300


class LaterRefused(ValueError):
    """Said back to the worker as it is."""


def check(cfg, store, item: dict, when: str | None, note: str | None,
          now: float | None = None) -> tuple[float, str] | None:
    """(when, note) of `reply --later`, checked before anything is sent."""
    if when is None:
        if note:
            raise LaterRefused("--later-note needs --later <when>")
        return None
    from roche import reminders

    now = time.time() if now is None else now
    if not (item.get("author") or {}).get("id"):
        raise LaterRefused(f"a {item['kind']} item has no person to get back to")
    try:
        at = reminders.parse_when(when, cfg, now)
    except reminders.ReminderError as e:
        raise LaterRefused(str(e)) from None
    if not MIN_DELAY <= at - now <= MAX_DELAY:
        raise LaterRefused("--later is from 1 minute to 24 hours ahead (5m, 30m, 2h)")
    note = " ".join((note or "").split())
    if len(note) > NOTE_LIMIT:
        raise LaterRefused(f"--later-note is at most {NOTE_LIMIT} characters")
    waiting = store.read().state.get("later") or []
    if sum(1 for w in waiting if w["item"]["channel_id"] == item["channel_id"]) >= PER_CHANNEL:
        raise LaterRefused("too many answers already promised in this channel; answer now")
    if len(waiting) >= KEEP:
        raise LaterRefused("too many answers already promised; answer now")
    return at, note


def add(store, item: dict, at: float, note: str, said: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    keep = {k: item.get(k) for k in ("message_id", "channel_id", "guild_id", "channel_name",
                                      "kind", "author", "from_owner", "content", "attachments",
                                      "reply_to", "earlier", "thread_parent_id")}
    with store.transaction() as tx:
        tx.state.setdefault("later", []).append(
            {"at": at, "asked_at": now, "note": note, "said": said[:800], "item": keep})
    journal.record("later-set", item["message_id"], minutes=round((at - now) / 60))


def maybe_queue(cfg, store, now: float | None = None) -> list[dict]:
    from roche import guard
    from roche.initiative import enqueue_own, own_item

    now = time.time() if now is None else now
    st = store.read().state
    if not any(w["at"] <= now for w in st.get("later") or []) or guard.muted_until(st, now):
        return []
    items = []
    with store.transaction() as tx:
        waiting = tx.state.get("later") or []
        due = [w for w in waiting if w["at"] <= now]
        tx.state["later"] = [w for w in waiting if w["at"] > now]
        if not tx.state["later"]:
            del tx.state["later"]
        for w in due:
            o = w["item"]
            has_message = o.get("kind") not in NO_MESSAGE_KINDS
            item = own_item(tx.state, o["channel_id"], "later", now,
                            guild_id=o.get("guild_id"),
                            channel_name=o.get("channel_name") or o["channel_id"],
                            author=o.get("author") or {}, from_owner=o.get("from_owner", False),
                            content=o.get("content") or "", attachments=o.get("attachments") or [],
                            reply_to=o.get("reply_to"), earlier=o.get("earlier") or [],
                            thread_parent_id=o.get("thread_parent_id"),
                            origin_message_id=o["message_id"] if has_message else None,
                            later={"note": w["note"], "you_said": w["said"],
                                   "asked_minutes_ago": int((now - w["asked_at"]) // 60)})
            if enqueue_own(tx, item):
                items.append(item)
    for item in items:
        journal.record("queued", item["message_id"], kind="later", channel=item["channel_name"],
                       author=(item["author"] or {}).get("name") or "?",
                       text=journal.snippet(item["content"]))
    return items
