"""Which Discord messages wake the Muse, and what the worker is handed.

Shared by the gateway daemon (MESSAGE_CREATE events) and the REST poller
(fetched messages): both give a Discord message object plus where it was
posted, and ``ingest`` decides and enqueues under the store lock.
"""

import time

from roche import journal
from datetime import datetime

# Message types a person writes: DEFAULT, REPLY, CHAT_INPUT_COMMAND is not.
HUMAN_TYPES = (0, 19)
CONTENT_LIMIT = 4000
REPLY_SNIPPET = 500


def _mentions_bot(msg: dict, bot_id: str) -> bool:
    if any(str(u.get("id")) == bot_id for u in msg.get("mentions") or []):
        return True
    content = msg.get("content") or ""
    return f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content


def classify(msg: dict, cfg, bot_id: str, *, is_dm: bool, guild_id: str | None,
             parent_id: str | None = None) -> str | None:
    """The trigger kind ("dm", "mention", "reply", "channel"), or None."""
    author = msg.get("author") or {}
    author_id = str(author.get("id", ""))
    if not author_id or author_id == bot_id:
        return None
    if msg.get("type", 0) not in HUMAN_TYPES:
        return None
    if cfg["ignore_bots"] and (author.get("bot") or msg.get("webhook_id")):
        return None
    trig = cfg["triggers"]
    if is_dm:
        policy = trig["dm"]
        if policy == "all" or (policy == "owners" and cfg.is_owner(author_id)):
            return "dm"
        return None
    if cfg["guild_ids"] and str(guild_id) not in cfg["guild_ids"]:
        return None
    if trig["mention"] and _mentions_bot(msg, bot_id):
        return "mention"
    ref = msg.get("referenced_message") or {}
    if trig["reply"] and str((ref.get("author") or {}).get("id", "")) == bot_id:
        return "reply"
    channel_id = str(msg.get("channel_id", ""))
    if trig["channel"] and (channel_id in cfg["trigger_channel_ids"]
                            or (parent_id and parent_id in cfg["trigger_channel_ids"])):
        return "channel"
    return None


def _person(user: dict) -> dict:
    return {
        "id": str(user.get("id", "")),
        "name": user.get("global_name") or user.get("username") or "",
        "username": user.get("username") or "",
        "bot": bool(user.get("bot")),
    }


def message_epoch(msg: dict) -> float:
    ts = msg.get("timestamp")
    if ts:
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    # Snowflake: ms since the Discord epoch in the top bits.
    return ((int(msg["id"]) >> 22) + 1420070400000) / 1000


def compact(msg: dict, bot_id: str) -> dict:
    """A message as the worker sees it in ``history`` and ``roche context``."""
    a = msg.get("author") or {}
    ref = msg.get("referenced_message") or {}
    return {
        "id": str(msg["id"]),
        "author": a.get("global_name") or a.get("username"),
        "author_id": str(a.get("id", "")),
        "you": str(a.get("id", "")) == bot_id,
        "bot": bool(a.get("bot")),
        "content": (msg.get("content") or "")[:800],
        "reply_to": ref.get("id") or (msg.get("message_reference") or {}).get("message_id"),
        "attachments": [x.get("filename") for x in msg.get("attachments") or []],
        "timestamp": msg.get("timestamp"),
    }


def build_item(msg: dict, cfg, kind: str, *, channel_name: str,
               guild_id: str | None, now: float, history: list | None = None) -> dict:
    author = _person(msg.get("author") or {})
    ref = msg.get("referenced_message")
    item = {
        "message_id": str(msg["id"]),
        "channel_id": str(msg["channel_id"]),
        "guild_id": str(guild_id) if guild_id else None,
        "channel_name": channel_name,
        "kind": kind,
        "author": author,
        "from_owner": cfg.is_owner(author["id"]),
        "content": (msg.get("content") or "")[:CONTENT_LIMIT],
        "mentions": [_person(u) for u in msg.get("mentions") or []],
        "attachments": [
            {"filename": a.get("filename"), "url": a.get("url"),
             "content_type": a.get("content_type"), "size": a.get("size")}
            for a in msg.get("attachments") or []
        ],
        "reply_to": None,
        "timestamp": msg.get("timestamp"),
        "history": list(history or [])[-cfg["history_size"]:] if cfg["history_size"] else [],
        "created_at": message_epoch(msg),
        "queued_at": now,
        "lease_until": 0,
    }
    if isinstance(ref, dict):
        item["reply_to"] = {
            "message_id": str(ref.get("id", "")),
            "author": _person(ref.get("author") or {}),
            "content": (ref.get("content") or "")[:REPLY_SNIPPET],
        }
    return item


def ingest(store, cfg, bot_id: str, msg: dict, *, channel_name: str,
           guild_id: str | None, is_dm: bool, parent_id: str | None = None,
           now: float | None = None, history=None,
           backfilled: bool = False, allow_late: bool = True,
           in_thread: bool = False) -> dict | None:
    """Record ``msg`` as seen and enqueue it when it is a trigger.
    Returns the new queue item, or None.

    ``history``: the compact messages before ``msg`` (oldest first), or a
    callable returning them, called (outside the lock) only for a trigger.

    ``allow_late``: False for messages that were not missed but are just
    old (a channel read for the first time): only stale_seconds applies.

    ``in_thread``: the channel is a thread (``parent_id`` its channel)."""
    now = time.time() if now is None else now
    kind = classify(msg, cfg, bot_id, is_dm=is_dm, guild_id=guild_id,
                    parent_id=parent_id)
    age = now - message_epoch(msg)
    late = age > cfg["stale_seconds"]
    fresh = not late or (allow_late and age <= cfg["late_seconds"])
    cid, mid = str(msg["channel_id"]), str(msg["id"])
    with store.transaction() as tx:
        # A trigger is marked seen only together with its queue item below,
        # so one that fails on the way is still found by the next backfill.
        if not kind or tx.is_known(mid) or not fresh:
            tx.mark_seen(cid, mid)
        if not kind or tx.is_known(mid):
            return None
        if not fresh:
            tx.settle(mid)  # journal it once, not at every backfill
    if not fresh:
        journal.record("too-old", msg["id"], kind=kind, channel=channel_name,
                       author=_author(msg), text=journal.snippet(msg.get("content")),
                       created_at=round(message_epoch(msg)), age=round(age),
                       backfilled=backfilled)
        return None
    history_error = None
    if callable(history):
        try:
            history = history()
        except Exception as e:  # noqa: BLE001 - history is a help, the trigger is not
            history, history_error = [], f"{type(e).__name__}: {e}"[:160]
    item = build_item(msg, cfg, kind, channel_name=channel_name,
                      guild_id=guild_id, now=now, history=history)
    if in_thread and parent_id:
        item["thread_parent_id"] = str(parent_id)
    if backfilled:
        item["backfilled"] = True  # sent while the daemon was down
    if late:
        # Shown to the worker: answer with a word about the delay, or skip.
        item["late"] = True
        item["late_minutes"] = int(age // 60)
    from roche import guard

    with store.transaction() as tx:
        tx.mark_seen(cid, mid)
        if tx.is_known(mid):
            return None
        refused = guard.admit(cfg, tx.state, item, now)
        if refused:
            tx.settle(mid)
        elif not tx.enqueue(item):
            return None
        tx.remember_channel(cid, channel_name, item["guild_id"])
    if refused:
        journal.record(refused, msg["id"], kind=kind, channel=channel_name,
                       author=_author(msg), text=journal.snippet(msg.get("content")),
                       created_at=round(message_epoch(msg)))
        return None
    journal.record("queued", msg["id"], kind=kind, channel=channel_name,
                   author=_author(msg), text=journal.snippet(msg.get("content")),
                   created_at=round(message_epoch(msg)), backfilled=backfilled,
                   late_minutes=item.get("late_minutes"), history_error=history_error,
                   suspicious=item.get("suspicious"))
    return item


def _author(msg: dict) -> str:
    a = msg.get("author") or {}
    return a.get("global_name") or a.get("username") or str(a.get("id", "?"))
