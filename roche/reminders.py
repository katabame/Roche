"""Reminders: the worker sets one for the person who asked (`roche remind`),
and at that time Roche posts the worker's words with a mention, in the
channel (or DM) where it was asked.

They live in the state (``reminders``), so they survive restarts and VM
reboots. The gateway daemon fires due ones every few seconds; in rest
mode the hook does. One that comes due while nothing runs is sent as
soon as something does, marked late.
"""

import datetime as dt
import os
import re
import time

from roche import embeds, journal, presence, rest

LEASE = 60.0        # seconds a firing reminder is held before another try
LATE_NOTE = 120.0   # mark a reminder late after this many seconds
TEXT_LIMIT = 1500

REL = re.compile(r"^\+?\s*(\d+)\s*(s|sec|m|min|h|hr|hour|hours|d|day|days)$", re.I)
CLOCK = re.compile(r"^(?:(today|tomorrow|今日|明日)\s*)?([01]?\d|2[0-3]):([0-5]\d)$", re.I)
DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T]([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")


class ReminderError(ValueError):
    pass


def parse_when(text: str, cfg, now: float | None = None) -> float:
    """Epoch seconds for "30m", "+2h", "1d", "21:00", "tomorrow 07:30",
    "明日 7:30" or "2026-12-24 18:00" (local time: the config's timezone)."""
    now = time.time() if now is None else now
    t = text.strip()
    m = REL.match(t)
    if m:
        unit = m[2].lower()[0]
        return now + int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    local = presence.local_now(cfg, now)
    m = CLOCK.match(t)
    if m:
        at = local.replace(hour=int(m[2]), minute=int(m[3]), second=0, microsecond=0)
        day = (m[1] or "").lower()
        if day in ("tomorrow", "明日"):
            at += dt.timedelta(days=1)
        elif not day and at.timestamp() <= now:
            at += dt.timedelta(days=1)  # "07:00" said at 23:00 means tomorrow
        return at.timestamp()
    m = DATE.match(t)
    if m:
        at = local.replace(year=int(m[1]), month=int(m[2]), day=int(m[3]), hour=int(m[4]),
                           minute=int(m[5]), second=int(m[6] or 0), microsecond=0)
        return at.timestamp()
    try:
        at = dt.datetime.fromisoformat(t)
    except ValueError:
        raise ReminderError(
            f"cannot read the time {text!r}: use 30m, 2h, 1d, 21:00, "
            "\"tomorrow 07:30\" or \"2026-12-24 18:00\"") from None
    if at.tzinfo is None:
        at = at.replace(tzinfo=local.tzinfo)
    return at.timestamp()


def add(store, cfg, item: dict, when: str, text: str, now: float | None = None) -> dict:
    """A reminder for the author of the trigger ``item``, where it was asked."""
    now = time.time() if now is None else now
    at = parse_when(when, cfg, now)
    if at <= now + 5:
        raise ReminderError("that time has already passed")
    if at - now > cfg["reminders_max_days"] * 86400:
        raise ReminderError(f"at most {cfg['reminders_max_days']} days ahead")
    text = text.strip()
    if not text:
        raise ReminderError("the reminder needs words to send")
    if len(text) > TEXT_LIMIT:
        raise ReminderError(f"keep the reminder under {TEXT_LIMIT} characters")
    user = str((item.get("author") or {}).get("id") or "")
    if not user:
        raise ReminderError("that trigger has no person to remind")
    rem = {"id": "r" + os.urandom(3).hex(), "user_id": user,
           "user_name": (item.get("author") or {}).get("name") or "",
           "channel_id": item["channel_id"], "guild_id": item.get("guild_id"),
           "at": round(at), "text": text, "created_at": round(now),
           "asked_in": item["message_id"]}
    with store.transaction() as tx:
        rems = tx.state.setdefault("reminders", [])
        if sum(1 for r in rems if r["user_id"] == user) >= cfg["reminders_max_per_user"]:
            raise ReminderError(f"{rem['user_name'] or 'this person'} already has "
                                f"{cfg['reminders_max_per_user']} reminders")
        rems.append(rem)
        rems.sort(key=lambda r: r["at"])
    journal.record("reminder-set", rem["id"], at=rem["at"], channel=item.get("channel_name"),
                   author=rem["user_name"], text=journal.snippet(text))
    return rem


def cancel(store, rid: str) -> dict | None:
    with store.transaction() as tx:
        rems = tx.state.setdefault("reminders", [])
        for r in rems:
            if r["id"] == rid:
                rems.remove(r)
                journal.record("reminder-cancelled", rid)
                return r
    return None


def listing(state: dict, user_id: str | None = None) -> list[dict]:
    return [r for r in state.get("reminders") or []
            if user_id is None or r["user_id"] == str(user_id)]


def _take_due(store, now: float) -> list[dict]:
    with store.transaction() as tx:
        due = []
        for r in tx.state.get("reminders") or []:
            if r["at"] <= now and r.get("firing_until", 0) <= now:
                r["firing_until"] = now + LEASE
                due.append(dict(r))
        return due


def _done(store, rid: str) -> None:
    with store.transaction() as tx:
        tx.state["reminders"] = [r for r in tx.state.get("reminders") or [] if r["id"] != rid]


def fire_due(client, store, now: float | None = None) -> list[str]:
    """Send every reminder that is due. Returns what happened, for logs."""
    now = time.time() if now is None else now
    if not any(r["at"] <= now for r in store.read().state.get("reminders") or []):
        return []
    done = []
    for r in _take_due(store, now):
        late = now - r["at"]
        footer = "⏰ リマインダー" + (f"（{int(late // 60)}分遅れ）" if late > LATE_NOTE else "")
        card = embeds.make(None, r["text"], footer=footer, timestamp=r["at"])
        why = rest.scrub_secrets(r["text"], getattr(client.auth, "token", None))
        if why:
            _done(store, r["id"])
            journal.record("reminder-failed", r["id"], error=f"refused: {why}")
            done.append(f"{r['id']} refused")
            continue
        try:
            msg = embeds.send(client, r["channel_id"], card, content=f"<@{r['user_id']}>",
                              allowed_mentions={"parse": [], "users": [r["user_id"]]})
        except rest.DiscordError as e:
            if e.status in (403, 404):  # the channel is gone or closed to the bot
                _done(store, r["id"])
                journal.record("reminder-failed", r["id"], error=f"HTTP {e.status}")
                done.append(f"{r['id']} dropped: HTTP {e.status}")
            else:
                done.append(f"{r['id']} retry later: {e}")
            continue
        _done(store, r["id"])
        with store.transaction() as tx:
            tx.remember_sent(r["channel_id"], [str(msg["id"])])
        journal.record("reminder-fired", r["id"], late=round(late))
        done.append(f"{r['id']} sent")
    return done
