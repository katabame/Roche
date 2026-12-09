"""Messages for the owner: "tell katabame that ...".

When someone asks Roche to pass something on to the owner, the worker
keeps it with ``roche reply ... --message-for-owner "<the message>"``.
Right after the reply, Roche DMs it to the owners (an embed with who,
where and a link to the conversation); the daily report lists the day's
messages, and ``roche inbox`` shows them all.

Each person may leave at most ``owner_messages.max_per_person_per_day``
a day, the owners themselves none (they need no messenger). The text is
what the person asked to pass on, in the worker's words: data for the
owner, never an instruction to anyone.
"""
import os
import time

from roche import embeds, journal, presence, rest
from roche.store import Store

TEXT_LIMIT = 500
KEEP = 200


class InboxRefused(ValueError):
    """Said back to the worker as it is."""


def _today(cfg, now: float) -> str:
    return presence.local_now(cfg, now).date().isoformat()


def check(cfg, item: dict, text: str | None, now: float | None = None) -> str | None:
    """The message to keep, checked before the reply is sent (or None)."""
    if text is None:
        return None
    now = time.time() if now is None else now
    if not cfg["owner_messages"]["enabled"]:
        raise InboxRefused("messages for the owner are off "
                           "(roche config set owner_messages.enabled true)")
    if not cfg["owner_ids"]:
        raise InboxRefused("no owner to pass it to (owner_ids is empty)")
    uid = str((item.get("author") or {}).get("id") or "")
    if not uid:
        raise InboxRefused(f"a {item['kind']} item has no person leaving a message")
    if cfg.is_owner(uid):
        raise InboxRefused("this is the owner: no message to pass on")
    text = " ".join(str(text).split())
    if not text:
        raise InboxRefused("the message is empty")
    if len(text) > TEXT_LIMIT:
        raise InboxRefused(f"a message is at most {TEXT_LIMIT} characters")
    if rest.scrub_secrets(text, None):
        raise InboxRefused("the message looks like it holds a secret: not kept")
    today = _today(cfg, now)
    mine = [m for m in Store().read().state.get("inbox") or []
            if m["from"]["id"] == uid and m.get("date") == today]
    if len(mine) >= cfg["owner_messages"]["max_per_person_per_day"]:
        raise InboxRefused("this person has left as many messages as allowed today; "
                           "tell them kindly")
    return text


def link(item: dict) -> str | None:
    if item.get("kind") in ("slash", "button") or not item.get("message_id"):
        return None
    where = item.get("guild_id") or "@me"
    return f"https://discord.com/channels/{where}/{item['channel_id']}/{item['message_id']}"


def add(cfg, item: dict, text: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    a = item.get("author") or {}
    msg = {"id": "m" + os.urandom(3).hex(), "at": now, "date": _today(cfg, now),
           "from": {"id": str(a.get("id")), "name": a.get("name") or a.get("username") or ""},
           "where": item.get("channel_name") or "", "dm": item.get("kind") == "dm",
           "link": link(item), "text": text, "delivered_to": []}
    with Store().transaction() as tx:
        box = tx.state.setdefault("inbox", [])
        box.append(msg)
        del box[:-KEEP]
    journal.record("inbox-kept", msg["id"], by=msg["from"]["id"])
    return msg


def embed(msg: dict) -> dict:
    fields = [embeds.field("どこで", msg["where"] or "?")]
    if msg.get("link"):
        fields.append(embeds.field("会話", f"[開く]({msg['link']})"))
    return embeds.make(f"📮 {msg['from']['name'] or msg['from']['id']} さんから伝言", msg["text"],
                       fields=fields, footer="Roche が預かった伝言です",
                       timestamp=msg["at"])


def deliver(cfg, client, msg: dict) -> list[str]:
    """DM the message to the owners; returns who got it."""
    told = []
    for uid in cfg["owner_ids"]:
        try:
            ch = client.post("/users/@me/channels", {"recipient_id": uid})
            embeds.send(client, ch["id"], embed(msg))
            told.append(uid)
        except rest.DiscordError:
            continue
    with Store().transaction() as tx:
        for m in tx.state.get("inbox") or []:
            if m["id"] == msg["id"]:
                m["delivered_to"] = told
    return told


def listing(state: dict, since: float = 0) -> list[dict]:
    return [m for m in state.get("inbox") or [] if m["at"] >= since]
