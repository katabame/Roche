"""What became of each trigger: one JSON line per event in
``$ROCHE_HOME/journal.jsonl`` (mode 600), read by ``roche trace``.

Events: ``too-old`` (seen, but older than stale_seconds: not queued),
``queued``, ``woken`` (handed to a worker), ``replied``, ``skipped``
(with the worker's reason), ``expired`` (queued longer than
stale_seconds without an answer). Never raises: the journal must not
get in the way of a reply.
"""

import json
import os
import time

from roche import config

KEEP_LINES = 2000
TRIM_BYTES = 512 * 1024
SNIPPET = 40


def path():
    return config.home() / "journal.jsonl"


def snippet(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= SNIPPET else text[:SNIPPET - 1] + "…"


def record(event: str, message_id: str, **fields) -> None:
    row = {"at": round(time.time(), 2), "event": event, "message_id": str(message_id), **fields}
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode()
    try:
        p = path()
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if size > TRIM_BYTES:
            lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
            config.atomic_write(p, "".join(lines[-KEEP_LINES:]))
    except OSError:
        pass


def read() -> list[dict]:
    try:
        text = path().read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return []
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def traces(limit: int = 10) -> list[dict]:
    """The last ``limit`` triggers, each with its events in order."""
    by_id: dict[str, dict] = {}
    for row in read():
        if row["event"].startswith(("reminder-", "report-", "config-", "persona-", "mute-",
                                    "limit-", "doctor-", "event-", "summary-", "inbox-")):
            continue  # not triggers
        t = by_id.setdefault(row["message_id"], {"message_id": row["message_id"],
                                                  "events": []})
        for key in ("kind", "channel", "author", "text", "created_at"):
            if key in row:
                t[key] = row[key]
        t["events"].append(row)
        t["last_at"] = row["at"]
    out = sorted(by_id.values(), key=lambda t: t["last_at"])[-limit:]
    for t in out:
        t["outcome"] = outcome(t["events"])
    return out


def outcome(events: list[dict]) -> str:
    last = events[-1]["event"]
    if last == "skipped":
        return f"skipped: {events[-1].get('reason') or '(no reason)'}"
    return {"replied": "replied", "too-old": "not queued: too old when seen",
            "expired": "dropped: no answer in time", "queued": "waiting for a worker",
            "woken": "with a worker, not answered yet",
            "error": f"failed to take it: {events[-1].get('error', '?')}",
            "reply-failed": f"reply failed: {events[-1].get('error', '?')}",
            "news-repeat": "refused: repeats a story already posted",
            "later-set": "replied; will get back later",
            "muted": "not queued: Roche was muted",
            "capped": "not queued: the daily wake limit was reached",
            "flood": "not queued: too many messages in a short time",
            "suspicious": "not queued: it tried to give Roche instructions",
            "merged": f"answered together with {events[-1].get('into', '?')}"}.get(last, last)
