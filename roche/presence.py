"""What the bot shows in the member list, and where that comes from.

Three layers, the first that applies wins:

1. a temporary *mood*: ``roche presence --for``, or the worker's
   ``roche reply --presence`` (lasts ``presence_mood_minutes``);
2. the ``presence_schedule`` slot of the current time of day;
3. the base ``presence`` of the config (``roche presence TEXT``).

The gateway daemon checks every few seconds and sends a presence update
(op 3) when the result changes, so no restart is needed.
"""

import datetime as dt
import json
import re
import time

from roche import config

TYPES = {"custom": 4, "playing": 0, "listening": 2, "watching": 3, "competing": 5}
STATUSES = ("online", "idle", "dnd", "invisible")
POLICIES = ("often", "sometimes", "never")
MAX_TEXT = 128
CLOCK = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
OFFSET = re.compile(r"^[+-](0[0-9]|1[0-4]):[0-5][0-9]$")


class PresenceError(ValueError):
    pass


def mood_path():
    return config.home() / "presence.json"


# -- shapes -------------------------------------------------------------------
def check_entry(p: dict, where: str) -> list[str]:
    errors = []
    if p.get("status", "online") not in STATUSES:
        errors.append(f"{where}.status must be one of {', '.join(STATUSES)}")
    if p.get("type", "custom") not in TYPES:
        errors.append(f"{where}.type must be one of {', '.join(TYPES)}")
    text = p.get("activity", "")
    if not isinstance(text, str) or len(text) > MAX_TEXT:
        errors.append(f"{where}.activity must be text of at most {MAX_TEXT} characters")
    return errors


def check_schedule(slots) -> list[str]:
    if not isinstance(slots, list):
        return ["presence_schedule must be a list"]
    errors = []
    for i, s in enumerate(slots):
        where = f"presence_schedule[{i}]"
        if not isinstance(s, dict):
            errors.append(f"{where} must be an object")
            continue
        for key in ("from", "to"):
            if not CLOCK.match(str(s.get(key, ""))):
                errors.append(f"{where}.{key} must be a time like 07:30")
        errors += check_entry(s, where)
    return errors


def check_timezone(tz: str) -> list[str]:
    if tz == "" or OFFSET.match(tz):
        return []
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(tz)
        return []
    except Exception:  # noqa: BLE001 - zoneinfo missing or unknown name
        return [f"timezone {tz!r} is unknown: use a name like Asia/Tokyo, an offset "
                "like +09:00, or \"\" for the VM's local time"]


def normalize(p: dict) -> dict:
    return {"status": p.get("status", "online"), "type": p.get("type", "custom"),
            "activity": p.get("activity", "")}


def payload(p: dict) -> dict:
    """The Gateway presence object."""
    p = normalize(p)
    activities = []
    if p["activity"]:
        if p["type"] == "custom":
            activities = [{"name": "Custom Status", "type": 4, "state": p["activity"]}]
        else:
            activities = [{"name": p["activity"], "type": TYPES[p["type"]]}]
    return {"since": None, "activities": activities, "status": p["status"], "afk": False}


def describe(p: dict) -> str:
    p = normalize(p)
    verb = {"custom": "", "playing": "Playing ", "listening": "Listening to ",
            "watching": "Watching ", "competing": "Competing in "}[p["type"]]
    return f"{p['status']}" + (f", {verb}{p['activity']}" if p["activity"] else "")


# -- time ---------------------------------------------------------------------
def local_now(cfg, now: float | None = None) -> dt.datetime:
    now = time.time() if now is None else now
    tz = cfg["timezone"]
    if not tz:
        return dt.datetime.fromtimestamp(now).astimezone()
    if OFFSET.match(tz):
        sign = 1 if tz[0] == "+" else -1
        h, m = int(tz[1:3]), int(tz[4:6])
        zone = dt.timezone(sign * dt.timedelta(hours=h, minutes=m))
    else:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(tz)
    return dt.datetime.fromtimestamp(now, zone)


def _minutes(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def scheduled(cfg, now: float | None = None) -> dict | None:
    """The first schedule slot covering the current time; ``to`` is
    exclusive and a slot may run past midnight (23:00 to 07:00)."""
    t = local_now(cfg, now)
    m = t.hour * 60 + t.minute
    for s in cfg["presence_schedule"]:
        a, b = _minutes(s["from"]), _minutes(s["to"])
        if (a <= m < b) if a < b else (m >= a or m < b):
            return s
    return None


# -- the mood -----------------------------------------------------------------
def read_mood(now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    try:
        mood = json.loads(mood_path().read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(mood, dict) or float(mood.get("until", 0)) <= now:
        return None
    return mood


def set_mood(p: dict, seconds: float, *, by: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    errors = check_entry(p, "presence")
    if errors:
        raise PresenceError("; ".join(errors))
    mood = {**normalize(p), "until": now + seconds, "set_at": now, "by": by}
    config.ensure_home()
    config.atomic_write(mood_path(), json.dumps(mood, ensure_ascii=False))
    return mood


def last_mood_at() -> float:
    try:
        return float(json.loads(mood_path().read_text()).get("set_at", 0))
    except (FileNotFoundError, ValueError, AttributeError):
        return 0.0


def clear_mood() -> bool:
    try:
        mood_path().unlink()
        return True
    except FileNotFoundError:
        return False


def effective(cfg, now: float | None = None) -> tuple[dict, str]:
    """(presence, where it comes from: mood / schedule / base), with a
    line from presence_pool when it would show no text."""
    now = time.time() if now is None else now
    mood = read_mood(now)
    if _muted(now):
        p, source = dict(MUTED), "mute"
    elif mood:
        p, source = normalize(mood), "mood"
    else:
        slot = scheduled(cfg, now)
        if slot:
            p, source = normalize(slot), f"schedule {slot['from']}-{slot['to']}"
        else:
            p, source = normalize(cfg["presence"]), "base"
    if not p["activity"] and cfg["presence_always"]:
        line = pool_line(cfg, now)
        if line:
            p = {**p, "type": line.get("type", "custom"), "activity": line["activity"]}
            source += " + pool"
    return p, source


MUTED = {"status": "idle", "activity": "おやすみ中（ミュート）", "type": "custom"}


def _muted(now: float) -> bool:
    from roche import guard
    from roche.store import Store

    try:
        return bool(guard.muted_until(Store().read().state, now))
    except OSError:
        return False


def pool_line(cfg, now: float) -> dict | None:
    """The pool's line for this time: all daemons and CLIs agree without
    any state, and it changes every presence_pool_minutes."""
    pool = [x if isinstance(x, dict) else {"activity": x} for x in cfg["presence_pool"]]
    pool = [x for x in pool if x.get("activity")]
    if not pool:
        return None
    period = cfg["presence_pool_minutes"] * 60
    return pool[int(now // period) % len(pool)]


def check_pool(pool) -> list[str]:
    if not isinstance(pool, list):
        return ["presence_pool must be a list"]
    errors = []
    for i, x in enumerate(pool):
        if isinstance(x, str):
            x = {"activity": x}
        if not isinstance(x, dict):
            errors.append(f"presence_pool[{i}] must be text or an object")
            continue
        errors += check_entry(x, f"presence_pool[{i}]")
    return errors
