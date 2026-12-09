"""Day-by-day counts for the weekly and monthly reports.

The journal keeps only the last couple of thousand lines, so the hook
folds it, every ROLL_EVERY seconds, into per-day counts in
``$ROCHE_HOME/stats.json`` (mode 600), kept KEEP_DAYS. Only local files
are read: the hook never waits on the network for this.

stats.json: {"rolled_at": ts, "days": {"2026-12-09": {
    "triggers", "replied", "skipped", "reacted", "lost", "refused",
    "wakes", "own": {kind: n}, "people": {name: n}, "channels": {name: n},
    "latency": [seconds, ...]}}}
"""
import json
import time

from roche import config, journal, presence
from roche.store import POSTED_KINDS

ROLL_EVERY = 30 * 60
KEEP_DAYS = 400
LATENCY_PER_DAY = 300
TOP_PER_DAY = 50
LOST = ("expired", "too-old", "error", "reply-failed")
REFUSED = ("muted", "capped", "flood", "suspicious")


def path():
    return config.home() / "stats.json"


def read() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("rolled_at", 0)
    data.setdefault("days", {})
    return data


def _day(days: dict, date: str) -> dict:
    d = days.setdefault(date, {})
    for k in ("triggers", "replied", "skipped", "reacted", "lost", "refused", "wakes"):
        d.setdefault(k, 0)
    for k in ("own", "people", "channels"):
        d.setdefault(k, {})
    d.setdefault("latency", [])
    return d


def _bump(counts: dict, key: str) -> None:
    if key:
        counts[key] = counts.get(key, 0) + 1


def due(data: dict, now: float) -> bool:
    return now - data["rolled_at"] >= ROLL_EVERY


def roll(cfg, state: dict, now: float | None = None) -> dict:
    """Fold what happened since the last roll into stats.json; returns it."""
    now = time.time() if now is None else now
    data = read()
    since = data["rolled_at"]
    days = data["days"]

    def date_of(ts: float) -> str:
        return presence.local_now(cfg, ts).date().isoformat()

    newest = now
    for r in journal.read():
        at = r.get("at", 0)
        if at <= since:
            continue
        newest = max(newest, at)  # times are rounded: one may be a hair after now
        d = _day(days, date_of(at))
        ev = r["event"]
        if ev == "queued":
            if r.get("kind") in POSTED_KINDS:
                _bump(d["own"], r["kind"])
            else:
                d["triggers"] += 1
                _bump(d["people"], r.get("author") or "?")
                _bump(d["channels"], r.get("channel") or "?")
        elif ev == "replied":
            d["replied"] += 1
        elif ev == "skipped":
            d["skipped"] += 1
            if "react" in (r.get("reason") or ""):
                d["reacted"] += 1
        elif ev in LOST:
            d["lost"] += 1
        elif ev in REFUSED:
            d["refused"] += 1
    lat_since = data.get("latency_rolled_at", since)
    lat_newest = lat_since
    for x in state.get("latency") or []:
        if lat_since < x.get("at", 0) and not x.get("backfilled"):
            lat_newest = max(lat_newest, x["at"])
            lat = _day(days, date_of(x["at"]))["latency"]
            lat.append(x["total"])
            del lat[:-LATENCY_PER_DAY]
    w = state.get("wakes") or {}
    if w.get("date"):
        d = _day(days, w["date"])
        d["wakes"] = max(d["wakes"], w.get("count", 0))
    for d in days.values():
        for k in ("people", "channels"):
            if len(d[k]) > TOP_PER_DAY:
                d[k] = dict(sorted(d[k].items(), key=lambda kv: -kv[1])[:TOP_PER_DAY])
    for old in sorted(days)[:-KEEP_DAYS]:
        del days[old]
    data["rolled_at"] = newest
    data["latency_rolled_at"] = lat_newest
    config.ensure_home()
    config.atomic_write(path(), json.dumps(data, ensure_ascii=False))
    return data


def maybe_roll(cfg, store, now: float) -> None:
    """The hook's call: roll when it is time (and a summary will want it)."""
    s = cfg["summary_report"]
    if not (s["weekly"] or s["monthly"]):
        return
    if due(read(), now):
        roll(cfg, store.read().state, now)


def total(days: dict, dates: list[str]) -> dict:
    """The counts of ``dates`` added up."""
    out = _day({}, "x")
    for date in dates:
        d = days.get(date)
        if not d:
            continue
        for k in ("triggers", "replied", "skipped", "reacted", "lost", "refused", "wakes"):
            out[k] += d.get(k, 0)
        for k in ("own", "people", "channels"):
            for name, n in (d.get(k) or {}).items():
                out[k][name] = out[k].get(name, 0) + n
        out["latency"] += d.get("latency") or []
    return out
