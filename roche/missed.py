"""Saying sorry for messages nobody answered.

When a person's trigger waits longer than stale_seconds (the VM was being
switched, the worker chat was stuck), the store drops it and notes it per
channel (``Tx.note_missed``). Once Roche can act again, the hook queues
one "missed" item per channel listing them, and the worker posts a
single short apology, answering what still matters. Messages older than
MAX_AGE by then are let go without a word. The apology itself is never
apologised for (it is not a person's message).
"""
import time

from roche import journal

MAX_AGE = 24 * 3600


def maybe_queue(cfg, store, now: float | None = None) -> list[dict]:
    from roche.initiative import enqueue_own, own_item

    now = time.time() if now is None else now
    st = store.read().state
    if not st.get("missed"):
        return []
    items = []
    with store.transaction() as tx:
        missed = tx.state.get("missed") or {}
        for cid in list(missed):
            rows = [r for r in missed[cid] if now - (r.get("created_at") or 0) < MAX_AGE]
            if not cfg["missed_apology"] or not rows:
                del missed[cid]
                continue
            if any(it["channel_id"] == cid for it in tx.queue):
                continue  # something there is being answered: wait for it
            del missed[cid]
            people = {}
            for r in rows:
                a = r.get("author") or {}
                if a.get("id"):
                    people[a["id"]] = {"id": a["id"], "name": a.get("name") or "",
                                       "username": "", "bot": False}
            item = own_item(tx.state, cid, "missed", now, guild_id=rows[-1].get("guild_id"),
                            channel_name=rows[-1].get("channel_name") or cid,
                            mentions=list(people.values()),
                            missed=[{"message_id": r["message_id"], "author": r["author"],
                                     "content": r["content"],
                                     "minutes_ago": int((now - (r.get("created_at") or now)) // 60),
                                     "messages_before": r.get("earlier", 0)}
                                    for r in rows])
            if enqueue_own(tx, item):
                items.append(item)
        if not missed:
            tx.state.pop("missed", None)
    for item in items:
        journal.record("queued", item["message_id"], kind="missed", channel=item["channel_name"],
                       author="(Roche)", text=f"{len(item['missed'])} unanswered")
    return items
