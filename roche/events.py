"""Plans and birthdays people mention, so Roche can ask about them.

"I have an exam tomorrow" -> the worker keeps it with ``roche reply ...
--event 2026-12-10 "数学のテスト"``; on that day at events.followup_time
the hook queues an "event" item in the channel where it was said, and
the worker asks how it went. ``--birthday 03-14`` keeps a birthday,
greeted every year at events.birthday_time.

Kept in memory.json with the rest of what Roche knows about people: an
event heard in a DM is followed up in that DM only, ``--forget-me``
forgets a person's events too, and the owner sees them with
``roche events``. A one-time event whose day passed (the VM was down)
is dropped, never followed up late.
"""
import datetime as dt
import os
import re
import time

from roche import journal, memory, presence

TEXT_LIMIT = 120
MAX_DAYS_AHEAD = 366


class EventError(ValueError):
    """Said back to the worker as it is."""


def _today(cfg, now: float) -> dt.date:
    return presence.local_now(cfg, now).date()


def parse_date(text: str, cfg, now: float | None = None) -> str:
    """YYYY-MM-DD for "2026-12-10", "12-10", "12/10", "12月10日", "today",
    "tomorrow", "今日", "明日", "明後日", "3d" / "3日後"."""
    now = time.time() if now is None else now
    today = _today(cfg, now)
    t = text.strip().lower()
    rel = {"today": 0, "今日": 0, "きょう": 0, "tomorrow": 1, "明日": 1, "あした": 1,
           "あす": 1, "明後日": 2, "あさって": 2}
    if t in rel:
        return (today + dt.timedelta(days=rel[t])).isoformat()
    m = re.fullmatch(r"\+?(\d{1,3})\s*(d|日後)", t)
    if m:
        day = today + dt.timedelta(days=int(m[1]))
    else:
        m = re.fullmatch(r"(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})日?", t)
        if not m:
            raise EventError(f"bad date {text!r}: use 2026-12-10, 12-10, today, tomorrow or 3d")
        try:
            if m[1]:
                day = dt.date(int(m[1]), int(m[2]), int(m[3]))
            else:
                day = dt.date(today.year, int(m[2]), int(m[3]))
                if day < today:
                    day = day.replace(year=today.year + 1)
        except ValueError:
            raise EventError(f"no such date: {text!r}") from None
    if day < today:
        raise EventError(f"{day.isoformat()} has passed")
    if (day - today).days > MAX_DAYS_AHEAD:
        raise EventError("an event can be at most a year ahead")
    return day.isoformat()


def parse_birthday(text: str) -> str:
    """MM-DD for "03-14", "3/14", "3月14日"."""
    m = re.fullmatch(r"(\d{1,2})[-/月](\d{1,2})日?", text.strip())
    if not m:
        raise EventError(f"bad birthday {text!r}: use 03-14")
    try:
        dt.date(2024, int(m[1]), int(m[2]))  # a leap year: 02-29 is fine
    except ValueError:
        raise EventError(f"no such day: {text!r}") from None
    return f"{int(m[1]):02d}-{int(m[2]):02d}"


def check_request(cfg, item: dict, events: list, birthday: str | None,
                  now: float | None = None) -> list[dict]:
    """The events of `reply --event/--birthday`, checked before anything is sent."""
    if not events and not birthday:
        return []
    if not cfg["events"]["enabled"]:
        raise EventError("events are off (roche config set events.enabled true)")
    if not (item.get("author") or {}).get("id"):
        raise EventError(f"a {item['kind']} item has no person to keep an event for")
    out = []
    for when, text in events:
        out.append({"date": parse_date(when, cfg, now), "yearly": False,
                    "text": memory.check_text(text, TEXT_LIMIT, "event")})
    if birthday:
        out.append({"date": parse_birthday(birthday), "yearly": True, "text": "誕生日"})
    return out


def add(cfg, item: dict, wanted: list[dict], now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    a = item.get("author") or {}
    uid = str(a["id"])
    added = []
    with memory.changing() as mem:
        evs = mem["events"]
        mine = [e for e in evs if e["user_id"] == uid]
        for w in wanted:
            if w["yearly"]:
                for old in [e for e in mine if e["yearly"]]:
                    evs.remove(old)  # one birthday per person
                    mine.remove(old)
            elif any(e["date"] == w["date"] and e["text"] == w["text"] for e in mine):
                continue
            if len(mine) >= cfg["events"]["max_per_user"]:
                raise EventError(f"at most {cfg['events']['max_per_user']} events per person")
            ev = {"id": "e" + os.urandom(3).hex(), "user_id": uid,
                  "name": a.get("name") or a.get("username") or "",
                  "channel_id": item["channel_id"], "guild_id": item.get("guild_id"),
                  "channel_name": item.get("channel_name") or "",
                  "private": item.get("kind") == "dm", "at": now, **w}
            evs.append(ev)
            mine.append(ev)
            added.append(ev)
    for ev in added:
        journal.record("event-set", ev["id"], date=ev["date"], yearly=ev["yearly"])
    return added


def cancel(event_id: str) -> bool:
    with memory.changing() as mem:
        before = len(mem["events"])
        mem["events"] = [e for e in mem["events"] if e["id"] != event_id]
        return len(mem["events"]) < before


def listing(mem: dict, user_id: str | None = None) -> list[dict]:
    evs = [e for e in mem.get("events") or [] if not user_id or e["user_id"] == user_id]
    return sorted(evs, key=lambda e: (e["yearly"], e["date"]))


def for_person(mem: dict, user_id: str, in_dm: bool) -> list[dict]:
    """A person's events as the worker sees them next to their message."""
    return [{"id": e["id"], "date": e["date"], "yearly": e["yearly"], "text": e["text"]}
            for e in listing(mem, user_id) if not e.get("private") or in_dm]


# -- the day comes ------------------------------------------------------------------
def _is_today(ev: dict, today: dt.date) -> bool:
    if not ev["yearly"]:
        return ev["date"] == today.isoformat()
    md = ev["date"]
    if md == "02-29" and not (today.year % 4 == 0 and (today.year % 100 or today.year % 400 == 0)):
        md = "02-28"
    return today.strftime("%m-%d") == md and ev.get("fired_year") != today.year


def _due(cfg, ev: dict, now: float) -> bool:
    local = presence.local_now(cfg, now)
    clock = cfg["events"]["birthday_time" if ev["yearly"] else "followup_time"]
    return _is_today(ev, local.date()) and local.strftime("%H:%M") >= clock


def maybe_queue(cfg, store, now: float | None = None) -> list[dict]:
    """Queue an "event" item for each event due now; returns them."""
    from roche.initiative import enqueue_own, own_item

    now = time.time() if now is None else now
    if not cfg["events"]["enabled"]:
        return []
    today = _today(cfg, now).isoformat()
    evs = memory.read()["events"]
    if not any(_due(cfg, e, now) or (not e["yearly"] and e["date"] < today) for e in evs):
        return []  # the usual case: no lock, no write
    due = []
    with memory.changing() as mem:
        keep = []
        for e in mem["events"]:
            if _due(cfg, e, now):
                due.append(dict(e))
                if e["yearly"]:
                    e["fired_year"] = int(today[:4])
                    keep.append(e)
            elif e["yearly"] or e["date"] >= today:
                keep.append(e)
        mem["events"] = keep
    if not due:
        return []
    st = store.read().state
    items = []
    for e in due:
        item = own_item(st, e["channel_id"], "event", now,
                        author={"id": e["user_id"], "name": e["name"], "username": "",
                                "bot": False},
                        from_owner=cfg.is_owner(e["user_id"]),
                        event={"id": e["id"], "text": e["text"], "date": e["date"],
                               "birthday": e["yearly"],
                               "heard_days_ago": int((now - e["at"]) // 86400)})
        if e.get("private"):
            item["kind_note"] = "heard in a DM: this is that DM"
        items.append(item)
    with store.transaction() as tx:
        for item in items:
            enqueue_own(tx, item)
    for item in items:
        journal.record("queued", item["message_id"], kind="event", channel=item["channel_name"],
                       author=item["author"]["name"] or item["author"]["id"],
                       text=journal.snippet(item["event"]["text"]))
    return items
