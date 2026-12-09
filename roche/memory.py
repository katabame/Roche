"""What Roche remembers between wakes.

Each worker starts fresh and sees only the last few messages, so it keeps
two kinds of memory here, written with the same `roche reply` / `roche
skip` command (no extra step, no extra wait):

- a recap per channel: the flow of the conversation so far, replaced as
  it moves on, forgotten after ``memory_recap_days``;
- notes per person: lasting things they shared ("has a cat", "call me
  Mii"), at most ``memory_notes_max`` each, oldest dropped first.

A note learned in a DM is private: it is shown again only in a DM from
the person who said it, never in a server. People can ask Roche to forget
them (``reply --forget-me``); the owner sees and edits everything with
``roche memory``.

memory.json lives in $ROCHE_HOME with mode 600 and never leaves the VM
except inside the wake payload to the Muse worker.
"""
import contextlib
import fcntl
import json
import os
import time

from roche import config, rest

RECAP_LIMIT = 600
NOTE_LIMIT = 200
MAX_PEOPLE = 2000
MAX_CHANNELS = 500


class MemoryRefused(ValueError):
    """A recap or note that cannot be kept (the message says why)."""


def path():
    return config.home() / "memory.json"


def read() -> dict:
    try:
        mem = json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        mem = {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Keep the broken file for a person to look at; start afresh.
        with contextlib.suppress(OSError):
            os.replace(path(), path().with_suffix(f".bad-{int(time.time())}"))
        mem = {}
    if not isinstance(mem, dict):
        mem = {}
    mem.setdefault("recaps", {})
    mem.setdefault("people", {})
    mem.setdefault("events", [])  # see events.py
    return mem


@contextlib.contextmanager
def changing():
    """The memory, locked; written back when the block ends without error."""
    home = config.ensure_home()
    fd = os.open(home / "memory.json.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        mem = read()
        yield mem
        config.atomic_write(path(), json.dumps(mem, ensure_ascii=False, indent=1))
    finally:
        os.close(fd)


def check_text(text: str, limit: int, what: str) -> str:
    text = " ".join(str(text).split())
    if not text:
        raise MemoryRefused(f"the {what} is empty")
    if len(text) > limit:
        raise MemoryRefused(f"a {what} is at most {limit} characters (this one has {len(text)})")
    if rest.scrub_secrets(text, None):
        raise MemoryRefused(f"the {what} looks like it holds a secret: not kept")
    return text


def known_people(item: dict) -> dict[str, str]:
    """{user_id: name} of the people an item lets the worker write about."""
    people = {}
    a = item.get("author") or {}
    if a.get("id"):
        people[str(a["id"])] = a.get("name") or a.get("username") or ""
    for m in item.get("mentions") or []:
        if isinstance(m, dict) and m.get("id"):
            people[str(m["id"])] = m.get("name") or m.get("username") or ""
    ref = (item.get("reply_to") or {}).get("author") or {}
    if ref.get("id"):
        people[str(ref["id"])] = ref.get("name") or ref.get("username") or ""
    for h in item.get("history") or []:
        if h.get("author_id") and not h.get("you"):
            people.setdefault(str(h["author_id"]), h.get("author") or "")
    return people


# -- writing --------------------------------------------------------------------
def set_recap(item: dict, text: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with changing() as mem:
        recaps = mem["recaps"]
        recaps[item["channel_id"]] = {"text": text, "at": now,
                                      "channel": item.get("channel_name") or "",
                                      "dm": item.get("kind") == "dm"}
        for cid in sorted(recaps, key=lambda c: recaps[c]["at"])[:-MAX_CHANNELS]:
            del recaps[cid]


def add_notes(cfg, item: dict, notes: list[tuple[str, str]],
              now: float | None = None) -> list[str]:
    """Keep ``notes`` [(user_id, text)]; returns the new note ids."""
    now = time.time() if now is None else now
    names = known_people(item)
    heard_from = str((item.get("author") or {}).get("id") or "")
    private = item.get("kind") == "dm"
    ids = []
    with changing() as mem:
        people = mem["people"]
        for uid, text in notes:
            rec = people.setdefault(uid, {"name": "", "notes": []})
            rec["name"] = names.get(uid) or rec["name"]
            if any(n["text"] == text for n in rec["notes"]):
                continue
            nid = "n" + os.urandom(3).hex()
            rec["notes"].append({"id": nid, "text": text, "at": now, "private": private,
                                 "heard_from": heard_from,
                                 "where": item.get("channel_name") or ""})
            rec["notes"] = rec["notes"][-cfg["memory_notes_max"]:]
            rec["at"] = now
            ids.append(nid)
        for uid in sorted(people, key=lambda u: people[u].get("at", 0))[:-MAX_PEOPLE]:
            del people[uid]
    return ids


def forget_person(user_id: str, note_id: str | None = None) -> int:
    """Forget what Roche knows about a person (or one note); also what
    they told Roche in private about others. Returns how many notes went."""
    gone = 0
    with changing() as mem:
        people = mem["people"]
        for uid in list(people):
            keep = []
            for n in people[uid]["notes"]:
                about_them = uid == user_id and (note_id is None or n["id"] == note_id)
                told_by_them = (note_id is None and n.get("private")
                                and n.get("heard_from") == user_id)
                if about_them or told_by_them:
                    gone += 1
                else:
                    keep.append(n)
            people[uid]["notes"] = keep
            if not keep:
                del people[uid]
        if note_id is None:
            before = len(mem["events"])
            mem["events"] = [e for e in mem["events"] if e["user_id"] != user_id]
            gone += before - len(mem["events"])
    return gone


def forget_channel(channel_id: str) -> bool:
    with changing() as mem:
        return mem["recaps"].pop(channel_id, None) is not None


def forget_all() -> None:
    with changing() as mem:
        mem["recaps"].clear()
        mem["people"].clear()
        mem["events"].clear()


# -- reading (the wake payload) -----------------------------------------------------
def for_item(cfg, mem: dict, item: dict, now: float | None = None) -> dict:
    """{"recap": ..., "notes": {...}} for one item (empty keys left out)."""
    now = time.time() if now is None else now
    out = {}
    rec = mem["recaps"].get(item["channel_id"])
    if rec and now - rec["at"] < cfg["memory_recap_days"] * 86400:
        out["recap"] = {"text": rec["text"], "minutes_ago": int((now - rec["at"]) // 60)}
    author = str((item.get("author") or {}).get("id") or "")
    in_dm = item.get("kind") == "dm"
    notes = {}
    for uid in known_people(item):
        rec = mem["people"].get(uid)
        if not rec:
            continue
        shown = [{"id": n["id"], "text": n["text"], "days_ago": int((now - n["at"]) // 86400)}
                 for n in rec["notes"]
                 if not n.get("private") or (in_dm and n.get("heard_from") == author)]
        if shown:
            notes[uid] = {"name": rec["name"], "notes": shown}
    if notes:
        out["notes"] = notes
    if author and cfg["events"]["enabled"]:
        from roche import events

        mine = events.for_person(mem, author, in_dm)
        if mine:
            out["events"] = mine
    return out
