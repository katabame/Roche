"""The queue and the state, shared by the daemon, the hook and the worker.

Both files live in $ROCHE_HOME and are only changed inside
``Store.transaction()``, which holds an exclusive flock on ``lock`` and
writes atomically (temp file + rename), so a plain read never sees half a
file. Never hold a transaction across a network call.

queue.json: a list of open trigger items (see ``build_item``).
state.json: {
  "last_seen": {channel_id: message_id},  newest message seen per channel
  "handled": [message_id, ...],           answered or skipped (last 1000)
  "dm_channels": {channel_id: {user_id, name}},
  "names": {channel_id: "Server #name"},
  ...                                     small bits other modules keep
}
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import time
from pathlib import Path

from roche import config, journal

HANDLED_KEEP = 1000
SETTLED_KEEP = 200
LATENCY_KEEP = 200
# Fields the store keeps on an item that the worker does not need.
INTERNAL_FIELDS = ("lease_until", "queued_at", "woken_at", "wakes", "created_at",
                   "backfilled")


def _read_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default
    return data if isinstance(data, type(default)) else default


class Tx:
    def __init__(self, queue: list, state: dict):
        self.queue = queue
        self.state = state
        self.state.setdefault("last_seen", {})
        self.state.setdefault("handled", [])
        self.state.setdefault("dm_channels", {})
        self.state.setdefault("names", {})

    # -- seen / handled -------------------------------------------------
    def mark_seen(self, channel_id: str, message_id: str) -> None:
        last = self.state["last_seen"].get(channel_id)
        if last is None or int(message_id) > int(last):
            self.state["last_seen"][channel_id] = str(message_id)

    def is_known(self, message_id: str) -> bool:
        return message_id in self.state["handled"] or any(
            it["message_id"] == message_id for it in self.queue)

    def find(self, message_id: str) -> dict | None:
        for it in self.queue:
            if it["message_id"] == message_id:
                return it
        return None

    def settle(self, message_id: str) -> dict | None:
        """Take an item out of the queue and remember it as handled."""
        item = self.find(message_id)
        if item is not None:
            self.queue.remove(item)
        if item is not None and item.get("channel_id"):
            # Where recent triggers were, so `roche react` still works after
            # the reply (the last SETTLED_KEEP of them).
            settled = self.state.setdefault("settled", {})
            settled[message_id] = item["channel_id"]
            for old in list(settled)[:-SETTLED_KEEP]:
                del settled[old]
        handled = self.state["handled"]
        if message_id not in handled:
            handled.append(message_id)
            del handled[:-HANDLED_KEEP]
        return item

    # -- queue ------------------------------------------------------------
    def enqueue(self, item: dict) -> bool:
        if self.is_known(item["message_id"]):
            return False
        self.queue.append(item)
        self.queue.sort(key=lambda it: int(it["message_id"]))
        return True

    def drop_stale(self, stale_seconds: int, now: float) -> list[dict]:
        stale = [it for it in self.queue if now - it["queued_at"] > stale_seconds]
        for it in stale:
            self.settle(it["message_id"])
            journal.record("expired", it["message_id"], wakes=it.get("wakes", 0),
                           waited=round(now - it["queued_at"]))
        return stale

    def lease_open(self, lease_seconds: int, now: float) -> list[dict]:
        """Items no live worker owns, leased to the caller."""
        out = []
        for it in self.queue:
            if it.get("lease_until", 0) <= now:
                it["lease_until"] = now + lease_seconds
                it["wakes"] = it.get("wakes", 0) + 1
                it.setdefault("woken_at", now)
                out.append(it)
                journal.record("woken", it["message_id"], wake=it["wakes"])
        return out

    def has_open(self, now: float) -> bool:
        return any(it.get("lease_until", 0) <= now for it in self.queue)

    def record_latency(self, item: dict, sent_at: float) -> None:
        """Seconds from the message to the queue, the wake and the answer."""
        created = item.get("created_at") or item.get("queued_at") or sent_at
        queued = item.get("queued_at") or created
        woken = item.get("woken_at") or queued
        # The VM clock and Discord's can differ by a second or so: never
        # report a negative time.
        row = {"kind": item.get("kind"), "at": round(sent_at),
               "receive": round(max(queued - created, 0), 2),
               "wake": round(max(woken - queued, 0), 2),
               "worker": round(max(sent_at - woken, 0), 2),
               "total": round(max(sent_at - created, 0), 2)}
        if item.get("backfilled"):
            row["backfilled"] = True
        lat = self.state.setdefault("latency", [])
        lat.append(row)
        del lat[:-LATENCY_KEEP]


class Store:
    def __init__(self, home: Path | None = None):
        self.home = home or config.ensure_home()
        self.queue_path = self.home / "queue.json"
        self.state_path = self.home / "state.json"
        self.lock_path = self.home / "lock"

    @contextlib.contextmanager
    def transaction(self, timeout: float = 20.0):
        fd = open(self.lock_path, "a+")
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise TimeoutError(f"could not lock {self.lock_path}")
                    time.sleep(0.05)
            queue = _read_json(self.queue_path, [])
            state = _read_json(self.state_path, {})
            before = (json.dumps(queue, sort_keys=True), json.dumps(state, sort_keys=True))
            tx = Tx(queue, state)
            yield tx
            if json.dumps(tx.queue, sort_keys=True) != before[0]:
                config.atomic_write(self.queue_path,
                                    json.dumps(tx.queue, ensure_ascii=False, indent=1))
            if json.dumps(tx.state, sort_keys=True) != before[1]:
                config.atomic_write(self.state_path,
                                    json.dumps(tx.state, ensure_ascii=False))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            fd.close()

    def read(self) -> Tx:
        """A snapshot, without the lock (files are replaced atomically)."""
        return Tx(_read_json(self.queue_path, []), _read_json(self.state_path, {}))
